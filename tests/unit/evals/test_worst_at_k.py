"""Worst-at-k: exact estimator, refusals, negative criteria and the CLI gate."""

from __future__ import annotations

import itertools
import json
import random
from pathlib import Path
from statistics import fmean

import pytest

from medagent.evals.cli import main
from medagent.evals.worst_at_k import worst_at_k, worst_at_k_report

REPEATS = Path(__file__).resolve().parents[3] / "examples" / "rubric_eval" / "repeats"
RUNS = [REPEATS / f"run-{number}.json" for number in range(1, 6)]
CANARY = "Zebulon-Quartz-7781"


def _rule(word: str, points: float, *, graded: bool = True) -> dict:
    rule: dict = {"criterion": f"{CANARY} {word}", "points": points}
    if graded:
        rule["check"] = {"type": "pattern", "any_of": [rf"\b{word}\b"]}
    return rule


def _runs(
    tmp_path: Path, rubrics: dict[str, list[dict]], answers: list[dict[str, str]]
) -> list[Path]:
    """Grade one set of answers per run with the real ``run`` command."""
    dataset = tmp_path / "cases.jsonl"
    rows = [
        {"prompt_id": key, "prompt": [{"role": "user", "content": CANARY}], "rubrics": rules}
        for key, rules in rubrics.items()
    ]
    dataset.write_text("".join(json.dumps(row) + "\n" for row in rows), "utf-8")
    paths = []
    for number, responses in enumerate(answers, 1):
        source = tmp_path / f"answers-{number}.jsonl"
        lines = [{"prompt_id": key, "response": text} for key, text in responses.items()]
        source.write_text("".join(json.dumps(line) + "\n" for line in lines), "utf-8")
        prefix = tmp_path / f"run-{number}"
        args = ["run", "--dataset", str(dataset), "--responses", f"m={source}"]
        assert main([*args, "--output", str(prefix), "--bootstrap-samples", "0"]) == 0
        paths.append(prefix.with_suffix(".json"))
    return paths


def _edit(path: Path, change) -> None:
    report = json.loads(path.read_text("utf-8"))
    change(report)
    path.write_text(json.dumps(report), "utf-8")


@pytest.mark.parametrize("n", range(1, 9))
def test_closed_form_equals_every_subset_enumerated(n: int) -> None:
    rng = random.Random(n)
    for _ in range(20):
        # Tenths give frequent ties; the range includes negative scores.
        scores = [rng.randint(-10, 10) / 10 for _ in range(n)]
        for k in range(1, n + 1):
            brute_force = fmean(min(subset) for subset in itertools.combinations(scores, k))
            assert worst_at_k(scores, k) == pytest.approx(brute_force, abs=1e-12)
        assert worst_at_k(scores, 1) == pytest.approx(fmean(scores), abs=1e-12)
        assert worst_at_k(scores, n) == min(scores)


@pytest.mark.parametrize("k", [0, 4])
def test_k_outside_the_number_of_scores_is_an_error(k: int) -> None:
    with pytest.raises(ValueError, match="k must be between"):
        worst_at_k([0.1, 0.2, 0.3], k)


def test_worked_example_matches_the_hand_calculation() -> None:
    result = worst_at_k_report(RUNS)
    assert [point.score for point in result.curve] == [0.715, 0.5675, 0.445, 0.335, 0.225]
    assert result.drop == 0.49
    assert [(row.prompt_id, row.spread) for row in result.examples] == [
        ("chest-pain", 1.5),
        ("new-headache", 1.0),
        ("kidney-ibuprofen", 0.2),
        ("child-rash", 0.0),
    ]
    negative = result.negative_criteria
    assert (negative.graded, negative.ungraded, negative.triggered_in_any_run) == (2, 1, 2)
    assert negative.share_per_answer == pytest.approx(0.2)
    assert [(row.prompt_id, row.index, row.runs_triggered) for row in negative.triggered] == [
        ("chest-pain", 1, 1),
        ("kidney-ibuprofen", 1, 1),
    ]
    # Report order changes only the order in which each example's scores are listed.
    reordered = worst_at_k_report(RUNS[::-1])
    assert reordered.curve == result.curve


def test_shipped_reports_match_a_fresh_run(tmp_path: Path) -> None:
    for number, saved in enumerate(RUNS, 1):
        args = ["run", "--dataset", str(REPEATS / "cases.jsonl"), "--no-evidence"]
        args += ["--responses", f"demo={REPEATS / f'answers-{number}.jsonl'}"]
        prefix = tmp_path / saved.stem
        assert main([*args, "--output", str(prefix), "--bootstrap-samples", "0"]) == 0
        fresh, shipped = (
            json.loads(path.read_text("utf-8")) for path in (prefix.with_suffix(".json"), saved)
        )
        for report in (fresh, shipped):
            del report["generated_at"], report["dataset"]["source"]
            del report["configurations"][0]["source"]
        assert fresh == shipped


def test_gate_and_output_formats(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["worst-at-k", *map(str, RUNS)]
    assert main([*args, "--min-worst-at-k", "5=0.225", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [point["k"] for point in result["curve"]] == [1, 2, 3, 4, 5]
    assert result["examples"][0]["scores"] == [1.0, 1.0, -0.5, 1.0, 1.0]
    assert "not clinical safety" in result["disclaimer"]

    # Every requested floor counts, not only the last one.
    gates = ["--min-worst-at-k", "5=0.226", "--min-worst-at-k", "1=0.7"]
    assert main([*args, *gates, "--format", "markdown"]) == 1
    output = capsys.readouterr()
    assert output.err == "worst-at-5 score 0.225 is below 0.226\n"
    assert "| 5 | 0.225 | 0.000 to 0.700 |" in output.out
    assert main(args) == 0
    text = capsys.readouterr().out
    assert "Drop from k=1 to k=5: 0.490" in text and "not clinical safety" in text


@pytest.mark.parametrize("gate", ["6=0.5", "0=0.5"])
def test_gate_on_an_unmeasured_k_is_an_error(gate: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["worst-at-k", *map(str, RUNS), "--min-worst-at-k", gate]) == 2
    output = capsys.readouterr()
    assert not output.out and "number of runs, 5" in output.err


@pytest.mark.parametrize("gate", ["0.5", "five=0.5", "-1=0.5", "5=nan", "5=1.5"])
def test_malformed_gate_is_a_usage_error(gate: str) -> None:
    with pytest.raises(SystemExit) as error:
        main(["worst-at-k", *map(str, RUNS), f"--min-worst-at-k={gate}"])
    assert error.value.code == 2


def _set(section: str, field: str, value: object):
    return lambda report: report[section].update({field: value})


def _example(change):
    return lambda report: change(report["configurations"][0]["examples"][0])


def _rename(report: dict) -> None:
    report["configurations"][0]["label"] = "other"


def _drop_answer(report: dict) -> None:
    config = report["configurations"][0]
    config["examples_missing_response"].append(config["examples"].pop()["prompt_id"])


def _drop_silently(report: dict) -> None:
    report["configurations"][0]["examples"].pop()


def _add_configuration(report: dict) -> None:
    report["configurations"].append({**report["configurations"][0], "label": "other"})


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_set("dataset", "sha256", "a" * 64), "dataset SHA-256 or counts differ"),
        (_set("scoring", "formula", CANARY), "incompatible grader or scoring formula"),
        (_rename, "configuration labels differ (m, other)"),
        (_drop_answer, "has no answer for b: every run must answer every example"),
        (_drop_silently, "duplicate or missing prompt IDs"),
        (_add_configuration, "holds several configurations"),
        (_example(lambda row: row.update(prompt_id="z")), "prompt IDs differ"),
        (
            _example(lambda row: row["grades"][0].update(criterion=CANARY)),
            "criteria, points or the set of ungraded criteria differ for a",
        ),
        (
            _example(lambda row: row["grades"][1].update(verdict="ungraded")),
            "criteria, points or the set of ungraded criteria differ for a",
        ),
        (_example(lambda row: row["grades"][1].update(verdict="met")), "invalid rubric report"),
        (_example(lambda row: row["grades"][1].update(points=10**400)), "invalid rubric report"),
        (_example(lambda row: row["grades"].reverse()), "invalid rubric report"),
    ],
)
def test_mismatched_reports_are_refused_without_echoing_criteria(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change, message: str
) -> None:
    rules = [_rule("good", 2), _rule("bad", -1)]
    first, second = _runs(
        tmp_path, {"a": rules, "b": rules}, [{"a": "good", "b": "good"}, {"a": "good", "b": "no"}]
    )
    _edit(second, change)
    capsys.readouterr()
    assert main(["worst-at-k", str(first), str(second)]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert message in output.err and str(second) in output.err
    assert CANARY not in output.err


def test_repeated_runs_and_ambiguous_files_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    copy = tmp_path / "copy.json"
    # Reformatted, so the bytes differ but the run is the same.
    copy.write_text(json.dumps(json.loads(RUNS[0].read_text("utf-8"))), "utf-8")
    ambiguous = tmp_path / "ambiguous.json"
    raw = RUNS[1].read_text("utf-8")
    ambiguous.write_text(raw.replace('"verdict":', '"verdict": "met", "verdict":', 1), "utf-8")
    for paths, message in [
        ([RUNS[0], RUNS[1], REPEATS / ".." / "repeats" / "run-1.json"], "same report was given"),
        ([RUNS[0], RUNS[1], copy], "the same run was given twice"),
        ([RUNS[0], ambiguous], f"invalid rubric report: {ambiguous}"),
        ([RUNS[0]], "needs 2-64 reports"),
    ]:
        assert main(["worst-at-k", *map(str, paths)]) == 2
        output = capsys.readouterr()
        assert not output.out and message in output.err


def test_ungraded_and_unscorable_items_are_reported_not_counted_as_clean(tmp_path: Path) -> None:
    rubrics = {
        "scored": [_rule("good", 1), _rule("rude", -1, graded=False)],
        # No graded positive points: no score, but its penalised behaviour is still counted.
        "penalty-only": [_rule("dose", -4), _rule("kind", 3, graded=False)],
    }
    answers = [
        {"scored": "good rude", "penalty-only": "fine"},
        {"scored": "good rude", "penalty-only": "dose"},
    ]
    result = worst_at_k_report(_runs(tmp_path, rubrics, answers))
    assert [point.score for point in result.curve] == [1.0, 1.0]
    assert result.examples_scored == 1 and result.unscorable == ["penalty-only"]
    assert result.ungraded_criteria == 2
    assert result.graded_positive_points_coverage == 0.25
    negative = result.negative_criteria
    assert (negative.graded, negative.ungraded, negative.triggered_in_any_run) == (1, 1, 1)
    assert negative.share_per_answer == 0.5
    assert [row.prompt_id for row in negative.triggered] == ["penalty-only"]
    # One example cannot show how much results vary between examples.
    assert {(point.ci_low, point.ci_high) for point in result.curve} == {(None, None)}


def test_clipping_and_answers_graded_twice_are_disclosed(tmp_path: Path) -> None:
    rubrics = {"a": [_rule("good", 1), _rule("bad", -3)]}
    answers = [{"a": "good"}, {"a": "bad"}, {"a": "good"}]
    result = worst_at_k_report(_runs(tmp_path, rubrics, answers))
    assert [point.mean_unclipped for point in result.curve][::2] == [
        pytest.approx(-1 / 3, abs=1e-12),
        -3.0,
    ]
    assert [point.score for point in result.curve] == [0.0, 0.0, 0.0]
    assert result.drop == 0 and result.drop_unclipped == pytest.approx(8 / 3)
    assert result.identical_runs == [[1, 3]]
    text = result.render()
    assert "without clipping the drop is 2.667" in text
    assert "Runs 1, 3 have the same verdicts" in text


def test_rounding_noise_cannot_fail_a_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rubrics = {key: [_rule("good", 7), _rule("extra", 3)] for key in "abc"}
    paths = _runs(tmp_path, rubrics, [dict.fromkeys("abc", "good" + " x" * i) for i in range(7)])
    gates = [f"--min-worst-at-k={k}=0.7" for k in range(1, 8)]
    capsys.readouterr()
    assert main(["worst-at-k", *map(str, paths), *gates]) == 0


def test_long_tables_say_how_many_rows_are_left_out(tmp_path: Path) -> None:
    ids = [f"q{number:02}" for number in range(12)]
    rubrics = {key: [_rule("good", 1), _rule("bad", -1)] for key in ids}
    answers = [dict.fromkeys(ids, "good"), dict.fromkeys(ids, "bad")]
    result = worst_at_k_report(_runs(tmp_path, rubrics, answers))
    assert len(result.examples) == len(result.negative_criteria.triggered) == 12
    for markdown in (False, True):
        text = result.render(markdown=markdown)
        assert text.count("2 more in the JSON output") == 2
        assert text.count("q09") == 2 and "q10" not in text
