"""No customer personal data in what leaves the server: LLM prompts, embedding requests.

The model call is replaced one level below llm.generate, so the prompt checked here is exactly what would be sent
(after the customer-text masking and the safety net in generate). Names and addresses need the NER model; without it
(RMA_MASKING=rules) the contact details and company names are still checked.
"""
import typing

import numpy as np
import pytest

import rma_agent
from rma_agent import privacy, rag
from rma_agent.agents import cause_analysis, llm
from rma_agent.asof import AsOfStore

STRUCTURED = ["010-9876-5432", "gildong.hong@hanbit-auto.co.kr", "(주)한빛전장"]
NAMES = ["홍길동", "광교로"]
CONTACT = " 담당 홍길동 책임 | (주)한빛전장 | 010-9876-5432 | gildong.hong@hanbit-auto.co.kr | 경기도 수원시 영통구 광교로 145"


def secrets():
    ner = all((privacy.model_dir() / n).exists() for n in privacy.MODEL_FILES)
    return STRUCTURED + NAMES if ner else STRUCTURED


@pytest.fixture
def sent(monkeypatch):
    """Prompts the (fake) chat model received."""
    if all((privacy.model_dir() / n).exists() for n in privacy.MODEL_FILES):
        monkeypatch.setenv("RMA_MASKING", "on")
    privacy.clear_cache()
    prompts = []

    class Fake:
        def with_structured_output(self, schema):
            self.schema = schema
            return self

        def invoke(self, messages, config=None):
            prompts.append("\n".join(content for _, content in messages))
            out = {}
            for name, f in self.schema.model_fields.items():
                out[name] = [] if typing.get_origin(f.annotation) is list else 0.5 if f.annotation is float else "확인"
            return out

    monkeypatch.setattr(llm, "model_name", lambda: "fake:model")
    monkeypatch.setattr(llm, "_chat_model", lambda *a, **k: Fake())
    yield prompts
    privacy.clear_cache()


def assert_clean(texts):
    assert texts, "nothing was sent"
    for text in texts:
        for value in secrets():
            assert value not in text, f"{value!r} sent: {text[:200]}"


def test_classify_prompt(sent):
    text = "S07 수입검사 담당입니다. P/N PCB-SSD8H-E3 (Lot LT-01550) ICT에서 회로 단선으로 부팅이 되지 않습니다." + CONTACT
    out = rma_agent.classify(text, detection_stage="CUSTOMER_IQC")
    assert_clean(sent)
    assert "PCB-SSD8H-E3" in sent[0] and "회로 단선" in sent[0]   # what the classification needs is still there
    assert "MASKING_UNAVAILABLE" not in out["warnings"]


def test_analysis_prompts(sent, monkeypatch):
    """The analysis prompts carry no intake text today (only masked evidence phrases): guards against adding it."""
    original = AsOfStore.claim

    def with_contact(self, rma_id):
        claim = original(self, rma_id)
        return {**claim, "raw_text": claim["raw_text"] + CONTACT}
    monkeypatch.setattr(AsOfStore, "claim", with_contact)
    out = rma_agent.run_analysis("RMA-08927")
    assert len(sent) >= 4 and out["status"] == "SUCCEEDED"
    assert_clean(sent)


def test_explanation_evidence_spans(sent):
    candidates = [{"rank": 1, "cause_code": "C1", "cause_name": "원인", "process_name": "공정", "equipment_id": None,
                   "score": 0.5, "evidence": [], "explanation": "템플릿"}]
    claim = {"customer_id": "A01", "reported_part_no": "PCB-ECU6-A1", "lot_id": "LT-01603"}
    cause_analysis.explain_with_llm(candidates, claim, {"minor_name": "숏트", "evidence_spans": ["숏트 발생" + CONTACT]},
                                    llm.Outcome())
    assert_clean(sent)


def test_masking_failure_skips_llm(sent, monkeypatch, tmp_path):
    monkeypatch.setenv("RMA_MASKING", "on")
    monkeypatch.setenv("RMA_PII_MODEL", str(tmp_path))
    monkeypatch.setattr(privacy, "_ner", None)
    out = rma_agent.classify("ICT에서 숏트 불량" + CONTACT)
    assert sent == [] and "MASKING_UNAVAILABLE" in out["warnings"] and out["status"]   # retrieval decision instead


def test_embedding_requests(monkeypatch, tmp_path):
    if all((privacy.model_dir() / n).exists() for n in privacy.MODEL_FILES):
        monkeypatch.setenv("RMA_MASKING", "on")
    privacy.clear_cache()
    requests = []

    class FakeClient:
        def embed_documents(self, texts):
            requests.extend(texts)
            return [[1.0, 0.0] for _ in texts]
    embedder = rag.Embedder(tmp_path / "cache.npz")
    monkeypatch.setattr(embedder, "_client", lambda: FakeClient())
    raw = "ICT에서 숏트 불량" + CONTACT
    doc = rag.Doc("CASE:RMA-1", "CASE", "2026-01-01", f"숏트 반품 사례.\n고객 원문: {raw}")
    index = rag.RagIndex([doc], embedder)
    assert index.mode == "hybrid" and len(requests) == 1
    assert_clean(requests)
    assert "숏트 반품 사례" in requests[0]
    rag.RagIndex([doc], embedder)          # cached by the original text: nothing sent again
    assert len(requests) == 1
    assert np.allclose(embedder.embed_docs([doc.text])[0], [1.0, 0.0])


def test_pgvector_sync_requests(monkeypatch, tmp_path):
    """RMA_RAG_STORE=pgvector embeds through the same masking, and the masking version is in the stored text hash."""
    from rma_agent import rag_store
    if all((privacy.model_dir() / n).exists() for n in privacy.MODEL_FILES):
        monkeypatch.setenv("RMA_MASKING", "on")
    privacy.clear_cache()
    requests, stores = [], []

    class FakeClient:
        def embed_documents(self, texts):
            requests.extend(texts)
            return [[1.0, 0.0] for _ in texts]

    class FakeStore:
        def __init__(self, dsn, corpus, model, dim):
            self.model = model
            stores.append(self)

        def sync(self, docs, embed_texts):
            embed_texts([d.text for d in docs])
            return len(docs), 0, len(docs)
    monkeypatch.setattr(rag_store, "setting", lambda: "pgvector")
    monkeypatch.setattr(rag_store, "url", lambda: "postgresql://fake")
    monkeypatch.setattr(rag_store, "PgVectorStore", FakeStore)
    embedder = rag.Embedder(tmp_path / "cache.npz")
    monkeypatch.setattr(embedder, "_client", lambda: FakeClient())
    raw = "ICT에서 숏트 불량" + CONTACT
    doc = rag.Doc("CASE:RMA-1", "CASE", "2026-01-01", f"숏트 반품 사례.\n고객 원문: {raw}")
    assert rag._open_store([doc], embedder, "test") is stores[0]
    assert_clean(requests)
    assert privacy.embed_tag() in stores[0].model


def test_chat_prompts_carry_no_personal_data(sent):
    """Questions, history and screen context go through the same gate as the intake text."""
    rma_agent.chat({"message": "이 건 원인 후보 알려줘." + CONTACT, "audience": "QUALITY", "scope": {"type": "GENERAL"},
                    "history": [{"role": "user", "text": "연락처는" + CONTACT}], "context": {}})
    assert_clean(sent)


def test_query_embedding_is_masked(monkeypatch, tmp_path):
    if all((privacy.model_dir() / n).exists() for n in privacy.MODEL_FILES):
        monkeypatch.setenv("RMA_MASKING", "on")
    privacy.clear_cache()
    requests = []

    class FakeClient:
        def embed_query(self, text):
            requests.append(text)
            return [1.0, 0.0]
    embedder = rag.Embedder(tmp_path / "cache.npz")
    monkeypatch.setattr(embedder, "_client", lambda: FakeClient())
    embedder.embed_query("숏트 사례" + CONTACT)
    assert_clean(requests)


def test_no_other_way_out():
    """External model clients are built only where the gate is: a new one elsewhere would skip masking."""
    root = privacy.ROOT
    allowed = {"init_chat_model": "rma_agent/agents/llm.py", "OpenAIEmbeddings": "rma_agent/rag.py"}
    for path in [*(root / "rma_agent").rglob("*.py"), *(root / "server").rglob("*.py")]:
        text, name = path.read_text(), path.relative_to(root).as_posix()
        for word, home in allowed.items():
            assert word not in text or name == home, f"{word} in {name}"
        assert "from openai" not in text and "import openai" not in text, name
