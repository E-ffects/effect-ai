"""Monthly retraining of the two learned models, replaced only when the new one is clearly better.

    python scripts/retrain.py [--until 2026-12-01] [--out-dir results/retrain_20261201] [--only cause|similar] [--apply]

Models: cause ranker (rma_agent/ranker.py, reorders the top 3 cause candidates) and similar-case model
(rma_agent/similar_rank.py, blended similarity). QA-approved cases reach the analysis at once (case library, RAG); only
these two models are fixed until retrained.

Steps (--until U, check month M = the month before U):
1. Candidate = the same training, on returns opened before M (so M is unseen by it).
2. Check on M, through the serving code: current model vs candidate (cause@1/@3; similar Hit@1/@5).
   The current model is the served one: RMA_CAUSE_RANKER / RMA_SIMILAR_MODEL (the configmap), else the defaults.
3. Verdict, three ways (reason in metrics.<model>.reason): KEEP "worse" when the candidate loses more than TOLERANCE
   on any number; REPLACE "better" when it also gains at least GAIN on the first number (cause@1 / Hit@1); else KEEP
   "same" (within noise: a re-ranked model would change QA's screens for nothing). The current models were trained up
   to their own dates: if those are after M's start the current model has seen M, which only favours KEEP.
4. Final model = the same training on everything before U, written to --out-dir as cause_ranker_<U>.json and
   similar_<U>.json.
Outputs (scripts/mlops_common.py): report.md, summary.json (verdict REPLACE if any model is REPLACE, else KEEP; per-model
numbers in metrics), the two model files. Exit 0 for REPLACE and KEEP, 1 on an error.
Promotion (docs/mlops.md): a person reads the report, adds the model file under models/ and points the configmap at it
in a PR. --apply (local only, never in the cluster: the model is baked into the image) copies a REPLACE model over the
served file.
"""
import argparse
import json
import math
import os
import shutil
import sys
from datetime import date
from pathlib import Path

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("RMA_LLM", "off")
from rma_agent import ranker, similar_rank  # noqa: E402
from rma_agent.db import connect  # noqa: E402
from mlops_common import Batch  # noqa: E402

TOLERANCE = 0.005  # 0.5%p: month-to-month noise on ~1,000 returns
GAIN = 0.005       # the same 0.5%p: a smaller gain on @1 is noise, so the served model stays
REASONS = {"better": "개선", "same": "동등(오차 범위)", "worse": "하락"}
FILES = {"cause": "cause_ranker_{}.json", "similar": "similar_{}.json"}


def served(key):
    """Path of the model the service uses: the configmap setting, else the default file."""
    setting = os.environ.get("RMA_CAUSE_RANKER" if key == "cause" else "RMA_SIMILAR_MODEL", "").strip()
    default = "models/cause_ranker_v6.json" if key == "cause" else similar_rank.DEFAULT
    path = Path(setting if setting and setting.lower() not in ("off", "0", "false", "none") else default)
    return path if path.is_absolute() else ROOT / path


def month_before(until):
    d = date.fromisoformat(until)
    return (date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1)).isoformat()


# ---------- similar-case model (same training as scripts/exp_similar_weights.py export)
def similar_fit(queries, until, C=0.1):
    from exp_similar_weights import matrix
    qs = [q for q in queries if q["opened"] < until]
    X, y = matrix(qs)
    sc = StandardScaler().fit(X)
    m = LogisticRegression(C=C, max_iter=3000).fit(sc.transform(X), y)
    return {"name": f"similar-lr-{until}", "features": similar_rank.FEATS, "mean": sc.mean_.tolist(),
            "scale": sc.scale_.tolist(), "coef": m.coef_[0].tolist(), "intercept": float(m.intercept_[0]), "C": C,
            "top": similar_rank.TOP, "blend": similar_rank.BLEND, "trained_on": f"labelled returns opened < {until}",
            "n_queries": len(qs), "n_rows": int(len(y))}


def similar_check(queries, model):
    """Hit@1/@5 on these queries with the served score: (1-blend) x Dice + blend x P(same cause)."""
    from exp_similar_weights import evaluate
    m = similar_rank.SimilarModel(model)
    blend = model.get("blend", similar_rank.BLEND)
    scores = [(1 - blend) * similar_rank.dice(c["f"][0]) + blend / (1 + math.exp(-m.score(c["f"])))
              for q in queries for c in q["cands"]]
    r = evaluate(queries, scores)
    return {"n": r["n"], "@1": r["hit1"], "@k": r["hit5"]}


# ---------- cause ranker (rma_agent.ranker train / check)
def cause_check(conn, model, start, end):
    n, res = ranker.check(conn, ranker.Ranker(model), start, end)
    h1, h3 = res[model["name"]]
    c1, c3 = res["C"]
    return {"n": n, "@1": h1, "@k": h3, "rule@1": c1}


def verdict(current, candidate):
    """(REPLACE|KEEP, better|same|worse): replace only a clear gain on @1 with nothing worse beyond noise."""
    if any(candidate[k] < current[k] - TOLERANCE for k in ("@1", "@k")):
        return "KEEP", "worse"
    if candidate["@1"] >= current["@1"] + GAIN - 1e-9:
        return "REPLACE", "better"
    return "KEEP", "same"


def run(a, b):
    until, check_from = a.until, month_before(a.until)
    conn = connect(a.db)
    rows, notes = [], []

    if a.only in (None, "cause"):
        current = json.loads(served("cause").read_text(encoding="utf-8"))
        cand = ranker.train(conn, until=check_from)
        cur_r, cand_r = cause_check(conn, current, check_from, until), cause_check(conn, cand, check_from, until)
        v, why = verdict(cur_r, cand_r)
        final = ranker.train(conn, until=until)
        rows.append(("원인 재정렬", "원인@1 / 원인@3", current, cur_r, cand_r, v, final, "cause", why))
        notes.append(f"원인 재정렬: 규칙 순서만(모델 없음) 원인@1 {cur_r['rule@1']:.1%}")

    if a.only in (None, "similar"):
        from exp_similar_weights import build
        current = json.loads(served("similar").read_text(encoding="utf-8"))
        qs = [q for q in build(a.db or None, start="2026-01-01") if q["opened"] < until]
        month = [q for q in qs if q["opened"] >= check_from]
        cand = similar_fit(qs, check_from)
        cur_r, cand_r = similar_check(month, current), similar_check(month, cand)
        v, why = verdict(cur_r, cand_r)
        final = similar_fit(qs, until)
        rows.append(("유사 사례", "Hit@1 / Hit@5", current, cur_r, cand_r, v, final, "similar", why))

    pct = lambda x: f"{x:.1%}"
    lines = [f"# 모델 재학습 ({until} 기준)", "",
             f"- 확인 구간: {check_from} ~ {until} 접수 반품 (후보는 이 구간을 보지 않고 학습)",
             f"- 교체 기준: 후보가 1순위 지표(원인@1·Hit@1)에서 {GAIN:.1%}p 이상 오르고 어느 지표도 {TOLERANCE:.1%}p 넘게 "
             "떨어지지 않으면 교체(REPLACE). 오차 범위면 유지(KEEP, 동등), 떨어지면 유지(KEEP, 하락)",
             "", "| 모델 | 지표 | 건수 | 지금 모델 | 후보 | 판정 | 최종 모델 |", "|---|---|---:|---|---|---|---|"]
    for name, metric, current, cur_r, cand_r, v, final, key, why in rows:
        fname = FILES[key].format(until)
        (b.dir / fname).write_text(json.dumps(final, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        b.artifacts.append(fname)
        k = "cause@" if key == "cause" else "hit@"
        at = ("1", "3") if key == "cause" else ("1", "5")
        b.metrics[key] = {"verdict": v, "reason": why, "n": cur_r["n"], "final_model": final["name"], "file": fname,
                          "current": {"name": current["name"], k + at[0]: round(cur_r["@1"], 4), k + at[1]: round(cur_r["@k"], 4)},
                          "candidate": {k + at[0]: round(cand_r["@1"], 4), k + at[1]: round(cand_r["@k"], 4)}}
        if key == "cause":
            b.metrics[key]["rule_only"] = {"cause@1": round(cur_r["rule@1"], 4)}
        applied = ""
        if a.apply and v == "REPLACE":
            shutil.copy(b.dir / fname, served(key))
            applied = f" → {served(key).relative_to(ROOT)}에 적용"
        lines.append(f"| {name} | {metric} | {cur_r['n']:,} | {current['name']}: {pct(cur_r['@1'])} / {pct(cur_r['@k'])} | "
                     f"{pct(cand_r['@1'])} / {pct(cand_r['@k'])} | **{v}** · {REASONS[why]} | {final['name']} (`{fname}`){applied} |")
        if current["name"][-10:] > check_from:
            notes.append(f"{name}: 지금 모델({current['name']})은 확인 구간까지 학습해 지금 모델에 유리한 비교")
    lines += ["", *[f"- {n}" for n in notes]]
    lines += ["", "적용: 판정이 REPLACE이고 담당자가 승인하면 최종 모델 파일을 `models/`에 추가하고 configmap의 "
              "`RMA_CAUSE_RANKER`·`RMA_SIMILAR_MODEL`을 그 파일로 바꾸는 PR을 올린다 (`docs/mlops.md`). "
              "적용된 모델 이름은 `/health`의 `cause_ranker`, `similar_model`로 확인."]
    b.verdict = "REPLACE" if any(r[5] == "REPLACE" for r in rows) else "KEEP"
    b.report = "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--until", default=date.today().replace(day=1).isoformat(),
                    help="train on returns opened before this date (default: 1st of this month)")
    ap.add_argument("--db", help="SQLite file (default: RMA_DATABASE_URL, else the local SQLite)")
    ap.add_argument("--out-dir", help="output folder (default results/retrain_<today>/)")
    ap.add_argument("--apply", action="store_true", help="local only: copy a REPLACE model over the served file")
    ap.add_argument("--only", choices=["cause", "similar"])
    a = ap.parse_args()
    with Batch("retrain", a.out_dir, data_until=a.until) as b:
        b.extra["tolerance"], b.extra["gain"] = TOLERANCE, GAIN
        run(a, b)
    sys.exit(b.exit_code)


if __name__ == "__main__":
    main()
