"""KDIGO 2012 acute kidney injury staging from serum creatinine only (RESEARCH USE ONLY).

Recommendation 2.1.1: an increase in serum creatinine by >= 0.3 mg/dL (>= 26.5 µmol/L)
within 48 hours, or to >= 1.5 times baseline, known or presumed to have occurred within
the prior 7 days. Recommendation 2.1.2 (Table 2): stage 1 is 1.5-1.9 times baseline or
the 0.3 mg/dL increase, stage 2 is 2.0-2.9 times baseline, stage 3 is 3.0 times baseline
or an increase to >= 4.0 mg/dL (>= 353.6 µmol/L); for the 4.0 mg/dL rule the definition
must be met first. The guideline's urine-output, kidney-replacement and under-18 eGFR
criteria are not assessed.

Every result is compared with the results before it, as the MIT-LCP mimic-code
``kdigo_creatinine`` / ``kdigo_stages`` concepts do, with three differences: a caller
may supply the baseline, dates without a time stay ranges, and unanswerable questions
are ``insufficient_data`` instead of stage 0. Comparisons use exact decimals.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Any

from medagent.calculators.base import fmt_beside, fmt_exact
from medagent.calculators.fhir_inputs import Moment, PatientRecord, _plain
from medagent.labs.catalogue import KDIGO_AKI, UMOL_PER_MG_DL
from medagent.labs.series import Elapsed, Point, Series, Skipped, elapsed

MET = "criteria_met"
NOT_MET = "criteria_not_met"
INSUFFICIENT = "insufficient_data"
AKI_STATUSES = (MET, NOT_MET, INSUFFICIENT)

RISE_WINDOW = timedelta(hours=48)
BASELINE_WINDOW = timedelta(days=7)
# The guideline prints both units. 0.3 mg/dL is 26.52 µmol/L, so its 26.5 µmol/L is used
# when both results were recorded in moles and 0.3 mg/dL otherwise.
RISE_MG_DL = Decimal("0.3")
RISE_UMOL = Decimal("26.5")
STAGE_3_UMOL = Decimal("4.0") * UMOL_PER_MG_DL  # 353.6 µmol/L, as printed

NOT_ASSESSED = (
    "urine output",
    "kidney replacement therapy (dialysis)",
    "decrease in eGFR to below 35 mL/min/1.73 m2 in patients under 18",
)
BASELINE_SUPPLIED = "caller_supplied"
BASELINE_LOWEST = "lowest_in_preceding_7_days"
_BASELINE_NOTES = {
    BASELINE_SUPPLIED: (
        "The caller-supplied baseline is used for every result reviewed; a rise from it is "
        "presumed, not shown, to have occurred within the prior 7 days."
    ),
    BASELINE_LOWEST: (
        "No baseline was supplied, so each result is compared with the lowest usable result in "
        "the 7 days before it. The patient's usual creatinine may be lower than that."
    ),
}
_SCOPE = (
    "Creatinine criteria only; urine output and dialysis were not assessed, so this does not "
    "rule acute kidney injury in or out."
)


_PAGINATED = "the bundle is one page of several, so results may be missing"
_CUT_OFF = (
    "the bundle has a result from before the reviewed period that could belong to the 7 days "
    "before; use a larger lookback_days"
)


@dataclass(frozen=True)
class Baseline:
    """The reference for the 1.5-times criterion. ``point`` is None when caller-supplied."""

    source: str
    value: Decimal
    recorded: Decimal
    unit: str | None
    point: Point | None = None


@dataclass(frozen=True)
class Assessment:
    """One creatinine result against the results before it."""

    point: Point
    stage: int
    possible_stage: int
    baseline: Baseline | None
    rise_from: Point | None
    reasons: tuple[str, ...]
    fell_from: tuple[int, ...] = ()
    cut_off: bool = False

    @property
    def status(self) -> str:
        if self.stage:
            return MET
        return INSUFFICIENT if self.reasons else NOT_MET


@dataclass(frozen=True)
class AkiReview:
    """The creatinine series staged result by result, with an overall status."""

    record: PatientRecord
    baseline_source: str
    assessments: tuple[Assessment, ...] = ()
    reasons: tuple[str, ...] = field(default=())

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
        highest = self.highest
        if highest is not None:
            time = _time(self.record, highest.point)
            least = "at least " if self.stage_is_minimum else ""
            open_points = f" It is a minimum: {'; '.join(self.reasons)}." if self.reasons else ""
            return (
                f"KDIGO creatinine criteria met: {least}stage {highest.stage}, first reached by "
                f"the result of {time}.{open_points} {_SCOPE}"
            )
        if self.reasons:
            return f"Insufficient data: {'; '.join(self.reasons)}. {_SCOPE}"
        against = (
            "the caller-supplied baseline"
            if self.baseline_source == BASELINE_SUPPLIED
            else "the lowest result in the 7 days before it"
        )
        return (
            f"The latest result ({_time(self.record, self.assessments[-1].point)}) does not meet "
            f"the KDIGO creatinine criteria against {against}, and no earlier result was shown "
            f"to meet them. {_SCOPE}"
        )

    def structured(self) -> dict[str, Any]:
        highest = self.highest
        return {
            "status": self.status,
            "stage": highest.stage if highest is not None else None,
            "stage_is_minimum": self.stage_is_minimum,
            "summary": self.summary(),
            "reasons": list(self.reasons),
            "highest": None if highest is None else _structured(highest, self.record),
            "latest": (
                _structured(self.assessments[-1], self.record) if self.assessments else None
            ),
            "assessments": [_structured(item, self.record) for item in self.assessments],
            "baseline_source": self.baseline_source,
            "baseline_note": _BASELINE_NOTES[self.baseline_source],
            "not_assessed": list(NOT_ASSESSED),
            "citation": KDIGO_AKI.structured(),
        }


def _time(record: PatientRecord, point: Point) -> str:
    return record.when(point.moment)[0] or "a withheld date"


def _rose(point: Point, earlier: Point) -> bool:
    """An increase of >= 0.3 mg/dL, or >= 26.5 µmol/L when both were recorded in moles."""
    needed = RISE_UMOL if point.in_umol and earlier.in_umol else RISE_MG_DL * UMOL_PER_MG_DL
    return point.value - earlier.value >= needed


def _stage(value: Decimal, rose: bool, baseline: Decimal | None) -> int:
    def times(factor: str) -> bool:
        return baseline is not None and value >= Decimal(factor) * baseline

    if times("3"):
        return 3
    if value >= STAGE_3_UMOL and (rose or times("1.5")):
        return 3
    if times("2"):
        return 2
    return 1 if rose or times("1.5") else 0


def _could_precede(item: Skipped, point: Point) -> bool:
    """Could a skipped result that may hide a value be in the 7 days before ``point``?"""
    if not item.may_hide_result:
        return False
    return item.moment is None or (
        elapsed(item.moment, point.moment).within(BASELINE_WINDOW) is not False
    )


def _before_period(series: Series) -> tuple[Moment, ...]:
    """The last timed and the last dated result before the reviewed period.

    They are the nearest to the reviewed results, so no older one needs a comparison.
    """
    latest: dict[str, Moment] = {}
    for item in series.skipped:
        if item.evidence.reason == "outside_window" and item.moment is not None:
            known = latest.get(item.moment.precision)
            if known is None or item.moment.at > known.at:
                latest[item.moment.precision] = item.moment
    return tuple(latest.values())


def _assess(
    index: int,
    series: Series,
    supplied: Baseline | None,
    before_period: Sequence[Moment],
    *,
    paginated: bool,
) -> Assessment:
    point = series.points[index]
    proven: list[tuple[Point, Elapsed]] = []
    possible: list[tuple[Point, Elapsed]] = []
    higher: list[int] = []
    for other_index in _neighbours(series.points, index):
        other = series.points[other_index]
        gap = elapsed(other.moment, point.moment)
        within = gap.within(BASELINE_WINDOW)
        if within is not False:
            possible.append((other, gap))
            if other.value >= Decimal("1.5") * point.value:
                higher.append(other_index)
            if within:
                proven.append((other, gap))

    recent = [p for p, gap in proven if gap.within(RISE_WINDOW)]
    maybe_recent = [p for p, gap in possible if gap.within(RISE_WINDOW) is not False]
    risen = [p for p in recent if _rose(point, p)]
    rise_from = min(risen, key=lambda p: p.value) if risen else None

    baseline = supplied
    lowest = supplied.value if supplied is not None else None
    if supplied is None:
        if proven:
            low = min((p for p, _ in proven), key=lambda p: p.value)
            baseline = Baseline(
                BASELINE_LOWEST, low.value, low.recorded, low.record.unit_label, low
            )
        if possible:
            lowest = min(p.value for p, _ in possible)
    stage = _stage(point.value, rise_from is not None, baseline.value if baseline else None)
    possible_stage = _stage(point.value, any(_rose(point, p) for p in maybe_recent), lowest)

    reasons = []
    if possible_stage > stage:
        reasons.append(
            f"stage {possible_stage} would be met, but a date without a time cannot prove the "
            "order of the results or the 48-hour or 7-day window"
        )
    if not recent:
        reasons.append("no earlier result is known to be within the 48 hours before")
    if baseline is None:
        reasons.append("no baseline: none was supplied and none is known in the 7 days before")
    hidden = sum(_could_precede(item, point) for item in series.skipped)
    if hidden:
        reasons.append(f"{hidden} skipped result(s) could belong to the 7 days before")
    needed = BASELINE_WINDOW if supplied is None else RISE_WINDOW
    cut_off = any(
        elapsed(moment, point.moment).within(needed) is not False for moment in before_period
    )
    if cut_off:
        reasons.append(_CUT_OFF)
    if paginated:
        reasons.append(_PAGINATED)
    return Assessment(
        point,
        stage,
        possible_stage,
        baseline,
        rise_from,
        tuple(reasons),
        tuple(higher) if supplied is None else (),
        cut_off,
    )


def _neighbours(points: Sequence[Point], index: int) -> list[int]:
    """Indexes of the results that could lie in the 7 days before ``points[index]``.

    ``points`` is sorted by the start of each moment. The instants a date can stand for lie
    within 3 days of that start, so results further away need no comparison.
    """
    margin = timedelta(days=3)
    at = points[index].moment.at
    found = []
    for other in range(index - 1, -1, -1):
        if at - points[other].moment.at > BASELINE_WINDOW + margin:
            break
        found.append(other)
    for other in range(index + 1, len(points)):
        if points[other].moment.at - at > margin:
            break
        found.append(other)
    return found


def review_aki(series: Series, record: PatientRecord, supplied: Baseline | None) -> AkiReview:
    """Stage every creatinine result and summarise the series.

    ``criteria_not_met`` needs an answer for the latest result and no sign that an
    earlier rise was missed; otherwise the status is ``insufficient_data``. When the
    criteria are met, ``reasons`` say why the true stage could be higher.
    """
    source = BASELINE_SUPPLIED if supplied is not None else BASELINE_LOWEST
    if not series.points:
        reason = "no usable serum or plasma creatinine result in the reviewed period"
        return AkiReview(record, source, reasons=(reason,))
    before_period = _before_period(series)
    assessments = tuple(
        _assess(index, series, supplied, before_period, paginated=record.paginated)
        for index in range(len(series.points))
    )
    highest = max(item.stage for item in assessments)
    latest = assessments[-1]
    reasons = [] if highest else list(latest.reasons)
    # The latest result already explains itself when nothing was met.
    undated = assessments if highest else assessments[:-1]
    if any(item.possible_stage > max(highest, item.stage) for item in undated):
        reasons.append(
            "a result may meet a higher stage, but a date without a time cannot prove it"
            if highest
            else "an earlier result may meet the criteria, but a date without a time cannot "
            "prove it"
        )
    hidden = sum(
        item.may_hide_result
        and item.moment is not None
        and (bool(highest) or elapsed(latest.point.moment, item.moment).ordered is not False)
        for item in series.skipped
    ) + (sum(item.may_hide_result and item.moment is None for item in series.skipped))
    if hidden:
        reasons.append(
            f"{hidden} skipped result(s) could change the stage"
            if highest
            else f"{hidden} skipped result(s) could be newer than the latest usable one"
        )
    if highest and any(item.cut_off for item in assessments):
        reasons.append(_CUT_OFF)
    if highest and record.paginated:
        reasons.append(_PAGINATED)
    if any(
        _stage(series.points[index].value, False, item.point.value) > assessments[index].stage
        for item in assessments
        for index in item.fell_from
    ):
        reasons.append(
            "a result fell to two thirds or less of one from the 7 days before it, so that "
            "earlier result may have been further above the usual creatinine than shown; "
            "supply a baseline"
        )
    return AkiReview(record, source, assessments, tuple(dict.fromkeys(reasons)))


def _hours(gap: Elapsed) -> str:
    hours = Decimal(gap.minimum // timedelta(microseconds=1)) / 3_600_000_000
    return fmt_beside(hours, (48,), trim=True)


def _shown(recorded: Decimal, unit: str | None) -> str:
    return f"{fmt_exact(recorded)} {unit or ''}".rstrip()


def _rationale(item: Assessment, record: PatientRecord) -> list[str]:
    """What the numbers meet, in the recorded units and never rounded across a cut-off."""
    point = item.point
    lines = []
    if item.rise_from is not None:
        earlier = item.rise_from
        rise = point.value - earlier.value
        if point.in_umol and earlier.in_umol:
            shown = f"{fmt_beside(rise, (RISE_UMOL,), trim=True)} µmol/L (>= 26.5 µmol/L)"
        else:
            in_mass = rise / UMOL_PER_MG_DL
            shown = f"{fmt_beside(in_mass, (RISE_MG_DL,), trim=True)} mg/dL (>= 0.3 mg/dL)"
        lines.append(
            f"rose by {shown} from {_shown(earlier.recorded, earlier.record.unit_label)} at "
            f"{_time(record, earlier)}, {_hours(elapsed(earlier.moment, point.moment))} h before "
            "(<= 48 h)"
        )
    if item.baseline is not None:
        ratio = point.value / item.baseline.value
        cutoffs = (Decimal("1.5"), Decimal(2), Decimal(3))
        lines.append(
            f"{fmt_beside(ratio, cutoffs, trim=True)} times the baseline of "
            f"{_shown(item.baseline.recorded, item.baseline.unit)} (cut-offs 1.5, 2.0 and 3.0)"
        )
    if item.stage and point.value >= STAGE_3_UMOL:
        lines.append(">= 4.0 mg/dL (353.6 µmol/L) with the definition met: stage 3")
    return lines


def _structured(item: Assessment, record: PatientRecord) -> dict[str, Any]:
    point, baseline = item.point, item.baseline
    return {
        "time": record.when(point.moment)[0],
        "resource_id": point.record.resource_id,
        "value": _plain(point.recorded),
        "unit": point.record.unit_label,
        "value_mg_dl": float(point.value / UMOL_PER_MG_DL),
        "status": item.status,
        "stage": item.stage or None,
        "stage_is_minimum": bool(item.stage) and item.possible_stage > item.stage,
        "rationale": _rationale(item, record),
        "reasons": list(item.reasons),
        "baseline": None
        if baseline is None
        else {
            "source": baseline.source,
            "value": _plain(baseline.recorded),
            "unit": baseline.unit,
            "value_mg_dl": float(baseline.value / UMOL_PER_MG_DL),
            "time": record.when(baseline.point.moment)[0] if baseline.point else None,
            "resource_id": baseline.point.record.resource_id if baseline.point else None,
        },
    }
