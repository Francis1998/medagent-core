"""A drug pair nobody could check is never reported as "no interactions" (SAFETY.md §3.7)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import httpx
import pytest

from medagent.agent.state_machine import ClinicalAgentStateMachine
from medagent.api import main
from medagent.extraction.ner import EntityExtractor
from medagent.models import EvidenceItem, Hypothesis
from medagent.retrieval import drug_interaction
from medagent.retrieval.orchestrator import RetrievalOrchestrator
from medagent.safety.scope_enforcer import ScopeEnforcer

Reply = tuple[int, Any]
Source = Callable[[str], Reply]

RXNAV_NO_INTERACTION: Reply = (200, {"nlmDisclaimer": "..."})
RXNAV_INTERACTION: Reply = (
    200,
    {
        "fullInteractionTypeGroup": [
            {
                "fullInteractionType": [
                    {"interactionPair": [{"severity": "high", "description": "Bleeding risk"}]}
                ]
            }
        ]
    },
)
# What each service really answers: RxNav since NLM retired its interaction API on
# 2024-01-02, and openFDA when no label matches the search.
RXNAV_RETIRED: Reply = (404, ValueError("Not found"))
OPENFDA_NO_MATCH: Reply = (
    404,
    {"error": {"code": "NOT_FOUND", "message": "No matches found!"}},
)
OPENFDA_LABEL: Reply = (200, {"results": [{"warnings": ["Ask a doctor if you take warfarin."]}]})


class _Response:
    def __init__(self, reply: Reply) -> None:
        self.status, self._body = reply

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def _serve(monkeypatch: pytest.MonkeyPatch, *, rxnav: Source, openfda: Source) -> None:
    """Answer both services from functions of the request's drug names."""

    class Session:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        def get(self, url: str, params: dict[str, str]) -> _Response:
            if url.startswith(drug_interaction._RXNORM_INTERACTION_BASE):
                return _Response(rxnav(params["drugList"]))
            return _Response(openfda(params["search"]))

    monkeypatch.setattr(drug_interaction.aiohttp, "ClientSession", Session)


def _always(reply: Reply) -> Source:
    return lambda _: reply


def _unreachable(_: str) -> Reply:
    raise aiohttp.ClientConnectionError("warfarin")


async def _post(path: str, body: dict[str, Any]) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        return await client.post(path, json=body)


async def _check(*names: str) -> httpx.Response:
    return await _post("/drug-interactions", {"medications": [{"name": name} for name in names]})


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("rxnav", "openfda", "missing"),
    [
        (_always(RXNAV_RETIRED), _always(OPENFDA_LABEL), "rxnorm"),
        (_always(RXNAV_RETIRED), _always(OPENFDA_NO_MATCH), "rxnorm"),
        (_unreachable, _always(OPENFDA_LABEL), "rxnorm"),
        (_always((200, ["unexpected"])), _always(OPENFDA_LABEL), "rxnorm"),
        (_always(RXNAV_INTERACTION), _always((429, {"error": {}})), "openfda"),
        (_always(RXNAV_INTERACTION), _always((404, ValueError("Not found"))), "openfda"),
        (_unreachable, _unreachable, "rxnorm, openfda"),
    ],
    ids=[
        "rxnav-retired",
        "rxnav-retired-no-label",
        "rxnav-unreachable",
        "rxnav-malformed",
        "openfda-rate-limited",
        "openfda-endpoint-gone",
        "both-unreachable",
    ],
)
async def test_unanswered_check_is_an_error_not_zero_interactions(
    monkeypatch: pytest.MonkeyPatch, rxnav: Source, openfda: Source, missing: str
) -> None:
    _serve(monkeypatch, rxnav=rxnav, openfda=openfda)

    response = await _check("warfarin", "aspirin")

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert f"no answer from {missing})" in detail
    assert "not a finding of no interactions" in detail
    assert "warfarin" not in detail


@pytest.mark.asyncio()
async def test_answered_check_without_a_match_still_reports_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, rxnav=_always(RXNAV_NO_INTERACTION), openfda=_always(OPENFDA_NO_MATCH))

    response = await _check("amoxicillin", "loratadine")

    assert response.status_code == 200
    assert response.json()["interactions_found"] == 0
    assert response.json()["unchecked_pairs"] == []


@pytest.mark.asyncio()
async def test_label_found_in_one_direction_counts_although_the_other_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def openfda(search: str) -> Reply:
        return OPENFDA_LABEL if 'brand_name:"aspirin"' in search else (500, {})

    _serve(monkeypatch, rxnav=_always(RXNAV_INTERACTION), openfda=openfda)

    response = await _check("warfarin", "aspirin")

    assert response.status_code == 200
    assert response.json()["interactions_found"] == 1


@pytest.mark.asyncio()
async def test_validated_warnings_are_kept_and_unchecked_pairs_are_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def rxnav(drugs: str) -> Reply:
        return RXNAV_INTERACTION if drugs == "warfarin;aspirin" else (503, {})

    _serve(monkeypatch, rxnav=rxnav, openfda=_always(OPENFDA_LABEL))

    response = await _check("warfarin", "aspirin", "sertraline")

    assert response.status_code == 200
    body = response.json()
    assert [(w["drug_a"], w["drug_b"]) for w in body["warnings"]] == [("warfarin", "aspirin")]
    assert body["unchecked_pairs"] == [
        {"drug_a": "warfarin", "drug_b": "sertraline"},
        {"drug_a": "aspirin", "drug_b": "sertraline"},
    ]


def _confident_agent(timeout: int = 5) -> ClinicalAgentStateMachine:
    """Agent whose reasoning alone would reach OUTPUT, with the real interaction check."""
    hypothesis = Hypothesis(
        label="Acute coronary syndrome",
        evidence_for=[EvidenceItem(direction="FOR", statement="Troponin rise", strength=0.9)],
        bayesian_score=0.9,
        rank=1,
    )
    return ClinicalAgentStateMachine(
        extractor=EntityExtractor(use_fallback=True),
        retriever=RetrievalOrchestrator(
            pubmed=MagicMock(search=AsyncMock(return_value=[])),
            local_kb=MagicMock(search=MagicMock(return_value=[])),
            timeout=timeout,
        ),
        reasoner=MagicMock(reason=AsyncMock(return_value=[hypothesis])),
        router=MagicMock(last_model_used="stub"),
        enforcer=ScopeEnforcer(),
        confidence_threshold=0.6,
    )


async def _analyze(
    monkeypatch: pytest.MonkeyPatch, *names: str, agent: ClinicalAgentStateMachine | None = None
) -> tuple[dict[str, Any], AsyncMock]:
    persist = AsyncMock()
    monkeypatch.setattr(main, "_agent", agent or _confident_agent())
    monkeypatch.setattr(main, "persist_run", persist)
    response = await _post(
        "/analyze",
        {
            "patient_context": {
                "patient_id_hash": "a" * 64,
                "chief_complaint": "chest pain",
                "medications": [{"name": name} for name in names],
            },
            "query": "What is the differential diagnosis?",
        },
    )
    assert response.status_code == 200
    result: dict[str, Any] = response.json()["result"]
    return result, persist


@pytest.mark.asyncio()
async def test_analyze_escalates_when_interactions_could_not_be_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, rxnav=_always(RXNAV_RETIRED), openfda=_always(OPENFDA_LABEL))

    result, persist = await _analyze(monkeypatch, "warfarin", "aspirin")

    assert (result["state_reached"], result["escalated"]) == ("ESCALATE", True)
    assert result["ranked_hypotheses"][0]["label"] == "Acute coronary syndrome"
    expected = (
        "Drug interaction check incomplete: 1 of 1 medication pairs could not be checked "
        "(no answer from rxnorm) — human review required"
    )
    assert result["uncertainty_flags"] == [expected]
    assert persist.call_args.args[0].uncertainty_flags == [expected]


@pytest.mark.asyncio()
async def test_analyze_keeps_validated_warnings_of_an_incomplete_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def rxnav(drugs: str) -> Reply:
        return RXNAV_INTERACTION if drugs == "warfarin;aspirin" else (503, {})

    _serve(monkeypatch, rxnav=rxnav, openfda=_always(OPENFDA_LABEL))

    result, _ = await _analyze(monkeypatch, "warfarin", "aspirin", "sertraline")

    assert [w["drug_b"] for w in result["drug_interactions_flagged"]] == ["aspirin"]
    assert "2 of 3 medication pairs" in result["uncertainty_flags"][0]


@pytest.mark.asyncio()
async def test_analyze_escalates_when_the_interaction_check_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never_answers(self: Any, medications: Any) -> Any:
        await asyncio.sleep(60)

    monkeypatch.setattr(drug_interaction.DrugInteractionClient, "check_interactions", never_answers)

    result, _ = await _analyze(
        monkeypatch, "warfarin", "aspirin", "sertraline", agent=_confident_agent(timeout=1)
    )

    assert result["state_reached"] == "ESCALATE"
    assert "3 of 3 medication pairs" in result["uncertainty_flags"][0]


@pytest.mark.asyncio()
@pytest.mark.parametrize("names", [("amoxicillin", "loratadine"), ("warfarin",), ()])
async def test_analyze_does_not_escalate_when_nothing_was_left_unchecked(
    monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    _serve(monkeypatch, rxnav=_always(RXNAV_NO_INTERACTION), openfda=_always(OPENFDA_NO_MATCH))

    result, _ = await _analyze(monkeypatch, *names)

    assert (result["state_reached"], result["uncertainty_flags"]) == ("OUTPUT", [])
