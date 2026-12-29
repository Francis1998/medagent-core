"""``/calculators``: deterministic clinical calculators over HTTP (RESEARCH USE ONLY).

``GET /calculators`` lists the calculators with their input specs,
``GET /calculators/{calculator_id}`` returns one full specification (units,
conversions, ranges, JSON Schema, bands, citations, limitations) and
``POST /calculators/{calculator_id}`` computes it from ``{"inputs": {...}}``
with the same code as the MCP tool ``run_calculator``.
``POST /calculators/{calculator_id}/from-fhir`` fills the inputs from one
patient's FHIR R4 Bundle with per-input provenance (MCP ``calculate_from_fhir``)
and ``POST /calculators/from-fhir`` reports which calculators the bundle can
fill (MCP ``check_calculator_readiness``). Malformed JSON is a 400, an unknown
id a 404, a body over 64 KiB (8 MiB for FHIR requests) a 413 and missing,
malformed or out-of-range inputs, invalid overrides or rejected FHIR data a
422; error responses and logs never echo caller values. Never a treatment
recommendation.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from medagent.calculators import (
    CATEGORIES,
    CalculatorInputError,
    UnknownCalculatorError,
    catalogue,
    describe_calculator,
    get_calculator,
    run_calculator,
)
from medagent.calculators.fhir_inputs import (
    FhirCalculatorInputError,
    calculate_from_fhir_request,
    calculator_readiness_request,
)
from medagent.calculators.fhir_schema import (
    CALCULATE_OUTPUT_SCHEMA,
    FROM_FHIR_BODY_SCHEMA,
    READINESS_INPUT_SCHEMA,
    READINESS_OUTPUT_SCHEMA,
)
from medagent.calculators.schema import LIST_OUTPUT_SCHEMA, RUN_OUTPUT_SCHEMA
from medagent.llm.validator import MedicalOutputValidationError, MedicalOutputValidator
from medagent.logging_config import get_logger

logger = get_logger(__name__)

CALCULATORS_PATH = "/calculators"
MAX_REQUEST_BYTES = 64 * 1024
MAX_FHIR_REQUEST_BYTES = 8 * 1024 * 1024
WITHHELD_DETAIL = (
    "Result withheld: it matched prohibited prescription language (SAFETY.md §3.3). "
    "Escalate to a licensed clinician."
)
_OUTPUT_GUARD = MedicalOutputValidator()
_RUN_REQUEST_SCHEMA = {
    "type": "object",
    "properties": {
        "inputs": {
            "type": "object",
            "description": "Raw values keyed by input name (see GET /calculators/{calculator_id}).",
        }
    },
    "required": ["inputs"],
    "additionalProperties": False,
}

router = APIRouter(prefix=CALCULATORS_PATH, tags=["Clinical calculators (research use only)"])


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {name}")


async def _read_json(
    request: Request,
    limit: int = MAX_REQUEST_BYTES,
    *,
    event: str = "calculator_rejected",
    parse_float: Callable[[str], float] | None = None,
) -> Any:
    """Read and decode a JSON body of at most ``limit`` bytes; ``event`` names the log line."""
    declared = request.headers.get("content-length", "")
    too_large = HTTPException(status_code=413, detail=f"Request body exceeds {limit} bytes.")
    if declared.isdigit() and int(declared) > limit:
        raise too_large
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise too_large
    try:
        return json.loads(
            bytes(body), parse_constant=_reject_json_constant, parse_float=parse_float
        )
    except (ValueError, RecursionError):
        logger.warning(event, reason="invalid_json")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The request body is not valid JSON.",
        ) from None


def _strings(value: Any) -> list[str]:
    """Every string value and object key nested in ``value``."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, item in value.items() for text in (str(key), *_strings(item))]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail=str(UnknownCalculatorError()))


def _guarded(result: dict[str, Any], event: str, **fields: Any) -> JSONResponse:
    """Return ``result`` unless it contains prohibited prescription language (SAFETY.md §3.3)."""
    try:
        for text in _strings(result):
            _OUTPUT_GUARD.check_prohibited_language(text)
    except MedicalOutputValidationError:
        logger.error(event, **fields)
        raise HTTPException(status_code=422, detail=WITHHELD_DETAIL) from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


async def _fhir_body(request: Request, calculator_id: str | None) -> dict[str, Any]:
    body = await _read_json(request, MAX_FHIR_REQUEST_BYTES)
    if not isinstance(body, dict):
        logger.warning(
            "calculator_from_fhir_rejected", calculator=calculator_id, reason="not_an_object"
        )
        raise HTTPException(status_code=422, detail="The request body must be a JSON object.")
    return body


@router.get(
    "",
    summary="List the clinical calculators with their input specs (research use only)",
    responses={
        200: {
            "description": "Calculator ids, names, versions, input specs, bands and citations.",
            "content": {"application/json": {"schema": LIST_OUTPUT_SCHEMA}},
        },
        422: {"description": "Unknown category."},
    },
)
async def list_calculators(
    category: str | None = Query(None, description=f"One of: {', '.join(CATEGORIES)}."),
) -> JSONResponse:
    """List every registered calculator, optionally only one category."""
    if category is not None and category not in CATEGORIES:
        raise HTTPException(
            status_code=422, detail=f"category must be one of {', '.join(CATEGORIES)}."
        )
    return JSONResponse(catalogue(category))


@router.get(
    "/{calculator_id}",
    summary="Full specification of one calculator (research use only)",
    responses={404: {"description": "Unknown calculator id."}},
)
async def get_calculator_spec(calculator_id: str) -> JSONResponse:
    """Inputs with units, conversions and ranges, JSON Schema, bands, citations, limitations."""
    try:
        return JSONResponse(describe_calculator(calculator_id))
    except UnknownCalculatorError:
        raise _not_found() from None


_FHIR_ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"description": "The body is not valid JSON."},
    413: {"description": "The body exceeds 8 MiB."},
    422: {"description": "Invalid arguments or overrides, or rejected FHIR data."},
}


# Registered before POST /{calculator_id} so that "from-fhir" is never read as an id.
@router.post(
    "/from-fhir",
    summary="Which calculators can one patient's FHIR bundle fill? (research use only)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": READINESS_INPUT_SCHEMA}},
        }
    },
    responses={
        200: {
            "description": "Per calculator: ready or incomplete, with missing and clinician "
            "inputs.",
            "content": {"application/json": {"schema": READINESS_OUTPUT_SCHEMA}},
        },
        **_FHIR_ERRORS,
    },
)
async def calculators_from_fhir(request: Request) -> JSONResponse:
    """Report, for every calculator, which inputs the bundle fills and which it cannot.

    Uses the same mapping as ``POST /calculators/{calculator_id}/from-fhir``; no scores.
    """
    body = await _fhir_body(request, None)
    try:
        readiness = await run_in_threadpool(calculator_readiness_request, body, path="body")
    except FhirCalculatorInputError as exc:
        logger.warning("calculator_from_fhir_rejected", reason=exc.reason)
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return _guarded(readiness.structured(), "calculator_from_fhir_withheld")


@router.post(
    "/{calculator_id}/from-fhir",
    summary="Compute one calculator from a FHIR R4 Bundle with provenance (research use only)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": FROM_FHIR_BODY_SCHEMA}},
        }
    },
    responses={
        200: {
            "description": "Inputs with provenance, missing and clinician inputs, and the "
            "result when complete (status incomplete: no score).",
            "content": {"application/json": {"schema": CALCULATE_OUTPUT_SCHEMA}},
        },
        404: {"description": "Unknown calculator id."},
        **_FHIR_ERRORS,
    },
)
async def compute_calculator_from_fhir(calculator_id: str, request: Request) -> JSONResponse:
    """Fill the calculator's inputs from the bundle and compute it when every input is known.

    Clinician-judgement inputs are never inferred: they stay ``needs_clinician_input``
    until supplied in ``overrides``, which always win over FHIR values.
    """
    try:
        get_calculator(calculator_id)
    except UnknownCalculatorError:
        raise _not_found() from None
    body = await _fhir_body(request, calculator_id)
    try:
        calculation = await run_in_threadpool(
            calculate_from_fhir_request, body, calculator_id=calculator_id, path="body"
        )
    except FhirCalculatorInputError as exc:
        logger.warning("calculator_from_fhir_rejected", calculator=calculator_id, reason=exc.reason)
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return _guarded(
        calculation.structured(), "calculator_from_fhir_withheld", calculator=calculator_id
    )


@router.post(
    "/{calculator_id}",
    summary="Compute one calculator from raw values with units (research use only)",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _RUN_REQUEST_SCHEMA}},
        }
    },
    responses={
        200: {
            "description": "Score, derived criteria, interpretation band, citations, limitations.",
            "content": {"application/json": {"schema": RUN_OUTPUT_SCHEMA}},
        },
        400: {"description": "The body is not valid JSON."},
        404: {"description": "Unknown calculator id."},
        413: {"description": "The body exceeds 64 KiB."},
        422: {"description": "Missing, malformed or out-of-range inputs."},
    },
)
async def compute_calculator(calculator_id: str, request: Request) -> JSONResponse:
    """Validate the inputs, derive every criterion and return the cited result.

    Missing inputs are errors, never assumed absent. The result describes risk
    strata from the cited publications and is never a treatment recommendation.
    """
    try:
        get_calculator(calculator_id)
    except UnknownCalculatorError:
        raise _not_found() from None
    body = await _read_json(request)
    if not isinstance(body, dict) or set(body) != {"inputs"}:
        logger.warning("calculator_rejected", calculator=calculator_id, reason="bad_envelope")
        raise HTTPException(
            status_code=422,
            detail='The request body must be a JSON object of the form {"inputs": {...}}.',
        )
    try:
        result = run_calculator(calculator_id, body["inputs"])
    except CalculatorInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    try:
        for text in _strings(result):
            _OUTPUT_GUARD.check_prohibited_language(text)
    except MedicalOutputValidationError:
        logger.error("calculator_withheld", calculator=calculator_id)
        raise HTTPException(status_code=422, detail=WITHHELD_DETAIL) from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
