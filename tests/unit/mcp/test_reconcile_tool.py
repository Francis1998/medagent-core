"""MCP tests for ``reconcile_medications`` across both protocol eras."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from medagent.mcp.schema import validate
from medagent.mcp.server import MedagentMcpServer
from medagent.mcp.tools import TOOLS_BY_NAME
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from medagent.safety.pii_hasher import hash_pii

EXAMPLES = Path(__file__).resolve().parents[3] / "examples" / "medrec"
TOOL = "reconcile_medications"
MODERN_META: dict[str, Any] = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "pytest", "version": "1.0"},
}


def _arguments(name: str = "admission-lists.json", **extra: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
    return {**arguments, **extra}


def _call(server: MedagentMcpServer, arguments: Any, *, modern: bool = True) -> dict[str, Any]:
    params: dict[str, Any] = {"name": TOOL, "arguments": arguments}
    if modern:
        params["_meta"] = MODERN_META
    response = server.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    )
    assert response is not None and "result" in response, response
    return dict(response["result"])


def test_tool_is_advertised_read_only_with_schemas() -> None:
    definition = TOOLS_BY_NAME[TOOL].definition()
    assert definition["annotations"]["readOnlyHint"] is True
    assert definition["annotations"]["openWorldHint"] is False
    assert "RESEARCH USE ONLY" in definition["description"]
    properties = definition["inputSchema"]["properties"]
    assert {"history", "orders", "bundle", "decisions", "patient"} <= set(properties)
    assert definition["outputSchema"]["properties"]["disclaimer"]["const"] == MANDATORY_DISCLAIMER


def test_modern_call_returns_structured_content_matching_the_output_schema() -> None:
    result = _call(MedagentMcpServer(), _arguments())
    assert result["isError"] is False
    structured = result["structuredContent"]
    assert validate(structured, TOOLS_BY_NAME[TOOL].output_schema, "structuredContent") == []
    assert structured["status"] == "incomplete"
    summary = result["content"][0]["text"]
    assert summary.startswith("medagent reconcile_medications (admission)")
    assert summary.endswith(MANDATORY_DISCLAIMER)
    assert json.loads(result["content"][1]["text"]) == structured


def test_legacy_era_call_and_decision_round_trip() -> None:
    server = MedagentMcpServer()
    server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}},
        }
    )
    first = _call(server, _arguments("admission-bundle.json"), modern=False)["structuredContent"]
    decisions = [
        {"discrepancy_id": d["id"], "decision": "unintentional", "action": "adjust"}
        if d["type"] == "therapeutic_duplication"
        else {"discrepancy_id": d["id"], "decision": "intentional", "reason": "reviewed"}
        for d in first["discrepancies"]
    ]
    second = _call(server, _arguments("admission-bundle.json", decisions=decisions), modern=False)[
        "structuredContent"
    ]
    assert (first["status"], second["status"]) == ("incomplete", "complete")
    assert second["counts_by_status"]["unintentional"] == 1


def test_invalid_arguments_and_inconsistent_decisions_are_tool_errors() -> None:
    server = MedagentMcpServer()
    missing = _call(server, {"history": []})
    assert missing["isError"] is True
    assert "history and orders are both required" in missing["content"][0]["text"]
    first = _call(server, _arguments())["structuredContent"]
    action_without_decision = _arguments(
        decisions=[
            {
                "discrepancy_id": first["discrepancies"][0]["id"],
                "decision": "intentional",
                "reason": "x",
                "action": "stop",
            }
        ]
    )
    rejected = _call(server, action_without_decision)
    assert rejected["isError"] is True
    assert "recorded only for unintentional" in rejected["content"][0]["text"]
    assert rejected["content"][0]["text"].endswith(MANDATORY_DISCLAIMER)


def test_audit_log_records_hashes_and_counts_never_arguments(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    server = MedagentMcpServer(audit_log_path=log)
    arguments = _arguments("admission-bundle.json")
    result = _call(server, arguments)["structuredContent"]

    record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert record["tool"] == TOOL
    assert record["patient_id_hash"] == result["patient_id_hash"]
    assert record["patient_ref_hash"] == hash_pii("demo-encounter-0001")
    assert record["finding_count"] == result["finding_count"]
    assert record["highest_severity"] == result["highest_severity"]
    dumped = json.dumps(record)
    for text in ("Metoprolol", "Avery", "MRN-MEDREC-DEMO-0001", "demo-encounter-0001"):
        assert text not in dumped
