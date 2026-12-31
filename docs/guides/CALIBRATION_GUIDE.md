# When it says 80%, is it right 80% of the time?

> **RESEARCH USE ONLY.** Calibration on synthetic or small data is **not clinical validation**. A
> good result here is no evidence that medagent is safe for patients. medagent-core is not
> FDA-cleared and must not guide clinical decisions. Use synthetic or properly de-identified data
> only. See [SAFETY.md §12](../../SAFETY.md#12-rubric-evaluation-safety-model).

medagent ranks possible diagnoses, gives each one a score between 0 and 1, and hands the case to a
human when its overall confidence is below a threshold. Both numbers look like facts. This command
checks them against cases whose correct diagnosis is known:

- **Calibration.** When the first diagnosis has a score of about 0.8, is it right in about 80% of
  such cases?
- **Selective answering.** With the threshold the tool really uses, how many cases does it answer
  without asking a human, and how many of those answers are wrong?

`python -m medagent.evals calibration` reads saved results. It makes no network or model calls.

![Demo on 40 synthetic cases: the 0.6 threshold alone would let 15 cases through, and 6 of them are wrong](../../assets/calibration_demo.gif)

## Contents

- [Try it](#try-it)
- [Use your own results](#use-your-own-results)
- [Two numbers, two questions](#two-numbers-two-questions)
- [Worked example you can check by hand](#worked-example-you-can-check-by-hand)
- [Read the output](#read-the-output)
- [Small samples](#small-samples)
- [How names are matched](#how-names-are-matched)
- [Special cases and refusals](#special-cases-and-refusals)
- [Use it as a CI gate](#use-it-as-a-ci-gate)
- [Options, JSON and Python API](#options-json-and-python-api)
- [Limits](#limits)
- [Sources and similar tools](#sources-and-similar-tools)

## Try it

From the repository root, with medagent-core installed (`python -m pip install -e .`):

```bash
python -m medagent.evals calibration examples/calibration/predictions.jsonl
```

[`examples/calibration/predictions.jsonl`](../../examples/calibration/predictions.jsonl) holds 40
synthetic cases written for this guide. No model produced them, so they say nothing about how good
medagent is. The scores were chosen to show an overconfident tool; `overall_confidence` was
computed from them with medagent's own formula.

Add `--svg reliability.svg` for a reliability diagram: the stated confidence on the horizontal
axis, the share that was right on the vertical axis. Points below the diagonal are overconfident.
The file has a title and a text description for screen readers.

The GIF replays [`scripts/calibration_demo.sh`](../../scripts/calibration_demo.sh); its
[transcript](calibration_demo_transcript.txt) is the unedited output.

## Use your own results

The input is a JSONL file with one case per line. A line is the response body of `POST /analyze`
as it is, plus `case_id`, `reference` and, if needed, `synonyms`. With
[jq](https://jqlang.org/), for a response saved in `response.json`:

```bash
jq -c '. + {case_id: "case-01", reference: ["Pulmonary embolism"], synonyms: ["PE"]}' \
  response.json >> predictions.jsonl
```

A response also contains the question, retrieved documents and evidence text. The report never
reads or prints them, but you may not want them in this file. This version keeps only what is
needed:

```bash
jq -c '{case_id: "case-01", reference: ["Pulmonary embolism"], synonyms: ["PE"],
  result: (.result | {overall_confidence, escalated,
    ranked_hypotheses: [.ranked_hypotheses[] | {label, bayesian_score, rank}]})}' \
  response.json >> predictions.jsonl
```

| Field | Required | Meaning |
|---|---|---|
| `case_id` | yes | Unique; letters, digits and `. _ : -`, at most 128 characters. It is printed in the report, so use a study number, never a patient identifier |
| `reference` | yes | List with the correct diagnosis. With several entries, any one of them counts as right |
| `synonyms` | no | List of other names that you accept for the reference |
| `result.ranked_hypotheses` | yes | `label`, `bayesian_score` and optional `rank`, best first. May be empty |
| `result.overall_confidence` | yes | The number the tool compares with its threshold |
| `result.escalated` | no | Whether the tool handed the case to a human |

The other fields of the response are accepted and ignored.

Write the reference down **before** you look at the tool's answer. Someone who sees the ranked list
first tends to agree with it.

## Two numbers, two questions

`bayesian_score` of the first hypothesis is presented as the probability that this hypothesis is
right. That claim can be tested, and the calibration part of the report tests it.

`overall_confidence` is **not a probability**. It averages the best three scores and subtracts a
penalty of up to 30% when they are close together (`calibrate_confidence` in
[`bayesian.py`](../../src/medagent/reasoning/bayesian.py)). As a consequence:

| Scores | `overall_confidence` | At the default threshold 0.6 |
|---|---:|---|
| 0.95 | 0.95 | answered |
| 0.95, 0.05 | 0.457 | escalated |
| 0.95, 0.90, 0.85 | 0.6303 | answered |
| 1, 1 | 0.70 | answered; 0.70 is the highest value possible with two or more hypotheses |

A single hypothesis passes the threshold much more easily than the same hypothesis with an
alternative next to it. So the report does not ask whether `overall_confidence` is calibrated. It
asks what the number is used for: which cases does it let through, and how often are they wrong?

## Worked example you can check by hand

The 40 example cases grouped by the score of the first hypothesis:

| First score | Cases | Right | Sum of scores | Sum of scores − right |
|---:|---:|---:|---:|---:|
| 0.25 | 4 | 2 | 1.0 | −1.0 |
| 0.35 | 4 | 1 | 1.4 | +0.4 |
| 0.45 | 5 | 3 | 2.25 | −0.75 |
| 0.55 | 5 | 2 | 2.75 | +0.75 |
| 0.65 | 5 | 3 | 3.25 | +0.25 |
| 0.75 | 5 | 3 | 3.75 | +0.75 |
| 0.85 | 6 | 6 | 5.1 | −0.9 |
| 0.95 | 6 | 2 | 5.7 | +3.7 |
| **All** | **40** | **22** | **25.2** | **+3.2** |

**Accuracy** is 22 / 40 = 55%. **Mean confidence** is 25.2 / 40 = 0.63. The tool claims 8 points
more than it delivers: 3.2 / 40 = +0.08.

**Expected calibration error (ECE)** puts cases with similar scores into bins and averages the
distance between stated confidence and accuracy, weighted by the number of cases. That is the same
as adding up the absolute value of the last column per bin and dividing by the number of cases:

- *Equal-width bins* (0–0.2, 0.2–0.4, …): the first is empty, the others hold two rows each:
  −0.6, 0, +1.0 and −0.9 + 3.7 = +2.8. ECE = (0.6 + 0 + 1.0 + 2.8) / 40 = 4.4 / 40 = **0.110**.
- *Equal-count bins* aim at 40 / 5 = 8 cases each, so the ideal cuts are after 8, 16, 24 and 32
  cases. Equal scores stay together, so each cut moves to the nearest place where the score changes:
  after 8, 18, 23 and 34 cases. The bins are 0.25–0.35, 0.45–0.55, 0.65, 0.75–0.85 and 0.95 with
  −0.6, 0, +0.25, 0.75 − 0.9 = −0.15 and +3.7.
  ECE = (0.6 + 0 + 0.25 + 0.15 + 3.7) / 40 = 4.7 / 40 = **0.1175**.

The last equal-width bin hides something: answers at 0.85 were always right and answers at 0.95
mostly wrong, and the two errors partly cancel. Equal-count bins show 0.95 on its own. This is why
both are reported, and why the bins matter more than the single number.

**Brier score** is the average of (score − outcome)², where the outcome is 1 for right and 0 for
wrong. For the six cases at 0.95: 2 × 0.05² + 4 × 0.95² = 3.615. All 40 cases add up to 10.94, and
10.94 / 40 = **0.2735**. Lower is better. Always saying 0.5 would score 0.25, so on this data the
scores are less useful than a constant.

**Selective answering.** In 15 cases `overall_confidence` is at least 0.6, and 6 of those 15 are
wrong: 40%. Without any threshold 18 of 40 are wrong: 45%. On this data the threshold sends 25
cases to a human and hardly improves the ones it lets through. To list the 15 cases:

```bash
jq -r 'select(.result.overall_confidence >= 0.6) | [.case_id, .result.overall_confidence,
  .reference[0], .result.ranked_hypotheses[0].label] | @tsv' examples/calibration/predictions.jsonl
```

The tests compare these values with results recorded from scikit-learn (Brier score), netcal (ECE
with equal-width bins) and statsmodels (Wilson interval), and with separate calculations written for
the test.

## Read the output

**Accuracy.** `top-1`: the first hypothesis is right. `top-3`: one of the first three is.

**Calibration table.** Every row has `n` in its heading and a bootstrap interval: draw as many
cases as there are, with replacement, compute the value again, repeat 1,000 times and take the
middle 95%. The seed is fixed, so the same file gives the same interval.

- `mean confidence - accuracy` above 0 means overconfident, below 0 underconfident.
- `Brier score, binary top-1` looks only at the first hypothesis: right or wrong. It is **not** the
  multiclass Brier score, which needs probabilities that add up to 1 over all diagnoses. medagent
  scores each hypothesis on its own, so they do not. Lower is better.
- `if calibrated` belongs to the ECE. See [Small samples](#small-samples).

**Bins.** Number of cases, mean confidence, number right, accuracy with a 95% Wilson interval (an
interval for proportions that also works for few cases) and the gap between confidence and
accuracy. Empty bins are left out. An equal-width bin includes its upper edge, so 0.2 belongs to
the first bin. Equal-count bins never separate equal scores: a cut that would do so moves to the
nearest change of score, so bins can differ in size and there can be fewer of them.

**Maximum calibration error.** The largest gap of any bin with at least 10 cases. In smaller bins
the largest gap is mostly luck, so they do not count here. They are still in the table. In the
example the largest gap of all, 0.617, comes from 6 cases.

**Selective answering.** For each threshold `t`: how many cases are answered (`coverage`) and what
share of the answered cases is wrong (`risk`). The row marked `(escalation)` is the threshold the
tool uses. It is read from `AGENT_CONFIDENCE_THRESHOLD` (environment or `.env`, default 0.6),
exactly as the API reads it. The lines below the table keep two things apart:

- *Confidence threshold alone* is a calculation: what would happen if this threshold were the only
  rule. It names the wrong cases that would get through. *It would escalate … right* is the price:
  cases sent to a human although the first diagnosis was right.
- *As recorded* is what the tool did, and names the wrong cases it really answered. It appears when
  every record has `escalated`. medagent also escalates on contradictory evidence, so this list can
  be shorter. In the example, `case-24` is wrong and above the threshold, but the tool escalated it.

Read the wrong cases in both lists first.

To see another threshold in detail, set the variable for one run:

```bash
AGENT_CONFIDENCE_THRESHOLD=0.7 python -m medagent.evals calibration predictions.jsonl
```

## Small samples

Most people will have tens of cases, not thousands. Two things then go wrong.

**ECE is too high.** It adds up absolute differences, so luck never cancels out. Even a perfectly
calibrated tool gets an ECE above 0. The `if calibrated` column shows how much: it keeps your
scores, draws right or wrong at random with exactly those probabilities, computes the ECE and
repeats this 1,000 times. The first number is the average, the second is the value that 95% of the
repetitions stay below.

In the example the ECE is 0.110, and a perfectly calibrated tool would get 0.104 on average with
these 40 cases. So **the overall ECE does not detect a problem here. That does not mean there is
none.** One number for all cases can miss a large error in a few of them. Look at the bins: answers
with a score of 0.95 were right 2 times out of 6. If 0.95 were the true probability, a result this
bad or worse would have a chance of 0.0086%, about 1 in 11,600. The example was built with that
error in it, and the ECE overlooks it.

So use the ECE in one direction only. Above the range it is a warning. Inside the range it says
nothing, and you have to read the bins: is the mean confidence outside the interval of the
accuracy? With several bins, one of them can be outside by luck, so confirm it with new cases.

The bootstrap interval of the ECE has the same upward bias, so do not read it as "the true ECE is
between these values". With many bins the whole interval can lie above the measured ECE.

**Rates are uncertain.** "6 of 15 wrong" is 40%, with an interval from 20% to 64%. If **no**
answered case is wrong, the true rate can still be up to about 3 / n (95% confidence). For 15
answered cases the exact limit is 18%.

As a rough guide, HELM's source code notes that about 300 examples are needed for a reliable ECE
with 10 bins. With fewer, look at the bin table and the wrong cases more than at the ECE.

## How names are matched

A hypothesis is right when its label **equals** the reference or a synonym in the same record,
after ignoring upper and lower case, extra spaces and different Unicode encodings of the same
letter. Nothing else matches: no partial names, spelling correction, abbreviations or ICD codes.

| Label | Reference `Pulmonary embolism`, synonyms `["PE"]` |
|---|---|
| `pulmonary  EMBOLISM` | right |
| `pe` | right |
| `Acute pulmonary embolism` | wrong, unless you list it |
| `Pulmonary embolus` | wrong, unless you list it |

Similarity matching would turn "type 1 diabetes" into "type 2 diabetes" without telling you. The
price is that a missing synonym makes the tool look worse than it is. So look at the cases counted
as wrong and add the names you accept. Decide by the name alone, and apply the same list to every
system you compare.

## Special cases and refusals

| Situation | What happens |
|---|---|
| Reference not in the ranked list | Wrong |
| No hypothesis at all | Wrong in the accuracy, never answered in the selective table, left out of the calibration part because no confidence was stated. Counting it as "0% sure and wrong" would improve the ECE |
| Two hypotheses tied for first place | The recorded order decides, as the user saw it. A note gives the number of such cases |
| The same name twice in one list | Both keep their rank. A note gives the number of such cases |
| Scores that do not add up to 1 | Used as they are, never rescaled. A note counts the cases whose sum is above 1 |
| Score missing, `NaN`, infinite, text, or outside 0 to 1 | Refused |
| List not sorted by score, or `rank` not 1, 2, 3, … | Refused |
| Unknown top-level field, for example `synonym` | Refused; ignoring it would silently count the case as wrong |
| Repeated `case_id` or repeated JSON key | Refused |
| No cases, more than 10,000 cases, or a line above 5 MB | Refused |

A refusal exits with code 2 and names the file, the line and the field, never the content. No case
is ever skipped to make a file work. `--svg` is refused when it points to the predictions file, also
through a link. The command loads medagent's configuration like the API does, so any invalid setting
in the environment or `.env`, not only the threshold, stops it with code 2 and the setting's name.

## Use it as a CI gate

```bash
python -m medagent.evals calibration predictions.jsonl --max-ece 0.15 --max-selective-risk 0.1
```

- `--max-ece X` fails when the ECE with **either** kind of bins is above `X`.
- `--max-selective-risk X` fails when more than the share `X` of the cases answered at the
  escalation threshold is wrong.

A value equal to the limit passes, any value above it fails. Both compare the exact fraction with
the limit, not the rounded value and not the interval. Scores are added as the decimal numbers they
are written as, so rounding inside the program cannot move a value across the limit. When a value
cannot be computed because no case is answered or no case has a hypothesis, the gate fails.

Passing `--max-ece` does not show that every bin is fine. On small data set it above the second
number in `if calibrated`. Otherwise chance alone can fail the build.

| Exit code | Meaning |
|---:|---|
| 0 | The report was produced and every requested limit holds. This is not clinical approval. |
| 1 | A limit is exceeded. The report is still printed; the reason is on stderr. |
| 2 | Invalid arguments, input or medagent configuration. Nothing is printed on stdout; the reason is on stderr. |

## Options, JSON and Python API

| Option | Default | Meaning |
|---|---|---|
| `--format text\|json\|markdown` | `text` | Output on stdout |
| `--svg PATH.svg` | off | Also write a reliability diagram of the equal-width bins; replaces an existing file |
| `--bins N` | `5` | 2 to 50 bins. ECE depends on this number, so keep it fixed when you compare |
| `--max-ece X`, `--max-selective-risk X` | off | CI gates |
| `--bootstrap-samples N` | `1000` | 0 to 100,000; `0` skips the bootstrap intervals and `if calibrated` |
| `--seed N` | `0` | Seed for both, not negative |
| `--confidence X` | `0.95` | Level of all intervals, strictly between 0 and 1 |

JSON fields. A share is always `count`, `n`, `value`, `ci_low`, `ci_high`; an estimate is `value`,
`ci_low`, `ci_high`. A value that cannot be computed is `null`.

| Field | Content |
|---|---|
| `source`, `dataset_sha256`, `cases`, `cases_without_hypotheses` | What was measured. `source` is the file name without its folder |
| `top_1`, `top_3` | Accuracy over all cases |
| `calibration` | `cases`, `accuracy`, `mean_confidence`, `overconfidence`, `brier_top_1`, `equal_width`, `equal_count`; `null` when no case has a hypothesis |
| `calibration.equal_width`, `.equal_count` | `ece`, `ece_exact` (the same as a fraction, for example `47/400`), `chance_mean` and `chance_high` (the `if calibrated` column), `max_error`, `max_error_bins`, `bins` |
| `escalation_threshold`, `selective` | The configured threshold; one row per threshold with `coverage` and `risk` |
| `wrong_at_threshold` | IDs of all wrong cases that the confidence threshold alone would let through |
| `recorded` | `coverage`, `risk` and the IDs of the `wrong` cases that the tool answered, from the recorded `escalated` values; `null` when a record lacks the value |
| `notes`, `disclaimer` | The same notes as in the text output |
| `bins`, `min_bin_cases`, `bootstrap_samples`, `seed`, `confidence` | Settings |

The output contains case IDs and the file name, but no diagnoses, questions or evidence.

```python
from pathlib import Path
from medagent.evals.calibration import calibration_report

report = calibration_report(Path("examples/calibration/predictions.jsonl"), threshold=0.7)
print(report.calibration.equal_width.ece.value)  # 0.11
print(report.at_escalation.risk.count, "of", report.at_escalation.risk.n)  # 2 of 9
```

## Limits

- **Not clinical validation.** Validation needs representative patients, reference diagnoses made
  without knowledge of the tool's answer, a planned sample size and clinical review.
- **It describes these cases only.** Calibration changes with the patient group, the model and the
  prompt. Measure again after changing any of them.
- **Every wrong diagnosis counts the same.** Missing a pulmonary embolism and missing a migraine
  are both one error. Read the wrong cases.
- **Calibrated is not the same as useful.** A tool that says 55% for every case and is right in 55%
  of them is perfectly calibrated and cannot tell its good answers from its bad ones. The selective
  table shows whether confidence separates them.
- **Do not choose the threshold and report its risk on the same data.** The best-looking row is
  partly luck. Choose on one set and measure on another.
- **Cases are treated as independent.** Several questions about one patient make the intervals too
  narrow.
- **Nothing is corrected.** The report does not change scores or fit a recalibration.

## Sources and similar tools

- Guo et al., [On Calibration of Modern Neural Networks](https://arxiv.org/abs/1706.04599), 2017:
  ECE, maximum calibration error and reliability diagrams.
- Roelofs et al., [Mitigating Bias in Calibration Error Estimation](https://arxiv.org/abs/2012.08668),
  2020: the bias of ECE; equal-count bins have less of it than equal-width bins.
- Geifman and El-Yaniv, [Selective Classification for Deep Neural
  Networks](https://arxiv.org/abs/1705.08500), 2017: trading coverage against risk.
- Stanford's [HELM](https://github.com/stanford-crfm/helm/blob/main/src/helm/benchmark/metrics/basic_metrics.py)
  reports a 10-bin ECE with equal-count bins for multiple-choice tasks.
- [scikit-learn](https://scikit-learn.org/stable/modules/calibration.html) has the Brier score and
  calibration curves; [netcal](https://github.com/EFS-OpenSource/calibration-framework) has ECE,
  maximum calibration error, reliability diagrams and recalibration methods;
  [uncertainty-toolbox](https://github.com/uncertainty-toolbox/uncertainty-toolbox) covers
  regression. Use them for research on calibration itself. This command adds what is specific to
  medagent: its response format, its escalation rule and explicit handling of small samples.

Related guides: [grade answers against a rubric](RUBRIC_EVAL_GUIDE.md) and
[measure the worst answer](WORST_AT_K_GUIDE.md).
