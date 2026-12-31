# Measure how much identifying text gets past de-identification

> **RESEARCH USE ONLY.** A recall number on synthetic notes does not show that real text is
> anonymous, and it is not evidence of HIPAA compliance. Use synthetic notes only: the data set
> file holds the identifiers in plain text. See
> [SAFETY.md §3.5](../../SAFETY.md#35-pii-de-identification).

medagent-core removes identifiers such as dates and phone numbers from free text before any
language model sees it. The function that does this is `sanitise_clinical_text`. The API, the FHIR
parser, the MCP tools and CDS Hooks all use it. It is a list of text patterns, so some identifiers
get through.

`python -m medagent.evals deid` runs that function over notes in which every identifier has been
marked by hand. It reports how many were removed, how much other text was lost, and where each
leak is. It makes no network or model calls.

![Demo: 48 of 103 identifiers in the covered categories are removed; eleven categories are not covered; a CI gate exits 1](../../assets/deid_benchmark_demo.gif)

## Contents

- [Try it](#try-it)
- [Read the result](#read-the-result)
- [What is still left in](#what-is-still-left-in)
- [What the benchmark already fixed](#what-the-benchmark-already-fixed)
- [How a leak is decided](#how-a-leak-is-decided)
- [Use it as a CI gate](#use-it-as-a-ci-gate)
- [Write your own notes](#write-your-own-notes)
- [Options, JSON and Python API](#options-json-and-python-api)
- [Limits](#limits)
- [Similar tools](#similar-tools)

## Try it

From the repository root, with medagent-core installed (`python -m pip install -e .`):

```bash
python -m medagent.evals deid examples/deid/synthetic_notes.jsonl
```

The shipped file has 57 fictional notes with 142 identifiers. The output starts with this table and
then lists every leak by note, category and character offsets:

```text
De-identification recall

examples/deid/synthetic_notes.jsonl: 57 notes

category            spans  full  partial  missed                         recall
name                   41     7        0      34  0.171 (95% CI 0.085 to 0.313)
date                   31    18        2      11  0.581 (95% CI 0.408 to 0.736)
phone                  15    10        0       5  0.667 (95% CI 0.417 to 0.848)
fax                     2     2        0       0  1.000 (95% CI 0.342 to 1.000)
email                   4     3        0       1  0.750 (95% CI 0.301 to 0.954)
ssn                     4     3        0       1  0.750 (95% CI 0.301 to 0.954)
mrn                     6     5        0       1  0.833 (95% CI 0.436 to 0.970)
geographic              8     0        0       8                    not covered
age_over_89             5     0        0       5                    not covered
health_plan_id          3     1        0       2                    not covered
account_number          3     0        0       3                    not covered
license_number          4     0        0       4                    not covered
vehicle_id              2     0        0       2                    not covered
device_id               4     0        0       4                    not covered
url                     3     0        0       3                    not covered
ip_address              2     0        0       2                    not covered
biometric_id            2     0        0       2                    not covered
other_unique_id         3     0        0       3                    not covered
COVERED CATEGORIES    103    48        2      53  0.466 (95% CI 0.373 to 0.562)
ALL IDENTIFIERS       142    49        2      91  0.345 (95% CI 0.272 to 0.426)

Recall = identifiers removed completely / identifiers annotated. A partial removal is a leak.
Must-keep terms destroyed: 0 of 157
Letters and digits removed outside identifiers: 38 of 4665 (0.8%)
```

## Read the result

- **Recall** is the number of identifiers removed completely, divided by the number annotated in
  that row (`spans`). An identifier that is only partly removed is a leak and counts as one.
- **full / partial / missed**: every letter and digit is gone, some are left, or all are left.
- **not covered**: the sanitiser has no rule for this category. The counts are shown, but the
  category has no recall of its own and is not part of `COVERED CATEGORIES`. An identifier there
  can still be removed by accident: one health plan number has the shape of a phone number.
- **COVERED CATEGORIES** pools the seven categories that the sanitiser claims to handle. This is the
  number the CI gates use. Its denominator is 103.
- **ALL IDENTIFIERS** pools everything a reader of the note could use, covered or not. Its
  denominator is 142.
- **95% CI** is the [Wilson score interval](https://en.wikipedia.org/wiki/Binomial_proportion_confidence_interval#Wilson_score_interval).
  With two fax numbers, 2 of 2 is compatible with a true recall of 0.34.
- **Must-keep terms** are clinical words, doses and values that were marked as "must survive", for
  example `Parkinson disease`, `may` as a verb, `BP 142/88` and `warfarin 5 mg`.
- **Letters and digits removed outside identifiers**: the 38 characters here are titles and labels
  that the rules remove together with the identifier (`Dr`, `Mrs`, `MRN`, `MEDICAL RECORD NUMBER`).

The categories are the identifiers listed in the HIPAA Safe Harbor rule,
[45 CFR 164.514(b)(2)](https://www.ecfr.gov/current/title-45/part-164/section-164.514). Dates and
ages over 89 are one item in the rule and two rows here. Full-face photographs are left out because
they are not text.

## What is still left in

**Do not rely on the sanitiser to remove these. Leave them out of the text you send.**

In categories that are covered (55 leaks in the shipped notes):

| Left in | Example from the notes | Why |
|---|---|---|
| Names without a title or a `Name:` label (34 of 41) | `Rosalind Achterberg`, `jerome castellano`, `王小明`, signatures, relatives | There is no name detector. Only `Mr`, `Mrs`, `Ms`, `Miss`, `Mx`, `Dr`, `Prof` and `Name:` start a name |
| Day and month without a year | `7/22` | Looks like a strength of `4/5` or half a tablet |
| Month and year in digits | `10/2019` | Looks like a dilution such as `1/2000` |
| `May 5` or `2 May` without a year | Not in the notes | `May 5 - 10 mg be given` is an order |
| The day in `3 March 2024`, unless a word such as `on`, `since` or `born` comes before it | Not in the notes | In `eGFR 25 March 2024` the number is a result. The month and year are removed |
| A month alone, and holidays | `in May`, `Christmas Eve` | `may` is a common verb; there is no holiday list |
| Dates in other languages | `3. März 2024`, `12 de octubre de 1966`, `2024年3月5日` | Only English month names are known |
| The time after a date | ` 03:41` in `2024-05-06 03:41` | The date is removed. The time is annotated as part of the timestamp, so this counts as partial |
| Phone numbers without a label, unless North American with an area code or starting with `+` | `555-0118`, `2125550187`, `06 39 98 14 27` | Looks like a dose range or a count |
| Nine digits split by spaces, without an SSN label | `987 65 4321` | Looks like a row of lab values |
| Record numbers under another label | `Hospital No: RX0091827` | Only `MRN`, `MR` and `medical record number` are known |
| Letters after a hyphen in a record number | Not in the notes | `MRN: 12345-HCTZ (rash)` can name an allergy, which must be screened |
| Disguised email addresses | `castellano (at) example (dot) com` | Only `user@domain` is known |

In categories that are not covered (38 leaks): addresses, towns and ZIP codes, ages over 89, health
plan numbers, account numbers, licence numbers, vehicle identifiers, device serial numbers, URLs, IP
addresses, biometric identifiers and any other unique code.

## What the benchmark already fixed

The rules are cautious on purpose. A lost dose, result or allergy can hide a safety warning, so in
doubt the text stays and the benchmark counts a leak.

The first run found formats that were clearly meant to be covered. They were fixed in the same
change, each with a regression test. The notes and their annotations were written and committed
before the sanitiser was read or run, and were not changed afterwards.

| Category | Annotated | Removed before | Removed after | What was added |
|---|---:|---:|---:|---|
| date | 31 | 6 | 18 | FHIR timestamps (`2024-05-06T03:12:44Z`), `14.01.2024`, `March 14, 2023`, `9 June 1971`, `August 2023`, ranges |
| phone | 15 | 3 | 10 | `+` international numbers, extensions, any grouping after `Tel`, `Phone`, `Mobile` or `Fax` |
| ssn | 4 | 2 | 3 | Nine digits after an SSN label |
| mrn | 6 | 4 | 5 | Letters and hyphens in the number, the label `medical record number` |
| name, fax, email | 47 | 12 | 12 | Nothing |
| **Covered categories** | **103** | **27 (0.262)** | **48 (0.466)** | |

Must-keep terms destroyed: 0 of 157 before and after. Letters and digits removed outside
identifiers: 19 before, 38 after. The difference is one `MEDICAL RECORD NUMBER` label.

**The second number is optimistic.** The rules were improved by looking at these notes, so the notes
are no longer an independent test of them. Write your own notes to get a fair estimate for your
text.

## How a leak is decided

The sanitiser returns text, not offsets. Searching the output for the identifier gives wrong answers
in both directions. In this note the name is removed, but a search still finds `Rose`:

```text
input    Ms. Rose has a Rose spot.
output   [REDACTED-NAME] has a Rose spot.
```

The benchmark uses the fact that the sanitiser only replaces stretches of the note with
`[REDACTED-*]` placeholders. The text between two placeholders is therefore an exact piece of the
input, and the pieces keep their order. The first piece must be at the start of the note, the last
at its end, and at least one character must be missing between two pieces. Placing the pieces under
these rules shows which characters were removed.

- Only letters and digits count. A comma that is left behind identifies nobody.
- Sometimes a piece fits in two places. For example, `A1 Rose B2 Rose C3` can become
  `[REDACTED-NAME] Rose [REDACTED-NAME]`, and either `Rose` could be the one that is left. The
  benchmark then uses the possible placement that is worst for the sanitiser: the one that leaves
  the most letters and digits of identifiers and, among equal ones, destroys the most of the
  must-keep terms. The report states how many spans were affected (0 in the shipped notes).
- If the output differs from the note in any other way, the pieces do not fit. The run stops with
  exit code 2 instead of guessing.
- The type of the placeholder is not scored. A phone number that is replaced by `[REDACTED-DOB]`
  counts as removed.

## Use it as a CI gate

```bash
python -m medagent.evals deid examples/deid/synthetic_notes.jsonl --min-recall 0.46 --max-leaks 55
```

| Exit code | Meaning |
|---:|---|
| 0 | The report was written and every gate passed |
| 1 | Recall is below `--min-recall`, or there are more than `--max-leaks` leaks |
| 2 | Wrong arguments, an invalid data set, or an output that cannot be aligned |

Both gates read the covered categories only. A data set without any identifier in a covered
category fails both gates, because it shows nothing.

## Write your own notes

One JSON object per line. `start` and `end` are Unicode character offsets from 0, `end` is
exclusive, and `text` repeats the marked text so that a wrong offset is found at once:

```json
{"note_id": "visit-1", "text": "Mr Finch took warfarin 5 mg", "identifiers": [{"category": "name", "start": 3, "end": 8, "text": "Finch"}], "must_keep": [{"start": 14, "end": 27, "text": "warfarin 5 mg"}]}
```

Python can compute the offsets: `start = note.index("Finch")`, `end = start + len("Finch")`.

- Use the category names in the table above. `must_keep` is optional.
- Mark every occurrence. The benchmark only knows the identifiers that you mark.
- Mark the name without its title, and leave ages up to 89 and bare years unmarked: Safe Harbor
  allows them. The shipped notes also mark the names of clinicians and relatives.
- Use fictional values that nobody owns: `example.com`, phone numbers `555-0100` to `555-0199`, and
  the IP ranges `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24` and `2001:db8::/32`.

A file is refused if offsets do not match the quoted text, spans overlap, a category is unknown, a
note id or JSON key is repeated, or a note already contains `[REDACTED-`. The message names the
file, line and field, and never quotes the note.

## Options, JSON and Python API

| Option | Meaning |
|---|---|
| `--format text\|json\|markdown` | What is printed. Default: `text` |
| `--output PATH` | Also write `PATH.json` and `PATH.md` |
| `--show-text` | Include the leaked text in the printed report and in the `--output` files, with a warning. Use it on synthetic notes only |
| `--min-recall SHARE` | Gate on recall over the covered categories, from 0 to 1 |
| `--max-leaks N` | Gate on the number of leaks in the covered categories |

The JSON report has `covered`, `not_covered`, `all_identifiers`, `categories` (counts, recall,
interval, and the `claim` that says what the rule covers), `over_redaction`, `ambiguous_spans` and
`leaks`. Each leak has `left`: the offsets of the characters that are still in the output.

To test another function, or a change before you make it, pass the function to `evaluate`. It must
use `[REDACTED-*]` placeholders with capital letters:

```python
from medagent.evals.deid import evaluate, load_notes
from medagent.extraction.fhir_parser import sanitise_clinical_text


def stricter(text: str) -> str:
    return sanitise_clinical_text(text).replace("Mossgate", "[REDACTED-PLACE]")


report = evaluate(load_notes("examples/deid/synthetic_notes.jsonl"), stricter)
print(report.covered.full, "of", report.covered.spans)
```

The recorded commands in the GIF are in `scripts/deid_benchmark_demo.sh`, and their output is in
[deid_benchmark_demo_transcript.txt](deid_benchmark_demo_transcript.txt).

## Limits

- The notes were written by one author. They cover many formats on purpose, so their mix is not the
  mix in real notes. Do not read 0.466 as the recall on your data.
- Several identifiers come from the same note, so they are not independent. The real uncertainty is
  larger than the interval shows.
- Only `sanitise_clinical_text` is measured. For FHIR input, medagent-core also removes the
  Patient's name, birth date, identifiers, telecom and address as fields. That step is not measured.
- Removing dates also removes clinical timing, such as when a symptom started.
- The rules for dates and phone numbers read the words around a number, so unusual wording can still
  lose a clinical value or keep an identifier. The must-keep terms cover only what the notes contain.
- Weekdays, jobs, hospital names and rare diagnoses are not annotated. They can identify a person in
  combination.

## Similar tools

- [presidio-evaluator](https://github.com/data-privacy-stack/presidio-research) measures precision
  and recall for Microsoft Presidio and other detectors, and generates synthetic data. It scores
  detected spans; this command scores the text that is left after removal.
- [Philter](https://github.com/BCHSI/philter-ucsf) removes identifiers from clinical notes and has
  an evaluation mode for annotated notes ([paper](https://pmc.ncbi.nlm.nih.gov/articles/PMC7156708/)).
- The [2014 i2b2/UTHealth shared task](https://pmc.ncbi.nlm.nih.gov/articles/PMC4989908/) compared
  ten systems on annotated clinical notes, with more categories than HIPAA lists. Those notes need a
  data use agreement, so they are not included here. Results from the task cannot be compared with
  the numbers on this page.
