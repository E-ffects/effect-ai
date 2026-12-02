"""Experiment: QA picks the re-review investigation from what evidence is missing (re-review v2). Not in the service.

    python scripts/exp_recheck_v2.py run --ranker off|<model.json> --name x --out $TMP/x.json
    python scripts/eval_combos.py report $TMP/*.json          (same monthly report)

Today (D, rma_agent/predictors.py): when the leading candidate is not SUFFICIENT, the manufacturing agent always counts
same-symptom returns on lots that shared each candidate's machine (+-2 days) or material lot, and the cause agent
re-ranks with 0.5 x that share. Results by month (results/20261201_cause_by_month_v6.md): follow-ups of an ongoing
incident go up, first returns of a new incident go down.

Variants (each adds to the previous):
  E1  QA asks for an investigation only when the leading candidate lacks production records. If only lab tests are
      missing (returned-part test, comparison sample), no data can answer that: no re-review, order unchanged.
  E2  + the manufacturing agent first checks the incident is ongoing: a candidate's neighbour returns count only when
      there are at least MIN_NEIGHBOURS of them (one other return is not an incident).
  E3  + targeted investigation for candidates without production records: their own process steps are read again with
      a lower bar (|z| >= 2 sigma, or an abnormal machine event within 120 days instead of 60). Found: + RECHECK_PRODUCTION.
After E1 lost most of the loop's gain (December 89.8% -> 82.6%: the loop helps exactly when only lab tests are missing),
the loop is kept for every eligible return and only the gate / targeted investigation are added:
  G2, G3   D + neighbour returns count only from 2 / 3 returns       T   D + targeted investigation
  G2T, G3T G2 / G3 + targeted investigation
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

MIN_NEIGHBOURS = 2
WEAK_Z = 2.0
EVENT_DAYS = 120


def lacks_production(check):
    return any(m.startswith("생산 기록") for m in check["missing"])


def targeted(masters, store, lot_trace, cand):
    """E3: this lot's own record at the candidate's process with a lower bar. Returns a summary or None."""
    from datetime import datetime, timedelta
    pid = masters["causes"].get(cand["cause_code"], {}).get("process_id")
    if not pid:
        return None
    steps = [s for s in lot_trace["steps"] if s["process_id"] == pid]
    for s in steps:
        if s["max_abs_z"] >= WEAK_Z:
            item, z = max(s["z_by_item"].items(), key=lambda kv: abs(kv[1]))
            return f"{s['equipment_id']} {item} {z:+.1f}σ (약한 이탈)"
    eq = {s["equipment_id"] for s in steps}
    if eq:
        for s in steps:
            since = (datetime.fromisoformat(s["started_at"]) - timedelta(days=EVENT_DAYS)).isoformat()
            ev = [e for e in store.equipment_events([s["equipment_id"]], since) if e["result"] == "ABNORMAL"
                  and e["occurred_at"] <= s["started_at"]]
            if ev:
                return f"{s['equipment_id']} {ev[-1]['event_type']} {ev[-1]['occurred_at'][:10]}"
    return None


def make(variant):
    from rma_agent.agents import cause_analysis, manufacturing, qa
    from rma_agent.agents.cs import NOT_CLASSIFIED
    from rma_agent.predictors import Prediction, ReviewedAgentD, _unique

    class Variant(ReviewedAgentD):
        name = f"{variant}_recheck_v2"
        stats = defaultdict(int)

        def predict(self, store, claim):
            if self._conn is not store.conn:
                self._load(store.conn)
            lot = manufacturing.trace(self.masters, store, self.baseline, claim)
            candidates = cause_analysis.rank_causes(self.masters, store, claim, lot, top_k=5)
            if not candidates:
                return Prediction(note="no past case with this label")
            head = [dict(c, evidence=list(c["evidence"])) for c in candidates[:3]]
            review = qa.review(self.masters, store, claim, head, qa.triage(store, claim))
            checks = review["candidate_checks"]
            eligible = (len(head) > 1 and lot.get("lot_id") and claim.get("intake_label") not in NOT_CLASSIFIED
                        and checks[0]["evidence_status"] != "SUFFICIENT")
            if eligible:
                self.stats["eligible"] += 1
            only_production = variant.startswith("E")
            min_n = {"E2": MIN_NEIGHBOURS, "E3": MIN_NEIGHBOURS, "G2": 2, "G3": 3, "G2T": 2, "G3T": 3}.get(variant, 1)
            target = variant in ("E3", "G2T", "G3T", "T")
            if eligible and (not only_production or lacks_production(checks[0])):
                self.stats["loop"] += 1
                found = manufacturing.neighbor_returns(self.masters, store, claim, lot, head)
                if min_n > 1:
                    self.stats["gated"] += sum(0 < v["count"] < min_n for v in found.values())
                    found = {k: (v if v["count"] >= min_n else dict(v, count=0)) for k, v in found.items()}
                if target:
                    for c, k in zip(head, checks):
                        if lacks_production(k) and targeted(self.masters, store, lot, c):
                            k["satisfied"].append("생산 기록 근거 (재조사)")
                            self.stats["targeted_found"] += 1
                cause_analysis.recheck(head, found, checks)
            ordered = head + candidates[3:]
            return Prediction(causes=[c["cause_code"] for c in ordered],
                              processes=_unique(c["process_id"] for c in ordered),
                              equipment=_unique([c["equipment_id"] for c in ordered]
                                                + [e for c in ordered for e in c["other_equipment"]]))
    return Variant()


def run(a):
    os.environ["RMA_CAUSE_RANKER"] = a.ranker
    from rma_agent import ranker
    from rma_agent.asof import CaseLibrary
    from rma_agent.db import connect
    from rma_agent.evaluate import known_queries, queries, run as run_eval
    from rma_agent.truth import GroundTruth
    model = ranker.active()
    conn = connect(None)
    library, truth = CaseLibrary(conn), GroundTruth(conn)
    opened = dict(conn.execute("select rma_id, opened_at from rma_claim"))
    in_scope, _ = known_queries(conn, queries(conn, a.start), truth)
    t = time.time()
    for v in a.variants:
        p = make(v)
        out = {"name": f"{a.name} {v}", "model": model.name if model else "off",
               "trained_on": model.model.get("trained_on") if model else None, "months": defaultdict(dict)}
        for r in run_eval(conn, p, in_scope, library, truth):
            m = opened[r["rma_id"]][:7]
            # stored under "D" so eval_combos.py report reads it as the loop column; "C" left empty
            cell = out["months"][m].setdefault("D", {"n": 0, "c1": 0, "c3": 0, "e_n": 0, "e1": 0,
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
            out["months"][m].setdefault("C", {"n": 0, "c1": 0, "c3": 0, "e_n": 0, "e1": 0,
                                               "same_n": 0, "same1": 0, "other_n": 0, "other1": 0})
        out["stats"] = dict(p.stats)
        Path(f"{a.out}_{v}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{a.name} {v} done ({time.time() - t:.0f}s) {dict(p.stats)}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--ranker", required=True)
    r.add_argument("--name", required=True)
    r.add_argument("--variants", nargs="+", default=["D", "G2", "G3", "T", "G2T"])
    r.add_argument("--start", default="2026-01-01")
    r.add_argument("--out", required=True)
    a = ap.parse_args()
    run(a)


if __name__ == "__main__":
    main()
