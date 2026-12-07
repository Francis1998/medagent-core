# Crb65PneumoniaScorer Guide

![Crb65PneumoniaScorer flow](../../assets/crb65_pneumonia_demo.gif)

Research-only advisory scorer (Safety #207). Never modifies medications.

Gap vs MDCalc / BTS / EHR CRB-65 pneumonia score. Distinct from `Curb65PneumoniaScorer / PsiPortPneumoniaScorer`.

Optional polish via **GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro**.

## Usage

```python
from medagent.safety.crb65_pneumonia_scorer import (
    Crb65PneumoniaFactors,
    Crb65PneumoniaScorer,
)

findings = Crb65PneumoniaScorer().check(Crb65PneumoniaFactors())
assert "RESEARCH USE ONLY" in findings[0].rationale
print(findings[0].band, findings[0].score)
```

## Safety

RESEARCH USE ONLY. See `SAFETY.md`.
