"""JSON Schemas and constants for research-only medication reconciliation.

The schemas are the single source of truth for argument validation
(``medagent.mcp.schema.validate``), the MCP ``inputSchema``/``outputSchema`` of
``reconcile_medications`` and the OpenAPI body of ``POST
/medication-reconciliation``. This module imports nothing from ``medagent.mcp``
so the MCP tool registry can import it. RESEARCH USE ONLY.
"""

from __future__ import annotations

from typing import Any

from medagent.models import Severity
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER

MAX_LIST_ENTRIES = 100
MAX_DECISIONS = 1000
MAX_BUNDLE_ENTRIES = 5000

OMISSION = "omission"
NEW_MEDICATION = "new_medication"
DOSE_CHANGE = "dose_change"
FREQUENCY_CHANGE = "frequency_change"
ROUTE_CHANGE = "route_change"
FORMULATION_CHANGE = "formulation_change"
THERAPEUTIC_DUPLICATION = "therapeutic_duplication"
THERAPEUTIC_SUBSTITUTION = "therapeutic_substitution"
UNVERIFIABLE = "unverifiable"
DISCREPANCY_TYPES: tuple[str, ...] = (
    OMISSION,
    NEW_MEDICATION,
    DOSE_CHANGE,
    FREQUENCY_CHANGE,
    ROUTE_CHANGE,
    FORMULATION_CHANGE,
    THERAPEUTIC_DUPLICATION,
    THERAPEUTIC_SUBSTITUTION,
    UNVERIFIABLE,
)

UNRESOLVED = "unresolved"
INTENTIONAL = "intentional"
UNINTENTIONAL = "unintentional"
NEEDS_CLARIFICATION = "needs_clarification"
DECISIONS: tuple[str, ...] = (INTENTIONAL, UNINTENTIONAL, NEEDS_CLARIFICATION)
DISCREPANCY_STATUSES: tuple[str, ...] = (UNRESOLVED, *DECISIONS)
ACTIONS: tuple[str, ...] = ("resume", "adjust", "stop")
TRANSITIONS: tuple[str, ...] = ("admission", "transfer", "discharge")
RECONCILIATION_STATUSES: tuple[str, ...] = ("incomplete", "complete")
SEVERITIES: tuple[str, ...] = tuple(severity.value for severity in Severity)
DISCREPANCY_ID_PATTERN = r"^dsc-[0-9a-f]{16}$"

_NON_BLANK = r"\S"
_STRING: dict[str, Any] = {"type": "string"}
_NULLABLE_STRING: dict[str, Any] = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_STRINGS: dict[str, Any] = {"type": "array", "items": {"type": "string"}}

ENTRY_INPUT_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {
            "type": "string",
            "minLength": 1,
            "maxLength": 300,
            "pattern": _NON_BLANK,
            "description": "Medication with optional strength, route and frequency, e.g. "
            "'metoprolol tartrate 25 mg PO BID'.",
        },
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1, "maxLength": 200, "pattern": _NON_BLANK},
                "dose": {"type": "string", "maxLength": 100, "description": "e.g. '1 tablet'."},
                "strength": {"type": "string", "maxLength": 100, "description": "e.g. '25 mg'."},
                "route": {"type": "string", "maxLength": 100, "description": "e.g. 'PO'."},
                "frequency": {"type": "string", "maxLength": 100, "description": "e.g. 'BID'."},
                "form": {"type": "string", "maxLength": 100, "description": "e.g. 'tablet'."},
                "prn": {"type": "boolean", "description": "Taken as needed."},
                "status": {
                    "type": "string",
                    "enum": ["active", "on-hold"],
                    "description": "on-hold: temporarily not taken (history) or held (order).",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    ]
}

# Same shape as the screen_medications patient context (kept in sync by a test).
PATIENT_CONTEXT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Optional de-identified patient context. Checks whose inputs are missing are "
        "reported in checks_skipped. Direct identifiers are not accepted."
    ),
    "properties": {
        "age": {"type": "integer", "minimum": 0, "maximum": 150},
        "pregnant": {"type": "boolean"},
        "breastfeeding": {"type": "boolean"},
        "egfr": {
            "type": "number",
            "minimum": 0,
            "maximum": 250,
            "description": "Estimated GFR in mL/min/1.73m².",
        },
        "hepatic_function": {
            "type": "string",
            "enum": ["normal", "mild", "moderate", "severe"],
            "description": "Child-Pugh class: mild = A, moderate = B, severe = C.",
        },
        "allergies": {
            "type": "array",
            "maxItems": 50,
            "items": {"type": "string", "minLength": 1, "maxLength": 200, "pattern": _NON_BLANK},
        },
    },
    "additionalProperties": False,
}

DECISION_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "discrepancy_id": {"type": "string", "pattern": DISCREPANCY_ID_PATTERN},
        "decision": {"type": "string", "enum": list(DECISIONS)},
        "reason": {
            "type": "string",
            "maxLength": 500,
            "description": "Required for intentional: why the change is intended.",
        },
        "action": {
            "type": "string",
            "enum": list(ACTIONS),
            "description": "Required for unintentional (and only then): resume, adjust or stop.",
        },
        "clinician_ref": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "Who decided; HMAC-SHA256 hashed and never echoed.",
        },
    },
    "required": ["discrepancy_id", "decision"],
    "additionalProperties": False,
}

RECONCILE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Either history + orders (plain JSON lists) or a FHIR R4 bundle "
        "(MedicationStatement = history, MedicationRequest = orders)."
    ),
    "properties": {
        "history": {
            "type": "array",
            "maxItems": MAX_LIST_ENTRIES,
            "items": ENTRY_INPUT_SCHEMA,
            "description": "Pre-admission (best possible) medication history.",
        },
        "orders": {
            "type": "array",
            "maxItems": MAX_LIST_ENTRIES,
            "items": ENTRY_INPUT_SCHEMA,
            "description": "Admission, transfer or discharge medication orders.",
        },
        "bundle": {
            "type": "object",
            "description": "FHIR R4 Bundle with one patient's resources.",
            "properties": {
                "resourceType": {"type": "string", "const": "Bundle"},
                "entry": {
                    "type": "array",
                    "maxItems": MAX_BUNDLE_ENTRIES,
                    "items": {"type": "object", "properties": {"resource": {"type": "object"}}},
                },
            },
            "required": ["resourceType"],
        },
        "transition": {"type": "string", "enum": list(TRANSITIONS), "default": "admission"},
        "decisions": {
            "type": "array",
            "maxItems": MAX_DECISIONS,
            "items": DECISION_INPUT_SCHEMA,
            "description": "Clinician decisions from an earlier call, by discrepancy_id.",
        },
        "patient": PATIENT_CONTEXT_SCHEMA,
        "patient_ref": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "Optional caller reference; HMAC-SHA256 hashed and never echoed.",
        },
        "safety_screen": {
            "type": "boolean",
            "default": True,
            "description": "Screen the proposed reconciled list with screen_medications.",
        },
        "include_interactions": {
            "type": "boolean",
            "default": True,
            "description": "Include the offline drug-interaction rules in the safety screen.",
        },
    },
    "additionalProperties": False,
}

_AMOUNT_OUTPUT: dict[str, Any] = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                "text": _STRING,
                "values": {"type": "array", "items": {"type": "number"}},
                "unit": _STRING,
                "dimension": _STRING,
                "basis": _STRING,
            },
            "required": ["text", "values", "unit", "dimension"],
            "additionalProperties": False,
        },
        {"type": "null"},
    ]
}
_NULLABLE_NUMBER: dict[str, Any] = {"anyOf": [{"type": "number"}, {"type": "null"}]}

ENTRY_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "entry_id": {"type": "string", "pattern": r"^[HO][0-9]+$"},
        "list": {"type": "string", "enum": ["history", "orders"]},
        "source": {
            "type": "string",
            "enum": ["json", "MedicationStatement", "MedicationRequest"],
        },
        "text": _STRING,
        "ingredient": _STRING,
        "ingredients": _STRINGS,
        "formulation": {
            "type": "object",
            "properties": {
                "salt": _NULLABLE_STRING,
                "release": _NULLABLE_STRING,
                "form": _NULLABLE_STRING,
            },
            "required": ["salt", "release", "form"],
            "additionalProperties": False,
        },
        "strength": _AMOUNT_OUTPUT,
        "dose": _AMOUNT_OUTPUT,
        "route": _NULLABLE_STRING,
        "frequency": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "label": _STRING,
                        "per_day_min": _NULLABLE_NUMBER,
                        "per_day_max": _NULLABLE_NUMBER,
                        "timing": _NULLABLE_STRING,
                    },
                    "required": ["label", "per_day_min", "per_day_max", "timing"],
                    "additionalProperties": False,
                },
                {"type": "null"},
            ]
        },
        "prn": {"type": "boolean"},
        "status": {"type": "string", "enum": ["active", "on-hold", "draft"]},
        "classes": _STRINGS,
        "high_alert": {"type": "boolean"},
        "issues": _STRINGS,
        "unreadable": {
            "type": "array",
            "items": {"type": "string", "enum": ["dose", "frequency", "route"]},
            "description": "Attributes that were given but could not be read.",
        },
    },
    "required": [
        "entry_id",
        "list",
        "source",
        "text",
        "ingredient",
        "ingredients",
        "formulation",
        "strength",
        "dose",
        "route",
        "frequency",
        "prn",
        "status",
        "classes",
        "high_alert",
        "issues",
        "unreadable",
    ],
    "additionalProperties": False,
}

DECISION_OUTPUT_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "enum": list(DECISIONS)},
                "reason": _NULLABLE_STRING,
                "action": {"anyOf": [{"type": "string", "enum": list(ACTIONS)}, {"type": "null"}]},
                "clinician_ref_hash": _NULLABLE_STRING,
            },
            "required": ["decision", "reason", "action", "clinician_ref_hash"],
            "additionalProperties": False,
        },
        {"type": "null"},
    ]
}

DISCREPANCY_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "pattern": DISCREPANCY_ID_PATTERN},
        "type": {"type": "string", "enum": list(DISCREPANCY_TYPES)},
        "severity_hint": {"type": "string", "enum": list(SEVERITIES)},
        "status": {"type": "string", "enum": list(DISCREPANCY_STATUSES)},
        "entries": {"type": "array", "items": {"type": "string"}},
        "ingredient": _STRING,
        "explanation": _STRING,
        "details": {"type": "object"},
        "decision": DECISION_OUTPUT_SCHEMA,
    },
    "required": [
        "id",
        "type",
        "severity_hint",
        "status",
        "entries",
        "ingredient",
        "explanation",
        "details",
        "decision",
    ],
    "additionalProperties": False,
}

_COUNTS = {"type": "integer", "minimum": 0}

RECONCILE_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "transition": {"type": "string", "enum": list(TRANSITIONS)},
        "input_format": {"type": "string", "enum": ["json", "fhir"]},
        "status": {"type": "string", "enum": list(RECONCILIATION_STATUSES)},
        "inputs_hash": {"type": "string", "minLength": 64, "maxLength": 64},
        "patient_id_hash": _NULLABLE_STRING,
        "patient_ref_hash": _NULLABLE_STRING,
        "history": {"type": "array", "items": ENTRY_OUTPUT_SCHEMA},
        "orders": {"type": "array", "items": ENTRY_OUTPUT_SCHEMA},
        "matched": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "history": _STRING,
                    "orders": _STRING,
                    "ingredient": _STRING,
                    "changes": _STRINGS,
                },
                "required": ["history", "orders", "ingredient", "changes"],
                "additionalProperties": False,
            },
        },
        "discrepancy_count": _COUNTS,
        "unresolved_count": _COUNTS,
        "counts_by_type": {
            "type": "object",
            "properties": dict.fromkeys(DISCREPANCY_TYPES, _COUNTS),
            "required": list(DISCREPANCY_TYPES),
            "additionalProperties": False,
        },
        "counts_by_status": {
            "type": "object",
            "properties": dict.fromkeys(DISCREPANCY_STATUSES, _COUNTS),
            "required": list(DISCREPANCY_STATUSES),
            "additionalProperties": False,
        },
        "discrepancies": {"type": "array", "items": DISCREPANCY_OUTPUT_SCHEMA},
        "unmatched_decisions": {
            "type": "array",
            "items": {"type": "string", "pattern": DISCREPANCY_ID_PATTERN},
        },
        "proposed_list": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "entry_id": _STRING,
                    "ingredient": _STRING,
                    "basis": _STRING,
                },
                "required": ["entry_id", "ingredient", "basis"],
                "additionalProperties": False,
            },
        },
        "safety_screen": {"anyOf": [{"type": "object"}, {"type": "null"}]},
        "alternative_screen": {
            "anyOf": [{"type": "object"}, {"type": "null"}],
            "description": "Screen of the proposed list with every undecided substitution "
            "reverted to the history medication.",
        },
        "finding_count": {"anyOf": [_COUNTS, {"type": "null"}]},
        "highest_severity": {
            "anyOf": [{"type": "string", "enum": list(SEVERITIES)}, {"type": "null"}]
        },
        "escalation_recommended": {"type": "boolean"},
        "notes": _STRINGS,
        "network_used": {"type": "boolean", "const": False},
        "coverage_note": _STRING,
        "disclaimer": {"type": "string", "const": MANDATORY_DISCLAIMER},
    },
    "required": [
        "transition",
        "input_format",
        "status",
        "inputs_hash",
        "patient_id_hash",
        "patient_ref_hash",
        "history",
        "orders",
        "matched",
        "discrepancy_count",
        "unresolved_count",
        "counts_by_type",
        "counts_by_status",
        "discrepancies",
        "unmatched_decisions",
        "proposed_list",
        "safety_screen",
        "alternative_screen",
        "finding_count",
        "highest_severity",
        "escalation_recommended",
        "notes",
        "network_used",
        "coverage_note",
        "disclaimer",
    ],
    "additionalProperties": False,
}

# HTTP responses add the server-generated reconciliation id.
HTTP_OUTPUT_SCHEMA: dict[str, Any] = {
    **RECONCILE_OUTPUT_SCHEMA,
    "properties": {
        "reconciliation_id": {"type": "string", "minLength": 36, "maxLength": 36},
        **RECONCILE_OUTPUT_SCHEMA["properties"],
    },
    "required": ["reconciliation_id", *RECONCILE_OUTPUT_SCHEMA["required"]],
}
