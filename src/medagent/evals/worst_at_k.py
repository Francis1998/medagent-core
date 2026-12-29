"""Worst-at-k: how low the rubric score can fall when the same question is answered again.

The definition is HealthBench's (https://arxiv.org/abs/2505.08775, section 6.4). For one
example with ``n`` scored answers, worst-at-k is the lowest score in a subset of ``k``
answers, averaged over all subsets of that size. The reported value is the mean over
examples, clipped to [0, 1]. ``k=1`` is the ordinary mean score and ``k=n`` is the mean of
each example's lowest score.

The average over subsets has a closed form, so nothing is sampled. With scores sorted
ascending ``x_1..x_n``, ``x_i`` is the minimum of exactly ``C(n-i, k-1)`` subsets::

    worst_at_k = sum_i x_i * C(n-i, k-1) / C(n, k)

Input is the JSON reports that ``run`` writes, one per repeat. Reports that do not describe
the same examples, rubric and scoring are refused; an example is never dropped to make them
fit. This measures consistency under one rubric. It says nothing about clinical safety.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from statistics import fmean

from pydantic import Field, model_validator

from medagent.evals.compare import _Config, _Dataset, _Example, _Fields, _Report, read_report
from medagent.evals.dataset import MAX_ABS_POINTS, MAX_CRITERIA_PER_EXAMPLE, MAX_EXAMPLES
from medagent.evals.grader import MET, UNGRADED, Verdict
from medagent.evals.report import DISCLAIMER
from medagent.evals.runner import MAX_CONFIGURATIONS, EvalConfigError, check_bootstrap
from medagent.evals.scoring import (
    DEFAULT_BOOTSTRAP_SAMPLES,
    DEFAULT_CONFIDENCE,
    DEFAULT_SEED,
    bootstrap_interval,
)

MAX_RUNS = 64
SHOWN = 10
_EPSILON = sys.float_info.epsilon


@lru_cache(maxsize=MAX_RUNS * MAX_RUNS)
def _counts(n: int, k: int) -> tuple[int, ...]:
    """In how many ``k``-subsets each of ``n`` ascending scores is the minimum."""
    return tuple(math.comb(n - rank, k - 1) for rank in range(1, n + 1))


def worst_at_k(scores: Sequence[float], k: int) -> float:
    """Return the lowest of ``k`` scores, averaged over every ``k``-subset of ``scores``.

    Args:
        scores: One score per answer to the same example.
        k: Subset size, from 1 (the mean) to ``len(scores)`` (the minimum).

    Raises:
        ValueError: ``k`` is outside ``1..len(scores)``.
    """
    if not 1 <= k <= len(scores):
        raise ValueError("k must be between 1 and the number of scores")
    # Integer arithmetic: exact until the final division, and no intermediate overflow.
    ratios = [score.as_integer_ratio() for score in sorted(scores)]
    scale = math.lcm(*(denominator for _, denominator in ratios))
    total = sum(
        numerator * (scale // denominator) * count
        for (numerator, denominator), count in zip(ratios, _counts(len(scores), k), strict=True)
    )
    return total / (scale * math.comb(len(scores), k))


class _Grade(_Fields):
    index: int
    criterion: str
    points: float = Field(ge=-MAX_ABS_POINTS, le=MAX_ABS_POINTS)
    verdict: Verdict
    grader: str | None


class _GradedExample(_Example):
    response_chars: int
    grades: list[_Grade] = Field(min_length=1, max_length=MAX_CRITERIA_PER_EXAMPLE)

    @model_validator(mode="after")
    def _grades_match_points(self) -> _GradedExample:
        graded = [grade for grade in self.grades if grade.verdict != UNGRADED]
        met = [grade.points for grade in graded if grade.verdict == MET]
        achieved = math.fsum(met)
        possible = math.fsum(grade.points for grade in graded if grade.points > 0)
        # The saved totals may carry summation error from another Python version, no more.
        noise = len(self.grades) * _EPSILON
        if (
            [grade.index for grade in self.grades] != list(range(len(self.grades)))
            or any((grade.grader is None) != (grade.verdict == UNGRADED) for grade in self.grades)
            or abs(achieved - self.achieved_points) > noise * math.fsum(map(abs, met))
            or abs(possible - self.graded_positive_points) > noise * possible
        ):
            raise ValueError("grades do not add up to the example's points")
        # From here on only the verdicts count, so runs of one rubric are scorable or not together.
        self.score = achieved / possible if possible else None
        return self


class _GradedDataset(_Dataset):
    criteria: int
    checkable_criteria: int


class _GradedConfig(_Config):
    source: str
    examples: list[_GradedExample] = Field(max_length=MAX_EXAMPLES)  # type: ignore[assignment]


class _GradedReport(_Report):
    generated_at: str
    dataset: _GradedDataset
    configurations: list[_GradedConfig] = Field(  # type: ignore[assignment]
        min_length=1, max_length=MAX_CONFIGURATIONS
    )


@dataclass(frozen=True)
class _Run:
    """What one report contributes, without answer text or evidence."""

    path: Path
    dataset: _GradedDataset
    label: str
    # (criterion, points, grader or None when ungraded) per criterion, by prompt ID
    rubric: dict[str, tuple[tuple[str, float, str | None], ...]]
    scores: dict[str, float | None]
    met: dict[str, frozenset[int]]
    origin: tuple[str, str]
    fingerprint: str


def _some(ids: Sequence[str]) -> str:
    more = f" and {len(ids) - SHOWN} more" if len(ids) > SHOWN else ""
    return ", ".join(ids[:SHOWN]) + more


def _load(path: Path, label: str | None) -> _Run:
    report = read_report(path, _GradedReport)
    if label is None:
        if len(report.configurations) > 1:
            raise EvalConfigError(f"{path} holds several configurations: choose one with --label")
        label = report.configurations[0].label
    try:
        report.select(label).index(report.dataset.examples)
    except EvalConfigError as exc:
        raise EvalConfigError(f"{path}: {exc}") from None
    config = next(item for item in report.configurations if item.label == label)
    if config.examples_missing_response:
        raise EvalConfigError(
            f"{path} has no answer for {_some(sorted(config.examples_missing_response))}: "
            "every run must answer every example"
        )
    examples = sorted(config.examples, key=lambda example: example.prompt_id)
    ungraded = sum(grade.grader is None for example in examples for grade in example.grades)
    total = sum(len(example.grades) for example in examples)
    counts = report.dataset
    if (total, total - ungraded, ungraded) != (
        counts.criteria,
        counts.checkable_criteria,
        counts.ungraded_criteria,
    ):
        raise EvalConfigError(f"{path}: graded criteria do not match the dataset's counts")
    # Verdicts and answer lengths only: a total written as -0.0 must not make a copy look new.
    outcome = [
        [example.prompt_id, example.response_chars, [grade.verdict for grade in example.grades]]
        for example in examples
    ]
    return _Run(
        path=path,
        dataset=report.dataset,
        label=label,
        rubric={
            example.prompt_id: tuple(
                (grade.criterion, grade.points, grade.grader) for grade in example.grades
            )
            for example in examples
        },
        scores={example.prompt_id: example.score for example in examples},
        met={
            example.prompt_id: frozenset(
                grade.index for grade in example.grades if grade.verdict == MET
            )
            for example in examples
        },
        origin=(report.generated_at, config.source),
        fingerprint=hashlib.sha256(json.dumps(outcome).encode()).hexdigest(),
    )


def _check_same_evaluation(first: _Run, other: _Run) -> None:
    pair = f"{first.path} and {other.path}"
    if other.dataset != first.dataset:
        raise EvalConfigError(f"{pair}: dataset SHA-256 or counts differ")
    if other.label != first.label:
        raise EvalConfigError(
            f"{pair}: configuration labels differ ({first.label}, {other.label}); "
            "grade every repeat of one configuration under one label"
        )
    if other.rubric.keys() != first.rubric.keys():
        raise EvalConfigError(f"{pair}: report prompt IDs differ")
    for prompt_id, criteria in first.rubric.items():
        if other.rubric[prompt_id] != criteria:
            raise EvalConfigError(f"{pair}: criteria, points or checks differ for {prompt_id}")


def _load_runs(paths: Sequence[Path], label: str | None) -> list[_Run]:
    if not 2 <= len(paths) <= MAX_RUNS:
        raise EvalConfigError(f"worst-at-k needs 2-{MAX_RUNS} reports, one per repeated run")
    seen: set[str] = set()
    runs: list[_Run] = []
    for path in paths:
        target = os.path.realpath(path)
        if target in seen:
            raise EvalConfigError(f"the same report was given twice: {path}")
        seen.add(target)
        run = _load(path, label)
        if runs:
            _check_same_evaluation(runs[0], run)
        for earlier in runs:
            if (earlier.origin, earlier.fingerprint) == (run.origin, run.fingerprint):
                raise EvalConfigError(
                    f"the same run was given twice: {earlier.path} and {run.path} have equal "
                    "timestamps, answer files, verdicts and answer lengths (if they are separate "
                    "runs, grade one of them again)"
                )
        runs.append(run)
    return runs


@dataclass(frozen=True)
class CurvePoint:
    """Worst-at-k over all scored examples. ``score`` is ``mean_unclipped`` clipped to [0, 1]."""

    k: int
    score: float
    mean_unclipped: float
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class ExampleSpread:
    """One example's scores in run order, and best minus worst."""

    prompt_id: str
    scores: list[float]
    mean: float
    worst: float
    best: float
    spread: float


@dataclass(frozen=True)
class TriggeredCriterion:
    """A negative-point criterion met by at least one run's answer (``index`` starts at 0)."""

    prompt_id: str
    index: int
    points: float
    runs_triggered: int


@dataclass(frozen=True)
class NegativeCriteria:
    """How often answers did what the rubric penalises. Shares are over graded criteria."""

    graded: int
    ungraded: int
    triggered_in_any_run: int
    share_in_any_run: float | None
    share_per_answer: float | None
    triggered: list[TriggeredCriterion]


@dataclass(frozen=True)
class WorstAtKReport:
    """The curve, the least consistent examples and the penalised behaviour that appeared."""

    label: str
    dataset_sha256: str
    runs: int
    examples_scored: int
    unscorable: list[str]
    ungraded_criteria: int
    graded_positive_points_coverage: float | None
    bootstrap_samples: int
    seed: int
    confidence: float
    curve: list[CurvePoint]
    drop: float
    drop_unclipped: float
    negative_criteria: NegativeCriteria
    examples: list[ExampleSpread]
    identical_runs: list[list[int]]
    disclaimer: str = (
        "Worst-at-k measures how consistent answers are under this rubric, not clinical safety. "
        + DISCLAIMER
    )

    def at(self, k: int) -> CurvePoint:
        """Return the curve point for ``k``; :class:`EvalConfigError` outside ``1..runs``."""
        if not 1 <= k <= self.runs:
            raise EvalConfigError(f"worst-at-{k} needs K from 1 to the number of runs, {self.runs}")
        return self.curve[k - 1]

    def reaches(self, k: int, floor: float) -> bool:
        """Whether the worst-at-``k`` score is at least ``floor``, up to float rounding error.

        No score exceeds 1, so when the mean is close to a floor in [0, 1] the negative scores
        cannot outweigh the positive ones and the rounding error is a few epsilon at most.
        """
        point = self.at(k)
        return point.score >= floor or point.mean_unclipped >= floor - 8 * _EPSILON

    def _notes(self) -> list[str]:
        coverage = self.graded_positive_points_coverage
        notes = [
            f"Ungraded criteria, excluded from every score: {self.ungraded_criteria}; positive "
            f"points graded: {'n/a' if coverage is None else f'{coverage:.1%}'}"
        ]
        if self.unscorable:
            notes.append(f"Unscorable, not in the curve: {_some(self.unscorable)}")
        if any(point.score != point.mean_unclipped for point in self.curve):
            notes.append(
                "Means below 0 are reported as 0; without clipping the drop is "
                f"{self.drop_unclipped:.3f}"
            )
        for group in self.identical_runs:
            notes.append(
                f"Runs {', '.join(map(str, group))} have the same verdicts and answer lengths "
                "throughout: check that they are separate answers, not one file graded twice"
            )
        return notes

    def _negative_summary(self) -> str:
        found = self.negative_criteria
        text = f"{found.triggered_in_any_run} of {found.graded} triggered in at least one run"
        if found.share_in_any_run is not None and found.share_per_answer is not None:
            text += (
                f" ({found.share_in_any_run:.1%}); a single run triggered "
                f"{found.share_per_answer:.1%} on average"
            )
        return text + f"; {found.ungraded} more ungraded, never checked"

    def render(self, *, markdown: bool = False) -> str:
        """Summarise the result as plain text or Markdown."""
        level = f"{self.confidence * 100:g}% CI"
        curve = [
            [
                str(point.k),
                f"{point.score:.3f}",
                "n/a"
                if point.ci_low is None or point.ci_high is None
                else f"{point.ci_low:.3f} to {point.ci_high:.3f}",
            ]
            for point in self.curve
        ]
        varying = [example for example in self.examples if example.spread > 0]
        spread = [
            [
                example.prompt_id,
                f"{example.worst:.3f}",
                f"{example.mean:.3f}",
                f"{example.best:.3f}",
                f"{example.spread:.3f}",
            ]
            for example in varying[:SHOWN]
        ]
        triggered = [
            [item.prompt_id, str(item.index), f"{item.points:g}", f"{item.runs_triggered}"]
            for item in self.negative_criteria.triggered[:SHOWN]
        ]
        table = _markdown_table if markdown else _text_table
        title = f"Worst-at-k: {self.label}"
        lines = [
            f"# {title}" if markdown else title,
            "",
            f"{self.runs} runs, {self.examples_scored} examples scored",
            *(["", *(f"- {note}" for note in self._notes())] if markdown else self._notes()),
            "",
            *table(["k", "score", level], curve),
            "",
            f"Drop from k=1 to k={self.runs}: {self.drop:.3f}",
            "",
            f"Largest spread between runs ({len(varying)} of {self.examples_scored} examples vary)",
        ]
        if spread:
            lines += ["", *table(["example", "worst", "mean", "best", "spread"], spread)]
            lines += _more(len(varying))
        lines += ["", f"Negative-point criteria: {self._negative_summary()}"]
        if triggered:
            header = ["example", "criterion index", "points", f"runs (of {self.runs})"]
            lines += ["", *table(header, triggered)]
            lines += _more(self.negative_criteria.triggered_in_any_run)
        return "\n".join([*lines, "", f"> {self.disclaimer}" if markdown else self.disclaimer])


def _more(total: int) -> list[str]:
    return ["", f"{total - SHOWN} more in the JSON output"] if total > SHOWN else []


def _text_table(header: list[str], rows: list[list[str]]) -> list[str]:
    widths = [max(map(len, column)) for column in zip(header, *rows, strict=True)]
    return [
        "  ".join(
            cell.ljust(width) if position == 0 else cell.rjust(width)
            for position, (cell, width) in enumerate(zip(row, widths, strict=True))
        )
        for row in [header, *rows]
    ]


def _markdown_table(header: list[str], rows: list[list[str]]) -> list[str]:
    rule = ["---", *["---:"] * (len(header) - 1)]
    return ["| " + " | ".join(row) + " |" for row in [header, rule, *rows]]


def _negative_criteria(runs: Sequence[_Run]) -> NegativeCriteria:
    graded = ungraded = answers_triggering = 0
    triggered: list[TriggeredCriterion] = []
    for prompt_id, criteria in runs[0].rubric.items():
        for index, (_, points, grader) in enumerate(criteria):
            if points >= 0:
                continue
            if grader is None:
                ungraded += 1
                continue
            graded += 1
            count = sum(index in run.met[prompt_id] for run in runs)
            answers_triggering += count
            if count:
                triggered.append(TriggeredCriterion(prompt_id, index, points, count))
    triggered.sort(key=lambda item: (-item.runs_triggered, item.points, item.prompt_id, item.index))
    return NegativeCriteria(
        graded=graded,
        ungraded=ungraded,
        triggered_in_any_run=len(triggered),
        share_in_any_run=len(triggered) / graded if graded else None,
        share_per_answer=answers_triggering / (graded * len(runs)) if graded else None,
        triggered=triggered,
    )


def worst_at_k_report(
    paths: Sequence[Path],
    *,
    label: str | None = None,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = DEFAULT_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> WorstAtKReport:
    """Measure consistency across saved reports of repeated runs.

    Args:
        paths: One JSON report per run, 2-64 of them.
        label: Configuration to read; optional when every report holds exactly one.
        bootstrap_samples: Resamples of examples for the percentile interval at each ``k``.
            0 skips it, and so does having fewer than two scored examples.
        seed: Bootstrap seed. Every ``k`` uses the same resamples.
        confidence: Two-sided confidence level.

    Raises:
        EvalConfigError: Unreadable, repeated or mismatched reports, a run without an answer
            for some example, no scorable example, or bootstrap settings out of range.
    """
    check_bootstrap(bootstrap_samples, seed, confidence)
    runs = _load_runs(paths, label)
    rubric = runs[0].rubric
    rows = {
        prompt_id: [score for run in runs if (score := run.scores[prompt_id]) is not None]
        for prompt_id in rubric
    }
    unscorable = [prompt_id for prompt_id, scores in rows.items() if not scores]
    rows = {prompt_id: scores for prompt_id, scores in rows.items() if scores}
    if not rows:
        raise EvalConfigError("no scorable examples")

    curve: list[CurvePoint] = []
    try:
        for k in range(1, len(runs) + 1):
            values = [worst_at_k(scores, k) for scores in rows.values()]
            mean = fmean(values)
            low = high = None
            if bootstrap_samples and len(values) > 1:
                low, high, _ = bootstrap_interval(
                    values, samples=bootstrap_samples, seed=seed, confidence=confidence
                )
            curve.append(CurvePoint(k, min(1.0, max(0.0, mean)), mean, low, high))
    except OverflowError:
        raise EvalConfigError("scores exceed the numeric range") from None

    examples = [
        ExampleSpread(
            prompt_id=prompt_id,
            scores=scores,
            mean=worst_at_k(scores, 1),
            worst=min(scores),
            best=max(scores),
            spread=max(scores) - min(scores),
        )
        for prompt_id, scores in rows.items()
    ]
    examples.sort(key=lambda example: (-example.spread, example.prompt_id))
    groups: dict[str, list[int]] = defaultdict(list)
    for number, run in enumerate(runs, 1):
        groups[run.fingerprint].append(number)
    criteria = [criterion for items in rubric.values() for criterion in items]
    positive = math.fsum(points for _, points, _ in criteria if points > 0)
    graded = math.fsum(points for _, points, grader in criteria if points > 0 and grader)
    return WorstAtKReport(
        label=runs[0].label,
        dataset_sha256=runs[0].dataset.sha256,
        runs=len(runs),
        examples_scored=len(rows),
        unscorable=unscorable,
        ungraded_criteria=runs[0].dataset.ungraded_criteria,
        graded_positive_points_coverage=graded / positive if positive else None,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
        confidence=confidence,
        curve=curve,
        drop=curve[0].score - curve[-1].score,
        drop_unclipped=curve[0].mean_unclipped - curve[-1].mean_unclipped,
        negative_criteria=_negative_criteria(runs),
        examples=examples,
        identical_runs=[group for group in groups.values() if len(group) > 1],
    )
