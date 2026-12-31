"""Measure how much identifying text gets past medagent's free-text de-identification.

Runs :func:`medagent.extraction.fhir_parser.sanitise_clinical_text` (the function used at
INTAKE, by the MCP tools and by CDS Hooks) over synthetic notes whose identifiers are annotated
with character offsets, and reports recall per HIPAA Safe Harbor category, what was removed
that should have stayed, and where every leak is.

The sanitiser returns text, not offsets. It only replaces stretches of the note with
``[REDACTED-*]`` placeholders, so the text between two placeholders is an exact, ordered piece of
the input. :func:`align` uses that to find which characters of the input were removed, instead of
searching the output for the identifier (the same word may legitimately occur elsewhere).

Error messages and, by default, reports carry note ids, categories and offsets, never note text.
"""

from __future__ import annotations

import itertools
import json
import math
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path
from statistics import NormalDist
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from medagent.evals.dataset import (
    ID_PATTERN,
    MAX_EXAMPLES,
    RubricDatasetError,
    _read_jsonl,
    format_validation_error,
)
from medagent.evals.report import _cell
from medagent.evals.worst_at_k import _markdown_table, _text_table
from medagent.extraction.fhir_parser import sanitise_clinical_text

REPORT_VERSION = "1.0"
MAX_NOTE_CHARS = 100_000
MAX_SPANS = 2_000
MAX_PLACEMENTS = 1_000_000
CONFIDENCE = 0.95
DISCLAIMER = (
    "RESEARCH USE ONLY. Recall on synthetic notes does not show that real text is anonymous "
    "and is not evidence of HIPAA compliance."
)

FULL, PARTIAL, MISSED = "full", "partial", "missed"
_PLACEHOLDER = re.compile(r"\[REDACTED-[A-Z]+\]")

# The identifiers of 45 CFR 164.514(b)(2)(i) that can occur in text (full-face photographs
# cannot; dates and ages over 89 are one item there and two here). The value is what the
# sanitiser documents that it removes, or None when it has no rule for the category.
CATEGORIES: Mapping[str, str | None] = {
    "name": "after a title such as Mr or Dr, or a 'Name:' label",
    "geographic": None,
    "date": "numeric dates with a year, and English month names with a day or a year",
    "age_over_89": None,
    "phone": "North American, '+' international, or after a Tel/Phone/Mobile label",
    "fax": "same rules as phone, or after a Fax label",
    "email": "user@domain addresses",
    "ssn": "NNN-NN-NNNN, or nine digits after an SSN label",
    "mrn": "after an MRN, MR or 'medical record number' label",
    "health_plan_id": None,
    "account_number": None,
    "license_number": None,
    "vehicle_id": None,
    "device_id": None,
    "url": None,
    "ip_address": None,
    "biometric_id": None,
    "other_unique_id": None,
}


class _Span(BaseModel):
    """A stretch of the note: Unicode character offsets, end exclusive, and its exact text."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    start: int = Field(ge=0, le=MAX_NOTE_CHARS)
    end: int = Field(ge=1, le=MAX_NOTE_CHARS)
    text: str = Field(min_length=1, repr=False)


class Identifier(_Span):
    """An annotated identifier and its Safe Harbor category."""

    category: str

    @field_validator("category")
    @classmethod
    def _known_category(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError(f"unknown category (expected one of: {', '.join(CATEGORIES)})")
        return value


class Note(BaseModel):
    """One synthetic note with its identifiers and the clinical terms that must survive."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    note_id: str = Field(pattern=ID_PATTERN)
    text: str = Field(min_length=1, max_length=MAX_NOTE_CHARS, repr=False)
    identifiers: list[Identifier] = Field(max_length=MAX_SPANS)
    must_keep: list[_Span] = Field(default_factory=list, max_length=MAX_SPANS)

    @model_validator(mode="after")
    def _spans_match_the_text(self) -> Note:
        if "[REDACTED-" in self.text:
            raise ValueError("text already contains a [REDACTED-*] placeholder")
        spans: list[tuple[_Span, str]] = [
            (span, f"identifiers[{i}]") for i, span in enumerate(self.identifiers)
        ]
        spans += [(span, f"must_keep[{i}]") for i, span in enumerate(self.must_keep)]
        for span, where in spans:
            fits = span.start < span.end <= len(self.text)
            if not fits or self.text[span.start : span.end] != span.text:
                raise ValueError(
                    f"{where}: the text at these offsets is not the quoted text "
                    "(offsets count Unicode characters from 0, end is exclusive)"
                )
            if not any(map(str.isalnum, span.text)):
                raise ValueError(f"{where}: the span has no letter or digit")
        spans.sort(key=lambda item: item[0].start)
        for (left, first), (right, second) in itertools.pairwise(spans):
            if right.start < left.end:
                raise ValueError(f"{first} and {second} overlap")
        return self


_FIELDS = frozenset(name for model in (Note, Identifier) for name in model.model_fields)


@dataclass(frozen=True)
class NoteSet:
    """A validated data set and the SHA-256 of the exact bytes read."""

    source: str
    sha256: str
    notes: tuple[Note, ...]


def load_notes(path: str | Path) -> NoteSet:
    """Load and validate annotated notes (JSONL, one note per line).

    Args:
        path: File with ``{"note_id", "text", "identifiers", "must_keep"}`` rows.

    Returns:
        The validated notes.

    Raises:
        RubricDatasetError: Unreadable file, invalid JSON, repeated keys or note ids,
            offsets that do not match the quoted text, overlapping spans, or no notes.
    """
    source, digest, rows = _read_jsonl(path, unique_keys=True)
    if len(rows) > MAX_EXAMPLES:
        raise RubricDatasetError(source, None, f"more than {MAX_EXAMPLES} notes")
    notes: dict[str, Note] = {}
    for lineno, row in rows:
        try:
            note = Note.model_validate(row)
        except ValidationError as exc:
            detail = format_validation_error(exc, fields=_FIELDS)
            raise RubricDatasetError(source, lineno, detail) from None
        if note.note_id in notes:
            raise RubricDatasetError(source, lineno, "duplicate note_id")
        notes[note.note_id] = note
    if not notes:
        raise RubricDatasetError(source, None, "no notes found")
    return NoteSet(source=source, sha256=digest, notes=tuple(notes.values()))


class AlignmentError(ValueError):
    """The output is not the input with stretches replaced by placeholders."""

    def __init__(self, detail: str = "text changed outside a [REDACTED-*] placeholder") -> None:
        super().__init__(detail)


def _windows(text: str, pieces: list[str]) -> list[tuple[int, int]]:
    """Return the earliest and latest start of each piece over all possible placements."""
    if not (text.startswith(pieces[0]) and text.endswith(pieces[-1])):
        raise AlignmentError
    last = len(pieces) - 1
    final = len(text) - len(pieces[last])
    earliest = [0]
    for index in range(1, last + 1):
        gap_from = earliest[-1] + len(pieces[index - 1]) + 1
        # The last piece has one possible place: the end of the note.
        place = final if index == last else text.find(pieces[index], gap_from)
        if place < gap_from:
            raise AlignmentError
        earliest.append(place)
    latest = [0] * last + [final]
    for index in range(last - 1, 0, -1):
        latest[index] = text.rfind(pieces[index], 0, latest[index + 1] - 1)
    return list(zip(earliest, latest, strict=True))


def align(text: str, output: str, cost: Sequence[int]) -> tuple[list[bool], list[bool]]:
    """Find which characters of ``text`` are still in ``output``.

    The pieces of ``output`` between placeholders must occur in ``text`` in the same order,
    the first at its start, the last at its end, with at least one character removed between
    neighbours. Usually only one placement is possible. When several are, the one with the
    highest total ``cost`` of kept characters is used, and the leftmost of equal ones.

    Args:
        text: The note before de-identification.
        output: The note after de-identification.
        cost: For each character of ``text``, how bad it is that the character is kept.

    Returns:
        Two flags per character: is kept, and differs between the possible placements.

    Raises:
        AlignmentError: No placement exists, or far too many, so the output cannot be scored.
    """
    pieces = _PLACEHOLDER.split(output)
    if len(pieces) == 1:
        if output != text:
            raise AlignmentError
        return [True] * len(text), [False] * len(text)

    windows = _windows(text, pieces)
    totals = [0, *accumulate(cost)]
    # Per piece: its possible starts, and for each the best start of the piece before it.
    starts: list[list[int]] = [[0]]
    previous: list[list[int]] = [[0]]
    best = [totals[len(pieces[0])]]
    maybe_kept, maybe_removed = [False] * len(text), [False] * len(text)
    maybe_kept[: len(pieces[0])] = [True] * len(pieces[0])
    placements = 0
    for index, piece in enumerate(pieces[1:], 1):
        low, high = windows[index]
        before, before_length = starts[-1], len(pieces[index - 1])
        gap_from = windows[index - 1][0] + before_length
        maybe_removed[gap_from:high] = [True] * (high - gap_from)
        places: list[int] = []
        links: list[int] = []
        scores: list[int] = []
        cursor, link, marked = 0, 0, 0
        place = low
        while place != -1 and place <= high:
            placements += 1
            if placements > MAX_PLACEMENTS:
                raise AlignmentError("too many ways to match the output with the note")
            while cursor < len(before) and before[cursor] + before_length < place:
                if best[cursor] > best[link]:
                    link = cursor
                cursor += 1
            places.append(place)
            links.append(link)
            scores.append(best[link] + totals[place + len(piece)] - totals[place])
            # Placements can overlap: mark only what the one before did not.
            marked, end = max(marked, place), place + len(piece)
            maybe_kept[marked:end] = [True] * (end - marked)
            marked = end
            place = text.find(piece, place + 1)
        starts.append(places)
        previous.append(links)
        best = scores

    kept = [False] * len(text)
    choice = 0
    for index in range(len(pieces) - 1, -1, -1):
        place = starts[index][choice]
        kept[place : place + len(pieces[index])] = [True] * len(pieces[index])
        choice = previous[index][choice]
    unsure = [both == (True, True) for both in zip(maybe_kept, maybe_removed, strict=True)]
    return kept, unsure


def wilson_interval(successes: int, total: int) -> tuple[float, float] | None:
    """Return the 95% Wilson score interval of a proportion, or None without observations."""
    if total == 0:
        return None
    z = NormalDist().inv_cdf((1 + CONFIDENCE) / 2)
    share, spread = successes / total, z * z / total
    centre = (share + spread / 2) / (1 + spread)
    half = z * math.sqrt(share * (1 - share) / total + spread / (4 * total)) / (1 + spread)
    low = 0.0 if successes == 0 else centre - half
    return low, (1.0 if successes == total else centre + half)


@dataclass(frozen=True)
class Leak:
    """An identifier that was not completely removed, with the offsets of what is left."""

    note_id: str
    category: str
    start: int
    end: int
    outcome: str
    left: tuple[tuple[int, int], ...]
    text: str = field(repr=False)

    @property
    def covered(self) -> bool:
        """Whether the sanitiser claims to handle this category."""
        return CATEGORIES[self.category] is not None


@dataclass(frozen=True)
class Tally:
    """Outcome counts for a group of annotated identifiers."""

    full: int = 0
    partial: int = 0
    missed: int = 0

    @property
    def spans(self) -> int:
        """Number of annotated identifiers: the denominator of recall."""
        return self.full + self.partial + self.missed

    @property
    def leaks(self) -> int:
        """Identifiers of which at least one letter or digit is left."""
        return self.partial + self.missed

    @property
    def recall(self) -> float | None:
        """Share of identifiers removed completely; None when there are none."""
        return self.full / self.spans if self.spans else None

    @property
    def interval(self) -> tuple[float, float] | None:
        """95% Wilson interval of :attr:`recall`."""
        return wilson_interval(self.full, self.spans)

    def to_dict(self) -> dict[str, Any]:
        """Return the counts, recall and interval for the JSON report."""
        interval = self.interval
        return {
            "spans": self.spans,
            "full": self.full,
            "partial": self.partial,
            "missed": self.missed,
            "recall": self.recall,
            "recall_ci95": list(interval) if interval else None,
        }


def _total(tallies: Iterable[Tally]) -> Tally:
    items = list(tallies)
    return Tally(
        full=sum(item.full for item in items),
        partial=sum(item.partial for item in items),
        missed=sum(item.missed for item in items),
    )


@dataclass(frozen=True)
class DestroyedTerm:
    """A must-keep term that lost at least one letter or digit."""

    note_id: str
    start: int
    end: int
    text: str = field(repr=False)


@dataclass(frozen=True)
class DeidReport:
    """Result of one evaluation. ``categories`` holds the annotated categories only."""

    notes: NoteSet
    categories: Mapping[str, Tally]
    leaks: tuple[Leak, ...]
    must_keep: int
    destroyed: tuple[DestroyedTerm, ...]
    other_chars: int
    other_chars_removed: int
    ambiguous_spans: int

    @property
    def covered(self) -> Tally:
        """All identifiers in the categories that the sanitiser claims to handle."""
        return _total(t for name, t in self.categories.items() if CATEGORIES[name] is not None)

    @property
    def not_covered(self) -> Tally:
        """All identifiers in the categories that the sanitiser has no rule for."""
        return _total(t for name, t in self.categories.items() if CATEGORIES[name] is None)

    def failed_gates(self, min_recall: float | None, max_leaks: int | None) -> list[str]:
        """Return one line per failed gate. Both read the covered categories only.

        A data set without any covered identifier fails, because it shows nothing.
        """
        covered, failed = self.covered, []
        if (min_recall is not None or max_leaks is not None) and covered.recall is None:
            return ["no annotated identifier in a covered category: the gate has nothing to check"]
        if min_recall is not None and covered.recall is not None and covered.recall < min_recall:
            failed.append(
                f"recall {covered.full}/{covered.spans} = {covered.recall:.4f} "
                f"is below --min-recall {min_recall:g}"
            )
        if max_leaks is not None and covered.leaks > max_leaks:
            failed.append(f"{covered.leaks} leaks are more than --max-leaks {max_leaks}")
        return failed

    def to_dict(self, *, show_text: bool = False) -> dict[str, Any]:
        """Return the JSON report; leaked text is included only with ``show_text``."""

        def quoted(item: Leak | DestroyedTerm) -> dict[str, str]:
            return {"text": item.text} if show_text else {}

        return {
            "report_version": REPORT_VERSION,
            "disclaimer": DISCLAIMER,
            "dataset": {
                "source": self.notes.source,
                "sha256": self.notes.sha256,
                "notes": len(self.notes.notes),
            },
            "covered": self.covered.to_dict(),
            "not_covered": self.not_covered.to_dict(),
            "all_identifiers": _total(self.categories.values()).to_dict(),
            "categories": {
                name: {"covered": claim is not None, "claim": claim}
                | self.categories.get(name, Tally()).to_dict()
                for name, claim in CATEGORIES.items()
            },
            "over_redaction": {
                "must_keep_terms": self.must_keep,
                "must_keep_destroyed": len(self.destroyed),
                "other_characters": self.other_chars,
                "other_characters_removed": self.other_chars_removed,
                "destroyed": [
                    {"note_id": item.note_id, "start": item.start, "end": item.end} | quoted(item)
                    for item in self.destroyed
                ],
            },
            "ambiguous_spans": self.ambiguous_spans,
            "leaks": [
                {
                    "note_id": leak.note_id,
                    "category": leak.category,
                    "covered": leak.covered,
                    "start": leak.start,
                    "end": leak.end,
                    "outcome": leak.outcome,
                    "left": [list(part) for part in leak.left],
                }
                | quoted(leak)
                for leak in self.leaks
            ],
        }

    def _rows(self) -> list[list[str]]:
        rows = []
        for name, claim in CATEGORIES.items():
            tally = self.categories.get(name, Tally())
            result = _recall(tally) if claim is not None else "not covered"
            rows.append(_row(name, tally, result if tally.spans else f"{result} (none annotated)"))
        rows.sort(key=lambda row: CATEGORIES[row[0]] is None)
        everything = _total(self.categories.values())
        return [
            *rows,
            _row("COVERED CATEGORIES", self.covered, _recall(self.covered)),
            _row("ALL IDENTIFIERS", everything, _recall(everything)),
        ]

    def render(self, *, markdown: bool = False, show_text: bool = False) -> str:
        """Summarise the result as plain text or Markdown."""
        table = _markdown_table if markdown else _text_table
        title = "De-identification recall"
        source = f"{_cell(self.notes.source)}: {len(self.notes.notes)} notes"
        percent = self.other_chars_removed / self.other_chars if self.other_chars else 0.0
        facts = [
            "Recall = identifiers removed completely / identifiers annotated. "
            "A partial removal is a leak.",
            f"Must-keep terms destroyed: {len(self.destroyed)} of {self.must_keep}",
            f"Letters and digits removed outside identifiers: {self.other_chars_removed} of "
            f"{self.other_chars} ({percent:.1%})",
        ]
        if self.ambiguous_spans:
            facts.append(
                f"{self.ambiguous_spans} spans could be left or removed, because the output fits "
                "the note in several ways; the worst way counts"
            )
        lines = [f"# {title}" if markdown else title, "", source, ""]
        lines += table(["category", "spans", "full", "partial", "missed", "recall"], self._rows())
        lines += ["", *(f"- {fact}" if markdown else fact for fact in facts)]
        for covered, label in ((True, "covered"), (False, "not covered")):
            leaks = [leak for leak in self.leaks if leak.covered is covered]
            heading = f"Leaks in {label} categories: {len(leaks)}"
            lines += ["", f"## {heading}" if markdown else heading]
            lines += _leak_lines(leaks, markdown=markdown, show_text=show_text)
        if self.destroyed:
            lines += ["", "## Must-keep terms destroyed" if markdown else "Must-keep destroyed:"]
            lines += [""] if markdown else []
            for item in self.destroyed:
                where = f"{item.note_id} {item.start}:{item.end}"
                lines.append(("- " if markdown else "  ") + where + _quote(item.text, show_text))
        return "\n".join([*lines, "", f"> {DISCLAIMER}" if markdown else DISCLAIMER])

    def write(self, prefix: str, *, show_text: bool = False) -> tuple[Path, Path]:
        """Write ``<prefix>.json`` and ``<prefix>.md``; parent directories are created."""
        json_path, markdown_path = Path(f"{prefix}.json"), Path(f"{prefix}.md")
        json_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_dict(show_text=show_text)
        text = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)
        json_path.write_text(text + "\n", "utf-8")
        markdown_path.write_text(self.render(markdown=True, show_text=show_text) + "\n", "utf-8")
        return json_path, markdown_path


def _recall(tally: Tally) -> str:
    if tally.recall is None or tally.interval is None:
        return "n/a"
    low, high = tally.interval
    return f"{tally.recall:.3f} (95% CI {low:.3f} to {high:.3f})"


def _row(name: str, tally: Tally, result: str) -> list[str]:
    counts = (tally.spans, tally.full, tally.partial, tally.missed)
    return [name, *map(str, counts), result]


def _quote(text: str, show_text: bool) -> str:
    return f" {_cell(json.dumps(text, ensure_ascii=False))}" if show_text else ""


def _leak_lines(leaks: list[Leak], *, markdown: bool, show_text: bool) -> list[str]:
    def left(leak: Leak) -> str:
        return ", ".join(f"{start}:{end}" for start, end in leak.left)

    if not leaks:
        return []
    if markdown:
        header = ["note", "category", "offsets", "outcome", "left"] + ["text"] * show_text
        rows = [
            [leak.note_id, leak.category, f"{leak.start}:{leak.end}", leak.outcome, left(leak)]
            + [_quote(leak.text, True).strip()] * show_text
            for leak in leaks
        ]
        return ["", *_markdown_table(header, rows)]
    lines = []
    for leak in leaks:
        detail = f"partial, left {left(leak)}" if leak.outcome == PARTIAL else leak.outcome
        where = f"{leak.category} {leak.start}:{leak.end}"
        lines.append(f"  {leak.note_id}  {where}  {detail}{_quote(leak.text, show_text)}")
    return lines


def _runs(positions: list[int], kept: list[bool]) -> tuple[tuple[int, int], ...]:
    """Group the surviving positions; a removed letter or digit starts a new group."""
    runs: list[list[int]] = []
    after_gap = True
    for position in positions:
        if kept[position] and after_gap:
            runs.append([position, position + 1])
        elif kept[position]:
            runs[-1][1] = position + 1
        after_gap = not kept[position]
    return tuple((start, end) for start, end in runs)


def evaluate(notes: NoteSet, sanitise: Callable[[str], str] = sanitise_clinical_text) -> DeidReport:
    """Run ``sanitise`` over every note and score it against the annotations.

    Only letters and digits count: a leftover comma identifies nobody. Where the output fits the
    note in several ways, the one that leaves the most letters and digits of identifiers counts,
    and among equal ones the one that destroys the most must-keep letters and digits.

    Args:
        notes: Annotated notes from :func:`load_notes`.
        sanitise: Function that replaces identifiers with ``[REDACTED-*]`` placeholders.

    Returns:
        The report.

    Raises:
        RubricDatasetError: An output is not its note with stretches replaced by placeholders.
    """
    counts = {name: dict.fromkeys((FULL, PARTIAL, MISSED), 0) for name in CATEGORIES}
    leaks: list[Leak] = []
    destroyed: list[DestroyedTerm] = []
    other = other_removed = ambiguous = 0
    for note in notes.notes:
        cost = [0] * len(note.text)
        for span in [*note.identifiers, *note.must_keep]:
            # One identifier character outweighs all must-keep characters of the note.
            value = len(cost) + 1 if isinstance(span, Identifier) else -1
            for index in range(span.start, span.end):
                cost[index] = value * note.text[index].isalnum()
        try:
            kept, unsure = align(note.text, sanitise(note.text), cost)
        except AlignmentError as exc:
            raise RubricDatasetError(notes.source, None, f"note {note.note_id}: {exc}") from None
        solid = [index for index, char in enumerate(note.text) if char.isalnum()]
        inside: set[int] = set()
        for span in [*note.identifiers, *note.must_keep]:
            positions = solid[bisect_left(solid, span.start) : bisect_left(solid, span.end)]
            ambiguous += any(unsure[i] for i in positions)
            if not isinstance(span, Identifier):
                if not all(kept[i] for i in positions):
                    term = DestroyedTerm(note.note_id, span.start, span.end, span.text)
                    destroyed.append(term)
                continue
            inside.update(positions)
            left = sum(kept[i] for i in positions)
            outcome = FULL if not left else MISSED if left == len(positions) else PARTIAL
            counts[span.category][outcome] += 1
            if left:
                leaks.append(
                    Leak(
                        note_id=note.note_id,
                        category=span.category,
                        start=span.start,
                        end=span.end,
                        outcome=outcome,
                        left=_runs(positions, kept),
                        text=span.text,
                    )
                )
        outside = [index for index in solid if index not in inside]
        other += len(outside)
        other_removed += sum(not kept[index] for index in outside)
    return DeidReport(
        notes=notes,
        categories={name: Tally(**tally) for name, tally in counts.items() if any(tally.values())},
        leaks=tuple(leaks),
        must_keep=sum(len(note.must_keep) for note in notes.notes),
        destroyed=tuple(destroyed),
        other_chars=other,
        other_chars_removed=other_removed,
        ambiguous_spans=ambiguous,
    )
