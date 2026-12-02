"""RAG vectors in pgvector (rma_agent/rag_store.py): same results as memory, never stops search when unavailable.

The comparison runs only with RMA_TEST_PGVECTOR_URL (a PostgreSQL with the vector extension), e.g.
docker run -d -p 5433:5432 -e POSTGRES_PASSWORD=localtest -e POSTGRES_DB=effect_rag pgvector/pgvector:pg17
RMA_TEST_PGVECTOR_URL=postgresql://postgres:localtest@localhost:5433/effect_rag pytest tests/test_rag_store.py
"""
import os
import uuid
import zlib

import numpy as np
import pytest

from rma_agent import rag, rag_store

PG = os.environ.get("RMA_TEST_PGVECTOR_URL")


class FakeEmbedder:
    """Deterministic vectors from character pairs (no API)."""
    def _one(self, text):
        v = np.zeros(rag.EMBED_DIM, dtype=np.float32)
        for g in rag._grams(text):
            v[zlib.crc32(g.encode()) % rag.EMBED_DIM] += 1
        return v

    def embed_docs(self, texts):
        return np.stack([self._one(t) for t in texts])

    def embed_query(self, text):
        return self._one(text)


DOCS = [rag.Doc(f"CASE:RMA-{i:05d}", "CASE", f"2026-0{1 + i % 9}-01", f"쇼트 반품 사례 {w} 외층 에칭 잔동 OLE-0{i % 3}",
                rma_id=f"RMA-{i:05d}", intake_label="SHORT" if i % 2 else "OPEN")
        for i, w in enumerate(["노즐 막힘", "압력 저하", "이물", "스크래치", "도금 두께", "드릴 버", "블랙패드", "PSR 경화"] * 5)] + \
    [rag.Doc("CAUSE:OL_ETCH", "CAUSE", "", "원인 외층 에칭 잔동 스프레이 압력 노즐 막힘"),
     rag.Doc("CAUSE:SMR", "CAUSE", "", "원인 PSR 경화 부족 경화 온도 시간")]


def test_unavailable_store_falls_back_to_memory(monkeypatch):
    monkeypatch.setenv("RMA_RAG_STORE", "pgvector")
    monkeypatch.setenv("RMA_RAG_DATABASE_URL", "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1")
    store = rag._open_store(DOCS, FakeEmbedder(), "test")
    assert store is None and rag.store_problem()
    assert rag.store_status().startswith("unavailable: ")
    idx = rag.RagIndex(DOCS, FakeEmbedder(), store)
    assert idx.mode == "hybrid" and idx.search("노즐 막힘", k=2)


def test_memory_is_the_default(monkeypatch):
    monkeypatch.delenv("RMA_RAG_STORE", raising=False)
    assert rag_store.setting() == "memory" and rag._open_store(DOCS, FakeEmbedder(), "test") is None


@pytest.mark.skipif(not PG, reason="set RMA_TEST_PGVECTOR_URL to a PostgreSQL with pgvector")
def test_pgvector_gives_the_memory_results():
    emb = FakeEmbedder()
    store = rag_store.PgVectorStore(PG, f"pytest-{uuid.uuid4().hex[:8]}", rag.EMBED_MODEL, rag.EMBED_DIM)
    assert store.sync(DOCS, emb.embed_docs)[2] == len(DOCS)
    assert store.sync(DOCS, emb.embed_docs)[:2] == (0, 0)           # restart: nothing embedded again
    mem, pg = rag.RagIndex(DOCS, emb), rag.RagIndex(DOCS, emb, store)
    assert pg.mode == "pgvector"
    for query, kw in [("노즐 막힘 쇼트", {}), ("PSR 경화", {"types": {"CAUSE"}}),
                      ("에칭 잔동", {"as_of": "2026-04-15", "intake_label": "SHORT", "exclude_rma": "RMA-00001"}),
                      ("블랙패드", {"audience": "CS"})]:
        assert [h["doc_id"] for h in pg.search(query, k=5, **kw)] == [h["doc_id"] for h in mem.search(query, k=5, **kw)]
    assert all(DOCS[pg.pos[h["doc_id"]]].known_at <= "2026-02-15" for h in pg.search("에칭", as_of="2026-02-15", k=5))
    store.sync(DOCS[:3], emb.embed_docs)                             # documents removed from the DB leave the table
    assert store.count() == 3
    store.sync([], emb.embed_docs)


class BrokenStore:
    """A pgvector store whose queries fail (connection lost, timeout)."""
    def nearest(self, *a, **k):
        raise ConnectionError("server closed the connection unexpectedly")

    cosine = nearest


def test_search_fallback_is_reported_and_counted():
    """Issue #21: a failed pgvector query answers by characters, says so in the request's warnings and in /status."""
    before = rag.store_fallbacks()["count"]
    idx = rag.RagIndex(DOCS, FakeEmbedder(), BrokenStore())
    warnings = []
    hits = idx.search("노즐 막힘 쇼트", k=3, warnings=warnings)
    assert hits and warnings == ["RAG_STORE_FALLBACK"]
    f = rag.store_fallbacks()
    assert f["count"] == before + 1 and f["last_error"].startswith("ConnectionError") and f["last_at"].endswith("+09:00")


def test_normal_search_has_no_warning():
    warnings = []
    rag.RagIndex(DOCS, FakeEmbedder()).search("노즐 막힘", k=3, warnings=warnings)
    assert warnings == []


def test_chat_retrieve_passes_the_warning(monkeypatch):
    from rma_agent.agents import chat
    monkeypatch.setattr(rag, "ready_index", lambda: rag.RagIndex(DOCS, FakeEmbedder(), BrokenStore()))
    hits, warnings = chat.retrieve("CAUSE", "외층 에칭 잔동 노즐", None, "QUALITY")
    assert warnings == ["RAG_STORE_FALLBACK"]
