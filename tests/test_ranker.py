"""Learned cause reordering (rma_agent/ranker.py, WBS 4.12): off by default, reorders only C's top 3, uses only as_of data."""
import json

import pytest

from rma_agent import ranker, run_analysis
from rma_agent.agents import cause_analysis, manufacturing
from rma_agent.agents.runtime import get_runtime

MODEL = ranker.ROOT / "models" / "cause_ranker_v6.json"


def ranked(rma_id, use, top_k=10):
    from rma_agent.asof import analysis_start
    rt = get_runtime()
    as_of = analysis_start(rt.conn, rma_id)
    store = rt.store(as_of, rma_id)
    claim = store.claim(rma_id)
    lot = manufacturing.trace(rt.masters, store, rt.baseline, claim)
    return cause_analysis.rank_causes(rt.masters, store, claim, lot, top_k=top_k, ranker=use)


@pytest.fixture(scope="module")
def model():
    return ranker.Ranker.load(MODEL)


def claims_with_choice(n=40):
    conn = get_runtime().conn
    return [r[0] for r in conn.execute(
        "select rma_id from rma_claim where opened_at>='2026-10-01' order by rma_id limit ?", (n,))]


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("RMA_CAUSE_RANKER", raising=False)
    assert ranker.active() is None
    monkeypatch.setenv("RMA_CAUSE_RANKER", "off")
    assert ranker.active() is None
    out = run_analysis("RMA-08927")
    assert out["model_versions"]["cause_ranker"] is None


def test_model_file_matches_the_code(model):
    raw = json.loads(MODEL.read_text(encoding="utf-8"))
    assert raw["features"] == ranker.NAMES and raw["head"] == ranker.HEAD
    # served since 2026-12-01: retrained on everything before 12-01 after the same training without 11월 beat the old
    # model on 11월 (results/20261201_retrain_v6.md); the 10월~ numbers in ranker.py are from cause-lr-2026-09-01
    assert raw["name"] == "cause-lr-2026-12-01" and raw["trained_on"].endswith("< 2026-12-01")
    with pytest.raises(ValueError):
        ranker.Ranker({**raw, "features": raw["features"][:-1]})


def test_only_the_top_three_are_reordered(model):
    changed = 0
    for rma_id in claims_with_choice():
        before, after = ranked(rma_id, None), ranked(rma_id, model)
        assert {c["cause_code"] for c in before[:3]} == {c["cause_code"] for c in after[:3]}
        assert [c["cause_code"] for c in before[3:]] == [c["cause_code"] for c in after[3:]]
        assert [c["rank"] for c in after] == list(range(1, len(after) + 1))
        head = [c["score"] for c in after[:3]]
        assert head == sorted(head, reverse=True) and all(0 <= s <= 1 for s in head)
        changed += before[0]["cause_code"] != after[0]["cause_code"]
    assert changed > 0  # the model does change some first choices


def test_top_k_below_three_still_reorders_within_three(model):
    for rma_id in claims_with_choice(15):
        assert ranked(rma_id, model, top_k=1)[0]["cause_code"] == ranked(rma_id, model, top_k=3)[0]["cause_code"]


def test_features_use_only_cases_known_at_as_of(model):
    """The learned counts come from AsOfStore.past_cases, so moving as_of earlier can only shrink them."""
    from rma_agent.asof import analysis_start
    rt = get_runtime()
    rma_id = "RMA-08927"
    late = analysis_start(rt.conn, rma_id)
    early = rt.store("2026-06-01T00:00:00+09:00", rma_id)
    store = rt.store(late, rma_id)
    claim = store.claim(rma_id)
    now, before = ranker.Context(store, claim), ranker.Context(early, claim)
    for field in ("stage", "spec", "customer", "lot"):
        a, b = getattr(now, field), getattr(before, field)
        assert all(b[k] <= a[k] for k in b), field
    assert sum(before.stage.values()) < sum(now.stage.values())


def test_analysis_reports_the_ranker(monkeypatch):
    monkeypatch.setenv("RMA_CAUSE_RANKER", str(MODEL))
    out = run_analysis("RMA-08927")
    assert out["model_versions"]["cause_ranker"] == "cause-lr-2026-12-01"
    cause_step = next(t for t in out["trace"] if t["agent"] == "CAUSE_ANALYSIS")
    assert "학습 모델(cause-lr-2026-12-01)로 재정렬" in cause_step["action"]
    assert out["result"]["cause_candidates"][0]["cause_code"] == "OL_ETCH_RESIDUE"


def test_a_missing_model_file_does_not_stop_the_analysis(monkeypatch):
    """2026-11-30: the deployment pointed at a model file that no longer existed and every analysis failed. Now the
    analysis goes on in rule order (C) and says why: warning CAUSE_RANKER_UNAVAILABLE, /health cause_ranker."""
    monkeypatch.setenv("RMA_CAUSE_RANKER", "models/no_such_ranker.json")
    out = run_analysis("RMA-08927")
    assert out["status"] in ("SUCCEEDED", "PARTIAL") and out["result"]["cause_candidates"]
    assert "CAUSE_RANKER_UNAVAILABLE" in out["warnings"] and out["model_versions"]["cause_ranker"] is None
    monkeypatch.setenv("RMA_CAUSE_RANKER", "off")
    plain = run_analysis("RMA-08927")
    assert [c["cause_code"] for c in out["result"]["cause_candidates"]] == \
           [c["cause_code"] for c in plain["result"]["cause_candidates"]]  # same as ranker off
    assert "CAUSE_RANKER_UNAVAILABLE" not in plain["warnings"]
    monkeypatch.setenv("RMA_CAUSE_RANKER", "models/no_such_ranker.json")
    assert ranker.status().startswith("unavailable: FileNotFoundError")
    monkeypatch.setenv("RMA_CAUSE_RANKER", "models/cause_ranker_v6.json")
    assert ranker.status() == "cause-lr-2026-12-01" and ranker.problem() is None


def test_retrain_replaces_only_a_clear_gain():
    """scripts/retrain.py: REPLACE only for +0.5%p on @1 with nothing down more than 0.5%p; noise keeps the served model."""
    import sys
    from pathlib import Path
    pytest.importorskip("sklearn")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import retrain
    cur = {"@1": 0.850, "@k": 0.970}
    assert retrain.verdict(cur, {"@1": 0.846, "@k": 0.972}) == ("KEEP", "same")  # within noise
    assert retrain.verdict(cur, {"@1": 0.851, "@k": 0.970}) == ("KEEP", "same")  # 12/3: 88.7% -> 88.8% kind of gain
    assert retrain.verdict(cur, {"@1": 0.856, "@k": 0.968}) == ("REPLACE", "better")
    assert retrain.verdict(cur, {"@1": 0.880, "@k": 0.960}) == ("KEEP", "worse")  # better @1 but @3 dropped 1%p
    assert retrain.verdict(cur, {"@1": 0.840, "@k": 0.970}) == ("KEEP", "worse")
    assert retrain.month_before("2026-12-01") == "2026-11-01" and retrain.month_before("2027-01-01") == "2026-12-01"
