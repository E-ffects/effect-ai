"""Retrieval for the agent panel chat (RAG): embedding + character search over past cases and the quality master data.

Documents (built from the read-only PCB DB; each has the time it became known, so nothing after as_of is retrieved)
  CASE           approved past return: intake text, symptom, product, confirmed cause, process, equipment   (known_at)
  CAUSE          cause master: mechanism, required evidence, QA evidence rule, standard action, owner        (always)
  ESCAPE         escape (outflow) master: description, standard action                                     (always)
  SYMPTOM        symptom definition: inclusion / exclusion rules                                           (always)
  ACTION         corrective action of an investigation: description, cause, owner                          (selected_at)
  INVESTIGATION  investigation title and scope                                                            (opened_at)

Search: score = W_EMBED x cosine(query, doc) + (1 - W_EMBED) x character score (query's bigrams found in the doc,
+ exact identifiers), top k after the time and role
filters. Without embeddings (no API key, or the index not built yet) the character score alone is used.
CS: only CASE documents, returned without cause / equipment / process / Lot (the screen hides them from CS).

Embeddings: OpenAI text-embedding-3-small, 512 dimensions, cached in data/rag/<db>.npz by document text hash, so a
refresh embeds only new or changed documents (about 10,000 documents: one-time cost under 0.1 USD).
Vectors: in this process's memory (default) or in PostgreSQL with RMA_RAG_STORE=pgvector (rma_agent/rag_store.py,
same results, shared by every server, nothing re-embedded after a restart).
When pgvector cannot be used the search still answers, by two fallbacks you can see:
  - at index build (extension missing, DB down): vectors in memory; /status rag_store = "unavailable: <reason>"
  - during a search (connection lost, query timeout): this search uses the character score only; the chat reply carries
    the warning RAG_STORE_FALLBACK and /status rag_store_fallbacks counts it (count, last_at, last_error).
  A query that cannot be embedded (OpenAI down) gives RAG_EMBEDDING_FALLBACK the same way.
Settings: RMA_RAG_EMBEDDING=off turns embeddings off (character search only). RMA_RAG_CACHE: cache folder (default
data/rag; in the container use a writable volume, otherwise the index is re-embedded at every start).
"""
import hashlib
import re
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import privacy

log = logging.getLogger(__name__)
EMBED_MODEL = "text-embedding-3-small"
EMBED_DIM = 512
BATCH = 256
IDENT_BONUS = 0.5
W_EMBED = 0.5   # best on both checks (results/20261127_rag_v5.md): intake -> cases 91.0% vs 90.6% Hit@5 (characters
                # only), paraphrased questions -> master documents 68.1% vs 66.4% Hit@1. Embeddings alone were worse.
CACHE_DIR = Path(os.environ.get("RMA_RAG_CACHE") or Path(__file__).resolve().parents[1] / "data" / "rag")
ALWAYS = ""                          # known_at of master data: before any as_of
CS_TYPES = {"CASE"}


@dataclass
class Doc:
    doc_id: str
    type: str
    known_at: str
    text: str                        # what is embedded and searched
    meta: dict = field(default_factory=dict)
    rma_id: str | None = None
    intake_label: str | None = None
    private: str | None = None       # customer text inside `text`; masked before the text is embedded


_IDENT = re.compile(r"[A-Za-z]{2,}[A-Za-z0-9_]*-[A-Za-z0-9-]+")   # OLE-02, LT-01603, RMA-08927, INV-26-0020


def _idents(text):
    return {m.upper() for m in _IDENT.findall(text or "")}


def _grams(text):
    cleaned = "".join(ch for ch in (text or "").lower() if ch.isalnum() or ch == " ")
    return frozenset(cleaned[i:i + 2] for i in range(len(cleaned) - 1) if " " not in cleaned[i:i + 2])


def build_docs(conn, masters, library):
    """All retrievable documents from the DB. library: the CaseLibrary (approved cases with their known time)."""
    symptoms, processes, causes = masters["symptoms"], masters["processes"], masters["causes"]
    reqs = masters["requirements"]
    pname = lambda pid: processes.get(pid, {}).get("process_name", pid)
    docs = []
    for c in library.as_of("9999"):
        cause = causes.get(c.cause_code, {})
        minor = symptoms.get(c.intake_label, {}).get("minor_name", c.intake_label)
        # Structured facts first: intake texts are mostly boilerplate (greetings, P/N, requests)
        text = (f"{minor} 반품 사례. 확정 원인 {cause.get('cause_name', c.cause_code)} ({pname(cause.get('process_id'))}, "
                f"설비 {c.equipment_id or '특정 불가'}). 제품 {c.spec_id}, 검출 단계 {c.detection_stage}, Lot {c.lot_id or '미상'}.\n"
                f"고객 원문: {c.raw_text[:300]}")
        docs.append(Doc(f"CASE:{c.rma_id}", "CASE", c.applied_at, text, rma_id=c.rma_id, intake_label=c.intake_label,
                        private=c.raw_text[:300], meta={
            "rma_id": c.rma_id, "접수일": c.opened_at[:10], "증상": minor, "제품": c.spec_id,
            "원문": c.raw_text[:200], "원인": cause.get("cause_name", c.cause_code), "공정": pname(cause.get("process_id")),
            "설비": c.equipment_id, "확정 여부": {"CONFIRMED": "확정", "PROBABLE": "추정"}.get(c.certainty, c.certainty),
            "조사": c.investigation_id}))
    for code, cause in causes.items():
        req = reqs.get(code, {})
        text = (f"원인 {cause['cause_name']} ({cause['cause_category']}, {pname(cause['process_id'])})\n"
                f"메커니즘: {cause.get('mechanism')}\n필요 근거: {cause.get('required_evidence')}\n"
                f"QA 확정 기준: {req.get('requirement_text', '')}\n표준 조치: {cause.get('standard_action')} "
                f"(담당 {cause.get('action_owner_dept')})")
        docs.append(Doc(f"CAUSE:{code}", "CAUSE", ALWAYS, text, meta={
            "원인": cause["cause_name"], "구분": cause["cause_category"], "공정": pname(cause["process_id"]),
            "메커니즘": cause.get("mechanism"), "필요 근거": cause.get("required_evidence"),
            "QA 확정 기준": req.get("requirement_text"), "표준 조치": cause.get("standard_action"),
            "담당": cause.get("action_owner_dept")}))
    for code, esc in masters["escapes"].items():
        text = (f"유출 원인 {esc['escape_name']} (검출 공정 {pname(esc['detection_process_id'])})\n"
                f"설명: {esc.get('description')}\n표준 조치: {esc.get('standard_action')}")
        docs.append(Doc(f"ESCAPE:{code}", "ESCAPE", ALWAYS, text, meta={
            "유출 원인": esc["escape_name"], "검출 공정": pname(esc["detection_process_id"]),
            "설명": esc.get("description"), "표준 조치": esc.get("standard_action")}))
    for code, sym in symptoms.items():
        text = (f"증상 {sym['minor_name']} ({sym['major_name']}), 심각도 {sym.get('severity')}\n"
                f"포함: {sym.get('inclusion_rules')}\n제외: {sym.get('exclusion_rules')}")
        docs.append(Doc(f"SYMPTOM:{code}", "SYMPTOM", ALWAYS, text, meta={
            "증상": sym["minor_name"], "대분류": sym["major_name"], "심각도": sym.get("severity"),
            "포함": sym.get("inclusion_rules"), "제외": sym.get("exclusion_rules")}))
    inv_title = {}
    for r in conn.execute("select investigation_id, title, scope_definition, opened_at from investigation"):
        inv_title[r["investigation_id"]] = r["title"]
        docs.append(Doc(f"INVESTIGATION:{r['investigation_id']}", "INVESTIGATION", r["opened_at"],
                        f"조사 {r['investigation_id']} {r['title']}\n범위: {r['scope_definition']}",
                        meta={"조사": r["investigation_id"], "제목": r["title"], "범위": r["scope_definition"],
                              "시작": (r["opened_at"] or "")[:10]}))
    for r in conn.execute("""select corrective_action_id, investigation_id, action_role, action_category, description,
                                    owner_dept, cause_code, escape_code, selected_at, implemented_at
                             from corrective_action where selected_at is not null"""):
        target = causes.get(r["cause_code"], {}).get("cause_name") or \
            masters["escapes"].get(r["escape_code"], {}).get("escape_name") or ""
        docs.append(Doc(f"ACTION:{r['corrective_action_id']}", "ACTION", r["selected_at"],
                        f"대책 {r['corrective_action_id']} ({r['action_category']}) {target}\n{r['description']}\n"
                        f"조사 {r['investigation_id']} {inv_title.get(r['investigation_id'], '')}, 담당 {r['owner_dept']}",
                        meta={"대책": r["corrective_action_id"], "구분": r["action_category"], "대상": target,
                              "내용": r["description"], "담당": r["owner_dept"], "조사": r["investigation_id"],
                              "결정": (r["selected_at"] or "")[:10], "_implemented_at": r["implemented_at"]}))
    return docs


class Embedder:
    """OpenAI embeddings with a file cache keyed by text hash. Raises if the API is not available."""

    def __init__(self, cache_path):
        self.cache_path = Path(cache_path)
        self.vectors = {}
        if self.cache_path.exists():
            data = np.load(self.cache_path, allow_pickle=False)
            self.vectors = dict(zip(data["keys"].tolist(), data["vectors"]))

    @staticmethod
    def key(text):
        return hashlib.sha1(f"{EMBED_MODEL}:{EMBED_DIM}:{privacy.embed_tag()}:{text}".encode()).hexdigest()

    def _client(self):
        from .agents.llm import _load_dotenv
        _load_dotenv()
        if os.environ.get("RMA_RAG_EMBEDDING", "").lower() == "off" or not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError("embeddings off (RMA_RAG_EMBEDDING=off or no OPENAI_API_KEY)")
        from langchain_openai import OpenAIEmbeddings
        return OpenAIEmbeddings(model=EMBED_MODEL, dimensions=EMBED_DIM, timeout=20, max_retries=1)

    def embed_docs(self, texts, private=None):
        """Vectors for texts. private: {text: customer-text part of it}. Only texts not in the cache are sent, and
        their customer-text part is masked first (privacy.mask_texts); a masking failure raises (nothing is sent)."""
        missing = list(dict.fromkeys(t for t in texts if self.key(t) not in self.vectors))
        if missing:
            client = self._client()
            parts = [(private or {}).get(t) for t in missing]
            masked = iter(privacy.mask_texts([p for p in parts if p]))
            sent = [t.replace(p, next(masked)) if p else t for t, p in zip(missing, parts)]
            for i in range(0, len(missing), BATCH):
                for text, vec in zip(missing[i:i + BATCH], client.embed_documents(sent[i:i + BATCH])):
                    self.vectors[self.key(text)] = np.asarray(vec, dtype=np.float32)
            keys = list(self.vectors)
            try:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                np.savez(self.cache_path, keys=np.array(keys), vectors=np.stack([self.vectors[k] for k in keys]))
                log.info("embedded %d new documents (%d cached in %s)", len(missing), len(keys), self.cache_path)
            except OSError as exc:  # read-only image: keep the vectors in memory, re-embed after a restart
                log.warning("RAG cache not written (%s); set RMA_RAG_CACHE to a writable folder", exc)
        return np.stack([self.vectors[self.key(t)] for t in texts])

    def embed_query(self, text):
        return np.asarray(self._client().embed_query(text), dtype=np.float32)


def _normalise(m):
    norm = np.linalg.norm(m, axis=-1, keepdims=True)
    return m / np.where(norm == 0, 1, norm)


class RagIndex:
    def __init__(self, docs, embedder=None, store=None):
        """store: a rag_store.PgVectorStore already synced with docs (vectors in PostgreSQL), else vectors in memory."""
        self.docs = docs
        self.grams = [_grams(d.text) for d in docs]
        self.idents = [_idents(d.text) for d in docs]
        self.pos = {d.doc_id: i for i, d in enumerate(docs)}
        self.embedder = embedder
        self.store = store if embedder is not None else None
        self.matrix = None
        if embedder is not None and self.store is None:
            self.attach_embeddings()

    def attach_embeddings(self):
        """Embed the documents in memory (customer text masked); until this ends, or if it fails, search is character only."""
        try:
            self.matrix = _normalise(embed_function(self.embedder, self.docs)([d.text for d in self.docs]))
        except Exception as exc:  # no key / outage / masking unavailable: character search only
            log.warning("RAG embeddings unavailable, character search only: %s", exc)

    @property
    def mode(self):
        return "pgvector" if self.store is not None else "hybrid" if self.matrix is not None else "lexical"

    def search(self, query, as_of=None, audience="QUALITY", types=None, k=4, exclude_rma=None, intake_label=None,
               query_vector=None, w_embed=None, warnings=None):
        """Top k documents for the query known at as_of. Returns [{type, score, rma_id, meta}] (meta filtered for CS).
        warnings: a list to append to when this search fell back to characters only (RAG_STORE_FALLBACK: the pgvector
        query failed; RAG_EMBEDDING_FALLBACK: the query could not be embedded)."""
        allowed = set(types or {d.type for d in self.docs})
        if audience == "CS":
            allowed &= CS_TYPES
        keep = [i for i, d in enumerate(self.docs)
                if d.type in allowed and (as_of is None or d.known_at <= as_of) and (exclude_rma is None or d.rma_id != exclude_rma)
                and (intake_label is None or d.type != "CASE" or d.intake_label == intake_label)]
        if not keep:
            return []
        q, q_ids = _grams(query), _idents(query)
        # share of the query's character pairs found in the document (+ exact identifiers such as OLE-02, LT-01603)
        lexical = np.array([len(q & self.grams[i]) / (len(q) or 1) + (IDENT_BONUS * len(q_ids & self.idents[i]) / len(q_ids)
                                                                    if q_ids else 0) for i in keep], dtype=np.float32)
        score = lexical
        if self.store is not None:
            try:
                vec = query_vector if query_vector is not None else self.embedder.embed_query(query)
            except Exception as exc:
                log.warning("RAG query embedding failed, character search only: %s", exc)
                _warn(warnings, "RAG_EMBEDDING_FALLBACK")
                return self._finish(score, keep, k, as_of, audience)
            try:
                return self._finish(self._store_score(vec, keep, lexical, allowed, as_of, exclude_rma, intake_label,
                                                      w_embed), keep, k, as_of, audience)
            except Exception as exc:
                log.warning("RAG pgvector search failed, character search only: %s", exc)
                record_store_fallback(exc)
                _warn(warnings, "RAG_STORE_FALLBACK")
        elif self.matrix is not None:
            try:
                vec = query_vector if query_vector is not None else self.embedder.embed_query(query)
                vec = vec / (np.linalg.norm(vec) or 1)
                w = W_EMBED if w_embed is None else w_embed
                score = w * (self.matrix[keep] @ vec) + (1 - w) * lexical
            except Exception as exc:
                log.warning("RAG query embedding failed, character search only: %s", exc)
                _warn(warnings, "RAG_EMBEDDING_FALLBACK")
        return self._finish(score, keep, k, as_of, audience)

    def _store_score(self, vec, keep, lexical, types, as_of, exclude_rma, intake_label, w_embed):
        """Hybrid score from pgvector: exact on the nearest-by-vector and best-by-characters candidates, -inf elsewhere."""
        from .rag_store import CANDIDATES
        cos = self.store.nearest(vec, types, as_of, exclude_rma, intake_label, CANDIDATES)
        by_chars = [self.docs[keep[j]].doc_id for j in np.argsort(-lexical, kind="stable")[:CANDIDATES]]
        cos.update(self.store.cosine(vec, [d for d in by_chars if d not in cos]))
        w = W_EMBED if w_embed is None else w_embed
        score = np.full(len(keep), -np.inf, dtype=np.float32)
        for j, i in enumerate(keep):
            c = cos.get(self.docs[i].doc_id)
            if c is not None:
                score[j] = w * c + (1 - w) * lexical[j]
        return score

    def _finish(self, score, keep, k, as_of, audience):
        top = [j for j in np.argsort(-score, kind="stable")[:k] if np.isfinite(score[j])]
        out = []
        for j in top:
            d = self.docs[keep[j]]
            meta = {k2: v for k2, v in d.meta.items() if not k2.startswith("_") and v not in (None, "")}
            if d.type == "ACTION":
                done = d.meta.get("_implemented_at")
                meta["시행"] = done[:10] if done and (as_of is None or done <= as_of) else "시행 전"
            if audience == "CS":
                meta = {k2: meta[k2] for k2 in ("rma_id", "접수일", "증상", "제품", "원문") if k2 in meta}
            out.append({"type": d.type, "doc_id": d.doc_id, "score": round(float(score[j]), 3), "rma_id": d.rma_id,
                        "meta": meta})
        return out


_index, _lock, _building, _store_problem = None, threading.Lock(), False, None
# Searches that fell back to characters because the pgvector query failed (since this process started)
_fallbacks = {"count": 0, "last_at": None, "last_error": None}
_fallback_lock = threading.Lock()


def _warn(warnings, code):
    if warnings is not None and code not in warnings:
        warnings.append(code)


def record_store_fallback(exc):
    from datetime import datetime, timedelta, timezone
    with _fallback_lock:
        _fallbacks.update(count=_fallbacks["count"] + 1, last_error=f"{type(exc).__name__}: {str(exc)[:200]}",
                          last_at=datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds"))


def store_fallbacks():
    """For /status: pgvector searches that fell back to characters, the last time and why (null when none)."""
    with _fallback_lock:
        return dict(_fallbacks)


def get_index(build_if_missing=True):
    """The process-wide index (built once from the runtime's DB and case library)."""
    global _index
    with _lock:
        if _index is None and build_if_missing:
            from .agents.runtime import get_runtime
            from .db import DEFAULT_DB
            rt = get_runtime()
            docs = build_docs(rt.conn, rt.masters, rt.library)
            name = "pg" if os.environ.get("RMA_DATABASE_URL") else Path(os.environ.get("RMA_DB") or DEFAULT_DB).stem
            embedder = None if os.environ.get("RMA_RAG_EMBEDDING", "").lower() == "off" else \
                Embedder(CACHE_DIR / f"{name}_{EMBED_MODEL}_{EMBED_DIM}.npz")
            # character search is usable at once; vectors (masking + API, minutes on a small CPU) are attached after
            _index = index = RagIndex(docs)
            log.info("RAG index: %d documents, character search ready", len(docs))
        else:
            return _index
    if embedder is not None:
        store = _open_store(docs, embedder, name)
        index.embedder = embedder
        if store is not None:
            index.store = store
        else:
            index.attach_embeddings()
        log.info("RAG index: %s", index.mode)
    return index


def embed_function(embedder, docs):
    """texts -> vectors for these docs; with the OpenAI Embedder the customer text inside each document is masked
    before it is sent (Embedder.embed_docs private=). Test embedders that send nothing are called as they are."""
    if not isinstance(embedder, Embedder):
        return embedder.embed_docs
    private = {d.text: d.private for d in docs if d.private}
    return lambda texts: embedder.embed_docs(texts, private=private)


def _open_store(docs, embedder, corpus):
    """The pgvector store synced with docs when RMA_RAG_STORE=pgvector, else None (memory). Never raises."""
    global _store_problem
    from . import rag_store
    _store_problem = None
    if rag_store.setting() != "pgvector" or embedder is None:
        return None
    try:
        # the masking version is part of the stored text hash: vectors made from differently masked text are redone
        store = rag_store.PgVectorStore(rag_store.url(), corpus, f"{EMBED_MODEL}|{privacy.embed_tag()}", EMBED_DIM)
        added, deleted, total = store.sync(docs, embed_function(embedder, docs))
        log.info("RAG pgvector: %d documents (%d embedded or changed, %d removed)", total, added, deleted)
        return store
    except Exception as exc:
        _store_problem = f"{type(exc).__name__}: {exc}"
        log.warning("RAG pgvector store not used, vectors in memory: %s", exc)
        return None


def store_status():
    """For /health: "memory", "pgvector" or "unavailable: <reason>" (then vectors are in memory)."""
    from . import rag_store
    if rag_store.setting() != "pgvector":
        return "memory"
    if _store_problem:
        return f"unavailable: {_store_problem}"
    return "pgvector" if _index is not None and _index.store is not None else "not_built"


def store_problem():
    """Why RMA_RAG_STORE=pgvector is not in use, or None."""
    return _store_problem


def reset():
    """Drop the index; the next search rebuilds it (new approved cases after POST /cases/refresh)."""
    global _index
    with _lock:
        _index = None


def search(query, **kwargs):
    return get_index().search(query, **kwargs)


def ready_index():
    """The index if built, else None (chat answers without retrieval while the server builds it)."""
    return _index


def build_in_background():
    """Build the index in a thread (server start, after /cases/refresh) so requests are never blocked by it."""
    global _building
    with _lock:
        if _building:
            return
        _building = True

    def work():
        global _building
        try:
            get_index()
        except Exception:
            log.exception("RAG index build failed")
        finally:
            _building = False

    threading.Thread(target=work, name="rag-index", daemon=True).start()


def status():
    return _index.mode if _index is not None else ("building" if _building else "not_built")
