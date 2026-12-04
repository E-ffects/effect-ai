"""Data lookups the chat LLM chooses itself (tool calling), for questions the screen's context does not answer.

    rma_info        one return by its number: intake date, customer, symptom, detection stage, QA cause decision
    returns_stats   returns opened in a period, optionally one symptom / cause / customer, counted by symptom,
                    cause or customer

How: the planner (one small structured LLM call, task "chat_plan") reads the question, the screen and what is already
known, and returns up to MAX_CALLS calls. They run on the DB at the screen's today (AsOfStore: nothing later). With
`more` set and time left, a second round sees the first results (a return number found in a count, then its details).
The rows become the chat's facts ("데이터 조회") and evidence; the answer is still written by chat.py's one guarded
call, so the number / code checks hold for everything a tool brought in.

CS: rma_info without the Lot and the cause decision, returns_stats without causes (Spring hides the same).
The planner runs only when it can help (chat.should_plan): a general question, or a question on an RMA / pattern
screen that names another return or asks for counts.
"""
import logging
import re
import time
from collections import Counter
from datetime import date, timedelta
from typing import List, Literal, Optional

from pydantic import BaseModel

from . import llm

log = logging.getLogger(__name__)
MAX_CALLS = 3
MAX_ROUNDS = 2
DEFAULT_DAYS = 30
MAX_DAYS = 400
TOP = 5
RMA_ID = re.compile(r"rma[\s\-_]?0*(\d{3,6})", re.I)
STAGE_NAMES = {"CUSTOMER_IQC": "고객 수입검사", "SMT_REFLOW": "SMT·리플로", "ICT_FUNCTION": "ICT·기능검사",
               "CUSTOMER_RELIABILITY": "고객 신뢰성 시험", "FIELD": "현장 사용"}
INDUSTRY_NAMES = {"AUTOMOTIVE": "차량 전장", "SEMICONDUCTOR": "반도체", "INDUSTRIAL": "산업용"}
GROUP_NAMES = {"symptom": "증상", "cause": "QA 판정 원인", "customer": "고객사"}


class _Call(BaseModel):
    tool: Literal["rma_info", "returns_stats"]
    rma_id: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    group_by: Literal["symptom", "cause", "customer", "none"] = "none"
    symptom: Optional[str] = None
    cause: Optional[str] = None
    customer_id: Optional[str] = None


class _Plan(BaseModel):
    calls: List[_Call] = []
    more: bool = False


PLAN = """품질 시스템 에이전트 패널의 질문에 답하려고 DB 조회를 고른다. 반품 건수·순위·많고 적음·늘고 줄음·기간 현황을 묻거나 특정 RMA를 묻는데 그 값이 '이미 아는 자료'에 없으면 반드시 조회한다. 인사·사용법·반품과 무관한 질문, 기준·용어 설명(예: 블랙패드가 뭐야), 미래 예측만 calls를 빈 배열로 둔다.
도구:
- rma_info(rma_id): 반품 한 건의 접수일·고객사·증상·검출 단계{cause_note}. 질문에 RMA 번호가 있을 때.
- returns_stats(date_from, date_to, group_by, symptom?, cause?, customer_id?): 기간에 접수된 반품 건수와, group_by(symptom 증상 / {cause_group}customer 고객사 / none)별 상위 건수. "몇 건", "가장 많은", "늘었어", "이번 달·지난주·최근 N일" 질문.
규칙:
- 날짜는 YYYY-MM-DD. 오늘은 {today}. '이번 달'은 이달 1일~오늘, '지난달'은 지난달 1일~말일, '최근 N일'은 오늘 포함 N일(오늘-(N-1)일~오늘), 질문에 기간이 없으면 date_from·date_to를 비워 둔다(기본 최근 30일).
- '늘었어/줄었어'처럼 비교가 필요하면 두 기간을 각각 returns_stats로 부른다(최대 {max_calls}개). '많은 편·적은 편·평소보다'처럼 기준이 필요한 질문도 비교 기준으로 지난달(이번 달 질문이면) 또는 직전 같은 길이 기간을 함께 부른다.
- symptom·cause는 아래 이름 그대로 쓴다. 고객사는 ID(예: S02)일 때만 customer_id에 넣는다.
- 첫 조회 결과를 보고 다시 조회해야 하면 more를 true로 한다(예: 건수 상위 RMA의 상세).
- '가장 큰 문제·요즘 이슈·뭐가 많아'처럼 현황을 묻는데 이미 아는 자료에 알림·패턴·대시보드 현황이 없으면 최근 30일 returns_stats를 group_by cause{cs_note}로 부른다.
증상 이름: {symptoms}
{causes_line}"""


def should_plan(message, scope_type, scope_id):
    """Worth a planner call: every general question; on an RMA / pattern screen only one that names another return or
    asks for counts over time (the screen's own analysis answers the rest, with chat_tools for its lot / customer)."""
    if scope_type == "GENERAL":
        return True
    others = {f"RMA-{int(n):05d}" for n in RMA_ID.findall(message)} - {scope_id}
    return bool(others) or any(w in message.lower() for w in COUNT_WORDS)


# A question about counts, not a screen command: "이번 달 쇼트 불량 몇 건이야?" was taken by the screen-command rules
# and answered "대시보드에 적용했습니다" without a number (2026-12-03)
DATA_QUESTION_WORDS = ("몇 건", "몇건", "몇 개", "몇개", "가장 많", "제일 많", "늘었", "줄었", "많은 곳", "많은 건", "얼마나 들어",
                       "얼마나 늘", "얼마나 많", "가장 큰 문제", "제일 큰 문제", "많은 편", "적은 편", "많아?", "많나", "몇 곳", "몇곳",
                       "몇 군데", "how many", "how much", "top cause", "most common",
                       # "반품 건수 알려줘": without these the LLM screen router ran and sometimes answered "검색 '반품 건수'"
                       "건수", "개수", "갯수", "총 몇", "몇 건이", "수 알려", "수는")
# Filters the AI's DB has no column for (CS status, severity, days open, approval): the RMA list screen counts those.
# "회신 전 RMA 몇 건이야?" was answered with the period's total as "회신 전" (stress run, 2026-12-03)
SCREEN_ONLY_FILTERS = ("회신 전", "회신전", "미회신", "회신 완료", "회신 안", "심각도", "경과일", "일 초과", "일 넘", "승인 대기",
                       "판정 대기", "처리 완료", "종결", "정보 부족", "미분류")
COMMAND_WORDS = ("보여줘", "보여 줘", "열어", "띄워", "이동", "가줘", "가 줘", "필터", "적용", "화면으로", "목록")


# A screen is changed only when the message says so (agreed with the frontend, 2026-12-03): without one of these the
# message is a question and gets an answer, never a jump ("이번달반품건수알려줘" was routed to the RMA list by turns).
# Not "알려줘", "뭐야", "몇 건": those ask for an answer.
ROUTE_WORDS = ("보여줘", "보여 줘", "보여주", "열어", "이동", "가줘", "가 줘", "가자", "띄워", "적용", "필터", "화면", "목록",
               "조회해", "조회 해", "찾아줘", "찾아 줘", "보자", "볼래", "보고 싶", "보고싶", "확인하고 싶", "들어가",
               "등록해", "등록하", "등록 화면", "접수해", "접수하", "접수 화면", "open", "show", "go to")


def has_route_word(message):
    t = message.lower()
    return any(w in t for w in ROUTE_WORDS)


def is_data_question(message):
    text = message.lower()
    return any(w in text for w in DATA_QUESTION_WORDS) and not any(w in text for w in COMMAND_WORDS) \
        and not any(w in text for w in SCREEN_ONLY_FILTERS)


# Words that ask for a count itself. On an RMA screen whose lookup (chat._lookup) already answered, only these still run
# the planner: "최근 같은 증상 반품" ran both, and the answer and its evidence named different returns (#57, 2026-12-04)
EXPLICIT_COUNT_WORDS = ("몇 건", "몇건", "건수", "몇 개", "몇개", "개수", "갯수", "통계", "비율", "순위", "추이", "가장 많", "제일 많",
                        "how many")
COUNT_WORDS = ("몇 건", "몇건", "건수", "가장 많", "제일 많", "많이 들어", "늘었", "줄었", "추이", "이번 달", "이번달", "지난달",
               "지난 달", "지난주", "이번 주", "최근 ", "통계", "비율", "top", "순위", "가장 큰 문제", "제일 큰 문제",
               "많은 편", "몇 곳", "how many", "returns", "most")


def default_stats(message, audience, today, rt):
    """The count question's lookup without the planner, when it chose none (or failed): the period in the question
    (else the last 30 days) and a symptom it names. The planner skipped "반품 건수" now and then (2026-12-03)."""
    from . import ui_actions
    period = ui_actions.period_of(message, today)
    call = {"tool": "returns_stats", "group_by": "symptom"}
    if period:
        call["date_from"], call["date_to"] = period[0].isoformat(), period[1].isoformat()
    compact = message.replace(" ", "")
    for s in rt.masters["symptoms"].values():
        head = s["minor_name"].split("(")[0].replace(" ", "")
        if len(head) >= 2 and head in compact:
            call["symptom"], call["group_by"] = s["minor_name"].split("(")[0], "none"
            break
    out = returns_stats(call, rt, today, audience == "CS")
    return {"facts": [out["facts"]], "evidence": out["evidence"], "tools": ["returns_stats"]}


COMPARE_WORDS = ("늘었", "줄었", "많은 편", "적은 편", "평소", "보다", "비교", "추이")


TOP_WORDS = ("가장 많", "제일 많", "많이 들어온", "많이 접수", "제일 자주", "가장 자주", "1위", "top", "most")


def _top_group(message, cs):
    """What a "가장 많은" question ranks: the customer or the cause when it names one (no causes for CS), else the
    symptom. None when it asks for no ranking."""
    t = message.lower()
    if not any(w in t for w in TOP_WORDS):
        return None
    if "고객" in t or "업체" in t:
        return "customer"
    if "원인" in t and not cs:
        return "cause"
    return "symptom"


TOP_FACTS = {"symptom": ("증상별 상위", "증상은"), "customer": ("고객사별 상위", "고객사는"), "cause": ("판정 원인별 상위", "원인은")}


def top_line(message, data, cs):
    """(name, sentence) for the top row a "가장 많은" question asks for, or None. The LLM left it out of 1 answer in 3
    ("11월달 가장 많이 접수 들어온 반품건수 뭐야?", CS, 2026-12-03) though the lookup had it."""
    group = _top_group(message, cs)
    if not group or not data:
        return None
    key, noun = TOP_FACTS[group]
    for f in data.get("facts") or []:
        rows = f.get(key) if isinstance(f, dict) else None
        if rows:
            top = rows[0]
            return top["이름"], f"가장 많이 접수된 {noun} {top['이름']}({top['건수']})예요."
    return None


PERIOD_WORD = re.compile(r"(이번|지난|저번|다음|올|작)\s*(달|주|해|년|월)|\d+\s*월|어제|오늘|올해|작년")


def _vague_recent(message):
    """"요즘", "요새", "최근" with no number: no length asked, so the default window."""
    return any(w in message for w in ("요즘", "요새", "근래")) or ("최근" in message and not re.search(r"최근\s*\d", message))


def _has_period(message):
    from . import ui_actions
    return ui_actions.period_of(message, date.today()) is not None or bool(re.search(r"\d+\s*(일|주|개월|달|월)", message)) \
        or any(w in message for w in ("요즘", "최근", "올해", "작년", "분기", "상반기", "하반기", "이번", "지난", "어제", "오늘"))


def names_other_rma(message, scope_id):
    """The question names a return other than the screen's."""
    return bool({f"RMA-{int(n):05d}" for n in RMA_ID.findall(message)} - {scope_id})


def plan_and_run(message, history, screen, facts, audience, today, rt, deadline, decisions=None):
    """Run the planner and its calls. Returns {"facts": [...], "evidence": [...], "tools": [...]} or None.
    decisions: {rma_id: Spring cause_decision} the screen knows (the screen's RMA), used by rma_info."""
    decisions = decisions or {}
    if llm.model_name() is None:
        return None
    cs = audience == "CS"
    masters = rt.masters
    known = dict(facts)
    results, evidence, tools = [], [], []
    # Return numbers in the question are looked up without asking the planner (it skipped "RMA-07436 원인 뭐였어?")
    named = list(dict.fromkeys(f"RMA-{int(n):05d}" for n in RMA_ID.findall(message)))[:MAX_CALLS]
    looked_up = set(named)
    for rma_id in named:
        out = rma_info(rma_id, rt, today, cs, decisions.get(rma_id))
        results.append(out["facts"])
        evidence += out["evidence"]
        tools.append("rma_info")
    rounds = MAX_ROUNDS if not named or any(w in message for w in COUNT_WORDS) else 0
    for round_no in range(rounds):
        if (round_no or named) and time.monotonic() > deadline:
            break
        instruction = PLAN.format(
            today=today.isoformat(), max_calls=MAX_CALLS,
            cause_note="" if cs else "·QA 판정 원인·Lot",
            cause_group="" if cs else "cause QA 판정 원인 / ", cs_note="" if not cs else "(CS는 symptom)",
            symptoms=", ".join(sorted({s["minor_name"] for s in masters["symptoms"].values()})),
            causes_line="" if cs else "원인 이름: " + ", ".join(sorted({c["cause_name"] for c in masters["causes"].values()})))
        plan = llm.write("chat_plan", instruction,
                         {"질문": message, "이전 대화": history, "화면": screen, "이미 아는 자료": _keys(known),
                          "이번 조회 결과": results}, _Plan, lambda r: [], llm.Outcome())
        calls = [c for c in ((plan or {}).get("calls") or []) if isinstance(c, dict)][:MAX_CALLS]
        top = _top_group(message, cs)
        for c in calls:
            # "11월 가장 많이 들어온 반품": the planner counted the total only and the answer said the top was unknown
            if top and c.get("tool") == "returns_stats" and (c.get("group_by") or "none") == "none" \
                    and not (c.get("symptom") or c.get("cause") or c.get("customer_id")):
                c["group_by"] = top
        stats = [c for c in calls if c.get("tool") == "returns_stats"]
        if stats and any(w in message for w in COMPARE_WORDS):
            from . import ui_actions
            # one period only: "지난달보다 이번 달 늘었어?" names both and period_of picks the first (지난달)
            asked = ui_actions.period_of(message, today) if len(PERIOD_WORD.findall(message)) == 1 else None
            if asked:   # "이번 달 반품 많은 편이에요?": the asked period is the latest call; the planner sent the last
                #         31 days and the answer called them "12월" (1286 vs 202 건, CS 2026-12-03). The baseline stays.
                latest = max(stats, key=lambda c: c.get("date_to") or today.isoformat())
                latest["date_from"], latest["date_to"] = asked[0].isoformat(), asked[1].isoformat()
        if not any(w in message for w in COMPARE_WORDS):
            from . import ui_actions
            asked = ui_actions.period_of(message, today)
            for c in calls:
                if c.get("tool") != "returns_stats":
                    continue
                if asked:   # "2월", "지난달": the calendar month as the screen commands compute it (28/30/31 days)
                    c["date_from"], c["date_to"] = asked[0].isoformat(), asked[1].isoformat()
                elif not _has_period(message) or _vague_recent(message):
                    # no period asked, or only "요즘": always the default 30 days (the planner sent 31 days now and then,
                    # 1126 vs 1077 건, and 1 to 6 months for "요즘 제일 많은 원인은?", 221 vs 211 vs 172 건)
                    c.pop("date_from", None), c.pop("date_to", None)
        if not calls:
            break
        for call in calls:
            if call.get("tool") == "rma_info" and _rma_key(call.get("rma_id")) in looked_up:
                continue   # the number in the question was looked up already: the planner asked for it again (BUG-18)
            if call.get("tool") == "rma_info":
                looked_up.add(_rma_key(call.get("rma_id")))
            try:
                out = run(call, rt, today, cs, decisions)
            except Exception as exc:   # a bad argument or a DB error: that call is skipped, the answer goes on
                log.info("chat tool %s skipped: %s", call.get("tool"), exc)
                continue
            results.append(out["facts"])
            evidence += out["evidence"]
            tools.append(call.get("tool"))
        if not (plan or {}).get("more"):
            break
    if not results:
        return None
    return {"facts": results, "evidence": evidence, "tools": tools}


def _rma_key(raw):
    """The RMA number as rma_info normalises it ("rma7436" -> "RMA-07436")."""
    m = RMA_ID.search(raw or "")
    return f"RMA-{int(m.group(1)):05d}" if m else (raw or "").strip().upper()


def _keys(facts):
    """What the screen already gave (section names only: the planner decides, the writer reads the values)."""
    return sorted(k for k, v in facts.items() if v)


def _end(day):
    return f"{day.isoformat()}T23:59:59+09:00"


def _start(day):
    return f"{day.isoformat()}T00:00:00+09:00"


def _day(raw, default):
    try:
        return date.fromisoformat(str(raw)[:10]) if raw else default
    except ValueError:
        return default


def _match(name, table, field):
    """Codes whose master name contains the given name (or equal its code): "쇼트" -> {ELEC02}."""
    if not name:
        return None
    key = name.replace(" ", "").lower()
    codes = {code for code, row in table.items()
             if code.lower() == key or key in (row.get(field) or "").replace(" ", "").lower()}
    if not codes:
        codes = {code for code, row in table.items()
                 if (row.get(field) or "").split("(")[0].replace(" ", "").lower() in key}
    return codes or set()


def run(call, rt, today, cs, decisions=None):
    tool = call.get("tool")
    if tool == "rma_info":
        return rma_info(call.get("rma_id") or "", rt, today, cs, (decisions or {}).get(_rma_key(call.get("rma_id"))))
    if tool == "returns_stats":
        return returns_stats(call, rt, today, cs)
    raise ValueError(tool)


def rma_info(raw_id, rt, today, cs, decision=None):
    """decision: Spring's cause_decision for this return when the screen has it. A cause QA approved there is the QA
    cause even before the ledger has it: the screen's RMA showed "원인 승인" and this said "아직 원인 판정 전" (#57)."""
    m = RMA_ID.search(raw_id)
    rma_id = f"RMA-{int(m.group(1)):05d}" if m else raw_id.strip().upper()
    store = rt.store(_end(today))
    decided = [] if cs else store.decided_causes(rma_id=rma_id)
    try:
        claim = store.claim(rma_id)
    except KeyError:
        return {"facts": {"조회": f"{rma_id} 반품 정보", "결과": f"{rma_id}는 등록된 반품이 아니에요"}, "evidence": []}
    except Exception:   # FutureDataError: opened after the screen's today
        return {"facts": {"조회": f"{rma_id} 반품 정보", "결과": f"{rma_id}는 기준일({today.isoformat()}) 이후 접수라 아직 없어요"},
                "evidence": []}
    symptoms, causes = rt.masters["symptoms"], rt.masters["causes"]
    label = claim.get("intake_label")
    facts = {"조회": f"{rma_id} 반품 정보", "RMA": rma_id, "접수일": claim["opened_at"][:10],
             "고객사": claim["customer_id"], "업종": INDUSTRY_NAMES.get(claim.get("industry"), claim.get("industry")),
             "증상": symptoms.get(label, {}).get("minor_name", "분류 전") if label else "분류 전",
             "품번": claim.get("reported_part_no"), "검출 단계": STAGE_NAMES.get(claim.get("detection_stage"),
                                                                            claim.get("detection_stage")),
             "불량 수량": f"{claim.get('claimed_defect_qty')}개 / 투입 {claim.get('input_qty')}개"}
    if not cs:
        facts["Lot"] = claim.get("lot_id") or "모름"
        from .chat_tools import ADOPTED
        if decision and decision.get("adopted_cause_code") and decision.get("approval_status") in ADOPTED:
            code = decision["adopted_cause_code"]
            facts["QA 판정 원인"] = causes.get(code, {}).get("cause_name", code)
            when = decision.get("decided_at") or decision.get("approved_at") or ""
            if when:
                facts["판정일"] = str(when)[:10]
        elif decided:
            d = decided[-1]
            facts["QA 판정 원인"] = causes.get(d["cause_code"], {}).get("cause_name", d["cause_code"])
            facts["판정일"] = d["decided_at"][:10]
        else:
            facts["QA 판정 원인"] = "아직 원인 판정 전"
    label_text = f"{rma_id} ({facts['접수일']}, {facts['증상']}" + ("" if cs else f", {facts['QA 판정 원인']}") + ")"
    return {"facts": facts, "evidence": [{"type": "RMA", "rma_id": rma_id, "label": label_text}]}


def returns_stats(call, rt, today, cs):
    until = min(_day(call.get("date_to"), today), today)
    since = _day(call.get("date_from"), until - timedelta(days=DEFAULT_DAYS - 1))   # 30 days with today (was 31)
    if since > until:
        since, until = until, since
    since = max(since, until - timedelta(days=MAX_DAYS))
    store = rt.store(_end(today))
    rows = store.returns_between(_start(since), _end(until))
    symptoms, causes = rt.masters["symptoms"], rt.masters["causes"]
    cond = []
    codes = _match(call.get("symptom"), symptoms, "minor_name")
    if codes is not None:
        rows = [r for r in rows if r["symptom"] in codes]
        cond.append(f"증상 {call['symptom']}" if codes else f"증상 {call['symptom']}(해당 이름 없음)")
    if call.get("customer_id"):
        cid = call["customer_id"].strip().upper()
        rows = [r for r in rows if r["customer_id"] == cid]
        cond.append(f"고객사 {cid}")
    decided = {}
    group = call.get("group_by") or "none"
    if not cs and (group == "cause" or call.get("cause")):
        decided = {d["rma_id"]: d["cause_code"] for d in store.decided_causes(_start(since), _end(until))}
        ccodes = _match(call.get("cause"), causes, "cause_name")
        if ccodes is not None:
            rows = [r for r in rows if decided.get(r["rma_id"]) in ccodes]
            cond.append(f"QA 판정 원인 {call['cause']}" if ccodes else f"원인 {call['cause']}(해당 이름 없음)")
    if cs and group == "cause":
        group = "none"
    ids = sorted({r["rma_id"] for r in rows})
    n = len(ids)
    days = (until - since).days + 1
    facts = {"조회": "기간별 반품 건수", "기간": f"{since.isoformat()} ~ {until.isoformat()} ({days}일)",
             "조건": ", ".join(cond) or "전체", "반품 건수": f"{n}건", "하루 평균": f"{n / days:.1f}건"}
    by_rma = {r["rma_id"]: r for r in rows}
    facts["반품 고객사 수"] = f"{len({r['customer_id'] for r in rows})}곳"
    if group == "symptom" or (group == "none" and codes is None):
        counts = Counter(symptoms.get(by_rma[i]["symptom"], {}).get("minor_name", "분류 전") for i in ids)
        facts["증상별 상위"] = _top(counts, n)
    if group == "customer":
        facts["고객사별 상위"] = _top(Counter(by_rma[i]["customer_id"] for i in ids), n)
    if group == "cause":
        counts = Counter(causes.get(decided[i], {}).get("cause_name", decided[i]) for i in ids if i in decided)
        facts["QA 원인 판정 건수"] = f"{sum(counts.values())}건 (나머지는 아직 원인 판정 전)"
        facts["판정 원인별 상위"] = _top(counts, sum(counts.values()))
    latest = sorted(ids, key=lambda i: by_rma[i]["opened_at"], reverse=True)[:3]
    if latest:
        facts["가장 최근 접수"] = [{"RMA": i, "접수일": by_rma[i]["opened_at"][:10]} for i in latest]
    evidence = [{"type": "RMA", "rma_id": i, "label": f"{i} ({by_rma[i]['opened_at'][:10]} 접수)"} for i in latest]
    return {"facts": facts, "evidence": evidence}


def _top(counts, total):
    return [{"이름": k, "건수": f"{v}건", "비율": f"{v / total:.1%}" if total else "-"} for k, v in counts.most_common(TOP)]


def template(results):
    """Plain sentences from the lookups, when the LLM answer is not usable."""
    out = []
    for f in results:
        if "결과" in f:
            out.append(f["결과"] + ".")
        elif f.get("조회", "").endswith("반품 정보"):
            line = f"{f['RMA']}는 {f['접수일']}에 접수된 {f['증상']} 반품이에요(고객사 {f['고객사']})."
            if f.get("QA 판정 원인"):
                line += f" QA 판정 원인은 {f['QA 판정 원인']}예요." if f["QA 판정 원인"] != "아직 원인 판정 전" else " 아직 원인 판정 전이에요."
            out.append(line)
        else:
            cond = f" {f['조건']} 기준" if f["조건"] != "전체" else ""
            line = f"{f['기간']} 접수 반품은{cond} {f['반품 건수']}이에요."
            top = f.get("판정 원인별 상위") or f.get("증상별 상위") or f.get("고객사별 상위")
            if top:
                line += " 많은 순서는 " + ", ".join(f"{t['이름']} {t['건수']}" for t in top[:3]) + "이에요."
            out.append(line)
    return " ".join(out)
