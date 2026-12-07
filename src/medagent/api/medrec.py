"""``POST /medication-reconciliation``: research-only medication reconciliation.

Compares a pre-admission medication history with admission, transfer or
discharge orders (plain JSON lists, or one patient's FHIR R4 Bundle) using the
deterministic, offline engine in :mod:`medagent.medrec` (the same code as the
MCP tool ``reconcile_medications``). Every discrepancy needs a clinician
decision; decisions are sent back with the lists and the reconciliation stays
``incomplete`` until every discrepancy is intentional or unintentional.
Malformed JSON is a 400, a body over 8 MiB a 413, and invalid arguments,
rejected FHIR data, out-of-scope text or inconsistent decisions a 422; error
responses and logs never contain caller-supplied text. Each call is audited in
a tracked background task with hashes, ids, codes and counts only.
RESEARCH USE ONLY: never an order set or a prescribing decision.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from medagent.agent.audit import safe_error_fields
from medagent.llm.validator import MedicalOutputValidationError, MedicalOutputValidator
from medagent.logging_config import get_logger
from medagent.medrec.audit import persist_reconciliation_events
from medagent.medrec.engine import MedRecInputError, reconcile_request
from medagent.medrec.schema import HTTP_OUTPUT_SCHEMA, RECONCILE_INPUT_SCHEMA

logger = get_logger(__name__)

MEDREC_PATH = "/medication-reconciliation"
MAX_REQUEST_BYTES = 8 * 1024 * 1024
AUDIT_DRAIN_TIMEOUT_SECONDS = 10.0
WITHHELD_DETAIL = (
    "Result withheld: it matched prohibited prescription language (SAFETY.md §3.3). "
    "Escalate to a licensed clinician."
)

# Strong references to in-flight audit writes (the event loop keeps weak ones only).
_pending_audit_writes: set[asyncio.Task[None]] = set()
_OUTPUT_GUARD = MedicalOutputValidator()

router = APIRouter(prefix=MEDREC_PATH, tags=["Medication reconciliation (research use only)"])


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {name}")


async def _read_json(request: Request) -> Any:
    """Read and decode a JSON body of at most ``MAX_REQUEST_BYTES``."""
    declared = request.headers.get("content-length", "")
    too_large = HTTPException(
        status_code=413, detail=f"Request body exceeds {MAX_REQUEST_BYTES} bytes."
    )
    if declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_REQUEST_BYTES:
            raise too_large
    try:
        return json.loads(bytes(body), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        logger.warning("medication_reconciliation_rejected", reason="invalid_json")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The request body is not valid JSON.",
        ) from None


def _strings(value: Any) -> Iterator[str]:
    """Yield every string value and object key nested in ``value``."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _on_audit_write_done(task: asyncio.Task[None]) -> None:
    """Release a finished audit write; log failures with class names and codes only."""
    _pending_audit_writes.discard(task)
    if task.cancelled():
        logger.error("medication_reconciliation_audit_cancelled")
        return
    exc = task.exception()
    if exc is not None:
        logger.error("medication_reconciliation_audit_persist_failed", **safe_error_fields(exc))


def schedule_audit_write(events: Sequence[Mapping[str, Any]]) -> asyncio.Task[None]:
    """Persist reconciliation audit rows in a tracked background task.

    Args:
        events: De-identified rows from ``Reconciliation.audit_events``.

    Returns:
        The scheduled task; it stays referenced until it finishes.
    """
    task = asyncio.create_task(persist_reconciliation_events(list(events)))
    _pending_audit_writes.add(task)
    task.add_done_callback(_on_audit_write_done)
    return task


async def drain_audit_writes(timeout: float = AUDIT_DRAIN_TIMEOUT_SECONDS) -> int:
    """Wait for in-flight reconciliation audit writes on the running loop.

    Args:
        timeout: Maximum seconds to wait.

    Returns:
        Number of writes still pending when the timeout expired.
    """
    loop = asyncio.get_running_loop()
    pending = {task for task in _pending_audit_writes if task.get_loop() is loop}
    if not pending:
        return 0
    _, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.error(
            "medication_reconciliation_audit_drain_timeout",
            pending=len(still_pending),
            timeout_seconds=timeout,
        )
    return len(still_pending)


@router.post(
    "",
    summary="Reconcile a medication history with orders (research use only)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": RECONCILE_INPUT_SCHEMA}},
        }
    },
    responses={
        200: {
            "description": "Normalised lists, classified discrepancies with decision status, "
            "the proposed list and its safety screen.",
            "content": {"application/json": {"schema": HTTP_OUTPUT_SCHEMA}},
        },
        400: {"description": "The body is not valid JSON."},
        413: {"description": "The body exceeds 8 MiB."},
        422: {
            "description": "Invalid arguments or decisions, rejected FHIR data, or "
            "out-of-scope text."
        },
    },
)
async def medication_reconciliation(request: Request) -> JSONResponse:
    """Classify every discrepancy between a medication history and orders.

    Discrepancies are ``omission``, ``new_medication``, ``dose_change``,
    ``frequency_change``, ``route_change``, ``formulation_change``,
    ``therapeutic_duplication``, ``therapeutic_substitution`` or ``unverifiable``;
    each stays ``unresolved`` until a clinician decision is sent back. This is
    never an order set, a prescription or an automatic resolution.
    """
    started = time.perf_counter()
    body = await _read_json(request)
    if not isinstance(body, dict):
        logger.warning("medication_reconciliation_rejected", reason="not_an_object")
        raise HTTPException(status_code=422, detail="The request body must be a JSON object.")
    try:
        reconciliation = await run_in_threadpool(reconcile_request, body, path="body")
    except MedRecInputError as exc:
        logger.warning("medication_reconciliation_rejected", reason=exc.reason)
        raise HTTPException(status_code=422, detail=str(exc)) from None
    reconciliation_id = str(uuid.uuid4())
    result = {"reconciliation_id": reconciliation_id, **reconciliation.structured()}
    try:
        for text in _strings(result):
            _OUTPUT_GUARD.check_prohibited_language(text)
    except MedicalOutputValidationError:
        logger.error("medication_reconciliation_withheld")
        raise HTTPException(status_code=422, detail=WITHHELD_DETAIL) from None
    schedule_audit_write(reconciliation.audit_events(reconciliation_id))
    logger.info(
        "medication_reconciliation",
        status=reconciliation.status,
        discrepancies=len(reconciliation.discrepancies),
        unresolved=reconciliation.unresolved_count,
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
