"""Engine tests: discrepancy classification, decisions, proposed list and safety screen."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from medagent.mcp.schema import validate
from medagent.mcp.tools import _PATIENT_CONTEXT, _SCREEN_OUTPUT
from medagent.medrec.engine import (
    MedRecInputError,
    Reconciliation,
    reconcile,
    reconcile_request,
)
from medagent.medrec.schema import PATIENT_CONTEXT_SCHEMA, RECONCILE_OUTPUT_SCHEMA
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from medagent.safety.pii_hasher import hash_pii

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "medrec"


def run(history: list[Any], orders: list[Any], **kwargs: Any) -> Reconciliation:
    kwargs.setdefault("safety_screen", False)
    return reconcile(history, orders, **kwargs)


def types(result: Reconciliation) -> list[str]:
    return sorted(d.type for d in result.discrepancies)


def only(result: Reconciliation, kind: str) -> Any:
    found = [d for d in result.discrepancies if d.type == kind]
    assert len(found) == 1, [d.as_dict() for d in result.discrepancies]
    return found[0]


def decide(result: Reconciliation, **choices: dict[str, Any]) -> list[dict[str, Any]]:
    """Build decisions keyed by discrepancy type."""
    return [
        {"discrepancy_id": d.id, **choices[d.type]}
        for d in result.discrepancies
        if d.type in choices
    ]


def test_identical_lists_with_equivalent_units_and_frequencies_have_no_discrepancy() -> None:
    result = run(
        ["metformin 1 g PO BID", "levothyroxine 100 mcg PO qAM", "Coumadin 5 mg daily"],
        [
            "metformin 1000 mg by mouth twice daily",
            "levothyroxine 0.1 mg orally every morning",
            "warfarin 5 mg once daily",
        ],
    )
    assert result.discrepancies == ()
    assert result.status == "complete"
    assert [pair["changes"] for pair in result.matched] == [[], [], []]


def test_omission() -> None:
    result = run(["lisinopril 10 mg daily", "atorvastatin 40 mg qhs"], ["lisinopril 10 mg daily"])
    omission = only(result, "omission")
    assert [e.entry_id for e in omission.entries] == ["H2"]
    assert omission.severity.value == "MODERATE"
    assert "no order continues it" in omission.explanation


def test_new_medication() -> None:
    result = run(["lisinopril 10 mg daily"], ["lisinopril 10 mg daily", "ondansetron 4 mg q8h prn"])
    new = only(result, "new_medication")
    assert [e.entry_id for e in new.entries] == ["O2"]
    assert "not in the medication history" in new.explanation


def test_dose_change_reports_ratio_and_daily_amounts() -> None:
    result = run(["lisinopril 10 mg daily"], ["lisinopril 20 mg daily"])
    change = only(result, "dose_change")
    assert change.details["ratio"] == 2.0
    assert (change.details["daily_history"], change.details["daily_orders"]) == ("10 mg", "20 mg")
    assert "10 mg" in change.explanation and "20 mg" in change.explanation


def test_tenfold_dose_difference_is_critical() -> None:
    change = only(run(["digoxin 0.125 mg daily"], ["digoxin 1.25 mg daily"]), "dose_change")
    assert change.severity.value == "CRITICAL"
    assert "decimal or unit error" in change.explanation


def test_frequency_change_including_prn_and_time_of_day() -> None:
    assert only(
        run(["metoprolol 25 mg BID"], ["metoprolol 25 mg TID"]), "frequency_change"
    ).details["changes"] == ["rate"]
    prn = only(run(["oxycodone 5 mg q6h"], ["oxycodone 5 mg q6h prn"]), "frequency_change")
    assert prn.details["changes"] == ["prn"]
    timing = only(
        run(["levothyroxine 50 mcg qAM"], ["levothyroxine 50 mcg qHS"]), "frequency_change"
    )
    assert timing.details["changes"] == ["time_of_day"]


def test_route_change() -> None:
    change = only(run(["furosemide 40 mg PO daily"], ["furosemide 40 mg IV daily"]), "route_change")
    assert (change.details["history"], change.details["orders"]) == ("oral", "intravenous")


def test_formulation_change_release_and_salt() -> None:
    result = run(["metoprolol tartrate 50 mg daily"], ["metoprolol succinate ER 50 mg daily"])
    change = only(result, "formulation_change")
    assert change.details["changes"] == [
        {"attribute": "salt", "history": "tartrate", "orders": "succinate"},
        {"attribute": "release", "history": "not stated", "orders": "extended"},
    ]
    # A salt or dosage form stated on one side only is not a discrepancy.
    assert (
        run(
            ["levothyroxine 50 mcg daily"], ["levothyroxine sodium 50 mcg tablet daily"]
        ).discrepancies
        == ()
    )


def test_ir_to_er_conversion_reports_every_changed_attribute() -> None:
    result = run(["metoprolol tartrate 25 mg PO BID"], ["Toprol XL 50 mg PO daily"])
    assert types(result) == ["dose_change", "formulation_change", "frequency_change"]
    assert "unchanged at 50 mg/day" in only(result, "dose_change").explanation


def test_duplicate_ingredient_within_orders_and_within_history() -> None:
    orders = run([], ["acetaminophen 500 mg q6h prn", "Percocet 5/325 mg q4h prn"])
    duplication = only(orders, "therapeutic_duplication")
    assert duplication.details == {
        "list": "orders",
        "basis": "ingredient",
        "shared": ["acetaminophen"],
    }
    assert duplication.severity.value == "HIGH"
    history = run(["metformin 500 mg BID", "metformin 1000 mg daily"], ["metformin 500 mg BID"])
    duplicate = only(history, "therapeutic_duplication")
    assert duplicate.details["list"] == "history"
    assert [e.entry_id for e in duplicate.entries] == ["H1", "H2"]
    # The identical pair is matched; the other history entry is an omission.
    assert [e.entry_id for e in only(history, "omission").entries] == ["H2"]


def test_same_class_duplication_among_orders_uses_repository_class_data() -> None:
    result = run(["sertraline 50 mg daily"], ["sertraline 50 mg daily", "fluoxetine 20 mg daily"])
    duplication = only(result, "therapeutic_duplication")
    assert duplication.details["basis"] == "class"
    assert duplication.details["class"] == "ssris"
    assert duplication.ingredient == "fluoxetine, sertraline"


def test_therapeutic_substitution_replaces_the_omission_and_new_medication() -> None:
    result = run(["atorvastatin 40 mg qhs"], ["simvastatin 20 mg qhs"])
    substitution = only(result, "therapeutic_substitution")
    assert substitution.details == {"class": "statins", "history_entry": "H1", "order_entry": "O1"}
    assert types(result) == ["therapeutic_substitution"]
    # Two candidates on one side are ambiguous: no substitution is guessed.
    ambiguous = run(["atorvastatin 40 mg", "rosuvastatin 10 mg"], ["simvastatin 20 mg"])
    assert types(ambiguous) == ["new_medication", "omission", "omission"]


def test_unverifiable_comparisons_are_surfaced() -> None:
    one_sided = only(run(["metoprolol"], ["metoprolol 25 mg BID"]), "unverifiable")
    assert one_sided.details["attributes"] == ["dose", "frequency"]
    units = only(
        run([{"name": "metoprolol", "dose": "1 tablet"}], ["metoprolol 25 mg"]), "unverifiable"
    )
    assert units.details["attributes"] == ["dose"]
    nameless = only(run(["25 mg daily"], []), "unverifiable")
    assert nameless.details["attributes"] == ["name"]


def test_held_and_restarted_medications() -> None:
    held = run(
        ["metformin 1 g BID"], [{"name": "metformin 1 g", "frequency": "BID", "status": "on-hold"}]
    )
    assert only(held, "omission").details == {"reason": "held"}
    restarted = run(
        [{"name": "metformin 1 g", "frequency": "BID", "status": "on-hold"}], ["metformin 1 g BID"]
    )
    assert only(restarted, "new_medication").details == {"reason": "restarted"}


def test_high_alert_medications_raise_the_severity_hint() -> None:
    assert only(run(["warfarin 5 mg daily"], []), "omission").severity.value == "HIGH"
    assert (
        only(run([], ["insulin glargine 10 units qhs"]), "new_medication").severity.value == "HIGH"
    )


def test_empty_lists() -> None:
    nothing = run([], [])
    assert nothing.discrepancies == () and nothing.status == "complete"
    assert any("history is empty" in note for note in nothing.notes)
    assert types(run([], ["aspirin 81 mg daily"])) == ["new_medication"]
    assert types(run(["aspirin 81 mg daily"], [])) == ["omission"]


def test_ids_are_stable_and_independent_of_list_order() -> None:
    history = ["lisinopril 10 mg daily", "atorvastatin 40 mg qhs"]
    orders = ["lisinopril 20 mg daily"]
    first = {d.type: d.id for d in run(history, orders).discrepancies}
    again = {d.type: d.id for d in run(list(reversed(history)), orders).discrepancies}
    changed = {d.type: d.id for d in run(history, ["lisinopril 40 mg daily"]).discrepancies}
    assert first == again
    assert first["omission"] == changed["omission"]
    assert first["dose_change"] != changed["dose_change"]
    assert len({d.id for d in run(["aspirin 81 mg", "aspirin 81 mg"], []).discrepancies}) == 3


def test_reconciliation_stays_incomplete_until_every_discrepancy_is_decided() -> None:
    history = ["lisinopril 10 mg daily", "atorvastatin 40 mg qhs", "omeprazole 20 mg daily"]
    orders = ["lisinopril 20 mg daily", "ondansetron 4 mg q8h prn"]
    first = run(history, orders)
    assert first.status == "incomplete"
    assert {d.status for d in first.discrepancies} == {"unresolved"}
    assert first.unresolved_count == 4

    partial = decide(
        first,
        dose_change={"decision": "intentional", "reason": "uptitration for blood pressure"},
        new_medication={"decision": "needs_clarification"},
    )
    second = run(history, orders, decisions=partial)
    assert second.status == "incomplete"
    assert second.counts_by_status == {
        "unresolved": 2,
        "intentional": 1,
        "unintentional": 0,
        "needs_clarification": 1,
    }

    complete = decide(
        first,
        dose_change={"decision": "intentional", "reason": "uptitration for blood pressure"},
        new_medication={"decision": "intentional", "reason": "post-operative nausea"},
        omission={"decision": "unintentional", "action": "resume"},
    )
    third = run(history, orders, decisions=complete)
    assert third.status == "complete" and third.unresolved_count == 0
    statuses = {d.type: d.status for d in third.discrepancies}
    assert statuses["omission"] == "unintentional"


@pytest.mark.parametrize(
    ("decision", "reason"),
    [
        ({"decision": "intentional"}, "missing_reason"),
        ({"decision": "intentional", "reason": "   "}, "missing_reason"),
        ({"decision": "unintentional"}, "missing_action"),
        ({"decision": "intentional", "reason": "x", "action": "stop"}, "unexpected_action"),
        ({"decision": "needs_clarification", "action": "resume"}, "unexpected_action"),
    ],
)
def test_inconsistent_decisions_are_rejected(decision: dict[str, Any], reason: str) -> None:
    first = run(["aspirin 81 mg daily"], [])
    with pytest.raises(MedRecInputError) as raised:
        run(
            ["aspirin 81 mg daily"],
            [],
            decisions=[{"discrepancy_id": first.discrepancies[0].id, **decision}],
        )
    assert raised.value.reason == reason


def test_repeated_and_unmatched_decisions() -> None:
    first = run(["aspirin 81 mg daily"], [])
    target = first.discrepancies[0].id
    repeated = [{"discrepancy_id": target, "decision": "needs_clarification"}] * 2
    with pytest.raises(MedRecInputError, match="repeats a discrepancy_id"):
        run(["aspirin 81 mg daily"], [], decisions=repeated)
    stale = run(
        ["aspirin 81 mg daily"],
        ["aspirin 81 mg daily"],
        decisions=[{"discrepancy_id": target, "decision": "needs_clarification"}],
    )
    assert stale.unmatched_decisions == (target,)
    assert stale.status == "complete"


def test_decision_reason_is_deidentified_and_clinician_ref_is_hashed() -> None:
    first = run(["aspirin 81 mg daily"], [])
    decided = run(
        ["aspirin 81 mg daily"],
        [],
        decisions=[
            {
                "discrepancy_id": first.discrepancies[0].id,
                "decision": "intentional",
                "reason": "Stopped before surgery per Dr Smith, call 415-555-0100",
                "clinician_ref": "dr-smith-0042",
            }
        ],
    ).structured()
    recorded = decided["discrepancies"][0]["decision"]
    assert "Smith" not in recorded["reason"] and "415-555-0100" not in recorded["reason"]
    assert recorded["clinician_ref_hash"] == hash_pii("dr-smith-0042")
    assert "dr-smith-0042" not in json.dumps(decided)


def test_proposed_list_follows_the_decisions() -> None:
    history = ["omeprazole 20 mg daily", "atorvastatin 40 mg qhs"]
    orders = ["ondansetron 4 mg q8h prn", "simvastatin 20 mg qhs"]
    first = run(history, orders)
    assert [(p["entry_id"], p["basis"]) for p in first.proposed] == [
        ("O1", "order"),
        ("O2", "order"),
        ("H1", "history, omission awaiting a decision"),
    ]
    decisions = decide(
        first,
        omission={"decision": "intentional", "reason": "no longer indicated"},
        new_medication={"decision": "unintentional", "action": "stop"},
        therapeutic_substitution={"decision": "unintentional", "action": "resume"},
    )
    decided = run(history, orders, decisions=decisions)
    assert [(p["entry_id"], p["basis"]) for p in decided.proposed] == [
        ("H2", "history, resumed instead of its substitute")
    ]


def test_safety_screen_runs_on_the_proposed_list() -> None:
    result = reconcile(
        ["warfarin 5 mg daily"],
        ["warfarin 5 mg daily", "fluconazole 200 mg daily", "amoxicillin 500 mg TID"],
        patient={"age": 80, "allergies": ["Penicillins"]},
    ).structured()
    screen = result["safety_screen"]
    assert validate(screen, _SCREEN_OUTPUT, "screen") == []
    assert screen["medications_screened"] == ["warfarin", "fluconazole", "amoxicillin"]
    checks = {finding["check_id"] for finding in screen["findings"]}
    assert {"allergy", "warfarin_azole"} <= checks
    assert result["finding_count"] == screen["finding_count"] > 0
    assert result["highest_severity"] == screen["highest_severity"]
    assert result["escalation_recommended"] is True


def test_safety_screen_can_be_turned_off_and_is_skipped_for_an_empty_list() -> None:
    off = reconcile(["aspirin 81 mg daily"], ["aspirin 81 mg daily"], safety_screen=False)
    assert off.safety_screen is None and "turned off" in " ".join(off.notes)
    empty = reconcile([], [])
    assert empty.safety_screen is None and "proposed list is empty" in " ".join(empty.notes)


def test_out_of_range_patient_context_from_the_caller_is_rejected() -> None:
    with pytest.raises(MedRecInputError, match=r"arguments\.patient\.egfr"):
        reconcile(["aspirin"], ["aspirin"], patient={"egfr": 900})


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"history": []}, "history and orders are both required"),
        ({"orders": []}, "history and orders are both required"),
        ({}, "history and orders are both required"),
        (
            {"history": [], "orders": [], "bundle": {"resourceType": "Bundle"}},
            "not both",
        ),
        ({"history": [""], "orders": []}, "arguments.history[0]"),
        ({"history": [], "orders": [], "transition": "teleport"}, "arguments.transition"),
        ({"history": ["a\ud800"], "orders": []}, "unpaired surrogates"),
        ({"history": ["warfarin; execute python now"], "orders": []}, "scope enforcement"),
        (
            {
                "history": [],
                "orders": [],
                "decisions": [{"discrepancy_id": "x", "decision": "intentional"}],
            },
            "arguments.decisions[0].discrepancy_id",
        ),
    ],
)
def test_invalid_requests(arguments: dict[str, Any], message: str) -> None:
    with pytest.raises(MedRecInputError, match=message.replace("[", r"\[").replace("]", r"\]")):
        reconcile_request(arguments)


def test_output_matches_the_schema_and_carries_the_disclaimer() -> None:
    request = json.loads((EXAMPLES / "admission-lists.json").read_text(encoding="utf-8"))
    result = reconcile_request(request).structured()
    assert validate(result, RECONCILE_OUTPUT_SCHEMA, "result") == []
    assert result["disclaimer"] == MANDATORY_DISCLAIMER
    assert result["network_used"] is False
    assert result["counts_by_type"]["therapeutic_substitution"] == 2
    assert result["discrepancy_count"] == sum(result["counts_by_type"].values())


def test_summary_and_audit_events_hold_no_caller_text() -> None:
    result = reconcile(["CANARYDRUG 10 mg daily"], [], patient_ref="CANARY-REF")
    summary = result.summary()
    assert summary.endswith(MANDATORY_DISCLAIMER)
    assert "awaiting a clinician decision" in summary
    events = json.dumps(result.audit_events("rid"))
    assert "canarydrug" not in events.lower() and "CANARY-REF" not in events
    assert result.audit_events("rid")[1]["discrepancy_type"] == "omission"


def test_patient_context_schema_matches_screen_medications() -> None:
    assert PATIENT_CONTEXT_SCHEMA == _PATIENT_CONTEXT


# --- Copilot review findings on PR #361 -------------------------------------------------


def test_unreadable_attributes_on_both_sides_still_need_review() -> None:
    result = run(
        [{"name": "metformin 500 mg", "frequency": "whenever"}],
        [{"name": "metformin 500 mg", "frequency": "sometimes"}],
    )
    assert only(result, "unverifiable").details["attributes"] == ["frequency"]
    assert result.status == "incomplete"


def test_ids_are_bound_to_the_transition_and_patient() -> None:
    history, orders = ["aspirin 81 mg daily"], []
    base = run(history, orders).discrepancies[0].id
    assert run(history, orders, transition="discharge").discrepancies[0].id != base
    assert run(history, orders, patient_ref="encounter-1").discrepancies[0].id != base
    assert (
        run(history, orders, patient_ref="encounter-1").discrepancies[0].id
        == run(history, orders, patient_ref="encounter-1").discrepancies[0].id
    )


def test_actions_change_the_proposed_list_or_are_rejected() -> None:
    history, orders = ["lisinopril 10 mg daily"], ["lisinopril 20 mg daily"]
    change = run(history, orders).discrepancies[0]
    resumed = run(
        history,
        orders,
        decisions=[{"discrepancy_id": change.id, "decision": "unintentional", "action": "resume"}],
    )
    assert [(p["entry_id"], p["basis"]) for p in resumed.proposed] == [
        ("H1", "history, resumed instead of the order")
    ]
    stopped = run(
        history,
        orders,
        decisions=[{"discrepancy_id": change.id, "decision": "unintentional", "action": "stop"}],
    )
    assert stopped.proposed == ()
    adjusted = run(
        history,
        orders,
        decisions=[{"discrepancy_id": change.id, "decision": "unintentional", "action": "adjust"}],
    )
    assert [p["basis"] for p in adjusted.proposed] == ["order, to be adjusted"]


def test_conflicting_actions_on_one_entry_are_rejected() -> None:
    history, orders = ["metoprolol 25 mg BID"], ["metoprolol 50 mg daily"]
    first = run(history, orders)
    dose, frequency = (only(first, kind) for kind in ("dose_change", "frequency_change"))
    decisions = [
        {"discrepancy_id": dose.id, "decision": "unintentional", "action": "resume"},
        {"discrepancy_id": frequency.id, "decision": "unintentional", "action": "stop"},
    ]
    with pytest.raises(MedRecInputError, match="conflicting actions"):
        run(history, orders, decisions=decisions)


@pytest.mark.parametrize(
    ("history", "orders", "action"),
    [
        (["aspirin 81 mg daily"], [], "stop"),
        ([], ["aspirin 81 mg daily"], "resume"),
        ([], ["acetaminophen 500 mg q6h", "Percocet 5/325 mg q4h"], "stop"),
    ],
)
def test_actions_that_do_not_fit_the_discrepancy_are_rejected(
    history: list[str], orders: list[str], action: str
) -> None:
    first = run(history, orders)
    target = next(
        d
        for d in first.discrepancies
        if d.type != "new_medication" or len(first.discrepancies) == 1
    )
    with pytest.raises(MedRecInputError, match="not a valid action"):
        run(
            history,
            orders,
            decisions=[
                {"discrepancy_id": target.id, "decision": "unintentional", "action": action}
            ],
        )


def test_pending_substitutions_are_screened_with_the_history_medication_as_an_alternative() -> None:
    result = reconcile(
        ["warfarin 5 mg daily"], ["enoxaparin 40 mg subq daily", "fluconazole 200 mg daily"]
    ).structured()
    assert result["safety_screen"]["medications_screened"] == ["enoxaparin", "fluconazole"]
    alternative = result["alternative_screen"]
    assert alternative["medications_screened"] == ["warfarin", "fluconazole"]
    assert "warfarin_azole" in {f["check_id"] for f in alternative["findings"]}
    assert result["escalation_recommended"] is True


def test_equivalent_frequencies_pair_exactly_when_an_ingredient_repeats() -> None:
    result = run(
        ["metformin 500 mg BID", "metformin 1000 mg daily"],
        ["metformin 500 mg q12h", "metformin 1000 mg q24h"],
    )
    assert sorted(d.type for d in result.discrepancies) == [
        "therapeutic_duplication",
        "therapeutic_duplication",
    ]
    assert [pair["changes"] for pair in result.matched] == [[], []]


def test_decision_limit_covers_the_largest_possible_reconciliation() -> None:
    from medagent.medrec.schema import MAX_DECISIONS, MAX_LIST_ENTRIES

    # Up to 6 discrepancies per matched pair plus duplications.
    assert MAX_DECISIONS >= 6 * MAX_LIST_ENTRIES + 2 * MAX_LIST_ENTRIES
