"""Heavier cause rankers vs the logistic regression in service, on the same features and time split (v6).

    python scripts/exp_ranker_models.py [--db data/pcb_rma_v6.sqlite] [--out results/x.md]

Question: is the light model (logistic regression on 23 features) a limit, or the right size for the data?
Candidates, all reranking C's candidates for each return (same rows as scripts/cause_ranker.py):
  logistic regression (in service, C=0.1), gradient-boosted trees (several depths / learning rates / leaf sizes),
  a small neural net (MLP), and a pairwise ranker (logistic regression on feature differences inside a return).
Split by opened_at: train < 2026-09-01 <= validation < 2026-10-01 <= test. Every model is scored on test (not only the
validation winner), as full reranking and as the served variant (reorder only C's top 3), by incident type and month.
"""
import argparse
import os
import sys
import time
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.neural_network import MLPClassifier
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("RMA_LLM", "off")
from cause_ranker import build, hits, matrix, ranked  # noqa: E402
from rma_agent.db import DEFAULT_DB  # noqa: E402


def top3_only(groups, scores):
    """The served variant: reorder only C's top 3, keep the rest in C order (cause@3 cannot drop)."""
    out = []
    for g, order in zip(groups, ranked(groups, scores)):
        head = [r for r in order if r["f"]["base_rank"] <= 3]
        out.append(head + [r for r in g["rows"] if r["f"]["base_rank"] > 3])
    return out


def pairwise_data(groups, X):
    """(x_pos - x_neg, 1) and the reverse, for every wrong candidate of each return with the answer among candidates."""
    D, y, i = [], [], 0
    for g in groups:
        n = len(g["rows"])
        rows = X[i:i + n]
        i += n
        pos = [j for j, r in enumerate(g["rows"]) if r["cause"] == g["truth"]["cause"]]
        for p in pos:
            for j in range(n):
                if j != p:
                    D += [rows[p] - rows[j], rows[j] - rows[p]]
                    y += [1, 0]
    return np.array(D), np.array(y)


def by_month(groups, orders):
    out = {}
    for m in sorted({g["opened"][:7] for g in groups}):
        sel = [(g, o) for g, o in zip(groups, orders) if g["opened"][:7] == m]
        out[m] = hits([g for g, _ in sel], [o for _, o in sel])["cause@1"]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out")
    a = ap.parse_args()
    started = time.time()
    cache = Path(os.environ.get("TMPDIR", "/tmp")) / f"cause_ranker_{Path(a.db).stem}.pkl"
    groups = build(a.db, cache)
    tr = [g for g in groups if g["opened"] < "2026-09-01"]
    va = [g for g in groups if "2026-09-01" <= g["opened"] < "2026-10-01"]
    te = [g for g in groups if g["opened"] >= "2026-10-01"]
    (Xtr, ytr), (Xva, _), (Xte, _) = matrix(tr), matrix(va), matrix(te)
    scaler = StandardScaler().fit(Xtr)
    S = scaler.transform

    models = []  # (family, name, score function on raw X)
    lr = LogisticRegression(C=0.1, max_iter=3000).fit(S(Xtr), ytr)
    models.append(("로지스틱 회귀", "로지스틱 회귀 C=0.1 (운영 중)", lambda X, m=lr: m.predict_proba(S(X))[:, 1]))
    for depth in (2, 3, 5, None):
        for rate in (0.03, 0.1):
            for leaf in (20, 100):
                m = HistGradientBoostingClassifier(max_depth=depth, learning_rate=rate, min_samples_leaf=leaf,
                                                   l2_regularization=1.0, max_iter=400, early_stopping=True,
                                                   validation_fraction=0.15, random_state=0).fit(Xtr, ytr)
                models.append(("부스팅 트리", f"부스팅 트리 깊이 {depth or '무제한'}, 학습률 {rate}, 잎 최소 {leaf}",
                               lambda X, m=m: m.predict_proba(X)[:, 1]))
    for hidden in ((32,), (64, 32)):
        for alpha in (1e-4, 1e-2):
            m = MLPClassifier(hidden_layer_sizes=hidden, alpha=alpha, max_iter=500, early_stopping=True,
                              random_state=0).fit(S(Xtr), ytr)
            models.append(("신경망 (MLP)", f"신경망 은닉 {hidden}, alpha {alpha}", lambda X, m=m: m.predict_proba(S(X))[:, 1]))
    Dtr, ydtr = pairwise_data(tr, S(Xtr))
    for C in (0.01, 0.1, 1.0):
        m = LogisticRegression(C=C, max_iter=3000, fit_intercept=False).fit(Dtr, ydtr)
        models.append(("쌍대 순위 학습", f"쌍대 순위 학습 C={C}", lambda X, m=m: S(X) @ m.coef_[0]))

    base = {"va": hits(va, [g["rows"] for g in va]), "te": hits(te, [g["rows"] for g in te])}
    rows = []
    for family, name, fn in models:
        sva, ste = fn(Xva), fn(Xte)
        rows.append({"family": family, "name": name, "va": hits(va, top3_only(va, sva))["cause@1"],
                     "te": hits(te, top3_only(te, ste)), "te_full": hits(te, ranked(te, ste)),
                     "month": by_month(te, top3_only(te, ste))})
    best = {}
    for r in rows:  # the validation winner of each family (what we would have chosen without seeing the test)
        if r["family"] not in best or r["va"] > best[r["family"]]["va"]:
            best[r["family"]] = r

    pct = lambda v: "-" if v is None else f"{v:.1%}"
    months = sorted(best["로지스틱 회귀"]["month"])
    lines = [f"# 원인 재정렬 모델 비교: 경량 vs 더 큰 모델 ({Path(a.db).name})", "",
             f"- 학습 ~2026-08 ({len(tr):,}건), 설정 선택 2026-09 ({len(va):,}건), 평가 2026-10~ ({len(te):,}건). 알려진 원인 반품만",
             "- 모든 모델이 같은 특징 23개와 같은 후보를 쓴다. 운영 방식대로 C 상위 3개 안에서만 순서를 바꾼 결과를 비교한다",
             f"- 모델 {len(models)}개 학습·평가. 계열마다 검증(9월) 1위 설정을 골라 평가 구간에 한 번 적용", "",
             "## 계열별 대표 (검증 1위 설정)", "",
             "| 모델 | 검증 원인@1 | 평가 원인@1 | 원인@3 | 장비@1 | 같은 사건 후속 | **다른 사건 같은 원인** |",
             "|---|---:|---:|---:|---:|---:|---:|",
             f"| 지금 방식 C (규칙 점수) | {pct(base['va']['cause@1'])} | {pct(base['te']['cause@1'])} | {pct(base['te']['cause@3'])} | "
             f"{pct(base['te']['eq@1'])} | {pct(base['te']['same@1'])} | {pct(base['te']['other@1'])} |"]
    for fam in ("로지스틱 회귀", "부스팅 트리", "신경망 (MLP)", "쌍대 순위 학습"):
        r = best[fam]
        t = r["te"]
        lines.append(f"| {r['name']} | {pct(r['va'])} | {pct(t['cause@1'])} | {pct(t['cause@3'])} | {pct(t['eq@1'])} | "
                     f"{pct(t['same@1'])} | {pct(t['other@1'])} |")
    lines += ["", "## 평가 구간 월별 원인@1 (기간에 따른 흔들림)", "",
              "| 모델 | " + " | ".join(months) + " |", "|---|" + "---:|" * len(months)]
    for fam in ("로지스틱 회귀", "부스팅 트리", "신경망 (MLP)", "쌍대 순위 학습"):
        r = best[fam]
        lines.append(f"| {r['name']} | " + " | ".join(pct(r["month"][m]) for m in months) + " |")
    lines += ["", "## 모든 설정 (평가 원인@1 순, 참고: 평가 구간을 보고 고르면 과대평가)", "",
              "| 모델 | 검증 원인@1 | 평가 원인@1 | 다른 사건 같은 원인 | 전체 재정렬 시 원인@3 |", "|---|---:|---:|---:|---:|"]
    for r in sorted(rows, key=lambda r: -r["te"]["cause@1"]):
        lines.append(f"| {r['name']} | {pct(r['va'])} | {pct(r['te']['cause@1'])} | {pct(r['te']['other@1'])} | "
                     f"{pct(r['te_full']['cause@3'])} |")
    lines.append(f"\n소요 {time.time() - started:.0f}초")
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
