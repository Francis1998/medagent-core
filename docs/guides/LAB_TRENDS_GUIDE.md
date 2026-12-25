# Lab Trends Guide

*medagent-core — research-only review of one patient's repeated lab results from FHIR R4 data, over
HTTP and MCP*

![medagent lab trends: a real curl and MCP session building one series per analyte, staging creatinine by the KDIGO criteria and refusing to decide from dates without a time](../../assets/lab_trends_demo.gif)

> **⚠️ RESEARCH USE ONLY — NOT FDA-cleared — NOT for clinical deployment.** This tool describes
> which published criteria a set of numbers meets. It is not a diagnosis, it never recommends
> treatment, and a result that meets no criterion does not mean the patient is well. Verify every
> result against the chart.

`POST /labs/trends` and the MCP tool `review_lab_trends` take one patient's FHIR R4 Bundle and
return:

1. **One time series per analyte**, with the source of every result and a reason for every reading
   that was not used.
2. **KDIGO creatinine staging.** KDIGO is the group that publishes the standard definition of acute
   kidney injury (AKI, a sudden loss of kidney function). Only its serum-creatinine criteria are
   applied.
3. **A change review.** The last change is compared with a *reference change value* (RCV): the
   smallest difference between two results of one person that is larger than normal within-person
   and laboratory variation. It is reported only where a published figure was verified.

It runs offline, uses no language model and gives the same answer for the same input.

## Contents

- [Quickstart](#quickstart)
- [Request](#request)
- [Which results are used](#which-results-are-used)
- [KDIGO creatinine review](#kdigo-creatinine-review)
- [Change and reference change value](#change-and-reference-change-value)
- [Response](#response)
- [MCP](#mcp)
- [Audit and privacy](#audit-and-privacy)
- [Limits](#limits)
- [How this compares](#how-this-compares)
- [How the demo was recorded](#how-the-demo-was-recorded)
- [Sources](#sources)

## Quickstart

```bash
pip install -e .
PII_HASH_SALT=demo-only-salt medagent --port 8000 &

jq '{bundle: ., as_of: "2026-12-19T12:00:00-08:00"}' examples/labs/patient-bundle.json \
  | curl -s -X POST localhost:8000/labs/trends -H 'Content-Type: application/json' -d @- \
  | jq '.kdigo_aki | {status, stage, stage_is_minimum, summary}'
```

In Python:

```python
import json
from medagent.labs.review import review_lab_trends

bundle = json.load(open("examples/labs/patient-bundle.json"))
review = review_lab_trends(bundle, as_of="2026-12-19T12:00:00-08:00")
print(review.summary())
```

The example patient is synthetic. The bundle holds a duplicate, a withdrawn result, a preliminary
result, one creatinine in µmol/L, one hemoglobin in g/L and one HbA1c with a date but no time.

## Request

| Field | Default | Meaning |
| --- | --- | --- |
| `bundle` | required | FHIR R4 Bundle with one patient's resources, at most 5,000 entries |
| `as_of` | now (UTC) | Evaluation time, RFC 3339 with a UTC offset. Later results are skipped |
| `lookback_days` | 90 | Review results from this many days before `as_of` (1–3650) |
| `analytes` | all | Any of `creatinine`, `potassium`, `sodium`, `hemoglobin`, `platelets`, `alt`, `hba1c` |
| `baseline_creatinine` | none | The patient's usual creatinine: `{"value": 0.9, "unit": "mg/dL"}` or `umol/L` |
| `analytical_cv_percent` | published figure | Your laboratory's analytical variation in percent, for `creatinine` or `hba1c` |
| `patient_ref` | none | Your own reference; stored only as a keyed hash |

Errors match the other FHIR endpoints: 400 for a body that is not JSON, 413 above 8 MiB, 422 for
invalid arguments, rejected FHIR data or more than 500 results of one analyte in the period. Error
messages never repeat what was sent. No authentication is implemented, as for the rest of the API:
run it behind an authenticating gateway.

## Which results are used

| Analyte | LOINC codes | Unit of the series | Accepted units |
| --- | --- | --- | --- |
| `creatinine` | 2160-0, 14682-9 | mg/dL | mass or moles per volume (1 mg/dL = 88.4 µmol/L) |
| `potassium` | 2823-3 | mmol/L | moles per volume, mEq/L |
| `sodium` | 2951-2 | mmol/L | moles per volume, mEq/L |
| `hemoglobin` | 718-7 | g/dL | mass per volume |
| `platelets` | 777-3, 26515-7 | 10\*9/L | cells per volume |
| `alt` | 1742-6 | U/L | catalytic activity per volume |
| `hba1c` | 4548-4, 17856-6 | % | % only |

A result needs a `final`, `amended` or `corrected` status, a subject, a plain number, a convertible
unit and a collection time. Everything else is listed under `skipped` with one of these reasons:

| Reason | Why it is not used | Can hide a real result |
| --- | --- | --- |
| `entered_in_error`, `cancelled` | Withdrawn, or never produced | no |
| `data_absent` | `dataAbsentReason` is present | no |
| `after_as_of` | Later than `as_of` | no |
| `outside_window` | Before the reviewed period | only within 7 days of a reviewed creatinine |
| `duplicate` | The same result is already in the series | no |
| `not_final` | `preliminary`, `registered`, `unknown` or no status | yes |
| `no_subject` | Cannot be attributed to the patient | yes |
| `no_effective_time` | No time, or a time without a UTC offset | yes |
| `imprecise_effective_time` | Only a year or month, or a date equal to the `as_of` date | yes |
| `release_time_only` | Only `issued`, which is when the result was released, not collected | yes |
| `effective_period` | A period instead of one collection time | yes |
| `no_numeric_value`, `comparator` | Text, or a bound such as `>10` | yes |
| `unsupported_unit`, `out_of_range` | Missing or foreign unit, or an implausible number (creatinine outside 0.1–25 mg/dL) | yes |
| `conflict` | Different values at one time, or two versions of one Observation | yes |

The last column matters for creatinine: a skipped reading that may hide a real result stops the
review from answering "criteria not met".

**Repeats.** The same Observation (by `fullUrl`, else `id`) or the same value at the same time
counts once. A creatinine reported in both mg/dL and µmol/L counts once when the two numbers agree
after rounding: 1.3 mg/dL and 115 µmol/L do, 1.3 mg/dL and 150 µmol/L are a `conflict`.

**Not recognised.** `counts.other_loinc_readings` and `counts.observations_without_loinc` say how
many readings were outside this table.

## KDIGO creatinine review

The KDIGO 2012 guideline defines AKI (recommendation 2.1.1) by any of: a rise in serum creatinine of
at least 0.3 mg/dL (26.5 µmol/L) within 48 hours; a rise to at least 1.5 times baseline, known or
presumed to have occurred within the prior 7 days; or low urine output, which this tool cannot see.
Stages follow Table 2:

| Stage | Creatinine criterion |
| --- | --- |
| 1 | 1.5–1.9 times baseline, or the 0.3 mg/dL rise |
| 2 | 2.0–2.9 times baseline |
| 3 | 3.0 times baseline or more, or 4.0 mg/dL (353.6 µmol/L) or more once the definition is met |

Every creatinine is compared with the results before it. The overall stage is the highest one
reached, as the guideline stages patients by the worst.

**Baseline.** If you supply `baseline_creatinine`, it is used for every result and the rise is
*presumed* to have happened within 7 days. Otherwise the baseline is the lowest usable result in the
7 days before. `baseline_source` and `baseline_note` say which was used.

**Exact comparisons.** 47 h 59 min and 48 h 00 min are within 48 hours; 48 h 01 min is not. A rise of
exactly 0.3 mg/dL and a ratio of exactly 1.5 count. The arithmetic is decimal and nothing is rounded
before it is compared. The guideline's 26.5 µmol/L is used when both results were recorded in moles;
otherwise the 0.3 mg/dL threshold applies.

**Dates without a time.** `2026-12-08` could be any moment of that day, in an unknown time zone, so
such a result stays a range:

- It never proves the 48-hour window. Two results on consecutive dates can be just over 48 hours
  apart when clocks change.
- It can prove the 7-day window when the whole range fits, for example two dates 5 days apart.

**Status.**

| `status` | Meaning |
| --- | --- |
| `criteria_met` | At least one result meets the criteria; `highest` shows it. When `stage_is_minimum` is true, `reasons` say why the true stage could be higher |
| `criteria_not_met` | The latest result was fully answerable and does not meet them, and no earlier result was shown to. **This is not "no AKI"** |
| `insufficient_data` | The data cannot answer; `reasons` say what is missing |

`insufficient_data` is returned when, for example, there is no earlier result within 48 hours, a
skipped reading may hide a value, `lookback_days` cuts off part of the 7-day window, the bundle is
one page of several, or the results only fall. A
falling series can be recovery from an injury that started before the first result (case F of the
guideline's Table 7); supply a baseline to answer it.

## Change and reference change value

`latest_change` compares the last two results and `overall_change` the first and last. Both give the
absolute and percent change. `latest_change.rcv` adds the reference change value:

```text
RCV % = 1.96 x sqrt(2) x sqrt(CV_analytical² + CV_within²)
```

| Analyte | Within-person CV | Analytical CV | RCV | Source |
| --- | --- | --- | --- | --- |
| creatinine | 4.4% | 1.1% (enzymatic method) | 12.57% | Carobene 2017 |
| hba1c | 1.2% | not recorded: supply yours | depends on yours | Ricós 2020 |
| the others | no figure | — | `not_available` | — |

Both figures were read in the abstracts on 2026-12-24. For the other analytes no figure could be
verified in a source this project may use, so only the plain change is reported. The best-known
collection, the [EFLM Biological Variation Database](https://biologicalvariation.eu/), requires
written permission before its content is built into software, so nothing was copied from it.

`exceeds_rcv` means the change is larger than normal variation explains in healthy adults at 95%.
`within_rcv` means it can be normal variation; it does not show that nothing changed. The RCV and the
KDIGO criteria answer different questions and can disagree.

## Response

```json
{
  "review_id": "…",
  "as_of": "2026-12-19T12:00:00-08:00",
  "patient_id_hash": "…",
  "series": [
    {
      "analyte": "creatinine", "unit": "mg/dL", "result_count": 5, "sparkline": "▁▁▃█▆",
      "results": [{"resource_id": "cr-1", "code": "2160-0", "time": "…", "value": 1, "unit": "mg/dL", "converted_value": 1.0}],
      "latest_change": {"text": "-0.3 mg/dL (-14.3%)", "rcv": {"status": "exceeds_rcv", "percent": 12.57}},
      "skipped_by_reason": {"entered_in_error": 1, "duplicate": 1}, "skipped": ["…"]
    }
  ],
  "kdigo_aki": {"status": "criteria_met", "stage": 2, "highest": {"…": "…"}, "latest": {"…": "…"}, "assessments": ["…"]},
  "counts": {"results": 14, "skipped": 3, "other_loinc_readings": 0, "observations_without_loinc": 0},
  "limitations": ["…"],
  "disclaimer": "…"
}
```

This is shortened; the full schema is in `/docs` and in
[`src/medagent/labs/schema.py`](../../src/medagent/labs/schema.py). `value` and `unit` are what was
recorded. `converted_value` and `value_mg_dl` are for display: comparisons use the exact numbers.

## MCP

`review_lab_trends` takes the same arguments and returns the same object without `review_id`, plus a
text summary. See the [MCP Server Guide](MCP_SERVER_GUIDE.md) for connecting a client.

## Audit and privacy

- Each HTTP review writes one row to `lab_trends_audit`: hashes of the request, patient id and
  `patient_ref`, the `as_of` date, `lookback_days` and counts. No result, unit, collection time,
  status or stage is stored. MCP calls use the server's JSONL audit log.
- Logs hold counts only.
- Names, identifiers and the birth date are removed from the output. A collection date that falls on
  a possible birth date is withheld.

## Limits

- Creatinine criteria only. Urine output, dialysis and the guideline's eGFR criterion for patients
  under 18 are not assessed, and newborns need other definitions.
- The lowest result in 7 days can be above the patient's usual value, which understates a rise. The
  guideline discusses estimating an unknown baseline; this tool does not.
- Creatinine also moves with fluids, muscle mass, some drugs and a change of assay.
- RCV figures describe healthy adults in a steady state, not hospital patients.
- Reference ranges are not interpreted.
- HbA1c in mmol/mol and whole-blood creatinine or potassium codes are not read.
- `LabTrendAlertBridge` in `medagent.safety` is older and separate: it takes hand-entered values,
  ignores units and time windows, and uses its own cut-offs.

## How this compares

| Project | What it does with repeated results | What this adds |
| --- | --- | --- |
| [mimic-code `kdigo_creatinine`](https://github.com/MIT-LCP/mimic-code/blob/ce13daa43868abe47202168072c609c1c93960e7/mimic-iv/concepts/organfailure/kdigo_creatinine.sql) and [`kdigo_stages`](https://github.com/MIT-LCP/mimic-code/blob/ce13daa43868abe47202168072c609c1c93960e7/mimic-iv/concepts/organfailure/kdigo_stages.sql) | SQL over the MIMIC database: lowest creatinine in 48 hours and 7 days, then a stage (0 when nothing is met), plus urine output and dialysis | FHIR input, exact decimals, a supplied baseline, and `insufficient_data` instead of stage 0. It has no urine output or dialysis |
| [HAPI FHIR `$lastn`](https://hapifhir.io/hapi-fhir/docs/server_jpa/lastn.html) | A server operation that returns the last *n* Observations per code | Works on a Bundle, for instance one fetched that way, and interprets it |
| [OpenEMR lab view](https://github.com/openemr/openemr/blob/bf1ed8506f3f3609f1a670062fc64ef08dd81091/interface/patient_file/summary/labdata.php) | A page that lists or plots chosen results by collection date | A machine-readable result with reasons and criteria; it draws no chart |
| [Medplum `ObservationTable`](https://github.com/medplum/medplum/blob/55f889bf58967595f2a6eb2013cf7fed9fff4fdd/packages/react/src/DiagnosticReportDisplay/DiagnosticReportDisplay.tsx) | A React table of one report's values, reference ranges and interpretations | Compares results across reports |

## How the demo was recorded

The GIF shows the output of [`scripts/lab_trends_demo.sh`](../../scripts/lab_trends_demo.sh) against
a running API; the transcript is
[`lab_trends_demo_transcript.txt`](lab_trends_demo_transcript.txt).

```bash
PII_HASH_SALT=demo-only-salt .venv/bin/medagent --port 8000 &   # from the repository root
PATH="$PWD/.venv/bin:$PATH" PII_HASH_SALT=demo-only-salt \
  bash scripts/lab_trends_demo.sh > docs/guides/lab_trends_demo_transcript.txt

uv run --no-project --with pillow python - <<'EOF'
import sys
from pathlib import Path

sys.path.insert(0, "scripts")
from render_transcript_gif import render_transcript

lines = Path("docs/guides/lab_trends_demo_transcript.txt").read_text(encoding="utf-8").splitlines()
render_transcript(
    lines, Path("assets/lab_trends_demo.gif"),
    title="medagent-core: repeated lab results from FHIR R4, KDIGO creatinine criteria (HTTP + MCP, no LLM)",
    cols=120, rows=38, font_size=13, type_steps=4, final_hold_ms=6000,
    block_output=True, fixed_palette=True,
)
EOF
```

## Sources

Checked on 2026-12-24.

- KDIGO Clinical Practice Guideline for Acute Kidney Injury. *Kidney Int Suppl.* 2012;2(1):1–138.
  [PDF](https://kdigo.org/wp-content/uploads/2016/10/KDIGO-2012-AKI-Guideline-English.pdf):
  recommendations 2.1.1 and 2.1.2, Table 2 and its rationale, and the worked cases of Table 7, which
  are tests in this repository.
- Carobene A, et al. *Clin Chem.* 2017;63(9):1527–1536.
  [doi:10.1373/clinchem.2017.275115](https://doi.org/10.1373/clinchem.2017.275115): creatinine
  within-person CV 4.4% (95% CI 4.2–4.7) and analytical CV 1.1%, enzymatic method, 91 healthy adults
  sampled weekly for 10 weeks. The alkaline picrate method had 4.7% and 4.4%.
- Ricós C, et al. *Adv Lab Med.* 2020;1(3):20200029.
  [doi:10.1515/almed-2020-0029](https://doi.org/10.1515/almed-2020-0029): HbA1c within-person CV
  1.2% (95% CI 0.3–2.5).
- LOINC codes: [NLM Clinical Table Search Service](https://clinicaltables.nlm.nih.gov/).

## See also

- [FHIR Calculator Inputs Guide](FHIR_CALCULATOR_INPUTS_GUIDE.md) — single values from FHIR
- [MCP Server Guide](MCP_SERVER_GUIDE.md)
- [SAFETY.md §16](../../SAFETY.md#16-lab-trends-safety-model)
