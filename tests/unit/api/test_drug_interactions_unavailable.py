"""The HTTP check reports offline rules and never calls a pair safe (SAFETY.md §3.7)."""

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
from medagent.mcp.tools import _check_drug_interactions
from medagent.models import EvidenceItem, Hypothesis, Medication
from medagent.retrieval.orchestrator import RetrievalOrchestrator
from medagent.safety.scope_enforcer import ScopeEnforcer

UNCONFIRMED = (
    "Drug interaction warnings: 1 reported by offline rules and not confirmed by a second "
    "source — human review required"
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on any connection: the check runs offline."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the interaction check opened a network connection")

    monkeypatch.setattr("aiohttp.ClientSession.get", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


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
        (("warfarin", "loratadine"), "1 of 1"),
        (("warfarin", "loratadine", " Loratadine ", "WARFARIN"), "1 of 1"),
        (("warfarin", "loratadine", "amoxicillin"), "3 of 3"),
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
async def test_a_matching_rule_is_reported_with_the_findings_of_the_mcp_tool() -> None:
    response = await _check("aspirin", "Coumadin", "warfarin")

    assert response.status_code == 200
    body = response.json()
    warning = next(w for w in body["warnings"] if w["drug_b"] == "warfarin")
    assert (warning["drug_a"], warning["severity"]) == ("aspirin", "CRITICAL")
    assert (warning["sources"], warning["validated"]) == (["medagent_rules"], False)
    mcp = _check_drug_interactions({"medications": ["aspirin", "warfarin"]}).structured
    assert len(mcp["findings"]) == 2
    assert warning["rule_findings"] == [
        {key: value for key, value in finding.items() if key != "category"}
        for finding in mcp["findings"]
    ]
    assert body["disclaimer"]


@pytest.mark.asyncio()
async def test_pairs_without_a_rule_stay_unchecked_next_to_a_warning() -> None:
    body = (await _check("warfarin", "aspirin", "loratadine", "Aspirin ")).json()

    assert (body["interactions_found"], len(body["warnings"])) == (1, 1)
    assert body["unchecked_pairs"] == [
        {"drug_a": "warfarin", "drug_b": "loratadine"},
        {"drug_a": "aspirin", "drug_b": "loratadine"},
    ]


@pytest.mark.asyncio()
async def test_a_three_drug_rule_does_not_clear_the_pairs_within_it() -> None:
    product = "losartan + hydrochlorothiazide"
    body = (await _check("ibuprofen", "losartan", "hydrochlorothiazide", product)).json()

    triple = next(w for w in body["warnings"] if len(w["medications"]) == 3)
    assert triple["medications"] == ["ibuprofen", "losartan", "hydrochlorothiazide"]
    assert triple["drug_b"] == "losartan and hydrochlorothiazide (two medications)"
    assert triple["rule_findings"][0]["check_id"] == "triple_whammy"
    assert {"drug_a": "ibuprofen", "drug_b": "losartan"} in body["unchecked_pairs"]
    # The combination product and the NSAID are a complete match on their own.
    assert [w["medications"] for w in body["warnings"] if w is not triple] == [
        ["ibuprofen", product]
    ]


@pytest.mark.asyncio()
@pytest.mark.parametrize("name", ["sotalol", "escitalopram", "citalopram"])
async def test_a_risk_of_one_medication_is_not_an_interaction(name: str) -> None:
    response = await _check(name, "loratadine")

    assert response.status_code == 502


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    "name", [" ", "warfarin " * 60, "warfarin" + " " * 500], ids=["blank", "too-long", "padded"]
)
async def test_a_name_no_rule_could_read_is_refused(name: str) -> None:
    assert (await _check("sotalol", name)).status_code == 422


@pytest.mark.asyncio()
async def test_prescription_language_in_a_name_is_not_repeated() -> None:
    body = (await _check("warfarin administer 5 mg", "amiodarone")).json()

    assert body["interactions_found"] == 1
    assert "administer 5 mg" not in str(body["warnings"])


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
    result, audited = await _analyze(monkeypatch, "warfarin", "loratadine")

    assert (result["state_reached"], result["escalated"]) == ("ESCALATE", True)
    assert result["ranked_hypotheses"][0]["label"] == "Acute coronary syndrome"
    expected = (
        "Drug interaction check incomplete: 1 of 1 medication pairs could not be checked "
        "(no offline rule matches them, which does not rule out an interaction) — "
        "human review required"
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
    assert str(incomplete) == (
        "1 of 1 medication pairs could not be checked (the check failed or took too long)"
    )


@pytest.mark.asyncio()
async def test_identifiers_in_a_medication_name_reach_neither_response_nor_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = ("warfarin (MRN: 987654)", "aspirin\nName: Jane Canary", "loratadine (MRN: 987654)")
    checked = (await _check(*names)).json()

    result, audited = await _analyze(monkeypatch, *names)

    assert (checked["interactions_found"], len(checked["unchecked_pairs"])) == (1, 2)
    assert len(result["drug_interactions_flagged"]) == 1
    reported = str([checked["warnings"], checked["unchecked_pairs"], result])
    for identifier in ("987654", "Canary"):
        assert identifier not in reported + audited.model_dump_json()


@pytest.mark.asyncio()
@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (("sotalol", ""), "could not be checked (no offline rule matches them"),
        (("sotalol", "warfarin " * 60), "could not be checked (no offline rule matches them"),
        (tuple(f"drug {i}" for i in range(101)), "the list has over 100 medications"),
    ],
    ids=["blank-name", "long-name", "too-many"],
)
async def test_analyze_escalates_for_lists_it_cannot_check(
    monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...], expected: str
) -> None:
    result, _ = await _analyze(monkeypatch, *names)

    assert result["state_reached"] == "ESCALATE"
    assert expected in result["uncertainty_flags"][0]


@pytest.mark.asyncio()
async def test_analyze_escalates_for_a_warning_without_a_second_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, audited = await _analyze(monkeypatch, "warfarin", "aspirin")

    assert (result["state_reached"], result["escalated"]) == ("ESCALATE", True)
    assert [w["severity"] for w in result["drug_interactions_flagged"]] == ["CRITICAL"]
    assert result["uncertainty_flags"] == audited.uncertainty_flags == [UNCONFIRMED]


@pytest.mark.asyncio()
async def test_a_later_failure_keeps_what_the_interaction_check_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, audited = await _analyze(
        monkeypatch, "warfarin", "aspirin", "loratadine", reasoning_error=AttributeError("get")
    )

    assert (result["state_reached"], result["escalated"]) == ("ERROR", True)
    assert [w["drug_b"] for w in result["drug_interactions_flagged"]] == ["aspirin"]
    assert [w.drug_b for w in audited.drug_interactions_flagged] == ["aspirin"]
    assert result["uncertainty_flags"] == audited.uncertainty_flags
    assert result["uncertainty_flags"][:2] == [
        "Agent error: Unexpected: AttributeError",
        UNCONFIRMED,
    ]
    assert "2 of 3 medication pairs could not be checked" in result["uncertainty_flags"][2]


@pytest.mark.asyncio()
@pytest.mark.parametrize("names", [("aspirin", "Aspirin"), ("warfarin",), ()])
async def test_analyze_does_not_escalate_without_a_pair_to_check(
    monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    result, _ = await _analyze(monkeypatch, *names)

    assert (result["state_reached"], result["uncertainty_flags"]) == ("OUTPUT", [])
