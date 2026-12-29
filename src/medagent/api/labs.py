"""``POST /labs/creatinine-trend``: research-only review of repeated creatinine results.

Applies the KDIGO 2012 creatinine criteria to one patient's FHIR R4 Bundle with the same
code as the MCP tool ``review_creatinine_trend``. Malformed JSON is a 400, invalid
arguments or rejected FHIR data a 422, and a body over 8 MiB a 413; error responses and
logs never contain caller-supplied text. Each review is audited in a tracked background task with
hashes and counts only. RESEARCH USE ONLY: never a diagnosis or a recommendation.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from medagent.agent.audit import safe_error_fields
from medagent.api.calculators import (
    _FHIR_ERRORS,
    MAX_FHIR_REQUEST_BYTES,
    _guarded,
    _read_json,
)
from medagent.calculators.fhir_inputs import FhirCalculatorInputError
from medagent.json_numbers import RecordedFloat
from medagent.labs.audit import persist_creatinine_trend_event
from medagent.labs.review import review_creatinine_trend_request
from medagent.labs.schema import CREATININE_TREND_INPUT_SCHEMA, HTTP_OUTPUT_SCHEMA
from medagent.logging_config import get_logger

logger = get_logger(__name__)

LABS_PATH = "/labs"
AUDIT_DRAIN_TIMEOUT_SECONDS = 10.0

# Strong references to in-flight audit writes (the event loop keeps weak ones only).
_pending_audit_writes: set[asyncio.Task[None]] = set()

router = APIRouter(prefix=LABS_PATH, tags=["Creatinine trend (research use only)"])


def _on_audit_write_done(task: asyncio.Task[None]) -> None:
    """Release a finished audit write; log failures with class names and codes only."""
    _pending_audit_writes.discard(task)
    if task.cancelled():
        logger.error("creatinine_trend_audit_cancelled")
        return
    exc = task.exception()
    if exc is not None:
        logger.error("creatinine_trend_audit_persist_failed", **safe_error_fields(exc))


def schedule_audit_write(event: Mapping[str, Any]) -> asyncio.Task[None]:
    """Persist one audit row in a tracked background task and return the task."""
    task = asyncio.create_task(persist_creatinine_trend_event(dict(event)))
    _pending_audit_writes.add(task)
    task.add_done_callback(_on_audit_write_done)
    return task


async def drain_audit_writes(timeout: float = AUDIT_DRAIN_TIMEOUT_SECONDS) -> int:
    """Wait for in-flight audit writes on the running loop; return how many are still pending."""
    loop = asyncio.get_running_loop()
    pending = {task for task in _pending_audit_writes if task.get_loop() is loop}
    if not pending:
        return 0
    _, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.error(
            "creatinine_trend_audit_drain_timeout",
            pending=len(still_pending),
            timeout_seconds=timeout,
        )
    return len(still_pending)


@router.post(
    "/creatinine-trend",
    summary="Review one patient's repeated creatinine results (research use only)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": CREATININE_TREND_INPUT_SCHEMA}},
        }
    },
    responses={
        200: {
            "description": "The KDIGO creatinine review, with the source of every result and a "
            "reason for every reading that was not used.",
            "content": {"application/json": {"schema": HTTP_OUTPUT_SCHEMA}},
        },
        **{
            **_FHIR_ERRORS,
            422: {"description": "Invalid arguments, too many results or rejected FHIR data."},
        },
    },
)
async def creatinine_trend(request: Request) -> JSONResponse:
    """Apply the KDIGO creatinine criteria to the results in the bundle.

    A question the data cannot answer is ``insufficient_data``, never "no acute kidney
    injury". The result describes numbers; it is never a diagnosis or a treatment
    recommendation.
    """
    started = time.perf_counter()
    body = await _read_json(
        request,
        MAX_FHIR_REQUEST_BYTES,
        event="creatinine_trend_rejected",
        parse_float=RecordedFloat,
    )
    if not isinstance(body, dict):
        logger.warning("creatinine_trend_rejected", reason="not_an_object")
        raise HTTPException(status_code=422, detail="The request body must be a JSON object.")
    try:
        review = await run_in_threadpool(review_creatinine_trend_request, body, path="body")
        structured = await run_in_threadpool(review.structured)
    except FhirCalculatorInputError as exc:
        logger.warning("creatinine_trend_rejected", reason=exc.reason)
        raise HTTPException(status_code=422, detail=str(exc)) from None
    review_id = str(uuid.uuid4())
    response = _guarded({"review_id": review_id, **structured}, "creatinine_trend_withheld")
    schedule_audit_write(review.audit_event(review_id))
    logger.info("creatinine_trend", duration_ms=round((time.perf_counter() - started) * 1000, 2))
    return response
