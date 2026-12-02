"""Cause analysis agent: rank cause candidates from past approved cases and the lot's production record.

Score of a cause code (0~1, for ranking within one answer, not a probability):
  0.40 x vote    share among past cases with the same intake label (relative to the most frequent cause)
  0.35 x recent  same product (spec) cases with this cause in the last RECENT_DAYS (relative to the most frequent)
  0.25 x signal  the lot's own record at the cause's process: strong 1.0 / medium 0.5,
                 or for material causes a material lot shared with past cases of this cause
Systemic causes the lot shows no trace of are discounted: x0.5 when it used the same machine (process causes),
x0.2 otherwise (material causes: x0.2 unless a problem lot is shared; same-supplier lots are shown, not scored).
Equipment is the one this lot actually went through (the step with the strongest signal when the lot passed the
process on several machines; the others are listed in other_equipment), given only when the lot shows a signal there or the
cause usually has a specific equipment in past cases (otherwise null = sporadic, not attributable).
"""
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from langsmith import traceable
from pydantic import BaseModel

from . import llm, manufacturing
from .. import privacy, similar_rank

from ..asof import process_token
from ..tools.inspection import tested_at
from ..tools.names import certainty_name, event_name, item_name, josa

log = logging.getLogger(__name__)

RECENT_DAYS = 60
W_VOTE, W_RECENT, W_SIGNAL = 0.40, 0.35, 0.25
SIGNAL_SCORE = {"strong": 1.0, "medium": 0.5, "none": 0.0}
# Systemic causes (past cases usually name an equipment, or a material lot) should show up in this lot's record.
# Without a signal at that process the score is cut, more when the lot did not pass any equipment seen in past cases.
SYSTEMIC_SHARE = 0.5
PENALTY_NO_MATCH = 0.8          # tuned on 2026-07~09, checked on 2026-10~ (results/)
PENALTY_MATCH_NO_SIGNAL = 0.5

_hide = lambda inputs: {k: v for k, v in inputs.items() if k not in ("masters", "store")}


def _shift(ts, days):
    return (datetime.fromisoformat(ts) + timedelta(days=days)).isoformat(timespec="seconds")


def _day_num(ts):
    return datetime.fromisoformat(ts).timestamp() / 86400


def _day(ts):
    return ts[:10] if ts else ""


def _step_evidence(step, process_name):
    out = []
    if step["out_of_spec"] or step["z_by_item"]:
        item, z = max(step["z_by_item"].items(), key=lambda kv: abs(kv[1]), default=(None, 0.0))
        parts = []
        if step["out_of_spec"]:
            parts.append(f"규격 이탈 {step['out_of_spec']}건")
        if item and abs(z) >= 3:
            parts.append(f"{item_name(item)} {z:+.1f}σ (직전 90일 대비)")
        if parts:
            out.append({"type": "PROCESS_SIGNAL",
                        "summary": f"{process_name} · {step['equipment_id']} " + ", ".join(parts),
                        "ref_table": "process_run", "ref_id": f"{step['process_id']}@{step['equipment_id']}",
                        "occurred_at": step["started_at"]})
    for e in step["abnormal_events"]:
        out.append({"type": "EQUIPMENT_EVENT", "summary": f"{step['equipment_id']} {event_name(e['event_type'])}: {e['description']}",
                    "ref_table": "equipment_event", "ref_id": f"{e['event_type']}@{step['equipment_id']}",
                    "occurred_at": e["occurred_at"]})
    return out


# Re-review after QA (graph: qa_review -> mfg_investigate -> cause_recheck -> qa_review). Chosen on 2026-07~09, checked
# on 2026-10~: cause@1 78.2% -> 83.3% (results/20261127_qa_recheck_v6.md).
RECHECK_NEIGHBOR = 0.5      # x (same-symptom returns on neighbouring lots of this candidate / most among candidates)
RECHECK_PRODUCTION = 0.1    # QA found this lot's own production record for the candidate
# The manufacturing agent counts neighbouring returns only for an ongoing incident: one other return is not one.
# 2026-09~12 (cause-lr-2026-09-01, not trained on): cause@1 89.4% -> 89.9%, new incidents 67.7% -> 69.8%
# (results/20261201_recheck_v2_v6.md).
RECHECK_MIN_NEIGHBORS = 2


def recheck(candidates, neighbors, checks):
    """Re-rank after QA's review and the manufacturing agent's extra investigation. Returns True if the order changed.

    New score = (score + 0.5 x neighbour share + 0.1 x production record) / 1.6, so it stays in 0~1. Each candidate with
    neighbouring returns gets a NEIGHBOR_RETURNS evidence line.
    """
    if len(candidates) < 2:
        return False
    before = [c["cause_code"] for c in candidates]
    neighbors = {k: v for k, v in neighbors.items() if v.get("count", 0) >= RECHECK_MIN_NEIGHBORS}
    most = max((neighbors.get(c["cause_code"], {}).get("count", 0) for c in candidates), default=0) or 1
    production = {k["cause_code"]: any(s.startswith("생산 기록") for s in k["satisfied"]) for k in checks}
    for c in candidates:
        n = neighbors.get(c["cause_code"], {"count": 0})
        raw = c["score"] + RECHECK_NEIGHBOR * n["count"] / most + RECHECK_PRODUCTION * production.get(c["cause_code"], False)
        c["_recheck"] = raw
        c["score"] = round(raw / (1 + RECHECK_NEIGHBOR + RECHECK_PRODUCTION), 2)
        if n["count"]:
            c["evidence"].append({"type": "NEIGHBOR_RETURNS",
                                  "summary": f"{n['where']} 인접 Lot에서 같은 증상 반품 {n['count']}건 "
                                             f"(최근 {', '.join(n['rma_ids'])})",
                                  "ref_table": "rma_claim", "ref_id": n["rma_ids"][0], "occurred_at": None})
    order = sorted(range(len(candidates)), key=lambda i: (-candidates[i]["_recheck"], i))
    candidates[:] = [candidates[i] for i in order]
    for rank, c in enumerate(candidates, 1):
        c["rank"] = rank
        c.pop("_recheck", None)
    return [c["cause_code"] for c in candidates] != before


# Hypothesis comparison (the cause agent's own judgment): rank 1 against rank 2
CLOSE_MARGIN = 0.10   # 2026-09~12 through the graph: margin < 0.10 -> rank 1 right 57.6%, answer in the top 2 83.0%
                      # (335 of 3,104); otherwise rank 1 right 94.3% (results/20261202_agent_roles_v6.md)
EVIDENCE_NAMES = {"SIMILAR_CASE": "유사 사례", "PROCESS_SIGNAL": "공정 신호", "EQUIPMENT_EVENT": "설비 이벤트",
                  "INSPECTION": "검사 기록", "MATERIAL": "자재 기록", "SUPPLIER": "공급사 이력",
                  "NEIGHBOR_RETURNS": "인접 Lot 반품", "PRIOR_QA_DECISION": "선행 QA 판정"}


def compare(masters, candidates):
    """Rank 1 against rank 2: score margin, evidence only one of them has, and what would tell them apart (each cause's
    required evidence from the cause master). None with fewer than two candidates."""
    if len(candidates) < 2:
        return None
    a, b = candidates[0], candidates[1]
    ta, tb = ({e["type"] for e in c["evidence"]} for c in (a, b))
    margin = round(a["score"] - b["score"], 2)
    close = margin < CLOSE_MARGIN
    only_a = [EVIDENCE_NAMES.get(t, t) for t in sorted(ta - tb)]
    only_b = [EVIDENCE_NAMES.get(t, t) for t in sorted(tb - ta)]
    if "PRIOR_QA_DECISION" in ta and margin < 0:
        why = f"점수는 {josa(b['cause_name'], '이')} 높지만 같은 생산 범위의 QA 판정이 있어 {josa(a['cause_name'], '을')} 먼저 봅니다."
    elif only_a:
        why = f"{a['cause_name']}에만 {', '.join(only_a)} 근거가 있습니다."
    else:
        why = f"근거 종류는 같고, 과거 사례 비중과 최근 사례에서 {josa(a['cause_name'], '이')} 앞섭니다."
    need = lambda c: masters["causes"].get(c["cause_code"], {}).get("required_evidence")
    return {"top": a["cause_code"], "runner_up": b["cause_code"], "margin": margin, "close_call": close,
            "only_top": only_a, "only_runner_up": only_b, "why_top": why,
            "tell_apart": [{"cause_code": c["cause_code"], "cause_name": c["cause_name"], "check": need(c)}
                           for c in (a, b) if need(c)]}


EXISTING_ISSUE = "기존 불량 추가 반품"
EXISTING_TOP = 3        # a QA decision counts when its cause is among the top 3 candidates
MATCH_NAMES = {"SAME_LOT": "같은 Lot", "SAME_EQUIPMENT": "같은 설비", "SAME_MATERIAL_LOT": "같은 자재 Lot"}
# Beyond the same lot, sharing a machine or material lot is not enough: this lot must itself show the cause
# (2026-10~ v6: same-machine suggestions 43% -> 55% right with none of the right ones lost, results/)
LOT_EVIDENCE = {"SAME_EQUIPMENT": {"PROCESS_SIGNAL", "EQUIPMENT_EVENT"}, "SAME_MATERIAL_LOT": {"MATERIAL", "SUPPLIER"}}


def existing_issue(masters, store, lot_trace, candidates):
    """Is this return one more of a defect QA already decided? An earlier return whose cause QA applied by as_of
    (store.applied_causes), with the same cause as one of the top 3 candidates, from the same production scope: the same
    lot, or a lot that shared the cause's suspect point (manufacturing.shared_scope: same machine +-2 days, same material
    lot) when this lot also shows the cause (LOT_EVIDENCE). Returns None when there is no such return; same time or same symptom alone stays in similar_cases.
    Candidates are checked in rank order, the same lot before the wider scope."""
    lot_id = lot_trace.get("lot_id")
    if not lot_id or not candidates:
        return None
    for c in candidates[:EXISTING_TOP]:
        scopes = [({lot_id}, "같은 Lot", "SAME_LOT")]
        lots, where, match = manufacturing.shared_scope(masters, store, lot_trace, c["cause_code"])
        if lots and LOT_EVIDENCE[match] & {e["type"] for e in c["evidence"]}:
            scopes.append((lots, where, match))
        for lots, where, match in scopes:
            hits = [r for r in store.applied_causes(lots) if r["cause_code"] == c["cause_code"]]
            if not hits:
                continue
            base = hits[-1]  # the latest decision: the investigation the return would join now
            same_inv = [r for r in hits if r["investigation_id"] == base["investigation_id"]]
            certainty = certainty_name(base["certainty_status"])
            day = base["decided_at"][:10]
            scope = "같은 Lot의" if match == "SAME_LOT" else f"같은 생산 범위({where})의"
            reason = (f"{scope} {base['rma_id']}에 QA가 {day}에 원인을 {josa(c['cause_name'], '으로')} {certainty}했고, "
                      f"이번 반품의 원인 후보에도 같은 원인이 있어 기존 불량의 추가 반품으로 보입니다.")
            if len(same_inv) > 1:
                reason += f" 이 범위에서 같은 조사({base['investigation_id']})로 판정된 반품이 이미 {len(same_inv)}건입니다."
            return {"suggestion": EXISTING_ISSUE, "investigation_id": base["investigation_id"],
                    "base_rma_id": base["rma_id"], "cause_code": c["cause_code"], "cause_name": c["cause_name"],
                    "certainty": base["certainty_status"], "decided_at": base["decided_at"], "match": match,
                    "where": where, "related_rma_ids": [r["rma_id"] for r in reversed(same_inv)][:5],
                    "related_count": len(same_inv), "original_rank": c["rank"], "reason": reason}
    return None


def _scope_text(issue):
    return "같은 Lot의" if issue["match"] == "SAME_LOT" else f"같은 생산 범위({issue['where']})의"


def promote(candidates, issue):
    """Put the cause of an existing QA decision first (it is among the top 3) and add the decision as evidence.
    Returns True if the order changed. Safe to call again after a re-rank."""
    if not issue:
        return False
    i = next((k for k, c in enumerate(candidates) if c["cause_code"] == issue["cause_code"]), None)
    if i is None:
        return False
    c = candidates[i]
    if not any(e["type"] == "PRIOR_QA_DECISION" for e in c["evidence"]):
        c["evidence"].append({"type": "PRIOR_QA_DECISION",
                              "summary": f"{_scope_text(issue)} {issue['base_rma_id']}에 QA가 같은 원인을 "
                                         f"{certainty_name(issue['certainty'])}함 (조사 {issue['investigation_id']})",
                              "ref_table": "claim_cause", "ref_id": issue["base_rma_id"],
                              "occurred_at": issue["decided_at"]})
    if i == 0:
        return False
    candidates.insert(0, candidates.pop(i))
    for rank, cand in enumerate(candidates, 1):
        cand["rank"] = rank
    return True


@traceable(name="rank_causes", run_type="tool", process_inputs=_hide)
def rank_causes(masters, store, claim, lot_trace, top_k=3, ranker=...):
    """Ranked cause candidates with evidence and a template explanation. [] when no past case has this label.

    ranker: learned reordering of C's top 3 (rma_agent/ranker.py). Default: RMA_CAUSE_RANKER (off unless set).
    """
    label = claim.get("intake_label")
    cases = store.past_cases(intake_label=label) if label else []
    if not cases:
        return []
    minor = masters["symptoms"].get(label, {}).get("minor_name", label)
    by_cause = defaultdict(list)
    for case in cases:
        by_cause[case.cause_code].append(case)
    n_max = max(len(group) for group in by_cause.values())
    since = _shift(store.as_of, -RECENT_DAYS)
    recent_by_cause = {code: [c for c in group if c.applied_at >= since and c.spec_id == claim.get("spec_id")]
                       for code, group in by_cause.items()}
    recent_max = max(len(v) for v in recent_by_cause.values()) or 1
    steps = defaultdict(list)  # a lot can pass one process on several machines (loads, rework)
    for step in lot_trace["steps"]:
        steps[step["process_id"]].append(step)
    lot_materials = {m["material_lot_id"]: m for m in lot_trace["materials"]}

    candidates = []
    for code, group in by_cause.items():
        master = masters["causes"].get(code, {})
        category = master.get("cause_category") or group[-1].cause_category
        process_id = master.get("process_id")
        process_name = masters["processes"].get(process_id, {}).get("process_name", process_id)
        cause_name = master.get("cause_name", code)
        recent = recent_by_cause[code]
        with_equipment = sum(1 for c in group if c.equipment_id) / len(group)
        vote, recent_score = len(group) / n_max, len(recent) / recent_max

        signal, equipment, other_equipment, evidence, sentences, fit = 0.0, None, [], [], [], 1.0
        if recent:
            last = max(recent, key=lambda c: c.applied_at)
            evidence.append({"type": "SIMILAR_CASE",
                             "summary": f"{last.rma_id} ({_day(last.opened_at)}, 같은 제품) → {cause_name}, "
                                        f"{last.equipment_id or '장비 특정 불가'}, {certainty_name(last.certainty)}",
                             "ref_table": "rma_claim", "ref_id": last.rma_id, "occurred_at": last.opened_at})
            sentences.append(f"같은 제품({claim.get('spec_id')})의 {minor} 반품이 최근 {RECENT_DAYS}일 동안 "
                             f"{len(recent)}건 {josa(cause_name, '으로')} 확정됐습니다.")
        evidence.append({"type": "SIMILAR_CASE",
                         "summary": f"과거 {minor} 반품 {len(cases)}건 중 {len(group)}건이 {cause_name}",
                         "ref_table": "cause_assessment", "ref_id": code, "occurred_at": None})
        if not recent:
            sentences.append(f"과거 {minor} 반품 {len(cases)}건 중 {len(group)}건이 이 원인으로 확정됐습니다.")

        if category == "MATERIAL":
            past_lots = {m for c in group for m in c.material_lot_ids}
            shared = [m for m in lot_materials if m in past_lots]
            if shared:
                signal = 1.0
                for m in shared:
                    evidence.append({"type": "MATERIAL",
                                     "summary": f"자재 Lot {m} ({lot_materials[m]['material_type']}): 과거 {cause_name} 확정 사례와 같은 Lot",
                                     "ref_table": "material_lot", "ref_id": m, "occurred_at": lot_materials[m]["issued_at"]})
                sentences.append(f"이 Lot에 쓰인 자재 Lot {josa(', '.join(shared), '이')} 과거 확정 사례와 같습니다.")
            elif past_lots and sum(1 for c in group if c.material_lot_ids) / len(group) >= SYSTEMIC_SHARE:
                fit = 1 - PENALTY_NO_MATCH  # past cases name problem material lots; this lot used none of them
                # Same supplier and material type, other lot: shown for QA (a supplier problem can spread over its
                # lots) but not scored. Scoring it at x0.5 did not help on 2026-07~09 (results/v5_material_supplier.md).
                past_sources = set(store.material_lot_sources(past_lots).values())
                same_source = [m for m, row in lot_materials.items()
                               if (row["supplier_id"], row["material_type"]) in past_sources]
                for m in same_source:
                    row = lot_materials[m]
                    evidence.append({"type": "SUPPLIER",
                                     "summary": f"자재 Lot {m} ({row['material_type']}): 과거 {cause_name} 확정 사례와 "
                                                f"같은 공급사({row['supplier_id']})의 다른 Lot",
                                     "ref_table": "material_lot", "ref_id": m, "occurred_at": row["issued_at"]})
                if same_source:
                    suppliers = ", ".join(sorted({lot_materials[m]["supplier_id"] for m in same_source}))
                    sentences.append(f"과거 사례의 문제 자재 Lot을 이 Lot은 쓰지 않았지만, 자재 Lot {josa(', '.join(same_source), '은')} "
                                     f"같은 공급사({suppliers})의 다른 Lot입니다.")
                else:
                    sentences.append("과거 사례의 문제 자재 Lot을 이 Lot은 쓰지 않았습니다.")
        elif category == "INSPECTION" and process_id:
            tested = tested_at(lot_trace, process_id, masters["equipment_process"])
            if tested and with_equipment >= 0.5:
                equipment = max(tested, key=lambda eq: tested[eq][1])
        elif process_id and process_id in steps:
            past_equipment = Counter(c.equipment_id for c in group if c.equipment_id)
            ordered = sorted(steps[process_id], key=lambda st: (-SIGNAL_SCORE[st["signal"]], -st["max_abs_z"],
                                                                 -past_equipment[st["equipment_id"]], st["started_at"]))
            step = ordered[0]
            alternates = [st["equipment_id"] for st in ordered[1:] if st["equipment_id"] != step["equipment_id"]]
            signal = SIGNAL_SCORE[step["signal"]]
            step_evidence = _step_evidence(step, process_name)
            evidence += step_evidence
            if signal or with_equipment >= 0.5:
                equipment = step["equipment_id"]
                other_equipment = list(dict.fromkeys(alternates))
            if step_evidence:
                sentences.append(f"이 Lot은 {_day(step['started_at'])} {step['equipment_id']}에서 {process_name} 공정을 거쳤고, "
                                 + "; ".join(e["summary"] for e in step_evidence) + ".")
            else:
                sentences.append(f"이 Lot의 {process_name} 공정({step['equipment_id']}) 기록에는 이상 신호가 없습니다.")
            if with_equipment >= SYSTEMIC_SHARE and not signal:
                if {st["equipment_id"] for st in steps[process_id]} & set(past_equipment):
                    fit = 1 - PENALTY_MATCH_NO_SIGNAL
                else:
                    fit = 1 - PENALTY_NO_MATCH
                    sentences.append(f"과거 사례의 장비({', '.join(sorted(past_equipment))})를 이 Lot은 거치지 않았습니다.")

        types = {e["type"] for e in evidence}
        past_eq = {c.equipment_id for c in group if c.equipment_id}
        lot_eq = {st["equipment_id"] for st in steps.get(process_id, [])} if process_id else set()
        features = {  # inputs of the learned ranker (rma_agent/ranker.py); not in the response
            "vote": vote, "recent": recent_score, "recent_n": len(recent), "n_cases": len(group), "n_label": len(cases),
            "signal": signal, "fit": fit, "with_equipment": with_equipment,
            "has_process_signal": "PROCESS_SIGNAL" in types, "has_event": "EQUIPMENT_EVENT" in types,
            "has_material": "MATERIAL" in types, "has_supplier": "SUPPLIER" in types,
            "lot_passed_past_equipment": bool(lot_eq & past_eq), "category": category,
            "days_since_last": (_day_num(store.as_of) - _day_num(max(c.applied_at for c in group))),
        }
        candidates.append({
            "_features": features,
            "cause_code": code, "cause_name": cause_name, "cause_category": category,
            "process_id": process_token(process_id, category), "process_name": process_name,
            "equipment_id": equipment,
            "score": round((W_VOTE * vote + W_RECENT * recent_score + W_SIGNAL * signal) * fit, 2),
            "explanation": " ".join(sentences), "evidence": evidence,
            "other_equipment": other_equipment, "_vote": len(group), "_investigations": sorted({c.investigation_id for c in group}),
        })
    candidates.sort(key=lambda c: (-c["score"], -c["_vote"], c["cause_code"]))
    if ranker is ...:
        from ..ranker import active
        ranker = active()
    if ranker is not None:
        candidates = ranker.rerank(candidates, store, claim, cases)
    for rank, c in enumerate(candidates, 1):
        c["rank"] = rank
        c["status"], c["source"] = "PROPOSED", "AI"
    return candidates[:top_k]


_GRAMS = {}


def _text_bigrams(rma_id, text):
    """Character bigrams of a claim text (letters and digits, no spaces). Cached by claim: texts do not change."""
    grams = _GRAMS.get(rma_id)
    if grams is None:
        cleaned = "".join(ch for ch in text or "" if ch.isalnum() or ch == " ")
        grams = _GRAMS[rma_id] = frozenset(cleaned[i:i + 2] for i in range(len(cleaned) - 1) if " " not in cleaned[i:i + 2])
    return grams


@traceable(name="similar_cases", run_type="tool", process_inputs=_hide)
def similar_case_items(masters, store, claim, limit=5):
    """Past approved cases for the screen: the same intake label first, ranked by text similarity (character-bigram
    Jaccard of the whole intake text), most recent first on ties; the shown `similarity` and the final order are one
    number: Dice of the text blended with a learned same-cause probability (same lot / equipment / age ...) when the
    label is known (rma_agent/similar_rank.py).
    Without a symptom label every past case is a
    candidate. Filtering by label keeps boilerplate (greetings, requests, "Lot unknown") from pulling in cases of
    another symptom: same cause and label in the top 5 rose from 85.5% to 91.9% on 2026-10~ (chosen on 2026-08~09,
    results/20261119_similar_cases_method.md)."""
    label = claim.get("intake_label")
    labelled = label and label not in ("INSUFFICIENT_INFO", "UNCLASSIFIED")
    pool = store.past_cases(intake_label=label) if labelled else store.past_cases()
    query = _text_bigrams(claim["rma_id"], claim.get("raw_text"))
    scored = []
    for order, case in enumerate(pool):
        grams = _text_bigrams(case.rma_id, case.raw_text)
        union = len(query | grams)
        scored.append((len(query & grams) / union if union else 0.0, order, case))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    lot_id = claim.get("lot_id")
    lot_equipment = {h["equipment_id"] for h in store.lot_process_history(lot_id)} if lot_id else set()
    ordered = [(score, case) for score, _, case in scored]
    # one number for order and screen: Dice of the text, blended with the learned same-cause probability when the
    # label is known (rma_agent/similar_rank.py)
    ordered = similar_rank.blended(ordered, claim, lot_equipment, store.as_of, model=None if labelled else False)
    chosen = [(case, round(score, 2)) for score, case in ordered[:limit]]
    actions = defaultdict(list)
    for a in store.corrective_actions({c.investigation_id for c, _ in chosen}):
        actions[a["investigation_id"]].append({"category": a["action_category"], "description": a["description"],
                                              "implemented_at": a["implemented_at"], "role": a["action_role"]})
    reopened = store.reopened_investigations({c.investigation_id for c, _ in chosen})
    symptoms = masters["symptoms"]
    items = []
    for c, score in chosen:
        basis = []
        if labelled and c.intake_label == label:
            basis.append("같은 증상")
        if c.spec_id and c.spec_id == claim.get("spec_id"):
            basis.append("같은 제품")
        if lot_id and c.lot_id == lot_id:
            basis.append("같은 Lot")
        elif c.equipment_id and c.equipment_id in lot_equipment:
            basis.append(f"같은 설비({c.equipment_id})")
        if c.customer_id == claim.get("customer_id"):
            basis.append("같은 고객")
        basis.append("문장 유사")
        acts = actions.get(c.investigation_id, [])
        main = next((a for a in acts if a["role"] == "OCCURRENCE"), acts[0] if acts else None)
        items.append({
            "rma_id": c.rma_id, "opened_at": c.opened_at, "claim_date": c.opened_at[:10], "minor_code": c.intake_label,
            "minor_name": symptoms.get(c.intake_label, {}).get("minor_name"), "cause_code": c.cause_code,
            "cause_name": masters["causes"].get(c.cause_code, {}).get("cause_name", c.cause_code),
            "process_id": c.process, "equipment_id": c.equipment_id, "certainty": c.certainty, "similarity": score,
            "basis": "+".join(basis),
            "past_action": main["description"] if main else None,
            "recurrence": bool(reopened.get(c.investigation_id)),
            "days_to_resolve": (datetime.fromisoformat(c.applied_at) - datetime.fromisoformat(c.opened_at)).days,
            "snippet": c.raw_text[:60] + ("…" if len(c.raw_text) > 60 else ""),
            "corrective_actions": [{k: v for k, v in a.items() if k != "role"} for a in acts]})
    return items


class _CauseExplanation(BaseModel):
    cause_code: str
    explanation: str


class _Explanations(BaseModel):
    items: list[_CauseExplanation]


EXPLAIN = """원인 후보마다 설명을 2~3문장으로 써라.
- 이 후보가 이 순위인 이유를 근거(같은 제품 최근 사례, 과거 같은 불량 사례 수, 이 Lot의 공정 신호·설비 이벤트·자재)로 쓴다.
- 근거가 약하거나 없는 부분(예: 이 Lot 공정 기록에 이상 없음)도 쓴다.
- items에 후보마다 cause_code와 explanation을 넣는다."""


def explain_with_llm(candidates, claim, classification, outcome):
    """Replace template explanations with LLM sentences (same facts). Keeps templates on failure."""
    if not candidates or llm.model_name() is None:
        return
    try:  # phrases of the customer's text go to the LLM masked (rma_agent/privacy.py)
        spans = privacy.mask_texts(classification.get("evidence_spans") or [])
    except privacy.MaskingError as exc:
        log.error("explanations: customer text not masked, templates kept: %s", exc)
        outcome.masking_failed = True
        return
    facts = {"반품": {"고객": claim["customer_id"], "제품": claim.get("reported_part_no"), "Lot": claim.get("lot_id"),
                    "불량 형태": classification.get("minor_name"), "원문 근거": spans},
             "원인 후보": [{"rank": c["rank"], "cause_code": c["cause_code"], "원인": c["cause_name"],
                        "공정": c["process_name"], "장비": c["equipment_id"] or "특정 불가", "점수": c["score"],
                        "근거": [e["summary"] for e in c["evidence"]]} for c in candidates]}
    result = llm.write("explanations", EXPLAIN, facts, _Explanations,
                       lambda r: [i["explanation"] for i in r["items"]], outcome)
    if result:
        by_code = {i["cause_code"]: i["explanation"] for i in result["items"]}
        for c in candidates:
            c["explanation"] = by_code.get(c["cause_code"], c["explanation"])
