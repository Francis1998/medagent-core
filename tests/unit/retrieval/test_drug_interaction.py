"""Tests for how the interaction check builds medication pairs."""

from __future__ import annotations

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
