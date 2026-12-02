"""Weekly drift report: this week's returns against the training period of the served cause model.

    python scripts/drift_report.py --week 2026-11-23 [--db data/pcb_rma_v6.sqlite] [--out-dir DIR]
                                   [--train-start 2026-03-01 --train-end 2026-12-01] [--watch 0.1 --alert 0.2]

Items (one category per return):
  symptom        CS label at intake (symptom_assessment.intake_label)
  customer       customer ID
  part_no        reported part number
  confidence     CS classifier confidence (retrieval, no LLM), bins <0.5, 0.5~0.7, 0.7~0.9, >=0.9
  ai_top1_cause  the analysis' rank-1 cause (real graph, LLM off, served models)
Metrics per item: PSI (population stability index, 1e-4 floor on shares) and, for symptom / customer / part_no, the share
of this week's returns whose value never appeared in the training period.
Verdict: ALERT if any PSI >= --alert (0.2), WATCH if any >= --watch (0.1), else OK. Exit 0 for all three, 1 on an error.
Training period: the served cause model's `trained_on` (RMA_CAUSE_RANKER), unless given. Confidence and the rank-1 cause
need a classification / an analysis per return: the training side uses a fixed random sample (--sample, seed 7).
Outputs hold codes and counts only (no customer text).
"""
import argparse
import json
import math
import os
import random
import re
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))



def batch_env():
    """LLM off and the served models (set in main, not at import: tests import these helpers)."""
    os.environ["RMA_LLM"] = "off"
    os.environ["RMA_RAG_EMBEDDING"] = "off"
    os.environ.setdefault("RMA_CAUSE_RANKER", "models/cause_ranker_v6.json")   # the served default (configmap)


from mlops_common import Batch  # noqa: E402

ITEMS = ["symptom", "customer", "part_no", "confidence", "ai_top1_cause"]
NEW_VALUE_ITEMS = ["symptom", "customer", "part_no"]
FLOOR = 1e-4


def conf_bin(c):
    return "<0.5" if c < 0.5 else "0.5~0.7" if c < 0.7 else "0.7~0.9" if c < 0.9 else ">=0.9"


def psi(expected, actual):
    """PSI between two Counters of categories (shares floored at FLOOR)."""
    ne, na = sum(expected.values()), sum(actual.values())
    if not ne or not na:
        return None
    total = 0.0
    for k in set(expected) | set(actual):
        e, a = max(expected[k] / ne, FLOOR), max(actual[k] / na, FLOOR)
        total += (a - e) * math.log(a / e)
    return round(total, 4)


def train_period(a):
    if a.train_start and a.train_end:
        return a.train_start, a.train_end
    from rma_agent import ranker
    model = ranker.active()
    found = re.findall(r"\d{4}-\d{2}-\d{2}", (model.model.get("trained_on") if model else "") or "")
    if len(found) < 2:
        raise RuntimeError("training period unknown: set --train-start and --train-end (cause model off or without trained_on)")
    return a.train_start or found[0], a.train_end or found[1]


def returns(conn, start, end):
    return [dict(r) for r in conn.execute(
        """select c.rma_id, c.customer_id customer, c.reported_part_no part_no, c.raw_text, c.detection_stage,
                  s.intake_label symptom, s.created_at label_at
           from rma_claim c join rma_item i using(rma_id) join symptom_assessment s using(rma_item_id)
           where c.opened_at >= ? and c.opened_at < ? order by c.opened_at, c.rma_id""", (start, end))]


def model_items(conn, rows):
    """Confidence bin and rank-1 cause per return (skips returns that cannot be analysed yet, e.g. no QA triage)."""
    from rma_agent import run_analysis
    from rma_agent.agents import classifier as cls
    from rma_agent.agents.runtime import load_masters
    from rma_agent.asof import analysis_start
    model = cls.Classifier(conn, load_masters(conn))
    conf, top1, skipped = Counter(), Counter(), 0
    for r in rows:
        out = model.classify(r["raw_text"], r["detection_stage"], as_of=r["label_at"], exclude=r["rma_id"])
        conf[conf_bin(out["confidence"])] += 1
        as_of = analysis_start(conn, r["rma_id"])
        if as_of is None:
            skipped += 1
            continue
        cands = run_analysis(r["rma_id"], as_of=as_of)["result"]["cause_candidates"]
        top1[cands[0]["cause_code"] if cands else "NONE"] += 1
    return conf, top1, skipped


def run(a, b):
    from rma_agent.db import connect
    if a.db:
        os.environ["RMA_DB"] = a.db   # run_analysis opens the runtime's own connection
        os.environ.pop("RMA_DATABASE_URL", None)
    conn = connect(a.db)
    week_start = date.fromisoformat(a.week)
    if week_start.weekday() != 0:
        raise ValueError(f"--week {a.week} is not a Monday")
    week_end = (week_start + timedelta(days=7)).isoformat()
    t_start, t_end = train_period(a)
    train, week = returns(conn, t_start, t_end), returns(conn, a.week, week_end)
    sample = random.Random(7).sample(train, min(a.sample, len(train)))

    dist = {"train": {}, "week": {}}
    for side, rows in (("train", train), ("week", week)):
        for item in NEW_VALUE_ITEMS:
            dist[side][item] = Counter(r[item] or "NONE" for r in rows)
    skipped = {}
    for side, rows in (("train", sample), ("week", week)):
        dist[side]["confidence"], dist[side]["ai_top1_cause"], skipped[side] = model_items(conn, rows)

    metrics, worst = {}, 0.0
    for item in ITEMS:
        tr, wk = dist["train"][item], dist["week"][item]
        p = psi(tr, wk)
        m = {"psi": p, "level": None if p is None else "ALERT" if p >= a.alert else "WATCH" if p >= a.watch else "OK"}
        if item in NEW_VALUE_ITEMS and wk:
            new = sum(v for k, v in wk.items() if k not in tr)
            m["new_value_rate"] = round(new / sum(wk.values()), 4)
            m["new_values"] = sorted(k for k in wk if k not in tr)[:10]
        nt, nw = sum(tr.values()), sum(wk.values())
        if nt and nw:   # categories whose share moved most
            moved = sorted(set(tr) | set(wk), key=lambda k: -abs(wk[k] / nw - tr[k] / nt))[:3]
            m["top_changes"] = [{"value": k, "train_share": round(tr[k] / nt, 4), "week_share": round(wk[k] / nw, 4)}
                                for k in moved]
        metrics[item] = m
        worst = max(worst, p or 0.0)
    b.verdict = "ALERT" if worst >= a.alert else "WATCH" if worst >= a.watch else "OK"
    b.metrics = metrics
    b.extra.update(week={"start": a.week, "end": week_end}, train={"start": t_start, "end": t_end},
                   counts={"week": len(week), "train": len(train), "train_sample": len(sample),
                           "not_analysable": skipped}, thresholds={"watch": a.watch, "alert": a.alert})

    lines = [f"# 분포 변화 주간 리포트 ({a.week} 주): **{b.verdict}**", "",
             f"- 이번 주 {a.week} ~ {week_end} 접수 {len(week):,}건 vs 학습 기간 {t_start} ~ {t_end} {len(train):,}건 "
             f"(확신도·AI 1순위는 학습 기간 표본 {len(sample):,}건)",
             f"- 기준: PSI {a.watch} 이상 WATCH, {a.alert} 이상 ALERT", ""]
    if not week:
        lines += ["- 이번 주 접수가 없습니다 (데이터 적재 지연 여부 확인).", ""]
    lines += ["| 항목 | PSI | 수준 | 새 값 비율 | 많이 바뀐 값 (학습 → 이번 주) |", "|---|---:|---|---:|---|"]
    for item in ITEMS:
        m = metrics[item]
        changes = ", ".join(f"{c['value']} {c['train_share']:.1%}→{c['week_share']:.1%}" for c in m.get("top_changes", []))
        new = f"{m['new_value_rate']:.1%}" if "new_value_rate" in m else "-"
        lines.append(f"| {item} | {m['psi'] if m['psi'] is not None else '-'} | {m['level'] or '-'} | {new} | {changes} |")
    if b.verdict != "OK":
        lines += ["", "WATCH·ALERT: 재학습 검토 신호. 새 증상·고객사·품번이 늘었는지, 분류기 확신도가 낮아졌는지 먼저 확인."]
    b.report = "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--week", required=True, help="Monday of the week (YYYY-MM-DD)")
    ap.add_argument("--db", help="SQLite file (default: RMA_DATABASE_URL, else the local SQLite)")
    ap.add_argument("--out-dir")
    ap.add_argument("--train-start")
    ap.add_argument("--train-end")
    ap.add_argument("--sample", type=int, default=1500)
    ap.add_argument("--watch", type=float, default=0.1)
    ap.add_argument("--alert", type=float, default=0.2)
    a = ap.parse_args()
    batch_env()
    with Batch("drift", a.out_dir, data_until=(date.fromisoformat(a.week) + timedelta(days=7)).isoformat()) as b:
        run(a, b)
    sys.exit(b.exit_code)


if __name__ == "__main__":
    main()
