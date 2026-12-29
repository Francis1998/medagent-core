"""Concrete LLM adapter implementations.

Each adapter wraps one provider's official Python SDK behind the
BaseLLMAdapter interface. SDKs are imported lazily inside each method so
that the module can be imported even when only a subset of SDKs are
installed (the CI environment may lack all vendor packages).
"""

from __future__ import annotations

import re
from typing import Any, cast

from medagent.config import openai_healthcare_base_model, settings
from medagent.llm.base import BaseLLMAdapter, LLMAdapterError, LLMResponse
from medagent.logging_config import describe_exception, exception_fields, get_logger
from medagent.safety.disclaimer import MEDICAL_SYSTEM_PROMPT

logger = get_logger(__name__)

# Providers that never receive sampling parameters: Anthropic returns 400 for
# temperature, top_p or top_k on every model since API version 2026-10-21 (and on
# the Claude 5.5 family and Claude Fable 5.x for any non-default value).
_NO_SAMPLING_PROVIDERS = frozenset({"anthropic"})

# Model families whose APIs reject or ignore a caller-set temperature: OpenAI
# GPT-5+/o-series reasoning models (the adapter never sends reasoning effort
# "none", the only setting that allows sampling parameters; GPT-6.2 Astra and Sol
# reject "none" outright, so they never accept them), every Gemini model after 2.x
# (sampling parameters ignored; Google says to remove them), and Kimi K2.6/K2.7/K3 (fixed at
# 1.0, other values return an error). Newer Gemini ids need not carry a version number
# (``gemini-helium``, ``gemini-flash-latest``), so the older 1.x and 2.x ids are the exception.
_FIXED_SAMPLING_MODELS: dict[str, re.Pattern[str]] = {
    "openai": re.compile(r"^(gpt-[5-9]|o\d)"),
    "google": re.compile(r"^gemini-(?![12](\.\d+)?(-|$))"),
    "kimi": re.compile(r"^kimi-k(2\.[67]|[3-9])"),
}


def accepts_temperature(provider: str, model: str) -> bool:
    """Return whether ``model`` accepts a caller-set sampling temperature.

    Args:
        provider: Adapter provider name (``openai``, ``anthropic``, ``google``, ``kimi``).
        model: Provider model identifier. Resource names such as
            ``models/gemini-helium`` are matched on their final path segment.

    Returns:
        False for providers and model families that fix their sampling
        parameters, so the temperature must be omitted from the request.
    """
    if provider in _NO_SAMPLING_PROVIDERS:
        return False
    pattern = _FIXED_SAMPLING_MODELS.get(provider)
    model_id = model.strip().lower().rsplit("/", 1)[-1]
    return pattern is None or pattern.match(model_id) is None


# ---------------------------------------------------------------------------
# OpenAI (GPT)
# ---------------------------------------------------------------------------

# Reasoning effort for healthcare model configurations. OpenAI's GPT-6.2 guidance: start with
# "medium", and never send "none" or "minimal" (rejected; use "low"). The other base models,
# GPT-6.1 Sol and GPT-6 Astra, accept only "low" to "max", so "medium" suits all four.
_HEALTHCARE_REASONING_EFFORT = "medium"

# Responses API ``incomplete_details.reason`` -> the Chat Completions ``finish_reason`` it matches.
_INCOMPLETE_FINISH_REASONS = {"max_output_tokens": "length", "content_filter": "content_filter"}

# Documented values of the Responses API fields that adapter errors and finish reasons quote.
# The SDK builds responses without validation, so any other value (from a proxy behind
# OPENAI_BASE_URL, say) is reported as "unknown": adapter errors are logged, never response text.
_RESPONSE_STATUSES = frozenset(
    {"completed", "incomplete", "failed", "in_progress", "cancelled", "queued"}
)
_INCOMPLETE_REASONS = frozenset({"max_output_tokens", "content_filter", "max_messages", "steered"})
_RESPONSE_ERROR_CODES = frozenset(
    {
        "server_error", "rate_limit_exceeded", "invalid_prompt", "data_residency_mismatch",
        "bio_policy", "misalignment_policy_violation", "vector_store_timeout", "invalid_image",
        "invalid_image_format", "invalid_base64_image", "invalid_image_url", "image_too_large",
        "image_too_small", "image_parse_error", "image_content_policy_violation",
        "invalid_image_mode", "image_file_too_large", "unsupported_image_media_type",
        "empty_image_file", "failed_to_download_image", "image_file_not_found",
    }
)  # fmt: skip


def _documented(value: Any, allowed: frozenset[str]) -> str:
    """Return ``value`` if it is one of the ``allowed`` strings, otherwise ``"unknown"``."""
    return value if isinstance(value, str) and value in allowed else "unknown"


class OpenAIAdapter(BaseLLMAdapter):
    """OpenAI adapter using the official ``openai`` SDK, with two request paths.

    Most models use Chat Completions without tools and send no ``reasoning_effort`` or
    ``service_tier``, so they stay valid for GPT-6.2, which rejects effort ``none``,
    requires the Responses API for tool calling and has no Flex processing.

    The OpenAI healthcare model configurations (``OPENAI_HEALTHCARE_CONFIGURATIONS`` in
    ``medagent.config``) are served by the Responses API only, so they use it: same system
    prompt and budget, no tools (so no web search), ``store`` false and a fixed reasoning effort.

    Args:
        api_key: OpenAI API key.
        model: Model identifier (e.g. ``gpt-6.2-sol``).

    Raises:
        ValueError: If ``model`` is an unknown ``*-healthcare`` identifier.
    """

    def __init__(
        self,
        api_key: str = "",
        model: str = "",
    ) -> None:
        self._api_key = _normalize_api_key(api_key or settings.openai_api_key)
        self._model = model or settings.openai_model
        self._healthcare_base_model = openai_healthcare_base_model(self._model)

    @property
    def provider_name(self) -> str:
        """Return the provider identifier string."""
        return "openai"

    async def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Run an OpenAI chat completion, or a Responses call for a healthcare configuration.

        Args:
            prompt: User message content.
            system_prompt: Override system instruction.
            max_tokens: Completion budget, including reasoning tokens.
            temperature: Sampling temperature; omitted for reasoning models.

        Returns:
            LLMResponse with the generated text.

        Raises:
            LLMAdapterError: On OpenAI API errors, and for a healthcare configuration's
                refusal, failed or unfinished response, or response without answer text.
        """
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise LLMAdapterError("openai package not installed") from exc

        if not self._api_key:
            raise LLMAdapterError("OPENAI_API_KEY is not set")

        client = AsyncOpenAI(api_key=self._api_key)
        sys_msg = system_prompt or MEDICAL_SYSTEM_PROMPT
        if self._healthcare_base_model is not None:
            return await self._complete_with_responses(
                client, prompt, sys_msg, max_tokens or settings.llm_max_output_tokens
            )
        request: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt},
            ],
            "max_completion_tokens": max_tokens or settings.llm_max_output_tokens,
        }
        if accepts_temperature(self.provider_name, self._model):
            request["temperature"] = temperature

        try:
            response = await client.chat.completions.create(**request)
        except Exception as exc:
            logger.error("openai_api_error", **exception_fields(exc))
            raise LLMAdapterError(f"OpenAI API error ({describe_exception(exc)})") from exc

        choice = response.choices[0]
        return LLMResponse(
            content=choice.message.content or "",
            model=response.model,
            prompt_tokens=response.usage.prompt_tokens if response.usage else 0,
            completion_tokens=response.usage.completion_tokens if response.usage else 0,
            finish_reason=choice.finish_reason or "unknown",
        )

    async def _complete_with_responses(
        self, client: Any, prompt: str, system_prompt: str, max_output_tokens: int
    ) -> LLMResponse:
        """Run a healthcare model configuration through the Responses API, its only endpoint.

        The system prompt is the leading ``developer`` input item rather than top-level
        ``instructions``: from GPT-6.2 on, the Responses API appends ``instructions`` after
        ``input`` and bills them uncached, so the safety constraints would follow the case
        text instead of preceding it as on Chat Completions. No tools are sent, so the
        configuration's medical web search never runs; ``store`` is false, so the response is
        not kept for retrieval or chaining; sampling parameters are never sent.

        Args:
            client: ``openai.AsyncOpenAI`` client.
            prompt: User message content.
            system_prompt: System instruction.
            max_output_tokens: Completion budget, including reasoning tokens.

        Returns:
            LLMResponse with the answer text.

        Raises:
            LLMAdapterError: On API errors and on responses without a usable answer.
        """
        request: dict[str, Any] = {
            "model": self._model,
            "input": [
                {"role": "developer", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "max_output_tokens": max_output_tokens,
            "reasoning": {"effort": _HEALTHCARE_REASONING_EFFORT},
            "store": False,
        }
        try:
            response = await client.responses.create(**request)
        except Exception as exc:
            logger.error("openai_api_error", **exception_fields(exc))
            raise LLMAdapterError(f"OpenAI API error ({describe_exception(exc)})") from exc
        return _responses_llm_response(response, self._model)


def _responses_llm_response(response: Any, requested_model: str) -> LLMResponse:
    """Map a Responses API result onto the LLMResponse a Chat Completions call returns.

    Only ``output_text`` parts of answer messages form the content: reasoning items and
    ``commentary`` messages (intermediate preambles) are not the answer. A failed or
    unfinished response, a refusal, or no answer text raises LLMAdapterError so the router
    falls back, as for a Claude response without text. Errors name only a documented status,
    error code or incomplete reason (anything else is ``unknown``), never model output.

    Args:
        response: ``openai.types.responses.Response``.
        requested_model: Configured model, used if the response names none.

    Returns:
        LLMResponse with the answer text, token usage and a Chat Completions finish reason.

    Raises:
        LLMAdapterError: As described above.
    """
    status = _documented(response.status or "completed", _RESPONSE_STATUSES)
    if status == "failed":
        code = _documented(getattr(response.error, "code", None), _RESPONSE_ERROR_CODES)
        raise LLMAdapterError(f"OpenAI response failed (code={code})")
    if status not in ("completed", "incomplete"):
        raise LLMAdapterError(f"OpenAI response did not finish (status={status})")

    parts = [
        part
        for item in response.output or []
        if item.type == "message" and getattr(item, "phase", None) != "commentary"
        for part in item.content
    ]
    if any(part.type == "refusal" for part in parts):
        raise LLMAdapterError("OpenAI declined the request (refusal)")
    text = "".join(part.text for part in parts if part.type == "output_text")
    reason = _documented(getattr(response.incomplete_details, "reason", None), _INCOMPLETE_REASONS)
    if not text:
        raise LLMAdapterError(f"OpenAI returned no text content (status={status}, reason={reason})")

    usage = response.usage
    return LLMResponse(
        content=text,
        model=response.model or requested_model,
        prompt_tokens=usage.input_tokens if usage else 0,
        completion_tokens=usage.output_tokens if usage else 0,
        finish_reason=(
            "stop" if status == "completed" else _INCOMPLETE_FINISH_REASONS.get(reason, reason)
        ),
    )


# ---------------------------------------------------------------------------
# Anthropic (Claude)
# ---------------------------------------------------------------------------


class AnthropicAdapter(BaseLLMAdapter):
    """Anthropic Messages API adapter for Claude models.

    Args:
        api_key: Anthropic API key.
        model: Claude model identifier.
    """

    def __init__(
        self,
        api_key: str = "",
        model: str = "",
    ) -> None:
        self._api_key = _normalize_api_key(api_key or settings.anthropic_api_key)
        self._model = model or settings.anthropic_model

    @property
    def provider_name(self) -> str:
        """Return the provider identifier string."""
        return "anthropic"

    async def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Run a Claude completion via the Anthropic Messages API.

        Args:
            prompt: User message.
            system_prompt: Override system instruction.
            max_tokens: Completion budget, including reasoning/thinking tokens.
            temperature: Accepted for interface compatibility but never sent: Claude
                returns 400 for temperature, top_p or top_k (see ``accepts_temperature``).

        Returns:
            LLMResponse with Claude's output.

        Raises:
            LLMAdapterError: On Anthropic API errors.
        """
        try:
            import anthropic
        except ImportError as exc:
            raise LLMAdapterError("anthropic package not installed") from exc

        if not self._api_key:
            raise LLMAdapterError("ANTHROPIC_API_KEY is not set")

        # An explicit timeout bounds each call by the reasoning stage and is required by
        # the SDK for large non-streaming budgets (it rejects them without one).
        client = anthropic.AsyncAnthropic(
            api_key=self._api_key, timeout=float(settings.agent_reasoning_timeout)
        )
        sys_msg = system_prompt or MEDICAL_SYSTEM_PROMPT

        request: dict[str, Any] = {
            "model": self._model,
            "max_tokens": max_tokens or settings.llm_max_output_tokens,
            "system": sys_msg,
            "messages": [{"role": "user", "content": prompt}],
        }

        try:
            response = await client.messages.create(**request)
        except Exception as exc:
            logger.error("anthropic_api_error", **exception_fields(exc))
            raise LLMAdapterError(f"Anthropic API error ({describe_exception(exc)})") from exc

        # Thinking models return thinking blocks before the answer; keep text blocks only.
        text = "".join(
            block.text
            for block in response.content
            if isinstance(getattr(block, "text", None), str)
        )
        if not text:
            raise LLMAdapterError(
                f"Anthropic returned no text content (stop_reason={response.stop_reason})"
            )
        return LLMResponse(
            content=text,
            model=response.model,
            prompt_tokens=response.usage.input_tokens,
            completion_tokens=response.usage.output_tokens,
            finish_reason=response.stop_reason or "unknown",
        )


# ---------------------------------------------------------------------------
# Google (Gemini)
# ---------------------------------------------------------------------------


class GoogleAdapter(BaseLLMAdapter):
    """Google Generative AI adapter for Gemini models.

    Args:
        api_key: Google AI API key.
        model: Gemini model identifier.
    """

    def __init__(
        self,
        api_key: str = "",
        model: str = "",
    ) -> None:
        self._api_key = _normalize_api_key(api_key or settings.google_api_key)
        self._model = model or settings.google_model

    @property
    def provider_name(self) -> str:
        """Return the provider identifier string."""
        return "google"

    async def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Run a Gemini generation request.

        Args:
            prompt: User prompt text.
            system_prompt: Override system instruction.
            max_tokens: Completion budget, including reasoning/thinking tokens.
            temperature: Sampling temperature; omitted for models that fix it.

        Returns:
            LLMResponse with Gemini's output.

        Raises:
            LLMAdapterError: On Google API errors.
        """
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise LLMAdapterError("google-genai package not installed") from exc

        if not self._api_key:
            raise LLMAdapterError("GOOGLE_API_KEY is not set")

        genai_module = cast(Any, genai)
        types_module = cast(Any, types)
        sys_msg = system_prompt or MEDICAL_SYSTEM_PROMPT

        try:
            client = genai_module.Client(api_key=self._api_key)
            response = await client.aio.models.generate_content(
                model=self._model,
                contents=prompt,
                config=types_module.GenerateContentConfig(
                    system_instruction=sys_msg,
                    max_output_tokens=max_tokens or settings.llm_max_output_tokens,
                    temperature=(
                        temperature
                        if accepts_temperature(self.provider_name, self._model)
                        else None
                    ),
                ),
            )
        except Exception as exc:
            logger.error("google_api_error", **exception_fields(exc))
            raise LLMAdapterError(f"Google API error ({describe_exception(exc)})") from exc

        return _gemini_llm_response(response, self._model)


def _gemini_llm_response(response: Any, requested_model: str) -> LLMResponse:
    """Map a Gemini ``generate_content`` result onto an LLMResponse.

    ``model`` is the version Gemini reports as having served the request (``modelVersion``),
    which can differ from the requested id: Google serves deprecated models with their
    replacements (``gemini-4-argon`` with ``gemini-4-carbon`` from 2026-12-15), so the router's
    ``model_used`` audit field names the model that answered. Completion tokens include
    thinking tokens, which Gemini bills as output, and the finish reason is Gemini's own,
    lower-cased (``max_tokens`` for an answer cut off by the budget). A field the response
    does not report falls back to the requested model, zero tokens or ``unknown``: Gemini
    leaves the finish reason empty while an answer is unfinished.

    Args:
        response: ``google.genai.types.GenerateContentResponse``.
        requested_model: Configured model, used if the response names none.

    Returns:
        LLMResponse with the answer text, serving model, token usage and finish reason.
    """
    served_model = getattr(response, "model_version", None)
    usage = getattr(response, "usage_metadata", None)
    candidates = getattr(response, "candidates", None)
    first = candidates[0] if isinstance(candidates, list) and candidates else None
    reason = getattr(first, "finish_reason", None)
    reason = getattr(reason, "value", reason)
    return LLMResponse(
        content=getattr(response, "text", "") or "",
        model=served_model if isinstance(served_model, str) and served_model else requested_model,
        prompt_tokens=_token_count(usage, "prompt_token_count"),
        completion_tokens=(
            _token_count(usage, "candidates_token_count")
            + _token_count(usage, "thoughts_token_count")
        ),
        finish_reason=reason.lower() if isinstance(reason, str) and reason else "unknown",
    )


def _token_count(usage: Any, field: str) -> int:
    """Return the ``field`` token count from Gemini usage metadata, or 0 if not reported."""
    count = getattr(usage, field, None)
    return count if isinstance(count, int) else 0


# ---------------------------------------------------------------------------
# Kimi / Moonshot
# ---------------------------------------------------------------------------


class KimiAdapter(BaseLLMAdapter):
    """Kimi (Moonshot AI) adapter using OpenAI-compatible REST interface.

    Args:
        api_key: Kimi API key.
        model: Moonshot model identifier.
        base_url: OpenAI-compatible endpoint; defaults to ``settings.kimi_base_url``.
    """

    def __init__(
        self,
        api_key: str = "",
        model: str = "",
        base_url: str = "",
    ) -> None:
        self._api_key = _normalize_api_key(api_key or settings.kimi_api_key)
        self._model = model or settings.kimi_model
        self._base_url = base_url or settings.kimi_base_url

    @property
    def provider_name(self) -> str:
        """Return the provider identifier string."""
        return "kimi"

    async def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Run a Kimi chat completion via the OpenAI-compatible API.

        Args:
            prompt: User message.
            system_prompt: Override system instruction.
            max_tokens: Completion budget, including reasoning/thinking tokens.
            temperature: Sampling temperature; omitted for models that fix it.

        Returns:
            LLMResponse with Kimi's output.

        Raises:
            LLMAdapterError: On Kimi API errors.
        """
        try:
            from openai import AsyncOpenAI
        except ImportError as exc:
            raise LLMAdapterError("openai package not installed (required for Kimi)") from exc

        if not self._api_key:
            raise LLMAdapterError("KIMI_API_KEY is not set")

        client = AsyncOpenAI(api_key=self._api_key, base_url=self._base_url)
        sys_msg = system_prompt or MEDICAL_SYSTEM_PROMPT
        request: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt},
            ],
            # Moonshot deprecates ``max_tokens`` in favour of this field.
            "max_completion_tokens": max_tokens or settings.llm_max_output_tokens,
        }
        if accepts_temperature(self.provider_name, self._model):
            request["temperature"] = temperature

        try:
            response = await client.chat.completions.create(**request)
        except Exception as exc:
            logger.error("kimi_api_error", **exception_fields(exc))
            raise LLMAdapterError(f"Kimi API error ({describe_exception(exc)})") from exc

        choice = response.choices[0]
        return LLMResponse(
            content=choice.message.content or "",
            model=response.model,
            prompt_tokens=response.usage.prompt_tokens if response.usage else 0,
            completion_tokens=response.usage.completion_tokens if response.usage else 0,
            finish_reason=choice.finish_reason or "unknown",
        )


def _normalize_api_key(api_key: str) -> str:
    """Normalize provider API keys so blank values are treated as missing."""
    return api_key.strip()
