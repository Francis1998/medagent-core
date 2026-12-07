"""Where each calculator input comes from in FHIR R4 data (RESEARCH USE ONLY).

Every input of every registered calculator has exactly one source:

* :class:`PatientSource` - age from ``Patient.birthDate`` at ``as_of``; sex from
  ``Patient.gender`` (``other``/``unknown``/absent leave it missing).
* :class:`ObservationSource` - LOINC-coded ``Observation`` values (or
  ``Observation.component`` values, e.g. inside a blood-pressure panel) in a
  lookback window, converted to the calculator's canonical unit.
* :class:`ReferenceHighSource` - the upper reference limit
  (``referenceRange.high``) of the Observation selected for another input.
* :class:`ConditionSource` - ``Condition`` resources matched by SNOMED CT
  concept or ICD-10-CM code prefix.
* :class:`MedicationSource` - current medications matched by ingredient name
  (a match sets the input true; no match never makes it false).
* :class:`ClinicianSource` - clinician judgement, bedside findings and criteria
  that coded data cannot establish; never inferred, supplied as overrides. A
  ``hint`` shows the related FHIR data without using it.

The tables are data, so the guide and the tests enumerate every code used.
"""

from __future__ import annotations

from dataclasses import dataclass

LOINC = "http://loinc.org"
SNOMED = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"

# Lookback categories: (default hours, maximum hours a request may ask for).
LOOKBACK_CATEGORIES: dict[str, tuple[int, int]] = {
    "vital_signs": (24, 72),
    "laboratory": (168, 2160),
    "troponin": (24, 168),
}

# Absence semantics for Condition and medication inputs.
ABSENT_IF_LIST_COMPLETE = "false_if_list_complete"
ABSENT_NEEDS_CLINICIAN = "needs_clinician_input"

RATE_UNITS = ("/min", "{beats}/min", "{breaths}/min", "beats/min", "breaths/min", "1/min")
SCORE_UNITS = ("{score}", "{points}", "score", "points", "1")


@dataclass(frozen=True)
class LoincCode:
    """One accepted LOINC code; ``units`` restricts which calculator units it may carry."""

    code: str
    display: str
    units: tuple[str, ...] | None = None


@dataclass(frozen=True)
class PatientSource:
    """``Patient.birthDate`` (``field="age"``) or ``Patient.gender`` (``field="sex"``)."""

    field: str

    def describe(self) -> str:
        if self.field == "age":
            return "completed years from Patient.birthDate at as_of"
        return "Patient.gender: female or male (other, unknown or absent -> missing)"


@dataclass(frozen=True)
class ObservationSource:
    """LOINC-coded Observation values in a lookback window.

    ``select`` is ``latest`` (most recent valid value) or ``earliest`` (the first
    valid value in the window, for an "initial" measurement). ``unit_synonyms``
    are recorded spellings that mean the calculator's canonical unit;
    ``common_unit`` converts values (and the upper reference limit) of an input
    without a calculator unit to one unit, e.g. troponin to ng/L.
    """

    codes: tuple[LoincCode, ...]
    category: str
    select: str = "latest"
    unit_synonyms: tuple[str, ...] = ()
    dimensionless: bool = False
    common_unit: str | None = None

    @property
    def code_values(self) -> tuple[str, ...]:
        return tuple(code.code for code in self.codes)

    def describe(self) -> str:
        which = "most recent" if self.select == "latest" else "earliest (initial)"
        codes = ", ".join(self.code_values)
        return (
            f"{which} valid Observation (status final, amended or corrected) in the "
            f"{self.category} lookback window, LOINC {codes} (value or component)"
        )


@dataclass(frozen=True)
class ReferenceHighSource:
    """``referenceRange.high`` of the Observation selected for ``of``, in its unit."""

    of: str

    def describe(self) -> str:
        return (
            f"referenceRange.high (type normal or absent) of the Observation selected for "
            f"{self.of}, converted to that Observation's unit"
        )


@dataclass(frozen=True)
class CodeSet:
    """Condition codes: SNOMED CT concepts (exact) and ICD-10-CM prefixes or ranges.

    ICD-10-CM codes are hierarchical, so ``I50`` matches ``I50.9`` and ``I5022``;
    ``icd10cm_ranges`` are inclusive three-character category ranges and
    ``icd10cm_exclude`` removes prefixes from the match. ``icd10cm_ambiguous``
    codes suggest the criterion without establishing it (e.g. ``Z86.73``, TIA or
    cerebral infarction): they need clinician confirmation. SNOMED CT matching
    is exact (no subsumption): listed concepts only.
    """

    id: str
    label: str
    snomed: tuple[tuple[str, str], ...] = ()
    icd10cm: tuple[tuple[str, str], ...] = ()
    icd10cm_ranges: tuple[tuple[str, str, str], ...] = ()
    icd10cm_exclude: tuple[str, ...] = ()
    icd10cm_ambiguous: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ConditionSource:
    """A history or current-diagnosis input derived from Condition resources.

    ``history`` inputs ("prior stroke") count a matching Condition whatever its
    clinicalStatus (a resolved stroke is still a prior stroke); current inputs
    count only clinicalStatus active, recurrence or relapse; ``current_code_set``
    adds codes that count only while active (e.g. anaemia as a current bleeding
    predisposition next to a history of major bleeding). ``absent`` says what no
    matching Condition means: ``false_if_list_complete`` (false only when the
    caller asserts ``problem_list_complete``) or ``needs_clinician_input`` (the
    published definition has criteria that coded diagnoses cannot show).
    """

    code_set: CodeSet
    history: bool
    absent: str = ABSENT_IF_LIST_COMPLETE
    current_code_set: CodeSet | None = None

    def describe(self) -> str:
        statuses = (
            "any clinicalStatus (history)"
            if self.history
            else ("clinicalStatus active, recurrence or relapse")
        )
        if self.current_code_set is not None:
            statuses += f", or code set {self.current_code_set.id} while active"
        absent = (
            "false when problem_list_complete is true, else missing"
            if self.absent == ABSENT_IF_LIST_COMPLETE
            else "needs clinician input"
        )
        return f"Condition in code set {self.code_set.id} with {statuses}; none -> {absent}"


@dataclass(frozen=True)
class MedicationSource:
    """A current medication (active/on-hold) whose name contains one of ``ingredients``.

    A match sets the input true. No match never sets it false: brand names and
    unlisted ingredients are not recognised, so the clinician confirms absence.
    """

    id: str
    label: str
    ingredients: tuple[str, ...]

    def describe(self) -> str:
        return (
            f"current MedicationRequest/MedicationStatement in use at as_of naming "
            f"{self.label}; none -> needs clinician input"
        )


@dataclass(frozen=True)
class ClinicianSource:
    """Clinician judgement or a criterion coded data cannot establish: never inferred.

    ``hint`` names FHIR data related to the criterion; it is shown as evidence for
    the clinician but never used as the value.
    """

    why: str
    hint: ObservationSource | ConditionSource | None = None

    def describe(self) -> str:
        return f"needs clinician input: {self.why}"


Source = (
    PatientSource
    | ObservationSource
    | ReferenceHighSource
    | ConditionSource
    | MedicationSource
    | ClinicianSource
)


# ---------------------------------------------------------------------------
# Observation sources (LOINC codes verified against the NLM LOINC table)
# ---------------------------------------------------------------------------

RESPIRATORY_RATE = ObservationSource(
    (LoincCode("9279-1", "Respiratory rate"),), "vital_signs", unit_synonyms=RATE_UNITS
)
HEART_RATE = ObservationSource(
    (LoincCode("8867-4", "Heart rate"),), "vital_signs", unit_synonyms=RATE_UNITS
)
SYSTOLIC_BP = ObservationSource(
    (LoincCode("8480-6", "Systolic blood pressure"),), "vital_signs", unit_synonyms=("mm[Hg]",)
)
DIASTOLIC_BP = ObservationSource(
    (LoincCode("8462-4", "Diastolic blood pressure"),), "vital_signs", unit_synonyms=("mm[Hg]",)
)
OXYGEN_SATURATION = ObservationSource(
    (
        LoincCode("59408-5", "Oxygen saturation in Arterial blood by Pulse oximetry"),
        LoincCode("2708-6", "Oxygen saturation in Arterial blood"),
    ),
    "vital_signs",
)
TEMPERATURE = ObservationSource(
    (
        LoincCode("8310-5", "Body temperature"),
        LoincCode("8331-1", "Oral temperature"),
        LoincCode("8328-7", "Axillary temperature"),
        LoincCode("8332-9", "Rectal temperature"),
        LoincCode("8333-7", "Tympanic membrane temperature"),
    ),
    "vital_signs",
)
GCS_EYE = ObservationSource(
    (LoincCode("9267-6", "Glasgow coma score eye opening"),),
    "vital_signs",
    dimensionless=True,
)
GCS_VERBAL = ObservationSource(
    (LoincCode("9270-0", "Glasgow coma score verbal"),), "vital_signs", dimensionless=True
)
GCS_MOTOR = ObservationSource(
    (LoincCode("9268-4", "Glasgow coma score motor"),), "vital_signs", dimensionless=True
)
CREATININE = ObservationSource(
    (
        LoincCode("2160-0", "Creatinine [Mass/volume] in Serum or Plasma"),
        LoincCode("14682-9", "Creatinine [Moles/volume] in Serum or Plasma"),
    ),
    "laboratory",
)
BILIRUBIN = ObservationSource(
    (
        LoincCode("1975-2", "Bilirubin.total [Mass/volume] in Serum or Plasma"),
        LoincCode("14631-6", "Bilirubin.total [Moles/volume] in Serum or Plasma"),
    ),
    "laboratory",
)
ALBUMIN = ObservationSource(
    (
        LoincCode("1751-7", "Albumin [Mass/volume] in Serum or Plasma"),
        LoincCode(
            "61151-7",
            "Albumin [Mass/volume] in Serum or Plasma by Bromocresol green (BCG) dye binding "
            "method",
        ),
        LoincCode(
            "61152-5",
            "Albumin [Mass/volume] in Serum or Plasma by Bromocresol purple (BCP) dye binding "
            "method",
        ),
    ),
    "laboratory",
)
INR = ObservationSource(
    (
        LoincCode("6301-6", "INR in Platelet poor plasma by Coagulation assay"),
        LoincCode("34714-6", "INR in Blood by Coagulation assay"),
        LoincCode("46418-0", "INR in Capillary blood by Coagulation assay"),
    ),
    "laboratory",
    dimensionless=True,
)
SODIUM = ObservationSource(
    (LoincCode("2951-2", "Sodium [Moles/volume] in Serum or Plasma"),), "laboratory"
)
# BUN (mass) converts with the calculator's BUN factor; urea (moles) is used as is.
# A urea mass concentration is neither, so each code accepts only its own unit.
UREA = ObservationSource(
    (
        LoincCode("22664-7", "Urea [Moles/volume] in Serum or Plasma", units=("mmol/L",)),
        LoincCode("3094-0", "Urea nitrogen [Mass/volume] in Serum or Plasma", units=("mg/dL",)),
    ),
    "laboratory",
)
TROPONIN = ObservationSource(
    (
        LoincCode("6598-7", "Troponin T.cardiac [Mass/volume] in Serum or Plasma"),
        LoincCode("10839-9", "Troponin I.cardiac [Mass/volume] in Serum or Plasma"),
        LoincCode(
            "67151-1",
            "Troponin T.cardiac [Mass/volume] in Serum or Plasma by High sensitivity method",
        ),
        LoincCode(
            "89579-7",
            "Troponin I.cardiac [Mass/volume] in Serum or Plasma by High sensitivity method",
        ),
    ),
    "troponin",
    select="earliest",
    common_unit="ng/L",
)


# ---------------------------------------------------------------------------
# Condition code sets (SNOMED CT via tx.fhir.org, ICD-10-CM via the NLM table)
# ---------------------------------------------------------------------------

HEART_FAILURE = CodeSet(
    "heart_failure",
    "Heart failure",
    snomed=(
        ("84114007", "Heart failure"),
        ("42343007", "Congestive heart failure"),
        ("85232009", "Left ventricular failure"),
        ("703272007", "Heart failure with reduced ejection fraction"),
    ),
    icd10cm=(
        ("I50", "Heart failure"),
        ("I11.0", "Hypertensive heart disease with heart failure"),
        ("I13.0", "Hypertensive heart and chronic kidney disease with heart failure (CKD 1-4)"),
        ("I13.2", "Hypertensive heart and chronic kidney disease with heart failure (CKD 5)"),
        ("I09.81", "Rheumatic heart failure"),
    ),
)
HYPERTENSION = CodeSet(
    "hypertension",
    "Hypertension",
    snomed=(("38341003", "Hypertensive disorder"), ("59621000", "Essential hypertension")),
    icd10cm=(
        ("I10", "Essential (primary) hypertension"),
        ("I11", "Hypertensive heart disease"),
        ("I12", "Hypertensive chronic kidney disease"),
        ("I13", "Hypertensive heart and chronic kidney disease"),
        ("I15", "Secondary hypertension"),
        ("I16", "Hypertensive crisis"),
    ),
)
DIABETES = CodeSet(
    "diabetes",
    "Diabetes mellitus",
    snomed=(
        ("73211009", "Diabetes mellitus"),
        ("44054006", "Type 2 diabetes mellitus"),
        ("46635009", "Type 1 diabetes mellitus"),
    ),
    icd10cm=(
        ("E08", "Diabetes mellitus due to underlying condition"),
        ("E09", "Drug or chemical induced diabetes mellitus"),
        ("E10", "Type 1 diabetes mellitus"),
        ("E11", "Type 2 diabetes mellitus"),
        ("E13", "Other specified diabetes mellitus"),
    ),
)
STROKE_TIA_THROMBOEMBOLISM = CodeSet(
    "stroke_tia_thromboembolism",
    "Ischaemic stroke, TIA or systemic thromboembolism",
    snomed=(
        ("230690007", "Cerebrovascular accident"),
        ("422504002", "Ischemic stroke"),
        ("432504007", "Cerebral infarction"),
        ("266257000", "Transient cerebral ischemia"),
    ),
    icd10cm=(
        ("I63", "Cerebral infarction"),
        ("G45", "Transient cerebral ischemic attacks and related syndromes"),
        ("I69.3", "Sequelae of cerebral infarction"),
        ("Z86.73", "Personal history of TIA and cerebral infarction without residual deficits"),
        ("I74", "Arterial embolism and thrombosis"),
    ),
    icd10cm_exclude=("G45.4",),  # transient global amnesia is not a TIA
)
STROKE = CodeSet(
    "stroke",
    "Stroke (ischaemic or haemorrhagic)",
    snomed=(
        ("230690007", "Cerebrovascular accident"),
        ("422504002", "Ischemic stroke"),
        ("432504007", "Cerebral infarction"),
        ("274100004", "Cerebral hemorrhage"),
    ),
    icd10cm=(
        ("I60", "Nontraumatic subarachnoid hemorrhage"),
        ("I61", "Nontraumatic intracerebral hemorrhage"),
        ("I63", "Cerebral infarction"),
        ("I69.0", "Sequelae of nontraumatic subarachnoid hemorrhage"),
        ("I69.1", "Sequelae of nontraumatic intracerebral hemorrhage"),
        ("I69.3", "Sequelae of cerebral infarction"),
    ),
    icd10cm_ambiguous=(
        ("Z86.73", "Personal history of TIA and cerebral infarction without residual deficits"),
    ),
)
VASCULAR_DISEASE = CodeSet(
    "vascular_disease",
    "Prior myocardial infarction, peripheral artery disease or aortic plaque",
    snomed=(
        ("22298006", "Myocardial infarction"),
        ("399957001", "Peripheral arterial occlusive disease"),
        ("400047006", "Peripheral vascular disease"),
    ),
    icd10cm=(
        ("I21", "Acute myocardial infarction"),
        ("I22", "Subsequent myocardial infarction"),
        ("I25.2", "Old myocardial infarction"),
        ("I70", "Atherosclerosis (incl. aorta I70.0 and extremity arteries I70.2)"),
        ("I73.9", "Peripheral vascular disease, unspecified"),
    ),
)
ATHEROSCLEROTIC_DISEASE = CodeSet(
    "atherosclerotic_disease",
    "Prior myocardial infarction, coronary revascularisation, stroke or peripheral artery disease",
    snomed=(
        ("22298006", "Myocardial infarction"),
        ("422504002", "Ischemic stroke"),
        ("432504007", "Cerebral infarction"),
        ("399957001", "Peripheral arterial occlusive disease"),
        ("400047006", "Peripheral vascular disease"),
    ),
    icd10cm=(
        ("I21", "Acute myocardial infarction"),
        ("I22", "Subsequent myocardial infarction"),
        ("I25.2", "Old myocardial infarction"),
        ("Z95.1", "Presence of aortocoronary bypass graft"),
        ("Z95.5", "Presence of coronary angioplasty implant and graft"),
        ("Z98.61", "Coronary angioplasty status"),
        ("I63", "Cerebral infarction"),
        ("I69.3", "Sequelae of cerebral infarction"),
        ("I70.2", "Atherosclerosis of native arteries of the extremities"),
        ("I73.9", "Peripheral vascular disease, unspecified"),
    ),
    icd10cm_ambiguous=(
        ("Z86.73", "Personal history of TIA and cerebral infarction without residual deficits"),
    ),
)
HYPERCHOLESTEROLEMIA = CodeSet(
    "hypercholesterolemia",
    "Hypercholesterolaemia or hyperlipidaemia",
    snomed=(("13644009", "Hypercholesterolemia"), ("55822004", "Hyperlipidemia")),
    icd10cm=(
        ("E78.0", "Pure hypercholesterolemia"),
        ("E78.2", "Mixed hyperlipidemia"),
        ("E78.49", "Other hyperlipidemia"),
        ("E78.5", "Hyperlipidemia, unspecified"),
    ),
)
VENOUS_THROMBOEMBOLISM = CodeSet(
    "venous_thromboembolism",
    "Pulmonary embolism or deep vein thrombosis",
    snomed=(("59282003", "Pulmonary embolism"), ("128053003", "Deep venous thrombosis")),
    icd10cm=(
        ("I26", "Pulmonary embolism"),
        ("I82.4", "Acute embolism and thrombosis of deep veins of lower extremity"),
        ("I82.5", "Chronic embolism and thrombosis of deep veins of lower extremity"),
        ("I82.62", "Acute embolism and thrombosis of deep veins of upper extremity"),
        ("I82.72", "Chronic embolism and thrombosis of deep veins of upper extremity"),
        ("Z86.711", "Personal history of pulmonary embolism"),
        ("Z86.718", "Personal history of other venous thrombosis and embolism"),
    ),
)
MALIGNANCY = CodeSet(
    "malignancy",
    "Malignant neoplasm (excluding non-melanoma skin cancer C44)",
    snomed=(("363346000", "Malignant neoplastic disease"),),
    icd10cm_ranges=(
        ("C00", "C43", "Malignant neoplasms C00-C43"),
        ("C45", "C96", "Malignant neoplasms C45-C96"),
    ),
)
RENAL_DISEASE = CodeSet(
    "abnormal_renal_function",
    "Chronic dialysis, kidney transplant or end-stage renal disease",
    snomed=(
        ("105502003", "Dependence on renal dialysis"),
        ("714152005", "Chronic kidney disease stage 5 on dialysis"),
        ("433146000", "Chronic kidney disease stage 5"),
        ("737295003", "Transplanted kidney present"),
    ),
    icd10cm=(
        ("Z99.2", "Dependence on renal dialysis"),
        ("Z94.0", "Kidney transplant status"),
        ("N18.6", "End stage renal disease"),
    ),
)
CIRRHOSIS = CodeSet(
    "cirrhosis",
    "Cirrhosis of the liver",
    snomed=(("19943007", "Cirrhosis of liver"),),
    icd10cm=(
        ("K70.3", "Alcoholic cirrhosis of liver"),
        ("K71.7", "Toxic liver disease with fibrosis and cirrhosis of liver"),
        ("K74.3", "Primary biliary cirrhosis"),
        ("K74.4", "Secondary biliary cirrhosis"),
        ("K74.5", "Biliary cirrhosis, unspecified"),
        ("K74.6", "Other and unspecified cirrhosis of liver"),
    ),
)
MAJOR_BLEEDING = CodeSet(
    "major_bleeding",
    "Prior major bleeding",
    snomed=(
        ("74474003", "Gastrointestinal hemorrhage"),
        ("274100004", "Cerebral hemorrhage"),
    ),
    icd10cm=(
        ("K92.0", "Hematemesis"),
        ("K92.1", "Melena"),
        ("K92.2", "Gastrointestinal hemorrhage, unspecified"),
        ("I60", "Nontraumatic subarachnoid hemorrhage"),
        ("I61", "Nontraumatic intracerebral hemorrhage"),
        ("I62", "Other and unspecified nontraumatic intracranial hemorrhage"),
        ("D62", "Acute posthemorrhagic anemia"),
    ),
)
BLEEDING_PREDISPOSITION = CodeSet(
    "bleeding_predisposition",
    "Current predisposition to bleeding (anaemia, thrombocytopenia)",
    snomed=(
        ("271737000", "Anemia"),
        ("302215000", "Thrombocytopenic disorder"),
    ),
    icd10cm=(("D69.6", "Thrombocytopenia, unspecified"),),
    icd10cm_ranges=(("D50", "D64", "Anaemias D50-D64"),),
)

CODE_SETS: tuple[CodeSet, ...] = (
    ATHEROSCLEROTIC_DISEASE,
    BLEEDING_PREDISPOSITION,
    CIRRHOSIS,
    DIABETES,
    HEART_FAILURE,
    HYPERCHOLESTEROLEMIA,
    HYPERTENSION,
    MAJOR_BLEEDING,
    MALIGNANCY,
    RENAL_DISEASE,
    STROKE,
    STROKE_TIA_THROMBOEMBOLISM,
    VASCULAR_DISEASE,
    VENOUS_THROMBOEMBOLISM,
)

ANTIPLATELET_OR_NSAID = MedicationSource(
    "antiplatelet_or_nsaid",
    "an antiplatelet agent or NSAID",
    (
        "aspirin",
        "acetylsalicylic",
        "clopidogrel",
        "prasugrel",
        "ticagrelor",
        "ticlopidine",
        "dipyridamole",
        "cilostazol",
        "ibuprofen",
        "naproxen",
        "diclofenac",
        "ketorolac",
        "meloxicam",
        "celecoxib",
        "indomethacin",
        "etodolac",
        "nabumetone",
        "piroxicam",
        "sulindac",
        "ketoprofen",
        "flurbiprofen",
        "oxaprozin",
        "diflunisal",
        "etoricoxib",
    ),
)
ESTROGEN = MedicationSource(
    "estrogen",
    "an oestrogen (combined oral contraceptive or hormone replacement)",
    (
        "estradiol",
        "ethinylestradiol",
        "estrogen",
        "estrogens",
        "mestranol",
        "estropipate",
        "estriol",
        "estetrol",
    ),
)

AGE = PatientSource("age")
SEX = PatientSource("sex")


def _clinician(why: str) -> ClinicianSource:
    return ClinicianSource(why)


_EXAM = "a bedside examination finding that FHIR data cannot establish"
_HISTORY_TAKING = "elicited from the patient's history"

MAPPINGS: dict[str, dict[str, Source]] = {
    "centor_mcisaac": {
        "age": AGE,
        "temperature": TEMPERATURE,
        "cough_absent": _clinician(_HISTORY_TAKING),
        "tender_anterior_cervical_nodes": _clinician(_EXAM),
        "tonsillar_swelling_or_exudate": _clinician(_EXAM),
    },
    "cha2ds2_vasc": {
        "age": AGE,
        "sex": SEX,
        "congestive_heart_failure": ConditionSource(HEART_FAILURE, history=True),
        "hypertension": ConditionSource(HYPERTENSION, history=True),
        "diabetes": ConditionSource(DIABETES, history=True),
        "stroke_tia_thromboembolism": ConditionSource(STROKE_TIA_THROMBOEMBOLISM, history=True),
        "vascular_disease": ConditionSource(VASCULAR_DISEASE, history=True),
    },
    "child_pugh": {
        "bilirubin": BILIRUBIN,
        "albumin": ALBUMIN,
        "inr": INR,
        "ascites": _clinician("a graded clinical assessment (none, slight, moderate to severe)"),
        "encephalopathy": _clinician("a West Haven grade assigned by a clinician"),
    },
    "ckd_epi_2021": {"creatinine": CREATININE, "age": AGE, "sex": SEX},
    "curb_65": {
        "confusion": _clinician("new confusion is a bedside assessment (AMT <= 8)"),
        "urea": UREA,
        "respiratory_rate": RESPIRATORY_RATE,
        "systolic_bp": SYSTOLIC_BP,
        "diastolic_bp": DIASTOLIC_BP,
        "age": AGE,
    },
    "gcs": {"eye": GCS_EYE, "verbal": GCS_VERBAL, "motor": GCS_MOTOR},
    "has_bled": {
        "age": AGE,
        "uncontrolled_hypertension": _clinician(
            "uncontrolled hypertension is judged over time, not from one reading"
        ),
        "abnormal_renal_function": ConditionSource(
            RENAL_DISEASE, history=False, absent=ABSENT_NEEDS_CLINICIAN
        ),
        "abnormal_liver_function": ConditionSource(
            CIRRHOSIS, history=False, absent=ABSENT_NEEDS_CLINICIAN
        ),
        "stroke_history": ConditionSource(STROKE, history=True),
        "bleeding_history": ConditionSource(
            MAJOR_BLEEDING,
            history=True,
            absent=ABSENT_NEEDS_CLINICIAN,
            current_code_set=BLEEDING_PREDISPOSITION,
        ),
        "labile_inr": _clinician("INR stability or time in therapeutic range over months"),
        "antiplatelet_or_nsaid": ANTIPLATELET_OR_NSAID,
        "alcohol_excess": _clinician(
            ">= 8 drinks a week is a consumption history that an alcohol use disorder code "
            "does not establish"
        ),
    },
    "heart": {
        "history": _clinician("the clinician's suspicion of ACS from the history"),
        "ecg": _clinician("an ECG interpretation"),
        "age": AGE,
        "hypercholesterolemia": ConditionSource(HYPERCHOLESTEROLEMIA, history=True),
        "hypertension": ConditionSource(HYPERTENSION, history=True),
        "diabetes": ConditionSource(DIABETES, history=True),
        "smoking": _clinician("current smoking or stopping within 3 months, from the history"),
        "family_history": _clinician("premature cardiovascular disease in a parent or sibling"),
        "obesity": _clinician("body-mass index > 30 kg/m2 (not yet mapped from FHIR)"),
        "atherosclerotic_disease": ConditionSource(ATHEROSCLEROTIC_DISEASE, history=True),
        "troponin": TROPONIN,
        "troponin_uln": ReferenceHighSource("troponin"),
    },
    "meld_na": {
        "bilirubin": BILIRUBIN,
        "inr": INR,
        "creatinine": CREATININE,
        "sodium": SODIUM,
        "dialysis": _clinician(
            "two or more dialysis sessions (or >= 24 h of CVVHD) in the past 7 days, which a "
            "dialysis-dependence code does not establish"
        ),
    },
    "news2": {
        "respiratory_rate": RESPIRATORY_RATE,
        "oxygen_saturation": OXYGEN_SATURATION,
        "spo2_scale": _clinician("SpO2 Scale 2 is a clinician decision (default Scale 1)"),
        "supplemental_oxygen": _clinician("whether the patient is breathing supplemental oxygen"),
        "systolic_bp": SYSTOLIC_BP,
        "heart_rate": HEART_RATE,
        "consciousness": _clinician("an ACVPU assessment"),
        "temperature": TEMPERATURE,
    },
    "perc": {
        "age": AGE,
        "heart_rate": HEART_RATE,
        "oxygen_saturation": ClinicianSource(
            "PERC requires SpO2 measured on room air, which FHIR readings do not establish",
            hint=OXYGEN_SATURATION,
        ),
        "unilateral_leg_swelling": _clinician(_EXAM),
        "hemoptysis": _clinician(_HISTORY_TAKING),
        "recent_surgery_or_trauma": _clinician("surgery or trauma within 4 weeks"),
        "prior_pe_or_dvt": ConditionSource(VENOUS_THROMBOEMBOLISM, history=True),
        "hormone_use": ESTROGEN,
    },
    "qsofa": {
        "respiratory_rate": RESPIRATORY_RATE,
        "systolic_bp": SYSTOLIC_BP,
        "altered_mentation": _clinician("altered mentation is a bedside assessment"),
    },
    "wells_pe": {
        "clinical_dvt_signs": _clinician(_EXAM),
        "pe_most_likely_diagnosis": _clinician("clinician gestalt"),
        "heart_rate": HEART_RATE,
        "immobilization_or_recent_surgery": _clinician(
            "immobilisation for >= 3 days or surgery within 4 weeks"
        ),
        "previous_dvt_or_pe": ConditionSource(VENOUS_THROMBOEMBOLISM, history=True),
        "hemoptysis": _clinician(_HISTORY_TAKING),
        "malignancy": ClinicianSource(
            "Wells counts cancer treated within the past 6 months or receiving palliative "
            "care, which a diagnosis code does not show",
            hint=ConditionSource(MALIGNANCY, history=False),
        ),
    },
}
