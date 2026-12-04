"""B-flow analysis graph (LangGraph) and the run_analysis entry point used by FastAPI.

    START -> orchestrator -> qa_triage ─┐
                          -> mfg_trace ─┴-> cause_analysis -> qa_review -> mfg_improvement -> cs_reply -> END

qa_triage and mfg_trace do not depend on each other and run in parallel.
Each agent makes its own decision (rules), sends messages to the others (trace[].messages) and the LLM only writes
sentences:
  ORCHESTRATOR    route of the analysis (plan): re-query / existing lot decision / standard
  QA              analysis level, evidence check, re-review request, and the verdict (qa.verdict): confirmable,
                  prior decision, possible no-defect-found, close call, awaiting evidence
  MANUFACTURING   lot trace, ongoing incident or not (manufacturing.incident) and containment, improvement
  CAUSE_ANALYSIS  ranking, rank 1 against rank 2 (cause_analysis.compare), re-rank after the investigation
  CS              classification, reply that follows QA's verdict (cs.reply_mode), customer history
The step order is fixed; ranking and evidence checks are rules. Sentences (explanations, review note, improvement,
reply) are written by the LLM (agents/llm.py) and fall back to templates when it is off or fails.

LangSmith: set LANGSMITH_API_KEY (and LANGSMITH_PROJECT). The graph and every tool call are then traced, and
the root run id is returned as langsmith_run_id.
"""
import itertools
import logging
import operator
import os
import threading
import time
import uuid
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from . import cause_analysis, cs, llm, manufacturing, qa
from .runtime import get_runtime
from .. import privacy, ranker, similar_rank
from ..asof import analysis_start
from ..domain_profile import get_profile
from ..errors import AsOfInvalid, ClaimNotFound, InvalidInput, ServiceUnavailable, check_as_of

log = logging.getLogger(__name__)
PROMPT_VERSION = "agents-0.6.1"
RULES_VERSION = get_profile()["rules_version"]
STEPS_TOTAL = 7   # the re-review loop is recorded inside step 5 (trace[4].substeps), so the screen keeps 7 steps
# All LLM calls of one analysis share this many seconds (server limit 60 s, mode B): a slow LLM turns the rest of the
# sentences into templates (PARTIAL, LLM_UNAVAILABLE) instead of losing the whole analysis to ANALYSIS_TIMEOUT.
LLM_BUDGET_S = 50


def rules_version():
    return get_profile()["rules_version"]


class AnalysisState(TypedDict, total=False):
    rma_id: str
    as_of: str
    mode: str
    top_k: int
    claim: dict
    classification: dict
    triage: dict
    lot_trace: dict
    candidates: list
    similar: list
    escapes: list
    qa_review: dict
    recurrence: dict
    existing_issue: dict | None
    candidate_lots: dict
    improvement: dict
    customer_reply: str
    service_action: dict | None
    recheck_requested: bool
    incident_requested: bool
    rechecked: bool
    neighbors: dict
    recheck_note: str
    plan: dict            # orchestrator: route of this analysis
    comparison: dict | None   # cause analysis: rank 1 against rank 2
    incident: dict        # manufacturing: ongoing incident or not, containment
    reply_mode: str       # CS: how the reply answers QA's verdict
    mailbox: Annotated[list, operator.add]   # every message sent so far; agents read theirs (_inbox)
    failed: Annotated[list, operator.add]    # agents that failed and were replaced by their defaults
    subtrace: Annotated[list, operator.add]   # re-review loop records, folded into step 5
    trace: Annotated[list, operator.add]
    warnings: Annotated[list, operator.add]


def _msg(to, kind, content, data=None, reply_to=None):
    """A message from one agent to another (trace[].messages). kind: REQUEST, REPORT, DECISION.
    data: what the receiver acts on (it reads its inbox, not only the shared state); reply_to: the id of the request
    this answers. The wrapper adds `from` and a run-wide `id` (order of sending)."""
    m = {"to": to, "type": kind, "content": content}
    if data is not None:
        m["data"] = data
    if reply_to is not None:
        m["reply_to"] = reply_to
    return m


def _inbox(state, agent, kind=None, frm=None):
    """Messages sent to this agent so far (oldest first), optionally of one type or from one agent."""
    return [m for m in state.get("mailbox", []) if m["to"] == agent and (kind is None or m["type"] == kind)
            and (frm is None or m["from"] == frm)]


def _last(state, agent, kind=None, frm=None):
    box = _inbox(state, agent, kind, frm)
    return box[-1] if box else None


ROUTES = {"REQUERY": "고객 재질의 경로", "EXISTING_LOT": "기존 판정 확인 경로", "STANDARD": "표준 분석 경로"}
INCIDENT_NAMES = {"ONGOING": "진행 중 사건", "NEW": "새 사건", "UNKNOWN": "판단 보류"}
RECURRENCE_NAMES = {"RECURRENCE": "재발", "PRE_ACTION_PRODUCT": "조치 전 생산품", "PENDING_CAUSE_REVIEW": "원인 재검토",
                    "NOT_APPLICABLE": "대상 아님"}
AGENT_NAMES = {"ORCHESTRATOR": "총괄", "QA": "QA", "MANUFACTURING": "제조", "CAUSE_ANALYSIS": "원인분석", "CS": "CS"}


def plan(store, claim, classification):
    """The orchestrator's own decision: which route this return takes, and what it changes in the flow.
    REQUERY       intake symptom unknown: cause candidates are for reference only, no re-review loop, and the
                  manufacturing improvement step is skipped; the reply asks the customer first
    EXISTING_LOT  QA already decided a cause on a return of the same lot: the cause agent is asked to check that
                  decision first (existing_issue) and QA weighs it in its verdict (PRIOR_DECISION)
    STANDARD      the full flow with the re-review loop when QA asks for it"""
    lot_id = claim.get("lot_id")
    decided = store.applied_causes([lot_id]) if lot_id else []
    if classification.get("minor_code") in cs.NOT_CLASSIFIED:
        route, why = "REQUERY", "접수 증상이 정보 부족·분류 불가"
    elif decided:
        route, why = "EXISTING_LOT", f"같은 Lot에 QA 원인 판정 {len(decided)}건 ({decided[-1]['rma_id']})"
    else:
        route, why = "STANDARD", "새 증상 정보와 Lot으로 전체 분석"
    skip = ["MANUFACTURING:개선안"] if route == "REQUERY" else []
    return {"route": route, "label": ROUTES[route], "reason": why, "skip": skip,
            "lot_decisions": [{"rma_id": d["rma_id"], "cause_code": d["cause_code"]} for d in decided[-3:]]}


def _agent(order, agent, fallback=None):
    """Wrap a node: time it, append one trace entry, deliver its messages, report progress.

    The node returns (update, action, tools) or (update, action, tools, llm_used).
    Messages (update["_messages"]) get the sender and a run-wide id and go to the shared mailbox, where the receivers
    read them (_inbox). Re-review loop: a node that sets update["_sub"] is recorded in `subtrace` (no step, no
    progress); the node that sets update["_merge_sub"] gets those records as its `substeps`, so the loop shows as one
    step (5) on the 7-step screen.
    fallback(state) -> update: this agent's failure does not stop the analysis (agent-level isolation); the step is
    recorded as failed, the analysis goes on with these defaults and ends PARTIAL with AGENT_FAILED. Agents without a
    fallback (orchestrator, cause analysis, QA review) are needed by every later step and fail the analysis."""
    def wrap(fn):
        def node(state, config):
            place = order(state) if callable(order) else order
            conf = config["configurable"]
            rt = conf["runtime"]
            started = time.perf_counter()
            failed = None
            try:
                update, action, tools, *used = fn(state, rt, rt.store(state["as_of"], state["rma_id"]), conf["llm"])
            except Exception as exc:
                if fallback is None:
                    raise
                log.exception("agent %s failed, analysis continues with defaults", agent)
                failed = f"{type(exc).__name__}: {str(exc)[:160]}"
                update, used = fallback(state), []
                update.setdefault("_messages", []).append(
                    _msg("ORCHESTRATOR", "REPORT", f"{AGENT_NAMES[agent]} 단계 실패({type(exc).__name__}), 기본값으로 계속"))
                action, tools = f"실패: 기본값으로 계속 ({type(exc).__name__})", []
                update["warnings"] = update.get("warnings", []) + ["AGENT_FAILED"]
                update["failed"] = [agent]
            seq = conf.get("seq")
            messages = []
            for m in update.pop("_messages", []):
                messages.append({"id": seq() if seq else None, "from": agent, **m})
            entry = {"order": place, "agent": agent, "action": action, "tools": tools, "llm_used": bool(used and used[0]),
                     "elapsed_ms": round((time.perf_counter() - started) * 1000), "messages": messages}
            if failed:
                entry["failed"] = failed
            if messages:
                update["mailbox"] = messages
            if update.pop("_sub", False):
                return {**update, "subtrace": [{k: v for k, v in entry.items() if k != "order"}]}
            if update.pop("_merge_sub", False):
                subs = state.get("subtrace", []) + [{**{k: v for k, v in entry.items() if k != "order"},
                                                     "action": update.pop("_final_action", action)}]
                entry.update(substeps=[{"step": i, **s} for i, s in enumerate(subs, 1)],
                             llm_used=any(s["llm_used"] for s in subs), elapsed_ms=sum(s["elapsed_ms"] for s in subs),
                             messages=[m for s in subs for m in s["messages"]])
            update.pop("_final_action", None)
            progress = conf.get("progress")
            if progress:
                progress(agent)
            return {**update, "trace": [entry]}
        node.__name__ = fn.__name__
        return node
    return wrap


def _names(rt, codes, table="causes", field="cause_name"):
    return ", ".join(rt.masters[table].get(c, {}).get(field, c) for c in codes)


@_agent(1, "ORCHESTRATOR")
def orchestrator(state, rt, store, outcome):
    claim = store.claim(state["rma_id"])
    classification = cs.classification(rt.masters, store, claim)
    route = plan(store, claim, classification)
    messages = [_msg("QA", "REQUEST", "분석 수준(심각도·특별특성) 판정 요청", {"rma_id": claim["rma_id"]}),
                _msg("MANUFACTURING", "REQUEST", f"Lot {claim.get('lot_id') or '미상'} 공정·검사·자재 추적 요청",
                     {"lot_id": claim.get("lot_id")})]
    if route["route"] == "EXISTING_LOT":
        last = route["lot_decisions"][-1]
        messages.append(_msg("CAUSE_ANALYSIS", "REQUEST",
                             f"같은 Lot의 QA 판정({rt.masters['causes'].get(last['cause_code'], {}).get('cause_name', last['cause_code'])}, "
                             f"{last['rma_id']})을 먼저 대조", {"lot_decisions": route["lot_decisions"]}))
    if route["skip"]:
        messages.append(_msg("MANUFACTURING", "DECISION", "재질의 경로: 개선안 단계 생략", {"skip": route["skip"]}))
    # QA가 as_of까지 소분류를 바꿨으면 바뀐 분류로 분석하고, 추적에 이전 → 새 코드를 남긴다 (FR-06)
    intake = store.intake(claim["rma_item_id"]) or {}
    before = intake.get("intake_label_at_intake")
    reclass = (f"QA 재분류({before} → {classification['minor_code']}), "
               if intake.get("reclassified") and before != classification["minor_code"] else "")
    return ({"claim": claim, "classification": classification, "plan": route, "_messages": messages},
            f"as_of 고정, {reclass}CS 분류 결과({classification.get('minor_name') or classification['minor_code']}) 수신 → "
            f"{route['label']} ({route['reason']})",
            ["claim", "intake", "applied_causes"])


def _triage_fallback(state):
    return {"triage": {"severity": None, "characteristic_symbol": None, "analysis_level": "L2", "needs_approval": False,
                       "approval_reasons": [], "rationale": "QA 판정 실패: 임시 L2", "provisional": True}}


@_agent(2, "QA", fallback=_triage_fallback)
def qa_triage(state, rt, store, outcome):
    req = _last(state, "QA", "REQUEST", "ORCHESTRATOR")
    t = qa.triage(store, state["claim"])
    msg = _msg("ORCHESTRATOR", "REPORT", f"분석 수준 {t['analysis_level']}" + (", 사람 승인 필요" if t["needs_approval"] else ""),
               {"analysis_level": t["analysis_level"], "needs_approval": t["needs_approval"]}, req and req["id"])
    return {"triage": t, "_messages": [msg]}, f"분석 수준 판정 {t['analysis_level']} ({t['rationale']})", ["triage_rules"]


def _trace_fallback(state):
    return {"lot_trace": {"lot_id": None, "steps": [], "inspections": {}, "materials": []}, "warnings": ["NO_LOT"]}


@_agent(3, "MANUFACTURING", fallback=_trace_fallback)
def mfg_trace(state, rt, store, outcome):
    req = _last(state, "MANUFACTURING", "REQUEST", "ORCHESTRATOR")
    claim = dict(state["claim"], lot_id=(req or {}).get("data", {}).get("lot_id", state["claim"].get("lot_id")))
    lot = manufacturing.trace(rt.masters, store, rt.baseline, claim)
    flagged = list(dict.fromkeys(s["process_id"] for s in lot["steps"] if s["signal"] != "none"))
    names = _names(rt, flagged, "processes", "process_name")
    action = (f"Lot {lot['lot_id']} 추적: 공정 {len(lot['steps'])}단계 (이상 신호 {names or '없음'}), "
              f"검사 {sum(len(v) for v in lot['inspections'].values())}대, 자재 {len(lot['materials'])}건"
              if lot["lot_id"] else "Lot 정보 없음: 공정·검사 추적 생략")
    warnings = [] if lot["lot_id"] else ["NO_LOT"]
    msg = _msg("CAUSE_ANALYSIS", "REPORT", f"이상 신호 공정: {names or '없음'}" if lot["lot_id"]
               else "Lot 정보 없음, 공정 근거 없이 판단 필요", {"lot_id": lot["lot_id"], "flagged_processes": flagged},
               req and req["id"])
    return ({"lot_trace": lot, "warnings": warnings, "_messages": [msg]}, action,
            ["lot_process_history", "process_signals", "equipment_events", "lot_tests", "material_usage"])


@_agent(4, "CAUSE_ANALYSIS")
def cause_node(state, rt, store, outcome):
    candidates = cause_analysis.rank_causes(rt.masters, store, state["claim"], state["lot_trace"], state["top_k"])
    issue = cause_analysis.existing_issue(rt.masters, store, state["lot_trace"], candidates)
    promoted = cause_analysis.promote(candidates, issue)
    before = outcome.n_used
    cause_analysis.explain_with_llm(candidates, state["claim"], state["classification"], outcome)
    similar = cause_analysis.similar_case_items(rt.masters, store, state["claim"])
    warnings = [] if candidates else ["NO_CONFIRMED_CASE"]
    if state["classification"].get("minor_code") in cs.NOT_CLASSIFIED:
        warnings.append("SYMPTOM_NOT_CONFIRMED")  # candidates are for reference until the customer answers
    top = ", ".join(c["cause_name"] for c in candidates) or "없음"
    learned = ranker.active()
    how = f", 상위 3개는 학습 모델({learned.name})로 재정렬" if learned and len(candidates) > 1 else ""
    if issue:
        how += (f", {issue['where']}에 QA 판정 {issue['base_rma_id']}({issue['cause_name']}) 있음"
                + (f" → {issue['original_rank']}순위에서 1순위로" if promoted else ""))
    comparison = cause_analysis.compare(rt.masters, candidates)
    if comparison:
        how += f", 1·2순위 차 {comparison['margin']:.2f}" + (" (박빙)" if comparison["close_call"] else "")
    mfg = _last(state, "CAUSE_ANALYSIS", "REPORT", "MANUFACTURING")
    msg = _msg("QA", "REPORT", (f"1순위 {candidates[0]['cause_name']}: {comparison['why_top']}" if comparison else
                               f"후보 {len(candidates)}개") if candidates else "확정 사례가 없어 후보 없음",
               {"order": [c["cause_code"] for c in candidates], "close_call": bool(comparison and comparison["close_call"])},
               mfg and mfg["id"])
    messages = [msg]
    req = _last(state, "CAUSE_ANALYSIS", "REQUEST", "ORCHESTRATOR")
    if req:  # the orchestrator asked to check the lot's QA decision first
        same = issue and issue["match"] == "SAME_LOT"
        messages.append(_msg("ORCHESTRATOR", "REPORT",
                             (f"같은 Lot 판정 대조: {issue['cause_name']}이 후보에 있어 "
                              + ("1순위로 올림" if promoted else "이미 1순위") if same else
                              "같은 Lot 판정 원인이 이번 상위 3개 후보에 없어 반영하지 않음"),
                             {"existing_issue": bool(same), "promoted": bool(promoted)}, req["id"]))
    return ({"candidates": candidates, "similar": similar, "warnings": warnings, "existing_issue": issue,
             "comparison": comparison, "_messages": messages},
            f"이전 사례 {len(store.past_cases(state['claim'].get('intake_label')))}건으로 원인 후보 순위: {top}{how}",
            ["past_cases", "similar_cases", "process_signals", "applied_causes"], outcome.n_used > before)


def needs_recheck(state, review):
    """QA asks for a re-review once: the leading candidate is not proven yet and there is something to compare it with.
    Never on the re-query route (the symptom is not known, so "same symptom" returns cannot be counted)."""
    checks = review["candidate_checks"]
    return (not state.get("rechecked") and len(state["candidates"]) > 1 and bool(state["lot_trace"].get("lot_id"))
            and state["plan"]["route"] != "REQUERY"
            and state["claim"].get("intake_label") not in cs.NOT_CLASSIFIED   # "same symptom" needs a known symptom
            and checks[0]["evidence_status"] != "SUFFICIENT")


@_agent(5, "QA")
def qa_review(state, rt, store, outcome):
    review = qa.review(rt.masters, store, state["claim"], state["candidates"], state["triage"])
    recurrence = qa.recurrence_check(rt.masters, store, state["claim"], state["lot_trace"], state["candidates"], review)
    if needs_recheck(state, review):
        # The note is written after the re-review, on the final order (one LLM call, not two)
        top = review["candidate_checks"][0]
        missing = ", ".join(m.split(" (")[0] for m in top["missing"]) or "근거 일부"
        msg = _msg("MANUFACTURING", "REQUEST", f"1순위 {state['candidates'][0]['cause_name']} 근거 부족({missing}): "
                   "후보별 공유 설비·자재 인접 Lot의 같은 증상 반품과 진행 중 사건 여부 조사",
                   {"investigation": "neighbor_returns", "causes": [c["cause_code"] for c in state["candidates"]],
                    "missing": top["missing"]})
        return ({"qa_review": review, "recurrence": recurrence, "recheck_requested": True, "_sub": True, "_messages": [msg]},
                f"1순위 {state['candidates'][0]['cause_name']} 근거 {top['evidence_status']} ({missing} 부족) "
                "→ 제조 에이전트에 후보별 추가 조사 요청", ["causal_requirements", "item_lab_tests"])
    incident = state.get("incident")
    if not incident:
        # No re-review loop: QA cannot judge the verdict without knowing whether this is an ongoing incident, and that
        # is manufacturing's call (shared equipment / material lots). Ask, and decide after the answer.
        msg = _msg("MANUFACTURING", "REQUEST", "진행 중 사건 여부 확인 요청: 이 Lot과 설비·자재를 공유한 범위의 같은 증상 반품",
                   {"question": "incident", "causes": [c["cause_code"] for c in state["candidates"]]})
        return ({"qa_review": review, "recurrence": recurrence, "recheck_requested": False, "incident_requested": True,
                 "_sub": True, "_messages": [msg]},
                "후보별 근거 검토 → 판정 전 제조 에이전트에 진행 중 사건 여부 확인 요청", ["causal_requirements", "item_lab_tests"])
    before = outcome.n_used
    messages = []
    comparison = cause_analysis.compare(rt.masters, state["candidates"])
    review["verdict"] = qa.verdict(state["candidates"], review["candidate_checks"], state["classification"], incident,
                                   state.get("existing_issue"), comparison)
    v = review["verdict"]
    review["review_note"] = f"QA 판정: {v['label']}. {v['reason']}. 다음 확인: {', '.join(v['next_checks'][:3])}. " + review["review_note"]
    qa.note_with_llm(review, state["candidates"], outcome)
    verdict = (f", 판정: {v['label']}" + (", 사람 승인 요청 (L3)" if review["needs_approval"] else ", QA 확인 대상")
               + f", 재발 판정 {RECURRENCE_NAMES.get(recurrence['status'], recurrence['status'])}")
    answered = _last(state, "QA", "REPORT", "CAUSE_ANALYSIS")
    messages += [_msg("CS", "DECISION", f"{v['label']}: {v['reason']}", {"verdict": v}, answered and answered["id"]),
                 _msg("MANUFACTURING", "DECISION", f"다음 확인: {', '.join(v['next_checks'][:2])}",
                      {"next_checks": v["next_checks"], "incident": incident["status"]})]
    update = {"qa_review": review, "recurrence": recurrence, "recheck_requested": False, "incident": incident,
              "comparison": comparison, "_messages": messages}
    if state.get("rechecked"):
        # One step on screen: the whole loop in one line, the four records in substeps
        update.update(_merge_sub=True, _final_action="재검토 결과 후보별 근거 검토" + verdict)
        action = ("후보별 근거 검토 → 제조 추가 조사 → 원인 재정렬 (" + state.get("recheck_note", "") + ") → 재검토"
                  + verdict)
    else:
        # QA asked manufacturing about the incident: QA -> manufacturing -> QA, shown as one step with substeps
        update.update(_merge_sub=True, _final_action="제조 답변 반영" + verdict)
        action = (f"후보별 근거 검토 → 제조 사건 판단 ({INCIDENT_NAMES[incident['status']]}) → 판정" + verdict)
    return (update, action, ["causal_requirements", "item_lab_tests", "recurrence_check"], outcome.n_used > before)


def _investigate_fallback(state):
    incident = {"status": "UNKNOWN", "basis": "제조 추가 조사 실패", "neighbor_returns": 0, "where": None,
                "containment": "이 Lot 재고를 선별하고, 조사를 다시 실행해 범위를 정합니다"}
    return {"neighbors": {}, "incident": incident, "_sub": True,
            "_messages": [_msg("CAUSE_ANALYSIS", "REPORT", "추가 조사 실패: 인접 반품 없이 재정렬",
                               {"neighbors": {}, "incident": "UNKNOWN"})]}


@_agent(5, "MANUFACTURING", fallback=_investigate_fallback)
def mfg_investigate(state, rt, store, outcome):
    req = _last(state, "MANUFACTURING", "REQUEST", "QA")
    asked = set((req or {}).get("data", {}).get("causes") or [c["cause_code"] for c in state["candidates"]])
    targets = [c for c in state["candidates"] if c["cause_code"] in asked]
    found = manufacturing.neighbor_returns(rt.masters, store, state["claim"], state["lot_trace"], targets)
    names = {c["cause_code"]: c["cause_name"] for c in state["candidates"]}
    summary = ", ".join(f"{names[k]} {v['count']}건" for k, v in found.items())
    incident = manufacturing.incident(rt.masters, store, state["claim"], state["lot_trace"], state["candidates"], found,
                                      state.get("existing_issue"))
    weak = [names[k] for k, v in found.items() if 0 < v["count"] < cause_analysis.RECHECK_MIN_NEIGHBORS]
    status = INCIDENT_NAMES[incident["status"]]
    msg = _msg("CAUSE_ANALYSIS", "REPORT", f"{status}: {incident['basis']}"
               + (f". 인접 반품이 1건뿐인 후보({', '.join(weak)})는 반영하지 않음" if weak else ""),
               {"neighbors": found, "incident": incident["status"]}, req and req["id"])
    return ({"neighbors": found, "incident": incident, "_sub": True, "_messages": [msg]},
            f"QA 요청 추가 조사: 후보별 공유 설비·자재 인접 Lot의 같은 증상 반품 ({summary}) → {status}",
            ["equipment_runs", "material_lot_users", "lot_returns"])


def _incident_fallback(state):
    incident = {"status": "UNKNOWN", "basis": "제조 사건 판단 실패", "neighbor_returns": 0, "where": None,
                "containment": "이 Lot 재고를 선별하고, 조사를 다시 실행해 범위를 정합니다"}
    req = _last(state, "MANUFACTURING", "REQUEST", "QA")
    return {"incident": incident, "_sub": True,
            "_messages": [_msg("QA", "REPORT", "판단 보류: 제조 사건 판단 실패", {"incident": "UNKNOWN"}, req and req["id"])]}


@_agent(5, "MANUFACTURING", fallback=_incident_fallback)
def mfg_incident(state, rt, store, outcome):
    """QA's question without the re-review loop: is this return part of an ongoing incident? Manufacturing judges it
    from the lot trace (shared equipment / material lots, the lot's QA decisions) and answers QA."""
    req = _last(state, "MANUFACTURING", "REQUEST", "QA")
    incident = manufacturing.incident(rt.masters, store, state["claim"], state["lot_trace"], state["candidates"],
                                      state.get("neighbors"), state.get("existing_issue"))
    status = INCIDENT_NAMES[incident["status"]]
    msg = _msg("QA", "REPORT", f"{status}: {incident['basis']}",
               {"incident": incident["status"], "neighbor_returns": incident["neighbor_returns"]}, req and req["id"])
    return ({"incident": incident, "_sub": True, "_messages": [msg]},
            f"QA 요청 사건 판단: {status} ({incident['basis']})", ["equipment_runs", "material_lot_users", "lot_returns"])


def _recheck_fallback(state):
    return {"rechecked": True, "recheck_note": "재정렬 실패, 순위 유지", "_sub": True,
            "_messages": [_msg("QA", "REPORT", "재정렬 실패: 원래 순위 유지", {"order": [c["cause_code"] for c in state["candidates"]],
                                                                        "top_changed": False})]}


@_agent(5, "CAUSE_ANALYSIS", fallback=_recheck_fallback)
def cause_recheck(state, rt, store, outcome):
    report = _last(state, "CAUSE_ANALYSIS", "REPORT", "MANUFACTURING")
    neighbors = (report or {}).get("data", {}).get("neighbors", state.get("neighbors", {}))  # what manufacturing sent
    candidates = [dict(c, evidence=list(c["evidence"])) for c in state["candidates"]]
    first = candidates[0]["cause_name"]
    changed = cause_analysis.recheck(candidates, neighbors, state["qa_review"]["candidate_checks"])
    changed = cause_analysis.promote(candidates, state.get("existing_issue")) or changed  # QA's own decision stays first
    before = outcome.n_used
    if changed:  # explanations may refer to ranks: rewrite them for the new order
        cause_analysis.explain_with_llm(candidates, state["claim"], state["classification"], outcome)
    order = ", ".join(c["cause_name"] for c in candidates)
    action = (f"재검토 순위: {order} (1순위 {first} → {candidates[0]['cause_name']})" if candidates[0]["cause_name"] != first
              else f"재검토 순위: {order} (1순위 유지)" if not changed else f"재검토 순위: {order} (1순위 유지, 하위 순서 변경)")
    note = f"1순위 {first} → {candidates[0]['cause_name']}" if candidates[0]["cause_name"] != first else "1순위 유지"
    comparison = cause_analysis.compare(rt.masters, candidates)
    msg = _msg("QA", "REPORT", f"재정렬: {note}" + (f", {comparison['why_top']}" if comparison else ""),
               {"order": [c["cause_code"] for c in candidates], "top_changed": candidates[0]["cause_name"] != first},
               report and report["id"])
    return ({"candidates": candidates, "rechecked": True, "recheck_note": note, "comparison": comparison, "_sub": True,
             "_messages": [msg]}, action, ["neighbor_returns", "causal_requirements"], outcome.n_used > before)


def _improvement_fallback(state):
    return {"escapes": [], "improvement": {"process": [], "inspection": []},
            "candidate_lots": {"window_hours": manufacturing.SHARED_WINDOW_HOURS, "total": 0, "items": []}}


def _open_requests(state, agent):
    """Requests to this agent that nobody has answered yet."""
    answered = {m.get("reply_to") for m in state.get("mailbox", [])}
    return [m for m in _inbox(state, agent, "REQUEST") if m["id"] not in answered]


@_agent(6, "MANUFACTURING", fallback=_improvement_fallback)
def mfg_improvement(state, rt, store, outcome):
    incident = state["incident"]
    decision = _last(state, "MANUFACTURING", "DECISION", "QA")
    answers = []
    skip = _last(state, "MANUFACTURING", "DECISION", "ORCHESTRATOR")
    if skip and "MANUFACTURING:개선안" in skip.get("data", {}).get("skip", []):
        msg = _msg("CS", "REPORT", f"격리 조치: {incident['containment']}", {"containment": incident["containment"]},
                   decision and decision["id"])
        return ({**_improvement_fallback(state), "_messages": answers + [msg]},
                f"총괄 지시({state['plan']['label']})로 개선안 생략, 격리: {incident['containment']}", [])
    escape_list = manufacturing.escapes(rt.masters, store, state["claim"], state["lot_trace"], state["candidates"])
    lots, total = manufacturing.candidate_lots(rt.masters, store, state["claim"], state["lot_trace"], state["candidates"])
    improvement = manufacturing.improvement(rt.masters, state["candidates"], escape_list)
    before = outcome.n_used
    manufacturing.improve_with_llm(improvement, state["candidates"], escape_list, outcome)
    targets = [c["cause_name"] for c in state["candidates"][:1]] + [
        rt.masters["escapes"].get(e["escape_code"], {}).get("escape_name", e["escape_code"]) for e in escape_list]
    candidate = {"window_hours": manufacturing.SHARED_WINDOW_HOURS, "total": total, "items": lots}
    msg = _msg("CS", "REPORT", f"격리 조치: {incident['containment']}", {"containment": incident["containment"]},
               decision and decision["id"])
    return ({"escapes": escape_list, "improvement": improvement, "candidate_lots": candidate, "_messages": answers + [msg]},
            f"공정·검사 개선안 초안 ({', '.join(targets) or '대상 없음'}), 공통점 있는 다른 Lot {total}개, "
            f"격리: {incident['containment']}",
            ["escape_assessment", "detection_rate", "standard_actions", "candidate_lots"],
            outcome.n_used > before)


def _reply_fallback(state):
    return {"customer_reply": "불량 통보 확인했습니다. 내용을 확인한 뒤 회신드리겠습니다.", "service_action": None,
            "reply_mode": "INVESTIGATING"}


@_agent(7, "CS", fallback=_reply_fallback)
def cs_reply(state, rt, store, outcome):
    decision = _last(state, "CS", "DECISION", "QA")   # QA's verdict, as QA sent it
    verdict = (decision or {}).get("data", {}).get("verdict") or state["qa_review"].get("verdict")
    mode = cs.reply_mode(verdict)
    template = cs.reply_draft(rt.masters, state["claim"], state["classification"], state["candidates"], state["qa_review"])
    before = outcome.n_used
    text = cs.reply_with_llm(template, state["claim"], state["classification"], state["candidates"],
                             state["qa_review"], outcome)
    proposal = cs.service_action(store, state["claim"], state["candidates"], state["similar"])
    history = cs.customer_history(store, state["claim"])
    label = (verdict or {}).get("label", "없음")
    messages = [_msg("ORCHESTRATOR", "REPORT", f"회신 방향: {cs.REPLY_MODES[mode]} (QA 판정 {label})",
                     {"reply_mode": mode}, decision and decision["id"])]
    if history["count"]:
        messages.append(_msg("QA", "REPORT", f"이 고객 최근 {history['days']}일 같은 증상 반품 {history['count']}건: 우선 대응 검토",
                             {"customer_recent_same_symptom": history["count"]}))
    return ({"customer_reply": text, "service_action": proposal, "reply_mode": mode, "_messages": messages},
            f"QA 판정({label})에 맞춰 회신 초안 작성: {cs.REPLY_MODES[mode]}"
            + (f", 처리방안 제안 {proposal['action_name']}" if proposal else ""),
            ["reply_template", "service_actions", "recent_same_symptom"],
            outcome.n_used > before)


def orchestration(state, trace):
    """How the agents worked together in this analysis, for the screen's collaboration map (result.orchestration)."""
    msgs = [m for t in trace for m in t.get("messages", [])]
    ran = bool(state.get("rechecked"))   # step 5 also has substeps when QA only asked about the incident
    requests = [m for m in msgs if m["type"] == "REQUEST"]
    answered = {m.get("reply_to") for m in msgs if m.get("reply_to") is not None}
    first_request = next((m for m in msgs if m["from"] == "QA" and m["to"] == "MANUFACTURING" and m["type"] == "REQUEST"
                          and m.get("data", {}).get("investigation")), None)
    return {
        "route": state["plan"]["route"], "label": state["plan"]["label"], "reason": state["plan"]["reason"],
        "path": [{"step": i, "agent": t["agent"], **({"substeps": [s["agent"] for s in t["substeps"]]} if t.get("substeps") else {}),
                  **({"failed": True} if t.get("failed") else {})} for i, t in enumerate(trace, 1)],
        "parallel": [["QA", "MANUFACTURING"]],   # steps 2 and 3 run at the same time
        "loop": {"ran": ran, "reason": first_request["content"] if ran and first_request else None,
                 "top_changed": ran and state.get("recheck_note", "").startswith("1순위") and "유지" not in state.get("recheck_note", ""),
                 "note": state.get("recheck_note")},
        "skipped": state["plan"].get("skip", []),
        "failed": list(dict.fromkeys(state.get("failed", []))),
        "messages": len(msgs), "requests": len(requests),
        "answered": sum(1 for m in requests if m.get("id") in answered),
    }


def build_graph():
    g = StateGraph(AnalysisState)
    for name, fn in (("orchestrator", orchestrator), ("qa_triage", qa_triage), ("mfg_trace", mfg_trace),
                     ("cause_analysis", cause_node), ("qa_review", qa_review), ("mfg_investigate", mfg_investigate),
                     ("cause_recheck", cause_recheck), ("mfg_incident", mfg_incident), ("mfg_improvement", mfg_improvement), ("cs_reply", cs_reply)):
        g.add_node(name, fn)
    g.add_edge(START, "orchestrator")
    g.add_edge("orchestrator", "qa_triage")
    g.add_edge("orchestrator", "mfg_trace")
    g.add_edge(["qa_triage", "mfg_trace"], "cause_analysis")
    g.add_edge("cause_analysis", "qa_review")
    # Re-review loop: QA -> manufacturing (extra investigation) -> cause analysis (re-rank) -> QA, at most once
    # Without the loop, QA still asks manufacturing whether this is an ongoing incident before its verdict
    g.add_conditional_edges("qa_review", lambda s: ("recheck" if s.get("recheck_requested") else
                                                     "incident" if s.get("incident_requested") and not s.get("incident") else "done"),
                            {"recheck": "mfg_investigate", "incident": "mfg_incident", "done": "mfg_improvement"})
    g.add_edge("mfg_incident", "qa_review")
    g.add_edge("mfg_investigate", "cause_recheck")
    g.add_edge("cause_recheck", "qa_review")
    g.add_edge("mfg_improvement", "cs_reply")
    g.add_edge("cs_reply", END)
    return g.compile()


GRAPH = build_graph()


# ---------- 후속 그래프: QA 승인 뒤 2차 회신 (오케스트레이터 -> CS). 에이전트는 케이스 파일(state)로만 주고받는다
class FollowUpState(TypedDict, total=False):
    rma_id: str
    as_of: str
    cause_code: str
    claim: dict
    cause: dict
    candidates: list
    customer_reply: str
    service_action: dict | None
    trace: Annotated[list, operator.add]


@_agent(1, "ORCHESTRATOR")
def fu_orchestrator(state, rt, store, outcome):
    claim = store.claim(state["rma_id"])
    master = rt.masters["causes"].get(state["cause_code"])
    if master is None:
        raise InvalidInput(f"알 수 없는 원인 코드입니다: {state['cause_code']!r}")
    cause = {"cause_code": state["cause_code"], "cause_name": master["cause_name"],
             "cause_category": master["cause_category"]}
    return ({"claim": claim, "cause": cause, "candidates": [{**cause, "process_name": None}]},
            f"승인된 원인 {state['cause_code']}({cause['cause_category']}) 수신, 공개 범위 규칙표 적용", ["claim", "cause_master"])


@_agent(2, "CS")
def fu_cs(state, rt, store, outcome):
    claim = {**state["claim"]}
    # 처리방안은 첫 분석(cs_agent)과 같은 유사 사례 기준으로 만든다. 같은 as_of면 화면의 처리방안 카드와 처리·예상 일수가 같다
    similar = cause_analysis.similar_case_items(rt.masters, store, claim)
    proposal = cs.service_action(store, claim, state["candidates"], similar)
    template = cs.follow_up_draft(claim, state["cause"], proposal)
    before = outcome.n_used
    text = cs.follow_up_with_llm(template, claim, state["cause"], proposal, state["candidates"], outcome)
    return ({"customer_reply": text, "service_action": proposal},
            "원인 확정 기반 2차 회신 초안 작성" + (f", 처리방안 {proposal['action_name']}" if proposal else ""),
            ["service_actions", "reply_template"], outcome.n_used > before)


def build_follow_up_graph():
    g = StateGraph(FollowUpState)
    g.add_node("orchestrator", fu_orchestrator)
    g.add_node("cs_follow_up", fu_cs)
    g.add_edge(START, "orchestrator")
    g.add_edge("orchestrator", "cs_follow_up")
    g.add_edge("cs_follow_up", END)
    return g.compile()


FOLLOW_UP_GRAPH = build_follow_up_graph()


def run_follow_up(rma_id, cause_code, as_of=None):
    """2차 회신 초안: QA가 승인·확인한 원인(cause_code)을 받아 고객용 문안과 처리방안을 만든다.

    as_of 기본값은 분석 시작 시각(처리방안의 과거 사례는 그 이전 것만 쓴다). AI는 Spring DB를 읽지 않고 승인 결과는 요청으로 받는다.
    """
    if not cause_code or not isinstance(cause_code, str):
        raise InvalidInput("cause_code가 비어 있습니다")
    rt = _runtime()
    as_of = _resolve(rt, rma_id, as_of)
    outcome = llm.Outcome()
    run_id = uuid.uuid4()
    started = time.perf_counter()
    state = FOLLOW_UP_GRAPH.invoke(
        {"rma_id": rma_id, "as_of": as_of, "cause_code": cause_code, "trace": []},
        config={"configurable": {"runtime": rt, "llm": outcome}, "run_id": run_id,
                "run_name": f"rma_follow_up {rma_id}", "tags": ["follow_up", RULES_VERSION],
                "metadata": {"rma_id": rma_id, "cause_code": cause_code}})
    warnings = (["LLM_UNAVAILABLE"] if outcome.failed else []) + (["LLM_OUTPUT_REJECTED"] if outcome.rejected else []) + \
        (["MASKING_UNAVAILABLE"] if outcome.masking_failed else [])
    trace = sorted(state["trace"], key=lambda e: e["order"])
    return {"rma_id": rma_id, "as_of": as_of, "cause_code": cause_code,
            "status": "PARTIAL" if outcome.failed else "SUCCEEDED",
            "result": {"customer_reply": state["customer_reply"], "service_action": state["service_action"]},
            "trace": [{"step": i, **{k: v for k, v in e.items() if k != "order"}} for i, e in enumerate(trace, 1)],
            "warnings": warnings,
            "model_versions": {"llm": llm.model_name(), "prompt": PROMPT_VERSION, "rules": RULES_VERSION},
            "elapsed_ms": round((time.perf_counter() - started) * 1000)}


def tracing_status():
    """For /status: whether analyses are traced to LangSmith (a run ID is stored per analysis) and to which project.
    Reads the settings only; the API key is never returned."""
    key = bool(os.environ.get("LANGSMITH_API_KEY"))
    flag = os.environ.get("LANGSMITH_TRACING")
    on = key and (flag is None or flag.lower() == "true")
    return {"langsmith": on, "project": (os.environ.get("LANGSMITH_PROJECT") or "default") if on else None}


def _tracing_on():
    if os.environ.get("LANGSMITH_API_KEY") and "LANGSMITH_TRACING" not in os.environ:
        os.environ["LANGSMITH_TRACING"] = "true"
    on = os.environ.get("LANGSMITH_TRACING", "").lower() == "true" and bool(os.environ.get("LANGSMITH_API_KEY"))
    if on:  # graph state holds the claim's raw_text: traces go through privacy.scrub_trace
        privacy.install_trace_filter()
    return on


def _public(candidate):
    return {k: v for k, v in candidate.items() if not k.startswith("_")}


def _runtime():
    try:
        return get_runtime()
    except Exception as exc:  # DB file missing or unreadable
        raise ServiceUnavailable(f"DB를 열 수 없습니다: {exc}") from exc


def _resolve(rt, rma_id, as_of):
    """Check the claim and as_of before running anything. Returns the as_of to use."""
    if not rma_id or not isinstance(rma_id, str):
        raise InvalidInput("rma_id가 비어 있습니다")
    as_of = check_as_of(as_of)
    row = rt.conn.execute("select opened_at from rma_claim where rma_id=?", (rma_id,)).fetchone()
    if row is None:
        raise ClaimNotFound(f"{rma_id} 접수를 찾을 수 없습니다")
    if as_of and as_of < row["opened_at"]:
        raise ClaimNotFound(f"{rma_id}는 {as_of} 이전에 접수되지 않았습니다 (접수 {row['opened_at']})")
    try:
        start = analysis_start(rt.conn, rma_id)
    except KeyError:
        raise AsOfInvalid(f"{rma_id}는 아직 QA 접수 판정·분류가 끝나지 않아 분석할 수 없습니다")
    if as_of and as_of < start:
        raise AsOfInvalid(f"{rma_id}는 {start}부터 분석할 수 있습니다 (QA 접수 판정·분류 완료 시각)")
    return as_of or start


def triage(rma_id, as_of=None):
    """QA triage proposal for a return (docs/api_spec.md 3-6): severity, special characteristic, analysis level.

    For new intakes, which have no qa_triage until QA confirms one. Needs the intake label (classify result saved in
    symptom_assessment). as_of defaults to when that label was saved.
    """
    if not rma_id or not isinstance(rma_id, str):
        raise InvalidInput("rma_id가 비어 있습니다")
    rt = _runtime()
    as_of = check_as_of(as_of)
    row = rt.conn.execute("""select r.opened_at, s.created_at from rma_claim r join rma_item i using(rma_id)
                             left join symptom_assessment s using(rma_item_id) where r.rma_id=?""", (rma_id,)).fetchone()
    if row is None:
        raise ClaimNotFound(f"{rma_id} 접수를 찾을 수 없습니다")
    if as_of and as_of < row["opened_at"]:
        raise ClaimNotFound(f"{rma_id}는 {as_of} 이전에 접수되지 않았습니다 (접수 {row['opened_at']})")
    if row["created_at"] is None:
        raise AsOfInvalid(f"{rma_id}는 아직 접수 분류(소분류)가 저장되지 않았습니다")
    if as_of and as_of < row["created_at"]:
        raise AsOfInvalid(f"{rma_id}는 {row['created_at']}부터 판정할 수 있습니다 (접수 분류 저장 시각)")
    as_of = as_of or row["created_at"]
    store = rt.store(as_of, rma_id)
    proposal = qa.propose_triage(rt.masters, store, store.claim(rma_id, reclassified=False))
    return {**proposal, "as_of": as_of}


def _counter():
    """Run-wide message ids (parallel agents send at the same time)."""
    count, lock = itertools.count(1), threading.Lock()

    def next_id():
        with lock:
            return next(count)
    return next_id


def run_analysis(rma_id, as_of=None, mode="B", top_k=3, on_progress=None):
    """Analyse one return. Returns the 3-3 response fields: result, trace, warnings, ... (spec docs/api_spec.md).

    Raises rma_agent.errors.* (InvalidInput, ClaimNotFound, AsOfInvalid, ServiceUnavailable) with the spec's codes.
    """
    if mode not in ("A", "B"):
        raise InvalidInput(f"mode는 A 또는 B입니다: {mode!r}")
    if not isinstance(top_k, int) or not 1 <= top_k <= 10:
        raise InvalidInput(f"top_k는 1~10입니다: {top_k!r}")
    rt = _runtime()
    as_of = _resolve(rt, rma_id, as_of)
    warnings = []
    if mode == "A":
        warnings.append("MODE_A_NOT_READY")  # A (autonomous cause analysis) is not built yet; runs B
    done, lock = [0], threading.Lock()

    def progress(agent):
        with lock:
            done[0] += 1
            n = done[0]
        if on_progress:
            on_progress(agent, n, STEPS_TOTAL)

    tracing = _tracing_on()
    outcome = llm.Outcome(budget_s=LLM_BUDGET_S)  # LLM sentences share this; ranking does not wait
    run_id = uuid.uuid4()
    started = time.perf_counter()
    state = GRAPH.invoke(
        {"rma_id": rma_id, "as_of": as_of, "mode": mode, "top_k": top_k, "trace": [], "warnings": warnings},
        config={"configurable": {"runtime": rt, "progress": progress, "llm": outcome, "seq": _counter()}, "run_id": run_id,
                "run_name": f"rma_analysis {rma_id}", "tags": [f"mode:{mode}", RULES_VERSION],
                "metadata": {"rma_id": rma_id, "as_of": as_of, "mode": mode}})
    claim = state["claim"]
    trace = sorted(state["trace"], key=lambda e: e["order"])
    warnings = list(dict.fromkeys(state["warnings"]))
    if outcome.failed:
        warnings.append("LLM_UNAVAILABLE")      # some sentences are templates; ranking and evidence unchanged
    if outcome.rejected:
        warnings.append("LLM_OUTPUT_REJECTED")  # an LLM sentence had a number not in the facts; template kept
    if outcome.masking_failed:
        warnings.append("MASKING_UNAVAILABLE")  # customer text could not be masked; those sentences are templates
    if ranker.problem():
        warnings.append("CAUSE_RANKER_UNAVAILABLE")  # configured model not loaded; candidates in rule order
    return {
        "rma_id": rma_id, "as_of": as_of, "mode": mode,
        "status": "PARTIAL" if outcome.failed or state.get("failed") else "SUCCEEDED",
        "result": {
            "classification": state["classification"],
            "qa_review": state["qa_review"],
            "trace_summary": {"lot_id": claim.get("lot_id"), "spec_id": claim.get("spec_id"),
                              "part_no": claim.get("reported_part_no")},
            "cause_candidates": [_public(c) for c in state["candidates"]],
            "escape_candidates": state["escapes"],
            "candidate_lots": state["candidate_lots"],
            "recurrence_check": state["recurrence"],
            "existing_issue": state.get("existing_issue"),
            "similar_cases": state["similar"],
            "analysis_plan": state["plan"],
            "incident": state["incident"],
            "cause_comparison": state.get("comparison"),
            "orchestration": orchestration(state, trace),
            "drafts": {"customer_reply": state["customer_reply"], "improvement": state["improvement"],
                       "service_action": state["service_action"], "reply_mode": state["reply_mode"]},
        },
        "trace": [{"step": i, **{k: v for k, v in e.items() if k != "order"}} for i, e in enumerate(trace, 1)],
        "warnings": warnings,
        "langsmith_run_id": str(run_id) if tracing else None,
        "model_versions": {"llm": llm.model_name(), "prompt": PROMPT_VERSION, "rules": RULES_VERSION,
                           "cause_ranker": ranker.active().name if ranker.active() else None,
                           "similar_model": similar_rank.active().name if similar_rank.active() else None},
        "elapsed_ms": round((time.perf_counter() - started) * 1000),
    }


def similar_cases(rma_id, as_of=None, limit=5):
    if not isinstance(limit, int) or not 1 <= limit <= 20:
        raise InvalidInput(f"limit는 1~20입니다: {limit!r}")
    rt = _runtime()
    as_of = _resolve(rt, rma_id, as_of)
    store = rt.store(as_of, rma_id)
    claim = store.claim(rma_id)
    return {"rma_id": rma_id, "as_of": as_of,
            "items": cause_analysis.similar_case_items(rt.masters, store, claim, limit)}


def refresh_cases(reason="POST /cases/refresh"):
    """Reload cases, master tables and the process baseline; the classifier and the chat index are rebuilt next."""
    from . import classifier
    from .runtime import mark_refreshed
    from .. import rag
    count = _runtime().refresh()
    classifier._classifier = None  # rebuilt with the newly labelled intakes on next classify()
    rag.reset()                    # chat retrieval index: rebuilt with the new cases (server: in the background)
    mark_refreshed(reason)
    return count
