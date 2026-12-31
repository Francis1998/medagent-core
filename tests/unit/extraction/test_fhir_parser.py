"""Tests for the FHIR bundle parser."""

from __future__ import annotations

import random
import re
import time
from typing import Any

import pytest

from medagent.extraction.fhir_parser import (
    FHIRParseError,
    _base_redaction,
    _email_spans,
    parse_fhir_bundle,
    sanitise_clinical_text,
)


@pytest.fixture()
def minimal_fhir_bundle() -> dict[str, Any]:
    """Return a minimal valid FHIR R4 Bundle for testing."""
    return {
        "resourceType": "Bundle",
        "entry": [
            {
                "resource": {
                    "resourceType": "Patient",
                    "id": "patient-001",
                    "identifier": [{"value": "MRN-12345"}],
                    "birthDate": "1980-06-15",
                    "gender": "male",
                }
            },
            {
                "resource": {
                    "resourceType": "Condition",
                    "code": {
                        "coding": [{"display": "Type 2 diabetes mellitus"}],
                        "text": "Type 2 diabetes mellitus",
                    },
                }
            },
            {
                "resource": {
                    "resourceType": "MedicationRequest",
                    "medicationCodeableConcept": {
                        "text": "Metformin",
                        "coding": [
                            {
                                "system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                                "code": "6809",
                            }
                        ],
                    },
                    "dosageInstruction": [{"text": "500mg twice daily"}],
                }
            },
            {
                "resource": {
                    "resourceType": "Observation",
                    "code": {"text": "HbA1c"},
                    "valueQuantity": {"value": 7.8, "unit": "%"},
                    "referenceRange": [{"low": {"value": 4.0}, "high": {"value": 5.6}}],
                    "interpretation": [{"coding": [{"code": "H"}]}],
                }
            },
        ],
    }


class TestParseFhirBundle:
    """Tests for parse_fhir_bundle."""

    def test_parses_valid_bundle(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """A valid FHIR bundle must be parsed without raising."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert ctx.patient_id_hash is not None
        assert len(ctx.patient_id_hash) == 64

    def test_patient_id_hashed(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """The patient MRN must not appear literally in the patient_id_hash."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert "MRN-12345" not in ctx.patient_id_hash

    def test_age_computed_from_birthdate(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """Age must be computed from birthDate and be a plausible integer."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert ctx.age is not None
        assert 30 <= ctx.age <= 70  # born 1980, checked ~2025

    def test_age_accounts_for_birthday_not_yet_reached(self) -> None:
        """Age must not be overstated when this year's birthday has not occurred."""
        from datetime import date

        today = date.today()
        birth_year = today.year - 40
        # Birthday on Dec 31: not yet reached on any day except Dec 31 itself.
        bundle: dict[str, Any] = {
            "resourceType": "Bundle",
            "entry": [
                {
                    "resource": {
                        "resourceType": "Patient",
                        "id": "p-age",
                        "birthDate": f"{birth_year}-12-31",
                    }
                }
            ],
        }
        expected = 40 if (today.month, today.day) >= (12, 31) else 39
        ctx = parse_fhir_bundle(bundle, pii_salt="test-salt")
        assert ctx.age == expected

    def test_age_partial_year_month_birthdate_accounts_for_month(self) -> None:
        """A ``YYYY-MM`` birthDate must use its month for the birthday check.

        FHIR ``birthDate`` may be a partial ``YYYY-MM`` date. The month-not-yet-
        reached adjustment previously ran only for full ``YYYY-MM-DD`` dates, so
        a partial date whose birth month is later in the year overstated age by
        one year.
        """
        from datetime import date

        today = date.today()
        birth_year = today.year - 30

        def _bundle(birth_date: str) -> dict[str, Any]:
            return {
                "resourceType": "Bundle",
                "entry": [
                    {
                        "resource": {
                            "resourceType": "Patient",
                            "id": "p-partial",
                            "birthDate": birth_date,
                        }
                    }
                ],
            }

        if today.month < 12:
            later_month = f"{birth_year}-{today.month + 1:02d}"
            ctx = parse_fhir_bundle(_bundle(later_month), pii_salt="test-salt")
            assert ctx.age == 29
        if today.month > 1:
            earlier_month = f"{birth_year}-{today.month - 1:02d}"
            ctx = parse_fhir_bundle(_bundle(earlier_month), pii_salt="test-salt")
            assert ctx.age == 30

    def test_sex_extracted(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """Sex field must be extracted from the Patient resource."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert ctx.sex == "male"

    def test_diagnoses_extracted(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """Condition text must be included in diagnoses_history."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert any("diabetes" in d.lower() for d in ctx.diagnoses_history)

    def test_medications_extracted(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """MedicationRequest must be parsed into Medication objects."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert len(ctx.medications) >= 1
        assert any(m.name == "Metformin" for m in ctx.medications)

    def test_lab_results_extracted(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """Observation must be parsed into LabResult with abnormal=True."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert len(ctx.lab_results) >= 1
        hba1c = next(
            (lab_result for lab_result in ctx.lab_results if lab_result.test_name == "HbA1c"),
            None,
        )
        assert hba1c is not None
        assert hba1c.abnormal is True

    @pytest.mark.parametrize(
        "code",
        [
            {
                "coding": [
                    {"system": "http://snomed.info/sct", "code": "764146007"},
                    {
                        "system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                        "code": "7980",
                        "display": "Penicillin G",
                    },
                ]
            },
            {"text": "  ", "coding": [{"code": "7980"}, {"display": "Penicillin G"}]},
        ],
        ids=["display-on-a-later-coding", "blank-text"],
    )
    def test_allergy_is_named_by_any_coding_display(self, code: dict[str, Any]) -> None:
        """An allergy whose first coding has no display is still named by a later one."""
        bundle = {
            "resourceType": "Bundle",
            "entry": [
                {"resource": {"resourceType": "Patient", "id": "p1"}},
                {"resource": {"resourceType": "AllergyIntolerance", "code": code}},
            ],
        }
        ctx = parse_fhir_bundle(bundle, pii_salt="test-salt")
        assert ctx.allergies == ["Penicillin G"]

    def test_raw_fhir_preserved(self, minimal_fhir_bundle: dict[str, Any]) -> None:
        """raw_fhir must preserve the original bundle for audit."""
        ctx = parse_fhir_bundle(minimal_fhir_bundle, pii_salt="test-salt")
        assert ctx.raw_fhir is not None
        assert ctx.raw_fhir["resourceType"] == "Bundle"

    def test_invalid_resource_type_raises(self) -> None:
        """A non-Bundle resourceType must raise FHIRParseError."""
        with pytest.raises(FHIRParseError):
            parse_fhir_bundle({"resourceType": "Patient", "entry": []}, pii_salt="test-salt")

    def test_non_dict_input_raises(self) -> None:
        """A non-dict input must raise FHIRParseError."""
        with pytest.raises(FHIRParseError):
            parse_fhir_bundle("not a dict", pii_salt="test-salt")  # type: ignore[arg-type]

    def test_excludes_entered_in_error_refuted_and_cancelled_resources(self) -> None:
        """Invalidated FHIR R4 resources must never enter the clinical patient context."""
        bundle: dict[str, Any] = {
            "resourceType": "Bundle",
            "entry": [
                {"resource": {"resourceType": "Patient", "id": "p-inv", "gender": "female"}},
                {
                    "resource": {
                        "resourceType": "Condition",
                        "verificationStatus": {"coding": [{"code": "refuted"}]},
                        "code": {"text": "Pulmonary embolism"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "Condition",
                        "verificationStatus": {"coding": [{"code": "entered-in-error"}]},
                        "code": {"text": "Atrial fibrillation"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "Condition",
                        "verificationStatus": {"coding": [{"code": "confirmed"}]},
                        "code": {"text": "Community-acquired pneumonia"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "MedicationRequest",
                        "status": "entered-in-error",
                        "medicationCodeableConcept": {"text": "Warfarin"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "MedicationRequest",
                        "status": "cancelled",
                        "medicationCodeableConcept": {"text": "Amiodarone"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "MedicationRequest",
                        "status": "active",
                        "medicationCodeableConcept": {"text": "Azithromycin"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "Observation",
                        "status": "entered-in-error",
                        "code": {"text": "Serum Potassium"},
                        "valueQuantity": {"value": 9.8, "unit": "mmol/L"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "Observation",
                        "status": "cancelled",
                        "code": {"text": "Heart rate"},
                        "valueQuantity": {"value": 210, "unit": "/min"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "Observation",
                        "status": "final",
                        "code": {"text": "Heart rate"},
                        "valueQuantity": {"value": 88, "unit": "/min"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "AllergyIntolerance",
                        "verificationStatus": {"coding": [{"code": "refuted"}]},
                        "code": {"text": "Penicillin"},
                    }
                },
                {
                    "resource": {
                        "resourceType": "AllergyIntolerance",
                        "verificationStatus": {"coding": [{"code": "confirmed"}]},
                        "code": {"text": "Latex"},
                    }
                },
            ],
        }

        ctx = parse_fhir_bundle(bundle, pii_salt="test-salt")

        assert ctx.diagnoses_history == ["Community-acquired pneumonia"]
        assert ctx.chief_complaint == "Community-acquired pneumonia"
        assert [m.name for m in ctx.medications] == ["Azithromycin"]
        assert [lab.test_name for lab in ctx.lab_results] == ["Heart rate"]
        assert [(v.name, v.value) for v in ctx.vital_signs] == [("Heart rate", 88.0)]
        assert ctx.allergies == ["Latex"]


class TestSanitiseClinicalText:
    """Tests for PII redaction in clinical free text."""

    def test_redacts_date_pattern(self) -> None:
        """DOB date patterns must be replaced with [REDACTED-DOB]."""
        result = sanitise_clinical_text("DOB: 06/15/1980")
        assert "06/15/1980" not in result
        assert "REDACTED" in result

    def test_redacts_iso_and_named_month_dob_formats(self) -> None:
        """ISO-8601 and DD-Mon-YYYY DOB dates must also be redacted.

        ``birthDate`` in FHIR is ISO-8601 (``YYYY-MM-DD``); the original numeric
        pattern only matched 1-2 digit leading components, so an ISO date (and a
        named-month ``DD-Mon-YYYY`` date) leaked through unredacted.
        """
        iso_result = sanitise_clinical_text("Patient DOB 2023-01-15 presented.")
        assert "2023-01-15" not in iso_result
        assert "[REDACTED-DOB]" in iso_result

        named_result = sanitise_clinical_text("Born 15-Jan-2020 in county.")
        assert "15-Jan-2020" not in named_result
        assert "[REDACTED-DOB]" in named_result

        # Clinical content adjacent to the date must be preserved.
        assert "presented" in iso_result

    def test_redacts_social_security_number(self) -> None:
        """SSN (NNN-NN-NNNN) must be redacted before text reaches an LLM.

        The de-identification contract lists SSN as PII, but no prior pattern
        matched the SSN 3-2-4 shape: the date patterns require 1-2 digit leading
        groups and the phone pattern requires a 3-digit middle group. An SSN
        therefore leaked through ``sanitise_clinical_text`` unredacted.
        """
        result = sanitise_clinical_text("Patient SSN 123-45-6789 on file.")
        assert "123-45-6789" not in result
        assert "[REDACTED-SSN]" in result
        # Adjacent clinical content must be preserved.
        assert "Patient" in result and "file" in result

    def test_redacts_phone_number(self) -> None:
        """Phone number patterns must be replaced with [REDACTED-PHONE]."""
        result = sanitise_clinical_text("Contact: 555-867-5309")
        assert "555-867-5309" not in result

    def test_redacts_parenthesized_area_code_phone(self) -> None:
        """A phone with a parenthesised area code must be redacted.

        The phone regex was anchored with a leading ``\\b`` and only accepted a
        bare 3-digit area code, so a common ``(415) 555-1234`` number (whose
        ``(`` is a non-word character with no preceding word boundary) leaked
        through ``sanitise_clinical_text`` unredacted into text passed to the
        LLM. Parenthesised and country-code-prefixed numbers must be redacted.
        """
        paren_result = sanitise_clinical_text("Call the clinic at (415) 555-1234 today.")
        assert "415" not in paren_result
        assert "555-1234" not in paren_result
        assert "[REDACTED-PHONE]" in paren_result

        country_result = sanitise_clinical_text("Reachable at +1 415-555-1234.")
        assert "415-555-1234" not in country_result
        assert "[REDACTED-PHONE]" in country_result

    def test_redacts_email(self) -> None:
        """Email addresses must be replaced with [REDACTED-EMAIL]."""
        result = sanitise_clinical_text("Email: patient@example.com")
        assert "patient@example.com" not in result

    def test_redacts_multi_label_email_domain_fully(self) -> None:
        """Subdomain / compound-TLD email domains must not leak a trailing fragment.

        The domain pattern previously matched only the first dotted label, so a
        subdomain (``mail.hospital.org``) or compound TLD (``acme.co.uk``) left a
        recognizable ``.org`` / ``.co.uk`` fragment revealing the organisation.
        """
        subdomain = sanitise_clinical_text("Contact john.doe@mail.hospital.org for records.")
        assert "[REDACTED-EMAIL]" in subdomain
        assert ".org" not in subdomain
        assert "hospital" not in subdomain

        compound_tld = sanitise_clinical_text("Email a@team.acme.co.uk please.")
        assert "[REDACTED-EMAIL]" in compound_tld
        assert ".co.uk" not in compound_tld
        assert "acme" not in compound_tld

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Mrs. Jane Canary reports chest pain", "[REDACTED-NAME] reports chest pain"),
            ("seen by Dr Smith, cardiology", "seen by [REDACTED-NAME], cardiology"),
            ("Mr. O'Neil-Smith's daughter", "[REDACTED-NAME] daughter"),
            ("Patient name: Jane Canary.", "Patient name: [REDACTED-NAME]."),
            ("NAME: Jane Canary", "NAME: [REDACTED-NAME]"),
            ("Mr. John Q. Canary reports pain", "[REDACTED-NAME] reports pain"),
            ("Name: José García.", "Name: [REDACTED-NAME]."),
            ("Dra. Ana Núñez-Peña", "Dra. Ana Núñez-Peña"),
            ("Mr. Canary\nChest Pain at rest", "[REDACTED-NAME]\nChest Pain at rest"),
            ("Mr. J.Q. Canary reports pain", "[REDACTED-NAME] reports pain"),
            ("Name: Jose\u0301 Garci\u0301a.", "Name: [REDACTED-NAME]."),
            ("Mr. Canary Dr. Smith reviewed", "[REDACTED-NAME] [REDACTED-NAME] reviewed"),
            ("Name: María Del Carmen García López", "Name: [REDACTED-NAME]"),
            ("Prof. Dr. John Canary reports pain", "Prof. [REDACTED-NAME] reports pain"),
            ("Name: Canary, Jane; chest pain", "Name: [REDACTED-NAME]; chest pain"),
            ("Mr. John van der Canary reports chest pain", "[REDACTED-NAME] reports chest pain"),
            ("Name: Maria de la Canary", "Name: [REDACTED-NAME]"),
            ("Mr. Canary COPD exacerbation", "[REDACTED-NAME] COPD exacerbation"),
            ("Mr. Canary de novo lesion", "[REDACTED-NAME] de novo lesion"),
        ],
    )
    def test_redacts_honorific_and_labelled_names(self, text: str, expected: str) -> None:
        """Names introduced by an honorific or a ``Name:`` label are redacted."""
        assert sanitise_clinical_text(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("MRN: 12345 reports chest pain", "[REDACTED-MRN] reports chest pain"),
            ("mrn 7", "[REDACTED-MRN]"),
            ("MRN#123456789012", "[REDACTED-MRN]"),
            ("MR 2+ on echo", "MR 2+ on echo"),
        ],
    )
    def test_mrn_labelled_numbers_of_any_length_are_redacted(
        self, text: str, expected: str
    ) -> None:
        """``MRN`` labels any number; a bare ``MR`` (mitral regurgitation) needs 6+ digits."""
        assert sanitise_clinical_text(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "MS Contin 15 mg twice daily",
            "dr. ordered troponin",
            "Patient: 65-year-old with chest pain",
            "Troponin I elevated; aspirin given",
            "Drug name: Warfarin 5 mg",
            "Generic name: Atorvastatin",
        ],
    )
    def test_name_rules_leave_clinical_text_alone(self, text: str) -> None:
        """Without an honorific or ``Name:`` label, nothing is treated as a name."""
        assert sanitise_clinical_text(text) == text

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # Dates
            ("at 2024-05-06T03:12:44Z, then", "at [REDACTED-DOB], then"),
            ("at 2024-05-06T03:12:44.120+02:00.", "at [REDACTED-DOB]."),
            ("on 14.01.2024 with", "on [REDACTED-DOB] with"),
            ("stay 1/28-2/3/2024 for", "stay [REDACTED-DOB] for"),
            ("on March 14, 2023 and Mar 9 '24.", "on [REDACTED-DOB] and [REDACTED-DOB]."),
            ("born 9 June 1971, UK", "born [REDACTED-DOB], UK"),
            ("on the 14th of September and", "on the [REDACTED-DOB] and"),
            ("ON 14 MAR 2024 AND MAY 5, 2024", "ON [REDACTED-DOB] AND [REDACTED-DOB]"),
            ("since August 2023; biopsy", "since [REDACTED-DOB]; biopsy"),
            ("inpatient March 14-16 for", "inpatient [REDACTED-DOB] for"),
            ("seen May 5th.", "seen [REDACTED-DOB]."),
            (
                "CKD stage 3 June 2020, INR 2.4 March 14",
                "CKD stage 3 [REDACTED-DOB], INR 2.4 [REDACTED-DOB]",
            ),
            ("on 3 Mar 24, 14-MAR-23", "on [REDACTED-DOB], [REDACTED-DOB]"),
            ("on 2024/05/06, 14-March-2023", "on [REDACTED-DOB], [REDACTED-DOB]"),
            # Words that only look like a unit after a date
            ("March 14 L knee pain", "[REDACTED-DOB] L knee pain"),
            (
                "March 14 h/o CAD, March 15 CC: pain",
                "[REDACTED-DOB] h/o CAD, [REDACTED-DOB] CC: pain",
            ),
            (
                "March 14 day 3, March 15 drop in Hgb",
                "[REDACTED-DOB] day 3, [REDACTED-DOB] drop in Hgb",
            ),
            ("March 14,2023 and March 15/BP 120", "[REDACTED-DOB] and [REDACTED-DOB]/BP 120"),
            # Phone and fax numbers
            ("call +44 7700 900 312, or", "call [REDACTED-PHONE], or"),
            ("call +49 (0)171 3920041.", "call [REDACTED-PHONE]."),
            ("work +1 (415) 555-0176 ext. 204, cell", "work [REDACTED-PHONE], cell"),
            (
                "Tel 020 7946 0817, mobile 07700 900461",
                "Tel [REDACTED-PHONE], mobile [REDACTED-PHONE]",
            ),
            ("Phone: 555-0118", "Phone: [REDACTED-PHONE]"),
            ("Fax no. 2125550187", "Fax no. [REDACTED-PHONE]"),
            # The numbers after a phone number stay
            ("+44 7700 900461 142/88", "[REDACTED-PHONE] 142/88"),
            ("Phone 2125550187 98.6 F", "Phone [REDACTED-PHONE] 98.6 F"),
            ("+61 491 570 156 40 mg", "[REDACTED-PHONE] 40 mg"),
            # SSN and MRN
            ("SSN 987654322 on file", "SSN [REDACTED-SSN] on file"),
            ("Social Security No. 987 65 4321", "Social Security No. [REDACTED-SSN]"),
            ("MRN: H-7729-041 seen", "[REDACTED-MRN] seen"),
            ("MRN 12-345", "[REDACTED-MRN]"),
            # What follows a hyphen can be an allergy that must be screened
            ("MRN: 12345-HCTZ (rash)", "[REDACTED-MRN]-HCTZ (rash)"),
            ("MRN: 12345-ASA, MRN 12345-PLAVIX", "[REDACTED-MRN]-ASA, [REDACTED-MRN]-PLAVIX"),
            ("MRN: 12345-B12 (rash)", "[REDACTED-MRN]-B12 (rash)"),
            ("MRN: 12345-5-FU, MRN: 12345-17-OHP", "[REDACTED-MRN]-5-FU, [REDACTED-MRN]-17-OHP"),
            ("MRN: AB1234-chest pain/BP 120", "[REDACTED-MRN]-chest pain/BP 120"),
            ("MRN H7729041 seen", "[REDACTED-MRN] seen"),
            ("MRN 12-34-5678-90", "[REDACTED-MRN]"),
            # An address or number is taken whole, whatever it contains
            ("to jane.doe1980-01-16@example.com.", "to [REDACTED-EMAIL]."),
            ("to jane.415-555-0133@example.com.", "to [REDACTED-EMAIL]."),
            ("to jane2024-05-06@example.com.", "to [REDACTED-EMAIL]."),
            ("to first.+447700900312@example.com.", "to [REDACTED-EMAIL]."),
            ("to mrnAB12345@mail.example.org.", "to [REDACTED-EMAIL]."),
            ("(415) 555-0134.jo@example.com", "[REDACTED-EMAIL]"),
            ("+1 202 555 0150 415 555 0112", "[REDACTED-PHONE] [REDACTED-PHONE]"),
            ("+1 212 555 0101 78 years old", "[REDACTED-PHONE] 78 years old"),
            ("+44 7700 900461 78 M", "[REDACTED-PHONE] 78 M"),
            ("+61 491 570 156 78 M", "[REDACTED-PHONE] 78 M"),
            ("Phone: 212-555-0103x42", "Phone: [REDACTED-PHONE]"),
            ("Phone 2125550187x55 or", "Phone [REDACTED-PHONE] or"),
            ("+44 20 7946 0817x12 or", "[REDACTED-PHONE] or"),
            ("Tel: (020) 7946 0817", "Tel: [REDACTED-PHONE]"),
            ("Call +49 172 555\n0123", "Call [REDACTED-PHONE]"),
            ("Phone: 2125550187 98 bpm", "Phone: [REDACTED-PHONE] 98 bpm"),
            ("Phone: 555-0118 78 M", "Phone: [REDACTED-PHONE] 78 M"),
            ("Phone: 2125550187 78 M", "Phone: [REDACTED-PHONE] 78 M"),
            ("212-555-0104 x10 days", "[REDACTED-PHONE] x10 days"),
            ("212-555-0103 x4201 or", "[REDACTED-PHONE] or"),
            ("212-555-0103 ext 2+ edema", "[REDACTED-PHONE] ext 2+ edema"),
            ("Phone: +49 30 1234567 78-year-old male", "Phone: [REDACTED-PHONE] 78-year-old male"),
            ("Phone: +49 30 1234567 78 M", "Phone: [REDACTED-PHONE] 78 M"),
            ("+49 30 12345 78 y.o. man", "[REDACTED-PHONE] 78 y.o. man"),
            ("+353 20 915 1234 2+ edema", "[REDACTED-PHONE] 2+ edema"),
            ("Tel 089 12345 78 F", "Tel [REDACTED-PHONE] 78 F"),
            # A number that belongs to the words before a date
            ("GA 34+5 March 14", "GA 34+5 [REDACTED-DOB]"),
            ("ratio 1:2 March 14", "ratio 1:2 [REDACTED-DOB]"),
            ("INR 2 March 14, K: 4 March 2024", "INR 2 [REDACTED-DOB], K: 4 [REDACTED-DOB]"),
            ("vaccine dose 2 March 14", "vaccine dose 2 [REDACTED-DOB]"),
            (
                "from 3 March, on 3 March and 5 April 2024",
                "from 3 March, on [REDACTED-DOB] and [REDACTED-DOB]",
            ),
            (
                "eGFR 25 March 2024; eGFR 18 April 2024",
                "eGFR 25 [REDACTED-DOB]; eGFR 18 [REDACTED-DOB]",
            ),
            ("INR 1.5–2 March 14", "INR 1.5–2 [REDACTED-DOB]"),
            ("INR 2 - 3 March 14", "INR 2 - 3 [REDACTED-DOB]"),
            ("GA 34 + 5 March 14", "GA 34 + 5 [REDACTED-DOB]"),
            ("INR was 2 March 14", "INR was 2 [REDACTED-DOB]"),
            ("DOB:9 June 1971", "DOB:[REDACTED-DOB]"),
            ("Medical Record Number: 00482913", "[REDACTED-MRN]"),
            ("MRN 12/17/2020", "MRN [REDACTED-DOB]"),
        ],
    )
    def test_formats_found_by_the_deid_benchmark_are_redacted(
        self, text: str, expected: str
    ) -> None:
        """Common ways to write a date, phone number, SSN or MRN that used to be left in."""
        assert sanitise_clinical_text(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "Symptoms may 5 times a week; she may 10 mg",
            "May 5 - 10 mg be given? May 1 patch be applied now? May 2 more doses? May 5.",
            "Mar 5 - 10 mg, Dec 5 – 10 mg, Dec 1 patch, Dec 1 more dose, Mar 1 to 2 tabs",
            "eGFR 25 March, last visit 3 March",
            "MRN: B12 allergy, MRN: HCTZ-25, MRN: COVID-19, MRN: 12345HCTZ",
            "May 10 mg be given? May 2.5 mg? May 5-10 mg?",
            "MAY 2 TABS PRN; MAR 14 reviewed; May 10 MG be given?",
            "Take 2 May repeat in 4 hours",
            "May 1 g acetaminophen be given? May 1 to 2 tablets? May 1 L NS? May 1 unit PRBC?",
            "Moderna mRNA-1273 and mRNA-1345 vaccines, mRNA 1273, MRN mRNA-1273",
            "Dec 10 mg weekly, Dec 2000 mL fluids",
            "Marching 14 steps, Mayo 2010 score",
            "Strength 4/5, BP 142/88, 1/2 tablet, 12/7 course",
            "Na 138 24 1250, ratio 1.2.3, version 10.1.20",
            "Fluid balance +1200 mL, reflexes +2, 3+ edema",
            "I/O +1200 1500 mL",
            "+1200 1500 1600 1200 mL",
            "+1200 1500 160 1200 mL, +30 1200 1500 1600 mL, +1200 1500 1600",
            "Fax 10 pages; phone visit 3 of 4; mobile 2-3 times",
            "phone review of 1200 units",
            "MRN:\nT2DM and COPD",
            "MRN pending",
            "Warfarin since 2019, age 67, 1984 to 2006",
            "Social security benefits 1200 a month",
        ],
    )
    def test_date_phone_and_record_rules_leave_clinical_text_alone(self, text: str) -> None:
        """Doses, ratios, pressures, bare years and the verb 'may' are not identifiers."""
        assert sanitise_clinical_text(text) == text

    @pytest.mark.parametrize("blank", [" " * 21, " " * 500, "\n\t "])
    @pytest.mark.parametrize("label", ["MRN", "MRN:", "mrn #"])
    def test_any_blank_run_between_mrn_and_number(self, label: str, blank: str) -> None:
        """Column layouts put many blanks between the label and the number."""
        assert sanitise_clinical_text(f"{label}{blank}00482913 seen") == "[REDACTED-MRN] seen"

    @pytest.mark.parametrize("unit", ["1-", "A-", "a.", "a@", "a.b@", "a@b.c-", ".", "@-."])
    def test_long_runs_around_email_characters_stay_fast(self, unit: str) -> None:
        """The email rule used to take quadratic time on runs such as ``1-1-1-``."""
        started = time.perf_counter()
        sanitise_clinical_text(unit * 100_000)
        assert time.perf_counter() - started < 5

    def test_base_rules_remove_what_they_did_as_separate_substitutions(self) -> None:
        """The other rules only add to the base rules, so these must stay as they were."""
        rules = [
            (r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", "DOB"),
            (r"\b\d{4}-\d{2}-\d{2}\b", "DOB"),
            (r"\b\d{1,2}-[A-Za-z]{3}-\d{4}\b", "DOB"),
            (r"(?i:\bMRN\s*[:#]?\s*\d{1,12}\b)", "MRN"),
            (r"(?i:\bMR:?\s*\d{6,12}\b)", "MRN"),
            (r"\b\d{3}-\d{2}-\d{4}\b", "SSN"),
            (
                r"(?<!\w)(?:\+?\d{1,3}[-.\s])?(?:\(\d{3}\)[-.\s]?|\d{3}[-.\s])\d{3}[-.\s]?\d{4}(?!\w)",
                "PHONE",
            ),
            (r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b", "EMAIL"),
        ]
        parts = "MRN MRN: mr #12 1980-01-16 3/4/24 15-Jan-2020 312-555-0142 (312) 555-0142 +1 "
        parts += "987-65-4320 00482913 jo.a @example.com @b.example.org 2024-05-06T03:12Z x é"
        rng = random.Random(3)
        for _ in range(20_000):
            words = rng.choices(parts.split(), k=rng.randint(1, 7))
            text = "".join(
                word + rng.choice(["", " ", " ", "-", ".", ":", "\n  "]) for word in words
            )
            expected = text
            for pattern, kind in rules:
                expected = re.sub(pattern, f"[REDACTED-{kind}]", expected)
            expected = re.sub(r"(\[REDACTED-\w+\])\1+", r"\1", expected)
            assert _base_redaction(text).render() == expected

    def test_email_rule_finds_the_same_addresses_as_the_plain_pattern(self) -> None:
        """The linear search equals the regular expression that defines an address."""
        pattern = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
        rng = random.Random(5)
        for _ in range(20_000):
            text = "".join(
                rng.choices("ab1é_.-+@ ,", weights=[3, 2, 2, 1, 1, 4, 2, 1, 4, 1, 1], k=24)
            )
            assert _email_spans(text) == [match.span() for match in pattern.finditer(text)]

    @pytest.mark.parametrize("label", ["MRN", "SSN", "Phone", "March 14", "+44 77", "Fax no."])
    def test_long_blank_runs_after_a_label_stay_fast(self, label: str) -> None:
        """A label followed by a very long blank run must not take quadratic time."""
        text = label + " " * 100_000 + "x"
        started = time.perf_counter()
        assert sanitise_clinical_text(text) == text.replace("March 14", "[REDACTED-DOB]")
        assert time.perf_counter() - started < 5

    def test_preserves_clinical_content(self) -> None:
        """Clinical observations must not be redacted."""
        text = "Patient presents with elevated troponin and chest pain"
        result = sanitise_clinical_text(text)
        assert "troponin" in result
        assert "chest pain" in result
