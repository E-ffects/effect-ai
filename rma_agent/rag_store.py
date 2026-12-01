"""RAG vectors in PostgreSQL (pgvector) instead of each server's memory.

Why: the in-memory index (rag.RagIndex, vectors in a .npz file) is rebuilt by every server process and re-embedded
after a restart when the cache folder is not writable. With pgvector the vectors live once in the database, every
server shares them, the time / role filters run in SQL and an HNSW index keeps search fast as cases accumulate.

Table ai_rag.rag_doc (one row per document and corpus = source database name):
    corpus, doc_id (key), type, known_at, rma_id, intake_label, text_hash, embedding vector(512)
    HNSW index on embedding (cosine). Only the AI writes here; Spring tables are never touched.

Search (rag.RagIndex.search with a store): the same score as in memory, W_EMBED x cosine + (1 - W_EMBED) x character
score, computed on the union of the CANDIDATES nearest documents by vector (SQL, with the as_of / type / label
filters) and the CANDIDATES best by characters (their cosine is read from the table). Checked against the in-memory
index by scripts/check_rag_store.py (results/20261201_rag_pgvector_v6.md).

Settings: RMA_RAG_STORE=pgvector (default memory), RMA_RAG_DATABASE_URL (an account that may write schema ai_rag;
default RMA_DATABASE_URL). If the store cannot be used the index falls back to memory (rag.status() says which).
Load / refresh by hand:  python -m rma_agent.rag_store sync    (the server also syncs when it builds the index)
"""
import hashlib
import logging
import os
import sys
import threading

log = logging.getLogger(__name__)
SCHEMA = "ai_rag"
CANDIDATES = 400
DDL = [
    "create extension if not exists vector",
    f"create schema if not exists {SCHEMA}",
    f"""create table if not exists {SCHEMA}.rag_doc (
          corpus text not null, doc_id text not null, type text not null, known_at text not null,
          rma_id text, intake_label text, text_hash text not null, embedding vector({{dim}}) not null,
          primary key (corpus, doc_id))""",
    f"create index if not exists rag_doc_embedding_hnsw on {SCHEMA}.rag_doc using hnsw (embedding vector_cosine_ops)",
    f"create index if not exists rag_doc_filter on {SCHEMA}.rag_doc (corpus, type, known_at)",
]


def text_hash(text, model, dim):
    return hashlib.sha1(f"{model}:{dim}:{text}".encode()).hexdigest()


def _vec(v):
    return "[" + ",".join(f"{float(x):.7g}" for x in v) + "]"


def setting():
    from .agents.llm import _load_dotenv
    _load_dotenv()
    return os.environ.get("RMA_RAG_STORE", "memory").strip().lower() or "memory"


def url():
    return os.environ.get("RMA_RAG_DATABASE_URL") or os.environ.get("RMA_DATABASE_URL")


class PgVectorStore:
    def __init__(self, dsn, corpus, model, dim):
        import psycopg
        if not dsn:
            raise RuntimeError("RMA_RAG_STORE=pgvector needs RMA_RAG_DATABASE_URL or RMA_DATABASE_URL")
        self.conn = psycopg.connect(dsn, autocommit=True)
        self.corpus, self.model, self.dim = corpus, model, dim
        self.lock = threading.Lock()
        with self.lock:
            for stmt in DDL:
                self.conn.execute(stmt.format(dim=dim))
            try:  # pgvector >= 0.8: keep scanning the HNSW index until enough rows pass the filters
                self.conn.execute("set hnsw.iterative_scan = relaxed_order")
            except Exception:
                pass
            self.conn.execute("set hnsw.ef_search = 400")

    def sync(self, docs, embed_texts):
        """Make the table hold exactly these documents: embed new or changed ones (embed_texts: list[str] -> vectors),
        delete ones no longer built. Returns (added_or_changed, deleted, total)."""
        with self.lock:
            have = dict(self.conn.execute(f"select doc_id, text_hash from {SCHEMA}.rag_doc where corpus=%s",
                                          (self.corpus,)).fetchall())
        want = {d.doc_id: (d, text_hash(d.text, self.model, self.dim)) for d in docs}
        todo = [(d, h) for d, h in want.values() if have.get(d.doc_id) != h]
        for i in range(0, len(todo), 512):
            part = todo[i:i + 512]
            vectors = embed_texts([d.text for d, _ in part])
            rows = [(self.corpus, d.doc_id, d.type, d.known_at, d.rma_id, d.intake_label, h, _vec(v))
                    for (d, h), v in zip(part, vectors)]
            with self.lock, self.conn.transaction():
                with self.conn.cursor() as cur:
                    cur.executemany(f"""insert into {SCHEMA}.rag_doc
                        (corpus, doc_id, type, known_at, rma_id, intake_label, text_hash, embedding)
                        values (%s, %s, %s, %s, %s, %s, %s, %s::vector)
                        on conflict (corpus, doc_id) do update set type=excluded.type, known_at=excluded.known_at,
                          rma_id=excluded.rma_id, intake_label=excluded.intake_label, text_hash=excluded.text_hash,
                          embedding=excluded.embedding""", rows)
        stale = [k for k in have if k not in want]
        if stale:
            with self.lock:
                self.conn.execute(f"delete from {SCHEMA}.rag_doc where corpus=%s and doc_id = any(%s)", (self.corpus, stale))
        return len(todo), len(stale), len(want)

    def nearest(self, vec, types, as_of=None, exclude_rma=None, intake_label=None, n=CANDIDATES):
        """{doc_id: cosine} of the n nearest documents passing the filters (same filters as RagIndex.search)."""
        q = _vec(vec)
        sql = f"""select doc_id, 1 - (embedding <=> %s::vector) from {SCHEMA}.rag_doc
                  where corpus=%s and type = any(%s)
                    and (%s::text is null or known_at <= %s::text)
                    and (%s::text is null or rma_id is distinct from %s::text)
                    and (%s::text is null or type <> 'CASE' or intake_label = %s::text)
                  order by embedding <=> %s::vector limit %s"""
        with self.lock:
            rows = self.conn.execute(sql, (q, self.corpus, list(types), as_of, as_of, exclude_rma, exclude_rma,
                                           intake_label, intake_label, q, n)).fetchall()
        return {r[0]: float(r[1]) for r in rows}

    def cosine(self, vec, doc_ids):
        """{doc_id: cosine} for these documents."""
        if not doc_ids:
            return {}
        with self.lock:
            rows = self.conn.execute(f"""select doc_id, 1 - (embedding <=> %s::vector) from {SCHEMA}.rag_doc
                                         where corpus=%s and doc_id = any(%s)""",
                                     (_vec(vec), self.corpus, list(doc_ids))).fetchall()
        return {r[0]: float(r[1]) for r in rows}

    def count(self):
        with self.lock:
            return self.conn.execute(f"select count(*) from {SCHEMA}.rag_doc where corpus=%s", (self.corpus,)).fetchone()[0]


def main(argv=None):
    """python -m rma_agent.rag_store sync: build the documents from the DB and load / refresh their vectors."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] != ["sync"]:
        print(__doc__)
        return 2
    os.environ["RMA_RAG_STORE"] = "pgvector"
    from . import rag
    index = rag.get_index()
    if index.store is None:
        print(f"pgvector store not used: {rag.store_problem()}")
        return 1
    print(f"{index.store.count():,} documents in {SCHEMA}.rag_doc (corpus {index.store.corpus})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
