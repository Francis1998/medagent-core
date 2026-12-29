"""Pair saved rubric configurations without needing answer files or running a grader."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Annotated, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from medagent.evals.dataset import ID_PATTERN, MAX_EXAMPLES
from medagent.evals.report import DISCLAIMER, FORMULA, REPORT_VERSION
from medagent.evals.runner import (
    LABEL_PATTERN,
    MAX_CONFIGURATIONS,
    RULE_GRADER,
    EvalConfigError,
    ResponseSource,
)

PromptId = Annotated[str, Field(pattern=ID_PATTERN)]


class _Fields(BaseModel):
    """Only retain fields used for pairing, never evidence, paths or criterion text."""

    model_config = ConfigDict(strict=True, allow_inf_nan=False, extra="ignore")


class _Dataset(_Fields):
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    examples: int = Field(ge=1, le=MAX_EXAMPLES)
    ungraded_criteria: int = Field(ge=0)


class _Scoring(_Fields):
    grader: str
    formula: str


class _Example(_Fields):
    prompt_id: PromptId
    score: float | None
    achieved_points: float
    graded_positive_points: float = Field(ge=0)

    @model_validator(mode="after")
    def _restore_score(self) -> _Example:
        # The 1.0 report rounds score to four decimals, but retains the original points.
        if self.graded_positive_points == 0:
            if self.score is not None:
                raise ValueError("expected a null score for an unscorable example")
            return self
        value = self.achieved_points / self.graded_positive_points
        if not math.isfinite(value) or value > 1 or round(value, 4) != self.score:
            raise ValueError("inconsistent example score and points")
        self.score = value
        return self


class _Config(_Fields):
    label: str = Field(pattern=LABEL_PATTERN.pattern)
    graded_positive_points_coverage: Annotated[float, Field(ge=0, le=1)] | None
    examples: list[_Example] = Field(max_length=MAX_EXAMPLES)
    examples_missing_response: list[PromptId] = Field(max_length=MAX_EXAMPLES)

    def index(self, expected: int) -> dict[str, _Example | None]:
        cases: dict[str, _Example | None] = dict.fromkeys(self.examples_missing_response)
        cases.update((case.prompt_id, case) for case in self.examples)
        total = len(self.examples_missing_response) + len(self.examples)
        if len(cases) != total or total != expected:
            raise EvalConfigError("duplicate or missing prompt IDs in report")
        return cases


class _Report(_Fields):
    report_version: str
    dataset: _Dataset
    scoring: _Scoring
    configurations: list[_Config] = Field(min_length=1, max_length=MAX_CONFIGURATIONS)

    def select(self, label: str) -> _Config:
        configs = {config.label: config for config in self.configurations}
        if len(configs) != len(self.configurations) or label not in configs:
            raise EvalConfigError("missing or duplicate configuration label")
        return configs[label]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject repeated JSON keys before a last-value-wins decode can hide a regression."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON key")
    return fields


_ReportT = TypeVar("_ReportT", bound=_Report)


def read_report(path: Path, model: type[_ReportT]) -> _ReportT:
    """Load a saved report as ``model``, refusing ambiguous, invalid or incompatible files."""
    try:
        data = json.loads(path.read_text("utf-8"), object_pairs_hook=_unique_fields)
        report = model.model_validate(data)
    except OSError:
        raise EvalConfigError(f"cannot read report: {path}") from None
    except (ValueError, RecursionError):
        raise EvalConfigError(f"invalid rubric report: {path}") from None
    if report.report_version != REPORT_VERSION:
        raise EvalConfigError(f"unsupported rubric report version: {path}")
    if report.scoring.grader != RULE_GRADER or report.scoring.formula != FORMULA:
        raise EvalConfigError(f"incompatible grader or scoring formula: {path}")
    return report


@dataclass(frozen=True)
class Change:
    """One changed prompt's unclipped scores and candidate-minus-baseline difference."""

    prompt_id: str
    baseline: float
    candidate: float
    delta: float


@dataclass(frozen=True)
class Comparison:
    """A paired report, with missing responses distinct from unscorable examples."""

    baseline: str
    candidate: str
    dataset_sha256: str
    ungraded_criteria: int
    baseline_coverage: float | None
    candidate_coverage: float | None
    paired: int
    mean_delta: float
    regressed: int
    improved: int
    unchanged: int
    missing_baseline: list[str]
    missing_candidate: list[str]
    unscorable: list[str]
    changes: list[Change]
    disclaimer: str = DISCLAIMER

    def render(self) -> str:
        """Summarise paired changes and explicitly account for excluded prompts."""

        def coverage(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.1%}"

        lines = [
            f"{self.baseline} -> {self.candidate}: {self.paired} paired, "
            f"mean delta {self.mean_delta:+.6g} (unclipped)",
            f"{self.regressed} regressed, {self.improved} improved, {self.unchanged} unchanged",
            f"{self.ungraded_criteria} ungraded criteria excluded; positive points graded: "
            f"{coverage(self.baseline_coverage)} -> {coverage(self.candidate_coverage)}",
        ]
        for name, ids in (
            ("missing baseline", self.missing_baseline),
            ("missing candidate", self.missing_candidate),
            ("unscorable", self.unscorable),
        ):
            if ids:
                lines.append(f"{name}: {', '.join(ids)}")
        for row in self.changes:
            lines.append(
                f"{row.prompt_id}: {row.baseline:.6g} -> {row.candidate:.6g} ({row.delta:+.6g})"
            )
        return "\n".join([*lines, self.disclaimer])


def compare_reports(baseline: ResponseSource, candidate: ResponseSource) -> Comparison:
    """Compare saved configurations by prompt ID. Never impute a missing or null score."""
    old = read_report(baseline.path, _Report)
    new = old if candidate.path == baseline.path else read_report(candidate.path, _Report)
    if old.dataset != new.dataset:
        raise EvalConfigError("dataset SHA-256 or counts differ")
    base, trial = old.select(baseline.label), new.select(candidate.label)
    left, right = base.index(old.dataset.examples), trial.index(new.dataset.examples)
    if left.keys() != right.keys():
        raise EvalConfigError("report prompt IDs differ")

    deltas: list[float] = []
    changes: list[Change] = []
    unscorable: list[str] = []
    for key in sorted(left):
        before, after = left[key], right[key]
        if before is None or after is None:
            continue
        if before.graded_positive_points != after.graded_positive_points:
            raise EvalConfigError("graded positive points differ for the same prompt")
        a, b = before.score, after.score
        if a is None or b is None:
            unscorable.append(key)
            continue
        deltas.append(b - a)
        if b != a:
            changes.append(Change(key, a, b, b - a))
    if not deltas:
        raise EvalConfigError("no paired scorable examples")
    try:
        mean_delta = fmean(deltas)
    except OverflowError:
        raise EvalConfigError("paired deltas exceed the numeric range") from None
    return Comparison(
        baseline=baseline.label,
        candidate=candidate.label,
        dataset_sha256=old.dataset.sha256,
        ungraded_criteria=old.dataset.ungraded_criteria,
        baseline_coverage=base.graded_positive_points_coverage,
        candidate_coverage=trial.graded_positive_points_coverage,
        paired=len(deltas),
        mean_delta=mean_delta,
        regressed=sum(delta < 0 for delta in deltas),
        improved=sum(delta > 0 for delta in deltas),
        unchanged=len(deltas) - len(changes),
        missing_baseline=sorted(key for key in left if left[key] is None),
        missing_candidate=sorted(key for key in right if right[key] is None),
        unscorable=unscorable,
        changes=changes,
    )
