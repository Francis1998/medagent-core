"""Decide what a FHIR code or label says: a diagnosis, a completed test, or neither.

A label can name a disease without saying that the patient has it ("Family history of
diabetes mellitus") or name a test without saying that it was done ("No history of
colonoscopy"). Codes are read first. Labels are read only when no known code settles it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, NamedTuple

# ICD-10 / ICD-10-CM, dots removed: diabetes mellitus, including pre-existing diabetes in pregnancy.
_DIABETES_ICD10 = re.compile(r"^(E0[89]|E1[0-4]|O24[0138])")
# Family history, screening encounter, diabetes insipidus (two codes), newborn of a diabetic mother.
_NOT_DIABETES_ICD10 = re.compile(r"^(Z833|Z131|E232|N251|P70[01])")
_DIABETES_SNOMED = frozenset({"73211009", "44054006", "46635009"})
_NOT_DIABETES_SNOMED = frozenset({"160303001", "171183004"})
_ICD10_SYSTEMS = ("icd-10", "2.16.840.1.113883.6.90", "2.16.840.1.113883.6.3")

_UNCONFIRMED = frozenset({"unconfirmed", "provisional", "differential"})
_PAST = frozenset({"inactive", "remission", "resolved"})

_CLAUSE_END = re.compile(r"[;.\n]|\bbut\b")
_CAUSE = r"\b(?:due to|secondary to|caused by|associated with|related to)\b"
_RELATIVE = (
    r"(?:mother|father|parents?|brother|sister|siblings?|(?:maternal|paternal)\s+\w+"
    r"|grand(?:mother|father|parents?))"
)
_FAMILY = rf"\b(?:family\s+(?:history|hx)|family:|fhx?|{_RELATIVE})\b"
_NO_HISTORY = (
    r"\b(?:no|denies|denied|without|negative\s+for)\b(?:\s+\w+){0,2}\s+"
    r"(?:history|hx|evidence|diagnosis|signs?|symptoms?)\b"
)
_TYPE = r"(?:\s+(?:type\s+)?(?:1|2|i|ii))?"

# Words before the term, up to the start of its clause.
_BEFORE_CONDITION = (
    ("family history", re.compile(_FAMILY)),
    ("negated", re.compile(rf"{_NO_HISTORY}(?!.*{_CAUSE})")),
    (
        "negated",
        re.compile(
            r"\b(?:no|not|without|denies|denied|never\s+had|absence\s+of|negative\s+for)"
            rf"(?:\s+(?:any|known|current|prior|past|have|a|the|of|for))*{_TYPE}\s*$"
        ),
    ),
    ("ruled out", re.compile(rf"(?:\brul(?:e|ed|ing)\s+out|\br/o)\b(?!.*{_CAUSE})[^,]*$")),
    ("risk", re.compile(rf"\brisk\s+(?:of|for)\b(?!.*{_CAUSE})[^,]*$")),
    ("screening", re.compile(rf"\bscreen(?:ing|ed)?\b(?:\s+\w+)?\s+for\b(?!.*{_CAUSE})[^,]*$")),
    ("unconfirmed", re.compile(rf"\b(?:suspected|possible|probable|questionable){_TYPE}\s*$")),
)
# Words directly after the term.
_AFTER = r"^(?:\s+mellitus)?" + _TYPE
_AFTER_CONDITION = (
    ("diabetes insipidus", re.compile(r"^\s+insipidus\b")),
    (
        "family history",
        re.compile(rf"{_AFTER}\s*[-:,(]*\s*(?:in\s+(?:the\s+)?)?{_FAMILY}(?!.*\bof\b)"),
    ),
    ("family history", re.compile(rf"{_AFTER}\s+in\s+(?:the\s+)?family\b")),
    ("ruled out", re.compile(rf"{_AFTER}\s*[-:,(]*\s*(?:ruled\s+out|excluded)\b")),
    (
        "negated",
        re.compile(rf"{_AFTER}\s*[-:,(]*\s*(?:absent|denied|not\s+(?:present|found|diagnosed))\b"),
    ),
    ("risk", re.compile(rf"{_AFTER}\s+risk\b")),
    ("screening", re.compile(rf"{_AFTER}\s+screen(?:ing)?\b")),
    ("unconfirmed", re.compile(rf"{_AFTER}\s*[-:,(]*\s*(?:suspected|unlikely)\b")),
)
# For tests and procedures. "Negative for" and "screening" describe a test that was done.
_BEFORE_TEST = re.compile(
    rf"{_FAMILY}|\b(?:no|denies|denied|without)\b(?:\s+\w+){{0,2}}\s+(?:history|hx)\s+of\b"
    r"|\brisk\s+(?:of|for)\b"
)
_AFTER_TEST = re.compile(r"^(?:\s+(?:virus|infection))*\s+risk\b")

# Prediabetes and diabetes that began in pregnancy: tracked while active, not once resolved.
_RELATED = re.compile(r"pre-?\s?diabetes|borderline|gestational|pregnan|childbirth|puerper")
_ESTABLISHED = re.compile(r"pre-?existing|\btype\s+(?:1|2|i|ii)\b")


class DiabetesHistory(NamedTuple):
    """Conditions that count as the patient's diabetes, and why others do not."""

    condition_ids: list[str]
    past_only: bool
    warnings: list[str]


def names_completed_test(text: str, keywords: Iterable[str]) -> bool:
    """Return whether a lower-case label names one of the tests as done for the patient.

    Args:
        text: Label text; several labels are separated by ``;``.
        keywords: Lower-case test names.
    """
    return any(
        not _BEFORE_TEST.search(before) and not _AFTER_TEST.search(after)
        for keyword in keywords
        for before, after in _mentions(text, keyword)
    )


def find_diabetes(conditions: Sequence[tuple[str, dict[str, Any]]]) -> DiabetesHistory:
    """Return the Conditions that say the patient has, or had, diabetes.

    A diagnosis counts whatever its ``clinicalStatus``: HbA1c is still checked at least yearly
    in remission. Each Condition that mentions diabetes without being a diagnosis gives a warning.

    Args:
        conditions: Resource reference and FHIR R4 Condition, invalidated ones already removed.
    """
    matched: list[str] = []
    warnings: list[str] = []
    past_only = True
    for reference, condition in conditions:
        counted, reason = _diabetes_in(condition.get("code"))
        if not counted and reason is None:
            continue
        verification = _status_codes(condition.get("verificationStatus")) & _UNCONFIRMED
        if counted and verification:
            reason = f"verificationStatus {min(verification)}"
        if reason is not None:
            warnings.append(
                f"{reference} mentions diabetes but was not counted as a diagnosis: {reason}."
            )
            continue
        past = bool(_status_codes(condition.get("clinicalStatus")) & _PAST)
        if past and _is_related_only(condition.get("code")):
            continue
        matched.append(reference)
        past_only = past_only and past
    return DiabetesHistory(matched, bool(matched) and past_only, warnings)


def _diabetes_in(concept: Any) -> tuple[bool, str | None]:
    """Return whether the concept is diabetes, or why its mention of diabetes is not."""
    excluded: str | None = None
    for system, code in _codings(concept):
        icd10 = code.upper().replace(".", "") if _is_icd10(system) else ""
        if code in _DIABETES_SNOMED or _DIABETES_ICD10.match(icd10):
            return True, None
        if code in _NOT_DIABETES_SNOMED or _NOT_DIABETES_ICD10.match(icd10):
            excluded = f"code {code}"
    if excluded is not None:
        return False, excluded

    asserted = False
    for label in _labels(concept):
        reasons = [_qualifier(*context) for context in _mentions(label, "diabetes")]
        if reasons and None not in reasons:
            return False, reasons[0]
        asserted = asserted or bool(reasons)
    return asserted, None


def _qualifier(before: str, after: str) -> str | None:
    """Return why the words around a disease name do not state a diagnosis, if they do not."""
    for reason, pattern in _AFTER_CONDITION:
        if pattern.search(after):
            return reason
    for reason, pattern in _BEFORE_CONDITION:
        if pattern.search(before):
            return reason
    return None


def _mentions(text: str, term: str) -> Iterable[tuple[str, str]]:
    """Yield the words before and after each use of ``term``, within its clause."""
    for clause in _CLAUSE_END.split(text):
        for match in re.finditer(re.escape(term), clause):
            yield clause[: match.start()], clause[match.end() :]


def _is_related_only(concept: Any) -> bool:
    text = "; ".join(_labels(concept))
    return bool(_RELATED.search(text)) and not _ESTABLISHED.search(text)


def _codings(concept: Any) -> list[tuple[Any, str]]:
    codings = concept.get("coding") if isinstance(concept, dict) else None
    if not isinstance(codings, list):
        return []
    return [
        (coding.get("system"), coding["code"].strip())
        for coding in codings
        if isinstance(coding, dict) and isinstance(coding.get("code"), str)
    ]


def _labels(concept: Any) -> list[str]:
    if not isinstance(concept, dict):
        return []
    codings = concept.get("coding")
    displays = (
        [c.get("display") for c in codings if isinstance(c, dict)]
        if isinstance(codings, list)
        else []
    )
    return [label.lower() for label in (concept.get("text"), *displays) if isinstance(label, str)]


def _is_icd10(system: Any) -> bool:
    if system is None:
        return True
    return isinstance(system, str) and any(name in system.lower() for name in _ICD10_SYSTEMS)


def _status_codes(status: Any) -> set[str]:
    return {code.lower() for _, code in _codings(status)}
