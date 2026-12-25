"""Analytes, units and published sources of the lab review (RESEARCH USE ONLY).

Only figures read in the cited publication are recorded here. The EFLM Biological
Variation Database is deliberately not a source: its terms require written
permission before its content is built into a software application, so the
variation figures come from the papers themselves. An analyte without a verified
figure has ``variation=None`` and gets absolute and percent change only.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from medagent.calculators.base import Citation, _unit_key
from medagent.calculators.fhir_mapping import CREATININE, LoincCode
from medagent.calculators.inputs import creatinine as creatinine_input

SOURCES_CHECKED_ON = "2026-12-24"

# The calculators' molar conversion: 1 mg/dL creatinine = 88.4 µmol/L.
UMOL_PER_MG_DL = Decimal("88.4")

KDIGO_AKI = Citation(
    "KDIGO Clinical Practice Guideline for Acute Kidney Injury. Kidney Int Suppl. "
    "2012;2(1):1-138 (recommendations 2.1.1 and 2.1.2, Table 2 and its rationale).",
    url="https://kdigo.org/wp-content/uploads/2016/10/KDIGO-2012-AKI-Guideline-English.pdf",
)
EUBIVAS_CREATININE = Citation(
    "Carobene A, et al. The EuBIVAS Project: Within- and Between-Subject Biological Variation "
    "Data for Serum Creatinine Using Enzymatic and Alkaline Picrate Methods and Implications "
    "for Monitoring. Clin Chem. 2017;63(9):1527-1536.",
    doi="10.1373/clinchem.2017.275115",
    pmid="28720681",
)
HBA1C_META_ANALYSIS = Citation(
    "Ricós C, et al. Critical appraisal and meta-analysis of biological variation studies on "
    "glycosylated "
    "albumin, glucose and HbA1c. Adv Lab Med. 2020;1(3):20200029.",
    doi="10.1515/almed-2020-0029",
    pmid="37361503",
)


@dataclass(frozen=True)
class Variation:
    """Published within-person and analytical coefficients of variation, in percent.

    ``cv_analytical`` is None when the source gives no figure to use: the reference
    change value then needs the caller's own laboratory figure.
    """

    cv_within: Decimal
    cv_analytical: Decimal | None
    detail: str
    citation: Citation


# Limits on the size of a number, so that a ratio always fits a JSON number. Not clinical.
_TECHNICAL_LIMIT = Decimal(1_000_000)
_TECHNICAL_MINIMUM = Decimal("0.000001")


@dataclass(frozen=True)
class Analyte:
    """One reviewed analyte: accepted LOINC codes, reporting unit and variation figures.

    ``minimum`` and ``maximum`` (in ``unit``) reject numbers that cannot be a result,
    such as a µmol/L creatinine labelled mg/dL. They are data-quality limits, not
    reference ranges.
    """

    id: str
    label: str
    codes: tuple[LoincCode, ...]
    unit: str
    maximum: Decimal
    minimum: Decimal = _TECHNICAL_MINIMUM
    unit_synonyms: tuple[str, ...] = ()
    variation: Variation | None = None

    def is_unit_synonym(self, unit: str) -> bool:
        return _unit_key(unit) in {_unit_key(synonym) for synonym in self.unit_synonyms}


_CREATININE_INPUT = creatinine_input()

ANALYTES: tuple[Analyte, ...] = (
    Analyte(
        "creatinine",
        "Creatinine (serum or plasma)",
        CREATININE.codes,
        "mg/dL",
        maximum=Decimal(str(_CREATININE_INPUT.maximum)),
        minimum=Decimal(str(_CREATININE_INPUT.minimum)),
        variation=Variation(
            Decimal("4.4"),
            Decimal("1.1"),
            "enzymatic method; 91 healthy adults sampled weekly for 10 weeks: within-person CV "
            "4.4% (95% CI 4.2-4.7), analytical CV 1.1%. The alkaline picrate method had 4.7% and "
            "4.4%: supply your laboratory's analytical CV when it is known",
            EUBIVAS_CREATININE,
        ),
    ),
    # mEq/L equals mmol/L for these monovalent ions. The sodium and potassium limits are the
    # sanity limits of the MIT-LCP mimic-code "chemistry" concept.
    Analyte(
        "potassium",
        "Potassium (serum or plasma)",
        (LoincCode("2823-3", "Potassium [Moles/volume] in Serum or Plasma"),),
        "mmol/L",
        maximum=Decimal(30),
        unit_synonyms=("mEq/L",),
    ),
    Analyte(
        "sodium",
        "Sodium (serum or plasma)",
        (LoincCode("2951-2", "Sodium [Moles/volume] in Serum or Plasma"),),
        "mmol/L",
        maximum=Decimal(200),
        unit_synonyms=("mEq/L",),
    ),
    Analyte(
        "hemoglobin",
        "Hemoglobin (blood)",
        (LoincCode("718-7", "Hemoglobin [Mass/volume] in Blood"),),
        "g/dL",
        maximum=_TECHNICAL_LIMIT,
    ),
    Analyte(
        "platelets",
        "Platelets (blood)",
        (
            LoincCode("777-3", "Platelets [#/volume] in Blood by Automated count"),
            LoincCode("26515-7", "Platelets [#/volume] in Blood"),
        ),
        "10*9/L",
        maximum=_TECHNICAL_LIMIT,
    ),
    Analyte(
        "alt",
        "Alanine aminotransferase (serum or plasma)",
        (
            LoincCode(
                "1742-6",
                "Alanine aminotransferase [Enzymatic activity/volume] in Serum or Plasma",
            ),
        ),
        "U/L",
        maximum=_TECHNICAL_LIMIT,
    ),
    Analyte(
        "hba1c",
        "Hemoglobin A1c (blood, %)",
        (
            LoincCode("4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood"),
            LoincCode("17856-6", "Hemoglobin A1c/Hemoglobin.total in Blood by HPLC"),
        ),
        "%",
        maximum=Decimal(100),
        variation=Variation(
            Decimal("1.2"),
            None,
            "meta-analysis of studies in healthy subjects: within-person CV 1.2% (95% CI "
            "0.3-2.5). No analytical CV was taken from it: supply your laboratory's figure",
            HBA1C_META_ANALYSIS,
        ),
    ),
)
ANALYTES_BY_ID: dict[str, Analyte] = {analyte.id: analyte for analyte in ANALYTES}
RCV_ANALYTES: tuple[str, ...] = tuple(a.id for a in ANALYTES if a.variation is not None)
