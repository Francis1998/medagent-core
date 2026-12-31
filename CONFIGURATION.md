# CONFIGURATION.md — medagent-core Configuration Reference

All configuration is managed through environment variables loaded from a `.env` file (see `.env.example`). Values are validated at startup via Pydantic settings — the server will refuse to start if required values are malformed.

---

## LLM API Keys

| Variable | Required | Description |
|---|---|---|
| `OPENAI_API_KEY` | Recommended | OpenAI API key (GPT-6.2 Sol) |
| `ANTHROPIC_API_KEY` | Recommended | Anthropic API key (Claude Opus 5.5 by default) |
| `GOOGLE_API_KEY` | Optional | Google AI Studio key (Gemini 4 Neon; Neon and Carbon need a paid-tier key; [no patient data on the free tier](#gemini-api-tiers-and-patient-data)) |
| `KIMI_API_KEY` | Optional | Kimi/Moonshot API key (Kimi K3.1 Pro) |

These keys are optional for the MCP demo, CDS Hooks, calculators and trial pre-screening: those
paths do not call a model. The [example configuration](.env.example) leaves all four blank.
For a differential, the reasoning router tries Claude, OpenAI, Gemini, then Kimi. If no model
answers, the reasoning engine falls back to extracted entities; missing hypotheses or low
confidence cause escalation. Blank provider keys do **not** disable network retrieval in `/analyze`.

To check fallback without credentials or retrieval, [run the router with two local fakes](docs/OFFLINE_ROUTING.md).
The example shows why a provider can appear in `llm_routed` even when its answer is rejected.

## LLM Model Overrides

| Variable | Default | Description |
|---|---|---|
| `OPENAI_MODEL` | `gpt-6.2-sol` | OpenAI model name; a [healthcare model configuration](#openai-healthcare-model-configurations-opt-in) ID switches to the Responses API |
| `ANTHROPIC_MODEL` | `claude-opus-5-5` | To opt into `claude-opus-5-6`, review the retention requirements below first |
| `GOOGLE_MODEL` | `gemini-4-neon` | Google model name (the deprecated `gemini-4-argon` is still accepted; see [Gemini 4 Argon deprecation](#gemini-4-argon-deprecation-2026-12-01)) |
| `KIMI_MODEL` | `kimi-k3.1-pro` | Kimi model name |
| `KIMI_BASE_URL` | `https://api.moonshot.ai/v1` | Kimi OpenAI-compatible endpoint (`https://api.moonshot.cn/v1` for mainland China accounts) |
| `LLM_MAX_OUTPUT_TOKENS` | `32768` | Completion budget per call, **including reasoning/thinking tokens** |

### Why these defaults (verified 2026-12-24)

Every alternative below gets the same request shaping as its provider's default (see
[Sampling-parameter compatibility](#sampling-parameter-compatibility)); set it with the matching
`*_MODEL` variable.

| Provider | Default | Why | Alternatives |
|---|---|---|---|
| OpenAI | `gpt-6.2-sol` | OpenAI's go-to model for everyday work, from coding to powering agents at scale (released 2026-11-17); supersedes `gpt-6.1-sol` at the same price ($2 / $10), a quarter of GPT-6.3 Astra's; 1,050,000-token context, 128,000 max output; Chat Completions without tools is supported | `gpt-6.3-astra` (current frontier flagship for the hardest work, $8 / $40, 1.05M context / 128K output, persistent reasoning on Responses API; supersedes `gpt-6.2-astra` and `gpt-6-astra`), `gpt-6.1-terra` ($1 / $5) and `gpt-6-luna` ($0.10 / $0.50) for faster, cheaper calls; `gpt-6.2-astra`, `gpt-6.1-sol` and `gpt-6-astra` ($10 / $50) remain available — [models](https://developers.openai.com/api/docs/models), [GPT-6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra), [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) |
| Anthropic | `claude-opus-5-5` | Keep existing deployments on their configured retention terms ($4 / $20) | `claude-opus-5-6` (opt-in, $4 / $20), `claude-fable-5-2` ($8 / $40), `claude-sonnet-5-6` ($2 / $10), `claude-haiku-5-5` (from $0.10 / $0.50) — [models](https://platform.claude.com/docs/en/models/overview), [Opus 5.6 migration guide](https://platform.claude.com/docs/en/models/opus-5-6/migration-guide) |
| Google | `gemini-4-neon` | Replaces the deprecated `gemini-4-argon`, which medagent chose for flagship reasoning with fewer thinking tokens per turn than Carbon. For that goal Google points Argon users to Neon: quality close to Carbon with faster responses and a lower token spend per turn (GA 2026-11-18; $3 / $15, below Carbon's $4 / $20; paid tier only; 1,048,576-token context) | `gemini-4-carbon` (strongest reasoning and Google's direct replacement for Argon; $4 / $20 / $0.20 cached since the introductory $2 / $10 ended on 2026-11-30; more thinking per turn), `gemini-helium` (the lower-latency choice, GA 2026-12-18, $1.50 / $7.50), `gemini-4-hydrogen` (Helium's predecessor at the same price; still works), `gemini-3.8-flash` (previous-generation Flash, $0.75 / $3.75 through 2026-12-31, then $1.50 / $7.50); `gemini-4-argon` still works but is [deprecated](#gemini-4-argon-deprecation-2026-12-01) — [models](https://aistudio.google.com/docs/models), [Neon](https://aistudio.google.com/docs/models/gemini-4-neon), [Helium](https://aistudio.google.com/docs/whats-new-gemini-helium), [deprecations](https://aistudio.google.com/docs/deprecations), [pricing](https://aistudio.google.com/docs/pricing) |
| Kimi | `kimi-k3.1-pro` | Kimi's flagship ($2 / $10, 1,048,576-token context); the K2 series closed to new users on 2026-10-31 and retires by the end of December 2026 | `kimi-k3.2-flash` ($0.30 / $1.20, [notes below](#kimi-k32-flash)), `kimi-k3.1-pro-highspeed` (2–3× faster, $4 / $20), `kimi-k3` ($3 / $15) — [quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart.md), [pricing](https://platform.kimi.ai/docs/pricing/chat.md) |

Prices are per 1M input / output tokens from the linked provider pages and change over time.

GPT-6.2 Sol replaces GPT-6.1 Sol as the OpenAI default: OpenAI positions it as its go-to model for
everyday work at an unchanged price, and medagent's request (Chat Completions without tools, with
no `reasoning_effort`, sampling parameters or `service_tier`) needs no change for either GPT-6.2
model. Set `OPENAI_MODEL=gpt-6.3-astra` (or `gpt-6.2-astra`) for the hardest cases. Cached input costs $0.10 (Sol) or
$0.40 (Astra) per 1M tokens and cache writes with 30-minute retention $2.50 or $10. Both GPT-6.2
models bill a request with more than 272K input tokens at twice the input and cache rates and 1.5×
the output rate for the whole request, and Batch costs half of Standard. `gpt-6.1-sol` and
`gpt-6-astra` remain available if you need to pin the previous models.

Gemini 4 Neon (`GOOGLE_MODEL=gemini-4-neon`), the Google default since 2026-12-06, sits between
Helium and Carbon. It is paid tier only (output prices include thinking tokens; Batch and Flex
$1.50 / $7.50; implicit context caching only, at $0.15 per 1M cached tokens, and since 2026-12-04
Gemini 4 implicit caches can persist on SSD for up to 12 hours at no extra fee), so with a
free-tier key its calls fail and the router falls back to the next provider. medagent sends no
`thinking_level`, so Neon runs at its default `high` (`low`, `medium` and `xhigh` are also
offered); its 65,536-token synchronous output cap is twice the default `LLM_MAX_OUTPUT_TOKENS`.

**Check data retention before switching to Claude Opus 5.6.** Opus 5.6 and Fable 5.2 require
30-day retention unless your organization qualifies for zero data retention under
[Anthropic's model-specific rules](https://platform.claude.com/docs/en/manage-claude/api-and-data-retention#model-specific-data-retention-requirements).
The Claude API rejects ineligible Opus 5.6 requests with HTTP 400. An existing
`ANTHROPIC_MODEL=claude-opus-5-5` pin stays in effect; the router's fallback order is unchanged.

For a faster Gemini, set `GOOGLE_MODEL=gemini-helium`. Google released
[Gemini Helium](https://aistudio.google.com/docs/whats-new-gemini-helium) on 2026-12-18 as the
successor to Gemini 4 Hydrogen at the same price, and reports better speed and output efficiency.
`GOOGLE_MODEL=gemini-4-hydrogen` still works, and Google lists no shutdown date for it.

- medagent sends no `thinking_level`, so Helium runs at its default `high`. It also offers
  `minimal`, `low`, `medium` and `xhigh`, which medagent has no setting for.
- Its default output cap is 65,536 tokens per request, twice the default `LLM_MAX_OUTPUT_TOKENS`.
  Input, thinking and output share one 1,048,576-token window.
- The default stays `gemini-4-neon`: the Gemini slot also answers differential diagnoses when
  Claude and OpenAI are unavailable, and Google positions Neon above Helium for complex work.
- `gemini-3.8-flash` keeps working and costs half as much until its price rises to Helium's on
  2027-01-01.

### Gemini API tiers and patient data

Do not send patient data to Gemini on the free tier (a `GOOGLE_API_KEY` whose project has no active
billing account), even after de-identification. Helium, Hydrogen and the Flash models accept such
keys, so a working call does not show that the key is paid. Under the
[Gemini API terms](https://ai.google.dev/gemini-api/terms#unpaid-services), Google uses free-tier
prompts and answers to improve its products, human reviewers may read them, and users are told not
to submit sensitive, confidential or personal information. (In the EEA, Switzerland and the UK the
paid-tier data terms apply to free use as well.) Use the free tier for synthetic cases only.

On the paid tier Google does not use prompts or answers to improve its products, but it logs them
for a limited time to detect abuse. A paid key alone does not make it acceptable to send patient
data: that needs your organization's approval and agreements. The same terms prohibit using the
API in clinical practice or to give medical advice.

If you pin an older Claude model, move now: Claude Sonnet 4.5 (`claude-sonnet-4-5-20250929`,
`claude-sonnet-4-5`) was retired on 2026-11-30, so requests to it return an error, and Claude Opus
4.5 (`claude-opus-4-5`), deprecated on 2026-11-23, retires from the Claude API on 2027-01-22. Their
current alternatives include `claude-sonnet-5-6` and the opt-in `claude-opus-5-6`
([model deprecations](https://platform.claude.com/docs/en/about-claude/model-deprecations),
[release notes](https://platform.claude.com/docs/en/release-notes/overview)).

### Gemini 4 Argon deprecation (2026-12-01)

Google deprecated Gemini 4 Argon (`gemini-4-argon`) on 2026-12-01
([changelog](https://aistudio.google.com/docs/changelog),
[deprecations](https://aistudio.google.com/docs/deprecations)). From **2026-12-15** it can no
longer be selected in AI Studio, and Google serves every API request to `gemini-4-argon` with
`gemini-4-carbon` at Carbon rates (the same $4 / $20 Standard price, API schema and rate limits).
medagent's Google default moved from Argon to Neon (see the table above for why Neon, not Carbon).

- `GOOGLE_MODEL=gemini-4-argon` is still accepted and sent unchanged; medagent does not rewrite it.
  From 2026-12-15 those calls are answered by Carbon, which may spend more thinking tokens per
  request and take longer.
- The Gemini adapter records the model version Gemini reports for each response (`modelVersion`),
  its token usage (thinking included) and its finish reason, so `model_used` in results and the
  audit log names the model that answered when Google serves a deprecated id with its replacement.
- To keep Argon's lower per-turn spend, use the default `gemini-4-neon`; to pick Google's direct
  replacement, set `GOOGLE_MODEL=gemini-4-carbon`. With Carbon, keep `LLM_MAX_OUTPUT_TOKENS` at
  32,768 or more, and if the logs show `reasoning_timeout`, raise `AGENT_REASONING_TIMEOUT` (90 s
  by default, the bound on the whole differential-diagnosis route, Gemini calls included) and
  `AGENT_TOTAL_TIMEOUT_SECONDS` with it.
- Related routing since 2026-12-01: Google serves `gemini-2.5-pro` requests with
  `gemini-3.8-flash` and `gemini-2.5-flash` requests with `gemini-3.5-flash-lite`, at the target
  model's rates; `gemini-2.5-flash-lite` is not deprecated.

### OpenAI healthcare model configurations (opt-in)

On 2026-11-24 OpenAI released
[healthcare model configurations](https://developers.openai.com/api/docs/pricing#healthcare-model-configurations)
for the Responses API, "pairing select OpenAI models with a harness tailored to clinical
questions" ([changelog](https://developers.openai.com/api/docs/changelog)). They are served on
`/v1/responses` only, so medagent calls the Responses API for exactly these IDs
(`OPENAI_HEALTHCARE_CONFIGURATIONS` in `src/medagent/config.py`) and keeps the Chat Completions
request, byte for byte, for every other OpenAI model. The default stays `gpt-6.2-sol`.

| `OPENAI_MODEL` | Base model (request rules) | Input / cached input / output per 1M tokens (≤272K input) |
|---|---|---|
| `gpt-6.2-sol-healthcare` | `gpt-6.2-sol` | $2 / $0.10 / $10 |
| `gpt-6.2-astra-healthcare` | `gpt-6.2-astra` | $8 / $0.40 / $40 |
| `gpt-6.1-sol-healthcare` | `gpt-6.1-sol` | $2 / $0.10 / $10 |
| `gpt-6-astra-healthcare` | `gpt-6-astra` | $10 / $1.00 / $50 |

These are the base models' rates; OpenAI lists them as promotional pricing available at least
through 2026-12-31, and longer requests use the long-context rates on the pricing page. To opt in:

```bash
OPENAI_MODEL=gpt-6.2-sol-healthcare
```

What the adapter sends (`OpenAIAdapter` in `src/medagent/llm/adapters.py`):

- `input`: the medagent system prompt as the first `developer` message, then the case as the
  `user` message. Not top-level `instructions`: from GPT-6.2 on, the Responses API appends them
  after `input`, so the safety constraints would follow the case text, and bills them uncached on
  every call. The [GPT-6.2 migration guide](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-6.2-astra)
  recommends a leading developer message for reusable instructions.
- `reasoning: {"effort": "medium"}`, OpenAI's recommended starting point. GPT-6.2 rejects `none`
  and `minimal`; GPT-6.1 Sol and GPT-6 Astra accept only `low` to `max`.
- `max_output_tokens` set to `LLM_MAX_OUTPUT_TOKENS` (reasoning tokens included).
- `store: false`. No `tools`, `tool_choice`, `include`, `instructions`, `previous_response_id`,
  `temperature`, `top_p` or `top_logprobs`, so the configuration's web search over medical sources
  never runs (see [SAFETY.md](SAFETY.md#openai-healthcare-model-configurations)).

The answer is the `output_text` of the final answer message: reasoning items and `commentary`
preambles are skipped, and usage is reported as prompt and completion tokens. A refusal, a failed
or unfinished response, or one without answer text raises an adapter error, so the router falls
back to the next provider, as when Claude returns no text. A cut-off answer is returned with finish
reason `length`, as on Chat Completions. Errors and logs name only a documented status, error code
or incomplete reason (anything else is reported as `unknown`) or the HTTP status, never model
output. Any other `*-healthcare` value, including a differently cased or
prefixed ID, stops startup with a validation error listing the supported IDs. The Responses path
needs `openai>=1.66.0`, the first SDK release with `client.responses`.

Prompt caching stays on (OpenAI enables it by default and `store: false` does not turn it off). On
GPT-5.6 and later models the default breakpoint follows the last user message, so a prompt of at
least 1,024 tokens, de-identified case included, can be written to the cache at 1.25× the input
rate with a 30-minute minimum lifetime
([prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)). medagent sets no
`prompt_cache_options`.

### Kimi K3.2 Flash

Moonshot added `kimi-k3.2-flash` to its open platform in December 2026 for high-volume and
latency-sensitive work ([quickstart](https://platform.kimi.ai/docs/guide/kimi-k3-2-flash-quickstart),
[pricing](https://platform.kimi.ai/docs/pricing/chat), checked on 2026-12-29). It costs $0.30 / $1.20
per 1M input / output tokens. Set `KIMI_MODEL=kimi-k3.2-flash` to use it for trying out prompts and
running synthetic cases cheaply. The default stays `kimi-k3.1-pro`: Moonshot recommends that model for
complex work, and nobody has compared the two on medagent's clinical prompts.

Flash always reasons before it answers. medagent sends no `reasoning_effort`, so it runs at `max`,
where Moonshot says it tends to overthink. Reasoning tokens are billed as output and share the
`LLM_MAX_OUTPUT_TOKENS` budget with the answer.

Since this release the Kimi adapter sends that budget as `max_completion_tokens`. It used to send
`max_tokens`, which Moonshot's [API reference](https://platform.kimi.ai/docs/api/chat) marks as
deprecated.

### Sampling-parameter compatibility

Current reasoning models fix or reject sampling parameters, so each adapter shapes its request
per model (`accepts_temperature()` in `src/medagent/llm/adapters.py`): the clinical
`temperature=0.1` is sent only where the provider allows it, and no adapter ever sends `top_p`,
`top_k`, `logprobs` or `top_logprobs`. Model families are matched on the final path segment of the
id, so a resource name such as `models/gemini-helium` is shaped like `gemini-helium`. Apart
from the OpenAI [healthcare model configurations](#openai-healthcare-model-configurations-opt-in)
(reasoning effort `medium` on the Responses API), no adapter sends a thinking or reasoning-effort
setting, so each model keeps its default. The
OpenAI adapter also sends no tools or `service_tier`: GPT-6.2 supports tool calling only through
the Responses API and offers no Flex processing. Switching to any model below cannot trigger a
sampling-parameter `400`.

| Family | Provider rule | medagent |
|---|---|---|
| Claude (every model) | `400` for `temperature`, `top_p` or `top_k` on every model since API version 2026-10-21. Claude Opus 5.6, Sonnet 5.6 and Fable 5.2 use always-on adaptive thinking; `output_config.effort` controls effort | never sent; `thinking` is omitted too |
| OpenAI GPT-5+/o-series | `temperature`, `top_p`, `top_logprobs` (and `logprobs` on Chat Completions) rejected unless reasoning effort is `none`. GPT-6.2 Sol / GPT-6.2 Astra reject `none` (OpenAI: use `low` instead of `none` or `minimal`), so they never accept these parameters; GPT-6.1 Sol / GPT-6 Astra support only `low`…`max`, GPT-6.1 Terra / GPT-6 Luna accept `none` | omitted (no `reasoning_effort` is sent, so the model default applies); budget sent as `max_completion_tokens`. Healthcare configurations: Responses API with `reasoning.effort` `medium` and `max_output_tokens` |
| Every Gemini model after 2.x (incl. `gemini-3.8-flash`, `gemini-4-carbon`, `gemini-4-neon`, `gemini-helium`, `gemini-4-hydrogen`, the deprecated `gemini-4-argon` and aliases such as `gemini-flash-latest`) | Google says to remove `temperature`, `top_p` and `top_k`; in-range `temperature` and `top_p` values are ignored. Default thinking level is `medium` on Carbon (and Argon) and `high` on Neon, Helium and Hydrogen (Helium offers `minimal` to `xhigh`; Neon and Hydrogen `low` to `xhigh`) | omitted; no thinking config is sent |
| Kimi K2.6 / K2.7 / K3 series | `temperature` is fixed (`1.0`; `kimi-k2.6` uses `0.6` with thinking off); other values return an error (`reasoning_effort` `low`/`high`/`max` is the K3 knob; `kimi-k3.2-flash` also takes `medium` and `xhigh`; the default is `max`) | omitted |
| Older models (e.g. `gpt-4.1`, Gemini 2.5) | Accept sampling parameters. From 2026-12-01 Google serves `gemini-2.5-pro` requests with `gemini-3.8-flash` (and `gemini-2.5-flash` with `gemini-3.5-flash-lite`), which ignore the temperature. Kimi's `moonshot-v1` and original K2 preview models are already retired | `temperature=0.1` |

Sources: Anthropic [sampling parameters](https://platform.claude.com/docs/en/build-with-claude/thinking.md),
[Claude Fable 5.2](https://platform.claude.com/docs/en/models/fable-5-2/whats-new-fable-5-2),
[Claude Opus 5.6 request requirements](https://platform.claude.com/docs/en/models/opus-5-6/migration-guide#request-requirements) and
[effort](https://platform.claude.com/docs/en/build-with-claude/effort.md); OpenAI
[GPT-6 unsupported parameters](https://developers.openai.com/api/docs/guides/latest-model/gpt-6-astra.md)
and [Using GPT-6.2](https://developers.openai.com/api/docs/guides/latest-model?model=gpt-6.2-astra);
Google [Gemini 4 Neon](https://aistudio.google.com/docs/whats-new-gemini-4-neon),
[Gemini Helium migration checklist](https://aistudio.google.com/docs/whats-new-gemini-helium#migration-checklist),
[latest models](https://aistudio.google.com/docs/latest-model) and
[Gemini 2.5 routing](https://aistudio.google.com/docs/models#gemini-25-pro); Kimi
[parameter reference](https://platform.kimi.ai/docs/api/models-overview).

Reasoning and thinking tokens count against the completion budget, so `LLM_MAX_OUTPUT_TOKENS`
defaults to 32,768. Google recommends at least that for Gemini 4 Carbon (which serves
`gemini-4-argon` requests from 2026-12-15), and it is also Carbon's per-hop cap for non-streaming
calls (Neon, Helium and Hydrogen: 65,536), so a default request completes in one hop; GPT-6.2 Sol and Astra
allow up to 128,000 output tokens. Lower it only for older models with smaller output limits.
Claude calls pass `AGENT_REASONING_TIMEOUT` as an explicit client timeout, which the Anthropic SDK
requires before it accepts a non-streaming budget this large; Gemini calls have no client timeout
of their own and are bounded, like the rest of the differential-diagnosis route, by the reasoning
engine's `AGENT_REASONING_TIMEOUT`. Thinking blocks are never returned as the answer: the adapter
joins the text blocks, and a response with no text raises an adapter error so the router falls
back. The Gemini adapter reports the serving model version, prompt and completion tokens (thinking
included) and Gemini's own finish reason (`max_tokens` when the budget cut the answer off).

## External APIs

| Variable | Required | Description |
|---|---|---|
| `PUBMED_API_KEY` | Optional | NCBI API key (raises rate limit from 3 to 10 req/s) |
| `PUBMED_EMAIL` | Optional | Required by NCBI ToS for unauthenticated requests |
| `OPENFDA_API_KEY` | Optional | OpenFDA API key (extends rate limits) |

## Database

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/audit.db` | SQLAlchemy async DB URL |

For production, use PostgreSQL:
```
DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/medagent
```

## Agent Behaviour

| Variable | Default | Description |
|---|---|---|
| `AGENT_CONFIDENCE_THRESHOLD` | `0.6` | Minimum confidence before ESCALATE |
| `AGENT_TOTAL_TIMEOUT_SECONDS` | `120` | Hard wall-clock cap per run |
| `AGENT_ENTITY_EXTRACTION_TIMEOUT` | `10` | Extraction stage timeout |
| `AGENT_RETRIEVAL_TIMEOUT` | `20` | Per-source retrieval timeout |
| `AGENT_REASONING_TIMEOUT` | `90` | LLM reasoning call timeout |

## Knowledge Base

| Variable | Default | Description |
|---|---|---|
| `KB_EMBEDDING_PATH` | `./data/biowordvec_pubmed_mesh_200d.bin` | Path to BioWordVec embeddings (optional) |
| `KB_INDEX_PATH` | `./data/kb_index/` | Path to the local KB index directory |

The local KB requires a `docs.jsonl` file in `KB_INDEX_PATH`. Build the sample index with:
```bash
python scripts/ingest_kb.py --sample
```

## API Server

| Variable | Default | Description |
|---|---|---|
| `API_HOST` | `127.0.0.1` | Bind host |
| `API_PORT` | `8000` | Bind port |
| `API_WORKERS` | `1` | Uvicorn workers (increase for production) |
| `LOG_LEVEL` | `INFO` | Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

## Security

| Variable | Default | Description |
|---|---|---|
| `PII_HASH_SALT` | `insecure-default-change-me` | HMAC-SHA256 salt for PII hashing |

**Always change `PII_HASH_SALT` in production.** Generate a secure value with:
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

## MCP Server

`medagent-mcp` reads these from the process environment (set them in the MCP host's `env` block;
they are not loaded from `.env`). It also uses `PII_HASH_SALT` above to hash patient references.

| Variable | Flag | Default | Description |
|---|---|---|---|
| `MEDAGENT_MCP_AUDIT_LOG` | `--audit-log PATH` | unset (off) | Append one JSON line per `tools/call` (hashes and counts only) |
| `MEDAGENT_MCP_LOG_LEVEL` | `--log-level LEVEL` | `WARNING` | STDERR log level; STDOUT is reserved for JSON-RPC |

See [docs/guides/MCP_SERVER_GUIDE.md](docs/guides/MCP_SERVER_GUIDE.md).

## CDS Hooks

The HL7 CDS Hooks 2.0 services under `/cds-services` are part of the API server and read these
settings from the environment or `.env`. They also use `PII_HASH_SALT` (hashed patient, user and
`hookInstance` ids in the audit trail) and `DATABASE_URL` (the `cds_hooks_audit` table).

| Variable | Default | Description |
|---|---|---|
| `MEDAGENT_CDS_HOOKS_CORS_ORIGINS` | empty (no CORS) | Comma-separated browser origins allowed to call `/cds-services` (CORS opt-in), e.g. `https://sandbox.cds-hooks.org`. Each entry must be `scheme://host[:port]`; wildcards and paths are rejected at startup. Applies to `/cds-services` paths only — the rest of the API keeps its app-wide CORS policy. |

The services do not verify CDS Hooks JWTs: run them only in research sandboxes, behind a gateway that
terminates TLS and authenticates the CDS client. See
[docs/guides/CDS_HOOKS_GUIDE.md](docs/guides/CDS_HOOKS_GUIDE.md).

## Evaluation

| Variable | Default | Description |
|---|---|---|
| `MEDQA_DATA_PATH` | `./data/medqa_usmle_4_options_test.jsonl` | MedQA test file |
| `DRUGBANK_TEST_PATH` | `./data/drugbank_interactions_test.json` | DrugBank test file |
| `EVAL_MAX_SAMPLES` | `100` | Maximum samples for benchmark runs |

### Rubric evaluation

`python -m medagent.evals` (and `scripts/eval_rubric.py`) is controlled by command-line flags. Two
parts also load the settings on this page from the environment and `.env`: `calibration` uses
`AGENT_CONFIDENCE_THRESHOLD`, to show what the threshold of the API lets through
([guide](docs/guides/CALIBRATION_GUIDE.md)), and the offline pipeline (`generate`,
`run --generate-offline`) loads them because it runs medagent's own modules. All settings are checked
when they are loaded, so any invalid one, for example `API_PORT=bad`, stops these commands with exit
code 2 and the name of the setting. The other commands read no settings.

`--generate-offline` builds its own offline pipeline (regex entity extraction, no retrieval, no LLM
providers), so LLM keys in `.env` do not change its answers.

| Flag | Default | Description |
|---|---|---|
| `--output` | `results/rubric_eval` | Report prefix: `.json`, `.md` and generated `.responses.jsonl` files (git-ignored under `results/`) |
| `--bootstrap-samples` | `1000` | Bootstrap resamples for the CI (0-100,000; `0` disables it) |
| `--seed` | `0` | Bootstrap seed (non-negative) |
| `--confidence` | `0.95` | Confidence level of the interval |
| `--fail-under` | off | Exit 1 when any configuration scores below this value (CI gate) |
| `--log-level` | `ERROR` | medagent's stderr log level; logs never carry prompt or answer text |

Full reference: [docs/guides/RUBRIC_EVAL_GUIDE.md](docs/guides/RUBRIC_EVAL_GUIDE.md).
