"""Tests for the order, provenance, request handling and privacy of the creatinine review."""

from __future__ import annotations

import json
from typing import Any

import pytest
import structlog
from structlog.testing import capture_logs

from medagent.calculators.fhir_inputs import FhirCalculatorInputError
from medagent.labs import review as review_module
from medagent.labs.review import review_creatinine_trend, review_creatinine_trend_request
from medagent.labs.schema import CREATININE_TREND_OUTPUT_SCHEMA
from medagent.mcp.schema import validate
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from tests.unit.calculators.fhir_builders import IDENTIFIERS, bundle, obs

AS_OF = "2026-12-20T00:00:00Z"
T1, T2 = "2026-12-08T08:00:00Z", "2026-12-09T08:00:00Z"


def cr(value: Any, when: str | None = T1, unit: str = "mg/dL", **extra: Any) -> dict[str, Any]:
    return obs("2160-0", value, unit, when, **extra)


def reviewed(*resources: dict[str, Any], **options: Any) -> dict[str, Any]:
    result = review_creatinine_trend(bundle(*resources), as_of=AS_OF, **options).structured()
    assert validate(result, CREATININE_TREND_OUTPUT_SCHEMA, "result") == []
    return result


def values(result: dict[str, Any]) -> list[Any]:
    return [item["value"] for item in result["results"]]


def test_results_are_ordered_by_instant_not_by_text() -> None:
    result = reviewed(
        cr(1.3, "2026-12-09T01:00:00+09:00"),  # 2026-12-08T16:00Z
        cr(1.2, "2026-12-08T17:00:00Z"),
        cr(1.1, "2026-12-08T10:00:00-05:00"),  # 2026-12-08T15:00Z
    )
    assert values(result) == [1.1, 1.3, 1.2]


def test_every_result_keeps_its_source_and_recorded_unit() -> None:
    [item] = reviewed(cr(13, T1, "mg/L", rid="cr-7"))["results"]
    assert (item["resource_id"], item["code"], item["time"]) == (
        "cr-7",
        "2160-0",
        "2026-12-08T08:00:00+00:00",
    )
    assert (item["value"], item["unit"]) == (13, "mg/L")
    assert (item["converted_value"], item["converted_unit"]) == (1.3, "mg/dL")


def test_components_of_a_panel_are_read() -> None:
    panel = cr(1.0)
    part = {"code": panel["code"], "valueQuantity": panel.pop("valueQuantity")}
    assert values(reviewed({**panel, "code": {"text": "panel"}, "component": [part]})) == [1]


def test_ids_that_redact_to_the_same_text_are_still_different_observations() -> None:
    """Numeric ids can look like telephone numbers; redaction must not merge two results."""
    assert values(reviewed(cr(1.0, T1, rid="4155550101"), cr(1.1, T2, rid="4155550102"))) == [
        1,
        1.1,
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"lookback_days": 0},
        {"as_of": "SECRET"},
        {"baseline_creatinine": {"value": 1.0}},
        {"baseline_creatinine": {"value": 1.0, "unit": "SECRET"}},
        {"baseline_creatinine": {"value": 0, "unit": "mg/dL"}},
        {"baseline_creatinine": {"value": 88, "unit": "mg/dL"}},
        {"baseline_creatinine": {"value": float("nan"), "unit": "mg/dL"}},
        {"SECRET": 1},
    ],
)
def test_invalid_arguments_are_rejected_without_echo(extra: dict[str, Any]) -> None:
    with pytest.raises(FhirCalculatorInputError) as raised:
        review_creatinine_trend_request({"bundle": bundle(cr(1.0)), **extra})
    assert "SECRET" not in str(raised.value)


def test_the_earliest_possible_as_of_is_not_an_error() -> None:
    review = review_creatinine_trend(bundle(cr(1.0)), as_of="0001-01-01T00:00:00Z")
    assert review.structured()["counts"] == {"results": 0, "skipped": 0, "outside_period": 1}


def test_identifiers_and_values_stay_out_of_logs_and_audit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = cr(1.2345, T1, rid="MRN-CANARY-4242")
    resource["code"]["coding"][0]["display"] = "Creatinine for Quillon Canaryson"
    local = {**cr(1.2345, T2), "code": {"text": "Creatinine of Quillon Canaryson"}}
    monkeypatch.setattr(review_module, "logger", structlog.get_logger(review_module.__name__))
    with capture_logs() as logs:
        review = review_creatinine_trend(
            bundle(resource, local), as_of=AS_OF, patient_ref="Canaryson-ref"
        )
        output = json.dumps(review.structured(), ensure_ascii=False) + review.summary()
    assert "creatinine_trend_reviewed" in {log["event"] for log in logs}
    recorded = json.dumps(logs, default=str) + json.dumps(review.audit_event("id"))
    for identifier in (*IDENTIFIERS, "Canaryson-ref"):
        assert identifier not in output
        assert identifier not in recorded
    assert "1.2345" not in recorded and T1[:10] not in recorded
    assert review.summary().endswith(MANDATORY_DISCLAIMER)


@pytest.mark.parametrize(("born", "noted"), [("2008", True), ("2007", False)])
def test_a_partial_birth_date_that_allows_under_18_is_noted(born: str, noted: bool) -> None:
    patient = {"resourceType": "Patient", "id": "p", "birthDate": born}
    review = review_creatinine_trend(bundle(patient=patient), as_of="2026-06-01T00:00:00Z")
    assert bool(review.structured()["data_notes"]) is noted


def test_a_result_on_the_date_of_birth_does_not_reveal_it() -> None:
    patient = {"resourceType": "Patient", "id": "p", "birthDate": "2026-12-08"}
    resources = [
        {**cr(value, when), "subject": {"reference": "Patient/p"}}
        for value, when in ((1.0, T1), (1.4, T2))
    ]
    review = review_creatinine_trend(bundle(*resources, patient=patient), as_of=AS_OF)
    text = json.dumps(review.structured()) + review.summary()
    assert "2026-12-08" not in text
    assert "under 18" in text
    # 24 h before the visible time would give the withheld one away.
    assert "24 h" not in text
    assert "at a withheld date, within 48 h" in text
