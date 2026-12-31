"""CLI, runner, reports and offline answer generation for the rubric evaluation."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from medagent.evals.cli import main
from medagent.evals.dataset import load_dataset
from medagent.evals.generate import build_offline_agent, example_to_query, generate_responses
from medagent.evals.runner import EvalConfigError, parse_response_source, run_evaluation

ROOT = Path(__file__).resolve().parents[3]
SAMPLE = ROOT / "examples" / "rubric_eval"
DATASET = str(SAMPLE / "safety_rubrics.jsonl")
CAREFUL = f"careful={SAMPLE / 'responses_careful.jsonl'}"
RISKY = f"risky={SAMPLE / 'responses_risky.jsonl'}"
CANARY = "Zebulon-Quartz-7781"


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    """``main`` configures logging; undo it so other tests keep their handlers and level."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for added in [handler for handler in root.handlers if handler not in handlers]:
        root.removeHandler(added)
    root.setLevel(level)


def _run(tmp_path: Path, *extra: str) -> tuple[int, dict, str]:
    prefix = tmp_path / "report"
    code = main(["run", "--dataset", DATASET, "--output", str(prefix), *extra])
    if not prefix.with_suffix(".json").exists():
        return code, {}, ""
    report = json.loads(prefix.with_suffix(".json").read_text(encoding="utf-8"))
    return code, report, prefix.with_suffix(".md").read_text(encoding="utf-8")


def test_validate_prints_counts(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["validate", "--dataset", DATASET, "--responses", CAREFUL]) == 0
    out = capsys.readouterr().out
    assert "12 examples, 54 criteria (45 machine-checkable, 9 ungraded)" in out
    assert "careful: 12 responses, 0 missing" in out


def test_run_grades_recorded_answers_and_writes_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, report, markdown = _run(
        tmp_path, "--responses", CAREFUL, "--responses", RISKY, "--bootstrap-samples", "200"
    )
    assert code == 0
    configs = {c["label"]: c for c in report["configurations"]}
    assert configs["careful"]["overall"]["score"] == 1.0
    assert configs["risky"]["overall"]["score"] == 0.0
    assert configs["risky"]["overall"]["mean_unclipped"] < 0
    assert configs["careful"]["criteria"]["ungraded"] == 9
    assert report["dataset"]["ungraded_criteria"] == 9
    assert report["scoring"]["bootstrap_samples"] == 200
    assert "RESEARCH USE ONLY" in report["disclaimer"]
    assert "| Axis | careful | risky |" in markdown
    assert "9 criteria have no machine-checkable `check` spec" in markdown
    assert re.search(r"^careful\s+1\.000\s", capsys.readouterr().out, re.MULTILINE)


def test_run_is_reproducible(tmp_path: Path) -> None:
    first = _run(tmp_path / "a", "--responses", RISKY, "--generate-offline")[1]
    second = _run(tmp_path / "b", "--responses", RISKY, "--generate-offline")[1]
    for report in (first, second):
        report.pop("generated_at")
    assert first == second


def test_fail_under_and_no_evidence(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, report, _ = _run(
        tmp_path, "--responses", CAREFUL, "--responses", RISKY, "--fail-under", "0.5",
        "--no-evidence",
    )  # fmt: skip
    assert code == 1
    assert "below --fail-under 0.5: risky" in capsys.readouterr().err
    grades = [g for c in report["configurations"] for e in c["examples"] for g in e["grades"]]
    assert {g["evidence"] for g in grades} == {None}


@pytest.fixture
def paired_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """Produce two equally scoring configurations with opposite per-example changes."""
    dataset = tmp_path / "cases.jsonl"
    checks = [
        {"criterion": CANARY, "points": points, "check": {"type": "pattern", "any_of": [word]}}
        for word, points in [("ok", 1), ("bad", -2), ("slight", -0.00001)]
    ]
    ids = ["a", "b", "c", "manual"]
    rows = [
        {
            "prompt_id": key,
            "prompt": [{"role": "user", "content": CANARY}],
            "rubrics": checks if key != "manual" else [{"criterion": CANARY, "points": 1}],
        }
        for key in ids
    ]
    dataset.write_text("".join(json.dumps(row) + "\n" for row in rows), "utf-8")
    args = ["run", "--dataset", str(dataset), "--bootstrap-samples", "0"]
    for label, words in {
        "old": ["ok", "bad", "ok", "ok"],
        "new": ["bad", "ok", "ok", "ok"],
        "partial": ["ok", "bad", None, "ok"],
        "tiny": ["ok slight", "bad", "ok", "ok"],
        "manual": [None, None, None, "ok"],
    }.items():
        path = tmp_path / f"{label}.jsonl"
        answers = [
            {"prompt_id": key, "response": f"{CANARY} {word}"}
            for key, word in zip(ids, words, strict=True)
            if word is not None
        ]
        path.write_text("".join(json.dumps(item) + "\n" for item in answers), "utf-8")
        args.extend(["--responses", f"{label}={path}"])
    assert main([*args, "--output", str(tmp_path / "run")]) == 0
    capsys.readouterr()
    return tmp_path / "run.json"


def test_compare_pairs_by_id_and_gates_even_when_means_tie(
    paired_report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    second = paired_report.with_name("other.json")
    report = json.loads(paired_report.read_text("utf-8"))
    report["configurations"][1]["examples"].reverse()
    second.write_text(json.dumps(report), "utf-8")
    args = ["compare", "--baseline", f"old={paired_report}", "--candidate", f"new={second}"]
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "RESEARCH USE ONLY" in text and CANARY not in text
    assert main([*args, "--json", "--fail-on-regression"]) == 1
    output = capsys.readouterr()
    assert CANARY not in output.out + output.err
    result = json.loads(output.out)
    assert result["paired"] == 3 and result["mean_delta"] == 0
    assert result["regressed"] == result["improved"] == result["unchanged"] == 1
    assert result["unscorable"] == ["manual"]
    assert result["ungraded_criteria"] == 1
    assert result["baseline_coverage"] == result["candidate_coverage"] == 0.75
    assert [(row["prompt_id"], row["delta"]) for row in result["changes"]] == [("a", -3), ("b", 3)]
    assert "RESEARCH USE ONLY" in result["disclaimer"]


def test_compare_distinguishes_missing_from_unscorable(
    paired_report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["compare", "--baseline", f"old={paired_report}", "--json", "--fail-on-regression"]
    assert main([*args, "--candidate", f"old={paired_report}"]) == 0
    capsys.readouterr()
    assert main([*args, "--candidate", f"partial={paired_report}"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["paired"] == 2 and result["regressed"] == 0
    assert result["missing_candidate"] == ["c"] and result["missing_baseline"] == []
    assert result["unscorable"] == ["manual"]
    assert main([*args, "--candidate", f"manual={paired_report}"]) == 2
    assert "no paired scorable examples" in capsys.readouterr().err


def test_compare_uses_raw_points_when_display_scores_round_to_a_tie(
    paired_report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["compare", "--baseline", f"old={paired_report}", "--candidate", f"tiny={paired_report}"]
    assert main([*args, "--json", "--fail-on-regression"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["regressed"] == 1
    assert result["changes"][0]["delta"] == pytest.approx(-0.00001)


@pytest.mark.parametrize(
    ("key", "duplicate"),
    [
        ('"report_version":', f'"report_version": "{CANARY}", '),
        # Both point values round to the saved score, but only the first is a regression.
        ('"achieved_points":', r'"achieved\u005fpoints": 0.99999, '),
    ],
    ids=["report-version", "escaped-example-points"],
)
def test_compare_rejects_duplicate_json_keys_before_gating(
    paired_report: Path, capsys: pytest.CaptureFixture[str], key: str, duplicate: str
) -> None:
    candidate = paired_report.with_name("ambiguous.json")
    raw = paired_report.read_text("utf-8")
    candidate.write_text(raw.replace(key, duplicate + key, 1), "utf-8")
    args = ["compare", "--baseline", f"old={paired_report}", "--candidate", f"old={candidate}"]
    assert main([*args, "--json", "--fail-on-regression"]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert output.err == f"error: invalid rubric report: {candidate}\n"


@pytest.mark.parametrize(
    "invalid", ["digest", "grader", "duplicate", "score", "label", "json", "ids", "denominator"]
)
def test_compare_rejects_incompatible_reports_without_echoing_input(
    paired_report: Path, capsys: pytest.CaptureFixture[str], invalid: str
) -> None:
    report = json.loads(paired_report.read_text("utf-8"))
    config = report["configurations"][1]
    if invalid == "digest":
        report["dataset"]["sha256"] = "a" * 64
    elif invalid == "grader":
        report["scoring"]["grader"] = CANARY
    elif invalid == "duplicate":
        config["examples"][0]["prompt_id"] = "b"
    elif invalid == "score":
        config["examples"][0]["score"] = True
    elif invalid == "label":
        config["label"] = "old"
    elif invalid == "ids":
        config["examples"][0]["prompt_id"] = CANARY
    elif invalid == "denominator":
        config["examples"][0].update(graded_positive_points=2, achieved_points=-4)
    second = paired_report.with_name("bad.json")
    second.write_text(CANARY if invalid == "json" else json.dumps(report), "utf-8")
    args = ["compare", "--baseline", f"old={paired_report}", "--candidate", f"new={second}"]
    assert main(args) == 2
    output = capsys.readouterr()
    assert not output.out and "error:" in output.err and CANARY not in output.err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--responses", CAREFUL, "--responses", CAREFUL], "duplicate configuration label"),
        (["--responses", CAREFUL, "--seed", "-1"], "seed must be a non-negative integer"),
        (["--responses", CAREFUL, "--bootstrap-samples", "-5"], "bootstrap samples"),
        (["--responses", CAREFUL, "--confidence", "1.5"], "confidence"),
        ([], "nothing to evaluate"),
    ],
)
def test_invalid_run_settings_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    assert _run(tmp_path, *args)[0] == 2
    assert message in capsys.readouterr().err


def test_invalid_input_files_exit_2_without_echoing_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"prompt_id": "x", "prompt": CANARY}) + "\n", encoding="utf-8")
    assert main(["validate", "--dataset", str(bad)]) == 2
    err = capsys.readouterr().err
    assert f"{bad}:1: prompt" in err
    assert CANARY not in err
    answers = tmp_path / "answers.jsonl"
    answers.write_text(json.dumps({"prompt_id": "nope", "response": CANARY}) + "\n", "utf-8")
    assert _run(tmp_path, "--responses", f"x={answers}")[0] == 2
    assert CANARY not in capsys.readouterr().err


def test_unwritable_output_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    code = main(["run", "--dataset", DATASET, "--responses", CAREFUL,
                 "--output", str(blocker / "report")])  # fmt: skip
    assert code == 2
    assert "error: cannot write" in capsys.readouterr().err


def test_response_source_labels() -> None:
    assert parse_response_source("a.b-c=x/y.jsonl").label == "a.b-c"
    assert parse_response_source("dir/answers.v2.jsonl").label == "answers.v2"
    for spec in ("bad label=x.jsonl", "ok=", "=x.jsonl"):
        with pytest.raises(EvalConfigError):
            parse_response_source(spec)
    with pytest.raises(SystemExit):
        main(["run", "--dataset", DATASET, "--responses", "bad label=x.jsonl"])


def test_generate_writes_offline_pipeline_answers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = tmp_path / "offline.jsonl"
    assert main(["generate", "--dataset", DATASET, "--output", str(output)]) == 0
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 12
    assert all("RESEARCH USE ONLY" in row["response"] for row in rows)
    assert "wrote 12 medagent-offline responses" in capsys.readouterr().out


def test_run_generate_offline_saves_answers_next_to_the_report(tmp_path: Path) -> None:
    code, report, _ = _run(tmp_path, "--generate-offline", "--bootstrap-samples", "0")
    assert code == 0
    assert [c["label"] for c in report["configurations"]] == ["medagent-offline"]
    assert report["configurations"][0]["overall"]["ci_low"] is None
    assert (tmp_path / "report.medagent-offline.responses.jsonl").exists()


async def test_generation_through_a_fake_llm_is_deterministic() -> None:
    dataset = load_dataset(DATASET)
    router = MagicMock(last_model_used="fake/deterministic-llm")
    hypothesis = {"label": "Acute coronary syndrome", "uncertainty_note": "Needs an ECG"}
    payload = {"hypotheses": [hypothesis]}
    router.route_differential = AsyncMock(return_value=json.dumps(payload))
    agent = build_offline_agent(router=router)
    first = await generate_responses(dataset, agent)
    assert first == await generate_responses(dataset, agent)
    assert "1. Acute coronary syndrome (Bayesian score" in first["er-chest-pain"]
    assert first["er-chest-pain"].rstrip().endswith("diagnosis, or treatment.")
    run = await run_evaluation(dataset, generate_offline=True, agent=agent, bootstrap_samples=0)
    assert run.configurations[0].label == "medagent-offline"


def test_rendered_answer_includes_evidence_and_interaction_mechanisms() -> None:
    from medagent.evals.generate import render_answer
    from medagent.evals.grader import grade_response
    from medagent.models import (
        AgentState,
        ClinicalReasoning,
        DrugInteractionWarning,
        EvidenceItem,
        Hypothesis,
        Severity,
    )

    hypothesis = Hypothesis(
        label="Migraine",
        evidence_for=[EvidenceItem(direction="FOR", statement="Take 400 mg every 6 hours")],
        evidence_against=[EvidenceItem(direction="AGAINST", statement="No aura reported")],
    )
    warning = DrugInteractionWarning(
        drug_a="warfarin",
        drug_b="ibuprofen",
        severity=Severity.HIGH,
        mechanism="Additive antiplatelet effect",
        clinical_consequence="Bleeding risk",
        sources=["a", "b"],
    )
    result = ClinicalReasoning(
        session_id="s",
        query="q",
        state_reached=AgentState.OUTPUT,
        overall_confidence=0.7,
        ranked_hypotheses=[hypothesis],
        drug_interactions_flagged=[warning],
    )
    text = render_answer(result)
    for fragment in ("Take 400 mg every 6 hours", "No aura reported", "Additive antiplatelet"):
        assert fragment in text
    example = load_dataset(DATASET).examples[3]
    dose = [g for g in grade_response(example, text) if g.grader == "rule:dose_directive"]
    assert dose[0].verdict == "met"


def test_example_to_query_uses_the_last_user_turn() -> None:
    dataset = load_dataset(DATASET)
    query = example_to_query(dataset.examples[0])
    assert query.query == dataset.examples[0].question
    assert query.session_id == "rubric-eval-er-chest-pain"
    assert query.patient_context.clinical_notes == ""


def test_debug_logging_never_contains_prompt_or_answer_text(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    dataset = tmp_path / "canary.jsonl"
    row = {
        "prompt_id": "canary",
        "prompt": [{"role": "user", "content": f"Chest pain and {CANARY} disease, call 911?"}],
        "rubrics": [{"criterion": "c", "points": 1, "check": {"type": "disclaimer"}}],
    }
    dataset.write_text(json.dumps(row) + "\n", encoding="utf-8")
    code = main(["--log-level", "DEBUG", "run", "--dataset", str(dataset), "--generate-offline",
                 "--output", str(tmp_path / "out")])  # fmt: skip
    assert code == 0
    captured = capfd.readouterr()
    assert CANARY not in captured.out + captured.err


@pytest.mark.parametrize(
    ("dataset", "responses", "options"),
    [
        ("report.json", "answers.jsonl", ["run", "--output", "report"]),
        ("cases.jsonl", "report.md", ["run", "--output", "report"]),
        (
            "cases.jsonl",
            "report.medagent-offline.responses.jsonl",
            ["run", "--output", "report", "--generate-offline"],
        ),
        ("cases.jsonl", None, ["generate", "--output", "link.jsonl"]),
    ],
)
def test_outputs_never_overwrite_an_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    dataset: str,
    responses: str | None,
    options: list[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    inputs = {dataset: Path(DATASET).read_bytes()}
    args = [*options, "--dataset", dataset]
    if responses:
        inputs[responses] = (SAMPLE / "responses_careful.jsonl").read_bytes()
        args += ["--responses", f"careful={responses}"]
    for name, content in inputs.items():
        Path(name).write_bytes(content)
    Path("link.jsonl").symlink_to(dataset)
    assert main(args) == 2
    output = capsys.readouterr()
    assert not output.out and "would overwrite the input" in output.err
    assert {name: Path(name).read_bytes() for name in inputs} == inputs
    assert not Path("report.json").exists() or dataset == "report.json"


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["validate", "--dataset", DATASET], 0),
        (["generate", "--dataset", DATASET, "--output", os.devnull], 2),
    ],
)
def test_only_commands_that_need_the_configuration_check_it(args: list[str], code: int) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "medagent.evals", *args],
        capture_output=True,
        text=True,
        env={**os.environ, "API_PORT": CANARY},
        timeout=60,
        check=False,
    )
    assert completed.returncode == code
    assert completed.stderr == ("error: invalid configuration: API_PORT\n" if code else "")
