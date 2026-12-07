"""Calculators computed from FHIR R4 data: mapping, provenance and safety semantics."""

from __future__ import annotations

import json
from typing import Any

import pytest

from medagent.calculators import CALCULATORS, run_calculator
from medagent.calculators.fhir_inputs import (
    FhirCalculatorInputError,
    calculate_from_fhir,
    calculator_readiness,
)
from medagent.calculators.fhir_mapping import MAPPINGS, ClinicianSource
from medagent.calculators.fhir_schema import CALCULATE_OUTPUT_SCHEMA, READINESS_OUTPUT_SCHEMA
from medagent.mcp.schema import validate
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from tests.unit.calculators.fhir_builders import (
    AS_OF,
    ICD10CM,
    IDENTIFIERS,
    NOW,
    SNOMED,
    UCUM,
    bundle,
    condition,
    labs,
    medication,
    obs,
    vitals,
)

TROPONIN = obs(
    "10839-9",
    0.09,
    "ng/mL",
    ucum="ng/mL",
    referenceRange=[{"high": {"value": 0.04, "unit": "ng/mL", "system": UCUM, "code": "ng/mL"}}],
)  # normalised to 90 ng/L with an upper reference limit of 40 ng/L
SI_LABS = {
    "creatinine": {"value": 168, "unit": "µmol/L"},
    "bilirubin": {"value": 42.75, "unit": "µmol/L"},
    "albumin": {"value": 28, "unit": "g/L"},
    "inr": 1.8,
    "sodium": 129,
    "urea": {"value": 26, "unit": "mg/dL"},
}
VITALS = {
    "respiratory_rate": 24,
    "heart_rate": 112,
    "oxygen_saturation": 93,
    "temperature": {"value": 101.3, "unit": "°F"},
    "systolic_bp": 98,
    "diastolic_bp": 58,
}

# calculator id -> (FHIR resources, overrides, flags, the same values entered by hand)
CASES: dict[str, tuple[list[dict[str, Any]], dict[str, Any], dict[str, bool], dict[str, Any]]] = {
    "ckd_epi_2021": (
        labs(),
        {},
        {},
        {"creatinine": SI_LABS["creatinine"], "age": 72, "sex": "female"},
    ),
    "meld_na": (
        labs(),
        {"dialysis": False},
        {},
        {k: SI_LABS[k] for k in ("bilirubin", "inr", "creatinine", "sodium")} | {"dialysis": False},
    ),
    "child_pugh": (
        labs(),
        {"ascites": "slight", "encephalopathy": "none"},
        {},
        {k: SI_LABS[k] for k in ("bilirubin", "albumin", "inr")}
        | {"ascites": "slight", "encephalopathy": "none"},
    ),
    "curb_65": (
        [*labs(), *vitals()],
        {"confusion": False},
        {},
        {"urea": SI_LABS["urea"], "age": 72, "confusion": False}
        | {k: VITALS[k] for k in ("respiratory_rate", "systolic_bp", "diastolic_bp")},
    ),
    "news2": (
        vitals(),
        {"supplemental_oxygen": False, "consciousness": "alert"},
        {},
        {k: VITALS[k] for k in VITALS if k != "diastolic_bp"}
        | {"supplemental_oxygen": False, "consciousness": "alert"},
    ),
    "qsofa": (
        vitals(),
        {"altered_mentation": False},
        {},
        {"respiratory_rate": 24, "systolic_bp": 98, "altered_mentation": False},
    ),
    "perc": (
        [*vitals(), condition(ICD10CM, "Z86.711"), medication("Estradiol 1 mg tablet")],
        {
            "oxygen_saturation": 93,
            "unilateral_leg_swelling": False,
            "hemoptysis": False,
            "recent_surgery_or_trauma": False,
        },
        {},
        {"age": 72, "heart_rate": 112, "oxygen_saturation": 93}
        | {"prior_pe_or_dvt": True, "hormone_use": True}
        | {
            "unilateral_leg_swelling": False,
            "hemoptysis": False,
            "recent_surgery_or_trauma": False,
        },
    ),
    "wells_pe": (
        [
            *vitals(),
            condition(ICD10CM, "C34.90"),
            condition(ICD10CM, "I82.401", status="resolved"),
        ],
        {
            "clinical_dvt_signs": False,
            "pe_most_likely_diagnosis": True,
            "immobilization_or_recent_surgery": False,
            "hemoptysis": False,
            "malignancy": True,
        },
        {},
        {"heart_rate": 112, "malignancy": True, "previous_dvt_or_pe": True}
        | {"clinical_dvt_signs": False, "pe_most_likely_diagnosis": True}
        | {"immobilization_or_recent_surgery": False, "hemoptysis": False},
    ),
    "cha2ds2_vasc": (
        [
            condition(SNOMED, "84114007"),
            condition(ICD10CM, "I10"),
            condition(ICD10CM, "E11.9"),
            condition(ICD10CM, "I63.9", status="resolved"),
            condition(ICD10CM, "I25.2"),
        ],
        {},
        {},
        {"age": 72, "sex": "female", "congestive_heart_failure": True, "hypertension": True}
        | {"diabetes": True, "stroke_tia_thromboembolism": True, "vascular_disease": True},
    ),
    "has_bled": (
        [
            condition(ICD10CM, "I63.9", status="resolved"),
            condition(ICD10CM, "K92.2", status="resolved"),
            condition(ICD10CM, "Z99.2"),
            condition(ICD10CM, "K74.60"),
            condition(ICD10CM, "F10.20"),
            medication("Aspirin 81 mg tablet"),
        ],
        {"uncontrolled_hypertension": False, "labile_inr": False, "alcohol_excess": True},
        {},
        {"age": 72, "stroke_history": True, "bleeding_history": True}
        | {"abnormal_renal_function": True, "abnormal_liver_function": True}
        | {"alcohol_excess": True, "antiplatelet_or_nsaid": True}
        | {"uncontrolled_hypertension": False, "labile_inr": False},
    ),
    "heart": (
        [
            TROPONIN,
            condition(ICD10CM, "I10"),
            condition(ICD10CM, "E11.9"),
            condition(SNOMED, "13644009"),
            condition(ICD10CM, "Z95.5"),
        ],
        {
            "history": "moderately_suspicious",
            "ecg": "normal",
            "smoking": False,
            "family_history": False,
            "obesity": False,
        },
        {},
        {"age": 72, "hypertension": True, "diabetes": True, "hypercholesterolemia": True}
        | {"atherosclerotic_disease": True, "troponin": 90, "troponin_uln": 40}
        | {"history": "moderately_suspicious", "ecg": "normal", "smoking": False}
        | {"family_history": False, "obesity": False},
    ),
    "gcs": (
        [
            obs("9267-6", 3, "{score}"),
            obs("9270-0", 4, None),
            {key: value for key, value in obs("9268-4", 0, None).items() if key != "valueQuantity"}
            | {"valueInteger": 6},
        ],
        {},
        {},
        {"eye": 3, "verbal": 4, "motor": 6},
    ),
    "centor_mcisaac": (
        [obs("8310-5", 38.5, "Cel", ucum="Cel")],
        {
            "cough_absent": True,
            "tender_anterior_cervical_nodes": True,
            "tonsillar_swelling_or_exudate": False,
        },
        {},
        {"age": 72, "temperature": {"value": 38.5, "unit": "°C"}, "cough_absent": True}
        | {"tender_anterior_cervical_nodes": True, "tonsillar_swelling_or_exudate": False},
    ),
}


def test_every_calculator_input_has_exactly_one_fhir_source() -> None:
    assert set(MAPPINGS) == {calculator.id for calculator in CALCULATORS}
    for calculator in CALCULATORS:
        assert list(MAPPINGS[calculator.id]) == [spec.name for spec in calculator.inputs]
    assert set(CASES) == set(MAPPINGS)


@pytest.mark.parametrize("calculator_id", sorted(CASES))
def test_each_calculator_from_fhir_matches_the_same_values_entered_by_hand(
    calculator_id: str,
) -> None:
    resources, overrides, flags, by_hand = CASES[calculator_id]
    calculation = calculate_from_fhir(
        calculator_id, bundle(*resources), as_of=AS_OF, overrides=overrides, **flags
    )
    result = calculation.structured()
    expected = run_calculator(calculator_id, by_hand)

    assert validate(result, CALCULATE_OUTPUT_SCHEMA, "result") == []
    assert result["status"] == "complete", (result["missing"], result["needs_clinician_input"])
    assert result["result"]["score"] == expected["score"]
    assert result["result"]["interpretation"] == expected["interpretation"]
    assert result["result"]["components"] == expected["components"]
    assert result["overrides"] == [name for name in result["inputs"] if name in overrides]
    assert result["disclaimer"] == MANDATORY_DISCLAIMER
    for name, report in result["inputs"].items():
        assert report["status"] in ("filled", "override", "defaulted"), name
        if report["status"] == "filled" and report["source"] in ("Observation", "Condition"):
            assert report["evidence"], name


@pytest.mark.parametrize("calculator_id", sorted(CASES))
def test_clinician_inputs_are_never_inferred_and_leave_the_result_incomplete(
    calculator_id: str,
) -> None:
    resources, overrides, flags, _ = CASES[calculator_id]
    result = calculate_from_fhir(
        calculator_id, bundle(*resources), as_of=AS_OF, **flags
    ).structured()
    needed = [name for name in result["inputs"] if name in overrides]
    assert result["needs_clinician_input"] == needed
    for name in needed:
        assert result["inputs"][name]["value"] is None
        if isinstance(MAPPINGS[calculator_id][name], ClinicianSource):
            assert "never inferred" in result["inputs"][name]["reason"]
    if needed:
        assert result["status"] == "incomplete"
        assert result["result"] is None


def test_readiness_lists_what_each_calculator_can_fill() -> None:
    readiness = calculator_readiness(
        bundle(*labs(), *vitals()), as_of=AS_OF, clock=lambda: NOW
    ).structured()
    assert validate(readiness, READINESS_OUTPUT_SCHEMA, "result") == []
    assert readiness["count"] == 13
    assert readiness["ready"] == ["ckd_epi_2021"]
    by_id = {entry["id"]: entry for entry in readiness["calculators"]}
    assert by_id["curb_65"]["status"] == "incomplete"
    assert by_id["curb_65"]["needs_clinician_input"] == ["confusion"]
    assert by_id["curb_65"]["missing"] == []
    assert by_id["meld_na"]["needs_clinician_input"] == ["dialysis"]
    assert by_id["news2"]["defaulted"] == ["spo2_scale"]
    assert by_id["gcs"]["missing"] == ["eye", "verbal", "motor"]
    assert readiness["disclaimer"] == MANDATORY_DISCLAIMER


def test_outputs_never_contain_patient_identifiers_or_the_birth_date() -> None:
    every = [resource for resources, *_ in CASES.values() for resource in resources]
    text = json.dumps(
        [
            calculate_from_fhir(cid, bundle(*every), as_of=AS_OF).structured()
            for cid in sorted(CASES)
        ]
        + [calculator_readiness(bundle(*every), as_of=AS_OF).structured()]
    )
    text += "".join(
        calculate_from_fhir(cid, bundle(*every), as_of=AS_OF).summary() for cid in sorted(CASES)
    )
    for identifier in IDENTIFIERS:
        assert identifier not in text


@pytest.mark.parametrize(
    "as_of", ["2026-12-06", "2026-12-06T09:00:00", "2026-02-30T09:00:00Z", "yesterday"]
)
def test_as_of_must_be_a_valid_date_time_with_a_utc_offset(as_of: str) -> None:
    with pytest.raises(FhirCalculatorInputError) as raised:
        calculate_from_fhir("ckd_epi_2021", bundle(*labs()), as_of=as_of)
    assert raised.value.reason == "invalid_arguments"
    assert as_of not in str(raised.value)
