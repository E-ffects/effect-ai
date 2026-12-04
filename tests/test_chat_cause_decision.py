"""Chat lookups after QA decided the cause (BUG-15, RMA-10619 2026-12-03): the adopted cause is "이 원인", the action
history comes from registered corrective actions, and what was registered after the analysis is seen up to the screen's
date. No real LLM: llm.generate is faked."""
from datetime import date

import pytest

from rma_agent import chat
from rma_agent.agents import chat as chat_module
from rma_agent.agents import chat_tools, llm
from rma_agent.agents.runtime import get_runtime

from test_chat import SAMPLE, rma_context

AS_OF = SAMPLE["analysis"]["as_of"]          # 2026-11-20T12:41:37+09:00 (RMA-08927)
TODAY = "2026-12-03"
LATE_ACTION = "CA-000051"                    # 외층 에칭 잔동 대책, selected 2026-11-21: after the analysis, before TODAY
QUESTION = "이 고객사의 최근 같은 증상 반품이랑 이 원인의 대책 이력 알려줘"


def decided(code, status="APPROVED"):
    ctx = rma_context()
    ctx["analysis"]["cause_decision"] = {"approval_status": status, "adopted_cause_code": code}
    return ctx


def ask(message, context, today=TODAY):
    request = {"thread_id": "t-1", "audience": "QUALITY", "scope": {"type": "RMA", "id": "RMA-08927"},
               "message": message, "history": [], "context": context, "page": "/rmas/RMA-08927/case"}
    if today:
        request["today"] = today
    return chat(request)


@pytest.fixture
def fake_llm(monkeypatch):
    seen = {}

    def fake(task, instruction, facts, schema):
        if task == "chat_tool":
            return {"tool": "customer"}
        if task == "chat_plan":
            return {"calls": [], "more": False}
        seen.update(facts)
        seen["instruction"] = instruction
        return {"answer": "같은 증상 반품과 대책 이력입니다.", "in_scope": True}
    monkeypatch.setattr(llm, "model_name", lambda: "fake:model")
    monkeypatch.setattr(llm, "generate", fake)
    return seen


def action_ids(facts):
    return [a["대책"] for a in facts["대책"]] if isinstance(facts["대책"], list) else []


def test_actions_after_the_analysis_are_seen_up_to_the_screen_date():
    rt, result = get_runtime(), SAMPLE["analysis"]["result"]
    at_analysis = chat_tools.run("cause_history", rt, "RMA-08927", AS_OF, result)["facts"]
    on_screen = chat_tools.run("cause_history", rt, "RMA-08927",
                               chat_module._lookup_as_of({"as_of": AS_OF}, date.fromisoformat(TODAY)), result)["facts"]
    assert LATE_ACTION not in action_ids(at_analysis)
    assert LATE_ACTION in action_ids(on_screen)


def test_lookup_time_never_goes_before_the_analysis():
    assert chat_module._lookup_as_of({"as_of": AS_OF}, date(2025, 12, 31)) == AS_OF
    assert chat_module._lookup_as_of({"as_of": AS_OF}, None) == AS_OF
    assert chat_module._lookup_as_of({"as_of": AS_OF}, date(2026, 12, 3)) == "2026-12-03T23:59:59+09:00"


@pytest.mark.parametrize("status, expected", [("APPROVED", "공정 이물 혼입"), ("CONFIRMED", "공정 이물 혼입"),
                                              ("REJECTED", "외층 에칭 잔동")])
def test_this_cause_is_the_adopted_one(status, expected):
    """QA adopted the 2nd candidate: "이 원인의 대책" is that cause, not the AI's 1st candidate. A rejection adopts none."""
    facts = chat_tools.run("cause_history", get_runtime(), "RMA-08927", AS_OF, SAMPLE["analysis"]["result"],
                           {"approval_status": status, "adopted_cause_code": "FOREIGN_MATERIAL"})["facts"]
    assert facts["조회"].startswith(expected)
    assert ("품질관리자 채택 원인" in facts["기준 원인"]) == (status != "REJECTED")


def test_adopted_cause_outside_the_candidates_uses_the_master_name():
    top = chat_tools.leading_cause(get_runtime(), SAMPLE["analysis"]["result"],
                                   {"approval_status": "APPROVED", "adopted_cause_code": "LAM_REGISTRATION"})
    assert top["cause_code"] == "LAM_REGISTRATION" and top["cause_name"] != "LAM_REGISTRATION" and top["adopted"]


def test_two_part_question_also_looks_up_the_registered_actions(fake_llm):
    """The BUG-15 question: the customer lookup runs and the action history comes from corrective_action (the adopted
    cause, up to the screen date), not from the analysis' draft improvements."""
    out = ask(QUESTION, decided("OL_ETCH_RESIDUE"))
    data = fake_llm["데이터"]
    assert out["intent"] == "LOOKUP_CUSTOMER" and data["추가 조회"]["조회"].startswith("고객 ")
    history = data["대책 이력 조회"]
    assert "품질관리자 채택 원인" in history["기준 원인"] and LATE_ACTION in action_ids(history)
    assert "개선안" not in data and "개선안 초안(미등록)" in data   # drafts are labelled as unregistered proposals
    assert "개선안 초안(미등록)" in fake_llm["instruction"] and "원인 판정 전" in fake_llm["instruction"]


def test_template_answer_has_the_action_history_without_llm():
    out = ask(QUESTION, decided("OL_ETCH_RESIDUE"))
    assert out["status"] == "FALLBACK" and out["intent"] == "LOOKUP_CUSTOMER"
    assert "외층 에칭 잔동의 과거 대책과 결과" in out["answer"]


def test_without_a_screen_date_the_lookup_stays_at_the_analysis_time(fake_llm):
    ask(QUESTION, decided("OL_ETCH_RESIDUE"), today=None)
    assert LATE_ACTION not in action_ids(fake_llm["데이터"]["대책 이력 조회"])


# #57 (RMA-10619, 2026-12-04): "최근" ran the planner next to the screen's lookup. Its rma_info said "아직 원인 판정 전"
# for an approved cause and its rows led the evidence, while the answer was written from the lookup's returns.
@pytest.fixture
def planning_llm(monkeypatch):
    seen = {"plans": 0}

    def fake(task, instruction, facts, schema):
        if task == "chat_tool":
            return {"tool": "customer"}
        if task == "chat_plan":
            seen["plans"] += 1
            return {"calls": [{"tool": "rma_info", "rma_id": "RMA-08927"}], "more": False}
        seen.update(facts)
        return {"answer": "같은 증상 반품과 대책 이력입니다.", "in_scope": True}
    monkeypatch.setattr(llm, "model_name", lambda: "fake:model")
    monkeypatch.setattr(llm, "generate", fake)
    return seen


def test_screen_lookup_answer_runs_no_planner_and_its_returns_are_the_evidence(planning_llm):
    out = ask(QUESTION, decided("OL_ETCH_RESIDUE"))
    assert planning_llm["plans"] == 0 and "데이터 조회" not in planning_llm["데이터"]
    assert out["intent"] == "LOOKUP_CUSTOMER"
    assert not any("원인 판정 전" in (e.get("label") or "") for e in out["evidence"])
    lookup = chat_module._lookup(QUESTION, "RMA-08927", decided("OL_ETCH_RESIDUE")["analysis"], None,
                                 date.fromisoformat(TODAY))
    shown = [e["rma_id"] for e in out["evidence"]]
    assert shown[:len(lookup["evidence"])] == [e["rma_id"] for e in lookup["evidence"]]


def test_count_question_still_plans_and_the_screen_rma_shows_the_approved_cause(planning_llm):
    out = ask("이 고객사 최근 반품 몇 건이야?", decided("OL_ETCH_RESIDUE"))
    assert planning_llm["plans"] == 1
    info = [f for f in planning_llm["데이터"]["데이터 조회"] if f.get("RMA") == "RMA-08927"][0]
    assert info["QA 판정 원인"] == "외층 에칭 잔동"
    assert not any("원인 판정 전" in (e.get("label") or "") for e in out["evidence"])


@pytest.mark.parametrize("status, approved", [("APPROVED", True), ("CONFIRMED", True), ("REJECTED", False)])
def test_rma_info_uses_the_screen_cause_decision(status, approved):
    from rma_agent.agents import chat_agent
    out = chat_agent.rma_info("RMA-08927", get_runtime(), date.fromisoformat(TODAY), False,
                              {"approval_status": status, "adopted_cause_code": "FOREIGN_MATERIAL"})
    # the screen's approval wins over the ledger; a rejection adopts nothing and the ledger's QA cause stays
    assert (out["facts"]["QA 판정 원인"] == "공정 이물 혼입") == approved
    assert ("공정 이물 혼입" in out["evidence"][0]["label"]) == approved
