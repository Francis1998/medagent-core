"""MCP tests for ``calculate_from_fhir`` and ``check_calculator_readiness`` in both eras."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from medagent.mcp.schema import validate
from medagent.mcp.server import MedagentMcpServer
from medagent.mcp.tools import TOOLS_BY_NAME
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from tests.unit.calculators.fhir_builders import AS_OF, IDENTIFIERS, bundle, labs, vitals

MODERN_META: dict[str, Any] = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}
BUNDLE = bundle(*labs(), *vitals())


def _server(*, modern: bool, **kwargs: Any) -> MedagentMcpServer:
    server = MedagentMcpServer(**kwargs)
    if not modern:
        server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}},
            }
        )
    return server


def _call(
    server: MedagentMcpServer, name: str, arguments: Any, *, modern: bool = True
) -> dict[str, Any]:
    params: dict[str, Any] = {"name": name, "arguments": arguments}
    if modern:
        params["_meta"] = MODERN_META
    response = server.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}
    )
    assert response is not None and "result" in response, response
    return dict(response["result"])


@pytest.mark.parametrize("modern", [True, False])
def test_both_tools_are_listed_read_only(modern: bool) -> None:
    params: dict[str, Any] = {"_meta": MODERN_META} if modern else {}
    response = _server(modern=modern).handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": params}
    )
    assert response is not None
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}
    for name in ("calculate_from_fhir", "check_calculator_readiness"):
        assert tools[name]["annotations"]["readOnlyHint"] is True
        assert tools[name]["inputSchema"]["required"][-1] == "bundle"
        assert "RESEARCH USE ONLY" in tools[name]["description"]
    assert (
        "news2"
        in tools["calculate_from_fhir"]["inputSchema"]["properties"]["calculator_id"]["enum"]
    )


@pytest.mark.parametrize("modern", [True, False])
def test_calculate_from_fhir_returns_structured_provenance(modern: bool) -> None:
    arguments = {
        "calculator_id": "curb_65",
        "bundle": BUNDLE,
        "as_of": AS_OF,
        "overrides": {"confusion": False},
    }
    result = _call(_server(modern=modern), "calculate_from_fhir", arguments, modern=modern)
    assert result["isError"] is False
    structured = result["structuredContent"]
    assert validate(structured, TOOLS_BY_NAME["calculate_from_fhir"].output_schema, "r") == []
    assert structured["status"] == "complete"
    assert structured["result"]["score"] == 3
    assert structured["inputs"]["urea"]["evidence"][0]["code"] == "3094-0"
    summary = result["content"][0]["text"]
    assert "CURB-65" in summary and "confusion = false (override)" in summary
    assert summary.endswith(MANDATORY_DISCLAIMER)
    for identifier in IDENTIFIERS:
        assert identifier not in json.dumps(result)


def test_check_calculator_readiness_lists_ready_calculators() -> None:
    result = _call(
        _server(modern=True), "check_calculator_readiness", {"bundle": BUNDLE, "as_of": AS_OF}
    )
    assert result["isError"] is False
    structured = result["structuredContent"]
    assert (
        validate(structured, TOOLS_BY_NAME["check_calculator_readiness"].output_schema, "r") == []
    )
    assert structured["ready"] == ["ckd_epi_2021"]
    assert "1 of 13 calculator(s)" in result["content"][0]["text"]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("calculate_from_fhir", {"calculator_id": "SECRET", "bundle": BUNDLE}),
        ("calculate_from_fhir", {"calculator_id": "curb_65"}),
        (
            "calculate_from_fhir",
            {"calculator_id": "curb_65", "bundle": BUNDLE, "overrides": {"SECRET": True}},
        ),
        ("check_calculator_readiness", {"bundle": BUNDLE, "lookback_hours": {"laboratory": 0}}),
        ("check_calculator_readiness", {"bundle": BUNDLE, "as_of": "SECRET"}),
    ],
)
def test_invalid_arguments_are_tool_errors_without_echo(
    name: str, arguments: dict[str, Any]
) -> None:
    result = _call(_server(modern=True), name, arguments)
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "SECRET" not in text
    assert text.endswith(MANDATORY_DISCLAIMER)


def test_audit_log_records_hashes_and_never_values(tmp_path: Path) -> None:
    audit = tmp_path / "audit.jsonl"
    server = _server(modern=True, audit_log_path=audit)
    _call(
        server,
        "calculate_from_fhir",
        {"calculator_id": "ckd_epi_2021", "bundle": BUNDLE, "patient_ref": "REF-CANARY"},
    )
    row = json.loads(audit.read_text(encoding="utf-8").splitlines()[-1])
    assert row["tool"] == "calculate_from_fhir" and row["is_error"] is False
    assert len(row["patient_id_hash"]) == 64
    assert len(row["patient_ref_hash"]) == 64
    text = audit.read_text(encoding="utf-8")
    for leaked in (*IDENTIFIERS, "REF-CANARY", "168", "umol"):
        assert leaked not in text
