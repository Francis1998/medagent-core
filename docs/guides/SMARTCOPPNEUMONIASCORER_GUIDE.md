# SmartCopPneumoniaScorer Guide

![SmartCopPneumoniaScorer](../../assets/smart_cop_pneumonia_demo.gif)

Research-only advisory scorer. Gap vs MDCalc / IDSA SMART-COP pneumonia severity screen. Distinct from `Curb65PneumoniaScorer` / `PsiPortPneumoniaScorer`.

Optional narrative via **GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro**.

## Usage

```python
from medagent.safety.smart_cop_pneumonia_scorer import (
    SmartCopPneumoniaFactors,
    SmartCopPneumoniaScorer,
)

findings = SmartCopPneumoniaScorer().check(SmartCopPneumoniaFactors())
print(findings[0].band)
```

## Safety

RESEARCH USE ONLY. Never modifies medications. See `SAFETY.md` #237.
