"""Read a reconciliation's history and orders from one patient's FHIR R4 Bundle.

The bundle first goes through the MCP ``parse_fhir_bundle`` tool, which rejects
bundles that mix patients or carry out-of-scope text, hashes the patient id and
derives the de-identified screening context (age, allergies, eGFR). The
medication lists then follow the same conventions as the CDS Hooks services and
``parse_fhir_bundle`` (``_select_medication_resources``):

* history = ``MedicationStatement`` with status ``active`` or ``on-hold``;
  ``intended``, ``completed``, ``stopped``, ``not-taken``, ``entered-in-error``,
  ``unknown`` and a missing status are excluded and counted;
* orders = ``MedicationRequest`` with status ``active``, ``on-hold`` or
  ``draft``, ``doNotPerform`` not true, and an order intent (``order``,
  ``original-order``, ``reflex-order``, ``filler-order``, ``instance-order``);
  ``proposal``, ``plan`` and ``option`` (which authorise nothing) and a missing
  or unrecognised intent are excluded and counted, as are other statuses.

Medications are named only by concept text, a coding display or the reference
display; a code-only medication is kept as an unnamed entry that must be
reviewed by a person. RESEARCH USE ONLY.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from medagent.extraction.fhir_parser import concept_name
from medagent.mcp.tools import (
    TOOLS_BY_NAME,
    ToolInputError,
    _clean_text,
    _is_invalidated,
    _patient_redactor,
    _prepare_medication_resources,
    _require_single_patient,
    _select_medication_resources,
)
from medagent.medrec.normalise import _find_amounts, _prepare, parse_route

ORDER_INTENTS = frozenset(
    {"order", "original-order", "reflex-order", "filler-order", "instance-order"}
)
_KNOWN_INTENTS = ORDER_INTENTS | {"proposal", "plan", "option"}
# FHIR R4 Timing.code (GTSAbbreviation) codes the frequency parser does not read as words.
_TIMING_CODES = {"AM": "every morning", "PM": "every evening", "WK": "weekly", "MO": "monthly"}
# FHIR R4 Timing.when codes that name a time of day.
_WHEN = {
    "HS": "at bedtime",
    "MORN": "in the morning",
    "EVE": "in the evening",
    "NIGHT": "at night",
    "C": "with meals",
    "AC": "before meals",
    "PC": "after meals",
}
_PERIOD_UNITS = {"h": "hours", "d": "days", "wk": "weeks"}
_PAGE_RELATIONS = frozenset({"next", "previous", "prev"})
_UNNAMED_ALLERGIES = "allergy record(s) could not be named"


@dataclass(frozen=True)
class FhirLists:
    """Medication entries and de-identified context read from a bundle."""

    history: list[dict[str, Any]]
    orders: list[dict[str, Any]]
    notes: list[str]
    patient_id_hash: str
    patient: dict[str, Any]
    clean: Callable[[str], str]


def _number(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return format(number.normalize(), "f") if number.is_finite() else None


def _quantity_text(quantity: Any) -> str | None:
    if not isinstance(quantity, dict):
        return None
    value = _number(quantity.get("value"))
    unit = quantity.get("unit") or quantity.get("code")
    if value is None or not isinstance(unit, str) or not unit.strip():
        return None
    return f"{value} {unit}"


def _dose_text(dosage: dict[str, Any]) -> str | None:
    rates = dosage.get("doseAndRate")
    first = rates[0] if isinstance(rates, list) and rates and isinstance(rates[0], dict) else {}
    quantity = _quantity_text(first.get("doseQuantity"))
    if quantity:
        return quantity
    dose_range = first.get("doseRange")
    if isinstance(dose_range, dict):
        low, high = _quantity_text(dose_range.get("low")), _quantity_text(dose_range.get("high"))
        if low and high:
            return f"{low.split()[0]}-{high}"
    return None


def _timing_text(dosage: dict[str, Any]) -> str | None:
    timing = dosage.get("timing")
    if not isinstance(timing, dict):
        return None
    parts: list[str] = []
    code = timing.get("code")
    if isinstance(code, dict):
        raw_codings = code.get("coding")
        codings: list[Any] = raw_codings if isinstance(raw_codings, list) else []
        codes = [c.get("code") for c in codings if isinstance(c, dict)]
        named = next((c for c in codes if isinstance(c, str) and c), None)
        text = concept_name(code)
        if named:
            parts.append(_TIMING_CODES.get(named.upper(), named))
        elif text:
            parts.append(text)
    repeat = timing.get("repeat")
    if isinstance(repeat, dict) and not parts:
        count = repeat.get("frequency", 1)
        # Timing.repeat.frequency is a positiveInt; anything else is not read.
        frequency = str(count) if isinstance(count, int) and not isinstance(count, bool) else None
        period = _number(repeat.get("period") or 1)
        unit = _PERIOD_UNITS.get(str(repeat.get("periodUnit")))
        max_frequency = _number(repeat.get("frequencyMax"))
        max_period = _number(repeat.get("periodMax"))
        if unit and frequency and period and max_frequency is None:
            if frequency == "1" and max_period is None:
                parts.append(f"every {period} {unit}")
            elif frequency == "1" and unit == "hours":
                parts.append(f"every {period}-{max_period} hours")
            elif period == "1" and unit in ("days", "weeks") and max_period is None:
                parts.append(f"{frequency} times {'daily' if unit == 'days' else 'weekly'}")
    if isinstance(repeat, dict) and isinstance(repeat.get("when"), list):
        parts += [_WHEN[w] for w in repeat["when"] if isinstance(w, str) and w in _WHEN]
    return " ".join(parts) or None


def _entry_fields(resource: dict[str, Any]) -> dict[str, Any]:
    """Map a prepared MedicationStatement/MedicationRequest to normaliser fields."""
    name = concept_name(resource.get("medicationCodeableConcept"))
    fields: dict[str, Any] = {
        "name": name or "[unnamed medication]",
        "status": str(resource.get("status") or "active"),
        "named": name is not None,
    }
    instructions = resource.get("dosageInstruction")
    dosages = (
        [d for d in instructions if isinstance(d, dict)] if isinstance(instructions, list) else []
    )
    if len(dosages) > 1:
        fields["issues"] = [
            f"{len(dosages)} dosage instructions (split or tapering regimen): dose and "
            "frequency were not compared"
        ]
        fields["split_regimen"] = True
        return fields
    dosage = dosages[0] if dosages else {}
    text = dosage.get("text") if isinstance(dosage.get("text"), str) else None
    dose = _dose_text(dosage)
    if dose is None and text and len(_find_amounts(_prepare(text))[0]) == 1:
        dose = text
    if dose:
        fields["dose"] = dose
    route = concept_name(dosage.get("route"))
    if route:
        fields["route"] = route
    elif text and parse_route(_prepare(text))[0]:
        fields["route"] = text
    timing = _timing_text(dosage)
    if timing:
        fields["frequency"] = timing
    elif text:
        fields["frequency"] = text
    if dosage.get("asNeededBoolean") is True or isinstance(
        dosage.get("asNeededCodeableConcept"), dict
    ):
        fields["prn"] = True
    return fields


def _is_paginated(bundle: dict[str, Any]) -> bool:
    """True when the bundle links to another page (the parse_fhir_bundle pagination rule)."""
    links = bundle.get("link")
    return isinstance(links, list) and any(
        isinstance(link, dict) and link.get("relation") in _PAGE_RELATIONS for link in links
    )


def read_bundle(bundle: dict[str, Any]) -> FhirLists:
    """Read the history and orders of one patient's bundle.

    Raises:
        ToolInputError: When the bundle is one page of a paginated export, or
            ``parse_fhir_bundle`` rejects it (several patients, out-of-scope text or
            an unexpected structure).
    """
    if _is_paginated(bundle):
        raise ToolInputError(
            "FHIR bundle is paginated: send a complete single-patient export to reconcile; "
            "one page would compare and screen partial medication lists."
        )
    parsed = TOOLS_BY_NAME["parse_fhir_bundle"].handler({"bundle": bundle}).structured
    raw = bundle.get("entry")
    entries = [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []
    patient = _require_single_patient(entries)
    valid = [e for e in entries if not _is_invalidated(e.get("resource", {}))]
    of_type = {
        kind: [e for e in valid if e.get("resource", {}).get("resourceType") == kind]
        for kind in ("MedicationStatement", "MedicationRequest")
    }
    history, notes = _select_medication_resources(
        of_type["MedicationStatement"], include_proposed=False
    )
    requests, request_notes = _select_medication_resources(
        of_type["MedicationRequest"], include_proposed=True
    )
    notes += [note for note in request_notes if note.startswith("excluded ")]
    orders: list[dict[str, Any]] = []
    intents: Counter[str] = Counter()
    for entry in requests:
        intent = entry.get("resource", {}).get("intent")
        label = intent if isinstance(intent, str) and intent in _KNOWN_INTENTS else None
        if label in ORDER_INTENTS:
            orders.append(entry)
        else:
            intents[label or ("missing" if not intent else "unrecognized")] += 1
    notes += [
        f"excluded MedicationRequest intent {name}: {n}" for name, n in sorted(intents.items())
    ]
    drafts = sum(1 for e in orders if e.get("resource", {}).get("status") == "draft")
    if drafts:
        notes.append(f"included {drafts} draft MedicationRequest order(s) as proposed orders")
    redact = _patient_redactor(patient)

    def clean(text: str) -> str:
        return _clean_text(redact(text))

    notes += [
        issue for issue in parsed.get("screening_input_issues", []) if _UNNAMED_ALLERGIES in issue
    ]
    screening = parsed.get("screening_input", {})
    return FhirLists(
        history=[_entry_fields(r) for r in _prepare_medication_resources(history, valid)],
        orders=[_entry_fields(r) for r in _prepare_medication_resources(orders, valid)],
        notes=notes,
        patient_id_hash=str(parsed["patient_id_hash"]),
        patient=dict(screening.get("patient", {})),
        clean=clean,
    )
