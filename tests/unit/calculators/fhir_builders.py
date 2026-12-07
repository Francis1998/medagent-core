"""Synthetic FHIR R4 builders for the calculator-from-FHIR tests.

Every identifier carries a CANARY marker so tests can prove none is ever exported.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

LOINC = "http://loinc.org"
SNOMED = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
UCUM = "http://unitsofmeasure.org"
AS_OF = "2026-12-06T09:00:00Z"
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
RECENT = "2026-12-06T07:30:00Z"
LAB_TIME = "2026-12-05T08:00:00Z"

PATIENT: dict[str, Any] = {
    "resourceType": "Patient",
    "id": "pt-canary-0001",
    "identifier": [{"system": "urn:mrn", "value": "MRN-CANARY-4242"}],
    "name": [{"family": "Canaryson", "given": ["Quillon"]}],
    "telecom": [{"system": "phone", "value": "415-555-0199"}],
    "gender": "female",
    "birthDate": "1954-03-14",
}
IDENTIFIERS = (
    "pt-canary-0001",
    "MRN-CANARY-4242",
    "Canaryson",
    "Quillon",
    "415-555-0199",
    "1954-03-14",
)
SUBJECT = {"reference": "Patient/pt-canary-0001"}


def bundle(*resources: dict[str, Any], patient: dict[str, Any] | None = PATIENT) -> dict[str, Any]:
    """A collection Bundle: the patient (if any) followed by ``resources``."""
    entries = [{"resource": patient}] if patient is not None else []
    for index, resource in enumerate(resources):
        entries.append({"resource": {"id": f"res-{index}", **resource}})
    return {"resourceType": "Bundle", "type": "collection", "entry": entries}


def quantity(value: Any, unit: str | None, ucum: str | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"value": value}
    if unit is not None:
        result["unit"] = unit
    if ucum is not None:
        result.update(system=UCUM, code=ucum)
    return result


def obs(
    code: str,
    value: Any,
    unit: str | None,
    when: str | None = RECENT,
    *,
    ucum: str | None = None,
    status: str = "final",
    rid: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A LOINC-coded Observation with a valueQuantity."""
    resource: dict[str, Any] = {
        "resourceType": "Observation",
        "status": status,
        "code": {"coding": [{"system": LOINC, "code": code}], "text": f"loinc {code}"},
        "subject": SUBJECT,
        "valueQuantity": quantity(value, unit, ucum),
    }
    if when is not None:
        resource["effectiveDateTime"] = when
    if rid is not None:
        resource["id"] = rid
    resource.update(extra)
    return resource


def blood_pressure(systolic: Any, diastolic: Any, when: str = RECENT) -> dict[str, Any]:
    """A blood-pressure panel (85354-9) with systolic and diastolic components."""
    return {
        "resourceType": "Observation",
        "status": "final",
        "code": {"coding": [{"system": LOINC, "code": "85354-9"}]},
        "subject": SUBJECT,
        "effectiveDateTime": when,
        "component": [
            {
                "code": {"coding": [{"system": LOINC, "code": "8480-6"}]},
                "valueQuantity": quantity(systolic, "mmHg", "mm[Hg]"),
            },
            {
                "code": {"coding": [{"system": LOINC, "code": "8462-4"}]},
                "valueQuantity": quantity(diastolic, "mmHg", "mm[Hg]"),
            },
        ],
    }


def condition(
    system: str,
    code: str,
    *,
    status: str | None = "active",
    verification: str | None = None,
    onset: str | None = None,
    text: str = "diagnosis",
) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "resourceType": "Condition",
        "subject": SUBJECT,
        "code": {"coding": [{"system": system, "code": code}], "text": text},
    }
    if status is not None:
        resource["clinicalStatus"] = {"coding": [{"code": status}]}
    if verification is not None:
        resource["verificationStatus"] = {"coding": [{"code": verification}]}
    if onset is not None:
        resource["onsetDateTime"] = onset
    return resource


def medication(
    text: str | None, *, status: str = "active", resource_type: str = "MedicationRequest"
) -> dict[str, Any]:
    concept: dict[str, Any] = {"coding": [{"system": "urn:rxnorm", "code": "1191"}]}
    if text is not None:
        concept["text"] = text
    resource: dict[str, Any] = {
        "resourceType": resource_type,
        "status": status,
        "subject": SUBJECT,
        "medicationCodeableConcept": concept,
    }
    if resource_type == "MedicationRequest":
        resource["intent"] = "order"
        resource["authoredOn"] = "2026-11-20"
    return resource


def vitals() -> list[dict[str, Any]]:
    """A full set of recent vital signs (NEWS2 / qSOFA / PERC / CURB-65 inputs)."""
    return [
        obs("9279-1", 24, "/min", ucum="/min"),
        obs("8867-4", 112, "beats/min", ucum="/min"),
        obs("59408-5", 93, "%", ucum="%"),
        obs("8310-5", 101.3, "degF", ucum="[degF]"),
        blood_pressure(98, 58),
    ]


def labs() -> list[dict[str, Any]]:
    """Recent hepatorenal labs in SI and US units."""
    return [
        obs("14682-9", 168, "umol/L", LAB_TIME, ucum="umol/L"),
        obs("14631-6", 42.75, "umol/L", LAB_TIME, ucum="umol/L"),
        obs("1751-7", 28, "g/L", LAB_TIME, ucum="g/L"),
        obs("6301-6", 1.8, "INR", LAB_TIME, ucum="{INR}"),
        obs("2951-2", 129, "mmol/L", LAB_TIME, ucum="mmol/L"),
        obs("3094-0", 26, "mg/dL", LAB_TIME, ucum="mg/dL"),
    ]
