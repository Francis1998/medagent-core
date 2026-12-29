# Creatinine Trend Guide

*medagent-core — research-only review of one patient's repeated serum creatinine results from FHIR R4
data, over HTTP and MCP*

![medagent creatinine trend: a real curl and MCP session applying the KDIGO creatinine criteria, saying why a stage is a minimum and refusing to decide from dates without a time](../../assets/creatinine_trend_demo.gif)

> **⚠️ RESEARCH USE ONLY — NOT FDA-cleared — NOT for clinical deployment.** This tool describes
> which published criteria a set of numbers meets. It is not a diagnosis, it never recommends
> treatment, and results that do not meet the criteria do not mean the patient is well. Verify every
> result against the chart.

`POST /labs/creatinine-trend` and the MCP tool `review_creatinine_trend` take one patient's FHIR R4
Bundle, collect the repeated creatinine results in it, and apply the serum-creatinine criteria of
KDIGO. KDIGO is the group that publishes the standard definition of acute kidney injury (AKI, a
sudden loss of kidney function).

The answer is one of three:

- `criteria_met` with a stage, when the results prove it;
- `criteria_not_met`, only when nothing is left open;
- `insufficient_data` with reasons, for everything else. Read it as "needs review".

Every result keeps its source, and every reading that was not used is listed with a reason. The
review runs offline, uses no language model and gives the same answer for the same input.

## Contents

- [Quickstart](#quickstart)
- [Request](#request)
- [Which results are used](#which-results-are-used)
- [The criteria](#the-criteria)
- [When the answer is "not met"](#when-the-answer-is-not-met)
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
  | curl -s -X POST localhost:8000/labs/creatinine-trend -H 'Content-Type: application/json' -d @- \
  | jq '.kdigo_aki | {status, stage, stage_is_minimum, reasons}'
```

```json
{
  "status": "criteria_met",
  "stage": 2,
  "stage_is_minimum": true,
  "reasons": [
    "1 skipped result(s) could change the answer",
    "no baseline was supplied, and the usual creatinine may be lower than any result"
  ]
}
```

In Python:

```python
import json
from medagent.json_numbers import RecordedFloat
from medagent.labs.review import review_creatinine_trend

with open("examples/labs/patient-bundle.json", encoding="utf-8") as file:
    bundle = json.load(file, parse_float=RecordedFloat)
review = review_creatinine_trend(bundle, as_of="2026-12-19T12:00:00-08:00")
print(review.summary())
```

The example patient is synthetic. The Bundle holds five creatinine results (one in µmol/L), a repeat
of one of them, a withdrawn result and a potassium, which is ignored.

## Request

| Field | Default | Meaning |
| --- | --- | --- |
| `bundle` | required | FHIR R4 Bundle with one Patient and that patient's resources, at most 5,000 entries |
| `as_of` | now (UTC) | Evaluation time, RFC 3339 with a UTC offset. Later results are ignored |
| `lookback_days` | 90 | Report on the results of this many days before `as_of` (1–3650). Older results are still compared with |
| `baseline_creatinine` | none | The patient's usual creatinine: `{"value": 0.9, "unit": "mg/dL"}` or `umol/L` |
| `patient_ref` | none | Your own reference; stored only as a keyed hash |

**Refused with 422**, because the answer could be wrong:

- a Bundle without a Patient resource that has an `id` or `identifier`, or with results that refer to
  anyone else;
- a `history` Bundle, or one with a `DELETE` entry. Send the current version of each resource;
- more than 500 creatinine readings up to `as_of`, whatever `lookback_days` is. This is checked while
  reading, before any comparison;
- a creatinine value or baseline with more digits than a 64-bit float holds, such as
  `1.29999999999999999`, which would otherwise be read as 1.3;
- a supplied baseline outside 0.1–25 mg/dL.

Other errors match the other FHIR endpoints: 400 for a body that is not JSON, 413 above 8 MiB, 422
for invalid arguments. Error messages never repeat what was sent. No authentication is implemented,
as for the rest of the API: run it behind an authenticating gateway.

## Which results are used

Two LOINC codes are read, on an Observation or on one of its components: `2160-0` (mass per volume)
and `14682-9` (moles per volume), both serum or plasma. Values in any mass or molar concentration
unit are converted with 1 mg/dL = 88.4 µmol/L.

A result is used when it is `final`, `amended` or `corrected`, refers to the patient, is a plain
number in a known unit, and has one collection **time** with a UTC offset. Every other reading from
the reviewed time is listed under `skipped`:

| Reason | Why it is not used |
| --- | --- |
| `entered_in_error` | Withdrawn, or another version of the same Observation is withdrawn |
| `cancelled`, `not_final` | `cancelled`; or `preliminary`, `registered`, `unknown` or no status |
| `no_effective_time` | No time, a time without a UTC offset, or more than one effective time |
| `imprecise_effective_time` | A date without a time, a time without seconds, or only a year or month |
| `release_time_only` | Only `issued`, which is when the result was released, not collected |
| `effective_period` | A period instead of one collection time |
| `data_absent`, `no_numeric_value`, `comparator` | No value, text, or a bound such as `>10` |
| `no_subject` | No subject, a subject identifier that does not match the Patient's in both `system` and `value`, or an Observation about someone else (`focus`) |
| `unsupported_unit`, `out_of_range` | Missing or foreign unit, or a value outside 0.1–25 mg/dL |
| `unrecognised_code` | May be a creatinine: a blood creatinine code that is not read, or no LOINC code and either a name like "creatinine" or a unit that fits or is missing |
| `modifier_extension` | A `modifierExtension` may change what the result means |
| `conflict` | Different values at one time, or versions of one Observation that differ |
| `duplicate` | An exact repeat of a result that is already used or listed |

**Any skipped reading except `duplicate` could hide a real result**, so it blocks `criteria_not_met`
and makes a stage below 3 a minimum. `counts.outside_period` counts the readings that are certainly
later than `as_of` or more than `lookback_days` + 7 days before it.

**Versions.** Entries with the same `id` or `fullUrl`, creatinines with the same
`Observation.identifier`, and Observations with the same identifier and code (a withdrawn panel may
come without its components) are the same Observation. All versions are compared before any is used.
If they differ, none is used: `entered_in_error` when one is withdrawn, `conflict` otherwise.

**Same time.** Results at the same instant count once when they are exactly equal after conversion.
Otherwise all of them are a `conflict`. There is no rounding allowance: 1.3 mg/dL (114.92 µmol/L)
beside 115 µmol/L is a conflict. If your laboratory reports each sample in both units, send one.

**Dates without a time** are never compared. `2026-12-08` can be any instant from the start of that
day at UTC+14 to its end at UTC−12, which is 50 hours, so it cannot show what happened within 48.

## The criteria

The text below is from the KDIGO 2012 guideline, read on 2026-12-29.

> **2.1.1:** AKI is defined as any of the following (Not Graded): Increase in SCr by ≥0.3 mg/dl
> (≥26.5 µmol/l) within 48 hours; or Increase in SCr to ≥1.5 times baseline, which is known or
> presumed to have occurred within the prior 7 days; or Urine volume <0.5 ml/kg/h for 6 hours.

| Stage | Serum creatinine (Table 2) |
| --- | --- |
| 1 | 1.5–1.9 times baseline, or ≥0.3 mg/dL (≥26.5 µmol/L) increase |
| 2 | 2.0–2.9 times baseline |
| 3 | 3.0 times baseline, or increase to ≥4.0 mg/dL (≥353.6 µmol/L) |

The rationale adds that for the 4.0 mg/dL rule the patient must "first achieve the creatinine-based
change specified in the definition", so 3.9 → 4.0 mg/dL alone is not stage 3. It also says patients
are staged "according to the highest (worst) stage", so the overall stage is the highest one reached.

How the text is applied:

- **Every result in the reviewed period is compared with all results before it.** `lookback_days` only
  chooses which results are reported, because an episode can start before the period. Results from the
  7 days before the period are listed, but not reported as assessments.
- **Baseline.** A supplied `baseline_creatinine` is used for every result, and the rise is
  *presumed* to have happened within 7 days, as the guideline allows. The presumption ends when the
  results contradict it: if the last result from 7 or more days before, and every one since, was
  already above the baseline, the lowest of those is used and the difference is reported as a doubt.
  So 1.4 rising by 0.05 a day to 2.1 over 14 days is `insufficient_data`, not stage 1. A skipped
  result from that time ends the presumption too. Without a
  baseline, each result is compared with the lowest usable result of the 7 days before it. The usual
  creatinine may be lower than that, so a stage below 3 is then always a minimum
  (`stage_is_minimum`).
- **4.0 mg/dL after an earlier rise.** 3.5, 3.8 and 4.0 at 0, 24 and 72 hours meet the definition at
  3.8, so 4.0 is stage 3 although it is not 0.3 above the 48 hours before it. This needs the earlier
  result to be at most 7 days old, no lower result since and no skipped reading in between that could
  hide one, such as `<3.8`. Otherwise both may belong to different episodes, which the guideline does not define, and the stage is reported as a minimum.
- **Thresholds are exact.** 48 h 00 min counts, 48 h 01 min does not. A rise of exactly 0.3 mg/dL
  and a ratio of exactly 1.5 count. The arithmetic is decimal, on the digits written in the JSON.
- **Two printed limits.** 0.3 mg/dL is 26.52 µmol/L, but the guideline prints 26.5. Results recorded
  in one unit are held to the limit printed in it. For mixed units, a rise from 26.5 to 26.52 µmol/L
  is undecided and named in `reasons`.

## When the answer is "not met"

`criteria_not_met` needs all of these:

1. No reviewed result meets the criteria, and none from the 7 days before the period does.
2. You supplied `baseline_creatinine`. Without it, a creatinine that is already raised, or only
   falls, looks the same as a normal one (cases F and H of the guideline's Table 7).
3. The latest result has an earlier usable result within the 48 hours before it.
4. Every other result has one too, or is less than 0.3 mg/dL above the baseline. Otherwise it may
   have risen within 48 hours without a sample to show it. This includes the 7 days before the
   period.
5. No result contradicts the baseline: none reaches 1.5 times a result of the 7 days before it that
   is below the supplied baseline.
6. Nothing was skipped except exact repeats.
7. The Bundle is complete: no `next` or `previous` link, no `total` above the number of entries
   marked `search.mode: match`, no entry without a resource, no `OperationOutcome`, and no
   Observation or Bundle inside another resource, as in a batch response.

If any of these fails, the answer is `insufficient_data` and `reasons` says which. **Even
`criteria_not_met` is not "no AKI"**: urine output and dialysis were not looked at.

## Response

```json
{
  "review_id": "…",
  "as_of": "2026-12-19T12:00:00-08:00",
  "patient_id_hash": "…",
  "options": {"lookback_days": 90, "baseline_creatinine_supplied": false},
  "kdigo_aki": {
    "status": "criteria_met", "stage": 2, "stage_is_minimum": true, "reasons": ["…"],
    "highest": {"time": "2026-12-18T06:05:00-08:00", "value": 2.1, "unit": "mg/dL", "rationale": ["…"], "baseline": {"…": "…"}},
    "latest": {"…": "…"}, "assessments": ["…"], "not_assessed": ["urine output", "…"]
  },
  "results": [{"resource_id": "cr-1", "code": "2160-0", "time": "…", "value": 1, "unit": "mg/dL", "converted_value": 1.0}],
  "skipped": [{"resource_id": "cr-6", "reason": "entered_in_error", "detail": "…"}],
  "skipped_by_reason": {"entered_in_error": 1, "duplicate": 1},
  "counts": {"results": 5, "skipped": 2, "outside_period": 0},
  "limitations": ["…"],
  "disclaimer": "…"
}
```

This is shortened; the full schema is in `/docs` and in
[`src/medagent/labs/schema.py`](../../src/medagent/labs/schema.py). `highest` is the first result
that reached the highest stage. `assessments` holds the answer for each result on its own; the first
one is often `insufficient_data` there because nothing precedes it. `value` and `unit` are what was recorded; `converted_value` and
`value_mg_dl` are for display only.

## MCP

`review_creatinine_trend` takes the same arguments and returns the same object without `review_id`,
plus a text summary. See the [MCP Server Guide](MCP_SERVER_GUIDE.md) for connecting a client.

## Audit and privacy

- Each HTTP review writes one row to `creatinine_trend_audit`: hashes of the request, patient id and
  `patient_ref`, the `as_of` date, `lookback_days`, two counts and whether a baseline was supplied.
  No result, unit, collection time, status or stage is stored. MCP calls use the server's JSONL audit
  log.
- Logs hold counts only.
- Names, identifiers and the birth date are removed from the output. A collection date that falls on
  a possible birth date is withheld.

## Limits

- Creatinine criteria only. Urine output, dialysis and the guideline's eGFR criterion for patients
  under 18 are not assessed, and newborns need other definitions.
- Only recorded results are compared. A rise and fall between two samples is not seen, and one
  earlier sample is enough to answer the 48-hour question.
- With a supplied baseline, a raised result with none before it is presumed to have risen within 7
  days, as the guideline allows. The guideline discusses estimating an unknown baseline; this tool
  does not.
- Creatinine also moves with fluids, muscle mass, some drugs and a change of laboratory or method.
  Recorded values are compared as they are; the rounding a laboratory applied is not modelled.
- A creatinine under a LOINC code outside the two read and the seven recognised as blood creatinine
  (`21232-4`, `35203-9`, `38483-4`, `59826-8`, `77140-2`, `96590-5`, `101475-2`) is not noticed.
- Observations from two servers that have the same `id` are treated as versions of one, so they are a
  `conflict`.
- Results that a DiagnosticReport refers to but that are not in the Bundle are not noticed.
- Python callers who pass plain floats get the shortest decimal that prints the float. Use
  `RecordedFloat` as above to keep the digits of the JSON text.
- `LabTrendAlertBridge` in `medagent.safety` is older and separate: it takes hand-entered values,
  ignores units and time windows, and uses its own cut-offs.

## How this compares

| Project | What it does with repeated results | What this adds |
| --- | --- | --- |
| [mimic-code `kdigo_creatinine`](https://github.com/MIT-LCP/mimic-code/blob/ce13daa43868abe47202168072c609c1c93960e7/mimic-iv/concepts/organfailure/kdigo_creatinine.sql) and [`kdigo_stages`](https://github.com/MIT-LCP/mimic-code/blob/ce13daa43868abe47202168072c609c1c93960e7/mimic-iv/concepts/organfailure/kdigo_stages.sql) | SQL over the MIMIC database: lowest creatinine in 48 hours and 7 days, then a stage (0 when nothing is met), plus urine output and dialysis | FHIR input, exact decimals, a supplied baseline, and `insufficient_data` instead of stage 0. It has no urine output or dialysis |
| [HAPI FHIR `$lastn`](https://hapifhir.io/hapi-fhir/docs/server_jpa/lastn.html) | A server operation that returns the last *n* Observations per code | Works on a Bundle, for instance one fetched that way, and interprets it |
| [OpenEMR lab view](https://github.com/openemr/openemr/blob/bf1ed8506f3f3609f1a670062fc64ef08dd81091/interface/patient_file/summary/labdata.php) | A page that lists or plots chosen results by collection date | A machine-readable result with reasons and criteria; it draws no chart and reads creatinine only |

## How the demo was recorded

The GIF shows the output of [`scripts/creatinine_trend_demo.sh`](../../scripts/creatinine_trend_demo.sh)
against a running API; the transcript is
[`creatinine_trend_demo_transcript.txt`](creatinine_trend_demo_transcript.txt).

```bash
PII_HASH_SALT=demo-only-salt .venv/bin/medagent --port 8000 &   # from the repository root
PATH="$PWD/.venv/bin:$PATH" PII_HASH_SALT=demo-only-salt \
  bash scripts/creatinine_trend_demo.sh > docs/guides/creatinine_trend_demo_transcript.txt

uv run --no-project --with pillow python - <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, "scripts")
from render_transcript_gif import render_transcript

lines = Path("docs/guides/creatinine_trend_demo_transcript.txt").read_text(encoding="utf-8").splitlines()
render_transcript(
    lines, Path("assets/creatinine_trend_demo.gif"),
    title="medagent-core: repeated creatinine from FHIR R4, KDIGO 2012 criteria (HTTP + MCP, no LLM)",
    cols=120, rows=38, font_size=13, type_steps=4, final_hold_ms=6000,
    block_output=True, fixed_palette=True,
)
PY
```

## Sources

- KDIGO Clinical Practice Guideline for Acute Kidney Injury. *Kidney Int Suppl.* 2012;2(1):1–138.
  [PDF](https://kdigo.org/wp-content/uploads/2016/10/KDIGO-2012-AKI-Guideline-English.pdf), read on
  2026-12-29: recommendations 2.1.1 and 2.1.2, Table 2 and its rationale, and the worked cases of
  Table 7, which are tests in this repository.
- LOINC codes: [NLM Clinical Table Search Service](https://clinicaltables.nlm.nih.gov/), checked on
  2026-12-29.
- FHIR R4 [Observation](https://hl7.org/fhir/R4/observation.html) and
  [Bundle](https://hl7.org/fhir/R4/bundle.html).

## See also

- [FHIR Calculator Inputs Guide](FHIR_CALCULATOR_INPUTS_GUIDE.md) — single values from FHIR
- [MCP Server Guide](MCP_SERVER_GUIDE.md)
- [SAFETY.md §16](../../SAFETY.md#16-creatinine-trend-safety-model)
