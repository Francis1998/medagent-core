# OttawaSahRuleScorer Guide

![OttawaSahRuleScorer flow](../../assets/ottawa_sah_demo.gif)

Research-only advisory scorer (Safety #215). Never modifies medications.

Gap vs MDCalc / ACEP Ottawa SAH Rule. Distinct from `HuntHessSahScorer / WfnsSahScorer / FisherGradeScorer`.

Optional polish via **GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro**.

## Usage

```python
from medagent.safety.ottawa_sah_rule_scorer import (
    OttawaSahRuleFactors,
    OttawaSahRuleScorer,
)

findings = OttawaSahRuleScorer().check(OttawaSahRuleFactors())
assert "RESEARCH USE ONLY" in findings[0].rationale
print(findings[0].band, findings[0].score)
```

## Safety

RESEARCH USE ONLY. See `SAFETY.md`.
