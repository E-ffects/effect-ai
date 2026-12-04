"""Agent graph tests: output follows docs/api_spec.md 3-3, uses only data known at as_of, and is deterministic."""
import random

import pytest

from rma_agent import run_analysis, similar_cases
from rma_agent.agents.runtime import get_runtime

AGENT_ORDER = ["ORCHESTRATOR", "QA", "MANUFACTURING", "CAUSE_ANALYSIS", "QA", "MANUFACTURING", "CS"]
# the re-review loop is folded into step 5 (QA): QA asks -> manufacturing investigates -> cause re-ranks -> QA reviews
LOOP_ORDER = ["QA", "MANUFACTURING", "CAUSE_ANALYSIS", "QA"]


def sample_claims(n=25, seed=11):
    conn = get_runtime().conn
    ids = [r[0] for r in conn.execute("select rma_id from rma_claim where opened_at>='2026-06-01' order by rma_id")]
    return random.Random(seed).sample(ids, n)


@pytest.fixture(scope="module")
def example():
    progress = []
    out = run_analysis("RMA-08927", on_progress=lambda agent, done, total: progress.append((agent, done, total)))
    return out, progress


def test_response_fields(example):
    out, _ = example
    assert out["status"] == "SUCCEEDED" and out["as_of"] == "2026-11-20T12:41:37+09:00"
    result = out["result"]
    assert set(result) == {"classification", "qa_review", "trace_summary", "cause_candidates",
                           "escape_candidates", "candidate_lots", "recurrence_check", "existing_issue", "similar_cases", "drafts",
                           "analysis_plan", "incident", "cause_comparison", "orchestration"}
    for c in result["cause_candidates"]:
        assert {"rank", "status", "source", "cause_code", "process_id", "equipment_id", "score", "explanation",
                "evidence"} <= set(c)
        assert c["status"] == "PROPOSED" and c["source"] == "AI" and 0 <= c["score"] <= 1
        assert not any(k.startswith("_") for k in c)
    assert [c["rank"] for c in result["qa_review"]["candidate_checks"]] == [c["rank"] for c in result["cause_candidates"]]


def test_example_answer(example):
    """RMA-08927 (P13 follow-up, v5; v4 example was RMA-08743). Outer-layer etch residue on OLE-02, E-Test fixture escape on ET-02."""
    result = example[0]["result"]
    top = result["cause_candidates"][0]
    assert (top["cause_code"], top["process_id"], top["equipment_id"]) == ("OL_ETCH_RESIDUE", "OL_ETCH", "OLE-02")
    assert result["qa_review"]["analysis_level"] == "L3" and result["qa_review"]["needs_approval"]
    assert result["escape_candidates"][0]["equipment_id"] == "ET-02"


def test_trace_and_progress(example):
    out, progress = example
    assert [s["agent"] for s in out["trace"]] == AGENT_ORDER
    assert [s["step"] for s in out["trace"]] == list(range(1, 8))
    assert sorted(done for _, done, _ in progress) == list(range(1, 8)) and all(t == 7 for _, _, t in progress)
    step5 = out["trace"][4]
    assert [s["agent"] for s in step5["substeps"]] == LOOP_ORDER and [s["step"] for s in step5["substeps"]] == [1, 2, 3, 4]
    assert "추가 조사 요청" in step5["substeps"][0]["action"] and step5["substeps"][2]["action"].startswith("재검토 순위")
    assert step5["action"].startswith("후보별 근거 검토 → 제조 추가 조사 → 원인 재정렬")
    assert step5["elapsed_ms"] == sum(s["elapsed_ms"] for s in step5["substeps"])
    assert all("substeps" not in t for i, t in enumerate(out["trace"]) if i != 4)


@pytest.mark.parametrize("rma_id", sample_claims())
def test_no_future_evidence(rma_id):
    out = run_analysis(rma_id)
    as_of, result = out["as_of"], out["result"]
    evidence = [e for c in result["cause_candidates"] for e in c["evidence"]]
    evidence += [e for c in result["escape_candidates"] for e in c["evidence"]]
    for e in evidence:
        assert e["occurred_at"] is None or e["occurred_at"] <= as_of, e
    for case in result["similar_cases"]:
        assert case["opened_at"] <= as_of


def test_deterministic():
    first, second = run_analysis("RMA-08927"), run_analysis("RMA-08927")
    assert first["result"] == second["result"]


def test_mode_a_falls_back_to_b():
    out = run_analysis("RMA-08927", mode="A")
    assert "MODE_A_NOT_READY" in out["warnings"] and out["result"]["cause_candidates"]


def test_similar_cases_known_before_as_of():
    out = similar_cases("RMA-08927", limit=5)
    assert 0 < len(out["items"]) <= 5
    assert all(item["opened_at"] <= out["as_of"] for item in out["items"])


@pytest.mark.parametrize("kwargs, error", [
    ({"rma_id": "RMA-99999"}, "CLAIM_NOT_FOUND"),
    ({"rma_id": "RMA-08927", "as_of": "2026-11-01T00:00:00+09:00"}, "CLAIM_NOT_FOUND"),   # before it was opened
    ({"rma_id": "RMA-08927", "as_of": "2026-11-20T10:00:00+09:00"}, "AS_OF_INVALID"),     # opened 08:56, triaged 12:41
    ({"rma_id": "RMA-08927", "as_of": "2026-11-20 14:40"}, "AS_OF_INVALID"),              # no time zone
    ({"rma_id": "RMA-08927", "as_of": "yesterday"}, "AS_OF_INVALID"),
    ({"rma_id": "RMA-08927", "mode": "C"}, "INVALID_INPUT"),
    ({"rma_id": "", "top_k": 3}, "INVALID_INPUT"),
])
def test_errors_carry_spec_codes(kwargs, error):
    from rma_agent.errors import RmaAgentError
    with pytest.raises(RmaAgentError) as info:
        run_analysis(**kwargs)
    assert info.value.code == error


def test_error_body_matches_frontend():
    from rma_agent.errors import ClaimNotFound
    assert ClaimNotFound("RMA-99999 접수를 찾을 수 없습니다").body() == {
        "detail": "RMA-99999 접수를 찾을 수 없습니다", "code": "CLAIM_NOT_FOUND"}


def test_evidence_spans_come_from_the_customer_text():
    """INSUFFICIENT_INFO claims store the QA-confirmed symptom's phrase; it must not show up as intake evidence."""
    conn = get_runtime().conn
    rma_id = conn.execute("""select i.rma_id from rma_item i join symptom_assessment s using(rma_item_id)
                             where s.intake_label in ('INSUFFICIENT_INFO', 'UNCLASSIFIED') and s.reclassified_at is null
                             order by i.rma_id limit 1""").fetchone()[0]
    out = run_analysis(rma_id)
    text = conn.execute("select raw_text from rma_claim where rma_id=?", (rma_id,)).fetchone()[0]
    assert all(s in text for s in out["result"]["classification"]["evidence_spans"])


def test_reply_asks_the_customer_when_symptom_is_not_classified():
    """Symptom not confirmed (UNCLASSIFIED, no QA reclassification): the reply asks what happened and names no cause; candidates are flagged as provisional."""
    from rma_agent.agents.classifier import DEFAULT_QUESTION
    conn = get_runtime().conn
    rma_id = conn.execute("""select i.rma_id from rma_item i join symptom_assessment s using(rma_item_id)
                             where s.intake_label in ('INSUFFICIENT_INFO', 'UNCLASSIFIED') and s.reclassified_at is null
                             order by i.rma_id limit 1""").fetchone()[0]
    out = run_analysis(rma_id)
    reply = out["result"]["drafts"]["customer_reply"]
    from rma_agent.agents.cs import UNCLASSIFIED_REQUEST
    assert UNCLASSIFIED_REQUEST[:30] in reply   # UNCLASSIFIED: photo and conditions (INSUFFICIENT_INFO: DEFAULT_QUESTION)
    assert not any(c["cause_name"] in reply for c in out["result"]["cause_candidates"])
    assert "SYMPTOM_NOT_CONFIRMED" in out["warnings"]


def test_reply_names_only_the_cause_category_when_classified(example):
    out, _ = example
    reply = out["result"]["drafts"]["customer_reply"]
    assert not any(c["cause_name"] in reply or c["process_name"] in reply for c in out["result"]["cause_candidates"])
    assert any(area in reply for area in ("공정 쪽 요인", "자재 쪽 요인", "검사 단계 쪽 요인", "조사 중"))
    assert "SYMPTOM_NOT_CONFIRMED" not in out["warnings"]


def test_candidate_lots_share_something_known_by_as_of(example):
    out, _ = example
    lots = out["result"]["candidate_lots"]
    assert lots["window_hours"] == 24 and lots["total"] >= len(lots["items"]) > 0 and len(lots["items"]) <= 20
    first = lots["items"][0]
    assert first["matches_top_cause"] and first["shared"][0]["equipment_id"] == "OLE-02"  # leading cause's machine first
    for lot in lots["items"]:
        assert lot["lot_id"] != out["result"]["trace_summary"]["lot_id"] and lot["shared_count"] == len(lot["shared"])
        assert lot["started_at"] <= out["as_of"]
        assert lot["first_shipped_at"] is None or lot["first_shipped_at"] <= out["as_of"]
        for x in lot["shared"]:
            assert x["type"] in ("EQUIPMENT", "MATERIAL")
            if x["type"] == "EQUIPMENT":
                assert x["gap_hours"] <= 24


def test_recurrence_outside_the_action_scope():
    """P04R (v5): desmear fix applied on DSM-02 only; the cause came back on DSM-01."""
    rc = run_analysis("RMA-08218")["result"]["recurrence_check"]
    assert rc["status"] == "RECURRENCE"
    assert rc["corrective_action"]["scope"] == {"equipment": ["DSM-02"]}
    assert rc["checks"]["produced_after_action"] and rc["checks"]["in_action_scope"] is False
    assert "수평 전개" in rc["reason"]


def test_no_recurrence_verdict_without_a_tracked_action(example):
    out, _ = example  # outer-layer etch residue had no implemented action at this as_of
    assert out["result"]["recurrence_check"]["status"] == "NOT_APPLICABLE"


@pytest.mark.parametrize("rma_id,status,suggestion", [
    ("RMA-08218", "RECURRENCE", "확산형 재발"),        # recurred outside the fixed machine
    ("RMA-07085", "PRE_ACTION_PRODUCT", "조치 전 생산품"),
    ("RMA-08927", "NOT_APPLICABLE", "신규"),           # no action on the cause yet
    ("RMA-06577", "PENDING_CAUSE_REVIEW", None),       # after the action, no production evidence: cause first
    ("RMA-08972", "NOT_APPLICABLE", None),             # symptom not confirmed: no suggestion
])
def test_recurrence_suggestion_uses_the_screen_words(rma_id, status, suggestion):
    rc = run_analysis(rma_id)["result"]["recurrence_check"]
    assert (rc["status"], rc["suggestion"]) == (status, suggestion)


def test_similar_case_items_carry_screen_fields():
    out = similar_cases("RMA-08927", limit=5)
    for item in out["items"]:
        assert item["claim_date"] == item["opened_at"][:10] and item["opened_at"] <= out["as_of"]
        assert item["basis"].endswith("문장 유사") and item["basis"].startswith("같은 증상")
        assert isinstance(item["recurrence"], bool) and item["days_to_resolve"] >= 0
        assert item["cause_name"] and item["minor_name"]
    assert any("같은 Lot" in i["basis"] for i in out["items"])  # earlier returns from LT-01603


def test_service_action_from_similar_cases_known_by_as_of(example):
    """drafts.service_action (Spring_API_v4 4-7): from the handling of the similar cases on screen, decided by as_of."""
    out, _ = example
    res = out["result"]
    p = res["drafts"]["service_action"]
    assert set(p) >= {"action_type", "board_qty", "basis", "similar_case_count", "expected_days"}
    assert p["action_type"] in ("REPLACEMENT_SHIPMENT", "CREDIT_NOTE", "SORTING_SUPPORT_AND_CREDIT", "NO_CHARGE_SAMPLE_RETURN")
    conn = get_runtime().conn
    ids = [s["rma_id"] for s in res["similar_cases"]]
    rows = conn.execute(f"""select s.action_type, s.decided_at from service_action s join rma_item i using(rma_item_id)
                            where i.rma_id in ({','.join('?' * len(ids))})""", ids).fetchall()
    known = [r[0] for r in rows if r[1] <= out["as_of"]]
    assert p["similar_case_count"] == len(known) and known.count(p["action_type"]) == max(map(known.count, known))
    qty = conn.execute("select claimed_defect_qty from rma_item where rma_id='RMA-08927'").fetchone()[0]
    assert p["board_qty"] == (0 if p["action_type"] == "NO_CHARGE_SAMPLE_RETURN" else qty)
    assert all(c["cause_name"] not in p["basis"] for c in res["cause_candidates"])
    assert isinstance(p["expected_days"], int) and p["expected_days"] > 0


def test_follow_up_reply_uses_category_and_korean_action_name():
    from rma_agent import run_follow_up
    from rma_agent.agents import cs
    rid = sample_claims()[0]
    out = run_follow_up(rid, "CCL_RESIN_VOID")
    reply = out["result"]["customer_reply"]
    assert "자재 쪽 요인" in reply and "CCL_RESIN_VOID" not in reply
    assert not any(code in reply for code in cs.ACTION_NAMES)
    assert [t["agent"] for t in out["trace"]] == ["ORCHESTRATOR", "CS"]


def test_follow_up_service_action_matches_first_analysis():
    """2차 회신 초안의 처리방안·예상 일수는 화면의 처리방안(첫 분석 drafts.service_action)과 같다.
    RMA-10599는 유사 사례 기준(대금 공제)과 같은 원인 기준(선별 지원·대금 공제)의 처리가 달라, 기준이 어긋나면 실패한다."""
    from rma_agent import run_follow_up
    rid = "RMA-10599"
    first = run_analysis(rid)["result"]["drafts"]["service_action"]
    follow = run_follow_up(rid, "OL_ETCH_RESIDUE")["result"]["service_action"]
    assert first and follow
    assert (follow["action_type"], follow["expected_days"]) == (first["action_type"], first["expected_days"])


def test_re_review_loop_reranks_with_neighbouring_returns():
    """QA asks for a re-review; the manufacturing agent counts same-symptom returns on lots that shared each candidate's
    machine; the cause agent re-ranks. Only data known at as_of is used."""
    from rma_agent.agents import cause_analysis, manufacturing, qa
    from rma_agent.agents.runtime import get_runtime
    from rma_agent.asof import analysis_start
    rt = get_runtime()
    rma_id = "RMA-08927"
    as_of = analysis_start(rt.conn, rma_id)
    store = rt.store(as_of, rma_id)
    claim = store.claim(rma_id)
    lot = manufacturing.trace(rt.masters, store, rt.baseline, claim)
    cands = cause_analysis.rank_causes(rt.masters, store, claim, lot, top_k=3, ranker=None)
    found = manufacturing.neighbor_returns(rt.masters, store, claim, lot, cands)
    assert set(found) == {c["cause_code"] for c in cands}
    top = found[cands[0]["cause_code"]]
    assert top["count"] > 0 and all(r != rma_id for r in top["rma_ids"])
    opened = dict(rt.conn.execute("select rma_id, opened_at from rma_claim"))
    assert all(opened[r] <= as_of for v in found.values() for r in v["rma_ids"])
    review = qa.review(rt.masters, store, claim, cands, qa.triage(store, claim))
    cause_analysis.recheck(cands, found, review["candidate_checks"])
    assert [c["rank"] for c in cands] == [1, 2, 3] and all(0 <= c["score"] <= 1 for c in cands)
    assert any(e["type"] == "NEIGHBOR_RETURNS" for e in cands[0]["evidence"])
    scores = [c["score"] for c in cands]
    assert scores == sorted(scores, reverse=True)


def test_no_re_review_when_the_symptom_is_unknown():
    out = run_analysis("RMA-08972")  # UNCLASSIFIED intake: "same symptom" has no meaning
    assert len(out["trace"]) == 7 and not out["result"]["orchestration"]["loop"]["ran"]
    assert [s["agent"] for s in out["trace"][4]["substeps"]] == ["QA", "MANUFACTURING", "QA"]  # incident question only


def test_same_lot_returns_are_one_recurrence_event():
    """A recurring lot sends many returns. A return is a follow-up only when an earlier return from its lot is already
    confirmed as a recurrence by as_of; earlier returns alone are not enough, or the lot's recurrence could go unalerted.
    LT-01188: 05795, 05836, 05953 arrive before any is confirmed, so each is still a recurrence to alert.
    LT-01246: RMA-06789 arrives after two returns of its lot were confirmed, so it is a follow-up."""
    early = [run_analysis(r)["result"]["recurrence_check"] for r in ("RMA-05795", "RMA-05836", "RMA-05953")]
    assert [x["status"] for x in early] == ["RECURRENCE"] * 3
    assert [x["checks"]["prior_returns_on_lot"] for x in early] == [0, 1, 2]
    assert [x["checks"]["prior_recurrences_on_lot"] for x in early] == [0, 0, 0]
    assert [x["same_lot_followup"] for x in early] == [False] * 3
    assert all("후속" not in x["reason"] for x in early)
    later = run_analysis("RMA-06789")["result"]["recurrence_check"]
    assert later["status"] == "RECURRENCE" and later["same_lot_followup"] is True
    assert later["checks"]["prior_recurrences_on_lot"] == 2
    assert "이미 재발로 확정돼 있어" in later["reason"] and "같은 재발 사건의 후속 반품" in later["reason"]
    assert run_analysis("RMA-08927")["result"]["recurrence_check"]["same_lot_followup"] is False


def test_existing_issue_follows_an_earlier_qa_decision_in_the_same_production_scope():
    """QA already applied a cause to a return from the same production scope: suggest '기존 불량 추가 반품' and put that
    cause first. Same lot (RMA-07838, cause was 2nd), same machine +-2 days (RMA-07913, 2nd), same material lot
    (RMA-07894, already 1st)."""
    for rma_id, match, inv, code, rank in (("RMA-07838", "SAME_LOT", "INV-26-0014", "ENIG_NI_CORROSION", 2),
                                           ("RMA-07913", "SAME_EQUIPMENT", "INV-26-0017", "SM_CURE_INSUFFICIENT", 2),
                                           ("RMA-07894", "SAME_MATERIAL_LOT", "INV-26-0016", "PREPREG_FLOW", 1)):
        out = run_analysis(rma_id)
        issue, cands = out["result"]["existing_issue"], out["result"]["cause_candidates"]
        assert issue["suggestion"] == "기존 불량 추가 반품" and issue["match"] == match
        assert issue["investigation_id"] == inv and issue["cause_code"] == code and issue["original_rank"] == rank
        assert issue["certainty"] in ("CONFIRMED", "PROBABLE") and issue["decided_at"] <= out["as_of"]
        assert issue["base_rma_id"] != rma_id and issue["base_rma_id"] in issue["related_rma_ids"]
        assert cands[0]["cause_code"] == code and [c["rank"] for c in cands] == list(range(1, len(cands) + 1))
        assert sum(e["type"] == "PRIOR_QA_DECISION" for e in cands[0]["evidence"]) == 1
        assert "기존 불량의 추가 반품" in issue["reason"]
        assert ("1순위로" in out["trace"][3]["action"]) == (rank > 1)


def test_no_existing_issue_without_a_qa_decision_in_scope():
    out = run_analysis("RMA-07208")  # sporadic handling scratch: no machine or material to share, no QA decision on its lot
    assert out["result"]["existing_issue"] is None
    assert not any(e["type"] == "PRIOR_QA_DECISION" for c in out["result"]["cause_candidates"] for e in c["evidence"])



def test_reply_never_promises_to_hold_a_lot_we_cannot_identify():
    """Consistency rule, whatever the case: stock of 'the same lot' is held only when the lot is in our records.
    Otherwise the reply asks for the lot (or says the written lot was not found) before promising anything."""
    from rma_agent.agents import cs
    known = {"minor_code": "ELEC02", "minor_name": "쇼트"}
    unknown = {"minor_code": "INSUFFICIENT_INFO", "minor_name": "정보 부족"}
    review = {"candidate_checks": []}
    base = {"customer_id": "S05", "reported_part_no": "PCB-SSD8H-E3"}
    for classification in (known, unknown):
        traced = cs.reply_draft(None, dict(base, lot_id="LT-01694", reported_lot_no="LT-01694"), classification, [], review)
        missing = cs.reply_draft(None, dict(base, lot_id=None, reported_lot_no=None), classification, [], review)
        not_found = cs.reply_draft(None, dict(base, lot_id=None, reported_lot_no="LT-09999"), classification, [], review)
        assert "동일 Lot 재고는 출하 보류" in traced
        assert "동일 Lot 재고" not in missing and "Lot 번호(또는 Date code)를 알려 주시면" in missing
        assert "동일 Lot 재고" not in not_found and "LT-09999는 당사 출하 기록에서 확인되지 않습니다" in not_found
    assert [cs.lot_status(c) for c in ({"lot_id": "LT-1"}, {"reported_lot_no": "LT-9"}, {})] == ["TRACED", "NOT_FOUND", "MISSING"]


def test_no_recurrence_word_is_suggested_before_the_symptom_is_known():
    """Consistency rule: with an unconfirmed symptom the leading cause is a guess, so the screen gets no pre-selected
    recurrence word (not even 신규). RMA-07150: 정보 부족 intake, sporadic leading candidate."""
    rc = run_analysis("RMA-07150")["result"]["recurrence_check"]
    assert rc["status"] == "NOT_APPLICABLE" and rc["suggestion"] is None
    assert "증상이 아직 확인되지 않아" in rc["reason"]
    assert run_analysis("RMA-07208")["result"]["recurrence_check"]["suggestion"] == "신규"  # known symptom: unchanged


def test_similar_cases_order_and_shown_similarity_are_one_number(monkeypatch):
    """similarity = 0.8 x Dice(text) + 0.2 x learned same-cause probability, and the list is sorted by it, so the
    screen never shows a lower number above a higher one. RMA-08927: all five are the same cause (outer-layer etch
    residue); with the model off the old text order comes back on the Dice scale (results/20261201_similar_weights_v6.md)."""
    from rma_agent import similar_rank
    monkeypatch.setenv("RMA_SIMILAR_MODEL", "models/similar_v6.json")
    items = similar_cases("RMA-08927", limit=5)["items"]
    sims = [i["similarity"] for i in items]
    assert sims == sorted(sims, reverse=True) and all(0 <= v <= 1 for v in sims)
    assert {i["cause_code"] for i in items} == {"OL_ETCH_RESIDUE"}
    assert similar_rank.status() == "similar-lr-2026-12-01"
    monkeypatch.setenv("RMA_SIMILAR_MODEL", "off")
    plain = similar_cases("RMA-08927", limit=5)["items"]
    assert [i["similarity"] for i in plain] == sorted((i["similarity"] for i in plain), reverse=True)
    assert "FOREIGN_MATERIAL" in {i["cause_code"] for i in plain}  # text alone lets another cause in
    assert round(similar_rank.dice(0.6), 2) == 0.75
    monkeypatch.setenv("RMA_SIMILAR_MODEL", "models/no_such_model.json")  # never stops: Dice only, reason in status
    assert [i["rma_id"] for i in similar_cases("RMA-08927", limit=5)["items"]] == [i["rma_id"] for i in plain]
    assert similar_rank.status().startswith("unavailable: FileNotFoundError")
