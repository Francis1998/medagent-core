"""Drug interaction check behind ``/drug-interactions`` and ``/analyze``.

Safety invariant: a :class:`~medagent.models.DrugInteractionWarning` needs at least two
independent sources, and a medication pair that could not be checked is reported as
unchecked, never as free of interactions.

No pair can be checked at present. The two sources were NLM's RxNav interaction API and
OpenFDA label text. NLM discontinued its API on 2024-01-02
(https://lhncbc.nlm.nih.gov/RxNav/information/FAQs.html), and OpenFDA alone can neither
confirm an interaction nor rule one out, so neither service is called.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import combinations

from medagent.logging_config import get_logger
from medagent.models import DrugInteractionWarning, Medication, UncheckedDrugPair

logger = get_logger(__name__)


class InteractionCheckIncompleteError(Exception):
    """At least one medication pair could not be checked.

    The message holds counts only, never a medication name, so it is safe to log and
    to return to a client.

    Args:
        warnings: Warnings for the pairs that were checked.
        unchecked_pairs: The other pairs.
        total_pairs: Number of different pairs in the medication list.
    """

    def __init__(
        self,
        *,
        warnings: Sequence[DrugInteractionWarning],
        unchecked_pairs: Sequence[UncheckedDrugPair],
        total_pairs: int,
    ) -> None:
        super().__init__(
            f"{len(unchecked_pairs)} of {total_pairs} medication pairs could not be checked "
            "(no interaction source is available)"
        )
        self.warnings = list(warnings)
        self.unchecked_pairs = list(unchecked_pairs)


# Placeholders that stand for a medication nobody named, so two of them may differ.
_UNNAMED = frozenset({"", "unknown"})


def distinct_medications(medications: Sequence[Medication]) -> list[Medication]:
    """Return the medications without certain repeats, in list order.

    Names must agree, apart from case and spacing. Entries with different RxNorm codes
    are always different medications, and unnamed entries are the same only when both
    carry the same code.
    """
    distinct: list[Medication] = []
    codes_by_name: dict[str, set[str]] = {}
    for medication in medications:
        name = " ".join(medication.name.split()).casefold()
        code = (medication.rxnorm_code or "").strip()
        codes = codes_by_name.setdefault(name, set())
        if name in _UNNAMED:
            repeated = bool(code) and code in codes
        else:
            # A missing code agrees with any code, but must not join two different ones.
            repeated = code in codes or codes == {""} or (bool(codes) and not code)
        if not repeated:
            distinct.append(medication)
        codes.add(code)
    return distinct


def medication_pairs(medications: Sequence[Medication]) -> list[UncheckedDrugPair]:
    """Return every pair of different medications once, in list order."""
    return [
        UncheckedDrugPair(drug_a=a.name, drug_b=b.name)
        for a, b in combinations(distinct_medications(medications), 2)
    ]


class DrugInteractionClient:
    """Checks a medication list for drug-drug interactions."""

    async def check_interactions(
        self, medications: list[Medication]
    ) -> list[DrugInteractionWarning]:
        """Check all pairwise drug interactions for a medication list.

        Args:
            medications: List of patient medications.

        Returns:
            An empty list when the list holds no two different medications.

        Raises:
            InteractionCheckIncompleteError: For every other list, because no source is
                available. It carries the unchecked pairs.
        """
        pairs = medication_pairs(medications)
        if not pairs:
            return []
        logger.warning("interaction_check_incomplete", unchecked_pairs=len(pairs))
        raise InteractionCheckIncompleteError(
            warnings=[], unchecked_pairs=pairs, total_pairs=len(pairs)
        )
