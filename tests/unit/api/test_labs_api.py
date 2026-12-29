"""HTTP tests for ``POST /labs/creatinine-trend`` (research-only KDIGO creatinine review)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import structlog
from structlog.testing import capture_logs

from medagent.agent import audit
from medagent.api import labs as labs_api
from medagent.api import main
from medagent.labs import audit as labs_audit
from medagent.labs import review
from medagent.labs.schema import HTTP_OUTPUT_SCHEMA
from medagent.mcp.schema import validate
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

BUNDLE = Path(__file__).resolve().parents[3] / "examples" / "labs" / "patient-bundle.json"
URL = "/labs/creatinine-trend"
AS_OF = "2026-12-19T12:00:00-08:00"
IDENTIFIERS = ("MRN-LABS-DEMO-0011", "Marlow", "1958-02-11", "creatinine-demo")


def body(**extra: Any) -> dict[str, Any]:
    return {"bundle": json.loads(BUNDLE.read_text(encoding="utf-8")), "as_of": AS_OF, **extra}


async def post(**kwargs: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        return await client.post(URL, **kwargs)


@pytest.fixture(autouse=True)
async def recorded_audit(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[list[Any]]:
    """Record audit rows instead of writing to the default database."""
    rows: list[Any] = []

    async def record(event: dict[str, Any]) -> None:
        rows.append(event)

    monkeypatch.setattr(labs_api, "persist_creatinine_trend_event", record)
    yield rows
    await labs_api.drain_audit_writes(timeout=5.0)


async def test_the_example_patient_is_reviewed_with_provenance(recorded_audit: list[Any]) -> None:
    response = await post(json=body())

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert validate(result, HTTP_OUTPUT_SCHEMA, "response") == []
    assert uuid.UUID(result["review_id"]).version == 4
    assert result["disclaimer"] == MANDATORY_DISCLAIMER
    aki = result["kdigo_aki"]
    assert (aki["status"], aki["stage"]) == ("criteria_met", 2)
    assert aki["highest"]["resource_id"] == "cr-4"
    assert result["skipped_by_reason"] == {"entered_in_error": 1, "duplicate": 1}
    await labs_api.drain_audit_writes(timeout=5.0)
    [row] = recorded_audit
    assert row["review_id"] == result["review_id"]
    assert (row["result_count"], row["skipped_count"]) == (5, 2)


@pytest.mark.parametrize(
    ("kwargs", "status", "text"),
    [
        ({"content": b"{SECRET"}, 400, "not valid JSON"),
        ({"content": b'{"as_of": NaN}'}, 400, "not valid JSON"),
        ({"json": ["SECRET"]}, 422, "must be a JSON object"),
        ({"json": {"bundle": {"resourceType": "SECRET"}}}, 422, "body.bundle.resourceType"),
        ({"json": body(lookback_days="SECRET")}, 422, "body.lookback_days must be of type"),
        ({"json": body(bundle={"resourceType": "Bundle"})}, 422, "must hold the Patient"),
        ({"json": body(baseline_creatinine={"value": -1, "unit": "mg/dL"})}, 422, "between"),
    ],
)
async def test_bad_requests_are_4xx_without_echo(
    kwargs: dict[str, Any], status: int, text: str, recorded_audit: list[Any]
) -> None:
    response = await post(**kwargs)
    assert response.status_code == status
    assert text in response.json()["detail"]
    assert "SECRET" not in response.text
    assert recorded_audit == []


async def test_json_numbers_are_read_exactly() -> None:
    """2.0999...9 is below 2.1, but the nearest binary float prints as 2.1."""
    text = json.dumps(body()).replace('"value": 2.1,', '"value": 2.09999999999999999,')
    result = (await post(content=text)).json()
    assert result["skipped_by_reason"]["unsupported_precision"] == 2
    assert [item["value"] for item in result["results"]] == [1, 1.1, 124, 1.8]


async def test_a_body_over_the_limit_is_413(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(labs_api, "MAX_FHIR_REQUEST_BYTES", 1000)
    assert (await post(json=body())).status_code == 413


@pytest.fixture()
async def audit_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Path]:
    """Route audit writes to an isolated SQLite database."""
    path = tmp_path / "audit.sqlite3"
    monkeypatch.setattr(audit.settings, "database_url", f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(audit, "_engine", None)
    monkeypatch.setattr(audit, "_session_factory", None)
    monkeypatch.setattr(
        labs_api, "persist_creatinine_trend_event", labs_audit.persist_creatinine_trend_event
    )
    yield path
    await labs_api.drain_audit_writes(timeout=5.0)
    if audit._engine is not None:
        await audit._engine.dispose()
    monkeypatch.setattr(audit, "_engine", None)
    monkeypatch.setattr(audit, "_session_factory", None)


async def test_the_stored_row_and_the_logs_hold_hashes_and_counts_only(
    audit_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for module in (labs_api, review, labs_audit):
        monkeypatch.setattr(module, "logger", structlog.get_logger(module.__name__))
    with capture_logs() as logs:
        response = await post(json=body(patient_ref="Marlow-ref"))
        assert await labs_api.drain_audit_writes(timeout=5.0) == 0

    [row] = await labs_audit.fetch_creatinine_trend_events(review_id=response.json()["review_id"])
    assert row["patient_id_hash"] == response.json()["patient_id_hash"]
    assert (row["result_count"], row["skipped_count"]) == (5, 2)
    assert row["baseline_supplied"] is False
    events = {log["event"] for log in logs}
    assert {"creatinine_trend_reviewed", "creatinine_trend"} <= events
    assert "creatinine_trend_audit_persisted" in events
    with sqlite3.connect(audit_db) as connection:
        recorded = "\n".join(connection.iterdump()) + json.dumps(logs, default=str)
    for text in (*IDENTIFIERS, "Marlow-ref", "criteria_met", "2026-12-18", "13.8"):
        assert text not in recorded


async def test_a_failed_audit_write_is_logged_without_its_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(event: dict[str, Any]) -> None:
        raise RuntimeError("database down: SECRET")

    monkeypatch.setattr(labs_api, "persist_creatinine_trend_event", broken)
    monkeypatch.setattr(labs_api, "logger", structlog.get_logger(labs_api.__name__))
    with capture_logs() as logs:
        assert (await post(json=body())).status_code == 200
        await labs_api.drain_audit_writes(timeout=5.0)
        await asyncio.sleep(0)
    assert "creatinine_trend_audit_persist_failed" in {log["event"] for log in logs}
    assert "SECRET" not in json.dumps(logs, default=str)
