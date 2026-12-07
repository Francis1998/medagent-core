# Clinical Calculators from FHIR R4 Data Guide

> **RESEARCH USE ONLY.** medagent fills calculator inputs from a partial, de-identified
> record and computes published risk scores. It never prescribes, never decides treatment and
> never replaces a clinician's review of the chart. Every result carries the mandatory
> disclaimer.

medagent's 13 audited clinical calculators (CURB-65, CHA2DS2-VASc, HAS-BLED, HEART, Wells
PE, PERC, qSOFA, NEWS2, MELD-Na, Child-Pugh, GCS, Centor/McIsaac and CKD-EPI 2021) can now
run **directly on one patient's FHIR R4 Bundle**. Age comes from `Patient.birthDate` at an
explicit `as_of` time, sex from `Patient.gender`, labs and vital signs from LOINC-coded
`Observation`s (within lookback windows, converted to the calculator's units), history items
from SNOMED CT / ICD-10-CM `Condition`s, and medication items from current
`MedicationRequest` / `MedicationStatement` resources. Every input reports **where its value
came from** (resource, code, time, original and converted value) and which values were
**excluded and why**. Clinician-judgement inputs such as CURB-65 confusion or "PE most likely"
are **never inferred**: they are reported as `needs_clinician_input` until a clinician supplies
them as labelled overrides, and an incomplete calculation returns **no score**.

![Clinical calculators from FHIR R4 data: readiness, provenance, overrides, MCP](../../assets/fhir_calculator_inputs_demo.gif)

*Real run of [`scripts/fhir_calculator_inputs_demo.sh`](../../scripts/fhir_calculator_inputs_demo.sh)
against the synthetic bundle in
[`examples/calculators/patient-bundle.json`](../../examples/calculators/patient-bundle.json);
transcript: [`fhir_calculator_inputs_demo_transcript.txt`](fhir_calculator_inputs_demo_transcript.txt).*

## Contents

- [Why: the gap and how popular projects solve it](#why-the-gap-and-how-popular-projects-solve-it)
- [Prerequisites](#prerequisites)
- [Quickstart](#quickstart)
- [How the mapping works](#how-the-mapping-works)
- [Mapping reference](#mapping-reference)
- [Rules](#rules)
- [HTTP API reference](#http-api-reference)
- [MCP reference](#mcp-reference)
- [Response reference](#response-reference)
- [Worked examples](#worked-examples)
- [Configuration](#configuration)
- [How it fits with the rest of medagent](#how-it-fits-with-the-rest-of-medagent)
- [Safety and limitations](#safety-and-limitations)
- [Limitations and roadmap](#limitations-and-roadmap)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [Reproduce the demo](#reproduce-the-demo)

## Why: the gap and how popular projects solve it

Before this feature a client had to hand-enter every calculator value, even though medagent
already parses FHIR for CDS Hooks, MCP screening and trial pre-screening. EHR-integrated
calculators exist precisely to avoid that re-typing (and its transcription errors), but they
differ in how transparent and conservative they are:

| Project | How inputs reach the calculator | Units and recency | Missing data | Provenance |
| --- | --- | --- | --- | --- |
| [Cerner SMART ASCVD Risk Calculator](https://github.com/cerner/ascvd-risk-calculator) (open source, SMART on FHIR) | Queries the EHR for LOINC `14647-2`/`2093-3` (cholesterol), `2085-9` (HDL), `55284-4` blood-pressure panel component `8480-6`, smoking status `72166-2` | Most recent result by time; mg/dL or mmol/L converted; unsupported units logged and skipped | Fields left empty for the user to fill in | Value shown in the form; no per-value source |
| [MDCalc for EHR](https://ehr.mdcalc.com/) (commercial EHR integration of MDCalc) | Pre-fills calculators from the EHR record inside the EHR; MDCalc reports more accurate results than manual entry on its website | Vendor-defined | Clinician completes and confirms | Proprietary |
| [MedCalc-Bench](https://github.com/ncbi-nlp/MedCalc-Bench) (NeurIPS 2024 benchmark) | Values are extracted from free-text patient notes by an LLM | Converters per calculator | Extraction errors are a main failure mode | Ground-truth explanations |
| [HL7 FHIR R4](https://hl7.org/fhir/R4/observation.html) [Observation](https://hl7.org/fhir/R4/observation.html) / [Condition](https://hl7.org/fhir/R4/condition.html) | The data model: `status`, `effective[x]`, `valueQuantity.comparator`, `dataAbsentReason`, `component`, `clinicalStatus`, `verificationStatus` | UCUM units | `dataAbsentReason` | `id`, `code`, `effective[x]` |
| medagent before | `run_calculator` / `POST /calculators/{id}` with every value typed in | Explicit units | Missing input = error | Echo of the typed values |
| **medagent now** | `calculate_from_fhir` / `POST /calculators/{id}/from-fhir` and a readiness call for all 13 calculators | Per-code unit rules reusing the calculator units and the trials units module; lookback windows per category, bounded per request | `missing` or `needs_clinician_input` per input; status `incomplete` and no score | Resource type/id, code, time, original and converted value for every input, plus every excluded value with a reason |

What medagent adds over the references: deterministic, offline mapping tables that list every
code (this guide), FHIR status semantics (only `final`/`amended`/`corrected` observations,
`dataAbsentReason`, Quantity comparators, Condition clinical and verification status), an
explicit `as_of` instead of "now" for reproducible and retrospective calculation, a strict
"absence is not assumed" policy (an explicit `problem_list_complete` assertion, honoured
only when every Condition can be classified), never-inferred clinician inputs with labelled
overrides, and medagent's safety posture: hashed patient id, de-identified provenance text,
output guard, mandatory disclaimer and logs with ids and counts only.

## Prerequisites

- medagent installed (`pip install -e ".[dev]"`, see [QUICKSTART](../../QUICKSTART.md)).
- One patient's FHIR R4 `Bundle` (any type: `collection`, `searchset`, `transaction`, ...) with
  a `Patient` and the `Observation`, `Condition`, `MedicationRequest`, `MedicationStatement`
  and `Medication` resources you have. Up to 5,000 entries; HTTP bodies up to 8 MiB.
- Nothing else: the mapping is offline and deterministic, needs no LLM key, no network, no
  terminology server and no database. `PII_HASH_SALT` (as everywhere in medagent) keys the
  patient-id hash.
- For the demo script: `curl` and `jq`.

## Quickstart

Python (runs offline from the repository root):

```python
import json
from pathlib import Path

from medagent.calculators.fhir_inputs import calculate_from_fhir, calculator_readiness

bundle = json.loads(Path("examples/calculators/patient-bundle.json").read_text())
as_of = "2026-12-06T09:00:00Z"

print("ready:", calculator_readiness(bundle, as_of=as_of).structured()["ready"])

curb = calculate_from_fhir("curb_65", bundle, as_of=as_of)
print(curb.status, "-> needs", curb.structured()["needs_clinician_input"])

curb = calculate_from_fhir("curb_65", bundle, as_of=as_of, overrides={"confusion": False})
result = curb.structured()
print(result["status"], result["result"]["score"], result["result"]["interpretation"]["label"])
urea = result["inputs"]["urea"]
print("urea from", urea["evidence"][0]["code"], "->", urea["value"], urea["unit"])
```

Output:

```text
ready: ['ckd_epi_2021']
incomplete -> needs ['confusion']
complete 3 High risk
urea from 3094-0 -> 9.282 mmol/L
```

HTTP (start the API with `PII_HASH_SALT=change-me medagent --port 8000`):

```bash
B=$(cat examples/calculators/patient-bundle.json)
# which calculators can this bundle fill?
curl -s -X POST localhost:8000/calculators/from-fhir -H 'Content-Type: application/json' \
  -d "{\"bundle\": $B, \"as_of\": \"2026-12-06T09:00:00Z\"}" | jq '.ready'
# one calculator, with a clinician override
curl -s -X POST localhost:8000/calculators/curb_65/from-fhir -H 'Content-Type: application/json' \
  -d "{\"bundle\": $B, \"as_of\": \"2026-12-06T09:00:00Z\", \"overrides\": {\"confusion\": false}}" \
  | jq '{status, score: .result.score, overrides}'
```

MCP (stdio; any MCP client, or one JSON-RPC line):

```bash
jq -nc --argjson b "$B" '{jsonrpc: "2.0", id: 1, method: "tools/call", params: {name:
  "calculate_from_fhir", arguments: {calculator_id: "ckd_epi_2021", bundle: $b, as_of:
  "2026-12-06T09:00:00Z"}, _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
  "io.modelcontextprotocol/clientCapabilities": {}}}}' | python -m medagent.mcp 2>/dev/null \
  | jq -r '.result.content[0].text'
```

## How the mapping works

```text
FHIR R4 Bundle ──► parse_fhir_bundle path (one patient, scope check, hashed patient id)
                     │
                     ▼
         records: Observations (value + components), Conditions, current medications
                     │
   per calculator input, its source in calculators/fhir_mapping.py:
     Patient ─ age at as_of / sex          Observation ─ LOINC, window, status, unit
     Condition ─ SNOMED CT / ICD-10-CM     medication ─ current, by ingredient
     clinician ─ never inferred            reference range ─ troponin upper limit
                     │
                     ▼
   overrides (labelled, always win) ──► every required input known?
                     │ yes                                 │ no
                     ▼                                     ▼
       run_calculator (same code as POST /calculators/{id})   status "incomplete", result null
```

1. The bundle goes through the same validation as the MCP `parse_fhir_bundle` tool: it must
   describe one patient (a bundle that mixes patients is rejected), free text is screened by
   the scope enforcer, and the patient id is HMAC-SHA256 hashed with `PII_HASH_SALT`.
2. Every Observation (and every LOINC-coded `component`, e.g. inside a blood-pressure panel)
   becomes a reading; Conditions keep their codes and statuses; current medications are
   named exactly as medication screening names them.
3. Each calculator input is resolved from its source (tables below). Values pass the rules
   in [Rules](#rules) or are listed under `excluded` with a reason code.
4. `overrides` replace mapped values and are labelled `override`.
5. Only when every required input is known does the calculator run, with exactly the code
   and validation of `POST /calculators/{calculator_id}`; otherwise the status is
   `incomplete` and `result` is `null`.

## Mapping reference

The tables are generated from [`calculators/fhir_mapping.py`](../../src/medagent/calculators/fhir_mapping.py);
`tests/unit/calculators/test_fhir_guide_codes.py` checks that every code in the mapping is
listed here. LOINC codes were checked against the NLM LOINC table, ICD-10-CM codes against
the NLM ICD-10-CM table and SNOMED CT concepts (all active) against the HL7 terminology
server, on 2026-12-06.

### Demographics

| Input | Source | Rule |
| --- | --- | --- |
| `age` | `Patient.birthDate` | Completed years on the `as_of` date (in `as_of`'s UTC offset); a 29 February birthday falls on 28 February in common years. A partial `birthDate` (`YYYY` or `YYYY-MM`) is used only when every possible birth date gives the same age; otherwise `missing`. An age outside the calculator's range (e.g. under 18 for CHA2DS2-VASc) is `missing` with the reason. The birth date itself is never returned. |
| `sex` | `Patient.gender` | `female` or `male` as the published equations use them; `other`, `unknown` or absent leave `sex` `missing` (FHIR R4 `gender` is administrative gender: review it and supply `sex` as an override when appropriate). |

### Observations (LOINC)

A reading is the Observation's own `valueQuantity` / `valueInteger` when its `code` has the
LOINC code, or a `component` with that code (any panel, e.g. `85354-9` "Blood pressure panel
with all children optional" or `55284-4` "Blood pressure systolic and diastolic").

| Input | Used by | LOINC codes | Units accepted (canonical first) | Window (default) | Value used |
| --- | --- | --- | --- | --- | --- |
| `respiratory_rate` | curb_65, news2, qsofa | `9279-1` Respiratory rate | breaths/min, `/min`, `{breaths}/min`, `1/min` | `vital_signs` (24 h) | most recent |
| `heart_rate` | news2, perc, wells_pe | `8867-4` Heart rate | beats/min, `/min`, `{beats}/min`, `1/min` | `vital_signs` (24 h) | most recent |
| `systolic_bp` | curb_65, news2, qsofa | `8480-6` Systolic blood pressure | mmHg, `mm[Hg]` | `vital_signs` (24 h) | most recent |
| `diastolic_bp` | curb_65 | `8462-4` Diastolic blood pressure | mmHg, `mm[Hg]` | `vital_signs` (24 h) | most recent |
| `oxygen_saturation` | news2 (perc: shown as a hint only, see [clinician inputs](#clinician-inputs-never-inferred)) | `59408-5` Oxygen saturation in Arterial blood by Pulse oximetry<br>`2708-6` Oxygen saturation in Arterial blood | % | `vital_signs` (24 h) | most recent |
| `temperature` | centor_mcisaac, news2 | `8310-5` Body temperature<br>`8331-1` Oral temperature<br>`8328-7` Axillary temperature<br>`8332-9` Rectal temperature<br>`8333-7` Tympanic membrane temperature | °C (`Cel`, `degC`, `C`), °F (`[degF]`, `degF`, `F`) | `vital_signs` (24 h) | most recent |
| `eye` | gcs | `9267-6` Glasgow coma score eye opening | none, `{score}`, `{points}`, `1` | `vital_signs` (24 h) | most recent |
| `verbal` | gcs | `9270-0` Glasgow coma score verbal | none, `{score}`, `{points}`, `1` | `vital_signs` (24 h) | most recent |
| `motor` | gcs | `9268-4` Glasgow coma score motor | none, `{score}`, `{points}`, `1` | `vital_signs` (24 h) | most recent |
| `creatinine` | ckd_epi_2021, meld_na | `2160-0` Creatinine [Mass/volume] in Serum or Plasma<br>`14682-9` Creatinine [Moles/volume] in Serum or Plasma | mg/dL; µmol/L (÷ 88.4); any mass or substance concentration of the same dimension (mg/L, mmol/L, ...) | `laboratory` (168 h) | most recent |
| `bilirubin` | child_pugh, meld_na | `1975-2` Bilirubin.total [Mass/volume] in Serum or Plasma<br>`14631-6` Bilirubin.total [Moles/volume] in Serum or Plasma | mg/dL; µmol/L (÷ 17.1); same-dimension units | `laboratory` (168 h) | most recent |
| `albumin` | child_pugh | `1751-7` Albumin [Mass/volume] in Serum or Plasma<br>`61151-7` Albumin [Mass/volume] in Serum or Plasma by Bromocresol green (BCG) dye binding method<br>`61152-5` Albumin [Mass/volume] in Serum or Plasma by Bromocresol purple (BCP) dye binding method | g/dL; g/L (÷ 10); same-dimension units | `laboratory` (168 h) | most recent |
| `inr` | child_pugh, meld_na | `6301-6` INR in Platelet poor plasma by Coagulation assay<br>`34714-6` INR in Blood by Coagulation assay<br>`46418-0` INR in Capillary blood by Coagulation assay | none, `{INR}`, `INR`, `{ratio}`, `1` | `laboratory` (168 h) | most recent |
| `sodium` | meld_na | `2951-2` Sodium [Moles/volume] in Serum or Plasma | mmol/L, mEq/L | `laboratory` (168 h) | most recent |
| `urea` | curb_65 | `22664-7` Urea [Moles/volume] in Serum or Plasma (mmol/L only)<br>`3094-0` Urea nitrogen [Mass/volume] in Serum or Plasma (BUN mg/dL only, × 0.357) | per code, see left | `laboratory` (168 h) | most recent |
| `troponin` | heart | `6598-7` Troponin T.cardiac [Mass/volume] in Serum or Plasma<br>`10839-9` Troponin I.cardiac [Mass/volume] in Serum or Plasma<br>`67151-1` Troponin T.cardiac [Mass/volume] in Serum or Plasma by High sensitivity method<br>`89579-7` Troponin I.cardiac [Mass/volume] in Serum or Plasma by High sensitivity method | normalised to ng/L from any mass concentration (ng/mL, pg/mL, µg/L, mg/L, ...) | `troponin` (24 h) | earliest (the initial troponin, as the HEART score defines it), only when every valid troponin in the window is from one encounter |
| `troponin_uln` | heart | `referenceRange.high` (type `normal` or absent) of the Observation selected for `troponin`; one unqualified range only (ranges with `appliesTo` or `age`, or several disagreeing ranges, need the clinician) | converted to ng/L | - | - |

Why the urea codes are strict: CURB-65 needs urea in mmol/L; US laboratories report blood
urea nitrogen (BUN) in mg/dL (× 0.357 = urea mmol/L), but a *urea* mass concentration in
mg/dL is neither, so converting it with the BUN factor would be wrong. Each code accepts only
its own unit. `14937-7` (urea nitrogen in moles/volume) is not mapped because laboratories
use it inconsistently.

### Conditions (SNOMED CT and ICD-10-CM)

A Condition matches when one of its codings is a listed SNOMED CT concept (exact match; no
subsumption: descendants are not matched unless listed) or a well-formed ICD-10-CM code that
starts with a listed code (with or without the dot, any case). Only these two systems are
read: `http://snomed.info/sct` and `http://hl7.org/fhir/sid/icd-10-cm` (WHO ICD-10 codes are
not matched). "Counts" says which `clinicalStatus` values count; see
[Conditions](#conditions-history-and-current-diagnoses) for verification status.

| Code set | Inputs (calculator) | Counts | No match | SNOMED CT | ICD-10-CM |
| --- | --- | --- | --- | --- | --- |
| Heart failure (`heart_failure`) | `congestive_heart_failure` (cha2ds2_vasc) | any status (history) | false if `problem_list_complete`, else missing | `84114007` Heart failure<br>`42343007` Congestive heart failure<br>`85232009` Left ventricular failure<br>`703272007` Heart failure with reduced ejection fraction | `I50` Heart failure<br>`I11.0` Hypertensive heart disease with heart failure<br>`I13.0` Hypertensive heart and CKD with heart failure (CKD 1-4)<br>`I13.2` Hypertensive heart and CKD with heart failure (CKD 5)<br>`I09.81` Rheumatic heart failure |
| Hypertension (`hypertension`) | `hypertension` (cha2ds2_vasc, heart) | any status (history) | false if `problem_list_complete`, else missing | `38341003` Hypertensive disorder<br>`59621000` Essential hypertension | `I10` Essential (primary) hypertension<br>`I11` Hypertensive heart disease<br>`I12` Hypertensive chronic kidney disease<br>`I13` Hypertensive heart and chronic kidney disease<br>`I15` Secondary hypertension<br>`I16` Hypertensive crisis |
| Diabetes mellitus (`diabetes`) | `diabetes` (cha2ds2_vasc, heart) | any status (history) | false if `problem_list_complete`, else missing | `73211009` Diabetes mellitus<br>`44054006` Type 2 diabetes mellitus<br>`46635009` Type 1 diabetes mellitus | `E08` Diabetes mellitus due to underlying condition<br>`E09` Drug or chemical induced diabetes mellitus<br>`E10` Type 1 diabetes mellitus<br>`E11` Type 2 diabetes mellitus<br>`E13` Other specified diabetes mellitus |
| Ischaemic stroke, TIA or systemic thromboembolism (`stroke_tia_thromboembolism`) | `stroke_tia_thromboembolism` (cha2ds2_vasc) | any status (history) | false if `problem_list_complete`, else missing | `230690007` Cerebrovascular accident<br>`422504002` Ischemic stroke<br>`432504007` Cerebral infarction<br>`266257000` Transient cerebral ischemia | `I63` Cerebral infarction<br>`G45` Transient cerebral ischemic attacks and related syndromes, excluding `G45.4` transient global amnesia<br>`I69.3` Sequelae of cerebral infarction<br>`Z86.73` Personal history of TIA and cerebral infarction without residual deficits<br>`I74` Arterial embolism and thrombosis |
| Stroke, ischaemic or haemorrhagic (`stroke`) | `stroke_history` (has_bled) | any status (history) | false if `problem_list_complete`, else missing | `230690007` Cerebrovascular accident<br>`422504002` Ischemic stroke<br>`432504007` Cerebral infarction<br>`274100004` Cerebral hemorrhage | `I60` Nontraumatic subarachnoid hemorrhage<br>`I61` Nontraumatic intracerebral hemorrhage<br>`I63` Cerebral infarction<br>`I69.0` Sequelae of nontraumatic subarachnoid hemorrhage<br>`I69.1` Sequelae of nontraumatic intracerebral hemorrhage<br>`I69.3` Sequelae of cerebral infarction<br>ambiguous (needs the clinician): `Z86.73` Personal history of TIA and cerebral infarction without residual deficits |
| Prior MI, peripheral artery disease or aortic plaque (`vascular_disease`) | `vascular_disease` (cha2ds2_vasc) | any status (history) | false if `problem_list_complete`, else missing | `22298006` Myocardial infarction<br>`399957001` Peripheral arterial occlusive disease<br>`400047006` Peripheral vascular disease | `I21` Acute myocardial infarction<br>`I22` Subsequent myocardial infarction<br>`I25.2` Old myocardial infarction<br>`I70` Atherosclerosis (incl. aorta `I70.0` and extremity arteries `I70.2`)<br>`I73.9` Peripheral vascular disease, unspecified |
| Prior MI, coronary revascularisation, stroke or PAD (`atherosclerotic_disease`) | `atherosclerotic_disease` (heart) | any status (history) | false if `problem_list_complete`, else missing | `22298006` Myocardial infarction<br>`422504002` Ischemic stroke<br>`432504007` Cerebral infarction<br>`399957001` Peripheral arterial occlusive disease<br>`400047006` Peripheral vascular disease | `I21` Acute myocardial infarction<br>`I22` Subsequent myocardial infarction<br>`I25.2` Old myocardial infarction<br>`Z95.1` Presence of aortocoronary bypass graft<br>`Z95.5` Presence of coronary angioplasty implant and graft<br>`Z98.61` Coronary angioplasty status<br>`I63` Cerebral infarction<br>`I69.3` Sequelae of cerebral infarction<br>`I70.2` Atherosclerosis of native arteries of the extremities<br>`I73.9` Peripheral vascular disease, unspecified<br>ambiguous (needs the clinician): `Z86.73` Personal history of TIA and cerebral infarction without residual deficits |
| Hypercholesterolaemia or hyperlipidaemia (`hypercholesterolemia`) | `hypercholesterolemia` (heart) | any status (history) | false if `problem_list_complete`, else missing | `13644009` Hypercholesterolemia<br>`55822004` Hyperlipidemia | `E78.0` Pure hypercholesterolemia<br>`E78.2` Mixed hyperlipidemia<br>`E78.49` Other hyperlipidemia<br>`E78.5` Hyperlipidemia, unspecified |
| Pulmonary embolism or deep vein thrombosis (`venous_thromboembolism`) | `prior_pe_or_dvt` (perc)<br>`previous_dvt_or_pe` (wells_pe) | any status (history) | false if `problem_list_complete`, else missing | `59282003` Pulmonary embolism<br>`128053003` Deep venous thrombosis | `I26` Pulmonary embolism<br>`I82.4` Acute embolism and thrombosis of deep veins of lower extremity<br>`I82.5` Chronic embolism and thrombosis of deep veins of lower extremity<br>`I82.62` Acute embolism and thrombosis of deep veins of upper extremity<br>`I82.72` Chronic embolism and thrombosis of deep veins of upper extremity<br>`Z86.711` Personal history of pulmonary embolism<br>`Z86.718` Personal history of other venous thrombosis and embolism |
| Malignant neoplasm (`malignancy`) | `malignancy` (wells_pe): shown as a hint only | active, recurrence, relapse | - | `363346000` Malignant neoplastic disease | `C00`-`C43` and `C45`-`C96` malignant neoplasms (non-melanoma skin cancer `C44` excluded) |
| Chronic dialysis, kidney transplant or ESRD (`abnormal_renal_function`) | `abnormal_renal_function` (has_bled) | active, recurrence, relapse | needs clinician input | `105502003` Dependence on renal dialysis<br>`714152005` Chronic kidney disease stage 5 on dialysis<br>`433146000` Chronic kidney disease stage 5<br>`737295003` Transplanted kidney present | `Z99.2` Dependence on renal dialysis<br>`Z94.0` Kidney transplant status<br>`N18.6` End stage renal disease |
| Cirrhosis of the liver (`cirrhosis`) | `abnormal_liver_function` (has_bled) | active, recurrence, relapse | needs clinician input | `19943007` Cirrhosis of liver | `K70.3` Alcoholic cirrhosis of liver<br>`K71.7` Toxic liver disease with fibrosis and cirrhosis of liver<br>`K74.3` Primary biliary cirrhosis<br>`K74.4` Secondary biliary cirrhosis<br>`K74.5` Biliary cirrhosis, unspecified<br>`K74.6` Other and unspecified cirrhosis of liver |
| Prior major bleeding (`major_bleeding`) | `bleeding_history` (has_bled) | any status (history) | needs clinician input | `74474003` Gastrointestinal hemorrhage<br>`274100004` Cerebral hemorrhage | `K92.0` Hematemesis<br>`K92.1` Melena<br>`K92.2` Gastrointestinal hemorrhage, unspecified<br>`I60` Nontraumatic subarachnoid hemorrhage<br>`I61` Nontraumatic intracerebral hemorrhage<br>`I62` Other and unspecified nontraumatic intracranial hemorrhage<br>`D62` Acute posthemorrhagic anemia |
| Current predisposition to bleeding (`bleeding_predisposition`) | `bleeding_history` (has_bled) | active, recurrence, relapse | needs clinician input | `271737000` Anemia<br>`302215000` Thrombocytopenic disorder | `D69.6` Thrombocytopenia, unspecified<br>`D50`-`D64` anaemias |

"Needs clinician input" items are *positive-only*: a matching Condition sets them true, but
their published definitions include criteria that coded diagnoses cannot show (creatinine
≥ 200 µmol/L, bilirubin > 2× ULN with transaminases > 3× ULN, a bleeding predisposition), so
the absence of a code never makes them false, even with `problem_list_complete`. HAS-BLED
bleeding counts a prior major bleed whatever its status, but anaemia or thrombocytopenia only
while active. An *ambiguous* code (`Z86.73` covers both TIA and cerebral infarction) never
counts for a stroke-only criterion: it makes the input need the clinician. Some criteria are
never filled from codes at all (dialysis sessions in the past week, alcohol consumption,
cancer treatment within 6 months): see [Clinician inputs](#clinician-inputs-never-inferred).

### Medications

Current therapy only: `MedicationRequest` / `MedicationStatement` with status `active` or
`on-hold` (MedicationRequests with `doNotPerform: true` excluded), named by
`medicationCodeableConcept.text`, a coding `display` or a resolved `Medication` resource,
exactly as medication screening names them, and in use at `as_of`: ordered or started after
`as_of` (`authoredOn`, `effectiveDateTime`, `effectivePeriod.start`) → `after_as_of`; a start
date too imprecise to place before `as_of` → `uncertain_onset`; an `effectivePeriod` that
ended before `as_of` → `ended_before_as_of`. A medication matches when a word of its name is
a listed ingredient.

| Input (calculator) | Ingredients matched |
| --- | --- |
| `antiplatelet_or_nsaid` (has_bled) | aspirin, acetylsalicylic, clopidogrel, prasugrel, ticagrelor, ticlopidine, dipyridamole, cilostazol, ibuprofen, naproxen, diclofenac, ketorolac, meloxicam, celecoxib, indomethacin, etodolac, nabumetone, piroxicam, sulindac, ketoprofen, flurbiprofen, oxaprozin, diflunisal, etoricoxib |
| `hormone_use` (perc) | estradiol, ethinylestradiol, estrogen, estrogens, mestranol, estropipate, estriol, estetrol (e.g. "ethinyl estradiol", "conjugated estrogens") |

Medication inputs are **positive-only**: a match makes them true, but no match never makes
them false, because brand names (e.g. "Plavix"), unlisted ingredients and code-only
medications are not recognised. Without a match the input is `needs_clinician_input`.

### Clinician inputs (never inferred)

| Calculator | Inputs that always need clinician input |
| --- | --- |
| centor_mcisaac | `cough_absent`, `tender_anterior_cervical_nodes`, `tonsillar_swelling_or_exudate` |
| child_pugh | `ascites` (none / slight / moderate to severe), `encephalopathy` (West Haven grade) |
| curb_65 | `confusion` (new confusion, AMT ≤ 8) |
| has_bled | `uncontrolled_hypertension`, `labile_inr`, `alcohol_excess` (≥ 8 drinks a week is a consumption history; an alcohol use disorder code does not establish it) |
| heart | `history`, `ecg`, `smoking`, `family_history`, `obesity` |
| meld_na | `dialysis` (two or more sessions, or ≥ 24 h of CVVHD, in the past 7 days; a dialysis-dependence code does not establish it) |
| news2 | `supplemental_oxygen`, `consciousness` (ACVPU); `spo2_scale` uses the calculator default `scale_1` and is reported `defaulted` |
| perc | `unilateral_leg_swelling`, `hemoptysis`, `recent_surgery_or_trauma`, `oxygen_saturation` (PERC requires SpO2 on room air, which a reading does not show; the latest valid SpO2 is attached as evidence with a note, never used) |
| qsofa | `altered_mentation` |
| wells_pe | `clinical_dvt_signs`, `pe_most_likely_diagnosis`, `immobilization_or_recent_surgery`, `hemoptysis`, `malignancy` (cancer treated within 6 months or palliative care; matching active cancer Conditions are attached as evidence, never used) |

### Per-calculator matrix

| Calculator | Fully from FHIR? | Inputs from FHIR | Inputs that need clinician input |
| --- | --- | --- | --- |
| `ckd_epi_2021` | yes | creatinine, age, sex | - |
| `gcs` | yes | eye, verbal, motor | - |
| `cha2ds2_vasc` | yes, with `problem_list_complete` | age, sex, 5 history items | - |
| `meld_na` | no | bilirubin, INR, creatinine, sodium | dialysis |
| `child_pugh` | no | bilirubin, albumin, INR | ascites, encephalopathy |
| `curb_65` | no | urea, respiratory rate, blood pressure, age | confusion |
| `qsofa` | no | respiratory rate, systolic blood pressure | altered mentation |
| `news2` | no | respiratory rate, SpO2, systolic BP, heart rate, temperature | supplemental oxygen, consciousness |
| `perc` | no | age, heart rate, prior PE/DVT, hormone use (when matched) | SpO2 on room air, leg swelling, haemoptysis, recent surgery; hormone use when not matched |
| `wells_pe` | no | heart rate, previous DVT/PE | malignancy, DVT signs, PE most likely, immobilisation, haemoptysis |
| `centor_mcisaac` | no | age, temperature | three examination findings |
| `has_bled` | no | age, stroke; antiplatelet/NSAID, renal, liver and bleeding items when matched | uncontrolled hypertension, labile INR, alcohol; the matched items when not matched |
| `heart` | no | age, hypertension, diabetes, hypercholesterolaemia, atherosclerotic disease, troponin and its ULN | history, ECG, smoking, family history, obesity |

## Rules

### Observation status, values and comparators

Checks run in this order; the first that fails is the reading's exclusion `reason`:

1. `status` `entered-in-error` → `entered_in_error`.
2. No usable time (see below) → `no_effective_time` or `imprecise_effective_time`.
3. Recorded after `as_of` → `after_as_of` (so retrospective `as_of` values never see the
   future); a date without a time on the `as_of` date could be later than `as_of` →
   `imprecise_effective_time`.
4. Older than the window → `outside_window`, with the age in hours (compared exactly).
5. `status` other than `final`, `amended` or `corrected` (`preliminary`, `registered`,
   `cancelled`, `unknown`, missing) → `not_final`. Preliminary results are never used; send the
   value as an override if a clinician accepts it.
6. `dataAbsentReason` present → `data_absent`.
7. No numeric `valueQuantity.value` or `valueInteger` (e.g. a coded GCS answer) →
   `no_numeric_value`.
8. `valueQuantity.comparator` present (`<`, `<=`, `>=`, `>`) → `comparator`: the value is a
   bound, not a measurement (a troponin of `<3 ng/L` is not 3 ng/L). This follows the
   comparator semantics medagent applies to eGFR observations, but stricter, because a bound
   can move a calculator criterion either way.
9. Unit missing or not convertible (see [Units and rounding](#units-and-rounding)) →
   `unsupported_unit`.
10. Not a whole number for an input the calculator takes as one (heart rate, respiratory rate,
    blood pressures, SpO2, GCS) → `not_whole_number`: rounding 94.5 % to 95 % would cross the
    PERC `< 95 %` cut-off, so the value is never rounded.
11. Outside the calculator's physiological range after conversion → `out_of_range`.

### Effective times, `as_of` and lookback windows

- `as_of` is the evaluation time: an RFC 3339 date-time **with a UTC offset**
  (`2026-12-06T09:00:00Z`, `2026-12-06T01:00:00-08:00`), with at most microsecond fractions
  (finer precision is rejected, never truncated). Without it the server clock (UTC) is
  used and the response says `"as_of_source": "server_clock"`. Set it to the presentation time
  for presentation scores (CURB-65, HEART, Wells PE) and for retrospective research.
- The time of a reading is `effectiveDateTime`, else `effectivePeriod.end`, else
  `effectivePeriod.start`, else `effectiveInstant`. `issued` (when the result was released) is
  used only when the Observation has no `effective[x]` at all, and the evidence `detail` says
  so; an unusable effective time is reported, never replaced by the later release time. A
  date-time without a UTC offset is invalid FHIR and is not guessed (`no_effective_time`);
  fractional seconds are kept to the microsecond. A date without a time spans that day in
  `as_of`'s offset: its age counts from the start of the day (so it never looks more recent
  than it is), and on the `as_of` date itself it could be later than `as_of`, so it is
  excluded. A year or year-month is `imprecise_effective_time`.
- Windows end at `as_of` and are set per category in `lookback_hours`:

| Category | Inputs | Default | Allowed |
| --- | --- | --- | --- |
| `vital_signs` | respiratory rate, heart rate, blood pressure, SpO2, temperature, GCS components | 24 h | 1-72 h |
| `laboratory` | creatinine, bilirubin, albumin, INR, sodium, urea | 168 h (7 days) | 1-2160 h (90 days) |
| `troponin` | troponin (and its reference limit) | 24 h | 1-168 h |

### Which value is used

- Most recent valid reading in the window (the published scores describe the patient at one
  time; none of the 13 uses a worst-in-window convention, unlike SOFA or APACHE II).
- HEART: the **earliest** valid troponin in the window, because the score uses the *initial*
  troponin; its upper reference limit comes from the same Observation. When several valid
  troponins in the window are not all from one `encounter` (or have none), the initial value
  of this presentation is unknown: the input needs the clinician, with every candidate in
  `evidence`.
- Two valid readings at the same time with different values are a `conflict`: the input is
  `missing` until a clinician supplies it (equal duplicates, e.g. a panel component and a
  standalone Observation, are fine). Troponins are compared in ng/L together with their LOINC
  code and upper reference limit, so `40 ng/L` and `0.04 ng/mL` agree.
- If a reading newer than the one used (older, for the initial troponin) was excluded for a
  data-quality reason (`not_final`, `data_absent`, `no_numeric_value`, `comparator`,
  `unsupported_unit`, `out_of_range`, `not_whole_number`, `conflict`), the input's `note` says
  so: review it.

### Units and rounding

1. The recorded unit is the UCUM `valueQuantity.code` when present (the display `unit` when
   it denotes the same unit), else the display `unit`.
2. If it is one of the calculator's accepted units or their spellings (see
   `GET /calculators/{calculator_id}`, e.g. creatinine µmol/L, temperature `[degF]`), the
   calculator's own conversion is used (creatinine ÷ 88.4, bilirubin ÷ 17.1, albumin g/L ÷ 10,
   BUN × 0.357, °F → °C).
3. Otherwise the value is first scaled within its dimension with
   [`trials/units.py`](../../src/medagent/trials/units.py) (exact decimal factors, never across
   dimensions: mg/L → mg/dL, mmol/L → µmol/L, ng/mL → ng/L), then converted as above.
4. Anything else is excluded as `unsupported_unit`. Unitless readings are accepted only for INR
   and GCS components.
5. Troponin has no calculator unit (HEART uses the ratio to the upper reference limit), so
   the troponin and its limit are both normalised to ng/L before they are compared, bounded
   and passed on.
6. Values are never rounded: a non-integral value for a whole-number input is
   `not_whole_number`. The text summary, override notes and rules show the mapped values
   exactly (`creatinine = 1.900452 mg/dL` for 168 µmol/L), and an `outside_window` detail
   keeps the decimals that put the age beyond the window (24 h 10 s is
   `recorded 24.003 h before as_of; the vital_signs window is 24 h`, never `24 h`).

### Conditions: history and current diagnoses

- `verificationStatus` `entered-in-error` or `refuted` → excluded, treated as no match.
- `verificationStatus` `unconfirmed`, `provisional` or `differential` → excluded as
  `unconfirmed`, and the input becomes `needs_clinician_input` (a suspected diagnosis must be
  confirmed, never silently counted or ignored). `confirmed` or absent counts.
- Onset (`onsetDateTime`, `onsetPeriod.start`, else `recordedDate`; a year or year-month is
  the whole period) entirely after `as_of` → `after_as_of`; an onset period that contains
  `as_of` (e.g. onset `2026` for `as_of` 2026-12-06) → `uncertain_onset`, and the input needs
  clinician input.
- An *ambiguous* code (`Z86.73`) → `ambiguous_code`, and the input needs clinician input.
- **History inputs** ("prior stroke", "history of hypertension", "previous DVT/PE", ...) count
  a matching Condition with **any** `clinicalStatus`: a resolved stroke is still a prior
  stroke.
- **Current inputs** (HAS-BLED renal and liver items, the bleeding predisposition codes and the
  Wells malignancy hint) count only `active`, `recurrence` or `relapse`; `inactive`, `remission` or `resolved` →
  `inactive` (no match); a missing or unrecognised status → `no_clinical_status`, and the
  input needs clinician input.

### Resources without a subject

An Observation, Condition, MedicationRequest or MedicationStatement without a `subject`
reference cannot be attributed to the patient, so it is **never used**. It is not dropped
silently either: a matching one is listed under the input's `excluded` with reason
`no_subject` (for an Observation that passed every other check, with its converted value, and
the input's `note` flags it when it is newer than the value used), `data_notes` counts them,
and a matching Condition makes the input `needs_clinician_input`. A resource whose `subject`
names a different patient is not dropped at all: the whole bundle is rejected (HTTP 422, MCP
`isError`).

### Absence: `problem_list_complete`

A bundle is usually a partial record, so **the absence of a diagnosis is not evidence of its
absence**. By default a history input without a match is `missing` (and the result
`incomplete`). Set `problem_list_complete: true` when the bundle carries the patient's
complete problem list: unmatched inputs then become `false`, with `"source": "problem_list"`
and a note that says the caller asserted completeness. The assertion is honoured only when
the mapping can classify every Condition: each must carry a well-formed ICD-10-CM code
(hierarchical, so non-membership is decidable) or a SNOMED CT concept listed in a code set
(SNOMED CT is matched without subsumption, so an unlisted concept might be a descendant of a
listed one; WHO ICD-10 and local codes are not read). Otherwise the input stays `missing`
with the number of unclassifiable Conditions in its reason. Conditions without a `subject`
reference block it the same way: a recorded diagnosis that cannot be attributed must never be
turned into `false` by the rest of the list. The assertion is also ignored
(with a `data_notes` entry) for a paginated bundle (`link` with relation `next` or
`previous`), because resources on other pages are not seen - the same incomplete-export signal
that `parse_fhir_bundle` reports before medication screening. Positive-only and medication
inputs are never made false by absence.

### Overrides

`overrides` holds clinician-supplied values keyed by input name, in exactly the
`run_calculator` format (`true`/`false`, a choice string, a number, or
`{"value": <number>, "unit": "<unit>"}`), validated with the same rules (an unknown name or
invalid value is a 422 that never echoes it). An override always wins: the input's `status`
and `source` become `override`, the FHIR evidence stays in `evidence`, and `note` says whether
the override replaced or equalled the mapped value. Overriding `troponin` requires overriding
`troponin_uln` in the same unit too; overriding only `troponin_uln` while `troponin` comes
from FHIR requires ng/L.

## HTTP API reference

| Method and path | Purpose | Success |
| --- | --- | --- |
| `POST /calculators/{calculator_id}/from-fhir` | Fill one calculator from the bundle and compute it when complete | 200 with the [calculation](#calculation-response) |
| `POST /calculators/from-fhir` | For every calculator: which inputs the bundle fills and what is missing | 200 with the [readiness](#readiness-response) |

Request body (JSON object; `additionalProperties: false`):

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `bundle` | FHIR R4 `Bundle` | required | One patient; up to 5,000 entries. |
| `as_of` | string | server clock (UTC) | RFC 3339 date-time with a UTC offset. |
| `lookback_hours` | object | `{"vital_signs": 24, "laboratory": 168, "troponin": 24}` | Integers within the bounds above; omitted categories keep their defaults. |
| `problem_list_complete` | boolean | `false` | See [Absence](#absence-problem_list_complete). |
| `overrides` | object | `{}` | Per-calculator call only (a 422 on the readiness call). |
| `patient_ref` | string (1-200) | - | Your reference for audit linkage; returned only as `patient_ref_hash`. |

Errors use FastAPI's `{"detail": "..."}` shape and never echo caller values:

| Status | When |
| --- | --- |
| 400 | The body is not valid JSON (or uses `NaN`/`Infinity`). |
| 404 | Unknown `calculator_id`. |
| 413 | The body exceeds 8 MiB. |
| 422 | Not a JSON object; a schema violation (unknown field, bad `as_of`, window out of bounds); invalid `overrides`; FHIR data rejected (several patients, out-of-scope text, unexpected structure); or a result withheld by the prescription-language guard (SAFETY.md §3.3). |

Responses are sent with `Cache-Control: no-store`. The OpenAPI document (`/docs`) carries the
request and response JSON Schemas.

## MCP reference

| Tool | Arguments | Result |
| --- | --- | --- |
| `calculate_from_fhir` | `calculator_id` (enum of the 13 ids) plus the request body fields above | [calculation](#calculation-response) as `structuredContent`, plus a text summary that ends with the disclaimer |
| `check_calculator_readiness` | The request body fields above without `overrides` | [readiness](#readiness-response) |

Both are read-only (`readOnlyHint: true`, `openWorldHint: false`), work in both protocol eras
(stateless `2026-07-28` and legacy `2025-11-25` / `2025-06-18`), validate arguments against the
advertised `inputSchema`, and return invalid arguments, overrides or FHIR data as
`isError: true` results without echoing caller values. With `MEDAGENT_MCP_AUDIT_LOG` set,
each call appends a JSONL row with the tool name, `inputs_hash`, `patient_id_hash`,
`patient_ref_hash`, error kind and duration - never arguments or values. A typical agent flow:
`check_calculator_readiness` → ask the clinician for the listed `needs_clinician_input`
inputs → `calculate_from_fhir` with `overrides`.

## Response reference

### Calculation response

| Field | Meaning |
| --- | --- |
| `calculator` | `id`, `name`, `version`. |
| `status` | `complete` (every required input known, `result` present) or `incomplete` (`result: null`, no score). |
| `as_of`, `as_of_source` | Evaluation time and whether it came from the `request` or the `server_clock`. |
| `patient_id_hash` | HMAC-SHA256 of the patient id (`PII_HASH_SALT`), as in `parse_fhir_bundle`. |
| `patient_ref_hash`, `inputs_hash` | HMAC-SHA256 of your `patient_ref` and of the canonical request, for audit linkage. |
| `options` | Effective `lookback_hours` and `problem_list_complete`. |
| `inputs` | One [input report](#input-report) per calculator input, in the calculator's order. |
| `filled`, `overrides`, `defaulted`, `missing`, `needs_clinician_input` | Input names by status. |
| `result` | The unchanged `POST /calculators/{calculator_id}` result (score, components, band, citations, limitations, disclaimer) or `null`. |
| `data_notes` | Bundle-level notes (excluded medication statuses, unnamed medications, resources without a subject, unclassifiable Conditions, pagination). |
| `network_used` | Always `false`. |
| `disclaimer` | The mandatory research-use disclaimer. |

### Input report

| Field | Meaning |
| --- | --- |
| `status` | `filled` (from FHIR), `override` (clinician-supplied), `defaulted` (optional input at the calculator default), `missing` (no usable data), `needs_clinician_input` (never inferred, or a match needs confirmation). |
| `value`, `unit` | The value passed to the calculator, in the calculator's unit (troponin: its recorded unit). |
| `source` | `Patient`, `Observation`, `Condition`, `MedicationRequest`, `MedicationStatement`, `problem_list`, `medication_list`, `override` or `default`. |
| `rule` | The mapping rule, including the window used. |
| `evidence` | The resources behind the value: `resource_type`, `resource_id`, `system`, `code`, `display`, `time`, `age_hours`, `status`, original `value`/`unit`, `converted_value`/`converted_unit`, `detail`. |
| `excluded` | Readings or Conditions that matched but were not used, most recent first (up to 20; `excluded_count` has the total), each with a `reason` and a fixed-text `detail`. |
| `valid_candidates` | How many readings (or Conditions, medications) passed every check. |
| `reason` | Why the input is `missing` or needs clinician input. |
| `note` | Context: an override replaced a FHIR value, a newer reading was excluded, completeness was asserted, a default was used. |

Exclusion `reason` codes: `entered_in_error`, `not_final`, `data_absent`, `no_numeric_value`,
`comparator`, `unsupported_unit`, `out_of_range`, `not_whole_number`, `no_effective_time`,
`imprecise_effective_time`, `after_as_of`, `outside_window`, `conflict` (Observations);
`refuted`, `unconfirmed`, `inactive`, `no_clinical_status`, `uncertain_onset`,
`ambiguous_code`, `entered_in_error`, `after_as_of` (Conditions); `after_as_of`,
`uncertain_onset`, `ended_before_as_of` (medications); `no_subject` (any of them, see
[Resources without a subject](#resources-without-a-subject)).

Resource ids, displays and units in the evidence are de-identified copies: the Patient's own
names and identifiers are redacted, then medagent's free-text sanitiser runs (so a date
inside an id, as in `cr-2026-12-05`, is redacted as a possible date of birth). The Patient's
own id and birth date are never returned, and a `time` (with its `age_hours`) that could fall
on the patient's date of birth is withheld (`null`), as the trial pre-screen does.

### Readiness response

`as_of`, `as_of_source`, hashes and `options` as above, then `count` (13), `ready` (ids whose
every required input the bundle fills) and `calculators`: for each, `id`, `name`, `category`,
`status` (`ready` or `incomplete`) and the `filled`, `defaulted`, `missing` and
`needs_clinician_input` input names. No scores.

## Worked examples

All outputs below are real, from [the demo transcript](fhir_calculator_inputs_demo_transcript.txt)
and the example bundle (a synthetic 72-year-old woman with atrial fibrillation, as of
2026-12-06 09:00 UTC).

**Readiness.** Only CKD-EPI can run without help; the others say exactly what they need:

```text
cha2ds2_vasc: incomplete  missing: congestive_heart_failure, vascular_disease
ckd_epi_2021: ready
curb_65: incomplete  clinician: confusion
meld_na: incomplete  clinician: dialysis
news2: incomplete  clinician: supplemental_oxygen, consciousness
```

**CKD-EPI 2021 with provenance.** The SI creatinine is converted, a newer *preliminary*
result and a stale one are listed with reasons, and the note flags the newer exclusion:

```text
creatinine = 1.900452 mg/dL <- Observation 14682-9 2026-12-05T08:10:00+00:00 168 umol/L
   excluded creatinine-3: not_final
   excluded creatinine-1: outside_window
   note: 1 newer Observation(s) were excluded (not_final); review them
age = 72 years <- Patient  2026-12-06
sex = female  <- Patient   female
eGFR 28 mL/min/1.73 m2 -> G4 severely decreased
```

The full JSON of that creatinine input:

```json
{
  "name": "creatinine",
  "label": "Serum creatinine",
  "status": "filled",
  "value": 1.900452,
  "unit": "mg/dL",
  "source": "Observation",
  "rule": "most recent valid Observation (status final, amended or corrected) in the laboratory lookback window, LOINC 2160-0, 14682-9 (value or component); window 168 h",
  "evidence": [
    {
      "resource_type": "Observation",
      "resource_id": "creatinine-2",
      "system": "http://loinc.org",
      "code": "14682-9",
      "display": "Creatinine [Moles/volume] in Serum or Plasma",
      "time": "2026-12-05T08:10:00+00:00",
      "age_hours": 24.83,
      "status": "final",
      "value": 168,
      "unit": "umol/L",
      "converted_value": 1.900452,
      "converted_unit": "mg/dL",
      "reason": null,
      "detail": null
    }
  ],
  "excluded": [
    {
      "resource_type": "Observation",
      "resource_id": "creatinine-3",
      "system": "http://loinc.org",
      "code": "2160-0",
      "display": "Creatinine [Mass/volume] in Serum or Plasma",
      "time": "2026-12-06T06:40:00+00:00",
      "age_hours": 2.33,
      "status": "preliminary",
      "value": 2.1,
      "unit": "mg/dL",
      "converted_value": null,
      "converted_unit": null,
      "reason": "not_final",
      "detail": "Observation.status preliminary is not final, amended or corrected"
    },
    {
      "resource_type": "Observation",
      "resource_id": "creatinine-1",
      "system": "http://loinc.org",
      "code": "2160-0",
      "display": "Creatinine [Mass/volume] in Serum or Plasma",
      "time": "2026-11-20T08:10:00+00:00",
      "age_hours": 384.83,
      "status": "final",
      "value": 1.4,
      "unit": "mg/dL",
      "converted_value": null,
      "converted_unit": null,
      "reason": "outside_window",
      "detail": "recorded 384.83 h before as_of; the laboratory window is 168 h"
    }
  ],
  "excluded_count": 2,
  "valid_candidates": 1,
  "reason": null,
  "note": "1 newer Observation(s) were excluded (not_final); review them"
}
```

**CURB-65: incomplete until the clinician answers.** BUN 26 mg/dL becomes urea 9.282 mmol/L,
but confusion is never inferred, so there is no score:

```text
{"status":"incomplete","result":null,"needs_clinician_input":["confusion"],"urea":9.282,"bun":26}
```

With `"overrides": {"confusion": false}` the score is computed and the override is labelled:

```text
complete: CURB-65 3 -> High risk; overrides: confusion
  0  confusion false: 0
  1  urea 9.282 mmol/L > 7: +1
  0  respiratory_rate 24 /min < 30: 0
  1  systolic_bp 98 mmHg >= 90; diastolic_bp 58 mmHg <= 60: +1
  1  age 72 years >= 65: +1
```

**CHA2DS2-VASc from the problem list.** Without `problem_list_complete` the two diagnoses the
bundle does not mention are `missing`. With it, they are `false` from `problem_list`, and the
resolved 2019 stroke still counts as a prior stroke:

```text
age = 72  (Patient)
sex = female  (Patient)
congestive_heart_failure = false  (problem_list)
hypertension = true  (Condition I10)
diabetes = true  (Condition 44054006)
stroke_tia_thromboembolism = true  (Condition I63.9)
vascular_disease = false  (problem_list)
score 6 -> High risk
```

**MELD-Na: a clinician input.** Dialysis twice in the past week cannot be shown by a
dialysis-dependence code (a newly dependent patient may have had one session), so it needs the
clinician even though all four labs are present:

```json
{"status": "needs_clinician_input", "reason": "two or more dialysis sessions (or >= 24 h of CVVHD) in the past 7 days, which a dialysis-dependence code does not establish; never inferred from FHIR data - supply it as an override"}
```

**NEWS2 over MCP** (`calculate_from_fhir` with two overrides, last screen of the GIF):
temperature 101.3 °F is converted to 38.5 °C, `spo2_scale` is `defaulted` to Scale 1, and the
result is 9 points, high clinical risk.

## Configuration

No new settings. `PII_HASH_SALT` keys the hashes (set it in every non-demo deployment, as for
the rest of medagent), `MEDAGENT_MCP_AUDIT_LOG` enables the MCP JSONL audit file, and the
lookback windows are per request (`lookback_hours`). The mapping tables are code
([`fhir_mapping.py`](../../src/medagent/calculators/fhir_mapping.py)) so that every change is
reviewed and tested.

## How it fits with the rest of medagent

- **Calculators.** The final step is `run_calculator`, so results, validation, bands,
  citations and limitations are identical to `POST /calculators/{calculator_id}`
  ([Clinical Calculators Guide](CLINICAL_CALCULATORS_GUIDE.md)).
- **FHIR parsing.** The bundle is validated by the MCP `parse_fhir_bundle` path (one patient,
  scope enforcement, hashed id, patient-aware de-identification), and medications are named and
  filtered exactly as medication screening does ([MCP Server Guide](MCP_SERVER_GUIDE.md)).
- **Trials.** Units reuse `trials/units.py` and the age rules reuse the trial pre-screen's
  birth-date handling ([Trial Eligibility Guide](TRIAL_ELIGIBILITY_GUIDE.md)).
- **CDS Hooks.** A CDS client that already sends prefetch bundles can post the same resources
  here; calculator cards on CDS Hooks are on the roadmap ([CDS Hooks Guide](CDS_HOOKS_GUIDE.md)).

## Safety and limitations

- **Research use only; no treatment advice.** Results are published risk strata with the
  mandatory disclaimer; the prescription-language guard withholds any result that matches it.
- **Never inferring judgement.** Bedside findings, gestalt, ECG reading and grades, and
  criteria that codes cannot establish (dialysis sessions, alcohol consumption, cancer
  treatment, SpO2 on room air) are always `needs_clinician_input`; related FHIR data is shown
  as evidence but never used. A suspected (`unconfirmed`/`provisional`/`differential`)
  diagnosis, an imprecise onset or an ambiguous code is never counted silently.
- **Absence is not assumed.** Missing data leaves the input `missing` and the result
  `incomplete`; only an explicit `problem_list_complete` assertion, on a single-page bundle
  whose every Condition the mapping can classify and attribute to the patient, turns an
  unmatched history item into `false`. Positive-only and medication items never become false
  by absence.
- **Conservative data handling.** Only final/amended/corrected observations, no bounds, no
  rounding, no guessed units or time zones, windows that end at `as_of`, nothing dated after
  `as_of`, conflicts and qualified reference ranges surfaced, resources without a subject
  never used (but listed, and blocking `problem_list_complete`).
- **Privacy.** No names, identifiers, birth dates or raw bundles in responses; free text in
  provenance is de-identified and times that could be the birth date are withheld. Logs carry
  the calculator id, status, counts and band; the wrapped scorers keep their existing
  score-and-band events, exactly as for `POST /calculators/{calculator_id}`; inputs,
  identifiers and FHIR data are never logged. Hashes link audit records
  ([SAFETY.md §14](../../SAFETY.md#14-calculators-from-fhir-data-safety-model)).
- **Coverage.** Only the listed codes match: SNOMED CT descendants are not inferred (no
  terminology server), WHO ICD-10 and local codes are not read, brand-name medications are not
  matched. An unmatched code is reported as `missing` or needing the clinician, never as a
  negative, unless the caller asserted a complete problem list the mapping can classify.
- **Sex.** FHIR R4 `Patient.gender` is administrative gender; `other`/`unknown` never default
  to female or male.

## Limitations and roadmap

Deliberately left out of this release:

- **Terminology expansion.** SNOMED CT subsumption and value sets (VSAC) through a terminology
  server, WHO ICD-10 and local code systems.
- **More mapped inputs.** HEART obesity from BMI (`39156-5`) and smoking from smoking-status
  observations (`72166-2`), family history from `FamilyMemberHistory`, NEWS2 supplemental
  oxygen and PERC room-air SpO2 from inhaled-oxygen observations, qSOFA altered mentation
  from a GCS total (`9269-2`), HAS-BLED renal and liver items from creatinine, bilirubin and
  transaminases, MELD-Na dialysis from `Procedure`/encounter data, Wells malignancy from
  treatment or palliative-care evidence, coded GCS answers (LOINC answer lists), Wells/PERC
  recent surgery from `Procedure`.
- **Applicability-aware reference ranges.** Evaluating `referenceRange.appliesTo` and `age`
  (sex- and age-specific troponin limits) instead of asking the clinician.
- **Medications by code.** RxNorm ingredient and ATC class lookups instead of names, which
  would also allow a complete medication list to prove an absence.
- **CDS Hooks cards** for calculators (e.g. CHA2DS2-VASc / HAS-BLED on anticoagulant
  `order-select`) and a SMART on FHIR launch that fetches the bundle itself.
- **Durable audit rows** for calculator runs in the audit database (calculator runs are logged
  and MCP calls are written to the JSONL audit file today).
- **Trends.** Scores over time (e.g. serial NEWS2) from the same bundle.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| A lab you can see is `missing` with `outside_window` | It is older than the window: widen `lookback_hours.laboratory` (up to 2160 h) or set `as_of` to when it was relevant. |
| `not_final` exclusions | The result is `preliminary` (or `registered`, `unknown`, missing status). Wait for the final result or send the value as an override after review. |
| `unsupported_unit` | The unit is missing or not convertible (e.g. a urea mass concentration). Fix the unit in the source or send an override with a supported unit. |
| `comparator` | The value is a bound (`<0.01`). Decide the value clinically and send it as an override. |
| `no_effective_time` | The effective time has no UTC offset or is not a date, or there is neither `effective[x]` nor `issued`. FHIR requires an offset whenever a time is given. |
| History items `missing` although the patient has none | Set `problem_list_complete: true` if the bundle holds the complete problem list. |
| `needs_clinician_input` on dialysis, alcohol, PERC SpO2, Wells malignancy or HAS-BLED items | They are clinician or positive-only inputs; review the attached FHIR evidence and answer them as overrides. |
| `not_whole_number` | A heart rate, SpO2, blood pressure or GCS value has decimals; decide the whole number clinically and send it as an override. |
| `uncertain_onset` or `ambiguous_code` | The onset (e.g. year only) may be after `as_of`, or the code (`Z86.73`) covers more than the criterion; confirm and override. |
| HEART `troponin` needs clinician input with several evidence items | The window holds troponins from different or unknown encounters; pick the initial troponin of this presentation. |
| `troponin_uln` needs clinician input | The reference range is sex- or age-specific (`appliesTo`/`age`) or several ranges disagree; supply the limit in ng/L. |
| `problem_list_complete` but items still `missing` | A Condition has no ICD-10-CM code or mapped SNOMED CT concept, or no `subject` reference (see `reason` and `data_notes`), or the bundle is paginated. |
| `no_subject` exclusions | The resource has no `subject` reference, so it cannot be attributed to the patient; fix the export (every clinical resource needs a subject) or confirm the value and send it as an override. |
| `sex` `missing` | `Patient.gender` is `other`, `unknown` or absent; review and send `sex` as an override. |
| 422 `FHIR data rejected: Bundle mixes patients ...` | Send one patient's resources per call; every `subject` must resolve to the bundle's Patient. |
| 422 `Invalid overrides ...` | Use input names from `GET /calculators/{calculator_id}` and its value formats. |
| `incomplete` although every input looks present | Check `missing` and `needs_clinician_input`; a `conflict` or a partial `birthDate` also leaves an input missing. |

## FAQ

**Why not just assume "no" when the bundle does not mention a diagnosis?** A bundle is rarely
the whole record; scoring a stroke-risk or bleeding-risk tool on "absent = no" silently
under-scores patients. You can assert completeness explicitly per request.

**Why is a resolved stroke counted?** CHA2DS2-VASc and HAS-BLED ask about a *prior* stroke; a
resolved Condition is still history. Current-state items (active cancer, dialysis) require an
active status.

**Why the initial troponin and not the highest?** The HEART score, and medagent's HEART input,
define troponin as the initial value at presentation. Later troponins in the window are not
used; a rising troponin is a clinical finding beyond the score.

**Can I send several patients?** No: one patient per call, like `parse_fhir_bundle` and the
trial pre-screen.

**Does it call a terminology server or an LLM?** No. Everything is offline and deterministic.

**Which models can drive it?** Any MCP-capable agent, for example on GPT-6.2 Sol, Claude Opus
5.5 or Gemini 4 Neon; the model never does the arithmetic and never fills clinician inputs on
its own: it should ask the clinician and pass the answers as `overrides`.

## Reproduce the demo

[`fhir_calculator_inputs_demo_transcript.txt`](fhir_calculator_inputs_demo_transcript.txt) holds
unedited output (macOS, Python 3.12, 2026-12-06; the API listened on another port, passed in
`MEDAGENT_URL`):

```bash
PII_HASH_SALT=demo-only-salt .venv/bin/medagent --port 8000 &   # from the repository root
PATH="$PWD/.venv/bin:$PATH" PII_HASH_SALT=demo-only-salt \
  bash scripts/fhir_calculator_inputs_demo.sh > docs/guides/fhir_calculator_inputs_demo_transcript.txt
```

Rendered with [`scripts/render_transcript_gif.py`](../../scripts/render_transcript_gif.py)
(Pillow) with the block-output and fixed-palette options used by the other API demos:

```bash
uv run --with pillow python - <<'EOF'
import sys
from pathlib import Path

sys.path.insert(0, "scripts")
from render_transcript_gif import render_transcript

lines = Path("docs/guides/fhir_calculator_inputs_demo_transcript.txt").read_text(encoding="utf-8").splitlines()
render_transcript(
    lines, Path("assets/fhir_calculator_inputs_demo.gif"),
    title="medagent-core: clinical calculators from FHIR R4 data with provenance (HTTP + MCP, no LLM, no network)",
    cols=120, rows=41, font_size=13, type_steps=4, final_hold_ms=6000,
    block_output=True, fixed_palette=True,
)
EOF
```

## See also

- [Clinical Calculators Guide](CLINICAL_CALCULATORS_GUIDE.md) - the 13 calculators, inputs and
  results
- [MCP Server Guide](MCP_SERVER_GUIDE.md) - tools, protocol eras and audit log
- [SAFETY.md §14](../../SAFETY.md#14-calculators-from-fhir-data-safety-model) - safety model
- [ARCHITECTURE.md](../../ARCHITECTURE.md#calculators-from-fhir-data) - where it sits
