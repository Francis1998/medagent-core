"""FHIR-to-calculator mapping rules: units, windows, statuses, selection and overrides."""

from __future__ import annotations

from decimal import Context, Inexact, Rounded, localcontext
from typing import Any

import pytest
import structlog
from structlog.testing import capture_logs

from medagent.calculators import fhir_inputs
from medagent.calculators.fhir_inputs import (
    EXCLUSION_REASONS,
    FhirCalculatorInputError,
    calculate_from_fhir,
)
from tests.unit.calculators.fhir_builders import (
    AS_OF,
    ICD10CM,
    NOW,
    PATIENT,
    SNOMED,
    UCUM,
    bundle,
    condition,
    labs,
    medication,
    obs,
    vitals,
)


def run(calculator_id: str, *resources: dict[str, Any], **options: Any) -> dict[str, Any]:
    options.setdefault("as_of", AS_OF)
    return calculate_from_fhir(calculator_id, bundle(*resources), **options).structured()


def only(result: dict[str, Any], name: str) -> dict[str, Any]:
    report: dict[str, Any] = result["inputs"][name]
    for item in (*report["evidence"], *report["excluded"]):
        assert item["reason"] in (None, *EXCLUSION_REASONS)
    return report


# --- unit conversions -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "value", "unit", "expected"),
    [
        ("14682-9", 168, "umol/L", 1.900452),
        ("14682-9", 168, "µmol/L", 1.900452),
        ("14682-9", 0.168, "mmol/L", 1.900452),
        ("2160-0", 1.9, "mg/dL", 1.9),
        ("2160-0", 19, "mg/L", 1.9),
    ],
)
def test_creatinine_is_converted_to_mg_per_dl(
    code: str, value: float, unit: str, expected: float
) -> None:
    report = only(run("ckd_epi_2021", obs(code, value, unit, "2026-12-05T08:00:00Z")), "creatinine")
    assert report["status"] == "filled"
    assert report["value"] == pytest.approx(expected)
    assert report["unit"] == "mg/dL"
    evidence = report["evidence"][0]
    assert (evidence["code"], evidence["value"], evidence["unit"]) == (code, value, unit)
    assert evidence["converted_value"] == report["value"]
    assert evidence["converted_unit"] == "mg/dL"


def test_the_summary_shows_the_values_used_and_never_rounds_the_score_onto_a_band_edge() -> None:
    # 142 µmol/L is 1.606335 mg/dL (summarised as 1.61), and the eGFR 44.999 of a 73-year-old
    # man is G3b (30-44), summarised as "Result: 45".
    man = {**PATIENT, "gender": "male", "birthDate": "1953-03-14"}
    creatinine = obs("14682-9", 142, "umol/L", "2026-12-05T08:00:00Z")
    calculation = calculate_from_fhir("ckd_epi_2021", bundle(creatinine, patient=man), as_of=AS_OF)
    summary = calculation.summary()
    assert "  creatinine = 1.606335 mg/dL (Observation " in summary
    assert "Result: 44.999 mL/min/1.73 m2 -> G3b moderately to severely decreased (30-44)." in (
        summary
    )


@pytest.mark.parametrize(
    ("code", "value", "unit", "expected"),
    [("14631-6", 42.75, "umol/L", 2.5), ("1975-2", 25, "mg/L", 2.5), ("1975-2", 2.5, "mg/dL", 2.5)],
)
def test_bilirubin_is_converted_to_mg_per_dl(
    code: str, value: float, unit: str, expected: float
) -> None:
    report = only(run("meld_na", obs(code, value, unit, "2026-12-05T08:00:00Z")), "bilirubin")
    assert report["value"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("unit", "ucum", "value", "expected"),
    [("degF", "[degF]", 101.3, 38.5), ("°C", "Cel", 38.5, 38.5), ("F", None, 98.6, 37.0)],
)
def test_temperature_is_converted_to_celsius(
    unit: str, ucum: str | None, value: float, expected: float
) -> None:
    report = only(run("news2", obs("8310-5", value, unit, ucum=ucum)), "temperature")
    assert report["value"] == pytest.approx(expected)
    assert report["unit"] == "°C"


def test_unsupported_units_are_excluded_not_guessed() -> None:
    report = only(run("news2", obs("8310-5", 311.6, "K", ucum="K")), "temperature")
    assert report["status"] == "missing"
    assert report["excluded"][0]["reason"] == "unsupported_unit"


def test_bun_and_urea_codes_only_accept_their_own_units() -> None:
    bun = only(run("curb_65", obs("3094-0", 26, "mg/dL", "2026-12-05T08:00:00Z")), "urea")
    assert bun["value"] == pytest.approx(9.282)
    urea = only(run("curb_65", obs("22664-7", 9.3, "mmol/L", "2026-12-05T08:00:00Z")), "urea")
    assert urea["value"] == pytest.approx(9.3)
    # A urea mass concentration is not BUN: converting it with the BUN factor would be wrong.
    mass = only(run("curb_65", obs("22664-7", 56, "mg/dL", "2026-12-05T08:00:00Z")), "urea")
    assert mass["status"] == "missing"
    assert mass["excluded"][0]["reason"] == "unsupported_unit"


def test_albumin_g_per_l_inr_and_sodium_meq_are_accepted() -> None:
    result = run(
        "child_pugh",
        obs("1751-7", 28, "g/L", "2026-12-05T08:00:00Z"),
        obs("6301-6", 1.8, None, "2026-12-05T08:00:00Z"),
    )
    assert only(result, "albumin")["value"] == pytest.approx(2.8)
    assert only(result, "inr")["value"] == pytest.approx(1.8)
    sodium = run("meld_na", obs("2951-2", 129, "mEq/L", "2026-12-05T08:00:00Z"))
    assert only(sodium, "sodium")["value"] == 129


def test_blood_pressure_components_of_a_panel_are_used() -> None:
    result = run("curb_65", *vitals())
    systolic = only(result, "systolic_bp")
    assert systolic["value"] == 98
    assert systolic["evidence"][0]["detail"] == "component of Observation 85354-9"
    assert only(result, "diastolic_bp")["value"] == 58


def test_values_outside_the_calculator_range_are_excluded() -> None:
    report = only(run("ckd_epi_2021", obs("2160-0", 30, "mg/dL", "2026-12-05")), "creatinine")
    assert report["status"] == "missing"
    assert report["excluded"][0]["reason"] == "out_of_range"


# --- recency windows and the clock --------------------------------------------------------


def test_the_injected_clock_is_used_when_as_of_is_omitted() -> None:
    result = calculate_from_fhir("ckd_epi_2021", bundle(*labs()), clock=lambda: NOW).structured()
    assert result["as_of"] == "2026-12-06T09:00:00+00:00"
    assert result["as_of_source"] == "server_clock"
    assert result["status"] == "complete"


def test_vital_signs_older_than_the_window_are_stale_unless_the_window_is_widened() -> None:
    stale = obs("8867-4", 88, "/min", "2026-12-05T08:00:00Z")
    report = only(run("perc", stale), "heart_rate")
    assert report["status"] == "missing"
    excluded = report["excluded"][0]
    assert excluded["reason"] == "outside_window"
    assert excluded["age_hours"] == 25.0
    assert excluded["detail"] == "recorded 25 h before as_of; the vital_signs window is 24 h"
    widened = only(run("perc", stale, lookback_hours={"vital_signs": 48}), "heart_rate")
    assert widened["status"] == "filled"
    assert "window 48 h" in widened["rule"]


def test_the_window_boundary_is_exact_to_the_second() -> None:
    at_limit = only(run("perc", obs("8867-4", 88, "/min", "2026-12-05T09:00:00Z")), "heart_rate")
    assert at_limit["status"] == "filled"
    beyond = only(run("perc", obs("8867-4", 88, "/min", "2026-12-05T08:59:50Z")), "heart_rate")
    assert beyond["status"] == "missing"
    assert beyond["excluded"][0]["reason"] == "outside_window"
    # 24 h 10 s: rounded to two decimals, the detail read "recorded 24 h before as_of".
    assert beyond["excluded"][0]["detail"] == (
        "recorded 24.003 h before as_of; the vital_signs window is 24 h"
    )


@pytest.mark.parametrize(
    "context",
    [Context(prec=3), Context(traps=[Inexact, Rounded])],
    ids=["three_digits", "inexact_trapped"],
)
def test_the_text_does_not_depend_on_the_callers_decimal_context(context: Context) -> None:
    # Under a caller's three-digit context the detail read "24 h" again; with Inexact trapped
    # the call raised.
    stale = bundle(obs("8867-4", 88, "/min", "2026-12-05T08:59:50Z"))
    man = {**PATIENT, "gender": "male", "birthDate": "1953-03-14"}
    labs_only = bundle(obs("14682-9", 142, "umol/L", "2026-12-05T08:00:00Z"), patient=man)

    def texts() -> tuple[str | None, str]:
        perc = calculate_from_fhir("perc", stale, as_of=AS_OF).structured()
        ckd = calculate_from_fhir("ckd_epi_2021", labs_only, as_of=AS_OF).summary()
        return perc["inputs"]["heart_rate"]["excluded"][0]["detail"], ckd

    expected = texts()
    with localcontext(context):
        assert texts() == expected


def test_labs_use_a_seven_day_window_by_default() -> None:
    old = obs("2160-0", 1.1, "mg/dL", "2026-11-28T08:00:00Z")
    assert only(run("ckd_epi_2021", old), "creatinine")["excluded"][0]["reason"] == (
        "outside_window"
    )
    result = run("ckd_epi_2021", old, lookback_hours={"laboratory": 240})
    assert result["status"] == "complete"
    assert result["options"]["lookback_hours"] == {
        "vital_signs": 24,
        "laboratory": 240,
        "troponin": 24,
    }


@pytest.mark.parametrize(
    "lookback", [{"vital_signs": 73}, {"laboratory": 0}, {"troponin": 169}, {"vitals": 12}]
)
def test_lookback_windows_are_bounded(lookback: dict[str, int]) -> None:
    with pytest.raises(FhirCalculatorInputError) as raised:
        run("ckd_epi_2021", *labs(), lookback_hours=lookback)
    assert raised.value.reason == "invalid_arguments"


def test_values_recorded_after_as_of_are_excluded() -> None:
    report = only(run("perc", obs("8867-4", 88, "/min", "2026-12-06T10:00:00Z")), "heart_rate")
    assert report["excluded"][0]["reason"] == "after_as_of"


@pytest.mark.parametrize(
    ("element", "value", "reason"),
    [
        ("effectiveDateTime", "2026-12", "imprecise_effective_time"),
        ("effectiveDateTime", "2026-12-06T07:00:00", "no_effective_time"),
        ("effectiveDateTime", "not a date", "no_effective_time"),
    ],
)
def test_unusable_effective_times_are_excluded(element: str, value: str, reason: str) -> None:
    reading = obs("8867-4", 88, "/min", None, **{element: value})
    assert only(run("perc", reading), "heart_rate")["excluded"][0]["reason"] == reason


def test_date_only_times_count_from_the_start_of_the_day_and_issued_is_a_fallback() -> None:
    dated = only(run("ckd_epi_2021", obs("2160-0", 1.1, "mg/dL", "2026-12-05")), "creatinine")
    assert dated["evidence"][0]["time"] == "2026-12-05"
    assert dated["evidence"][0]["age_hours"] == 33.0
    issued = obs("2160-0", 1.1, "mg/dL", None, issued="2026-12-06T08:00:00Z")
    report = only(run("ckd_epi_2021", issued), "creatinine")
    assert report["evidence"][0]["time"] == "2026-12-06T08:00:00+00:00"
    assert report["evidence"][0]["detail"] == "time from issued (no effective[x])"


@pytest.mark.parametrize("effective", ["2026-12-06T07:00:00", "2026-12", "yesterday"])
def test_an_unusable_effective_time_is_never_replaced_by_issued(effective: str) -> None:
    # issued is when the result was released; it would make the reading look more recent.
    reading = obs("8867-4", 88, "/min", effective, issued="2026-12-06T08:00:00Z")
    report = only(run("perc", reading), "heart_rate")
    assert report["status"] == "missing"
    assert report["excluded"][0]["reason"] in ("no_effective_time", "imprecise_effective_time")


@pytest.mark.parametrize("value", [10**400, 1e300, -1e300], ids=["int-10e400", "1e300", "-1e300"])
def test_absurdly_large_values_are_excluded_instead_of_crashing(value: float) -> None:
    report = only(run("perc", obs("8867-4", value, "/min")), "heart_rate")
    assert report["status"] == "missing"
    assert report["excluded"][0]["reason"] in ("no_numeric_value", "out_of_range")


# --- FHIR status semantics --------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("preliminary", "not_final"),
        ("registered", "not_final"),
        ("cancelled", "not_final"),
        ("unknown", "not_final"),
        ("entered-in-error", "entered_in_error"),
    ],
)
def test_only_final_amended_or_corrected_observations_are_used(status: str, reason: str) -> None:
    report = only(run("perc", obs("8867-4", 88, "/min", status=status)), "heart_rate")
    assert report["status"] == "missing"
    assert report["excluded"][0]["reason"] == reason


@pytest.mark.parametrize("status", ["final", "amended", "corrected"])
def test_final_amended_and_corrected_observations_are_used(status: str) -> None:
    assert only(run("perc", obs("8867-4", 88, "/min", status=status)), "heart_rate")["value"] == 88


def test_data_absent_reason_and_comparators_exclude_a_value() -> None:
    absent = obs("8867-4", 88, "/min", dataAbsentReason={"coding": [{"code": "error"}]})
    assert only(run("perc", absent), "heart_rate")["excluded"][0]["reason"] == "data_absent"
    bound = obs("2160-0", 0.2, "mg/dL", "2026-12-05T08:00:00Z")
    bound["valueQuantity"]["comparator"] = "<"
    excluded = only(run("ckd_epi_2021", bound), "creatinine")["excluded"][0]
    assert excluded["reason"] == "comparator"
    assert "bound" in excluded["detail"]


def test_the_most_recent_valid_value_is_used_and_newer_exclusions_are_flagged() -> None:
    result = run(
        "ckd_epi_2021",
        obs("2160-0", 1.4, "mg/dL", "2026-12-01T08:00:00Z"),
        obs("2160-0", 1.2, "mg/dL", "2026-12-04T08:00:00Z"),
        obs("2160-0", 9.9, "mg/dL", "2026-12-05T08:00:00Z", status="preliminary"),
    )
    report = only(result, "creatinine")
    assert report["value"] == 1.2
    assert report["valid_candidates"] == 2
    assert report["note"] == "1 newer Observation(s) were excluded (not_final); review them"
    assert [item["reason"] for item in report["excluded"]] == ["not_final"]


def test_different_values_at_the_same_time_are_a_conflict() -> None:
    report = only(run("perc", obs("8867-4", 88, "/min"), obs("8867-4", 120, "/min")), "heart_rate")
    assert report["status"] == "missing"
    assert "conflicting values" in report["reason"]
    assert {item["reason"] for item in report["excluded"]} == {"conflict"}
    same = only(run("perc", obs("8867-4", 88, "/min"), obs("8867-4", 88, "/min")), "heart_rate")
    assert same["value"] == 88


def test_heart_uses_the_initial_troponin_and_its_reference_limit() -> None:
    def troponin(value: float, when: str, high: float | None) -> dict[str, Any]:
        extra: dict[str, Any] = {"encounter": {"reference": "Encounter/visit-1"}}
        if high is not None:
            extra["referenceRange"] = [{"high": {"value": high, "unit": "ng/L", "system": UCUM}}]
        return obs("89579-7", value, "ng/L", when, ucum="ng/L", **extra)

    result = run(
        "heart",
        troponin(12, "2026-12-06T03:00:00Z", 14),
        troponin(80, "2026-12-06T06:00:00Z", 14),
    )
    assert only(result, "troponin")["value"] == 12
    assert only(result, "troponin")["unit"] == "ng/L"
    uln = only(result, "troponin_uln")
    assert (uln["value"], uln["unit"], uln["evidence"][0]["value"]) == (14, "ng/L", 14)
    no_limit = run("heart", troponin(12, "2026-12-06T03:00:00Z", None))
    assert only(no_limit, "troponin_uln")["status"] == "missing"
    assert "referenceRange.high" in only(no_limit, "troponin_uln")["reason"]
    overridden = run("heart", troponin(12, "2026-12-06T03:00:00Z", 14), overrides={"troponin": 0.5})
    assert only(overridden, "troponin_uln")["status"] == "needs_clinician_input"


def test_a_reference_limit_in_another_unit_is_converted() -> None:
    reading = obs(
        "10839-9",
        0.09,
        "ng/mL",
        referenceRange=[{"high": {"value": 40, "unit": "ng/L", "system": UCUM, "code": "ng/L"}}],
    )
    result = run("heart", reading)
    assert (only(result, "troponin")["value"], only(result, "troponin")["unit"]) == (90, "ng/L")
    assert only(result, "troponin_uln")["value"] == pytest.approx(40)


# --- Condition code sets and statuses -------------------------------------------------

HISTORY = {"as_of": AS_OF, "problem_list_complete": True}


@pytest.mark.parametrize(
    ("system", "code", "expected"),
    [
        (ICD10CM, "I50.22", True),
        (ICD10CM, "I5022", True),
        (ICD10CM, "i50.9", True),
        (ICD10CM, "I11.0", True),
        (ICD10CM, "I11.9", False),
        (ICD10CM, "I50 Quillon Canaryson", None),
        (ICD10CM, "I50.", None),
        (SNOMED, "84114007", True),
        (SNOMED, "8411400", None),
        ("http://hl7.org/fhir/sid/icd-10", "I50.9", None),
    ],
)
def test_condition_codes_match_by_icd10cm_prefix_or_exact_snomed(
    system: str, code: str, expected: bool | None
) -> None:
    # None: the code is unclassifiable, so even a complete problem list cannot prove absence.
    result = run("cha2ds2_vasc", condition(system, code), **HISTORY)
    assert only(result, "congestive_heart_failure")["value"] is expected


@pytest.mark.parametrize(
    ("code", "expected"), [("G45.9", True), ("G45.4", False), ("I63.9", True), ("I74.3", True)]
)
def test_transient_global_amnesia_is_not_a_tia(code: str, expected: bool) -> None:
    result = run("cha2ds2_vasc", condition(ICD10CM, code), **HISTORY)
    assert only(result, "stroke_tia_thromboembolism")["value"] is expected


@pytest.mark.parametrize(("code", "shown"), [("C34.90", True), ("C44.91", False)])
def test_malignancy_hint_excludes_non_melanoma_skin_cancer(code: str, shown: bool) -> None:
    malignancy = only(run("wells_pe", condition(ICD10CM, code), **HISTORY), "malignancy")
    assert malignancy["status"] == "needs_clinician_input"
    assert bool(malignancy["evidence"]) is shown


def test_history_inputs_count_resolved_conditions_but_current_inputs_do_not() -> None:
    stroke = run("cha2ds2_vasc", condition(ICD10CM, "I63.9", status="resolved"), **HISTORY)
    assert only(stroke, "stroke_tia_thromboembolism")["value"] is True
    resolved = condition(ICD10CM, "K74.60", status="resolved")
    liver = only(run("has_bled", resolved, **HISTORY), "abnormal_liver_function")
    assert liver["status"] == "needs_clinician_input"
    assert liver["excluded"][0]["reason"] == "inactive"


@pytest.mark.parametrize(
    ("verification", "reason"), [("refuted", "refuted"), ("entered-in-error", "entered_in_error")]
)
def test_refuted_and_entered_in_error_conditions_do_not_count(
    verification: str, reason: str
) -> None:
    result = run("cha2ds2_vasc", condition(ICD10CM, "I10", verification=verification), **HISTORY)
    report = only(result, "hypertension")
    assert report["value"] is False
    assert report["excluded"][0]["reason"] == reason


@pytest.mark.parametrize("verification", ["unconfirmed", "provisional", "differential"])
def test_unconfirmed_conditions_need_clinician_review(verification: str) -> None:
    result = run("cha2ds2_vasc", condition(ICD10CM, "I10", verification=verification), **HISTORY)
    report = only(result, "hypertension")
    assert report["status"] == "needs_clinician_input"
    assert report["excluded"][0]["reason"] == "unconfirmed"


def test_conditions_with_onset_after_as_of_are_excluded() -> None:
    late = condition(ICD10CM, "I10", onset="2026-12-07")
    assert only(run("cha2ds2_vasc", late, **HISTORY), "hypertension")["excluded"][0]["reason"] == (
        "after_as_of"
    )


def test_absent_history_is_missing_unless_the_problem_list_is_asserted_complete() -> None:
    missing = only(run("cha2ds2_vasc", condition(ICD10CM, "I10")), "diabetes")
    assert missing["status"] == "missing"
    assert "problem_list_complete" in missing["reason"]
    complete = only(run("cha2ds2_vasc", condition(ICD10CM, "I10"), **HISTORY), "diabetes")
    assert (complete["status"], complete["value"], complete["source"]) == (
        "filled",
        False,
        "problem_list",
    )
    assert "asserted problem_list_complete" in complete["note"]


def test_completeness_assertions_are_ignored_for_a_paginated_bundle() -> None:
    paged = bundle(condition(ICD10CM, "I10"))
    paged["link"] = [{"relation": "next", "url": "https://fhir.example/Condition?page=2"}]
    result = calculate_from_fhir(
        "cha2ds2_vasc", paged, as_of=AS_OF, problem_list_complete=True
    ).structured()
    assert only(result, "hypertension")["value"] is True
    assert only(result, "diabetes")["status"] == "missing"
    assert "paginated" in only(result, "diabetes")["reason"]
    assert result["status"] == "incomplete"
    assert any("paginated" in note for note in result["data_notes"])


def test_positive_only_conditions_are_never_assumed_absent() -> None:
    result = run("has_bled", *labs(), **HISTORY)
    assert only(result, "abnormal_renal_function")["status"] == "needs_clinician_input"
    on_dialysis = run("has_bled", condition(ICD10CM, "Z99.2"), **HISTORY)
    assert only(on_dialysis, "abnormal_renal_function")["value"] is True


# --- medications -----------------------------------------------------------------------


def test_current_medications_fill_medication_inputs() -> None:
    result = run("has_bled", medication("Clopidogrel 75 mg tablet"))
    report = only(result, "antiplatelet_or_nsaid")
    assert (report["value"], report["source"]) == (True, "MedicationRequest")
    assert report["evidence"][0]["display"] == "Clopidogrel 75 mg tablet"


def test_stopped_or_unnamed_medications_never_make_a_medication_input_false() -> None:
    stopped = medication("Ibuprofen 400 mg", status="stopped")
    for resources in ((stopped,), (medication(None),), ()):
        report = only(run("has_bled", *resources), "antiplatelet_or_nsaid")
        assert (report["status"], report["value"]) == ("needs_clinician_input", None)


def test_hormone_use_matches_oestrogen_ingredients() -> None:
    contraceptive = medication("Levonorgestrel / ethinyl estradiol 0.15/0.03 mg")
    assert only(run("perc", contraceptive), "hormone_use")["value"] is True


# --- demographics -----------------------------------------------------------------------


def test_age_uses_completed_years_at_as_of_and_never_returns_the_birth_date() -> None:
    report = only(run("ckd_epi_2021", as_of="2026-03-13T23:00:00Z"), "age")
    assert report["value"] == 71
    assert report["evidence"][0]["display"] == "Patient.birthDate (not returned)"
    assert only(run("ckd_epi_2021", as_of="2026-03-14T00:00:00Z"), "age")["value"] == 72


@pytest.mark.parametrize(
    ("birth_date", "status"),
    [("1954", "missing"), ("1954-03", "filled"), ("2010-01-01", "missing")],
)
def test_partial_or_out_of_range_birth_dates(birth_date: str, status: str) -> None:
    patient = {**PATIENT, "birthDate": birth_date}
    result = calculate_from_fhir("cha2ds2_vasc", bundle(patient=patient), as_of=AS_OF).structured()
    assert only(result, "age")["status"] == status


@pytest.mark.parametrize("gender", ["other", "unknown", None])
def test_sex_is_missing_unless_patient_gender_is_female_or_male(gender: str | None) -> None:
    patient = {key: value for key, value in PATIENT.items() if key != "gender"}
    if gender is not None:
        patient["gender"] = gender
    report = only(
        calculate_from_fhir("ckd_epi_2021", bundle(patient=patient), as_of=AS_OF).structured(),
        "sex",
    )
    assert report["status"] == "missing"
    assert "override" in report["reason"]


def test_a_bundle_without_a_patient_leaves_age_and_sex_missing() -> None:
    result = calculate_from_fhir("ckd_epi_2021", bundle(*labs(), patient=None), as_of=AS_OF)
    assert result.structured()["missing"] == ["age", "sex"]


# --- overrides --------------------------------------------------------------------------


def test_overrides_win_over_fhir_values_and_are_labelled() -> None:
    result = run("ckd_epi_2021", *labs(), overrides={"creatinine": {"value": 1.2, "unit": "mg/dL"}})
    report = only(result, "creatinine")
    assert (report["status"], report["value"], report["source"]) == ("override", 1.2, "override")
    assert report["note"] == ("the override replaces the value mapped from FHIR (1.900452 mg/dL)")
    assert report["evidence"][0]["value"] == 168
    assert result["overrides"] == ["creatinine"]
    assert result["result"]["inputs"]["creatinine"]["value"] == 1.2


@pytest.mark.parametrize(
    "overrides",
    [
        {"confusion": "SECRET-VALUE"},
        {"SECRET-NAME": True},
        {"urea": {"value": 9, "unit": "SECRET"}},
    ],
)
def test_invalid_overrides_are_rejected_without_echoing_them(overrides: dict[str, Any]) -> None:
    with pytest.raises(FhirCalculatorInputError) as raised:
        run("curb_65", *labs(), overrides=overrides)
    assert raised.value.reason == "invalid_overrides"
    assert "SECRET" not in str(raised.value)


# --- de-identification, rejection and logging ----------------------------------------------


def test_bundle_text_is_de_identified_in_provenance() -> None:
    reading = obs("8867-4", 88, "/min", rid="hr-pt-canary-0001")
    reading["code"]["text"] = "Heart rate for Quillon Canaryson"
    report = only(run("perc", reading), "heart_rate")
    evidence = report["evidence"][0]
    assert "canary" not in (evidence["resource_id"] or "").lower()
    assert "Canaryson" not in (evidence["display"] or "")
    assert "Quillon" not in (evidence["display"] or "")


def test_bundles_that_mix_patients_are_rejected() -> None:
    other = {**PATIENT, "id": "someone-else"}
    mixed = bundle(*labs())
    mixed["entry"].append({"resource": other})
    with pytest.raises(FhirCalculatorInputError) as raised:
        calculate_from_fhir("ckd_epi_2021", mixed, as_of=AS_OF)
    assert raised.value.reason == "fhir_rejected"


def test_unpaired_surrogates_are_rejected() -> None:
    with pytest.raises(FhirCalculatorInputError) as raised:
        calculate_from_fhir("ckd_epi_2021", bundle(*labs()), as_of=AS_OF, patient_ref="\ud800")
    assert raised.value.reason == "invalid_arguments"


def test_logs_carry_ids_statuses_and_counts_only(monkeypatch: pytest.MonkeyPatch) -> None:
    with capture_logs() as logs:
        # configure_logging caches bound loggers, so bind a fresh one inside the capture.
        monkeypatch.setattr(fhir_inputs, "logger", structlog.get_logger(fhir_inputs.__name__))
        run("ckd_epi_2021", *labs(), patient_ref="ref-CANARY")
    events = [entry for entry in logs if entry["event"] == "calculator_from_fhir"]
    assert events == [
        {
            "event": "calculator_from_fhir",
            "log_level": "info",
            "calculator": "ckd_epi_2021",
            "status": "complete",
            "filled": 3,
            "overrides": 0,
            "missing": 0,
            "needs_clinician_input": 0,
            "band": "g4",
        }
    ]
    assert "CANARY" not in repr(logs)
    assert "168" not in repr(logs)
