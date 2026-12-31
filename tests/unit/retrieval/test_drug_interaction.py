"""Tests for how the interaction check builds medication pairs."""

from __future__ import annotations

import pytest

from medagent.models import Medication
from medagent.retrieval.drug_interaction import medication_pairs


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
