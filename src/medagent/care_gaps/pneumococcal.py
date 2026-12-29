"""Pneumococcal vaccination status for adults aged 50 or older.

Follows the CDC adult immunization schedule notes ("Pneumococcal vaccination", age 50 years
or older): https://www.cdc.gov/vaccines/hcp/imz-schedules/adult-notes.html. When the outcome
depends on a product, a date or a dose that is not certain, the status is ``missing_data``.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal, NamedTuple

from medagent.care_gaps.labels import names_completed_test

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
# Wordings that leave open whether the dose was given: anywhere in the label, in the part that names
# the vaccine, or before the name in that part. "No adverse reaction" is not one of them.
_NOT_GIVEN = re.compile(
    r"\b(?:declin|refus|defer|contraindicat)|[:?=-] ?(?:no|none|never)(?=$|[;,.])"
    r"|(?:\bnot|\bnever|n't) (?:\w+ ){0,2}(?:given|done|administered|receiv|taken|indicated|needed)"
)
_PENDING = re.compile(
    r"\b(?:(?:over)?due(?! to)|needs?|recommend\w*|eligib\w*|ordered|scheduled|planned|offered)\b"
)
_DENIED_BEFORE = re.compile(r"\b(?:no|not|never|without|den(?:y|ied|ies)|allerg\w*)\b")

_ANY_PCV = "Give 1 dose of PCV15, PCV20 or PCV21"
_PCV20_OR_21 = "Give 1 dose of PCV20 or PCV21"


class Dose(NamedTuple):
    """One recorded pneumococcal dose; ``earliest`` and ``latest`` bound its date.

    ``certain`` is false when the dose may not have been given by the evaluation date.
    """

    reference: str
    product: str | None
    recorded_date: str | None
    earliest: date | None
    latest: date | None
    certain: bool


class PneumococcalAssessment(NamedTuple):
    """Outcome for one patient; the next dose is due on a day from ``due_from`` to ``due_by``."""

    status: PneumococcalStatus
    rationale: str
    action: str | None
    due_from: date | None = None
    due_by: date | None = None

    @property
    def next_due(self) -> date | None:
        """The first day on which the next dose is due, if it is certain."""
        return self.due_from if self.due_from == self.due_by else None


def read_doses(immunizations: Sequence[tuple[str, dict[str, Any]]], *, as_of: date) -> list[Dose]:
    """Return the doses given, or possibly given, by ``as_of``, in the order they are recorded."""
    doses: list[Dose] = []
    for reference, immunization in immunizations:
        vaccine = _vaccine(immunization.get("vaccineCode"))
        if vaccine is None:
            continue
        product, certain = vaccine
        raw = immunization.get("occurrenceDateTime")
        bounds = date_bounds(raw)
        if bounds is None:
            # A date that cannot be read may lie after ``as_of``.
            doses.append(Dose(reference, product, None, None, None, certain and raw is None))
        elif bounds[0] <= as_of:
            recorded = str(raw).strip()[:10]
            certain = certain and bounds[1] <= as_of
            doses.append(
                Dose(reference, product, recorded, bounds[0], min(bounds[1], as_of), certain)
            )
    return doses


def assess(doses: Sequence[Dose], *, birth_date: Any, as_of: date) -> PneumococcalAssessment:
    """Apply the CDC notes to the recorded doses of an adult aged 50 or older.

    Doses that may not have been given yet must not change the result; if they do, the status is
    ``missing_data``. Comparing "none given" with "all given" is enough: a further dose never undoes
    a completed series and never brings the next dose forward.
    """
    given = [dose for dose in doses if dose.certain]
    result = _assess(given, birth_date, as_of)
    if len(given) < len(doses) and result.status != "up_to_date":
        including = _assess(doses, birth_date, as_of)
        same = (result.status, result.action) == (including.status, including.action)
        if not same or result.status == "missing_data":
            return _uncertain(doses, (result, including), as_of)
        result = result._replace(due_by=including.due_by)
    if result.due_from is None or result.due_by is None:
        return result
    timing = ""
    if result.next_due is None:
        timing = (
            " A dose date is missing, incomplete or doubtful, so the exact due date is unknown: it "
            f"is between {result.due_from.isoformat()} and {result.due_by.isoformat()}."
        )
    elif result.status == "not_yet_due":
        timing = f" Not before {result.next_due.isoformat()}."
    return result._replace(rationale=result.rationale + timing)


def _uncertain(
    doses: Sequence[Dose], outcomes: Sequence[PneumococcalAssessment], as_of: date
) -> PneumococcalAssessment:
    uncertain = ", ".join(dose.reference for dose in doses if not dose.certain)
    actions = [f"Check whether and when the dose was given: {uncertain}."]
    actions += [o.action for o in outcomes if o.status == "missing_data" and o.action]
    return PneumococcalAssessment(
        "missing_data",
        f"The record does not show whether every dose was given by {as_of.isoformat()}: a date is "
        "incomplete, or a label suggests that the dose was not given. The result depends on it.",
        " ".join(dict.fromkeys(actions)),
    )


def _assess(doses: Sequence[Dose], birth_date: Any, as_of: date) -> PneumococcalAssessment:
    by_product: dict[str | None, list[Dose]] = {}
    for dose in doses:
        by_product.setdefault(dose.product, []).append(dose)
    pcv13, pcv15, ppsv23 = (by_product.get(name, []) for name in ("PCV13", "PCV15", "PPSV23"))

    # Completed series first: no other dose, whatever its product, can undo them.
    for name in ("PCV20", "PCV21"):
        if name in by_product:
            return PneumococcalAssessment(
                "up_to_date",
                f"{name} recorded. No further pneumococcal dose is needed.",
                None,
            )
    if pcv15 and ppsv23 and _pcv15_series_complete(pcv15, ppsv23, as_of):
        return PneumococcalAssessment(
            "up_to_date", "PCV15 and PPSV23 recorded; the series is complete.", None
        )
    at_65 = [_given_at_65(dose, birth_date, as_of) for dose in ppsv23]
    if pcv13 and True in at_65:
        optional = (
            " One dose of PCV20 or PCV21, at least 5 years after the last pneumococcal dose, is "
            "optional: the schedule leaves it to shared clinical decision-making."
        )
        return PneumococcalAssessment(
            "up_to_date",
            "PCV13 and PPSV23 at age 65 or older recorded." + ("" if pcv15 else optional),
            None,
        )

    if None in by_product:
        return PneumococcalAssessment(
            "missing_data",
            "A pneumococcal vaccine is recorded, but its product is unspecified or not covered by "
            "the CDC adult schedule, so the next step is unknown.",
            "Identify the product that was given.",
        )
    if pcv15 and ppsv23:
        return _pcv15_with_ppsv23(pcv15, ppsv23)
    if pcv15:
        action = "Give 1 dose of PPSV23 (PCV20 or PCV21 if PPSV23 is not available)"
        return _after_interval("PCV15 without PPSV23", [*pcv13, *pcv15], 1, action, as_of)
    if pcv13 and None in at_65:
        return _age_at_ppsv23_unknown(ppsv23, birth_date)
    if pcv13 and ppsv23:
        received = "PCV13, and PPSV23 before age 65,"
        return _after_interval(received, [*pcv13, *ppsv23], 5, _PCV20_OR_21, as_of)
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
        "due", recorded, f"{_ANY_PCV}. After PCV15, give PPSV23 at least 1 year later."
    )


def _pcv15_series_complete(pcv15: Sequence[Dose], ppsv23: Sequence[Dose], as_of: date) -> bool:
    """Return whether a PPSV23 dose surely came before a PCV15 dose, or 1 year or more after one."""
    ppsv23_before = min(dose.latest or as_of for dose in ppsv23) < max(
        dose.earliest or date.min for dose in pcv15
    )
    one_year_on = _add_years(min(dose.latest or as_of for dose in pcv15), 1)
    return ppsv23_before or max(dose.earliest or date.min for dose in ppsv23) >= one_year_on


def _pcv15_with_ppsv23(pcv15: Sequence[Dose], ppsv23: Sequence[Dose]) -> PneumococcalAssessment:
    if all(_exact(dose) for dose in (*pcv15, *ppsv23)):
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
        "missing_data", rationale, "Check whether the PPSV23 dose completes the series."
    )


def _age_at_ppsv23_unknown(ppsv23: Sequence[Dose], birth_date: Any) -> PneumococcalAssessment:
    born = date_bounds(birth_date)
    needed = []
    if born is None or born[0] != born[1]:
        needed.append("the full birth date")
    if not all(_exact(dose) for dose in ppsv23):
        needed.append("the full date of each PPSV23 dose")
    return PneumococcalAssessment(
        "missing_data",
        "PCV13 and PPSV23 recorded, but the dates do not show whether PPSV23 was given at age "
        "65 or older, which decides whether PCV20 or PCV21 is recommended or optional.",
        f"Find {' and '.join(needed)}.",
    )


def _after_interval(
    received: str, doses: Sequence[Dose], years: int, action: str, as_of: date
) -> PneumococcalAssessment:
    """Return whether a further dose is due ``years`` after the last of ``doses``."""
    interval = f"at least {years} year{'s' if years > 1 else ''} after the last dose"
    needed = f"{received} recorded. {action} {interval}"
    due_from = _add_years(max(dose.earliest or date.min for dose in doses), years)
    due_by = _add_years(max(dose.latest or as_of for dose in doses), years)
    if as_of >= due_by:
        return PneumococcalAssessment("due", f"{needed}.", f"{action}.", due_from, due_by)
    if as_of < due_from:
        return PneumococcalAssessment(
            "not_yet_due", f"{needed}.", f"{action} {interval}.", due_from, due_by
        )
    return PneumococcalAssessment(
        "missing_data",
        f"{needed}. The date of the last dose is missing or incomplete, so the interval cannot be "
        "checked.",
        "Find the full date of the last dose.",
    )


def _exact(dose: Dose) -> bool:
    return dose.earliest is not None and dose.earliest == dose.latest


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


def _vaccine(concept: Any) -> tuple[str | None, bool] | None:
    """Read a vaccineCode, or return None if it does not say that a pneumococcal vaccine was given.

    Returns:
        The product, or None unless exactly one is named, and whether the dose was surely given.
    """
    if not isinstance(concept, dict):
        return None
    raw_codings = concept.get("coding")
    codings = (
        [c for c in raw_codings if isinstance(c, dict)] if isinstance(raw_codings, list) else []
    )
    labels = (concept.get("text"), *(c.get("display") for c in codings))
    text = "; ".join(" ".join(x.lower().split()) for x in labels if isinstance(x, str))
    certain = not _doubtful(text)

    codes = {str(c.get("code")).strip() for c in codings if _is_cvx(c.get("system"))}
    coded = {_CVX_PRODUCTS[code] for code in codes & _CVX_PRODUCTS.keys()}
    if coded:
        return coded.pop() if len(coded) == 1 else None, certain

    mentions = {match.group() for match in _PNEUMOCOCCAL.finditer(text)}
    if not codes & _CVX_OTHER and not names_completed_test(concept, mentions):
        return None
    named = {name for name, pattern in _LABEL_PRODUCTS.items() if pattern.search(text)}
    named |= {product for brand, product in _LABEL_BRANDS.items() if brand in text}
    if not named and "polysaccharide" in text and "conjugate" not in text:
        named = {"PPSV23"}
    return named.pop() if len(named) == 1 else None, certain


def _doubtful(text: str) -> bool:
    """Return whether a label leaves open that the pneumococcal vaccine was given."""
    if _NOT_GIVEN.search(text):
        return True
    for clause in re.split(r"[;,.]", text):
        starts = [match.start() for match in _PNEUMOCOCCAL.finditer(clause)]
        if starts and (_PENDING.search(clause) or _DENIED_BEFORE.search(clause[: starts[-1]])):
            return True
    return False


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
