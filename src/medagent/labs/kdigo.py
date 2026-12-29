"""KDIGO 2012 acute kidney injury criteria on serum creatinine only (RESEARCH USE ONLY).

Recommendation 2.1.1 defines acute kidney injury by an increase in serum creatinine by
>= 0.3 mg/dL (>= 26.5 µmol/L) within 48 hours, or to >= 1.5 times baseline, known or
presumed to have occurred within the prior 7 days (or by urine volume). Table 2 stages it:
stage 1 is 1.5-1.9 times baseline or the 0.3 mg/dL increase, stage 2 is 2.0-2.9 times
baseline, stage 3 is 3.0 times baseline or an increase to >= 4.0 mg/dL (>= 353.6 µmol/L).
The guideline's rationale adds that the 4.0 mg/dL rule needs the definition to be met
first. Urine output, kidney replacement therapy and the under-18 eGFR criterion are not
assessed.

``criteria_met`` rests on results that prove it. ``criteria_not_met`` needs a supplied
baseline and no open question; everything else is ``insufficient_data`` with reasons.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from medagent.calculators.base import Citation, fmt_beside, fmt_exact
from medagent.calculators.fhir_inputs import PatientRecord, _plain
from medagent.labs.series import (
    BASELINE_WINDOW,
    MASS,
    MOLES,
    UMOL_PER_MG_DL,
    Point,
    Series,
)

MET = "criteria_met"
NOT_MET = "criteria_not_met"
INSUFFICIENT = "insufficient_data"

KDIGO_AKI = Citation(
    "KDIGO Clinical Practice Guideline for Acute Kidney Injury. Kidney Int Suppl. "
    "2012;2(1):1-138 (recommendations 2.1.1 and 2.1.2, Table 2 and its rationale).",
    url="https://kdigo.org/wp-content/uploads/2016/10/KDIGO-2012-AKI-Guideline-English.pdf",
)

RISE_WINDOW = timedelta(hours=48)
# The guideline prints both units, and 0.3 mg/dL is 26.52 µmol/L. Numbers recorded in one unit
# are held to the limit printed in it; for mixed units a rise between the two is undecided.
RISE_UMOL = Decimal("26.5")
RISE_MG_DL = Decimal("0.3")
STAGE_3_UMOL = Decimal("353.6")  # 4.0 mg/dL, exactly

NOT_ASSESSED = (
    "urine output",
    "kidney replacement therapy (dialysis)",
    "decrease in eGFR to below 35 mL/min/1.73 m2 in patients under 18",
)
BASELINE_SUPPLIED = "caller_supplied"
BASELINE_LOWEST = "lowest_in_preceding_7_days"
_BASELINE_NOTES = {
    BASELINE_SUPPLIED: (
        "The supplied baseline is used for every result; a rise from it is presumed, not "
        "shown, to have occurred within the prior 7 days."
    ),
    BASELINE_LOWEST: (
        "No baseline was supplied, so each result is compared with the lowest usable result "
        "in the 7 days before it. The patient's usual creatinine may be lower, so a stage is "
        "a minimum and the criteria are never reported as not met."
    ),
}
_SCOPE = (
    "Creatinine criteria only; urine output and dialysis were not assessed, so this does not "
    "rule acute kidney injury in or out."
)
_LOWER_THAN_BASELINE = (
    "a result from the 7 days before is below the supplied baseline, and against it the stage "
    "would be higher"
)
_EARLIER_DEFINITION = (
    "a result of 4.0 mg/dL or more follows an earlier one that met or may have met the "
    "definition, but the creatinine fell or may have fallen in between, or more than 7 days "
    "passed: it is stage 3 if both belong to one episode"
)
_NOT_WITHIN_7_DAYS = (
    "a result from 7 or more days before was already above the supplied baseline, so the rise "
    "from the baseline is not known to have occurred within 7 days"
)
_OLDER_UNKNOWN = (
    "a result from 7 or more days before could not be used, so the creatinine may already have "
    "been raised then"
)
_BETWEEN_LIMITS = (
    "a rise is at least 26.5 µmol/L but less than 0.3 mg/dL (26.52 µmol/L), and the results were "
    "recorded in different units"
)
_NO_BASELINE = "no baseline was supplied, and the usual creatinine may be lower than any result"


@dataclass(frozen=True)
class Baseline:
    """The reference for the 1.5-times criterion, in µmol/L. ``point`` is None when supplied."""

    value: Decimal
    recorded: Decimal
    unit: str | None
    units: frozenset[str]
    point: Point | None = None


@dataclass(frozen=True)
class Assessment:
    """One creatinine result against the results before it.

    ``possible_stage`` is the highest stage that the open questions in ``reasons`` allow.
    """

    point: Point
    stage: int
    possible_stage: int
    baseline: Baseline | None
    rise_from: Point | None
    established_by: Point | None
    compared_within_48_hours: bool
    reasons: tuple[str, ...]

    @property
    def status(self) -> str:
        if self.stage:
            return MET
        return INSUFFICIENT if self.reasons else NOT_MET

    @property
    def stage_is_minimum(self) -> bool:
        return 0 < self.stage < self.possible_stage


def rose(later: Point, earlier: Point | Baseline) -> bool | None:
    """An increase of >= 0.3 mg/dL (>= 26.5 µmol/L); None between the two for mixed units."""
    rise, units = later.value - earlier.value, later.units | earlier.units
    if units == MOLES:
        return rise >= RISE_UMOL
    if rise >= RISE_MG_DL * UMOL_PER_MG_DL:
        return True
    return None if units != MASS and rise >= RISE_UMOL else False


def _stage(value: Decimal, risen: bool, baseline: Decimal | None) -> int:
    def times(factor: str) -> bool:
        return baseline is not None and value >= Decimal(factor) * baseline

    if times("3") or (value >= STAGE_3_UMOL and (risen or times("1.5"))):
        return 3
    if times("2"):
        return 2
    return 1 if risen or times("1.5") else 0


def _established(every: list[Assessment], point: Point, series: Series) -> Point | None:
    """The earlier result that met the definition in the same episode as ``point``.

    It is certain only when that was at most 7 days before, no result since was lower, and
    no skipped reading since could have been.
    """
    lowest = point.value
    for item in reversed(every):
        if point.at - item.point.at > BASELINE_WINDOW or any(
            skip.may_hide_result and skip.span.first <= point.at and skip.span.last >= item.point.at
            for skip in series.skipped
        ):
            break
        lowest = min(lowest, item.point.value)
        if item.stage and lowest >= item.point.value:
            return item.point
    return None


def _reference(
    point: Point, before: list[Point], series: Series, supplied: Baseline
) -> tuple[Decimal | None, str | None]:
    """The lowest level the creatinine can be said to have had in the 7 days before ``point``.

    That is the supplied baseline (the guideline lets the rise be presumed) unless the last
    result from 7 or more days before, and every one since, was already above it, or such a
    result exists but was skipped.
    """
    long_ago = [p for p in series.points if point.at - p.at >= BASELINE_WINDOW]
    start = long_ago[-1] if long_ago else None
    unseen = any(
        item.may_hide_result
        and point.at - item.span.first >= BASELINE_WINDOW
        and (start is None or item.span.last > start.at)
        for item in series.skipped
    )
    levels = [p.value for p in before]
    if unseen:
        return max(supplied.value, min(levels)) if levels else None, _OLDER_UNKNOWN
    if start is not None:
        lowest = min([start.value, *levels])
        if lowest > supplied.value:
            return lowest, _NOT_WITHIN_7_DAYS
    return supplied.value, None


def _may_be_defined(
    every: list[Assessment], point: Point, series: Series, supplied: Baseline | None
) -> bool:
    """May any earlier result have met the definition, also one with nothing to show it?"""
    return any(item.stage or _raised(item, supplied) for item in every) or any(
        item.may_hide_result and item.span.first <= point.at for item in series.skipped
    )


def _raised(item: Assessment, supplied: Baseline | None) -> bool:
    """At least 0.3 mg/dL above the supplied baseline, with no result in the 48 hours before."""
    return (
        not item.compared_within_48_hours
        and supplied is not None
        and rose(item.point, supplied) is not False
    )


def _assess(
    index: int, series: Series, supplied: Baseline | None, every: list[Assessment]
) -> Assessment:
    point = series.points[index]
    before = [p for p in series.points[:index] if point.at - p.at <= BASELINE_WINDOW]
    recent = [p for p in before if point.at - p.at <= RISE_WINDOW]
    risen = [p for p in recent if rose(point, p)]
    between = not risen and any(rose(point, p) is None for p in recent)
    low = min(before, key=lambda p: p.value, default=None)
    established = _established(every, point, series) if point.value >= STAGE_3_UMOL else None

    def stage_against(level: Decimal | None, *, up: bool = bool(risen)) -> int:
        if established is not None:
            return 3
        return _stage(point.value, up, level)

    reasons = []
    baseline = supplied
    if supplied is None:
        if low is not None:
            unit = low.source.unit_label
            baseline = Baseline(low.value, low.recorded, unit, low.units, low)
        stage = stage_against(low.value if low else None)
        reasons.append(_NO_BASELINE)
        possible = 3
    else:
        level, doubt = _reference(point, before, series, supplied)
        stage = stage_against(level)
        possible = stage_against(supplied.value, up=bool(risen) or between or not recent)
        if doubt is not None and stage_against(supplied.value) > stage:
            reasons.append(doubt)
    if not recent:
        reasons.append("no earlier usable result is within the 48 hours before it")
    if between:
        reasons.append(_BETWEEN_LIMITS)
    hidden = sum(
        item.may_hide_result and item.span.may_overlap(point.at, BASELINE_WINDOW)
        for item in series.skipped
    )
    if hidden:
        reasons.append(f"{hidden} skipped result(s) could be from the 7 days before it")
    reasons += series.unread
    if hidden or series.unread:
        possible = 3
    from_lowest = stage_against(low.value if low else None)
    if from_lowest > stage:
        possible = max(possible, from_lowest)
        reasons.append(_LOWER_THAN_BASELINE)
    if (
        stage < 3
        and point.value >= STAGE_3_UMOL
        and _may_be_defined(every, point, series, supplied)
    ):
        possible = 3
        reasons.append(_EARLIER_DEFINITION)
    return Assessment(
        point,
        stage,
        possible,
        baseline,
        min(risen, key=lambda p: p.value, default=None),
        established if stage == 3 else None,
        bool(recent),
        tuple(reasons) if possible > stage else (),
    )


@dataclass(frozen=True)
class AkiReview:
    """The reviewed creatinine results staged one by one, with an overall status."""

    record: PatientRecord
    supplied: Baseline | None
    assessments: tuple[Assessment, ...]
    reasons: tuple[str, ...]

    @property
    def highest(self) -> Assessment | None:
        """The first result that reached the highest stage; KDIGO stages by the worst."""
        met = [item for item in self.assessments if item.stage]
        return max(met, key=lambda item: item.stage) if met else None

    @property
    def status(self) -> str:
        if self.highest is not None:
            return MET
        return INSUFFICIENT if self.reasons else NOT_MET

    @property
    def stage_is_minimum(self) -> bool:
        return self.highest is not None and bool(self.reasons)

    def summary(self) -> str:
        highest, why = self.highest, "; ".join(self.reasons)
        if highest is not None:
            least = f"at least stage {highest.stage}" if why else f"stage {highest.stage}"
            note = f" It could be higher: {why}." if why else ""
            return (
                f"KDIGO creatinine criteria met: {least}, first reached by the result of "
                f"{_time(self.record, highest.point)}.{note} {_SCOPE}"
            )
        if why:
            return f"Insufficient data, needs review: {why}. {_SCOPE}"
        return (
            f"The {len(self.assessments)} result(s) reviewed, the latest from "
            f"{_time(self.record, self.assessments[-1].point)}, do not meet the KDIGO creatinine "
            f"criteria against the supplied baseline. {_SCOPE}"
        )

    def structured(self) -> dict[str, Any]:
        highest = self.highest
        source = BASELINE_LOWEST if self.supplied is None else BASELINE_SUPPLIED
        return {
            "status": self.status,
            "stage": highest.stage if highest is not None else None,
            "stage_is_minimum": self.stage_is_minimum,
            "summary": self.summary(),
            "reasons": list(self.reasons),
            "highest": None if highest is None else _structured(highest, self.record),
            "latest": _structured(self.assessments[-1], self.record) if self.assessments else None,
            "assessments": [_structured(item, self.record) for item in self.assessments],
            "baseline_source": source,
            "baseline_note": _BASELINE_NOTES[source],
            "not_assessed": list(NOT_ASSESSED),
            "citation": KDIGO_AKI.structured(),
        }


def _unanchored(every: list[Assessment], highest: int, supplied: Baseline | None) -> list[str]:
    """Results that may have risen within 48 hours, with nothing in those hours to show it.

    The first result of any series has no earlier one. That is only accepted when a later
    result has, and when it is less than 0.3 mg/dL above the supplied baseline.
    """
    latest = every[-1]
    reasons = []
    if not latest.compared_within_48_hours and latest.possible_stage > highest:
        reasons.append("no earlier usable result is within the 48 hours before the latest one")
    raised = sum(item.possible_stage > highest and _raised(item, supplied) for item in every[:-1])
    if raised:
        reasons.append(
            f"{raised} earlier result(s) at least 0.3 mg/dL above the baseline have no usable "
            "result in the 48 hours before them"
        )
    return reasons


def review_aki(
    series: Series, record: PatientRecord, lookback: timedelta, supplied: Baseline | None
) -> AkiReview:
    """Stage every result of the reviewed period and say what could change the answer."""
    every: list[Assessment] = []
    for index in range(len(series.points)):
        every.append(_assess(index, series, supplied, every))
    assessments = tuple(item for item in every if record.as_of - item.point.at <= lookback)
    near = every[len(every) - len(series.near) :]
    highest = max((item.stage for item in assessments), default=0)
    if highest == 3:
        return AkiReview(record, supplied, assessments, ())
    reasons = []
    if any(item.stage > highest for item in near):
        reasons.append(
            "a result from the 7 days before the reviewed period reached a higher stage; use a "
            "larger lookback_days"
        )
    if assessments:
        reasons += _unanchored(near, highest, supplied)
        reasons += [
            reason
            for reason in (
                _NOT_WITHIN_7_DAYS,
                _OLDER_UNKNOWN,
                _BETWEEN_LIMITS,
                _LOWER_THAN_BASELINE,
                _EARLIER_DEFINITION,
            )
            if any(reason in item.reasons and item.possible_stage > highest for item in near)
        ]
    else:
        reasons.append("no usable serum or plasma creatinine result is in the reviewed period")
    hidden = sum(item.may_hide_result for item in series.near_skipped)
    if hidden:
        reasons.append(f"{hidden} skipped result(s) could change the answer")
    reasons += series.unread
    if supplied is None:
        reasons.append(_NO_BASELINE)
    return AkiReview(record, supplied, assessments, tuple(reasons))


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _time(record: PatientRecord, point: Point) -> str:
    return record.when(point.moment)[0] or "a withheld date"


def _shown(recorded: Decimal, unit: str | None) -> str:
    return f"{fmt_exact(recorded)} {unit or ''}".rstrip()


def _rationale(item: Assessment, record: PatientRecord) -> list[str]:
    """What the numbers meet, in the recorded units and never rounded across a cut-off."""
    point = item.point
    lines = []
    if item.rise_from is not None:
        earlier = item.rise_from
        rise = point.value - earlier.value
        if "moles" in point.units | earlier.units:
            shown = f"{fmt_beside(rise, (RISE_UMOL,), trim=True)} µmol/L (>= 26.5 µmol/L)"
        else:
            in_mass = rise / UMOL_PER_MG_DL
            shown = f"{fmt_beside(in_mass, (RISE_MG_DL,), trim=True)} mg/dL (>= 0.3 mg/dL)"
        gap = Decimal((point.at - earlier.at) // timedelta(microseconds=1)) / 3_600_000_000
        # The exact gap beside one visible time would give a withheld time away.
        hidden = None in (record.when(point.moment)[0], record.when(earlier.moment)[0])
        before = "within" if hidden else f"{fmt_beside(gap, (48,), trim=True)} h before (<="
        lines.append(
            f"rose by {shown} from {_shown(earlier.recorded, earlier.source.unit_label)} at "
            f"{_time(record, earlier)}, {before} 48 h{'' if hidden else ')'}"
        )
    if item.baseline is not None:
        ratio = point.value / item.baseline.value
        cutoffs = (Decimal("1.5"), Decimal(2), Decimal(3))
        lines.append(
            f"{fmt_beside(ratio, cutoffs, trim=True)} times the baseline of "
            f"{_shown(item.baseline.recorded, item.baseline.unit)} (cut-offs 1.5, 2.0 and 3.0)"
        )
    if item.stage and point.value >= STAGE_3_UMOL:
        when = (
            f" by the result of {_time(record, item.established_by)}" if item.established_by else ""
        )
        lines.append(f">= 4.0 mg/dL (353.6 µmol/L) with the definition met{when}: stage 3")
    return lines


def _structured(item: Assessment, record: PatientRecord) -> dict[str, Any]:
    point, baseline = item.point, item.baseline
    return {
        "time": record.when(point.moment)[0],
        "resource_id": point.source.resource_id,
        "value": _plain(point.recorded),
        "unit": point.source.unit_label,
        "value_mg_dl": float(point.value / UMOL_PER_MG_DL),
        "status": item.status,
        "stage": item.stage or None,
        "stage_is_minimum": item.stage_is_minimum,
        "rationale": _rationale(item, record),
        "reasons": list(item.reasons),
        "baseline": None
        if baseline is None
        else {
            "source": BASELINE_LOWEST if baseline.point else BASELINE_SUPPLIED,
            "value": _plain(baseline.recorded),
            "unit": baseline.unit,
            "value_mg_dl": float(baseline.value / UMOL_PER_MG_DL),
            "time": record.when(baseline.point.moment)[0] if baseline.point else None,
            "resource_id": baseline.point.source.resource_id if baseline.point else None,
        },
    }
