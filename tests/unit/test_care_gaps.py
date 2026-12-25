"""Unit and API tests for the FHIR R4 Preventive Care-Gap screening engine."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient

from medagent.api.main import app
from medagent.care_gaps import evaluate_care_gaps, to_cds_cards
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
