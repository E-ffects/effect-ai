"""Screen commands for the agent panel: "지난달 납땜 불량인데 아직 회신 안 한 건 보여줘" -> {path, query} the screen applies.

The screens keep their period and filters in the URL query, so a command is just a navigation. Rules only (no LLM):
the same words always give the same result, nothing is invented, and values outside the lists below are never produced.
The frontend checks the same lists again before it applies anything; Spring drops QUALITY-only keys for CS.

Scope of this first version: period and filters. Dashboard widget layout is not handled.
"""
import calendar
import logging
import re
from datetime import date, timedelta
from typing import Literal, Optional

from pydantic import BaseModel

from . import llm
from ..domain_profile import get_profile

log = logging.getLogger(__name__)

# ---- pages: the keys each screen reads from its URL query (frontend views)
PAGES = {
    "/quality/dashboard": {"label": "품질 대시보드", "role": "QUALITY", "keys": ("from", "to")},
    "/cs/dashboard": {"label": "고객대응 대시보드", "role": "CS", "keys": ("from", "to")},
    "/cs/intake": {"label": "반품 접수", "role": "CS", "keys": ()},
    "/quality/approvals": {"label": "원인 판정", "role": "QUALITY", "keys": ()},
    "/rmas": {"label": "RMA 조회", "role": None,
              "keys": ("q", "product", "defectType", "classification", "status", "severity", "recurrence", "from", "to", "overDays")},
    "/quality/patterns": {"label": "불량 패턴 분석", "role": "QUALITY", "keys": ("from", "to", "product")},
    "/quality/recurrence": {"label": "알림 및 재발 관리", "role": "QUALITY", "keys": ("tab",)},
    "/quality/reports": {"label": "AI 보고서", "role": "QUALITY", "keys": ("mode",)},
}
QUALITY_ONLY_KEYS = ("severity", "recurrence")

# words that pick the target screen (checked in order); with none, the current screen is kept
PAGE_WORDS = [
    ("/cs/intake", ("반품 접수", "새 반품", "접수 화면", "접수하")),
    ("/quality/approvals", ("원인 판정", "승인 대기", "판정 대기", "승인 화면", "판정 화면")),
    ("/quality/recurrence", ("알림", "재발 관리", "재발관리")),
    ("/quality/reports", ("보고서",)),
    ("/quality/patterns", ("패턴",)),
    ("/quality/dashboard", ("대시보드", "kpi", "현황")),
    ("/rmas", ("rma", "반품", "목록", "조회", "접수 건", "건 보여", "건만")),
]

def _majors():
    return [(name, tuple(words)) for name, words in (get_profile().get("defect_majors") or [])]


def _symptom_words():
    return tuple(get_profile().get("symptom_words") or ())


def _product_regex():
    return re.compile(get_profile().get("product_code_regex") or r"[A-Z]{2,6}-[A-Z0-9]+-[A-Z0-9]+")


MAJORS = _majors()
SYMPTOM_WORDS = _symptom_words()

CS_STATUS = [("OPEN", ("회신 전", "회신전", "회신 안", "회신하지", "미회신", "접수 상태", "아직 회신")),
             ("RESPONDED", ("회신 완료", "회신했", "회신한", "1차 회신")),
             ("CLOSED", ("처리 완료", "종결", "종료", "완료된", "끝난"))]
CLASSIFICATION = [("INSUFFICIENT_INFO", ("정보 부족", "정보부족")), ("UNCLASSIFIED", ("미분류",)),
                  ("CLASSIFIED", ("분류 완료", "분류된")), ("SYNTHETIC_REFERENCE", ("기존 사례",))]
RECURRENCE_WORDS = [("RECURRENCE", ("재발한", "재발 있", "재발 건", "재발된", "재발 의심", "재발이 의심", "재발 검토")), ("NOT_APPLICABLE", ("재발 없", "재발하지"))]
VALUE_LABELS = {"OPEN": "접수", "RESPONDED": "회신 완료", "CLOSED": "처리 완료", "INSUFFICIENT_INFO": "정보 부족",
                "UNCLASSIFIED": "미분류", "CLASSIFIED": "분류 완료", "SYNTHETIC_REFERENCE": "기존 사례"}  # same labels as the screen
OPEN_WORDS = ("열어", "이동", "가줘", "가고", "보여줘", "보여 줘", "띄워", "보고 싶", "보고싶", "확인하고 싶", "확인하고싶", "들어가")
TABS = ["즐겨찾기", "재발 검토 요청", "원인 확인 요청", "고위험", "급증"]


# ---------- period
def _month_range(year, month):
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _add_months(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def period_of(text, today):
    """(from, to, label) for the first period phrase in text, else None. Dates are never in the future of today."""
    t = text.lower()
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})\s*(?:~|부터|에서|-)\s*(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m:
        a, b = date(*map(int, m.groups()[:3])), date(*map(int, m.groups()[3:]))
        if a <= b:
            return a, b, f"{a}~{b}"
    m = re.search(r"(?:최근|지난)\s*(\d+)\s*(일|주|개월|달)", t)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        start = today - timedelta(days=n - 1) if unit == "일" else today - timedelta(days=7 * n - 1) if unit == "주" \
            else _add_months(today, -n) + timedelta(days=1)
        return start, today, f"최근 {n}{unit}"
    for words, days, label in ((("최근 한 달", "최근 1달", "최근 한달"), 30, "최근 한 달"), (("최근 일주일", "최근 한 주", "최근 1주"), 7, "최근 일주일")):
        if any(w in t for w in words):
            return today - timedelta(days=days - 1), today, label
    if "어제" in t:
        y = today - timedelta(days=1)
        return y, y, "어제"
    if "오늘" in t:
        return today, today, "오늘"
    if re.search(r"지난\s*주|저번\s*주", t):
        mon = today - timedelta(days=today.weekday() + 7)
        return mon, mon + timedelta(days=6), "지난주"
    if re.search(r"이번\s*주", t):
        return today - timedelta(days=today.weekday()), today, "이번 주"
    if re.search(r"지난\s*달|저번\s*달|전월", t):
        last = date(today.year, today.month, 1) - timedelta(days=1)
        a, b = _month_range(last.year, last.month)
        return a, b, "지난달"
    if re.search(r"이번\s*달|금월", t):
        return date(today.year, today.month, 1), today, "이번 달"
    if re.search(r"작년|지난해|전년", t):
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), f"{today.year - 1}년"
    m = re.search(r"([1-4])\s*분기", t)
    if m:
        q = int(m.group(1))
        year = today.year if date(today.year, 3 * q - 2, 1) <= today else today.year - 1
        a = date(year, 3 * q - 2, 1)
        return a, min(_month_range(year, 3 * q)[1], today), f"{year}년 {q}분기"
    if "상반기" in t or "하반기" in t:
        first = "상반기" in t
        year = today.year if date(today.year, 1 if first else 7, 1) <= today else today.year - 1
        a, b = (date(year, 1, 1), date(year, 6, 30)) if first else (date(year, 7, 1), date(year, 12, 31))
        return a, min(b, today), f"{year}년 {'상반기' if first else '하반기'}"
    m = re.search(r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(?:(\d{1,2})\s*일)?", t)
    if m and 1 <= int(m.group(2)) <= 12:
        month = int(m.group(2))
        year = int(m.group(1)) if m.group(1) else (today.year if month <= today.month else today.year - 1)
        a, b = _month_range(year, month)
        if m.group(3):
            day = int(m.group(3))
            if 1 <= day <= b.day:
                a = b = date(year, month, day)
                return a, b, f"{month}월 {day}일"
        return a, min(b, today), f"{year}년 {month}월" if m.group(1) else f"{month}월"
    if re.search(r"올해|금년|이번\s*해", t):
        return date(today.year, 1, 1), today, f"{today.year}년"
    return None


# ---------- one message -> action
def plan(message, page, audience, today):
    """Return {"actions": [...], "answer": "..."} when the message is a screen command, else None."""
    t = message.lower()
    cs = audience == "CS"

    # 특정 RMA 번호로 바로 이동 ("RMA-08927 열어줘", "RMA-08927 상세 보여줘")
    rma_m = re.search(r"\b(RMA-\d{4,6})\b", message.upper())
    if rma_m and any(w in t for w in OPEN_WORDS + ("상세", "이동", "들어가")):
        rma_id = rma_m.group(1)
        return {
            "actions": [{"type": "navigate", "path": f"/rmas/{rma_id}/case", "query": {}, "summary": f"{rma_id} 상세 열기"}],
            "answer": f"{rma_id} 상세 화면을 열었습니다.",
        }

    target = next((p for p, words in PAGE_WORDS if any(w in t for w in words)), None) or (page if page in PAGES else None)
    if target is None:
        # 상세/접수/판정 화면에서도 목록 필터·기간 명령을 내리면 RMA 조회로 이동해 적용
        has_list_cue = (
            any(w in t + " " for _, words in _majors() for w in words)
            or any(w in t for w in _symptom_words())
            or any(w in t for _, words in CS_STATUS + CLASSIFICATION + RECURRENCE_WORDS for w in words)
            or bool(re.search(r"심각도\s*\d|(\d+)\s*일\s*(?:넘|이상|초과|경과)", t))
        )
        if has_list_cue and any(w in t for w in OPEN_WORDS + ("필터", "찾아", "검색")):
            target = "/rmas"
        else:
            return None
    if cs and PAGES[target]["role"] == "QUALITY":
        return None
    if not cs and PAGES[target]["role"] == "CS":
        return None
    if target in ("/quality/dashboard", "/cs/dashboard"):
        target = "/cs/dashboard" if cs else "/quality/dashboard"
    spec = PAGES[target]
    query, parts = {}, []

    period = period_of(message, today)
    if period and "from" in spec["keys"]:
        query["from"], query["to"] = period[0].isoformat(), period[1].isoformat()
        parts.append(f"기간 {period[2]} ({period[0]}~{period[1]})")

    if target in ("/rmas", "/quality/patterns"):
        part = _product_regex().search(message.upper())
        if part and "product" in spec["keys"]:
            query["product"] = part.group(0)
            parts.append(f"제품 {part.group(0)}")
    if target == "/rmas":
        major = next((name for name, words in _majors() if any(w in t + " " for w in words)), None)
        if major:
            query["defectType"] = major
            parts.append(f"불량 유형 {major}")
        symptom = next((w for w in _symptom_words() if w in t), None)
        if symptom:
            query["q"] = symptom
            parts.append(f"증상 '{symptom}'")
        for key, table, label in (("status", CS_STATUS, "처리 상태"), ("classification", CLASSIFICATION, "분류 상태")):
            hit = next((v for v, words in table if any(w in t for w in words)), None)
            if hit:
                query[key] = hit
                parts.append(f"{label} {VALUE_LABELS[hit]}")
        if not cs:
            rec = next((v for v, words in RECURRENCE_WORDS if any(w in t for w in words)), None)
            if rec:
                query["recurrence"] = rec
                parts.append("재발 " + ("있음" if rec == "RECURRENCE" else "해당 없음"))
            sev = re.search(r"심각도\s*(\d{1,2})\s*(?:점)?\s*(?:이상)?", t)
            if sev and 1 <= int(sev.group(1)) <= 9:
                query["severity"] = sev.group(1)
                parts.append(f"심각도 {sev.group(1)}")
        over = re.search(r"(\d+)\s*일\s*(?:넘|이상|초과|경과)", t)
        if over:
            query["overDays"] = over.group(1)
            parts.append(f"경과일 {over.group(1)}일 초과")
    if target == "/quality/recurrence":
        tab = next((x for x in TABS if x in message or x.replace(" ", "") in message.replace(" ", "")), None)
        if tab is None and "급증" in t:
            tab = "급증"
        if tab:
            query["tab"] = tab
            parts.append(f"탭 {tab}")
    if target == "/quality/reports" and "패턴" in t:
        query["mode"] = "pattern"
        parts.append("패턴 보고서")

    # a command changes something, or asks to open another screen ("재발 관리 열어줘"); a question that only mentions a screen is not one
    if not parts and not (any(w in t for w in OPEN_WORDS) and (target != page or target == "/quality/recurrence")):
        return None
    summary = " · ".join(parts)
    name = spec["label"]
    answer = f"{name} 화면에 적용했습니다: {summary}." if parts else f"{name} 화면을 열었습니다."
    return {"actions": [{"type": "navigate", "path": target, "query": query, "summary": summary}], "answer": answer}


# ---------- LLM Tool Router (natural language -> validated screen command or clarify)
class _UiRoute(BaseModel):
    mode: Literal["none", "navigate", "clarify"]
    path: Optional[str] = None
    from_date: Optional[str] = None
    to_date: Optional[str] = None
    product: Optional[str] = None
    defectType: Optional[Literal["전기적 불량", "납땜·실장 불량", "구조·적층 불량", "외관 불량", "치수·가공 불량", "식별·추적 불량"]] = None
    classification: Optional[Literal["INSUFFICIENT_INFO", "UNCLASSIFIED", "CLASSIFIED", "SYNTHETIC_REFERENCE"]] = None
    status: Optional[Literal["OPEN", "RESPONDED", "CLOSED"]] = None
    severity: Optional[int] = None
    recurrence: Optional[Literal["RECURRENCE", "PRE_ACTION_PRODUCT", "PENDING_CAUSE_REVIEW", "NOT_APPLICABLE"]] = None
    overDays: Optional[int] = None
    q: Optional[str] = None
    tab: Optional[Literal["전체", "즐겨찾기", "재발 검토 요청", "원인 확인 요청", "고위험", "급증"]] = None
    report_mode: Optional[Literal["single", "pattern"]] = None
    clarify_question: Optional[str] = None
    clarify_options: list[str] = []


ROUTE_INSTRUCTION = """PCB RMA 품질/CS 시스템의 화면 조작 라우터다. 사용자의 자연어 발화(말투·띄어쓰기 무관)를 보고 화면 이동·필터 적용(navigate), 되묻기(clarify), 또는 일반 질의응답(none) 중 하나를 고른다.

[허용 화면]
- QUALITY 전용: /quality/dashboard(품질 대시보드), /quality/approvals(원인 판정·승인 대기), /quality/patterns(불량 패턴 분석), /quality/recurrence(알림 및 재발 관리, tab: 전체/즐겨찾기/재발 검토 요청/원인 확인 요청/고위험/급증), /quality/reports(AI 보고서, report_mode: single/pattern)
- CS 전용: /cs/dashboard(고객대응 대시보드), /cs/intake(새 반품 접수)
- 공용: /rmas(RMA 조회 — 필터: defectType, classification, status, overDays, product, q, from_date, to_date; QUALITY만 severity 1~9, recurrence), /rmas/RMA-XXXXX/case(특정 RMA 번호 상세)

[판단 기준]
1. navigate: 사용자가 특정 화면을 보거나 열거나, 조건으로 목록을 걸러 보려는 요청 (예: "알림 보자", "급증 알림만 봐봐", "아직 답장 안 한 납땜 불량 띄워봐", "승인할 거 뭐 남았어?", "새 반품 등록할래", "RMA-09479 좀 볼까", "재발 의심 건만 추려봐").
   - 단, 기간("지난달", "최근 7일" 등)이 있으면 오늘 날짜 기준으로 YYYY-MM-DD 형식의 from_date, to_date를 계산해 넣는다.
   - 사용자 역할에 맞지 않는 화면이나 필터(CS에게 QUALITY 화면·severity·recurrence)는 절대 고르지 말고 mode="none"으로 둔다.
2. clarify: 화면 작업 요청이지만 대상이 모호해 한 번 더 물어봐야 할 때 (예: "보고서 뽑아줘" → 단건 vs 패턴).
3. none: 다음의 경우 반드시 mode="none"으로 둔다.
   - 사용자가 현재 보고 있는 대상("이거", "이거뭔데", "이거 뭐야", "이 건", "이 RMA", "이 패턴")에 대해 묻는 질문은 절대 화면을 이동하지 말고 반드시 mode="none"으로 둔다.
   - "지금 들어온 알림 몇 건이야?", "가장 많은 불량 패턴은?", "요즘 반품 현황 요약해줘", "오늘 할 일 뭐야?"처럼 수치·현황·설명을 묻는 질문 (이건 본 답변 단계에서 실시간 데이터로 답하면서 화면도 같이 띄운다)
   - 현재 RMA/패턴의 원인·근거·유사 사례·회신 초안·처리방안을 묻는 질문
   - 업무와 무관한 잡담"""

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RMA_PATH_RE = re.compile(r"^/rmas/RMA-\d{4,6}/case$")
_RECURRENCE_LABELS = {
    "RECURRENCE": "재발",
    "PRE_ACTION_PRODUCT": "조치 전 생산품",
    "PENDING_CAUSE_REVIEW": "원인 재검토",
    "NOT_APPLICABLE": "해당 없음",
}


def _validate_llm_route(route, audience):
    mode = route.get("mode")
    if mode == "clarify":
        q = (route.get("clarify_question") or "").strip()
        opts = [str(o).strip() for o in (route.get("clarify_options") or []) if str(o).strip()][:3]
        if q and opts:
            return {"clarify": True, "answer": q, "suggestions": [{"task": "ask", "label": o} for o in opts]}
        return None
    if mode != "navigate":
        return None

    cs = audience == "CS"
    path = (route.get("path") or "").strip()
    if _RMA_PATH_RE.match(path):
        rma_id = path.split("/")[2]
        return {
            "actions": [{"type": "navigate", "path": path, "query": {}, "summary": f"{rma_id} 상세 열기"}],
            "answer": f"{rma_id} 상세 화면을 열었습니다.",
        }
    if path not in PAGES:
        return None
    spec = PAGES[path]
    if cs and spec["role"] == "QUALITY":
        return None
    if not cs and spec["role"] == "CS":
        return None

    allowed_keys = spec["keys"]
    query, parts = {}, []
    if "from" in allowed_keys and route.get("from_date") and route.get("to_date"):
        f_d, t_d = str(route["from_date"]), str(route["to_date"])
        if _ISO_DATE_RE.match(f_d) and _ISO_DATE_RE.match(t_d) and f_d <= t_d:
            query["from"], query["to"] = f_d, t_d
            parts.append(f"기간 {f_d}~{t_d}")
    if "product" in allowed_keys and route.get("product"):
        prod = str(route["product"]).strip().upper()
        if _product_regex().fullmatch(prod):
            query["product"] = prod
            parts.append(f"제품 {prod}")
    if "defectType" in allowed_keys and route.get("defectType"):
        allowed_majors = {name for name, _ in _majors()}
        if not allowed_majors or route["defectType"] in allowed_majors:
            query["defectType"] = route["defectType"]
            parts.append(f"불량 유형 {route['defectType']}")
    if "q" in allowed_keys and route.get("q"):
        qv = str(route["q"]).strip()[:40]
        if qv:
            query["q"] = qv
            parts.append(f"검색 '{qv}'")
    if "status" in allowed_keys and route.get("status"):
        query["status"] = route["status"]
        parts.append(f"처리 상태 {VALUE_LABELS.get(route['status'], route['status'])}")
    if "classification" in allowed_keys and route.get("classification"):
        query["classification"] = route["classification"]
        parts.append(f"분류 상태 {VALUE_LABELS.get(route['classification'], route['classification'])}")
    if not cs and "recurrence" in allowed_keys and route.get("recurrence"):
        query["recurrence"] = route["recurrence"]
        parts.append(f"재발 판정 {_RECURRENCE_LABELS.get(route['recurrence'], route['recurrence'])}")
    if not cs and "severity" in allowed_keys and route.get("severity") is not None:
        try:
            sev = int(route["severity"])
            if 1 <= sev <= 9:
                query["severity"] = str(sev)
                parts.append(f"심각도 {sev}")
        except (TypeError, ValueError):
            pass
    if "overDays" in allowed_keys and route.get("overDays") is not None:
        try:
            od = int(route["overDays"])
            if 1 <= od <= 365:
                query["overDays"] = str(od)
                parts.append(f"경과일 {od}일 초과")
        except (TypeError, ValueError):
            pass
    if "tab" in allowed_keys and route.get("tab"):
        query["tab"] = route["tab"]
        if route["tab"] != "전체":
            parts.append(f"탭 {route['tab']}")
    if "mode" in allowed_keys and route.get("report_mode") == "pattern":
        query["mode"] = "pattern"
        parts.append("패턴 보고서")

    summary = " · ".join(parts)
    name = spec["label"]
    answer = f"{name} 화면에 적용했습니다: {summary}." if parts else f"{name} 화면을 열었습니다."
    return {"actions": [{"type": "navigate", "path": path, "query": query, "summary": summary}], "answer": answer}


_DEICTIC_SELF = ("이거", "이건", "이 건", "이게", "이 rma", "이 패턴")


def plan_llm(message, page, audience, today, history=None):
    """Rule fast-path first; when no keyword rule hits, use LLM Tool Router (Structured Output) for any natural phrasing."""
    hit = plan(message, page, audience, today)
    if hit:
        return hit
    # RMA/패턴 상세에서 "이거뭔데"처럼 현재 대상을 묻는 질문은 화면 이동 라우터를 타지 않고 바로 현재 대상 답변으로 보낸다
    t = message.lower()
    if page and (page.startswith("/rmas/RMA-") or page == "/quality/patterns"):
        if any(w in t for w in _DEICTIC_SELF) and not any(w in t for _, words in PAGE_WORDS for w in words):
            return None
    if llm.model_name() is None:
        return None
    try:
        facts = {
            "사용자 역할": audience,
            "현재 화면": page or "",
            "오늘": today.isoformat(),
            "질문": message,
        }
        if history:
            facts["이전 대화"] = history[-2:]
        out = llm.generate("ui_route", ROUTE_INSTRUCTION, facts, _UiRoute)
        return _validate_llm_route(out, audience)
    except Exception as exc:
        log.info("ui_actions.plan_llm skipped: %s", exc)
        return None
