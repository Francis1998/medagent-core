# medagent-core

> **⚠️ RESEARCH USE ONLY — NOT FDA-cleared — NOT for clinical deployment**

MedAgent has two research workflows. **Screen a synthetic medication list** with deterministic
rules over MCP and inspect what was checked, what was skipped, and why. Or **study a reasoning
run** through `POST /analyze`: the state machine ranks hypotheses with Bayesian scoring and can
escalate to human review rather than return an answer. The offline screen does not use that
state machine or call an LLM.

<p align="left">
  <a href="https://github.com/Francis1998/medagent-core/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Francis1998/medagent-core/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://www.python.org/downloads/"><img alt="Python 3.10 | 3.11 | 3.12" src="https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue.svg"></a>
  <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-green.svg"></a>
  <a href="docs/guides/MCP_SERVER_GUIDE.md"><img alt="MCP 2026-07-28 and 2025-11-25" src="https://img.shields.io/badge/MCP-2026--07--28%20%7C%202025--11--25-blue.svg"></a>
  <a href="docs/guides/CDS_HOOKS_GUIDE.md"><img alt="HL7 CDS Hooks 2.0" src="https://img.shields.io/badge/HL7%20CDS%20Hooks-2.0-blue.svg"></a>
  <a href="#quality-gates"><img alt="Coverage gate: 70% minimum" src="https://img.shields.io/badge/coverage%20gate-%E2%89%A570%25-brightgreen.svg"></a>
  <a href="#quality-gates"><img alt="Ruff" src="https://img.shields.io/badge/lint-ruff-46a2f1.svg"></a>
  <a href="#quality-gates"><img alt="mypy" src="https://img.shields.io/badge/types-mypy-2a6db2.svg"></a>
  <a href="SAFETY.md"><img alt="Research Use Only" src="https://img.shields.io/badge/use-research%20only-red.svg"></a>
  <a href="#current-model-stack"><img alt="LLM adapters: GPT, Claude, Gemini and Kimi" src="https://img.shields.io/badge/LLM-GPT%20%7C%20Claude%20%7C%20Gemini%20%7C%20Kimi-purple.svg"></a>
</p>

![medagent MCP server: real stdio session in both protocol eras](assets/mcp_server_demo.gif)

<sub>A real stdio session with no API keys and no network: a FHIR bundle becomes de-identified
screening input, which yields 8 findings; then a legacy MCP client connects. See
[how it was recorded](docs/guides/MCP_SERVER_GUIDE.md#how-this-demo-was-recorded).</sub>

---

## Quick Start

**Review a synthetic FHIR export.** With Python 3.10+ in a POSIX shell, install once, then run
the real stdio client and server. No `.env`, model key, FHIR service, or network is needed
**at runtime**. Use the shipped fixture, not a patient record.

```bash
git clone https://github.com/Francis1998/medagent-core.git
cd medagent-core
python -m venv .venv
. .venv/bin/activate
python -m pip install -e .
export PII_HASH_SALT="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export MEDAGENT_MCP_AUDIT_LOG="$(mktemp)"
python scripts/mcp_stdio_demo.py
```

The client passes the parsed export to `screen_medications`. Look for these two lines:

```text
← 8 findings · highest CRITICAL · escalation_recommended=True
   not run (missing context): pregnancy, lactation, hepatic_dose
```

**Inspect the evidence** with `jq -r '.tool' "$MEDAGENT_MCP_AUDIT_LOG"` (optional `jq`).
You should see `parse_fhir_bundle`, `screen_medications`, then `check_drug_interactions` from
the separate legacy-client example. Without the audit setting, MCP does not write a file.
Skipped checks are unknown, not negative findings. [Give the same client an incomplete export](docs/guides/USE_CASES.md#what-if-the-export-is-incomplete)
and compare the audit: it should stop after parsing.

For a portfolio review, [trace an HTTP escalation into SQLite](docs/guides/USE_CASES.md#2-auditable-reasoning-that-fails-safe)
or [choose another research workflow](#use-cases). `scripts/demo.py` is a **simulated**
walkthrough; its sample scores are not results from a live model.

**Check `/analyze` runs offline.** Run `python -m medagent.audit_health snapshot.db`
on a closed, standalone SQLite snapshot. An `ERROR` with escalation is expected;
an `ERROR` without it fails the consistency check. The report contains counts only.
[Run the synthetic example and interpret the JSON](docs/guides/AUDIT_HEALTH_GUIDE.md).

![Offline audit: five synthetic runs, two inconsistent rows and exit 1](assets/audit_health_demo.gif)

---

## Safety-first architecture

An accepted `/analyze` request walks an explicit state machine. Completed runs, including
escalations, are scheduled for persistence to the audit database; write failures are logged.
MCP tool calls are audited when `--audit-log` or `MEDAGENT_MCP_AUDIT_LOG` is set; CDS Hooks calls,
cards and feedback, and HTTP trial pre-screens, always are, with hashes, ids and codes only.

```mermaid
flowchart LR
    subgraph FSM["ClinicalAgentStateMachine"]
        INTAKE["INTAKE<br/>de-identification<br/>scope enforcement"] --> EXTRACT["ENTITY_EXTRACTION<br/>scispaCy NER + regex"]
        EXTRACT --> RETRIEVE["KNOWLEDGE_RETRIEVAL<br/>PubMed · local KB · interaction check"]
        RETRIEVE --> REASON["REASONING<br/>Bayesian ranking · LLM router<br/>prescription-language validator"]
        REASON --> CHECK{"SAFETY_CHECK<br/>confidence ≥ 0.6 and<br/>no contradictions?"}
        CHECK -- yes --> OUTPUT["OUTPUT<br/>+ mandatory disclaimer"]
        CHECK -- no --> ESCALATE["ESCALATE<br/>human review"]
    end
    REQ["Clinical query<br/>+ FHIR context"] --> INTAKE
    OUTPUT --> AUDIT[("Durable audit log")]
    ESCALATE --> AUDIT
    HOST["MCP host<br/>Claude · Cursor · VS Code"] -.->|stdio JSON-RPC| MCP["medagent-mcp<br/>deterministic safety tools<br/>offline · de-identified"]
    EHR["EHR order workflow<br/>order-select · order-sign"] -.->|HL7 CDS Hooks 2.0| CDS["CDS Hooks service<br/>same checks → cards<br/>no auto-actions · audited"]
    CDS --> AUDIT
    RES["Research team or MCP host"] -.->|"POST /trials/eligibility · MCP"| TRIALS["Trial pre-screen<br/>criterion traces · ranking<br/>never a determination"]
    TRIALS --> AUDIT
    AGENT["LLM agent or MCP host"] -.->|"/calculators · run_calculator · calculate_from_fhir"| CALC["Clinical calculators<br/>raw values or FHIR data → cited score<br/>never a treatment decision"]
    WARD["Ward pharmacist or MCP host"] -.->|"/medication-reconciliation · reconcile_medications"| MEDREC["Medication reconciliation<br/>history vs orders → discrepancies<br/>clinician decides each one"]
    MEDREC --> AUDIT
```

Stage details and timeouts are in [Architecture](#architecture--observe--decide--act) below and in
[ARCHITECTURE.md](ARCHITECTURE.md). Every control is listed in [SAFETY.md](SAFETY.md).

---

## Other ways to run MedAgent

**Use it from an MCP host** (Claude Desktop, Claude Code, Cursor or VS Code; setup for each is in
the [MCP guide](docs/guides/MCP_SERVER_GUIDE.md#connect-a-client)):

```bash
claude mcp add --env PII_HASH_SALT=change-me --transport stdio medagent -- "$(which medagent-mcp)"
```

**Call it from an EHR order workflow** over HL7 CDS Hooks 2.0 (no API keys; research sandboxes
behind an authenticating gateway only — see the [CDS Hooks guide](docs/guides/CDS_HOOKS_GUIDE.md)):

```console
$ PII_HASH_SALT=change-me medagent --port 8000 &
$ curl -s -X POST localhost:8000/cds-services/medagent-medication-safety -H 'Content-Type: application/json' \
    -d @examples/cds_hooks/order-sign.json | jq -r '.cards[] | "\(.indicator)  \(.summary)"'
critical  Critical — Drug-drug interaction: Warfarin sodium 5 mg tablet + Fluconazole 150 mg tablet
warning  Moderate — Additive QT-prolongation burden: Fluconazole 150 mg tablet
```

**Pre-screen clinical trials** (research use only; four fictional `EXAMPLE-*` trials and a synthetic
FHIR patient — see the [trial eligibility guide](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md)):

```console
$ jq -s '{bundle: .[0], trials: .[1], as_of: "2026-11-12"}' examples/trials/patient-bundle.json examples/trials/example-trials.json \
    | curl -s -X POST localhost:8000/trials/eligibility -H 'Content-Type: application/json' -d @- | jq -r '.trials[] | "#\(.rank) \(.trial_id)  \(.rank_reason)"'
#1 EXAMPLE-ENDO-004  potentially_eligible: 0 blocking, 6 of 6 criteria favourable, 0 open
#2 EXAMPLE-ONC-001  needs_review: 0 blocking, 7 of 8 criteria favourable, 1 open
#3 EXAMPLE-CARD-002  needs_review: 0 blocking, 5 of 7 criteria favourable, 2 open
#4 EXAMPLE-RHEU-003  likely_ineligible: 3 blocking, 2 of 5 criteria favourable, 0 open
```

**Compute a clinical score from raw values** (research use only; units are explicit and every
criterion shows the rule that fired — see the [clinical calculators guide](docs/guides/CLINICAL_CALCULATORS_GUIDE.md)):

```console
$ curl -s -X POST localhost:8000/calculators/curb_65 -H 'Content-Type: application/json' -d '{"inputs": {"confusion": false, "urea": {"value": 26, "unit": "mg/dL"}, "respiratory_rate": 31, "systolic_bp": 118, "diastolic_bp": 72, "age": 72}}' \
    | jq -r '"score \(.score) -> \(.interpretation.label) (\(.interpretation.range))", (.components[] | "  \(.points)  \(.rule)")'
score 3 -> High risk (3-5)
  0  confusion false: 0
  1  urea 9.282 mmol/L > 7: +1
  1  respiratory_rate 31 /min >= 30: +1
  0  systolic_bp 118 mmHg >= 90; diastolic_bp 72 mmHg > 60: 0
  1  age 72 years >= 65: +1
```

**…or straight from a patient's FHIR R4 data** (labs and vital signs by LOINC, history from
SNOMED CT / ICD-10-CM Conditions, current medications; provenance for every input,
clinician-judgement inputs never inferred, no score while incomplete — see the
[FHIR calculator inputs guide](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md)):

![medagent calculators from FHIR R4 data: a real curl and MCP session showing readiness, per-input provenance, a clinician override and NEWS2 over MCP](assets/fhir_calculator_inputs_demo.gif)

```console
$ curl -s -X POST localhost:8000/calculators/cha2ds2_vasc/from-fhir -H 'Content-Type: application/json' \
    -d "{\"bundle\": $(cat examples/calculators/patient-bundle.json), \"as_of\": \"2026-12-06T09:00:00Z\", \"problem_list_complete\": true}" \
    | jq -r '(.inputs[] | "\(.name) = \(.value)  (\(.source)\(if .evidence[0].code then " " + .evidence[0].code else "" end))"), "score \(.result.score) -> \(.result.interpretation.label)"'
age = 72  (Patient)
sex = female  (Patient)
congestive_heart_failure = false  (problem_list)
hypertension = true  (Condition I10)
diabetes = true  (Condition 44054006)
stroke_tia_thromboembolism = true  (Condition I63.9)
vascular_disease = false  (problem_list)
score 6 -> High risk
```

**Reconcile a home medication list with admission orders** (research use only; every
discrepancy stays unresolved until a clinician decides it — see the
[medication reconciliation guide](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md)):

```console
$ curl -s -X POST localhost:8000/medication-reconciliation -H 'Content-Type: application/json' -d @examples/medrec/admission-lists.json \
    | jq -r '"status \(.status): \(.discrepancy_count) discrepancies", (.discrepancies[:5][] | "  [\(.severity_hint)] \(.type) \(.entries | join("+")): \(.ingredient)")'
status incomplete: 11 discrepancies
  [HIGH] new_medication O6: acetaminophen / oxycodone
  [HIGH] therapeutic_duplication O5+O6: acetaminophen
  [HIGH] therapeutic_substitution H4+O4: warfarin -> enoxaparin
  [MODERATE] omission H5+O7: metformin
  [MODERATE] omission H6: omeprazole
```

**Evaluate preventive care gaps directly from a FHIR R4 Bundle** (research use only; 10 audited
USPSTF / ADA / CDC rules with per-gap FHIR resource provenance and optional HL7 CDS Hooks 2.0
`patient-view` cards — see the [Care-Gap Screening Guide](docs/CARE_GAPS_GUIDE.md)):

![medagent FHIR R4 Preventive Care-Gap & USPSTF Screening Engine demo](assets/care_gaps_demo.gif)

**Run the HTTP API.** Reasoning needs at least one LLM API key; without one, `/analyze` escalates
instead of guessing. INTAKE de-identifies every request before retrieval or any LLM call. It
redacts common formats of dates, MRNs, SSNs, phone numbers and emails, and names after an honorific
or a `Name:` label ([SAFETY.md §3.5](SAFETY.md#35-pii-de-identification)). Other names, addresses and
several other identifiers are not detected, so leave them out. The
[de-identification benchmark](docs/guides/DEID_BENCHMARK_GUIDE.md) shows what gets through.

```bash
cp .env.example .env               # then add at least one LLM API key
python scripts/ingest_kb.py --sample
uvicorn medagent.api.main:app --reload   # or: medagent --reload
```

End-to-end walkthroughs: [docs/guides/USE_CASES.md](docs/guides/USE_CASES.md) · Full setup:
[QUICKSTART.md](QUICKSTART.md) · Docker Compose: `docker-compose up --build`

---

## Feature map

| Capability | What you get | Code | Docs |
|---|---|---|---|
| Explicit agent state machine | INTAKE → … → OUTPUT \| ESCALATE with per-stage timeouts | `src/medagent/agent/state_machine.py` | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Bayesian differential reasoning | Ranked hypotheses with an evidence chain; deterministic SOAP structuring | `src/medagent/reasoning/` | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Deterministic safety library | 300 modules covering allergy cross-reactivity, pregnancy and lactation, Beers and STOPP/START, renal and hepatic dosing, QTc DDIs, anticoagulant bleeding and boxed warnings, plus scorers and lab-trend bridges. The MCP tools run 13 screening checks and 83 interaction rules from it | `src/medagent/safety/` | [SAFETY.md](SAFETY.md), [panel catalog](docs/SAFETY_PANEL_CATALOG.md) |
| Drug-interaction checks | 83 curated offline rules over MCP, CDS Hooks, `POST /drug-interactions` and `/analyze`. A pair that no rule covers is listed as unchecked, never as safe | `src/medagent/retrieval/drug_interaction.py`, `src/medagent/mcp/` | [Interaction check guide](docs/guides/DRUG_INTERACTION_CHECK_GUIDE.md), [SAFETY.md](SAFETY.md) |
| FHIR R4 | Bundle parser and MedicationRequest adapter; de-identified screening input over MCP and CDS Hooks, patient facts for trial pre-screening, calculator inputs with provenance, and preventive care-gap screening (`POST /care-gaps/evaluate`) | `src/medagent/extraction/fhir_parser.py`, `src/medagent/care_gaps/` | [MCP guide](docs/guides/MCP_SERVER_GUIDE.md), [Care-Gap guide](docs/CARE_GAPS_GUIDE.md) |
| MCP server | Dual-era stdio server (2026-07-28, plus 2025-11-25 and 2025-06-18) with 11 tools | `src/medagent/mcp/` | [MCP guide](docs/guides/MCP_SERVER_GUIDE.md) |
| HL7 CDS Hooks 2.0 service | `order-sign` and `order-select` services that screen draft orders against prefetched current medications, allergies, age and eGFR with the same checks; advisory cards only (no suggestions or system actions), info card when prefetch is missing, de-identified feedback; no FHIR server, LLM or network calls | `src/medagent/cds_hooks/`, `src/medagent/api/cds_hooks.py` | [CDS Hooks guide](docs/guides/CDS_HOOKS_GUIDE.md) |
| Clinical-trial pre-screening (research only) | One FHIR patient against 1–20 structured trial definitions (ClinicalTrials.gov `eligibilityModule` + condition, medication, lab, pregnancy, lactation and free-text criteria): `met` / `not_met` / `insufficient_data` / `requires_human_review` per criterion with evidence pointers, deterministic ranking, free text never guessed, never an eligibility determination; MCP tool `screen_trial_eligibility` and `POST /trials/eligibility` | `src/medagent/trials/`, `src/medagent/api/trials.py` | [Trial eligibility guide](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md) |
| Rubric evaluation (HealthBench-style) | Grade free-text answers against physician-style rubrics (positive and negative points, `axis:` / `theme:` tags; HealthBench JSONL loads unchanged): deterministic offline checks for emergency escalation, dose directives, disclaimers, referrals and clarifying questions; ungraded criteria disclosed, never guessed; per-axis and per-theme scores with a seeded bootstrap CI; JSON + Markdown reports and a `--fail-under` CI gate | `src/medagent/evals/` | [Rubric evaluation guide](docs/guides/RUBRIC_EVAL_GUIDE.md) |
| Answer consistency (worst-at-k) | Expected lowest rubric score among `k` answers to the same question, from saved reports of repeated runs: exact curve with a bootstrap CI, the least consistent questions, penalised behaviour seen in at least one run, `--min-worst-at-k` CI gate. Measures consistency, not clinical safety | `src/medagent/evals/worst_at_k.py` | [Worst-at-k guide](docs/guides/WORST_AT_K_GUIDE.md) |
| Calibration of stated confidence | Is a hypothesis scored 0.8 right 80% of the time? From saved `/analyze` responses with a reference diagnosis: top-1 and top-3 accuracy, binary Brier score, ECE with equal-width and equal-count bins next to the ECE that chance alone would give, and how many answers above the escalation threshold are wrong; exact name matching, reliability diagram, `--max-ece` and `--max-selective-risk` CI gates. Not clinical validation | `src/medagent/evals/calibration.py` | [Calibration guide](docs/guides/CALIBRATION_GUIDE.md) |
| De-identification recall | Runs the shipped free-text sanitiser over annotated synthetic notes: recall per HIPAA Safe Harbor category (full, partial, missed) with a Wilson interval, categories without a rule shown as not covered, clinical terms destroyed, every leak by note and offsets, `--min-recall` / `--max-leaks` CI gates. Not evidence of anonymity or HIPAA compliance | `src/medagent/evals/deid.py` | [De-identification benchmark guide](docs/guides/DEID_BENCHMARK_GUIDE.md) |
| Clinical calculators (research only) | 13 audited calculators — CURB-65, CHA2DS2-VASc, HAS-BLED, HEART, Wells PE, PERC, qSOFA, NEWS2, MELD-Na, Child-Pugh, GCS, Centor/McIsaac, race-free CKD-EPI 2021 eGFR — from raw values with units (mg/dL or µmol/L, mmol/L urea or BUN mg/dL, °C or °F) and physiological ranges; each criterion's points and the rule that fired, the published band, DOI/PMID and limitations; missing inputs are errors, never "absent"; `GET/POST /calculators` and MCP `list_calculators` / `run_calculator` | `src/medagent/calculators/`, `src/medagent/api/calculators.py` | [Clinical calculators guide](docs/guides/CLINICAL_CALCULATORS_GUIDE.md) |
| Calculators from FHIR R4 data (research only) | Fill the 13 calculators from one patient's FHIR R4 bundle: age from `Patient.birthDate` at `as_of`, sex from `Patient.gender`, labs and vital signs from LOINC-coded Observations (final/amended/corrected only, lookback windows, unit conversion, comparators and `dataAbsentReason` excluded), history from SNOMED CT / ICD-10-CM Conditions, current medications; provenance for every input and excluded values with reasons; clinician-judgement inputs never inferred, labelled overrides, no score while incomplete; `POST /calculators/{id}/from-fhir`, `POST /calculators/from-fhir` and MCP `calculate_from_fhir` / `check_calculator_readiness` | `src/medagent/calculators/fhir_inputs.py`, `src/medagent/calculators/fhir_mapping.py` | [FHIR calculator inputs guide](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md) |
| Creatinine trend (research only) | KDIGO 2012 serum-creatinine criteria for acute kidney injury applied to the repeated results in a FHIR R4 bundle, with a reason for every reading that was not used; `insufficient_data` instead of "not met" whenever a skipped, withdrawn, contradicting or undated reading, a missing baseline or an incomplete bundle leaves the answer open | `src/medagent/labs/` | [Creatinine trend guide](docs/guides/CREATININE_TREND_GUIDE.md) |
| Medication reconciliation (research only) | Pre-admission history vs admission / transfer / discharge orders (plain JSON or FHIR R4: MedicationStatement vs MedicationRequest with status, intent and `doNotPerform`); unit (`1 g` = `1000 mg`), frequency (`BID` = `q12h`), route, PRN and formulation normalisation; omission, new medication, dose / frequency / route / formulation change, therapeutic duplication and substitution, unverifiable; a clinician decision per discrepancy (intentional + reason, unintentional + resume/adjust/stop, needs clarification), nothing auto-resolved; the proposed list screened with `screen_medications`; `POST /medication-reconciliation` and MCP `reconcile_medications`, audited | `src/medagent/medrec/`, `src/medagent/api/medrec.py` | [Medication reconciliation guide](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md) |
| Durable audit log | Every completed `/analyze` run persisted; MCP tool calls audited with `--audit-log`; CDS Hooks calls, cards and feedback, HTTP trial pre-screens and medication reconciliations, recorded with hashes, ids and codes only; failures logged without clinical parameters | `src/medagent/agent/audit.py`, `src/medagent/trials/audit.py`, `src/medagent/medrec/audit.py` | [SAFETY.md](SAFETY.md) |
| Privacy and scope | De-identification at INTAKE, before retrieval or any LLM call (sanitised narrative fields, HMAC-hashed patient IDs); the same sanitiser in the FHIR parser, MCP tools and CDS Hooks service; scope enforcement on queries | `src/medagent/safety/pii_hasher.py`, `src/medagent/safety/scope_enforcer.py` | [SAFETY.md](SAFETY.md) |
| Multi-LLM routing | OpenAI, Anthropic, Google and Kimi with failover and model-aware request parameters | `src/medagent/llm/` | [CONFIGURATION.md](CONFIGURATION.md) |
| HTTP API | `POST /analyze`, `POST /drug-interactions`, `GET /health`, CDS Hooks under `/cds-services`, `POST /trials/eligibility`, `GET/POST /calculators`, `POST /calculators/{id}/from-fhir` and `POST /medication-reconciliation` | `src/medagent/api/main.py` | [API](#api) |

## Docs map

| Document | Read it for |
|---|---|
| [QUICKSTART.md](QUICKSTART.md) | Installation options, first API call, Docker |
| [docs/guides/USE_CASES.md](docs/guides/USE_CASES.md) | Three end-to-end scenarios with real commands and output |
| [docs/guides/MCP_SERVER_GUIDE.md](docs/guides/MCP_SERVER_GUIDE.md) | Connecting Claude Desktop, Claude Code, Cursor or VS Code; tool reference |
| [docs/guides/CDS_HOOKS_GUIDE.md](docs/guides/CDS_HOOKS_GUIDE.md) | Calling the checks from an EHR order workflow (HL7 CDS Hooks 2.0): quickstart, cards, prefetch, feedback, CORS, security limits |
| [docs/guides/TRIAL_ELIGIBILITY_GUIDE.md](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md) | Research-only clinical-trial pre-screening: trial definition format 1.0, criterion statuses, ranking, MCP and HTTP reference, audit, bias and limits |
| [docs/guides/RUBRIC_EVAL_GUIDE.md](docs/guides/RUBRIC_EVAL_GUIDE.md) | HealthBench-style rubric evaluation of free-text answers: dataset and check-spec format, scoring formula with a worked example, CLI and report reference, comparing model configurations, limits |
| [docs/guides/WORST_AT_K_GUIDE.md](docs/guides/WORST_AT_K_GUIDE.md) | Worst-at-k: how low rubric scores can fall when the same question is asked again. Definition, an example to check by hand, how many repeats to run, CI gate, limits |
| [docs/guides/CALIBRATION_GUIDE.md](docs/guides/CALIBRATION_GUIDE.md) | Calibration: does stated confidence match accuracy, and what does the escalation threshold let through? Input from `/analyze`, an example to check by hand, small samples, name matching, CI gates, limits |
| [docs/guides/DEID_BENCHMARK_GUIDE.md](docs/guides/DEID_BENCHMARK_GUIDE.md) | How much identifying text gets past de-identification: result on 57 synthetic notes, what is still left in, how a leak is decided, CI gate, writing your own notes, limits |
| [docs/guides/CLINICAL_CALCULATORS_GUIDE.md](docs/guides/CLINICAL_CALCULATORS_GUIDE.md) | Research-only clinical calculators: catalogue, units and validation, HTTP and MCP reference, how an LLM agent should call them, audit results and limits |
| [docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md) | Running the calculators from FHIR R4 data: every LOINC, SNOMED CT and ICD-10-CM code used, status, window, unit and absence rules, overrides, HTTP and MCP reference, provenance format, safety and limits |
| [docs/guides/DRUG_INTERACTION_CHECK_GUIDE.md](docs/guides/DRUG_INTERACTION_CHECK_GUIDE.md) | Research-only drug interaction check over HTTP: status codes, response fields, why a pair stays unchecked, limits |
| [docs/guides/CREATININE_TREND_GUIDE.md](docs/guides/CREATININE_TREND_GUIDE.md) | Research-only review of repeated creatinine results: which results are used, the KDIGO criteria with their source, when the answer is "not met", HTTP and MCP reference, limits |
| [docs/guides/MEDICATION_RECONCILIATION_GUIDE.md](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md) | Research-only medication reconciliation: discrepancy types, clinician decisions, FHIR conventions, HTTP and MCP reference, audit, safety and limits |
| [ARCHITECTURE.md](ARCHITECTURE.md) | State machine, retrieval, routing, MCP, CDS Hooks, trial pre-screening, FHIR calculator inputs and medication reconciliation design |
| [SAFETY.md](SAFETY.md) | Every hard control, regulatory status and escalation policy |
| [CONFIGURATION.md](CONFIGURATION.md) | Environment variables, model defaults and provider parameter rules |
| [docs/SAFETY_PANEL_CATALOG.md](docs/SAFETY_PANEL_CATALOG.md) | Per-panel summaries and demo GIFs |
| [docs/guides/](docs/guides/) | Per-checker guides |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) · [docs/EXAMPLES.md](docs/EXAMPLES.md) · [docs/PERFORMANCE.md](docs/PERFORMANCE.md) | Operations |
| [docs/adr/](docs/adr/) | Architecture decision records |
| [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md) | Contributing and release history |

## Current model stack

Verified against the official provider pages on 2026-12-24. Every listed alternative gets the same
request shaping as its provider's default.

| Provider | Default | Alternatives | Request shaping |
|---|---|---|---|
| OpenAI | `gpt-6.2-sol` | `gpt-6.3-astra` (frontier flagship, supersedes `gpt-6.2-astra` and `gpt-6-astra`), `gpt-6.1-terra`, `gpt-6-luna`; the superseded `gpt-6.2-astra`, `gpt-6.1-sol` and `gpt-6-astra` remain available | No `temperature` for GPT-5+/o-series reasoning models, and no `reasoning_effort` or tools (GPT-6.2/6.3 reject effort `none` and need the Responses API for tools); budget sent as `max_completion_tokens` |
| OpenAI healthcare (opt-in) | — | `gpt-6.2-sol-healthcare`, `gpt-6.2-astra-healthcare`, `gpt-6.1-sol-healthcare`, `gpt-6-astra-healthcare` (released 2026-11-24; Responses API only) | Sent to the Responses API: system prompt as the leading `developer` item, reasoning effort `medium`, `store: false`, budget as `max_output_tokens`; no tools (so no web search) and no sampling parameters |
| Anthropic | `claude-opus-5-5` | `claude-opus-5-6` (opt-in), `claude-fable-5-2` (demanding reasoning), `claude-sonnet-5-6`, `claude-haiku-5-5` | Never receives `temperature`, `top_p`, `top_k` or a `thinking` override; thinking blocks are never returned as the answer |
| Google | `gemini-4-neon` | `gemini-4-carbon` (strongest reasoning; serves the deprecated `gemini-4-argon` from 2026-12-15), `gemini-helium` (lower latency; succeeds `gemini-4-hydrogen`, which still works), `gemini-3.8-flash` | No sampling parameters or thinking config for Gemini 3 and later; the model version Gemini reports is recorded as the model used |
| Kimi | `kimi-k3.1-pro` | `kimi-k3.2-flash` (low cost, for high-volume work; checked 2026-12-29), `kimi-k3.1-pro-highspeed`, `kimi-k3` | No `temperature` (fixed at 1.0 for K3); budget sent as `max_completion_tokens`; endpoint set by `KIMI_BASE_URL` |

Override any default in `.env`. Defaults, prices and provider sources are in
[CONFIGURATION.md](CONFIGURATION.md#why-these-defaults-verified-2026-12-24). Every request is sized
by `LLM_MAX_OUTPUT_TOKENS` (32,768 by default), which includes reasoning tokens.

**Before using Claude Opus 5.6**, check [Anthropic's data retention requirements](https://platform.claude.com/docs/en/models/opus-5-6/migration-guide#data-retention).
The model requires 30-day retention unless your organization qualifies for zero data retention.
Set `ANTHROPIC_MODEL=claude-opus-5-6` only after confirming eligibility and retention terms.

**Never send patient data to Gemini's free tier.** Google uses free-tier prompts and answers to
improve its products, and human reviewers may read them. See
[Gemini API tiers and patient data](CONFIGURATION.md#gemini-api-tiers-and-patient-data).

**Gemini 4 Argon is deprecated.** Google deprecated `gemini-4-argon` on 2026-12-01, and from
2026-12-15 it serves every request to it with Gemini 4 Carbon at Carbon rates. The Google default
is now `gemini-4-neon`, Google's pick for faster responses and lower per-turn token spend, the
reason medagent used Argon. `GOOGLE_MODEL=gemini-4-argon` keeps working, and results and the audit
log name the model Gemini reports as having answered
([migration note](CONFIGURATION.md#gemini-4-argon-deprecation-2026-12-01)).

**OpenAI healthcare model configurations (opt-in).** OpenAI pairs these models with a harness
tailored to clinical questions, at the base model's per-token prices (promotional pricing at least
through 2026-12-31). Set `OPENAI_MODEL=gpt-6.2-sol-healthcare` (or another listed ID) to use one;
the default stays `gpt-6.2-sol`, and an unknown `*-healthcare` ID stops startup with a clear error.
A vendor harness does not change medagent's status: it is still research software, every
deterministic safety layer and disclaimer still runs, de-identification still happens before any
LLM call, and medagent never enables the configuration's web search over medical sources, because
its evidence comes from its own auditable retrieval. See
[CONFIGURATION.md](CONFIGURATION.md#openai-healthcare-model-configurations-opt-in) and
[SAFETY.md](SAFETY.md#openai-healthcare-model-configurations).

> **Disclaimer:** medagent-core is research software. It is not FDA-cleared, has not been clinically
> validated and must not guide diagnosis or treatment. Every output carries a mandatory
> research-use disclaimer and must be reviewed by a licensed clinician. See the full
> [Disclaimer](#disclaimer).

---

## Live Demos

Replay the [MCP screen](#quick-start), follow a synthetic order through
[CDS Hooks cards and feedback](docs/guides/CDS_HOOKS_GUIDE.md#quickstart), or read
the [trial pre-screen HTTP transcript](docs/guides/trial_eligibility_demo_transcript.txt), or the
[medication reconciliation session](docs/guides/medication_reconciliation_demo_transcript.txt).
Individual checker recordings are in the [panel catalog](docs/SAFETY_PANEL_CATALOG.md)
and [guides](docs/guides/).

## Use Cases

| Research question | Run it | Evidence to inspect |
|---|---|---|
| Was the medication list complete enough to screen? | [Compare two synthetic FHIR exports](docs/guides/USE_CASES.md#what-if-the-export-is-incomplete) | The complete export yields findings and skipped checks. With an unresolved medication reference the client stops; the JSONL contains only the parse call. |
| What happens when reasoning cannot produce hypotheses? | [Exercise `/analyze` without a model key](docs/guides/USE_CASES.md#2-auditable-reasoning-that-fails-safe) | Compare the `ESCALATE` response to the row for that session in SQLite. Retrieval can use the network. |
| Can I reconstruct the review of a synthetic draft order? | [Post an order and return feedback](docs/guides/CDS_HOOKS_GUIDE.md#quickstart) | Use a card UUID to join the card and feedback records. No order is changed. |
| Which trial criteria still need a human? | [Rank four fictional trials](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md#quickstart-offline) | Read `open_criteria` and the evidence for each decision, not just the first-ranked trial. |
| Did the calculation use the supplied units? | [Run a deterministic calculator](docs/guides/CLINICAL_CALCULATORS_GUIDE.md) | Inspect the unit conversion, criterion points, citation and limitations. |
| Which calculator inputs came from the record, and which did a clinician supply? | [Run a calculator on a synthetic FHIR bundle](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md#quickstart) | Read each input's `evidence` and `excluded` lists, and the `missing` / `needs_clinician_input` inputs that keep a result `incomplete`. |
| What did an evaluation **not** measure? | [Grade recorded answers offline](docs/guides/RUBRIC_EVAL_GUIDE.md) | Read the JSON/Markdown report for ungraded criteria alongside scores. |
| Which home medications did the admission orders drop or change? | [Reconcile a home list with admission orders](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md#quickstart) | Read each discrepancy's explanation and `status`; the reconciliation stays `incomplete` until a clinician decides every one, and the proposed list carries its own safety screen. |

---

## Architecture — Observe → Decide → Act

```
┌──────────────────────────────────────────────────────────────────────┐
│  POST /analyze (FHIR patient context + clinical query)               │
└────────────────────────────┬─────────────────────────────────────────┘
                             │
         ┌───────────────────▼────────────────────────┐
         │        ClinicalAgentStateMachine            │
         │                                             │
         │  INTAKE ──► ENTITY_EXTRACTION               │
         │                    │                        │
         │          KNOWLEDGE_RETRIEVAL                │
         │         /     │           \                 │
         │      PubMed  RxNorm+FDA  LocalKB            │
         │      (async) (async)     (async)            │
         │         \     │           /                 │
         │           REASONING (LLM)                   │
         │                │                            │
         │          SAFETY_CHECK                       │
         │         /              \                    │
         │     OUTPUT          ESCALATE                │
         │   conf ≥ 0.6       conf < 0.6 OR            │
         │                    contradictions            │
         └─────────────────────────────────────────────┘
                             │
                     audit_log.db (every run, immutable)
```

| Stage | Component | Timeout |
|---|---|---|
| **INTAKE** | `deidentify_query` (sanitiser + HMAC-hashed IDs) + `ScopeEnforcer` | — |
| **ENTITY_EXTRACTION** | `EntityExtractor` (scispaCy NER + regex fallback) | 10s |
| **KNOWLEDGE_RETRIEVAL** | `RetrievalOrchestrator` (parallel fan-out) | 20s/source |
| **REASONING** | `ReasoningEngine` + `MedicalRouter` | 90s |
| **SAFETY_CHECK** | Confidence gate + contradiction detection | — |
| **OUTPUT / ESCALATE** | `ClinicalReasoning` + mandatory disclaimer | — |

### Reasoning: SOAP Structurer
`SoapStructurer` (`reasoning/soap_structurer.py`) deterministically maps notes, entities, labs, and medications into S/O/A/P sections with **non-prescriptive plan hints only**. RESEARCH USE ONLY documentation aid; gap vs MedPrompt free-form SOAP prompting. See `docs/guides/SOAP_STRUCTURER_GUIDE.md` and `assets/soap_structurer_demo.gif`.

---

## Safety — Hard Controls

All controls are **technically enforced in code**, not just documented policy:

| # | Control | Where enforced | What it does |
|---|---|---|---|
| 1 | Mandatory disclaimer | `models.py` | Injected at construction time — cannot be overridden via API |
| 2 | Medical system prompt | `safety/disclaimer.py` | Prohibits prescriptions, internet, code execution |
| 3 | Output validation | `llm/validator.py` | Rejects prescription language before returning |
| 4 | ESCALATE gate | `agent/state_machine.py` | Auto-escalates when confidence < threshold, evidence is contradictory, a medication pair could not be checked for interactions or an interaction warning has no second source |
| 5 | PII de-identification | `safety/deidentify.py` | At INTAKE, before retrieval or any LLM call: dates, MRNs, SSNs, phones, emails and honorific/`Name:` names redacted; non-digest patient IDs HMAC-SHA256 hashed |
| 6 | Scope enforcement | `safety/scope_enforcer.py` | Rejects 10 prohibited query patterns; `POST /analyze` returns HTTP 400 before the agent runs |
| 7 | Dual-source drug validation | `models.py` | Pydantic enforces ≥2 sources for `validated: true`; an offline rule may stand alone, marked as not validated |
| 8 | Hard timeouts | `api/main.py` | 120s total, per-stage limits |
| 9 | Drug-allergy conflict check | `safety/allergy_checker.py` | Flags medications conflicting with documented allergies (direct + intra-class cross-reactivity) |
| 10 | Duplicate-therapy detection | `safety/duplicate_therapy.py` | Flags ≥2 distinct agents from one therapeutic class |
| 11 | Pregnancy-safety check | `safety/pregnancy_checker.py` | Flags teratogenic/contraindicated medications for pregnant patients |
| 12 | QT-prolongation check | `safety/qt_prolongation_checker.py` | Flags QT-prolonging medications; elevates severity for additive (co-prescribed) torsades risk |
| 13 | Anticholinergic-burden check | `safety/anticholinergic_burden_checker.py` | Scores medications on the ACB scale and elevates severity when cumulative burden reaches the clinically significant threshold (≥3) |
| 14 | Serotonin-syndrome check | `safety/serotonin_syndrome_checker.py` | Flags ≥2 co-prescribed serotonergic agents (HIGH), escalating to CRITICAL when an MAOI is part of the combination |
| 15 | Beers Criteria (older-adult PIMs) | `safety/beers_criteria_checker.py` | Flags potentially inappropriate medications for adults aged ≥65 (age-conditioned, single-agent) |
| 16 | Renal-dose (eGFR) check | `safety/renal_dose_checker.py` | Flags renally-cleared medications inappropriate for the patient's eGFR with an avoid/reduce-dose action |
| 17 | Hepatic-dose (Child-Pugh) check | `safety/hepatic_dose_checker.py` | Flags hepatically-cleared or hepatotoxic medications inappropriate for the patient's Child-Pugh class with an avoid/reduce-dose action |
| 18 | Lab critical-value (panic) check | `safety/lab_critical_value_checker.py` | Flags laboratory results crossing a standardized critical/panic threshold (e.g. potassium >6.0, glucose <40, INR >5.0) for urgent clinician notification |
| 19 | Drug–food interaction check | `safety/drug_food_interaction_checker.py` | Flags medication × dietary-exposure pairs (grapefruit/statins, dairy/tetracyclines–ciprofloxacin, tyramine/MAOIs, alcohol/metronidazole–disulfiram) |
| 20 | Opioid MED (MME) check | `safety/opioid_med_checker.py` | Sums CDC-style morphine-equivalent dose across active opioids and elevates severity when total MED ≥ threshold (default 90) |
| 21 | Pediatric dose / age check | `safety/pediatric_dose_checker.py` | Flags paediatric age contraindications (e.g. codeine/tramadol <12y) and mg/kg/day ceiling excesses |
| 22 | STOPP/START check | `safety/stopp_start_checker.py` | Flags STOPP avoidances and START omissions for adults ≥65 (complements Beers) |
| 23 | FDA black-box warning check | `safety/black_box_warning_checker.py` | Flags agents with FDA boxed warnings |
| 24 | Combined renal + hepatic check | `safety/combined_renal_hepatic_checker.py` | Flags medications that have both eGFR and Child-Pugh concerns for the same patient context |
| 25 | Geriatric deprescribing check | `safety/geriatric_deprescribing_checker.py` | Flags older-adult deprescribing opportunities such as long-term PPIs without indication, Z-drugs, first-generation antihistamines, and chronic NSAIDs |
| 26 | Antibiotic stewardship check | `safety/antibiotic_stewardship_checker.py` | Flags fluoroquinolones without documented indication, duplicate antimicrobial coverage, and prolonged-course cues |
| 27 | QTc DDI panel check | `safety/qtc_ddi_checker.py` | Flags named synergistic QTc-prolonging DDI pairs such as methadone+ondansetron and azithromycin+amiodarone |
| 28 | Lactation / breastfeeding medication-safety check | `safety/lactation_checker.py` | Flags breastfeeding-specific medication concerns such as radioiodine/I-131, chemotherapy agents, amiodarone, lithium, codeine, and tramadol when the patient is breastfeeding |
| 29 | Taper-schedule advisory check | `safety/taper_schedule_checker.py` | Flags chronic/scheduled opioids, benzodiazepines/Z-drugs, PPIs, and SSRIs/SNRIs for research-only taper-schedule review without prescribing or auto-generating taper plans |
| 42 | Chemotherapy emetogenicity / antiemetic prophylaxis | `safety/chemo_emesis_checker.py` | Flags high/moderate emetogenic chemo when antiemetic prophylaxis missing or delayed-phase uncovered (days 2–5 post-chemo) |
| 30 | Fall-risk medication check | `safety/fall_risk_checker.py` | Flags medications that increase fall risk in adults ≥65 (benzodiazepines, Z-drugs, anticholinergic subset, antipsychotics, muscle relaxants, alpha-1 blockers) |
| 31 | QTc monitoring interval check | `safety/qtc_monitoring_checker.py` | Flags missing or overdue ECG/QTc monitoring for high-risk QT-prolonging drugs (7-day initiation, 30-day maintenance intervals) |
| 32 | Combined pregnancy + lactation check | `safety/pregnancy_lactation_checker.py` | Unifies pregnancy teratogen and lactation/breastfeeding panels; escalates severity when the same medication triggers both concerns |
| 33 | Anticoagulation bleeding-risk check | `safety/anticoag_bleeding_checker.py` | Flags anticoagulant × antiplatelet/NSAID/SSRI combinations that elevate major bleeding risk (warfarin, apixaban, rivaroxaban, dabigatran, enoxaparin, heparin + aspirin/clopidogrel/ibuprofen/naproxen/sertraline, etc.) |
| 34 | Anticoagulation INR / TTR monitoring cadence check | `safety/inr_ttr_checker.py` | Flags missing or overdue INR checks and suboptimal TTR for warfarin/VKA patients (7-day initiation, 28-day maintenance; default TTR threshold 65%) |
| 35 | Beers 2023 criteria update-delta check | `safety/beers_2023_delta_checker.py` | Flags 2023 AGS Beers update deltas vs prior (aspirin primary-prevention avoid, warfarin→DOAC preference, rivaroxaban/dabigatran caution, expanded sulfonylureas, SNRI falls caution, opioid×gabapentinoid concurrent avoid) |
| 36 | Combined renal + hepatic + lactation check | `safety/renal_hepatic_lactation_checker.py` | Unifies renal dose, hepatic dose, and lactation/breastfeeding panels; escalates severity when the same medication triggers organ-impairment and lactation concerns |
| 37 | Pediatric renal dosing check | `safety/pediatric_renal_checker.py` | Flags renally-cleared meds in pediatric patients when eGFR/CrCl missing or below age-adjusted thresholds (aminoglycosides, vancomycin, acyclovir, cephalosporins, etc.) |
| 38 | MAOI + serotonergic cross-check | `safety/maoi_serotonin_checker.py` | Flags MAOI × SSRI/SNRI/triptan/serotonergic-opioid pairs with CRITICAL severity (complements serotonin-syndrome checker) |
| 39 | Antibiotic duration stewardship check | `safety/antibiotic_duration_checker.py` | Flags antibiotic courses exceeding recommended duration or missing stop date when days_on_therapy provided (complements antibiotic_stewardship_checker) |
| 40 | Electrolyte panel (K/Mg) with QT drugs | `safety/electrolyte_qt_checker.py` | Flags QT-prolonging meds when potassium or magnesium labs missing or low (K &lt;3.5, Mg &lt;1.7) |
| 41 | Opioid + benzodiazepine/Z-drug CNS depression | `safety/opioid_benzo_checker.py` | Flags opioid × benzodiazepine/Z-drug pairs with CRITICAL severity (respiratory depression risk) |
| 43 | Digoxin toxicity risk | `safety/digoxin_toxicity_checker.py` | Flags digoxin when hypokalemia, hypomagnesemia, or loop diuretic without K/Mg repletion elevates toxicity risk |
| 19 | Drug–food interaction check | `safety/drug_food_interaction_checker.py` | Flags medication × dietary-exposure pairs (grapefruit/statins, dairy/tetracyclines–ciprofloxacin, tyramine/MAOIs, alcohol/metronidazole–disulfiram) |
| 44 | Statin + strong CYP3A4 inhibitor | `safety/statin_cyp3a4_checker.py` | Flags simvastatin/lovastatin/atorvastatin with strong CYP3A4 inhibitors (myopathy/rhabdomyolysis risk) |
| 45 | Insulin stacking | `safety/insulin_stacking_checker.py` | Flags overlapping rapid-acting boluses (&lt;3 h) without meal/correction context or concurrent premix+bolus |
| 46 | Triple whammy (NSAID+ACEI/ARB+diuretic) | `safety/triple_whammy_checker.py` | Flags concurrent NSAID + ACEI/ARB/ARNI + loop/thiazide diuretic (AKI / renal risk) |
| 52 | Clozapine ANC monitoring | `safety/clozapine_anc_checker.py` | Flags clozapine/Clozaril/FazaClo with CRITICAL ANC / agranulocytosis monitoring reminder |
| 54 | Macrolide + digoxin P-gp | `safety/macrolide_digoxin_checker.py` | Flags digoxin/lanoxin with clarithromycin/erythromycin (not azithromycin) — HIGH digoxin toxicity risk |
| 55 | Lithium + NSAID toxicity | `safety/lithium_nsaid_checker.py` | Flags lithium/lithobid/eskalith with NSAIDs (not acetaminophen/paracetamol) — HIGH lithium toxicity risk |
| 56 | Methotrexate + TMP-SMX toxicity | `safety/mtx_tmpsmx_checker.py` | Flags methotrexate with TMP-SMX / co-trimoxazole (trimethoprim, sulfamethoxazole, bactrim, septra, cotrimoxazole) — CRITICAL myelosuppression risk |
| 57 | DOAC + antiplatelet bleed intensifier | `safety/doac_antiplatelet_checker.py` | Flags apixaban/rivaroxaban/edoxaban/dabigatran with aspirin/clopidogrel/prasugrel/ticagrelor — HIGH major bleeding risk |
| 58 | Amiodarone + warfarin INR interaction | `safety/amio_warfarin_checker.py` | Flags amiodarone/cordarone/pacerone with warfarin/coumadin/jantoven — HIGH INR/bleeding risk |
| 59 | Fluoroquinolone + warfarin INR/bleeding interaction | `safety/fluoroquinolone_warfarin_checker.py` | Flags ciprofloxacin/levofloxacin/moxifloxacin/ofloxacin with warfarin/coumadin/jantoven — HIGH INR variability and bleeding risk |
| 60 | ACEI/ARB + potassium-sparing hyperkalemia | `safety/acei_ksparing_checker.py` | Flags ACE inhibitors or ARBs with spironolactone/eplerenone/amiloride/triamterene — HIGH hyperkalemia and renal-function risk |
| 53 | SGLT2 + loop diuretic volume depletion | `safety/sglt2_loop_checker.py` | Flags empagliflozin/dapagliflozin/canagliflozin/ertugliflozin with furosemide/bumetanide/torsemide/ethacrynic — HIGH |
| 51 | Tramadol + SSRI/SNRI dual risk | `safety/tramadol_ssri_checker.py` | Flags tramadol/ultram with SSRI/SNRI (seizure + serotonin risk) — HIGH |
| 47 | Methotrexate without folate | `safety/mtx_folate_checker.py` | Flags methotrexate without folic acid / folate / leucovorin co-therapy |
| 48 | Digoxin + amiodarone monitoring | `safety/digoxin_amio_checker.py` | Flags digoxin with amiodarone for level monitoring (HIGH) |
| 49 | Warfarin + NSAID bleed intensifier | `safety/warfarin_nsaid_checker.py` | Flags warfarin/coumadin/jantoven with NSAID (ibuprofen, naproxen, diclofenac, ketorolac, meloxicam, aspirin) — HIGH/CRITICAL |
| 50 | ACEI + ARB + ARNI duplication | `safety/acei_arb_duplication_checker.py` | Flags ≥2 distinct RAAS classes (ACEI/ARB/ARNI) — dual blockade HIGH/CRITICAL |
| 61 | NSAID + SSRI/SNRI bleed intensifier | `safety/nsaid_ssri_checker.py` | Flags NSAIDs with SSRIs/SNRIs — HIGH gastrointestinal and other bleeding risk |
| 62 | Fluoroquinolone + NSAID CNS/seizure risk | `safety/fluoroquinolone_nsaid_checker.py` | Flags ciprofloxacin/levofloxacin/moxifloxacin/ofloxacin with NSAIDs — HIGH CNS stimulation / seizure-risk intensifier |
| 63 | ACEI/ARB + trimethoprim / TMP-SMX hyperkalemia | `safety/acei_trimethoprim_checker.py` | Flags ACE inhibitors or ARBs with trimethoprim/bactrim/septra/cotrimoxazole — HIGH/CRITICAL hyperkalemia risk |
| 64 | SSRI/SNRI + triptan serotonin pair | `safety/ssri_triptan_checker.py` | Flags SSRIs/SNRIs with triptans (sumatriptan/rizatriptan/eletriptan/…) — HIGH serotonin-syndrome pair risk |
| 65 | Fluoroquinolone + corticosteroid tendon risk | `safety/fluoroquinolone_corticosteroid_checker.py` | Flags ciprofloxacin/levofloxacin/moxifloxacin/ofloxacin with systemic corticosteroids — HIGH tendon rupture / tendinopathy risk |
| 66 | Digoxin + verapamil toxicity | `safety/digoxin_verapamil_checker.py` | Flags digoxin/lanoxin with verapamil/calan/isoptin/verelan — HIGH digoxin toxicity via P-gp / reduced clearance |
| 67 | Statin + macrolide CYP3A4 interaction | `safety/statin_macrolide_checker.py` | Flags simvastatin/lovastatin (CRITICAL) or atorvastatin (HIGH) with clarithromycin/erythromycin — CYP3A4 myopathy/rhabdomyolysis risk |
| 68 | Warfarin + systemic azole antifungal | `safety/warfarin_azole_checker.py` | Flags warfarin/Coumadin with fluconazole/voriconazole (CRITICAL) or ketoconazole/itraconazole (HIGH) — CYP2C9/CYP-mediated INR elevation and bleeding risk |
| 71 | DOAC + NSAID bleed intensifier | `safety/doac_nsaid_checker.py` | Flags apixaban/rivaroxaban/edoxaban/dabigatran with NSAIDs (ketorolac CRITICAL; others HIGH) — anticoagulation plus GI/platelet bleeding intensifier |
| 72 | SGLT2 + ACEI/ARB/ARNI volume/hyperkalemia risk | `safety/sglt2_raasi_checker.py` | Flags SGLT2 inhibitors with ACEI/ARB/ARNI partners — HIGH volume depletion, AKI, and hyperkalemia risk |
| 74 | PPI + methotrexate toxicity | `safety/ppi_mtx_checker.py` | Flags methotrexate with omeprazole/esomeprazole/pantoprazole/lansoprazole/rabeprazole — HIGH toxicity risk from potentially reduced clearance |
| 75 | Linezolid + SSRI/SNRI serotonin syndrome | `safety/linezolid_ssri_checker.py` | Flags linezolid with supported SSRIs/SNRIs — CRITICAL serotonin-syndrome risk from reversible MAOI-like activity |
| 76 | Lithium + ACEI/ARB toxicity | `safety/lithium_acei_checker.py` | Flags lithium/Lithobid/Eskalith with supported ACE inhibitors or ARBs — HIGH lithium-toxicity risk from potentially reduced renal clearance |
| 77 | Theophylline + CYP1A2-inhibiting quinolone toxicity | `safety/theophylline_cipro_checker.py` | Flags theophylline-class agents with ciprofloxacin/Cipro (HIGH) or enoxacin (CRITICAL) — reduced clearance and toxicity risk |
| 78 | Amiodarone + digoxin P-gp interaction | `safety/amiodarone_digoxin_checker.py` | Flags amiodarone/Cordarone/Pacerone with digoxin/Lanoxin — HIGH digoxin-toxicity risk from P-gp inhibition and reduced clearance |
| 79 | Carbamazepine + CYP3A4-inhibiting macrolide | `safety/carbamazepine_macrolide_checker.py` | Flags carbamazepine/Tegretol/Carbatrol/Equetro with clarithromycin or erythromycin (not azithromycin) — HIGH carbamazepine-toxicity risk |
| 80 | Warfarin + metronidazole/tinidazole CYP2C9/INR risk | `safety/warfarin_metronidazole_checker.py` | Flags warfarin/Coumadin/Jantoven with metronidazole or tinidazole — HIGH INR elevation and bleeding risk from reduced warfarin clearance |
| 81 | Colchicine + strong CYP3A4 inhibitor toxicity | `safety/colchicine_cyp3a4_checker.py` | Flags colchicine-class agents with clarithromycin, ketoconazole, itraconazole, or ritonavir — CRITICAL severe or fatal colchicine-toxicity risk |
| 82 | Lithium + thiazide diuretic toxicity | `safety/lithium_thiazide_checker.py` | Flags lithium/Lithobid/Eskalith with hydrochlorothiazide/HCTZ, chlorthalidone, or indapamide — HIGH lithium-toxicity risk from reduced renal clearance |
| 83 | Tramadol + bupropion seizure risk | `safety/tramadol_bupropion_checker.py` | Flags tramadol/Ultram with bupropion/Wellbutrin/Zyban — HIGH compounded seizure-threshold-lowering risk; distinct from tramadol + SSRI/SNRI |
| 84 | Methotrexate + penicillin toxicity | `safety/mtx_penicillin_checker.py` | Flags methotrexate/MTX with penicillin/penicillin-V/Pen-VK/amoxicillin/ampicillin — HIGH toxicity risk from reduced methotrexate clearance |
| 85 | Sildenafil + nitrate hypotension | `safety/sildenafil_nitrate_checker.py` | Flags sildenafil/Viagra/Revatio with nitroglycerin/isosorbide/Imdur/Monoket — CRITICAL profound hypotension risk |
| 86 | Allopurinol + azathioprine/6-MP toxicity | `safety/allopurinol_azathioprine_checker.py` | Flags allopurinol/Zyloprim with azathioprine/Imuran/mercaptopurine/6-MP/Purinethol — CRITICAL xanthine-oxidase inhibition / thiopurine-toxicity risk |
| 87 | Codeine + CYP2D6 inhibitor analgesia risk | `safety/codeine_cyp2d6_checker.py` | Flags codeine/Tylenol-with-codeine with fluoxetine/paroxetine/bupropion/quinidine/terbinafine — HIGH risk of reduced morphine formation and altered analgesia; distinct from other opioid checkers |
| 88 | ACEI/ARB + potassium supplement hyperkalemia | `safety/acei_potassium_checker.py` | Flags ACEIs/ARBs with potassium/KCl/Klor-Con/potassium-chloride — HIGH hyperkalemia risk; distinct from ACEI + K-sparing (#60) and ACEI + TMP (#63) |
| 90 | Isotretinoin + tetracycline-class pseudotumor cerebri | `safety/isotretinoin_tetracycline_checker.py` | Flags isotretinoin/Accutane/Absorica/Claravis/Myorisan/Zenatane with tetracycline/doxycycline/minocycline — CRITICAL pseudotumor cerebri / intracranial hypertension risk |
| 89 | Metformin + iodinated contrast lactic acidosis | `safety/metformin_contrast_checker.py` | Flags metformin/Glucophage/Fortamet/Glumetza/Riomet with contrast/iohexol/iodixanol/iopamidol — HIGH peri-contrast lactic-acidosis risk; distinct from general metformin renal-dose checking |
| 91 | Methadone + QT-prolonging drug intensification | `safety/methadone_qt_checker.py` | Flags methadone/Dolophine/Methadose with haloperidol/ziprasidone/citalopram (CRITICAL) or ondansetron/azithromycin/escitalopram (HIGH) — QT intensification/torsades risk; distinct from general QT screen (`qt_prolongation_checker.py`) |
| 112 | Spironolactone/Eplerenone + Potassium hyperkalemia | `safety/spironolactone_potassium_checker.py` | Flags MRA + potassium sources — CRITICAL/HIGH hyperkalemia risk |
| 113 | Tamoxifen + Strong CYP2D6 Inhibitor | `safety/tamoxifen_cyp2d6_checker.py` | Flags tamoxifen with strong CYP2D6 inhibitors (fluoxetine/paroxetine/bupropion/quinidine) — HIGH reduced endoxifen activation / efficacy risk |
| 114 | Amlodipine + Clarithromycin | `safety/amlodipine_clarithromycin_checker.py` | Flags amlodipine/Norvasc with clarithromycin/Biaxin — CRITICAL hypotension/shock risk from CYP3A4 inhibition (esp. older adults) |
| 115 | Methylene Blue + SSRI/SNRI | `safety/methylene_blue_ssri_checker.py` | Flags methylene blue with SSRIs/SNRIs — CRITICAL serotonin-syndrome risk from MAOI-like activity |
| 92 | Valproate + carbapenem precipitous level drop | `safety/valproate_carbapenem_checker.py` | Flags valproate/valproic acid/divalproex/Depakote/Depakene with meropenem/ertapenem/imipenem/doripenem/carbapenem — CRITICAL seizure risk from precipitous valproate level drop; distinct from general AED screens |
| 93 | Lamotrigine + valproate SJS/TEN risk | `safety/lamotrigine_valproate_checker.py` | Flags lamotrigine/Lamictal with valproate/valproic acid/divalproex/Depakote — CRITICAL SJS/TEN risk from inhibited lamotrigine metabolism; distinct from valproate-carbapenem |
| 94 | Fentanyl + CYP3A4 inhibitor exposure | `safety/fentanyl_cyp3a4_checker.py` | Flags fentanyl/Duragesic/Abstral/Fentora/Actiq with strong CYP3A4 inhibitors (ketoconazole/itraconazole/ritonavir/clarithromycin/nefazodone — CRITICAL) or moderate inhibitors (erythromycin/fluconazole/diltiazem/verapamil — HIGH) — respiratory-depression risk; distinct from opioid_benzo / opioid MED |
| 95 | Colchicine + strong CYP3A4/P-gp inhibitor toxicity | `safety/colchicine_cyp3a4_checker.py` | Flags colchicine/Colcrys/Mitigare/Gloperba with clarithromycin/ketoconazole/itraconazole/ritonavir/cyclosporine/cobicistat/posaconazole — CRITICAL fatal toxicity (FDA boxed-warning); distinct from fentanyl CYP3A4 |
| 96 | Clozapine + strong CYP1A2 inhibitor exposure | `safety/clozapine_cyp1a2_checker.py` | Flags clozapine/Clozaril/FazaClo/Versacloz with fluvoxamine/Luvox (CRITICAL) or ciprofloxacin/Cipro (HIGH) — elevated levels with seizure/myocarditis risk; distinct from clozapine ANC |
| 97 | DOAC + strong inducer thrombosis risk | `safety/doac_inducer_checker.py` | Flags apixaban/rivaroxaban/edoxaban/dabigatran (and brands) with rifampin/rifampicin (CRITICAL) or carbamazepine/phenytoin/St John's wort (HIGH) — reduced exposure / thrombosis risk; distinct from warfarin checkers |
| 98 | Statin + fibrate myopathy/rhabdomyolysis | `safety/statin_fibrate_checker.py` | Flags simvastatin/lovastatin/atorvastatin/rosuvastatin/pravastatin/fluvastatin/pitavastatin (and brands) with gemfibrozil (CRITICAL) or fenofibrate/fenofibric acid (HIGH) — myopathy/rhabdomyolysis risk; distinct from statin CYP3A4 / statin macrolide |
| 101 | Methotrexate + NSAID reduced-clearance toxicity | `safety/methotrexate_nsaid_checker.py` | Flags methotrexate/Trexall/Otrexup/Rasuvo/Xatmep with ibuprofen/naproxen/diclofenac/indomethacin/meloxicam/celecoxib/NSAID (HIGH) or ketorolac (CRITICAL) — reduced MTX clearance / toxicity risk; distinct from legacy mtx_nsaid / MTX+TMP-SMX |
| 102 | Methotrexate + trimethoprim/TMP-SMX antifolate synergy | `safety/methotrexate_trimethoprim_checker.py` | Flags methotrexate/Trexall/Otrexup/Rasuvo/Xatmep with trimethoprim/TMP-SMX/Bactrim/Septra/co-trimoxazole (CRITICAL) — antifolate synergy / pancytopenia risk; distinct from legacy mtx_tmpsmx / warfarin+TMP-SMX |
| 103 | Tizanidine + strong CYP1A2 inhibitor hypotension/sedation | `safety/tizanidine_cipro_checker.py` | Flags tizanidine/Zanaflex with ciprofloxacin/Cipro or fluvoxamine/Luvox (CRITICAL) — elevated tizanidine hypotension/sedation risk; distinct from theophylline+cipro / clozapine CYP1A2 |
| 104 | Tacrolimus + Strong CYP3A4 Inhibitor Exposure | `safety/tacrolimus_cyp3a4_checker.py` | Flags supported pairs (nephrotoxicity risk); RESEARCH USE ONLY |
| 105 | Dabigatran + Strong P-gp Inhibitor Bleed Risk | `safety/dabigatran_pgp_checker.py` | Flags dabigatran/Pradaxa with strong P-gp inhibitors (CRITICAL bleed risk); RESEARCH USE ONLY |
| 106 | Ivabradine + Strong CYP3A4 Inhibitor Bradycardia | `safety/ivabradine_cyp3a4_checker.py` | Flags supported pairs (bradycardia risk); RESEARCH USE ONLY |
| 107 | Simvastatin + Amiodarone Myopathy/Rhabdomyolysis | `safety/simvastatin_amiodarone_checker.py` | Flags simvastatin/Zocor with amiodarone/Cordarone (CRITICAL myopathy/rhabdomyolysis risk); RESEARCH USE ONLY |
| 108 | Midazolam + Strong CYP3A4 Inhibitor Sedation | `safety/midazolam_cyp3a4_checker.py` | Flags midazolam/Versed with strong CYP3A4 inhibitors (CRITICAL prolonged sedation risk); RESEARCH USE ONLY |
| 109 | Cyclosporine + Statin Myopathy / Rhabdomyolysis | `safety/cyclosporine_statin_checker.py` | Flags cyclosporine/ciclosporin/Neoral/Sandimmune/Gengraf with simvastatin/lovastatin (CRITICAL) or atorvastatin (HIGH) — myopathy/rhabdomyolysis risk; distinct from statin_fibrate / simvastatin_amiodarone / digoxin_amio |
| 110 | Sotalol QT-Prolongation | `safety/sotalol_qt_checker.py` | Flags sotalol/Betapace alone (HIGH) or with QT partners e.g. ondansetron/levofloxacin/haloperidol (CRITICAL) — torsades risk; distinct from qt_prolongation / electrolyte_qt |
| 111 | Escitalopram / Citalopram QT-Prolongation | `safety/escitalopram_qt_checker.py` | Flags escitalopram/Lexapro or citalopram/Celexa alone (HIGH) or with QT partners e.g. ondansetron/haloperidol (CRITICAL) — torsades risk; distinct from quetiapine CYP3A4 / qt_prolongation |
| 125 | Tacrolimus + Rifampin Induction Risk | `safety/tacrolimus_rifampin_checker.py` | Flags tacrolimus/Prograf/Envarsus/Astagraf with rifampin/rifampicin — HIGH transplant-rejection risk from CYP3A4 induction; distinct from tacrolimus CYP3A4 inhibitor checker |
| 126 | Ethinylestradiol + Lamotrigine Level Reduction | `safety/ethinylestradiol_lamotrigine_checker.py` | Flags lamotrigine/Lamictal with ethinylestradiol COCs — HIGH seizure risk from reduced lamotrigine levels; distinct from lamotrigine+valproate / rifampin+OC |
| 127 | Sirolimus + Strong CYP3A4 Inhibitor Risk | `safety/sirolimus_strong_cyp3a4_checker.py` | Flags sirolimus/Rapamune with ketoconazole/clarithromycin/itraconazole/ritonavir (CRITICAL) or grapefruit (HIGH) — elevated toxicity risk; distinct from tacrolimus CYP3A4 |
| 128 | Adult NEWS2-Style Vitals Triage | `safety/vitals_triage_checker.py` | Flags abnormal adult SpO2/RR/SBP/HR/temp via educational NEWS2 single-parameter bands; RESEARCH USE ONLY advisory triage (not a clinical EWS); gap vs MedPrompt free-text triage |
| 129 | Disease × Medication Contraindication Panel | `safety/disease_contraindication_checker.py` | Flags curated condition×drug cautions (HF+NSAID, asthma+nonselective BB, etc.) via whole-token matching; RESEARCH USE ONLY; not a DDI checker |
| 130 | Allergy Inter-Class Cross-Reactivity | `safety/allergy_interclass_checker.py` | Flags curated inter-class allergy×drug cautions (penicillin↔cephalosporin, etc.); RESEARCH USE ONLY; distinct from intra-class AllergyChecker |
| 131 | Renal Dose Adjuster (Banded Regimens) | `safety/renal_dose_adjuster.py` | Emits banded educational regimen suggestions (gabapentin/metformin/etc.) by eGFR; RESEARCH USE ONLY; distinct from RenalDoseChecker avoid/reduce |
| 132 | Clinical Guideline Matcher | `safety/clinical_guideline_matcher.py` | Matches conditions to educational guideline cues (HF GDMT, HTN first-line, etc.); RESEARCH USE ONLY; distinct from DiseaseContraindicationChecker |
| 133 | Pediatric Weight Dose Adjuster | `safety/pediatric_weight_dose_adjuster.py` | Emits weight-banded educational paediatric regimen suggestions by kg; RESEARCH USE ONLY; distinct from PediatricDoseChecker age/excess |
| 136 | Pregnancy/Lactation Risk Panel | `safety/pregnancy_lactation_risk_panel.py` | Aggregate pregnancy vs lactation hit counts, dual hits, optional trimester context; RESEARCH USE ONLY; distinct from PregnancyLactationChecker |
| 138 | Lab Trend Alert Bridge | `safety/lab_trend_alert_bridge.py` | Serial-lab trend cues (rising Cr/INR/K, falling platelets/Hgb, rising ALT); RESEARCH USE ONLY; never modifies meds; distinct from LabCriticalValueChecker |
| 137 | Anticoag Bleed Stack Panel | `safety/anticoag_bleed_stack_panel.py` | Aggregate anticoag + antiplatelet + NSAID bleed stacks; RESEARCH USE ONLY; distinct from pairwise AnticoagBleedingChecker / DoacNsaidChecker |
| 139 | Serotonin Syndrome Panel | `safety/serotonin_syndrome_panel.py` | Aggregate multi-serotonergic stacks (SSRI/SNRI/MAOI/triptan/tramadol/etc.); RESEARCH USE ONLY; distinct from SerotoninSyndromeChecker / MethyleneBlueSsriChecker |
| 140 | Opioid Sedation Stack Panel | `safety/opioid_sedation_stack_panel.py` | Aggregate opioid + benzo/Z-drug + gabapentinoid sedation stacks; RESEARCH USE ONLY; distinct from pairwise OpioidBenzoChecker / OpioidMedChecker |
| 142 | Anticholinergic Burden Panel | `safety/anticholinergic_burden_panel.py` | Aggregate ACB stack findings (threshold / high burden / multi-strong); RESEARCH USE ONLY; distinct from per-med AnticholinergicBurdenChecker |
| 143 | QTc Electrolyte Bridge | `safety/qtc_electrolyte_bridge.py` | QT agents + serial K/Mg trend cues; RESEARCH USE ONLY; distinct from point-in-time ElectrolyteQtChecker / QtProlongationPanel / LabTrendAlertBridge |
| 144 | Polypharmacy Deprescribe Suggester | `safety/polypharmacy_deprescribe_suggester.py` | HITL deprescribe candidates (duplicate class / high ACB / SSI / PPI without indication / polypharmacy count) at any age; RESEARCH USE ONLY; never auto-stops; distinct from age-gated GeriatricDeprescribingChecker |
| 147 | Heparin Platelet Trend Bridge | `safety/heparin_platelet_trend_bridge.py` | Heparin/LMWH + falling platelet HIT-risk bridge; RESEARCH USE ONLY; distinct from drug-agnostic LabTrendAlertBridge |
| 149 | Amiodarone Thyroid Bridge | `safety/amiodarone_thyroid_bridge.py` | Amiodarone + TSH/FT4 trend thyroid-monitoring bridge; RESEARCH USE ONLY; distinct from AmiodaroneDigoxinChecker / AmioWarfarinChecker |
| 150 | Warfarin INR Trend Bridge | `safety/warfarin_inr_trend_bridge.py` | Warfarin + rising/supratherapeutic INR bleeding-risk bridge; RESEARCH USE ONLY; distinct from WarfarinNsaidChecker / LabTrendAlertBridge |
| 151 | Lithium Creatinine Trend Bridge | `safety/lithium_creatinine_trend_bridge.py` | Lithium + rising/elevated creatinine renal-risk bridge; RESEARCH USE ONLY; distinct from LithiumAcei/Nsaid/Thiazide checkers / LabTrendAlertBridge |
| 152 | Isotretinoin Pregnancy Gate | `safety/isotretinoin_pregnancy_gate.py` | Absolute pregnancy contraindication / iPLEDGE-style prevention gate for isotretinoin; RESEARCH USE ONLY; distinct from PregnancySafetyChecker / IsotretinoinTetracyclineChecker |
| 153 | Vancomycin Trough Trend Bridge | `safety/vancomycin_trough_trend_bridge.py` | Vancomycin + serial trough toxicity/underdosing bridge; RESEARCH USE ONLY; distinct from GentamicinVancomycinChecker / LabTrendAlertBridge |
| 154 | Statin LFT Trend Bridge | `safety/statin_lft_trend_bridge.py` | Statin + serial ALT/AST hepatotoxicity-trend bridge; RESEARCH USE ONLY; distinct from CyclosporineStatinChecker / LabTrendAlertBridge |
| 155 | ACEI Creatinine Rise Bridge | `safety/acei_creatinine_rise_bridge.py` | ACEI/ARB + rising/elevated creatinine renal-risk bridge; RESEARCH USE ONLY; distinct from NsaidAceiAkiPanel / LithiumCreatinineTrendBridge |
| 156 | Steroid Glucose Trend Bridge | `safety/steroid_glucose_trend_bridge.py` | Systemic corticosteroid + rising/elevated glucose hyperglycemia-trend bridge; RESEARCH USE ONLY; distinct from HypoglycemiaRiskBridge / CorticosteroidNsaidGiBleedPanel |
| 157 | Digoxin Level Trend Bridge | `safety/digoxin_level_trend_bridge.py` | Digoxin + serial serum digoxin level elevated/rising/supratherapeutic bridge; RESEARCH USE ONLY; distinct from DigoxinToxicityChecker / DigoxinAmioChecker |
| 158 | Methotrexate LFT Trend Bridge | `safety/mtx_lft_trend_bridge.py` | Methotrexate + serial ALT/AST LFT hepatotoxicity-trend bridge; RESEARCH USE ONLY; distinct from MtxFolateChecker / MtxTmpsmxChecker / StatinLftTrendBridge |
| 159 | Clozapine ANC Trend Bridge | `safety/clozapine_anc_trend_bridge.py` | Clozapine + serial ANC declining/low REMS-style trend bridge; RESEARCH USE ONLY; distinct from ClozapineAncChecker / ClozapineCyp1a2Checker |
| 160 | Lithium TSH Trend Bridge | `safety/lithium_tsh_trend_bridge.py` | Lithium + serial TSH thyroid-monitoring bridge; RESEARCH USE ONLY; distinct from LithiumCreatinineTrendBridge / AmiodaroneThyroidBridge |
| 166 | Gentamicin Level Trend Bridge | `safety/gentamicin_level_trend_bridge.py` | Gentamicin + serial level toxicity-trend bridge; RESEARCH USE ONLY; distinct from GentamicinVancomycinChecker |
| 167 | Carbamazepine Level Trend Bridge | `safety/carbamazepine_level_trend_bridge.py` | Carbamazepine + serial level toxicity-trend bridge; RESEARCH USE ONLY; distinct from CarbamazepineMacrolideChecker |
| 168 | Linezolid Platelet Trend Bridge | `safety/linezolid_platelet_trend_bridge.py` | Linezolid + serial platelet myelosuppression-trend bridge; RESEARCH USE ONLY; distinct from LinezolidSsriChecker |
| 148 | SGLT2 Euglycemic DKA Bridge | `safety/sglt2_euglycemic_dka_bridge.py` | SGLT2i + surgery/illness or euglycemic acidosis cues; RESEARCH USE ONLY; distinct from HypoglycemiaRiskBridge / MetforminContrastChecker |

See [SAFETY.md](SAFETY.md) for the full policy, regulatory status, and escalation procedures.

---

## API

### `POST /analyze` — Full clinical reasoning
```json
{
  "patient_context": {
    "patient_id_hash": "<sha256 of MRN>",
    "age": 65, "sex": "male",
    "chief_complaint": "Chest pain radiating to left arm",
    "clinical_notes": "2h history of crushing substernal pain...",
    "medications": [{"name": "aspirin"}, {"name": "metoprolol"}],
    "lab_results": [{"test_name": "Troponin I", "value": "2.4", "unit": "ng/mL", "abnormal": true}]
  },
  "query": "What is the differential diagnosis?"
}
```

Response includes `ranked_hypotheses`, `drug_interactions_flagged`, `overall_confidence`, `escalated`, `evidence_chain`, `uncertainty_flags`, `recommended_next_steps`, and the mandatory `disclaimer`.

### `POST /drug-interactions` — Targeted interaction check

![medagent drug interaction check: a real curl session reporting warfarin with aspirin and naming the pairs no rule covers](assets/drug_interaction_demo.gif)

Takes `{"medications": [{"name": "warfarin"}, {"name": "aspirin"}]}` (2–30 items) and reports the
combinations that the 83 offline interaction rules match, with severity, rationale and rule id. No
LLM, API key or network is needed. Every pair without a warning is listed in `unchecked_pairs`. If no
rule matches at all, the answer is `502`, never "0 interactions". See the
[drug interaction check guide](docs/guides/DRUG_INTERACTION_CHECK_GUIDE.md).

### `GET /health` — Readiness probe

### HL7 CDS Hooks 2.0 — `/cds-services`

![medagent CDS Hooks service: a real curl session against order-sign, order-select and feedback](assets/cds_hooks_demo.gif)

| Endpoint | Purpose |
|---|---|
| `GET /cds-services` | Discovery: `medagent-medication-safety` (`order-sign`) and `medagent-medication-safety-select` (`order-select`) with their prefetch templates |
| `POST /cds-services/{id}` | Screen the request's draft orders and prefetched data; returns `{"cards": [...]}` |
| `POST /cds-services/{id}/feedback` | Record card outcomes (uuid, outcome, override reason code) in the audit log |

Cards carry the mandatory disclaimer and never suggest order changes. JWT client authentication is
not implemented, so deploy behind an authenticating gateway; CORS is opt-in with
`MEDAGENT_CDS_HOOKS_CORS_ORIGINS`. See the [CDS Hooks guide](docs/guides/CDS_HOOKS_GUIDE.md).

### `POST /trials/eligibility` — Clinical-trial pre-screening (research only)

![medagent trial eligibility pre-screen: a real curl and MCP session ranking four fictional trials for one synthetic patient](assets/trial_eligibility_demo.gif)

Screens one patient's FHIR R4 Bundle against 1–20 structured trial definitions and returns ranked
trials (`potentially_eligible`, `needs_review`, `likely_ineligible`) with every criterion's status,
rationale and evidence pointers; the MCP tool `screen_trial_eligibility` returns the same result.
Malformed JSON is `400`, invalid definitions or FHIR data `422`; every screening is audited with
hashes, ids and counts only. It never determines eligibility or enrolls anyone. See the
[trial eligibility guide](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md).

### `/calculators` — Clinical calculators (research only)

![medagent clinical calculators: a real curl and MCP session computing CURB-65, MELD-Na, CKD-EPI 2021 and NEWS2 from raw values with units](assets/clinical_calculators_demo.gif)

| Endpoint | Purpose |
|---|---|
| `GET /calculators` | The 13 calculators with ids, versions, input specs (type, unit, accepted units, range, choices), bands and citation; optional `category` |
| `GET /calculators/{id}` | Full specification: unit conversions, JSON Schema for `inputs`, bands, citations, limitations |
| `POST /calculators/{id}` | `{"inputs": {...}}` → score, components (points and the rule that fired), interpretation band, citations, limitations, disclaimer |
| `POST /calculators/{id}/from-fhir` | `{"bundle": {...}, "as_of": "...", "overrides": {...}}` → every input with its provenance (or why it is missing or needs clinician input) and the result above when complete; `status: "incomplete"` and no score otherwise |
| `POST /calculators/from-fhir` | `{"bundle": {...}}` → for each calculator, `ready` or the inputs it is missing or needs from a clinician |

Malformed JSON is `400`, an unknown id `404`, a body over 64 KiB `413`, and missing, malformed or
out-of-range inputs `422` naming the input but never echoing its value. The MCP tools
`list_calculators` and `run_calculator` return the same objects, and `calculate_from_fhir` /
`check_calculator_readiness` mirror the two FHIR endpoints (bodies up to 8 MiB). Never a treatment
recommendation. See the [clinical calculators guide](docs/guides/CLINICAL_CALCULATORS_GUIDE.md) and
the [FHIR calculator inputs guide](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md).

### `POST /labs/creatinine-trend` — Repeated creatinine results (research only)

![medagent creatinine trend: a real curl and MCP session applying the KDIGO creatinine criteria and refusing to decide from dates without a time](assets/creatinine_trend_demo.gif)

Send a FHIR R4 `bundle` with one Patient, plus optional `as_of`, `lookback_days`,
`baseline_creatinine` and `patient_ref`. The response applies the KDIGO 2012 serum-creatinine
criteria for acute kidney injury: `criteria_met` with a stage, `criteria_not_met` (only with a
supplied baseline and no open question) or `insufficient_data` with reasons. It lists every result
with its source and every reading that was not used. Urine output and dialysis are not assessed.
Errors are `400`, `413` and `422` as for the other FHIR endpoints. The MCP tool
`review_creatinine_trend` returns the same object. Never a diagnosis or a treatment recommendation.
See the [creatinine trend guide](docs/guides/CREATININE_TREND_GUIDE.md).

### `POST /medication-reconciliation` — Medication reconciliation (research only)

![medagent medication reconciliation: a real curl and MCP session comparing a home medication list with admission orders, recording clinician decisions and screening the proposed list](assets/medication_reconciliation_demo.gif)

Send `history` + `orders` (strings or objects with `name`, `dose`, `strength`, `route`,
`frequency`, `form`, `prn`, `status`) or a FHIR R4 `bundle`, plus optional `decisions`,
`patient` context, `transition` and `patient_ref`. The response lists the normalised entries,
matched pairs, every discrepancy (`id`, `type`, `severity_hint`, `status`, `entries`,
`explanation`, `decision`), the reconciliation `status` (`incomplete` until every discrepancy is
intentional or unintentional), the proposed list and its `safety_screen` (plus an
`alternative_screen` while a substitution is undecided). Malformed JSON is
`400`, a body over 8 MiB `413`, and invalid arguments, inconsistent decisions, rejected FHIR or
out-of-scope text `422` without echoing caller values. Each call is audited with hashes, ids and
codes only. The MCP tool `reconcile_medications` returns the same object. Never an order set.
See the [medication reconciliation guide](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md).

Interactive docs: http://localhost:8000/docs

---

## Benchmarks

```bash
python scripts/eval_medqa.py --max-samples 100   # MedQA USMLE accuracy
python scripts/eval_drugbank.py                   # Drug interaction F1/precision/recall
python -m medagent.evals run \
  --dataset examples/rubric_eval/safety_rubrics.jsonl \
  --responses careful=examples/rubric_eval/responses_careful.jsonl \
  --generate-offline                              # HealthBench-style rubric scores
```

Results saved to `results/` as JSON + printed summary (the rubric evaluation also writes a
Markdown report).

**Rubric evaluation of free-text answers.** Multiple-choice accuracy does not show whether an
answer escalates a red flag, avoids dosing directives or asks for missing context.
`python -m medagent.evals` grades answers against physician-style rubrics in OpenAI
HealthBench's format: deterministic, offline checks; criteria without a check reported as
ungraded and excluded from the denominator; per-axis and per-theme scores with a seeded
bootstrap CI. Grade recorded answers from any configuration (for example GPT-6.2 Sol versus the
opt-in `gpt-6.2-sol-healthcare` configuration) next to medagent's own offline pipeline. See the
[rubric evaluation guide](docs/guides/RUBRIC_EVAL_GUIDE.md).

**Did one case get worse even though the average stayed flat?** [Compare saved rubric
reports offline](docs/guides/RUBRIC_COMPARE_GUIDE.md) with `python -m medagent.evals compare`.
Pair by prompt ID, inspect missing answers and optionally fail CI on any regression.

**Is a good average hiding an occasional bad answer?** Answer the dataset several times and run
`python -m medagent.evals worst-at-k` on the saved reports. It shows the expected lowest score
among `k` answers, as defined by HealthBench. See the [worst-at-k guide](docs/guides/WORST_AT_K_GUIDE.md).

**When it says 80%, is it right 80% of the time?** Save `/analyze` responses for cases with a known
diagnosis and run `python -m medagent.evals calibration`. It compares stated confidence with accuracy
and shows how many answers above the escalation threshold are wrong. See the
[calibration guide](docs/guides/CALIBRATION_GUIDE.md).

**How much identifying text gets past de-identification?** Run
`python -m medagent.evals deid examples/deid/synthetic_notes.jsonl`. On 57 fictional notes the
sanitiser removes 48 of 103 identifiers in the categories it claims to handle; most of the rest are
names without a title. The report lists every leak and the categories that have no rule at all. See
the [de-identification benchmark guide](docs/guides/DEID_BENCHMARK_GUIDE.md).

![Rubric evaluation demo: three configurations graded on 12 synthetic safety cases](assets/rubric_eval_demo.gif)

---

## Quality Gates

```bash
ruff check . && ruff format --check .          # lint + formatting
mypy src/medagent --ignore-missing-imports     # types
pytest tests/ --cov=src                        # unit + integration tests, coverage gate ≥70%
```

CI runs these on Python 3.10, 3.11 and 3.12 ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).
A separate [Security Scan](.github/workflows/security.yml) runs `pip-audit` and `bandit`.

---

## Repository Structure

```
medagent-core/
├── src/medagent/
│   ├── agent/          # FSM state machine + durable SQLAlchemy audit log
│   ├── extraction/     # scispaCy NER (regex fallback) + FHIR R4 parser
│   ├── retrieval/      # PubMed + local KB hybrid retrieval, interaction check
│   ├── reasoning/      # Bayesian scorer + evidence chain builder + LLM engine
│   ├── llm/            # OpenAI/Anthropic/Google/Kimi adapters + router + validator
│   ├── safety/         # 300 deterministic safety modules + de-identification + scope enforcer
│   ├── mcp/            # Dual-era MCP stdio server (medagent-mcp) over the safety layer
│   ├── cds_hooks/      # HL7 CDS Hooks 2.0 services: discovery, FHIR → screen → cards, feedback
│   ├── trials/         # Research-only clinical-trial pre-screening: format 1.0, evaluator, ranking
│   ├── evals/          # HealthBench-style rubric evaluation: dataset, rule grader, scoring, reports, CLI
│   ├── calculators/    # Research-only clinical calculator registry: typed inputs, units, bands, citations, FHIR input mapping
│   ├── medrec/         # Research-only medication reconciliation: normalisation, discrepancies, decisions, FHIR
│   └── api/            # FastAPI: /analyze /drug-interactions /health /cds-services /trials /calculators /medication-reconciliation
├── tests/              # pytest suite (unit + integration), typed and documented
├── scripts/
│   ├── demo.py         # Rich interactive demo (3 clinical cases, no API keys needed)
│   ├── eval_medqa.py   # USMLE benchmark runner
│   ├── eval_drugbank.py# Drug interaction F1 evaluator
│   ├── eval_rubric.py  # HealthBench-style rubric evaluation (same CLI as python -m medagent.evals)
│   ├── mcp_stdio_demo.py # Reference stdio MCP client (modern + legacy sessions)
│   ├── drug_interaction_demo.sh # curl session against /drug-interactions and /analyze (source of its GIF)
│   ├── cds_hooks_demo.sh # curl session against /cds-services (source of the CDS Hooks GIF)
│   ├── trial_eligibility_demo.sh # curl + MCP session for trial pre-screening (source of its GIF)
│   ├── rubric_eval_demo.sh # rubric evaluation CLI session (source of its GIF)
│   ├── clinical_calculators_demo.sh # curl + MCP session for the clinical calculators (source of its GIF)
│   ├── fhir_calculator_inputs_demo.sh # curl + MCP session for calculators from FHIR data (source of its GIF)
│   ├── medication_reconciliation_demo.sh # curl + MCP session for medication reconciliation (source of its GIF)
│   └── ingest_kb.py    # KB ingestion from JSONL or live PubMed
├── assets/             # Animated SVG/GIF demos
├── docs/               # Guides, use cases, safety panel catalog, ADRs
├── data/               # Sample FHIR R4 bundle + KB index
├── examples/cds_hooks/ # Synthetic CDS Hooks requests (order-sign, order-select, feedback) + a real response
├── examples/trials/    # Synthetic FHIR patient, four fictional EXAMPLE-* trials + a real response
├── examples/calculators/ # Synthetic FHIR patient for running the calculators from FHIR data
├── examples/rubric_eval/ # 12 synthetic safety rubric cases + two hand-written answer sets; repeats/: 4 cases answered 5 times
├── examples/calibration/ # 40 synthetic ranked diagnoses with references, in the /analyze response format
├── examples/medrec/    # Synthetic home list vs admission orders, as plain JSON and as a FHIR R4 bundle
├── results/            # Benchmark outputs (gitignored except .gitkeep)
├── .github/workflows/  # CI (ruff, mypy, pytest), security scan, release
├── docker-compose.yml
├── Dockerfile
├── QUICKSTART.md
├── CONFIGURATION.md
├── SAFETY.md
├── ARCHITECTURE.md
└── CONTRIBUTING.md
```

---

## Contributing

1. Open an issue before large PRs
2. Tag safety-relevant issues `safety-critical`
3. All code requires type annotations, docstrings, and tests
4. Run the CI checks listed in [CONTRIBUTING.md](CONTRIBUTING.md#before-you-open-a-pull-request) before submitting
5. New safety panel or scorer entries (summary + demo GIF) go to [docs/SAFETY_PANEL_CATALOG.md](docs/SAFETY_PANEL_CATALOG.md), not this README — see [CONTRIBUTING.md](CONTRIBUTING.md)

---

## License

Apache 2.0 — see [LICENSE](LICENSE).

---

## Disclaimer

**This software is provided for research and educational purposes only. It is NOT intended for clinical use, medical diagnosis, or treatment planning. It has NOT been evaluated, validated, or cleared by any regulatory authority including the FDA or EMA. Do NOT use this system to make clinical decisions. Always consult a qualified healthcare professional.**
