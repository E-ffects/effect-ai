"""Each agent's own decision (agents-0.5): orchestrator route, QA verdict, manufacturing incident, cause comparison,
CS reply mode, and the messages they send each other (trace[].messages)."""
import pytest

from rma_agent import run_analysis
from rma_agent.agents import cause_analysis, cs, qa

AGENTS = {"ORCHESTRATOR", "QA", "MANUFACTURING", "CAUSE_ANALYSIS", "CS"}


@pytest.fixture(scope="module")
def example():
    return run_analysis("RMA-08927")


def test_every_agent_decides_and_talks(example):
    r = example["result"]
    assert r["analysis_plan"]["route"] in ("REQUERY", "EXISTING_LOT", "STANDARD")
    assert r["qa_review"]["verdict"]["status"] in qa.VERDICTS and r["qa_review"]["verdict"]["next_checks"]
    assert r["incident"]["status"] in ("ONGOING", "NEW", "UNKNOWN") and r["incident"]["containment"]
    assert r["drafts"]["reply_mode"] in cs.REPLY_MODES
    senders = set()
    for step in example["trace"]:
        for m in step["messages"]:
            assert set(m) == {"from", "to", "type", "content"} and m["from"] in AGENTS and m["to"] in AGENTS
            assert m["type"] in ("REQUEST", "REPORT", "DECISION") and m["from"] != m["to"]
            senders.add(m["from"])
    assert senders == AGENTS   # all five roles send something


def test_loop_is_a_conversation(example):
    """RMA-08927: QA asks manufacturing, manufacturing reports to cause analysis, cause analysis reports back to QA."""
    step5 = example["trace"][4]
    pairs = [(m["from"], m["to"], m["type"]) for m in step5["messages"]]
    assert ("QA", "MANUFACTURING", "REQUEST") in pairs and ("MANUFACTURING", "CAUSE_ANALYSIS", "REPORT") in pairs
    assert ("CAUSE_ANALYSIS", "QA", "REPORT") in pairs and ("QA", "CS", "DECISION") in pairs


def test_example_route_and_verdict(example):
    r = example["result"]
    # the lot already has QA decisions (RMA-08668), the same cause leads
    assert r["analysis_plan"]["route"] == "EXISTING_LOT" and r["qa_review"]["verdict"]["status"] == "PRIOR_DECISION"
    assert r["incident"]["status"] == "ONGOING" and r["drafts"]["reply_mode"] == "CAUSE_AREA"


def test_requery_route_for_unknown_symptom():
    r = run_analysis("RMA-07936")["result"]   # 정보 부족 접수
    assert r["analysis_plan"]["route"] == "REQUERY" and r["qa_review"]["verdict"]["status"] == "REQUERY"
    assert r["drafts"]["reply_mode"] == "REQUERY"


def cand(code, score, evidence=(), category="PROCESS"):
    return {"cause_code": code, "cause_name": code, "score": score, "cause_category": category,
            "evidence": [{"type": t} for t in evidence]}


def check(status="PARTIAL", satisfied=("같은 원인 확정 사례",), missing=("출처 확인된 반송품 시험 (결과 대기)",)):
    return {"evidence_status": status, "satisfied": list(satisfied), "missing": list(missing)}


MASTERS = {"causes": {"A": {"required_evidence": "단면 분석"}, "B": {"required_evidence": "이물 성분 분석"},
                      "NO_DEFECT_FOUND": {"required_evidence": "재현 시험"}}}


def test_close_call_holds_and_says_how_to_tell_apart():
    cands = [cand("A", 0.52, ["SIMILAR_CASE"]), cand("B", 0.47, ["SIMILAR_CASE"])]
    comp = cause_analysis.compare(MASTERS, cands)
    assert comp["close_call"] and comp["margin"] == 0.05
    v = qa.verdict(cands, [check(), check()], {"minor_code": "ELEC02"}, {"status": "NEW"}, None, comp)
    assert v["status"] == "CLOSE_CALL" and any("단면 분석" in s for s in v["next_checks"])
    assert any("이물 성분 분석" in s for s in v["next_checks"])
    assert cs.reply_mode(v) == "INVESTIGATING"


def test_possible_no_defect_asks_for_the_sample():
    cands = [cand("A", 0.7), cand("NO_DEFECT_FOUND", 0.2, category="UNDETERMINED")]
    comp = cause_analysis.compare(MASTERS, cands)
    v = qa.verdict(cands, [check(), check()], {"minor_code": "ELEC02"}, {"status": "NEW"}, None, comp)
    assert v["status"] == "POSSIBLE_NO_DEFECT" and cs.reply_mode(v) == "SAMPLE_REQUEST"
    # an ongoing incident is not a no-defect case
    v = qa.verdict(cands, [check(), check()], {"minor_code": "ELEC02"}, {"status": "ONGOING"}, None, comp)
    assert v["status"] == "AWAIT_EVIDENCE"


def test_one_neighbour_return_is_not_an_incident():
    cands = [cand("A", 0.6), cand("B", 0.5)]
    checks = [{"cause_code": "A", "satisfied": []}, {"cause_code": "B", "satisfied": []}]
    found = {"A": {"count": 0, "where": "X", "rma_ids": []}, "B": {"count": 1, "where": "X", "rma_ids": ["RMA-1"]}}
    cause_analysis.recheck(cands, found, checks)
    assert [c["cause_code"] for c in cands] == ["A", "B"]
    assert not any(e["type"] == "NEIGHBOR_RETURNS" for c in cands for e in c["evidence"])
    found["B"]["count"] = 2
    cause_analysis.recheck(cands, found, checks)
    assert cands[0]["cause_code"] == "B"


def test_sample_request_reply_names_no_cause_area():
    from rma_agent.agents.runtime import get_runtime
    rt = get_runtime()
    claim = rt.store("2026-12-31T00:00:00+09:00", "RMA-08927").claim("RMA-08927")
    review = {"candidate_checks": [check()], "verdict": {"status": "POSSIBLE_NO_DEFECT"}}
    text = cs.reply_draft(rt.masters, claim, {"minor_name": "쇼트", "minor_code": "ELEC02"}, [cand("A", 0.7)], review)
    assert "시료" in text and "조건" in text and "공정 쪽 요인" not in text


def test_no_candidate_keeps_the_lot_but_no_scope():
    """January returns: no confirmed case of the symptom yet. The lot is known; only the shared scope is not."""
    from rma_agent.agents import manufacturing
    out = manufacturing.incident({}, None, {}, {"lot_id": "LT-00001"}, [])
    assert out["status"] == "UNKNOWN" and "원인 후보가 없어" in out["basis"] and "LT-00001" in out["containment"]
