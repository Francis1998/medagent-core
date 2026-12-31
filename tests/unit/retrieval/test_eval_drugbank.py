"""``scripts/eval_drugbank.py`` must not score a pair whose check failed."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from structlog.testing import capture_logs

from medagent.models import Medication
from medagent.retrieval.drug_interaction import InteractionCheckIncompleteError

SCRIPT = Path(__file__).parents[3] / "scripts" / "eval_drugbank.py"


class _Client:
    """Reports no rule match, and fails for pairs with an unreachable drug."""

    async def check_interactions(self, medications: list[Medication]) -> list[Any]:
        if any(m.name == "unreachable" for m in medications):
            raise RuntimeError("unreachable")
        raise InteractionCheckIncompleteError(warnings=[], unchecked_pairs=[], total_pairs=1)


async def _evaluate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pairs: list[dict[str, Any]]
) -> Path:
    # The script configures process-wide logging when it is loaded.
    monkeypatch.setattr("medagent.logging_config.configure_logging", lambda level: None)
    spec = importlib.util.spec_from_file_location("eval_drugbank", SCRIPT)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "DrugInteractionClient", _Client)
    data = tmp_path / "pairs.json"
    data.write_text(json.dumps(pairs))
    output = tmp_path / "out" / "eval.json"
    await script.main(str(data), str(output))
    return output


@pytest.mark.asyncio
async def test_failed_checks_are_left_out_of_the_metrics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pairs = [
        {"drug_a": "amoxicillin", "drug_b": "loratadine", "has_interaction": False},
        {"drug_a": "amoxicillin", "drug_b": "unreachable", "has_interaction": False},
        {"drug_a": "warfarin", "drug_b": "unreachable", "has_interaction": True},
        {"drug_a": "levothyroxine", "drug_b": "calcium", "has_interaction": True},
    ]

    report = json.loads((await _evaluate(monkeypatch, tmp_path, pairs)).read_text())

    assert (report["total_pairs"], report["pairs_not_checked"]) == (4, 2)
    assert (report["metrics"]["true_negatives"], report["metrics"]["false_negatives"]) == (1, 1)
    assert [r["correct"] for r in report["results"]] == [True, None, None, False]


@pytest.mark.asyncio
async def test_a_drug_paired_with_itself_is_not_scored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pairs = [
        {"drug_a": "aspirin", "drug_b": " Aspirin ", "has_interaction": False},
        {"drug_a": "amoxicillin", "drug_b": "loratadine", "has_interaction": False},
    ]

    report = json.loads((await _evaluate(monkeypatch, tmp_path, pairs)).read_text())

    assert report["pairs_not_checked"] == 1
    assert [r["predicted"] for r in report["results"]] == [None, False]


@pytest.mark.asyncio
async def test_a_failed_check_is_logged_without_the_drug_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pairs = [
        {"drug_a": "amoxicillin", "drug_b": "loratadine", "has_interaction": False},
        {"drug_a": "warfarin", "drug_b": "unreachable", "has_interaction": True},
    ]

    with capture_logs() as logs:
        await _evaluate(monkeypatch, tmp_path, pairs)

    failures = [entry for entry in logs if entry["event"] == "pair_eval_error"]
    assert [entry["error_type"] for entry in failures] == ["RuntimeError"]
    assert "warfarin" not in str(logs) and "unreachable" not in str(logs)


@pytest.mark.asyncio
async def test_no_checked_pair_means_no_score_and_a_failing_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with pytest.raises(SystemExit) as stopped:
        await _evaluate(monkeypatch, tmp_path, [{"drug_a": "warfarin", "drug_b": "unreachable"}])

    assert "No pair could be checked" in str(stopped.value.code)
    assert json.loads((tmp_path / "out" / "eval.json").read_text())["metrics"] is None
