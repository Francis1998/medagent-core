"""Unit and API tests for the FHIR R4 Preventive Care-Gap screening engine."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient

from medagent.api.main import app
from medagent.care_gaps import CareGapFinding, CareGapReport, evaluate_care_gaps, to_cds_cards
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER


def _sample_female_bundle() -> dict[str, Any]:
    """66-year-old female with T2DM, recent colonoscopy & BP, missing mammogram/DEXA/vaccines."""
    return {
        "resourceType": "Bundle",
        "entry": [
            {
                "resource": {
                    "resourceType": "Patient",
                    "id": "pat-66f",
                    "birthDate": "1960-05-10",
                    "gender": "female",
                }
            },
            {
                "resource": {
                    "resourceType": "Condition",
                    "id": "cond-dm",
                    "clinicalStatus": {"coding": [{"code": "active"}]},
                    "verificationStatus": {"coding": [{"code": "confirmed"}]},
                    "code": {"coding": [{"code": "44054006", "display": "Type 2 diabetes"}]},
                }
            },
            {
                "resource": {
                    "resourceType": "Procedure",
                    "id": "proc-colo",
                    "status": "completed",
                    "code": {"coding": [{"code": "73761001", "display": "Colonoscopy"}]},
                    "performedDateTime": "2022-03-14",
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "obs-bp",
                    "status": "final",
                    "code": {"coding": [{"code": "85354-9", "display": "Blood pressure"}]},
                    "effectiveDateTime": "2026-06-01",
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "obs-a1c-old",
                    "status": "final",
                    "code": {"coding": [{"code": "4548-4", "display": "HbA1c"}]},
                    "effectiveDateTime": "2024-02-01",
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "id": "obs-packyears",
                    "status": "final",
                    "code": {"coding": [{"code": "401201003", "display": "Pack-years"}]},
                    "valueQuantity": {"value": 30, "unit": "pack-years"},
                    "effectiveDateTime": "2026-01-10",
                }
            },
            # Invalidated mammogram must NOT satisfy breast cancer screening!
            {
                "resource": {
                    "resourceType": "Procedure",
                    "id": "proc-mammo-err",
                    "status": "entered-in-error",
                    "code": {"coding": [{"code": "71651007", "display": "Mammography"}]},
                    "performedDateTime": "2026-05-01",
                }
            },
            {
                "resource": {
                    "resourceType": "Immunization",
                    "id": "imm-flu",
                    "status": "completed",
                    "vaccineCode": {"coding": [{"code": "141", "display": "Influenza vaccine"}]},
                    "occurrenceDateTime": "2026-10-15",
                }
            },
        ],
    }


def test_evaluate_care_gaps_identifies_due_up_to_date_and_ignores_invalidated() -> None:
    report = evaluate_care_gaps(_sample_female_bundle(), as_of=date(2026, 12, 13))
    by_id = {f.measure_id: f for f in report.findings}

    assert report.patient_age == 66
    assert report.patient_sex == "female"
    assert report.total_measures == 10
    assert report.disclaimer == MANDATORY_DISCLAIMER

    # Up to date with exact FHIR resource provenance
    assert by_id["uspstf_colorectal_cancer"].status == "up_to_date"
    assert by_id["uspstf_colorectal_cancer"].evidence_resource_ids == ["Procedure/proc-colo"]
    assert by_id["uspstf_colorectal_cancer"].next_due_date == "2032-03-14"
    assert by_id["uspstf_hypertension_bp"].status == "up_to_date"
    assert by_id["acip_influenza_annual"].status == "up_to_date"

    # Entered-in-error mammogram ignored -> breast cancer screening is DUE
    assert by_id["uspstf_breast_cancer"].status == "due"
    assert "Procedure/proc-mammo-err" not in by_id["uspstf_breast_cancer"].evidence_resource_ids

    # Diabetes HbA1c overdue (>1y since 2024-02-01), Lung LDCT due (>=20 pack-years),
    # Osteoporosis DEXA due (female 66 >= 65), HCV & Pneumococcal due
    assert by_id["ada_diabetes_hba1c"].status == "due"
    assert by_id["uspstf_lung_cancer"].status == "due"
    assert by_id["uspstf_osteoporosis_dexa"].status == "due"
    assert by_id["uspstf_hepatitis_c"].status == "due"
    assert by_id["acip_pneumococcal"].status == "due"

    # Age 66 > 65 -> cervical screening not_applicable
    assert by_id["uspstf_cervical_cancer"].status == "not_applicable"

    # CDS Hooks 2.0 cards match due count
    cards = to_cds_cards(report)
    assert len(cards) == report.due_count
    assert all(card["indicator"] in {"warning", "info"} for card in cards)
    assert all(MANDATORY_DISCLAIMER in card["detail"] for card in cards)


def _smoking_observation(
    resource_id: str, system: str, code: str, display: str, value: float, unit: str, day: str
) -> dict[str, Any]:
    return {
        "resourceType": "Observation",
        "id": resource_id,
        "status": "final",
        "code": {"coding": [{"system": system, "code": code, "display": display}]},
        "valueQuantity": {"value": value, "unit": unit},
        "effectiveDateTime": day,
    }


@pytest.mark.parametrize(
    ("pack_years_recorded", "status", "evidence", "lung_cards"),
    [(False, "missing_data", [], 0), (True, "due", ["Observation/pack-years"], 1)],
)
def test_packs_per_day_are_not_read_as_pack_years(
    pack_years_recorded: bool, status: str, evidence: list[str], lung_cards: int
) -> None:
    """LOINC 8663-7 is current packs per day, so it cannot rule out LDCT screening.

    A newer 1.5 packs/day used to override a recorded 45 pack-years: "Recorded smoking history
    (1.5 pack-years) is below 20", status ``not_applicable`` and no card.
    """
    observations = [
        _smoking_observation(
            "packs-per-day",
            "http://loinc.org",
            "8663-7",
            "Cigarettes smoked current (pack per day) - Reported",
            1.5,
            "{#}/d",
            "2026-06-01",
        )
    ]
    if pack_years_recorded:
        observations.append(
            _smoking_observation(
                "pack-years",
                "http://snomed.info/sct",
                "401201003",
                "Cigarette pack-years (observable entity)",
                45,
                "pack-years",
                "2025-01-10",
            )
        )
    patient = {"resourceType": "Patient", "id": "p1", "birthDate": "1964-05-10", "gender": "male"}
    bundle = {
        "resourceType": "Bundle",
        "entry": [{"resource": resource} for resource in (patient, *observations)],
    }

    report = evaluate_care_gaps(bundle, as_of=date(2026, 12, 13))
    lung = next(f for f in report.findings if f.measure_id == "uspstf_lung_cancer")

    assert (lung.status, lung.evidence_resource_ids) == (status, evidence), lung.rationale
    cards = [card for card in to_cds_cards(report) if "Lung cancer" in card["summary"]]
    assert len(cards) == lung_cards


def test_missing_patient_reports_missing_data_and_invalid_bundle_raises() -> None:
    report = evaluate_care_gaps({"resourceType": "Bundle", "entry": []}, as_of=date(2026, 12, 13))
    assert report.patient_age is None
    assert report.warnings
    assert report.missing_data_count >= 7

    with pytest.raises(ValueError, match="FHIR R4 Bundle"):
        evaluate_care_gaps({"resourceType": "Patient"})


def test_care_gaps_http_endpoint_returns_report_and_cds_cards() -> None:
    client = TestClient(app)
    resp = client.post(
        "/care-gaps/evaluate",
        json={
            "fhir_bundle": _sample_female_bundle(),
            "as_of": "2026-12-13",
            "include_cds_cards": True,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["report"]["due_count"] == 6
    assert body["report"]["up_to_date_count"] == 3
    assert len(body["cds_cards"]) == 6

    bad = client.post("/care-gaps/evaluate", json={"fhir_bundle": {"resourceType": "Patient"}})
    assert bad.status_code == 400


_PCV7, _PCV13, _PCV15, _PCV20, _PCV21, _PPSV23 = "100", "133", "215", "216", "327", "33"
_UNSPECIFIED = "109"


def _pneumococcal(
    *doses: tuple[str | dict[str, Any], str | None],
    birth_date: str = "1958-05-10",
    as_of: date = date(2026, 12, 13),
) -> tuple[CareGapFinding, list[dict[str, Any]]]:
    """Evaluate a patient, 68 years old by default, with these (CVX code, date) doses."""
    entries: list[dict[str, Any]] = [
        {"resourceType": "Patient", "id": "p1", "birthDate": birth_date, "gender": "male"}
    ]
    for index, (vaccine, day) in enumerate(doses):
        cvx = {"system": "http://hl7.org/fhir/sid/cvx", "code": vaccine}
        entries.append(
            {
                "resourceType": "Immunization",
                "id": f"i{index}",
                "status": "completed",
                "vaccineCode": {"coding": [cvx]} if isinstance(vaccine, str) else vaccine,
                **({"occurrenceDateTime": day} if day else {"occurrenceString": "unknown"}),
            }
        )
    bundle = {"resourceType": "Bundle", "entry": [{"resource": entry} for entry in entries]}
    report = evaluate_care_gaps(bundle, as_of=as_of)
    finding = next(f for f in report.findings if f.measure_id == "acip_pneumococcal")
    return finding, [c for c in to_cds_cards(report) if "pneumococcal" in c["summary"]]


@pytest.mark.parametrize(
    ("doses", "status", "next_due", "text"),
    [
        ([], "due", None, "No adult pneumococcal vaccine"),
        ([(_PCV7, "2005-01-01")], "due", None, "PCV7"),
        ([(_PPSV23, "2024-05-20")], "due", "2025-05-20", "1 year after"),
        ([(_PPSV23, "2025-12-13")], "due", "2026-12-13", "1 year after"),
        ([(_PPSV23, "2025-12-14")], "not_yet_due", "2026-12-14", "1 year after"),
        ([(_PPSV23, "2015-01-01"), (_PPSV23, "2026-06-01")], "not_yet_due", "2027-06-01", ""),
        ([(_PCV13, "2016-03-01")], "due", "2017-03-01", "1 year after"),
        ([(_PCV15, "2025-01-15")], "due", "2026-01-15", "1 year after"),
        ([(_PCV15, "2026-06-01")], "not_yet_due", "2027-06-01", "1 year after"),
        ([(_PCV15, "2024-01-01"), (_PCV13, "2026-12-01")], "not_yet_due", "2027-12-01", "PPSV23"),
        ([(_PCV15, "2024-01-15"), (_PPSV23, "2025-01-15")], "up_to_date", None, "complete"),
        ([(_PPSV23, "2019-01-15"), (_PCV15, "2024-01-15")], "up_to_date", None, "complete"),
        ([(_PCV15, "2025-01-15"), (_PPSV23, "2025-06-15")], "missing_data", None, "8 weeks"),
        ([(_PCV20, "2023-01-15")], "up_to_date", None, "No further"),
        ([(_PPSV23, "2019-01-15"), (_PCV21, None)], "up_to_date", None, "No further"),
        ([(_PCV13, "2016-01-01"), (_PPSV23, "2017-01-01")], "due", "2022-01-01", "5 years"),
        ([(_PCV13, "2023-01-01"), (_PPSV23, "2022-01-01")], "not_yet_due", "2028-01-01", "5 y"),
        ([(_PCV13, "2016-01-01"), (_PPSV23, "2023-05-09")], "not_yet_due", "2028-05-09", "5 y"),
        ([(_PCV13, "2016-01-01"), (_PPSV23, "2023-05-10")], "up_to_date", None, "shared clinical"),
        (
            [(_PCV13, "2016-03-01"), (_PPSV23, "2024-01-15"), (_UNSPECIFIED, "2020-01-01")],
            "up_to_date",
            None,
            "shared clinical",
        ),
    ],
)
def test_pneumococcal_status_follows_the_vaccines_received(
    doses: list[tuple[str, str]], status: str, next_due: str | None, text: str
) -> None:
    """Each history and interval in the CDC adult schedule notes for age 50 or older."""
    finding, cards = _pneumococcal(*doses)

    assert (finding.status, finding.next_due_date) == (status, next_due), finding.rationale
    assert text in finding.rationale
    assert finding.evidence_resource_ids == [f"Immunization/i{i}" for i in range(len(doses))]
    assert len(cards) == (1 if status == "due" else 0)


@pytest.mark.parametrize(
    ("doses", "text"),
    [
        ([(_UNSPECIFIED, "2020-01-01")], "product"),
        ([({"text": "Pneumococcal vaccine"}, "2020-01-01")], "product"),
        ([(_PPSV23, "2020-01-01"), (_UNSPECIFIED, "2023-01-01")], "product"),
        ([(_PPSV23, None)], "date"),
        ([(_PCV13, None)], "date"),
        ([(_PCV15, None)], "date"),
        ([(_PCV15, "2024-01-01"), (_PPSV23, None)], "date"),
        ([(_PCV13, "2016-01-01"), (_PPSV23, None)], "65"),
        ([(_PCV13, "2016-01-01"), (_PPSV23, "2023")], "65"),
        ([(_PPSV23, "2025")], "date"),
    ],
)
def test_pneumococcal_unknown_product_or_date_is_missing_data(
    doses: list[tuple[str | dict[str, Any], str | None]], text: str
) -> None:
    finding, cards = _pneumococcal(*doses)

    assert finding.status == "missing_data", finding.rationale
    assert text in finding.rationale
    assert finding.recommended_action
    assert cards == []


@pytest.mark.parametrize("known", [_PCV13, _PCV15, _PPSV23])
def test_pneumococcal_unknown_product_suggests_no_vaccine(known: str) -> None:
    """The right vaccine and interval depend on what the unspecified dose was."""
    finding, _ = _pneumococcal((known, "2026-06-01"), (_UNSPECIFIED, "2020-01-01"))

    assert finding.status == "missing_data"
    assert finding.recommended_action == "Identify the product that was given."


@pytest.mark.parametrize(
    ("birth_date", "ppsv23_date", "asked", "not_asked"),
    [
        ("1958", "2023-05-10", "birth date", "PPSV23"),
        ("1958-05-10", "2023", "PPSV23", "birth date"),
    ],
)
def test_pneumococcal_asks_for_the_date_that_is_incomplete(
    birth_date: str, ppsv23_date: str, asked: str, not_asked: str
) -> None:
    finding, _ = _pneumococcal(
        (_PCV13, "2016-01-01"), (_PPSV23, ppsv23_date), birth_date=birth_date
    )

    assert finding.status == "missing_data"
    assert finding.recommended_action
    assert asked in finding.recommended_action
    assert not_asked not in finding.recommended_action


@pytest.mark.parametrize(
    ("doses", "status", "between"),
    [
        ([(_PPSV23, "2020")], "due", ("2021-01-01", "2021-12-31")),
        ([(_PPSV23, "2026-01")], "not_yet_due", ("2027-01-01", "2027-01-31")),
        # An undated dose was given at some point up to the evaluation date.
        ([(_PPSV23, "2026-06-01"), (_PPSV23, None)], "not_yet_due", ("2027-06-01", "2027-12-13")),
        ([(_PCV13, None), (_PPSV23, "2023-01-01")], "not_yet_due", ("2028-01-01", "2031-12-13")),
    ],
)
def test_pneumococcal_incomplete_date_gives_a_range_not_an_exact_due_date(
    doses: list[tuple[str, str | None]], status: str, between: tuple[str, str]
) -> None:
    finding, _ = _pneumococcal(*doses)

    assert (finding.status, finding.next_due_date) == (status, None), finding.rationale
    assert "between {} and {}".format(*between) in finding.rationale
    assert "20" not in (finding.recommended_action or "").replace("PCV20", "")


@pytest.mark.parametrize(
    ("doses", "status", "last_completed"),
    [
        ([(_PCV20, "2026")], "missing_data", None),
        ([(_PCV20, "2026-06")], "missing_data", None),
        ([(_PCV20, "2026-13-01")], "missing_data", None),
        ([(_PPSV23, "2019-01-01"), (_PCV20, "2026")], "missing_data", "2019-01-01"),
        ([(_PCV15, "2024-01-01"), (_PPSV23, "2026")], "missing_data", "2024-01-01"),
        ([(_PPSV23, "2019-01-01"), (_PPSV23, "2026")], "missing_data", "2019-01-01"),
        # The status is the same whether or not the 2026 dose was given.
        ([(_PCV20, "2023-01-01"), (_PCV20, "2026")], "up_to_date", "2023-01-01"),
        ([(_PPSV23, "2026-03-01"), (_PPSV23, "2026")], "not_yet_due", "2026-03-01"),
        ([(_PPSV23, "2019-01-01"), (_PCV20, "2027")], "due", "2019-01-01"),
    ],
)
def test_pneumococcal_dose_that_may_be_later_than_as_of_is_not_assumed_given(
    doses: list[tuple[str, str]], status: str, last_completed: str | None
) -> None:
    finding, cards = _pneumococcal(*doses, as_of=date(2026, 6, 1))

    assert (finding.status, finding.last_completed_date) == (status, last_completed)
    assert len(cards) == (1 if status == "due" else 0)
    if status == "missing_data":
        assert finding.recommended_action
        assert f"Immunization/i{len(doses) - 1}" in finding.recommended_action
    if status == "not_yet_due":
        assert finding.next_due_date is None


def test_pneumococcal_due_date_range_includes_a_dose_that_may_have_been_given() -> None:
    finding, _ = _pneumococcal((_PPSV23, "2026-03"), (_PPSV23, "2026"), as_of=date(2026, 6, 1))

    assert (finding.status, finding.next_due_date) == ("not_yet_due", None)
    assert "between 2027-03-01 and 2027-06-01" in finding.rationale


def test_pneumococcal_partial_date_ending_on_as_of_counts() -> None:
    finding, _ = _pneumococcal((_PCV20, "2026"), as_of=date(2026, 12, 31))

    assert finding.status == "up_to_date"


@pytest.mark.parametrize(
    ("label", "status"),
    [
        ("Pneumococcal polysaccharide vaccine, 23 valent", "due"),
        ("Pneumovax 23", "due"),
        ("PCV13", "due"),
        ("Pneumococcal conjugate vaccine 20-valent (PCV20), polysaccharide CRM197", "up_to_date"),
        ("Prevnar 20", "up_to_date"),
        ("CAPVAXIVE", "up_to_date"),
        ("Prevnar", "missing_data"),
        ("Declined PCV20", "due"),
        ("No prior PCV20", "due"),
        ("PCV20 declined", "missing_data"),
        ("PCV20. Patient refused.", "missing_data"),
        ("PCV20 due", "missing_data"),
        ("PCV20 was not given", "missing_data"),
        ("PCV20: no", "missing_data"),
        ("No 20-valent pneumococcal conjugate vaccine", "missing_data"),
        ("PCV20 administered; no adverse reaction", "up_to_date"),
        ("PCV20 given without complications, influenza vaccine due", "up_to_date"),
        ("Declined 20-valent pneumococcal conjugate vaccine", "missing_data"),
    ],
)
def test_pneumococcal_product_is_read_from_the_label(label: str, status: str) -> None:
    finding, _ = _pneumococcal(({"text": label}, "2020-01-01"))

    assert finding.status == status, finding.rationale


def test_not_yet_due_is_counted_in_the_report() -> None:
    bundle = _sample_female_bundle()
    ppsv23 = {
        "resourceType": "Immunization",
        "id": "ppsv23",
        "status": "completed",
        "vaccineCode": {"coding": [{"code": _PPSV23}]},
        "occurrenceDateTime": "2026-10-15",
    }
    bundle["entry"].append({"resource": ppsv23})

    report = evaluate_care_gaps(bundle, as_of=date(2026, 12, 13))

    assert report.not_yet_due_count == 1
    assert report.total_measures == (
        report.due_count
        + report.not_yet_due_count
        + report.up_to_date_count
        + report.missing_data_count
        + report.not_applicable_count
    )


_ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
_SNOMED = "http://snomed.info/sct"


def _condition(
    text: str | None = None,
    coding: tuple[str, str, str | None] | None = None,
    clinical: str = "active",
    verification: str = "confirmed",
) -> dict[str, Any]:
    code: dict[str, Any] = {} if text is None else {"text": text}
    if coding is not None:
        system, value, display = coding
        code["coding"] = [{"system": system, "code": value, "display": display}]
    return {
        "resourceType": "Condition",
        "id": "c1",
        "clinicalStatus": {"coding": [{"code": clinical}]},
        "verificationStatus": {"coding": [{"code": verification}]},
        "code": code,
    }


def _report_for(*resources: dict[str, Any]) -> CareGapReport:
    patient = {"resourceType": "Patient", "id": "p1", "birthDate": "1950-05-10", "gender": "male"}
    entries = [{"resource": resource} for resource in (patient, *resources)]
    return evaluate_care_gaps(
        {"resourceType": "Bundle", "entry": entries}, as_of=date(2026, 12, 13)
    )


@pytest.mark.parametrize(
    ("condition", "reason"),
    [
        (_condition("Family history of diabetes mellitus"), "family history"),
        (_condition("Diabetes mellitus (family history)"), "family history"),
        (_condition("Mother with type 2 diabetes"), "family history"),
        (_condition("Family history of hypertension, diabetes"), "family history"),
        (_condition("Diabetes", (_ICD10, "Z83.3", None)), "code Z83.3"),
        (_condition("Diabetes", (_SNOMED, "160303001", None)), "code 160303001"),
        (_condition("Diabetes", (_SNOMED, "1", "Family history: Diabetes")), "family history"),
        (_condition("At risk for type 2 diabetes"), "risk"),
        (_condition("Diabetes risk"), "risk"),
        (_condition("No history of hypertension or diabetes"), "negated"),
        (_condition("Obesity without type 2 diabetes"), "negated"),
        (_condition(None, (_ICD10, "Z13.1", "Encounter for screening for diabetes")), "code Z13.1"),
        (_condition("Diabetes mellitus screening"), "screening"),
        (_condition("Type 2 diabetes ruled out"), "ruled out"),
        (_condition("Suspected diabetes"), "unconfirmed"),
        (_condition("Type 2 diabetes", verification="provisional"), "verificationStatus"),
        (_condition(None, (_ICD10, "E11.9", None), verification="differential"), "verification"),
        (_condition("Nephrogenic diabetes insipidus"), "diabetes insipidus"),
        (_condition("Family: diabetes"), "family history"),
        (_condition("Diabetes in father"), "family history"),
        (_condition("no diabetes " * 100), "longer than"),
    ],
)
def test_conditions_that_are_not_the_patients_diabetes(
    condition: dict[str, Any], reason: str
) -> None:
    """Family history, risk, screening, negation and unconfirmed entries are not a diagnosis."""
    report = _report_for(condition)

    measures = {f.measure_id for f in report.findings}
    assert "ada_diabetes_hba1c" not in measures
    assert "uspstf_diabetes_screening" in measures
    (warning,) = report.warnings
    assert "Condition/c1" in warning
    assert reason in warning


@pytest.mark.parametrize(
    "condition",
    [
        _condition("History of type 2 diabetes"),
        _condition("History of type 2 diabetes", clinical="resolved"),
        _condition("Type 2 diabetes in remission", clinical="remission"),
        _condition(None, (_ICD10, "E11.65", None)),
        _condition(None, (_SNOMED, "46635009", None)),
        _condition("Type 2 diabetes, family history of heart disease"),
        _condition("Family history of heart disease; type 2 diabetes"),
        _condition("No known allergies, type 2 diabetes"),
        _condition("Retinopathy without macular edema due to type 2 diabetes mellitus"),
        _condition("Type 2 diabetes mellitus without complications"),
        _condition("Non-insulin-dependent diabetes mellitus"),
        _condition("Diabetes", (_SNOMED, "44054006", "Type 2 diabetes mellitus")),
        _condition("Prediabetes"),
        _condition("Screening for retinopathy in type 2 diabetes"),
        _condition("Risk of hypoglycemia in type 2 diabetes"),
        _condition("Family history of heart disease, patient has type 2 diabetes"),
        _condition("Type 2 diabetes, family hx CAD"),
        _condition("Type 2 diabetes, mother with breast cancer"),
        _condition("Diabetes in pregnancy", (_ICD10, "E11.9", None), clinical="resolved"),
    ],
)
def test_conditions_that_keep_the_yearly_hba1c_check(condition: dict[str, Any]) -> None:
    """A recorded diagnosis counts whatever its clinical status or surrounding words."""
    report = _report_for(condition)

    finding = next(f for f in report.findings if f.measure_id == "ada_diabetes_hba1c")
    assert (finding.status, finding.evidence_resource_ids) == ("due", ["Condition/c1"])
    assert report.warnings == []


@pytest.mark.parametrize("clinical", ["resolved", "remission", "inactive"])
def test_past_diabetes_says_why_hba1c_is_still_checked(clinical: str) -> None:
    report = _report_for(_condition("Type 2 diabetes", clinical=clinical))

    finding = next(f for f in report.findings if f.measure_id == "ada_diabetes_hba1c")
    assert "at least yearly" in finding.rationale


def test_unconfirmed_status_given_only_as_text_is_not_counted() -> None:
    condition = _condition("Type 2 diabetes")
    condition["verificationStatus"] = {"text": "Provisional"}

    (warning,) = _report_for(condition).warnings
    assert "verificationStatus provisional" in warning


def test_resolved_gestational_diabetes_is_still_not_counted() -> None:
    report = _report_for(_condition("Gestational diabetes mellitus", clinical="resolved"))

    assert "ada_diabetes_hba1c" not in {f.measure_id for f in report.findings}


@pytest.mark.parametrize(
    ("label", "measure_id", "status"),
    [
        ("Family history of high blood pressure", "uspstf_hypertension_bp", "due"),
        ("Family history of hepatitis C", "uspstf_hepatitis_c", "due"),
        ("No history of hepatitis C", "uspstf_hepatitis_c", "due"),
        ("Hepatitis C risk assessment", "uspstf_hepatitis_c", "due"),
        ("No prior history of colonoscopy", "uspstf_colorectal_cancer", "due"),
        ("Family: hepatitis C", "uspstf_hepatitis_c", "due"),
        ("Hepatitis C (family history)", "uspstf_hepatitis_c", "due"),
        ("Family history of hypertension, hepatitis C", "uspstf_hepatitis_c", "due"),
        ("No prior colonoscopy", "uspstf_colorectal_cancer", "due"),
        ("Colonoscopy risk assessment", "uspstf_colorectal_cancer", "due"),
        ("No hepatitis C antibody detected", "uspstf_hepatitis_c", "up_to_date"),
        (
            "Family history of colon cancer, screening colonoscopy",
            "uspstf_colorectal_cancer",
            "up_to_date",
        ),
        ("Hepatitis C virus Ab", "uspstf_hepatitis_c", "up_to_date"),
        ("Colonoscopy, family history of colon cancer", "uspstf_colorectal_cancer", "up_to_date"),
        ("No polyps on screening colonoscopy", "uspstf_colorectal_cancer", "up_to_date"),
    ],
)
def test_history_and_risk_labels_are_not_completed_tests(
    label: str, measure_id: str, status: str
) -> None:
    """An Observation about family history or risk does not show that the test was done."""
    observation = {
        "resourceType": "Observation",
        "id": "o1",
        "status": "final",
        "code": {"text": label},
        "effectiveDateTime": "2026-06-01",
    }
    patient = {"resourceType": "Patient", "id": "p1", "birthDate": "1960-05-10", "gender": "male"}
    report = evaluate_care_gaps(
        {"resourceType": "Bundle", "entry": [{"resource": patient}, {"resource": observation}]},
        as_of=date(2026, 12, 13),
    )

    finding = next(f for f in report.findings if f.measure_id == measure_id)
    assert finding.status == status


def test_mammography_risk_assessment_is_not_a_mammogram() -> None:
    bundle = _sample_female_bundle()
    observation = {
        "resourceType": "Observation",
        "id": "o1",
        "status": "final",
        "code": {"text": "Mammography risk assessment"},
        "effectiveDateTime": "2026-06-01",
    }
    bundle["entry"].append({"resource": observation})

    report = evaluate_care_gaps(bundle, as_of=date(2026, 12, 13))

    finding = next(f for f in report.findings if f.measure_id == "uspstf_breast_cancer")
    assert finding.status == "due"


def test_a_label_that_denies_the_test_outweighs_another_that_names_it() -> None:
    code = {
        "text": "No history of colonoscopy",
        "coding": [{"system": "urn:local", "code": "C1", "display": "Colonoscopy"}],
    }
    observation = {
        "resourceType": "Observation",
        "id": "o1",
        "status": "final",
        "code": code,
        "effectiveDateTime": "2026-06-01",
    }
    bundle = _sample_female_bundle()
    bundle["entry"] = [e for e in bundle["entry"] if e["resource"]["id"] != "proc-colo"]
    bundle["entry"].append({"resource": observation})

    report = evaluate_care_gaps(bundle, as_of=date(2026, 12, 13))

    finding = next(f for f in report.findings if f.measure_id == "uspstf_colorectal_cancer")
    assert finding.status == "due"
