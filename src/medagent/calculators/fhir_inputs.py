"""Fill clinical calculator inputs from FHIR R4 data, with provenance (RESEARCH USE ONLY).

:func:`calculate_from_fhir` maps one patient's Bundle onto a calculator's inputs
using the tables in :mod:`medagent.calculators.fhir_mapping`, reports where every
value came from (resource, code, time, original and converted value), which
values were excluded and why, which inputs are missing and which need clinician
input, applies explicit overrides (which always win and are labelled), and runs
the calculator only when every required input is known. :func:`calculator_readiness`
reports, for every calculator, what the same bundle can fill.

The bundle first goes through the MCP ``parse_fhir_bundle`` path (one patient,
scope enforcement, hashed patient id). Every string taken from the bundle is a
de-identified copy (the Patient's own names and identifiers are redacted, then
``sanitise_clinical_text``); Patient.birthDate is used only to derive the age.
Logs carry the calculator id, status and counts only.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from medagent.calculators.base import (
    Calculator,
    CalculatorInputError,
    InputSpec,
    UnknownCalculatorError,
    _unit_key,
    decimal_context,
    fmt_beside,
    fmt_exact,
    fmt_number,
    parse_value,
)
from medagent.calculators.fhir_mapping import (
    ABSENT_NEEDS_CLINICIAN,
    CODE_SETS,
    ICD10CM,
    LOINC,
    LOOKBACK_CATEGORIES,
    MAPPINGS,
    SCORE_UNITS,
    SNOMED,
    ClinicianSource,
    CodeSet,
    ConditionSource,
    MedicationSource,
    ObservationSource,
    PatientSource,
    ReferenceHighSource,
    Source,
)
from medagent.calculators.registry import CALCULATORS, get_calculator, run_calculator
from medagent.logging_config import get_logger
from medagent.mcp.schema import validate
from medagent.mcp.tools import (
    TOOLS_BY_NAME,
    ToolInputError,
    _clean_text,
    _patient_redactor,
    _prepare_medication_resources,
    _require_single_patient,
    _select_medication_resources,
)
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from medagent.safety.fhir_medication_request_adapter import FhirMedicationRequestAdapter
from medagent.safety.pii_hasher import hash_pii
from medagent.trials.facts import (
    BirthRange,
    _birth_range,
    _quantity_unit,
    code_key,
    completed_years,
)
from medagent.trials.screening import _has_lone_surrogate, canonical_json
from medagent.trials.units import convert

logger = get_logger(__name__)

MAX_REPORTED_PROBLEMS = 20
MAX_LISTED_PER_INPUT = 20
INPUT_STATUSES = ("filled", "override", "defaulted", "missing", "needs_clinician_input")
EXCLUSION_REASONS = (
    "entered_in_error",
    "not_final",
    "data_absent",
    "no_numeric_value",
    "comparator",
    "unsupported_unit",
    "out_of_range",
    "no_effective_time",
    "imprecise_effective_time",
    "after_as_of",
    "outside_window",
    "conflict",
    "refuted",
    "unconfirmed",
    "inactive",
    "no_clinical_status",
    "not_whole_number",
    "uncertain_onset",
    "ambiguous_code",
    "ended_before_as_of",
    "no_subject",
)
_FINAL_STATUSES = frozenset({"final", "amended", "corrected"})
_OBSERVATION_STATUSES = frozenset(
    {"registered", "preliminary", *_FINAL_STATUSES, "cancelled", "entered-in-error", "unknown"}
)
_CLINICAL_ACTIVE = frozenset({"active", "recurrence", "relapse"})
_CLINICAL_INACTIVE = frozenset({"inactive", "remission", "resolved"})
_VERIFICATION = frozenset(
    {"unconfirmed", "provisional", "differential", "confirmed", "refuted", "entered-in-error"}
)
_UNCONFIRMED = frozenset({"unconfirmed", "provisional", "differential"})
_FHIR_ID = re.compile(r"[A-Za-z0-9\-.]{1,64}")
_ICD10CM_CODE = re.compile(r"[A-Z][0-9][0-9A-Z](?:\.?[0-9A-Z]{1,4})?")
_DATE_TIME = re.compile(
    r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2})(?:T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]+))?)?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})?)?)?)?"
)
_LOINC_CODE = re.compile(r"[0-9]{1,8}-[0-9]")
_RANGE_TYPES = frozenset({"normal"})
_SUBJECT_TYPES = frozenset({"Observation", "Condition", "MedicationRequest", "MedicationStatement"})
_MAPPED_SNOMED = frozenset(concept for code_set in CODE_SETS for concept, _ in code_set.snomed)
_DISPLAY_LIMIT = 120


class FhirCalculatorInputError(ValueError):
    """A request the caller can correct (HTTP 422, MCP ``isError``).

    Messages are fixed text plus schema paths, input names and counts; they never
    contain caller-supplied values.
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# ---------------------------------------------------------------------------
# Times
# ---------------------------------------------------------------------------


def _offset(text: str) -> timezone:
    if text == "Z":
        return timezone.utc
    sign = -1 if text[0] == "-" else 1
    return timezone(sign * timedelta(hours=int(text[1:3]), minutes=int(text[4:6])))


def _microseconds(fraction: str | None) -> int | None:
    """Fractional seconds as microseconds; None beyond microsecond precision."""
    if fraction is None:
        return 0
    return int(fraction.ljust(6, "0")) if len(fraction) <= 6 else None


def parse_instant(value: Any) -> datetime | None:
    """An RFC 3339 date-time with a UTC offset (``as_of``), else None.

    Fractional seconds are kept to the microsecond; finer precision is rejected
    rather than truncated, so ordering and the after-``as_of`` check stay exact.
    """
    match = _DATE_TIME.fullmatch(value) if isinstance(value, str) else None
    if match is None or match[4] is None or match[8] is None:
        return None
    microsecond = _microseconds(match[7])
    if microsecond is None:
        return None
    try:
        return datetime(
            int(match[1]),
            int(match[2]),
            int(match[3]),
            int(match[4]),
            int(match[5]),
            int(match[6] or 0),
            microsecond,
            tzinfo=_offset(match[8]),
        )
    except ValueError:
        return None


@dataclass(frozen=True)
class Moment:
    """When a value was recorded: the earliest (``at``) and latest possible instants.

    A date-time is exact (``latest == at``); a date is the whole day in ``as_of``'s
    offset (``at`` its first instant, ``latest`` the start of the next day); a
    partial date (``YYYY`` or ``YYYY-MM``, Conditions and medications only) the
    whole year or month.
    """

    at: datetime
    precision: str
    element: str
    latest: datetime

    def text(self) -> str:
        if self.precision == "year":
            return f"{self.at.year:04d}"
        if self.precision == "month":
            return f"{self.at.year:04d}-{self.at.month:02d}"
        if self.precision == "day":
            return self.at.date().isoformat()
        return self.at.isoformat()


def _moment(
    value: Any, element: str, tz: timezone, *, partial: bool = False
) -> Moment | str | None:
    """Parse a FHIR date/dateTime/instant: a Moment, a problem code, or None when absent.

    A date without a time spans that day in ``as_of``'s offset. A year or a
    year-month is ``imprecise_effective_time`` unless ``partial`` allows it (then
    it spans the year or month). A time needs a UTC offset (FHIR requires one).
    """
    if value is None:
        return None
    match = _DATE_TIME.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return "no_effective_time"
    try:
        if match[3] is None:
            if not partial:
                return "imprecise_effective_time"
            year = int(match[1])
            if match[2] is None:
                start = datetime(year, 1, 1, tzinfo=tz)
                return Moment(start, "year", element, start.replace(year=year + 1))
            month = int(match[2])
            start = datetime(year, month, 1, tzinfo=tz)
            following = datetime(year + month // 12, month % 12 + 1, 1, tzinfo=tz)
            return Moment(start, "month", element, following)
        if match[4] is None:
            start = datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=tz)
            return Moment(start, "day", element, start + timedelta(days=1))
        if match[8] is None:
            return "no_effective_time"
        instant = parse_instant(value)
    except (OverflowError, ValueError):
        return "no_effective_time"
    if instant is None:
        return "no_effective_time"
    return Moment(instant, "time", element, instant)


def _observation_moment(resource: Mapping[str, Any], tz: timezone) -> Moment | str:
    """effective[x] (dateTime, period end or start, instant), else ``issued``.

    ``issued`` (when the result was released) is used only when the Observation has
    no effective[x] at all: an unusable effective time is reported, never replaced
    by a later release time that would make the reading look more recent.
    """
    period = resource.get("effectivePeriod")
    period = period if isinstance(period, dict) else {}
    effective = [
        (element, value)
        for element, value in (
            ("effectiveDateTime", resource.get("effectiveDateTime")),
            ("effectivePeriod.end", period.get("end")),
            ("effectivePeriod.start", period.get("start")),
            ("effectiveInstant", resource.get("effectiveInstant")),
        )
        if value is not None
    ]
    if not effective:
        issued = _moment(resource.get("issued"), "issued", tz)
        return issued if issued is not None else "no_effective_time"
    problem = "no_effective_time"
    for element, value in effective:
        parsed = _moment(value, element, tz)
        if isinstance(parsed, Moment):
            return parsed
        if parsed == "imprecise_effective_time":
            problem = parsed
    return problem


# ---------------------------------------------------------------------------
# Bundle records
# ---------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    """A JSON number as a Decimal; None for non-numbers and values no float can hold."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(float(value)):
            return None
        return Decimal(str(value))
    except (InvalidOperation, OverflowError):
        return None


def _status_code(concept: Any, allowed: frozenset[str]) -> str | None:
    """The first recognised status code of a CodeableConcept; 'unrecognized' or None."""
    codings = concept.get("coding") if isinstance(concept, dict) else None
    codes = [
        coding["code"].strip().lower()
        for coding in (codings if isinstance(codings, list) else [])
        if isinstance(coding, dict) and isinstance(coding.get("code"), str)
    ]
    if not codes:
        return None
    return next((code for code in codes if code in allowed), "unrecognized")


@dataclass(frozen=True)
class ObservationRecord:
    """One numeric reading: an Observation value or one of its components."""

    resource_id: str | None
    code: str
    display: str | None
    panel_code: str | None
    status: str | None
    moment: Moment | str
    value: Decimal | None
    has_value: bool
    comparator: str | None
    unit: str | None
    unit_label: str | None
    data_absent: bool
    reference_high: Decimal | None
    reference_high_unit: str | None
    reference_high_unit_label: str | None
    reference_high_state: str = "none"
    encounter: str | None = None
    attributed: bool = True
    # Which Bundle entry the reading came from, and that entry's fullUrl (else the raw
    # resource id). Only for recognising repeats: never output or logged.
    entry_index: int = -1
    identity: str | None = None


@dataclass(frozen=True)
class ConditionRecord:
    """A Condition with its matchable codes and statuses.

    ``attributed`` is False when the Condition has no subject reference: it is never
    counted, and it stops ``problem_list_complete`` from proving an absence.
    """

    resource_id: str | None
    codings: tuple[tuple[str, str, str | None], ...]
    clinical_status: str | None
    verification_status: str | None
    recorded: Moment | None
    attributed: bool = True


@dataclass(frozen=True)
class MedicationRecord:
    """A current medication named by text or display."""

    resource_type: str
    resource_id: str | None
    name: str
    tokens: frozenset[str]
    status: str | None
    start: Moment | None
    end: Moment | None
    attributed: bool = True


@dataclass
class PatientRecord:
    """Everything the mapping may read from one patient's bundle."""

    as_of: datetime
    patient_id_hash: str
    patient: dict[str, Any] | None
    observations: dict[str, list[ObservationRecord]] = field(default_factory=dict)
    conditions: list[ConditionRecord] = field(default_factory=list)
    medications: list[MedicationRecord] = field(default_factory=list)
    unnamed_medications: int = 0
    unclassifiable_conditions: int = 0
    unattributed_conditions: int = 0
    paginated: bool = False
    birth: BirthRange | None = None
    notes: list[str] = field(default_factory=list)

    def when(self, moment: Moment | None) -> tuple[str | None, float | None]:
        """(time text, age in hours at as_of) for output, or (None, None) when absent or
        when the time could fall on the patient's date of birth."""
        if moment is None:
            return None, None
        first = moment.at.date()
        last = max(first, (moment.latest - timedelta(microseconds=1)).date())
        if self.birth is not None and first <= self.birth.latest and last >= self.birth.earliest:
            return None, None
        return moment.text(), _age_hours(self.as_of, moment)


class _Reader:
    """Builds records from validated bundle entries, with de-identified output copies."""

    def __init__(self, clean: Callable[[str], str], tz: timezone) -> None:
        self._clean = clean
        self._tz = tz

    def text(self, value: Any) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        cleaned = self._clean(value)[:_DISPLAY_LIMIT]
        return cleaned or None

    def resource_id(self, resource: Mapping[str, Any]) -> str | None:
        value = resource.get("id")
        if not isinstance(value, str) or not _FHIR_ID.fullmatch(value):
            return None
        return self.text(value)

    @staticmethod
    def loinc_codes(concept: Any) -> list[tuple[str, str | None]]:
        """(LOINC code, display) pairs of a CodeableConcept, codes upper-cased."""
        codings = concept.get("coding") if isinstance(concept, dict) else None
        found: list[tuple[str, str | None]] = []
        for coding in codings if isinstance(codings, list) else []:
            if not isinstance(coding, dict):
                continue
            key = code_key(coding.get("system"), coding.get("code"))
            if key is not None and key[0] == LOINC:
                display = coding.get("display")
                found.append((key[1], display if isinstance(display, str) else None))
        return found

    def _reading(
        self,
        element: Mapping[str, Any],
        *,
        resource: Mapping[str, Any],
        code: str,
        display: Any,
        panel_code: str | None,
        status: str | None,
        moment: Moment | str,
    ) -> ObservationRecord:
        quantity = element.get("valueQuantity")
        quantity = quantity if isinstance(quantity, dict) else {}
        value = _decimal(quantity.get("value"))
        if value is None and "valueInteger" in element:
            value = _decimal(element.get("valueInteger"))
        has_value = value is not None
        comparator = quantity.get("comparator")
        unit = _quantity_unit(quantity) if quantity else None
        candidates: list[tuple[Decimal | None, str | None, bool]] = []
        ranges = element.get("referenceRange")
        for entry in ranges if isinstance(ranges, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("high"), dict):
                continue
            range_type = _status_code(entry.get("type"), _RANGE_TYPES)
            if range_type not in (None, "normal"):
                continue
            qualified = bool(entry.get("appliesTo")) or entry.get("age") is not None
            candidates.append(
                (_decimal(entry["high"].get("value")), _quantity_unit(entry["high"]), qualified)
            )
        # One unqualified limit is used; sex- or age-specific or disagreeing limits are
        # left to the clinician rather than picked by array order.
        state = "none"
        high: Decimal | None = None
        high_unit: str | None = None
        if candidates:
            distinct = {(value, unit) for value, unit, _ in candidates}
            if len(distinct) == 1 and not any(qualified for *_, qualified in candidates):
                state = "ok"
                high, high_unit = candidates[0][0], candidates[0][1]
            else:
                state = "ambiguous"
        encounter = resource.get("encounter")
        reference = encounter.get("reference") if isinstance(encounter, dict) else None
        return ObservationRecord(
            resource_id=self.resource_id(resource),
            code=code,
            display=self.text(display),
            panel_code=panel_code,
            status=status,
            moment=moment,
            value=value,
            has_value=has_value,
            comparator=comparator if isinstance(comparator, str) else None,
            unit=unit,
            unit_label=self.text(unit),
            data_absent=element.get("dataAbsentReason") is not None,
            reference_high=high,
            reference_high_unit=high_unit,
            reference_high_unit_label=self.text(high_unit),
            reference_high_state=state,
            encounter=reference if isinstance(reference, str) and reference else None,
        )

    def observations(self, resource: Mapping[str, Any]) -> list[ObservationRecord]:
        """Readings of an Observation: its own value and each LOINC-coded component."""
        raw_status = resource.get("status")
        status = raw_status.strip().lower() if isinstance(raw_status, str) else None
        if status is not None and status not in _OBSERVATION_STATUSES:
            status = "unrecognized"
        moment = _observation_moment(resource, self._tz)
        own = self.loinc_codes(resource.get("code"))
        readings = [
            self._reading(
                resource,
                resource=resource,
                code=code,
                display=display or _concept_text(resource.get("code")),
                panel_code=None,
                status=status,
                moment=moment,
            )
            for code, display in own
        ]
        components = resource.get("component")
        for component in components if isinstance(components, list) else []:
            if not isinstance(component, dict):
                continue
            for code, display in self.loinc_codes(component.get("code")):
                readings.append(
                    self._reading(
                        component,
                        resource=resource,
                        code=code,
                        display=display or _concept_text(component.get("code")),
                        panel_code=(
                            own[0][0] if own and _LOINC_CODE.fullmatch(own[0][0]) else None
                        ),
                        status=status,
                        moment=moment,
                    )
                )
        return readings

    def condition(self, resource: Mapping[str, Any]) -> ConditionRecord:
        concept = resource.get("code")
        codings = concept.get("coding") if isinstance(concept, dict) else None
        found: list[tuple[str, str, str | None]] = []
        for coding in codings if isinstance(codings, list) else []:
            if not isinstance(coding, dict):
                continue
            key = code_key(coding.get("system"), coding.get("code"))
            if key is not None and key[0] in (SNOMED, ICD10CM):
                found.append((key[0], key[1], self.text(coding.get("display"))))
        recorded: Moment | None = None
        period = resource.get("onsetPeriod")
        for element, value in (
            ("onsetDateTime", resource.get("onsetDateTime")),
            ("onsetPeriod.start", period.get("start") if isinstance(period, dict) else None),
            ("recordedDate", resource.get("recordedDate")),
        ):
            parsed = _moment(value, element, self._tz, partial=True)
            if isinstance(parsed, Moment):
                recorded = parsed
                break
        return ConditionRecord(
            resource_id=self.resource_id(resource),
            codings=tuple(found),
            clinical_status=_status_code(
                resource.get("clinicalStatus"), _CLINICAL_ACTIVE | _CLINICAL_INACTIVE
            ),
            verification_status=_status_code(resource.get("verificationStatus"), _VERIFICATION),
            recorded=recorded,
        )

    def medication_period(self, resource: Mapping[str, Any]) -> tuple[Moment | None, ...]:
        """(start, end) of a medication: authoredOn or the effective start, period end."""
        period = resource.get("effectivePeriod")
        period = period if isinstance(period, dict) else {}
        start: Moment | None = None
        for element, value in (
            ("authoredOn", resource.get("authoredOn")),
            ("effectiveDateTime", resource.get("effectiveDateTime")),
            ("effectivePeriod.start", period.get("start")),
        ):
            parsed = _moment(value, element, self._tz, partial=True)
            if isinstance(parsed, Moment):
                start = parsed
                break
        end = _moment(period.get("end"), "effectivePeriod.end", self._tz, partial=True)
        return start, end if isinstance(end, Moment) else None


def _concept_text(concept: Any) -> str | None:
    text = concept.get("text") if isinstance(concept, dict) else None
    return text if isinstance(text, str) else None


def read_patient_record(bundle: Mapping[str, Any], as_of: datetime) -> PatientRecord:
    """Validate ``bundle`` through the MCP FHIR path and read the mapping's records.

    Raises:
        FhirCalculatorInputError: When the bundle is rejected (several patients,
            out-of-scope text, unexpected structure).
    """
    try:
        return _read(bundle, as_of)
    except ToolInputError as exc:
        # Messages are fixed text plus counts (see medagent.mcp.tools); no caller text.
        raise FhirCalculatorInputError("fhir_rejected", f"FHIR data rejected: {exc}") from None
    except (AttributeError, LookupError, TypeError, ValueError) as exc:
        raise FhirCalculatorInputError(
            "fhir_rejected",
            "FHIR data could not be parsed: a resource has an unexpected structure "
            f"({type(exc).__name__}).",
        ) from None


def _read(bundle: Mapping[str, Any], as_of: datetime) -> PatientRecord:
    parsed = TOOLS_BY_NAME["parse_fhir_bundle"].handler({"bundle": dict(bundle)}).structured
    entries: list[dict[str, Any]] = list(bundle.get("entry", []))
    patient = _require_single_patient(entries)
    redact_patient = _patient_redactor(patient)

    def clean(text: str) -> str:
        return _clean_text(redact_patient(text))

    tz = as_of.tzinfo if isinstance(as_of.tzinfo, timezone) else timezone.utc
    reader = _Reader(clean, tz)
    record = PatientRecord(
        as_of=as_of,
        patient_id_hash=str(parsed["patient_id_hash"]),
        patient=patient,
        birth=_birth_range(patient.get("birthDate"), date.max) if patient else None,
    )
    links = bundle.get("link")
    record.paginated = isinstance(links, list) and any(
        isinstance(link, dict) and link.get("relation") in ("next", "previous", "prev")
        for link in links
    )
    if record.paginated:
        record.notes.append(
            "the bundle is paginated (link next/previous): resources on other pages are not "
            "seen, so problem_list_complete is ignored"
        )
    # The single-patient check validates the subjects that are present; a clinical
    # resource without one cannot be attributed to the patient. It is read only to be
    # listed under the matching inputs (never used), and a Condition among them stops
    # problem_list_complete from proving an absence.
    subjectless = 0
    for index, entry in enumerate(entries):
        resource = entry.get("resource", {})
        resource_type = resource.get("resourceType")
        attributed = _attributed(resource)
        if not attributed:
            subjectless += 1
        if resource_type == "Observation":
            identity = entry.get("fullUrl") or resource.get("id")
            for reading in reader.observations(resource):
                record.observations.setdefault(reading.code, []).append(
                    replace(
                        reading,
                        attributed=attributed,
                        entry_index=index,
                        identity=identity if isinstance(identity, str) else None,
                    )
                )
        elif resource_type == "Condition":
            condition = reader.condition(resource)
            record.conditions.append(
                condition if attributed else replace(condition, attributed=False)
            )
            if condition.verification_status in ("entered-in-error", "refuted"):
                continue
            if not attributed:
                record.unattributed_conditions += 1
            elif not _classifiable(condition):
                record.unclassifiable_conditions += 1
    if subjectless:
        record.notes.append(
            f"{subjectless} Observation, Condition or medication resource(s) have no subject "
            "reference and cannot be attributed to the patient: they are never used, matching "
            "ones are listed under the inputs' excluded (no_subject), and Conditions among them "
            "stop problem_list_complete from proving an absence"
        )

    selected, medication_notes = _select_medication_resources(entries, include_proposed=False)
    record.notes.extend(medication_notes)
    for entry, prepared in zip(
        selected, _prepare_medication_resources(selected, entries), strict=True
    ):
        name, _, _ = FhirMedicationRequestAdapter._extract_name(prepared)
        cleaned = reader.text(name)
        resource = entry.get("resource", {})
        if not isinstance(name, str) or not cleaned:
            if _attributed(resource):
                record.unnamed_medications += 1
            continue
        status = resource.get("status")
        start, end = reader.medication_period(resource)
        record.medications.append(
            MedicationRecord(
                resource_type=str(resource.get("resourceType")),
                resource_id=reader.resource_id(resource),
                name=cleaned,
                tokens=frozenset(re.findall(r"[a-z0-9]+", name.lower())),
                status=status.lower() if isinstance(status, str) else None,
                start=start,
                end=end,
                attributed=_attributed(resource),
            )
        )
    if record.unnamed_medications:
        record.notes.append(
            f"{record.unnamed_medications} current medication(s) could not be named (code-only "
            "or unresolvable reference) and are not matched to medication inputs"
        )
    if record.unclassifiable_conditions:
        record.notes.append(
            f"{record.unclassifiable_conditions} Condition(s) carry no ICD-10-CM code and no "
            "mapped SNOMED CT concept, so problem_list_complete cannot prove an absence"
        )
    return record


def _attributed(resource: Mapping[str, Any]) -> bool:
    """False for a clinical resource without a subject reference (not the patient's for sure)."""
    return resource.get("resourceType") not in _SUBJECT_TYPES or isinstance(
        resource.get("subject"), dict
    )


def _classifiable(condition: ConditionRecord) -> bool:
    """True when the mapping can tell whether a Condition belongs to each code set.

    ICD-10-CM codes are hierarchical, so a well-formed code is classified by prefix;
    SNOMED CT is matched without subsumption, so only mapped concepts are known (an
    unmapped concept could be a descendant of a mapped one).
    """
    return any(
        (system == ICD10CM and _ICD10CM_CODE.fullmatch(code) is not None)
        or (system == SNOMED and code in _MAPPED_SNOMED)
        for system, code, _ in condition.codings
    )


# ---------------------------------------------------------------------------
# Input reports
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Evidence:
    """A resource behind an input value, or one that was excluded (``reason`` set)."""

    resource_type: str
    resource_id: str | None = None
    system: str | None = None
    code: str | None = None
    display: str | None = None
    time: str | None = None
    age_hours: float | None = None
    status: str | None = None
    value: Any = None
    unit: str | None = None
    converted_value: Any = None
    converted_unit: str | None = None
    reason: str | None = None
    detail: str | None = None

    def structured(self) -> dict[str, Any]:
        return {
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "system": self.system,
            "code": self.code,
            "display": self.display,
            "time": self.time,
            "age_hours": self.age_hours,
            "status": self.status,
            "value": self.value,
            "unit": self.unit,
            "converted_value": self.converted_value,
            "converted_unit": self.converted_unit,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class InputReport:
    """How one calculator input was filled (or why it was not)."""

    name: str
    label: str
    status: str
    rule: str
    value: Any = None
    unit: str | None = None
    source: str | None = None
    evidence: tuple[Evidence, ...] = ()
    excluded: tuple[Evidence, ...] = ()
    valid_candidates: int = 0
    reason: str | None = None
    note: str | None = None
    selected: ObservationRecord | None = None

    @property
    def known(self) -> bool:
        return self.status in ("filled", "override", "defaulted")

    def structured(self) -> dict[str, Any]:
        excluded = self.excluded[:MAX_LISTED_PER_INPUT]
        return {
            "name": self.name,
            "label": self.label,
            "status": self.status,
            "value": self.value,
            "unit": self.unit,
            "source": self.source,
            "rule": self.rule,
            "evidence": [item.structured() for item in self.evidence[:MAX_LISTED_PER_INPUT]],
            "excluded": [item.structured() for item in excluded],
            "excluded_count": len(self.excluded),
            "valid_candidates": self.valid_candidates,
            "reason": self.reason,
            "note": self.note,
        }


@dataclass(frozen=True)
class _Reading:
    """A reading that passed every check, with its canonical value.

    ``key`` decides whether two readings at the same time agree: the canonical
    value, plus the LOINC code and upper reference limit for troponin.
    """

    record: ObservationRecord
    moment: Moment
    canonical: Any
    unit: str | None
    key: tuple[Any, ...]


def _age_hours(as_of: datetime, moment: Moment) -> float:
    return round((as_of - moment.at).total_seconds() / 3600, 2)


def _excluded(
    reading: ObservationRecord, reason: str, detail: str, record: PatientRecord
) -> Evidence:
    moment = reading.moment if isinstance(reading.moment, Moment) else None
    time, age = record.when(moment)
    return Evidence(
        resource_type="Observation",
        resource_id=reading.resource_id,
        system=LOINC,
        code=reading.code,
        display=reading.display,
        time=time,
        age_hours=age,
        status=reading.status,
        value=_plain(reading.value),
        unit=reading.unit_label,
        reason=reason,
        detail=detail,
    )


def _plain(value: Decimal | None) -> float | int | None:
    if value is None:
        return None
    if value == value.to_integral_value() and abs(value) < 2**53:
        return int(value)
    return float(value)


def _canonical(
    spec: InputSpec, source: ObservationSource, allowed: tuple[str, ...] | None, reading: Any
) -> tuple[Any, str | None] | None:
    """The reading's value in the calculator's unit, or None when the unit is unsupported."""
    value: Decimal = reading.value
    unit: str | None = reading.unit
    blank = unit is None or not unit.strip()
    if source.common_unit is not None:
        converted = None if blank else convert(value, unit, source.common_unit)
        return None if converted is None else (float(converted), source.common_unit)
    if source.dimensionless:
        if blank or _unit_key(str(unit)) in {_unit_key(u) for u in SCORE_UNITS}:
            return float(value), None
        return (float(value), None) if convert(value, unit, "1") is not None else None
    if blank:
        return None
    units = [u for u in spec.units if allowed is None or u.symbol in allowed]
    key = _unit_key(str(unit))
    for candidate in units:
        keys = candidate.keys()
        if candidate.symbol == spec.unit:
            keys |= {_unit_key(s) for s in source.unit_synonyms}
        if key in keys:
            return candidate.to_canonical(float(value)), spec.unit
    for candidate in units:
        converted = convert(value, unit, candidate.symbol)
        if converted is not None:
            return candidate.to_canonical(float(converted)), spec.unit
    return None


def _reference_limit(reading: ObservationRecord, unit: str) -> float | None:
    """The reading's single unqualified upper reference limit in ``unit``, if any."""
    if reading.reference_high_state != "ok" or reading.reference_high is None:
        return None
    if not reading.reference_high_unit:
        return None
    converted = convert(reading.reference_high, reading.reference_high_unit, unit)
    return None if converted is None else float(converted)


def _check_reading(
    spec: InputSpec,
    source: ObservationSource,
    allowed: tuple[str, ...] | None,
    reading: ObservationRecord,
    record: PatientRecord,
    window: int,
) -> _Reading | Evidence:
    """Accept a reading, or explain (reason code + fixed detail) why it is excluded."""
    as_of = record.as_of
    status = reading.status
    if status == "entered-in-error":
        return _excluded(reading, "entered_in_error", "Observation.status entered-in-error", record)
    if not isinstance(reading.moment, Moment):
        detail = (
            "effective time is a partial date (year or month only)"
            if reading.moment == "imprecise_effective_time"
            else "no usable effective[x] or issued time (a time needs a UTC offset)"
        )
        return _excluded(reading, reading.moment, detail, record)
    moment = reading.moment
    if moment.at > as_of:
        return _excluded(reading, "after_as_of", "recorded after as_of", record)
    if moment.latest > as_of:
        detail = "a date without a time on the as_of date could be later than as_of"
        return _excluded(reading, "imprecise_effective_time", detail, record)
    if as_of - moment.at > timedelta(hours=window):
        # Exact, and never rounded onto the window: 24 h 10 s is "24.003 h", not "24 h".
        with localcontext(decimal_context()):
            hours = Decimal((as_of - moment.at) // timedelta(microseconds=1)) / 3_600_000_000
        age = fmt_beside(hours, (window,), trim=True)
        detail = f"recorded {age} h before as_of; the {source.category} window is {window} h"
        return _excluded(reading, "outside_window", detail, record)
    if status not in _FINAL_STATUSES:
        detail = f"Observation.status {status or 'missing'} is not final, amended or corrected"
        return _excluded(reading, "not_final", detail, record)
    if reading.data_absent:
        return _excluded(reading, "data_absent", "dataAbsentReason is present", record)
    if reading.value is None:
        return _excluded(
            reading, "no_numeric_value", "no numeric valueQuantity or valueInteger", record
        )
    if reading.comparator is not None:
        shown = reading.comparator if reading.comparator in ("<", "<=", ">=", ">") else "other"
        detail = f"valueQuantity.comparator {shown}: the value is a bound, not a measurement"
        return _excluded(reading, "comparator", detail, record)
    converted = _canonical(spec, source, allowed, reading)
    if converted is None:
        return _excluded(reading, "unsupported_unit", "unit missing or not convertible", record)
    canonical, unit = converted
    if spec.kind == "integer":
        if not float(canonical).is_integer():
            detail = (
                "not a whole number: rounding could cross a cut-off, so supply it as an "
                "override after review"
            )
            return _excluded(reading, "not_whole_number", detail, record)
        canonical = int(canonical)
    if (spec.minimum is not None and canonical < spec.minimum) or (
        spec.maximum is not None and canonical > spec.maximum
    ):
        detail = f"outside the calculator's range ({spec.range_text()})"
        return _excluded(reading, "out_of_range", detail, record)
    key: tuple[Any, ...] = (canonical,)
    if source.common_unit is not None:
        key = (canonical, reading.code, _reference_limit(reading, source.common_unit))
    return _Reading(reading, moment, canonical, unit, key)


def _evidence(reading: _Reading, record: PatientRecord) -> Evidence:
    source = reading.record
    notes = []
    if source.panel_code is not None:
        notes.append(f"component of Observation {source.panel_code}")
    if reading.moment.element == "issued":
        notes.append("time from issued (no effective[x])")
    time, age = record.when(reading.moment)
    return Evidence(
        resource_type="Observation",
        resource_id=source.resource_id,
        system=LOINC,
        code=source.code,
        display=source.display,
        time=time,
        age_hours=age,
        status=source.status,
        value=_plain(source.value),
        unit=source.unit_label,
        converted_value=reading.canonical,
        converted_unit=reading.unit,
        detail="; ".join(notes) or None,
    )


_QUALITY_REASONS = frozenset(
    {"not_final", "data_absent", "no_numeric_value", "comparator", "unsupported_unit"}
    | {"out_of_range", "conflict", "not_whole_number", "no_subject"}
)
_NO_SUBJECT = "no subject reference: it cannot be attributed to the patient"


@dataclass(frozen=True)
class MappingOptions:
    """Request options shared by every input of one evaluation."""

    lookback_hours: Mapping[str, int]
    problem_list_complete: bool = False


def _sort_excluded(items: Iterable[Evidence]) -> tuple[Evidence, ...]:
    """Most recent first; items without a time last."""
    listed = list(items)
    timed = sorted(
        (item for item in listed if item.age_hours is not None),
        key=lambda item: item.age_hours or 0.0,
    )
    return (*timed, *(item for item in listed if item.age_hours is None))


def _resolve_observation(
    spec: InputSpec, source: ObservationSource, record: PatientRecord, options: MappingOptions
) -> InputReport:
    window = options.lookback_hours[source.category]
    rule = f"{source.describe()}; window {window} h"
    valid: list[_Reading] = []
    excluded: list[tuple[ObservationRecord, Evidence]] = []
    for code in source.codes:
        for reading in record.observations.get(code.code.upper(), []):
            outcome = _check_reading(spec, source, code.units, reading, record, window)
            if isinstance(outcome, Evidence):
                excluded.append((reading, outcome))
            elif not reading.attributed:
                evidence = _evidence(outcome, record)
                excluded.append(
                    (reading, replace(evidence, reason="no_subject", detail=_NO_SUBJECT))
                )
            else:
                valid.append(outcome)
    base = InputReport(
        spec.name, spec.label, "missing", rule, source="Observation", valid_candidates=len(valid)
    )
    listed = _sort_excluded(item for _, item in excluded)
    if not valid:
        reason = (
            f"no valid Observation (LOINC {', '.join(source.code_values)}) in the last {window} h"
        )
        return replace(base, excluded=listed, reason=reason)
    valid.sort(key=lambda item: item.moment.at)
    if source.select == "earliest":
        encounters = {item.record.encounter for item in valid}
        if len(valid) > 1 and (None in encounters or len(encounters) > 1):
            return replace(
                base,
                status="needs_clinician_input",
                evidence=tuple(_evidence(item, record) for item in valid),
                excluded=listed,
                reason=f"{len(valid)} valid readings in the window are not all from one "
                "encounter, so the initial value of this presentation is unknown; choose it "
                "and supply it as an override",
            )
    pick = valid[-1] if source.select == "latest" else valid[0]
    tied = [item for item in valid if item.moment.at == pick.moment.at]
    if len({item.key for item in tied}) > 1:
        conflict = [
            replace(
                _evidence(item, record),
                reason="conflict",
                detail="a different value was recorded at the same time",
            )
            for item in tied
        ]
        return replace(
            base,
            excluded=_sort_excluded([*conflict, *listed]),
            reason="conflicting values were recorded at the same time; supply an override",
        )
    competing = [
        evidence
        for reading, evidence in excluded
        if evidence.reason in _QUALITY_REASONS
        and isinstance(reading.moment, Moment)
        and (
            reading.moment.at > pick.moment.at
            if source.select == "latest"
            else reading.moment.at < pick.moment.at
        )
    ]
    note = None
    if competing:
        which = "newer" if source.select == "latest" else "earlier"
        reasons = ", ".join(sorted({item.reason or "" for item in competing}))
        note = f"{len(competing)} {which} Observation(s) were excluded ({reasons}); review them"
    return replace(
        base,
        status="filled",
        value=pick.canonical,
        unit=pick.unit,
        evidence=(_evidence(pick, record),),
        excluded=listed,
        note=note,
        selected=pick.record,
    )


def _resolve_reference_high(
    spec: InputSpec,
    source: ReferenceHighSource,
    reports: Mapping[str, InputReport],
    record: PatientRecord,
) -> InputReport:
    rule = source.describe()
    base = InputReport(spec.name, spec.label, "missing", rule, source="Observation")
    target = reports.get(source.of)
    reading = target.selected if target is not None else None
    if target is None or target.status != "filled" or reading is None or target.unit is None:
        return replace(base, reason=f"no {source.of} Observation was selected")
    if reading.reference_high_state == "ambiguous":
        return replace(
            base,
            status="needs_clinician_input",
            reason=f"the selected {source.of} Observation has sex- or age-specific or "
            f"disagreeing reference ranges; supply {spec.name} in {target.unit}",
        )
    if reading.reference_high_state == "none" or reading.reference_high is None:
        return replace(
            base,
            reason=f"the selected {source.of} Observation has no referenceRange.high; supply "
            f"{spec.name} in {target.unit}",
        )
    value = _reference_limit(reading, target.unit)
    if value is None:
        return replace(
            base,
            reason=f"the referenceRange.high unit is missing or cannot be converted to "
            f"{target.unit}",
        )
    if (spec.minimum is not None and value < spec.minimum) or (
        spec.maximum is not None and value > spec.maximum
    ):
        return replace(base, reason=f"the referenceRange.high is outside {spec.range_text()}")
    moment = reading.moment if isinstance(reading.moment, Moment) else None
    time, _ = record.when(moment)
    evidence = Evidence(
        resource_type="Observation",
        resource_id=reading.resource_id,
        system=LOINC,
        code=reading.code,
        display=reading.display,
        time=time,
        status=reading.status,
        value=_plain(reading.reference_high),
        unit=reading.reference_high_unit_label,
        converted_value=value,
        converted_unit=target.unit,
        detail="referenceRange.high of the Observation selected for " + source.of,
    )
    return replace(base, status="filled", value=value, unit=target.unit, evidence=(evidence,))


def _icd_key(code: str) -> str:
    return code.replace(".", "").strip().upper()


def _code_set_match(code_set: CodeSet, system: str, code: str) -> str | None:
    """``match``, ``ambiguous`` (suggests but does not establish the criterion) or None."""
    if system == SNOMED:
        return "match" if any(code == concept for concept, _ in code_set.snomed) else None
    if system != ICD10CM or not _ICD10CM_CODE.fullmatch(code):
        return None
    key = _icd_key(code)
    if any(key.startswith(_icd_key(prefix)) for prefix in code_set.icd10cm_exclude):
        return None
    if any(key.startswith(_icd_key(prefix)) for prefix, _ in code_set.icd10cm):
        return "match"
    if any(start <= key[:3] <= end for start, end, _ in code_set.icd10cm_ranges):
        return "match"
    if any(key.startswith(_icd_key(prefix)) for prefix, _ in code_set.icd10cm_ambiguous):
        return "ambiguous"
    return None


def _condition_evidence(
    condition: ConditionRecord, coding: tuple[str, str, str | None], record: PatientRecord
) -> Evidence:
    system, code, display = coding
    time, age = record.when(condition.recorded)
    return Evidence(
        resource_type="Condition",
        resource_id=condition.resource_id,
        system=system,
        code=code,
        display=display,
        time=time,
        age_hours=age,
        status=condition.clinical_status,
        value=True,
    )


def _condition_match(
    source: ConditionSource, condition: ConditionRecord
) -> tuple[tuple[str, str, str | None], str, bool] | None:
    """(coding, match kind, history rules) of the first coding in the source's code sets."""
    for coding in condition.codings:
        kind = _code_set_match(source.code_set, coding[0], coding[1])
        if kind is not None:
            return coding, kind, source.history
    if source.current_code_set is not None:
        for coding in condition.codings:
            kind = _code_set_match(source.current_code_set, coding[0], coding[1])
            if kind is not None:
                return coding, kind, False
    return None


_AMBIGUOUS_REASONS = frozenset(
    {"unconfirmed", "no_clinical_status", "uncertain_onset", "ambiguous_code", "no_subject"}
)


def _condition_problem(
    condition: ConditionRecord, kind: str, history: bool, as_of: datetime
) -> tuple[str, str] | None:
    """Why a matching Condition does not count, or None when it does."""
    verification = condition.verification_status
    clinical = condition.clinical_status
    onset = condition.recorded
    if verification in ("entered-in-error", "refuted"):
        reason = "entered_in_error" if verification == "entered-in-error" else "refuted"
        return reason, f"verificationStatus {verification}"
    if not condition.attributed:
        return "no_subject", _NO_SUBJECT
    if verification in _UNCONFIRMED:
        return "unconfirmed", f"verificationStatus {verification} is not confirmed"
    if onset is not None and onset.at > as_of:
        return "after_as_of", "onset or recordedDate after as_of"
    if onset is not None and onset.latest > as_of:
        return "uncertain_onset", "the onset date is not precise enough to place it before as_of"
    if not history and clinical in _CLINICAL_INACTIVE:
        return "inactive", f"clinicalStatus {clinical}: not a current diagnosis"
    if not history and clinical not in _CLINICAL_ACTIVE:
        return "no_clinical_status", "clinicalStatus missing or unrecognized"
    if kind == "ambiguous":
        return "ambiguous_code", "the code covers this criterion and others; confirm which applies"
    return None


def _resolve_condition(
    spec: InputSpec, source: ConditionSource, record: PatientRecord, options: MappingOptions
) -> InputReport:
    base = InputReport(spec.name, spec.label, "missing", source.describe(), source="Condition")
    counted: list[Evidence] = []
    excluded: list[Evidence] = []
    ambiguous = False
    for condition in record.conditions:
        found = _condition_match(source, condition)
        if found is None:
            continue
        coding, kind, history = found
        evidence = _condition_evidence(condition, coding, record)
        problem = _condition_problem(condition, kind, history, record.as_of)
        if problem is None:
            counted.append(evidence)
        else:
            ambiguous = ambiguous or problem[0] in _AMBIGUOUS_REASONS
            excluded.append(replace(evidence, value=None, reason=problem[0], detail=problem[1]))
    base = replace(base, excluded=_sort_excluded(excluded), valid_candidates=len(counted))
    if counted:
        return replace(base, status="filled", value=True, evidence=tuple(counted))
    label = source.code_set.label
    if ambiguous:
        return replace(
            base,
            status="needs_clinician_input",
            reason=f"a matching Condition ({label}) has no subject reference, is unconfirmed, has "
            "no clinicalStatus, an imprecise onset or an ambiguous code; confirm it and supply "
            "an override",
        )
    if source.absent == ABSENT_NEEDS_CLINICIAN:
        return replace(
            base,
            status="needs_clinician_input",
            reason=f"no matching Condition ({label}), and the definition has criteria coded "
            f"diagnoses cannot show: {spec.description}",
        )
    if options.problem_list_complete and record.paginated:
        reason = (
            f"no matching Condition ({label}); the bundle is paginated, so "
            "problem_list_complete is ignored - send every page or override"
        )
    elif options.problem_list_complete and record.unattributed_conditions:
        reason = (
            f"no matching Condition ({label}), but {record.unattributed_conditions} "
            "Condition(s) have no subject reference and cannot be attributed to the patient, so "
            "the absence cannot be confirmed; fix the export or override"
        )
    elif options.problem_list_complete and record.unclassifiable_conditions:
        reason = (
            f"no matching Condition ({label}), but {record.unclassifiable_conditions} "
            "Condition(s) carry no ICD-10-CM code or mapped SNOMED CT concept, so the absence "
            "cannot be confirmed; add ICD-10-CM codings or override"
        )
    elif options.problem_list_complete:
        return replace(
            base,
            status="filled",
            value=False,
            source="problem_list",
            note=f"no matching Condition ({label}) among {len(record.conditions)} Condition "
            "resource(s); false because the caller asserted problem_list_complete",
        )
    else:
        reason = (
            f"no matching Condition ({label}); absence is not assumed - set "
            "problem_list_complete when the bundle holds the complete problem list, or override"
        )
    return replace(base, reason=reason)


def _medication_problem(medication: MedicationRecord, as_of: datetime) -> tuple[str, str] | None:
    """Why a matching current medication was not in use at ``as_of``, or None."""
    start, end = medication.start, medication.end
    if start is not None and start.at > as_of:
        return "after_as_of", "ordered or started after as_of"
    if start is not None and start.latest > as_of:
        return "uncertain_onset", "the start date is not precise enough to place it before as_of"
    if end is not None and end.latest <= as_of:
        return "ended_before_as_of", "effectivePeriod ended before as_of"
    return None


def _resolve_medication(
    spec: InputSpec, source: MedicationSource, record: PatientRecord
) -> InputReport:
    base = InputReport(
        spec.name, spec.label, "missing", source.describe(), source="MedicationRequest"
    )
    ingredients = frozenset(source.ingredients)
    counted: list[Evidence] = []
    excluded: list[Evidence] = []
    for medication in record.medications:
        if not medication.tokens & ingredients:
            continue
        time, age = record.when(medication.start)
        evidence = Evidence(
            resource_type=medication.resource_type,
            resource_id=medication.resource_id,
            display=medication.name,
            time=time,
            age_hours=age,
            status=medication.status,
            value=True,
        )
        problem = (
            ("no_subject", _NO_SUBJECT)
            if not medication.attributed
            else _medication_problem(medication, record.as_of)
        )
        if problem is None:
            counted.append(evidence)
        else:
            excluded.append(replace(evidence, value=None, reason=problem[0], detail=problem[1]))
    base = replace(base, excluded=_sort_excluded(excluded), valid_candidates=len(counted))
    if counted:
        return replace(
            base,
            status="filled",
            value=True,
            source=counted[0].resource_type,
            evidence=tuple(counted),
        )
    return replace(
        base,
        status="needs_clinician_input",
        reason=f"no current medication in use at as_of names {source.label}; brand names and "
        "unlisted ingredients are not recognised, so absence is never assumed - confirm and "
        "supply it as an override",
    )


def _resolve_patient(spec: InputSpec, source: PatientSource, record: PatientRecord) -> InputReport:
    base = InputReport(spec.name, spec.label, "missing", source.describe(), source="Patient")
    patient = record.patient
    if patient is None:
        return replace(base, reason="the bundle has no Patient resource")
    # The Patient's own id is an identifier: the response carries patient_id_hash instead.
    if source.field == "sex":
        gender = patient.get("gender")
        if gender in ("female", "male"):
            evidence = Evidence("Patient", display="Patient.gender", value=gender)
            return replace(base, status="filled", value=gender, evidence=(evidence,))
        shown = gender if gender in ("other", "unknown") else "absent"
        return replace(
            base,
            reason=f"Patient.gender is {shown}; the published equation or score uses female or "
            "male - supply sex as an override after clinical review",
        )
    on = record.as_of.date()
    birth = _birth_range(patient.get("birthDate"), on)
    if birth is None:
        return replace(base, reason="no usable Patient.birthDate on or before as_of")
    youngest, oldest = completed_years(birth.latest, on), completed_years(birth.earliest, on)
    if youngest != oldest:
        return replace(
            base,
            reason=f"Patient.birthDate is a partial date: the age at as_of is {youngest} to "
            f"{oldest} years; supply age as an override",
        )
    if (spec.minimum is not None and youngest < spec.minimum) or (
        spec.maximum is not None and youngest > spec.maximum
    ):
        return replace(
            base,
            reason=f"the age at as_of ({youngest} years) is outside this calculator's range "
            f"({spec.range_text()})",
        )
    evidence = Evidence(
        "Patient",
        display="Patient.birthDate (not returned)",
        time=on.isoformat(),
        converted_value=youngest,
        converted_unit="years",
        detail="completed years at as_of",
    )
    return replace(base, status="filled", value=youngest, unit="years", evidence=(evidence,))


def _resolve_clinician(
    spec: InputSpec, source: ClinicianSource, record: PatientRecord, options: MappingOptions
) -> InputReport:
    report = InputReport(
        spec.name,
        spec.label,
        "needs_clinician_input",
        source.describe(),
        reason=f"{source.why}; never inferred from FHIR data - supply it as an override",
    )
    if source.hint is None:
        return report
    if isinstance(source.hint, ObservationSource):
        hint = _resolve_observation(spec, source.hint, record, options)
    else:
        hint = _resolve_condition(spec, source.hint, record, MappingOptions(options.lookback_hours))
    if not hint.evidence and not hint.excluded:
        return report
    shown = f" ({_shown(hint.value, hint.unit)})" if hint.status == "filled" else ""
    return replace(
        report,
        evidence=hint.evidence,
        excluded=hint.excluded,
        valid_candidates=hint.valid_candidates,
        note=f"related FHIR data{shown} is shown for review but not used",
    )


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def _resolve(
    calculator: Calculator, record: PatientRecord, options: MappingOptions
) -> dict[str, InputReport]:
    """Map every input of ``calculator`` from the record (no overrides)."""
    mapping = MAPPINGS[calculator.id]
    reports: dict[str, InputReport] = {}
    for spec in calculator.inputs:
        source: Source = mapping[spec.name]
        if isinstance(source, PatientSource):
            reports[spec.name] = _resolve_patient(spec, source, record)
        elif isinstance(source, ObservationSource):
            reports[spec.name] = _resolve_observation(spec, source, record, options)
        elif isinstance(source, ConditionSource):
            reports[spec.name] = _resolve_condition(spec, source, record, options)
        elif isinstance(source, MedicationSource):
            reports[spec.name] = _resolve_medication(spec, source, record)
        elif isinstance(source, ClinicianSource):
            reports[spec.name] = _resolve_clinician(spec, source, record, options)
        else:
            reports[spec.name] = InputReport(spec.name, spec.label, "missing", source.describe())
    for spec in calculator.inputs:
        source = mapping[spec.name]
        if isinstance(source, ReferenceHighSource):
            reports[spec.name] = _resolve_reference_high(spec, source, reports, record)
    for spec in calculator.inputs:
        report = reports[spec.name]
        if not spec.required and not report.known:
            reports[spec.name] = replace(
                report,
                status="defaulted",
                value=spec.default,
                source="default",
                reason=None,
                note=f"the calculator default ({spec.default}) is used; {report.reason}",
            )
    return reports


def _shown(value: Any, unit: str | None) -> str:
    text = (
        fmt_exact(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else (str(value).lower() if isinstance(value, bool) else str(value))
    )
    return f"{text} {unit}" if unit else text


def _apply_overrides(
    calculator: Calculator, reports: dict[str, InputReport], overrides: Mapping[str, Any]
) -> dict[str, Any]:
    """Replace mapped values with the caller's overrides; return the raw override values.

    Raises:
        FhirCalculatorInputError: Unknown input names or invalid values (never echoed).
    """
    specs = {spec.name: spec for spec in calculator.inputs}
    problems: list[str] = []
    if any(name not in specs for name in overrides):
        problems.append(f"overrides has unexpected properties (allowed: {', '.join(specs)})")
    raw_values: dict[str, Any] = {}
    for name, raw in overrides.items():
        spec = specs.get(name)
        if spec is None:
            continue
        parsed = parse_value(spec, raw, f"overrides.{name}")
        if isinstance(parsed, str):
            problems.append(parsed)
            continue
        value, _ = parsed
        report = reports[name]
        note = None
        if report.status == "filled":
            note = (
                "the override equals the value mapped from FHIR"
                if report.value == value and type(report.value) is type(value)
                else f"the override replaces the value mapped from FHIR "
                f"({_shown(report.value, report.unit)})"
            )
        reports[name] = replace(
            report,
            status="override",
            value=value,
            unit=spec.unit,
            source="override",
            reason=None,
            note=note,
        )
        raw_values[name] = raw
    if problems:
        shown = problems[:MAX_REPORTED_PROBLEMS]
        raise FhirCalculatorInputError(
            "invalid_overrides", "Invalid overrides: " + "; ".join(shown)
        )
    mapping = MAPPINGS[calculator.id]
    for spec in calculator.inputs:
        source = mapping[spec.name]
        if not isinstance(source, ReferenceHighSource):
            continue
        target, report = reports[source.of], reports[spec.name]
        if target.status == "override" and report.status != "override":
            reports[spec.name] = replace(
                report,
                status="needs_clinician_input",
                value=None,
                unit=None,
                reason=f"{source.of} was overridden; supply {spec.name} in the same unit",
            )
        elif report.status == "override" and target.status == "filled" and target.unit:
            reports[spec.name] = replace(
                report, note=f"must use the unit of the FHIR {source.of} value ({target.unit})"
            )
    return raw_values


def _run(
    calculator: Calculator, reports: Mapping[str, InputReport], raw_overrides: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The calculator result when every required input is known, else None."""
    if any(spec.required and not reports[spec.name].known for spec in calculator.inputs):
        return None
    raw: dict[str, Any] = {}
    for spec in calculator.inputs:
        report = reports[spec.name]
        if report.status == "override":
            raw[spec.name] = raw_overrides[spec.name]
        elif report.status == "filled":
            raw[spec.name] = (
                {"value": report.value, "unit": spec.unit}
                if spec.requires_explicit_unit
                else report.value
            )
    try:
        return run_calculator(calculator.id, raw)
    except CalculatorInputError as exc:
        raise FhirCalculatorInputError("invalid_overrides", str(exc)) from None


def _names(reports: Mapping[str, InputReport], status: str) -> list[str]:
    return [name for name, report in reports.items() if report.status == status]


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Request:
    as_of: datetime
    as_of_source: str
    options: MappingOptions
    inputs_hash: str
    patient_ref_hash: str | None


def _parse_request(
    arguments: Mapping[str, Any],
    schema: Mapping[str, Any],
    path: str,
    clock: Callable[[], datetime] | None,
) -> _Request:
    problems = validate(dict(arguments), dict(schema), path)
    if problems:
        shown = problems[:MAX_REPORTED_PROBLEMS]
        more = len(problems) - len(shown)
        raise FhirCalculatorInputError(
            "invalid_arguments",
            "Invalid arguments: " + "; ".join(shown) + (f"; and {more} more" if more else ""),
        )
    if _has_lone_surrogate(arguments):
        raise FhirCalculatorInputError(
            "invalid_arguments",
            "Invalid arguments: strings must be valid Unicode (no unpaired surrogates).",
        )
    if "as_of" in arguments:
        as_of = parse_instant(arguments["as_of"])
        if as_of is None:
            raise FhirCalculatorInputError(
                "invalid_arguments",
                f"Invalid arguments: {path}.as_of must be a valid date-time with a UTC offset.",
            )
        source = "request"
    else:
        as_of = (clock or _utc_now)().astimezone(timezone.utc).replace(microsecond=0)
        source = "server_clock"
    requested = arguments.get("lookback_hours") or {}
    lookback = {
        name: int(requested.get(name, default))
        for name, (default, _) in LOOKBACK_CATEGORIES.items()
    }
    patient_ref = arguments.get("patient_ref")
    return _Request(
        as_of=as_of,
        as_of_source=source,
        options=MappingOptions(
            lookback_hours=lookback,
            problem_list_complete=bool(arguments.get("problem_list_complete", False)),
        ),
        inputs_hash=hash_pii(canonical_json(dict(arguments))),
        patient_ref_hash=hash_pii(patient_ref) if isinstance(patient_ref, str) else None,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _common(request: _Request, record: PatientRecord) -> dict[str, Any]:
    return {
        "as_of": request.as_of.isoformat(),
        "as_of_source": request.as_of_source,
        "patient_id_hash": record.patient_id_hash,
        "patient_ref_hash": request.patient_ref_hash,
        "inputs_hash": request.inputs_hash,
        "options": {
            "lookback_hours": dict(request.options.lookback_hours),
            "problem_list_complete": request.options.problem_list_complete,
        },
    }


@dataclass(frozen=True)
class FhirCalculation:
    """One calculator mapped from FHIR data, with the result when complete."""

    calculator: Calculator
    request: _Request
    record: PatientRecord
    reports: Mapping[str, InputReport]
    result: dict[str, Any] | None

    @property
    def status(self) -> str:
        return "complete" if self.result is not None else "incomplete"

    def structured(self) -> dict[str, Any]:
        """The JSON result (``CALCULATE_OUTPUT_SCHEMA``)."""
        calculator = self.calculator
        return {
            "calculator": {
                "id": calculator.id,
                "name": calculator.name,
                "version": calculator.version,
            },
            "status": self.status,
            **_common(self.request, self.record),
            "inputs": {name: report.structured() for name, report in self.reports.items()},
            "filled": _names(self.reports, "filled"),
            "overrides": _names(self.reports, "override"),
            "defaulted": _names(self.reports, "defaulted"),
            "missing": _names(self.reports, "missing"),
            "needs_clinician_input": _names(self.reports, "needs_clinician_input"),
            "result": self.result,
            "data_notes": list(self.record.notes),
            "network_used": False,
            "disclaimer": MANDATORY_DISCLAIMER,
        }

    def summary(self) -> str:
        """Human-readable text block for MCP clients; ends with the disclaimer."""
        reports = self.reports
        head = (
            f"medagent calculate_from_fhir: {self.calculator.name} is {self.status} as of "
            f"{self.request.as_of.isoformat()} for patient {self.record.patient_id_hash[:12]}… "
            f"(hashed): {len(_names(reports, 'filled'))} input(s) from FHIR, "
            f"{len(_names(reports, 'override'))} override(s)."
        )
        lines = [head]
        for report in reports.values():
            if report.status in ("filled", "override", "defaulted"):
                origin = report.source or report.status
                if report.evidence and report.evidence[0].time:
                    origin += f" {report.evidence[0].time}"
                lines.append(f"  {report.name} = {_shown(report.value, report.unit)} ({origin})")
        missing = _names(reports, "missing")
        clinician = _names(reports, "needs_clinician_input")
        if missing:
            lines.append("  missing: " + ", ".join(missing))
        if clinician:
            lines.append("  needs clinician input: " + ", ".join(clinician))
        if self.result is not None:
            band = self.result["interpretation"]
            lines.append(
                f"Result: {fmt_number(self.result['score'])} {self.result['score_unit']} -> "
                f"{band['label']} ({band['range']}). {band['description']}"
            )
        else:
            lines.append(
                "No score: supply the missing and clinician inputs as overrides (or widen the "
                "lookback windows) and call again."
            )
        lines.append(
            "Verify every input against the chart; not a substitute for clinical judgement."
        )
        lines.append(MANDATORY_DISCLAIMER)
        return "\n".join(lines)


@dataclass(frozen=True)
class CalculatorReadiness:
    """Which calculators one bundle can fill without overrides."""

    request: _Request
    record: PatientRecord
    calculators: tuple[tuple[Calculator, Mapping[str, InputReport]], ...]

    @property
    def ready(self) -> list[str]:
        return [
            calculator.id
            for calculator, reports in self.calculators
            if all(reports[s.name].known for s in calculator.inputs if s.required)
        ]

    def structured(self) -> dict[str, Any]:
        """The JSON result (``READINESS_OUTPUT_SCHEMA``)."""
        ready = set(self.ready)
        return {
            **_common(self.request, self.record),
            "count": len(self.calculators),
            "ready": [
                calculator.id for calculator, _ in self.calculators if calculator.id in ready
            ],
            "calculators": [
                {
                    "id": calculator.id,
                    "name": calculator.name,
                    "category": calculator.category,
                    "status": "ready" if calculator.id in ready else "incomplete",
                    "filled": _names(reports, "filled"),
                    "defaulted": _names(reports, "defaulted"),
                    "missing": _names(reports, "missing"),
                    "needs_clinician_input": _names(reports, "needs_clinician_input"),
                }
                for calculator, reports in self.calculators
            ],
            "data_notes": list(self.record.notes),
            "network_used": False,
            "disclaimer": MANDATORY_DISCLAIMER,
        }

    def summary(self) -> str:
        """Human-readable text block for MCP clients; ends with the disclaimer."""
        ready = self.ready
        lines = [
            f"medagent check_calculator_readiness: {len(ready)} of {len(self.calculators)} "
            f"calculator(s) can run from this bundle as of {self.request.as_of.isoformat()} "
            f"without overrides: {', '.join(ready) or 'none'}."
        ]
        for calculator, reports in self.calculators:
            if calculator.id in ready:
                continue
            gaps = [
                *(f"{name} (missing)" for name in _names(reports, "missing")),
                *(f"{name} (clinician)" for name in _names(reports, "needs_clinician_input")),
            ]
            lines.append(f"  {calculator.id}: needs {', '.join(gaps)}")
        lines.append(
            "Call calculate_from_fhir with overrides for the listed inputs to compute a score."
        )
        lines.append(MANDATORY_DISCLAIMER)
        return "\n".join(lines)


def calculate_from_fhir_request(
    arguments: Mapping[str, Any],
    *,
    calculator_id: str | None = None,
    path: str = "arguments",
    clock: Callable[[], datetime] | None = None,
) -> FhirCalculation:
    """Map and (when complete) compute one calculator from a request.

    Args:
        arguments: ``CALCULATE_INPUT_SCHEMA`` arguments (MCP), or the HTTP body
            (``FROM_FHIR_BODY_SCHEMA``) when ``calculator_id`` comes from the path.
        calculator_id: The calculator, when it is not part of ``arguments``.
        path: Prefix for validation messages (``arguments`` or ``body``).
        clock: Returns the current time when ``as_of`` is omitted (tests inject it).

    Raises:
        UnknownCalculatorError: If ``calculator_id`` is not registered.
        FhirCalculatorInputError: Invalid arguments, overrides or FHIR data; messages
            never contain caller-supplied values.
    """
    from medagent.calculators.fhir_schema import CALCULATE_INPUT_SCHEMA, FROM_FHIR_BODY_SCHEMA

    if calculator_id is None:
        schema = CALCULATE_INPUT_SCHEMA
        request = _parse_request(arguments, schema, path, clock)
        calculator = get_calculator(str(arguments["calculator_id"]))
    else:
        calculator = get_calculator(calculator_id)
        request = _parse_request(arguments, FROM_FHIR_BODY_SCHEMA, path, clock)
    record = read_patient_record(arguments["bundle"], request.as_of)
    reports = _resolve(calculator, record, request.options)
    raw_overrides = _apply_overrides(calculator, reports, arguments.get("overrides") or {})
    result = _run(calculator, reports, raw_overrides)
    calculation = FhirCalculation(calculator, request, record, reports, result)
    logger.info(
        "calculator_from_fhir",
        calculator=calculator.id,
        status=calculation.status,
        filled=len(_names(reports, "filled")),
        overrides=len(raw_overrides),
        missing=len(_names(reports, "missing")),
        needs_clinician_input=len(_names(reports, "needs_clinician_input")),
        band=result["interpretation"]["band"] if result is not None else None,
    )
    return calculation


def calculator_readiness_request(
    arguments: Mapping[str, Any],
    *,
    path: str = "arguments",
    clock: Callable[[], datetime] | None = None,
) -> CalculatorReadiness:
    """Report, for every calculator, which inputs ``arguments["bundle"]`` can fill.

    Raises:
        FhirCalculatorInputError: Invalid arguments or FHIR data (never echoed).
    """
    from medagent.calculators.fhir_schema import READINESS_INPUT_SCHEMA

    request = _parse_request(arguments, READINESS_INPUT_SCHEMA, path, clock)
    record = read_patient_record(arguments["bundle"], request.as_of)
    readiness = CalculatorReadiness(
        request,
        record,
        tuple((calc, _resolve(calc, record, request.options)) for calc in CALCULATORS),
    )
    logger.info(
        "calculator_fhir_readiness",
        calculators=len(readiness.calculators),
        ready=len(readiness.ready),
    )
    return readiness


def _arguments(
    bundle: Mapping[str, Any],
    as_of: datetime | str | None,
    lookback_hours: Mapping[str, int] | None,
    problem_list_complete: bool,
    patient_ref: str | None,
) -> dict[str, Any]:
    arguments: dict[str, Any] = {"bundle": dict(bundle)}
    if as_of is not None:
        arguments["as_of"] = as_of.isoformat() if isinstance(as_of, datetime) else as_of
    if lookback_hours:
        arguments["lookback_hours"] = dict(lookback_hours)
    if problem_list_complete:
        arguments["problem_list_complete"] = True
    if patient_ref is not None:
        arguments["patient_ref"] = patient_ref
    return arguments


def calculate_from_fhir(
    calculator_id: str,
    bundle: Mapping[str, Any],
    *,
    as_of: datetime | str | None = None,
    overrides: Mapping[str, Any] | None = None,
    lookback_hours: Mapping[str, int] | None = None,
    problem_list_complete: bool = False,
    patient_ref: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FhirCalculation:
    """Fill ``calculator_id``'s inputs from one patient's FHIR R4 Bundle and compute it.

    Args:
        calculator_id: Registered calculator id (see ``list_calculators``).
        bundle: FHIR R4 Bundle with one patient's resources.
        as_of: Evaluation time (aware datetime or RFC 3339 text); default now (UTC).
        overrides: Clinician-supplied input values; they always win and are labelled.
        lookback_hours: Window per category (``vital_signs``, ``laboratory``, ``troponin``).
        problem_list_complete: The bundle holds the complete problem list.
        patient_ref: Optional caller reference, hashed for audit linkage only.
        clock: Current-time source used when ``as_of`` is omitted.

    Returns:
        Per-input values with provenance, missing and clinician inputs, and the
        calculator result when every required input is known.

    Raises:
        UnknownCalculatorError: If ``calculator_id`` is not registered.
        FhirCalculatorInputError: Invalid arguments, overrides or FHIR data.
    """
    arguments = _arguments(bundle, as_of, lookback_hours, problem_list_complete, patient_ref)
    if overrides:
        arguments["overrides"] = dict(overrides)
    return calculate_from_fhir_request(arguments, calculator_id=calculator_id, clock=clock)


def calculator_readiness(
    bundle: Mapping[str, Any],
    *,
    as_of: datetime | str | None = None,
    lookback_hours: Mapping[str, int] | None = None,
    problem_list_complete: bool = False,
    patient_ref: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> CalculatorReadiness:
    """Report which calculators one patient's FHIR R4 Bundle can fill.

    Arguments are those of :func:`calculate_from_fhir` without the calculator and overrides.
    """
    arguments = _arguments(bundle, as_of, lookback_hours, problem_list_complete, patient_ref)
    return calculator_readiness_request(arguments, clock=clock)


__all__ = [
    "EXCLUSION_REASONS",
    "CalculatorReadiness",
    "FhirCalculation",
    "FhirCalculatorInputError",
    "UnknownCalculatorError",
    "calculate_from_fhir",
    "calculate_from_fhir_request",
    "calculator_readiness",
    "calculator_readiness_request",
]
