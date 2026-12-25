"""Change between two results of one analyte, with a reference change value (RESEARCH USE ONLY).

The reference change value (RCV) is the smallest difference between two results of
one person that exceeds what normal within-person and analytical variation explain:
``RCV% = sqrt(2) x 1.96 x sqrt(CV_analytical^2 + CV_within^2)`` (two-sided, 95%).
It is reported only for analytes with a cited within-person figure
(:mod:`medagent.labs.catalogue`); the others get absolute and percent change.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from medagent.calculators.base import fmt_beside, fmt_exact
from medagent.calculators.fhir_inputs import PatientRecord
from medagent.labs.catalogue import SOURCES_CHECKED_ON, Analyte
from medagent.labs.series import Point, Series, elapsed, reported

EXCEEDS = "exceeds_rcv"
WITHIN = "within_rcv"
NOT_AVAILABLE = "not_available"
RCV_STATUSES = (EXCEEDS, WITHIN, NOT_AVAILABLE)
CHANGE_STATUSES = ("computed", "insufficient_data")
Z_TWO_SIDED_95 = Decimal("1.96")


def _rcv(analyte: Analyte, before: Point, after: Point, supplied: Decimal | None) -> dict[str, Any]:
    """Compare the percent change with the RCV exactly, by squaring both sides."""
    result: dict[str, Any] = {
        "status": NOT_AVAILABLE,
        "percent": None,
        "cv_within_percent": None,
        "cv_analytical_percent": None,
        "cv_analytical_source": None,
        "detail": "",
        "citation": None,
        "source_checked_on": None,
    }
    variation = analyte.variation
    if variation is None:
        result["detail"] = (
            "no within-person variation figure with a verified citation is recorded for this "
            "analyte, so only the plain change is reported"
        )
        return result
    result.update(
        cv_within_percent=float(variation.cv_within),
        citation=variation.citation.structured(),
        source_checked_on=SOURCES_CHECKED_ON,
    )
    analytical = supplied if supplied is not None else variation.cv_analytical
    if analytical is None:
        result["detail"] = f"analytical variation is unknown; {variation.detail}"
        return result
    change = (after.value - before.value) * 100
    variance = 2 * Z_TWO_SIDED_95**2 * (analytical**2 + variation.cv_within**2)
    exceeds = change**2 > variance * before.value**2
    threshold = variance.sqrt()
    result.update(
        status=EXCEEDS if exceeds else WITHIN,
        percent=float(threshold),
        cv_analytical_percent=float(analytical),
        cv_analytical_source="caller_supplied" if supplied is not None else "citation",
        detail=(
            f"a change of more than {fmt_beside(threshold, (), trim=True)}% exceeds normal "
            f"within-person and analytical variation at 95%; {variation.detail}"
            if exceeds
            else f"a change of up to {fmt_beside(threshold, (), trim=True)}% can be normal "
            "within-person and analytical variation at 95%, which does not show that nothing "
            f"changed; {variation.detail}"
        ),
    )
    return result


def _direction(difference: Decimal) -> str:
    if difference == 0:
        return "unchanged"
    return "increase" if difference > 0 else "decrease"


def _change(
    series: Series,
    record: PatientRecord,
    before: Point,
    after: Point,
    analytical: Decimal | None,
    *,
    with_rcv: bool,
) -> dict[str, Any]:
    analyte = series.analyte
    gap = elapsed(before.moment, after.moment)
    base: dict[str, Any] = {
        "status": "insufficient_data",
        "from_time": record.when(before.moment)[0],
        "to_time": record.when(after.moment)[0],
        "from_value": float(reported(analyte, before.value)),
        "to_value": float(reported(analyte, after.value)),
        "unit": analyte.unit,
        "direction": None,
        "absolute": None,
        "percent": None,
        "text": "the order of the two results is unknown: a date without a time is not enough",
    }
    if gap.ordered:
        difference = after.value - before.value
        percent = difference / before.value * 100
        rcv = _rcv(analyte, before, after, analytical) if with_rcv else None
        cutoffs = [Decimal(0)]
        if rcv is not None and rcv["percent"] is not None:
            limit = Decimal(repr(rcv["percent"]))
            cutoffs += [limit, -limit]
        absolute = reported(analyte, difference)
        sign = "+" if difference > 0 else ""
        base.update(
            status="computed",
            direction=_direction(difference),
            absolute=float(absolute),
            percent=float(percent),
            text=(
                f"{sign}{fmt_beside(absolute, (Decimal(0),), trim=True)} {analyte.unit} "
                f"({sign}{fmt_beside(percent, cutoffs, places=1, trim=True)}%)"
            ),
        )
        if rcv is not None:
            base["rcv"] = rcv
    elif with_rcv:
        base["rcv"] = None
    return base


def review_change(
    series: Series, record: PatientRecord, analytical_cv: Mapping[str, Decimal]
) -> dict[str, Any]:
    """The last change (with RCV) and the change over the whole series, or None each."""
    points = series.points
    supplied = analytical_cv.get(series.analyte.id)
    if len(points) < 2:
        return {"latest_change": None, "overall_change": None}
    return {
        "latest_change": _change(series, record, points[-2], points[-1], supplied, with_rcv=True),
        "overall_change": _change(series, record, points[0], points[-1], None, with_rcv=False),
    }


_BARS = "▁▂▃▄▅▆▇█"


def sparkline(series: Series) -> str:
    """The series as one block character per result, lowest to highest."""
    values = [point.value for point in series.points]
    if not values:
        return ""
    low, spread = min(values), max(values) - min(values)
    if spread == 0:
        return _BARS[3] * len(values)
    return "".join(_BARS[int((value - low) / spread * (len(_BARS) - 1))] for value in values)


def value_list(series: Series, limit: int = 8) -> str:
    """The most recent results as recorded, oldest first, for the text summary."""
    shown = series.points[-limit:]
    parts = [f"{fmt_exact(point.recorded)}" for point in shown]
    units = {point.record.unit_label for point in shown}
    if len(units) > 1:
        parts = [
            f"{part} {point.record.unit_label}" for part, point in zip(parts, shown, strict=True)
        ]
    text = " -> ".join(parts)
    if len(units) == 1:
        text += f" {next(iter(units))}"
    hidden = len(series.points) - len(shown)
    return f"({hidden} earlier) {text}" if hidden else text
