"""Similarity of past cases as one number: text (Dice) blended with a learned "same cause" probability.

similar_case_items() finds past cases with the same intake label and ranks them by this number, which is also the
`similarity` shown on the screen, so the order and the number always agree:
    similarity = (1 - BLEND) x Dice(text) + BLEND x P(same cause | text, same lot, equipment the lot passed, product,
                 customer, detection stage, age, certainty)
Dice is 2|A&B| / (|A|+|B|) over character bigrams: the same order as the Jaccard used before, on a more readable scale
(Jaccard 0.60 = Dice 0.75). The probability comes from a logistic regression; only the text top TOP are blended.
BLEND 0.2 was chosen on 2026-09 (best Hit@1 losing at most 1%p of Hit@5). v6, retrained each month (May-Dec):
Hit@1 74.3% -> 83.6%, Hit@5 94.2% -> 95.6% (results/20261201_similar_weights_v6.md).

Setting:  RMA_SIMILAR_MODEL=models/similar_v6.json (default), "off" = Dice only.
Train:    python scripts/exp_similar_weights.py --export models/similar_v6.json [--until 2026-12-01]
A model that cannot be loaded never stops the analysis: Dice only, the reason in status() (/health similar_model).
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
BLEND = 0.2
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


def dice(jaccard):
    """Dice from Jaccard over the same bigram sets (same order, readable scale)."""
    return 2 * jaccard / (1 + jaccard) if jaccard else 0.0


def blended(ordered, claim, lot_equipment, as_of, model=None):
    """ordered: [(jaccard, case), ...] in text order. Returns [(similarity, case), ...] sorted by similarity (ties keep
    text order). Without a model: Dice for every case, text order."""
    model = model if model is not None else active()
    out = [(dice(j), i, c) for i, (j, c) in enumerate(ordered)]
    if model:
        blend = model.model.get("blend", BLEND)
        for r, (j, c) in enumerate(ordered[:TOP], 1):
            p = 1 / (1 + math.exp(-model.score(features(c, j, r, claim, lot_equipment, as_of))))
            out[r - 1] = ((1 - blend) * dice(j) + blend * p, r - 1, c)
        out[:TOP] = sorted(out[:TOP], key=lambda x: (-x[0], x[1]))
    return [(score, c) for score, _, c in out]
