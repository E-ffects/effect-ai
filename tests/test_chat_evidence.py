"""Chat evidence list: one entry per return (BUG-18, RMA-10618 shown twice, 2026-12-03). No real LLM: llm.generate is faked."""
from datetime import date

import pytest

from rma_agent import chat
from rma_agent.agents import chat_agent, llm
from rma_agent.agents.chat import EVIDENCE_LIMIT, _dedupe_evidence
from rma_agent.agents.runtime import get_runtime

from test_chat import rma_context

TODAY = "2026-12-03"
# The frontend's suggested question (AgentPanel.vue rma_explain): "1·2순위" counts as a count word, so the planner runs
EXPLAIN = "RMA-08927의 증상, 1·2순위 원인 후보와 공정·설비·Lot 핵심 근거, 재발 여부 및 QA 승인 상태를 상세히 설명해 줘."


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []

    def install(plan):
        def fake(task, instruction, facts, schema):
            calls.append(task)
            if task == "chat_plan":
                return plan
            if task == "chat_tool":
                return {"tool": "none"}
            return {"answer": "RMA-08927의 원인 후보와 근거입니다.", "in_scope": True}
        monkeypatch.setattr(llm, "model_name", lambda: "fake:model")
        monkeypatch.setattr(llm, "generate", fake)
        return calls
    return install


def test_same_rma_is_kept_once_with_the_richer_label_in_first_position():
    items = [{"type": "RMA", "rma_id": "RMA-10618", "label": "RMA-10618 (2026-12-03 접수)"},
             {"type": "CAUSE_CANDIDATE", "rma_id": "RMA-10618", "label": "1순위 외층 에칭 잔동 (OLE-02)"},
             {"type": "RMA", "rma_id": "RMA-10618", "label": "RMA-10618 (2026-12-03, 쇼트, 아직 원인 판정 전)"},
             {"type": "SIMILAR_CASE", "rma_id": "RMA-07436", "label": "RMA-07436 (2025-03-02, 디스미어 부족)"},
             {"type": "SIMILAR_CASE", "rma_id": "RMA-10618", "label": "RMA-10618 (2026-12-03)"}]
    out = _dedupe_evidence(items)
    assert [e["rma_id"] for e in out] == ["RMA-10618", "RMA-10618", "RMA-07436"]
    assert out[0]["type"] == "RMA" and out[0]["label"] == "RMA-10618 (2026-12-03, 쇼트, 아직 원인 판정 전)"
    assert out[1]["type"] == "CAUSE_CANDIDATE"   # the screen's own candidate is not a second copy of the return
    assert items[0]["label"] == "RMA-10618 (2026-12-03 접수)"   # the input is not changed


def test_screen_evidence_and_knowledge_drop_only_exact_repeats():
    items = [{"type": "CAUSE_CANDIDATE", "rma_id": "RMA-1", "label": "1순위 A"},
             {"type": "CAUSE_CANDIDATE", "rma_id": "RMA-1", "label": "2순위 B"},
             {"type": "KNOWLEDGE", "rma_id": None, "label": "원인 기준: A"},
             {"type": "KNOWLEDGE", "rma_id": None, "label": "원인 기준: A"},
             {"type": "LOT", "rma_id": "RMA-1", "label": "영향 후보 LT-1"}]
    assert [e["label"] for e in _dedupe_evidence(items)] == ["1순위 A", "2순위 B", "원인 기준: A", "영향 후보 LT-1"]
    many = [{"type": "RMA", "rma_id": f"RMA-{i}", "label": str(i)} for i in range(EVIDENCE_LIMIT + 3)]
    assert len(_dedupe_evidence(many)) == EVIDENCE_LIMIT


def test_planner_asking_again_for_the_named_rma_is_skipped(fake_llm):
    calls = fake_llm({"calls": [{"tool": "rma_info", "rma_id": "RMA-07436"}], "more": False})
    out = chat_agent.plan_and_run("RMA-07436 순위 알려줘", [], "RMA 상세 RMA-07436", {}, "QUALITY",
                                  date.fromisoformat(TODAY), get_runtime(), deadline=float("inf"))
    assert "chat_plan" in calls
    assert [e["rma_id"] for e in out["evidence"]] == ["RMA-07436"] and out["tools"] == ["rma_info"]


def test_suggested_question_shows_the_return_once(fake_llm):
    """The production case: the number in the question is looked up, then the planner asks for it again."""
    fake_llm({"calls": [{"tool": "rma_info", "rma_id": "RMA-08927"}], "more": False})
    out = chat({"thread_id": "t-1", "audience": "QUALITY", "scope": {"type": "RMA", "id": "RMA-08927"}, "message": EXPLAIN,
                "history": [], "context": rma_context(), "page": "/rmas/RMA-08927/case", "today": TODAY})
    ids = [e["rma_id"] for e in out["evidence"] if e["type"] in ("RMA", "SIMILAR_CASE")]
    assert ids.count("RMA-08927") == 1, out["evidence"]
    assert len(ids) == len(set(ids))
