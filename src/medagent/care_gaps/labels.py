"""Decide what a FHIR code or label says: a diagnosis, a completed test, or neither.

A label can name a disease without saying that the patient has it ("Family history of
diabetes mellitus") or name a test without saying that it was done ("No history of
colonoscopy"). Codes are read first. Labels are read only when no known code settles it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any, Literal, NamedTuple

# ICD-10 / ICD-10-CM, dots removed: diabetes mellitus, including pre-existing diabetes in pregnancy.
_DIABETES_ICD10 = re.compile(r"^(E0[89]|E1[0-4]|O24[0138])")
# Family history, screening encounter, diabetes insipidus (two codes), newborn of a diabetic mother.
_NOT_DIABETES_ICD10 = re.compile(r"^(Z833|Z131|E232|N251|P70[01])")
_DIABETES_SNOMED = frozenset({"73211009", "44054006", "46635009"})
_NOT_DIABETES_SNOMED = frozenset({"160303001", "171183004"})
_ICD10_SYSTEMS = ("icd-10", "2.16.840.1.113883.6.90", "2.16.840.1.113883.6.3")

_UNCONFIRMED = frozenset({"unconfirmed", "provisional", "differential"})
_PAST = frozenset({"inactive", "remission", "resolved"})

# Longer labels are not read, so that one request cannot make the matching slow.
_MAX_LABEL = 1000

_CLAUSE_END = re.compile(r"[;.\n]|\bbut\b")
# After one of these, the diabetes is the background: "risk of hypoglycemia in type 2 diabetes".
_CAUSE = r"\b(?:due to|secondary to|caused by|related to|in|with)\b"
_RELATIVE = (
    r"(?:mother|father|parents?|brother|sister|siblings?|(?:maternal|paternal)\s+\w+"
    r"|grand(?:mother|father|parents?))"
)
_FAMILY = rf"\b(?:family\s+(?:history|hx)|family(?=:)|fhx?|{_RELATIVE})\b"
_NO_HISTORY = (
    r"\b(?:no|denies|denied|without|negative\s+for)\b(?:\s+\w+){0,2}\s+"
    r"(?:history|hx|evidence|diagnosis|signs?|symptoms?)\b"
)
_TYPE = r"(?:\s+(?:type\s+)?(?:1|2|i|ii))?"

# Words before the term, up to the start of its clause.
_BEFORE_CONDITION = (
    ("family history", re.compile(rf"{_FAMILY}(?!.*,.*\b(?:patient|pt|self|personal)\b)")),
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
_SEPARATOR = r"[\s:,(-]*"
_AFTER_CONDITION = (
    ("diabetes insipidus", re.compile(r"^\s+insipidus\b")),
    ("family history", re.compile(rf"{_AFTER}{_SEPARATOR}(?:in\s+(?:the\s+)?)?{_FAMILY}[\s)]*$")),
    ("family history", re.compile(rf"{_AFTER}\s+in\s+(?:the\s+)?family\b")),
    ("ruled out", re.compile(rf"{_AFTER}{_SEPARATOR}(?:ruled\s+out|excluded)\b")),
    (
        "negated",
        re.compile(rf"{_AFTER}{_SEPARATOR}(?:absent|denied|not\s+(?:present|found|diagnosed))\b"),
    ),
    ("risk", re.compile(rf"{_AFTER}\s+risk\b")),
    ("screening", re.compile(rf"{_AFTER}\s+screen(?:ing)?\b")),
    ("unconfirmed", re.compile(rf"{_AFTER}{_SEPARATOR}(?:suspected|unlikely)\b")),
)

# For tests and procedures. "Negative for" and "screening" describe a test that was done.
_NOT_DONE_BEFORE = re.compile(
    r"\b(?:no|denies|denied|without)\b(?:\s+\w+){0,2}\s+(?:history|hx)\s+of\b[^,]*$"
    r"|\brisk\s+(?:of|for)\b[^,]*$"
    rf"|{_FAMILY}[^,]*$"
)
_DENIED_BEFORE = re.compile(
    r"\b(?:no|never\s+had|denies|denied|declined|refused|without)"
    r"(?:\s+(?:any|a|known|prior|previous|past|recent|screening))*\s*$"
)
_RESULT_AFTER = re.compile(r"\b(?:detected|found|seen)\b")
_NOT_DONE_AFTER = re.compile(
    rf"^\w*(?:\s+(?:virus|infection))*(?:\s+risk\b|{_SEPARATOR}{_FAMILY}[\s)]*$)"
)
# Keywords that name a disease or a measurement also used for one, so relatives can have it.
_ALSO_A_DISEASE = frozenset({"hepatitis c", "blood pressure"})

# Prediabetes and diabetes that began in pregnancy: tracked while active, not once resolved.
_RELATED = re.compile(r"pre-?\s?diabetes|borderline|gestational|pregnan|childbirth|puerper")
_ESTABLISHED = re.compile(r"pre-?existing|\btype\s+(?:1|2|i|ii)\b")


class DiabetesHistory(NamedTuple):
    """Conditions that count as the patient's diabetes, and why others do not."""

    condition_ids: list[str]
    past_only: bool
    warnings: list[str]


def names_completed_test(concept: Any, keywords: Iterable[str]) -> bool:
    """Return whether a label of the concept names one of the tests as done for the patient.

    If one label says so and another only mentions the test, the answer is no.

    Args:
        concept: FHIR R4 CodeableConcept.
        keywords: Lower-case test names or their first letters.
    """
    terms = tuple(keywords)
    named = False
    for label in _labels(concept):
        if len(label) > _MAX_LABEL:
            continue
        done = [
            _is_done(term, before, after)
            for term in terms
            for before, after in _mentions(label, term)
        ]
        if done and not any(done):
            return False
        named = named or bool(done)
    return named


def _is_done(term: str, before: str, after: str) -> bool:
    if _NOT_DONE_BEFORE.search(before) or _NOT_DONE_AFTER.search(after):
        return False
    if term in _ALSO_A_DISEASE and re.search(_FAMILY, before):
        return False
    return not _DENIED_BEFORE.search(before) or bool(_RESULT_AFTER.search(after))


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
        kind, reason = _diabetes_in(condition.get("code"))
        if kind is None and reason is None:
            continue
        verification = _status_codes(condition.get("verificationStatus")) & _UNCONFIRMED
        if kind is not None and verification:
            reason = f"verificationStatus {min(verification)}"
        if reason is not None:
            warnings.append(
                f"{reference} mentions diabetes but was not counted as a diagnosis: {reason}."
            )
            continue
        past = bool(_status_codes(condition.get("clinicalStatus")) & _PAST)
        if past and kind == "related":
            continue
        matched.append(reference)
        past_only = past_only and past
    return DiabetesHistory(matched, bool(matched) and past_only, warnings)


def _diabetes_in(concept: Any) -> tuple[Literal["diabetes", "related"] | None, str | None]:
    """Return the kind of diabetes the concept states, or why its mention of diabetes is not one."""
    excluded: str | None = None
    for system, code in _codings(concept):
        icd10 = code.upper().replace(".", "") if _is_icd10(system) else ""
        if code in _DIABETES_SNOMED or _DIABETES_ICD10.match(icd10):
            return "diabetes", None
        if code in _NOT_DIABETES_SNOMED or _NOT_DIABETES_ICD10.match(icd10):
            excluded = f"code {code}"
    if excluded is not None:
        return None, excluded

    asserting: list[str] = []
    for label in _labels(concept):
        if len(label) > _MAX_LABEL:
            if "diabetes" in label:
                return None, f"label longer than {_MAX_LABEL} characters"
            continue
        reasons = [_qualifier(*context) for context in _mentions(label, "diabetes")]
        if reasons and None not in reasons:
            return None, reasons[0]
        if reasons:
            asserting.append(label)
    if not asserting:
        return None, None
    text = "; ".join(asserting)
    related = _RELATED.search(text) and not _ESTABLISHED.search(text)
    return "related" if related else "diabetes", None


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
    return [
        " ".join(label.lower().split())
        for label in (concept.get("text"), *displays)
        if isinstance(label, str)
    ]


def _is_icd10(system: Any) -> bool:
    if system is None:
        return True
    return isinstance(system, str) and any(name in system.lower() for name in _ICD10_SYSTEMS)


def _status_codes(status: Any) -> set[str]:
    """Return a status's codes and text in lower case; some systems send only the text."""
    return {code.lower() for _, code in _codings(status)} | set(_labels(status))
