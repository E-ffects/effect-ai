"""Recurrence verdict vs recurrence_review (the data's answer), at each return's analysis start.

    python scripts/eval_recurrence.py [--db data/pcb_rma_v5.sqlite] [--out results/x.md]

The answer uses the confirmed cause; the agent only has its leading candidate at analysis start. Every reviewed return
is checked once, against the review row of the action the agent picked (or the latest one when it picked none).
"""
import argparse
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RMA_LLM", "off")
from rma_agent.asof import AsOfStore, CaseLibrary, analysis_start  # noqa: E402
from rma_agent.db import DEFAULT_DB, connect  # noqa: E402
from rma_agent.agents import cause_analysis, manufacturing, qa  # noqa: E402
from rma_agent.agents.runtime import load_masters  # noqa: E402
from rma_agent.tools.process import ProcessBaseline  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out")
    a = ap.parse_args()
    conn = connect(a.db)
    masters, lib, base = load_masters(conn), CaseLibrary(conn), ProcessBaseline(conn)
    reviews = {}
    for item, ca, verdict, at in conn.execute("""select rma_item_id, corrective_action_id, verdict, reviewed_at
                                                 from recurrence_review order by reviewed_at"""):
        reviews.setdefault(item, {})[ca] = verdict
    rma_of = dict(conn.execute("select rma_item_id, rma_id from rma_item"))
    lot_of = dict(conn.execute("select rma_item_id, lot_id from rma_item"))
    opened = dict(conn.execute("select rma_id, opened_at from rma_claim"))
    pairs, statuses = Counter(), Counter()
    per_return = []   # (lot, opened_at, truth, agent status, same-lot follow-up, truth action)
    for item, by_action in reviews.items():
        rma_id = rma_of[item]
        store = AsOfStore(conn, analysis_start(conn, rma_id), lib, subject=rma_id)
        claim = store.claim(rma_id)
        lot = manufacturing.trace(masters, store, base, claim)
        cands = cause_analysis.rank_causes(masters, store, claim, lot, 3)
        review = qa.review(masters, store, claim, cands, qa.triage(store, claim))
        got = qa.recurrence_check(masters, store, claim, lot, cands, review)
        ca = (got["corrective_action"] or {}).get("corrective_action_id")
        truth = by_action.get(ca) or list(by_action.values())[-1]
        pairs[(truth, got["status"])] += 1
        statuses[got["status"]] += 1
        truth_ca = ca if ca in by_action else list(by_action)[-1]
        per_return.append((lot_of[item], opened[rma_id], truth, got["status"], got.get("same_lot_followup"), truth_ca))
    # returns the data does not review for recurrence (e.g. sporadic causes): any verdict other than NOT_APPLICABLE there
    # is a false alarm the table above cannot show
    others, other_lots, other_new = Counter(), set(), 0
    for (item, rma_id) in conn.execute("""select i.rma_item_id, i.rma_id from rma_item i join rma_claim r using(rma_id)
                                          where r.opened_at >= '2026-07-01' order by r.opened_at""").fetchall():
        if item in reviews:
            continue
        store = AsOfStore(conn, analysis_start(conn, rma_id), lib, subject=rma_id)
        claim = store.claim(rma_id)
        lot = manufacturing.trace(masters, store, base, claim)
        cands = cause_analysis.rank_causes(masters, store, claim, lot, 3)
        review = qa.review(masters, store, claim, cands, qa.triage(store, claim))
        got = qa.recurrence_check(masters, store, claim, lot, cands, review)
        others[got["status"]] += 1
        if got["status"] == "RECURRENCE":
            other_lots.add(lot_of[item])
            other_new += not got.get("same_lot_followup")
    n = sum(pairs.values())
    labels = ["RECURRENCE", "PRE_ACTION_PRODUCT", "PENDING_CAUSE_REVIEW"]
    got_labels = labels + ["NOT_APPLICABLE"]
    lines = [f"# 재발 판정 평가: {Path(a.db).name}", "",
             f"- 대상: `recurrence_review`에 있는 반품 {n:,}건, 반품별 분석 시작 시점",
             f"- 일치: **{sum(pairs[(t, t)] for t in labels) / n:.1%}** ({sum(pairs[(t, t)] for t in labels):,}건)", "",
             "| 정답 \\ 에이전트 | " + " | ".join(got_labels) + " | 합계 |", "|---|" + "---:|" * (len(got_labels) + 1)]
    for t in labels:
        row = [pairs[(t, g)] for g in got_labels]
        lines.append(f"| {t} | " + " | ".join(f"{x:,}" for x in row) + f" | {sum(row):,} |")
    for t in labels:
        tot = sum(pairs[(t, g)] for g in got_labels)
        if tot:
            lines.append(f"\n- {t} 재현율 {pairs[(t, t)] / tot:.1%}")
    m = sum(others.values())
    said = sum(pairs[(t, "RECURRENCE")] for t in labels) + others["RECURRENCE"]
    if said:
        lines.append(f"\n- **RECURRENCE 정밀도** (검토 대상이 아닌 반품까지 포함): {pairs[('RECURRENCE', 'RECURRENCE')] / said:.1%} "
                     f"({pairs[('RECURRENCE', 'RECURRENCE')]:,} / {said:,})")
    lines += ["", f"검토 대상이 아닌 반품({m:,}건, 2026-07 이후 접수): " +
              ", ".join(f"{k} {v:,}" for k, v in others.most_common()) +
              f". NOT_APPLICABLE이 아닌 판정(잘못 붙인 판정) {1 - others['NOT_APPLICABLE'] / m:.1%}" if m else ""]
    # Lot and event (corrective action) level: one recurring lot sends many returns, and they are one event
    first = {}
    for lot, at, truth, status, follow, ca in sorted(per_return, key=lambda x: x[1]):
        first.setdefault(lot, (truth, status, ca))
    truth_lots = {lot for lot, at, truth, *_ in per_return if truth == "RECURRENCE"}
    found_lots = {lot for lot, (truth, status, ca) in first.items() if status == "RECURRENCE"}
    truth_events = {ca for lot, at, truth, status, follow, ca in per_return if truth == "RECURRENCE"}
    found_events = {first[lot][2] for lot in found_lots & truth_lots}
    said_lots = found_lots | other_lots
    flagged = [x for x in per_return if x[3] == "RECURRENCE"]
    new_alerts = sum(1 for x in flagged if not x[4]) + other_new
    flagged_lots = {x[0] for x in flagged}
    alerted_lots = {x[0] for x in flagged if not x[4]}
    lines += ["", "## Lot·사건 단위 (같은 Lot의 반품은 한 사건)", "",
              "| 단위 | 정답 재발 | 찾음 | 재현율 |", "|---|---:|---:|---:|",
              f"| 반품 | {sum(pairs[('RECURRENCE', g)] for g in got_labels):,} | {pairs[('RECURRENCE', 'RECURRENCE')]:,} | "
              f"{pairs[('RECURRENCE', 'RECURRENCE')] / max(1, sum(pairs[('RECURRENCE', g)] for g in got_labels)):.1%} |",
              f"| Lot (그 Lot의 첫 반품에서 재발로 판정) | {len(truth_lots)} | {len(found_lots & truth_lots)} | "
              f"{len(found_lots & truth_lots) / max(1, len(truth_lots)):.1%} |",
              f"| 재발 사건 (대책) | {len(truth_events)} | {len(found_events)} | {len(found_events) / max(1, len(truth_events)):.1%} |",
              "", f"- Lot 단위 정밀도: 재발로 판정한 Lot {len(said_lots)}개 중 정답 재발 Lot {len(said_lots & truth_lots)}개 "
              f"({len(said_lots & truth_lots) / max(1, len(said_lots)):.1%})",
              f"- 재발 판정 {len(flagged) + others['RECURRENCE']:,}건 중 같은 Lot 후속 반품을 빼면 새 재발 알림은 {new_alerts:,}건",
              f"- 알림 누락 점검: 재발로 판정한 Lot {len(flagged_lots)}개 중 후속이 아닌 반품이 하나도 없는 Lot "
              f"{len(flagged_lots - alerted_lots)}개. 후속은 같은 Lot의 앞선 반품이 이미 재발로 확정됐을 때만 붙으므로, "
              "이 Lot들은 QA가 이미 재발을 확정한 Lot이다 (검토 누락 아님)"]
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
