# Drug Interaction Check Guide

*medagent-core — research-only drug-drug interaction check over HTTP, from the project's offline rules*

![medagent drug interaction check: a real curl session reporting warfarin with aspirin, naming the pairs no rule covers, returning 502 when no rule matches, and showing the same warning in /analyze and its audit record](../../assets/drug_interaction_demo.gif)

> **⚠️ RESEARCH USE ONLY — NOT FDA-cleared — NOT for clinical deployment.** A warning is a prompt to
> look closer, not advice to change a medication. A pair without a warning has not been checked; it
> is not known to be safe.

`POST /drug-interactions` takes a medication list and reports the combinations that medagent's
offline interaction rules match. These are the same 83 rules that the MCP tool
`check_drug_interactions` and the CDS Hooks services run. The step uses no language model, no API key
and no network. `POST /analyze` runs the same check as part of a reasoning run.

## Contents

- [Quickstart](#quickstart)
- [What the status codes mean](#what-the-status-codes-mean)
- [Response](#response)
- [In `/analyze`](#in-analyze)
- [Why a pair stays unchecked](#why-a-pair-stays-unchecked)
- [Limits](#limits)
- [How this compares](#how-this-compares)
- [How the demo was recorded](#how-the-demo-was-recorded)

## Quickstart

```bash
pip install -e .
medagent &
curl -s -X POST localhost:8000/drug-interactions -H 'Content-Type: application/json' \
  -d '{"medications": [{"name": "warfarin"}, {"name": "aspirin"}, {"name": "loratadine"}]}' \
  | jq '{interactions_found, pair: (.warnings[0] | [.drug_a, .drug_b, .severity]), unchecked_pairs}'
```

```json
{
  "interactions_found": 1,
  "pair": ["warfarin", "aspirin", "CRITICAL"],
  "unchecked_pairs": [
    {"drug_a": "warfarin", "drug_b": "loratadine"},
    {"drug_a": "aspirin", "drug_b": "loratadine"}
  ]
}
```

The request takes 2 to 30 medications. The rules read only `name`, which may carry a strength
(`"warfarin 5 mg"`). Names that differ only in case or spacing count as one medication, unless their
`rxnorm_code` differs. Entries named `"Unknown"` are one medication only when both carry the same code.

## What the status codes mean

| Status | Meaning |
|---|---|
| `200` | At least one rule matched. Read `warnings`, then `unchecked_pairs`. The other case is a list with only one different medication, which has no pair to check |
| `502` | No rule matched any pair. The check has no answer, so it does not say "0 interactions" |
| `422` | The request is malformed, for example with fewer than 2 medications, a blank name or a name over 500 characters |

## Response

| Field | Content |
|---|---|
| `medications_checked` | Every submitted medication, as sent |
| `interactions_found` | Number of entries in `warnings` |
| `warnings` | One entry per combination, most severe first |
| `unchecked_pairs` | Every pair without a warning of its own |
| `disclaimer` | Research-use notice |

Each warning has:

| Field | Content |
|---|---|
| `medications` | Every medication the warning is about, two or three, in the order of the request |
| `drug_a`, `drug_b` | The same as text. For three medications `drug_b` reads `"furosemide and ibuprofen (two medications)"`; use `medications` in programs |
| `severity` | `CRITICAL`, `HIGH`, `MODERATE`, `LOW` or `UNKNOWN`, from the most severe rule that matched |
| `mechanism`, `clinical_consequence` | Texts of that rule. A rule without separate texts puts its whole rationale in `mechanism` |
| `sources` | `["medagent_rules"]` |
| `validated` | `false`. It is reserved for a warning that two independent sources report, and no second source is connected |
| `rule_findings` | Every rule that matched, with the fields of the MCP tool: `check_id`, `checker`, `safety_section`, `severity`, `medications`, `rationale`, `details` |

Names are returned as submitted. If a name contains an identifier that medagent's
[de-identification](../../SAFETY.md#35-pii-de-identification) recognises, such as `MRN: 987654`, the
cleaned name is used in the warnings, in `unchecked_pairs` and in the audit record of `/analyze`.

`check_id` and `checker` lead to the rule in `src/medagent/safety/`. `safety_section` names the
section of [SAFETY.md](../../SAFETY.md) that describes it, when there is one. The rules carry no
literature references.

## In `/analyze`

A reasoning run puts the same warnings in `drug_interactions_flagged`. It ends in `ESCALATE` when a
warning has no second source or when a pair is unchecked, and `uncertainty_flags` says which. In
practice every patient with two or more different medications is escalated. If a later stage fails,
the `ERROR` result keeps the warnings and flags. The audit record stores what the response shows.

A blank medication name, or one over 500 characters, leaves its pairs unchecked. A list of more than 100 different medications is
not checked at all; the run escalates and says so.

## Why a pair stays unchecked

A rule that does not match only shows that no rule covers the pair. A warning about three
medications does not clear the pairs within it either: lisinopril, furosemide and ibuprofen give one
warning and three unchecked pairs.

Two public services used to be asked, and neither can fill the gap:

- **RxNorm.** The National Library of Medicine
  [discontinued its interaction service on January 2, 2024](https://lhncbc.nlm.nih.gov/RxNav/information/FAQs.html).
- **OpenFDA drug labels.** On 2026-12-31 we ran the former search (brand name plus the `warnings`
  section) for 39 pairs that a rule reports. It found a label naming both drugs for 18 of them. A
  label that does not name the other drug is therefore no evidence that there is no interaction, and
  labels often name only the drug class.

## Limits

- 83 rules cover well-known combinations, not all interactions.
- Matching is by name. Generic names and some brands are known; `Coumadin` and `Viagra` match, but
  `Advil` and `Aleve` do not, so warfarin with Advil is unchecked. Send generic names.
- Risks of a single medication, such as QT prolongation from sotalol alone, are not interactions and
  are not reported here. The MCP tool `screen_medications` reports them.
- Dose, route, duration and patient factors are not used.

## How this compares

| Project | What it does | Difference |
|---|---|---|
| [OpenEMR](https://github.com/openemr/openemr/blob/c87f373569a55e5bbd30287a661af7419d0e6b47/controllers/C_Prescription.class.php#L213-L238), an open-source health record system | Still asks the discontinued RxNorm service and tells the user that the interactions could not be checked | Reports what its own rules cover, and names the pairs that are left |
| [localddi](https://github.com/shubhamjoshipromail-svg/localddi/tree/7e42fc00196e0ecd6563a4ec6d57f57a1675706e), a self-hosted interaction API | Serves imported data, by default DDInter: over 170,000 pairs, licensed for non-commercial use only | Far fewer pairs, but no import and no extra data licence. A pair without a match is listed as unchecked |

## How the demo was recorded

The GIF shows the output of [`scripts/drug_interaction_demo.sh`](../../scripts/drug_interaction_demo.sh)
against a running API; the transcript is
[`drug_interaction_demo_transcript.txt`](drug_interaction_demo_transcript.txt).

```bash
PII_HASH_SALT=demo-only-salt .venv/bin/medagent --port 8000 &   # from the repository root
bash scripts/drug_interaction_demo.sh > docs/guides/drug_interaction_demo_transcript.txt

uv run --no-project --with pillow python - <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, "scripts")
from render_transcript_gif import render_transcript

lines = Path("docs/guides/drug_interaction_demo_transcript.txt").read_text(encoding="utf-8").splitlines()
render_transcript(
    lines, Path("assets/drug_interaction_demo.gif"),
    title="medagent-core: drug interactions over HTTP from offline rules (no LLM)",
    cols=120, rows=32, font_size=13, type_steps=4, final_hold_ms=6000,
    block_output=True, fixed_palette=True,
)
PY
```

## See also

- [MCP Server Guide](MCP_SERVER_GUIDE.md) — the same rules as a tool for AI assistants
- [CDS Hooks Guide](CDS_HOOKS_GUIDE.md) — the same rules in an order-entry workflow
- [SAFETY.md §3.7](../../SAFETY.md#37-drug-interaction-dual-source-validation)
