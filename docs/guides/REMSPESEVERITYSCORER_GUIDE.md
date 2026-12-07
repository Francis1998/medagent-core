# RemsPeSeverityScorer Guide

![RemsPeSeverityScorer](../../assets/rems_pe_severity_demo.gif)

Research-only advisory scorer. Gap vs MDCalc / ESC REMs PE severity screen. Distinct from `PesiPeSeverityScorer` / `WellsPeProbabilityScorer`.

Optional narrative via **GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro**.

## Usage

```python
from medagent.safety.rems_pe_severity_scorer import (
    RemsPeSeverityFactors,
    RemsPeSeverityScorer,
)

findings = RemsPeSeverityScorer().check(RemsPeSeverityFactors())
print(findings[0].band)
```

## Safety

RESEARCH USE ONLY. Never modifies medications. See `SAFETY.md` #236.
