"""SAFETY.md keeps one copy of each section, in order.

Merges once left eleven copies of sections 4 to 8 and put 116 checker entries under
"Reporting Safety Concerns", so a reader could not tell which copy was current.
"""

from __future__ import annotations

import re
from pathlib import Path

SAFETY = Path(__file__).resolve().parents[2] / "SAFETY.md"


def _headings() -> list[str]:
    """Return level 2 and 3 headings in file order, ignoring fenced code."""
    text = re.sub(r"^```.*?^```", "", SAFETY.read_text(encoding="utf-8"), flags=re.M | re.S)
    return re.findall(r"^#{2,3} .+$", text, flags=re.M)


def test_sections_are_numbered_once_and_in_order() -> None:
    """Each numbered section appears exactly once."""
    numbers = [int(n) for n in re.findall(r"^## (\d+)\.", "\n".join(_headings()), flags=re.M)]

    assert numbers == list(range(1, len(numbers) + 1))


def test_subsections_belong_to_their_section_without_gaps() -> None:
    """``### 3.44`` sits under ``## 3.`` and directly follows ``### 3.43``."""
    section = 0
    previous = 0
    misplaced = []
    for heading in _headings():
        if match := re.match(r"## (\d+)\.", heading):
            section, previous = int(match[1]), 0
        elif match := re.match(r"### (\d+)\.(\d+)\b", heading):
            if int(match[1]) != section or int(match[2]) != previous + 1:
                misplaced.append(heading)
            previous = int(match[2])

    assert misplaced == []
