# FHIR R4 Preventive Care-Gap & Clinical Guideline Screening Guide

> **Research use only.** Care-gap findings and CDS Hooks cards are deterministic educational and research decision-support summaries, not medical advice or autonomous clinical orders.

`medagent-core` evaluates **10 audited, guideline-cited preventive screening and chronic-disease monitoring rules** (USPSTF Grade A/B, ADA Standards of Care, CDC ACIP) directly from a FHIR R4 `Bundle` (`Patient`, `Condition`, `Observation`, `Procedure`, `Immunization`).

![FHIR R4 Preventive Care-Gap Evaluation Demo](../assets/care_gaps_demo.gif)

*Recorded from a live execution of `python scripts/care_gaps_demo.py` against `POST /care-gaps/evaluate`.*

## Covered Guidelines & Rules

| Measure ID | Clinical Measure | Authority & Grade | Eligibility & Interval |
| --- | --- | --- | --- |
| `uspstf_colorectal_cancer` | Colorectal cancer screening | USPSTF Grade A | Age 45–75: colonoscopy (10y), CT colonography/flex-sig (5y), stool DNA (3y), FIT (1y) |
| `uspstf_breast_cancer` | Breast cancer screening | USPSTF Grade B | Female age 40–74: biennial mammography (2y) |
| `uspstf_cervical_cancer` | Cervical cancer screening | USPSTF Grade A | Female age 21–65: cytology (3y) or hrHPV (5y, age 30–65) |
| `uspstf_lung_cancer` | Lung cancer screening (LDCT) | USPSTF Grade B | Age 50–80 with ≥20 pack-years: annual low-dose CT |
| `ada_diabetes_hba1c` / `uspstf_diabetes_screening` | Glycemic monitoring / T2DM screening | ADA Grade A / USPSTF Grade B | Diabetes, current or past: annual HbA1c; otherwise age 35–70 & BMI ≥25: HbA1c/FPG every 3y |
| `uspstf_hypertension_bp` | Hypertension BP screening | USPSTF Grade A | Age ≥40: annual office BP; age 18–39: every 3y |
| `uspstf_osteoporosis_dexa` | Osteoporosis DEXA screening | USPSTF Grade B | Female age ≥65: central DXA bone mineral density |
| `uspstf_hepatitis_c` | Hepatitis C universal screening | USPSTF Grade B | Age 18–79: one-time anti-HCV antibody with reflex RNA |
| `acip_influenza_annual` | Seasonal influenza immunization | CDC ACIP | Annual influenza vaccination (< 365 days) |
| `acip_pneumococcal` | Adult pneumococcal immunization | CDC ACIP | Age ≥50: depends on the vaccines already received, see [Pneumococcal vaccines](#pneumococcal-vaccines) |

## Safety & Audit Invariants

- **Invalidated resources excluded**: `status` in `{entered-in-error, cancelled, not-done}` and `verificationStatus` in `{entered-in-error, refuted}` are never counted as completed screenings.
- **A mention is not a diagnosis**: see [What counts as diabetes](#what-counts-as-diabetes).
- **Deterministic reference date**: Pass `as_of` (`YYYY-MM-DD`) to reproduce exact lookback windows and `next_due_date` calculations across test runs and retrospective audits.
- **Missing data stays explicit**: Missing `birthDate`, `gender`, `BMI`, or pack-year history produces `status: "missing_data"` rather than silently guessing.
- **Pack-years, not packs per day**: The lung cancer rule reads Observations coded SNOMED CT `401201003` (cigarette pack-years, the code in the [US Core example](https://hl7.org/fhir/us/core/Observation-pack-years-example.html)) or labelled "pack-years". LOINC [`8663-7`](https://loinc.org/8663-7) is the current number of packs per day; it is ignored, because pack-years also depend on how long the person smoked.
- **Per-gap FHIR provenance**: Every finding lists the exact `evidence_resource_ids` (`Procedure/...`, `Observation/...`, `Immunization/...`, `Condition/...`) that drove its status.
- **HL7 CDS Hooks 2.0 ready**: Set `include_cds_cards: true` (or call `to_cds_cards(report)`) to render spec-compliant `patient-view` cards with mandatory disclaimers and guideline source links.

## Pneumococcal vaccines

There are two kinds: conjugate vaccines (PCV7, PCV13, PCV15, PCV20, PCV21) and the polysaccharide vaccine PPSV23. PPSV23 alone does not complete the adult schedule. The rule follows the [CDC adult schedule notes](https://www.cdc.gov/vaccines/hcp/imz-schedules/adult-notes.html) for age 50 or older, which agree with CDC's [recommendations page](https://www.cdc.gov/pneumococcal/hcp/vaccine-recommendations/index.html) (both checked 2026-12-29):

| Received so far | Result |
| --- | --- |
| Nothing, or PCV7 only | `due`: PCV15, PCV20 or PCV21 |
| PPSV23, no PCV13 or newer conjugate vaccine | PCV15, PCV20 or PCV21, at least 1 year after PPSV23 |
| PCV13 only | PCV20 or PCV21, at least 1 year after PCV13 |
| PCV13, and PPSV23 before age 65 | PCV20 or PCV21, at least 5 years after the last dose |
| PCV13, and PPSV23 at age 65 or older | `up_to_date`; PCV20 or PCV21 is optional, by shared clinical decision-making |
| PCV15, no PPSV23 | PPSV23, at least 1 year after PCV15 (or after PCV13, if that came later) |
| PCV15 and PPSV23 | `up_to_date` if PPSV23 came first or at least 1 year later |
| PCV20 or PCV21 | `up_to_date` |

- Where the table gives an interval, the status is `due` once it has passed and `not_yet_due` before that. `not_yet_due` findings get no CDS card and are counted in `not_yet_due_count`.
- `next_due_date` is the first day on which the next dose is due. It is empty when that day is not certain, for example when a dose is dated only `2026-01`; the rationale then gives the possible range.
- **Unknown product or date**: the status is `missing_data` when the result depends on it, and `recommended_action` says what to look up. No vaccine is suggested while a product is unknown. (For a patient whose history stays unknown, CDC advises 1 dose of PCV15, PCV20 or PCV21; this rule asks for a record check first.) A partial date such as `2020` is used if every day it could mean gives the same result. An unknown extra dose does not undo a series that is already complete.
- **Doses that may not have been given**: a dose dated `2026` may be later than an `as_of` of 2026-06-01, and a label such as "PCV20 declined" contradicts a completed record. The status is `missing_data` if the result depends on such a dose. A label that only denies the vaccine ("Declined PCV20", "No prior PCV20") is not counted as a dose. Remarks after the vaccine such as "no adverse reaction" cast no doubt on it.
- Products are read from CVX codes (the CDC vaccine codes), then from the label.
- A completed dose without any date is assumed to have been given by `as_of`. This matters only if you evaluate a past date.
- Not checked: the shorter 8-week interval between PCV15 and PPSV23 for some conditions, whether other doses were given too close together, risk-based vaccination before age 50, and contraindications.

## What counts as diabetes

Diabetes is the only diagnosis these rules read from `Condition`. The engine decides in this order:

1. **Refuted or entered in error**: ignored.
2. **Known codes.** ICD-10 E08 to E14, pre-existing diabetes in pregnancy (O24.0, O24.1, O24.3, O24.8) and SNOMED CT `73211009`, `44054006` and `46635009` are diabetes. Family history (Z83.3, `160303001`), screening encounters (Z13.1, `171183004`), diabetes insipidus (E23.2, N25.1) and newborns of diabetic mothers (P70.0, P70.1) are not. A known code outweighs the label.
3. **Labels**, when no known code settles it. "Diabetes" counts unless the words around it describe family history, risk, screening, a denial ("no history of"), a ruled-out or a suspected diagnosis. If two labels disagree, the entry is not counted.
4. **Unconfirmed entries** (`verificationStatus` `unconfirmed`, `provisional` or `differential`): not counted.

Every entry left out by steps 2 to 4 is named in the report's `warnings`, with the reason.

`clinicalStatus` does not matter: "History of type 2 diabetes" counts whether it is active, inactive, in remission or resolved. An international [consensus report](https://diabetesjournals.org/care/article/44/10/2438/138556/Consensus-Report-Definition-and-Interpretation-of) published by the American Diabetes Association advises HbA1c at least yearly in remission. Prediabetes and gestational diabetes also keep the yearly check, but only while they are active.

The same reading applies to labels of tests and procedures: "Family history of hepatitis C", "Hepatitis C risk assessment" or "No history of colonoscopy" does not count as a completed test. The label rules cover common English wording only.

## Quickstart (HTTP API)

```bash
curl -s -X POST http://localhost:8000/care-gaps/evaluate \
  -H "Content-Type: application/json" \
  -d '{
    "as_of": "2026-12-13",
    "include_cds_cards": true,
    "fhir_bundle": {
      "resourceType": "Bundle",
      "entry": [
        {"resource": {"resourceType": "Patient", "id": "p1", "birthDate": "1960-05-10", "gender": "female"}},
        {"resource": {"resourceType": "Procedure", "id": "colo1", "status": "completed",
                      "code": {"coding": [{"code": "73761001", "display": "Colonoscopy"}]},
                      "performedDateTime": "2022-03-14"}}
      ]
    }
  }' | jq '{due: .report.due_count, up_to_date: .report.up_to_date_count, cards: (.cds_cards | length)}'
```

## Regenerating the Demo GIF

```bash
PYTHONPATH=src:scripts python scripts/care_gaps_demo.py
```
