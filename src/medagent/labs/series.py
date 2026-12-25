"""One time series per analyte, with every skipped reading explained (RESEARCH USE ONLY).

Readings come from :func:`medagent.calculators.fhir_inputs.read_patient_record`
(one patient, de-identified copies). A reading enters a series only when it is
final, attributed to the patient, numeric, in a convertible unit and dated by
collection time; anything else is listed with a reason. Repeats of one result are
merged and contradicting results at one time are both set aside.

A date without a time stays a range of instants (:func:`elapsed`), so it can never
prove that two results were at most 48 hours apart.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from medagent.calculators.fhir_inputs import (
    _FINAL_STATUSES,
    _NO_SUBJECT,
    Evidence,
    Moment,
    ObservationRecord,
    PatientRecord,
    _excluded,
    _plain,
)
from medagent.calculators.fhir_mapping import LOINC
from medagent.labs.catalogue import UMOL_PER_MG_DL, Analyte
from medagent.trials.units import convert

SKIP_REASONS = (
    "entered_in_error",
    "cancelled",
    "not_final",
    "no_subject",
    "no_effective_time",
    "imprecise_effective_time",
    "release_time_only",
    "effective_period",
    "after_as_of",
    "outside_window",
    "data_absent",
    "no_numeric_value",
    "comparator",
    "unsupported_unit",
    "out_of_range",
    "duplicate",
    "conflict",
)
# A skipped reading with one of these reasons may hide a real result, so a series that
# contains one cannot support "criteria not met".
HIDDEN_RESULT_REASONS = frozenset(
    {
        "not_final",
        "no_subject",
        "no_effective_time",
        "imprecise_effective_time",
        "release_time_only",
        "effective_period",
        "no_numeric_value",
        "comparator",
        "unsupported_unit",
        "out_of_range",
        "conflict",
    }
)

# A date has no time zone. Against a timed result it can be any instant from the start of
# the day at UTC+14:00 to its end at UTC-12:00, the extreme offsets in use.
_EARLIEST_ZONE = timezone(timedelta(hours=14))
_LATEST_ZONE = timezone(timedelta(hours=-12))
_DAY = timedelta(days=1)
# Two dates of one record are read in one (unknown) local zone, whose days last 23-25 h
# when daylight saving time changes.
_CLOCK_CHANGE = timedelta(hours=1)


@dataclass(frozen=True)
class Point:
    """A usable result. ``value`` is exact, in the comparison unit (creatinine: µmol/L)."""

    record: ObservationRecord
    moment: Moment
    value: Decimal
    in_umol: bool = False

    @property
    def recorded(self) -> Decimal:
        """The number exactly as recorded, in the recorded unit."""
        assert self.record.value is not None
        return self.record.value


@dataclass(frozen=True)
class Skipped:
    """A reading that was not used, with the evidence shown to the caller."""

    moment: Moment | None
    evidence: Evidence

    @property
    def may_hide_result(self) -> bool:
        return self.evidence.reason in HIDDEN_RESULT_REASONS


@dataclass(frozen=True)
class Series:
    """The usable results of one analyte in time order, and the skipped readings."""

    analyte: Analyte
    points: tuple[Point, ...]
    skipped: tuple[Skipped, ...]


@dataclass(frozen=True)
class Elapsed:
    """How long the second moment is after the first.

    ``ordered`` is True when the second is certainly later, False when it is certainly
    not, None when the recorded precision cannot tell. The true gap lies between
    ``minimum`` and ``maximum`` (equal for two timed results).
    """

    ordered: bool | None
    minimum: timedelta
    maximum: timedelta

    def within(self, window: timedelta) -> bool | None:
        """Is the second at most ``window`` later than the first? None when unknown."""
        if self.ordered is False or self.minimum > window:
            return False
        if self.minimum == window and self.maximum > window:
            return False  # a range excludes its own end points
        return True if self.ordered and self.maximum <= window else None


def _instants(moment: Moment) -> tuple[datetime, datetime]:
    if moment.precision != "day":
        return moment.at, moment.latest
    start = moment.at.replace(tzinfo=_EARLIEST_ZONE)
    return start, (moment.at + _DAY).replace(tzinfo=_LATEST_ZONE)


def elapsed(first: Moment, second: Moment) -> Elapsed:
    """The time from ``first`` to ``second``, as far as the recorded precision allows."""
    if first.precision == second.precision == "day":
        days = (second.at.date() - first.at.date()).days
        ordered = None if days == 0 else days > 0
        shortest = (days - 1) * _DAY - _CLOCK_CHANGE
        if ordered:
            shortest = max(shortest, timedelta(0))
        return Elapsed(ordered, shortest, (days + 1) * _DAY + _CLOCK_CHANGE)
    first_start, first_end = _instants(first)
    second_start, second_end = _instants(second)
    shortest, longest = second_start - first_end, second_end - first_start
    if first.precision == second.precision:
        return Elapsed(shortest > timedelta(0), shortest, longest)
    if longest <= timedelta(0):
        return Elapsed(False, shortest, longest)
    return Elapsed(True if shortest >= timedelta(0) else None, shortest, longest)


def comparable(analyte: Analyte, value: Decimal, unit: str | None) -> tuple[Decimal, bool] | None:
    """``value`` in the comparison unit, and whether it was recorded in moles.

    Creatinine is compared in µmol/L because mg/dL x 88.4 is exact in decimal
    arithmetic and µmol/L / 88.4 is not; other analytes use their reporting unit.
    None when the unit is missing or not convertible.
    """
    if unit is None or not unit.strip():
        return None
    if analyte.id == "creatinine":
        mass = convert(value, unit, "mg/dL")
        if mass is not None:
            return mass * UMOL_PER_MG_DL, False
        moles = convert(value, unit, "umol/L")
        return None if moles is None else (moles, True)
    if analyte.is_unit_synonym(unit):
        return value, False
    converted = convert(value, unit, analyte.unit)
    return None if converted is None else (converted, False)


def reported(analyte: Analyte, value: Decimal) -> Decimal:
    """A comparison value in the analyte's reporting unit, for display only."""
    return value / UMOL_PER_MG_DL if analyte.id == "creatinine" else value


def _problem(
    analyte: Analyte, reading: ObservationRecord, record: PatientRecord, lookback: timedelta
) -> tuple[str, str] | Point:
    """The usable point, or why the reading is skipped (reason code, fixed detail)."""
    status, moment = reading.status, reading.moment
    if status == "entered-in-error":
        return "entered_in_error", "Observation.status entered-in-error"
    if status == "cancelled":
        return "cancelled", "Observation.status cancelled: no result was produced"
    if not isinstance(moment, Moment):
        if moment == "imprecise_effective_time":
            return moment, "effective time is a partial date (year or month only)"
        return "no_effective_time", "no usable effective time (a time needs a UTC offset)"
    if moment.at > record.as_of:
        return "after_as_of", "recorded after as_of"
    if record.as_of - moment.at > lookback:
        return "outside_window", f"recorded more than {lookback.days} days before as_of"
    if moment.latest > record.as_of:
        return (
            "imprecise_effective_time",
            "a date without a time on the as_of date could be later than as_of",
        )
    if moment.element == "issued":
        return (
            "release_time_only",
            "only issued (when the result was released) is recorded, not the collection time",
        )
    if moment.element.startswith("effectivePeriod"):
        return "effective_period", "the effective time is a period, not one collection time"
    if status not in _FINAL_STATUSES:
        shown = status or "missing"
        return "not_final", f"Observation.status {shown} is not final, amended or corrected"
    if reading.data_absent:
        return "data_absent", "dataAbsentReason is present"
    if reading.value is None:
        return "no_numeric_value", "no numeric valueQuantity or valueInteger"
    if reading.comparator is not None:
        shown = reading.comparator if reading.comparator in ("<", "<=", ">=", ">") else "other"
        return "comparator", f"valueQuantity.comparator {shown}: a bound, not a measurement"
    if not reading.attributed:
        return "no_subject", _NO_SUBJECT
    converted = comparable(analyte, reading.value, reading.unit)
    if converted is None:
        return "unsupported_unit", "unit missing or not convertible"
    value, in_umol = converted
    shown_value = reported(analyte, value)
    if value <= 0 or not analyte.minimum <= shown_value <= analyte.maximum:
        return "out_of_range", (
            f"not a plausible result: outside {analyte.minimum} to {analyte.maximum} {analyte.unit}"
        )
    return Point(reading, moment, value, in_umol)


def _half_step(number: Decimal, coarsest: int) -> Decimal:
    exponent = number.as_tuple().exponent
    places = min(exponent if isinstance(exponent, int) else 0, coarsest)
    return Decimal(1).scaleb(places) / 2


def _same_result(first: Point, second: Point) -> bool:
    """True when two results of one draw are one result, possibly reported in two units.

    1.3 mg/dL and 115 µmol/L are the same creatinine after rounding: they agree when
    the ranges that round to the two recorded numbers overlap.
    """
    if first.in_umol == second.in_umol:
        return first.value == second.value
    mass, moles = (second, first) if first.in_umol else (first, second)
    tolerance = _half_step(mass.recorded, -1) * UMOL_PER_MG_DL + _half_step(moles.recorded, 0)
    return abs(mass.value - moles.value) <= tolerance


def _merge_repeats(
    points: Iterable[Point],
) -> tuple[list[Point], list[tuple[Point, str, str]]]:
    """Keep one point per result; set repeats and contradictions aside with a reason."""
    kept: list[Point] = []
    dropped: list[tuple[Point, str, str]] = []
    versions: dict[str, list[Point]] = {}
    unidentified: list[Point] = []
    for point in points:
        identity = point.record.identity
        (unidentified if identity is None else versions.setdefault(identity, [])).append(point)
    survivors = list(unidentified)
    for repeats in versions.values():
        first = repeats[0]
        if any(p.moment != first.moment or not _same_result(p, first) for p in repeats[1:]):
            detail = "the same Observation is present more than once with different content"
            dropped += [(point, "conflict", detail) for point in repeats]
            continue
        survivors.append(first)
        dropped += [
            (point, "duplicate", "the same Observation is present more than once")
            for point in repeats[1:]
            if point.record.entry_index != first.record.entry_index
        ]
    draws: dict[tuple[datetime, str], list[Point]] = {}
    for point in survivors:
        draws.setdefault((point.moment.at, point.moment.precision), []).append(point)
    for (_, precision), draw in draws.items():
        distinct: list[Point] = []
        for point in draw:
            twin = next((p for p in distinct if _same_result(p, point)), None)
            if twin is None:
                distinct.append(point)
            elif twin.record.entry_index != point.record.entry_index:
                detail = "the same value is already present for this analyte and time"
                dropped.append((point, "duplicate", detail))
        if len(distinct) > 1 and precision != "day":
            detail = "a different value was recorded at the same time"
            dropped += [(point, "conflict", detail) for point in distinct]
        else:
            kept += distinct
    return kept, dropped


def _evidence(analyte: Analyte, point: Point, record: PatientRecord) -> Evidence:
    source = point.record
    time, age = record.when(point.moment)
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
        converted_value=float(reported(analyte, point.value)),
        converted_unit=analyte.unit,
        detail="date without a time" if point.moment.precision == "day" else None,
    )


def point_evidence(series: Series, record: PatientRecord) -> list[Evidence]:
    """The provenance of every usable result, in time order."""
    return [_evidence(series.analyte, point, record) for point in series.points]


def build_series(analyte: Analyte, record: PatientRecord, lookback: timedelta) -> Series:
    """Sort ``analyte``'s readings into usable results and explained skips."""
    points: list[Point] = []
    skipped: list[Skipped] = []
    for code in analyte.codes:
        for reading in record.observations.get(code.code, []):
            outcome = _problem(analyte, reading, record, lookback)
            if isinstance(outcome, Point):
                points.append(outcome)
                continue
            moment = reading.moment if isinstance(reading.moment, Moment) else None
            skipped.append(Skipped(moment, _excluded(reading, *outcome, record)))
    kept, dropped = _merge_repeats(points)
    for point, reason, detail in dropped:
        evidence = replace(_evidence(analyte, point, record), reason=reason, detail=detail)
        skipped.append(Skipped(point.moment, evidence))
    kept.sort(key=lambda p: (p.moment.at, p.moment.latest, p.value))
    skipped.sort(key=lambda s: (s.moment is None, s.moment.at if s.moment else record.as_of))
    return Series(analyte, tuple(kept), tuple(skipped))


def count_reasons(skipped: Iterable[Skipped]) -> Mapping[str, int]:
    """How many readings were skipped for each reason, in the documented order."""
    counts = dict.fromkeys(SKIP_REASONS, 0)
    for item in skipped:
        counts[str(item.evidence.reason)] += 1
    return {reason: count for reason, count in counts.items() if count}
