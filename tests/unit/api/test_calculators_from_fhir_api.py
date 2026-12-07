"""HTTP API: ``POST /calculators/{id}/from-fhir`` and ``POST /calculators/from-fhir``."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from medagent.api import calculators as calculators_api
from medagent.api import main
from medagent.calculators.fhir_schema import CALCULATE_OUTPUT_SCHEMA, READINESS_OUTPUT_SCHEMA
from medagent.llm.validator import MedicalOutputValidationError
from medagent.mcp.schema import validate
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from tests.unit.calculators.fhir_builders import (
    AS_OF,
    IDENTIFIERS,
    PATIENT,
    bundle,
    labs,
    vitals,
)

BUNDLE = bundle(*labs(), *vitals())


async def call(method: str, url: str, **kwargs: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        return await client.request(method, url, **kwargs)


async def test_complete_calculation_returns_provenance_and_the_result() -> None:
    response = await call(
        "POST", "/calculators/ckd_epi_2021/from-fhir", json={"bundle": BUNDLE, "as_of": AS_OF}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert validate(body, CALCULATE_OUTPUT_SCHEMA, "body") == []
    assert body["status"] == "complete"
    assert body["filled"] == ["creatinine", "age", "sex"]
    assert body["inputs"]["creatinine"]["evidence"][0]["code"] == "14682-9"
    assert body["result"]["calculator"]["id"] == "ckd_epi_2021"
    assert body["disclaimer"] == MANDATORY_DISCLAIMER
    for identifier in IDENTIFIERS:
        assert identifier not in response.text


async def test_incomplete_calculation_has_no_score_until_overrides_supply_the_rest() -> None:
    incomplete = (
        await call(
            "POST", "/calculators/curb_65/from-fhir", json={"bundle": BUNDLE, "as_of": AS_OF}
        )
    ).json()
    assert incomplete["status"] == "incomplete"
    assert incomplete["result"] is None
    assert incomplete["needs_clinician_input"] == ["confusion"]
    complete = (
        await call(
            "POST",
            "/calculators/curb_65/from-fhir",
            json={"bundle": BUNDLE, "as_of": AS_OF, "overrides": {"confusion": True}},
        )
    ).json()
    assert complete["status"] == "complete"
    assert complete["overrides"] == ["confusion"]
    assert complete["result"]["score"] == 4


async def test_readiness_route_is_not_shadowed_by_the_calculator_id_route() -> None:
    response = await call("POST", "/calculators/from-fhir", json={"bundle": BUNDLE, "as_of": AS_OF})
    assert response.status_code == 200
    body = response.json()
    assert validate(body, READINESS_OUTPUT_SCHEMA, "body") == []
    assert body["ready"] == ["ckd_epi_2021"]
    assert body["count"] == 13


@pytest.mark.parametrize(
    ("url", "content", "status"),
    [
        ("/calculators/nope/from-fhir", json.dumps({"bundle": BUNDLE}), 404),
        ("/calculators/curb_65/from-fhir", "{not json", 400),
        ("/calculators/curb_65/from-fhir", "[1, 2]", 422),
        ("/calculators/from-fhir", '"text"', 422),
        ("/calculators/curb_65/from-fhir", json.dumps({"bundle": BUNDLE, "SECRET": 1}), 422),
        ("/calculators/from-fhir", json.dumps({"bundle": BUNDLE, "overrides": {}}), 422),
        (
            "/calculators/curb_65/from-fhir",
            json.dumps({"bundle": BUNDLE, "overrides": {"confusion": "SECRET"}}),
            422,
        ),
        ("/calculators/curb_65/from-fhir", json.dumps({"bundle": BUNDLE, "as_of": "SECRET"}), 422),
    ],
)
async def test_errors_use_the_detail_shape_without_echoing_caller_values(
    url: str, content: str, status: int
) -> None:
    response = await call(
        "POST", url, content=content, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == status
    assert set(response.json()) == {"detail"}
    assert "SECRET" not in response.text


async def test_bundles_that_mix_patients_are_422() -> None:
    mixed = bundle(*labs())
    mixed["entry"].append({"resource": {**PATIENT, "id": "another-patient"}})
    response = await call("POST", "/calculators/ckd_epi_2021/from-fhir", json={"bundle": mixed})
    assert response.status_code == 422
    assert "FHIR data rejected" in response.json()["detail"]


async def test_fhir_bodies_may_exceed_the_raw_calculator_limit_up_to_8_mib() -> None:
    padded = {**BUNDLE, "id": "x" * (100 * 1024)}
    ok = await call("POST", "/calculators/ckd_epi_2021/from-fhir", json={"bundle": padded})
    assert ok.status_code == 200
    too_large = json.dumps({"bundle": {**BUNDLE, "id": "x" * (8 * 1024 * 1024)}})
    response = await call(
        "POST",
        "/calculators/ckd_epi_2021/from-fhir",
        content=too_large,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413


async def test_results_with_prohibited_language_are_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(text: str) -> None:
        raise MedicalOutputValidationError("blocked")

    monkeypatch.setattr(calculators_api._OUTPUT_GUARD, "check_prohibited_language", refuse)
    for url in ("/calculators/ckd_epi_2021/from-fhir", "/calculators/from-fhir"):
        response = await call("POST", url, json={"bundle": BUNDLE, "as_of": AS_OF})
        assert response.status_code == 422
        assert "withheld" in response.json()["detail"]


@pytest.fixture()
def every_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> Iterator[Callable[[], str]]:
    """Capture structlog events from every medagent module plus stdlib logging."""
    caplog.set_level(logging.DEBUG)
    with capture_logs() as captured:
        for name, module in list(sys.modules.items()):
            if name.startswith("medagent") and hasattr(getattr(module, "logger", None), "info"):
                monkeypatch.setattr(module, "logger", structlog.get_logger(name))
        yield lambda: repr(captured) + caplog.text


async def test_logs_never_contain_identifiers_or_clinical_values(
    every_log: Callable[[], str],
) -> None:
    await call("POST", "/calculators/meld_na/from-fhir", json={"bundle": BUNDLE, "as_of": AS_OF})
    complete = await call(
        "POST",
        "/calculators/curb_65/from-fhir",
        json={"bundle": BUNDLE, "as_of": AS_OF, "overrides": {"confusion": False}},
    )
    assert complete.json()["status"] == "complete"
    await call(
        "POST",
        "/calculators/meld_na/from-fhir",
        json={"bundle": BUNDLE, "overrides": {"dialysis": "Jane Canary"}},
    )
    await call("POST", "/calculators/from-fhir", json={"bundle": BUNDLE, "patient_ref": "REF-9"})
    logs = every_log()
    assert "calculator_from_fhir" in logs and "calculator_from_fhir_rejected" in logs
    assert "curb65_pneumonia_scorer_scored" in logs  # the wrapped scorer's score-and-band event
    assert "calculator_fhir_readiness" in logs
    for leaked in (*IDENTIFIERS, "Jane", "REF-9", "42.75", "168", "umol"):
        assert leaked not in logs
