"""HTTP tests for ``POST /medication-reconciliation`` (research-only medication reconciliation)."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from medagent.agent import audit
from medagent.api import main
from medagent.api import medrec as medrec_api
from medagent.mcp.schema import validate
from medagent.medrec import audit as medrec_audit
from medagent.medrec.schema import HTTP_OUTPUT_SCHEMA
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "medrec"
URL = "/medication-reconciliation"
CANARIES = ("CANARY-MRN-5150", "Canarywood", "CANARYMED", "CANARY-CLINICIAN")


def example(name: str = "admission-lists.json") -> Any:
    return json.loads((EXAMPLES / name).read_text(encoding="utf-8"))


def canary_bundle() -> dict[str, Any]:
    """The example bundle with canaries in identifiers and medication text."""
    text = json.dumps(example("admission-bundle.json"))
    for old, new in (
        ("MRN-MEDREC-DEMO-0001", "CANARY-MRN-5150"),
        ('"Example"', '"Canarywood"'),
        ("Lisinopril 10 MG Oral Tablet", "Lisinopril 10 MG Oral Tablet CANARYMED"),
    ):
        text = text.replace(old, new)
    return dict(json.loads(text))


async def call(method: str, url: str, **kwargs: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        return await client.request(method, url, **kwargs)


@pytest.fixture(autouse=True)
async def recorded_audit(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[list[Any]]]:
    """Record reconciliation audit rows instead of writing to the default database."""
    batches: list[list[Any]] = []

    async def record(events: list[Any]) -> None:
        batches.append([dict(event) for event in events])

    monkeypatch.setattr(medrec_api, "persist_reconciliation_events", record)
    yield batches
    await medrec_api.drain_audit_writes(timeout=5.0)


async def test_reconciliation_returns_discrepancies_with_the_disclaimer(
    recorded_audit: list[list[Any]],
) -> None:
    response = await call("POST", URL, json=example())
    await medrec_api.drain_audit_writes(timeout=5.0)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert validate(result, HTTP_OUTPUT_SCHEMA, "response") == []
    assert result["disclaimer"] == MANDATORY_DISCLAIMER
    assert result["status"] == "incomplete"
    assert result["discrepancy_count"] == result["unresolved_count"] == 11
    assert result["safety_screen"]["disclaimer"] == MANDATORY_DISCLAIMER
    rows = recorded_audit[0]
    assert rows[0]["event"] == "reconciliation"
    assert rows[0]["reconciliation_id"] == result["reconciliation_id"]
    assert [row["discrepancy_id"] for row in rows[1:]] == [d["id"] for d in result["discrepancies"]]


async def test_decisions_round_trip_until_the_reconciliation_is_complete(
    recorded_audit: list[list[Any]],
) -> None:
    request = example()
    first = (await call("POST", URL, json=request)).json()
    request["decisions"] = [
        {
            "discrepancy_id": d["id"],
            "decision": "intentional",
            "reason": "reviewed with patient",
            "clinician_ref": "CANARY-CLINICIAN",
        }
        for d in first["discrepancies"]
    ]
    second = (await call("POST", URL, json=request)).json()
    await medrec_api.drain_audit_writes(timeout=5.0)

    assert second["status"] == "complete"
    assert second["counts_by_status"]["intentional"] == 11
    assert [d["id"] for d in second["discrepancies"]] == [d["id"] for d in first["discrepancies"]]
    decided = recorded_audit[1][1]
    assert (decided["status"], len(decided["clinician_ref_hash"])) == ("intentional", 64)
    assert "CANARY-CLINICIAN" not in json.dumps(second) + json.dumps(recorded_audit)


async def test_fhir_bundle_input() -> None:
    response = await call("POST", URL, json=example("admission-bundle.json"))
    assert response.status_code == 200
    result = response.json()
    assert result["input_format"] == "fhir"
    assert result["patient_ref_hash"] and len(result["patient_ref_hash"]) == 64


async def test_malformed_json_is_400_and_never_500() -> None:
    for body in (b"{not json", b'{"history": NaN}', b"[" * 100_000):
        response = await call(
            "POST", URL, content=body, headers={"content-type": "application/json"}
        )
        assert response.status_code == 400
        assert response.json() == {"detail": "The request body is not valid JSON."}


@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        ([], "The request body must be a JSON object."),
        ({"history": []}, "history and orders are both required"),
        ({"history": [], "orders": [], "extra": "CANARYMED"}, "body has unexpected properties"),
        ({"history": [""], "orders": []}, "body.history[0]"),
        (
            {
                "history": [],
                "orders": [],
                "decisions": [
                    {"discrepancy_id": "dsc-0123456789abcdef", "decision": "intentional"}
                ],
            },
            "needs a documented reason",
        ),
    ],
)
async def test_invalid_requests_are_422_naming_paths_only(payload: Any, detail: str) -> None:
    response = await call("POST", URL, json=payload)
    assert response.status_code == 422
    assert detail in response.json()["detail"]
    assert "CANARYMED" not in response.text


async def test_rejected_fhir_is_422_without_echo() -> None:
    bundle = canary_bundle()
    bundle["bundle"]["entry"].append(
        {
            "resource": {
                "resourceType": "MedicationRequest",
                "status": "active",
                "intent": "order",
                "medicationCodeableConcept": {"text": "CANARYMED"},
                "subject": {"reference": "Patient/CANARY-MRN-5150"},
            }
        }
    )
    response = await call("POST", URL, json=bundle)
    assert response.status_code == 422
    assert "mixes patients" in response.json()["detail"]
    for canary in CANARIES:
        assert canary not in response.text


async def test_oversized_bodies_are_413(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(medrec_api, "MAX_REQUEST_BYTES", 256)
    response = await call("POST", URL, json=example())
    assert response.status_code == 413
    assert response.json() == {"detail": "Request body exceeds 256 bytes."}


async def test_prescription_language_in_the_result_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = medrec_api.reconcile_request

    class Unsafe:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

        def structured(self) -> dict[str, Any]:
            return {**self.inner.structured(), "notes": ["prescribe warfarin"]}

    monkeypatch.setattr(
        medrec_api, "reconcile_request", lambda body, path: Unsafe(original(body, path=path))
    )
    response = await call("POST", URL, json=example())
    assert response.status_code == 422
    assert response.json() == {"detail": medrec_api.WITHHELD_DETAIL}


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


async def test_logs_and_audit_rows_never_contain_identifiers_or_clinical_text(
    recorded_audit: list[list[Any]], every_log: Callable[[], str]
) -> None:
    accepted = await call("POST", URL, json=canary_bundle())
    rejected = await call("POST", URL, json={"history": ["CANARYMED"], "orders": [], "x": 1})
    assert await medrec_api.drain_audit_writes(timeout=5.0) == 0

    assert (accepted.status_code, rejected.status_code) == (200, 422)
    assert (
        "canarymed" in accepted.text.lower()
    )  # de-identified medication text belongs to the result
    for canary in ("CANARY-MRN-5150", "Canarywood"):
        assert canary not in accepted.text
    logs = every_log()
    for event in ("medication_reconciliation", "medication_reconciliation_rejected"):
        assert event in logs
    exported = logs + json.dumps(recorded_audit)
    for canary in CANARIES:
        assert canary.lower() not in exported.lower()


@pytest.fixture()
async def audit_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Path]:
    """Route audit writes to an isolated SQLite database."""
    path = tmp_path / "audit.sqlite3"
    monkeypatch.setattr(audit.settings, "database_url", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(audit, "_engine", None)
    monkeypatch.setattr(audit, "_session_factory", None)
    monkeypatch.setattr(
        medrec_api, "persist_reconciliation_events", medrec_audit.persist_reconciliation_events
    )
    yield path
    await medrec_api.drain_audit_writes(timeout=5.0)
    if audit._engine is not None:
        await audit._engine.dispose()
    monkeypatch.setattr(audit, "_engine", None)
    monkeypatch.setattr(audit, "_session_factory", None)


async def test_reconciliations_are_persisted_with_hashes_ids_and_codes(audit_db: Path) -> None:
    response = await call("POST", URL, json=canary_bundle())
    await medrec_api.drain_audit_writes(timeout=5.0)

    result = response.json()
    rows = await medrec_audit.fetch_reconciliation_events(
        reconciliation_id=result["reconciliation_id"]
    )
    assert [row["event"] for row in rows] == ["reconciliation"] + ["discrepancy"] * 11
    assert rows[0]["patient_id_hash"] == result["patient_id_hash"]
    assert (rows[0]["status"], rows[0]["discrepancy_count"], rows[0]["input_format"]) == (
        "incomplete",
        11,
        "fhir",
    )
    assert [row["discrepancy_type"] for row in rows[1:]] == [
        d["type"] for d in result["discrepancies"]
    ]
    with sqlite3.connect(audit_db) as connection:
        dumped = "\n".join(connection.iterdump())
    for canary in (*CANARIES, "1950-03-02", "Lisinopril", "metoprolol", "medrec-demo-pt-1"):
        assert canary.lower() not in dumped.lower()


async def test_audit_failures_are_logged_without_clinical_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(events: list[Any]) -> None:
        raise RuntimeError("database down: CANARYMED")

    monkeypatch.setattr(medrec_api, "persist_reconciliation_events", broken)
    monkeypatch.setattr(medrec_api, "logger", structlog.get_logger(medrec_api.__name__))
    with capture_logs() as logs:
        response = await call("POST", URL, json=example())
        await medrec_api.drain_audit_writes(timeout=5.0)
        await asyncio.sleep(0)

    assert response.status_code == 200
    failures = [
        log for log in logs if log["event"] == "medication_reconciliation_audit_persist_failed"
    ]
    assert failures == [
        {
            "event": "medication_reconciliation_audit_persist_failed",
            "error_type": "RuntimeError",
            "log_level": "error",
        }
    ]


async def test_lifespan_shutdown_drains_reconciliation_audit_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[Any] = []

    async def slow_persist(events: Any) -> None:
        await asyncio.sleep(0.05)
        persisted.append(events)

    monkeypatch.setattr(medrec_api, "persist_reconciliation_events", slow_persist)
    monkeypatch.setattr(main, "_agent", None)

    async with main.lifespan(main.app):
        response = await call("POST", URL, json=example())
        assert response.status_code == 200
        assert persisted == []

    assert len(persisted) == 1


async def test_openapi_documents_the_endpoint() -> None:
    spec = (await call("GET", "/openapi.json")).json()
    operation = spec["paths"][URL]["post"]
    assert set(operation["responses"]) >= {"200", "400", "413", "422"}
    assert (
        "history" in operation["requestBody"]["content"]["application/json"]["schema"]["properties"]
    )
