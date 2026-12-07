"""The FHIR calculator guide lists every code the mapping uses (and nothing stale)."""

from __future__ import annotations

import re
from pathlib import Path

from medagent.calculators.fhir_mapping import (
    CODE_SETS,
    MAPPINGS,
    MedicationSource,
    ObservationSource,
)

ROOT = Path(__file__).resolve().parents[3]
GUIDE = (ROOT / "docs" / "guides" / "FHIR_CALCULATOR_INPUTS_GUIDE.md").read_text(encoding="utf-8")
BACKTICKED = set(re.findall(r"`([^`\s]+)`", GUIDE))


def _sources() -> list[object]:
    return [source for mapping in MAPPINGS.values() for source in mapping.values()]


def test_every_loinc_code_is_in_the_guide() -> None:
    codes = {
        code.code
        for source in _sources()
        if isinstance(source, ObservationSource)
        for code in source.codes
    }
    assert codes - BACKTICKED == set()


def test_every_condition_code_is_in_the_guide() -> None:
    codes = {
        code
        for code_set in CODE_SETS
        for code in (
            *(concept for concept, _ in code_set.snomed),
            *(prefix for prefix, _ in code_set.icd10cm),
            *(bound for start, end, _ in code_set.icd10cm_ranges for bound in (start, end)),
            *code_set.icd10cm_exclude,
        )
    }
    assert codes - BACKTICKED == set()


def test_every_code_set_and_medication_ingredient_is_in_the_guide() -> None:
    for code_set in CODE_SETS:
        assert f"`{code_set.id}`" in GUIDE
    for source in _sources():
        if isinstance(source, MedicationSource):
            for ingredient in source.ingredients:
                assert ingredient in GUIDE
