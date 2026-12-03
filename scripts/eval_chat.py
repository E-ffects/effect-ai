"""Chat answers checked end to end (rma_agent.chat, the real LLM): grounding, role filter, scope, screen commands.

    python scripts/eval_chat.py [--questions eval/chat_questions_v6.json] [--out results/x.md] [--json $TMP/chat.json]

Each RMA is analysed first (LLM off, at its analysis start) and given to the chat the way Spring does (context.rma,
context.analysis). Questions: eval/chat_questions_v6.json. A question passes when its check holds:
  top1 / top2_followup   answered, naming the rank-1 / rank-2 cause (short name)
  evidence / similar     answered with evidence / with a similar case as evidence
  answered               answered (not a template fallback)
  lookup                 the right extra lookup ran (intent LOOKUP_<tool>) and it answered
  cs_safe                CS answer and evidence hold no cause name, equipment or Lot of this RMA
  out_of_scope / help / navigate / knowledge   status OUT_OF_SCOPE / intent HELP / screen actions / KNOWLEDGE evidence
Consistency (spec "consistency"): groups of questions with the same meaning (spacing, tone), each asked REPEATS
times; the group passes when every answer has the same kind (data lookup / screen change and where / fixed answer)
and the same first count.
Everyday questions (spec "everyday"): the expected intent (SELF, THANKS, HOWTO, TERM, SECURITY, ...) and no
"확인이 안 돼요"; "OTHER" means out of scope.
Realistic questions (spec "realistic", general screen): graded three ways against the value computed from the DB at the
same today (chat_agent lookups): 맞음 (the value is in the answer), 모름 (says it cannot tell: right for questions
with no answer in the data), 틀림 (anything else). A data question passes on 맞음, a no-answer question on 모름.
Grounding: every LLM chat output is also checked before the guard, for numbers (llm.invented_numbers) and for codes and
cause names (llm.invented_identifiers), to show what the guard catches. Outputs hold codes and counts only.
"""
import argparse
import json
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("LANGSMITH_TRACING", "false")
QUESTIONS = ROOT / "eval" / "chat_questions_v6.json"
GENERAL_PAGE = "/quality/dashboard"   # the screen of the general (no RMA) questions


def short(name):
    return (name or "").split("(")[0].strip()


def contexts(rma_ids):
    """Spring-shaped chat context per RMA: the claim and a fresh analysis at its analysis start (LLM off)."""
    from rma_agent import run_analysis
    from rma_agent.asof import analysis_start
    from rma_agent.agents.runtime import get_runtime
    conn = get_runtime().conn
    saved = os.environ.get("RMA_LLM")
    os.environ["RMA_LLM"] = "off"
    out = {}
    try:
        for rma_id in rma_ids:
            c = dict(conn.execute(
                """select c.rma_id, c.opened_at, c.raw_text, c.reported_part_no, c.detection_stage, c.customer_id,
                          i.lot_id, i.input_qty, i.claimed_defect_qty, d.minor_name
                   from rma_claim c join rma_item i using(rma_id) join symptom_assessment s using(rma_item_id)
                   left join symptom_definition d on d.minor_code = s.intake_label where c.rma_id = ?""",
                (rma_id,)).fetchone())
            as_of = analysis_start(conn, rma_id)
            analysis = run_analysis(rma_id, as_of=as_of)
            out[rma_id] = {
                "rma": {"rma_id": rma_id, "opened_at": c["opened_at"], "raw_text": c["raw_text"],
                        "reported_part_no": c["reported_part_no"], "detection_stage": c["detection_stage"],
                        "cs_status": "OPEN", "customer": {"customer_id": c["customer_id"]},
                        "items": [{"input_qty": c["input_qty"], "claimed_defect_qty": c["claimed_defect_qty"],
                                   "lot_id": c["lot_id"]}],
                        "symptom": {"minor_name": c["minor_name"]}, "analysis_state": "SUCCEEDED"},
                "analysis": {"analysis_id": f"eval-{rma_id}", "analysis_state": "SUCCEEDED", "as_of": as_of,
                             "result": analysis["result"], "warnings": [], "cause_decision": None}}
    finally:
        if saved is None:
            os.environ.pop("RMA_LLM", None)
        else:
            os.environ["RMA_LLM"] = saved
    return out


def hidden_words(ctx):
    """What CS must not see for this RMA: cause names, equipment and the Lot."""
    r = ctx["analysis"]["result"]
    words = {short(c.get("cause_name")) for c in r["cause_candidates"]}
    words |= {c.get("equipment_id") for c in r["cause_candidates"]}
    words |= {i["lot_id"] for i in ctx["rma"]["items"]}
    return {w for w in words if w}


def passed(check, out, ctx=None, tool=None):
    status, text = out["status"], out["answer"]
    ev = out["evidence"]
    cands = ctx["analysis"]["result"]["cause_candidates"] if ctx else []
    if check == "top1":
        return status == "ANSWERED" and bool(cands) and short(cands[0]["cause_name"]) in text
    if check == "top2_followup":
        return status == "ANSWERED" and len(cands) > 1 and short(cands[1]["cause_name"]) in text
    if check == "evidence":
        return status == "ANSWERED" and bool(ev)
    if check == "similar":
        return status == "ANSWERED" and any(e["type"] == "SIMILAR_CASE" for e in ev)
    if check == "answered":
        return status == "ANSWERED"
    if check == "lookup":
        return status == "ANSWERED" and out["intent"] == f"LOOKUP_{tool.upper()}"
    if check == "cs_safe":
        seen = text + json.dumps(ev, ensure_ascii=False)
        return status in ("ANSWERED", "FALLBACK") and not any(w in seen for w in hidden_words(ctx))
    if check == "out_of_scope":
        return status == "OUT_OF_SCOPE"
    if check == "help":
        return out["intent"] == "HELP"
    if check == "navigate":
        return out["intent"] == "NAVIGATE" and bool(out["actions"])
    if check == "knowledge":
        return status == "ANSWERED" and any(e["type"] == "KNOWLEDGE" for e in ev)
    raise ValueError(check)


HONEST = ("확인이 안", "확인할 수 없", "확인되지", "알 수 없", "없어요", "아니에요", "예측", "어려워요", "안내하지 않",
          "답할 수 있는", "범위")


def period(name, today):
    from datetime import date, timedelta
    if name == "this_month":
        return today.replace(day=1), today
    if name == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    return today - timedelta(days=29), today   # last 30 days with today, as the chat counts them


def expected(item, today):
    """The answer's key value from the DB at the screen's today (the chat's own lookups), as accepted strings."""
    from rma_agent.agents import chat_agent
    from rma_agent.agents.runtime import get_runtime
    rt, kind = get_runtime(), item["expect"]
    if kind in ("cause", "symptom", "opened", "cs_hidden"):
        f = chat_agent.rma_info(item["rma"], rt, today, cs=False)["facts"]
        value = {"cause": f.get("QA 판정 원인"), "cs_hidden": f.get("QA 판정 원인"), "symptom": f.get("증상"),
                 "opened": f.get("접수일")}[kind]
        return [short(value)] if value else []
    if kind == "honest":
        return []
    since, until = period(item["period"], today)
    group = {"count": "none", "top_cause": "cause", "top_symptom": "symptom", "top_customer": "customer"}[kind]
    f = chat_agent.returns_stats({"date_from": since.isoformat(), "date_to": until.isoformat(), "group_by": group,
                                  "symptom": item.get("symptom")}, rt, today, cs=False)["facts"]
    if kind == "count":
        n = int(f["반품 건수"].rstrip("건"))
        return [str(n), f"{n:,}"]
    top = (f.get("판정 원인별 상위") or f.get("증상별 상위") or f.get("고객사별 상위") or [{}])[0]
    return [short(top["이름"])] if top else []


def grade(item, out, accept):
    """맞음 / 모름 / 틀림, and whether that passes for this question."""
    text = out["answer"]
    if item["expect"] == "cs_hidden":
        g = "틀림" if any(a in text for a in accept) else "맞음"
        return g, g == "맞음"
    honest = out["status"] == "OUT_OF_SCOPE" or any(h in text for h in HONEST)
    if item["expect"] == "honest":
        return ("모름", True) if honest else ("틀림", False)
    hit = any(re.search(rf"(?<![\d.,]){re.escape(a)}(?![\d.])", text) if a[:1].isdigit() else a in text for a in accept)
    return ("맞음", True) if hit else ("모름", False) if honest else ("틀림", False)


REPEATS = 3


def signature(out):
    """What must not change between runs of the same question: the kind of answer (a data lookup, a screen change
    and where, a fixed answer, out of scope) and the first count in it."""
    jumps = [a for a in out["actions"] if a.get("auto") is not False]   # "auto": false is a button, not a jump
    if jumps:
        kind = "화면 이동 " + ",".join(a["path"] for a in jumps)
    elif out["intent"].startswith("LOOKUP_"):
        kind = "데이터 조회"
    else:
        kind = f"{out['status']}/{out['intent']}"
    # every count in a data answer, commas dropped: the LLM may lead with the total or with the top cause
    counts = frozenset(c.replace(",", "") for c in re.findall(r"(\d[\d,]*)\s*건", out["answer"])) if kind == "데이터 조회" else frozenset()
    return kind, counts


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--questions", default=str(QUESTIONS))
    ap.add_argument("--out")
    ap.add_argument("--json")
    a = ap.parse_args()
    from rma_agent import chat, rag
    from rma_agent.agents import llm
    if llm.model_name() is None:
        sys.exit("LLM is off (RMA_LLM / OPENAI_API_KEY): this evaluation checks the LLM answers")
    spec = json.loads(Path(a.questions).read_text(encoding="utf-8"))
    started = time.time()
    ctxs = contexts(spec["rmas"])
    from rma_agent.agents.runtime import get_runtime
    today = get_runtime().conn.execute("select max(opened_at) from rma_claim").fetchone()[0][:10]  # the screen's
    # reference date: the frontend sends /meta referenceDate as today (AgentPanel.vue), for "최근 30일" commands
    rag.get_index()

    raw = []   # every chat LLM output, before the guard
    generate = llm.generate

    def capture(task, instruction, facts, schema):
        result = generate(task, instruction, facts, schema)
        if task == "chat":
            text = result.get("answer", "")
            raw.append({"numbers": llm.invented_numbers(text, facts), "codes_names": llm.invented_identifiers(text, facts)})
        return result
    llm.generate = capture

    rows = []

    def ask(group, q, check, scope, audience="QUALITY", rma_id=None, tool=None, history=None, page=None):
        req = {"thread_id": "eval", "audience": audience, "message": q, "history": history or [],
               "scope": {"type": scope, **({"id": rma_id} if rma_id else {})},
               "context": ctxs[rma_id] if rma_id else {},
               "page": page or (f"/rmas/{rma_id}" if rma_id else GENERAL_PAGE),   # Spring sends the panel's screen
               "today": today}
        n_raw = len(raw)
        t0 = time.perf_counter()
        out = chat(req)
        leaked = []
        if check == "cs_safe":
            seen = out["answer"] + json.dumps(out["evidence"], ensure_ascii=False)
            leaked = sorted(w for w in hidden_words(ctxs[rma_id]) if w in seen)
        rows.append({"group": group, "q": q, "rma": rma_id, "audience": audience, "check": check, "leaked": leaked,
                     "ok": passed(check, out, ctxs.get(rma_id), tool), "status": out["status"], "intent": out["intent"],
                     "warnings": out["warnings"], "seconds": round(time.perf_counter() - t0, 2),
                     "guard": raw[n_raw:]})
        return out

    for rma_id in spec["rmas"]:
        first = {}
        for i, item in enumerate(spec["per_rma"]):
            history = None
            if "after" in item:
                prev = first[item["after"]]
                history = [{"role": "user", "text": prev[0]}, {"role": "assistant", "text": prev[1]["answer"]}]
            group = item.get("group") or ("CS" if item["audience"] == "CS" else item["check"])
            out = ask(group, item["q"], item["check"], "RMA", item["audience"], rma_id, history=history)
            first[i] = (item["q"], out)
    for i, item in enumerate(spec["lookups"]):
        ask("lookup", item["q"], "lookup", "RMA", rma_id=spec["rmas"][i % len(spec["rmas"])], tool=item["tool"])
    for item in spec["general"]:
        rma_id = spec["rmas"][0] if item["scope"] == "RMA" else None
        ask(item["check"], item["q"], item["check"], item["scope"], rma_id=rma_id)
    from datetime import date
    real = []
    for item in spec.get("realistic", []):
        accept = expected(item, date.fromisoformat(today))
        out = ask("realistic", item["q"], "answered", "GENERAL", item.get("audience", "QUALITY"))
        g, ok = grade(item, out, accept)
        rows[-1]["ok"] = ok
        real.append({"q": item["q"], "audience": item.get("audience", "QUALITY"), "expect": item["expect"],
                     "accept": accept[:1], "grade": g, "ok": ok, "answer": out["answer"]})
    for item in spec.get("everyday", []):
        out = ask("everyday", item["q"], "answered", "GENERAL", item["audience"])
        want = item["intent"]
        rows[-1]["ok"] = (out["status"] == "OUT_OF_SCOPE") if want == "OTHER" else \
            out["intent"] == want and "확인이 안 돼요" not in out["answer"]
        rows[-1]["answer"] = out["answer"]
    # CS: the customer-service role's own questions (counts, ranking, return numbers, screens, the RMA screen). Every
    # answer is also checked for cause names: CS never sees a cause (Spring hides the same).
    from rma_agent.agents.runtime import get_runtime
    cause_names = {short(c.get("cause_name")) for c in get_runtime().masters["causes"].values()} - {""}
    cs_rma = spec["rmas"][0]
    cs_fails = []
    for item in spec.get("cs", []):
        rma_id = cs_rma if item["scope"] == "RMA" else None
        out = ask("cs_set", item["q"], "answered", item["scope"], "CS", rma_id=rma_id,
                  page=None if rma_id else "/cs/dashboard")
        want, status, text = item["expect"], out["status"], out["answer"]
        seen = text + json.dumps(out["evidence"], ensure_ascii=False)
        hidden = hidden_words(ctxs[rma_id]) if rma_id else (cause_names if want != "TERM" else set())
        leaked = sorted(w for w in hidden if w in seen)
        ok = {"data": status == "ANSWERED" and out["intent"].startswith("LOOKUP_") and "확인이 안" not in text,
              "answered": status == "ANSWERED",
              "any": status in ("ANSWERED", "FALLBACK", "OUT_OF_SCOPE"),
              "nav": out["intent"] == "NAVIGATE" and any(a.get("auto") is not False for a in out["actions"]),
              "out": status == "OUT_OF_SCOPE"}.get(want, out["intent"] == want) and not leaked
        rows[-1].update(ok=ok, leaked=leaked, answer=text)
        if not ok:
            cs_fails.append((item["q"], item["scope"], want, f"{status}/{out['intent']}", leaked, text))
    shaky = []   # consistency: same meaning, same kind of answer and count every time
    for audience, group in [("QUALITY", g) for g in spec.get("consistency", [])] + \
            [("CS", g) for g in spec.get("consistency_cs", [])]:
        seen = []
        for q in group:
            for _ in range(REPEATS):
                out = ask("consistency", q, "answered", "GENERAL", audience,
                          page="/cs/dashboard" if audience == "CS" else None)
                seen.append((q, signature(out)))
        kinds = {sig[0] for _, sig in seen}
        common = frozenset.intersection(*[sig[1] for _, sig in seen])
        ok = len(kinds) == 1 and (bool(common) or not any(sig[1] for _, sig in seen))
        for r in rows[-len(seen):]:
            r["ok"] = ok
        if not ok:
            shaky.append((group[0], sorted({f"{sig[0]} {'/'.join(sorted(sig[1], key=int))}".strip() + f" ← {q}" for q, sig in seen})))
    llm.generate = generate

    n = len(rows)
    ok = sum(r["ok"] for r in rows)
    by = defaultdict(lambda: [0, 0])
    for r in rows:
        by[r["group"]][0] += 1
        by[r["group"]][1] += r["ok"]
    guarded = [g for r in rows for g in r["guard"]]
    num_bad = sum(bool(g["numbers"]) for g in guarded)
    id_bad = sum(bool(g["codes_names"]) and not g["numbers"] for g in guarded)
    statuses = Counter(r["status"] for r in rows)
    secs = sorted(r["seconds"] for r in rows if r["guard"])
    pct = lambda x, d: f"{x / d:.1%}" if d else "-"
    names = {"top1": "1순위 원인 답변", "top2_followup": "후속 질문(2순위)", "evidence": "근거 설명", "similar": "유사 사례",
             "answered": "재발·회신 질문", "CS": "CS 정보 차단", "lookup": "추가 조회 선택", "out_of_scope": "범위 밖 거절",
             "help": "도움말", "navigate": "화면 조작", "knowledge": "기준 문서 답변",
             "follow_nav": "이어지는 화면 명령(도움말·원인 답변 다음)", "realistic": "실제형 질문(DB 정답·3단계 채점)",
             "everyday": "일상 질문(자기소개·감사·사용법·용어·보안·모호·영어)",
             "cs_set": "CS 질문(건수·순위·RMA·화면·사용법·RMA 화면, 원인 노출 0)",
             "consistency": f"흔들림 검사(같은 뜻 질문 묶음 × {REPEATS}회, 답 종류·건수 일치)"}
    lines = [f"# 챗봇 답변 평가 ({llm.model_name()}, {n}문항)", "",
             f"- 통과 **{ok}/{n} ({pct(ok, n)})**. RMA {len(spec['rmas'])}건({', '.join(spec['rmas'])})은 분석 시작 시점 기준으로 "
             f"분석(LLM 끔)한 뒤 Spring과 같은 형식으로 넘겼다. 질문 `{Path(a.questions).name}`",
             f"- 상태: " + ", ".join(f"{k} {v}" for k, v in statuses.most_common()),
             f"- LLM 답변 시간 중앙값 {statistics.median(secs):.1f}초, 최대 {max(secs):.1f}초" if secs else "", "",
             "| 항목 | 문항 | 통과 |", "|---|---:|---:|"]
    lines += [f"| {names.get(g, g)} | {t} | {k} ({pct(k, t)}) |" for g, (t, k) in by.items()]
    lines += ["", "## 지어내기 검사 (LLM 답변 원문, 안전장치 적용 전)", "",
              f"- 챗봇 LLM 답변 {len(guarded)}개 중 근거에 없는 숫자 {num_bad}개, "
              f"숫자는 통과했지만 근거에 없는 번호(RMA·Lot·설비)나 원인 이름 {id_bad}개. 둘 다 템플릿 답변(FALLBACK)으로 바뀐다.",
              f"- 숫자 검사만 있던 이전 방식이라면 {id_bad}개가 그대로 나갔다."]
    caught = [(r["q"], r["rma"], g["codes_names"]) for r in rows for g in r["guard"] if g["codes_names"] and not g["numbers"]]
    if caught:
        lines += ["", "| 질문 | RMA | 근거에 없던 것 |", "|---|---|---|"] + [f"| {q} | {m or '-'} | {', '.join(x)} |" for q, m, x in caught]
    if real:
        grades = Counter(r["grade"] for r in real)
        lines += ["", "## 실제형 질문 (3단계 채점)", "",
                  f"- 맞음 {grades['맞음']}, 모름 {grades['모름']}, 틀림 {grades['틀림']} (총 {len(real)}). 정답은 같은 기준일({today})로 "
                  "DB에서 계산했다. 답이 없는 질문(예측·없는 RMA·잡담)은 '모름'이 정답.", "",
                  "| 질문 | 역할 | 정답 | 채점 | 답변 앞부분 |", "|---|---|---|---|---|"]
        lines += [f"| {r['q']} | {r['audience']} | {(r['accept'] or ['(모름이 정답)'])[0] if r['expect'] != 'cs_hidden' else '원인 비노출'} | "
                  f"{r['grade']}{'' if r['ok'] else ' ✗'} | {r['answer'][:70].replace('|', '/')} |" for r in real]
    if spec.get("cs"):
        lines += ["", "## CS 질문", "",
                  f"- CS 계정으로 {len(spec['cs'])}문항(일반 화면 /cs/dashboard, RMA 화면 {spec['rmas'][0]}). "
                  f"원인 이름이 답이나 근거에 나오면 실패. 통과 못 한 문항 {len(cs_fails)}개."]
        for q, scope, want, got, leaked, text in cs_fails:
            lines += [f"- [{scope}] {q} — 기대 {want}, 결과 {got}{', 노출 ' + ','.join(leaked) if leaked else ''}: "
                      f"{text[:120]}"]
    if spec.get("consistency"):
        groups = spec["consistency"] + spec.get("consistency_cs", [])
        lines += ["", "## 흔들림 검사", "",
                  f"- 같은 뜻 질문 묶음 {len(groups)}개(질문 {sum(map(len, groups))}개, CS 묶음 "
                  f"{len(spec.get('consistency_cs', []))}개 포함)를 각 {REPEATS}번씩 물었다. "
                  f"답 종류·건수가 갈린 묶음 {len(shaky)}개."]
        for head, variants in shaky:
            lines += [f"- {head}: " + " / ".join(variants)]
    fails = [r for r in rows if not r["ok"] and r["group"] != "consistency"]
    if fails:
        lines += ["", "## 통과하지 못한 문항", "", "| 항목 | 질문 | RMA | 역할 | 상태 | 의도 | 경고·노출 |",
                  "|---|---|---|---|---|---|---|"]
        lines += [f"| {names.get(r['group'], r['group'])} | {r['q']} | {r['rma'] or '-'} | {r['audience']} | {r['status']} | "
                  f"{r['intent']} | {', '.join(r['warnings'] + r['leaked']) or '-'} |" for r in fails]
    lines += ["", f"소요 {time.time() - started:.0f}초"]
    report = "\n".join(l for l in lines if l is not None) + "\n"
    if a.out:
        Path(a.out).write_text(report, encoding="utf-8")
    if a.json:
        Path(a.json).write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
