"""Learned pick of the first similar case (results/20261201_similar_weights_v6.md). On by default.

similar_case_items() orders past cases with the same intake label by text similarity (character-bigram Jaccard). This
model looks at that order's top TOP cases and moves the most likely "same cause" case to the first place, weighing text
similarity together with same lot / equipment the lot passed / product / customer / detection stage / age / certainty.
Places 2.. stay in text-similarity order: reordering all of them lifted Hit@1 but cut Hit@5 (results/).
v6, retrained each month on the months before (May-Dec): Hit@1 74.3% -> 84.8%, Hit@5 94.2% -> 97.0%.

Setting:  RMA_SIMILAR_MODEL=models/similar_v6.json (default), "off" = text order only.
Train:    python scripts/exp_similar_weights.py --export models/similar_v6.json [--until 2026-12-01]
A model that cannot be loaded never stops the analysis: text order is used and the reason is logged (status()).
"""
import json
import logging
import math
import os
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = "models/similar_v6.json"
TOP = 50
FEATS = ["jaccard", "jaccard_rank", "same_spec", "same_lot", "same_customer", "same_stage", "same_equipment",
         "log_days", "confirmed"]
log = logging.getLogger(__name__)
_loaded, _problems = {}, {}


def features(case, jaccard, rank, claim, lot_equipment, as_of):
    """FEATS of one past case for this claim (same function in training and serving)."""
    lot_id = claim.get("lot_id")
    days = max((datetime.fromisoformat(as_of) - datetime.fromisoformat(case.opened_at)).days, 0)
    return [jaccard, float(rank), float(case.spec_id == claim.get("spec_id")), float(bool(lot_id) and case.lot_id == lot_id),
            float(case.customer_id == claim.get("customer_id")), float(case.detection_stage == claim.get("detection_stage")),
            float(bool(case.equipment_id) and case.equipment_id in lot_equipment), math.log1p(days),
            float(case.certainty == "CONFIRMED")]


class SimilarModel:
    def __init__(self, model, path=None):
        if model.get("features") != FEATS:
            raise ValueError(f"{path}: feature list differs from this code (retrain with scripts/exp_similar_weights.py)")
        self.model, self.path, self.name = model, path, model.get("name")

    @classmethod
    def load(cls, path):
        path = Path(path)
        if not path.is_absolute():
            path = ROOT / path
        return cls(json.loads(path.read_text(encoding="utf-8")), path)

    def score(self, x):
        m = self.model
        return m["intercept"] + sum(w * (v - mu) / (s or 1.0) for w, v, mu, s in zip(m["coef"], x, m["mean"], m["scale"]))


def _setting():
    from .agents.llm import _load_dotenv
    _load_dotenv()
    return os.environ.get("RMA_SIMILAR_MODEL", DEFAULT).strip() or DEFAULT


def active():
    """The model, or None when off or not loadable (text order then)."""
    setting = _setting()
    if setting.lower() == "off":
        return None
    if setting not in _loaded:
        try:
            _loaded[setting] = SimilarModel.load(setting)
        except Exception as exc:
            _loaded[setting] = None
            _problems[setting] = f"{type(exc).__name__}: {exc}"
            log.warning("similar-case model %s not loaded, using text order only: %s", setting, exc)
    return _loaded[setting]


def status():
    """For /health: "off", the model's name, or "unavailable: <reason>"."""
    setting = _setting()
    if setting.lower() == "off":
        return "off"
    model = active()
    return model.name if model else f"unavailable: {_problems.get(setting)}"


def first_pick(ordered, claim, lot_equipment, as_of, model=None):
    """ordered: [(jaccard, case), ...] in text order. Returns the same list with the model's pick among the first TOP
    moved to the front (ties keep text order). Unchanged when no model."""
    model = model if model is not None else active()
    if not model or len(ordered) < 2:
        return ordered
    head = ordered[:TOP]
    scores = [model.score(features(c, j, r, claim, lot_equipment, as_of)) for r, (j, c) in enumerate(head, 1)]
    best = max(range(len(head)), key=lambda i: (scores[i], -i))
    return [ordered[best]] + ordered[:best] + ordered[best + 1:]
