"""Customer text masking (rma_agent/privacy.py): what is masked, what is kept, and failing closed."""
import collections

import pytest

from rma_agent import privacy

SEED = ("A08 품질보증팀입니다. 불량 발생 건 통보드립니다. P/N PCB-BMS4H-C2 (Lot LT-01616, D/C 2544) SMT 리플로 공정에서 "
        "부품 제거 후 패드가 함께 박리됩니다. 투입 1,050pcs 중 72pcs 불량입니다. OLE-02 설비 확인 바랍니다.")
CONTACT = "\n\n홍길동 책임 | (주)한빛전장\nTel. 010-9876-5432 / gildong.hong@hanbit-auto.co.kr\n경기도 수원시 영통구 광교로 145"
KEPT = ["A08", "PCB-BMS4H-C2", "LT-01616", "D/C 2544", "1,050pcs", "72pcs", "OLE-02", "품질보증팀", "패드가 함께 박리됩니다"]


def ner_available():
    return all((privacy.model_dir() / n).exists() for n in privacy.MODEL_FILES)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    privacy.clear_cache()
    privacy.set_customer_names([])
    yield monkeypatch
    privacy.set_customer_names(None)
    privacy.clear_cache()


@pytest.fixture
def ner_on(monkeypatch):
    if not ner_available():
        pytest.skip("PII model not fetched (python -m rma_agent.privacy fetch)")
    monkeypatch.setenv("RMA_MASKING", "on")


def test_rules_mask_contacts_and_keep_domain_tokens():
    out = privacy.mask_text(SEED + CONTACT)
    for value in ["010-9876-5432", "gildong.hong@hanbit-auto.co.kr", "(주)한빛전장"]:
        assert value not in out
    assert "[전화]" in out and "[이메일]" in out and "[회사]" in out
    assert all(k in out for k in KEPT)


@pytest.mark.parametrize("text,token", [
    ("연락처 01098765432", "[전화]"), ("+82 10-9876-5432로 연락", "[전화]"), ("031) 123-4567", "[전화]"),
    ("사업자 123-45-67890", "[사업자번호]"), ("주민 900101-1234567", "[식별번호]"),
    ("https://hanbit.example.com/rma?id=1 참고", "[URL]"), ("주식회사 대성모빌리티 품질팀", "[회사]"),
])
def test_rule_patterns(text, token):
    assert token in privacy.mask_text(text)


def test_dates_and_quantities_are_not_phones():
    text = "2026-11-27 접수, 투입 2,850pcs 중 52pcs, Lot LT-00707, D/C 2616"
    assert privacy.mask_text(text) == text


def test_customer_dictionary():
    privacy.set_customer_names(["한빛전장"])
    assert privacy.mask_text("한빛전장 품질팀입니다") == "[회사] 품질팀입니다"
    assert privacy.safety_net("한빛전장 010-1234-5678") == ("[회사] [전화]", 2)


def test_off_returns_text(monkeypatch):
    monkeypatch.setenv("RMA_MASKING", "off")
    assert privacy.mask_text(CONTACT) == CONTACT


def test_ner_masks_names_and_addresses(ner_on):
    out = privacy.mask_text(SEED + CONTACT)
    assert "홍길동" not in out and "광교로" not in out and "[이름]" in out and "[주소]" in out
    assert all(k in out for k in KEPT)  # 품질보증팀 is not cut into 품질[회사]팀


def test_ner_masks_whole_words(ner_on):
    out = privacy.mask_text("안녕하세요, 한빛전장 품질보증팀 홍길동 책임입니다.")
    assert "전장" not in out and "홍길동" not in out and "품질보증팀" in out


@pytest.mark.parametrize("text", ["무연 솔더 프로파일 적용 중입니다.", "고주파 구간에서 차동 임피던스가 규격을 벗어납니다.",
                                  "간헐적으로 오동작이 발생합니다."])
def test_ner_keeps_domain_words(ner_on, text):
    assert privacy.mask_text(text) == text


def test_ner_still_masks_names_like_words(ner_on):
    assert "이상윤" not in privacy.mask_text("담당 이상윤 책임에게 회신 바랍니다.")
    assert "홍길동" not in privacy.mask_text("무연 솔더 담당 홍길동 책임입니다.")


def test_ner_leaves_seed_texts_alone(ner_on):
    from rma_agent.agents.runtime import get_runtime
    conn = get_runtime().conn
    texts = [r[0] for r in conn.execute("select raw_text from rma_claim order by rma_id limit 300")]
    # plus the texts with words the NER once read as names; all 10,610 texts: 0 changed (results/20261201_pii_masking.md)
    texts += [r[0] for r in conn.execute("""select raw_text from rma_claim where raw_text like '%무연%' or
                                            raw_text like '%차동%' or raw_text like '%오동작%' limit 300""")]
    changed = [t for t, m in zip(texts, privacy.mask_texts(texts)) if t != m]
    assert not changed, changed[:3]   # dataset texts have no personal data


def test_fails_closed_without_model(monkeypatch, tmp_path):
    monkeypatch.setenv("RMA_MASKING", "on")
    monkeypatch.setenv("RMA_PII_MODEL", str(tmp_path))
    monkeypatch.setattr(privacy, "_ner", None)
    with pytest.raises(privacy.MaskingError):
        privacy.mask_text(CONTACT)
    assert privacy.status() == {"mode": "on", "ner": "missing"}
    # the safety net never raises
    assert privacy.safety_net("010-9876-5432")[0] == "[전화]"


Case = collections.namedtuple("Case", "rma_id raw_text")


def test_scrub_trace_masks_customer_text_fields():
    state = {"claim": {"rma_id": "RMA-1", "raw_text": SEED + CONTACT}, "cases": [Case("RMA-2", CONTACT)],
             "note": "담당 010-1111-2222", "score": 0.5}
    out = privacy.scrub_trace(state)
    dumped = repr(out)
    assert "010-9876-5432" not in dumped and "hanbit-auto" not in dumped and "010-1111-2222" not in dumped
    assert out["claim"]["rma_id"] == "RMA-1" and out["score"] == 0.5 and "PCB-BMS4H-C2" in out["claim"]["raw_text"]


def test_langsmith_tracer_uses_scrubbing_client():
    from langchain_core.tracers.langchain import LangChainTracer
    privacy.install_trace_filter()
    client = LangChainTracer().client
    assert client._hide_run_inputs({"claim": {"raw_text": "담당 010-9876-5432"}}) == {"claim": {"raw_text": "담당 [전화]"}}
    assert client._hide_run_outputs({"note": "gildong@x.co.kr"}) == {"note": "[이메일]"}
