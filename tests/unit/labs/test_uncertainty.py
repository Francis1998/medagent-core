"""Uncertain data must never support "criteria not met", nor a stage the data does not prove."""

from __future__ import annotations

import json
from typing import Any

import pytest

from medagent.calculators.fhir_inputs import FhirCalculatorInputError
from medagent.json_numbers import RecordedFloat
from medagent.labs import series
from medagent.labs.review import review_creatinine_trend
from medagent.mcp.server import MedagentMcpServer
from tests.unit.calculators.fhir_builders import LOINC, bundle, obs

AS_OF = "2026-12-20T00:00:00Z"
D8, D9 = "2026-12-08T08:00:00Z", "2026-12-09T08:00:00Z"
BETWEEN = "2026-12-08T20:00:00Z"
OPEN = ("insufficient_data", None)
NOT_MET = ("criteria_not_met", None)


def cr(value: Any, when: str | None, unit: str = "mg/dL", **extra: Any) -> dict[str, Any]:
    return obs("2160-0" if unit != "umol/L" else "14682-9", value, unit, when, **extra)


STEADY = (cr(1.0, D8), cr(1.0, D9))


def review(data: dict[str, Any], baseline: float | None = None, **options: Any) -> dict[str, Any]:
    if baseline is not None:
        options["baseline_creatinine"] = {"value": baseline, "unit": "mg/dL"}
    return review_creatinine_trend(data, as_of=AS_OF, **options).structured()


def verdict(result: dict[str, Any]) -> tuple[str, int | None]:
    return result["kdigo_aki"]["status"], result["kdigo_aki"]["stage"]


# ---------------------------------------------------------------------------
# Withdrawn, repeated and contradicting results
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "urls",
    [
        (None, None),
        ("https://fhir.example/Observation/x/_history/1", "https://fhir.example/Observation/x"),
        ("https://fhir.example/Observation/x", None),
    ],
)
def test_a_result_with_a_later_entered_in_error_version_is_not_staged(urls: Any) -> None:
    data = bundle(cr(1.0, D8), cr(3.0, D9, rid="x"), cr(3.0, D9, rid="x"))
    data["entry"][3]["resource"]["status"] = "entered-in-error"
    for entry, url in zip(data["entry"][2:], urls, strict=True):
        if url is not None:
            entry["fullUrl"] = url
            entry["resource"].pop("id")
    result = review(data)
    assert verdict(result) == OPEN
    assert result["skipped_by_reason"] == {"entered_in_error": 2}


def test_a_value_withdrawn_under_another_id_is_not_staged() -> None:
    result = review(bundle(cr(1.0, D8), cr(3.0, D9), cr(3.0, D9, status="entered-in-error")))
    assert verdict(result) == OPEN


def test_a_result_withdrawn_by_its_business_identifier_is_not_staged() -> None:
    label = [{"system": "urn:lab", "value": "4711"}]
    withdrawn = cr(3.1, D9, status="entered-in-error", identifier=label)
    result = review(bundle(cr(1.0, D8), cr(3.0, D9, identifier=label), withdrawn))
    assert verdict(result) == OPEN
    assert result["skipped_by_reason"] == {"entered_in_error": 2}
    # Other tests of the same sample often carry the same number.
    potassium = obs("2823-3", 4.0, "mmol/L", D9, identifier=label)
    assert verdict(review(bundle(cr(1.0, D8), cr(3.0, D9, identifier=label), potassium))) == (
        "criteria_met",
        3,
    )


def test_a_withdrawn_panel_without_its_components_withdraws_the_creatinine_in_it() -> None:
    panel = {"coding": [{"system": LOINC, "code": "24323-8"}]}
    part = {"code": STEADY[0]["code"], "valueQuantity": {"value": 3.0, "unit": "mg/dL"}}
    label = [{"system": "urn:lab", "value": "4711"}]
    original = {**cr(None, D9, identifier=label), "code": panel, "component": [part]}
    del original["valueQuantity"]
    withdrawn = {k: v for k, v in original.items() if k != "component"}
    withdrawn["status"] = "entered-in-error"
    assert verdict(review(bundle(cr(1.0, D8), original))) == ("criteria_met", 3)
    result = review(bundle(cr(1.0, D8), original, withdrawn))
    assert verdict(result) == OPEN
    assert result["skipped_by_reason"] == {"entered_in_error": 1}


@pytest.mark.parametrize("rid", [None, "same-id"])
@pytest.mark.parametrize("moles", [(111, 119), (115, 118)])
def test_conflicting_readings_at_one_instant_are_all_set_aside(
    rid: str | None, moles: tuple[int, int]
) -> None:
    """Each molar value rounds to 1.3 mg/dL, but the two contradict each other."""
    readings = (cr(1.3, D9), cr(moles[0], D9, "umol/L"), cr(moles[1], D9, "umol/L"))
    result = review(
        bundle(cr(1.0, D8), *(r if rid is None else {**r, "id": rid} for r in readings))
    )
    assert verdict(result) == OPEN
    assert result["skipped_by_reason"] == {"conflict": 3}


def test_exact_repeats_count_once_and_leave_no_doubt() -> None:
    result = review(bundle(*STEADY, cr(1.0, D9), cr(88.4, D9, "umol/L")), 1.0)
    assert verdict(result) == NOT_MET
    assert result["skipped_by_reason"] == {"duplicate": 2}
    copy = cr(1.0, D9, rid="same-id")
    assert review(bundle(cr(1.0, D8), copy, copy), 1.0)["counts"]["results"] == 2


def test_one_result_with_both_codes_is_read_once() -> None:
    both = cr(1.0, BETWEEN, status="preliminary")
    both["code"]["coding"].append({"system": LOINC, "code": "14682-9"})
    assert review(bundle(both))["counts"] == {"results": 0, "skipped": 1, "outside_period": 0}


# ---------------------------------------------------------------------------
# Whose results, and which bundle
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "patient",
    [
        None,
        {"resourceType": "Patient", "gender": "female"},
        {"resourceType": "Patient", "identifier": [{"system": "urn:mrn"}]},
        {"resourceType": "Patient", "identifier": ["x"]},
        {"resourceType": "Patient", "id": "p", "identifier": [{"value": " "}]},
    ],
)
def test_an_identified_patient_resource_is_required(patient: Any) -> None:
    subjects = {"display": "Ann"}, {"display": "Bob"}
    data = bundle(
        cr(1.0, D8, subject=subjects[0]), cr(3.0, D9, subject=subjects[1]), patient=patient
    )
    with pytest.raises(FhirCalculatorInputError) as raised:
        review(data)
    assert raised.value.reason == "patient_required"


def test_two_patients_get_two_hashes_and_a_display_only_subject_is_rejected() -> None:
    def hashed(patient_id: str) -> str:
        subject = {"reference": f"Patient/{patient_id}"}
        patient = {"resourceType": "Patient", "id": patient_id}
        return str(review(bundle(cr(1.0, D8, subject=subject), patient=patient))["patient_id_hash"])

    assert hashed("a") != hashed("b")
    with pytest.raises(FhirCalculatorInputError, match="mixes patients"):
        review(bundle(cr(1.0, D8, subject={"display": "Ann"})))


@pytest.mark.parametrize(
    ("own", "used"), [({"value": "42"}, 0), ({"system": "urn:a", "value": "42"}, 1)]
)
def test_equal_numbers_of_two_systems_are_not_one_person(own: dict[str, str], used: int) -> None:
    patient = {"resourceType": "Patient", "id": "p", "identifier": [own]}
    first = cr(1.0, D8, subject={"identifier": {"system": "urn:a", "value": "42"}})
    unnamed = cr(3.0, D9, subject={"identifier": {"value": "42"}})
    result = review(bundle(first, unnamed, patient=patient))
    assert verdict(result) == OPEN
    assert result["counts"]["results"] == used
    assert result["skipped_by_reason"] == {"no_subject": 2 - used}


@pytest.mark.parametrize(
    "change",
    [
        {"type": "history"},
        {"entry": [{"request": {"method": "DELETE", "url": "Observation/res-1"}}]},
    ],
)
def test_histories_and_deletions_are_refused(change: dict[str, Any]) -> None:
    data = bundle(*STEADY)
    data["type"] = change.get("type", "collection")
    data["entry"] += change.get("entry", [])
    with pytest.raises(FhirCalculatorInputError) as raised:
        review(data)
    assert raised.value.reason == "unsupported_bundle"


@pytest.mark.parametrize(
    "change",
    [
        {"link": [{"relation": "next", "url": "https://fhir.example/next"}]},
        {"total": 40},
        # Three entries, but none says that it is a match.
        {"total": 3},
        {"entry": [{"fullUrl": "https://fhir.example/Observation/9"}]},
        {"entry": [{"resource": {"resourceType": "OperationOutcome"}}]},
        {"entry": [{"resource": bundle(cr(3.0, D9))}]},
        {"entry": [{"resource": {"resourceType": "Bundle", "type": "searchset"}}]},
        {
            "entry": [
                {
                    "resource": {
                        "resourceType": "Parameters",
                        "parameter": [{"resource": cr(3.0, D9)}],
                    }
                }
            ]
        },
        {"entry": [{"resource": {"resourceType": "DiagnosticReport", "contained": [STEADY[0]]}}]},
    ],
)
def test_an_incomplete_bundle_never_supports_not_met(change: dict[str, Any]) -> None:
    data = bundle(*STEADY)
    assert verdict(review(data, 1.0)) == NOT_MET
    data["entry"] += change.pop("entry", [])
    assert verdict(review({**data, **change}, 1.0)) == OPEN


def test_a_complete_search_result_supports_not_met() -> None:
    data = bundle(*STEADY)
    for entry, mode in zip(data["entry"], ("include", "match", "match"), strict=True):
        entry["search"] = {"mode": mode}
    assert verdict(review({**data, "total": 2}, 1.0)) == NOT_MET
    assert verdict(review({**data, "total": 3}, 1.0)) == OPEN


# ---------------------------------------------------------------------------
# Skipped results
# ---------------------------------------------------------------------------

BOUND = {"value": 3, "unit": "mg/dL", "comparator": ">"}
LOCAL = {"coding": [{"system": "urn:local", "code": "CREA"}]}


@pytest.mark.parametrize(
    ("hidden", "reason"),
    [
        (cr(3.0, BETWEEN, status="entered-in-error"), "entered_in_error"),
        (cr(3.0, BETWEEN, status="cancelled"), "cancelled"),
        (cr(3.0, BETWEEN, status="preliminary"), "not_final"),
        (cr(3.0, "2026-12-10T20:00:00Z", status="registered"), "not_final"),
        (cr(3.0, None), "no_effective_time"),
        (cr(3.0, "2026-12-08T20:00:00"), "no_effective_time"),
        (cr(3.0, BETWEEN, effectiveInstant=D8), "no_effective_time"),
        (cr(3.0, "2026-12"), "imprecise_effective_time"),
        (cr(3.0, "2026-12-08"), "imprecise_effective_time"),
        # FHIR requires seconds; without them, 48 hours are only known to the minute.
        (cr(3.0, "2026-12-08T20:00Z"), "imprecise_effective_time"),
        # 19 December ends at 12:00Z on the 20th at UTC-12, and 20 December starts at
        # 10:00Z on the 19th at UTC+14: both can be before or after as_of.
        (cr(3.0, "2026-12-19"), "imprecise_effective_time"),
        (cr(3.0, "2026-12-20"), "imprecise_effective_time"),
        (cr(3.0, None, issued=BETWEEN), "release_time_only"),
        (cr(3.0, None, effectivePeriod={"start": "2020-01-01"}), "effective_period"),
        (cr(3.0, BETWEEN, dataAbsentReason={"text": "hemolysed"}), "data_absent"),
        (cr(3.0, BETWEEN, valueQuantity=None, valueString="3.0 mg/dL"), "no_numeric_value"),
        (cr(3.0, BETWEEN, valueQuantity=BOUND), "comparator"),
        (cr(3.0, BETWEEN, valueQuantity={**BOUND, "comparator": 1}), "comparator"),
        (cr(3.0, BETWEEN, subject=None), "no_subject"),
        (cr(3.0, BETWEEN, focus=[{"display": "donor"}]), "no_subject"),
        (cr(3.0, BETWEEN, modifierExtension=[{"url": "urn:x"}]), "modifier_extension"),
        (cr(3.0, BETWEEN, "mg"), "unsupported_unit"),
        (cr(88.0, BETWEEN), "out_of_range"),
        ({**cr(3.0, BETWEEN), "code": LOCAL}, "unrecognised_code"),
        ({**cr(3.0, BETWEEN, "U/L"), "code": {"text": "S-Kreatinin"}}, "unrecognised_code"),
        (
            {
                **cr(None, BETWEEN, valueQuantity=None, dataAbsentReason={"text": "lost"}),
                "code": {"text": "Creatinine"},
            },
            "unrecognised_code",
        ),
        (obs("38483-4", 3.0, "mg/dL", BETWEEN), "unrecognised_code"),
        (cr(1.5, D8), "conflict"),
    ],
)  # fmt: skip
def test_a_skipped_result_blocks_not_met(hidden: dict[str, Any], reason: str) -> None:
    result = review(
        bundle(*STEADY, {key: value for key, value in hidden.items() if value is not None}), 1.0
    )
    assert verdict(result) == OPEN
    assert set(result["skipped_by_reason"]) == {reason}
    assert any("skipped result" in text for text in result["kdigo_aki"]["reasons"])


@pytest.mark.parametrize(
    "other",
    [
        cr(3.0, "2026-12-20T00:00:01Z"),
        cr(3.0, "2026-08-01"),
        cr(3.0, None, issued="2026-08-01T08:00:00Z"),
        obs("2345-7", 100, "mg/dL", BETWEEN),
        {**obs("8867-4", 80, "/min", BETWEEN), "code": {"text": "pulse"}},
    ],
)
def test_other_measurements_and_other_times_do_not_block_not_met(other: dict[str, Any]) -> None:
    result = review(bundle(*STEADY, other), 1.0)
    assert verdict(result) == NOT_MET
    assert result["counts"]["skipped"] == 0


@pytest.mark.parametrize("day", ["2026-12-11", "2026-12-21"])
def test_a_date_reaches_as_far_as_its_unknown_zone(day: str) -> None:
    """The review reads from 12 December 11:00Z to 20 December 11:00Z.

    11 December ends at 12:00Z on the 12th at UTC-12; 21 December starts at 10:00Z on the
    20th at UTC+14.
    """
    steady = cr(1.0, "2026-12-19T20:00:00Z"), cr(1.0, "2026-12-20T05:00:00Z")
    baseline = {"value": 1.0, "unit": "mg/dL"}
    result = review_creatinine_trend(
        bundle(*steady, cr(3.0, day)),
        as_of="2026-12-20T11:00:00Z",
        lookback_days=1,
        baseline_creatinine=baseline,
    ).structured()
    assert verdict(result) == OPEN


def test_an_earlier_skipped_result_blocks_not_met() -> None:
    data = bundle(
        cr(1.0, "2026-12-01T08:00:00Z"),
        cr(3.0, "2026-12-01T20:00:00Z", status="preliminary"),
        cr(1.0, "2026-12-02T08:00:00Z"),
        cr(1.0, "2026-12-18T08:00:00Z"),
        cr(1.0, "2026-12-19T08:00:00Z"),
    )
    assert verdict(review(data, 1.0)) == OPEN


def test_a_skipped_result_makes_a_proven_stage_a_minimum() -> None:
    """A skipped 0.4 from the 7 days before 1.6 would make it stage 3."""

    def minimum(*extra: dict[str, Any]) -> tuple[bool, bool]:
        result = review(bundle(cr(1.0, D8), cr(1.6, D9), *extra), 1.0)
        assert verdict(result) == ("criteria_met", 1)
        aki = result["kdigo_aki"]
        return aki["stage_is_minimum"], aki["latest"]["stage_is_minimum"]

    assert minimum() == (False, False)
    assert minimum(cr(0.4, "2026-12-06T08:00:00Z", status="preliminary")) == (True, True)


# ---------------------------------------------------------------------------
# Windows and baselines
# ---------------------------------------------------------------------------


def test_a_result_just_before_the_period_is_still_compared_with() -> None:
    """0.6 on 1 December lies before the 18-day period but within 7 days of 1.2 on 2 December."""
    data = bundle(
        cr(0.6, "2026-12-01T08:00:00Z"),
        cr(1.2, "2026-12-02T08:00:00Z"),
        cr(1.2, "2026-12-18T08:00:00Z"),
        cr(1.2, "2026-12-19T08:00:00Z"),
    )
    result = review(data, lookback_days=18)
    assert verdict(result) == ("criteria_met", 2)
    assert len(result["kdigo_aki"]["assessments"]) == 3
    assert "only compared with" in result["results"][0]["detail"]


@pytest.mark.parametrize("days", [1, 2, 10])
def test_the_lookback_only_chooses_what_is_reported(days: int) -> None:
    """3.8 on day 2 meets the definition and lasts until 4.0 on day 9, whatever the period."""
    values = ((3.5, 0), (3.7, 1), (3.8, 2), (3.8, 4), (3.8, 6), (3.9, 8), (4.0, 9))
    data = bundle(*(cr(v, f"2026-12-{10 + day}T00:00:00Z") for v, day in values))
    assert verdict(review(data, 3.5, lookback_days=days)) == ("criteria_met", 3)


def test_a_skipped_result_that_may_hide_a_fall_ends_the_episode() -> None:
    def with_third(**quantity: Any) -> dict[str, Any]:
        third = cr(3.8, "2026-12-10T08:00:00Z")
        third["valueQuantity"].update(quantity)
        last = cr(4.0, "2026-12-11T08:00:00Z")
        return review(bundle(cr(3.5, D8), cr(3.8, D9), third, last), 3.5)

    assert verdict(with_third()) == ("criteria_met", 3)
    result = with_third(comparator="<")
    assert verdict(result) == ("criteria_met", 1)
    assert result["kdigo_aki"]["stage_is_minimum"] is True


def test_criteria_met_just_before_the_period_block_not_met() -> None:
    data = bundle(
        cr(1.0, "2026-12-16T08:00:00Z"),
        cr(2.0, "2026-12-17T08:00:00Z"),
        cr(1.2, "2026-12-18T08:00:00Z"),
        cr(1.2, "2026-12-19T08:00:00Z"),
    )
    assert verdict(review(data, 1.0)) == ("criteria_met", 2)
    result = review(data, 1.0, lookback_days=2)
    assert verdict(result) == OPEN
    assert any("lookback_days" in reason for reason in result["kdigo_aki"]["reasons"])


@pytest.mark.parametrize("second", ["2026-12-02", "2026-12-04", "2026-12-06"])
def test_dates_without_a_time_do_not_prove_a_window(second: str) -> None:
    """1 December at UTC+14 to the end of 6 December at UTC-12 is 170 hours."""
    assert verdict(review(bundle(cr(1.0, "2026-12-01"), cr(1.5, second)))) == OPEN
    assert verdict(review(bundle(cr(1.0, "2026-12-01"), cr(1.5, second)), 1.0)) == OPEN


@pytest.mark.parametrize("values", [(2.0, 1.6), (3.0, 2.6, 2.2), (1.0, 1.0)])
def test_without_a_supplied_baseline_nothing_is_not_met(values: tuple[float, ...]) -> None:
    results = [cr(v, f"2026-12-{8 + n:02d}T08:00:00Z") for n, v in enumerate(values)]
    result = review(bundle(*results))
    assert verdict(result) == OPEN
    assert any("no baseline" in reason for reason in result["kdigo_aki"]["reasons"])


def test_a_result_below_the_supplied_baseline_blocks_not_met() -> None:
    """1.0 to 1.7 in 5 days is 1.7 times the lowest result, but 0.85 times a baseline of 2.0."""
    first, later = cr(1.0, "2026-12-04T08:00:00Z"), cr(1.7, D8)
    result = review(bundle(first, later, cr(1.7, D9)), 2.0)
    assert verdict(result) == OPEN
    assert any("below the supplied baseline" in text for text in result["kdigo_aki"]["reasons"])
    assert verdict(review(bundle(first, later, cr(1.7, D9)), 1.1)) == ("criteria_met", 1)


def test_a_raised_first_result_blocks_not_met() -> None:
    """2.0 is 0.4 above the baseline: it may have risen in the 48 hours before it."""
    result = review(bundle(cr(2.0, D8), cr(1.6, D9)), 1.6)
    assert verdict(result) == OPEN
    assert any("above the baseline" in reason for reason in result["kdigo_aki"]["reasons"])
    assert verdict(review(bundle(cr(1.89, D8), cr(1.6, D9)), 1.6)) == NOT_MET


@pytest.mark.parametrize(
    "results", [(), (cr(1.0, D8),), (cr(1.0, "2026-12-05T08:00:00Z"), cr(1.0, D8))]
)
def test_the_latest_result_needs_one_from_the_48_hours_before(results: Any) -> None:
    result = review(bundle(*results), 1.0)
    assert verdict(result) == OPEN
    assert result["kdigo_aki"]["summary"].startswith("Insufficient data, needs review: no ")


# ---------------------------------------------------------------------------
# Size and exact numbers
# ---------------------------------------------------------------------------


def test_codings_times_reference_ranges_are_bounded() -> None:
    """The shared reader visits every range once per coding, before results are counted."""
    crowded = cr(1.0, D9)
    crowded["code"]["coding"] *= 1000
    crowded["referenceRange"] = [{"high": {"value": 1.2, "unit": "mg/dL"}}] * 1000
    with pytest.raises(FhirCalculatorInputError) as raised:
        review(bundle(crowded))
    assert raised.value.reason == "too_many_results"


def test_the_size_limit_applies_before_results_are_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def panel(count: int) -> dict[str, Any]:
        whole = cr(1.0, D9)
        del whole["valueQuantity"]
        whole["component"] = [
            {"code": whole["code"], "valueQuantity": {"value": 1 + n / 1000, "unit": "mg/dL"}}
            for n in range(count)
        ]
        whole["code"] = {"text": "panel"}
        return whole

    assert review(bundle(panel(500)))["skipped_by_reason"] == {"conflict": 500}

    def compared(*_: Any) -> Any:
        raise AssertionError("results were compared before the limit was applied")

    monkeypatch.setattr(series, "_settle", compared)
    monkeypatch.setattr(series, "_version_problems", compared)
    with pytest.raises(FhirCalculatorInputError) as raised:
        review(bundle(panel(501)))
    assert raised.value.reason == "too_many_results"


@pytest.mark.parametrize(
    ("literal", "exact"),
    [
        ("1.3", True),
        ("1.30", True),
        ("13e-1", True),
        # Below 1.3, but the nearest binary float prints as 1.3.
        ("1.29999999999999999", False),
        ("1.3" + "0" * 50 + "1", False),
        ("1.3e-999999999999999999999", False),
    ],
)
def test_the_mcp_server_never_rounds_a_json_number(literal: str, exact: bool) -> None:
    """A rounded value is refused, so it can neither be staged nor hide a contradiction."""
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "review_creatinine_trend",
            "arguments": {"bundle": bundle(cr(1.0, D8), cr("NUMBER", D9)), "as_of": AS_OF},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    response = MedagentMcpServer().handle_line(json.dumps(message).replace('"NUMBER"', literal))
    assert response is not None
    result = response["result"]
    assert result["isError"] is not exact
    if exact:
        assert verdict(result["structuredContent"]) == ("criteria_met", 1)
    else:
        assert "more digits than can be read exactly" in result["content"][0]["text"]


@pytest.mark.parametrize("order", [1, -1])
def test_the_order_of_equal_readings_in_two_units_changes_nothing(order: int) -> None:
    """331.5 µmol/L is 3.75 mg/dL. 4.0498 is 26.502 µmol/L but only 0.2998 mg/dL above it."""
    pair = [cr(3.75, D8), cr(331.5, D8, "umol/L")][::order]
    result = review(bundle(*pair, cr(4.0498, D9)), 3.75)
    assert verdict(result) == OPEN
    assert any("26.52" in reason for reason in result["kdigo_aki"]["reasons"])


@pytest.mark.parametrize("older", [cr(1.6, "2026-12-01"), cr(1.6, "2026-12-01T08:00:00Z")])
def test_a_raised_result_before_the_read_period_blocks_a_presumed_rise(older: Any) -> None:
    """1.6 more than 7 days before the period: the rise from a baseline of 1.0 is older."""
    data = bundle(older, cr(1.6, "2026-12-19T08:00:00Z"), cr(1.6, "2026-12-19T20:00:00Z"))
    assert verdict(review(data, 1.0, lookback_days=2)) == OPEN
    del data["entry"][1]
    assert verdict(review(data, 1.0, lookback_days=2)) == ("criteria_met", 1)


def test_a_skipped_older_result_blocks_a_presumed_rise_at_any_lookback() -> None:
    """The skipped 1.6 from 1 December may show that the rise from 1.0 is not acute."""
    data = bundle(cr(1.6, "2026-12-01"), cr(1.6, "2026-12-19T08:00:00Z"))
    for days in (2, 90):
        assert verdict(review(data, 1.0, lookback_days=days)) == OPEN
    # Also when a usable result is older still: 1.7 is 1.5 times 1.1, but not 1.5 times 1.6.
    data["entry"][1:] = [
        {"resource": cr(1.1, "2026-11-30T08:00:00Z", rid="first")},
        {"resource": cr(1.6, "2026-12-08T08:00:00Z", rid="skipped", status="preliminary")},
        {"resource": cr(1.7, "2026-12-19T08:00:00Z", rid="last")},
    ]
    assert verdict(review(data, 1.0)) == OPEN
    # A rise that the results show needs no presumption.
    data["entry"].append({"resource": cr(1.0, "2026-12-18T20:00:00Z", rid="low")})
    assert verdict(review(data, 1.0)) == ("criteria_met", 1)


def test_a_supplied_baseline_with_lost_digits_is_rejected() -> None:
    with pytest.raises(FhirCalculatorInputError, match="more digits"):
        review(bundle(*STEADY), RecordedFloat("1.00000000000000001"))
