"""Regression tests for the Copilot review findings on PR #363 (FHIR calculator inputs)."""

from __future__ import annotations

from typing import Any

import pytest

from medagent.calculators.fhir_inputs import (
    FhirCalculatorInputError,
    calculate_from_fhir,
    calculate_from_fhir_request,
    calculator_readiness,
)
from tests.unit.calculators.fhir_builders import (
    AS_OF,
    ICD10CM,
    PATIENT,
    SNOMED,
    UCUM,
    blood_pressure,
    bundle,
    condition,
    labs,
    medication,
    obs,
)


def run(calculator_id: str, *resources: dict[str, Any], **options: Any) -> dict[str, Any]:
    options.setdefault("as_of", AS_OF)
    return calculate_from_fhir(calculator_id, bundle(*resources), **options).structured()


def report(result: dict[str, Any], name: str) -> dict[str, Any]:
    value: dict[str, Any] = result["inputs"][name]
    return value


# --- times --------------------------------------------------------------------------------


def test_fractional_seconds_are_kept_for_ordering_and_the_future_check() -> None:
    early = obs("8867-4", 88, "/min", "2026-12-06T08:00:00.100Z")
    late = obs("8867-4", 120, "/min", "2026-12-06T08:00:00.900Z")
    assert report(run("perc", early, late), "heart_rate")["value"] == 120
    mid = run("perc", early, late, as_of="2026-12-06T08:00:00.500Z")
    assert report(mid, "heart_rate")["value"] == 88
    assert [e["reason"] for e in report(mid, "heart_rate")["excluded"]] == ["after_as_of"]


def test_as_of_with_more_than_microsecond_precision_is_rejected() -> None:
    with pytest.raises(FhirCalculatorInputError):
        run("perc", as_of="2026-12-06T08:00:00.1234567Z")


def test_a_date_only_reading_on_the_as_of_date_may_be_later_than_as_of() -> None:
    same_day = report(run("perc", obs("8867-4", 88, "/min", "2026-12-06")), "heart_rate")
    assert same_day["status"] == "missing"
    assert same_day["excluded"][0]["reason"] == "imprecise_effective_time"


def test_condition_onset_intervals_are_compared_with_as_of() -> None:
    future = condition(ICD10CM, "I10", onset="2027")
    result = run("cha2ds2_vasc", future, problem_list_complete=True)
    assert report(result, "hypertension")["excluded"][0]["reason"] == "after_as_of"
    overlapping = condition(ICD10CM, "I10", onset="2026")
    unsure = report(run("cha2ds2_vasc", overlapping), "hypertension")
    assert unsure["status"] == "needs_clinician_input"
    assert unsure["excluded"][0]["reason"] == "uncertain_onset"


def test_medications_ordered_after_or_ended_before_as_of_do_not_count() -> None:
    later = {**medication("Aspirin 81 mg"), "authoredOn": "2026-12-07"}
    result = report(run("has_bled", later), "antiplatelet_or_nsaid")
    assert result["value"] is None
    assert result["excluded"][0]["reason"] == "after_as_of"
    ended = {
        **medication("Ibuprofen 400 mg", resource_type="MedicationStatement"),
        "effectivePeriod": {"start": "2026-10-01", "end": "2026-11-01"},
    }
    stopped = report(run("has_bled", ended), "antiplatelet_or_nsaid")
    assert stopped["excluded"][0]["reason"] == "ended_before_as_of"


# --- privacy ------------------------------------------------------------------------------


def test_a_free_text_panel_code_never_reaches_the_evidence() -> None:
    panel = blood_pressure(98, 58)
    panel["code"]["coding"][0]["code"] = "MRN-CANARY-4242"
    detail = report(run("curb_65", panel), "systolic_bp")["evidence"][0]["detail"]
    assert "CANARY" not in (detail or "")


def test_dates_that_could_be_the_birth_date_are_withheld() -> None:
    congenital = condition(ICD10CM, "I50.9", onset=PATIENT["birthDate"])
    evidence = report(run("cha2ds2_vasc", congenital), "congestive_heart_failure")["evidence"][0]
    assert evidence["time"] is None
    assert evidence["age_hours"] is None


def test_resources_without_a_subject_are_not_used() -> None:
    orphan = {k: v for k, v in obs("8867-4", 88, "/min").items() if k != "subject"}
    result = run("perc", orphan)
    assert report(result, "heart_rate")["status"] == "missing"
    assert any("subject" in note for note in result["data_notes"])


# --- numbers and units ----------------------------------------------------------------------


def test_non_integral_values_for_whole_number_inputs_are_not_rounded() -> None:
    reading = report(run("news2", obs("59408-5", 94.5, "%", ucum="%")), "oxygen_saturation")
    assert reading["status"] == "missing"
    assert reading["excluded"][0]["reason"] == "not_whole_number"


def _troponin(value: float, unit: str, when: str, **extra: Any) -> dict[str, Any]:
    reading = obs("10839-9", value, unit, when, ucum=unit, **extra)
    reading.setdefault("encounter", {"reference": "Encounter/visit-1"})
    return reading


def _limit(value: float, unit: str) -> list[dict[str, Any]]:
    return [{"high": {"value": value, "unit": unit, "system": UCUM, "code": unit}}]


def test_troponin_is_normalised_to_ng_per_l_before_comparing_and_bounding() -> None:
    same = run(
        "heart",
        _troponin(40, "ng/L", "2026-12-06T03:00:00Z", referenceRange=_limit(14, "ng/L")),
        _troponin(0.04, "ng/mL", "2026-12-06T03:00:00Z", referenceRange=_limit(14, "ng/L")),
    )
    assert (report(same, "troponin")["value"], report(same, "troponin")["unit"]) == (40, "ng/L")
    different = run(
        "heart",
        _troponin(40, "ng/L", "2026-12-06T03:00:00Z"),
        _troponin(40, "ng/mL", "2026-12-06T03:00:00Z"),
    )
    assert report(different, "troponin")["status"] == "missing"
    tiny_unit = run(
        "heart",
        _troponin(
            0.000020, "mg/L", "2026-12-06T03:00:00Z", referenceRange=_limit(0.000014, "mg/L")
        ),
    )
    assert report(tiny_unit, "troponin_uln")["value"] == pytest.approx(14)


@pytest.mark.parametrize(
    "ranges",
    [
        [
            {"high": {"value": 16, "unit": "ng/L"}, "appliesTo": [{"text": "female"}]},
            {"high": {"value": 34, "unit": "ng/L"}, "appliesTo": [{"text": "male"}]},
        ],
        [{"high": {"value": 16, "unit": "ng/L"}}, {"high": {"value": 34, "unit": "ng/L"}}],
        [{"high": {"value": 16, "unit": "ng/L"}, "age": {"low": {"value": 18}}}],
    ],
)
def test_qualified_or_conflicting_reference_ranges_need_a_clinician(
    ranges: list[dict[str, Any]],
) -> None:
    result = run("heart", _troponin(12, "ng/L", "2026-12-06T03:00:00Z", referenceRange=ranges))
    assert report(result, "troponin_uln")["status"] == "needs_clinician_input"


def test_troponins_from_unknown_or_different_encounters_need_a_clinician() -> None:
    first = _troponin(12, "ng/L", "2026-12-06T03:00:00Z", referenceRange=_limit(14, "ng/L"))
    second = _troponin(80, "ng/L", "2026-12-06T06:00:00Z", referenceRange=_limit(14, "ng/L"))
    assert report(run("heart", first, second), "troponin")["value"] == 12
    second["encounter"] = {"reference": "Encounter/visit-2"}
    mixed = report(run("heart", first, second), "troponin")
    assert mixed["status"] == "needs_clinician_input"
    assert len(mixed["evidence"]) == 2


# --- absence and mapping semantics ------------------------------------------------------------

COMPLETE = {"problem_list_complete": True}


@pytest.mark.parametrize(
    "unclassifiable",
    [
        ("http://hl7.org/fhir/sid/icd-10", "I10"),
        (SNOMED, "195967001"),
        ("urn:local", "HTN"),
    ],
)
def test_a_complete_problem_list_with_unclassifiable_codes_cannot_prove_absence(
    unclassifiable: tuple[str, str],
) -> None:
    result = run("cha2ds2_vasc", condition(*unclassifiable), **COMPLETE)
    diabetes = report(result, "diabetes")
    assert diabetes["status"] == "missing"
    assert "cannot be confirmed" in diabetes["reason"]


def test_medication_inputs_are_never_false_by_absence() -> None:
    brand = report(run("has_bled", medication("Plavix 75 mg tablet")), "antiplatelet_or_nsaid")
    assert brand["status"] == "needs_clinician_input"
    with pytest.raises(FhirCalculatorInputError):
        calculate_from_fhir_request(
            {"bundle": bundle(), "medication_list_complete": True}, calculator_id="has_bled"
        )


def test_z86_73_is_ambiguous_for_stroke_only_criteria() -> None:
    history = condition(ICD10CM, "Z86.73", status="resolved")
    assert report(run("cha2ds2_vasc", history), "stroke_tia_thromboembolism")["value"] is True
    has_bled = report(run("has_bled", history, **COMPLETE), "stroke_history")
    assert has_bled["status"] == "needs_clinician_input"
    assert has_bled["excluded"][0]["reason"] == "ambiguous_code"
    heart = report(run("heart", history, **COMPLETE), "atherosclerotic_disease")
    assert heart["status"] == "needs_clinician_input"


@pytest.mark.parametrize(
    ("code", "status", "expected"),
    [
        ("K92.2", "resolved", True),
        ("D50.9", "active", True),
        ("D50.9", "resolved", None),
        ("D69.6", "remission", None),
    ],
)
def test_bleeding_history_counts_past_bleeds_but_only_current_predisposition(
    code: str, status: str, expected: bool | None
) -> None:
    bleeding = report(
        run("has_bled", condition(ICD10CM, code, status=status), **COMPLETE), "bleeding_history"
    )
    assert bleeding["value"] is expected


@pytest.mark.parametrize(
    ("calculator_id", "name", "resource"),
    [
        ("has_bled", "alcohol_excess", condition(ICD10CM, "F10.20")),
        ("meld_na", "dialysis", condition(ICD10CM, "Z99.2")),
    ],
)
def test_diagnoses_that_do_not_establish_the_criterion_are_not_counted(
    calculator_id: str, name: str, resource: dict[str, Any]
) -> None:
    item = report(run(calculator_id, *labs(), resource, **COMPLETE), name)
    assert item["status"] == "needs_clinician_input"
    assert item["value"] is None


def test_perc_saturation_needs_room_air_confirmation_but_shows_the_reading() -> None:
    saturation = report(run("perc", obs("59408-5", 97, "%", ucum="%")), "oxygen_saturation")
    assert saturation["status"] == "needs_clinician_input"
    assert saturation["value"] is None
    assert saturation["evidence"][0]["converted_value"] == 97
    assert "room air" in saturation["reason"]


def test_wells_malignancy_needs_treatment_evidence_but_shows_the_diagnosis() -> None:
    cancer = report(run("wells_pe", condition(ICD10CM, "C34.90"), **COMPLETE), "malignancy")
    assert cancer["status"] == "needs_clinician_input"
    assert cancer["evidence"][0]["code"] == "C34.90"
    assert "6 months" in cancer["reason"]


# --- review follow-up: resources without a subject ---------------------------------------------


def _subjectless(resource: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in resource.items() if key != "subject"}


def test_a_subjectless_diagnosis_is_never_turned_into_false_by_a_complete_problem_list() -> None:
    # CHA2DS2-VASc was "complete" with stroke false (score 2 instead of 4) for this bundle.
    stroke = _subjectless(condition(ICD10CM, "I63.9"))
    result = run("cha2ds2_vasc", stroke, **COMPLETE)
    item = report(result, "stroke_tia_thromboembolism")
    assert (item["status"], item["value"]) == ("needs_clinician_input", None)
    assert [excluded["reason"] for excluded in item["excluded"]] == ["no_subject"]
    assert item["excluded"][0]["code"] == "I63.9"
    assert result["status"] == "incomplete"
    assert result["result"] is None


def test_subjectless_conditions_stop_a_complete_problem_list_from_proving_absence() -> None:
    asthma = _subjectless(condition(ICD10CM, "J45.909"))
    result = run("cha2ds2_vasc", condition(ICD10CM, "I10"), asthma, **COMPLETE)
    diabetes = report(result, "diabetes")
    assert diabetes["status"] == "missing"
    assert "subject" in diabetes["reason"]
    assert report(result, "hypertension")["value"] is True
    assert any("subject" in note for note in result["data_notes"])


def test_readiness_never_counts_a_subjectless_diagnosis_as_absent() -> None:
    stroke = _subjectless(condition(ICD10CM, "I63.9"))
    readiness = calculator_readiness(
        bundle(stroke), as_of=AS_OF, problem_list_complete=True
    ).structured()
    assert "cha2ds2_vasc" not in readiness["ready"]


def test_subjectless_readings_and_medications_are_listed_but_never_used() -> None:
    older = obs("8867-4", 88, "/min", "2026-12-06T06:00:00Z")
    newer = _subjectless(obs("8867-4", 130, "/min", "2026-12-06T08:00:00Z"))
    heart = report(run("perc", older, newer), "heart_rate")
    assert heart["value"] == 88
    assert [excluded["reason"] for excluded in heart["excluded"]] == ["no_subject"]
    assert heart["note"] == "1 newer Observation(s) were excluded (no_subject); review them"
    aspirin = _subjectless(medication("Aspirin 81 mg tablet"))
    antiplatelet = report(run("has_bled", aspirin), "antiplatelet_or_nsaid")
    assert antiplatelet["status"] == "needs_clinician_input"
    assert [excluded["reason"] for excluded in antiplatelet["excluded"]] == ["no_subject"]


def test_a_resource_for_another_patient_rejects_the_whole_bundle() -> None:
    # Guard: resources that reference a different patient are never silently dropped.
    elsewhere = {**condition(ICD10CM, "I63.9"), "subject": {"reference": "Patient/someone-else"}}
    with pytest.raises(FhirCalculatorInputError) as raised:
        run("cha2ds2_vasc", elsewhere, **COMPLETE)
    assert raised.value.reason == "fhir_rejected"
