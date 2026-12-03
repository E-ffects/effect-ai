"""Screen commands for the agent panel: "지난달 납땜 불량인데 아직 회신 안 한 건 보여줘" -> {path, query} the screen applies.

The screens keep their period and filters in the URL query, so a command is just a navigation. Rules only (no LLM):
the same words always give the same result, nothing is invented, and values outside the lists below are never produced.
The frontend checks the same lists again before it applies anything; Spring drops QUALITY-only keys for CS.

Scope of this first version: period and filters. Dashboard widget layout is not handled.
"""
import calendar
import re
from datetime import date, timedelta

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

MAJORS = [  # (major_name used by the RMA list filter, words)
    ("전기적 불량", ("전기", "쇼트", "단락", "오픈", "단선", "절연", "도통")),
    ("납땜·실장 불량", ("납땜", "실장", "솔더", "브릿지", "냉납")),
    ("구조·적층 불량", ("구조", "적층", "박리", "층간", "디라미", "휨", "워피지")),
    ("외관 불량", ("외관", "스크래치", "변색", "오염", "얼룩")),
    ("치수·가공 불량", ("치수", "가공", "드릴", "홀 ", "외형")),
    ("식별·추적 불량", ("식별", "추적", "마킹", "라벨", "바코드")),
]
SYMPTOM_WORDS = ("쇼트", "오픈", "단선", "브릿지", "냉납", "박리", "스크래치", "변색", "오염", "휨")  # searched with q (minor_name)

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
            any(w in t + " " for _, words in MAJORS for w in words)
            or any(w in t for w in SYMPTOM_WORDS)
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
        part = re.search(r"PCB-[A-Z0-9]+-[A-Z0-9]+", message.upper())
        if part and "product" in spec["keys"]:
            query["product"] = part.group(0)
            parts.append(f"제품 {part.group(0)}")
    if target == "/rmas":
        major = next((name for name, words in MAJORS if any(w in t + " " for w in words)), None)
        if major:
            query["defectType"] = major
            parts.append(f"불량 유형 {major}")
        symptom = next((w for w in SYMPTOM_WORDS if w in t), None)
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
