"""JSON Schemas of the creatinine review (MCP ``review_creatinine_trend``, HTTP
``POST /labs/creatinine-trend``).

The input schema is also the validator of the arguments.
"""

from __future__ import annotations

from typing import Any

from medagent.calculators.fhir_schema import _BUNDLE, _OPTION_PROPERTIES, _object
from medagent.calculators.fhir_schema import _EVIDENCE as _RESULT
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

DEFAULT_LOOKBACK_DAYS = 90
MAX_LOOKBACK_DAYS = 3650
MAX_RESULTS = 500

_STRING = {"type": "string"}
_NULLABLE_STRING = {"type": ["string", "null"]}
_NUMBER = {"type": "number"}
_NULLABLE_NUMBER = {"type": ["number", "null"]}
_COUNT = {"type": "integer", "minimum": 0}
_STRINGS = {"type": "array", "items": _STRING}
_NULL = {"type": "null"}

CREATININE_TREND_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "bundle": _BUNDLE,
        "as_of": _OPTION_PROPERTIES["as_of"],
        "lookback_days": {
            "type": "integer",
            "minimum": 1,
            "maximum": MAX_LOOKBACK_DAYS,
            "default": DEFAULT_LOOKBACK_DAYS,
            "description": "Review results from this many days before as_of (default "
            f"{DEFAULT_LOOKBACK_DAYS}, 1-{MAX_LOOKBACK_DAYS}).",
        },
        "baseline_creatinine": {
            "type": "object",
            "description": "The patient's usual serum creatinine, if known. It replaces the "
            "lowest result in the preceding 7 days as the KDIGO baseline. Without it the answer "
            "is never criteria_not_met.",
            "properties": {
                "value": {"type": "number"},
                "unit": {"type": "string", "enum": ["mg/dL", "umol/L", "µmol/L"]},
            },
            "required": ["value", "unit"],
            "additionalProperties": False,
        },
        "patient_ref": _OPTION_PROPERTIES["patient_ref"],
    },
    "required": ["bundle"],
    "additionalProperties": False,
}

_CITATION = _object(
    {
        "reference": _STRING,
        "doi": _NULLABLE_STRING,
        "pmid": _NULLABLE_STRING,
        "url": _NULLABLE_STRING,
    }
)
_STAGE = {"anyOf": [{"type": "integer", "minimum": 1, "maximum": 3}, _NULL]}
_AKI_STATUS = {
    "type": "string",
    "enum": ["criteria_met", "criteria_not_met", "insufficient_data"],
}
_BASELINE_SOURCE = {"type": "string", "enum": ["caller_supplied", "lowest_in_preceding_7_days"]}
_ASSESSMENT = _object(
    {
        "time": _NULLABLE_STRING,
        "resource_id": _NULLABLE_STRING,
        "value": _NUMBER,
        "unit": _NULLABLE_STRING,
        "value_mg_dl": _NUMBER,
        "status": _AKI_STATUS,
        "stage": _STAGE,
        "stage_is_minimum": {"type": "boolean"},
        "rationale": _STRINGS,
        "reasons": _STRINGS,
        "baseline": {
            "anyOf": [
                _object(
                    {
                        "source": _BASELINE_SOURCE,
                        "value": _NUMBER,
                        "unit": _NULLABLE_STRING,
                        "value_mg_dl": _NUMBER,
                        "time": _NULLABLE_STRING,
                        "resource_id": _NULLABLE_STRING,
                    }
                ),
                _NULL,
            ]
        },
    }
)
_AKI = _object(
    {
        "status": _AKI_STATUS,
        "stage": _STAGE,
        "stage_is_minimum": {"type": "boolean"},
        "summary": _STRING,
        "reasons": _STRINGS,
        "highest": {"anyOf": [_ASSESSMENT, _NULL]},
        "latest": {"anyOf": [_ASSESSMENT, _NULL]},
        "assessments": {"type": "array", "items": _ASSESSMENT},
        "baseline_source": _BASELINE_SOURCE,
        "baseline_note": _STRING,
        "not_assessed": _STRINGS,
        "citation": _CITATION,
    }
)
_OUTPUT_PROPERTIES: dict[str, Any] = {
    "as_of": _STRING,
    "as_of_source": {"type": "string", "enum": ["request", "server_clock"]},
    "patient_id_hash": _STRING,
    "patient_ref_hash": _NULLABLE_STRING,
    "inputs_hash": _STRING,
    "options": _object(
        {
            "lookback_days": {"type": "integer"},
            "baseline_creatinine_supplied": {"type": "boolean"},
        }
    ),
    "kdigo_aki": _AKI,
    "results": {"type": "array", "items": _RESULT},
    "skipped": {"type": "array", "items": _RESULT},
    "skipped_by_reason": {"type": "object", "additionalProperties": _COUNT},
    "counts": _object(
        {
            "results": _COUNT,
            "skipped": _COUNT,
            "outside_period": _COUNT,
        }
    ),
    "data_notes": _STRINGS,
    "limitations": _STRINGS,
    "network_used": {"type": "boolean", "const": False},
    "disclaimer": {"type": "string", "const": MANDATORY_DISCLAIMER},
}
CREATININE_TREND_OUTPUT_SCHEMA: dict[str, Any] = _object(_OUTPUT_PROPERTIES)
HTTP_OUTPUT_SCHEMA: dict[str, Any] = _object({"review_id": _STRING, **_OUTPUT_PROPERTIES})
