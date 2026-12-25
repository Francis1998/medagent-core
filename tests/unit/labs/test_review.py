"""Tests for the lab series, change review and request handling."""

from __future__ import annotations

import json
from typing import Any

import pytest
import structlog
from structlog.testing import capture_logs

from medagent.calculators.fhir_inputs import FhirCalculatorInputError
from medagent.labs import review as review_module
from medagent.labs.review import review_lab_trends, review_lab_trends_request
from medagent.labs.schema import LAB_TRENDS_OUTPUT_SCHEMA, MAX_RESULTS_PER_ANALYTE
from medagent.mcp.schema import validate
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from tests.unit.calculators.fhir_builders import IDENTIFIERS, bundle, obs

AS_OF = "2026-12-20T00:00:00Z"
T1, T2, T3 = "2026-12-08T08:00:00Z", "2026-12-09T08:00:00Z", "2026-12-10T08:00:00Z"
CODES = {
    "creatinine": ("2160-0", "mg/dL"),
    "potassium": ("2823-3", "mmol/L"),
    "sodium": ("2951-2", "mmol/L"),
    "hemoglobin": ("718-7", "g/dL"),
    "platelets": ("777-3", "10*3/uL"),
    "alt": ("1742-6", "U/L"),
    "hba1c": ("4548-4", "%"),
}


def lab(name: str, value: Any, when: str | None = T1, unit: str | None = None, **extra: Any) -> Any:
    code, default = CODES[name]
    return obs(code, value, unit or default, when, **extra)


def series(name: str, *resources: dict[str, Any], **options: Any) -> dict[str, Any]:
    review = review_lab_trends(bundle(*resources), as_of=AS_OF, analytes=[name], **options)
    structured = review.structured()
    assert validate(structured, LAB_TRENDS_OUTPUT_SCHEMA, "result") == []
    return dict(structured["series"][0])


def values(result: dict[str, Any]) -> list[Any]:
    return [item["value"] for item in result["results"]]


# ---------------------------------------------------------------------------
# Series
# ---------------------------------------------------------------------------


def test_results_are_ordered_by_instant_not_by_text() -> None:
    result = series(
        "potassium",
        lab("potassium", 4.3, "2026-12-09T01:00:00+09:00"),  # 2026-12-08T16:00Z
        lab("potassium", 4.2, "2026-12-08T17:00:00Z"),
        lab("potassium", 4.1, "2026-12-08T10:00:00-05:00"),  # 2026-12-08T15:00Z
    )
    assert values(result) == [4.1, 4.3, 4.2]


@pytest.mark.parametrize(
    ("resource", "reason"),
    [
        (lab("potassium", 9, status="entered-in-error"), "entered_in_error"),
        (lab("potassium", 9, status="cancelled"), "cancelled"),
        (lab("potassium", 9, status="preliminary"), "not_final"),
        (lab("potassium", 9, None), "no_effective_time"),
        (lab("potassium", 9, "2026-12-08T08:00:00"), "no_effective_time"),
        (lab("potassium", 9, "2026-12"), "imprecise_effective_time"),
        (lab("potassium", 9, None, issued=T1), "release_time_only"),
        (lab("potassium", 9, None, effectivePeriod={"start": T1, "end": T2}), "effective_period"),
        (lab("potassium", 9, "2026-12-21T08:00:00Z"), "after_as_of"),
        (lab("potassium", 9, "2026-08-01T08:00:00Z"), "outside_window"),
        (lab("potassium", 9, dataAbsentReason={"text": "hemolysed"}), "data_absent"),
        (lab("potassium", None), "no_numeric_value"),
        (
            lab("potassium", 9, valueQuantity={"value": 9, "unit": "mmol/L", "comparator": ">"}),
            "comparator",
        ),
        (obs("2823-3", 9, None, T1), "unsupported_unit"),
        (lab("potassium", 9, unit="mg/dL"), "unsupported_unit"),
        (lab("potassium", 0), "out_of_range"),
        (lab("potassium", 41), "out_of_range"),
    ],
)
def test_every_unusable_reading_is_listed_with_its_reason(
    resource: dict[str, Any], reason: str
) -> None:
    result = series("potassium", lab("potassium", 4.0, T2), resource)
    assert values(result) == [4]
    assert result["skipped_by_reason"] == {reason: 1}
    [skipped] = result["skipped"]
    assert skipped["reason"] == reason and skipped["detail"]
    assert skipped["resource_id"] == "res-1"


def test_an_observation_without_a_subject_is_not_used() -> None:
    orphan = lab("potassium", 9)
    del orphan["subject"]
    assert series("potassium", orphan)["skipped_by_reason"] == {"no_subject": 1}


def test_repeats_are_merged_and_contradictions_set_aside() -> None:
    twice = lab("potassium", 4.0, T1, rid="k-1")
    result = series(
        "potassium",
        twice,
        twice,
        lab("potassium", 4.0, T1, "mEq/L", rid="k-2"),
        lab("potassium", 5.0, T2),
        lab("potassium", 5.5, T2),
        lab("potassium", 4.4, T3),
    )
    assert values(result) == [4, 4.4]
    assert result["skipped_by_reason"] == {"duplicate": 2, "conflict": 2}


def test_one_observation_with_two_versions_is_a_conflict() -> None:
    result = series(
        "potassium", lab("potassium", 4.0, T1, rid="k-1"), lab("potassium", 5.0, T2, rid="k-1")
    )
    assert values(result) == []
    assert result["skipped_by_reason"] == {"conflict": 2}


def test_ids_that_redact_to_the_same_text_are_still_different_observations() -> None:
    """Numeric ids can look like telephone numbers; redaction must not merge two results."""
    result = series(
        "potassium",
        lab("potassium", 4.0, T1, rid="4155550101"),
        lab("potassium", 5.0, T2, rid="4155550102"),
    )
    assert values(result) == [4, 5]


def test_the_same_id_under_two_full_urls_is_two_observations() -> None:
    merged = bundle(lab("potassium", 4.0, T1, rid="1"), lab("potassium", 5.0, T2, rid="1"))
    merged["entry"][1]["fullUrl"] = "urn:uuid:0b6f7c1e-0000-4000-8000-000000000001"
    merged["entry"][2]["fullUrl"] = "urn:uuid:0b6f7c1e-0000-4000-8000-000000000002"
    review = review_lab_trends(merged, as_of=AS_OF, analytes=["potassium"])
    assert values(review.structured()["series"][0]) == [4, 5]


@pytest.mark.parametrize(("moles", "count"), [(115, 1), (150, 0)])
def test_a_creatinine_reported_in_both_units_is_one_result(moles: float, count: int) -> None:
    """1.3 mg/dL is 114.92 µmol/L, reported as 115; 150 µmol/L contradicts it."""
    result = series("creatinine", lab("creatinine", 1.3), obs("14682-9", moles, "umol/L", T1))
    assert result["result_count"] == count
    assert result["skipped_by_reason"] == ({"duplicate": 1} if count else {"conflict": 2})


def test_an_observation_with_two_codings_is_counted_once() -> None:
    both = lab("platelets", 200)
    both["code"]["coding"].append({"system": "http://loinc.org", "code": "26515-7"})
    result = series("platelets", both)
    assert values(result) == [200] and result["skipped_count"] == 0


def test_different_values_on_one_date_are_kept_but_not_compared() -> None:
    result = series(
        "potassium", lab("potassium", 4.0, "2026-12-08"), lab("potassium", 5.0, "2026-12-08")
    )
    assert result["result_count"] == 2
    assert result["latest_change"]["status"] == "insufficient_data"
    assert result["latest_change"]["absolute"] is None


def test_units_are_converted_exactly() -> None:
    result = series("hemoglobin", lab("hemoglobin", 13.8), lab("hemoglobin", 121, T2, "g/L"))
    assert [item["converted_value"] for item in result["results"]] == [13.8, 12.1]
    assert result["latest_change"]["absolute"] == -1.7


# ---------------------------------------------------------------------------
# Change and reference change value
# ---------------------------------------------------------------------------


def test_the_reference_change_value_boundary_is_exact() -> None:
    """With an analytical CV of 0, the RCV is 1.96 x sqrt(2) x 4.4 = 12.19617...%."""

    def rcv(second: float) -> dict[str, Any]:
        pair = lab("creatinine", 10), lab("creatinine", second, T2)
        result = series("creatinine", *pair, analytical_cv_percent={"creatinine": 0})
        return dict(result["latest_change"]["rcv"])

    below, above = rcv(11.219616), rcv(11.219618)
    assert below["percent"] == pytest.approx(12.19617, abs=1e-5)
    assert below["status"] == "within_rcv"
    assert above["status"] == "exceeds_rcv"
    assert "does not show that nothing changed" in below["detail"]


def test_published_creatinine_figures_and_a_supplied_analytical_cv() -> None:
    pair = lab("creatinine", 1.0), lab("creatinine", 1.15, T2)
    published = series("creatinine", *pair)["latest_change"]["rcv"]
    # 1.96 x sqrt(2) x sqrt(4.4^2 + 1.1^2)
    assert published["percent"] == pytest.approx(12.5715, abs=1e-4)
    assert published["status"] == "exceeds_rcv"
    assert published["citation"]["pmid"] == "28720681"
    own = series("creatinine", *pair, analytical_cv_percent={"creatinine": 4.4})
    assert own["latest_change"]["rcv"]["status"] == "within_rcv"
    assert own["latest_change"]["rcv"]["cv_analytical_source"] == "caller_supplied"


def test_hba1c_needs_the_callers_analytical_cv() -> None:
    pair = lab("hba1c", 7.0), lab("hba1c", 7.5, T2)
    missing = series("hba1c", *pair)["latest_change"]
    assert missing["rcv"]["status"] == "not_available" and missing["rcv"]["percent"] is None
    assert missing["absolute"] == 0.5
    supplied = series("hba1c", *pair, analytical_cv_percent={"hba1c": 1.5})
    assert supplied["latest_change"]["rcv"]["status"] == "exceeds_rcv"


@pytest.mark.parametrize("name", ["potassium", "sodium", "hemoglobin", "platelets", "alt"])
def test_analytes_without_a_verified_figure_get_plain_change_only(name: str) -> None:
    change = series(name, lab(name, 20), lab(name, 25, T2))["latest_change"]
    assert (change["absolute"], change["percent"]) == (5, 25)
    assert change["rcv"]["status"] == "not_available"
    assert change["rcv"]["citation"] is None


def test_a_vanishing_number_is_not_a_result_and_never_overflows_the_percent_change() -> None:
    result = series("alt", lab("alt", 1e-308), lab("alt", 30, T2))
    assert result["skipped_by_reason"] == {"out_of_range": 1}
    json.dumps(result, allow_nan=False)


def test_the_overall_change_spans_the_series() -> None:
    result = series(
        "platelets", lab("platelets", 200), lab("platelets", 80, T2), lab("platelets", 100, T3)
    )
    assert result["overall_change"]["percent"] == -50
    assert result["latest_change"]["percent"] == 25
    assert result["sparkline"] == "█▁▂"


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


def test_what_was_not_reviewed_is_counted() -> None:
    no_loinc = lab("creatinine", 9)
    no_loinc["code"] = {"text": "creatinine"}
    review = review_lab_trends(
        bundle(lab("creatinine", 1.0), lab("alt", 30), obs("2345-7", 100, "mg/dL", T1), no_loinc),
        as_of=AS_OF,
    )
    result = review.structured()
    assert result["counts"] == {
        "results": 2,
        "skipped": 0,
        "other_loinc_readings": 1,
        "observations_without_loinc": 1,
    }
    assert any("no LOINC code" in note for note in result["data_notes"])
    assert result["disclaimer"] == MANDATORY_DISCLAIMER
    assert review.summary().endswith(MANDATORY_DISCLAIMER)


def test_staging_is_absent_when_creatinine_is_not_requested() -> None:
    review = review_lab_trends(bundle(lab("alt", 30)), as_of=AS_OF, analytes=["alt"])
    assert review.structured()["kdigo_aki"] is None


@pytest.mark.parametrize(
    "extra",
    [
        {"lookback_days": 0},
        {"analytes": ["SECRET"]},
        {"analytes": []},
        {"as_of": "SECRET"},
        {"baseline_creatinine": {"value": 1.0}},
        {"baseline_creatinine": {"value": 0, "unit": "mg/dL"}},
        {"baseline_creatinine": {"value": 88, "unit": "mg/dL"}},
        {"analytical_cv_percent": {"potassium": 2}},
        {"analytical_cv_percent": {"creatinine": float("nan")}},
        {"SECRET": 1},
    ],
)
def test_invalid_arguments_are_rejected_without_echo(extra: dict[str, Any]) -> None:
    with pytest.raises(FhirCalculatorInputError) as raised:
        review_lab_trends_request({"bundle": bundle(lab("creatinine", 1.0)), **extra})
    assert "SECRET" not in str(raised.value)


def test_the_number_of_results_per_analyte_is_bounded() -> None:
    def many(count: int) -> dict[str, Any]:
        minutes = [f"2026-12-08T{i // 60:02d}:{i % 60:02d}:00Z" for i in range(count)]
        return bundle(*(lab("creatinine", 1.0, when) for when in minutes))

    review = review_lab_trends(many(MAX_RESULTS_PER_ANALYTE), as_of=AS_OF)
    assert review.result_count == MAX_RESULTS_PER_ANALYTE
    with pytest.raises(FhirCalculatorInputError) as raised:
        review_lab_trends(many(MAX_RESULTS_PER_ANALYTE + 1), as_of=AS_OF)
    assert raised.value.reason == "too_many_results"


def test_identifiers_and_values_stay_out_of_logs_and_audit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = lab("creatinine", 1.2345, T1, rid="MRN-CANARY-4242")
    resource["code"]["coding"][0]["display"] = "Creatinine for Quillon Canaryson"
    monkeypatch.setattr(review_module, "logger", structlog.get_logger(review_module.__name__))
    with capture_logs() as logs:
        review = review_lab_trends(bundle(resource), as_of=AS_OF, patient_ref="Canaryson-ref")
        output = json.dumps(review.structured(), ensure_ascii=False) + review.summary()
    assert "lab_trends_reviewed" in {log["event"] for log in logs}
    recorded = json.dumps(logs, default=str) + json.dumps(review.audit_event("id"))
    for identifier in (*IDENTIFIERS, "Canaryson-ref"):
        assert identifier not in output
        assert identifier not in recorded
    assert "1.2345" not in recorded and T1[:10] not in recorded


def test_a_result_on_the_date_of_birth_does_not_reveal_it() -> None:
    patient = {"resourceType": "Patient", "id": "p", "birthDate": "2026-12-08"}
    resources = [
        {**lab("creatinine", value, when), "subject": {"reference": "Patient/p"}}
        for value, when in ((1.0, T1), (1.4, T2))
    ]
    review = review_lab_trends(bundle(*resources, patient=patient), as_of=AS_OF)
    text = json.dumps(review.structured()) + review.summary()
    assert "2026-12-08" not in text
    assert any("under 18" in note for note in review.data_notes)
