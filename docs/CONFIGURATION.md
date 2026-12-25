# Configuration Reference

The maintained configuration reference lives at [`../CONFIGURATION.md`](../CONFIGURATION.md).

For a key-free check of validation, fallback and `last_model_used`, see
[Test router fallback offline](OFFLINE_ROUTING.md).

Use that root document for:

- LLM key and model settings (defaults: GPT-6.2 Sol, Claude Opus 5.5, Gemini 4 Neon, Kimi K3.1 Pro; alternatives such as GPT-6.3 Astra, Claude Opus 5.6, Fable 5.2, Gemini 4 Carbon and Gemini Helium; Claude data retention requirements; the Gemini 4 Argon deprecation and its 2026-12-15 routing to Gemini 4 Carbon; the opt-in OpenAI healthcare model configurations on the Responses API), the Kimi endpoint, the completion budget, and sampling-parameter compatibility.
- PubMed, OpenFDA, database, API server, and local knowledge-base settings.
- Safety-sensitive production settings such as `PII_HASH_SALT`, confidence thresholds, and agent timeouts.
- The opt-in CORS allow-list for the HL7 CDS Hooks service (`MEDAGENT_CDS_HOOKS_CORS_ORIGINS`); see [`guides/CDS_HOOKS_GUIDE.md`](guides/CDS_HOOKS_GUIDE.md).

For setup steps, see [`../QUICKSTART.md`](../QUICKSTART.md). For safety controls and research-use constraints, see [`../SAFETY.md`](../SAFETY.md).
