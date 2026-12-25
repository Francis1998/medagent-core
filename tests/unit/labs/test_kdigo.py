"""Tests for the KDIGO creatinine staging: thresholds, windows, dates and missing data."""

from __future__ import annotations

from decimal import Inexact, localcontext
from typing import Any

import pytest

from medagent.labs.review import review_lab_trends
from tests.unit.calculators.fhir_builders import bundle, obs

AS_OF = "2026-12-20T00:00:00Z"


def cr(value: Any, when: str | None, unit: str = "mg/dL", **extra: Any) -> dict[str, Any]:
    return obs("2160-0" if unit != "umol/L" else "14682-9", value, unit, when, **extra)


def aki(*resources: dict[str, Any], baseline: Any = None, unit: str = "mg/dL") -> dict[str, Any]:
    supplied = None if baseline is None else {"value": baseline, "unit": unit}
    review = review_lab_trends(bundle(*resources), as_of=AS_OF, baseline_creatinine=supplied)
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
    result = aki(cr(before, "2026-12-08T08:00:00Z", unit), cr(after, "2026-12-09T08:00:00Z", unit))
    assert verdict(result) == ("criteria_met" if expected else "criteria_not_met", expected)


def test_a_rise_between_units_uses_the_mg_dl_threshold() -> None:
    first = cr(1.0, "2026-12-08T08:00:00Z")
    assert aki(first, cr(114.92, "2026-12-09T08:00:00Z", "umol/L"))["stage"] == 1
    assert aki(first, cr(114.9, "2026-12-09T08:00:00Z", "umol/L"))["stage"] is None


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
        return verdict(aki(first, cr(after, "2026-12-09T08:00:00Z", unit)))

    assert pair(3.9, 4.0) == ("criteria_not_met", None)
    assert pair(3.7, 4.0) == ("criteria_met", 3)
    assert pair(3.6, 3.99) == ("criteria_met", 1)
    assert pair(327.0, 353.6, "umol/L") == ("criteria_met", 3)
    assert pair(327.0, 353.5, "umol/L") == ("criteria_met", 1)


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
        # H cannot be answered without an estimated baseline.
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


def test_a_fall_to_a_lower_nadir_makes_the_stage_a_minimum() -> None:
    """1.4 -> 1.8 is stage 1, but the recovery to 0.6 makes 1.8 three times the later value."""
    result = aki(
        cr(1.4, "2026-12-01T08:00:00Z"),
        cr(1.8, "2026-12-02T08:00:00Z"),
        cr(0.6, "2026-12-06T08:00:00Z"),
    )
    assert verdict(result) == ("criteria_met", 1)
    assert result["stage_is_minimum"] is True
    assert "at least stage 1" in result["summary"]


# ---------------------------------------------------------------------------
# Dates without a time
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("2026-12-08", "2026-12-08"),
        ("2026-12-08", "2026-12-09"),
        ("2026-12-08", "2026-12-10"),
        ("2026-12-08", "2026-12-09T08:00:00Z"),
        ("2026-12-08T08:00:00Z", "2026-12-09"),
    ],
)
def test_a_date_without_a_time_never_proves_48_hours(first: str, second: str) -> None:
    result = aki(cr(1.0, first), cr(1.3, second))
    assert verdict(result) == ("insufficient_data", None)
    assert any("date without a time" in reason for reason in result["reasons"])


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        ("2026-12-06", ("criteria_met", 1)),
        # Six calendar days apart can be more than 7 x 24 hours.
        ("2026-12-07", ("insufficient_data", None)),
        ("2026-12-05T08:00:00Z", ("criteria_met", 1)),
    ],
)
def test_dates_prove_7_days_only_when_the_whole_range_fits(
    second: str, expected: tuple[str, int | None]
) -> None:
    assert verdict(aki(cr(1.0, "2026-12-01"), cr(1.5, second))) == expected


def test_dates_alone_never_support_not_met() -> None:
    result = aki(cr(1.0, "2026-12-08"), cr(1.0, "2026-12-09"), cr(1.0, "2026-12-10"))
    assert verdict(result) == ("insufficient_data", None)


def test_a_dated_result_that_could_raise_the_stage_makes_it_a_minimum() -> None:
    result = aki(
        cr(0.6, "2026-12-08"), cr(1.0, "2026-12-08T09:00:00Z"), cr(1.3, "2026-12-09T09:00:00Z")
    )
    assert verdict(result) == ("criteria_met", 1)
    assert result["stage_is_minimum"] is True


# ---------------------------------------------------------------------------
# Missing and hidden data
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "resources",
    [
        (),
        (cr(5.0, "2026-12-08T08:00:00Z"),),
        (cr(1.0, "2026-12-01T08:00:00Z"), cr(1.0, "2026-12-08T09:00:00Z")),
        (cr(1.0, "2026-12-05T08:00:00Z"), cr(1.0, "2026-12-08T09:00:00Z")),
    ],
)
def test_unanswerable_series_are_insufficient_data(resources: tuple[dict[str, Any], ...]) -> None:
    result = aki(*resources)
    assert verdict(result) == ("insufficient_data", None)
    assert result["reasons"]
    assert result["summary"].startswith("Insufficient data")


STEADY = (cr(1.0, "2026-12-08T08:00:00Z"), cr(1.0, "2026-12-09T08:00:00Z"))
BETWEEN = "2026-12-08T20:00:00Z"
BOUND = {"value": 3, "unit": "mg/dL", "comparator": ">"}


@pytest.mark.parametrize(
    "hidden",
    [
        cr(3.0, BETWEEN, status="preliminary"),
        cr(3.0, "2026-12-10T20:00:00Z", status="registered"),
        cr(3.0, None),
        cr(3.0, "2026-12-08T20:00:00"),
        cr(3.0, "2026-12"),
        cr(3.0, None, issued=BETWEEN),
        cr(3.0, BETWEEN, "mg"),
        cr(88.0, BETWEEN),
        cr(3.0, BETWEEN, valueQuantity=BOUND),
        cr(3.0, BETWEEN, valueQuantity=None, valueString="3.0 mg/dL"),
        cr(3.0, BETWEEN, subject=None),
        cr(3.0, "2026-12-20"),
    ],
)
def test_a_skipped_result_that_may_hide_a_rise_blocks_not_met(hidden: dict[str, Any]) -> None:
    assert verdict(aki(*STEADY)) == ("criteria_not_met", None)
    result = aki(*STEADY, {key: value for key, value in hidden.items() if value is not None})
    assert verdict(result) == ("insufficient_data", None)
    assert any("skipped result" in reason for reason in result["reasons"])


@pytest.mark.parametrize("status", ["entered-in-error", "cancelled"])
def test_withdrawn_results_do_not_block_not_met(status: str) -> None:
    withdrawn = cr(3.0, BETWEEN, status=status)
    assert verdict(aki(*STEADY, withdrawn)) == ("criteria_not_met", None)


def test_a_lookback_that_cuts_the_7_day_window_never_supports_not_met() -> None:
    """0.8 is in the bundle and within 7 days of 1.3 (1.6 times), but before the period."""
    results = bundle(
        cr(0.8, "2026-12-15T08:00:00Z"),
        cr(1.2, "2026-12-18T08:00:00Z"),
        cr(1.3, "2026-12-19T08:00:00Z"),
    )

    def reviewed(days: int, **options: Any) -> dict[str, Any]:
        review = review_lab_trends(results, as_of=AS_OF, lookback_days=days, **options)
        return dict(review.structured()["kdigo_aki"])

    assert verdict(reviewed(30)) == ("criteria_met", 1)
    assert verdict(reviewed(3)) == ("insufficient_data", None)
    assert any("lookback_days" in reason for reason in reviewed(3)["reasons"])
    # A supplied baseline leaves only the 48-hour criterion, which the period covers.
    supplied = reviewed(3, baseline_creatinine={"value": 1.2, "unit": "mg/dL"})
    assert verdict(supplied) == ("criteria_not_met", None)


def test_a_lookback_that_hides_a_lower_baseline_makes_the_stage_a_minimum() -> None:
    results = bundle(
        cr(0.6, "2026-12-15T08:00:00Z"),
        cr(1.0, "2026-12-18T08:00:00Z"),
        cr(1.5, "2026-12-19T08:00:00Z"),
    )
    review = review_lab_trends(results, as_of=AS_OF, lookback_days=3)
    result = review.structured()["kdigo_aki"]
    assert verdict(result) == ("criteria_met", 1)
    assert result["stage_is_minimum"] is True


def test_a_paginated_bundle_never_supports_not_met() -> None:
    page = bundle(*STEADY)
    page["link"] = [{"relation": "next", "url": "https://fhir.example/next"}]
    result = review_lab_trends(page, as_of=AS_OF).structured()["kdigo_aki"]
    assert result["status"] == "insufficient_data"


def test_not_met_is_never_worded_as_absence_of_kidney_injury() -> None:
    result = aki(*STEADY)
    assert "does not rule acute kidney injury in or out" in result["summary"]
    assert "2026-12-09T08:00:00+00:00" in result["summary"]
    assert result["not_assessed"][:2] == ["urine output", "kidney replacement therapy (dialysis)"]
    assert "may be lower" in result["baseline_note"]


# ---------------------------------------------------------------------------
# Staging over the series and reported text
# ---------------------------------------------------------------------------


def test_the_highest_stage_and_the_latest_result_are_both_reported() -> None:
    result = aki(
        cr(1.0, "2026-12-01T08:00:00Z"),
        cr(2.1, "2026-12-03T08:00:00Z"),
        cr(2.1, "2026-12-04T08:00:00Z"),
        cr(1.6, "2026-12-08T20:00:00Z"),
        cr(1.6, "2026-12-09T08:00:00Z"),
    )
    assert verdict(result) == ("criteria_met", 2)
    assert result["highest"]["time"] == "2026-12-03T08:00:00+00:00"
    assert result["highest"]["baseline"]["value"] == 1
    assert result["latest"]["status"] == "criteria_not_met"
    assert [item["stage"] for item in result["assessments"]] == [None, 2, 2, None, None]
    assert result["stage_is_minimum"] is False


def test_rationale_never_rounds_a_number_onto_a_threshold() -> None:
    result = aki(cr(1.0, "2026-12-08T08:00:00Z"), cr(1.49999, "2026-12-09T08:00:00Z"))
    assert "1.49999 times the baseline" in " ".join(result["highest"]["rationale"])
    late = aki(cr(1.0, "2026-12-08T08:00:00Z"), cr(1.3, "2026-12-10T07:59:59Z"))
    assert "47.9997 h before" in " ".join(late["highest"]["rationale"])
