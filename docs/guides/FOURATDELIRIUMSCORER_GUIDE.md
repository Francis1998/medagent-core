# FourAtDeliriumScorer Guide

![FourAtDeliriumScorer](../../assets/four_at_delirium_scorer_demo.gif)

Research-only advisory scorer.
Gap vs MDCalc / 4AT rapid delirium screen. Distinct from `CamIcuDeliriumScorer` / `CiwaArWithdrawalScorer`.

Optional narrative via **GPT-6.2 Astra / Claude Opus 5.5 / Gemini 4 Carbon / Kimi K3.1 Pro**.

## Usage

```python
from medagent.safety.four_at_delirium_scorer import FourAtDeliriumFactors, FourAtDeliriumScorer

findings = FourAtDeliriumScorer().check(FourAtDeliriumFactors())
assert findings[0].rationale
```

## Safety

RESEARCH USE ONLY. Never modifies medications. No network I/O.
