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
from medagent.medrec.normalise import _find_amounts, _prepare, parse_frequency, parse_route
from medagent.medrec.schema import MAX_LIST_ENTRIES

ORDER_INTENTS = frozenset(
    {"order", "original-order", "reflex-order", "filler-order", "instance-order"}
)
_KNOWN_INTENTS = ORDER_INTENTS | {"proposal", "plan", "option"}
# FHIR R4 Timing.code (GTSAbbreviation) codes the frequency parser does not read as words.
_GTS_SYSTEM = "http://terminology.hl7.org/CodeSystem/v3-GTSAbbreviation"
# FHIR R4 Timing.code (GTSAbbreviation) codes the frequency parser does not read as words.
_TIMING_CODES = {"AM": "every morning", "PM": "every evening", "WK": "weekly", "MO": "monthly"}
# FHIR R4 Timing.when codes: times of day and meal relations (modifiers of the rate).
_WHEN_TIMES = {
    "HS": "at bedtime",
    "MORN": "in the morning",
    "EVE": "in the evening",
    "NIGHT": "at night",
}
_WHEN_MEALS = {"C": "with meals", "AC": "before meals", "PC": "after meals"}
_PERIOD_UNITS = {"h": "hours", "d": "days", "wk": "weeks"}
# Timing.repeat elements whose meaning the comparison cannot represent.
_UNSUPPORTED_REPEAT = ("dayOfWeek", "timeOfDay", "frequencyMax")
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


def _quantity(quantity: Any) -> tuple[str, str] | None:
    """(value, unit) of a Quantity with a numeric value and a unit or code."""
    if not isinstance(quantity, dict):
        return None
    value = _number(quantity.get("value"))
    unit = quantity.get("unit") or quantity.get("code")
    if value is None or not isinstance(unit, str) or not unit.strip():
        return None
    return value, unit.strip()


def _dose_text(dosage: dict[str, Any]) -> tuple[str | None, bool]:
    """(dose text, unreadable): a doseRange whose bounds use different units is unreadable."""
    rates = dosage.get("doseAndRate")
    first = rates[0] if isinstance(rates, list) and rates and isinstance(rates[0], dict) else {}
    quantity = _quantity(first.get("doseQuantity"))
    if quantity:
        return f"{quantity[0]} {quantity[1]}", False
    dose_range = first.get("doseRange")
    if isinstance(dose_range, dict):
        low, high = _quantity(dose_range.get("low")), _quantity(dose_range.get("high"))
        if low and high and low[1].lower() == high[1].lower():
            return f"{low[0]}-{high[0]} {high[1]}", False
        return None, True
    return None, False


def _code_text(code: Any) -> str | None:
    """A GTSAbbreviation code (BID, TID, AM, ...) or else the concept's readable text."""
    if not isinstance(code, dict):
        return None
    raw_codings = code.get("coding")
    codings: list[Any] = raw_codings if isinstance(raw_codings, list) else []
    for coding in codings:
        if not isinstance(coding, dict) or not isinstance(coding.get("code"), str):
            continue
        value = str(coding["code"]).strip()
        system = coding.get("system")
        if (system == _GTS_SYSTEM or system is None) and value.isalnum() and not value.isdigit():
            return _TIMING_CODES.get(value.upper(), value)
    return concept_name(code)


def _rate_text(repeat: dict[str, Any]) -> tuple[str | None, int | None, bool]:
    """(rate text, administrations per day when exact, unreadable) for Timing.repeat."""
    if any(key in repeat for key in _UNSUPPORTED_REPEAT):
        return None, None, True
    if "frequency" not in repeat and "period" not in repeat:
        return None, None, False
    count = repeat.get("frequency", 1)
    period = repeat.get("period", 1)
    unit = _PERIOD_UNITS.get(str(repeat.get("periodUnit")))
    integers = all(
        isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in (count, period)
    )
    if not integers or unit is None:
        return None, None, True
    max_period = repeat.get("periodMax")
    if max_period is not None:
        if count == 1 and unit == "hours" and isinstance(max_period, int) and max_period > period:
            return f"every {period}-{max_period} hours", None, False
        return None, None, True
    if count == 1:
        per_day = 24 // period if unit == "hours" and 24 % period == 0 else None
        return f"every {period} {unit}", 1 if unit == "days" and period == 1 else per_day, False
    if period == 1 and unit in ("days", "weeks"):
        weekly = unit == "weeks"
        return f"{count} times {'weekly' if weekly else 'daily'}", None if weekly else count, False
    return None, None, True


def _timing_text(dosage: dict[str, Any]) -> tuple[str | None, bool]:
    """(frequency text, unreadable) from Timing.code, Timing.repeat and Timing.repeat.when.

    ``when`` codes only qualify the rate: one time of day is kept for a once-daily
    rate, as many times of day as daily administrations are consistent, and any
    other combination is unreadable rather than simplified.
    """
    timing = dosage.get("timing")
    if not isinstance(timing, dict):
        return None, False
    raw_repeat = timing.get("repeat")
    repeat: dict[str, Any] = raw_repeat if isinstance(raw_repeat, dict) else {}
    code = _code_text(timing.get("code"))
    rate: str | None
    if code:
        parsed = parse_frequency(_prepare(code))[0]
        low, high = parsed.per_day if parsed and parsed.per_day else (None, None)
        exact = low if low is not None and low == high and low.denominator == 1 else None
        rate, per_day, unreadable = code, int(exact) if exact else None, False
    else:
        rate, per_day, unreadable = _rate_text(repeat)
    if unreadable:
        return None, True
    when = [w for w in repeat.get("when", []) if isinstance(w, str)] if repeat else []
    times = sorted({_WHEN_TIMES[w] for w in when if w in _WHEN_TIMES})
    meals = sorted({_WHEN_MEALS[w] for w in when if w in _WHEN_MEALS})
    parts = [rate] if rate else []
    if times:
        if rate is None and len(times) == 1:
            parts.append(times[0])
        elif per_day == 1 and len(times) == 1:
            parts.append(times[0])
        elif per_day is None or per_day != len(times):
            return None, True
    if len(meals) == 1:
        parts.append(meals[0])
    elif meals:
        return None, True
    return " ".join(parts) or None, False


def _entry_fields(resource: dict[str, Any]) -> dict[str, Any]:
    """Map a prepared MedicationStatement/MedicationRequest to normaliser fields."""
    reference = resource.get("medicationReference")
    display = reference.get("display") if isinstance(reference, dict) else None
    name = concept_name(resource.get("medicationCodeableConcept")) or (
        display if isinstance(display, str) and display.strip() else None
    )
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
        fields["unreadable"] = ["dose", "frequency"]
        return fields
    dosage = dosages[0] if dosages else {}
    text = dosage.get("text") if isinstance(dosage.get("text"), str) else None
    unreadable: list[str] = []
    dose, bad_dose = _dose_text(dosage)
    if bad_dose:
        unreadable.append("dose")
        fields["issues"] = ["a dose range with different units was not compared"]
    elif dose is None and text and len(_find_amounts(_prepare(text))[0]) == 1:
        dose = text
    if dose:
        fields["dose"] = dose
    route = concept_name(dosage.get("route"))
    if route:
        fields["route"] = route
    elif text and parse_route(_prepare(text))[0]:
        fields["route"] = text
    timing, bad_timing = _timing_text(dosage)
    if bad_timing:
        unreadable.append("frequency")
        fields.setdefault("issues", []).append(
            "the timing (days of week, times of day or an unsupported rate) was not compared"
        )
    elif timing:
        fields["frequency"] = timing
    elif text:
        fields["frequency"] = text
    prn_in_text = bool(text) and parse_frequency(_prepare(text or ""))[1]
    if (
        dosage.get("asNeededBoolean") is True
        or isinstance(dosage.get("asNeededCodeableConcept"), dict)
        or prn_in_text
    ):
        fields["prn"] = True
    if unreadable:
        fields["unreadable"] = unreadable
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
    for label, selected in (("history medication", history), ("order", orders)):
        if len(selected) > MAX_LIST_ENTRIES:
            raise ToolInputError(
                f"The bundle has {len(selected)} current {label}(s); at most "
                f"{MAX_LIST_ENTRIES} per list can be reconciled in one call."
            )
    return FhirLists(
        history=[_entry_fields(r) for r in _prepare_medication_resources(history, valid)],
        orders=[_entry_fields(r) for r in _prepare_medication_resources(orders, valid)],
        notes=notes,
        patient_id_hash=str(parsed["patient_id_hash"]),
        patient=dict(screening.get("patient", {})),
        clean=clean,
    )
