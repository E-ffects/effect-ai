"""Regression gate before a deploy: the numbers that must not drop, against eval/baseline.json.

    python scripts/eval_gate.py [--db data/pcb_rma_v6.sqlite] [--baseline eval/baseline.json] [--out-dir DIR]
    python scripts/eval_gate.py --write-baseline        (after an intended change: new values, same tolerances; in a PR)

What it measures (LLM off, the served models; the fixed window in the baseline, default 2026-10-01 ~ 2026-12-01):
  cause@1, cause@3        the real graph (run_analysis) on returns whose cause was known at their analysis start
  recurrence_match        recurrence_check status = recurrence_review verdict (that action's row, else the latest), on
                          the window's reviewed returns
  classify_accuracy       CS classification, retrieval only (no LLM), each text as of its own labelling time
  pii_min_recall          masking recall of the weakest kind on eval/pii_mail_v1.json (synthetic mails)
  pii_protected_lost      domain tokens the masking removed (must not grow)
  pii_left_contacts       email / phone patterns left after masking (must stay 0)
A metric fails when it is worse than the baseline by more than its tolerance. Verdict PASS (exit 0) or FAIL (exit 2);
exit 1 when it cannot run (database, masking model missing, ...).
Data: the evaluation snapshot (SQLite) the baseline was measured on; the CI downloads it (docs/mlops.md). The served
cause model has seen part of the window (trained to 2026-12-01): the numbers are for comparing versions, not accuracy.
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))



def batch_env():
    """LLM off and the served models (set in main, not at import: tests import these helpers)."""
    os.environ["RMA_LLM"] = "off"
    os.environ["RMA_RAG_EMBEDDING"] = "off"
    os.environ.setdefault("RMA_CAUSE_RANKER", "models/cause_ranker_v6.json")   # the served default (configmap)


from mlops_common import EXIT_FAIL, Batch  # noqa: E402

BASELINE = ROOT / "eval" / "baseline.json"
DEFAULT_TOLERANCE = {"cause@1": 0.01, "cause@3": 0.005, "recurrence_match": 0.02, "classify_accuracy": 0.01,
                     "pii_min_recall": 0.005, "pii_protected_lost": 0, "pii_left_contacts": 0}
LOWER_IS_BETTER = {"pii_protected_lost", "pii_left_contacts"}


def measure(db, start, end):
    from rma_agent import run_analysis, ranker
    from rma_agent.db import connect
    from rma_agent.evaluate import known_queries, queries
    from rma_agent.truth import GroundTruth
    from rma_agent.asof import analysis_start
    if ranker.problem():
        raise RuntimeError(f"cause ranker not loaded: {ranker.problem()}")
    if db:
        os.environ["RMA_DB"] = db   # run_analysis opens the runtime's own connection
        os.environ.pop("RMA_DATABASE_URL", None)
    conn = connect(db)
    truth = GroundTruth(conn)
    in_scope, _ = known_queries(conn, queries(conn, start, end), truth)
    m, done = {}, {}
    hit1 = hit3 = 0
    for rma_id, as_of, _ in in_scope:
        r = run_analysis(rma_id, as_of=as_of)["result"]
        done[rma_id] = r
        codes = [c["cause_code"] for c in r["cause_candidates"]]
        answer = truth.answer(rma_id)["cause"]
        hit1 += codes[:1] == [answer]
        hit3 += answer in codes[:3]
    n = len(in_scope)
    m["cause@1"], m["cause@3"] = round(hit1 / n, 4), round(hit3 / n, 4)
    counts = {"cause_n": n}

    reviews = {}
    for item, rma_id, ca, verdict in conn.execute(
            """select v.rma_item_id, i.rma_id, v.corrective_action_id, v.verdict
               from recurrence_review v join rma_item i using(rma_item_id) join rma_claim c using(rma_id)
               where c.opened_at >= ? and c.opened_at < ? order by v.reviewed_at""", (start, end)):
        reviews.setdefault(rma_id, {})[ca] = verdict
    same = 0
    for rma_id, by_action in reviews.items():
        r = done.get(rma_id) or run_analysis(rma_id, as_of=analysis_start(conn, rma_id))["result"]
        got = r["recurrence_check"]
        ca = (got.get("corrective_action") or {}).get("corrective_action_id")
        same += got["status"] == (by_action.get(ca) or list(by_action.values())[-1])
    m["recurrence_match"] = round(same / len(reviews), 4) if reviews else None
    counts["recurrence_n"] = len(reviews)

    from rma_agent.agents import classifier as cls
    from rma_agent.agents.runtime import load_masters
    from rma_agent.evaluate_classify import claims, predicted
    model = cls.Classifier(conn, load_masters(conn))
    rows = claims(conn, start, end)
    ok = sum(predicted(model.classify(x["raw_text"], x["detection_stage"], as_of=x["created_at"], exclude=x["rma_id"]))
             == x["intake_label"] for x in rows)
    m["classify_accuracy"] = round(ok / len(rows), 4)
    counts["classify_n"] = len(rows)

    import eval_pii_mail
    from rma_agent import privacy
    os.environ["RMA_MASKING"] = "on"   # the served setting: rules + dictionary + NER model
    if privacy.status()["ner"] == "missing":
        raise RuntimeError(f"masking model missing in {privacy.model_dir()}: run `python -m rma_agent.privacy fetch` first")
    mails = json.loads(eval_pii_mail.SET.read_text(encoding="utf-8"))["mails"]
    pii = eval_pii_mail.masking(mails)
    m["pii_min_recall"] = min(pii["recall"].values())
    m["pii_protected_lost"] = int(pii["protected_lost"].split("/")[0])
    m["pii_left_contacts"] = len(pii["left_contacts"])
    counts["pii_mails"] = len(mails)
    return m, counts, {"cause_ranker": ranker.active().name if ranker.active() else None}


def compare(measured, baseline):
    rows, failed = [], []
    for name, spec in baseline["metrics"].items():
        base, tol, got = spec["value"], spec["tolerance"], measured.get(name)
        if got is None or base is None:
            ok = got == base
        elif name in LOWER_IS_BETTER:
            ok = got <= base + tol
        else:
            ok = got >= base - tol
        rows.append((name, base, tol, got, ok))
        if not ok:
            failed.append(name)
    return rows, failed


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", help="evaluation SQLite snapshot (default: RMA_DATABASE_URL, else the local SQLite)")
    ap.add_argument("--baseline", default=str(BASELINE))
    ap.add_argument("--out-dir")
    ap.add_argument("--write-baseline", action="store_true", help="write the measured values as the new baseline")
    a = ap.parse_args()
    batch_env()
    path = Path(a.baseline)
    baseline = json.loads(path.read_text(encoding="utf-8")) if path.exists() else \
        {"window": {"start": "2026-10-01", "end": "2026-12-01"}, "metrics": {}}
    start, end = baseline["window"]["start"], baseline["window"]["end"]
    with Batch("eval_gate", a.out_dir, data_until=end) as b:
        measured, counts, models = measure(a.db, start, end)
        b.extra.update(window=baseline["window"], counts=counts, models=models)
        if a.write_baseline:
            old = baseline.get("metrics", {})
            baseline["metrics"] = {k: {"value": v, "tolerance": old.get(k, {}).get("tolerance", DEFAULT_TOLERANCE[k]),
                                       "lower_is_better": k in LOWER_IS_BETTER} for k, v in measured.items()}
            baseline.update(counts=counts, models=models, data=Path(a.db).name if a.db else "RMA_DATABASE_URL / local")
            path.write_text(json.dumps(baseline, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        rows, failed = compare(measured, baseline)
        b.verdict = "FAIL" if failed else "PASS"
        b.exit_code = EXIT_FAIL if failed else 0
        b.metrics = {name: {"value": got, "baseline": base, "tolerance": tol, "pass": ok}
                     for name, base, tol, got, ok in rows}
        b.extra["failed"] = failed
        lines = [f"# 회귀 평가 관문: **{b.verdict}**", "",
                 f"- 구간 {start} ~ {end}, LLM 끔, 원인 모델 {models['cause_ranker']}",
                 f"- 건수: 원인 {counts['cause_n']:,}, 재발 {counts['recurrence_n']:,}, 분류 {counts['classify_n']:,}, "
                 f"마스킹 메일 {counts['pii_mails']}", "",
                 "| 지표 | 기준 | 허용폭 | 이번 | 통과 |", "|---|---:|---:|---:|---|"]
        lines += [f"| {n} | {bv} | {t} | {g} | {'O' if ok else '**X**'} |" for n, bv, t, g, ok in rows]
        if a.write_baseline:
            lines += ["", f"기준값을 이번 측정값으로 갱신: `{path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}`"]
        b.report = "\n".join(lines) + "\n"
    sys.exit(b.exit_code)


if __name__ == "__main__":
    main()
