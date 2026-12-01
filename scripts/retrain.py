"""Monthly retraining of the two learned models, replaced only when the new one is not worse.

    python scripts/retrain.py [--until 2026-12-01] [--apply] [--out results/retrain_x.md]

Models: cause ranker (rma_agent/ranker.py, reorders the top 3 cause candidates) and similar-case model
(rma_agent/similar_rank.py, blended similarity). QA-approved cases reach the analysis at once (case library, RAG); only
these two models are fixed until retrained.

Steps (--until U, check month M = the month before U):
1. Candidate = the same training, on returns opened before M (so M is unseen by it).
2. Check on M, through the serving code: current model vs candidate (cause@1/@3; similar Hit@1/@5).
3. Verdict REPLACE when the candidate loses at most TOLERANCE on every number, else KEEP. The current models were
   trained up to their own dates: if those are after M's start the current model has seen M, which only favours KEEP.
4. Final model = the same training on everything before U, written to models/candidates/. With --apply and REPLACE,
   it is also copied over the served file (models/cause_ranker_v6.json, models/similar_v6.json); deploy to use it.
A person reads the report and applies; in operation steps 1-4 can run monthly (a CronJob) with --apply left to QA.
"""
import argparse
import json
import math
import os
import shutil
import sys
import time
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

TOLERANCE = 0.005  # 0.5%p: month-to-month noise on ~1,000 returns
CANDIDATES = ROOT / "models" / "candidates"
SERVED = {"cause": ROOT / "models" / "cause_ranker_v6.json", "similar": ROOT / similar_rank.DEFAULT}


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
    worse = [k for k in ("@1", "@k") if candidate[k] < current[k] - TOLERANCE]
    return "KEEP" if worse else "REPLACE"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--until", default=date.today().replace(day=1).isoformat(),
                    help="train on returns opened before this date (default: 1st of this month)")
    ap.add_argument("--db")
    ap.add_argument("--apply", action="store_true", help="copy a REPLACE model over the served file")
    ap.add_argument("--only", choices=["cause", "similar"])
    ap.add_argument("--out")
    a = ap.parse_args()
    started = time.time()
    until, check_from = a.until, month_before(a.until)
    conn = connect(a.db)
    CANDIDATES.mkdir(parents=True, exist_ok=True)
    rows, notes = [], []

    if a.only in (None, "cause"):
        current = json.loads(SERVED["cause"].read_text(encoding="utf-8"))
        cand = ranker.train(conn, until=check_from)
        cur_r, cand_r = cause_check(conn, current, check_from, until), cause_check(conn, cand, check_from, until)
        v = verdict(cur_r, cand_r)
        final = ranker.train(conn, until=until)
        rows.append(("원인 재정렬", "원인@1 / 원인@3", current, cur_r, cand_r, v, final, "cause"))
        notes.append(f"원인 재정렬: 규칙 순서만(모델 없음) 원인@1 {cur_r['rule@1']:.1%}")

    if a.only in (None, "similar"):
        from exp_similar_weights import build
        current = json.loads(SERVED["similar"].read_text(encoding="utf-8"))
        qs = [q for q in build(a.db or None, start="2026-01-01") if q["opened"] < until]
        month = [q for q in qs if q["opened"] >= check_from]
        cand = similar_fit(qs, check_from)
        cur_r, cand_r = similar_check(month, current), similar_check(month, cand)
        v = verdict(cur_r, cand_r)
        final = similar_fit(qs, until)
        rows.append(("유사 사례", "Hit@1 / Hit@5", current, cur_r, cand_r, v, final, "similar"))

    pct = lambda x: f"{x:.1%}"
    lines = [f"# 모델 재학습 ({until} 기준)", "",
             f"- 확인 구간: {check_from} ~ {until} 접수 반품 (후보는 이 구간을 보지 않고 학습)",
             f"- 교체 기준: 후보가 모든 지표에서 지금 모델보다 {TOLERANCE:.1%}p 넘게 떨어지지 않으면 교체(REPLACE), 아니면 유지(KEEP)",
             "", "| 모델 | 지표 | 건수 | 지금 모델 | 후보 | 판정 | 최종 모델 |", "|---|---|---:|---|---|---|---|"]
    for name, metric, current, cur_r, cand_r, v, final, key in rows:
        path = CANDIDATES / f"{key}_{until}.json"
        path.write_text(json.dumps(final, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        applied = ""
        if a.apply and v == "REPLACE":
            shutil.copy(path, SERVED[key])
            applied = f" → {SERVED[key].relative_to(ROOT)}에 적용"
        lines.append(f"| {name} | {metric} | {cur_r['n']:,} | {current['name']}: {pct(cur_r['@1'])} / {pct(cur_r['@k'])} | "
                     f"{pct(cand_r['@1'])} / {pct(cand_r['@k'])} | **{v}** | {final['name']} "
                     f"({path.relative_to(ROOT)}){applied} |")
        if current["name"][-10:] > check_from:
            notes.append(f"{name}: 지금 모델({current['name']})은 확인 구간까지 학습해 지금 모델에 유리한 비교")
    lines += ["", *[f"- {n}" for n in notes]]
    lines += ["", "적용: 판정이 REPLACE이고 담당자가 승인하면 `--apply`로 다시 실행하거나 최종 모델 파일을 서비스 경로에 복사한 뒤 배포. "
              "적용된 모델 이름은 `/health`의 `cause_ranker`, `similar_model`로 확인.", f"\n소요 {time.time() - started:.0f}초"]
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
