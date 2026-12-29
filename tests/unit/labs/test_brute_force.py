"""Random creatinine histories against a separate, plain reading of the KDIGO criteria.

Two bounds are written with fractions and without the package's code. ``proven`` counts only
what the results show, or what the guideline lets one presume without contradiction.
``conceivable`` takes every doubtful rule in favour of a higher stage. The review must state
the proven stage, call it a minimum when a higher one is conceivable, and answer "not met"
only when no stage is conceivable.
"""

from __future__ import annotations

import os
import random
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

from medagent.labs.review import review_creatinine_trend
from tests.unit.calculators.fhir_builders import bundle, obs

HISTORIES = int(os.environ.get("CREATININE_HISTORIES", "400"))
START = datetime(2026, 11, 1, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
PER_MG = Fraction(884, 10)
Row = tuple[datetime, Fraction, set[str]]


def ratio_stage(value: Fraction, base: Fraction | None, rise: bool, defined: bool) -> int:
    ratio = value / base if base else Fraction(0)
    met = rise or ratio >= Fraction(3, 2)
    if ratio >= 3 or ((met or defined) and value >= 4 * PER_MG):
        return 3
    return 2 if ratio >= 2 else int(met)


def least(units: set[str]) -> Fraction:
    """The smallest rise that may count: 0.3 mg/dL, or 26.5 µmol/L when moles are involved."""
    return Fraction("26.52") if units == {"mg/dL"} else Fraction("26.5")


def bounds(
    rows: list[Row], supplied: Fraction | None, first_is_older: bool
) -> list[tuple[int, int]]:
    """(proven, conceivable) stage of every result."""
    found: list[tuple[int, int]] = []
    for i, (time, value, units) in enumerate(rows):
        week = [v for t, v, _ in rows[:i] if time - t <= 168 * HOUR]
        sure = maybe = False
        for t, v, other in rows[:i]:
            if time - t <= 48 * HOUR:
                molar_only = units | other == {"umol/L"}
                sure |= value - v >= (Fraction("26.5") if molar_only else Fraction("26.52"))
                maybe |= value - v >= least(units | other)
        if supplied is not None and not any(time - t <= 48 * HOUR for t, *_ in rows[:i]):
            maybe |= value - supplied >= least(units | {"mg/dL"})
        lowest = min(week, default=None)
        base = lowest
        if supplied is not None:
            base = supplied
            old = [
                k
                for k in range(i)
                if time - rows[k][0] >= 168 * HOUR or (k == 0 and first_is_older)
            ]
            if old:
                base = max(base, min(v for _, v, _ in rows[old[-1] : i]))
        defined = any(
            found[k][0]
            and time - rows[k][0] <= 168 * HOUR
            and all(rows[m][1] >= rows[k][1] for m in range(k, i + 1))
            for k in range(i)
        )
        proven = ratio_stage(value, base, sure, defined)
        ever = any(high for _, high in found)
        conceivable = max(
            ratio_stage(value, b, maybe, ever) for b in (supplied, lowest, base) if b or not week
        )
        found.append((0 if i == 0 and first_is_older else proven, conceivable))
    return found


def history(rng: random.Random) -> tuple[list[dict[str, Any]], list[Row]]:
    """A drifting series in both units, some samples of which are reported in each."""
    level = rng.choice([0.6, 1.0, 1.4, 2.4, 3.3, 3.6])
    drift = rng.choice([0, 0.02, 0.05, 0.1, 0.3, -0.1])
    time, resources, rows = START, [], []
    for _ in range(rng.randint(1, 14)):
        time += rng.choice([6, 12, 24, 24, 24, 48, 49, 72, 168, 240]) * HOUR
        level = max(0.3, level + drift + rng.choice([0, 0, 0.1, -0.1, 0.2998, 0.5]))
        number = Fraction(str(round(level, rng.choice([1, 2, 4]))))
        value, units = number * PER_MG, {"mg/dL"}
        kind = rng.random()
        if kind < 0.25:
            value, units = Fraction(round(value)), {"umol/L"}
        elif kind < 0.4:
            units = {"mg/dL", "umol/L"}
        when = time.astimezone(timezone(rng.choice([-8, 0, 9]) * HOUR)).isoformat()
        for unit in sorted(units):
            shown = float(value if unit == "umol/L" else number)
            resources.append(obs("14682-9" if unit == "umol/L" else "2160-0", shown, unit, when))
        rows.append((time, value, units))
    return resources, rows


def test_random_histories_agree_with_a_separate_reading_of_the_guideline() -> None:
    rng = random.Random(20261229)
    seen: set[tuple[str, int | None]] = set()
    for _ in range(HISTORIES):
        resources, rows = history(rng)
        baseline = rng.choice([None, 0.6, 1.0, 1.4, 2.4, 3.3, 3.6])
        as_of = rows[-1][0] + 3 * HOUR
        days = rng.choice([1, 3, 10, 400])
        options: dict[str, Any] = {"as_of": as_of, "lookback_days": days}
        if baseline is not None:
            options["baseline_creatinine"] = {"value": baseline, "unit": "mg/dL"}

        result = review_creatinine_trend(bundle(*resources), **options).structured()["kdigo_aki"]
        rng.shuffle(resources)
        again = review_creatinine_trend(bundle(*resources), **options).structured()["kdigo_aki"]
        assert (again["status"], again["stage"], again["reasons"]) == (
            result["status"],
            result["stage"],
            result["reasons"],
        )

        # What is older than the period and the 7 days before it is only known by its last result.
        start = as_of - timedelta(days=days)
        old = [k for k, row in enumerate(rows) if row[0] < start - 168 * HOUR]
        known = rows[old[-1] :] if old else rows
        supplied = None if baseline is None else Fraction(str(baseline)) * PER_MG
        stages = list(zip(known, bounds(known, supplied, bool(old)), strict=True))
        stages = stages[1:] if old else stages
        reviewed = [pair for (time, *_), pair in stages if time >= start]
        context = (rows, baseline, days, result["reasons"])
        assert [item["stage"] for item in result["assessments"]] == [
            low or None for low, _ in reviewed
        ], context
        top = max(low for low, _ in reviewed)
        conceivable = max(high for _, high in (pair for _, pair in stages))
        assert result["stage"] == (top or None), context
        if conceivable > top:
            assert result["status"] == "insufficient_data" or result["stage_is_minimum"], context
        if result["status"] == "criteria_not_met":
            assert baseline is not None and conceivable == 0, context
        seen.add((result["status"], result["stage"]))
    assert seen >= {
        ("criteria_not_met", None),
        ("insufficient_data", None),
        *(("criteria_met", stage) for stage in (1, 2, 3)),
    }


def hide(resource: dict[str, Any], how: int) -> None:
    """Make a result unusable in one of six ways."""
    if how == 0:
        resource["effectiveDateTime"] = resource["effectiveDateTime"][:10]
    elif how == 1:
        del resource["effectiveDateTime"]
    elif how == 2:
        del resource["subject"]
    elif how == 3:
        del resource["valueQuantity"]["unit"]
    else:
        resource["status"] = ("preliminary", "entered-in-error")[how - 4]


def test_hiding_results_never_gives_an_answer_that_the_full_history_denies() -> None:
    rng = random.Random(381)
    for _ in range(HISTORIES):
        resources, rows = history(rng)
        for resource in resources:
            if rng.random() < 0.2:
                hide(resource, rng.randrange(6))
        baseline = rng.choice([None, 0.6, 1.0, 1.4, 2.4, 3.3, 3.6])
        as_of = rows[-1][0] + 3 * HOUR
        days = rng.choice([1, 3, 10, 400])
        options: dict[str, Any] = {"as_of": as_of, "lookback_days": days}
        if baseline is not None:
            options["baseline_creatinine"] = {"value": baseline, "unit": "mg/dL"}
        result = review_creatinine_trend(bundle(*resources), **options).structured()["kdigo_aki"]

        supplied = None if baseline is None else Fraction(str(baseline)) * PER_MG
        start = as_of - timedelta(days=days)
        full = [
            pair
            for (time, *_), pair in zip(rows, bounds(rows, supplied, False), strict=True)
            if time >= start
        ]
        proven, conceivable = max(low for low, _ in full), max(high for _, high in full)
        context = (rows, resources, baseline, days, result["reasons"])
        if result["status"] == "criteria_not_met":
            assert conceivable == 0, context
        elif result["stage"] is not None:
            assert result["stage"] <= proven, context
            assert result["stage"] == proven or result["stage_is_minimum"], context
