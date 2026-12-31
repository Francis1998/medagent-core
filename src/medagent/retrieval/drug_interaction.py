"""Drug interaction check behind ``/drug-interactions`` and ``/analyze``.

The only source is ``medagent_rules``: the offline interaction rules that the MCP tools
and CDS Hooks run. No second source is connected. NLM discontinued its RxNav interaction
API on 2024-01-02 (https://lhncbc.nlm.nih.gov/RxNav/information/FAQs.html), so every
warning has ``validated=False``.

Safety invariant: a pair without a warning is reported as unchecked, never as free of
interactions. A rule that does not match only means that no rule covers the pair.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Any

from medagent.logging_config import get_logger, quiet_logging
from medagent.mcp.tools import _clean_text, run_interaction_rules
from medagent.models import (
    OFFLINE_RULES_SOURCE,
    DrugInteractionWarning,
    InteractionRuleFinding,
    Medication,
    Severity,
    UncheckedDrugPair,
)

logger = get_logger(__name__)


# Rules that need three medications; all others report at most two.
THREE_DRUG_RULES = frozenset({"triple_whammy"})
# The same limit as the MCP tools. Pairs grow with the square of the list.
MAX_MEDICATIONS = 100
MAX_NAME_LENGTH = 500


class InteractionCheckIncompleteError(Exception):
    """At least one medication pair could not be checked.

    The message holds counts only, never a medication name, so it is safe to log and
    to return to a client.

    Args:
        warnings: Warnings for the combinations that a rule reported.
        unchecked_pairs: Pairs without a warning of their own.
        total_pairs: Number of different pairs in the medication list.
        reason: Why they could not be checked, without any medication name.
    """

    def __init__(
        self,
        *,
        warnings: Sequence[DrugInteractionWarning],
        unchecked_pairs: Sequence[UncheckedDrugPair],
        total_pairs: int,
        reason: str = "no offline rule matches them, which does not rule out an interaction",
    ) -> None:
        super().__init__(
            f"{len(unchecked_pairs)} of {total_pairs} medication pairs could not be checked "
            f"({reason})"
        )
        self.warnings = list(warnings)
        self.unchecked_pairs = list(unchecked_pairs)


class TooManyMedicationsError(InteractionCheckIncompleteError):
    """The list is too long to check, so no pair was checked and none is named."""

    def __init__(self) -> None:
        super().__init__(warnings=[], unchecked_pairs=[], total_pairs=0)

    def __str__(self) -> str:
        return f"no pair was checked, because the list has over {MAX_MEDICATIONS} medications"


# Placeholders that stand for a medication nobody named, so two of them may differ.
_UNNAMED = frozenset({"", "unknown"})


@dataclass(frozen=True)
class _Entry:
    """One different medication: the text the rules read, and the name that is reported."""

    text: str
    name: str


def _entries(medications: Sequence[Medication]) -> list[_Entry]:
    """Return the medications without certain repeats, in list order.

    Rules read de-identified text with single spaces. The submitted name is reported
    unless de-identification changed it. A name over MAX_NAME_LENGTH is not read at all
    and counts as an unnamed medication.

    Repeats agree in submitted name, apart from case and spacing. Entries with different RxNorm
    codes are always different medications, and unnamed entries are the same only when
    both carry the same code.
    """
    entries: list[_Entry] = []
    codes_by_name: dict[str, set[str]] = {}
    for medication in medications:
        readable = len(medication.name) <= MAX_NAME_LENGTH
        submitted = " ".join(medication.name.split()) if readable else ""
        # Line breaks matter to the sanitiser, so spacing is normalised after it.
        text = " ".join(_clean_text(medication.name).split()) if readable else ""
        code = (medication.rxnorm_code or "").strip()
        # Two names can look alike once cleaned, so the submitted ones are compared.
        codes = codes_by_name.setdefault(submitted.casefold(), set())
        if submitted.casefold() in _UNNAMED:
            repeated = bool(code) and code in codes
        else:
            # A missing code agrees with any code, but must not join two different ones.
            repeated = code in codes or codes == {""} or (bool(codes) and not code)
        if not repeated:
            name = medication.name if text == submitted else text
            entries.append(_Entry(text, name if readable else "[name too long]"))
        codes.add(code)
    return entries


def medication_pairs(medications: Sequence[Medication]) -> list[UncheckedDrugPair]:
    """Return every pair of different medications once, in list order."""
    return [
        UncheckedDrugPair(drug_a=a.name, drug_b=b.name)
        for a, b in combinations(_entries(medications), 2)
    ]


def _warning(
    entries: Sequence[_Entry], findings: Sequence[dict[str, Any]]
) -> DrugInteractionWarning:
    """Build the warning about ``entries`` from its rule findings, most severe first."""
    names = [entry.name for entry in entries]
    shown = {entry.text: entry.name for entry in entries}
    records = [
        InteractionRuleFinding.model_validate(
            {**finding, "medications": [shown[text] for text in finding["medications"]]}
        )
        for finding in findings
    ]
    top = records[0]
    others = names[1] if len(names) == 2 else f"{' and '.join(names[1:])} (two medications)"
    return DrugInteractionWarning(
        medications=names,
        drug_a=names[0],
        drug_b=others,
        severity=top.severity,
        mechanism=top.details.get("mechanism", top.rationale),
        clinical_consequence=top.details.get(
            "clinical_consequence", "Review required; see the rule's rationale"
        ),
        sources=[OFFLINE_RULES_SOURCE],
        rule_findings=records,
    )


def _findings_about(group: Sequence[_Entry], check_ids: frozenset[str]) -> list[dict[str, Any]]:
    """Return the rule findings that name every medication of ``group``, and no fewer."""
    texts = {entry.text for entry in group}
    # Two entries with one name and different codes look the same to every rule, and a
    # rule about a single drug can name an unnamed entry as its partner.
    if "" in texts or len({text.casefold() for text in texts}) < len(group) or not check_ids:
        return []
    findings = run_interaction_rules([Medication(name=entry.text) for entry in group], check_ids)
    return [finding for finding in findings if set(finding["medications"]) == texts]


def _ingredients(finding: dict[str, Any]) -> frozenset[str]:
    """Return the ingredients a rule matched."""
    return frozenset(v for key, v in finding["details"].items() if key.endswith("_agent"))


def check_medications(
    medications: Sequence[Medication],
) -> tuple[list[DrugInteractionWarning], InteractionCheckIncompleteError | None]:
    """Run the offline rules on every pair of different medications.

    Each pair is evaluated on its own, because a rule that sees the whole list reports
    one ingredient pair once, whichever of several entries it came from. The same goes
    for the rules about three medications, which do not cover the pairs within a group.
    A finding about a single medication is not an interaction and is left out.

    Returns:
        The warnings, most severe first, and what was left unchecked (``None`` if
        nothing). A pair is unchecked when no rule reports it.
    """
    entries = _entries(medications)
    if len(entries) > MAX_MEDICATIONS:
        return [], TooManyMedicationsError()

    # A rule that is silent on the whole list is silent on each part of it.
    with quiet_logging():
        on_list = run_interaction_rules([Medication(name=entry.text) for entry in entries])
        active = frozenset(finding["check_id"] for finding in on_list)
        found: list[tuple[tuple[_Entry, ...], list[dict[str, Any]]]] = [
            (pair, _findings_about(pair, active)) for pair in combinations(entries, 2)
        ]
        total_pairs = len(found)
        if three_drug_rules := active & THREE_DRUG_RULES:
            # Two medications can be enough when one is a combination product. A third
            # one that adds no new ingredient would only repeat that finding.
            by_pair = {
                pair: {_ingredients(f) for f in findings if f["check_id"] in THREE_DRUG_RULES}
                for pair, findings in found
                if findings
            }
            for group in combinations(entries, 3):
                findings = _findings_about(group, three_drug_rules)
                if findings:
                    # Both combinations() calls keep list order, so the keys agree.
                    known = set().union(*(by_pair.get(p, ()) for p in combinations(group, 2)))
                    findings = [f for f in findings if _ingredients(f) not in known]
                found.append((group, findings))

    warnings = [_warning(group, findings) for group, findings in found if findings]
    unchecked = [
        UncheckedDrugPair(drug_a=group[0].name, drug_b=group[1].name)
        for group, findings in found
        if len(group) == 2 and not findings
    ]
    order = list(Severity)
    warnings.sort(key=lambda warning: order.index(warning.severity))
    if not unchecked:
        return warnings, None
    return warnings, InteractionCheckIncompleteError(
        warnings=warnings, unchecked_pairs=unchecked, total_pairs=total_pairs
    )


def unchecked_error(medications: Sequence[Medication]) -> InteractionCheckIncompleteError | None:
    """Report every pair as unchecked, for a caller whose check failed altogether."""
    if len(medications) > MAX_MEDICATIONS:
        return TooManyMedicationsError()
    pairs = medication_pairs(medications)
    if not pairs:
        return None
    return InteractionCheckIncompleteError(
        warnings=[],
        unchecked_pairs=pairs,
        total_pairs=len(pairs),
        reason="the check failed or took too long",
    )


class DrugInteractionClient:
    """Checks a medication list for drug-drug interactions."""

    async def check_interactions(
        self, medications: list[Medication]
    ) -> list[DrugInteractionWarning]:
        """Check all pairwise drug interactions for a medication list.

        Args:
            medications: List of patient medications.

        Returns:
            Warnings, when every pair has one. The list is empty only when it holds no
            two different medications.

        Raises:
            InteractionCheckIncompleteError: When any pair has no warning. It carries
                the warnings and the unchecked pairs.
        """
        # Up to about two seconds of computing for a dense list of MAX_MEDICATIONS.
        warnings, incomplete = await asyncio.to_thread(check_medications, medications)
        logger.info(
            "drug_interactions_found",
            count=len(warnings),
            unchecked_pairs=len(incomplete.unchecked_pairs) if incomplete else 0,
            complete=incomplete is None,
        )
        if incomplete is not None:
            raise incomplete
        return warnings
