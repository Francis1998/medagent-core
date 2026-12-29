"""JSON numbers that remember how they were written.

``json.loads`` turns ``1.29999999999999999`` into the binary float that prints as ``1.3``,
which can move a value onto a threshold. Passing :class:`RecordedFloat` as ``parse_float``
keeps the written text beside the float. Everything else sees an ordinary float: it
compares, prints and serialises as one.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


class RecordedFloat(float):
    """A float with the JSON text it was read from in ``literal``."""

    __slots__ = ("literal",)
    literal: str

    def __new__(cls, literal: str) -> RecordedFloat:
        number = super().__new__(cls, literal)
        number.literal = literal
        return number


def is_exact(raw: Any, number: Decimal) -> bool:
    """False when ``raw`` was written with digits that ``number`` lost."""
    literal = getattr(raw, "literal", None)
    if literal is None:
        return True
    try:
        return Decimal(literal) == number
    except InvalidOperation:
        return False
