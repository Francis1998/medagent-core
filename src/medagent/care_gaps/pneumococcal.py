"""Pneumococcal vaccination status for adults aged 50 or older.

Follows the CDC adult immunization schedule notes ("Pneumococcal vaccination", age 50 years
or older): https://www.cdc.gov/vaccines/hcp/imz-schedules/adult-notes.html. When the outcome
depends on a product or date that is not recorded, the status is ``missing_data``.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal, NamedTuple

PneumococcalStatus = Literal["due", "not_yet_due", "up_to_date", "missing_data"]

_CVX_PRODUCTS = {
    "33": "PPSV23",
    "100": "PCV7",
    "133": "PCV13",
    "215": "PCV15",
    "216": "PCV20",
    "327": "PCV21",
}
# Unspecified formulation (two codes), and PCV10, which the CDC adult notes do not cover.
_CVX_OTHER = frozenset({"109", "152", "177"})
_CVX_SYSTEMS = ("cvx", "2.16.840.1.113883.12.292")

_PNEUMOCOCCAL = re.compile(
    r"pneumococ|\bpcv[\s-]?\d|\bpp?s?v[\s-]?23|prevnar|pneumovax|vaxneuvance|capvaxive"
)
_LABEL_PRODUCTS = {
    **{
        f"PCV{n}": re.compile(rf"\b(?:pcv|prevnar)[\s-]*{n}\b|\b{n}[\s-]*val(?:ent)?\b")
        for n in (7, 13, 15, 20, 21)
    },
    "PPSV23": re.compile(r"\bpp?s?v[\s-]*23\b|\b23[\s-]*val(?:ent)?\b|pneumovax"),
}
_LABEL_BRANDS = {"vaxneuvance": "PCV15", "capvaxive": "PCV21"}

_ANY_PCV = "Give 1 dose of PCV15, PCV20 or PCV21"
_PCV20_OR_21 = "Give 1 dose of PCV20 or PCV21"


class Dose(NamedTuple):
    """One recorded pneumococcal dose; ``earliest`` and ``latest`` bound its date."""

    reference: str
    product: str | None
    recorded_date: str | None
    earliest: date | None
    latest: date | None


class PneumococcalAssessment(NamedTuple):
    """Outcome for one patient."""

    status: PneumococcalStatus
    rationale: str
    action: str | None
    next_due: date | None


def read_doses(immunizations: Sequence[tuple[str, dict[str, Any]]], *, as_of: date) -> list[Dose]:
    """Return the pneumococcal doses given by ``as_of``, in the order they are recorded."""
    doses: list[Dose] = []
    for reference, immunization in immunizations:
        is_pneumococcal, product = _product(immunization.get("vaccineCode"))
        if not is_pneumococcal:
            continue
        raw = immunization.get("occurrenceDateTime")
        bounds = date_bounds(raw)
        if bounds is None:
            doses.append(Dose(reference, product, None, None, None))
        elif bounds[0] <= as_of:
            recorded = str(raw).strip()[:10]
            doses.append(Dose(reference, product, recorded, bounds[0], min(bounds[1], as_of)))
    return doses


def assess(doses: Sequence[Dose], *, birth_date: Any, as_of: date) -> PneumococcalAssessment:
    """Apply the CDC notes to the recorded doses of an adult aged 50 or older."""
    by_product: dict[str | None, list[Dose]] = {}
    for dose in doses:
        by_product.setdefault(dose.product, []).append(dose)
    pcv13, pcv15, ppsv23 = (by_product.get(name, []) for name in ("PCV13", "PCV15", "PPSV23"))

    for name in ("PCV20", "PCV21"):
        if name in by_product:
            return PneumococcalAssessment(
                "up_to_date",
                f"{name} recorded. No further pneumococcal dose is needed.",
                None,
                None,
            )
    if pcv15 and ppsv23:
        return _pcv15_with_ppsv23(pcv15, ppsv23)
    if None in by_product:
        return PneumococcalAssessment(
            "missing_data",
            "A pneumococcal vaccine is recorded, but its product is unspecified or not covered by "
            "the CDC adult schedule, so the next step is unknown.",
            f"Identify the product. If it cannot be identified: {_ANY_PCV}.",
            None,
        )
    if pcv15:
        action = "Give 1 dose of PPSV23 (PCV20 or PCV21 if PPSV23 is not available)"
        return _after_interval("PCV15 without PPSV23", pcv15, 1, action, as_of)
    if pcv13 and ppsv23:
        return _pcv13_with_ppsv23(pcv13, ppsv23, birth_date, as_of)
    if pcv13:
        return _after_interval("PCV13 without PPSV23", pcv13, 1, _PCV20_OR_21, as_of)
    if ppsv23:
        return _after_interval(
            "PPSV23 without a conjugate vaccine (PCV13, PCV15, PCV20 or PCV21)",
            ppsv23,
            1,
            _ANY_PCV,
            as_of,
        )
    recorded = (
        "Only PCV7 recorded, which does not count toward the adult schedule."
        if doses
        else "No adult pneumococcal vaccine (PCV20/PCV21/PCV15) recorded for age >= 50."
    )
    return PneumococcalAssessment(
        "due", recorded, f"{_ANY_PCV}. After PCV15, give PPSV23 at least 1 year later.", None
    )


def _pcv15_with_ppsv23(pcv15: Sequence[Dose], ppsv23: Sequence[Dose]) -> PneumococcalAssessment:
    pairs = [(conjugate, poly) for conjugate in pcv15 for poly in ppsv23]
    if any(_before(poly, conjugate) or _year_after(conjugate, poly) for conjugate, poly in pairs):
        return PneumococcalAssessment(
            "up_to_date", "PCV15 and PPSV23 recorded; the series is complete.", None, None
        )
    if all(dose.earliest == dose.latest and dose.earliest for dose in (*pcv15, *ppsv23)):
        rationale = (
            "PPSV23 was given less than 1 year after PCV15. The schedule allows that, from "
            "8 weeks, only with an immunocompromising condition, a cochlear implant or a "
            "cerebrospinal fluid leak, which this check does not read."
        )
    else:
        rationale = (
            "PCV15 and PPSV23 are recorded, but without a full date for each dose the interval "
            "between them cannot be checked."
        )
    return PneumococcalAssessment(
        "missing_data", rationale, "Check whether the PPSV23 dose completes the series.", None
    )


def _pcv13_with_ppsv23(
    pcv13: Sequence[Dose], ppsv23: Sequence[Dose], birth_date: Any, as_of: date
) -> PneumococcalAssessment:
    at_65 = [_given_at_65(dose, birth_date, as_of) for dose in ppsv23]
    if True in at_65:
        return PneumococcalAssessment(
            "up_to_date",
            "PCV13 and PPSV23 at age 65 or older recorded. One dose of PCV20 or PCV21, at least "
            "5 years after the last pneumococcal dose, is optional: the schedule leaves it to "
            "shared clinical decision-making.",
            None,
            None,
        )
    if None in at_65:
        return PneumococcalAssessment(
            "missing_data",
            "PCV13 and PPSV23 recorded, but the dates do not show whether PPSV23 was given at age "
            "65 or older, which decides whether PCV20 or PCV21 is recommended or optional.",
            "Find the date of the PPSV23 dose.",
            None,
        )
    return _after_interval(
        "PCV13, and PPSV23 before age 65,", [*pcv13, *ppsv23], 5, _PCV20_OR_21, as_of
    )


def _after_interval(
    received: str, doses: Sequence[Dose], years: int, action: str, as_of: date
) -> PneumococcalAssessment:
    """Return whether a further dose is due ``years`` after the last of ``doses``."""
    interval = f"at least {years} year{'s' if years > 1 else ''} after the last dose"
    needed = f"{received} recorded. {action} {interval}"
    earliest = [dose.earliest for dose in doses if dose.earliest is not None]
    latest = [dose.latest for dose in doses if dose.latest is not None]
    if len(latest) == len(doses):
        due_from, due_by = _add_years(max(earliest), years), _add_years(max(latest), years)
        if as_of >= due_by:
            return PneumococcalAssessment("due", f"{needed}.", f"{action}.", due_by)
        if as_of < due_from:
            return PneumococcalAssessment(
                "not_yet_due",
                f"{needed}: not before {due_by.isoformat()}.",
                f"{action} on or after {due_by.isoformat()}.",
                due_by,
            )
    return PneumococcalAssessment(
        "missing_data",
        f"{needed}. The date of the last dose is missing or incomplete, so the interval cannot be "
        "checked.",
        f"Find the date of the last dose. {action} {interval}.",
        None,
    )


def _before(first: Dose, second: Dose) -> bool:
    return (
        first.latest is not None and second.earliest is not None and first.latest < second.earliest
    )


def _year_after(first: Dose, second: Dose) -> bool:
    return (
        first.latest is not None
        and second.earliest is not None
        and second.earliest >= _add_years(first.latest, 1)
    )


def _given_at_65(dose: Dose, birth_date: Any, as_of: date) -> bool | None:
    """Return whether the dose was given at age 65 or older, or None if the dates cannot tell."""
    born = date_bounds(birth_date)
    if born is None:
        return None
    if dose.earliest is not None and dose.earliest >= _add_years(born[1], 65):
        return True
    if (dose.latest or as_of) < _add_years(born[0], 65):
        return False
    return None


def _product(concept: Any) -> tuple[bool, str | None]:
    """Return whether a vaccineCode is pneumococcal, and its product if exactly one is named."""
    if not isinstance(concept, dict):
        return False, None
    raw_codings = concept.get("coding")
    codings = (
        [c for c in raw_codings if isinstance(c, dict)] if isinstance(raw_codings, list) else []
    )
    codes = {str(c.get("code")).strip() for c in codings if _is_cvx(c.get("system"))}
    coded = {_CVX_PRODUCTS[code] for code in codes & _CVX_PRODUCTS.keys()}
    if coded:
        return True, coded.pop() if len(coded) == 1 else None

    labels = (concept.get("text"), *(c.get("display") for c in codings))
    text = "; ".join(label.lower() for label in labels if isinstance(label, str))
    if not _PNEUMOCOCCAL.search(text):
        return bool(codes & _CVX_OTHER), None
    named = {name for name, pattern in _LABEL_PRODUCTS.items() if pattern.search(text)}
    named |= {product for brand, product in _LABEL_BRANDS.items() if brand in text}
    if not named and "polysaccharide" in text and "conjugate" not in text:
        named = {"PPSV23"}
    return True, named.pop() if len(named) == 1 else None


def _is_cvx(system: Any) -> bool:
    if system is None:
        return True
    return isinstance(system, str) and any(name in system.lower() for name in _CVX_SYSTEMS)


def date_bounds(raw: Any) -> tuple[date, date] | None:
    """Return the first and last day a FHIR date (``YYYY``, ``YYYY-MM`` or longer) can mean."""
    if not isinstance(raw, str):
        return None
    try:
        parts = [int(part) for part in raw.strip()[:10].split("-")]
        if len(parts) >= 3:
            return date(*parts[:3]), date(*parts[:3])
        if len(parts) == 2:
            year, month = parts
            return date(year, month, 1), date(year, month, monthrange(year, month)[1])
        return date(parts[0], 1, 1), date(parts[0], 12, 31)
    except (ValueError, OverflowError):
        return None


def _add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return date(day.year + years, 3, 1)
