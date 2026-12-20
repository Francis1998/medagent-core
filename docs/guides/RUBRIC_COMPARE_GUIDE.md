# Find regressions between saved rubric reports

> **RESEARCH USE ONLY.** Scores from heuristic graders are not evidence of clinical safety.
> medagent-core is not FDA-cleared and must not guide clinical decisions. Use synthetic,
> PHI-free data, labels and prompt IDs only. See [SAFETY.md §12](../../SAFETY.md#12-rubric-evaluation-safety-model).

Two runs can both score 50% while failing on different examples. `run --fail-under` checks
an absolute score; `compare --fail-on-regression` asks whether **any paired example got
worse**. It reads existing `run` JSON reports locally. No answer files, regrading, network,
provider keys, database or agent execution are needed for comparison.

[Langfuse's comparison workflow](https://langfuse.com/docs/evaluation/experiments/compare-experiments)
shows why to inspect individual cases after comparing averages. Here the inputs are local
artifacts rather than hosted traces. No Langfuse account, SDK or integration is involved.

![Offline demo: equal averages, one regression, one improvement and exit 1](../../assets/rubric_compare_demo.gif)

## Reproduce the tie

From the repository root, use Python 3.10–3.12. Install once if needed:

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

Run this Python example from the root. It writes or replaces only the `results/pair-*`
demo inputs and reports. Both configurations earn one point on exactly one case.

```python
import json
from pathlib import Path
from medagent.evals.cli import main
from medagent.evals.report import write_responses

Path("results").mkdir(exist_ok=True)
dataset = Path("results/pair-cases.jsonl")
check = {"type": "pattern", "any_of": ["OK"]}
rule = {"criterion": "Contains OK", "points": 1, "check": check}
with dataset.open("w", encoding="utf-8") as rows:
    for key in ("alpha", "beta"):
        prompt = [{"role": "user", "content": f"Mark {key} OK"}]
        print(json.dumps({"prompt_id": key, "prompt": prompt, "rubrics": [rule]}), file=rows)
write_responses({"alpha": "OK", "beta": "skip"}, "results/pair-old.jsonl")
write_responses({"alpha": "skip", "beta": "OK"}, "results/pair-new.jsonl")
run = ["run", "--dataset", str(dataset), "--output", "results/pair-demo"]
run += ["--responses", "old=results/pair-old.jsonl", "--responses", "new=results/pair-new.jsonl"]
status = main([*run, "--no-evidence", "--bootstrap-samples", "0"])
assert status == 0
report = "results/pair-demo.json"
pair = ["--baseline", "old=" + report, "--candidate", "new=" + report]
gate = main(["compare", *pair, "--fail-on-regression"])
print("gate exit:", gate)
assert gate == 1
```

Both scores are `0.500`. The mean change is zero, but `alpha` drops from 1 to 0 and `beta`
rises from 0 to 1. The gate returns **1**. The GIF above is the actual example and output,
captured with outbound sockets disabled by the repository's renderer. Rebuild it with Pillow
installed via `python scripts/render_guide_demos.py docs/guides/RUBRIC_COMPARE_GUIDE.md`.

## Use the CLI

Inspect the saved report without a gate:

```bash
python -m medagent.evals compare \
  --baseline old=results/pair-demo.json --candidate new=results/pair-demo.json
```

Or compare separate runs. The labels can be identical across files; each must exist in its
own report. This example uses the project's two **synthetic, hand-written** answer sets.

```bash
python -m medagent.evals run --dataset examples/rubric_eval/safety_rubrics.jsonl \
  --responses sample=examples/rubric_eval/responses_careful.jsonl \
  --output results/pair-before --no-evidence
python -m medagent.evals run --dataset examples/rubric_eval/safety_rubrics.jsonl \
  --responses sample=examples/rubric_eval/responses_risky.jsonl \
  --output results/pair-after --no-evidence
python -m medagent.evals compare \
  --baseline sample=results/pair-before.json --candidate sample=results/pair-after.json \
  --json --fail-on-regression > results/pair-diff.json
```

The last command intentionally exits **1**, after writing the JSON: 12 paired, 12 regressed.
In CI, preserve that exit code and retain the diff even when the step fails. Never redirect
stdout to either input file. For a passing check, compare the complete baseline to itself.

| Option | Meaning |
|---|---|
| `--baseline [LABEL=]PATH` | Required reference configuration in a rubric JSON report. A bare path selects its filename stem as the label. |
| `--candidate [LABEL=]PATH` | Required new configuration; same syntax. Deltas are candidate minus baseline. |
| `--json` | Print one JSON object instead of a text summary. No output files are created by `compare`. |
| `--fail-on-regression` | Exit 1 for any paired decrease **or any missing response on either side**, including omissions common to both. Improvements never cancel failures. |

### Reading the result

- `paired` counts IDs with scores on both sides. `regressed`, `improved` and `unchanged`
  partition them. `changes` contains changed IDs in sorted order with `baseline`, `candidate`
  and `delta`. Prompt order in the files does not matter.
- `mean_delta` averages individual differences, **not** the difference of clipped overall
  scores. The comparator uses achieved points divided by graded positive points and checks
  the stored four-decimal scores. Negative values and changes hidden by rounding count. No
  bootstrap or significance test is performed.
- `missing_baseline` and `missing_candidate` list absent responses. `unscorable` lists
  answered pairs with no graded positive points. Neither group is imputed as zero.
  Unscorable pairs alone do not trip the gate. `ungraded_criteria` counts dataset criteria
  without checks; `baseline_coverage` and `candidate_coverage` are the source configurations'
  shares of positive points graded, not a measure of response completeness.
- The JSON includes both labels, `dataset_sha256` and the research disclaimer. It does not
  copy source paths, prompts, criterion text, reasons or answer excerpts. IDs and labels
  **are** printed. Protect source reports: they can include criterion text and evidence.

### When comparison stops

Exit **0** means a valid comparison with no requested gate failure, not clinical approval.
Exit **2** means invalid input or no scorable overlap; read stderr. Use the original `run`
JSON, not Markdown, responses JSONL or a previous diff. Check report version `1.0`, rule
grader, scoring formula, labels, identical dataset bytes (even newline changes affect the
digest), counts, unique prompt IDs including missing entries, and matching graded denominators.
Different seeds and bootstrap settings are fine. If the dataset changed, rerun **both**
configurations against the same version; do not edit the digest or drop rows.

Use trusted artifacts from the same grader revision: the recorded digest identifies the dataset,
not the evaluator code or the authenticity of a file. The comparison checks pairing and score
fields, not every source detail. Review the original [rubric reports](RUBRIC_EVAL_GUIDE.md#reports)
for changed criteria, axes and themes. An unchanged case score can hide offsetting criterion
changes, and small differences in a small dataset are not proof of a meaningful improvement.
