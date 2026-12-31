"""Calibration: when the tool says 80%, is it right 80% of the time?

Reads saved ``/analyze`` responses together with the reference diagnosis of each case and
compares what the tool said with what was true. Two different numbers are examined:

* ``bayesian_score`` of the first hypothesis is meant as the probability that this hypothesis
  is right. Its calibration is measured with the binary top-1 Brier score, the expected
  calibration error (ECE) and a table per confidence bin.
* ``overall_confidence`` decides whether the tool answers or escalates to a human. It is not a
  probability (it averages up to three scores and subtracts a penalty), so it is judged by what
  it is used for: which share of cases it lets through, and how many of those are wrong.

A case is right when the reference, or a synonym listed in the record, equals the hypothesis
label after Unicode, case and whitespace normalisation. There is no fuzzy matching.

ECE is never negative, so on few cases it is above 0 even for a perfectly calibrated tool. The
report states how large it would be by chance for the same confidences and number of cases.
None of this is clinical validation.
"""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from html import escape
from pathlib import Path
from statistics import NormalDist
from typing import Annotated, Any

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from medagent.evals.compare import _unique_fields
from medagent.evals.dataset import (
    ID_PATTERN,
    MAX_EXAMPLES,
    RubricDatasetError,
    format_validation_error,
)
from medagent.evals.runner import EvalConfigError, check_bootstrap, in_unit_interval
from medagent.evals.scoring import DEFAULT_BOOTSTRAP_SAMPLES, DEFAULT_CONFIDENCE, DEFAULT_SEED
from medagent.evals.worst_at_k import _markdown_table, _some, _text_table

MAX_CASES = MAX_EXAMPLES
MAX_LINE_BYTES = 5_000_000
MAX_NAMES = 100
DEFAULT_BINS = 5
MAX_BINS = 50
MIN_BIN_CASES = 10
SMALL_SAMPLE = 100
THRESHOLD_SETTING = "AGENT_CONFIDENCE_THRESHOLD"
DISCLAIMER = (
    "RESEARCH USE ONLY. Calibration on synthetic or small data is not clinical validation and is "
    "no evidence that an answer is safe. medagent-core is not FDA-cleared and must not guide "
    "clinical decisions."
)
_CHUNK = 200

Array = np.ndarray[Any, np.dtype[Any]]


def normalise_name(name: str) -> str:
    """Return ``name`` in the form in which names are compared for equality."""
    folded = unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())
    return " ".join(folded.split())


class _Fields(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, extra="ignore")


class _Hypothesis(_Fields):
    label: str
    bayesian_score: float = Field(ge=0, le=1)
    rank: int | None = None


class _Result(_Fields):
    ranked_hypotheses: list[_Hypothesis]
    overall_confidence: float = Field(ge=0, le=1)
    escalated: bool | None = None

    @field_validator("ranked_hypotheses")
    @classmethod
    def _in_rank_order(cls, value: list[_Hypothesis]) -> list[_Hypothesis]:
        if any(item.rank not in (None, place) for place, item in enumerate(value, 1)):
            raise ValueError("rank must count 1, 2, 3, ... in list order")
        scores = [item.bayesian_score for item in value]
        if scores != sorted(scores, reverse=True):
            raise ValueError("hypotheses must be sorted by bayesian_score, highest first")
        return value


Names = Annotated[list[str], Field(max_length=MAX_NAMES)]


class _Record(_Fields):
    """A saved ``/analyze`` response plus the case's ID and reference. Other keys are refused."""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(pattern=ID_PATTERN)
    reference: Annotated[Names, Field(min_length=1)]
    synonyms: Names = Field(default_factory=list)
    result: _Result
    # The rest of the response body: accepted so that it can be saved as it is, never read.
    session_id: Any = None
    elapsed_seconds: Any = None
    api_version: Any = None
    generated_at: Any = None

    @field_validator("reference", "synonyms")
    @classmethod
    def _not_blank(cls, value: list[str]) -> list[str]:
        if not all(normalise_name(name) for name in value):
            raise ValueError("names must not be blank")
        return value


_FIELD_NAMES = frozenset(
    name for model in (_Record, _Result, _Hypothesis) for name in model.model_fields
)


@dataclass(frozen=True)
class _Case:
    """What one record contributes, without labels or clinical text."""

    case_id: str
    top_score: float | None  # None: the tool offered no hypothesis
    overall: float
    top_1: bool
    top_3: bool
    escalated: bool | None
    tied: bool
    repeated_label: bool
    exceeds_one: bool

    def answered(self, threshold: float) -> bool:
        """Whether the confidence rule lets the case through. No hypothesis always escalates."""
        return self.top_score is not None and self.overall >= threshold


def _exact_sum(values: Sequence[float]) -> Fraction:
    """Add the numbers as they are written in decimal: 0.1 + 0.2 is exactly 0.3."""
    return sum(map(_decimal, values), Fraction(0))


def _case(record: _Record) -> _Case:
    accepted = {normalise_name(name) for name in [*record.reference, *record.synonyms]}
    hypotheses = record.result.ranked_hypotheses
    labels = [normalise_name(item.label) for item in hypotheses]
    scores = [item.bayesian_score for item in hypotheses]
    return _Case(
        case_id=record.case_id,
        top_score=scores[0] if scores else None,
        overall=record.result.overall_confidence,
        top_1=bool(accepted.intersection(labels[:1])),
        top_3=bool(accepted.intersection(labels[:3])),
        escalated=record.result.escalated,
        tied=len(scores) > 1 and scores[0] == scores[1],
        repeated_label=len(set(labels)) < len(labels),
        exceeds_one=_exact_sum(scores) > 1,
    )


def _load(path: Path) -> tuple[list[_Case], str]:
    source = str(path)
    digest = hashlib.sha256()
    cases: list[_Case] = []
    first_seen: dict[str, int] = {}
    try:
        with path.open("rb") as file:
            number = 0
            while raw := file.readline(MAX_LINE_BYTES + 1):
                number += 1
                if len(raw) > MAX_LINE_BYTES:
                    detail = f"line is longer than {MAX_LINE_BYTES} bytes"
                    raise RubricDatasetError(source, number, detail)
                digest.update(raw)
                if number == 1:
                    raw = raw.removeprefix(b"\xef\xbb\xbf")
                if not raw.strip():
                    continue
                record = _parse(raw, source, number)
                if record.case_id in first_seen:
                    detail = f"duplicate case_id (first used on line {first_seen[record.case_id]})"
                    raise RubricDatasetError(source, number, detail)
                first_seen[record.case_id] = number
                cases.append(_case(record))
                if len(cases) > MAX_CASES:
                    raise RubricDatasetError(source, number, f"more than {MAX_CASES} cases")
    except OSError as exc:
        raise RubricDatasetError(source, None, f"cannot read file ({type(exc).__name__})") from None
    if not cases:
        raise RubricDatasetError(source, None, "no cases found")
    return cases, digest.hexdigest()


def _parse(raw: bytes, source: str, number: int) -> _Record:
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except UnicodeDecodeError:
        raise RubricDatasetError(source, number, "line is not valid UTF-8") from None
    except json.JSONDecodeError as exc:
        detail = f"invalid JSON ({exc.msg} at column {exc.colno})"
        raise RubricDatasetError(source, number, detail) from None
    except (ValueError, RecursionError):
        detail = "invalid JSON (repeated key, too deeply nested or number too long)"
        raise RubricDatasetError(source, number, detail) from None
    if not isinstance(data, dict):
        raise RubricDatasetError(source, number, "each line must be a JSON object")
    try:
        return _Record.model_validate(data)
    except ValidationError as exc:
        detail = format_validation_error(exc, fields=_FIELD_NAMES)
        raise RubricDatasetError(source, number, detail) from None


@dataclass(frozen=True)
class Share:
    """``count`` of ``n`` cases with a Wilson score interval; all ``None`` when ``n`` is 0."""

    count: int
    n: int
    value: float | None
    ci_low: float | None
    ci_high: float | None


def wilson(count: int, n: int, confidence: float = DEFAULT_CONFIDENCE) -> Share:
    """Return the share ``count / n`` with its two-sided Wilson score interval."""
    if n == 0:
        return Share(0, 0, None, None, None)
    z = -NormalDist().inv_cdf((1.0 - confidence) / 2.0)
    share = count / n
    centre = share + z * z / (2 * n)
    margin = z * math.sqrt(share * (1 - share) / n + z * z / (4 * n * n))
    scale = 1 + z * z / n
    low = 0.0 if count == 0 else max(0.0, (centre - margin) / scale)
    high = 1.0 if count == n else min(1.0, (centre + margin) / scale)
    return Share(count, n, share, low, high)


@dataclass(frozen=True)
class Estimate:
    """A value with its percentile bootstrap interval (``None`` when it was not computed)."""

    value: float
    ci_low: float | None
    ci_high: float | None


@dataclass(frozen=True)
class Bin:
    """The cases whose first hypothesis has a score from ``low`` to ``high``.

    For equal-width bins these are the edges (``low`` itself belongs to the bin below, except
    0); for equal-count bins they are the lowest and highest score in the bin.
    """

    low: float
    high: float
    mean_confidence: float
    accuracy: Share
    gap: float


@dataclass(frozen=True)
class Binning:
    """ECE under one way of forming bins. Empty bins are left out of ``bins``.

    ``chance_mean`` and ``chance_high`` describe the ECE of a perfectly calibrated tool with the
    same confidences: its average, and the value that it stays below with probability
    ``confidence``. ``max_error`` covers only the ``max_error_bins`` bins with enough cases.
    ``ece_exact`` is the ECE as a fraction, such as ``47/400``, before rounding to a float.
    """

    ece: Estimate
    ece_exact: str
    chance_mean: float | None
    chance_high: float | None
    max_error: float | None
    max_error_bins: int
    bins: list[Bin]


@dataclass(frozen=True)
class Calibration:
    """How well the first hypothesis's score matches how often it is right."""

    cases: int
    accuracy: Share
    mean_confidence: Estimate
    overconfidence: Estimate
    brier_top_1: Estimate
    equal_width: Binning
    equal_count: Binning


@dataclass(frozen=True)
class Answered:
    """What happens when only cases with ``overall_confidence >= threshold`` are answered."""

    threshold: float
    is_escalation_threshold: bool
    coverage: Share
    risk: Share


@dataclass(frozen=True)
class Recorded:
    """What the tool did when the results were saved: ``escalated`` false counts as answered.

    ``wrong`` holds the IDs of the wrong cases among them.
    """

    coverage: Share
    risk: Share
    wrong: list[str]


@dataclass(frozen=True)
class CalibrationReport:
    """Accuracy, calibration of the stated probability, and the effect of the threshold.

    ``wrong_at_threshold`` holds the wrong cases that the confidence threshold alone would let
    through. The tool may have escalated some of them for another reason; see ``recorded``.
    """

    source: str
    dataset_sha256: str
    cases: int
    cases_without_hypotheses: int
    top_1: Share
    top_3: Share
    calibration: Calibration | None
    escalation_threshold: float
    selective: list[Answered]
    wrong_at_threshold: list[str]
    recorded: Recorded | None
    bins: int
    min_bin_cases: int
    bootstrap_samples: int
    seed: int
    confidence: float
    notes: list[str]
    disclaimer: str = DISCLAIMER

    @property
    def at_escalation(self) -> Answered:
        """The row for the threshold that the tool uses."""
        return next(row for row in self.selective if row.is_escalation_threshold)

    def gate_failures(
        self, *, max_ece: float | None = None, max_selective_risk: float | None = None
    ) -> list[str]:
        """Say which limits are exceeded. A value that cannot be computed counts as exceeded.

        Raises:
            EvalConfigError: A limit is not a number within [0, 1].
        """
        for name, limit in (("max_ece", max_ece), ("max_selective_risk", max_selective_risk)):
            if limit is not None and not in_unit_interval(limit):
                raise EvalConfigError(f"{name} must be within [0, 1]")
        failures: list[str] = []
        if max_ece is not None:
            if self.calibration is None:
                failures.append("ECE cannot be computed: no case has a hypothesis")
            else:
                for name, binning in self._binnings(self.calibration):
                    ece = Fraction(binning.ece_exact)
                    if ece > _decimal(max_ece):
                        failures.append(f"ECE ({name}) {_shown(ece, max_ece)} is above {max_ece}")
        if max_selective_risk is not None:
            row = self.at_escalation
            if row.risk.value is None:
                failures.append(
                    "selective risk cannot be computed: no case is answered at "
                    f"{_plain(row.threshold)}"
                )
            elif (risk := Fraction(row.risk.count, row.risk.n)) > _decimal(max_selective_risk):
                failures.append(
                    f"selective risk {_shown(risk, max_selective_risk)} at threshold "
                    f"{_plain(row.threshold)} ({row.risk.count} of {row.risk.n} answered cases "
                    f"wrong) is above {max_selective_risk}"
                )
        return failures

    @staticmethod
    def _binnings(calibration: Calibration) -> list[tuple[str, Binning]]:
        return [
            ("equal-width bins", calibration.equal_width),
            ("equal-count bins", calibration.equal_count),
        ]

    def render(self, *, markdown: bool = False) -> str:
        """Summarise the result as plain text or Markdown."""
        table = _markdown_table if markdown else _text_table
        level = f"{self.confidence * 100:.10g}%"

        def heading(text: str) -> list[str]:
            return ["", f"## {text}" if markdown else text, *([""] if markdown else [])]

        title = f"Calibration: {self.source}"
        rows = [
            [name, f"{share.count} of {share.n}", _percent(share.value), _range(share)]
            for name, share in (("top-1", self.top_1), ("top-3", self.top_3))
        ]
        lines = [f"# {title}" if markdown else title, ""]
        lines += table(["accuracy", "right", "share", f"{level} CI"], rows)
        if self.calibration is not None:
            lines += self._render_calibration(self.calibration, table, heading, level)
        lines += heading("Selective answering: answer only when overall_confidence is at least t")
        selective = [
            [
                _plain(row.threshold) + (" (escalation)" if row.is_escalation_threshold else ""),
                f"{row.coverage.count} of {row.coverage.n}",
                _percent(row.coverage.value),
                str(row.risk.count),
                _percent(row.risk.value),
                _range(row.risk),
            ]
            for row in self.selective
        ]
        header = ["t", "answered", "coverage", "wrong", "risk", f"risk {level} CI"]
        lines += [*table(header, selective), "", *self._escalation_text(level)]
        lines += heading("Notes")
        lines += [f"- {note}" for note in self.notes]
        return "\n".join([*lines, "", f"> {self.disclaimer}" if markdown else self.disclaimer])

    def _render_calibration(
        self,
        calibration: Calibration,
        table: Callable[[list[str], list[list[str]]], list[str]],
        heading: Callable[[str], list[str]],
        level: str,
    ) -> list[str]:
        def row(name: str, estimate: Estimate, chance: str = "-", sign: str = "") -> list[str]:
            interval = (
                "n/a"
                if estimate.ci_low is None or estimate.ci_high is None
                else f"{estimate.ci_low:{sign}.3f} to {estimate.ci_high:{sign}.3f}"
            )
            return [name, f"{estimate.value:{sign}.3f}", interval, chance]

        def chance(binning: Binning) -> str:
            if binning.chance_mean is None or binning.chance_high is None:
                return "n/a"
            return f"{binning.chance_mean:.3f} (up to {binning.chance_high:.3f})"

        lines = heading(f"Calibration of the first hypothesis's score (n = {calibration.cases})")
        lines += table(
            ["measure", "value", f"{level} CI", "if calibrated"],
            [
                row("mean confidence", calibration.mean_confidence),
                row("mean confidence - accuracy", calibration.overconfidence, sign="+"),
                row("Brier score, binary top-1", calibration.brier_top_1),
                *(
                    row(f"ECE, {self.bins} {name}", binning.ece, chance(binning))
                    for name, binning in self._binnings(calibration)
                ),
            ],
        )
        for name, binning in self._binnings(calibration):
            wide = binning is calibration.equal_width
            lines += heading(f"{name.capitalize()} (n = {calibration.cases})")
            lines += table(
                ["score", "n", "mean conf.", "right", "accuracy", f"{level} CI", "gap"],
                [
                    [
                        _bin_name(item, wide),
                        str(item.accuracy.n),
                        f"{item.mean_confidence:.3f}",
                        str(item.accuracy.count),
                        _percent(item.accuracy.value),
                        _range(item.accuracy),
                        f"{item.gap:+.3f}",
                    ]
                    for item in binning.bins
                ],
            )
            lines.append("")
            lines.append(
                f"Maximum calibration error: n/a, no bin has {self.min_bin_cases} cases"
                if binning.max_error is None
                else f"Maximum calibration error: {binning.max_error:.3f}, over the "
                f"{binning.max_error_bins} of {len(binning.bins)} bins that have at least "
                f"{self.min_bin_cases} cases"
            )
        return lines

    def _escalation_text(self, level: str) -> list[str]:
        row = self.at_escalation
        held = row.coverage.n - row.coverage.count
        held_wrong = self.cases - self.top_1.count - row.risk.count

        def outcome(coverage: Share, risk: Share) -> str:
            text = f"{coverage.count} of {coverage.n} cases, {risk.count} wrong"
            if risk.value is None:
                return text
            return f"{text} ({_percent(risk.value)}, {level} CI {_range(risk)})"

        lines = [
            f"Confidence threshold alone, {_plain(row.threshold)} ({THRESHOLD_SETTING}): "
            f"would answer {outcome(row.coverage, row.risk)}.",
            f"It would escalate {held}: {held_wrong} wrong, {held - held_wrong} right.",
        ]
        if self.wrong_at_threshold:
            lines.append(
                "Wrong cases the confidence threshold alone would let through: "
                f"{_some(self.wrong_at_threshold)}"
            )
        if self.recorded is not None:
            done = self.recorded
            lines.append(f"As recorded: the tool answered {outcome(done.coverage, done.risk)}.")
            if done.wrong:
                lines.append(f"Wrong cases the tool answered, as recorded: {_some(done.wrong)}")
        return lines


def _decimal(number: float) -> Fraction:
    """The number as it is written in decimal: 0.1 is one tenth, not the nearest binary value."""
    return Fraction(repr(float(number)))


def _shown(value: Fraction, limit: float) -> str:
    """``value`` as a float, with the fraction when the float looks equal to ``limit``."""
    rounded = float(value)
    return f"{rounded} (exactly {value})" if rounded == limit else str(rounded)


def _plain(number: float) -> str:
    """Shortest text that reads back as ``number``, so different numbers never look equal."""
    return repr(number).removesuffix(".0")


def _percent(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def _range(share: Share) -> str:
    if share.ci_low is None or share.ci_high is None:
        return "n/a"
    return f"{share.ci_low:.1%} to {share.ci_high:.1%}"


def _bin_name(item: Bin, wide: bool) -> str:
    if wide:
        return f"{'[' if item.low == 0 else '('}{item.low:.3g}, {item.high:.3g}]"
    if item.low == item.high:
        return _plain(item.low)
    return f"{_plain(item.low)} to {_plain(item.high)}"


def _width_bins(scores: Array, bins: int) -> Array:
    """Index of the bin ``(i / bins, (i + 1) / bins]`` for each score; 0 goes to the first."""
    return np.searchsorted(np.arange(1, bins) / bins, scores, side="left")


def _count_bins(ordered: Array, bins: int) -> Array:
    """Bins of nearly equal size for rows of ascending scores.

    The ideal cuts are at ``k * n / bins`` cases. Each moves to the nearest place where the score
    changes (the lower one if two are equally near), so equal scores always share a bin. Cuts
    that end up in the same place leave fewer bins.
    """
    rows, n = ordered.shape
    position = np.broadcast_to(np.arange(n + 1), (rows, n + 1))
    allowed = np.zeros((rows, n + 1), dtype=bool)
    allowed[:, 1:n] = ordered[:, 1:] != ordered[:, :-1]
    # Nearest allowed cut at or before each position (0: none) and at or after it (n: none).
    before = np.maximum.accumulate(np.where(allowed, position, 0), axis=1)
    after = np.minimum.accumulate(np.where(allowed, position, n)[:, ::-1], axis=1)[:, ::-1]
    starts = np.zeros((rows, n + 1), dtype=np.int64)
    every = np.arange(rows)
    for k in range(1, bins):
        low, high = before[:, k * n // bins], after[:, k * n // bins + 1]
        use_low = (low > 0) & ((high == n) | (k * n - low * bins <= high * bins - k * n))
        starts[every, np.where(use_low, low, high)] = 1
    # A row without any change of score marks position n, which is cut off here.
    index: Array = np.cumsum(starts[:, :n], axis=1)
    return index


def _row_eces(scores: Array, right: Array, bins: int) -> tuple[Array, Array]:
    """ECE of every row (one resample each) with equal-width and with equal-count bins."""
    rows, n = scores.shape
    order = np.argsort(scores, axis=1)
    scores = np.take_along_axis(scores, order, axis=1)
    gaps = scores - np.take_along_axis(right, order, axis=1)
    offsets = np.arange(rows)[:, None] * bins

    def ece(index: Array) -> Array:
        sums = np.bincount((index + offsets).ravel(), gaps.ravel(), minlength=rows * bins)
        total: Array = np.abs(sums.reshape(rows, bins)).sum(axis=1) / n
        return total

    return ece(_width_bins(scores, bins)), ece(_count_bins(scores, bins))


@dataclass(frozen=True)
class _Resampled:
    """Interval per measure, and the ECE of a calibrated tool, for the two ways of binning."""

    intervals: dict[str, tuple[float, float]]
    chance: dict[str, tuple[float, float]]


def _resample(
    scores: Array, right: Array, *, bins: int, samples: int, seed: int, confidence: float
) -> _Resampled:
    rng = np.random.default_rng(seed)
    drawn: dict[str, list[Array]] = {
        name: [] for name in ("mean", "over", "brier", "width", "count")
    }
    by_chance: dict[str, list[Array]] = {"width": [], "count": []}
    n = len(scores)
    for start in range(0, samples, _CHUNK):
        size = min(_CHUNK, samples - start)
        index = rng.integers(0, n, size=(size, n))
        some_scores, some_right = scores[index], right[index]
        drawn["mean"].append(some_scores.mean(axis=1))
        drawn["over"].append((some_scores - some_right).mean(axis=1))
        drawn["brier"].append(((some_scores - some_right) ** 2).mean(axis=1))
        width, count = _row_eces(some_scores, some_right, bins)
        drawn["width"].append(width)
        drawn["count"].append(count)
        same = np.broadcast_to(scores, (size, n))
        width, count = _row_eces(same, (rng.random((size, n)) < scores).astype(float), bins)
        by_chance["width"].append(width)
        by_chance["count"].append(count)
    tail = (1.0 - confidence) / 2.0
    intervals = {}
    for name, parts in drawn.items():
        low, high = np.quantile(np.concatenate(parts), [tail, 1.0 - tail])
        intervals[name] = (float(low), float(high))
    chance = {}
    for name, parts in by_chance.items():
        values = np.concatenate(parts)
        chance[name] = (float(values.mean()), float(np.quantile(values, confidence)))
    return _Resampled(intervals, chance)


def _binning(
    name: str,
    scores: Array,
    right: Array,
    index: Array,
    edges: Sequence[tuple[float, float]] | None,
    resampled: _Resampled | None,
    confidence: float,
) -> Binning:
    bins: list[Bin] = []
    # Exact, so a gate needs no tolerance.
    distance = Fraction(0)
    for number in sorted({int(value) for value in index}):
        inside = index == number
        values = [float(value) for value in scores[inside]]
        count = int(right[inside].sum())
        surplus = _exact_sum(values) - count
        distance += abs(surplus)
        low, high = edges[number] if edges else (min(values), max(values))
        share = wilson(count, len(values), confidence)
        bins.append(
            Bin(low, high, math.fsum(values) / len(values), share, float(surplus / len(values)))
        )
    large = [abs(item.gap) for item in bins if item.accuracy.n >= MIN_BIN_CASES]
    low_high = resampled.intervals[name] if resampled else (None, None)
    chance = resampled.chance[name] if resampled else (None, None)
    ece = distance / len(scores)
    return Binning(
        ece=Estimate(float(ece), *low_high),
        ece_exact=str(ece),
        chance_mean=chance[0],
        chance_high=chance[1],
        max_error=max(large) if large else None,
        max_error_bins=len(large),
        bins=bins,
    )


def _calibration(
    cases: Sequence[_Case], *, bins: int, samples: int, seed: int, confidence: float
) -> Calibration | None:
    pairs = sorted((case.top_score, case.top_1) for case in cases if case.top_score is not None)
    if not pairs:
        return None
    n = len(pairs)
    scores = np.array([score for score, _ in pairs], dtype=float)
    right = np.array([hit for _, hit in pairs], dtype=float)
    resampled = None
    if samples and n > 1:
        resampled = _resample(
            scores, right, bins=bins, samples=samples, seed=seed, confidence=confidence
        )

    def estimate(name: str, values: list[float]) -> Estimate:
        low, high = resampled.intervals[name] if resampled else (None, None)
        return Estimate(math.fsum(values) / n, low, high)

    edges = [(number / bins, (number + 1) / bins) for number in range(bins)]
    return Calibration(
        cases=n,
        accuracy=wilson(sum(hit for _, hit in pairs), n, confidence),
        mean_confidence=estimate("mean", [score for score, _ in pairs]),
        overconfidence=estimate("over", [score - hit for score, hit in pairs]),
        brier_top_1=estimate("brier", [(score - hit) ** 2 for score, hit in pairs]),
        equal_width=_binning(
            "width", scores, right, _width_bins(scores, bins), edges, resampled, confidence
        ),
        equal_count=_binning(
            "count", scores, right, _count_bins(scores[None], bins)[0], None, resampled, confidence
        ),
    )


def _outcome(
    cases: Sequence[_Case], answered: Sequence[_Case], confidence: float
) -> tuple[Share, Share]:
    """Coverage and risk (share wrong) when ``answered`` out of ``cases`` get an answer."""
    wrong = sum(not case.top_1 for case in answered)
    return (
        wilson(len(answered), len(cases), confidence),
        wilson(wrong, len(answered), confidence),
    )


def _wrong(cases: Sequence[_Case]) -> list[str]:
    return sorted(case.case_id for case in cases if not case.top_1)


def _notes(cases: Sequence[_Case], calibration: Calibration | None, threshold: float) -> list[str]:
    notes = [
        "Right means that the hypothesis equals the reference or a listed synonym. A reference "
        "missing from the ranked list counts as wrong."
    ]
    if silent := sum(case.top_score is None for case in cases):
        notes.append(
            f"Cases without a hypothesis: {silent}. They count as wrong, are never answered in "
            "the selective table, and are left out of the calibration measures because no "
            "confidence was stated."
        )
    if calibration is not None:
        size = "small sample, " if calibration.cases < SMALL_SAMPLE else ""
        notes.append(
            f"ECE is biased upward, most of all on few cases ({size}n = {calibration.cases}). "
            '"If calibrated" is the average and upper limit that chance alone would give a '
            "perfectly calibrated tool here. An ECE in that range means only that this one number "
            "does not detect miscalibration; a single bin can still be far off, so read the bins. "
            "The bootstrap interval of the ECE has the same upward bias."
        )
    if tied := sum(case.tied for case in cases):
        notes.append(f"Cases with a tie for first place: {tied}. The recorded order decides.")
    if repeated := sum(case.repeated_label for case in cases):
        notes.append(f"Cases that list a name twice: {repeated}. Every entry keeps its rank.")
    if exceeding := sum(case.exceeds_one for case in cases):
        notes.append(
            f"Cases whose scores add up to more than 1: {exceeding}. medagent scores each "
            "hypothesis on its own, so scores are used as they are, without rescaling."
        )
    if unknown := sum(case.escalated is None for case in cases):
        notes.append(f"Records that do not say whether the tool escalated: {unknown}.")
        return notes
    if other := sum(not case.escalated and not case.answered(threshold) for case in cases):
        notes.append(
            f"Cases recorded as answered although this threshold escalates them: {other}. They "
            "were produced with another setting."
        )
    if stricter := sum(bool(case.escalated) and case.answered(threshold) for case in cases):
        notes.append(
            f"Cases escalated although they reach the threshold: {stricter}. medagent also "
            "escalates on contradictory evidence."
        )
    return notes


def calibration_report(
    path: Path,
    *,
    threshold: float | None = None,
    bins: int = DEFAULT_BINS,
    bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = DEFAULT_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> CalibrationReport:
    """Compare stated confidence with accuracy for saved ``/analyze`` responses.

    Args:
        path: JSONL file, one case per line.
        threshold: Escalation threshold; ``None`` reads ``AGENT_CONFIDENCE_THRESHOLD`` from the
            configuration, as the API does.
        bins: Number of bins, 2-50, for both ways of forming them.
        bootstrap_samples: Resamples of cases for the intervals, and simulated samples for the
            ECE expected by chance. 0 skips both, and so does having fewer than two cases.
        seed: Seed for both.
        confidence: Two-sided confidence level of every interval.

    Raises:
        RubricDatasetError: The file is unreadable or a line is invalid.
        EvalConfigError: A setting is out of range.
        pydantic.ValidationError: ``threshold`` is ``None`` and the configuration is invalid.
    """
    check_bootstrap(bootstrap_samples, seed, confidence)
    if not 2 <= bins <= MAX_BINS:
        raise EvalConfigError(f"bins must be within 2-{MAX_BINS}")
    if threshold is None:
        # Imported here because loading an invalid configuration raises an error.
        from medagent.config import settings

        threshold = settings.agent_confidence_threshold
    current = threshold
    if not in_unit_interval(current):
        raise EvalConfigError("threshold must be within [0, 1]")
    cases, digest = _load(path)
    calibration = _calibration(
        cases, bins=bins, samples=bootstrap_samples, seed=seed, confidence=confidence
    )
    selective = []
    for t in sorted({number / 10 for number in range(10)} | {current}):
        answered = [case for case in cases if case.answered(t)]
        selective.append(Answered(t, t == current, *_outcome(cases, answered, confidence)))
    recorded = None
    if all(case.escalated is not None for case in cases):
        kept = [case for case in cases if not case.escalated]
        recorded = Recorded(*_outcome(cases, kept, confidence), _wrong(kept))
    return CalibrationReport(
        source="".join(char if char.isprintable() else "?" for char in path.name),
        dataset_sha256=digest,
        cases=len(cases),
        cases_without_hypotheses=sum(case.top_score is None for case in cases),
        top_1=wilson(sum(case.top_1 for case in cases), len(cases), confidence),
        top_3=wilson(sum(case.top_3 for case in cases), len(cases), confidence),
        calibration=calibration,
        escalation_threshold=current,
        selective=selective,
        wrong_at_threshold=_wrong([case for case in cases if case.answered(current)]),
        recorded=recorded,
        bins=bins,
        min_bin_cases=MIN_BIN_CASES,
        bootstrap_samples=bootstrap_samples,
        seed=seed,
        confidence=confidence,
        notes=_notes(cases, calibration, current),
    )


_LEFT, _TOP, _SIZE = 70, 60, 400


def reliability_svg(report: CalibrationReport) -> str:
    """Draw the equal-width bins as a standalone SVG with a text description.

    Raises:
        EvalConfigError: No case has a hypothesis, so there is nothing to draw.
    """
    calibration = report.calibration
    if calibration is None:
        raise EvalConfigError("no reliability diagram: no case has a hypothesis")

    def x(value: float) -> str:
        return f"{_LEFT + value * _SIZE:.1f}"

    def y(value: float) -> str:
        return f"{_TOP + (1 - value) * _SIZE:.1f}"

    level = f"{report.confidence * 100:.10g}%"
    ece = calibration.equal_width.ece.value
    title = f"Reliability diagram: {report.source}"
    summary = f"n = {calibration.cases}, ECE {ece:.3f} ({report.bins} equal-width bins)"
    described = [f"{summary}. Points on the diagonal are perfectly calibrated."]
    marks: list[str] = []
    for item in calibration.equal_width.bins:
        share = item.accuracy
        described.append(
            f"Score {_bin_name(item, True)}: {share.n} cases, mean confidence "
            f"{item.mean_confidence:.3f}, {share.count} right ({_percent(share.value)}, "
            f"{level} interval {_range(share)})."
        )
        accuracy, low, high = share.value or 0.0, share.ci_low or 0.0, share.ci_high or 0.0
        centre = x(item.mean_confidence)
        # Near the right edge the count goes to the left of the point.
        side = -9 if item.mean_confidence > 0.9 else 9
        anchor = "end" if side < 0 else "start"
        marks += [
            f'<line x1="{centre}" y1="{y(low)}" x2="{centre}" y2="{y(high)}" '
            'stroke="#1f4e8c" stroke-width="2"/>',
            f'<circle cx="{centre}" cy="{y(accuracy)}" r="5" fill="#1f4e8c"/>',
            f'<text x="{float(centre) + side:.1f}" y="{float(y(accuracy)) + 4:.1f}" '
            f'text-anchor="{anchor}" font-size="12">n={share.n}</text>',
        ]
    grid: list[str] = []
    for tick in (0.0, 0.2, 0.4, 0.6, 0.8, 1.0):
        grid += [
            f'<path d="M{x(tick)} {y(0)}V{y(1)}M{x(0)} {y(tick)}H{x(1)}" stroke="#dddddd"/>',
            f'<text x="{x(tick)}" y="{_TOP + _SIZE + 18}" text-anchor="middle" '
            f'font-size="12">{tick:g}</text>',
            f'<text x="{_LEFT - 8}" y="{float(y(tick)) + 4:.1f}" text-anchor="end" '
            f'font-size="12">{tick:g}</text>',
        ]
    middle = _LEFT + _SIZE / 2
    height = _TOP + _SIZE + 90
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_LEFT + _SIZE + 30} {height}" '
            'role="img" aria-labelledby="title desc" font-family="sans-serif" fill="#222222">',
            f'<title id="title">{escape(title)}</title>',
            f'<desc id="desc">{escape(" ".join(described))}</desc>',
            '<rect width="100%" height="100%" fill="#ffffff"/>',
            f'<text x="{_LEFT}" y="24" font-size="15">{escape(title)}</text>',
            f'<text x="{_LEFT}" y="44" font-size="12">{escape(summary)}</text>',
            *grid,
            f'<path d="M{x(0)} {y(0)}L{x(1)} {y(1)}" stroke="#666666" stroke-dasharray="6 4"/>',
            *marks,
            f'<text x="{middle}" y="{_TOP + _SIZE + 40}" text-anchor="middle" font-size="13">'
            "Mean stated confidence</text>",
            f'<text transform="translate(24 {_TOP + _SIZE / 2}) rotate(-90)" '
            'text-anchor="middle" font-size="13">Share of cases that were right</text>',
            f'<text x="{_LEFT}" y="{height - 26}" font-size="11">Bars: {level} Wilson interval. '
            "Dashed line: perfect calibration.</text>",
            f'<text x="{_LEFT}" y="{height - 10}" font-size="11">Research use only. '
            "Not clinical validation.</text>",
            "</svg>",
            "",
        ]
    )
