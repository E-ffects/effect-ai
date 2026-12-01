"""Cause accuracy by month for the whole year: rule / learned ranker, with and without the QA re-review loop.

    python scripts/eval_combos.py run --ranker off|models/cause_ranker_v6.json|<old model> --name new --out $TMP/x.json
    python scripts/eval_combos.py report $TMP/rule.json $TMP/old.json $TMP/new.json [--out results/x.md]

C = cause agent order only, D = C + QA re-review loop (rma_agent/predictors.py), the same as `rma_agent.evaluate`, per
month of opened_at. Returns whose cause was already known somewhere at their analysis start (same scope as evaluate).
A model's training months are marked: only months it did not train on are a fair test.
"""
import argparse
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RMA_LLM", "off")
os.environ.setdefault("RMA_RAG_EMBEDDING", "off")


def run(a):
    os.environ["RMA_CAUSE_RANKER"] = a.ranker
    from rma_agent.asof import CaseLibrary
    from rma_agent.db import connect
    from rma_agent.evaluate import known_queries, queries, run as run_eval
    from rma_agent.predictors import CauseAgentC, ReviewedAgentD
    from rma_agent.truth import GroundTruth
    from rma_agent import ranker
    model = ranker.active()
    conn = connect(None)
    library, truth = CaseLibrary(conn), GroundTruth(conn)
    opened = dict(conn.execute("select rma_id, opened_at from rma_claim"))
    in_scope, _ = known_queries(conn, queries(conn, a.start), truth)
    out = {"name": a.name, "model": model.name if model else "off",
           "trained_on": (model.model.get("trained_on") if model else None), "months": defaultdict(dict)}
    t = time.time()
    for key, cls in (("C", CauseAgentC), ("D", ReviewedAgentD)):
        for r in run_eval(conn, cls(), in_scope, library, truth):
            m = opened[r["rma_id"]][:7]
            cell = out["months"][m].setdefault(key, {"n": 0, "c1": 0, "c3": 0, "e_n": 0, "e1": 0,
                                                     "same_n": 0, "same1": 0, "other_n": 0, "other1": 0})
            c = r["truth"]["cause"]
            hit1 = r["pred"]["cause"][:1] == [c]
            cell["n"] += 1
            cell["c1"] += hit1
            cell["c3"] += c in r["pred"]["cause"][:3]
            if r["truth"]["equipment"]:
                cell["e_n"] += 1
                cell["e1"] += r["pred"]["equipment"][:1] == [r["truth"]["equipment"]]
            g = "same" if r["group"] == "same_incident" else "other"
            cell[f"{g}_n"] += 1
            cell[f"{g}1"] += hit1
        print(f"{a.name} {key} done ({time.time() - t:.0f}s)", flush=True)
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


def report(a):
    runs = [json.loads(Path(p).read_text(encoding="utf-8")) for p in a.files]
    months = sorted({m for r in runs for m in r["months"]})
    pct = lambda h, n: f"{h / n:.1%}" if n else "-"

    def trained(r, m):
        t = r.get("trained_on") or ""
        if not t:
            return False
        lo, hi = t.split(" <= opened_at < ")
        return lo[:7] <= m < hi[:7]

    def total(r, key, ms, field="c1", n="n"):
        cells = [r["months"][m].get(key) for m in ms if key in r["months"].get(m, {})]
        return sum(c[field] for c in cells), sum(c[n] for c in cells)

    names = [r["name"] for r in runs]
    lines = ["# 원인 정확도 전체 기간 (월별): 규칙 / 학습 재정렬 × 재검토 루프", "",
             "- `scripts/eval_combos.py`. C = 원인 순위만, D = C + QA 재검토 루프(운영 흐름). LLM 끔(순위와 무관), 기존 불량 1순위 올리기 제외",
             "- 대상: 분석 시작 시점에 원인이 이미 알려진 반품(rma_agent.evaluate와 같은 범위). 월 = 접수월",
             "- `*` = 그 모델이 학습에 쓴 달(공정한 평가 아님)", ""]
    for r in runs:
        lines.append(f"- {r['name']}: {r['model']}" + (f" (학습 {r['trained_on']})" if r.get("trained_on") else ""))
    lines += ["", "## 원인@1, 루프 있음 (D)", "",
              "| 월 | 건수 | " + " | ".join(names) + " |", "|---|---:|" + "---:|" * len(names)]
    for m in months:
        n = runs[0]["months"][m]["D"]["n"]
        cells = [pct(r["months"][m]["D"]["c1"], r["months"][m]["D"]["n"]) + ("*" if trained(r, m) else "") for r in runs]
        lines.append(f"| {m} | {n:,} | " + " | ".join(cells) + " |")
    lines += ["", "## 원인@1, 루프 없음 (C)", "",
              "| 월 | 건수 | " + " | ".join(names) + " |", "|---|---:|" + "---:|" * len(names)]
    for m in months:
        n = runs[0]["months"][m]["C"]["n"]
        cells = [pct(r["months"][m]["C"]["c1"], r["months"][m]["C"]["n"]) + ("*" if trained(r, m) else "") for r in runs]
        lines.append(f"| {m} | {n:,} | " + " | ".join(cells) + " |")
    lines += ["", "## 구간 합계 (원인@1 / 원인@3 / 장비@1 / 같은 사건 후속 @1 / 다른 사건 @1)", "",
              "| 구간 | 방식 | 건수 | 원인@1 | 원인@3 | 장비@1 | 같은 사건 | 다른 사건 |", "|---|---|---:|---:|---:|---:|---:|---:|"]
    spans = [("전체", months), ("2026-03~08", [m for m in months if "2026-03" <= m < "2026-09"]),
             ("2026-09~11", [m for m in months if "2026-09" <= m < "2026-12"]), ("2026-12", [m for m in months if m >= "2026-12"])]
    for label, ms in spans:
        for r in runs:
            for key, loop in (("C", "루프 없음"), ("D", "루프 있음")):
                h1, n = total(r, key, ms)
                h3, _ = total(r, key, ms, "c3")
                e1, en = total(r, key, ms, "e1", "e_n")
                s1, sn = total(r, key, ms, "same1", "same_n")
                o1, on = total(r, key, ms, "other1", "other_n")
                mark = "*" if any(trained(r, m) for m in ms) else ""
                lines.append(f"| {label} | {r['name']} + {loop}{mark} | {n:,} | {pct(h1, n)} | {pct(h3, n)} | {pct(e1, en)} | "
                             f"{pct(s1, sn)} | {pct(o1, on)} |")
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--ranker", required=True)
    r.add_argument("--name", required=True)
    r.add_argument("--start", default="2026-01-01")
    r.add_argument("--out", required=True)
    p = sub.add_parser("report")
    p.add_argument("files", nargs="+")
    p.add_argument("--out")
    a = ap.parse_args()
    run(a) if a.cmd == "run" else report(a)


if __name__ == "__main__":
    main()
