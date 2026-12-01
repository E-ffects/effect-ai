"""Learned weights for similar cases vs today's order (text similarity only), on the same answer rule as the gold set.

    python scripts/exp_similar_weights.py [--db data/pcb_rma_v6.sqlite] [--out results/x.md]

Today (cause_analysis.similar_case_items): past approved cases with the same intake label, ordered by character-bigram
Jaccard of the intake text. Here: take today's top 50 (same pool, same order) and reorder them with a model that weighs
text similarity together with same product / lot / customer / detection stage / equipment the lot passed / age /
certainty. Answer per (query, past case), as in scripts/similar_gold.py: 2 = same incident and label, 1 = same cause and
label, 0 = other. Only returns with a known symptom (labelled), at their analysis start.
Split by opened_at: train 2026-06~08, validation 2026-09, test 2026-10~ (plus each test month).
"""
import argparse
import math
import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("RMA_LLM", "off")
from rma_agent.agents.cause_analysis import _text_bigrams  # noqa: E402
from rma_agent.asof import AsOfStore, CaseLibrary, analysis_start  # noqa: E402
from rma_agent.db import DEFAULT_DB, connect  # noqa: E402
from similar_gold import kinds, truth  # noqa: E402

TOP = 50
FEATS = ["jaccard", "jaccard_rank", "same_spec", "same_lot", "same_customer", "same_stage", "same_equipment",
         "log_days", "confirmed"]


def build(db, start="2026-06-01"):
    conn = connect(db)
    lib, inv_kind, tr = CaseLibrary(conn), kinds(conn), truth(conn)
    rows = conn.execute("select rma_id, opened_at from rma_claim where opened_at >= ? order by opened_at", (start,)).fetchall()
    queries = []
    for rma_id, opened in rows:
        t = tr.get(rma_id)
        if not t or t["label"] in ("INSUFFICIENT_INFO", "UNCLASSIFIED"):
            continue
        try:
            as_of = analysis_start(conn, rma_id)
        except KeyError:
            continue
        store = AsOfStore(conn, as_of, lib, subject=rma_id)
        claim = store.claim(rma_id)
        label = claim.get("intake_label")
        if not label or label in ("INSUFFICIENT_INFO", "UNCLASSIFIED"):
            continue
        pool = [c for c in store.past_cases(intake_label=label) if c.rma_id != rma_id]
        if not pool:
            continue
        q = _text_bigrams(rma_id, claim.get("raw_text"))
        scored = []
        for order, c in enumerate(pool):
            g = _text_bigrams(c.rma_id, c.raw_text)
            u = len(q | g)
            scored.append((len(q & g) / u if u else 0.0, order, c))
        scored.sort(key=lambda x: (-x[0], -x[1]))
        head = scored[:TOP]
        kind, family, _ = inv_kind[t["investigation"]]
        lot_id = claim.get("lot_id")
        lot_eq = {h["equipment_id"] for h in store.lot_process_history(lot_id)} if lot_id else set()
        now = datetime.fromisoformat(as_of)
        cands = []
        for rank, (jac, _, c) in enumerate(head, 1):
            grade = 0
            if c.cause_code == t["cause"]:
                grade = 2 if kind == "incident" and inv_kind[c.investigation_id][1] == family else 1
            days = max((now - datetime.fromisoformat(c.opened_at)).days, 0)
            cands.append({"grade": grade, "f": [jac, rank, float(c.spec_id == claim.get("spec_id")),
                                                 float(bool(lot_id) and c.lot_id == lot_id),
                                                 float(c.customer_id == claim["customer_id"]),
                                                 float(c.detection_stage == claim["detection_stage"]),
                                                 float(bool(c.equipment_id) and c.equipment_id in lot_eq),
                                                 math.log1p(days), float(c.certainty == "CONFIRMED")]})
        total = sum(1 for c in pool if c.cause_code == t["cause"])  # answers anywhere in the pool
        queries.append({"rma_id": rma_id, "opened": opened, "incident": kind == "incident", "cands": cands,
                        "answers_in_pool": total})
    return queries


def matrix(qs):
    X = np.array([c["f"] for q in qs for c in q["cands"]])
    y = np.array([int(c["grade"] >= 1) for q in qs for c in q["cands"]])
    return X, y


def evaluate(qs, scores=None):
    """Hit@1/@5 (same cause), incident@1 (same incident first, incident queries), MRR, over queries with an answer."""
    hit1 = hit5 = inc1 = inc_n = n = 0
    rr = 0.0
    i = 0
    for q in qs:
        k = len(q["cands"])
        s = scores[i:i + k] if scores is not None else [-c["f"][1] for c in q["cands"]]
        i += k
        if not q["answers_in_pool"]:
            continue
        order = sorted(range(k), key=lambda j: (-s[j], q["cands"][j]["f"][1]))
        grades = [q["cands"][j]["grade"] for j in order]
        n += 1
        hit1 += grades[0] >= 1
        hit5 += any(g >= 1 for g in grades[:5])
        first = next((r for r, g in enumerate(grades, 1) if g >= 1), None)
        rr += 1 / first if first else 0
        if q["incident"] and any(c["grade"] == 2 for c in q["cands"]):
            inc_n += 1
            inc1 += grades[0] == 2
    return {"n": n, "hit1": hit1 / n, "hit5": hit5 / n, "mrr": rr / n, "inc1": inc1 / inc_n if inc_n else None}


def export(db, out, until, C=0.1):
    """The served model (rma_agent/similar_rank.py): logistic regression on every labelled return before `until`."""
    import json
    from rma_agent import similar_rank
    assert FEATS == similar_rank.FEATS and TOP == similar_rank.TOP
    qs = [q for q in build(db, start="2026-01-01") if q["opened"] < until]
    X, y = matrix(qs)
    sc = StandardScaler().fit(X)
    m = LogisticRegression(C=C, max_iter=3000).fit(sc.transform(X), y)
    model = {"name": f"similar-lr-{until}", "features": FEATS, "mean": sc.mean_.tolist(), "scale": sc.scale_.tolist(),
             "coef": m.coef_[0].tolist(), "intercept": float(m.intercept_[0]), "C": C, "top": TOP, "blend": similar_rank.BLEND,
             "trained_on": f"labelled returns opened < {until}", "n_queries": len(qs), "n_rows": int(len(y))}
    Path(out).write_text(json.dumps(model, indent=1) + "\n", encoding="utf-8")
    print(f"saved {out}: {model['name']}, {len(qs):,} returns, {len(y):,} rows")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--out")
    ap.add_argument("--export", help="train the served model on returns opened before --until and write it here")
    ap.add_argument("--until", default="2026-12-01")
    a = ap.parse_args()
    started = time.time()
    if a.export:
        export(a.db, a.export, a.until)
        return
    qs = build(a.db)
    tr = [q for q in qs if q["opened"] < "2026-09-01"]
    va = [q for q in qs if "2026-09-01" <= q["opened"] < "2026-10-01"]
    te = [q for q in qs if q["opened"] >= "2026-10-01"]
    Xtr, ytr = matrix(tr)
    sc = StandardScaler().fit(Xtr)
    models = {}
    for C in (0.01, 0.1, 1.0):
        m = LogisticRegression(C=C, max_iter=3000).fit(sc.transform(Xtr), ytr)
        models[f"로지스틱 회귀 C={C}"] = (lambda X, m=m: m.predict_proba(sc.transform(X))[:, 1], m)
    for depth in (3, None):
        m = HistGradientBoostingClassifier(max_depth=depth, learning_rate=0.05, min_samples_leaf=50, max_iter=300,
                                           early_stopping=True, validation_fraction=0.15, random_state=0).fit(Xtr, ytr)
        models[f"부스팅 트리 깊이 {depth or '무제한'}"] = (lambda X, m=m: m.predict_proba(X)[:, 1], None)
    Xva, _ = matrix(va)
    Xte, _ = matrix(te)
    rows = []
    for name, (fn, _) in models.items():
        rows.append((name, evaluate(va, fn(Xva)), evaluate(te, fn(Xte)), fn))
    best = max(rows, key=lambda r: (r[1]["hit1"], r[1]["mrr"]))
    months = sorted({q["opened"][:7] for q in te})
    pct = lambda v: "-" if v is None else f"{v:.1%}"
    base_va, base_te = evaluate(va), evaluate(te)
    lines = [f"# 유사 사례 가중치 학습 실험 ({Path(a.db).name})", "",
             f"- 질의: 증상이 확인된 반품, 분석 시작 시점. 학습 2026-06~08 ({len(tr):,}건), 설정 선택 09 ({len(va):,}건), 평가 10~ ({len(te):,}건)",
             f"- 후보: 지금 방식(같은 증상, 문장 유사도)의 상위 {TOP}건을 다시 정렬. 정답: 같은 사건 2 / 같은 원인 1 (정답셋과 같은 규칙)",
             f"- 특징: {', '.join(FEATS)}", "",
             "## 평가 구간 (10월~)", "", "| 방식 | 검증 Hit@1 | Hit@1 | Hit@5 | MRR | 같은 사건 1위 |", "|---|---:|---:|---:|---:|---:|",
             f"| 지금 방식 (문장 유사도) | {pct(base_va['hit1'])} | {pct(base_te['hit1'])} | {pct(base_te['hit5'])} | {base_te['mrr']:.3f} | {pct(base_te['inc1'])} |"]
    for name, v, t, _ in rows:
        mark = " (검증 1위)" if name == best[0] else ""
        lines.append(f"| {name}{mark} | {pct(v['hit1'])} | {pct(t['hit1'])} | {pct(t['hit5'])} | {t['mrr']:.3f} | {pct(t['inc1'])} |")
    lines += ["", "## 월별 Hit@1 / 같은 사건 1위 (지금 방식 → 검증 1위 모델)", "", "| 월 | 건수 | Hit@1 | 같은 사건 1위 |", "|---|---:|---:|---:|"]
    for m in sorted({q["opened"][:7] for q in qs if q["opened"] >= "2026-06-01"}):
        sel = [q for q in qs if q["opened"][:7] == m]
        Xs, _ = matrix(sel)
        b, l = evaluate(sel), evaluate(sel, best[3](Xs))
        tag = "학습" if m < "2026-09" else "검증" if m == "2026-09" else "평가"
        lines.append(f"| {m} ({tag}) | {b['n']:,} | {pct(b['hit1'])} → {pct(l['hit1'])} | {pct(b['inc1'])} → {pct(l['inc1'])} |")
    lr = models[best[0]][1] if models[best[0]][1] is not None else models["로지스틱 회귀 C=0.1"][1]
    lines += ["", "## 로지스틱 회귀 가중치 (표준화한 특징 기준)", "", "| 특징 | 가중치 |", "|---|---:|"]
    lines += [f"| {n} | {w:+.2f} |" for n, w in sorted(zip(FEATS, lr.coef_[0]), key=lambda x: -abs(x[1]))]
    lines.append(f"\n소요 {time.time() - started:.0f}초")
    text = "\n".join(lines) + "\n"
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    main()
