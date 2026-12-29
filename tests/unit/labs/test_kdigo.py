"""Tests for the KDIGO creatinine staging: thresholds, windows and reported text."""

from __future__ import annotations

from decimal import Inexact, localcontext
from typing import Any

import pytest

from medagent.labs.review import review_creatinine_trend
from tests.unit.calculators.fhir_builders import bundle, obs

AS_OF = "2026-12-20T00:00:00Z"


def cr(value: Any, when: str | None, unit: str = "mg/dL", **extra: Any) -> dict[str, Any]:
    return obs("2160-0" if unit != "umol/L" else "14682-9", value, unit, when, **extra)


def aki(*resources: dict[str, Any], baseline: Any = None, unit: str = "mg/dL") -> dict[str, Any]:
    supplied = None if baseline is None else {"value": baseline, "unit": unit}
    review = review_creatinine_trend(bundle(*resources), as_of=AS_OF, baseline_creatinine=supplied)
    return dict(review.structured()["kdigo_aki"])


def verdict(result: dict[str, Any]) -> tuple[str, int | None]:
    return result["status"], result["stage"]


# ---------------------------------------------------------------------------
# Thresholds and windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        ("2026-12-10T07:59:00Z", ("criteria_met", 1)),
        ("2026-12-10T08:00:00Z", ("criteria_met", 1)),
        ("2026-12-10T08:01:00Z", ("insufficient_data", None)),
        # 08:00Z and 08:01Z written with another offset.
        ("2026-12-09T21:00:00-11:00", ("criteria_met", 1)),
        ("2026-12-09T21:01:00-11:00", ("insufficient_data", None)),
    ],
)
def test_the_48_hour_window_is_exact(second: str, expected: tuple[str, int | None]) -> None:
    """47 h 59 min and 48 h count; 48 h 1 min does not, and leaves the criterion unanswered."""
    assert verdict(aki(cr(1.0, "2026-12-08T08:00:00Z"), cr(1.3, second))) == expected


@pytest.mark.parametrize(
    ("before", "after", "unit", "expected"),
    [
        # In binary floating point 1.2 - 0.9 is 0.29999999999999993: exactly 0.3 must count.
        (0.9, 1.2, "mg/dL", 1),
        (2.0, 2.3, "mg/dL", 1),
        (4.1, 4.4, "mg/dL", 3),
        (2.0, 2.299999, "mg/dL", None),
        # The guideline prints 26.5 µmol/L, slightly less than 0.3 mg/dL (26.52 µmol/L).
        (100, 126.5, "umol/L", 1),
        (100, 126.49, "umol/L", None),
        (100, 126, "umol/L", None),
        (100, 127, "umol/L", 1),
    ],
)
def test_a_rise_of_exactly_the_threshold_counts(
    before: float, after: float, unit: str, expected: int | None
) -> None:
    first = cr(before, "2026-12-08T08:00:00Z", unit)
    result = aki(first, cr(after, "2026-12-09T08:00:00Z", unit), baseline=before, unit=unit)
    assert verdict(result) == ("criteria_met" if expected else "criteria_not_met", expected)


def test_a_rise_between_the_two_printed_limits_is_undecided_for_mixed_units() -> None:
    """0.3 mg/dL is 26.52 µmol/L, but the guideline prints 26.5. 1.0 mg/dL is 88.4 µmol/L."""

    def second(value: float) -> dict[str, Any]:
        first = cr(1.0, "2026-12-08T08:00:00Z")
        return aki(first, cr(value, "2026-12-09T08:00:00Z", "umol/L"), baseline=1.0)

    assert verdict(second(114.92)) == ("criteria_met", 1)
    assert verdict(second(114.91)) == ("insufficient_data", None)
    assert any("26.52" in reason for reason in second(114.9)["reasons"])
    assert verdict(second(114.89)) == ("criteria_not_met", None)


@pytest.mark.parametrize(
    ("baseline", "value", "stage"),
    [
        (0.7, 1.05, 1),
        (0.7, 1.0499, None),
        # In binary floating point 1.1 * 1.5 is 1.6500000000000001 and 1.1 * 3 is
        # 3.3000000000000003: exact multiples must count.
        (1.1, 1.65, 1),
        (1.1, 2.1999, 1),
        (1.1, 2.2, 2),
        (1.1, 3.2999, 2),
        (1.1, 3.3, 3),
    ],
)
def test_multiples_of_a_supplied_baseline_are_exact(
    baseline: float, value: float, stage: int | None
) -> None:
    result = aki(cr(value, "2026-12-08T08:00:00Z"), baseline=baseline)
    # Without an earlier result the 48-hour criterion stays open, so it is never "not met".
    assert verdict(result) == ("criteria_met" if stage else "insufficient_data", stage)
    assert result["baseline_source"] == "caller_supplied"


def test_a_baseline_in_moles_is_compared_exactly() -> None:
    def stage(value: float, unit: str, baseline: float) -> int | None:
        result = aki(cr(value, "2026-12-08T08:00:00Z", unit), baseline=baseline, unit="umol/L")
        return result["stage"]  # type: ignore[no-any-return]

    assert stage(106.05, "umol/L", 70.7) == 1
    assert stage(106.04, "umol/L", 70.7) is None
    # 88.4 µmol/L is exactly 1 mg/dL.
    assert stage(1.5, "mg/dL", 88.4) == 1
    assert stage(1.4999, "mg/dL", 88.4) is None


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        ("2026-12-08T08:00:00Z", "criteria_met"),
        ("2026-12-08T08:00:01Z", "insufficient_data"),
    ],
)
def test_the_observed_baseline_comes_from_the_preceding_7_days(second: str, expected: str) -> None:
    assert aki(cr(1.0, "2026-12-01T08:00:00Z"), cr(1.5, second))["status"] == expected


def test_4_mg_dl_is_stage_3_only_once_the_definition_is_met() -> None:
    def pair(before: float, after: float, unit: str = "mg/dL") -> tuple[str, int | None]:
        first = cr(before, "2026-12-08T08:00:00Z", unit)
        second = cr(after, "2026-12-09T08:00:00Z", unit)
        return verdict(aki(first, second, baseline=before, unit=unit))

    assert pair(3.9, 4.0) == ("criteria_not_met", None)
    assert pair(3.7, 4.0) == ("criteria_met", 3)
    assert pair(3.6, 3.99) == ("criteria_met", 1)
    assert pair(327.0, 353.6, "umol/L") == ("criteria_met", 3)
    assert pair(327.0, 353.5, "umol/L") == ("criteria_met", 1)


def test_4_mg_dl_is_stage_3_while_an_earlier_rise_lasts() -> None:
    """3.8 meets the definition, so 4.0 is stage 3 without a new rise of 0.3."""

    def series(*values: tuple[float, int], **options: Any) -> dict[str, Any]:
        return aki(*(cr(v, f"2026-12-{d:02d}T08:00:00Z") for v, d in values), **options)

    for options in ({"baseline": 3.5}, {}):
        result = series((3.5, 5), (3.8, 6), (4.0, 8), **options)
        assert verdict(result) == ("criteria_met", 3)
        assert "met by the result of 2026-12-06" in result["highest"]["rationale"][-1]
    # After a fall or more than 7 days, 4.0 may belong to another episode.
    for gap in (((3.5, 5), (3.8, 6), (3.75, 7), (4.0, 10)), ((3.5, 5), (3.8, 6), (4.0, 14))):
        result = series(*gap, baseline=3.5)
        assert verdict(result) == ("criteria_met", 1)
        assert result["stage_is_minimum"] is True
        assert any("one episode" in reason for reason in result["reasons"])


def test_a_slow_rise_from_a_supplied_baseline_is_not_presumed_to_be_acute() -> None:
    """1.4 to 2.1 is 1.5 times the baseline, but it took 14 days of 0.05 each."""
    slow = [cr(round(1.4 + 0.05 * d, 2), f"2026-12-{d + 1:02d}T08:00:00Z") for d in range(15)]
    result = aki(*slow, baseline=1.4)
    assert verdict(result) == ("insufficient_data", None)
    assert any("within 7 days" in reason for reason in result["reasons"])
    # Without earlier results, the guideline lets the rise be presumed.
    assert verdict(aki(*slow[-2:], baseline=1.4)) == ("criteria_met", 1)


def test_the_callers_decimal_context_changes_nothing() -> None:
    results = (cr(100, "2026-12-08T08:00:00Z", "umol/L"), cr(1.5, "2026-12-09T08:00:00Z"))
    expected = aki(*results)
    with localcontext() as context:
        context.prec = 2
        context.traps[Inexact] = True
        assert aki(*results) == expected


# ---------------------------------------------------------------------------
# The guideline's own examples (KDIGO 2012, Table 7)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "baseline", "days", "expected"),
    [
        ("A", 1.0, (1.3, 1.5, 2.0, 1.0), "criteria_met"),
        ("B", 1.0, (1.1, 1.2, 1.4, 1.0), "criteria_met"),
        ("C", 0.4, (0.5, 0.6, 0.7, 0.4), "criteria_met"),
        ("D", 1.0, (1.1, 1.2, 1.3, 1.5), "criteria_met"),
        ("E", 1.0, (1.3, 1.5, 1.8, 2.2), "criteria_met"),
        # The guideline recognises F only in retrospect, from the recovery: never "not met".
        ("F", None, (3.0, 2.6, 2.2, 1.0), "insufficient_data"),
        ("G", None, (1.8, 2.0, 2.2, 1.6), "criteria_met"),
        # H has no baseline either. The guideline leaves AKD or CKD open; so does this.
        ("H", None, (3.0, 3.1, 3.0, 2.9), "insufficient_data"),
    ],
)
def test_kdigo_table_7_cases(
    case: str, baseline: float | None, days: tuple[float, ...], expected: str
) -> None:
    times = [f"2026-12-{day:02d}T08:00:00Z" for day in (1, 2, 3, 7)]
    result = aki(*(cr(v, t) for v, t in zip(days, times, strict=True)), baseline=baseline)
    assert result["status"] == expected, case


def test_a_supplied_baseline_answers_the_falling_case() -> None:
    falling = [cr(v, f"2026-12-{d:02d}T08:00:00Z") for v, d in ((3.0, 1), (2.6, 2), (2.2, 3))]
    result = aki(*falling, baseline=1.0)
    assert verdict(result) == ("criteria_met", 3)
    assert result["highest"]["time"].startswith("2026-12-01")


# ---------------------------------------------------------------------------
# Staging over the series and reported text
# ---------------------------------------------------------------------------


RECOVERY = (
    cr(1.0, "2026-12-01T08:00:00Z"),
    cr(2.1, "2026-12-03T08:00:00Z"),
    cr(2.1, "2026-12-04T08:00:00Z"),
    cr(1.4, "2026-12-08T20:00:00Z"),
    cr(1.4, "2026-12-09T08:00:00Z"),
)


def test_the_highest_stage_and_the_latest_result_are_both_reported() -> None:
    result = aki(*RECOVERY, baseline=1.0)
    assert verdict(result) == ("criteria_met", 2)
    assert result["highest"]["time"] == "2026-12-03T08:00:00+00:00"
    assert result["latest"]["status"] == "criteria_not_met"
    assert [item["stage"] for item in result["assessments"]] == [None, 2, 2, None, None]
    assert result["stage_is_minimum"] is False
    assert result["highest"]["stage_is_minimum"] is False


def test_a_stage_against_an_observed_baseline_is_a_minimum() -> None:
    result = aki(*RECOVERY)
    assert verdict(result) == ("criteria_met", 2)
    assert result["highest"]["baseline"]["value"] == 1
    assert result["stage_is_minimum"] is True and result["highest"]["stage_is_minimum"] is True
    assert "at least stage 2" in result["summary"]
    assert "may be lower" in result["baseline_note"]


def test_stage_3_is_never_a_minimum() -> None:
    result = aki(cr(1.0, "2026-12-08T08:00:00Z"), cr(3.0, "2026-12-09T08:00:00Z"))
    assert verdict(result) == ("criteria_met", 3)
    assert result["stage_is_minimum"] is False and result["reasons"] == []


def test_not_met_is_never_worded_as_absence_of_kidney_injury() -> None:
    steady = cr(1.0, "2026-12-08T08:00:00Z"), cr(1.0, "2026-12-09T08:00:00Z")
    result = aki(*steady, baseline=1.0)
    assert verdict(result) == ("criteria_not_met", None)
    assert "does not rule acute kidney injury in or out" in result["summary"]
    assert "2026-12-09T08:00:00+00:00" in result["summary"]
    assert result["not_assessed"][:2] == ["urine output", "kidney replacement therapy (dialysis)"]


def test_rationale_never_rounds_a_number_onto_a_threshold() -> None:
    result = aki(cr(1.0, "2026-12-08T08:00:00Z"), cr(1.49999, "2026-12-09T08:00:00Z"))
    assert "1.49999 times the baseline" in " ".join(result["highest"]["rationale"])
    late = aki(cr(1.0, "2026-12-08T08:00:00Z"), cr(1.3, "2026-12-10T07:59:59Z"))
    assert "47.9997 h before" in " ".join(late["highest"]["rationale"])
