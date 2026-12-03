"""Lookups the chat panel can run for an RMA question that the analysis result does not answer.

    same_lot       other returns from this return's lot
    linked_lots    returns from other lots that shared the leading cause's machine (+-2 days) or material lot
    customer       this customer's returns with the same symptom in the last 90 days
    cause_history  corrective actions on the leading cause and how often it came back since

All lookups go through AsOfStore at the screen's date, never before the analysis time (chat._lookup_as_of): a QA decision or
corrective action registered after the analysis is seen. "이 원인" is the QA-adopted cause once there is one. CS never gets lot / machine / cause
lookups. Each returns {"facts": {...}, "evidence": [{"type": "RMA", "rma_id", "label"}]} for the chat answer.
Which lookup to run: pick() = one small LLM call (pick_llm), keywords (pick_rule) when the LLM is off or fails;
scripts/exp_chat_tools.py compares the two.
"""
from collections import Counter
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel

from . import llm, manufacturing

TOOLS = {
    "same_lot": "같은 Lot의 다른 반품",
    "linked_lots": "같은 설비(원인 공정 ±2일)나 같은 자재 Lot으로 연결된 다른 Lot의 반품",
    "customer": "같은 고객이 최근 90일에 보낸 같은 증상 반품",
    "cause_history": "이 원인(품질관리자 채택 원인, 없으면 1순위)의 과거 대책(시행일·내용)과 그 뒤 같은 원인 반품",
}
CS_TOOLS = set()  # CS: lot, machine and cause details are not shown (Spring filters the same)
LIMIT = 5
CUSTOMER_DAYS = 90

# keyword rules, checked in order (the first match wins)
RULES = [
    ("linked_lots", ("같은 설비", "같은 장비", "같은 자재", "인접 lot", "인접 로트", "주변 lot", "다른 lot", "다른 로트",
                     "비슷한 시기", "같이 생산", "같은 시기")),
    ("same_lot", ("같은 lot", "같은 로트", "이 lot", "이 로트", "동일 lot", "동일 로트", "같은 생산")),
    ("customer", ("이 고객", "같은 고객", "고객사", "이 업체", "그 고객", "또 보냈", "또 반품", "자주 반품")),
    ("cause_history", ("전에 어떻게", "과거 대책", "이전 대책", "예전에", "조치했", "대책 효과", "효과 있었", "효과가 있었",
                       "그때 대책", "대책 이력", "조치 이력")),
]


def pick_rule(message):
    text = message.lower()
    for tool, words in RULES:
        if any(w in text for w in words):
            return tool
    return None


class _Pick(BaseModel):
    tool: Literal["none", "same_lot", "linked_lots", "customer", "cause_history"]


PICK = """품질 담당자가 RMA 상세 화면에서 한 질문이다. 답하려면 아래 조회 중 무엇이 필요한지 하나 고른다.
- same_lot: 이 반품과 같은 Lot(생산 묶음, LT 번호)에서 나온 다른 반품
- linked_lots: 같은 설비에서 비슷한 시기에 생산됐거나 같은 자재 Lot을 쓴 다른 Lot의 반품
- customer: 같은 고객이 최근 보낸 같은 증상 반품
- cause_history: 1순위 원인에 대해 과거에 한 대책(재발 방지 조치, 공급사 개선 요청 포함)과 시행일, 그 뒤 결과
- none: 이 반품의 분석 결과(원인 후보·근거·재발 판정·회신·처리방안)만으로 답할 수 있거나 조회가 필요 없음"""


def pick(message, outcome=None):
    """The lookup this question needs, or None. The LLM picks (92.5% vs 72.5% for keywords on 40 questions,
    results/20261201_chat_tools_v6.md); keywords only when the LLM is off or fails."""
    rule = pick_rule(message)
    if llm.model_name() is None or rule in ("same_lot", "linked_lots"):
        # "같은 Lot", "같은 설비" name the lookup outright: the LLM picked "none" for "같은 Lot 번호로 들어온 건 몇 건이야?"
        # 1 time in 4 and the answer became "이 접수 1건" (50 on the lot; scripts/eval_chat.py, 2026-12-03)
        return rule
    outcome = outcome or llm.Outcome()
    tool = pick_llm(message, outcome)
    return pick_rule(message) if tool is None and outcome.failed else tool


def pick_llm(message, outcome=None):
    """One small LLM call. None when no lookup is needed, the LLM is off or it fails."""
    result = llm.write("chat_tool", PICK, {"질문": message}, _Pick, lambda r: [], outcome or llm.Outcome())
    tool = (result or {}).get("tool")
    return tool if tool in TOOLS else None


def _names(rt):
    symptoms, causes = rt.masters["symptoms"], rt.masters["causes"]
    return (lambda code: symptoms.get(code, {}).get("minor_name", code),
            lambda code: causes.get(code, {}).get("cause_name", code))


def _case_line(rt, store, row, symptom_name, cause_name, decided=None):
    case = store.library.get(row["rma_id"], store.as_of)
    code = case.cause_code if case else (decided or {}).get(row["rma_id"])
    out = {"RMA": row["rma_id"], "접수일": row["opened_at"][:10], "증상": symptom_name(row.get("intake_label"))}
    out["확정 원인"] = cause_name(code) if code else "아직 원인 판정 전"
    return out


def _lines(rt, store, rows, title, extra=None, label=None, lots=None):
    """lots: also count the QA cause decisions on these lots. The 5 latest returns alone are often all still open, and
    the answer then read as if nothing on the lot was decided while 30 were (production, RMA-09466, 2026-12-03)."""
    symptom_name, cause_name = _names(rt)
    rows = sorted(rows, key=lambda r: r["opened_at"], reverse=True)
    decisions = store.applied_causes(lots) if lots else []
    decided = {d["rma_id"]: d["cause_code"] for d in decisions}
    items = [_case_line(rt, store, r, symptom_name, cause_name, decided) for r in rows[:LIMIT]]
    facts = {"조회": title, "건수": f"{len(rows)}건", **(extra or {})}
    if label:
        facts["그중 같은 증상"] = f"{sum(r.get('intake_label') == label for r in rows)}건 ({symptom_name(label)})"
    if lots:
        by_cause = Counter(decided.values())
        facts["그중 QA 원인 판정"] = f"{len(decided)}건"
        if by_cause:
            facts["판정 원인별"] = [{"원인": cause_name(c), "건수": f"{n}건"} for c, n in by_cause.most_common(3)]
    facts["최근 반품"] = items
    evidence = [{"type": "RMA", "rma_id": i["RMA"], "label": f"{i['RMA']} ({i['접수일']}, {i['확정 원인']})"} for i in items]
    return {"facts": facts, "evidence": evidence}


ADOPTED = ("APPROVED", "CONFIRMED")   # Spring cause_decision.approval_status that adopts a cause (REJECTED does not)


def leading_cause(rt, result=None, decision=None):
    """"이 원인": the cause QA adopted (Spring cause_decision, APPROVED / CONFIRMED) once there is one, else the
    analysis' 1st candidate. The 1st candidate was used even after QA adopted another one (BUG-15, 2026-12-03)."""
    decision = decision or {}
    code = decision.get("adopted_cause_code")
    if code and decision.get("approval_status") in ADOPTED:
        for c in (result or {}).get("cause_candidates") or []:
            if c.get("cause_code") == code:
                return {**c, "adopted": True}
        return {"cause_code": code, "cause_name": rt.masters["causes"].get(code, {}).get("cause_name", code), "adopted": True}
    return ((result or {}).get("cause_candidates") or [None])[0] or {}


def run(tool, rt, rma_id, as_of, result=None, decision=None):
    """Run one lookup for the RMA on screen. as_of: the analysis time or later (chat.py passes the screen's date, so QA
    decisions and corrective actions registered after the analysis are seen). result: the analysis result; decision:
    Spring's cause_decision (the adopted cause is the leading cause)."""
    store = rt.store(as_of, rma_id)
    claim = store.claim(rma_id)
    top = leading_cause(rt, result, decision)
    if tool == "same_lot":
        lot = claim.get("lot_id")
        if not lot:
            return {"facts": {"조회": TOOLS[tool], "결과": "이 반품의 Lot을 알 수 없어 조회하지 못했어요"}, "evidence": []}
        return _lines(rt, store, store.lot_returns([lot]), f"Lot {lot}의 다른 반품", label=claim.get("intake_label"),
                      lots=[lot])
    if tool == "linked_lots":
        if not top.get("cause_code") or not claim.get("lot_id"):
            return {"facts": {"조회": TOOLS[tool], "결과": "1순위 원인이나 Lot이 없어 연결된 Lot을 찾지 못했어요"}, "evidence": []}
        lot_trace = manufacturing.trace(rt.masters, store, rt.baseline, claim)
        lots, where, _ = manufacturing.shared_scope(rt.masters, store, lot_trace, top["cause_code"])
        if not lots:
            return {"facts": {"조회": TOOLS[tool], "결과": f"{top.get('cause_name')} 기준으로 설비·자재를 공유한 다른 Lot이 없어요"},
                    "evidence": []}
        return _lines(rt, store, store.lot_returns(lots), f"{top.get('cause_name')} 기준 {where}로 연결된 Lot의 반품",
                      {"연결된 Lot 수": f"{len(lots)}개"}, label=claim.get("intake_label"), lots=lots)
    if tool == "customer":
        until = claim["opened_at"]
        since = (datetime.fromisoformat(until) - timedelta(days=CUSTOMER_DAYS)).isoformat()
        rows = store.recent_same_symptom(claim["customer_id"], claim.get("intake_label"), since, until)
        for r in rows:
            r["intake_label"] = claim.get("intake_label")
        return _lines(rt, store, rows, f"고객 {claim['customer_id']}의 최근 {CUSTOMER_DAYS}일 같은 증상 반품")
    if tool == "cause_history":
        code = top.get("cause_code")
        if not code:
            return {"facts": {"조회": TOOLS[tool], "결과": "1순위 원인이 없어 대책 이력을 찾지 못했어요"}, "evidence": []}
        actions = store.occurrence_actions(code)
        cases = [c for c in store.past_cases() if c.cause_code == code]
        facts = {"조회": f"{top.get('cause_name')}의 과거 대책과 결과",
                 "기준 원인": f"{top.get('cause_name')} ({'품질관리자 채택 원인' if top.get('adopted') else 'AI 1순위 후보'})",
                 "대책": [
            {"대책": a["corrective_action_id"], "내용": a["description"], "시행일": (a["implemented_at"] or "시행 전")[:10]}
            for a in actions[-LIMIT:]]}
        if not actions:
            facts["대책"] = "이 시점까지 이 원인에 등록된 대책 없음"
        last = max((a["implemented_at"] for a in actions if a["implemented_at"]), default=None)
        facts["같은 원인 확정 반품"] = f"{len(cases)}건"
        if last:
            after = [c for c in cases if c.opened_at > last]
            facts["마지막 대책 시행 뒤 같은 원인으로 확정된 반품"] = f"{len(after)}건 (시행일 {last[:10]})"
        return {"facts": facts, "evidence": []}
    raise ValueError(tool)
