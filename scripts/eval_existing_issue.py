"""'기존 불량 추가 반품' (existing_issue) vs the investigation each return was finally linked to, at analysis start.

    python scripts/eval_existing_issue.py [--db data/pcb_rma_v6.sqlite] [--since 2026-10-01] [--out results/x.md]

Answer: investigation_claim (which investigation the return joined) and claim_cause (its applied cause).
- precision: suggested investigation is one the return finally joined / suggested cause is its applied cause
- recall: of returns that finally joined an investigation QA had already applied to a return on the same lot by
  as_of (the clearest "existing defect"), how many got that investigation suggested
- cause@1 before and after moving the suggested cause to rank 1
The re-review loop is not run here (it re-ranks, then the suggested cause is put first again).
"""
import argparse
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RMA_LLM", "off")
from rma_agent.asof import AsOfStore, CaseLibrary, analysis_start  # noqa: E402
from rma_agent.db import DEFAULT_DB, connect  # noqa: E402
from rma_agent.agents import cause_analysis, manufacturing  # noqa: E402
from rma_agent.agents.runtime import load_masters  # noqa: E402
from rma_agent.tools.process import ProcessBaseline  # noqa: E402


def pct(a, b):
    return f"{a / b:.1%}" if b else "-"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--since", default="2026-10-01")
    ap.add_argument("--out")
    a = ap.parse_args()
    conn = connect(a.db)
    masters, lib, base = load_masters(conn), CaseLibrary(conn), ProcessBaseline(conn)
    joined = defaultdict(set)
    for rma_id, inv in conn.execute("select rma_id, investigation_id from investigation_claim"):
        joined[rma_id].add(inv)
    truth_cause = {}
    for rma_id, code in conn.execute("""select i.rma_id, a.cause_code from claim_cause cc
                                        join cause_assessment a using(cause_assessment_id) join rma_item i using(rma_item_id)
                                        where cc.applicability in ('APPLIES', 'APPLIES_PHOTO_ONLY')"""):
        truth_cause[rma_id] = code
    rows = conn.execute("select rma_id from rma_claim where opened_at >= ? order by opened_at", (a.since,)).fetchall()
    n = 0
    said, by_match, inv_ok, cause_ok = 0, Counter(), Counter(), Counter()
    should, found = 0, 0
    promoted, top1_before, top1_after, with_truth = 0, 0, 0, 0
    for (rma_id,) in rows:
        try:
            at = analysis_start(conn, rma_id)
        except KeyError:
            continue
        store = AsOfStore(conn, at, lib, subject=rma_id)
        claim = store.claim(rma_id)
        lot = manufacturing.trace(masters, store, base, claim)
        cands = cause_analysis.rank_causes(masters, store, claim, lot, 3)
        n += 1
        before = cands[0]["cause_code"] if cands else None
        issue = cause_analysis.existing_issue(masters, store, lot, cands)
        promoted += cause_analysis.promote(cands, issue)
        after = cands[0]["cause_code"] if cands else None
        if rma_id in truth_cause:
            with_truth += 1
            top1_before += before == truth_cause[rma_id]
            top1_after += after == truth_cause[rma_id]
        if issue:
            said += 1
            by_match[issue["match"]] += 1
            ok_inv = issue["investigation_id"] in joined[rma_id]
            inv_ok[issue["match"]] += ok_inv
            cause_ok[issue["match"]] += truth_cause.get(rma_id) == issue["cause_code"]
        # the clearest existing defect: QA already applied, on the same lot, the investigation this return joined
        prior = {r["investigation_id"] for r in store.applied_causes([claim["lot_id"]])} if claim.get("lot_id") else set()
        if prior & joined[rma_id]:
            should += 1
            found += bool(issue and issue["investigation_id"] in prior & joined[rma_id])
    lines = [f"# 기존 불량 추가 반품 평가: {Path(a.db).name}", "",
             f"- 대상: {a.since} 이후 접수, 분석 시작 시점 기준 {n:,}건 (재검토 루프 제외)",
             f"- '기존 불량 추가 반품' 제안: {said:,}건 ({pct(said, n)})", "",
             "| 근거 범위 | 제안 | 조사 일치 (정밀도) | 원인 일치 |", "|---|---:|---:|---:|"]
    for m in ("SAME_LOT", "SAME_EQUIPMENT", "SAME_MATERIAL_LOT"):
        if by_match[m]:
            lines.append(f"| {cause_analysis.MATCH_NAMES[m]} | {by_match[m]:,} | {inv_ok[m]:,} ({pct(inv_ok[m], by_match[m])}) | "
                         f"{cause_ok[m]:,} ({pct(cause_ok[m], by_match[m])}) |")
    lines.append(f"| 합계 | {said:,} | {sum(inv_ok.values()):,} ({pct(sum(inv_ok.values()), said)}) | "
                 f"{sum(cause_ok.values()):,} ({pct(sum(cause_ok.values()), said)}) |")
    lines += ["", f"- 재현율 (같은 Lot에 QA 판정이 이미 있는 조사에 결국 묶인 반품 {should:,}건 중 그 조사를 제안): "
                  f"{found:,} ({pct(found, should)})",
              f"- 순위 올림: {promoted:,}건. 원인 1위 적중 (정답 원인 있는 {with_truth:,}건): "
              f"{pct(top1_before, with_truth)} → {pct(top1_after, with_truth)}"]
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
