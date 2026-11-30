"""Experiment (2026-11-27): learn the re-review neighbour signal into the cause ranker. Not adopted (results/20261127_recheck_learning_v6.md).

    python3 scripts/exp_recheck_learning.py   (caches rows in $TMPDIR/exp)
"""
import sys, os, pickle, time, math, numpy as np
sys.path.insert(0, os.path.expanduser("~/Desktop/E-ffects/effect-ai"))
os.environ["RMA_LLM"] = "off"; os.environ["RMA_RAG_EMBEDDING"] = "off"; os.environ.pop("RMA_CAUSE_RANKER", None)
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler
from rma_agent import ranker
from rma_agent.agents import cause_analysis, manufacturing, qa
from rma_agent.agents.cs import NOT_CLASSIFIED
from rma_agent.agents.runtime import get_runtime
from rma_agent.evaluate import known_queries, queries
from rma_agent.truth import GroundTruth
os.makedirs(os.path.join(os.environ.get("TMPDIR", "/tmp"), "exp"), exist_ok=True)
cache = os.path.join(os.environ.get("TMPDIR", "/tmp"), "exp", "ranker_nb.pkl")
if os.path.exists(cache):
    R = pickle.load(open(cache, "rb"))
else:
    rt = get_runtime(); truth = GroundTruth(rt.conn)
    qs, _ = known_queries(rt.conn, queries(rt.conn, "2026-03-01"), truth)
    opened = dict(rt.conn.execute("select rma_id, opened_at from rma_claim"))
    R, t = [], time.time()
    for rma_id, as_of, group in qs:
        store = rt.store(as_of, rma_id); claim = store.claim(rma_id)
        lot = manufacturing.trace(rt.masters, store, rt.baseline, claim)
        cands = cause_analysis.rank_causes(rt.masters, store, claim, lot, top_k=100, ranker=None)
        if not cands: continue
        head = cands[:3]
        loop = len(head) > 1 and bool(lot.get("lot_id")) and claim.get("intake_label") not in NOT_CLASSIFIED
        review = qa.review(rt.masters, store, claim, head, qa.triage(store, claim))
        loop = loop and review["candidate_checks"][0]["evidence_status"] != "SUFFICIENT"
        nb = manufacturing.neighbor_returns(rt.masters, store, claim, lot, cands) if lot.get("lot_id") and claim.get("intake_label") not in NOT_CLASSIFIED else {}
        prod = {k["cause_code"]: any(s.startswith("생산 기록") for s in k["satisfied"]) for k in review["candidate_checks"]}
        ctx = ranker.Context(store, claim)
        R.append({"opened": opened[rma_id], "group": group, "truth": truth.answer(rma_id)["cause"], "loop": loop,
                  "rows": [{"cause": c["cause_code"], "x": ranker.features(c, i, ctx), "nb": nb.get(c["cause_code"], {}).get("count", 0),
                            "prod": prod.get(c["cause_code"], False), "score": c["score"]} for i, c in enumerate(cands, 1)]})
    pickle.dump(R, open(cache, "wb")); print("built", len(R), f"{time.time()-t:.0f}s")
def ex(ret, r):
    mx = max(x["nb"] for x in ret["rows"][:3]) or 1
    return [math.log1p(r["nb"]), min(r["nb"] / mx, 1.0)]
def mat(rets, nbf):
    X, y = [], []
    for ret in rets:
        for r in ret["rows"]:
            X.append(r["x"] + (ex(ret, r) if nbf else [])); y.append(int(r["cause"] == ret["truth"]))
    return np.array(X), np.array(y)
tr = [r for r in R if r["opened"] < "2026-09-01"]; va = [r for r in R if "2026-09-01" <= r["opened"] < "2026-10-01"]; te = [r for r in R if r["opened"] >= "2026-10-01"]
models = {}
for nbf in (False, True):
    Xt, yt = mat(tr, nbf); sc = StandardScaler().fit(Xt)
    models[nbf] = (LogisticRegression(C=0.1, max_iter=5000).fit(sc.transform(Xt), yt), sc)
def prob(ret, nbf):
    m, sc = models[nbf]
    X = np.array([r["x"] + (ex(ret, r) if nbf else []) for r in ret["rows"][:3]])
    return m.predict_proba(sc.transform(X))[:, 1]
def pipeline(first_nbf, recheck):  # first pass: learned ranker reorders C's top 3 (without nb unless first_nbf)
    def f(ret):
        head = ret["rows"][:3]
        p = prob(ret, first_nbf)
        order = sorted(range(len(head)), key=lambda i: (-p[i], i))
        if ret["loop"] and recheck:
            mx = max(head[i]["nb"] for i in order) or 1
            if recheck == "hand":
                s = {i: p[i] * 1.0 for i in order}  # ranker sets score = probability
                s = {i: s[i] + 0.5 * head[i]["nb"] / mx + 0.1 * head[i]["prod"] for i in order}
            else:  # learned with nb
                q = prob(ret, True); s = {i: q[i] + 0.1 * head[i]["prod"] * (recheck == "learned+prod") for i in order}
            order = sorted(order, key=lambda i: (-s[i], order.index(i)))
        return [head[i]["cause"] for i in order]
    return f
def acc(rets, f): return sum(f(r)[0] == r["truth"] for r in rets) / len(rets)
C = lambda r: [x["cause"] for x in r["rows"][:3]]
for name, f in [("C", C), ("ranker v6 (no loop)", pipeline(False, None)), ("ranker v6 + hand recheck (now best)", pipeline(False, "hand")),
                ("ranker v6 + learned-nb recheck", pipeline(False, "learned")), ("ranker v6 + learned-nb + prod", pipeline(False, "learned+prod")),
                ("ranker with nb, no extra", pipeline(True, None))]:
    s = [r for r in te if r["group"] == "same_incident"]; o = [r for r in te if r["group"] == "other_incident"]
    print(f"{name:38s} val {acc(va, f):.1%} test {acc(te, f):.1%} | same {acc(s, f):.1%} other {acc(o, f):.1%}")
