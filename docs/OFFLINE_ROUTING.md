# Test router fallback offline

> **RESEARCH USE ONLY. Not for clinical use.** Use synthetic labels only.

Which adapter supplied the accepted answer? `llm_routed` records a completion **before**
validation. This check makes the first adapter return a response that is too short, then
checks which model the router reports after fallback and after a second, failed request.

## Run the check

Use a POSIX shell with the project installed in an activated Python 3.10–3.12 environment
([local installation, step 1](../QUICKSTART.md#1-clone-and-install)). Installation may need
network access. Run the following from a directory without a `.env` file: `env -i` isolates
the child process from exported settings, but [settings](../src/medagent/config.py) also
load `.env` on import.

The [router](../src/medagent/llm/router.py) gets only two in-memory fakes, not the live
adapters from `MedicalRouter.from_settings()`. No keys, server, database or retrieval are
needed. Do not substitute `/analyze`: blank LLM keys do not disable external retrieval.

```sh
env -i PATH="$PATH" python - <<'PY'
import asyncio
from unittest.mock import create_autospec

from medagent.llm.base import BaseLLMAdapter, LLMAdapterError, LLMResponse
from medagent.llm.router import MedicalRouter


async def check():
    first = create_autospec(BaseLLMAdapter, instance=True)
    backup = create_autospec(BaseLLMAdapter, instance=True)
    first.complete.return_value = LLMResponse(content="ok", model="fixture-a")
    backup.complete.return_value = LLMResponse(content="Synthetic label: blue", model="fixture-b")
    router = MedicalRouter(google=first, openai=backup)
    prompt = "Synthetic label 01"

    result = await router.route_entity_resolution(prompt)
    first.complete.assert_awaited_once_with(prompt)
    backup.complete.assert_awaited_once_with(prompt)
    assert result == "Synthetic label: blue"
    assert router.last_model_used == "openai/fixture-b"
    print("fallback:", router.last_model_used)

    backup.complete.side_effect = LLMAdapterError("fixture unavailable")
    try:
        await router.route_entity_resolution(prompt)
    except LLMAdapterError:
        assert router.last_model_used is None
        print("all failed:", router.last_model_used)
    else:
        raise AssertionError("Expected both adapters to fail")


asyncio.run(check())
PY
```

## Read the result

Expect exit status zero and these two lines interleaved with router logs:

```text
fallback: openai/fixture-b
all failed: None
```

1. Entity resolution tries the Google slot first. `llm_validation_failed` is expected:
   `ok` is below the [validator's](../src/medagent/llm/validator.py) ten-character minimum.
   The OpenAI slot supplies the accepted text. Both names are routing slots, not network calls.
2. The first reply is still too short and the backup now raises `LLMAdapterError`.
   Expect `llm_adapter_failed`. The router clears the previous winner rather than attributing
   the failed request to `fixture-b`.

This exercises internal text routing, not a user-facing report. Keep the
[mandatory disclaimer](../SAFETY.md#31-mandatory-disclaimer) intact on research outputs.

## Troubleshooting

- **Import error or `python` not found:** activate the environment used for installation.
  The command keeps its `PATH` but deliberately drops `PYTHONPATH`.
- **Settings error before any log line:** check the working directory for `.env`. Run from
  a clean directory with the same environment activated; do not print or edit credentials.
- **The backup was never awaited:** keep the short first reply and use `route_entity_resolution`.
  A valid first reply ends the search. `available_providers()` lists registered adapters,
  not their task-specific order or whether their credentials work.

## Provider names versus project defaults

The provider pages below were checked on 2026-12-24 (Pacific time). They describe hosted
models, not a support guarantee. The [project defaults and overrides](../CONFIGURATION.md#llm-model-overrides)
and [adapter tests](../tests/unit/llm/test_adapters.py) describe what this checkout configures
and tests. This offline check verifies neither live model access nor SDK compatibility.

| Provider documentation | Project default | Documented alternative |
| --- | --- | --- |
| [OpenAI: GPT-6.3 Astra](https://developers.openai.com/api/docs/models) | `gpt-6.2-sol` | `gpt-6.3-astra` |
| [Anthropic: Claude Opus 5.6 and Fable 5.2](https://platform.claude.com/docs/en/models/overview) | `claude-opus-5-5` | `claude-opus-5-6`, `claude-fable-5-2` (check retention terms first) |
| [Google: Gemini 4 Carbon, Neon and Helium](https://ai.google.dev/gemini-api/docs/models) | `gemini-4-neon` | `gemini-4-carbon`, `gemini-helium` |
| [Kimi: K3.1 Pro](https://platform.kimi.ai/docs/guide/kimi-k3-1-pro-quickstart.md) | `kimi-k3.1-pro` | `kimi-k3.1-pro-highspeed` |
