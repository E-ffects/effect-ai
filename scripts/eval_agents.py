"""Each agent's own decision, checked on past returns through the real graph (run_analysis, LLM off).

    python scripts/eval_agents.py run --start 2026-09-01 --end 2026-10-01 --out $TMP/a.json   (one per month, in parallel)
    python scripts/eval_agents.py report $TMP/*.json [--out results/x.md]

Returns whose cause was already known at their analysis start (rma_agent.evaluate scope). For each: the ranking
(cause@1/@3), the QA verdict, the manufacturing incident judgment, the cause comparison (close call), the CS reply mode,
the orchestrator route. A verdict is useful when its returns behave differently: e.g. close calls should be right less
often at rank 1 but mostly within the top 2, possible no-defect-found should often be no-defect-found.
Fair test months: those the served cause model did not train on (set RMA_CAUSE_RANKER to an older model for Sep~Nov).
"""
import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RMA_LLM", "off")
os.environ.setdefault("RMA_RAG_EMBEDDING", "off")


def run(a):
    from rma_agent import run_analysis
    from rma_agent.db import connect
    from rma_agent.evaluate import known_queries, queries
    from rma_agent.truth import GroundTruth
    conn = connect(None)
    truth = GroundTruth(conn)
    in_scope, _ = known_queries(conn, queries(conn, a.start, a.end), truth)
    rows = []
    for rma_id, as_of, group in in_scope:
        out = run_analysis(rma_id, as_of=as_of)
        r = out["result"]
        codes = [c["cause_code"] for c in r["cause_candidates"]]
        t = truth.answer(rma_id)
        rows.append({"rma": rma_id, "group": group, "ans": t["cause"], "codes": codes,
                     "verdict": r["qa_review"].get("verdict", {}).get("status"), "incident": r["incident"]["status"],
                     "close": bool(r["cause_comparison"] and r["cause_comparison"]["close_call"]),
                     "route": r["analysis_plan"]["route"], "reply": r["drafts"]["reply_mode"],
                     "loop": any(s.get("substeps") for s in out["trace"]),
                     "messages": sum(len(s["messages"]) for s in out["trace"])})
    Path(a.out).write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    print(f"{a.start} {len(rows)}")


def report(a):
    rows = [r for f in a.files for r in json.loads(Path(f).read_text(encoding="utf-8"))]
    n = len(rows)
    pct = lambda x, d: f"{x / d:.1%}" if d else "-"
    hit1 = lambda rs: sum(r["codes"][:1] == [r["ans"]] for r in rs)
    hit2 = lambda rs: sum(r["ans"] in r["codes"][:2] for r in rs)
    hit3 = lambda rs: sum(r["ans"] in r["codes"][:3] for r in rs)
    lines = ["# 에이전트별 판단 점검 (실제 그래프, LLM 끔)", "",
             f"- 대상 {n:,}건 (분석 시점에 원인이 알려진 반품). 원인@1 {pct(hit1(rows), n)}, 원인@3 {pct(hit3(rows), n)}",
             f"- 처음 보는 사건 {pct(hit1([r for r in rows if r['group'] == 'other_incident']), sum(r['group'] == 'other_incident' for r in rows))}, "
             f"같은 사건 후속 {pct(hit1([r for r in rows if r['group'] == 'same_incident']), sum(r['group'] == 'same_incident' for r in rows))}",
             f"- 분석당 에이전트 메시지 평균 {sum(r['messages'] for r in rows) / n:.1f}개, 재검토 루프 {pct(sum(r['loop'] for r in rows), n)}", "",
             "## QA 판정", "", "| 판정 | 건수 | 비율 | 1순위 정답 | 2순위 안 정답 | 실제 재현 불가 |", "|---|---:|---:|---:|---:|---:|"]
    by = defaultdict(list)
    for r in rows:
        by[r["verdict"]].append(r)
    for v, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"| {v} | {len(rs):,} | {pct(len(rs), n)} | {pct(hit1(rs), len(rs))} | {pct(hit2(rs), len(rs))} | "
                     f"{pct(sum(r['ans'] == 'NO_DEFECT_FOUND' for r in rs), len(rs))} |")
    nff = [r for r in rows if r["ans"] == "NO_DEFECT_FOUND"]
    lines.append(f"\n실제 재현 불가 {len(nff)}건 중 '재현 불가 가능성' 판정 {sum(r['verdict'] == 'POSSIBLE_NO_DEFECT' for r in nff)}건")
    lines += ["", "## 제조 판단: 진행 중 사건", "", "| 판단 | 건수 | 1순위 정답 | 실제 같은 사건 후속 비율 |", "|---|---:|---:|---:|"]
    for s in ("ONGOING", "NEW", "UNKNOWN"):
        rs = [r for r in rows if r["incident"] == s]
        lines.append(f"| {s} | {len(rs):,} | {pct(hit1(rs), len(rs))} | {pct(sum(r['group'] == 'same_incident' for r in rs), len(rs))} |")
    lines += ["", "## 원인분석: 1·2순위 박빙", "", "| | 건수 | 1순위 정답 | 2순위 안 정답 |", "|---|---:|---:|---:|"]
    for label, rs in (("박빙", [r for r in rows if r["close"]]), ("박빙 아님", [r for r in rows if not r["close"]])):
        lines.append(f"| {label} | {len(rs):,} | {pct(hit1(rs), len(rs))} | {pct(hit2(rs), len(rs))} |")
    lines += ["", "## 총괄 경로 / CS 회신 방향", "",
              "- 경로: " + ", ".join(f"{k} {v:,}" for k, v in Counter(r["route"] for r in rows).most_common()),
              "- 회신: " + ", ".join(f"{k} {v:,}" for k, v in Counter(r["reply"] for r in rows).most_common())]
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--start", required=True)
    r.add_argument("--end")
    r.add_argument("--out", required=True)
    p = sub.add_parser("report")
    p.add_argument("files", nargs="+")
    p.add_argument("--out")
    a = ap.parse_args()
    run(a) if a.cmd == "run" else report(a)


if __name__ == "__main__":
    main()
