"""One patient's creatinine results in time order (RESEARCH USE ONLY).

A result is used only when it is final, attributed to the patient, a plain number in a
known unit, and collected at a known instant. Everything else that is, or may be, a
creatinine from the reviewed time is listed with a reason. Except for exact repeats, each
such reading could hide a real result, so it stops the review from answering "criteria not
met".

A date without a time stands for any instant from the start of that day at UTC+14:00 to
its end at UTC-12:00, the extreme offsets in use. It is never compared with a result.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from medagent.calculators.fhir_inputs import (
    _FINAL_STATUSES,
    _OBSERVATION_STATUSES,
    Evidence,
    FhirCalculatorInputError,
    Moment,
    ObservationRecord,
    PatientRecord,
    _concept_text,
    _excluded,
    _moment,
    _observation_moment,
    _Reader,
)
from medagent.calculators.fhir_mapping import CREATININE
from medagent.calculators.inputs import creatinine as creatinine_input
from medagent.json_numbers import is_exact
from medagent.labs.schema import MAX_RESULTS
from medagent.mcp.tools import _clean_text, _patient_redactor
from medagent.trials.facts import _quantity_unit
from medagent.trials.units import convert

SKIP_REASONS = (
    "entered_in_error",
    "cancelled",
    "not_final",
    "no_effective_time",
    "imprecise_effective_time",
    "release_time_only",
    "effective_period",
    "data_absent",
    "no_numeric_value",
    "comparator",
    "no_subject",
    "unsupported_unit",
    "out_of_range",
    "unrecognised_code",
    "modifier_extension",
    "conflict",
    "duplicate",
)

CREATININE_CODES = frozenset(code.code for code in CREATININE.codes)
# Blood or serum creatinine codes that are not reviewed (NLM LOINC search, 2026-12-29).
OTHER_CREATININE_CODES = frozenset(
    {"21232-4", "35203-9", "38483-4", "59826-8", "77140-2", "96590-5", "101475-2"}
)
# The calculators' conversion: 1 mg/dL creatinine = 88.4 µmol/L. Values are compared in
# µmol/L because mg/dL x 88.4 is exact in decimal arithmetic and µmol/L / 88.4 is not.
UMOL_PER_MG_DL = Decimal("88.4")
_INPUT = creatinine_input()
MINIMUM_MG_DL = Decimal(str(_INPUT.minimum))
MAXIMUM_MG_DL = Decimal(str(_INPUT.maximum))

BASELINE_WINDOW = timedelta(days=7)
_EARLIEST_ZONE = timezone(timedelta(hours=14))
_LATEST_ZONE = timezone(timedelta(hours=-12))
_WITHOUT_SECONDS = re.compile(r"T\d\d:\d\d(Z|[+-]\d\d:\d\d)$")
_HISTORY = re.compile(r"/_history/[^/]*$")
_OBSERVATION_URL = re.compile(r"/Observation/([A-Za-z0-9\-.]{1,64})$")


@dataclass(frozen=True)
class Span:
    """The first and last instant at which a sample can have been collected."""

    first: datetime
    last: datetime

    def may_overlap(self, end: datetime, length: timedelta) -> bool:
        """Can the sample be from the ``length`` before ``end`` (both ends included)?"""
        return self.first <= end and end - self.last <= length


_ANY_TIME = Span(
    datetime.min.replace(tzinfo=timezone.utc), datetime.max.replace(tzinfo=timezone.utc)
)


MASS = frozenset({"mass"})
MOLES = frozenset({"moles"})


@dataclass(frozen=True)
class Point:
    """A usable result. ``value`` is exact, in µmol/L.

    ``units`` is ``MASS`` or ``MOLES``, or both when equal results at one time were recorded
    in each.
    """

    source: ObservationRecord
    moment: Moment
    value: Decimal
    recorded: Decimal
    units: frozenset[str]

    @property
    def at(self) -> datetime:
        return self.moment.at


@dataclass(frozen=True)
class Skipped:
    """A reading that was not used."""

    span: Span
    evidence: Evidence

    @property
    def may_hide_result(self) -> bool:
        return self.evidence.reason != "duplicate"


@dataclass(frozen=True)
class Series:
    """Every creatinine up to ``as_of``: usable results in time order and skipped readings.

    All of them are compared with. ``near`` and ``near_skipped`` are those from the last
    ``reach``: the reviewed period and the 7 days before it.
    """

    points: tuple[Point, ...]
    skipped: tuple[Skipped, ...]
    later: int
    unread: tuple[str, ...]
    as_of: datetime
    reach: timedelta

    @property
    def near(self) -> tuple[Point, ...]:
        return tuple(p for p in self.points if self.as_of - p.at <= self.reach)

    @property
    def near_skipped(self) -> tuple[Skipped, ...]:
        return tuple(s for s in self.skipped if s.span.may_overlap(self.as_of, self.reach))

    @property
    def outside_period(self) -> int:
        """Readings later than ``as_of`` or before the last ``reach``."""
        every = len(self.points) + len(self.skipped)
        return self.later + every - len(self.near) - len(self.near_skipped)


@dataclass(frozen=True)
class _Reading:
    entry: int
    source: ObservationRecord
    span: Span
    raw_value: Any
    comparator: Any
    problem: tuple[str, str] | None = None


def comparable(value: Decimal, unit: str | None) -> tuple[Decimal, frozenset[str]] | None:
    """``value`` in µmol/L and ``MASS`` or ``MOLES``; None for a foreign unit."""
    if unit is None or not unit.strip():
        return None
    mass = convert(value, unit, "mg/dL")
    if mass is not None:
        return mass * UMOL_PER_MG_DL, MASS
    moles = convert(value, unit, "umol/L")
    return None if moles is None else (moles, MOLES)


def plausible(value: Decimal) -> bool:
    """Is ``value`` (µmol/L) between the calculators' limits? A data check, not a range."""
    return MINIMUM_MG_DL * UMOL_PER_MG_DL <= value <= MAXIMUM_MG_DL * UMOL_PER_MG_DL


# ---------------------------------------------------------------------------
# Reading the bundle
# ---------------------------------------------------------------------------


def _without_seconds(value: Any) -> bool:
    return isinstance(value, str) and _WITHOUT_SECONDS.search(value) is not None


def _bounds(value: Any, tz: timezone) -> Span:
    """The instants a FHIR date or time can stand for; any time when it is unusable."""
    moment = _moment(value, "", tz, partial=True)
    if not isinstance(moment, Moment):
        return _ANY_TIME
    if moment.precision == "time":
        minute = timedelta(minutes=1) if _without_seconds(value) else timedelta(0)
        return Span(moment.at, moment.at + minute)
    return Span(
        moment.at.replace(tzinfo=_EARLIEST_ZONE), moment.latest.replace(tzinfo=_LATEST_ZONE)
    )


def _span(resource: Mapping[str, Any], tz: timezone) -> Span:
    for name in ("effectiveDateTime", "effectiveInstant"):
        if resource.get(name) is not None:
            return _bounds(resource[name], tz)
    period = resource.get("effectivePeriod")
    if isinstance(period, dict):
        first = _bounds(period.get("start"), tz).first
        last = _bounds(period.get("end"), tz).last
        return Span(first, last) if first <= last else _ANY_TIME
    # A sample is collected before its result is released.
    return Span(_ANY_TIME.first, _bounds(resource.get("issued"), tz).last)


def _texts(concept: Any) -> Iterator[str]:
    if isinstance(concept, dict):
        yield str(concept.get("text"))
        codings = concept.get("coding")
        for coding in codings if isinstance(codings, list) else []:
            if isinstance(coding, dict):
                yield f"{coding.get('code')} {coding.get('display')}"


def _may_be_creatinine(element: Mapping[str, Any], codes: list[tuple[str, str | None]]) -> bool:
    """Could an element without a reviewed code be a creatinine result?"""
    if codes:
        return any(code in OTHER_CREATININE_CODES for code, _ in codes)
    has_value = any(key.startswith("value") for key in element)
    if any("atinin" in text.lower() for text in _texts(element.get("code"))):
        # The heading of a panel has components instead of a value of its own.
        return has_value or not element.get("component") or "dataAbsentReason" in element
    quantity = element.get("valueQuantity")
    if not isinstance(quantity, dict):
        return False
    unit = _quantity_unit(quantity)
    return unit is None or comparable(Decimal(1), unit) is not None


def _identifiers(resource: Mapping[str, Any]) -> set[tuple[str, str]]:
    """The (system, value) pairs of a resource; an identifier without a value names nothing."""
    listed = resource.get("identifier")
    found = set()
    for item in listed if isinstance(listed, list) else [listed]:
        if isinstance(item, dict) and isinstance(value := item.get("value"), str) and value:
            system = item.get("system")
            found.add((system if isinstance(system, str) else "", value))
    return found


def _is_patients(resource: Mapping[str, Any], patient: Mapping[str, Any]) -> bool:
    """Does the subject name the Patient by reference, or by an identifier with its system?

    The shared check has already matched references. It lets an identifier without a system
    match any system, which can join two people who have the same number.
    """
    subject = resource.get("subject")
    if not isinstance(subject, dict):
        return False
    if isinstance(subject.get("reference"), str) and subject["reference"]:
        return True
    named = {pair for pair in _identifiers(subject) if pair[0]}
    return bool(named & _identifiers(patient))


def _readings(
    index: int,
    resource: Mapping[str, Any],
    reader: _Reader,
    tz: timezone,
    patient: Mapping[str, Any],
) -> Iterator[_Reading]:
    """One reading per Observation or component, however many codings it carries."""
    raw_status = resource.get("status")
    status = raw_status.strip().lower() if isinstance(raw_status, str) else None
    if status is not None and status not in _OBSERVATION_STATUSES:
        status = "unrecognized"
    moment = _observation_moment(resource, tz)
    span = _span(resource, tz)
    times = [key for key in resource if key.startswith("effective") and resource[key] is not None]
    if len(times) > 1:
        moment, span = "no_effective_time", _ANY_TIME
    elif times and _without_seconds(resource[times[0]]):
        moment = "imprecise_effective_time"
    components = resource.get("component")
    elements = [resource, *(components if isinstance(components, list) else [])]
    for element in elements:
        if not isinstance(element, dict):
            continue
        codes = reader.loinc_codes(element.get("code"))
        known = next((item for item in codes if item[0] in CREATININE_CODES), None)
        if known is None and not _may_be_creatinine(element, codes):
            continue
        code, display = known or (codes[0] if codes else ("", None))
        source = reader._reading(
            element,
            resource=resource,
            code=code,
            display=display or _concept_text(element.get("code")),
            panel_code=None,
            status=status,
            moment=moment,
        )
        quantity = element.get("valueQuantity")
        quantity = quantity if isinstance(quantity, dict) else {}
        problem = None
        if known is None:
            problem = (
                "unrecognised_code",
                "may be a creatinine: its code is missing or is not one this review reads",
            )
        elif resource.get("modifierExtension") or element.get("modifierExtension"):
            problem = "modifier_extension", "a modifierExtension may change what the result means"
        elif resource.get("focus"):
            problem = "no_subject", "Observation.focus: it may describe someone else"
        yield _Reading(
            entry=index,
            source=replace(source, attributed=_is_patients(resource, patient)),
            span=span,
            raw_value=quantity.get("value"),
            comparator=quantity.get("comparator"),
            problem=problem,
        )


def _names(concept: Any) -> set[str]:
    """The codings and the text by which two Observations can be recognised as one test."""
    if not isinstance(concept, dict):
        return set()
    codings = concept.get("coding")
    names = {
        f"{coding.get('system')}|{coding['code']}"
        for coding in (codings if isinstance(codings, list) else [])
        if isinstance(coding, dict) and isinstance(coding.get("code"), str)
    }
    text = concept.get("text")
    return names | ({text.strip().lower()} if isinstance(text, str) and text.strip() else set())


def _same_observation(
    entries: Mapping[int, Mapping[str, Any]], creatinine: set[int]
) -> list[list[int]]:
    """Groups of entries that hold the same Observation, by ``id``, ``fullUrl`` or identifier.

    Different tests of one sample often share an identifier. It groups creatinines, and an
    Observation without one only when it has the code of an Observation that holds one: a
    withdrawn panel may come without its components.
    """
    parent = {index: index for index in entries}

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    seen: dict[tuple[str, str], int] = {}
    for index, entry in entries.items():
        keys = []
        resource_id, url = entry["resource"].get("id"), entry.get("fullUrl")
        if isinstance(resource_id, str) and resource_id:
            keys.append(("id", resource_id))
        if isinstance(url, str) and url:
            url = _HISTORY.sub("", url)
            keys.append(("url", url))
            if tail := _OBSERVATION_URL.search(url):
                keys.append(("id", tail[1]))
        names = _names(entry["resource"].get("code"))
        for pair in map("|".join, _identifiers(entry["resource"])):
            if index in creatinine or not names:
                keys.append(("identifier", pair))
            keys += [("identifier and code", f"{pair}|{name}") for name in names]
        for key in keys:
            parent[find(index)] = find(seen.setdefault(key, index))
    groups: dict[int, list[int]] = {}
    for index in entries:
        groups.setdefault(find(index), []).append(index)
    return [group for group in groups.values() if len(group) > 1]


def _content(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: v for k, v in entry["resource"].items() if k not in ("id", "identifier", "meta", "text")
    }


def _withdrawn(resource: Mapping[str, Any]) -> bool:
    status = resource.get("status")
    return isinstance(status, str) and status.strip().lower() == "entered-in-error"


def _version_problems(
    entries: Mapping[int, Mapping[str, Any]], creatinine: set[int]
) -> dict[int, tuple[str, str]]:
    """Why an entry is unusable because of another copy of the same Observation."""
    problems: dict[int, tuple[str, str]] = {}
    for group in _same_observation(entries, creatinine):
        first = _content(entries[group[0]])
        if all(_content(entries[index]) == first for index in group[1:]):
            detail = "the same Observation is present more than once"
            problems.update((index, ("duplicate", detail)) for index in group[1:])
        elif any(_withdrawn(entries[index]["resource"]) for index in group):
            detail = "a version of this Observation is entered-in-error"
            problems.update((index, ("entered_in_error", detail)) for index in group)
        else:
            detail = "the same Observation is present more than once with different content"
            problems.update((index, ("conflict", detail)) for index in group)
    return problems


def _unread(bundle: Mapping[str, Any], record: PatientRecord) -> tuple[str, ...]:
    """Signs that the bundle holds or refers to results that this review cannot see."""
    entries = bundle.get("entry", [])
    found = []
    total = bundle.get("total")
    matches = sum(
        isinstance(search := entry.get("search"), dict) and search.get("mode") == "match"
        for entry in entries
    )
    if record.paginated or (isinstance(total, int) and total > matches):
        found.append("the bundle may be a part of a larger search result")
    empty = sum(not entry.get("resource") for entry in entries)
    if empty:
        found.append(f"{empty} bundle entries hold no resource")
    if any(
        entry.get("resource", {}).get("resourceType") == "OperationOutcome" for entry in entries
    ):
        found.append("the server reported a problem with the search (OperationOutcome)")
    if nested := _nested(entries):
        found.append(f"{nested} Observation(s) or Bundle(s) inside other resources were not read")
    return tuple(found)


def _nested(entries: list[Any]) -> int:
    """Observations and Bundles below the resource of an entry, at any depth."""
    count = 0
    pending = [value for entry in entries for value in entry.get("resource", {}).values()]
    pending += [value for entry in entries for key, value in entry.items() if key != "resource"]
    top = sum(entry.get("resource", {}).get("resourceType") == "Bundle" for entry in entries)
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            count += item.get("resourceType") in ("Observation", "Bundle")
            pending += item.values()
        elif isinstance(item, list):
            pending += item
    return top + count


# ---------------------------------------------------------------------------
# Usable results
# ---------------------------------------------------------------------------


def _measured(reading: _Reading) -> Point | tuple[str, str]:
    """The number at its instant, or why there is none (reason code, fixed detail)."""
    source, moment = reading.source, reading.source.moment
    if not isinstance(moment, Moment):
        if moment == "imprecise_effective_time":
            return moment, "the effective time is only a year or month, or has no seconds"
        return "no_effective_time", "no single usable effective time (a time needs a UTC offset)"
    if moment.element == "issued":
        return "release_time_only", "only the release time is recorded, not the collection time"
    if moment.element.startswith("effectivePeriod"):
        return "effective_period", "the effective time is a period, not one collection time"
    if moment.precision != "time":
        return "imprecise_effective_time", "a date without a time cannot be placed within 48 hours"
    if source.data_absent:
        return "data_absent", "dataAbsentReason is present"
    if source.value is None:
        return "no_numeric_value", "no numeric valueQuantity"
    if reading.comparator is not None:
        shown = reading.comparator if reading.comparator in ("<", "<=", ">=", ">") else "other"
        return "comparator", f"valueQuantity.comparator {shown}: a bound, not a measurement"
    converted = comparable(source.value, source.unit)
    if converted is None:
        return "unsupported_unit", "unit missing or not convertible"
    value, units = converted
    if not plausible(value):
        return "out_of_range", (
            f"not a plausible result: outside {MINIMUM_MG_DL} to {MAXIMUM_MG_DL} mg/dL"
        )
    return Point(source, moment, value, source.value, units)


def _usable(reading: _Reading) -> Point | tuple[str, str]:
    status = reading.source.status
    if status == "entered-in-error":
        return "entered_in_error", "Observation.status entered-in-error"
    if status == "cancelled":
        return "cancelled", "Observation.status cancelled"
    if status not in _FINAL_STATUSES:
        shown = status or "missing"
        return "not_final", f"Observation.status {shown} is not final, amended or corrected"
    if reading.problem is not None:
        return reading.problem
    if not reading.source.attributed:
        return "no_subject", "the subject does not name the patient by reference or identifier"
    return _measured(reading)


def _settle(
    points: list[tuple[_Reading, Point]], withdrawn: set[tuple[datetime, Decimal]]
) -> Iterator[tuple[_Reading, Point | tuple[str, str]]]:
    """Keep one point per instant; set every contradicting result aside."""
    draws: dict[datetime, list[tuple[_Reading, Point]]] = {}
    for item in points:
        draws.setdefault(item[1].at, []).append(item)
    for at, draw in draws.items():
        units = frozenset().union(*(point.units for _, point in draw))
        values = {point.value for _, point in draw}
        problem = None
        if len(values) > 1:
            problem = ("conflict", "a different value was recorded at the same time")
        elif (at, draw[0][1].value) in withdrawn:
            problem = ("conflict", "the same value at the same time was withdrawn elsewhere")
        for position, (reading, point) in enumerate(draw):
            if problem is None and position:
                yield reading, ("duplicate", "the same value is already present for this time")
            else:
                yield reading, problem or replace(point, units=units)


def build_series(bundle: Mapping[str, Any], record: PatientRecord, lookback: timedelta) -> Series:
    """Read every creatinine of ``bundle`` up to ``as_of``.

    An episode can have started long before the reviewed period, so ``lookback`` only marks
    which results are reported.

    Raises:
        FhirCalculatorInputError: More than ``MAX_RESULTS`` readings, or a number that was
            rounded when the JSON was decoded. Both are checked before any comparison.
    """
    tz = record.as_of.tzinfo if isinstance(record.as_of.tzinfo, timezone) else timezone.utc
    redact = _patient_redactor(record.patient)
    reader = _Reader(lambda text: _clean_text(redact(text)), tz)
    entries = {
        index: entry
        for index, entry in enumerate(bundle.get("entry", []))
        if entry.get("resource", {}).get("resourceType") == "Observation"
    }
    patient = record.patient or {}
    readings: list[_Reading] = []
    creatinine: set[int] = set()
    later = 0
    for index, entry in entries.items():
        for reading in _readings(index, entry["resource"], reader, tz, patient):
            creatinine.add(index)
            number = reading.source.value
            if number is not None and not is_exact(reading.raw_value, number):
                raise FhirCalculatorInputError(
                    "unsupported_precision",
                    "FHIR data rejected: a creatinine value has more digits than can be read "
                    "exactly.",
                )
            if reading.span.first > record.as_of:
                later += 1
                continue
            readings.append(reading)
            if len(readings) > MAX_RESULTS:
                raise FhirCalculatorInputError(
                    "too_many_results",
                    f"The Bundle holds more than {MAX_RESULTS} creatinine results up to as_of.",
                )

    versions = _version_problems(entries, creatinine)
    outcomes: list[tuple[_Reading, Point | tuple[str, str]]] = []
    candidates: list[tuple[_Reading, Point]] = []
    withdrawn: set[tuple[datetime, Decimal]] = set()
    for reading in readings:
        outcome = versions.get(reading.entry) or _usable(reading)
        if isinstance(outcome, Point):
            candidates.append((reading, outcome))
            continue
        outcomes.append((reading, outcome))
        if outcome[0] == "entered_in_error" and isinstance(value := _measured(reading), Point):
            withdrawn.add((value.at, value.value))
    outcomes += _settle(candidates, withdrawn)

    points = [outcome for _, outcome in outcomes if isinstance(outcome, Point)]
    skipped = []
    for reading, outcome in outcomes:
        if not isinstance(outcome, Point):
            evidence = _excluded(reading.source, *outcome, record)
            if not evidence.code:
                evidence = replace(evidence, system=None, code=None)
            skipped.append(Skipped(reading.span, evidence))
    points.sort(key=lambda point: point.at)
    skipped.sort(key=lambda item: item.span.last)
    return Series(
        tuple(points),
        tuple(skipped),
        later,
        _unread(bundle, record),
        record.as_of,
        lookback + BASELINE_WINDOW,
    )


def count_reasons(skipped: tuple[Skipped, ...]) -> dict[str, int]:
    """How many readings were skipped for each reason, in the documented order."""
    counts = dict.fromkeys(SKIP_REASONS, 0)
    for item in skipped:
        counts[str(item.evidence.reason)] += 1
    return {reason: count for reason, count in counts.items() if count}
