"""pgvector store vs in-memory vectors: same documents, same scores? And how fast?

    RMA_RAG_DATABASE_URL=postgresql://... python scripts/check_rag_store.py [--n 300] [--out results/x.md]

Builds both indexes on the same documents and embeddings, then searches with the queries the agents use:
- similar cases: intake text of returns opened 2026-10~ at their analysis start, same symptom, k=5 (cause analysis)
- chat questions: eval/rag_questions_v5.json over master documents, k=3, and the same text over all types for CS
Same = the same documents in the same order (scores to 3 decimals).
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RMA_LLM", "off")
from rma_agent import rag, rag_store  # noqa: E402
from rma_agent.agents.runtime import get_runtime  # noqa: E402
from rma_agent.db import DEFAULT_DB  # noqa: E402

KNOWLEDGE = {"CAUSE", "ESCAPE", "SYMPTOM", "ACTION", "INVESTIGATION"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=300, help="similar-case queries")
    ap.add_argument("--out")
    a = ap.parse_args()
    rt = get_runtime()
    docs = rag.build_docs(rt.conn, rt.masters, rt.library)
    name = Path(os.environ.get("RMA_DB") or DEFAULT_DB).stem
    embedder = rag.Embedder(rag.CACHE_DIR / f"{name}_{rag.EMBED_MODEL}_{rag.EMBED_DIM}.npz")
    t0 = time.perf_counter()
    store = rag_store.PgVectorStore(rag_store.url(), name, rag.EMBED_MODEL, rag.EMBED_DIM)
    added, deleted, total = store.sync(docs, embedder.embed_docs)
    load_s = time.perf_counter() - t0
    mem, pg = rag.RagIndex(docs, embedder), rag.RagIndex(docs, embedder, store)
    assert mem.mode == "hybrid" and pg.mode == "pgvector"

    cases = []
    for rma_id, opened, raw, label in rt.conn.execute(
            "select r.rma_id, r.opened_at, r.raw_text, s.intake_label from rma_claim r join rma_item i using(rma_id) "
            "join symptom_assessment s using(rma_item_id) where r.opened_at >= '2026-10-01' order by r.opened_at"):
        if label and label not in ("INSUFFICIENT_INFO", "UNCLASSIFIED"):
            cases.append(dict(query=raw, as_of=opened, types={"CASE"}, k=5, exclude_rma=rma_id, intake_label=label))
        if len(cases) >= a.n:
            break
    qs = json.loads((ROOT / "eval" / "rag_questions_v5.json").read_text(encoding="utf-8"))
    chat = [dict(query=q["question"], types=KNOWLEDGE, k=3) for q in qs]
    chat_cs = [dict(query=q["question"], audience="CS", k=3, as_of="2026-12-01T00:00:00+09:00") for q in qs[:50]]
    vecs = rag._normalise(embedder.embed_docs([q["query"] for q in cases + chat + chat_cs]))

    rows, timing, offset = [], {"memory": 0.0, "pgvector": 0.0}, 0
    for group, items in (("유사 사례 (k=5)", cases), ("챗봇 기준 문서 (k=3)", chat), ("챗봇 CS (k=3)", chat_cs)):
        same = 0
        diffs = []
        for j, q in enumerate(items):
            vec = vecs[offset + j]
            kw = {k: v for k, v in q.items() if k != "query"}
            t = time.perf_counter()
            m = mem.search(q["query"], query_vector=vec, **kw)
            timing["memory"] += time.perf_counter() - t
            t = time.perf_counter()
            p = pg.search(q["query"], query_vector=vec, **kw)
            timing["pgvector"] += time.perf_counter() - t
            mm, pp = [(h["doc_id"], h["score"]) for h in m], [(h["doc_id"], h["score"]) for h in p]
            if mm == pp:
                same += 1
            elif len(diffs) < 3:
                diffs.append((q["query"][:40], mm[:3], pp[:3]))
        rows.append((group, len(items), same, diffs))
        offset += len(items)
    n_all = sum(r[1] for r in rows)
    lines = ["# RAG 벡터 저장: pgvector vs 메모리", "",
             f"- 문서 {total:,}개 적재 ({added:,}개 새로 넣거나 갱신, {deleted}개 삭제, {load_s:.1f}초), HNSW 인덱스(코사인)",
             f"- 점수는 같은 식(임베딩 {rag.W_EMBED} + 글자 {1 - rag.W_EMBED}). pgvector는 벡터 상위 {rag_store.CANDIDATES}개 ∪ 글자 상위 {rag_store.CANDIDATES}개에서 계산", "",
             "| 검색 | 질의 | 결과 같음 |", "|---|---:|---:|"]
    lines += [f"| {g} | {n:,} | {s:,} ({s / n:.1%}) |" for g, n, s, _ in rows]
    lines += ["", f"- 검색 1회 평균: 메모리 {timing['memory'] / n_all * 1000:.1f} ms, pgvector {timing['pgvector'] / n_all * 1000:.1f} ms"]
    for g, _, _, diffs in rows:
        for qtext, mm, pp in diffs:
            lines.append(f"- 다름({g}) `{qtext}…`: 메모리 {mm} / pgvector {pp}")
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
