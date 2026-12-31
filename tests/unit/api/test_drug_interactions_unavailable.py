"""A drug pair nobody could check is never reported as "no interactions" (SAFETY.md §3.7)."""

from __future__ import annotations

import asyncio
import socket
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from medagent.agent.state_machine import ClinicalAgentStateMachine
from medagent.api import main
from medagent.extraction.ner import EntityExtractor
from medagent.models import (
    DrugInteractionWarning,
    EvidenceItem,
    Hypothesis,
    Medication,
    Severity,
    UncheckedDrugPair,
)
from medagent.retrieval.drug_interaction import (
    DrugInteractionClient,
    InteractionCheckIncompleteError,
)
from medagent.retrieval.orchestrator import RetrievalOrchestrator
from medagent.safety.scope_enforcer import ScopeEnforcer

WARNING = DrugInteractionWarning(
    drug_a="warfarin",
    drug_b="aspirin",
    severity=Severity.HIGH,
    mechanism="Additive anticoagulation",
    clinical_consequence="Bleeding",
    sources=["source-a", "source-b"],
    validated=True,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on any connection: the check must not call a discontinued service."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the interaction check opened a network connection")

    monkeypatch.setattr("aiohttp.ClientSession.get", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def _partial_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the client confirm one pair and leave another one unchecked."""

    async def check(self: Any, medications: list[Medication]) -> Any:
        raise InteractionCheckIncompleteError(
            warnings=[WARNING],
            unchecked_pairs=[UncheckedDrugPair(drug_a="warfarin", drug_b="sertraline")],
            total_pairs=2,
        )

    monkeypatch.setattr(DrugInteractionClient, "check_interactions", check)


async def _post(path: str, body: dict[str, Any]) -> httpx.Response:
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://medagent.test") as client:
        return await client.post(path, json=body)


async def _check(*names: str) -> httpx.Response:
    return await _post("/drug-interactions", {"medications": [{"name": name} for name in names]})


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("names", "count"),
    [
        (("warfarin", "aspirin"), "1 of 1"),
        (("warfarin", "aspirin", " Aspirin ", "WARFARIN"), "1 of 1"),
        (("warfarin", "aspirin", "sertraline"), "3 of 3"),
        (tuple(f"drug {i}" for i in range(30)), "435 of 435"),
    ],
    ids=["pair", "listed-twice", "three", "largest-request"],
)
async def test_unchecked_pairs_are_an_error_not_zero_interactions(
    names: tuple[str, ...], count: str
) -> None:
    response = await _check(*names)

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert f"{count} medication pairs could not be checked" in detail
    assert "not a finding of no interactions" in detail
    assert "warfarin" not in detail


@pytest.mark.asyncio()
async def test_validated_warnings_are_kept_and_unchecked_pairs_are_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _partial_check(monkeypatch)

    response = await _check("warfarin", "aspirin", "sertraline")

    assert response.status_code == 200
    body = response.json()
    assert (body["interactions_found"], body["warnings"][0]["drug_b"]) == (1, "aspirin")
    assert body["unchecked_pairs"] == [{"drug_a": "warfarin", "drug_b": "sertraline"}]


@pytest.mark.asyncio()
async def test_unnamed_medications_with_different_codes_are_not_merged() -> None:
    medications = [{"name": "Unknown", "rxnorm_code": code} for code in ("11289", "1191")]

    response = await _post("/drug-interactions", {"medications": medications})

    assert response.status_code == 502
    assert "1 of 1 medication pairs" in response.json()["detail"]


async def _analyze(
    monkeypatch: pytest.MonkeyPatch, *names: str, reasoning_error: Exception | None = None
) -> tuple[dict[str, Any], Any]:
    """Run /analyze with reasoning that alone would reach OUTPUT, or that fails."""
    hypothesis = Hypothesis(
        label="Acute coronary syndrome",
        evidence_for=[EvidenceItem(direction="FOR", statement="Troponin rise", strength=0.9)],
        bayesian_score=0.9,
        rank=1,
    )
    agent = ClinicalAgentStateMachine(
        extractor=EntityExtractor(use_fallback=True),
        retriever=RetrievalOrchestrator(
            pubmed=MagicMock(search=AsyncMock(return_value=[])),
            local_kb=MagicMock(search=MagicMock(return_value=[])),
        ),
        reasoner=MagicMock(
            reason=AsyncMock(return_value=[hypothesis], side_effect=reasoning_error)
        ),
        router=MagicMock(last_model_used="stub"),
        enforcer=ScopeEnforcer(),
        confidence_threshold=0.6,
    )
    persist = AsyncMock()
    monkeypatch.setattr(main, "_agent", agent)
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
    return result, persist.call_args.args[0]


@pytest.mark.asyncio()
async def test_analyze_escalates_when_interactions_could_not_be_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, audited = await _analyze(monkeypatch, "warfarin", "aspirin")

    assert (result["state_reached"], result["escalated"]) == ("ESCALATE", True)
    assert result["ranked_hypotheses"][0]["label"] == "Acute coronary syndrome"
    expected = (
        "Drug interaction check incomplete: 1 of 1 medication pairs could not be checked "
        "(no interaction source is available) — human review required"
    )
    assert result["uncertainty_flags"] == audited.uncertainty_flags == [expected]


@pytest.mark.asyncio()
async def test_a_check_that_exceeds_the_deadline_leaves_every_pair_unchecked() -> None:
    client = MagicMock(check_interactions=lambda _: asyncio.sleep(60))
    retriever = RetrievalOrchestrator(
        pubmed=MagicMock(), local_kb=MagicMock(), drug_client=client, timeout=1
    )

    warnings, incomplete = await retriever._safe_interactions(
        [Medication(name="warfarin"), Medication(name="aspirin")]
    )

    assert warnings == []
    assert str(incomplete).startswith("1 of 1 medication pairs could not be checked")


@pytest.mark.asyncio()
async def test_a_later_failure_keeps_what_the_interaction_check_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _partial_check(monkeypatch)

    result, audited = await _analyze(
        monkeypatch, "warfarin", "aspirin", "sertraline", reasoning_error=AttributeError("get")
    )

    assert (result["state_reached"], result["escalated"]) == ("ERROR", True)
    assert [w["drug_b"] for w in result["drug_interactions_flagged"]] == ["aspirin"]
    assert audited.drug_interactions_flagged == [WARNING]
    assert result["uncertainty_flags"] == audited.uncertainty_flags
    assert result["uncertainty_flags"][0] == "Agent error: Unexpected: AttributeError"
    assert "1 of 2 medication pairs could not be checked" in result["uncertainty_flags"][1]


@pytest.mark.asyncio()
@pytest.mark.parametrize("names", [("aspirin", "Aspirin"), ("warfarin",), ()])
async def test_analyze_does_not_escalate_without_a_pair_to_check(
    monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    result, _ = await _analyze(monkeypatch, *names)

    assert (result["state_reached"], result["uncertainty_flags"]) == ("OUTPUT", [])
