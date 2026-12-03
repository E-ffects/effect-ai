"""LLM layer with a fake model: sentences replaced, made-up numbers rejected, outages fall back to templates."""
import pytest

from rma_agent import run_analysis
from rma_agent.agents import llm


def fake_ok(task, instruction, facts, schema):
    if task == "explanations":
        return {"items": [{"cause_code": c["cause_code"], "explanation": f"LLM 설명: {c['원인']}"} for c in facts["원인 후보"]]}
    if task == "review_note":
        return {"review_note": "LLM 검토 의견"}
    if task == "improvement":
        return {"process_action": "LLM 공정 개선안", "inspection_action": "LLM 검사 개선안"}
    return {"customer_reply": "LLM 회신 초안"}


@pytest.fixture
def llm_on(monkeypatch):
    monkeypatch.setattr(llm, "model_name", lambda: "fake:model")
    return monkeypatch


def test_sentences_from_llm(llm_on):
    llm_on.setattr(llm, "generate", fake_ok)
    out = run_analysis("RMA-08927")
    result = out["result"]
    assert out["status"] == "SUCCEEDED" and out["model_versions"]["llm"] == "fake:model" and not out["warnings"]
    assert result["cause_candidates"][0]["explanation"] == "LLM 설명: 외층 에칭 잔동"
    assert result["qa_review"]["review_note"] == "LLM 검토 의견"
    assert result["drafts"]["customer_reply"] == "LLM 회신 초안"
    process = result["drafts"]["improvement"]["process"][0]
    assert process["action"] == "LLM 공정 개선안" and process["standard_action"] != process["action"]
    assert [s["llm_used"] for s in out["trace"]] == [False, False, False, True, True, True, True]
    loop = out["trace"][4]["substeps"]
    assert [s["llm_used"] for s in loop][:2] == [False, False] and loop[3]["llm_used"]  # QA note only in the final review


def test_invented_number_rejected(llm_on):
    def fake(task, instruction, facts, schema):
        if task == "customer_reply":
            return {"customer_reply": "불량률 12.7%로 확인됐습니다."}  # 12.7 is not in the facts
        return fake_ok(task, instruction, facts, schema)
    llm_on.setattr(llm, "generate", fake)
    out = run_analysis("RMA-08927")
    assert "LLM_OUTPUT_REJECTED" in out["warnings"] and out["status"] == "SUCCEEDED"
    assert out["result"]["drafts"]["customer_reply"].startswith("A01 품질 담당자님")  # template kept
    assert out["trace"][-1]["llm_used"] is False


def test_outage_keeps_ranking(llm_on):
    llm_on.setattr(llm, "generate", fake_ok)
    baseline = run_analysis("RMA-08927")

    def broken(*args):
        raise TimeoutError("LLM down")
    llm_on.setattr(llm, "generate", broken)
    out = run_analysis("RMA-08927")
    assert out["status"] == "PARTIAL" and "LLM_UNAVAILABLE" in out["warnings"]
    ranks = lambda o: [(c["cause_code"], c["equipment_id"], c["score"]) for c in o["result"]["cause_candidates"]]
    assert ranks(out) == ranks(baseline) and out["result"]["cause_candidates"][0]["explanation"]


def test_invented_numbers():
    facts = {"근거": ["OLE-02 spray_pressure_bar -3.3σ", "ET_SHORT 검출률 1.90% (130/6,833)"]}
    assert llm.invented_numbers("압력이 3.3σ 낮고 검출률 1.90%, 6833건 중 130건", facts) == []
    assert llm.invented_numbers("검출률 2.5%", facts) == ["2.5"]


def test_invented_identifiers(monkeypatch):
    monkeypatch.setattr(llm, "_known_names", [])
    llm.set_known_names({"ENIG_NI_CORROSION": "ENIG Ni 부식(블랙패드)", "HANDLING_SCRATCH": "취급 스크래치",
                         "ROOT_CAUSE_PENDING": "원인 분석 진행 중"})
    facts = {"근거": ["RMA-06926에서 ENIG Ni 부식(블랙패드) 확정", "ENIG-01 Ni 도금액 +3.2σ", "Lot LT-01275",
                    "OLE-02 이상 없음"]}
    # codes and names from the facts, the short form of a name, an ordinary phrase: fine
    assert llm.invented_identifiers("RMA-06926과 같은 Lot LT-01275, ENIG-01 설비의 ENIG Ni 부식이 유력합니다. "
                                    "원인 분석 진행 중입니다.", facts) == []
    # "02" is in the facts (OLE-02), so the number check passes an invented ENIG-02; the code check does not
    assert llm.invented_numbers("ENIG-02에서도 확인됐습니다", facts) == []
    assert llm.invented_identifiers("ENIG-02에서도 확인됐습니다", facts) == ["ENIG-02"]
    assert llm.invented_identifiers("RMA-06925도 같습니다", facts) == ["RMA-06925"]
    # a cause the facts never mention ("최근 같은 제품에서 스크래치 사례가 있어")
    assert llm.invented_identifiers("최근 취급 스크래치 사례가 있어 함께 확인이 필요합니다", facts) == ["취급 스크래치"]
    assert llm.invented_identifiers("", facts) == []


def test_blocked_models(monkeypatch):
    for name in ("openai:gpt-6-sol", "openai:GPT-5.5-pro", "gpt-6.1-sol"):
        monkeypatch.setenv("RMA_LLM", name)
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        assert llm.model_name() is None


def test_slow_llm_costs_sentences_not_the_analysis(llm_on):
    """All LLM calls of one analysis share a time budget. Once it is used up the rest are templates: the analysis still
    finishes (PARTIAL, LLM_UNAVAILABLE) with the same ranking, instead of failing on the server time limit."""
    import time
    from rma_agent.agents import graph
    llm_on.setattr(llm, "generate", lambda *a: (_ for _ in ()).throw(RuntimeError("off")))
    plain = run_analysis("RMA-08927")
    seen = []

    def slow(task, instruction, facts, schema):
        seen.append((task, llm._call_limit.get()))
        time.sleep(1.5)
        return fake_ok(task, instruction, facts, schema)
    llm_on.setattr(llm, "generate", slow)
    llm_on.setattr(graph, "LLM_BUDGET_S", 4)  # first call fits, then less than MIN_LEFT_S (3 s) is left
    started = time.monotonic()
    out = run_analysis("RMA-08927")
    assert time.monotonic() - started < 4 + 2
    assert out["status"] == "PARTIAL" and "LLM_UNAVAILABLE" in out["warnings"]
    assert len(seen) == 1 and seen[0][1][0] <= 4 and seen[0][1][1] == 0  # waits at most what is left, no retry
    assert [c["cause_code"] for c in out["result"]["cause_candidates"]] == \
           [c["cause_code"] for c in plain["result"]["cause_candidates"]]


def test_reply_template_does_not_repeat_bulryang():
    """'납 젖음 불량' ends with 불량: the template must not say '납 젖음 불량 불량 통보'."""
    from rma_agent.agents import cs
    claim = {"customer_id": "S02", "reported_part_no": "PCB-MEM10-D1", "lot_id": "LT-01275", "reported_lot_no": "LT-01275"}
    review = {"candidate_checks": []}
    text = cs.reply_draft(None, claim, {"minor_code": "SOLD01", "minor_name": "납 젖음 불량"}, [], review)
    assert "불량 불량" not in text and "납 젖음 불량 통보 확인했습니다" in text
    assert "쇼트 불량 통보 확인했습니다" in cs.reply_draft(None, claim, {"minor_code": "ELEC02", "minor_name": "쇼트"}, [], review)
