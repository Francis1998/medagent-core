"""Calibration: values checked by hand and against other libraries, refusals, gates, SVG."""

from __future__ import annotations

import json
import random
from fractions import Fraction
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest

from medagent.api.schemas import AnalyzeResponse
from medagent.config import settings
from medagent.evals.calibration import _row_eces, calibration_report, reliability_svg
from medagent.evals.cli import main
from medagent.models import AgentState, ClinicalReasoning, EvidenceItem, Hypothesis
from medagent.reasoning.bayesian import calibrate_confidence, rank_hypotheses

EXAMPLE = Path(__file__).resolve().parents[3] / "examples" / "calibration" / "predictions.jsonl"
CANARY = "Zebulon-Quartz-7781"


@pytest.fixture(autouse=True)
def _default_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "agent_confidence_threshold", 0.6)


def _record(
    case_id: str, scores: list[float], *, right_at: int | None = 1, overall: float = 0.5, **extra
) -> dict:
    labels = [f"other {place}" for place in range(1, len(scores) + 1)]
    if right_at:
        labels[right_at - 1] = "Gout"
    hypotheses = [
        {"label": label, "bayesian_score": score, "rank": place}
        for place, (label, score) in enumerate(zip(labels, scores, strict=True), 1)
    ]
    result = {"ranked_hypotheses": hypotheses, "overall_confidence": overall}
    return {"case_id": case_id, "reference": ["Gout"], "result": result, **extra}


def _write(tmp_path: Path, records: list[dict], name: str = "predictions.jsonl") -> Path:
    path = tmp_path / name
    path.write_text("".join(json.dumps(record) + "\n" for record in records), "utf-8")
    return path


def _pairs(tmp_path: Path, pairs: list[tuple[float, int]]) -> Path:
    records = [
        _record(f"c{number}", [score], right_at=1 if hit else None)
        for number, (score, hit) in enumerate(pairs)
    ]
    return _write(tmp_path, records)


def test_example_matches_the_hand_calculation_in_the_guide() -> None:
    result = calibration_report(EXAMPLE)
    measured = result.calibration
    assert measured is not None
    assert (result.top_1.count, result.top_3.count, result.cases) == (22, 32, 40)
    # statsmodels 0.14 proportion_confint(22, 40, method="wilson")
    assert (result.top_1.ci_low, result.top_1.ci_high) == pytest.approx(
        (0.3982909179893205, 0.6929469218909509)
    )
    assert measured.mean_confidence.value == pytest.approx(0.63)
    assert measured.overconfidence.value == pytest.approx(0.08)
    # scikit-learn brier_score_loss, and netcal ECE(5) for the equal-width value
    assert measured.brier_top_1.value == pytest.approx(0.2735)
    assert measured.equal_width.ece.value == pytest.approx(0.11)
    assert [(item.accuracy.count, item.accuracy.n) for item in measured.equal_width.bins] == [
        (3, 8),
        (5, 10),
        (6, 10),
        (8, 12),
    ]
    assert measured.equal_width.max_error == pytest.approx(0.9 - 8 / 12)
    # Bins of equal count separate 0.85 (6 of 6 right) from 0.95 (2 of 6 right).
    assert measured.equal_count.ece.value == pytest.approx(0.155)
    assert [(item.accuracy.count, item.accuracy.n) for item in measured.equal_count.bins] == [
        (3, 8),
        (5, 10),
        (6, 10),
        (6, 6),
        (2, 6),
    ]
    # Those two bins have only 6 cases, so the maximum error must not use them.
    assert measured.equal_count.max_error == pytest.approx(0.1)
    assert measured.equal_count.max_error_bins == 2
    row = result.at_escalation
    assert (row.threshold, row.coverage.count, row.risk.count) == (0.6, 15, 6)
    assert len(result.wrong_but_answered) == 6
    assert result.recorded is not None
    assert (result.recorded.coverage.count, result.recorded.risk.count) == (13, 5)


def test_example_follows_the_products_own_confidence_formula() -> None:
    for line in EXAMPLE.read_text("utf-8").splitlines():
        result = json.loads(line)["result"]
        scores = [item["bayesian_score"] for item in result["ranked_hypotheses"]]
        assert result["overall_confidence"] == calibrate_confidence(scores)
        assert result["escalated"] or result["overall_confidence"] >= 0.6


@pytest.mark.parametrize(
    ("bins", "netcal_ece"), [(5, 0.1516833333333333), (10, 0.15487666666666663)]
)
def test_random_scores_agree_with_netcal_and_scikit_learn(
    tmp_path: Path, bins: int, netcal_ece: float
) -> None:
    rng = random.Random(7)
    scores = [round(rng.random(), 4) for _ in range(60)]
    pairs = [(score, int(rng.random() < score**1.5)) for score in scores]
    result = calibration_report(_pairs(tmp_path, pairs), bins=bins, bootstrap_samples=0)
    assert result.calibration is not None
    assert result.calibration.brier_top_1.value == pytest.approx(0.14376987500000002)
    assert result.calibration.equal_width.ece.value == pytest.approx(netcal_ece)
    # 60 different scores: equal-count bins are consecutive slices of the sorted cases.
    size = 60 // bins
    ordered = sorted((Fraction(str(score)), hit) for score, hit in pairs)
    slices = [ordered[start : start + size] for start in range(0, 60, size)]
    expected = sum(abs(sum(score - hit for score, hit in part)) for part in slices) / 60
    assert result.calibration.equal_count.ece.value == pytest.approx(float(expected))


def test_resampled_ece_equals_a_plain_loop_when_scores_repeat() -> None:
    rng = random.Random(3)
    rows = [[(rng.randint(0, 10) / 10, rng.randint(0, 1)) for _ in range(23)] for _ in range(30)]
    scores = np.array([[score for score, _ in row] for row in rows])
    right = np.array([[hit for _, hit in row] for row in rows], dtype=float)
    width, count = _row_eces(scores, right, 4)
    for row, by_width, by_count in zip(rows, width, count, strict=True):
        wide: dict[int, float] = {}
        even: dict[int, float] = {}
        for score, hit in row:
            edge = next(number for number in range(4) if score <= (number + 1) / 4)
            place = sum(other < score for other, _ in row) * 4 // 23
            wide[edge] = wide.get(edge, 0) + score - hit
            even[place] = even.get(place, 0) + score - hit
        assert by_width == pytest.approx(sum(map(abs, wide.values())) / 23)
        assert by_count == pytest.approx(sum(map(abs, even.values())) / 23)


def test_ece_expected_by_chance_and_reproducible_intervals(tmp_path: Path) -> None:
    # Two cases at 0.5: 0, 1 or 2 are right with probability 1/4, 1/2, 1/4, so a calibrated
    # tool has an ECE of 0.5, 0, 0.5 and 0.25 on average.
    path = _pairs(tmp_path, [(0.5, 1), (0.5, 0)])
    result = calibration_report(path, bootstrap_samples=20_000)
    assert result.calibration is not None
    assert result.calibration.equal_width.ece.value == 0
    assert result.calibration.equal_width.chance_mean == pytest.approx(0.25, abs=0.01)
    assert result.calibration.equal_width.chance_high == 0.5

    lines = EXAMPLE.read_text("utf-8").splitlines()
    reordered = tmp_path / "reordered.jsonl"
    reordered.write_text("\n".join(lines[::-1]), "utf-8")
    first = calibration_report(EXAMPLE)
    assert calibration_report(reordered).calibration == first.calibration
    assert calibration_report(EXAMPLE, seed=1).calibration != first.calibration


def test_scores_on_an_edge_belong_to_the_bin_below(tmp_path: Path) -> None:
    scores = [0.0, 0.2, 0.2001, 0.6, 0.8, 1.0]
    result = calibration_report(_pairs(tmp_path, [(score, 1) for score in scores]))
    assert result.calibration is not None
    counts = {item.high: item.accuracy.n for item in result.calibration.equal_width.bins}
    assert counts == {0.2: 2, 0.4: 1, 0.6: 1, 0.8: 1, 1.0: 1}


@pytest.mark.parametrize(
    ("label", "right"),
    [
        ("  gastro-oesophageal\tREFLUX  disease ", True),
        ("gerd", True),
        ("Me\u0301nie\u0300re's disease", True),
        ("Gastro-oesophageal reflux", False),
        ("Gastroesophageal reflux disease", False),
        ("GERD (suspected)", False),
        ("", False),
    ],
)
def test_names_match_exactly_or_not_at_all(tmp_path: Path, label: str, right: bool) -> None:
    record = _record("c1", [0.9], synonyms=["GERD"])
    record["reference"] = ["Gastro-oesophageal reflux disease", "M\u00e9ni\u00e8re's Disease"]
    record["result"]["ranked_hypotheses"][0]["label"] = label
    result = calibration_report(_write(tmp_path, [record]))
    assert (result.top_1.count, result.top_3.count) == (int(right), int(right))


def test_ties_repeated_names_and_scores_above_one_in_total(tmp_path: Path) -> None:
    tied = _record("tied", [0.8, 0.8, 0.1], right_at=2)
    repeated = _record("repeated", [0.7, 0.6, 0.5, 0.4], right_at=4)
    for place in (1, 2):
        repeated["result"]["ranked_hypotheses"][place]["label"] = "OTHER 1"
    result = calibration_report(_write(tmp_path, [tied, repeated]))
    # The recorded order counts: a tie is not resolved in the tool's favour, and a repeated
    # name does not move the reference from fourth to third place.
    assert (result.top_1.count, result.top_3.count) == (0, 1)
    notes = "\n".join(result.notes)
    assert "tie for first place: 1." in notes
    assert "list a name twice: 1." in notes
    assert "add up to more than 1: 2." in notes


def test_cases_without_a_hypothesis_do_not_improve_calibration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    silent = [_record(f"s{number}", [], right_at=None, overall=0.0) for number in range(8)]
    stated = [_record("right", [0.9], overall=0.9), _record("wrong", [0.9], right_at=None)]
    result = calibration_report(_write(tmp_path, silent + stated))
    assert (result.top_1.count, result.top_1.n) == (1, 10)
    assert result.calibration is not None
    assert result.calibration.cases == 2
    assert result.calibration.equal_width.ece.value == pytest.approx(0.4)
    assert result.selective[0].threshold == 0
    assert (result.selective[0].coverage.count, result.selective[0].risk.count) == (2, 1)

    path = str(_write(tmp_path, silent, "silent.jsonl"))
    assert main(["calibration", path]) == 0
    assert "answered 0 of 8 cases, wrong 0." in capsys.readouterr().out
    # A gate must not pass because there was nothing to measure.
    assert main(["calibration", path, "--max-ece", "1", "--max-selective-risk", "1"]) == 1
    errors = capsys.readouterr().err.splitlines()
    assert len(errors) == 2 and all("cannot be computed" in line for line in errors)
    assert main(["calibration", path, "--svg", str(tmp_path / "x.svg")]) == 2


def test_threshold_comes_from_the_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "agent_confidence_threshold", 0.65)
    # The product escalates below the threshold, so a case exactly on it is answered.
    records = [
        _record("on", [0.9], right_at=None, overall=0.65, synonyms=[]),
        _record("under", [0.9], overall=0.6499),
    ]
    for record in records:
        record["result"]["escalated"] = False
    path = str(_write(tmp_path, records))
    assert main(["calibration", path, "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [row["threshold"] for row in result["selective"]][6:8] == [0.6, 0.65]
    current = [row for row in result["selective"] if row["is_escalation_threshold"]]
    assert [(row["threshold"], row["coverage"]["count"]) for row in current] == [(0.65, 1)]
    assert result["wrong_but_answered"] == ["on"]
    assert any("this threshold escalates them: 1." in note for note in result["notes"])


def test_gates_and_output_formats(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["calibration", str(EXAMPLE)]
    # Limits equal to the measured values pass: 0.155 and 6 of 15.
    assert main([*args, "--max-ece", "0.155", "--max-selective-risk", "0.4"]) == 0
    text = capsys.readouterr()
    assert not text.err
    assert "answered 15 of 40 cases, wrong 6 (40.0%, 95% CI 19.8% to 64.3%)" in text.out
    assert "small sample, n = 40" in text.out and "not clinical validation" in text.out

    gates = ["--max-ece", "0.12", "--max-selective-risk", "0.39"]
    assert main([*args, *gates, "--format", "markdown"]) == 1
    output = capsys.readouterr()
    assert output.err.splitlines() == [
        "ECE (equal-count bins) 0.155 is above 0.12",
        "selective risk 0.4 at threshold 0.6 (6 of 15 answered cases wrong) is above 0.39",
    ]
    assert "| 0.6 (escalation) | 15 of 40 | 37.5% | 6 | 40.0% | 19.8% to 64.3% |" in output.out


def _hypothesis(**change):
    return lambda record: record["result"]["ranked_hypotheses"][0].update(change)


def _without(field: str):
    return lambda record: record["result"]["ranked_hypotheses"][0].pop(field)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_hypothesis(bayesian_score=float("nan")), "bayesian_score: Input should be a finite"),
        (_hypothesis(bayesian_score=float("inf")), "bayesian_score: Input should be"),
        (_hypothesis(bayesian_score=1.01), "bayesian_score: Input should be less than or equal"),
        (_hypothesis(bayesian_score=10**400), "bayesian_score: "),
        (_hypothesis(bayesian_score=True), "bayesian_score: Input should be a valid number"),
        (_hypothesis(bayesian_score="0.9"), "bayesian_score: Input should be a valid number"),
        (_without("bayesian_score"), "bayesian_score: Field required"),
        (_hypothesis(rank=2), "rank must count 1, 2, 3"),
        (_hypothesis(bayesian_score=0.1), "sorted by bayesian_score, highest first"),
        (lambda record: record["result"].pop("overall_confidence"), "overall_confidence: Field"),
        (lambda record: record.pop("result"), "result: Field required"),
        (lambda record: record.update(reference=CANARY), "reference: Input should be a valid list"),
        (lambda record: record.update(reference=[]), "reference: List should have at least 1"),
        (lambda record: record.update(synonyms=[" \t"]), "synonyms: Value error, names must not"),
        # A misspelt field would otherwise silently count the case as wrong.
        (lambda record: record.update({CANARY: ["PE"]}), "<unknown>: Extra inputs"),
        (lambda record: record.update(case_id="c1"), "duplicate case_id (first used on line 1)"),
    ],
)
def test_invalid_records_are_refused_without_echoing_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change, message: str
) -> None:
    bad = _record("c2", [0.8, 0.3])
    bad["result"]["ranked_hypotheses"][1]["label"] = CANARY
    change(bad)
    path = _write(tmp_path, [_record("c1", [0.9]), bad])
    assert main(["calibration", str(path)]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert f"{path}:2: " in output.err and message in output.err
    assert CANARY not in output.err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "no cases found"),
        (b"[1]", ":1: each line must be a JSON object"),
        (b'{"case_id": "a", "case_id": "b"}', ":1: invalid JSON (repeated key"),
        (b"[" * 200_000, ":1: invalid JSON"),
        (b'{"case_id": "\xff"}', ":1: line is not valid UTF-8"),
        (b" " * 5_000_001, ":1: line is longer than"),
    ],
)
def test_unreadable_files_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes, message: str
) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_bytes(content)
    assert main(["calibration", str(path)]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("option", ["--bins=1", "--bins=51", "--confidence=1", "--svg=out.jsonl"])
def test_settings_out_of_range_are_refused(option: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["calibration", str(EXAMPLE), option]) == 2
    assert not capsys.readouterr().out


def test_a_saved_analyze_response_needs_only_an_id_and_a_reference(tmp_path: Path) -> None:
    evidence = [EvidenceItem(direction="FOR", statement=CANARY, strength=0.9)]
    ranked = rank_hypotheses(
        [Hypothesis(label="Migraine"), Hypothesis(label="Gout", evidence_for=evidence)]
    )
    overall = calibrate_confidence([item.bayesian_score for item in ranked])
    response = AnalyzeResponse(
        session_id="s1",
        elapsed_seconds=0.1,
        result=ClinicalReasoning(
            session_id="s1",
            query=CANARY,
            state_reached=AgentState.ESCALATE,
            ranked_hypotheses=ranked,
            overall_confidence=overall,
            escalated=True,
        ),
    )
    record = {**json.loads(response.model_dump_json()), "case_id": "c1", "reference": ["gout"]}
    result = calibration_report(_write(tmp_path, [record]))
    assert result.top_1.count == 1
    assert result.recorded is not None and result.recorded.coverage.count == 0
    assert CANARY not in result.render() and CANARY not in repr(result)


def test_diagram_is_wellformed_described_and_escaped(tmp_path: Path) -> None:
    path = tmp_path / 'a<b>&"c".jsonl'
    path.write_bytes(EXAMPLE.read_bytes())
    svg = tmp_path / "diagram.svg"
    assert main(["calibration", str(path), "--svg", str(svg)]) == 0
    root = ElementTree.fromstring(svg.read_text("utf-8"))
    space = "{http://www.w3.org/2000/svg}"
    assert root.get("role") == "img" and root.get("aria-labelledby") == "title desc"
    assert root.findtext(f"{space}title") == f"Reliability diagram: {path.name}"
    description = root.findtext(f"{space}desc") or ""
    assert "Score (0.8, 1]: 12 cases, mean confidence 0.900, 8 right (66.7%" in description
    points = root.findall(f"{space}circle")
    assert len(points) == 4
    # x: 70 + 0.9 * 400; y: 60 + (1 - 8/12) * 400
    assert (points[-1].get("cx"), points[-1].get("cy")) == ("430.0", "193.3")
    assert reliability_svg(calibration_report(path)) == svg.read_text("utf-8")
