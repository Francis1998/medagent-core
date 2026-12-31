# ARCHITECTURE.md — medagent-core System Architecture

## Overview

`POST /analyze` runs the clinical reasoning state machine and schedules its result for persistence
to the audit database. The offline MCP tools do **not** run that state machine: each tool call is
independent, and JSONL auditing is opt-in. The [paired export demo](docs/guides/USE_CASES.md#what-if-the-export-is-incomplete)
shows why the caller must inspect the parse result before deciding whether to screen.

```
┌─────────────────────────────────────────────────────────┐
│                    FastAPI REST Layer                    │
│         /analyze  /drug-interactions  /health           │
│   /cds-services (HL7 CDS Hooks 2.0, deterministic only) │
│   /trials/eligibility (trial pre-screen, deterministic) │
└───────────────────────┬─────────────────────────────────┘
                        │
┌───────────────────────▼─────────────────────────────────┐
│             ClinicalAgentStateMachine                    │
│                                                          │
│  INTAKE ──► ENTITY_EXTRACTION ──► KNOWLEDGE_RETRIEVAL   │
│                                          │               │
│            ┌─────────────────────────────▼              │
│            │         REASONING                          │
│            └──────────────┬────────────────────         │
│                           │                             │
│                    SAFETY_CHECK                         │
│                  ┌────────┴────────┐                    │
│              OUTPUT           ESCALATE                  │
│                                                          │
│                    ERROR (any state)                    │
└──────────────────────────────────────────────────────────┘
```

---

## Module Map

```
src/medagent/
├── config.py          # Pydantic-settings: all env vars in one place
├── models.py          # Frozen Pydantic domain models (ClinicalQuery, ClinicalReasoning, …)
├── logging_config.py  # structlog JSON logging configuration
│
├── agent/
│   ├── state_machine.py   # ClinicalAgentStateMachine — state transitions
│   └── audit.py           # SQLAlchemy async audit log (persist_run, fetch_run)
│
├── extraction/
│   ├── ner.py             # EntityExtractor: scispaCy NER + regex fallback
│   └── fhir_parser.py     # FHIR R4 Bundle → FHIRPatientContext; PII hashing at boundary
│
├── retrieval/
│   ├── pubmed.py          # PubMed ESearch/EFetch async client (tenacity retries)
│   ├── drug_interaction.py # DrugInteractionClient: offline interaction rules, plus the pairs they do not cover
│   ├── local_kb.py        # LocalKnowledgeBase: BM25 + dense hybrid retrieval
│   └── orchestrator.py    # RetrievalOrchestrator: parallel fan-out + deduplication
│
├── reasoning/
│   ├── bayesian.py        # bayesian_score, rank_hypotheses, calibrate_confidence
│   └── engine.py          # ReasoningEngine: LLM prompt → Hypothesis list
│
├── llm/
│   ├── base.py            # BaseLLMAdapter ABC + LLMResponse dataclass
│   ├── adapters.py        # OpenAI (Chat Completions; Responses for healthcare configs), Anthropic, Google, Kimi
│   ├── router.py          # MedicalRouter: task-to-provider routing with fallback chain
│   └── validator.py       # MedicalOutputValidator: prohibited content detection
│
├── safety/
│   ├── disclaimer.py      # Mandatory disclaimer strings + MEDICAL_SYSTEM_PROMPT
│   ├── deidentify.py      # deidentify_query(): de-identifies /analyze requests at INTAKE
│   ├── pii_hasher.py      # HMAC-SHA256 PII hashing; redact_fhir_pii
│   └── scope_enforcer.py  # ScopeEnforcer: prohibited pattern detection + jailbreak stripping
│
├── mcp/
│   ├── server.py          # Dual-era MCP stdio server: JSON-RPC, server/discover, initialize
│   ├── tools.py           # 7 deterministic tools: safety checks, FHIR, trials and calculators
│   └── schema.py          # Minimal JSON Schema validator for tool arguments
│
├── cds_hooks/
│   ├── services.py        # CDS Hooks 2.0 service definitions, prefetch templates, override reasons
│   ├── requests.py        # Validation of service calls and feedback (errors never echo input)
│   └── engine.py          # Patient binding, MCP parse/screen reuse, focus filter, cards, audit events
│
├── trials/                # Research-only clinical-trial eligibility pre-screening
│   ├── schema.py          # Trial-criteria format 1.0 + MCP/HTTP JSON Schemas (no MCP imports)
│   ├── criteria.py        # Definition rules, eligibilityModule ages/sex → derived criteria
│   ├── facts.py           # MCP parse_fhir_bundle reuse → de-identified codes, values, dates
│   ├── units.py           # Exact same-dimension unit conversion (MCP eGFR spellings reused)
│   ├── evaluator.py       # met / not_met / insufficient_data / requires_human_review, status, rank
│   ├── screening.py       # screen_trials(): validate → facts → evaluate → rank → audit events
│   └── audit.py           # trial_screening_audit table (hashes, ids, statuses, counts)
│
├── calculators/           # Research-only clinical calculators (deterministic, offline)
│   ├── base.py            # InputSpec / Unit / Band / Citation / Criterion, parse_inputs()
│   ├── inputs.py          # Shared input specs and unit conversions (mg/dL↔µmol/L, BUN, °F)
│   ├── pulmonary.py       # CURB-65, Wells PE, PERC (wrapping the safety scorers)
│   ├── cardiac.py         # CHA2DS2-VASc, HAS-BLED, HEART
│   ├── acute.py           # qSOFA, NEWS2, GCS, Centor/McIsaac
│   ├── hepatorenal.py     # MELD-Na, Child-Pugh, CKD-EPI 2021
│   ├── registry.py        # CALCULATORS, catalogue(), describe_calculator(), run_calculator()
│   └── schema.py          # MCP / OpenAPI JSON Schemas
│
├── labs/                  # Research-only review of repeated creatinine (deterministic, offline)
│   ├── series.py          # Bundle → usable creatinine results in time order, skips with reasons
│   ├── kdigo.py           # KDIGO 2012 creatinine criteria: criteria_met / not_met / insufficient_data
│   ├── review.py          # review_creatinine_trend(): validate → read → series → criteria
│   ├── schema.py          # MCP / OpenAPI JSON Schemas
│   └── audit.py           # creatinine_trend_audit table (hashes and counts only)
│
├── medrec/                # Research-only medication reconciliation (deterministic, offline)
│   ├── vocabulary.py      # Units, routes, forms, frequencies, aliases, class data, high-alert set
│   ├── normalise.py       # Entry → MedEntry: ingredient, formulation, strength/dose, route, frequency
│   ├── fhir.py            # Bundle → history (MedicationStatement) + orders (MedicationRequest)
│   ├── engine.py          # pair, classify discrepancies, apply decisions, proposed list, screen
│   ├── schema.py          # MCP / OpenAPI JSON Schemas
│   └── audit.py           # medication_reconciliation_audit table (hashes, ids, codes, counts)
│
└── api/
    ├── main.py            # FastAPI app, lifespan, /analyze, /drug-interactions, /health
    ├── cds_hooks.py       # /cds-services router, path-scoped opt-in CORS, background audit writes
    ├── trials.py          # POST /trials/eligibility, 400/413/422 errors, background audit writes
    ├── calculators.py     # GET /calculators, GET/POST /calculators/{id}, 400/404/413/422 errors
    ├── medrec.py          # POST /medication-reconciliation, 400/413/422 errors, background audit writes
    ├── labs.py            # POST /labs/creatinine-trend, 400/413/422 errors, background audit writes
    └── schemas.py         # API-layer request/response schemas (separate from domain models)
```

---

## State Machine — Detailed Flow

### INTAKE
- `deidentify_query()` replaces the request with a de-identified copy before any other stage
  ([SAFETY.md §3.5](SAFETY.md#35-pii-de-identification))
- `ScopeEnforcer.check_query_in_scope()` validates the query
- Transition: → `ENTITY_EXTRACTION` | `ERROR`

### ENTITY_EXTRACTION
- `EntityExtractor.extract()` runs scispaCy NER (or regex fallback) on chief_complaint + clinical_notes
- Timeout: 10 seconds (configurable)
- Transition: → `KNOWLEDGE_RETRIEVAL` | `ERROR`

### KNOWLEDGE_RETRIEVAL
- `RetrievalOrchestrator.retrieve()` fans out to three sources in parallel:
  - **PubMed**: ESearch by MeSH terms derived from entities → EFetch abstracts
  - **Drug interactions**: the offline interaction rules shared with the MCP tools
    (`run_interaction_rules()` in `mcp/tools.py`). When a pair matches no rule, `retrieve()` raises `InteractionsUncheckedError` with everything
    it did retrieve, and the run goes on to escalate
    ([SAFETY.md §3.7](SAFETY.md#37-drug-interaction-dual-source-validation))
  - **Local KB**: Hybrid BM25 + dense retrieval over local JSONL corpus
- MeSH terms (`EntityExtractor.get_mesh_terms`) are derived in **deterministic**
  first-seen entity order. The orchestrator queries only `mesh_terms[:5]`, so a
  stable order guarantees the same PubMed subset — and therefore reproducible
  retrieval — for identical inputs.
- Timeout: 20 seconds per source (configurable)
- Transition: → `REASONING` | `ERROR`

### REASONING
- `ReasoningEngine.reason()` constructs a structured prompt with entities + evidence snippets
- `MedicalRouter.route_differential()` dispatches to the optimal LLM (Claude preferred for complex differential)
- LLM response parsed into `Hypothesis` objects with evidence_for / evidence_against lists
- `rank_hypotheses()` applies Bayesian scoring and sorts by posterior probability
- Timeout: 90 seconds (configurable)
- Transition: → `SAFETY_CHECK` | `ERROR`

### SAFETY_CHECK
- Computes `overall_confidence` from top-3 hypothesis scores via `calibrate_confidence()`
- Checks for contradictory evidence (strong FOR + strong AGAINST on same hypothesis)
- Transition:
  - If `confidence < threshold` OR contradictory evidence OR an unchecked medication pair OR an interaction warning without a second source → `ESCALATE`
  - Otherwise → `OUTPUT`

### OUTPUT / ESCALATE
- Constructs `ClinicalReasoning` with all intermediate results + mandatory disclaimer
- `ESCALATE` always sets `escalated=True` and includes human-review instructions
- Audit log written asynchronously via `persist_run()` in a tracked background task: failures are logged as `audit_persist_failed` with class names/codes only (never the exception message, which can embed clinical parameters), and app shutdown drains pending writes (bounded by `AUDIT_DRAIN_TIMEOUT_SECONDS`, logging `audit_drain_timeout` if any remain)

---

## Multi-LLM Routing

| Task | Preferred Provider | Fallback Chain | Rationale |
|---|---|---|---|
| Differential diagnosis | Claude Opus 5.5 | GPT-6.2 Sol → Gemini 4 Neon → Kimi K3.1 Pro | Long-form reasoning; Opus 5.6 is opt-in |
| Drug interaction lookup | GPT-6.2 Sol | Claude → Gemini → Kimi | Best structured JSON adherence |
| Entity resolution | Gemini 4 Neon (`GOOGLE_MODEL=gemini-helium` for lower latency) | GPT-6.2 Sol → Claude → Kimi | Short classification |

Adapters never send sampling parameters or a thinking override to Claude, omit `temperature` for
model families that fix it (GPT-5+/o-series, Gemini 3 and later, Kimi K2.6/K2.7/K3), and size every
request with `LLM_MAX_OUTPUT_TOKENS`, which includes reasoning tokens. Documented
alternatives such as GPT-6.3 Astra, Claude Fable 5.2, Gemini 4 Carbon and Gemini Helium get the
same shaping — see [CONFIGURATION.md](CONFIGURATION.md#sampling-parameter-compatibility).

The OpenAI adapter has two request paths, chosen when it is built from its model (`OPENAI_MODEL` by
default):

| Path | Models | Request |
|---|---|---|
| Chat Completions (`client.chat.completions.create`) | every OpenAI model except the healthcare configurations | System + user messages, `max_completion_tokens`; no `reasoning_effort`, tools or `service_tier`, so it stays valid for GPT-6.2, which rejects effort `none` and supports tool calling only through the Responses API |
| Responses (`client.responses.create`) | the opt-in healthcare model configurations in `OPENAI_HEALTHCARE_CONFIGURATIONS` (`src/medagent/config.py`), which OpenAI serves on `/v1/responses` only | System prompt as the leading `developer` input item, case as the `user` item, `max_output_tokens`, `reasoning.effort` `medium`, `store: false`; no tools (no web search) or sampling parameters |

Both paths share the client, timeouts, retries and log redaction, and return the same
`LLMResponse`. The Responses path returns only the final answer text (reasoning items and
`commentary` preambles are skipped) and raises `LLMAdapterError` on a refusal, a failed or
unfinished response, or no answer text, so the router falls back. An unknown `*-healthcare` model
fails at startup — see
[CONFIGURATION.md](CONFIGURATION.md#openai-healthcare-model-configurations-opt-in).

All responses pass through `MedicalOutputValidator` before returning. If the validator rejects the response (prohibited prescription language), the fallback chain is tried automatically. The router also rejects an answer whose finish reason says it is incomplete: cut off by the token budget, blocked by a content filter, or refused. Only `stop`, `end_turn` and `stop_sequence` count as complete; an answer without a finish reason does not.

---

## Hybrid Retrieval

```
Query (entities + free text)
         │
    ┌────▼────┐     ┌─────────────┐
    │  BM25   │     │  Dense vec  │
    │ (sparse)│     │ (BioWordVec)│
    └────┬────┘     └──────┬──────┘
         │                 │
         └────── α ─────── ┘
                 │
           linear combo
                 │
           Reranked top-k
```

- **α = 0.5** (equal weight): configurable in `LocalKnowledgeBase(alpha=...)`
- Dense embeddings: requires `data/biowordvec_pubmed_mesh_200d.bin` (download separately)
- Without embeddings: falls back to BM25-only automatically

---

## Data Flow and PII Boundary

```
Raw FHIR Bundle (with PII)
        │
FHIRPatientContext constructor
        │  hash(name, MRN, DOB) → patient_id_hash
        │  raw_fhir stored for audit only
        │
FHIRPatientContext (no raw PII in fields)
        │
ClinicalQuery.patient_context
        │
Agent State Machine — INTAKE: deidentify_query()
        │  sanitise_clinical_text() on query, complaint, notes, diagnoses, allergies
        │  non-digest patient_id_hash → HMAC-SHA256; raw_fhir Patient PII removed
        │  only the de-identified complaint, entities and evidence reach the LLM
        │
LLM (no PII exposure)
```

---

## Confidence Calibration

The overall confidence score follows a Platt scaling approximation:

```
w(s) = log(s / (1 − s)), with s clamped to [0.5, 0.95]
log_odds_posterior = log_odds_prior + Σ w(strength_FOR) − Σ w(strength_AGAINST)
posterior = sigmoid(log_odds_posterior)

calibrated_confidence = mean(top_3_scores) × (1 − 0.3 × entropy_penalty)
```

Where `entropy_penalty` = normalised Shannon entropy over the top-3 scores. High entropy (all hypotheses equally likely) reduces the confidence score, reflecting genuine uncertainty.

The weight `w` is never negative, so supporting evidence can only raise a hypothesis's posterior and contradicting evidence can only lower it. A strength at or below the neutral 0.5 (the default for evidence given without one) adds no weight.

---

## Audit Log Schema

```sql
CREATE TABLE audit_log (
    id                    INTEGER PRIMARY KEY,
    session_id            TEXT NOT NULL,           -- UUID
    inputs_hash           TEXT,                    -- SHA-256 for dedup
    query_text            TEXT NOT NULL,
    state_reached         TEXT NOT NULL,           -- AgentState enum
    escalated             BOOLEAN NOT NULL,
    overall_confidence    FLOAT NOT NULL,
    model_used            TEXT,
    wall_time_seconds     FLOAT,
    hypotheses_json       TEXT,                    -- JSON array
    interactions_json     TEXT,                    -- JSON array
    uncertainty_flags_json TEXT,                   -- JSON array
    entities_json         TEXT,                    -- JSON array
    created_at            DATETIME NOT NULL
);

-- CDS Hooks service calls, issued cards and feedback (hashes, ids and codes only)
CREATE TABLE cds_hooks_audit (
    id                    INTEGER PRIMARY KEY,
    event                 TEXT NOT NULL,           -- service_call | card | feedback
    service_id            TEXT NOT NULL,
    hook                  TEXT,                    -- order-sign | order-select
    hook_instance_hash    TEXT,                    -- HMAC-SHA256 of hookInstance
    patient_id_hash       TEXT,                    -- HMAC-SHA256 of context.patientId
    user_id_hash          TEXT,                    -- HMAC-SHA256 of context.userId
    card_uuid             TEXT,                    -- uuid of a card this service issued
    indicator             TEXT,                    -- critical | warning | info
    check_ids             TEXT,                    -- deterministic checks that fired
    card_count            INTEGER,
    finding_count         INTEGER,
    prefetch_gaps         TEXT,                    -- prefetch keys missing or unusable
    outcome               TEXT,                    -- accepted | overridden
    override_reason_code  TEXT,                    -- this service's code or "unrecognized"
    created_at            DATETIME NOT NULL
);

-- POST /trials/eligibility screenings and per-trial outcomes (hashes, ids and counts only)
CREATE TABLE trial_screening_audit (
    id                    INTEGER PRIMARY KEY,
    event                 TEXT NOT NULL,           -- screening | trial
    screening_id          TEXT NOT NULL,           -- uuid4 generated by the service
    inputs_hash           TEXT,                    -- HMAC-SHA256 of the canonical request
    patient_id_hash       TEXT,                    -- HMAC-SHA256 of the FHIR patient identifier
    patient_ref_hash      TEXT,                    -- HMAC-SHA256 of the caller's patient_ref
    as_of                 TEXT,                    -- evaluation date
    trial_count           INTEGER,
    trial_id              TEXT,
    trial_version         TEXT,
    status                TEXT,                    -- potentially_eligible | needs_review | likely_ineligible
    trial_rank            INTEGER,
    met_count             INTEGER,
    not_met_count         INTEGER,
    insufficient_count    INTEGER,
    review_count          INTEGER,
    blocking_criteria     TEXT,                    -- criterion ids, exclusions first
    created_at            DATETIME NOT NULL
);

-- POST /labs/creatinine-trend reviews (hashes and counts only: no result, status or stage)
CREATE TABLE creatinine_trend_audit (
    id                    INTEGER PRIMARY KEY,
    review_id             TEXT NOT NULL,           -- uuid4 generated by the service
    inputs_hash           TEXT NOT NULL,           -- HMAC-SHA256 of the canonical request
    patient_id_hash       TEXT,
    patient_ref_hash      TEXT,
    as_of                 TEXT NOT NULL,           -- evaluation date
    lookback_days         INTEGER NOT NULL,
    result_count          INTEGER NOT NULL,
    skipped_count         INTEGER NOT NULL,
    baseline_supplied     BOOLEAN NOT NULL,
    created_at            DATETIME NOT NULL
);
```

`get_engine()` initialises the engine once under a per-event-loop lock and publishes it only after
the tables exist, so concurrent first writes (several background audit tasks) cannot see a
half-initialised engine.

---

## MCP Server

`medagent-mcp` (`python -m medagent.mcp`) is a second, LLM-free entry point next to the FastAPI
app. It serves newline-delimited JSON-RPC on stdio and reuses the safety layer directly:

```mermaid
flowchart LR
    host["MCP host<br/>(Claude Desktop / Code, Cursor, VS Code)"] -- "stdio JSON-RPC" --> server["mcp/server.py<br/>era + version negotiation"]
    server -- "validate args<br/>(mcp/schema.py)" --> tools["mcp/tools.py"]
    tools --> parser["extraction/fhir_parser.py<br/>+ FhirMedicationRequestAdapter"]
    tools --> checks["safety/* checkers<br/>(patient-context, list, 83 interaction rules)"]
    tools --> calcs["calculators/ registry<br/>(list_calculators · run_calculator<br/>calculate_from_fhir · check_calculator_readiness)"]
    tools --> medrec["medrec/ engine<br/>(reconcile_medications)"]
    tools --> labs["labs/ review<br/>(review_creatinine_trend)"]
    tools --> guard["MedicalOutputValidator<br/>ScopeEnforcer · pii_hasher"]
    server -. "hashes + counts" .-> audit[("JSONL audit log")]
    server -. "logs" .-> stderr["STDERR"]
```

- **Era selection per request.** A request whose `_meta` carries
  `io.modelcontextprotocol/protocolVersion = 2026-07-28` (plus `clientCapabilities`) is served
  statelessly with `resultType` and `serverInfo` in the result `_meta`; `initialize` switches the
  stdio process into legacy mode (2025-11-25 / 2025-06-18) for clients without `_meta`. Unknown
  versions get `-32022` with the supported list.
- **Interaction rules are discovered**, not hard-coded: every class exported by `medagent.safety`
  whose `check(medications)` returns records with `partner_agent` / `partner_medication` joins the
  rule set, alongside the QTc, anticoagulant-bleeding and triple-whammy combination checkers.
- **Tool errors vs protocol errors.** Bad arguments, scope violations and withheld outputs are
  `isError` tool results; malformed JSON-RPC, unknown tools and version problems are JSON-RPC
  errors.

See [docs/guides/MCP_SERVER_GUIDE.md](docs/guides/MCP_SERVER_GUIDE.md).

---

## CDS Hooks Service

`/cds-services` exposes the same deterministic checks to EHR order workflows through HL7 CDS Hooks
2.0. It lives in the FastAPI app but never touches the agent, an LLM or the network:

```mermaid
flowchart LR
    ehr["EHR / CDS Hooks sandbox"] -- "GET /cds-services" --> disc["discovery<br/>order-sign · order-select<br/>prefetch templates"]
    ehr -- "POST /cds-services/{id}" --> api["api/cds_hooks.py<br/>8 MiB limit · JSON · 400/404"]
    api --> req["cds_hooks/requests.py<br/>validate hook, context, draftOrders"]
    req --> eng["cds_hooks/engine.py<br/>bind resources to context.patientId"]
    eng --> parse["MCP parse_fhir_bundle<br/>status policy · naming · de-identification"]
    parse --> screen["MCP screen_medications<br/>13 checks + 83 interaction rules"]
    screen --> cards["focus filter → cards<br/>indicator · inert Markdown · output guard"]
    cards --> ehr
    api -. "service_call + card rows<br/>(tracked background task)" .-> audit[("cds_hooks_audit")]
    ehr -- "POST /cds-services/{id}/feedback" --> fb["card uuid · outcome · reason code"]
    fb --> audit
```

- **Reuse, not duplication.** Draft orders and prefetched resources are normalised by the MCP
  `parse_fhir_bundle` tool and screened once by `screen_medications`, so the CDS service inherits the
  check registry, medication status policy, naming rules, de-identification, scope enforcement and
  eGFR recognition (by the same LOINC codes the `egfr` prefetch template requests) and unit
  handling. The engine adds what CDS Hooks needs: binding every resource to
  `context.patientId`, the `order-select` focus on selected orders, de-duplication of orders that are
  both drafts and current, grouping findings into cards, and the coverage card for missing prefetch.
- **No FHIR server calls.** Missing prefetch is reported on an `info` card instead of being fetched.
- **Cards are advisory.** No `suggestions`, `selectionBehavior` or `systemActions`; card text from the
  EHR is escaped Markdown, and every card passes the prescription-language output guard.
- **CORS** is applied by `CdsHooksCORSMiddleware`: the app-wide policy everywhere except
  `/cds-services`, where only origins in `MEDAGENT_CDS_HOOKS_CORS_ORIGINS` get CORS headers.
- **Audit** rows are written in tracked background tasks (drained at shutdown, failures logged with
  class names only); feedback is written before the response (503 when it cannot be recorded).

See [docs/guides/CDS_HOOKS_GUIDE.md](docs/guides/CDS_HOOKS_GUIDE.md) and
[SAFETY.md §10](SAFETY.md#10-cds-hooks-service-safety-model).

---

## Clinical-Trial Eligibility Pre-Screening

`screen_trial_eligibility` (MCP) and `POST /trials/eligibility` (HTTP) share one deterministic
evaluator in `src/medagent/trials/`. It never touches the agent, an LLM or the network:

```mermaid
flowchart LR
    mcp["MCP tools/call<br/>screen_trial_eligibility"] --> screen["trials/screening.py<br/>schema + format 1.0 rules"]
    http["POST /trials/eligibility<br/>8 MiB · 400/422"] --> screen
    screen --> facts["trials/facts.py<br/>MCP parse_fhir_bundle reuse<br/>de-identified codes · values · dates"]
    facts --> eval["trials/evaluator.py<br/>criterion status + evidence pointers"]
    eval --> rank["status (exclusions first)<br/>deterministic rank"]
    rank --> mcp
    rank --> http
    http -. "screening + trial rows<br/>(tracked background task)" .-> audit[("trial_screening_audit")]
    mcp -. "hashes + counts" .-> jsonl[("MCP JSONL audit log")]
```

- **Reuse, not duplication.** The bundle goes through the MCP `parse_fhir_bundle` tool (single
  patient, scope, hashed id); the extra facts trials need (codes, statuses, values, comparators,
  reference ranges, dates) are read from the same entries with the tool's own helpers: the
  invalidated-resource filter, the medication status policy and naming, and the Patient-aware
  de-identification. Medication classes come from the duplicate-therapy checker and eGFR units from
  the MCP tools.
- **Match on recorded values, export de-identified copies.** Facts keep the recorded codes, units
  and word tokens for matching (indexed by code and word, so large bundles stay fast) next to the
  de-identified strings that are exported; dates on a possible birth date are withheld.
- **Import direction.** `medagent.mcp.tools` imports only `medagent.trials.schema` at module level
  and imports the evaluator when the tool runs, because the evaluator imports the MCP tools.
- **Format 1.0.** Trial definitions embed the ClinicalTrials.gov API v2 `eligibilityModule` verbatim;
  its sex and age limits become derived `eligibility.*` inclusion criteria, so registry data can be
  pasted in unchanged.
- **Deterministic output.** Criteria keep definition order, blocking criteria list exclusions first,
  and the ranking key (status, blocking count, favourable share, open count, trial id) is total.

See [docs/guides/TRIAL_ELIGIBILITY_GUIDE.md](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md) and
[SAFETY.md §11](SAFETY.md#11-clinical-trial-eligibility-pre-screening-safety-model).

---

## Rubric Evaluation

`src/medagent/evals/` is an offline batch harness beside the HTTP and MCP surfaces; it adds no
endpoint, setting or database table:

```mermaid
flowchart LR
    data["dataset.py<br/>HealthBench JSONL + check specs"] --> runner["runner.py<br/>labelled configurations"]
    recorded["recorded answers<br/>(responses JSONL)"] --> runner
    gen["generate.py<br/>ClinicalAgentStateMachine offline<br/>regex NER · no retrieval · no LLM"] --> runner
    runner --> grader["grader.py<br/>deterministic rules<br/>met · not_met · ungraded"]
    grader --> scoring["scoring.py<br/>HealthBench score · axes · themes<br/>seeded bootstrap CI"]
    scoring --> report["report.py<br/>results/*.json + *.md"]
    report --> compare["compare.py<br/>two runs, paired by prompt ID"]
    report --> worst["worst_at_k.py<br/>repeated runs, expected lowest score"]
    analyze["saved POST /analyze responses<br/>+ reference diagnosis"] --> calibration["calibration.py<br/>confidence vs accuracy<br/>effect of AGENT_CONFIDENCE_THRESHOLD"]
```

Generation reuses the real state machine (INTAKE de-identification and scope checks, SAFETY_CHECK
gating) and renders the `ClinicalReasoning` fields `POST /analyze` returns. Grading reads only
answer text; criteria without a `check` stay `ungraded` and are excluded from the denominator.
See [docs/guides/RUBRIC_EVAL_GUIDE.md](docs/guides/RUBRIC_EVAL_GUIDE.md).

---

## Clinical Calculators

`list_calculators` / `run_calculator` (MCP) and `/calculators` (HTTP) share one registry in
`src/medagent/calculators/`; like the trial pre-screen it never touches the agent, an LLM, the
network or the database:

```mermaid
flowchart LR
    mcp["MCP tools/call<br/>run_calculator"] --> parse["base.parse_inputs<br/>types · units → canonical · ranges<br/>missing = error"]
    http["POST /calculators/{id}<br/>64 KiB · 400/404/422"] --> parse
    parse --> derive["calculator.evaluate<br/>criteria from raw values<br/>points + rule that fired"]
    derive --> scorer["safety/*_scorer.py<br/>audited point sums"]
    scorer --> check["total == derived points?"]
    check --> band["published band · citations<br/>limitations · disclaimer"]
    band --> mcp
    band --> http
```

- **Wrap, don't duplicate.** Each point-based calculator derives its criteria from raw values and
  then builds the existing scorer's factor dataclass, so the scorer computes the total; the
  registry raises if the scorer's total and the derived points disagree. MELD-Na and CKD-EPI 2021
  report formula terms instead of points.
- **Typed inputs are the contract.** `InputSpec` (type, canonical unit, alternative units with
  conversions, physiological range, choices, required) generates the per-calculator JSON Schema,
  the listing and the validation, so the documented and enforced input shapes cannot drift.
- **Import direction.** `medagent.mcp.tools` imports `medagent.calculators` (registry and
  schemas); the calculators import only `medagent.safety` scorers, `medagent.models` and logging
  (except the FHIR input mapping, below).
- **Stable identity.** Calculator ids are stable strings with a version; band ids are stable per
  calculator, so downstream evaluations can pin them.

See [docs/guides/CLINICAL_CALCULATORS_GUIDE.md](docs/guides/CLINICAL_CALCULATORS_GUIDE.md) and
[SAFETY.md §13](SAFETY.md#13-clinical-calculators-safety-model).

## Calculators from FHIR Data

`calculate_from_fhir` / `check_calculator_readiness` (MCP) and `POST /calculators/{id}/from-fhir`
/ `POST /calculators/from-fhir` (HTTP) fill the same registry's inputs from one patient's FHIR R4
Bundle, then call `run_calculator` unchanged:

```mermaid
flowchart LR
    req["bundle · as_of · lookback_hours<br/>problem list complete · overrides"] --> parse["MCP parse_fhir_bundle path<br/>one patient · scope · hashed id"]
    parse --> records["records: Observation values + components<br/>Conditions · current medications"]
    records --> map["fhir_mapping.py: per input<br/>Patient · LOINC Observation · Condition codes<br/>medication · clinician (never inferred)"]
    map --> rules["status · window · unit · comparator<br/>history vs current · absence"]
    rules --> over["overrides win (labelled)"]
    over --> run{"every required<br/>input known?"}
    run -->|yes| calc["run_calculator<br/>(§13 validation)"]
    run -->|no| inc["status incomplete<br/>result null"]
```

- **Data, not code paths.** `fhir_mapping.py` assigns every input of every calculator exactly one
  source (a test enforces it); the guide's tables list every code, and a test checks that.
- **Reuse.** Bundle validation, de-identification and medication naming come from
  `medagent.mcp.tools` (the `parse_fhir_bundle` path); birth-date ranges, completed years and
  same-dimension unit factors from `medagent.trials`; value validation from
  `calculators.base.parse_value`, so overrides follow the `run_calculator` rules.
- **Import direction.** `fhir_inputs` imports `medagent.mcp.tools` and `medagent.trials`; the MCP
  handlers import it on use (like `screen_trial_eligibility`), and `fhir_schema` (imported by
  `medagent.mcp.tools` for the tool schemas) imports only the registry and the mapping tables,
  so there is no import cycle.
- **Deterministic and offline.** No terminology server, LLM, network or database; `as_of` (or an
  injected clock in tests) fixes every window.

See [docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md) and
[SAFETY.md §14](SAFETY.md#14-calculators-from-fhir-data-safety-model).

---

## Creatinine Trend

`review_creatinine_trend` (MCP) and `POST /labs/creatinine-trend` (HTTP) share
`medagent.labs.review.review_creatinine_trend_request`:

```mermaid
flowchart LR
    request["bundle + options"] --> check["review.py<br/>one identified Patient · current versions"]
    check --> series["series.py<br/>usable results · skips with reasons"]
    series --> kdigo["kdigo.py<br/>creatinine criteria"]
    kdigo --> result["structured result<br/>+ disclaimer"]
    result -. "HTTP: hashes + counts" .-> audit[("creatinine_trend_audit")]
```

One rule shapes the code: doubt never becomes a negative answer. A reading is either used, or listed
with a reason and the range of instants it can stand for; any listed reading that can touch a
reviewed window (except an exact repeat) turns "not met" into `insufficient_data`. Values stay
`Decimal` and are compared in µmol/L, because mg/dL × 88.4 is exact while the inverse is not.
`medagent.json_numbers.RecordedFloat` keeps the digits written in the JSON beside each float, so a
number that a float cannot hold is refused instead of rounded. See the
[creatinine trend guide](docs/guides/CREATININE_TREND_GUIDE.md).

---

## Medication Reconciliation

`reconcile_medications` (MCP) and `POST /medication-reconciliation` (HTTP) share
`medagent.medrec.engine.reconcile_request`; it never touches the agent, an LLM or the network,
and only the HTTP route writes (de-identified) audit rows:

```mermaid
flowchart LR
    mcp["MCP tools/call<br/>reconcile_medications"] --> validate["schema · scope enforcer<br/>de-identification"]
    http["POST /medication-reconciliation<br/>8 MiB · 400/413/422"] --> validate
    validate --> fhir["medrec/fhir.py<br/>parse_fhir_bundle policy<br/>status · intent · doNotPerform"]
    validate --> norm["medrec/normalise.py<br/>ingredient · units · route<br/>frequency · PRN · formulation"]
    fhir --> norm
    norm --> detect["engine.detect<br/>pair by ingredient<br/>9 discrepancy types · ids"]
    detect --> decide["apply clinician decisions<br/>incomplete until all decided"]
    decide --> screen["proposed list →<br/>screen_medications"]
    screen --> mcp
    screen --> http
    http -. "hashes · ids · codes" .-> audit[("medication_reconciliation_audit")]
```

- **Stateless decisions.** Decisions are sent back with the lists; discrepancy ids are
  HMAC-derived from the content of the entries involved, so the same lists always produce the
  same ids and nothing needs to be stored between calls.
- **Reuse, don't duplicate.** Ingredient matching uses the repository's whole-token convention,
  its alias maps and its class data (`DuplicateTherapyChecker`, the ARB panel); FHIR input reuses
  `parse_fhir_bundle`'s single-patient check, status and `doNotPerform` policy, naming and
  de-identification; the proposed list is screened by the unchanged `screen_medications` handler.
- **Import direction.** `medagent.mcp.tools` imports only `medagent.medrec.schema` and imports the
  engine lazily inside the tool handler, because the engine reuses `medagent.mcp.tools` (the same
  pattern as the trial pre-screen).
- **Never guessed.** Normalisation leaves unreadable parts empty with an `issues` entry, and the
  engine turns comparisons it cannot make into `unverifiable` discrepancies.

See [docs/guides/MEDICATION_RECONCILIATION_GUIDE.md](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md)
and [SAFETY.md §15](SAFETY.md#15-medication-reconciliation-safety-model).

---

## Extension Points

- **Add a new LLM provider**: Implement `BaseLLMAdapter` in `src/medagent/llm/adapters.py` and register in `MedicalRouter.from_settings()`
- **Add a new retrieval source**: Implement `async search() → list[RetrievedDocument]` and add to `RetrievalOrchestrator.retrieve()`
- **Customise confidence threshold**: Set `AGENT_CONFIDENCE_THRESHOLD` in `.env`
- **Extend safety rules**: Add regex patterns to `ScopeEnforcer` or `MedicalOutputValidator`
- **Custom NER model**: Pass a different `model_name` to `EntityExtractor` (any scispaCy-compatible model)
