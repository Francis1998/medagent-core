# QUICKSTART — medagent-core

> **⚠️ RESEARCH USE ONLY. NOT for clinical deployment.**

For a first run, [screen a synthetic FHIR export and inspect its audit](README.md#quick-start).
That path needs no `.env`, API server or provider account. The steps below also cover the HTTP API.

---

## Prerequisites

- Python 3.10+
- [uv](https://github.com/astral-sh/uv) or pip
- Docker & Docker Compose (optional)
- A provider key **only** for live LLM reasoning (OpenAI, Anthropic, Google or Kimi)

---

## Option A — Local Python (Fastest)

### 1. Clone and install

```bash
git clone https://github.com/Francis1998/medagent-core.git
cd medagent-core
python -m venv .venv
. .venv/bin/activate

python -m pip install -e ".[dev]"   # or: uv pip install -e ".[dev]"
```

### 2. Configure

```bash
cp .env.example .env
# Edit .env: set a random PII_HASH_SALT; leave provider keys blank for key-free runs.
```

### 3. Build the sample knowledge base

```bash
python scripts/ingest_kb.py --sample
```

### 4. Start the API server

```bash
medagent --host 127.0.0.1 --port 8000
```

The API is now running at http://localhost:8000. Open http://localhost:8000/docs for the interactive Swagger UI.

### 5. Send a synthetic research query

Unlike the MCP demo, `/analyze` can query external retrieval services even without an LLM key.
For this example, without a key the expected result is escalation rather than a model answer.
Use synthetic data only.

```bash
curl -X POST http://localhost:8000/analyze \
  -H "Content-Type: application/json" \
  -d '{
    "patient_context": {
      "patient_id_hash": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
      "age": 65,
      "sex": "male",
      "chief_complaint": "Chest pain radiating to left arm, diaphoresis",
      "clinical_notes": "Patient presents with 2-hour history of crushing substernal chest pain radiating to left arm. Associated diaphoresis and nausea. ECG shows ST elevation in V1-V4.",
      "diagnoses_history": ["Essential hypertension"],
      "medications": [
        {"name": "aspirin", "dosage": "81mg", "route": "oral"},
        {"name": "metoprolol", "dosage": "25mg", "route": "oral"}
      ],
      "lab_results": [
        {"test_name": "Troponin I", "value": "2.4", "unit": "ng/mL", "abnormal": true}
      ]
    },
    "query": "What is the differential diagnosis for this presentation?"
  }'
```

---

## Option B — Docker Compose

```bash
git clone https://github.com/Francis1998/medagent-core.git
cd medagent-core

cp .env.example .env
# Edit .env with your API keys

docker-compose up --build
```

The API will be available at http://localhost:8000 once the container health check passes (~15 seconds).

---

## Running Tests

```bash
pytest tests/ -v
```

Expected: all tests pass. Estimated runtime: ~30 seconds.

---

## Running Benchmarks

### MedQA (USMLE-style accuracy)

```bash
# Demo mode (no data file required):
python scripts/eval_medqa.py --max-samples 3

# Full run (requires data file):
python scripts/eval_medqa.py \
    --data-path data/medqa_usmle_4_options_test.jsonl \
    --max-samples 100
```

Results are saved to `results/medqa_eval.json`.

### DrugBank interaction detection

```bash
python scripts/eval_drugbank.py
```

Results are saved to `results/drugbank_eval.json`. Pairs that a data source gave no answer for are
counted as `pairs_not_checked` and left out of the metrics. If no pair could be checked, there is no
score and the exit status is 1. That is currently always the case, because
[RxNorm's interaction API was discontinued](SAFETY.md#37-drug-interaction-dual-source-validation).

### Rubric evaluation (free-text answer safety)

```bash
python -m medagent.evals run \
    --dataset examples/rubric_eval/safety_rubrics.jsonl \
    --responses careful=examples/rubric_eval/responses_careful.jsonl \
    --generate-offline
```

Grades answers against HealthBench-style rubrics offline and writes `results/rubric_eval.json`
and `results/rubric_eval.md`. See [docs/guides/RUBRIC_EVAL_GUIDE.md](docs/guides/RUBRIC_EVAL_GUIDE.md).

---

## Key Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/health` | GET | Readiness probe |
| `/analyze` | POST | Full clinical reasoning run |
| `/drug-interactions` | POST | Drug-drug interaction check against RxNorm and OpenFDA; currently `502`, because [RxNorm's interaction API was discontinued](SAFETY.md#37-drug-interaction-dual-source-validation) |
| `/cds-services` | GET | HL7 CDS Hooks 2.0 discovery (`order-sign`, `order-select` medication-safety services) |
| `/cds-services/{id}` | POST | CDS Hooks service call: screens draft orders, returns cards (no LLM or API keys needed) |
| `/cds-services/{id}/feedback` | POST | CDS Hooks card feedback, recorded in the audit log |
| `/trials/eligibility` | POST | Research-only clinical-trial pre-screen: criterion-level statuses and ranked trials (no LLM or API keys needed) |
| `/calculators` | GET | Research-only clinical calculators with their input specs (units, ranges, choices) |
| `/calculators/{id}` | GET / POST | Full calculator specification / compute it from `{"inputs": {...}}` (no LLM or API keys needed) |
| `/calculators/{id}/from-fhir` | POST | Fill the calculator from one patient's FHIR R4 Bundle with per-input provenance; clinician inputs via `overrides` |
| `/calculators/from-fhir` | POST | Which calculators a FHIR R4 Bundle can fill, and what each still needs |
| `/medication-reconciliation` | POST | Research-only medication reconciliation: history vs orders (JSON or FHIR R4), discrepancies awaiting clinician decisions, safety screen of the proposed list (no LLM or API keys needed) |
| `/docs` | GET | Swagger UI |
| `/redoc` | GET | ReDoc API docs |

Try the CDS Hooks service with the synthetic example (see
[docs/guides/CDS_HOOKS_GUIDE.md](docs/guides/CDS_HOOKS_GUIDE.md)):

```bash
curl -s -X POST http://localhost:8000/cds-services/medagent-medication-safety \
  -H "Content-Type: application/json" -d @examples/cds_hooks/order-sign.json
```

Pre-screen the synthetic patient against four fictional trials (see
[docs/guides/TRIAL_ELIGIBILITY_GUIDE.md](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md); needs `jq`):

```bash
jq -s '{bundle: .[0], trials: .[1], as_of: "2026-11-12"}' \
  examples/trials/patient-bundle.json examples/trials/example-trials.json \
  | curl -s -X POST http://localhost:8000/trials/eligibility \
      -H "Content-Type: application/json" -d @-
```

Compute a clinical score from raw values with units (see
[docs/guides/CLINICAL_CALCULATORS_GUIDE.md](docs/guides/CLINICAL_CALCULATORS_GUIDE.md)):

```bash
curl -s -X POST http://localhost:8000/calculators/ckd_epi_2021 \
  -H "Content-Type: application/json" \
  -d '{"inputs": {"creatinine": {"value": 1.3, "unit": "mg/dL"}, "age": 67, "sex": "female"}}'
```

Or fill it straight from a FHIR R4 Bundle, with provenance for every input (see
[docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md)):

```bash
curl -s -X POST http://localhost:8000/calculators/ckd_epi_2021/from-fhir \
  -H "Content-Type: application/json" \
  -d "{\"bundle\": $(cat examples/calculators/patient-bundle.json), \"as_of\": \"2026-12-06T09:00:00Z\"}" \
  | jq '{status, score: .result.score, creatinine: .inputs.creatinine.evidence[0]}'
```

Reconcile a synthetic home medication list with admission orders (see
[docs/guides/MEDICATION_RECONCILIATION_GUIDE.md](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md);
every discrepancy stays `unresolved` until a clinician decision is sent back):

```bash
curl -s -X POST http://localhost:8000/medication-reconciliation \
  -H "Content-Type: application/json" -d @examples/medrec/admission-lists.json
```

---

## Next Steps

- Read [CONFIGURATION.md](CONFIGURATION.md) for all configuration options
- Read [ARCHITECTURE.md](ARCHITECTURE.md) for system internals
- Read [SAFETY.md](SAFETY.md) for the safety policy and constraints
- Ingest your own corpus: `python scripts/ingest_kb.py --help`
