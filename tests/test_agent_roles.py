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
            assert {"id", "from", "to", "type", "content"} <= set(m) <= {"id", "from", "to", "type", "content", "data", "reply_to"}
            assert m["from"] in AGENTS and m["to"] in AGENTS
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
    r = run_analysis("RMA-08972")["result"]   # 분류 불가 접수 (냄새, 라벨 훼손), QA 재분류 없음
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



def test_requests_are_answered_by_their_receiver(example):
    """agents-0.6: a message is a handoff. The re-review chain on RMA-08927: QA asks manufacturing (with the causes to
    look at), manufacturing answers that request with its counts, cause analysis re-ranks from what manufacturing sent
    and answers it, QA sends its verdict to CS, CS answers with its reply mode."""
    msgs = {m["id"]: m for t in example["trace"] for m in t["messages"]}
    assert sorted(msgs) == list(range(1, len(msgs) + 1))            # run-wide ids, no gaps
    ask = next(m for m in msgs.values() if m["from"] == "QA" and m["to"] == "MANUFACTURING" and m["type"] == "REQUEST"
               and m.get("data", {}).get("investigation"))
    report = next(m for m in msgs.values() if m.get("reply_to") == ask["id"])
    assert report["from"] == "MANUFACTURING" and report["to"] == "CAUSE_ANALYSIS" and "neighbors" in report["data"]
    rerank = next(m for m in msgs.values() if m.get("reply_to") == report["id"])
    assert rerank["from"] == "CAUSE_ANALYSIS" and rerank["to"] == "QA" and rerank["data"]["order"]
    verdict = next(m for m in msgs.values() if m["from"] == "QA" and m["to"] == "CS" and m["type"] == "DECISION")
    assert verdict["data"]["verdict"]["status"] == example["result"]["qa_review"]["verdict"]["status"]
    cs_answer = next(m for m in msgs.values() if m.get("reply_to") == verdict["id"])
    assert cs_answer["from"] == "CS" and cs_answer["data"]["reply_mode"] == example["result"]["drafts"]["reply_mode"]
    # every request from the orchestrator is answered
    for m in msgs.values():
        if m["from"] == "ORCHESTRATOR" and m["type"] == "REQUEST":
            assert any(x.get("reply_to") == m["id"] for x in msgs.values()), m["content"]


def test_orchestration_summary(example):
    o = example["result"]["orchestration"]
    assert o["route"] == "EXISTING_LOT" and o["parallel"] == [["QA", "MANUFACTURING"]]
    assert [s["agent"] for s in o["path"]] == ["ORCHESTRATOR", "QA", "MANUFACTURING", "CAUSE_ANALYSIS", "QA",
                                               "MANUFACTURING", "CS"]
    assert o["path"][4]["substeps"] == ["QA", "MANUFACTURING", "CAUSE_ANALYSIS", "QA"]
    assert o["loop"]["ran"] and o["loop"]["reason"] and o["failed"] == [] and o["requests"] == o["answered"]


def test_every_request_is_answered_without_the_loop():
    """RMA-07208 (no re-review loop): QA asks manufacturing about the incident during its review; manufacturing answers."""
    o = run_analysis("RMA-07208")["result"]["orchestration"]
    assert not o["loop"]["ran"] and o["requests"] == o["answered"]


def test_requery_route_changes_the_flow():
    """The orchestrator's route changes what runs: no re-review loop and no improvement step on the re-query route."""
    out = run_analysis("RMA-08972")
    o, r = out["result"]["orchestration"], out["result"]
    assert o["route"] == "REQUERY" and o["skipped"] == ["MANUFACTURING:개선안"] and not o["loop"]["ran"]
    assert r["improvement"] == {"process": [], "inspection": []} if "improvement" in r else True
    assert r["drafts"]["improvement"] == {"process": [], "inspection": []} and "개선안 생략" in out["trace"][5]["action"]


def test_one_agent_failing_does_not_stop_the_analysis(monkeypatch):
    """Agent-level isolation: the improvement step fails, the rest of the analysis is still returned (PARTIAL)."""
    from rma_agent.agents import manufacturing

    def boom(*a, **k):
        raise RuntimeError("standard action table unreadable")
    monkeypatch.setattr(manufacturing, "improvement", boom)
    out = run_analysis("RMA-08927")
    assert out["status"] == "PARTIAL" and "AGENT_FAILED" in out["warnings"]
    assert out["result"]["orchestration"]["failed"] == ["MANUFACTURING"]
    assert out["trace"][5]["failed"].startswith("RuntimeError") and out["result"]["cause_candidates"]
    assert out["result"]["drafts"]["customer_reply"] and out["result"]["drafts"]["improvement"]["process"] == []


def test_reclassified_intake_is_analysed_with_the_qa_label():
    """RMA-07936: intake INSUFFICIENT_INFO, QA reclassified it as APPR03 before the analysis started. The analysis uses
    QA's label (as the screen shows it), not the intake one; triage stays on the intake classification."""
    from rma_agent.agents.graph import triage
    r = run_analysis("RMA-07936")["result"]
    assert r["classification"]["minor_code"] == "APPR03" and r["analysis_plan"]["route"] != "REQUERY"
    assert triage("RMA-07936")["provisional"] is True


def test_qa_reclassification_after_analysis_is_used_on_reanalysis(tmp_path, monkeypatch):
    """FR-06 (effect-ai#54): QA changes the subcategory after the first analysis (ELEC02 쇼트 → ELEC01 오픈) and asks for
    a re-analysis. Spring writes symptom_assessment.primary_label·reclassified_at and sends as_of = now; no new request
    field. The first analysis time keeps the old label; the re-analysis uses the new one and the trace says so."""
    import shutil
    import sqlite3
    from rma_agent.agents import runtime
    from rma_agent.asof import analysis_start
    db = tmp_path / "reclass.sqlite"
    shutil.copyfile(runtime.get_runtime().conn.execute("pragma database_list").fetchone()[2], db)
    conn = sqlite3.connect(db)
    start = analysis_start(conn, "RMA-08927")
    later = start[:10] + "T23:59:59" + start[19:]
    conn.execute("""update symptom_assessment set primary_label='ELEC01', reclassified_at=?
                    where rma_item_id in (select rma_item_id from rma_item where rma_id='RMA-08927')""", (later,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(runtime, "_runtime", runtime.Runtime(db))

    first = run_analysis("RMA-08927")
    assert first["result"]["classification"]["minor_code"] == "ELEC02"
    assert "QA 재분류" not in first["trace"][0]["action"]

    again = run_analysis("RMA-08927", as_of=later)
    r = again["result"]
    assert r["classification"]["minor_code"] == "ELEC01" and r["classification"]["minor_name"] == "오픈(단선)"
    assert r["similar_cases"] and all(c["minor_code"] == "ELEC01" for c in r["similar_cases"])
    assert "QA 재분류(ELEC02 → ELEC01)" in again["trace"][0]["action"]


def test_manufacturing_answers_the_incident_question_without_the_loop():
    """No re-review loop: QA asks whether this is an ongoing incident and decides after manufacturing answers.
    The request carries no answer; manufacturing's reply is the judgement QA's verdict uses."""
    out = run_analysis("RMA-08972")
    step = out["trace"][4]
    assert [s["agent"] for s in step["substeps"]] == ["QA", "MANUFACTURING", "QA"]
    msgs = {m["id"]: m for m in step["messages"]}
    ask = next(m for m in msgs.values() if m["type"] == "REQUEST" and m["to"] == "MANUFACTURING")
    answer = next(m for m in msgs.values() if m.get("reply_to") == ask["id"])
    assert answer["from"] == "MANUFACTURING" and answer["to"] == "QA"
    assert answer["data"]["incident"] == out["result"]["incident"]["status"]
    assert "새 사건" not in ask["content"] and "진행 중 사건:" not in ask["content"]
    assert ask["id"] < answer["id"] < max(m["id"] for m in msgs.values() if m["from"] == "QA" and m["type"] == "DECISION")
    assert not out["result"]["orchestration"]["loop"]["ran"]
