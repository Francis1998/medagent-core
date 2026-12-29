"""Tests for MedicalRouter routing and fallback behavior."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from medagent.llm.base import BaseLLMAdapter, LLMAdapterError, LLMResponse
from medagent.llm.router import MedicalRouter


@dataclass
class RecordingAdapter(BaseLLMAdapter):
    """Fake adapter that records prompts and optionally fails."""

    name: str
    response_text: str = "This is a valid medical routing response."
    should_fail: bool = False
    finish_reason: str = "stop"
    prompts: list[str] = field(default_factory=list)

    @property
    def provider_name(self) -> str:
        """Return the configured fake provider name."""
        return self.name

    async def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 2048,
        temperature: float = 0.1,
    ) -> LLMResponse:
        """Record the prompt and return or raise the configured result."""
        self.prompts.append(prompt)
        if self.should_fail:
            raise LLMAdapterError(f"{self.name} failed")
        return LLMResponse(
            content=self.response_text,
            model=f"{self.name}-test",
            completion_tokens=7,
            finish_reason=self.finish_reason,
        )


class TestMedicalRouter:
    """Tests for provider priority and fallback logic."""

    def test_available_providers_returns_registered_names(self) -> None:
        """available_providers must report configured adapters."""
        router = MedicalRouter(openai=RecordingAdapter("openai"), kimi=RecordingAdapter("kimi"))
        assert router.available_providers() == ["openai", "kimi"]

    @pytest.mark.asyncio()
    async def test_route_differential_falls_back_after_adapter_error(self) -> None:
        """Differential routing must try Anthropic first and fall back to OpenAI."""
        anthropic = RecordingAdapter("anthropic", should_fail=True)
        openai = RecordingAdapter("openai")
        router = MedicalRouter(anthropic=anthropic, openai=openai)

        result = await router.route_differential("rank diagnoses")

        assert result == openai.response_text
        assert anthropic.prompts == ["rank diagnoses"]
        assert openai.prompts == ["rank diagnoses"]

    @pytest.mark.asyncio()
    async def test_route_differential_tracks_model_used(self) -> None:
        """Successful routing should expose the provider and model used."""
        anthropic = RecordingAdapter("anthropic")
        router = MedicalRouter(anthropic=anthropic)

        result = await router.route_differential("rank diagnoses")

        assert result == anthropic.response_text
        assert router.last_model_used == "anthropic/anthropic-test"

    @pytest.mark.asyncio()
    async def test_route_drug_interaction_prefers_openai(self) -> None:
        """Drug-interaction routing must use OpenAI when available."""
        openai = RecordingAdapter("openai")
        anthropic = RecordingAdapter("anthropic")
        router = MedicalRouter(openai=openai, anthropic=anthropic)

        result = await router.route_drug_interaction("check warfarin interaction")

        assert result == openai.response_text
        assert openai.prompts == ["check warfarin interaction"]
        assert anthropic.prompts == []

    @pytest.mark.asyncio()
    async def test_route_entity_resolution_prefers_google(self) -> None:
        """Entity-resolution routing must use Google when available."""
        google = RecordingAdapter("google")
        openai = RecordingAdapter("openai")
        router = MedicalRouter(google=google, openai=openai)

        result = await router.route_entity_resolution("normalize metformin")

        assert result == google.response_text
        assert google.prompts == ["normalize metformin"]
        assert openai.prompts == []

    @pytest.mark.asyncio()
    async def test_validation_failure_raises_adapter_error(self) -> None:
        """Invalid adapter output must be wrapped as an LLMAdapterError."""
        router = MedicalRouter(openai=RecordingAdapter("openai", response_text="ok"))

        with pytest.raises(LLMAdapterError, match="validation"):
            await router.route_drug_interaction("return invalid output")

    @pytest.mark.asyncio()
    async def test_decimal_dose_directive_falls_back_to_next_adapter(self) -> None:
        """A decimal-dose directive must be rejected like an integer one (SAFETY.md §3.3)."""
        anthropic = RecordingAdapter(
            "anthropic", response_text="Opioid toxicity: administer 0.4 mg of naloxone now."
        )
        openai = RecordingAdapter("openai")
        router = MedicalRouter(anthropic=anthropic, openai=openai)

        result = await router.route_differential("rank diagnoses")

        assert result == openai.response_text
        assert router.last_model_used == "openai/openai-test"

    @pytest.mark.asyncio()
    @pytest.mark.parametrize(
        "finish_reason",
        ["length", "content_filter", "max_tokens", "MAX_TOKENS", "refusal", "safety", "unknown"],
    )
    async def test_unfinished_answer_falls_back_to_next_adapter(self, finish_reason: str) -> None:
        """A cut, blocked or refused answer can carry text, but it is not the answer."""
        anthropic = RecordingAdapter(
            "anthropic",
            response_text='{"hypotheses": [{"label": "Pulmonary embolism", "evid',
            finish_reason=finish_reason,
        )
        openai = RecordingAdapter("openai")
        router = MedicalRouter(anthropic=anthropic, openai=openai)

        result = await router.route_differential("rank diagnoses")

        assert result == openai.response_text
        assert router.last_model_used == "openai/openai-test"

    @pytest.mark.asyncio()
    async def test_unfinished_answers_everywhere_fail_without_quoting_the_provider(self) -> None:
        """With no complete answer the route fails, and an unlisted reason is not echoed."""
        router = MedicalRouter(
            anthropic=RecordingAdapter("anthropic", finish_reason="max_tokens"),
            openai=RecordingAdapter("openai", finish_reason="cut: patient Jane Roe"),
        )

        with pytest.raises(LLMAdapterError) as error:
            await router.route_differential("rank diagnoses")

        assert "anthropic: answer is incomplete (finish_reason=max_tokens)" in str(error.value)
        assert "openai: answer is incomplete (finish_reason=unknown)" in str(error.value)
        assert "Jane Roe" not in str(error.value)
        assert router.last_model_used is None

    @pytest.mark.asyncio()
    @pytest.mark.parametrize("finish_reason", ["stop", "STOP", "end_turn", "stop_sequence"])
    async def test_finished_answer_is_returned(self, finish_reason: str) -> None:
        """Every provider's normal end of an answer is accepted."""
        anthropic = RecordingAdapter("anthropic", finish_reason=finish_reason)
        router = MedicalRouter(anthropic=anthropic, openai=RecordingAdapter("openai"))

        await router.route_differential("rank diagnoses")

        assert router.last_model_used == "anthropic/anthropic-test"
