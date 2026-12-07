"""JSON Schemas for computing calculators from FHIR R4 data (MCP tools and HTTP docs).

``calculate_from_fhir`` / ``POST /calculators/{calculator_id}/from-fhir`` and
``check_calculator_readiness`` / ``POST /calculators/from-fhir`` share one
request shape; the schemas are also the validators of the arguments.
"""

from __future__ import annotations

from typing import Any

from medagent.calculators.fhir_mapping import LOOKBACK_CATEGORIES
from medagent.calculators.registry import CALCULATORS_BY_ID, CATEGORIES
from medagent.calculators.schema import RUN_OUTPUT_SCHEMA
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

CALCULATOR_IDS: list[str] = sorted(CALCULATORS_BY_ID)
MAX_BUNDLE_ENTRIES = 5000
AS_OF_PATTERN = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,9})?)?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})$"
)
INPUT_STATUSES = ["filled", "override", "defaulted", "missing", "needs_clinician_input"]

_STRING = {"type": "string"}
_NULLABLE_STRING = {"type": ["string", "null"]}
_NULLABLE_NUMBER = {"type": ["number", "null"]}
_STRINGS = {"type": "array", "items": _STRING}
_INPUT_NAMES = {"type": "array", "items": _STRING}


def _object(properties: dict[str, Any], *, required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": False,
    }


_BUNDLE = {
    "type": "object",
    "description": "FHIR R4 Bundle with one patient's resources (Patient, Observation, "
    "Condition, MedicationRequest, MedicationStatement, Medication).",
    "properties": {
        "resourceType": {"type": "string", "const": "Bundle"},
        "entry": {
            "type": "array",
            "maxItems": MAX_BUNDLE_ENTRIES,
            "items": {"type": "object", "properties": {"resource": {"type": "object"}}},
        },
    },
    "required": ["resourceType"],
}
_OPTION_PROPERTIES: dict[str, Any] = {
    "bundle": _BUNDLE,
    "as_of": {
        "type": "string",
        "pattern": AS_OF_PATTERN,
        "description": "Evaluation time (RFC 3339 date-time with a UTC offset, e.g. "
        "2026-12-06T09:30:00Z) for the age and the lookback windows; default now (UTC).",
    },
    "lookback_hours": {
        "type": "object",
        "description": "Lookback windows in hours per category: "
        + ", ".join(
            f"{name} (default {default}, 1-{maximum})"
            for name, (default, maximum) in LOOKBACK_CATEGORIES.items()
        )
        + ".",
        "properties": {
            name: {"type": "integer", "minimum": 1, "maximum": maximum}
            for name, (_, maximum) in LOOKBACK_CATEGORIES.items()
        },
        "additionalProperties": False,
    },
    "problem_list_complete": {
        "type": "boolean",
        "default": False,
        "description": "Assert that the bundle holds the patient's complete problem list, so a "
        "history input without a matching Condition is false instead of missing.",
    },
    "medication_list_complete": {
        "type": "boolean",
        "default": False,
        "description": "Assert that the bundle holds every current medication, so a medication "
        "input without a match is false instead of missing.",
    },
    "patient_ref": {
        "type": "string",
        "minLength": 1,
        "maxLength": 200,
        "description": "Optional caller reference used only to link audit records; it is "
        "HMAC-SHA256 hashed with PII_HASH_SALT and never echoed back.",
    },
}
_OVERRIDES = {
    "type": "object",
    "description": "Clinician-supplied values keyed by input name, in the run_calculator input "
    'format (true/false, a choice, a number or {"value": <number>, "unit": "<unit>"}). '
    "Overrides always win over FHIR values and are labelled as overrides.",
}

FROM_FHIR_BODY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {**_OPTION_PROPERTIES, "overrides": _OVERRIDES},
    "required": ["bundle"],
    "additionalProperties": False,
}
CALCULATE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "calculator_id": {
            "type": "string",
            "enum": CALCULATOR_IDS,
            "description": "Calculator id from list_calculators.",
        },
        **FROM_FHIR_BODY_SCHEMA["properties"],
    },
    "required": ["calculator_id", "bundle"],
    "additionalProperties": False,
}
READINESS_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": dict(_OPTION_PROPERTIES),
    "required": ["bundle"],
    "additionalProperties": False,
}

_EVIDENCE = _object(
    {
        "resource_type": _STRING,
        "resource_id": _NULLABLE_STRING,
        "system": _NULLABLE_STRING,
        "code": _NULLABLE_STRING,
        "display": _NULLABLE_STRING,
        "time": _NULLABLE_STRING,
        "age_hours": _NULLABLE_NUMBER,
        "status": _NULLABLE_STRING,
        "value": {"type": ["number", "string", "boolean", "null"]},
        "unit": _NULLABLE_STRING,
        "converted_value": _NULLABLE_NUMBER,
        "converted_unit": _NULLABLE_STRING,
        "reason": _NULLABLE_STRING,
        "detail": _NULLABLE_STRING,
    }
)
_INPUT_REPORT = _object(
    {
        "name": _STRING,
        "label": _STRING,
        "status": {"type": "string", "enum": INPUT_STATUSES},
        "value": {"type": ["number", "string", "boolean", "null"]},
        "unit": _NULLABLE_STRING,
        "source": _NULLABLE_STRING,
        "rule": _STRING,
        "evidence": {"type": "array", "items": _EVIDENCE},
        "excluded": {"type": "array", "items": _EVIDENCE},
        "excluded_count": {"type": "integer", "minimum": 0},
        "valid_candidates": {"type": "integer", "minimum": 0},
        "reason": _NULLABLE_STRING,
        "note": _NULLABLE_STRING,
    }
)
_OPTIONS = _object(
    {
        "lookback_hours": _object(
            {name: {"type": "integer"} for name in LOOKBACK_CATEGORIES},
        ),
        "problem_list_complete": {"type": "boolean"},
        "medication_list_complete": {"type": "boolean"},
    }
)
_COMMON_OUTPUT: dict[str, Any] = {
    "as_of": _STRING,
    "as_of_source": {"type": "string", "enum": ["request", "server_clock"]},
    "patient_id_hash": _STRING,
    "patient_ref_hash": _NULLABLE_STRING,
    "inputs_hash": _STRING,
    "options": _OPTIONS,
}
CALCULATE_OUTPUT_SCHEMA: dict[str, Any] = _object(
    {
        "calculator": _object(
            {"id": {"type": "string", "enum": CALCULATOR_IDS}, "name": _STRING, "version": _STRING}
        ),
        "status": {"type": "string", "enum": ["complete", "incomplete"]},
        **_COMMON_OUTPUT,
        "inputs": {"type": "object", "additionalProperties": _INPUT_REPORT},
        "filled": _INPUT_NAMES,
        "overrides": _INPUT_NAMES,
        "defaulted": _INPUT_NAMES,
        "missing": _INPUT_NAMES,
        "needs_clinician_input": _INPUT_NAMES,
        "result": {"anyOf": [RUN_OUTPUT_SCHEMA, {"type": "null"}]},
        "data_notes": _STRINGS,
        "network_used": {"type": "boolean", "const": False},
        "disclaimer": {"type": "string", "const": MANDATORY_DISCLAIMER},
    }
)
READINESS_OUTPUT_SCHEMA: dict[str, Any] = _object(
    {
        **_COMMON_OUTPUT,
        "count": {"type": "integer", "minimum": 0},
        "ready": {"type": "array", "items": {"type": "string", "enum": CALCULATOR_IDS}},
        "calculators": {
            "type": "array",
            "items": _object(
                {
                    "id": {"type": "string", "enum": CALCULATOR_IDS},
                    "name": _STRING,
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "status": {"type": "string", "enum": ["ready", "incomplete"]},
                    "filled": _INPUT_NAMES,
                    "defaulted": _INPUT_NAMES,
                    "missing": _INPUT_NAMES,
                    "needs_clinician_input": _INPUT_NAMES,
                }
            ),
        },
        "data_notes": _STRINGS,
        "network_used": {"type": "boolean", "const": False},
        "disclaimer": {"type": "string", "const": MANDATORY_DISCLAIMER},
    }
)
