"""De-identification benchmark: alignment, scoring, strict loading, privacy and CI gates."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from medagent.evals.cli import main
from medagent.evals.dataset import RubricDatasetError
from medagent.evals.deid import (
    CATEGORIES,
    AlignmentError,
    align,
    evaluate,
    load_notes,
    wilson_interval,
)

ROOT = Path(__file__).resolve().parents[3]
SHIPPED = "examples/deid/synthetic_notes.jsonl"
GUIDE = ROOT / "docs" / "guides" / "DEID_BENCHMARK_GUIDE.md"
CANARY = "Zebulon-Quartz"


def _span(text: str, quoted: str, category: str | None = None, *, nth: int = 0) -> dict:
    start = -1
    for _ in range(nth + 1):
        start = text.index(quoted, start + 1)
    span = {"start": start, "end": start + len(quoted), "text": quoted}
    return span if category is None else span | {"category": category}


def _file(tmp_path: Path, *notes: dict) -> Path:
    path = tmp_path / "notes.jsonl"
    path.write_text("".join(json.dumps(note) + "\n" for note in notes), "utf-8")
    return path


def _note(text: str, identifiers: list[dict], keep: tuple[str, ...] = (), note_id="n1") -> dict:
    must_keep = [_span(text, term) for term in keep]
    return {"note_id": note_id, "text": text, "identifiers": identifiers, "must_keep": must_keep}


def test_the_same_word_elsewhere_in_the_note_is_not_a_leak(tmp_path: Path) -> None:
    text = "Ms. Rose has a Rose spot. Ms. Rose left."
    ids = [_span(text, "Rose", "name"), _span(text, "Rose", "name", nth=2)]
    note = _note(text, ids) | {"must_keep": [_span(text, "Rose", nth=1)]}
    report = evaluate(load_notes(_file(tmp_path, note)))
    assert (report.covered.full, report.covered.spans, report.leaks) == (2, 2, ())
    assert (report.destroyed, report.ambiguous_spans) == ((), 0)


def test_a_partial_removal_is_a_leak_with_the_offsets_that_are_left(tmp_path: Path) -> None:
    text = "Call 312-555-0142 now"
    notes = load_notes(_file(tmp_path, _note(text, [_span(text, "312-555-0142", "phone")])))
    report = evaluate(notes, lambda note: note.replace("555", "[REDACTED-PHONE]"))
    assert (report.covered.full, report.covered.partial, report.covered.recall) == (0, 1, 0.0)
    assert report.leaks[0].outcome == "partial"
    assert report.leaks[0].left == ((5, 8), (13, 17))


def test_over_redaction_counts_destroyed_terms_and_other_characters(tmp_path: Path) -> None:
    text = "Dr. Finch gave warfarin 5 mg"
    note = _note(text, [_span(text, "Finch", "name")], ("warfarin 5 mg",))
    report = evaluate(
        load_notes(_file(tmp_path, note)), lambda _: "[REDACTED-NAME] gave [REDACTED-NAME] mg"
    )
    assert [(term.start, term.end) for term in report.destroyed] == [(15, 28)]
    # "Dr", "warfarin" and "5" were removed; "gave" and "mg" stayed.
    assert (report.other_chars_removed, report.other_chars) == (11, 17)


def test_an_ambiguous_alignment_counts_against_the_sanitiser(tmp_path: Path) -> None:
    text = "A1 Rose B2 Rose C3"
    ids = [_span(text, "Rose", "name")]
    note = _note(text, ids) | {"must_keep": [_span(text, "Rose", nth=1)]}
    report = evaluate(
        load_notes(_file(tmp_path, note)), lambda _: "[REDACTED-NAME] Rose [REDACTED-NAME]"
    )
    # Either "Rose" can be the one that is left.
    assert (report.covered.missed, len(report.destroyed), report.ambiguous_spans) == (1, 1, 2)


def test_only_one_of_two_equal_identifiers_can_be_the_one_that_is_left(tmp_path: Path) -> None:
    text = "MRN: 1234 1234 MRN: 5678"
    ids = [
        _span(text, "1234", "mrn"),
        _span(text, "1234", "mrn", nth=1),
        _span(text, "5678", "mrn"),
    ]
    report = evaluate(
        load_notes(_file(tmp_path, _note(text, ids))),
        lambda _: "[REDACTED-MRN] 1234 [REDACTED-MRN]",
    )
    assert (report.covered.full, report.covered.missed, report.ambiguous_spans) == (2, 1, 2)


def _every_alignment(text: str, pieces: list[str], start: int = 0) -> list[list[bool]]:
    """Enumerate the kept flags of all placements of ``pieces`` in ``text[start:]``."""
    head, rest = pieces[0], pieces[1:]
    if not text.startswith(head, start):
        return []
    end = start + len(head)
    if not rest:
        return [[True] * len(head)] if end == len(text) else []
    return [
        [True] * len(head) + [False] * (place - end) + tail
        for place in range(end + 1, len(text) + 1)
        for tail in _every_alignment(text, rest, place)
    ]


def test_alignment_is_the_worst_of_all_possible_placements() -> None:
    rng = random.Random(7)
    ambiguous = 0
    for _ in range(3000):
        text = "".join(rng.choices("ab ", k=rng.randint(1, 10)))
        cost = [rng.choice([0, 100, -1]) for _ in text]
        output, index = "", 0
        while index < len(text):
            size = min(rng.randint(1, 3), len(text) - index)
            output += "[REDACTED-X]" if rng.random() < 0.4 else text[index : index + size]
            index += size
        options = _every_alignment(text, output.split("[REDACTED-X]"))
        kept, unsure = align(text, output, cost)
        assert kept in options

        def total(flags: list[bool], cost: list[int] = cost) -> int:
            return sum(value for value, flag in zip(cost, flags, strict=True) if flag)

        assert total(kept) == max(map(total, options))
        assert unsure == [len(set(flags)) == 2 for flags in zip(*options, strict=True)]
        ambiguous += len(options) > 1
    assert ambiguous > 500


def test_printing_a_result_does_not_print_the_notes(tmp_path: Path) -> None:
    text = f"pt {CANARY} took iron"
    note = _note(text, [_span(text, CANARY, "name")], ("iron",))
    notes = load_notes(_file(tmp_path, note))
    report = evaluate(notes, lambda note: note.replace("iron", "[REDACTED-NAME]"))
    assert report.leaks and report.destroyed
    for shown in (repr(notes), repr(report), str(notes.notes[0]), f"{report.leaks}"):
        assert CANARY not in shown and "iron" not in shown


@pytest.mark.parametrize(
    "output",
    ["seen by x", "by [REDACTED-NAME]", "seen by [REDACTED-NAME] Finch", "Seen [REDACTED-NAME]"],
)
def test_output_that_is_not_the_note_with_gaps_is_refused(tmp_path: Path, output: str) -> None:
    text = f"seen by {CANARY}"
    with pytest.raises(AlignmentError):
        align(text, output, [0] * len(text))
    notes = load_notes(_file(tmp_path, _note(text, [_span(text, CANARY, "name")])))
    with pytest.raises(RubricDatasetError, match="note n1: text changed") as error:
        evaluate(notes, lambda _: output)
    assert CANARY not in str(error.value)


def test_wilson_interval_matches_published_values_and_stays_within_bounds() -> None:
    low, high = wilson_interval(8, 10) or (0, 0)
    assert (round(low, 4), round(high, 4)) == (0.4902, 0.9433)
    assert (wilson_interval(0, 5) or (1, 1))[0] == 0.0
    assert (wilson_interval(5, 5) or (0, 0))[1] == 1.0
    assert wilson_interval(0, 0) is None


TEXT = f"Mr {CANARY} takes iron"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"identifiers": [{"start": 4, "end": 18, "text": CANARY, "category": "name"}]}, "offsets"),
        ({"identifiers": [{"start": 3, "end": 17, "text": CANARY, "category": "nom"}]}, "unknown"),
        ({"identifiers": [_span(TEXT, CANARY, "name"), _span(TEXT, "Quartz", "name")]}, "overlap"),
        ({"identifiers": [_span(TEXT, CANARY, "name") | {"start": True}]}, "valid integer"),
        ({"identifiers": [_span(TEXT, " ", "name")]}, "no letter or digit"),
        ({"must_keep": [_span(TEXT, "iron") | {"end": len(TEXT) + 1}]}, "offsets"),
        ({"must_keep": [_span(TEXT, "iron") | {"end": 100_000}]}, "offsets"),
        ({"must_keep": [_span(TEXT, "Zebulon")]}, "overlap"),
        ({"text": TEXT + " [REDACTED-NAME]"}, "placeholder"),
        ({"text": TEXT + "\ud800"}, "text: invalid value"),
        ({CANARY: 1}, "<unknown>"),
    ],
)
def test_wrong_annotations_are_refused_without_quoting_the_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: dict, message: str
) -> None:
    note = _note(TEXT, [_span(TEXT, CANARY, "name")]) | change
    path = _file(tmp_path, note)
    assert main(["deid", str(path)]) == 2
    error = capsys.readouterr().err
    assert f"{path}:1: " in error and message in error
    assert CANARY not in error


def test_repeated_keys_and_note_ids_are_refused(tmp_path: Path) -> None:
    note = _note(TEXT, [_span(TEXT, CANARY, "name")])
    with pytest.raises(RubricDatasetError, match=":2: duplicate note_id"):
        load_notes(_file(tmp_path, note, note))
    path = tmp_path / "keys.jsonl"
    # Without this check the second, empty list would hide every annotation.
    path.write_text(json.dumps(note)[:-1] + ', "identifiers": []}\n', "utf-8")
    with pytest.raises(RubricDatasetError, match="repeats a key"):
        load_notes(path)
    path.write_text("\n", "utf-8")
    with pytest.raises(RubricDatasetError, match="no notes"):
        load_notes(path)


@pytest.mark.parametrize("output_format", ["text", "json", "markdown"])
def test_leaked_text_is_printed_only_on_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], output_format: str
) -> None:
    text = f"pt {CANARY} | from Mossgate"
    ids = [_span(text, CANARY, "name"), _span(text, "Mossgate", "geographic")]
    args = ["deid", str(_file(tmp_path, _note(text, ids))), "--format", output_format]
    prefix = tmp_path / "out" / "report"

    assert main([*args, "--output", str(prefix)]) == 0
    captured = capsys.readouterr()
    written = [prefix.with_suffix(suffix).read_text("utf-8") for suffix in (".json", ".md")]
    for shown in (captured.out, captured.err, *written):
        assert CANARY not in shown and "Mossgate" not in shown
    assert "n1" in captured.out and "3:17" in written[1]
    leaks = json.loads(written[0])["leaks"]
    assert [(leak["start"], leak["end"], leak["covered"]) for leak in leaks] == [
        (3, 17, True),
        (25, 33, False),
    ]

    assert main([*args, "--show-text"]) == 0
    captured = capsys.readouterr()
    assert CANARY in captured.out and "Mossgate" in captured.out
    assert "warning" in captured.err


def test_the_report_never_replaces_the_notes(tmp_path: Path) -> None:
    note = _note("Mr Finch", [_span("Mr Finch", "Finch", "name")])
    path = _file(tmp_path, note).rename(tmp_path / "notes.json")
    before = path.read_bytes()
    assert main(["deid", str(path), "--output", str(tmp_path / "notes")]) == 2
    assert path.read_bytes() == before


def test_gates_read_covered_categories_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "Mr Finch and Ada of Mossgate"
    ids = [
        _span(text, "Finch", "name"),
        _span(text, "Ada", "name"),
        _span(text, "Mossgate", "geographic"),
    ]
    both = str(_file(tmp_path, _note(text, ids)))
    # "Mossgate" is left too, but it is reported apart and does not move recall or the gates.
    assert main(["deid", both, "--min-recall", "0.5", "--max-leaks", "1"]) == 0
    assert "not covered" in capsys.readouterr().out
    assert main(["deid", both, "--min-recall", "0.51"]) == 1
    assert "recall 1/2 = 0.5000 is below --min-recall 0.51" in capsys.readouterr().err
    assert main(["deid", both, "--max-leaks", "0"]) == 1
    assert "1 leaks are more than --max-leaks 0" in capsys.readouterr().err

    # Nothing in a covered category: a gate must not pass on no evidence.
    only = str(_file(tmp_path, _note(text, ids[2:])))
    assert main(["deid", only]) == 0
    assert main(["deid", only, "--max-leaks", "5"]) == 1
    assert main(["deid", only, "--min-recall", "0"]) == 1
    with pytest.raises(SystemExit) as error:
        main(["deid", only, "--max-leaks", "-1"])
    assert error.value.code == 2


def test_the_guide_shows_the_current_result_on_the_shipped_notes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The numbers in the guide are the output of the shipped code on the shipped notes."""
    monkeypatch.chdir(ROOT)
    assert main(["deid", SHIPPED, "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ambiguous_spans"] == 0
    assert all(report["categories"][name]["spans"] for name in CATEGORIES)
    assert main(["deid", SHIPPED]) == 0
    output = capsys.readouterr().out
    assert output.split("\nLeaks in")[0].strip() in GUIDE.read_text("utf-8")
