"""The number in front of a dose unit, shared by the output validator and the rubric grader.

Kept apart from :mod:`medagent.llm`, whose import loads the configuration.
"""

from __future__ import annotations

# A dose amount in any common notation: an integer, a number whose groups are
# separated by ".", "," or the typographic "·" (0.5, 0,5, 2·5, 1,000), or a naked
# leading decimal point (.5). Separators are locale-agnostic because LLM output and
# echoed EHR text use all of them, and a decimal dose is as much a directive as 5 mg.
DOSE_AMOUNT = r"(?:\d+(?:[.,·]\d+)*|\.\d+)"
