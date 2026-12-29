"""MCP tests for ``review_creatinine_trend`` across both protocol eras."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from medagent.labs.review import review_creatinine_trend_request
from medagent.mcp.schema import validate
from medagent.mcp.tools import TOOLS_BY_NAME
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from tests.unit.mcp.test_calculator_fhir_tools import _call, _server

TOOL = "review_creatinine_trend"
BUNDLE = json.loads(
    (Path(__file__).resolve().parents[3] / "examples" / "labs" / "patient-bundle.json").read_text(
        encoding="utf-8"
    )
)
ARGUMENTS = {"bundle": BUNDLE, "as_of": "2026-12-19T12:00:00-08:00"}


@pytest.mark.parametrize("modern", [True, False])
def test_the_tool_returns_the_same_review_as_the_library(modern: bool) -> None:
    result = _call(_server(modern=modern), TOOL, ARGUMENTS, modern=modern)

    assert result["isError"] is False
    structured = result["structuredContent"]
    assert validate(structured, TOOLS_BY_NAME[TOOL].output_schema, "result") == []
    assert structured == review_creatinine_trend_request(ARGUMENTS).structured()
    text = result["content"][0]["text"]
    assert "KDIGO creatinine criteria met: at least stage 2" in text
    assert "urine output and dialysis were not assessed" in text
    assert text.endswith(MANDATORY_DISCLAIMER)


def test_invalid_arguments_are_tool_errors_without_echo() -> None:
    result = _call(_server(modern=True), TOOL, {**ARGUMENTS, "lookback_days": "SECRET"})
    assert result["isError"] is True
    assert "SECRET" not in result["content"][0]["text"]


def test_the_jsonl_audit_log_holds_hashes_only(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    _call(_server(modern=True, audit_log_path=path), TOOL, ARGUMENTS)
    line = path.read_text(encoding="utf-8")
    assert json.loads(line.splitlines()[-1])["tool"] == TOOL
    for text in ("Marlow", "MRN-LABS-DEMO-0011", "1958-02-11", "mg/dL", "umol/L", "criteria_met"):
        assert text not in line
