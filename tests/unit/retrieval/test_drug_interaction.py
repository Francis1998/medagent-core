"""Tests for how the interaction check builds medication pairs."""

from __future__ import annotations

import time
from itertools import combinations
from typing import get_args, get_type_hints

import pytest

from medagent.config import Settings
from medagent.mcp.tools import interaction_checks, run_interaction_rules
from medagent.models import Medication
from medagent.retrieval.drug_interaction import (
    MAX_MEDICATIONS,
    THREE_DRUG_RULES,
    check_medications,
    medication_pairs,
)


def test_a_medication_listed_twice_gives_no_repeated_or_self_pair() -> None:
    names = ["warfarin", "aspirin", "Aspirin ", "warfarin", "calcium  carbonate"]

    pairs = medication_pairs([Medication(name=name) for name in names])

    assert [(pair.drug_a, pair.drug_b) for pair in pairs] == [
        ("warfarin", "aspirin"),
        ("warfarin", "calcium  carbonate"),
        ("aspirin", "calcium  carbonate"),
    ]


@pytest.mark.parametrize(
    ("first", "second", "pairs"),
    [
        (("Unknown", "11289"), ("Unknown", "1191"), 1),
        (("Unknown", "11289"), ("Unknown", "11289"), 0),
        (("Unknown", "11289"), ("Unknown", None), 1),
        (("Unknown", None), ("unknown ", None), 1),
        (("", None), (" ", None), 1),
        (("warfarin", "11289"), ("Warfarin", None), 0),
        (("warfarin", "11289"), ("warfarin", "1191"), 1),
    ],
)
def test_medications_are_merged_only_when_they_are_certainly_the_same(
    first: tuple[str, str | None], second: tuple[str, str | None], pairs: int
) -> None:
    medications = [Medication(name=name, rxnorm_code=code) for name, code in (first, second)]

    assert len(medication_pairs(medications)) == pairs


@pytest.mark.parametrize("codes", [("11289", None, "1191"), (None, "11289", "1191")])
def test_an_entry_without_a_code_does_not_join_two_different_codes(
    codes: tuple[str | None, ...],
) -> None:
    medications = [Medication(name="warfarin", rxnorm_code=code) for code in codes]

    assert len(medication_pairs(medications)) == 1


def _reported(*names: str) -> dict[frozenset[str], str]:
    warnings, _ = check_medications([Medication(name=name) for name in names])
    return {frozenset(warning.medications): warning.severity.value for warning in warnings}


@pytest.mark.parametrize("reverse", [False, True])
def test_every_entry_of_one_ingredient_gets_its_own_warning(reverse: bool) -> None:
    names = ["citalopram 20 mg", "citalopram 10 mg", "ondansetron"]

    reported = _reported(*(reversed(names) if reverse else names))

    assert reported == {
        frozenset({"citalopram 20 mg", "ondansetron"}): "CRITICAL",
        frozenset({"citalopram 10 mg", "ondansetron"}): "CRITICAL",
    }


def test_spacing_changes_neither_the_warnings_nor_the_reported_names() -> None:
    plain = _reported("warfarin 5 mg", "warfarin 2 mg", "aspirin")
    spaced = _reported("warfarin 5 mg", "  warfarin  2 mg", "aspirin")

    assert len(plain) == 2
    assert spaced == {
        frozenset({"warfarin 5 mg", "aspirin"}): "CRITICAL",
        frozenset({"  warfarin  2 mg", "aspirin"}): "CRITICAL",
    }


def test_running_only_the_rules_that_match_the_list_loses_no_pair() -> None:
    names = (
        "warfarin aspirin ibuprofen fluconazole metronidazole amiodarone digoxin clarithromycin "
        "simvastatin gemfibrozil methotrexate trimethoprim lithium lisinopril spironolactone "
        "clopidogrel omeprazole tramadol sertraline bupropion tizanidine ciprofloxacin "
        "theophylline sildenafil nitroglycerin allopurinol azathioprine loratadine sotalol "
        "ondansetron"
    ).split()
    expected = {
        frozenset(pair)
        for pair in combinations(names, 2)
        for finding in run_interaction_rules([Medication(name=name) for name in pair])
        if set(finding["medications"]) == set(pair)
    }

    reported = {medications for medications in _reported(*names) if len(medications) == 2}

    assert len(expected) > 30
    assert reported == expected


def test_only_the_declared_rules_name_three_medications() -> None:
    three = set()
    for check in interaction_checks():
        record = get_args(get_type_hints(check.checker_cls.check)["return"])[0]
        fields = [f for f in record.model_fields if f.startswith("medication")]
        fields += [f for f in record.model_fields if f.endswith("_medication")]
        if len(fields) > 2:
            three.add(check.id)

    assert three == THREE_DRUG_RULES


def test_names_that_look_alike_once_cleaned_stay_separate() -> None:
    names = ("Name: Warfarin", "Name: Aspirin")

    warnings, incomplete = check_medications([Medication(name=name) for name in names])

    assert warnings == []
    assert incomplete is not None and len(incomplete.unchecked_pairs) == 1


def test_a_blank_entry_does_not_disturb_the_other_pairs() -> None:
    assert _reported("sotalol", "", "ondansetron") == {
        frozenset({"sotalol", "ondansetron"}): "CRITICAL"
    }


def test_a_combination_product_does_not_hide_another_three_drug_match() -> None:
    product = "losartan + hydrochlorothiazide"

    assert set(_reported("ibuprofen", "lisinopril", "losartan", product)) == {
        frozenset({"ibuprofen", product}),
        frozenset({"ibuprofen", "lisinopril", product}),
    }


def test_the_longest_dense_list_stays_within_the_retrieval_deadline() -> None:
    names = [
        f"ibuprofen {i} mg" if i % 2 else f"losartan {i} mg / hydrochlorothiazide"
        for i in range(MAX_MEDICATIONS)
    ]

    started = time.perf_counter()
    reported = _reported(*names)

    assert len(reported) == (MAX_MEDICATIONS // 2) ** 2
    assert time.perf_counter() - started < Settings.model_fields["agent_retrieval_timeout"].default
