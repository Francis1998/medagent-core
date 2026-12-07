# Medication Reconciliation Guide

![Medication reconciliation over HTTP and MCP](../../assets/medication_reconciliation_demo.gif)

> **RESEARCH USE ONLY.** Medication reconciliation in medagent is a deterministic research
> aid. It is not FDA-cleared, it never decides anything on a clinician's behalf, every
> discrepancy needs a documented human decision, and its output is never an order set or a
> prescription.

Medication errors at transitions of care are among the most common preventable harms in
hospitals: the WHO High 5s medication reconciliation protocol cites histories with errors in
up to 67% of admissions and discrepancies between home medicines and hospital orders in 30–80%
of patients. medagent already screens **one** medication list (interactions, allergies
including drug classes, renal and hepatic dosing, duplicate therapy, Beers, boxed warnings, …).
Medication reconciliation compares **two** lists:

1. the pre-admission **history** — the "best possible medication history" (BPMH), and
2. the admission, transfer or discharge **orders**,

then classifies every discrepancy (omission, new medication, dose / frequency / route /
formulation change, therapeutic duplication or substitution, and comparisons that cannot be
verified), requires a clinician decision for each one — `intentional` with a documented
reason, `unintentional` with an action (`resume`, `adjust`, `stop`) or `needs_clarification` —
and runs the existing medication-safety screen on the proposed reconciled list. Plain JSON
lists and FHIR R4 Bundles (MedicationStatement = history, MedicationRequest = orders) are
accepted over HTTP (`POST /medication-reconciliation`), MCP (`reconcile_medications`) and
Python (`medagent.medrec.engine.reconcile`).

The demo above is a real run of
[`scripts/medication_reconciliation_demo.sh`](../../scripts/medication_reconciliation_demo.sh);
its transcript is
[`medication_reconciliation_demo_transcript.txt`](medication_reconciliation_demo_transcript.txt).

## Contents

- [Why: the gap and how popular projects solve it](#why-the-gap-and-how-popular-projects-solve-it)
- [Prerequisites](#prerequisites)
- [Quickstart](#quickstart)
- [How it works](#how-it-works)
- [Discrepancy types and severity hints](#discrepancy-types-and-severity-hints)
- [Clinician decisions (human in the loop)](#clinician-decisions-human-in-the-loop)
- [The proposed list and the safety screen](#the-proposed-list-and-the-safety-screen)
- [FHIR R4 input](#fhir-r4-input)
- [Reference: request](#reference-request)
- [Reference: response](#reference-response)
- [Errors](#errors)
- [Worked example with real output](#worked-example-with-real-output)
- [Audit and privacy](#audit-and-privacy)
- [Configuration](#configuration)
- [How it fits with other medagent features](#how-it-fits-with-other-medagent-features)
- [Safety and limitations](#safety-and-limitations)
- [Limitations and roadmap](#limitations-and-roadmap)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)

## Why: the gap and how popular projects solve it

Medication reconciliation is a named patient-safety practice: The Joint Commission National
Patient Safety Goal NPSG.03.06.01 requires it, the
[WHO High 5s medication reconciliation SOP](https://www.who.int/docs/default-source/patient-safety/high5s/h5s-sop.pdf)
standardises it (obtain the BPMH, compare it with the orders, identify and resolve every
discrepancy with the prescriber, within 24 hours of admission) and the
[AHRQ MATCH toolkit](https://www.ahrq.gov/patient-safety/settings/hospital/match/index.html)
describes the same comparison: "any discrepancies noted are discussed with the prescriber,
and the order is modified, if necessary", where unintended discrepancies are those "not
explained by the patient's clinical condition or formulary status".

| Project / standard | What it provides | Reconciliation engine? |
| --- | --- | --- |
| [WHO High 5s SOP](https://www.who.int/docs/default-source/patient-safety/high5s/h5s-sop.pdf) | Process: BPMH, comparison with admission / transfer / discharge orders, resolution of every discrepancy with the prescriber | Process standard (no software) |
| [AHRQ MATCH toolkit](https://www.ahrq.gov/patient-safety/settings/hospital/match/index.html) | Implementation toolkit; intentional vs unintended discrepancies; forms and measures | Process standard (no software) |
| Med-rec literature (omission, commission, dose / frequency / route / formulation, duplication, substitution) | Standard discrepancy taxonomy used in reconciliation studies | Taxonomy |
| [HL7 FHIR R4 MedicationStatement](https://hl7.org/fhir/R4/medicationstatement.html), [MedicationRequest](https://hl7.org/fhir/R4/medicationrequest.html), [List](https://hl7.org/fhir/R4/list.html) | Resources for reported use (history), orders, and curated medication lists | Data model only |
| [OpenMRS O3](https://github.com/openmrs/openmrs-contrib-o3-docs/blob/main/content/en-US/docs/key-repositories.mdx) medications app | Tabular active / past medications and a form for ordering new medications | No comparison of two lists |
| [Medplum](https://www.medplum.com/docs/medications/representing-prescriptions-and-medication-orders) | FHIR MedicationRequest / MedicationStatement modelling; a [ScriptSure patient sync](https://github.com/medplum/medplum/blob/main/packages/docs/content/docs/integration/scriptsure/sync-patient.md) that downloads medication history and reconciles pharmacies and draft prescriptions | No clinical discrepancy engine |
| **medagent (before)** | Screens one medication list; `rg -i reconcil src` found only prose | **No** |
| **medagent (after)** | Deterministic history vs orders comparison, discrepancy taxonomy, human decisions, safety screen of the reconciled list, HTTP + MCP, audited | **Yes** |

What medagent adds is the missing software step between those standards and the data model:
an auditable, offline comparison an LLM agent (for example GPT-6.2 Sol, Claude Opus 5.5,
Gemini 4 Neon or Kimi K3.1 Pro through MCP) can call instead of comparing lists itself, with
the decision left to a clinician.

## Prerequisites

- medagent installed (`pip install -e ".[dev]"`) — no LLM keys, no network, no new settings.
- For HTTP: the API running (`medagent --port 8000`). For MCP: `python -m medagent.mcp`
  (stdio) in any MCP client.
- `PII_HASH_SALT` set to a secret in any shared deployment: it keys the discrepancy ids and
  every hash in the response and the audit trail.

## Quickstart

**HTTP** with the synthetic lists in [`examples/medrec/`](../../examples/medrec):

```bash
curl -s -X POST localhost:8000/medication-reconciliation \
  -H 'Content-Type: application/json' \
  -d @examples/medrec/admission-lists.json \
  | jq -r '.status, (.discrepancies[] | "[\(.severity_hint)] \(.type) \(.entries|join("+")): \(.ingredient)")'
```

**FHIR R4** — the same endpoint accepts `{"bundle": {...}}`
([`admission-bundle.json`](../../examples/medrec/admission-bundle.json)):

```bash
curl -s -X POST localhost:8000/medication-reconciliation \
  -H 'Content-Type: application/json' -d @examples/medrec/admission-bundle.json | jq .notes
```

**MCP** (stateless 2026-07-28 `tools/call`):

```bash
jq -c '{jsonrpc: "2.0", id: 1, method: "tools/call",
        params: {name: "reconcile_medications", arguments: .,
                 _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                         "io.modelcontextprotocol/clientCapabilities": {}}}}' \
  examples/medrec/admission-lists.json | python -m medagent.mcp | jq -r '.result.content[0].text'
```

**Python**:

```python
from medagent.medrec.engine import reconcile

result = reconcile(
    history=["metoprolol tartrate 25 mg PO BID", "atorvastatin 40 mg qhs"],
    orders=["Toprol XL 50 mg PO daily", "simvastatin 20 mg qhs"],
    patient={"age": 76, "egfr": 38},
)
print(result.status)  # "incomplete" until every discrepancy is decided
for d in result.discrepancies:
    print(d.id, d.type, d.severity.value, d.explanation)
```

Send the same lists again with `decisions` (one per discrepancy id) to record what the
clinician decided; the result becomes `complete` only when every discrepancy is
`intentional` or `unintentional`.

## How it works

1. **Validate** the request against the published JSON Schema (the same schema is the MCP
   `inputSchema` and the OpenAPI body). Free text is checked by the scope enforcer
   (SAFETY.md §3.6) and de-identified before it is read or echoed.
2. **Normalise** every entry (`medagent/medrec/normalise.py`) into:
   - **ingredient(s)** — lowercase whole tokens (the repository's drug-name matching, never
     substrings), the repository's brand/synonym alias maps plus a curated table
     (`Coumadin` → warfarin, `paracetamol` → acetaminophen, `Lantus` → insulin glargine,
     `Percocet` → acetaminophen + oxycodone, …); combination products are split on `/`, `+`,
     `&`, `and`, `with` and hyphens between full names (`carbidopa-levodopa`);
   - **formulation** — salt (`tartrate`, `succinate`, `sodium`, …), release (`ER`, `XL`, `SR`,
     `DR`, `24 HR`, … → `extended` / `delayed` / `immediate`) and dosage form (tablet, capsule,
     liquid, injection, patch, inhaler, …);
   - **strength and dose** with exact decimal unit conversion (`1 g` = `1000 mg`,
     `100 mcg` = `0.1 mg`, `1,000 mg`), mixed numbers (`1½` or `1 1/2 tablets`), count ×
     strength (`2 tablets` of `500 mg` = `1000 mg`), volume × concentration (`10 mL` of
     `250 mg/5 mL` = `500 mg`) and combination strengths kept with their ingredients
     (`Percocet 5/325 mg`, `oxycodone-acetaminophen 5/325 mg` and `Acetaminophen 325 MG /
     Oxycodone 5 MG` agree; `325/5 mg` of oxycodone/acetaminophen is a different dose);
   - **route** (`PO`, `by mouth`, `IV`, `subq`, `SL`, `inhaled`, `PR`, …);
   - **frequency** as exact administrations per day (`BID` = `twice daily` = `q12h`,
     `TID` = `q8h`, `QHS`, `qAM`, `q4-6h`, `qod`, `weekly`, `2x daily`, `twice-daily`, …) plus
     time of day;
   - **PRN** (`prn`, `as needed`, or `"prn": true`) and **status** (`active`, `on-hold`,
     FHIR `draft`).

   Anything that cannot be read unambiguously is left empty and listed in the entry's
   `issues` — for example `OD` (once daily or right eye), conflicting frequencies, several
   times of day (`in the morning and at night`), a number without a unit, a decimal comma
   (`2,5 mg` or `0,125 mg` is reported, never read as 2.5, 5 or 125 mg), a fractional count
   (`1.5 times daily`) or a name that does not identify a product ("water pill"). A dose,
   frequency or route that was **given but could not be read** is listed in `unreadable` and
   is never replaced by a guess (an unreadable dose is not "one unit of the strength").
3. **Match** the lists by ingredient set. Identical entries pair first; a single remaining
   entry on each side pairs by elimination; anything else stays unmatched.
4. **Classify** every difference (next section), give each discrepancy a stable id, a
   plain-language explanation and a severity hint.
5. **Apply decisions** sent back by id, build the **proposed list** and run the
   **safety screen** on it.

## Discrepancy types and severity hints

| Type | Raised when | Base hint |
| --- | --- | --- |
| `omission` | a history medication has no order, or its order is on hold (`details.reason` `not_ordered` / `held`) | MODERATE |
| `new_medication` | an order has no history entry (commission), or a medication on hold at home is actively ordered (`not_in_history` / `restarted`) | MODERATE |
| `dose_change` | a matched pair's doses differ in the same unit; reports the ratio and daily amounts | MODERATE (CRITICAL at ≥ 10x or ≤ 0.1x: possible decimal or unit error) |
| `frequency_change` | administrations per day, PRN vs scheduled, or a stated time of day differ (`details.changes`: `rate`, `prn`, `time_of_day`) | LOW |
| `route_change` | both routes are stated and differ (e.g. oral → intravenous) | MODERATE |
| `formulation_change` | both sides state a different salt or dosage form, or the release form differs (including stated on one side only, e.g. IR → ER) | LOW |
| `therapeutic_duplication` | an ingredient appears in two entries of one list (`basis: ingredient`), or the orders hold two different agents of one class (`basis: class`, repository class data) | orders HIGH, history MODERATE; class: the class severity (anticoagulants CRITICAL) |
| `therapeutic_substitution` | exactly one omitted history medication and exactly one new order share a class (e.g. atorvastatin → simvastatin); replaces the separate omission and new-medication discrepancies | LOW |
| `unverifiable` | a matched pair cannot be compared (dose or frequency recorded on one side only, a dose, frequency or route `unreadable` on either side — also when both sides are unreadable, e.g. two split regimens — or doses in incompatible units) or an entry has no readable name | LOW (MODERATE for an unnamed entry) |

Discrepancies that involve a **high-alert medication** (a small subset of the ISMP list:
anticoagulants, insulin, opioids, sulfonylureas, methotrexate, digoxin, amiodarone, potassium
chloride) are raised to at least HIGH. Severity hints only order the review; they are not
clinical risk scores.

Classes come from the repository: `DuplicateTherapyChecker` (anticoagulants, SSRIs,
benzodiazepines, opioids, NSAIDs, ACE inhibitors, statins, proton-pump inhibitors) and the ARB
panel of `AceiArbDuplicationChecker`. A substitution is only proposed when it is unambiguous;
with two candidates on one side the entries stay separate omissions and new medications.

A salt or dosage form stated on one side only is not a discrepancy (lists often omit them),
and neither is a route stated on one side only; a missing dose or frequency on one side is
`unverifiable`, because a change cannot be ruled out.

## Clinician decisions (human in the loop)

Every discrepancy starts `unresolved`. A clinician (or an application acting for one) sends
the same lists again with `decisions`:

```json
{"discrepancy_id": "dsc-28c08e2b3170e9ef", "decision": "intentional",
 "reason": "IR to ER conversion, same daily dose", "clinician_ref": "staff-0042"}
```

| `decision` | Required | Meaning |
| --- | --- | --- |
| `intentional` | `reason` (non-blank, ≤ 500 chars) | The difference is deliberate and documented. |
| `unintentional` | `action`: `resume`, `adjust` or `stop` (see below) | An error to correct: resume the home regimen, adjust the order, or stop the medication. |
| `needs_clarification` | — | Recorded, but the discrepancy stays open. |

Actions must fit the discrepancy, and they change the proposed list:

| Discrepancy | Allowed actions | Effect on the proposed list |
| --- | --- | --- |
| `omission` (not ordered) | `resume`, `adjust` | the history medication is screened ("to be resumed") |
| `omission` (held order) | `resume` (lift the hold), `adjust` | the order stays, marked |
| `new_medication` | `stop`, `adjust` | `stop` removes the order; `adjust` marks it |
| dose / frequency / route / formulation change, `unverifiable` pair | `resume`, `adjust`, `stop` | `resume` screens the history regimen instead of the order; `stop` removes the order; `adjust` marks it |
| `therapeutic_substitution` | `resume`, `adjust`, `stop` | `resume` screens the history medication instead of its substitute |
| `therapeutic_duplication` | `adjust` | none — the engine cannot know which entry to remove; edit the orders |
| `unverifiable` (unnamed entry) | `adjust` | none |

Stopping an entry while also resuming or adjusting it, or resuming and adjusting the same
entry, is rejected as conflicting (lifting a hold and a duplication's `adjust` are compatible
with other decisions).

- The reconciliation `status` is `incomplete` until **every** discrepancy is `intentional` or
  `unintentional`; `unresolved` and `needs_clarification` count as open (`unresolved_count`).
- Nothing is decided automatically, including unchanged pairs (which are not discrepancies)
  and equivalences such as `1 g` vs `1000 mg`.
- An `action` on anything but `unintentional`, a missing reason or action, or the same id
  twice is a 422 / MCP tool error. Ids that match no current discrepancy (the lists changed)
  are returned in `unmatched_decisions` and change nothing.
- Discrepancy ids are derived from the content of the entries involved, the transition and
  the patient (the FHIR patient id hash or the `patient_ref` hash), keyed with
  `PII_HASH_SALT` (HMAC-SHA256). They survive reordering and re-sending, a decision recorded
  for one patient or transition never matches another (send `patient_ref` with plain lists),
  and editing an involved entry gives a new id that needs a new decision.
- `reason` is de-identified and echoed back; `clinician_ref` is HMAC-hashed
  (`clinician_ref_hash`) and never echoed or stored readable.

## The proposed list and the safety screen

`proposed_list` is what may end up on the reconciled list, used to screen it with the
existing `screen_medications` checks (patient-context, medication-list and offline
interaction rules):

- every order (held orders are marked `order on hold`), unless an `unintentional` decision
  stops it or resumes the history regimen in its place (orders to adjust stay, marked);
- every omitted history medication while its decision is open (it may be resumed), or after
  `unintentional` with `resume` / `adjust`;
- the history entry instead of the order after `resume` on a change or a substitution.

A substitution whose decision is open is screened both ways without presenting the two
drugs as concurrent therapy: `safety_screen` screens the substitute, and `alternative_screen`
screens the same list with the history medication resumed instead (for example warfarin
instead of enoxaparin, so a warfarin–fluconazole interaction is not missed).
`escalation_recommended` is true when either screen recommends escalation.

The screen receives canonical ingredient names (so brands are recognised), the dose, route and
frequency, and the optional `patient` context (`age`, `pregnant`, `breastfeeding`, `egfr`,
`hepatic_function`, `allergies` — the `screen_medications` schema). For FHIR input the
bundle's age, allergies and lowest eGFR are used; caller values override them and allergies
are combined (never truncated; the caller's are de-identified with the bundle's patient
names too). The full screen result is returned in `safety_screen`; `finding_count`,
`highest_severity` and `escalation_recommended` are copied to the top level. Set
`safety_screen: false` to skip it; an empty proposed list is not screened.

## FHIR R4 input

Send `{"bundle": <Bundle>}` instead of `history` and `orders`. The bundle first goes through
`parse_fhir_bundle` (one patient only, scope enforcement, hashed patient id, screening
context); the lists use the same status conventions as `parse_fhir_bundle` and the CDS Hooks
services:

| Resource | Kept | Excluded and counted in `notes` |
| --- | --- | --- |
| `MedicationStatement` → history | `status` `active`, `on-hold` | `intended`, `completed`, `stopped`, `not-taken`, `entered-in-error`, `unknown`, missing |
| `MedicationRequest` → orders | `status` `active`, `on-hold`, `draft`; `intent` `order`, `original-order`, `reflex-order`, `filler-order`, `instance-order` | other statuses; `doNotPerform: true`; `intent` `proposal`, `plan`, `option` (they authorise nothing), missing or unrecognised |

- Names come from `medicationCodeableConcept.text`, any coding `display` or a resolved
  `medicationReference`; a code-only medication becomes an unnamed entry and an
  `unverifiable` discrepancy, never a guess.
- Names fall back to `medicationReference.display` when the referenced Medication is not in
  the bundle.
- Dose comes from `dosage[0].doseAndRate[0].doseQuantity` (or a `doseRange` whose bounds share
  a unit), route from `route`, frequency from a GTS `timing.code` (`BID`, `TID`, `QD`, `AM`, …;
  other codes fall back to their display) or `timing.repeat` (`frequency` / `period` /
  `periodUnit`), PRN from `asNeededBoolean` / `asNeededCodeableConcept` or `dosage.text`;
  `dosage.text` is the fallback for the rest. `timing.repeat.when` only qualifies the rate
  (one time of day for a once-daily rate; as many times as daily administrations).
- **Unreadable, not simplified:** more than one dosage instruction (split or tapering
  regimens), `dayOfWeek`, `timeOfDay`, `frequencyMax`, unsupported rates (e.g. 2 per 8 h),
  `when` codes that disagree with the rate and a `doseRange` with mixed units are reported and
  make the attribute `unreadable` (so the pair is `unverifiable`).
- At most 100 current entries per list are reconciled per call (as for plain lists); every
  string read from the medication resources, drafts included, is scope-checked.
- The Patient's own names and identifiers are redacted from every medication text.
- A **paginated** bundle (a `link` with relation `next`, `previous` or `prev`) is rejected with
  a 422: one page would compare, and screen, partial medication lists. Send the complete
  export.
- Allergy records that cannot be named (and so cannot be screened) are reported in `notes`.

## Reference: request

`POST /medication-reconciliation` body = `reconcile_medications` arguments
(`medagent.medrec.schema.RECONCILE_INPUT_SCHEMA`). Send **either** `history` + `orders`
**or** `bundle`.

| Field | Type | Default / limit | Notes |
| --- | --- | --- | --- |
| `history` | array of entries | required with `orders`; ≤ 100; may be empty | Pre-admission medication history (BPMH). |
| `orders` | array of entries | required with `history`; ≤ 100; may be empty | Admission, transfer or discharge orders. |
| `bundle` | FHIR R4 Bundle | ≤ 5000 entries | One patient; MedicationStatement = history, MedicationRequest = orders. |
| `transition` | `admission` \| `transfer` \| `discharge` | `admission` | Labels the reconciliation. |
| `decisions` | array | ≤ 1000 | `discrepancy_id` (`dsc-` + 16 hex), `decision`, `reason`, `action`, `clinician_ref`. |
| `patient` | object | optional | `screen_medications` context: `age`, `pregnant`, `breastfeeding`, `egfr`, `hepatic_function`, `allergies` (≤ 50). |
| `patient_ref` | string | ≤ 200 | Audit linkage, and binds the discrepancy ids to this patient; hashed, never echoed. |
| `safety_screen` | boolean | `true` | Screen the proposed list. |
| `include_interactions` | boolean | `true` | Include the offline interaction rules in the screen. |

An **entry** is a string (`"metoprolol tartrate 25 mg PO BID"`, ≤ 300 chars) or an object:

| Field | Example | Notes |
| --- | --- | --- |
| `name` (required) | `"metformin 500 mg tablet"` | May include strength, form, route, frequency. |
| `dose` | `"2 tablets"`, `"1 g"`, `"10 mL"` | Amount per administration; overrides an amount in `name`. |
| `strength` | `"500 mg"`, `"250 mg/5 mL"` | Overrides a strength in `name`. |
| `route` | `"PO"`, `"by mouth"`, `"IV"` | Overrides a route in `name`. |
| `frequency` | `"BID"`, `"q8h"`, `"at bedtime"` | Overrides a frequency in `name`. |
| `form` | `"tablet"` | Dosage form. |
| `prn` | `true` | As needed. |
| `status` | `"active"` \| `"on-hold"` | `on-hold`: not taken at home / held order. |

A strength with no separate dose ("metoprolol 25 mg BID") is read as the dose per
administration (`dose.basis: "strength"`), and explanations say so when it matters.

## Reference: response

`medagent.medrec.schema.RECONCILE_OUTPUT_SCHEMA` (HTTP adds `reconciliation_id`, a server
UUID). Every response carries `disclaimer`, `coverage_note` and `network_used: false`.

| Field | Meaning |
| --- | --- |
| `status` | `incomplete` or `complete` (every discrepancy intentional or unintentional). |
| `transition`, `input_format` | As requested; `json` or `fhir`. |
| `inputs_hash`, `patient_id_hash`, `patient_ref_hash` | HMAC-SHA256 hashes (`patient_id_hash` for FHIR input). |
| `history`, `orders` | Normalised entries: `entry_id` (`H1`…, `O1`…), `text` (de-identified), `ingredient(s)`, `formulation`, `strength`, `dose` (+ `basis`), `route`, `frequency` (`label`, `per_day_min`, `per_day_max`, `timing`), `prn`, `status`, `classes`, `high_alert`, `issues`, `unreadable`. |
| `matched` | Paired entries with the attributes that changed (`[]` = continued unchanged). |
| `discrepancies` | `id`, `type`, `severity_hint`, `status`, `entries`, `ingredient`, `explanation`, `details`, `decision`. |
| `discrepancy_count`, `unresolved_count`, `counts_by_type`, `counts_by_status` | Totals. |
| `unmatched_decisions` | Decision ids that match no current discrepancy. |
| `proposed_list` | `entry_id`, `ingredient`, `basis` (why it is on the list). |
| `safety_screen` | The full `screen_medications` result, or `null`. |
| `alternative_screen` | The same screen with every undecided substitution reverted to the history medication, or `null`. |
| `finding_count`, `highest_severity`, `escalation_recommended` | Counts and severity from `safety_screen`; escalation from either screen. |
| `notes` | Excluded FHIR resources, empty history, unreadable entries, unused context. |

## Errors

| HTTP | MCP | When |
| --- | --- | --- |
| 400 | — | The body is not valid JSON (including `NaN`). |
| 413 | — | The body exceeds 8 MiB. |
| 422 | `isError: true` | Schema violation (the message names the path, never the value); `history`/`orders` and `bundle` both or neither; unpaired surrogates; inconsistent, repeated, unsupported or conflicting decisions; more than 100 current FHIR entries per list; a FHIR bundle that mixes patients, is one page of a paginated export or cannot be parsed; out-of-scope text (SAFETY.md §3.6); a result that matched prohibited prescription language (SAFETY.md §3.3). |

Error messages and logs never contain caller-supplied text.

## Worked example with real output

[`examples/medrec/admission-lists.json`](../../examples/medrec/admission-lists.json) holds a
synthetic 76-year-old's home list and admission orders. The response (excerpt, real output)
classifies 11 discrepancies, all `unresolved`:

```text
status incomplete: 11 discrepancies, 11 awaiting a decision
  [HIGH] new_medication O6: acetaminophen / oxycodone
  [HIGH] therapeutic_duplication O5+O6: acetaminophen
  [HIGH] therapeutic_substitution H4+O4: warfarin -> enoxaparin
  [MODERATE] omission H5+O7: metformin
  [MODERATE] omission H6: omeprazole
  [MODERATE] new_medication O5: acetaminophen
  [MODERATE] dose_change H1+O1: metoprolol
  [MODERATE] dose_change H2+O2: lisinopril
  [LOW] frequency_change H1+O1: metoprolol
  [LOW] formulation_change H1+O1: metoprolol
  [LOW] therapeutic_substitution H3+O3: atorvastatin -> simvastatin
```

`metoprolol tartrate 25 mg PO BID` → `Toprol XL 50 mg PO daily` is normalised to
`{"salt": "tartrate", "release": null}` vs `{"salt": "succinate", "release": "extended"}` and
yields three discrepancies; the dose change explains that the daily amount is unchanged:

```json
{
  "id": "dsc-e0a57c4171d26e8d",
  "type": "dose_change",
  "severity_hint": "MODERATE",
  "status": "unresolved",
  "entries": ["H1", "O1"],
  "ingredient": "metoprolol",
  "explanation": "The dose of metoprolol changes from 25 mg in the history (H1) to 50 mg in the orders (O1) (2x); the daily amount is unchanged at 50 mg/day (a dose read from the written strength assumes one unit per dose).",
  "details": {"history": "25 mg", "orders": "50 mg", "ratio": 2.0,
              "daily_history": "50 mg", "daily_orders": "50 mg", "basis": ["strength"]},
  "decision": null
}
```

(The id depends on `PII_HASH_SALT`, the transition and the patient; this one was produced with
`demo-only-salt` and no `patient_ref`.) The proposed list is the seven orders (metformin
`order on hold`) plus omeprazole, whose omission awaits a decision; its safety screen returns
two HIGH boxed-warning findings (oxycodone and metformin) with `escalation_recommended: true`.
Because two substitutions are undecided, `alternative_screen` screens the list with
atorvastatin and warfarin instead of simvastatin and enoxaparin (three HIGH boxed-warning
findings, warfarin included). Sending all 11 decisions back turns the status
`complete`; an `intentional` decision without a reason is rejected:

```text
{"detail":"Invalid arguments: decisions[0] is intentional and needs a documented reason."}  HTTP 422
```

The FHIR version, [`admission-bundle.json`](../../examples/medrec/admission-bundle.json),
produces the same discrepancy types and reports what it excluded:

```text
  note: excluded MedicationStatement status completed: 1
  note: excluded MedicationRequest doNotPerform true: 1
  note: excluded MedicationRequest intent proposal: 1
  note: included 1 draft MedicationRequest order(s) as proposed orders
  note: 2 undecided substitution(s): alternative_screen screens the list with the history medication(s) instead of the substitute(s).
```

There, metformin is an omission because its only order is `doNotPerform: true`, and omeprazole
because the pantoprazole request is only a `proposal`.

## Audit and privacy

- **HTTP**: one `reconciliation` row and one `discrepancy` row per discrepancy in the
  `medication_reconciliation_audit` table of the audit database (`DATABASE_URL`, next to
  `audit_log`, `cds_hooks_audit` and `trial_screening_audit`): reconciliation id, hashes
  (inputs, patient id, patient ref, clinician ref), transition, input format, counts, status,
  discrepancy id / type / severity hint / decision / action, finding count and highest
  severity. Never a medication name, dose, reason or other caller text. Writes run in a
  tracked background task and are drained on shutdown.
- **MCP**: the server's JSONL audit log (`--audit-log` / `MEDAGENT_MCP_AUDIT_LOG`) records the
  call with `inputs_hash`, `patient_ref_hash`, `patient_id_hash`, `finding_count` and
  `highest_severity`, never the arguments.
- Logs carry counts and status codes only. Responses are `Cache-Control: no-store`.
- Free text is de-identified (dates, MRNs, phone numbers, e-mail addresses, names after an
  honorific, and for FHIR the Patient's own names and identifiers) before it is echoed. Plain
  JSON lists cannot know the patient's name: do not put identifiers in medication text.

## Configuration

No new settings. Relevant existing ones: `PII_HASH_SALT` (hashes and discrepancy ids),
`DATABASE_URL` (HTTP audit table), `MEDAGENT_MCP_AUDIT_LOG` (MCP audit file). See
[CONFIGURATION.md](../../CONFIGURATION.md).

## How it fits with other medagent features

- **`screen_medications`** screens the proposed reconciled list (same checks, same finding
  shape) — reconciliation adds the comparison and the decisions.
- **`parse_fhir_bundle`** provides the FHIR conventions (single patient, status and
  doNotPerform policy, naming, de-identification) and the screening context.
- **CDS Hooks** (`order-sign` / `order-select`) screens draft orders at signing time;
  reconciliation compares the whole order set with the pre-admission history.
- **Trial pre-screening** and the **clinical calculators** are independent tools; an agent
  can chain them (e.g. CKD-EPI 2021 eGFR → `patient.egfr` for the reconciliation screen).

## Safety and limitations

- **Research use only.** Every response carries the mandatory disclaimer; nothing is
  FDA-cleared, and the proposed list is not an order set.
- **Human decisions only.** No discrepancy is resolved automatically; the reconciliation is
  `incomplete` until a clinician has decided every one, and `intentional` needs a documented
  reason (WHO High 5s, AHRQ MATCH).
- **Absence of a discrepancy is not agreement.** Matching is name- and token-based against
  curated vocabularies; an unrecognised brand or abbreviation is compared as written (and a
  brand the alias table does not know looks like a different drug). Verify the BPMH with the
  patient or caregiver and a second source.
- **Never guessed:** ambiguous abbreviations (`OD`), conflicting frequencies or routes,
  numbers without units, split or tapering regimens and unnamed FHIR medications are
  reported; a dose or frequency recorded on one side only is `unverifiable`.
- Severity hints only order the review; the safety screen inherits the coverage limits of
  `screen_medications` (an empty result is not evidence of safety).

## Limitations and roadmap

Deliberately left out of this release:

- **RxNorm / dm+d code matching** (ingredient lookup by code, brand-to-generic expansion
  beyond the curated tables) — names and the curated aliases only; codes are ignored.
- **FHIR `List`** resources (e.g. a curated "medication history" list) as the source of the
  history, and **MedicationDispense / MedicationAdministration** as extra sources.
- **Dose equivalence across agents** (e.g. statin or opioid conversion tables) — a
  substitution asks the clinician to confirm the dose is equivalent.
- **Split and tapering regimens** (several dosage instructions) and day-of-week or clock-time
  schedules are reported as unreadable, not compared.
- **Biosimilar suffixes** (`insulin glargine-yfgn`) and unlisted abbreviations are compared
  as written.
- **Stateful sessions**: decisions are re-sent with the lists (stateless, idempotent); a
  persisted reconciliation record with sign-off is a possible follow-up.
- Explicit discontinuation orders (stopped / do-not-perform) are counted in `notes` but not
  yet linked to the matching omission's explanation.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| A brand name shows up as an omission plus a new medication | The brand is not in the alias tables; use the generic name or add the alias in `medagent/medrec/vocabulary.py`. |
| `unverifiable` for every pair | One list has no doses or frequencies; complete the BPMH (dose, route, frequency) rather than deciding them away. |
| `issues: ["'OD' is ambiguous …"]` | Write `once daily` or the eye route in full (ISMP error-prone abbreviation). |
| 422 `… is not a valid action for a … discrepancy` | Use an allowed action (see the actions table); for a duplication, `adjust` and edit the orders. |
| 422 `conflicting actions … for entry O1` | Decide one coherent action per medication (e.g. not `resume` on the dose and `stop` on the frequency). |
| `issues: ["a number without a unit was ignored …"]` for `2,5 mg` | Write decimals with a point (`2.5 mg`); a comma is only read as a thousands separator (`1,000 mg`). |
| Decisions come back in `unmatched_decisions` | An involved entry changed, so its discrepancy has a new id; decide the new one. |
| Ids differ between environments | Ids are keyed by `PII_HASH_SALT`; use the same salt. |
| FHIR orders are missing | Check `notes`: status, `doNotPerform` and `intent` (`plan` / `proposal` are not orders). |
| 422 `Bundle mixes patients` | Send one patient's resources per call. |
| 422 `FHIR bundle is paginated` | Fetch every page (or use `$everything` / bulk export) and send one complete bundle. |
| `safety_screen` is `null` | `safety_screen: false`, or the proposed list is empty (see `notes`). |

## FAQ

**Why is `TID` vs `q8h` not a discrepancy?** Both are three administrations per day; only
the rate, PRN and an explicitly stated time of day are compared.

**Why is a held order an omission?** While the hold lasts the patient does not receive the
medication; the clinician documents whether that is intended.

**Can an agent decide discrepancies?** The API accepts decisions from any caller, but the
design (and SAFETY.md) requires them to come from a clinician; record who decided with
`clinician_ref`, which is audited as a hash.

**Is anything stored between calls?** No reconciliation state is kept: send the lists and the
decisions together. Only de-identified audit rows are written (HTTP).

**Does it work for discharge?** Yes — set `transition: "discharge"` and send the
pre-admission history and the discharge orders (and, if relevant, inpatient orders you want
compared as history).
