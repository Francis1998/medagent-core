"""JSON Schemas of the lab trend review (MCP ``review_lab_trends``, HTTP ``POST /labs/trends``).

The input schema is also the validator of the arguments.
"""

from __future__ import annotations

from typing import Any

from medagent.calculators.fhir_schema import _BUNDLE, _OPTION_PROPERTIES, _object
from medagent.calculators.fhir_schema import _EVIDENCE as _RESULT
from medagent.labs.catalogue import ANALYTES, RCV_ANALYTES
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

DEFAULT_LOOKBACK_DAYS = 90
MAX_LOOKBACK_DAYS = 3650
MAX_RESULTS_PER_ANALYTE = 500
ANALYTE_IDS: list[str] = [analyte.id for analyte in ANALYTES]

_STRING = {"type": "string"}
_NULLABLE_STRING = {"type": ["string", "null"]}
_NUMBER = {"type": "number"}
_NULLABLE_NUMBER = {"type": ["number", "null"]}
_COUNT = {"type": "integer", "minimum": 0}
_STRINGS = {"type": "array", "items": _STRING}
_NULL = {"type": "null"}

LAB_TRENDS_INPUT_SCHEMA: dict[str, Any] = {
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
        "analytes": {
            "type": "array",
            "items": {"type": "string", "enum": ANALYTE_IDS},
            "minItems": 1,
            "maxItems": len(ANALYTE_IDS),
            "description": "Analytes to review; default all.",
        },
        "baseline_creatinine": {
            "type": "object",
            "description": "The patient's usual serum creatinine, if known. It replaces the "
            "lowest result in the preceding 7 days as the KDIGO baseline.",
            "properties": {
                "value": {"type": "number"},
                "unit": {"type": "string", "enum": ["mg/dL", "umol/L", "µmol/L"]},
            },
            "required": ["value", "unit"],
            "additionalProperties": False,
        },
        "analytical_cv_percent": {
            "type": "object",
            "description": "Your laboratory's analytical coefficient of variation in percent, "
            "used in the reference change value instead of the published figure.",
            "properties": {
                name: {"type": "number", "minimum": 0, "maximum": 100} for name in RCV_ANALYTES
            },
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
_RCV = _object(
    {
        "status": {"type": "string", "enum": ["exceeds_rcv", "within_rcv", "not_available"]},
        "percent": _NULLABLE_NUMBER,
        "cv_within_percent": _NULLABLE_NUMBER,
        "cv_analytical_percent": _NULLABLE_NUMBER,
        "cv_analytical_source": {
            "anyOf": [{"type": "string", "enum": ["caller_supplied", "citation"]}, _NULL]
        },
        "detail": _STRING,
        "citation": {"anyOf": [_CITATION, _NULL]},
        "source_checked_on": _NULLABLE_STRING,
    }
)
_CHANGE_PROPERTIES: dict[str, Any] = {
    "status": {"type": "string", "enum": ["computed", "insufficient_data"]},
    "from_time": _NULLABLE_STRING,
    "to_time": _NULLABLE_STRING,
    "from_value": _NUMBER,
    "to_value": _NUMBER,
    "unit": _STRING,
    "direction": {
        "anyOf": [{"type": "string", "enum": ["increase", "decrease", "unchanged"]}, _NULL]
    },
    "absolute": _NULLABLE_NUMBER,
    "percent": _NULLABLE_NUMBER,
    "text": _STRING,
}
_SERIES = _object(
    {
        "analyte": {"type": "string", "enum": ANALYTE_IDS},
        "label": _STRING,
        "loinc_codes": _STRINGS,
        "unit": _STRING,
        "result_count": _COUNT,
        "results": {"type": "array", "items": _RESULT},
        "sparkline": _STRING,
        "latest_change": {
            "anyOf": [_object({**_CHANGE_PROPERTIES, "rcv": {"anyOf": [_RCV, _NULL]}}), _NULL]
        },
        "overall_change": {"anyOf": [_object(_CHANGE_PROPERTIES), _NULL]},
        "skipped_count": _COUNT,
        "skipped_by_reason": {"type": "object", "additionalProperties": _COUNT},
        "skipped": {"type": "array", "items": _RESULT},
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
            "analytes": {"type": "array", "items": {"type": "string", "enum": ANALYTE_IDS}},
            "baseline_creatinine_supplied": {"type": "boolean"},
            "analytical_cv_supplied": {
                "type": "array",
                "items": {"type": "string", "enum": list(RCV_ANALYTES)},
            },
        }
    ),
    "series": {"type": "array", "items": _SERIES},
    "kdigo_aki": {"anyOf": [_AKI, _NULL]},
    "counts": _object(
        {
            "results": _COUNT,
            "skipped": _COUNT,
            "other_loinc_readings": _COUNT,
            "observations_without_loinc": _COUNT,
        }
    ),
    "data_notes": _STRINGS,
    "limitations": _STRINGS,
    "network_used": {"type": "boolean", "const": False},
    "disclaimer": {"type": "string", "const": MANDATORY_DISCLAIMER},
}
LAB_TRENDS_OUTPUT_SCHEMA: dict[str, Any] = _object(_OUTPUT_PROPERTIES)
HTTP_OUTPUT_SCHEMA: dict[str, Any] = _object({"review_id": _STRING, **_OUTPUT_PROPERTIES})
