"""Fixed chat answers for the questions every assistant gets but the data cannot answer, and the term glossary.

A stress run of 109 varied questions (2026-12-03) showed the data questions answered and these answered badly:
  - who / what model / who made you / where is this from / is it accurate: "지금 화면 자료로는 확인이 안 돼요"
  - thanks, praise, complaints, insults, laughter, "응": "확인이 안 돼요" or the out-of-scope sentence
  - today's date, how to use a screen ("분석은 어떻게 시작해?", "새 반품 접수는 어떻게 해요?"): out of scope
  - "?", "뭐", "더 자세히" with nothing before: "확인이 안 돼요"
  - terms ("디스미어가 뭐야?", "ECM이 뭐야", "IPC 기준이 뭐야?"): out of scope (no domain word matched, no search)
These get a rule answer here (no LLM call: the same answer every time, nothing to invent), except terms: the glossary
and the master tables become facts and the chat LLM writes the explanation (it can tie a term to the screen).
"""
import re
from datetime import date

WEEKDAYS = "월화수목금토일"

# General PCB / quality terms (not in the master tables, or shorter than them). Checked by people on the team.
GLOSSARY = {
    "디스미어": "드릴 가공 때 열로 녹아 홀 벽에 눌어붙은 수지 찌꺼기(스미어)를 화학적으로 없애는 공정이에요. 부족하면 내층 동과 홀 도금이 잘 붙지 않아 오픈이나 간헐 오픈이 생길 수 있어요.",
    "블랙패드": "ENIG 표면처리에서 금 아래 니켈층이 과하게 부식돼 검게 변하는 현상이에요. 겉보기엔 정상이어도 납땜 접합이 약해 접합 계면이 떨어져 나가는 불량으로 이어져요.",
    "enig": "무전해 니켈 위에 얇은 치환 금을 입히는 표면처리예요. 평탄하고 납땜성이 좋지만 니켈 부식(블랙패드)에 주의해야 해요.",
    "ecm": "전기화학적 마이그레이션(Electrochemical Migration)이에요. 습기와 전압이 걸린 상태에서 금속 이온이 옮겨 가 도체 사이에 나뭇가지 모양 결정이 자라고, 절연저항 저하나 쇼트로 이어져요.",
    "caf": "Conductive Anodic Filament의 줄임말로, 유리섬유와 수지 경계를 따라 구리 필라멘트가 자라 홀 사이 절연이 깨지는 현상이에요.",
    "ipc": "전자 회로·PCB 업계 표준을 만드는 단체이자 그 규격이에요. 예를 들어 IPC-A-600은 PCB 외관 합격 기준, IPC-6012는 리지드 PCB 성능 규격이에요.",
    "8d": "문제 해결 보고서 형식이에요. 팀 구성, 문제 정의, 임시 조치, 근본 원인, 영구 대책, 대책 검증, 재발 방지, 마무리의 8단계로 고객 불만을 정리해요.",
    "psr": "솔더 레지스트(Photo Solder Resist)예요. 납땜하지 않는 부분을 덮어 회로를 보호하고 납 브릿지를 막는 절연 잉크예요.",
    "smt": "표면 실장 기술이에요. 부품을 PCB 표면에 올리고 리플로로 납땜하는 조립 방식이에요.",
    "리플로": "PCB에 바른 솔더 페이스트를 가열로 녹여 부품을 접합하는 공정이에요. 이때 열로 블리스터나 박리가 드러나기도 해요.",
    "e-test": "완성 PCB의 회로가 끊기거나(오픈) 붙었는지(쇼트) 전기로 확인하는 검사예요.",
    "aoi": "자동 광학 검사예요. 카메라로 회로 패턴을 찍어 결손·잔동 같은 외관 불량을 찾아요.",
    "ict": "In-Circuit Test로, 부품이 실장된 보드의 회로와 부품을 전기적으로 확인하는 검사예요.",
    "ist": "Interconnect Stress Test예요. 열 사이클을 반복해 비아·홀 접속의 신뢰성을 보는 시험으로, 상온 검사로 안 보이는 잠재 결함을 찾아요.",
    "ccl": "동박 적층판으로, 수지를 먹인 유리섬유 양면에 동박을 붙인 PCB 원판이에요.",
    "프리프레그": "수지를 반쯤 굳힌 유리섬유 시트예요. 적층할 때 층과 층 사이를 붙이는 접착층 역할을 해요.",
    "pfmea": "공정 FMEA예요. 공정별로 생길 수 있는 고장을 심각도·발생도·검출도로 평가해 우선 대책을 정하는 방법이에요.",
    "수평 전개": "한 곳에서 찾은 원인과 대책을 같은 문제가 생길 수 있는 다른 설비·제품·라인에도 넓혀 적용하는 거예요.",
    "rma": "고객이 불량품을 반품할 때 만드는 반품 건(Return Material Authorization)이에요. 이 시스템에서는 반품 한 건마다 RMA 번호가 붙어요.",
    "lot": "같은 조건으로 함께 생산된 제품 묶음이에요. 같은 Lot에서 반품이 여러 건 나오면 공정 원인을 의심해요.",
    "재발": "대책을 시행한 뒤 같은 원인으로 불량이 다시 생긴 경우예요. 대책 전에 만든 제품에서 나온 반품은 재발로 보지 않아요.",
    "유출": "공정이나 검사에서 걸러져야 할 불량이 걸러지지 않고 고객에게 나간 거예요. 원인과 별도로 왜 검출하지 못했는지를 봐요.",
    "심각도": "증상마다 정한 위험 점수예요. 점수가 높을수록 고객 영향이 커서 차량 전장 고객 건처럼 사람 승인이 필요해요.",
    "원인 후보": "AI 원인분석이 공정 기록·과거 사례·자재 이력을 근거로 순위를 매긴 원인이에요. 품질관리자가 확인해 확정하기 전까지는 후보예요.",
    "디라미네이션": "층간 박리를 말해요. 적층된 층과 층 사이가 떨어지는 불량으로, 흡습이나 적층 조건 이탈이 원인일 수 있어요.",
    "블리스터": "열을 받은 뒤 PCB 표면이나 층 사이가 부풀어 오르는 불량이에요.",
}
ALIASES = {"e test": "e-test", "etest": "e-test", "전기검사": "e-test", "솔더레지스트": "psr", "솔더 레지스트": "psr",
           "fmea": "pfmea", "층간 박리": "디라미네이션", "8디": "8d"}
# A definition question: the term plus one of these ("디스미어가 뭐야?", "ECM 뜻", "블랙패드란")
DEFINE = re.compile(r"(뭐야|뭐예요|뭔가요|뭐지|뭔데|뭐임|무엇|뜻|의미|란\??$|이란|라는\s*게|설명해|설명 해|차이|what\s+is|what's|meaning)",
                    re.I)


# Words used every day on the screens ("이 RMA 근거 설명해줘", "재발이야?"): a definition only when asked as one
COMMON = {"rma", "lot", "재발", "유출", "심각도", "원인 후보"}


def _term_keys(message):
    t = message.lower()
    keys = []
    for alias, key in ALIASES.items():
        if alias in t:
            keys.append(key)
    for key in GLOSSARY:
        if key in COMMON:
            if re.search(rf"(?<![a-z0-9]){re.escape(key)}\s*(이|가|은|는|란|이란|라는\s?게)?\s*(뭐|무슨\s?뜻|뜻|의미|정의)", t):
                keys.append(key)
        elif re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", t) if key.isascii() else key in t:
            keys.append(key)
    return list(dict.fromkeys(keys))


def term_facts(message, masters, cs):
    """Facts for a definition question, else None: the glossary entries and the cause / symptom master rows named
    (QUALITY gets a cause's mechanism, evidence and standard action; CS only the general glossary)."""
    if not DEFINE.search(message):
        return None
    out = [{"용어": k.upper() if k.isascii() else k, "설명": GLOSSARY[k]} for k in _term_keys(message)]
    compact = message.replace(" ", "")
    for s in (masters or {}).get("symptoms", {}).values():
        names = {s["minor_name"], s["minor_name"].split("(")[0]}
        if any(n and n.replace(" ", "") in compact for n in names) and s.get("inclusion_rules"):
            out.append({"용어": s["minor_name"], "증상 정의": s["inclusion_rules"], "분류": s.get("major_name")})
    named = set()   # cause names in the question, also for CS (removed below even when not explained)
    for c in (masters or {}).get("causes", {}).values():
        if c["cause_name"].replace(" ", "") in compact or c["cause_name"].split("(")[0].replace(" ", "") in compact:
            named |= {c["cause_name"].lower(), c["cause_name"].split("(")[0].strip().lower()}
            if not cs:
                out.append({"용어": c["cause_name"], "발생 메커니즘": c.get("mechanism"),
                            "확정에 필요한 근거": c.get("required_evidence"), "표준 대책": c.get("standard_action")})
    out = out[:4]
    if not out:
        return None
    # only the term itself is asked: "쇼트 원인이 뭐야?", "이번 달 쇼트 뭐야" are data questions, not definitions
    rest = message.lower()
    names = sorted({f["용어"].lower() for f in out} | {f["용어"].split("(")[0].lower() for f in out}
                   | set(_term_keys(message)) | set(ALIASES) | named, key=len, reverse=True)
    for n in names:
        rest = rest.replace(n, " ")
    rest = re.sub(DEFINE, " ", rest)
    rest = re.sub(r"(기준|용어|단어|개념|에\s?대해서?|대해|알려\s?줘|알려\s?주세요|설명|해\s?줘|해\s?주세요|정확히|간단히|쉽게|좀|라는\s?게|"
                  r"사이|차이|줘|주세요|이랑|랑|하고|그리고|이란|란|이가|이|가|은|는|와|과|의|게|건|거|요|가요|예요|[?!.,~\s])", "", rest)
    return None if rest else out


def term_template(facts):
    return " ".join(f"{f['용어']}: {f.get('설명') or f.get('증상 정의') or f.get('발생 메커니즘')}" for f in facts)


# ---------- fixed answers
def _has(compact, words):
    return any(w in compact for w in words)


SELF_WORDS = {
    "WHO": ("너누구", "넌누구", "누구야", "누구세요", "누구니", "정체가", "넌뭐야", "너뭐야", "자기소개", "whoareyou",
            "뭐하는챗봇", "무슨챗봇", "어떤챗봇", "뭐하는봇"),   # "너 뭐 할 수 있어?" is HELP
    "MODEL": ("무슨모델", "어떤모델", "모델이뭐", "모델뭐", "무슨ai", "어떤ai", "gpt", "chatgpt", "챗gpt", "챗지피티", "llm",
              "클로드", "claude", "제미나이", "gemini", "인공지능이야", "ai야"),
    "MAKER": ("누가만들", "누가개발", "만든사람", "만든팀", "개발자누구", "whomadeyou"),
    "SOURCE": ("어디서가져", "어디서나온", "어디서봤", "출처", "어떤자료로", "무슨자료로", "근거로답", "데이터어디서"),
    "ACCURACY": ("답변정확", "정확해?", "정확한거", "정확한가", "믿어도", "믿을수", "신뢰할", "맞는거야", "맞는답", "틀린거아니"),
}
THANKS = ("고마워", "고맙", "감사", "땡큐", "땡스", "thank", "thx", "수고했", "수고하", "수고많", "잘했", "좋았어", "최고", "굿굿",
          "도움됐", "도움이됐", "도움돼", "덕분")
COMPLAINT = ("틀려", "틀렸", "틀린", "이상해", "이상한데", "이상하네", "엉터리", "엉망", "별로", "답답", "못알아", "이해못", "이해를못",
             "헛소리", "왜이래", "제대로", "쓸모없", "구려", "구리네", "실망")
INSULT = ("바보", "멍청", "병신", "ㅂㅅ", "ㅅㅂ", "시발", "씨발", "개새", "꺼져", "닥쳐", "미친", "또라이", "짜증나게")
ACK = re.compile(r"(ㅋ+|ㅎ+|ㅇㅋ|ㅇㅇ|응+|어+|네+|넵|넹|예|오케이|ok(ay)?|알겠(어|어요|습니다)|그래(요)?|좋아(요)?|굿|ㄱㅅ|확인했(어|어요))"
                 r"[\s!~.ㅎㅋ^]*", re.I)
VAGUE = re.compile(r"([?？!.~]+|뭐|음+|흠+|그래서\??|그럼\??|그리고\??|더\s?자세히|자세히|계속|또\??|왜\??|뭐라고\??|어\??)\s*[?？]*",
                   re.I)
FOLLOWUP_VAGUE = ("그래서", "그럼", "그리고", "더 자세히", "더자세히", "자세히", "계속", "또", "왜", "뭐라고")
DATE_WORDS = ("오늘며칠", "오늘몇일", "오늘날짜", "오늘이며칠", "오늘이몇일", "몇월며칠", "몇월몇일", "무슨요일", "오늘무슨요일",
              "지금날짜", "오늘언제")
DATA_HINTS = ("몇", "건수", "rma", "반품", "원인", "불량", "lot", "로트", "고객사", "증상", "쇼트", "오픈")

# a usage question, not "판정 어떻게 됐어?"
HOWTO_ASK = re.compile(r"(어떻게\s?(해|하|써|쓰|봐|보|만들|뽑|시작|접수|등록|초기화|바꾸|바꿔|열|들어가|확인하|작성)|어디서|어디에서|"
                       r"어디로\s?가|어디에\s?있|방법|하려면|하는\s?법|뭘\s?볼\s?수|뭐\s?볼\s?수|뭐가\s?보여|뭐가\s?있어|how\s+(do|to|can))", re.I)
HOWTO = [   # (topic words, QUALITY answer, CS answer or None = same, page to offer)
    (("회신초안", "회신문", "회신작성", "회신어떻게", "회신은어떻게", "답장"),
     "회신 초안은 RMA 상세 화면에서 원인분석이 끝나면 처리방안 제안과 함께 볼 수 있어요. RMA 상세 화면의 채팅에서 '고객에게 뭐라고 회신하면 돼?'라고 물어보시면 초안을 바탕으로 정리해 드려요.",
     None, "/rmas"),
    (("분석시작", "분석은어떻게", "분석어떻게", "분석실행", "분석돌", "분석하려면", "원인분석은", "원인분석어떻게"),
     "원인분석은 RMA 상세 화면에서 '분석 시작'을 누르면 돼요. 끝나면 원인 후보와 근거, 유사 사례, 처리방안이 같은 화면에 보여요.",
     "분석은 RMA 상세 화면에서 '분석 시작'으로 요청할 수 있어요. 끝나면 처리방안과 회신 초안을 같은 화면에서 볼 수 있어요.", "/rmas"),
    (("승인", "판정", "원인확정", "확정은"),
     "원인 판정과 승인은 원인 판정 화면에서 해요. 판정 대기 건을 열어 AI 원인 후보와 근거를 보고 확정하거나 반려하시면 돼요.",
     "원인 판정과 승인은 품질관리자가 원인 판정 화면에서 해요. CS 화면에서는 판정 결과에 따른 처리방안과 회신 초안을 보시면 돼요.",
     "/quality/approvals"),
    (("알림", "재발관리", "재발알림", "재발은어디", "재발어디"),
     "재발 알림은 알림 및 재발 관리 화면에서 봐요. 고위험·재발 검토 요청·원인 확인 요청·급증 탭으로 나뉘어 있어요.",
     "재발 알림은 품질관리자 화면(알림 및 재발 관리)에서 관리해요. CS 화면에서는 RMA 조회에서 건별 진행 상태를 보시면 돼요.",
     "/quality/recurrence"),
    (("보고서", "리포트", "report"),
     "보고서는 AI 보고서 화면에서 만들어요. RMA 한 건의 단건 보고서와 불량 패턴 보고서 중 골라서 볼 수 있어요.",
     "보고서는 품질관리자의 AI 보고서 화면에서 만들어요. CS 화면에서는 RMA 상세의 회신 초안과 처리방안을 보시면 돼요.",
     "/quality/reports"),
    (("반품접수", "새반품", "신규반품", "접수는어떻게", "접수어떻게", "접수하려면", "접수방법", "등록하려면", "반품등록"),
     "새 반품은 CS 담당자가 반품 접수 화면에서 등록해요.",
     "새 반품은 반품 접수 화면에서 고객사, 품번, Lot, 증상과 불량 수량을 넣어 등록하시면 돼요.", "/cs/intake"),
    (("필터", "초기화", "기간바꾸", "기간변경", "기간설정", "조건바꾸"),
     "화면 위쪽 필터에서 기간과 조건을 바꾸거나 초기화할 수 있어요. 채팅에서 '지난달 쇼트 불량 보여줘'처럼 말씀하셔도 기간과 필터를 바꿔 드려요.",
     None, None),
    (("대시보드",),
     "품질 대시보드에서는 기간별 반품 현황과 주요 지표를 한눈에 볼 수 있어요. 채팅에서 '지난달 대시보드 보여줘'처럼 기간을 바꿔 볼 수도 있어요.",
     "고객대응 대시보드에서는 기간별 반품 접수와 회신 진행 현황을 볼 수 있어요.", "/quality/dashboard"),
    (("패턴",),
     "불량 패턴 분석 화면에서 같은 원인으로 묶인 반품 패턴과 관련 설비·Lot, 대책을 볼 수 있어요.",
     "불량 패턴 분석은 품질관리자 화면이에요. CS 화면에서는 RMA 조회로 건별 진행 상태를 보시면 돼요.", "/quality/patterns"),
    (("채팅", "챗봇", "질문은어떻게", "뭘물어", "어떻게물어", "어떻게써", "사용법", "쓰는법"),
     None, None, None),   # the help answer (chat.py)
]


def _self_answer(kind, cs):
    if kind == "WHO":
        return ("저는 품질 시스템의 반품(RMA) 업무 에이전트예요. " +
                ("반품 접수 정보와 기간별 반품 건수를 찾아 드리고, 회신·처리 절차와 화면 이동을 도와드려요."
                 if cs else "반품 건수와 RMA 정보, 원인 판정 내역을 DB에서 찾아 드리고, 원인 기준·용어 설명과 화면 이동도 도와드려요."))
    if kind == "MODEL":
        return ("문장은 생성형 AI 언어 모델이 쓰고, 숫자·RMA 번호·원인 이름은 사내 반품 DB와 분석 결과에 있는 값만 쓰도록 "
                "매번 검사해요. 모델 이름이나 내부 설정은 따로 안내하지 않아요.")
    if kind == "MAKER":
        return "E!ffect 팀이 만든 PCB 반품 품질 시스템의 에이전트예요. 반품 접수부터 원인분석, 회신까지의 업무를 돕도록 만들어졌어요."
    if kind == "SOURCE":
        return ("숫자와 RMA 정보는 사내 반품 DB와 원인분석 결과에서, 용어·기준 설명은 사내 원인·증상 기준과 과거 사례에서 가져와요. "
                "답변마다 쓴 자료를 근거로 함께 붙여요.")
    return ("숫자·RMA 번호·원인 이름은 DB와 분석 결과에 있는 값만 쓰도록 자동으로 검사하고, 근거에 없는 값이 나오면 다시 쓰거나 "
            "기본 문장으로 바꿔요." + ("" if cs else " 다만 원인 후보는 AI 추정이라 최종 판정은 품질관리자가 확인해 주세요."))


def _last_agent_asked(history):
    for t in reversed(history or []):
        if t and t.get("role") != "user":
            text = (t.get("text") or "").strip()
            return text.endswith(("?", "까요", "까요.", "나요?")) or "할까요" in text or "드릴까요" in text
    return False


def fixed(message, cs, history, today, scope_type="GENERAL"):
    """(kind, answer, page or None) for a question with a fixed answer, else None. kind: SELF, THANKS, COMPLAINT,
    INSULT, ACK, VAGUE, DATE, HOWTO, HELP (the chat's help answer)."""
    text = message.strip()
    compact = text.lower().replace(" ", "")
    has_data = any(h in compact for h in DATA_HINTS) or bool(re.search(r"\d", compact))
    for kind, words in SELF_WORDS.items():
        if _has(compact, words) and not has_data:
            return "SELF", _self_answer(kind, cs), None
    if _has(compact, DATE_WORDS):
        return "DATE", f"오늘은 {today.isoformat()}({WEEKDAYS[today.weekday()]})이에요.", None
    if _has(compact, INSULT) and len(compact) <= 20 and not has_data:
        return "INSULT", ("불편하셨다면 죄송해요. 반품·불량·고객 응대 업무라면 RMA 번호나 기간을 넣어 다시 물어봐 주세요. "
                          "최대한 정확히 찾아 드릴게요."), None
    if _has(compact, THANKS) and len(compact) <= 20 and not has_data:
        return "THANKS", "천만에요! 더 궁금한 게 있으면 언제든 물어보세요.", None
    if _has(compact, COMPLAINT) and len(compact) <= 20 and not has_data:
        return "COMPLAINT", ("불편을 드려 죄송해요. 어느 부분이 틀렸는지(건수, 기간, RMA 번호, 원인 등) 알려주시면 다시 확인할게요. "
                             "RMA 번호나 기간을 함께 넣어 주시면 더 정확하게 찾아요."), None
    if ACK.fullmatch(text) and not _last_agent_asked(history):
        return "ACK", "네! 더 필요한 게 있으면 편하게 물어보세요.", None
    if VAGUE.fullmatch(text) and (scope_type == "GENERAL" or not re.search(r"[가-힣]", text) or text.startswith(("음", "흠", "뭐"))) \
            and not (history and any(w in compact for w in (f.replace(" ", "") for f in FOLLOWUP_VAGUE))):
        return "VAGUE", "어떤 걸 도와드릴까요? RMA 번호나 기간(예: 이번 달), 증상을 함께 말씀해 주시면 바로 찾아 드려요.", None
    if HOWTO_ASK.search(text) and not re.search(r"\d", compact):
        for words, quality, cs_text, page in HOWTO:
            if _has(compact, words):
                if scope_type != "GENERAL" and page == "/rmas" and "회신" in "".join(words):
                    continue   # "회신 어떻게 해야 돼?" on an RMA screen: this return's reply draft, not how-to
                if quality is None:
                    return "HELP", None, None
                return "HOWTO", (cs_text or quality) if cs else quality, page
    return None
