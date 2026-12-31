"""FHIR R4 Bundle parser.

Converts a raw FHIR JSON bundle into the internal FHIRPatientContext model.
Handles the most common resource types used in clinical decision support:
Patient, Condition, MedicationRequest, Observation, AllergyIntolerance.

This parser is deliberately conservative: unknown or malformed FHIR resources
are logged and skipped rather than raising exceptions, so that partial bundles
still produce usable context.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import Any

from medagent.extraction.ner import is_clinical_term
from medagent.logging_config import get_logger
from medagent.models import FHIRPatientContext, LabResult, Medication, VitalSign
from medagent.safety.pii_hasher import hash_pii

logger = get_logger(__name__)


class FHIRParseError(ValueError):
    """Raised when the top-level FHIR bundle structure is invalid."""


_INVALID_STATUSES = frozenset({"entered-in-error", "cancelled"})
_INVALID_VERIFICATION_STATUSES = frozenset({"entered-in-error", "refuted"})


def _is_invalidated_resource(resource: dict[str, Any]) -> bool:
    """Return whether a FHIR R4 resource is entered-in-error, refuted, or cancelled."""
    status = resource.get("status")
    if isinstance(status, str) and status.strip().lower() in _INVALID_STATUSES:
        return True
    verification = resource.get("verificationStatus")
    if isinstance(verification, dict):
        text = verification.get("text")
        if isinstance(text, str) and text.strip().lower() in _INVALID_VERIFICATION_STATUSES:
            return True
        codings = verification.get("coding")
        if isinstance(codings, list):
            for coding in codings:
                if isinstance(coding, dict):
                    code = coding.get("code")
                    if (
                        isinstance(code, str)
                        and code.strip().lower() in _INVALID_VERIFICATION_STATUSES
                    ):
                        return True
    return False


def parse_fhir_bundle(
    bundle: dict[str, Any],
    pii_salt: str | None = None,
) -> FHIRPatientContext:
    """Parse a FHIR R4 Bundle dict into a FHIRPatientContext.

    Patient-identifying fields (name, MRN, DOB) are hashed before being
    stored in the returned model. The raw bundle is preserved as ``raw_fhir``
    for audit purposes but is never passed to LLMs.

    Args:
        bundle: Decoded FHIR R4 bundle (typically from ``json.loads``).
        pii_salt: Optional override salt for PII hashing. Uses the global
            config value when None.

    Returns:
        A validated, PII-sanitised FHIRPatientContext.

    Raises:
        FHIRParseError: When the bundle lacks the required resourceType field
            or the entry list is malformed beyond recovery.
    """
    if not isinstance(bundle, dict):
        raise FHIRParseError("FHIR bundle must be a JSON object")

    resource_type = bundle.get("resourceType")
    if resource_type != "Bundle":
        raise FHIRParseError(f"Expected resourceType 'Bundle', got '{resource_type}'")

    entries: list[dict[str, Any]] = bundle.get("entry", [])
    if not isinstance(entries, list):
        raise FHIRParseError("Bundle 'entry' must be a list")

    # Separate resources by type, skipping invalidated entries (entered-in-error/refuted/cancelled).
    resources: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        resource = entry.get("resource", {})
        if not isinstance(resource, dict) or _is_invalidated_resource(resource):
            continue
        rtype = resource.get("resourceType", "Unknown")
        resources.setdefault(rtype, []).append(resource)

    patient_resource = (resources.get("Patient") or [{}])[0]
    patient_id = _extract_patient_id(patient_resource)
    patient_id_hash = hash_pii(patient_id, salt=pii_salt)

    age = _extract_age(patient_resource)
    sex = _extract_sex(patient_resource)

    diagnoses = _extract_diagnoses(resources.get("Condition", []))
    medications = _extract_medications(resources.get("MedicationRequest", []))
    observations = resources.get("Observation", [])
    lab_results = _extract_observations(observations)
    vital_signs = _extract_vital_signs(observations)
    allergies = _extract_allergies(resources.get("AllergyIntolerance", []))
    chief_complaint = _extract_chief_complaint(resources)

    logger.info(
        "fhir_parsed",
        patient_id_hash=patient_id_hash[:8] + "...",
        conditions=len(diagnoses),
        medications=len(medications),
        labs=len(lab_results),
    )

    return FHIRPatientContext(
        patient_id_hash=patient_id_hash,
        age=age,
        sex=sex,
        chief_complaint=chief_complaint,
        diagnoses_history=diagnoses,
        medications=medications,
        lab_results=lab_results,
        vital_signs=vital_signs,
        allergies=allergies,
        raw_fhir=bundle,
    )


def _extract_patient_id(patient: dict[str, Any]) -> str:
    """Extract the patient MRN or FHIR logical id."""
    for identifier in patient.get("identifier", []):
        value = identifier.get("value")
        if value:
            return str(value)
    return str(patient.get("id", "unknown"))


def _extract_age(patient: dict[str, Any]) -> int | None:
    """Compute age from a FHIR birthDate.

    FHIR ``birthDate`` may be a partial date (``YYYY``, ``YYYY-MM`` or
    ``YYYY-MM-DD``). The birthday-not-yet-reached case is accounted for at the
    finest granularity available: month and day for a full date, month alone for
    a ``YYYY-MM`` date, so the age is not overstated by one year. With only the
    year, a year-difference best effort is used.
    """
    birth_date = patient.get("birthDate")
    if not birth_date:
        return None
    try:
        from datetime import date

        parts = birth_date.split("-")
        year = int(parts[0])
        today = date.today()
        age = today.year - year
        if len(parts) >= 3:
            birth_month = int(parts[1])
            birth_day = int(parts[2])
            if (today.month, today.day) < (birth_month, birth_day):
                age -= 1
        elif len(parts) == 2:
            birth_month = int(parts[1])
            if today.month < birth_month:
                age -= 1
        return age if 0 <= age <= 150 else None
    except (ValueError, IndexError):
        return None


def _extract_sex(patient: dict[str, Any]) -> str | None:
    """Extract biological sex from FHIR gender field."""
    gender = patient.get("gender")
    return gender if gender in {"male", "female", "other", "unknown"} else None


def _extract_diagnoses(conditions: list[dict[str, Any]]) -> list[str]:
    """Extract diagnosis text strings from Condition resources."""
    diagnoses: list[str] = []
    for cond in conditions:
        code = cond.get("code", {})
        # Try text first, then coding display
        text = code.get("text")
        if not text:
            codings = code.get("coding", [])
            if codings:
                text = codings[0].get("display")
        if text:
            diagnoses.append(text)
    return diagnoses


def _extract_medications(med_requests: list[dict[str, Any]]) -> list[Medication]:
    """Extract medications from MedicationRequest resources."""
    medications: list[Medication] = []
    for req in med_requests:
        med_code = req.get("medicationCodeableConcept", {})
        name = med_code.get("text")
        if not name:
            codings = med_code.get("coding", [])
            if codings:
                name = codings[0].get("display")
        if not name:
            continue

        rxnorm = None
        for coding in med_code.get("coding", []):
            if coding.get("system", "").endswith("rxnorm"):
                rxnorm = coding.get("code")

        dosage_instructions = req.get("dosageInstruction", [{}])
        dosage_text = None
        route_text = None
        timing_text = None
        if dosage_instructions:
            di = dosage_instructions[0]
            dosage_text = di.get("text")
            route_coding = di.get("route", {}).get("coding", [{}])
            route_text = route_coding[0].get("display") if route_coding else None
            timing_text = di.get("timing", {}).get("code", {}).get("text")

        try:
            medications.append(
                Medication(
                    name=name,
                    rxnorm_code=rxnorm,
                    dosage=dosage_text,
                    route=route_text,
                    frequency=timing_text,
                )
            )
        except Exception as exc:
            logger.warning("medication_parse_error", error_type=type(exc).__name__)

    return medications


def _extract_observations(observations: list[dict[str, Any]]) -> list[LabResult]:
    """Extract lab results from Observation resources."""
    labs: list[LabResult] = []
    for obs in observations:
        code = obs.get("code", {})
        name = code.get("text") or ((obs.get("code", {}).get("coding") or [{}])[0].get("display"))
        if not name:
            continue

        value_quantity = obs.get("valueQuantity", {})
        value = value_quantity.get("value")
        unit = value_quantity.get("unit")

        # Fallback to string value
        if value is None:
            value = obs.get("valueString") or obs.get("valueCodeableConcept", {}).get("text")

        if value is None:
            continue

        reference_range_list = obs.get("referenceRange", [])
        ref_range = None
        if reference_range_list:
            rr = reference_range_list[0]
            low = rr.get("low", {}).get("value")
            high = rr.get("high", {}).get("value")
            if low is not None and high is not None:
                ref_range = f"{low}–{high}"
            elif rr.get("text"):
                ref_range = rr["text"]

        interpretation_codings = obs.get("interpretation", [{}])
        abnormal = False
        if interpretation_codings:
            interp_code = (interpretation_codings[0].get("coding") or [{}])[0].get("code", "N")
            abnormal = interp_code not in {"N", "normal"}

        try:
            labs.append(
                LabResult(
                    test_name=name,
                    value=str(value),
                    unit=unit,
                    reference_range=ref_range,
                    abnormal=abnormal,
                )
            )
        except Exception as exc:
            logger.warning("lab_parse_error", error_type=type(exc).__name__)

    return labs


def concept_name(concept: Any) -> str | None:
    """Return a CodeableConcept's ``text``, else the first non-blank coding ``display``.

    Every coding is considered, not just the first: FHIR makes ``display``
    optional, so the name is often on a later coding (for example a SNOMED CT
    code without a display followed by an RxNorm coding with one). A bare code
    is not a name, because the safety checkers match names.
    """
    if not isinstance(concept, dict):
        return None
    codings = concept.get("coding")
    candidates = [concept.get("text")]
    if isinstance(codings, list):
        candidates += [coding.get("display") for coding in codings if isinstance(coding, dict)]
    return next((c for c in candidates if isinstance(c, str) and c.strip()), None)


def _extract_allergies(allergy_list: list[dict[str, Any]]) -> list[str]:
    """Extract allergy substance names from AllergyIntolerance resources.

    An allergy is named by :func:`concept_name` of its ``code``; one without a
    name (code-only, or no ``code``) cannot be screened by name and is left out,
    so callers that screen allergies must report it (the MCP
    ``parse_fhir_bundle`` tool does).
    """
    return [
        name for allergy in allergy_list if (name := concept_name(allergy.get("code"))) is not None
    ]


def _extract_chief_complaint(resources: dict[str, list[dict[str, Any]]]) -> str:
    """Best-effort extraction of chief complaint from Condition or Composition."""
    # Check for a Condition marked as the chief complaint
    for cond in resources.get("Condition", []):
        cat = cond.get("category", [{}])
        for c in cat:
            codings = c.get("coding", [])
            for coding in codings:
                if "chief" in coding.get("display", "").lower():
                    code_text = cond.get("code", {}).get("text")
                    if code_text:
                        return str(code_text)

    # Fall back to first condition
    conditions = resources.get("Condition", [])
    if conditions:
        return str(conditions[0].get("code", {}).get("text", "Not specified"))

    return "Not specified"


# A name word is a Unicode word that may contain combining accents (e + U+0301)
# and inner apostrophes or hyphens (O'Neil-Smith, Núñez), or up to three
# initials with their dots (Q., J.Q.). Words are joined by spaces or tabs only
# (a "Surname, Given" comma is also allowed after a label), so a match never
# continues onto the next line; at most six words are considered after the cue,
# and no word of a run may be an honorific, so each title gets its own match.
_MARKS = "\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f"
_HONORIFICS = r"(?:Mrs|Mr|Ms|Miss|Mx|Dr|Prof)"
_NAME_WORD = (
    rf"(?:[^\W\d_][{_MARKS}]*\.){{1,3}}(?!\w)"
    rf"|[^\W\d_](?:[^\W\d_]|[{_MARKS}]|['’-](?=[^\W\d_]))*"
)
_NOT_TITLE = rf"(?!{_HONORIFICS}\b)"
_NAME_RUN = rf"{_NOT_TITLE}(?:{_NAME_WORD})(?:[ \t]+{_NOT_TITLE}(?:{_NAME_WORD})){{0,5}}"
_LABELLED_RUN = (
    rf"{_NOT_TITLE}(?:{_NAME_WORD})(?:(?:[ \t]*,[ \t]*|[ \t]+){_NOT_TITLE}(?:{_NAME_WORD})){{0,5}}"
)
# Lower-case surname particles kept inside a cued name (van der Canary, de la Cruz).
_NAME_PARTICLES = frozenset(
    {"al", "bin", "da", "das", "de", "del", "della", "der", "di", "do", "dos", "du", "ibn"}
    | {"la", "le", "st", "ten", "ter", "van", "von"}
)
_HONORIFIC_NAME = re.compile(rf"\b{_HONORIFICS}\.?[ \t]+(?P<run>{_NAME_RUN})")
# The label must start the text, a line or a clause, so "Drug name: Warfarin"
# and "Generic name: ..." are never treated as personal names.
_LABELLED_NAME = re.compile(
    rf"(?P<label>(?<![^\n;.,(|])[ \t]*(?i:patient[ \t]+name|name)[ \t]*:[ \t]*)"
    rf"(?P<run>{_LABELLED_RUN})"
)


# --- Rules that also run on their own (see ``sanitise_clinical_text``) -------------------
_US_PHONE = r"(?<!\w)(?:\+?\d{1,3}[-.\s])?(?:\(\d{3}\)[-.\s]?|\d{3}[-.\s])\d{3}[-.\s]?\d{4}"
_BASE_RULES = tuple(
    (kind, re.compile(pattern))
    for kind, pattern in (
        # MM/DD/YYYY (or with '-'), YYYY-MM-DD (the FHIR ``birthDate`` format), DD-Mon-YYYY.
        ("DOB", r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b"),
        ("DOB", r"\b\d{4}-\d{2}-\d{2}\b"),
        ("DOB", r"\b\d{1,2}-[A-Za-z]{3}-\d{4}\b"),
        # MRN-labelled numbers after any blanks; a bare "MR" label needs 6-12 digits so that
        # clinical text such as "MR 2+" (mitral regurgitation) is kept.
        ("MRN", r"(?i:\bMRN\s*(?:[:#]\s*)?\d{1,12}\b)"),
        ("MRN", r"(?i:\bMR:?\s*\d{6,12}\b)"),
        # US Social Security numbers (NNN-NN-NNNN).
        ("SSN", r"\b\d{3}-\d{2}-\d{4}\b"),
        # North American phone numbers, with an optional country code. A separator or the
        # parentheses are required, so a bare run of ten digits is not taken for a phone.
        ("PHONE", _US_PHONE + r"(?!\w)"),
    )
)

# --- Rules that add to them -------------------------------------------------------------
# They act only on clear evidence. In doubt the text stays as the base rules leave it: a lost
# dose, value or allergy is worse than a leak, and ``medagent.evals deid`` counts the leaks.
# A number followed by one of these is a dose, a volume or a duration, never the end of a date
# or phone number. Single letters and singular words count only where the next word settles it:
# "March 14 L knee", "March 14 h/o", "March 14 CC:" and "March 14 day 3" do follow a date.
_DOSE_UNIT = (
    r"(?:%|y/o\b|y\.[ \t]?o\b|cc\b|(?i:-?(?:year|month|week|day)s?-old"
    r"|mg|mcg|µg|μg|ug|gm|grams?|kg|ml|mmol|meq|mmhg|iu|bpm|kcal|calories|units|puffs?|drops"
    r"|tabs?|tablets?|caps|capsules?|pills?|patch(?:es)?|sprays?|vials?|doses?|refills?|tsp|tbsp"
    r"|teaspoons?|tablespoons?|injections?|suppository|suppositories|lbs?|cm|mm|times|more"
    r"|mins?|minutes|hrs|hours|days|weeks|months|years|yrs|yo)\b"
    r"|g\b(?!-|[ \t]?tube)"
    r"|[Ll]\b(?=/min|[ \t]+(?:of|NS|LR|NC|D5W?|normal|saline|fluids?|bolus|IV|oxygen|O2)\b)"
    r"|(?:U|unit)\b(?=[ \t]+(?:of|[Pp]?RBCs?|FFP|platelets|packed|blood|insulin|regular|lispro"
    r"|aspart|glargine|NPH|SC|SQ|IV)\b))"
)
# Also as the start of a range: "5 to 10 mg", "5 - 10 mg".
_NOT_A_DOSE = (
    r"(?![ \t]*(?:(?:(?:to|or)[ \t]{1,3}|[-–—][ \t]{0,3})\d[\d.,]{0,8}[ \t]{0,3})?"
    + _DOSE_UNIT
    + ")"
)
# The number is complete: no further digit, decimal, range, ratio, blood pressure or percentage.
_NUMBER_END = r"(?![\w%+]|[/.,:–—-]\d)" + _NOT_A_DOSE
_AT_NUMBER_END = re.compile(rf"(?=(?i:x|ext\.?)\d{{1,6}}(?!\w))|{_NUMBER_END}")

_DAY = r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?"
_DAYS = rf"{_DAY}(?:[-–]{_DAY})?"
_YEAR = r"(?:19|20)\d{2}"
_MONTH_EXCEPT_MAY = (
    r"(?:(?:January|February|March|April|June|July|August|September|October|November|December)\b"
    r"|(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\b\.?)"
)
_MONTH = rf"(?:May\b|{_MONTH_EXCEPT_MAY})"
_GAP = r"[ \t]{1,3}"
# A day before a month name does not continue a decimal, a ratio, "34+5" or ">5".
_DAY_FIRST = rf"(?<![\w.,/+<>=≤≥–—-])(?<!\d:)(?P<day>{_DAYS}){_GAP}(?:of{_GAP})?"
_DATE_RULES = tuple(
    re.compile(pattern)
    for pattern in (
        # The start of a range whose end is already removed: 1/28-2/3/2024.
        r"\b\d{1,2}/\d{1,2}[-–](?=\ue000)",
        # YYYY-MM-DD or YYYY/MM/DD next to a letter, and the FHIR dateTime format with its time.
        rf"(?<!\d){_YEAR}(?P<sep>[-/])\d{{2}}(?P=sep)\d{{2}}(?!\d)"
        r"(?:[Tt]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:[Zz]|[+-]\d{2}:?\d{2})?)?",
        rf"(?<![\d.])\d{{1,2}}\.\d{{1,2}}\.{_YEAR}(?!\.?\d)",
        rf"(?i:\b\d{{1,2}}-{_MONTH}-(?:{_YEAR}|\d{{2}})\b)",
        # A day, a month name and a year, in any case.
        rf"(?i:\b{_MONTH}{_GAP}{_DAYS}(?:,|,?{_GAP}){_YEAR}){_NUMBER_END}",
        # Without a full year the month must be capitalised, so that "may 5" and "MAR 14"
        # (a medication record) stay. "May 5" and "2 May" alone stay too: "take 2 May repeat".
        rf"(?i:{_DAY_FIRST})(?:(?i:{_MONTH},?{_GAP}{_YEAR}){_NUMBER_END}"
        rf"|{_MONTH_EXCEPT_MAY}(?!\w)(?:{_GAP}['’]?\d{{2}}{_NUMBER_END})?)",
        rf"\b(?:{_MONTH_EXCEPT_MAY}{_GAP}{_DAYS}|May{_GAP}\d{{1,2}}(?:st|nd|rd|th))"
        rf"(?:,?{_GAP}['’]\d{{2}})?{_NUMBER_END}",
        rf"(?<![\w.,/-])\d{{1,2}}(?:st|nd|rd|th){_GAP}(?:of{_GAP})?May\b",
        rf"\b{_MONTH},?{_GAP}(?:of{_GAP})?{_YEAR}{_NUMBER_END}",
    )
)
# A bare number before a month name is a day only after one of these, or after another date.
# Otherwise it can be a value: "INR 2 March 14", "eGFR 25 March 2024", "stage 3 June 2020".
_DAY_CUE = re.compile(
    r"(?:^|\n|[;(\[]|\b(?:on|since|until|till|before|after|dated?|born|dob|d\.o\.b|the|seen"
    r"|admitted|discharged)\b\.?[ \t]*[:,]?)[ \t]*$",
    re.IGNORECASE,
)
_BETWEEN_DATES = re.compile(r"[ \t]*(?:to|and|or|until|till|[-–—,;/&])[ \t]*")

# An MRN may have hyphens between digits and start with one or two letters. A "medical record
# number" label counts as MRN. Letters after a hyphen are not part of it, because they can be an
# allergy that must be screened: "MRN: 12345-HCTZ (rash)", "MRN: 12345-5-FU". So are codes with
# few digits ("MRN: B12 allergy") and "mRNA-1273".
_MRN_CODE = re.compile(
    r"\b(?:MRN|medical[ \t]+record[ \t]+(?:number|no\b\.?))(?:(?=\d)|[ \t]*[:#][ \t]*|[ \t]+)"
    r"(?:[A-Z]{1,2}-?(?=(?:-?\d){4})|(?=(?:-?\d){3}))\d{1,40}(?:-\d{2,40}(?!\d|-?[A-Z])){0,8}"
    r"(?!\w|/\d)" + _NOT_A_DOSE,
    re.IGNORECASE,
)
# Without hyphens only after a label: "138 24 1250" can be a row of lab values.
_SSN_LABELLED = re.compile(
    r"\b(?:SSN|social[ \t]+security(?:[ \t]+(?:number|no\b\.?))?)[ \t]*(?:[:#][ \t]*)?"
    r"(?P<value>\d{3}[- ]?\d{2}[- ]?\d{4})(?!\w)",
    re.IGNORECASE,
)

_US_PHONE_EXTENSION = re.compile(_US_PHONE + r"(?i:x|ext\.?)\d{1,6}(?!\w)")
_EXTENSION = re.compile(
    r"(?<=\ue003)(?i:x\d{1,6}|,?[ \t]{0,3}(?:ext(?:ension)?\.?[ \t]{0,3}\d{1,6}|x\d{3,6}))"
    r"(?![\w+/])" + _NOT_A_DOSE
)
_DIGIT_GROUPS = r"(?:[-. \t]?(?:\(\d{1,5}\)|\d+)){0,8}"
_PHONE_INTERNATIONAL = re.compile(
    r"(?<![\w+])\+(?P<country>1|7|2[07]|3[0-469]|4[013-9]|5[1-8]|6[0-6]|8[1246]|9[0-58]|\d{3})"
    rf"(?P<number>{_DIGIT_GROUPS})"
)
# The country code in front of digits that the North American rule removed: "+49 (0)".
_COUNTRY_CODE = re.compile(r"(?<![\w+])\+\d{1,3}[-. \t]?\(\d{1,4}\)[-. \t]?(?=\ue003)")
# Digits after the country code (fewest, most), so that a following age or value stays.
_NATIONAL_DIGITS = {
    "1": (10, 10), "7": (10, 10), "31": (9, 9), "33": (9, 9), "34": (9, 9), "41": (9, 9),
    "44": (9, 10), "45": (8, 8), "47": (8, 8), "48": (9, 9), "52": (10, 10), "55": (10, 11),
    "61": (9, 9), "65": (8, 8), "81": (9, 10), "82": (8, 10), "86": (10, 11), "91": (10, 10),
}  # fmt: skip
_MAX_PHONE_DIGITS = 15
# A group of this many digits is the last one of a number.
_LONG_GROUP = 6
_AGE_AFTER = re.compile(
    r",?[ \t]?-?[ \t]?(?i:m|f|male|female|man|woman|boy|girl|y\.?[ \t]?o|y/o|yo|yrs?|years?)\b"
)
# Fluid balances and other rows of values: "+30 1200 1500 1600 mL".
_REST_OF_ROW = re.compile(
    r"(?:[ \t]+[+-]?\d[\d.,]{0,8}){1,20}[ \t]*(?i:ml|cc|l|mg|mcg|g|kg|mmol|meq|units|mmhg|bpm)\b"
)
_PHONE_LABELLED = re.compile(
    r"\b(?i:tel(?:ephone)?|phone|mobile|fax)\b\.?(?:[ \t]+(?i:no\b\.?|number\b))?"
    rf"[ \t]*(?:[:#][ \t]*)?(?P<number>(?:\(\d{{1,5}}\)|\d+){_DIGIT_GROUPS})"
)
# Ways to group a North American number, so that a following age or value stays.
_US_GROUPS = ((1, 3, 3, 4), (3, 3, 4), (3, 7), (1, 10), (10,), (3, 4), (7,))

_EMAIL_LOCAL = re.compile(r"(?<![\w.+-])[\w.+-]+(?=@)")
_EMAIL_START = re.compile(r"\b(?=[\w.+-])")
# The domain must match *every* dotted label (``mail.hospital.org``, ``acme.co.uk``).
_EMAIL_DOMAIN = re.compile(r"@[\w-]+(?:\.[\w-]+)+\b")

_MASKS = {
    "DOB": "\ue000",
    "MRN": "\ue001",
    "SSN": "\ue002",
    "PHONE": "\ue003",
    "EMAIL": "\ue004",
    "NAME": "\ue005",
}
_Spans = Iterable[tuple[int, int]]


class _Redaction:
    """The stretches of one text that are removed so far.

    ``masked`` is the text with every removed character replaced by a private-use character
    for its kind. It has the length of the text, so offsets stay valid, and later rules see a
    character that is neither a word character nor a blank, as with a placeholder.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.masked = text
        self.spans: list[tuple[int, int, str]] = []

    def remove(self, kind: str, spans: _Spans) -> None:
        """Remove ``spans`` (in order, not overlapping each other)."""
        pieces: list[str] = []
        position = 0
        for start, end in spans:
            pieces += [self.masked[position:start], _MASKS[kind] * (end - start)]
            position = end
            self.spans.append((start, end, kind))
        if pieces:
            self.masked = "".join([*pieces, self.masked[position:]])

    def render(self) -> str:
        """Return the text with a placeholder for each stretch; overlapping ones become one."""
        merged: list[tuple[int, int, str]] = []
        for start, end, kind in sorted(self.spans):
            if merged and (start < merged[-1][1] or (start, kind) == merged[-1][1:]):
                first, last, other = merged[-1]
                merged[-1] = (first, max(last, end), kind if end - start > last - first else other)
            else:
                merged.append((start, end, kind))
        pieces: list[str] = []
        position = 0
        for start, end, kind in merged:
            pieces += [self.text[position:start], f"[REDACTED-{kind}]"]
            position = end
        return "".join([*pieces, self.text[position:]])


def _email_spans(text: str) -> list[tuple[int, int]]:
    r"""Find what ``\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b`` finds, in linear time.

    Searching with that pattern takes quadratic time: in ``a.a.a.a`` every letter starts a scan
    to the end of the run. Here each run of local-part characters is read once.
    """
    spans: list[tuple[int, int]] = []
    end = 0
    for run in _EMAIL_LOCAL.finditer(text):
        start = _EMAIL_START.search(text, max(run.start(), end), max(run.end(), end))
        domain = _EMAIL_DOMAIN.match(text, run.end()) if start else None
        if start and domain:
            end = domain.end()
            spans.append((start.start(), end))
    return spans


def _name_spans(pattern: re.Pattern[str], text: str) -> Iterator[tuple[int, int]]:
    """Yield the cue and the name words of each run; a ``Name:`` label is not included.

    The name ends at the last capitalised word before the first lower-case word
    that is not a surname particle, or before a known clinical term such as
    "COPD".
    """
    for match in pattern.finditer(text):
        parts = re.split(r"([ \t]*,[ \t]*|[ \t]+)", match.group("run"))
        name_end = 0
        for index in range(0, len(parts), 2):
            word = parts[index]
            if word[:1].isupper() and not (name_end and is_clinical_term(word.rstrip("."))):
                name_end = index + 1
            elif not (name_end and word.lower() in _NAME_PARTICLES):
                break
        if name_end:
            start = match.end("label") if "label" in match.groupdict() else match.start()
            yield start, match.start("run") + len("".join(parts[:name_end]))


def _date_spans(pattern: re.Pattern[str], text: str) -> Iterator[tuple[int, int]]:
    """Yield dates; a bare day before a month name needs a cue (see ``_DAY_CUE``)."""
    last_end = -1
    for match in pattern.finditer(text):
        day = match.groupdict().get("day")
        if day and day[-1].isdigit():
            start = match.start()
            joined = last_end >= 0 and _BETWEEN_DATES.fullmatch(text, last_end, start)
            if not (joined or _DAY_CUE.search(text[max(0, start - 24) : start])):
                continue
        last_end = match.end()
        yield match.span()


def _number_ends(match: re.Match[str]) -> list[tuple[int, int, int]]:
    """Return (digits so far, group length, offset) for each digit group that can be the last.

    A trunk prefix in parentheses, as in ``+44 (0)20``, is not counted. The group length is 0
    for a group after which the number cannot end, and for a following age ("78 M").
    """
    ends = []
    total = 0
    for group in re.finditer(r"\((\d+)\)|\d+", match.group("number")):
        digits = group.group(1) or group.group(0)
        total += len(digits) if group.group(0) != "(0)" else 0
        end = match.start("number") + group.end()
        age = len(digits) <= 3 and int(digits) <= 120 and _AGE_AFTER.match(match.string, end)
        last = _AT_NUMBER_END.match(match.string, end) and not age
        ends.append((total, len(digits) if last else 0, end))
    return ends


def _last_end(ends: list[tuple[int, int, int]], fewest: int, most: int) -> int | None:
    """Return the offset of the best end with ``fewest`` to ``most`` digits, if there is one."""
    best = None
    for total, length, end in ends:
        if length and fewest <= total <= most:
            best = end
            if length >= _LONG_GROUP:
                break
    return best


def _international_spans(text: str) -> Iterator[tuple[int, int]]:
    for match in _PHONE_INTERNATIONAL.finditer(text):
        country, number = match.group("country"), match.group("number")
        fewest, most = _NATIONAL_DIGITS.get(country, (7, 13 - len(country)))
        end = _last_end(_number_ends(match), fewest, most)
        if end is None:
            continue
        # "+1200 1500" is a fluid balance, not +1 200 1500.
        attached = len(re.match(r"\d*", number).group(0))  # type: ignore[union-attr]
        known = country in _NATIONAL_DIGITS and country != "1"
        if 0 < attached < fewest and not known:
            continue
        if country not in _NATIONAL_DIGITS and _REST_OF_ROW.match(text, end):
            continue
        yield match.start(), end


def _labelled_phone_spans(text: str) -> Iterator[tuple[int, int]]:
    for match in _PHONE_LABELLED.finditer(text):
        ends = _number_ends(match)
        number = match.group("number").lstrip("(")
        lengths = [len(group) for group in re.findall(r"\d+", number)]
        most = 11 if number[0] == "0" and number[:2] != "00" else _MAX_PHONE_DIGITS
        end = _last_end(ends, 7, most)
        if number[0] != "0":
            for shape in _US_GROUPS:
                last = len(shape) - 1
                if tuple(lengths[: last + 1]) == shape and ends[last][1]:
                    end = ends[last][2]
                    break
        if end is not None:
            yield match.start("number"), end


def _base_redaction(text: str) -> _Redaction:
    """Apply the base rules, each to the text that the ones before it left."""
    found = _Redaction(text)
    for kind, rule in _BASE_RULES:
        found.remove(kind, [match.span() for match in rule.finditer(found.masked)])
    found.remove("EMAIL", _email_spans(found.masked))
    # Personal names, only when a cue marks them as names: an honorific, or a
    # "Name:" / "Patient name:" label (the label is kept). Case-sensitive
    # honorifics keep abbreviations such as "MS Contin" and "dr." untouched.
    found.remove("NAME", _name_spans(_HONORIFIC_NAME, found.masked))
    found.remove("NAME", _name_spans(_LABELLED_NAME, found.masked))
    return found


def sanitise_clinical_text(text: str) -> str:
    """Remove likely PII patterns from free-text clinical notes.

    Redacts dates (numeric with a year, ISO-8601 timestamps, English month names
    with a day or a year), ``MR``/``MRN``-labelled numbers, US Social Security
    numbers, phone numbers, email addresses, and capitalised names introduced by
    an honorific (Mr, Mrs, Ms, Miss, Mx, Dr, Prof) or by a ``Name:``/``Patient
    name:`` label that starts the text, a line or a clause. Names without such a
    cue are not detected. ``python -m medagent.evals deid`` measures what is left.

    The base rules run first and record what they remove. The other rules can only
    add to that, so none of them can bring back text that a base rule removes.

    Args:
        text: Raw clinical note text.

    Returns:
        Text with PII patterns replaced by ``[REDACTED-*]`` placeholders.
    """
    found = _base_redaction(text)
    # Whole addresses and record numbers, also where a base rule took a part of them.
    found.remove("EMAIL", _email_spans(text))
    found.remove("MRN", [match.span() for match in _MRN_CODE.finditer(text)])
    for rule in _DATE_RULES:
        found.remove("DOB", list(_date_spans(rule, found.masked)))
    found.remove("SSN", [match.span("value") for match in _SSN_LABELLED.finditer(found.masked)])
    for rule in (_US_PHONE_EXTENSION, _COUNTRY_CODE):
        found.remove("PHONE", [match.span() for match in rule.finditer(found.masked)])
    found.remove("PHONE", _international_spans(found.masked))
    found.remove("PHONE", _labelled_phone_spans(found.masked))
    found.remove("PHONE", [match.span() for match in _EXTENSION.finditer(found.masked)])
    return found.render()


_VITAL_NAME_HINTS: tuple[str, ...] = (
    "spo2",
    "oxygen saturation",
    "o2 sat",
    "respiratory rate",
    "respiration rate",
    "systolic",
    "heart rate",
    "pulse",
    "temperature",
    "body temperature",
)


def _extract_vital_signs(observations: list[dict[str, Any]]) -> list[VitalSign]:
    """Extract adult vital-sign Observations as VitalSign records.

    Conservative best-effort parsing: only Observations whose display/text
    looks like SpO2, RR, systolic BP, heart rate, or temperature are kept.
    Malformed entries are skipped. RESEARCH USE ONLY educational support.
    """
    vitals: list[VitalSign] = []
    for obs in observations:
        try:
            code = obs.get("code", {})
            name = code.get("text") or ((code.get("coding") or [{}])[0].get("display"))
            if not name:
                continue
            lowered = str(name).lower()
            if not any(hint in lowered for hint in _VITAL_NAME_HINTS):
                continue
            # Prefer systolic component for blood pressure panels.
            if "blood pressure" in lowered and "systolic" not in lowered:
                components = obs.get("component") or []
                systolic = None
                for component in components:
                    ccode = component.get("code", {})
                    cname = ccode.get("text") or (
                        (ccode.get("coding") or [{}])[0].get("display") or ""
                    )
                    if "systolic" in str(cname).lower():
                        quantity = component.get("valueQuantity") or {}
                        if quantity.get("value") is not None:
                            systolic = VitalSign(
                                name="systolic_bp",
                                value=float(quantity["value"]),
                                unit=quantity.get("unit") or "mmHg",
                            )
                            break
                if systolic is not None:
                    vitals.append(systolic)
                continue
            value_quantity = obs.get("valueQuantity") or {}
            value = value_quantity.get("value")
            unit = value_quantity.get("unit")
            if value is None:
                continue
            vitals.append(VitalSign(name=str(name), value=float(value), unit=unit))
        except Exception as exc:
            logger.warning("vital_parse_error", error_type=type(exc).__name__)
    return vitals
