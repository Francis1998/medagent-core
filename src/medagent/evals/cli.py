"""``python -m medagent.evals`` — rubric evaluation from the command line.

Subcommands:

* ``validate`` — check a dataset (and optional responses files) and print counts.
* ``generate`` — answer a dataset with medagent's offline pipeline and write a
  responses JSONL file.
* ``run`` — grade recorded and/or generated answers, print a summary and write
  JSON + Markdown reports.
* ``compare`` — pair saved configurations by prompt ID and report regressions.
* ``worst-at-k`` — how low scores can fall across repeated runs of the same dataset.
* ``calibration`` — whether stated confidence matches accuracy in saved ``/analyze`` results.
* ``deid`` — how much identifying text gets past the free-text de-identification.

Exit codes: 0 success; 1 a requested score or regression gate failed;
2 invalid arguments, input files or configuration. Errors name the file, line and field but
never echo dataset or answer text, and nothing is logged about them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from medagent.evals.dataset import RubricDataset, RubricDatasetError, load_dataset, load_responses
from medagent.evals.runner import (
    EvalConfigError,
    ResponseSource,
    in_unit_interval,
    parse_response_source,
    run_evaluation,
)
from medagent.evals.scoring import DEFAULT_BOOTSTRAP_SAMPLES, DEFAULT_CONFIDENCE, DEFAULT_SEED
from medagent.logging_config import configure_logging

DEFAULT_OUTPUT = "results/rubric_eval"
EXIT_OK = 0
EXIT_BELOW_THRESHOLD = 1
EXIT_INPUT_ERROR = 2
RESEARCH_NOTICE = "RESEARCH USE ONLY: rubric scores are benchmark signals, not safety evidence."


def _source(value: str) -> ResponseSource:
    try:
        return parse_response_source(value)
    except EvalConfigError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _unit_interval(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number") from None
    if not in_unit_interval(number):
        raise argparse.ArgumentTypeError(f"{value!r} is not within [0, 1]")
    return number


def _keep_inputs(outputs: Iterable[str | Path], inputs: Iterable[Path]) -> None:
    """Refuse an output that is an input file, also through a link or another spelling."""
    sources = list(inputs)
    for output in outputs:
        for source in sources:
            try:
                same = os.path.samefile(output, source)
            except OSError:  # One of them does not exist, so nothing is overwritten.
                continue
            if same:
                raise EvalConfigError(f"output {output} would overwrite the input {source}")


def _count(value: str) -> int:
    if not (value.isascii() and value.isdecimal() and len(value) <= 9):
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number from 0 to 999999999")
    return int(value)


def _floor(value: str) -> tuple[int, float]:
    k, sep, score = value.partition("=")
    if not sep or not k.isdecimal():
        raise argparse.ArgumentTypeError(f"{value!r} is not K=SCORE, for example 5=0.6")
    return int(k), _unit_interval(score)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m medagent.evals",
        description=(
            "HealthBench-style rubric evaluation of free-text answers (RESEARCH USE ONLY)."
        ),
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default="ERROR",
        help="stderr log level for the medagent pipeline (default: ERROR)",
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def dataset_arg(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--dataset", required=True, type=Path, help="rubric dataset (HealthBench JSONL)"
        )

    def bootstrap_args(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--bootstrap-samples",
            type=int,
            default=DEFAULT_BOOTSTRAP_SAMPLES,
            help=f"bootstrap resamples, 0 disables the CI (default: {DEFAULT_BOOTSTRAP_SAMPLES})",
        )
        sub.add_argument(
            "--seed",
            type=int,
            default=DEFAULT_SEED,
            help=f"bootstrap seed (default: {DEFAULT_SEED})",
        )
        sub.add_argument(
            "--confidence",
            type=float,
            default=DEFAULT_CONFIDENCE,
            help=f"confidence level of the interval (default: {DEFAULT_CONFIDENCE})",
        )

    validate = commands.add_parser("validate", help="validate a dataset and responses files")
    dataset_arg(validate)
    validate.add_argument(
        "--responses",
        action="append",
        default=[],
        type=_source,
        metavar="[LABEL=]PATH",
        help="responses JSONL to validate against the dataset (repeatable)",
    )

    generate = commands.add_parser(
        "generate", help="answer the dataset with medagent's offline pipeline"
    )
    dataset_arg(generate)
    generate.add_argument(
        "--output", required=True, type=Path, help="responses JSONL file to write"
    )

    run = commands.add_parser("run", help="grade answers and write JSON + Markdown reports")
    dataset_arg(run)
    run.add_argument(
        "--responses",
        action="append",
        default=[],
        type=_source,
        metavar="[LABEL=]PATH",
        help="pre-recorded responses JSONL, one configuration each (repeatable)",
    )
    run.add_argument(
        "--generate-offline",
        action="store_true",
        help="also answer the dataset with medagent's offline pipeline (medagent-offline)",
    )
    run.add_argument(
        "--output",
        default=DEFAULT_OUTPUT,
        help=f"report path without extension (default: {DEFAULT_OUTPUT})",
    )
    bootstrap_args(run)
    run.add_argument(
        "--no-evidence",
        action="store_true",
        help="omit matched answer excerpts from the JSON report",
    )
    run.add_argument(
        "--fail-under",
        type=_unit_interval,
        default=None,
        metavar="SCORE",
        help="exit 1 when any configuration's score is below SCORE (for CI gates)",
    )
    compare = commands.add_parser("compare", help="compare saved rubric reports by prompt ID")
    for side in ("baseline", "candidate"):
        compare.add_argument(
            f"--{side}",
            required=True,
            type=_source,
            metavar="[LABEL=]PATH",
            help=f"{side} JSON report (label defaults to the file stem)",
        )
    compare.add_argument("--json", action="store_true", help="print machine-readable JSON")
    compare.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="exit 1 for any lower paired score or missing response on either side",
    )
    worst = commands.add_parser(
        "worst-at-k", help="expected lowest score among k answers, from repeated saved reports"
    )
    worst.add_argument(
        "reports",
        nargs="+",
        type=Path,
        metavar="REPORT",
        help="JSON reports from separate runs of one configuration on one dataset",
    )
    worst.add_argument(
        "--label", help="configuration to read (needed when a report holds more than one)"
    )
    worst.add_argument(
        "--format", choices=["text", "json", "markdown"], default="text", help="default: text"
    )
    bootstrap_args(worst)
    worst.add_argument(
        "--min-worst-at-k",
        action="append",
        default=[],
        type=_floor,
        metavar="K=SCORE",
        help="exit 1 when the worst-at-K score is below SCORE (repeatable, for CI gates)",
    )
    calibration = commands.add_parser(
        "calibration", help="compare stated confidence with accuracy in saved /analyze results"
    )
    calibration.add_argument(
        "predictions", type=Path, help="JSONL: /analyze responses with case_id and reference"
    )
    calibration.add_argument(
        "--format", choices=["text", "json", "markdown"], default="text", help="default: text"
    )
    calibration.add_argument("--bins", type=int, default=5, help="confidence bins (default: 5)")
    calibration.add_argument(
        "--svg", type=Path, metavar="PATH.svg", help="also write a reliability diagram"
    )
    bootstrap_args(calibration)
    calibration.add_argument(
        "--max-ece",
        type=_unit_interval,
        metavar="ECE",
        help="exit 1 when the ECE is above this with either way of binning (for CI gates)",
    )
    calibration.add_argument(
        "--max-selective-risk",
        type=_unit_interval,
        metavar="RISK",
        help="exit 1 when more than this share of the cases answered at the escalation "
        "threshold is wrong (for CI gates)",
    )
    deid = commands.add_parser(
        "deid", help="recall and over-redaction of the de-identification on annotated notes"
    )
    deid.add_argument("dataset", type=Path, help="annotated synthetic notes (JSONL)")
    deid.add_argument(
        "--format", choices=["text", "json", "markdown"], default="text", help="default: text"
    )
    deid.add_argument("--output", metavar="PATH", help="also write PATH.json and PATH.md")
    deid.add_argument(
        "--show-text",
        action="store_true",
        help="include the leaked text in every output (synthetic notes only)",
    )
    deid.add_argument(
        "--min-recall",
        type=_unit_interval,
        metavar="SHARE",
        help="exit 1 when recall over the covered categories is below SHARE",
    )
    deid.add_argument(
        "--max-leaks",
        type=_count,
        metavar="N",
        help="exit 1 when more than N identifiers in covered categories are left",
    )
    return parser


def _compare(args: argparse.Namespace) -> int:
    from medagent.evals.compare import compare_reports

    result = compare_reports(args.baseline, args.candidate)
    print(json.dumps(asdict(result), allow_nan=False) if args.json else result.render())
    if args.fail_on_regression and (
        result.regressed or result.missing_baseline or result.missing_candidate
    ):
        return EXIT_BELOW_THRESHOLD
    return EXIT_OK


def _worst_at_k(args: argparse.Namespace) -> int:
    from medagent.evals.worst_at_k import worst_at_k_report

    result = worst_at_k_report(
        args.reports,
        label=args.label,
        bootstrap_samples=args.bootstrap_samples,
        seed=args.seed,
        confidence=args.confidence,
    )
    below = [
        f"worst-at-{k} score {result.at(k).score} is below {floor}"
        for k, floor in args.min_worst_at_k
        if not result.reaches(k, floor)
    ]
    if args.format == "json":
        print(json.dumps(asdict(result), allow_nan=False))
    else:
        print(result.render(markdown=args.format == "markdown"))
    for line in below:
        print(line, file=sys.stderr)
    return EXIT_BELOW_THRESHOLD if below else EXIT_OK


def _calibration(args: argparse.Namespace) -> int:
    from medagent.evals.calibration import calibration_report, reliability_svg

    if args.svg is not None and args.svg.suffix.lower() != ".svg":
        raise EvalConfigError("--svg needs a path that ends in .svg")
    if args.svg is not None:
        _keep_inputs([args.svg], [args.predictions])
    result = calibration_report(
        args.predictions,
        bins=args.bins,
        bootstrap_samples=args.bootstrap_samples,
        seed=args.seed,
        confidence=args.confidence,
    )
    if args.svg is not None:
        args.svg.write_text(reliability_svg(result), "utf-8")
    if args.format == "json":
        print(json.dumps(asdict(result), allow_nan=False))
    else:
        print(result.render(markdown=args.format == "markdown"))
    failures = result.gate_failures(
        max_ece=args.max_ece, max_selective_risk=args.max_selective_risk
    )
    for line in failures:
        print(line, file=sys.stderr)
    return EXIT_BELOW_THRESHOLD if failures else EXIT_OK


def _deid(args: argparse.Namespace) -> int:
    from medagent.evals.deid import evaluate, load_notes

    if args.output is not None:
        _keep_inputs([f"{args.output}.json", f"{args.output}.md"], [args.dataset])
    report = evaluate(load_notes(args.dataset))
    if args.show_text:
        print("warning: --show-text prints identifiers from the notes", file=sys.stderr)
    if args.format == "json":
        print(json.dumps(report.to_dict(show_text=args.show_text), allow_nan=False))
    else:
        print(report.render(markdown=args.format == "markdown", show_text=args.show_text))
    if args.output is not None:
        for path in report.write(args.output, show_text=args.show_text):
            print(f"wrote {path}", file=sys.stderr)
    failed = report.failed_gates(args.min_recall, args.max_leaks)
    for line in failed:
        print(f"gate failed: {line}", file=sys.stderr)
    return EXIT_BELOW_THRESHOLD if failed else EXIT_OK


def _validate(dataset: RubricDataset, sources: Sequence[ResponseSource]) -> int:
    ungraded = dataset.n_criteria - dataset.n_checkable
    print(
        f"ok  {dataset.source}: {len(dataset.examples)} examples, {dataset.n_criteria} "
        f"criteria ({dataset.n_checkable} machine-checkable, {ungraded} ungraded)"
    )
    for source in sources:
        responses = load_responses(source.path, dataset)
        missing = len(dataset.examples) - len(responses)
        print(f"ok  {source.label}: {len(responses)} responses, {missing} missing")
    return EXIT_OK


def _generate(dataset: RubricDataset, output: Path) -> int:
    from medagent.evals.generate import generate_responses
    from medagent.evals.report import write_responses

    _keep_inputs([output], [Path(dataset.source)])
    responses = asyncio.run(generate_responses(dataset))
    path = write_responses(responses, output)
    print(f"wrote {len(responses)} medagent-offline responses to {path}")
    return EXIT_OK


def _run(dataset: RubricDataset, args: argparse.Namespace) -> int:
    from medagent.evals.generate import OFFLINE_LABEL
    from medagent.evals.report import render_console, write_reports, write_responses

    prefix = Path(args.output)
    written = [f"{prefix}.json", f"{prefix}.md"]
    if args.generate_offline:
        written.append(f"{args.output}.{OFFLINE_LABEL}.responses.jsonl")
    _keep_inputs(written, [args.dataset, *(source.path for source in args.responses)])
    run = asyncio.run(
        run_evaluation(
            dataset,
            args.responses,
            generate_offline=args.generate_offline,
            bootstrap_samples=args.bootstrap_samples,
            seed=args.seed,
            confidence=args.confidence,
        )
    )
    print(render_console(run))
    for label, responses in (run.generated_responses or {}).items():
        path = write_responses(responses, f"{args.output}.{label}.responses.jsonl")
        print(f"wrote {path}")
    evidence = not args.no_evidence
    json_path, markdown_path = write_reports(run, args.output, include_evidence=evidence)
    print(f"wrote {json_path}\nwrote {markdown_path}")
    print(RESEARCH_NOTICE)
    if args.fail_under is not None:
        failing = [
            config.label
            for config in run.configurations
            if config.overall.score is None or config.overall.score < args.fail_under
        ]
        if failing:
            print(f"below --fail-under {args.fail_under:g}: {', '.join(failing)}", file=sys.stderr)
            return EXIT_BELOW_THRESHOLD
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """Run the rubric evaluation CLI.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv``.

    Returns:
        The process exit code.
    """
    args = _build_parser().parse_args(argv)
    configure_logging(args.log_level)
    try:
        if args.command == "compare":
            return _compare(args)
        if args.command == "worst-at-k":
            return _worst_at_k(args)
        if args.command == "calibration":
            return _calibration(args)
        if args.command == "deid":
            return _deid(args)
        dataset = load_dataset(args.dataset)
        if args.command == "validate":
            return _validate(dataset, args.responses)
        if args.command == "generate":
            return _generate(dataset, args.output)
        return _run(dataset, args)
    except (RubricDatasetError, EvalConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    except ValidationError as exc:
        if exc.title != "Settings":
            raise
        # Names only: a setting can hold a key. Exit 1 would look like a failed gate.
        names = sorted({str(error["loc"][0]).upper() for error in exc.errors() if error["loc"]})
        print(f"error: invalid configuration: {', '.join(names)}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    except UnicodeDecodeError:  # The loaders report their own files; this is the settings file.
        print("error: invalid configuration: .env is not valid UTF-8", file=sys.stderr)
        return EXIT_INPUT_ERROR
    except OSError as exc:
        # Report the failing path, not the message: it is the only actionable detail.
        target = exc.filename if exc.filename is not None else "an output file"
        print(f"error: cannot write {target} ({type(exc).__name__})", file=sys.stderr)
        return EXIT_INPUT_ERROR
