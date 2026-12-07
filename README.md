# medagent-core

[![CI](https://github.com/Francis1998/medagent-core/actions/workflows/ci.yml/badge.svg)](https://github.com/Francis1998/medagent-core/actions/workflows/ci.yml)
[Quickstart](QUICKSTART.md) · [Architecture](ARCHITECTURE.md) · [Safety](SAFETY.md) · [Apache-2.0](LICENSE)

Screen a synthetic FHIR medication list locally and see which rules fired, which checks were
skipped, and when the client refused to screen at all. A separate HTTP reasoning agent can
escalate an uncertain result to human review and record the outcome in SQLite.

**Research use only. Not FDA-cleared or for clinical deployment. Use synthetic data, not patient records.**

## Quick Start

![Real MCP replay: eight findings on the complete fixture; with an unresolved medication, the client stops after parsing.](assets/fhir-screen-review.gif)

Run the first demo with Python 3.10+ in a POSIX shell. Installation needs dependencies; the
screen itself needs **no model, API key, network, or `.env`**.

```bash
git clone https://github.com/Francis1998/medagent-core.git
cd medagent-core
python -m venv .venv && . .venv/bin/activate
python -m pip install -e .
export PII_HASH_SALT="$(python -c 'import secrets; print(secrets.token_hex(32))')"
export MEDAGENT_MCP_AUDIT_LOG="$(mktemp)"
python scripts/mcp_stdio_demo.py
```

The [synthetic fixture](data/sample_fhir_bundle_polypharmacy.json) produces **8 findings**.
Three checks lack the context to run; they did not pass. Add an unresolved medication and the
client exits **before** screening. Its audit then lists only `parse_fhir_bundle`.
[Try the incomplete export](docs/guides/USE_CASES.md#what-if-the-export-is-incomplete) ·
[Read the GIF as text](docs/guides/fhir-screen-review.txt) · [Connect an MCP host](docs/guides/MCP_SERVER_GUIDE.md#connect-a-client)

## What changes when an order is missing context?

![Real CDS Hooks requests: an order gets two advisory cards; without prefetch it gets an information card naming missing data.](assets/cds-order-coverage.gif)

Start `medagent --host 127.0.0.1 --port 8000` in the environment above. In a second terminal
at the repository root, submit the shipped order (`curl` and `jq`):

```bash
curl -fsS http://127.0.0.1:8000/cds-services/medagent-medication-safety \
  -H 'Content-Type: application/json' -d @examples/cds_hooks/order-sign.json \
  | jq -r '.cards[].indicator'
```

Expect `critical`, then `warning`. Remove `prefetch` and the service names the missing data
instead of fetching it. Cards are advisory: **no order is changed**. The service does not
verify CDS Hooks JWTs; keep this demo on loopback.
[Replay both requests and inspect feedback](docs/guides/CDS_HOOKS_GUIDE.md#quickstart) ·
[Text version](docs/guides/cds-order-coverage.txt)

## Explore another workflow

| Try it | What to inspect |
|---|---|
| [Run `/analyze` without a model key](docs/guides/USE_CASES.md#2-auditable-reasoning-that-fails-safe) | Match the `ESCALATE` response to the session row in SQLite. Unlike the demos above, retrieval can use the network. |
| [Rank four fictional trials](docs/guides/TRIAL_ELIGIBILITY_GUIDE.md#quickstart-offline) | Follow an undecided criterion back to missing evidence. A pre-screen is not an eligibility determination. |
| [Reconcile home medications with admission orders](docs/guides/MEDICATION_RECONCILIATION_GUIDE.md#quickstart) | Follow an omission from the synthetic lists to the recorded clinician decision. Nothing is auto-resolved. |
| [Run a calculator](docs/guides/CLINICAL_CALCULATORS_GUIDE.md) or [try it with a FHIR bundle](docs/guides/FHIR_CALCULATOR_INPUTS_GUIDE.md#quickstart) | Check which inputs came from the record, which require judgment, and why an incomplete case has no score. |
| [Grade recorded answers](docs/guides/RUBRIC_EVAL_GUIDE.md) | Read the ungraded criteria alongside the score. |

## Current model stack

Neither demo calls a model. For live reasoning, `/analyze` uses the adapters below. Defaults verified 2026-12-06;
see [configuration and overrides](CONFIGURATION.md#llm-model-overrides) and [`.env.example`](.env.example).

| Provider | Default |
|---|---|
| OpenAI | `gpt-6.2-sol` |
| Anthropic | `claude-opus-5-5` |
| Google | `gemini-4-neon` |
| Kimi | `kimi-k3.1-pro` |

[Safety panel catalog](docs/SAFETY_PANEL_CATALOG.md) · [Troubleshooting](docs/TROUBLESHOOTING.md) · [Contributing and CI](CONTRIBUTING.md) · [Changelog](CHANGELOG.md)
