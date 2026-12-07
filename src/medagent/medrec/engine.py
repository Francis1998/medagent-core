"""Reconcile a medication history with orders: discrepancies, decisions and a safety screen.

:func:`reconcile_request` validates the arguments (the MCP tool
``reconcile_medications`` and ``POST /medication-reconciliation`` share it),
normalises both lists, pairs entries by ingredient and classifies every
discrepancy. Each discrepancy has a stable id, a type, the entries involved, a
plain-language explanation and a severity hint, and stays ``unresolved`` until
a clinician records ``intentional`` (with a reason), ``unintentional`` (with an
action: resume, adjust or stop) or ``needs_clarification``. The reconciliation
is ``incomplete`` until every discrepancy is intentional or unintentional;
nothing is decided automatically. The proposed reconciled list is screened with
the MCP ``screen_medications`` tool. RESEARCH USE ONLY.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from medagent.logging_config import get_logger
from medagent.mcp.schema import validate
from medagent.mcp.tools import TOOLS_BY_NAME, ToolInputError, _clean_text, _enforce_scope
from medagent.medrec import vocabulary as vocab
from medagent.medrec.fhir import read_bundle
from medagent.medrec.normalise import HISTORY, ORDERS, Dose, Frequency, MedEntry, normalise_entry
from medagent.medrec.schema import (
    DISCREPANCY_STATUSES,
    DISCREPANCY_TYPES,
    DOSE_CHANGE,
    FORMULATION_CHANGE,
    FREQUENCY_CHANGE,
    INTENTIONAL,
    NEEDS_CLARIFICATION,
    NEW_MEDICATION,
    OMISSION,
    PATIENT_CONTEXT_SCHEMA,
    RECONCILE_INPUT_SCHEMA,
    ROUTE_CHANGE,
    THERAPEUTIC_DUPLICATION,
    THERAPEUTIC_SUBSTITUTION,
    UNINTENTIONAL,
    UNRESOLVED,
    UNVERIFIABLE,
)
from medagent.models import Severity
from medagent.safety.disclaimer import MANDATORY_DISCLAIMER
from medagent.safety.pii_hasher import hash_pii

logger = get_logger(__name__)

MAX_REPORTED_PROBLEMS = 20

COVERAGE_NOTE = (
    "Research reconciliation aid only: discrepancies come from deterministic name, unit and "
    "frequency matching against curated vocabularies and the repository's class data, so the "
    "absence of a discrepancy is NOT evidence that the lists agree. Every discrepancy needs a "
    "clinician decision; nothing is resolved automatically, and the proposed list is not an "
    "order set. Verify the history with the patient or caregiver and a second source."
)

_RANK = {
    Severity.UNKNOWN: 0,
    Severity.LOW: 1,
    Severity.MODERATE: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}
_BASE_SEVERITY = {
    OMISSION: Severity.MODERATE,
    NEW_MEDICATION: Severity.MODERATE,
    DOSE_CHANGE: Severity.MODERATE,
    FREQUENCY_CHANGE: Severity.LOW,
    ROUTE_CHANGE: Severity.MODERATE,
    FORMULATION_CHANGE: Severity.LOW,
    THERAPEUTIC_SUBSTITUTION: Severity.LOW,
    UNVERIFIABLE: Severity.LOW,
}
_TENFOLD = Decimal(10)


class MedRecInputError(ValueError):
    """Invalid reconciliation arguments; the message never contains caller values."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Decision:
    """A clinician's decision on one discrepancy (reason is de-identified)."""

    decision: str
    reason: str | None
    action: str | None
    clinician_ref_hash: str | None

    def as_dict(self) -> dict[str, Any]:
        """JSON form."""
        return {
            "decision": self.decision,
            "reason": self.reason,
            "action": self.action,
            "clinician_ref_hash": self.clinician_ref_hash,
        }


@dataclass
class Discrepancy:
    """One difference between the history and the orders that needs a decision."""

    type: str
    severity: Severity
    entries: tuple[MedEntry, ...]
    ingredient: str
    explanation: str
    details: dict[str, Any] = field(default_factory=dict)
    id: str = ""
    decision: Decision | None = None

    @property
    def status(self) -> str:
        """``unresolved`` or the recorded decision."""
        return self.decision.decision if self.decision else UNRESOLVED

    def as_dict(self) -> dict[str, Any]:
        """JSON form (``DISCREPANCY_OUTPUT_SCHEMA``)."""
        return {
            "id": self.id,
            "type": self.type,
            "severity_hint": self.severity.value,
            "status": self.status,
            "entries": [entry.entry_id for entry in self.entries],
            "ingredient": self.ingredient,
            "explanation": self.explanation,
            "details": self.details,
            "decision": self.decision.as_dict() if self.decision else None,
        }


def _severity(base: Severity, entries: Sequence[MedEntry]) -> Severity:
    """Raise the hint to at least HIGH when a high-alert medication is involved."""
    if any(entry.high_alert for entry in entries) and _RANK[base] < _RANK[Severity.HIGH]:
        return Severity.HIGH
    return base


def _ids(entries: Sequence[MedEntry]) -> str:
    return ", ".join(entry.entry_id for entry in entries)


def _signature(entry: MedEntry) -> tuple[Any, ...]:
    dose = entry.dose.amount.key if entry.dose else None
    frequency = entry.frequency
    rate = (frequency.per_day or frequency.label, frequency.timing) if frequency else None
    return (entry.salt, entry.release, entry.form, dose, entry.route, rate, entry.prn, entry.status)


def _pair(
    history: list[MedEntry], orders: list[MedEntry]
) -> tuple[list[tuple[MedEntry, MedEntry]], list[MedEntry], list[MedEntry]]:
    """Pair entries of one ingredient: identical entries first, then a single leftover each."""
    pairs: list[tuple[MedEntry, MedEntry]] = []
    history_left, orders_left = list(history), list(orders)
    for entry in list(history_left):
        twin = next((o for o in orders_left if _signature(o) == _signature(entry)), None)
        if twin is not None:
            pairs.append((entry, twin))
            history_left.remove(entry)
            orders_left.remove(twin)
    if len(history_left) == 1 and len(orders_left) == 1:
        pairs.append((history_left.pop(), orders_left.pop()))
    return pairs, history_left, orders_left


def _frequency_text(entry: MedEntry) -> str:
    if entry.frequency is None:
        return "PRN" if entry.prn else "not stated"
    text = entry.frequency.label
    if entry.frequency.timing:
        text += f" ({entry.frequency.timing})"
    return f"{text}, PRN" if entry.prn else text


def _dose_discrepancy(
    history: MedEntry, order: MedEntry, doses: tuple[Dose, Dose]
) -> Discrepancy | None:
    before, after = doses[0].amount, doses[1].amount
    if before.key == after.key:
        return None
    comparable = (
        before.dimension == after.dimension
        and before.unit == after.unit
        and before.per_unit == after.per_unit
        and before.per_value == after.per_value
    )
    if not comparable:
        return Discrepancy(
            UNVERIFIABLE,
            _severity(Severity.LOW, (history, order)),
            (history, order),
            history.ingredient,
            f"The dose of {history.ingredient} cannot be compared: {before.text} in the history "
            f"({history.entry_id}) and {after.text} in the orders ({order.entry_id}) use "
            "different units; confirm the strength of each unit.",
            {"attributes": ["dose"], "history": before.text, "orders": after.text},
        )
    details: dict[str, Any] = {"history": before.text, "orders": after.text}
    severity = Severity.MODERATE
    text = (
        f"The dose of {history.ingredient} changes from {before.text} in the history "
        f"({history.entry_id}) to {after.text} in the orders ({order.entry_id})"
    )
    if len(before.values) == 1 and len(after.values) == 1 and before.values[0] > 0:
        ratio = after.values[0] / before.values[0]
        details["ratio"] = float(round(ratio, 4))
        text += f" ({float(round(ratio, 2)):g}x)"
        if ratio >= _TENFOLD or ratio * _TENFOLD <= 1:
            severity = Severity.CRITICAL
            text += "; a tenfold or larger difference can be a decimal or unit error"
    daily = history.daily_amount(), order.daily_amount()
    if daily[0] and daily[1]:
        details["daily_history"], details["daily_orders"] = daily[0].text, daily[1].text
        same = daily[0].key == daily[1].key
        text += (
            f"; the daily amount is unchanged at {daily[1].text}/day"
            if same
            else f"; the daily amount changes from {daily[0].text}/day to {daily[1].text}/day"
        )
    bases = sorted({doses[0].basis, doses[1].basis})
    if "strength" in bases:
        text += " (a dose read from the written strength assumes one unit per dose)"
    details["basis"] = bases
    return Discrepancy(
        DOSE_CHANGE,
        _severity(severity, (history, order)),
        (history, order),
        history.ingredient,
        text + ".",
        details,
    )


def _frequency_discrepancy(
    history: MedEntry, order: MedEntry, before: Frequency, after: Frequency
) -> Discrepancy | None:
    changes: list[str] = []
    if before.per_day is not None and after.per_day is not None:
        if before.per_day != after.per_day:
            changes.append("rate")
    elif before.per_day != after.per_day or before.label != after.label:
        changes.append("rate")
    if history.prn != order.prn:
        changes.append("prn")
    if before.timing and after.timing and before.timing != after.timing:
        changes.append("time_of_day")
    if not changes:
        return None
    text = (
        f"The frequency of {history.ingredient} changes from {_frequency_text(history)} in the "
        f"history ({history.entry_id}) to {_frequency_text(order)} in the orders "
        f"({order.entry_id})."
    )
    return Discrepancy(
        FREQUENCY_CHANGE,
        _severity(Severity.LOW, (history, order)),
        (history, order),
        history.ingredient,
        text,
        {"history": _frequency_text(history), "orders": _frequency_text(order), "changes": changes},
    )


def _formulation_discrepancy(history: MedEntry, order: MedEntry) -> Discrepancy | None:
    changes: list[dict[str, str]] = []
    for attribute in ("salt", "release", "form"):
        before, after = getattr(history, attribute), getattr(order, attribute)
        if before == after or (attribute != "release" and (before is None or after is None)):
            continue
        changes.append(
            {
                "attribute": attribute,
                "history": before or "not stated",
                "orders": after or "not stated",
            }
        )
    if not changes:
        return None
    described = "; ".join(f"{c['attribute']} {c['history']} -> {c['orders']}" for c in changes)
    return Discrepancy(
        FORMULATION_CHANGE,
        _severity(Severity.LOW, (history, order)),
        (history, order),
        history.ingredient,
        f"The formulation of {history.ingredient} differs between the history "
        f"({history.entry_id}) and the orders ({order.entry_id}): {described}. Extended- and "
        "immediate-release products are not interchangeable dose for dose.",
        {"changes": changes},
    )


def _compare(history: MedEntry, order: MedEntry) -> tuple[list[Discrepancy], list[str]]:
    """Compare a matched pair; return its discrepancies and the attributes that changed."""
    found: list[Discrepancy] = []
    pair = (history, order)
    if order.status == "on-hold" and history.status != "on-hold":
        found.append(
            Discrepancy(
                OMISSION,
                _severity(Severity.MODERATE, pair),
                pair,
                history.ingredient,
                f"{history.ingredient} ({history.entry_id}) is ordered but on hold "
                f"({order.entry_id}): the patient will not receive it while the hold lasts.",
                {"reason": "held"},
            )
        )
    elif history.status == "on-hold" and order.status != "on-hold":
        found.append(
            Discrepancy(
                NEW_MEDICATION,
                _severity(Severity.MODERATE, pair),
                pair,
                history.ingredient,
                f"{history.ingredient} was on hold before this transition ({history.entry_id}) "
                f"but is actively ordered ({order.entry_id}): confirm that restarting it is "
                "intended.",
                {"reason": "restarted"},
            )
        )
    unverified: list[str] = []
    attributes: list[str] = []
    for attribute in ("dose", "frequency", "route"):
        for entry in pair:
            if attribute in entry.unreadable:
                unverified.append(f"the {attribute} of {entry.entry_id} could not be read")
                attributes.append(attribute)
    unread = set(attributes)
    if "dose" not in unread and history.dose and order.dose:
        change = _dose_discrepancy(history, order, (history.dose, order.dose))
        if change is not None:
            found.append(change)
    elif "dose" not in unread and (history.dose or order.dose):
        side = "history" if history.dose else "orders"
        unverified.append(f"the dose is recorded only in the {side}")
        attributes.append("dose")
    if "frequency" in unread:
        pass  # already unverifiable: neither the rate nor PRN can be compared
    elif history.frequency and order.frequency:
        change = _frequency_discrepancy(history, order, history.frequency, order.frequency)
        if change is not None:
            found.append(change)
    elif history.frequency or order.frequency:
        side = "history" if history.frequency else "orders"
        unverified.append(f"the frequency is recorded only in the {side}")
        attributes.append("frequency")
    elif history.prn != order.prn:
        found.append(
            Discrepancy(
                FREQUENCY_CHANGE,
                _severity(Severity.LOW, pair),
                pair,
                history.ingredient,
                f"{history.ingredient} is {'PRN' if history.prn else 'scheduled'} in the history "
                f"({history.entry_id}) but {'PRN' if order.prn else 'scheduled'} in the orders "
                f"({order.entry_id}).",
                {
                    "history": _frequency_text(history),
                    "orders": _frequency_text(order),
                    "changes": ["prn"],
                },
            )
        )
    if "route" not in unread and history.route and order.route and history.route != order.route:
        found.append(
            Discrepancy(
                ROUTE_CHANGE,
                _severity(Severity.MODERATE, pair),
                pair,
                history.ingredient,
                f"The route of {history.ingredient} changes from {history.route} in the history "
                f"({history.entry_id}) to {order.route} in the orders ({order.entry_id}).",
                {"history": history.route, "orders": order.route},
            )
        )
    formulation = _formulation_discrepancy(history, order)
    if formulation is not None:
        found.append(formulation)
    if unverified:
        found.append(
            Discrepancy(
                UNVERIFIABLE,
                _severity(Severity.LOW, pair),
                pair,
                history.ingredient,
                f"{history.ingredient} ({history.entry_id} -> {order.entry_id}) cannot be fully "
                f"compared: {'; '.join(unverified)}. A change cannot be ruled out.",
                {"attributes": list(dict.fromkeys(attributes)), "reasons": unverified},
            )
        )
    changes = sorted({d.type.removesuffix("_change") for d in found})
    return found, changes


def _duplications(entries: list[MedEntry], list_name: str) -> list[Discrepancy]:
    """Same ingredient in two or more entries of one list; same class among the orders."""
    found: list[Discrepancy] = []
    by_ingredient: dict[str, list[MedEntry]] = defaultdict(list)
    for entry in entries:
        for ingredient in entry.ingredients:
            by_ingredient[ingredient].append(entry)
    groups: dict[tuple[str, ...], list[str]] = {}
    for ingredient, members in sorted(by_ingredient.items()):
        if len(members) > 1:
            groups.setdefault(tuple(m.entry_id for m in members), []).append(ingredient)
    lookup = {entry.entry_id: entry for entry in entries}
    for ids, shared in groups.items():
        members = [lookup[entry_id] for entry_id in ids]
        label = " / ".join(shared)
        if list_name == ORDERS:
            severity = _severity(Severity.HIGH, members)
            consequence = "the patient could receive it more than once"
        else:
            severity = _severity(Severity.MODERATE, members)
            consequence = "confirm which regimen the patient actually takes"
        found.append(
            Discrepancy(
                THERAPEUTIC_DUPLICATION,
                severity,
                tuple(members),
                label,
                f"{label} appears in {len(members)} "
                f"{'order' if list_name == ORDERS else 'history'} entries ({_ids(members)}): "
                f"{consequence}.",
                {"list": list_name, "basis": "ingredient", "shared": shared},
            )
        )
    if list_name != ORDERS:
        return found
    for name, (_, severity, members_set) in sorted(vocab.THERAPEUTIC_CLASSES.items()):
        agents: dict[str, list[MedEntry]] = defaultdict(list)
        for entry in entries:
            for agent in sorted(entry.tokens & members_set):
                agents[agent].append(entry)
        involved = sorted(
            {e.entry_id: e for group in agents.values() for e in group}.values(),
            key=lambda e: int(e.entry_id[1:]),
        )
        if len(agents) > 1 and len(involved) > 1:
            label = ", ".join(sorted(agents))
            found.append(
                Discrepancy(
                    THERAPEUTIC_DUPLICATION,
                    _severity(severity, involved),
                    tuple(involved),
                    label,
                    f"The orders ({_ids(involved)}) contain {len(agents)} different "
                    f"{name.replace('_', ' ')} ({label}): duplicate therapy within one class.",
                    {"list": ORDERS, "basis": "class", "class": name, "shared": sorted(agents)},
                )
            )
    return found


def detect(
    history: list[MedEntry], orders: list[MedEntry], *, context: str = ""
) -> tuple[list[Discrepancy], list[dict[str, Any]]]:
    """Classify every discrepancy between two normalised lists.

    Args:
        history: Normalised history entries.
        orders: Normalised order entries.
        context: Transition and patient identity (hashes) bound into every id, so a
            decision recorded for one patient or transition never matches another.

    Returns:
        (discrepancies in a stable order, matched pairs with their changed attributes).
    """
    found: list[Discrepancy] = []
    for entry in [*history, *orders]:
        if not entry.named:
            side = "history" if entry.list_name == HISTORY else "orders"
            found.append(
                Discrepancy(
                    UNVERIFIABLE,
                    Severity.MODERATE,
                    (entry,),
                    entry.ingredient,
                    f"The {side} entry {entry.entry_id} has no readable medication name (for "
                    "example a code without a display): it cannot be compared and must be "
                    "reviewed by a person.",
                    {"attributes": ["name"], "reasons": ["no readable medication name"]},
                )
            )
    named_history = [e for e in history if e.named]
    named_orders = [e for e in orders if e.named]
    found += _duplications(named_history, HISTORY)
    found += _duplications(named_orders, ORDERS)

    matched: list[dict[str, Any]] = []
    history_left: list[MedEntry] = []
    orders_left: list[MedEntry] = []
    for key in sorted({e.ingredients for e in [*named_history, *named_orders]}):
        pairs, h_left, o_left = _pair(
            [e for e in named_history if e.ingredients == key],
            [e for e in named_orders if e.ingredients == key],
        )
        history_left += h_left
        orders_left += o_left
        for h_entry, o_entry in pairs:
            changes, attributes = _compare(h_entry, o_entry)
            found += changes
            matched.append(
                {
                    "history": h_entry.entry_id,
                    "orders": o_entry.entry_id,
                    "ingredient": h_entry.ingredient,
                    "changes": attributes,
                }
            )

    history_keys = {e.ingredients for e in named_history}
    order_keys = {e.ingredients for e in named_orders}
    substituted: set[str] = set()
    for name in sorted(vocab.THERAPEUTIC_CLASSES):
        omitted = [
            e
            for e in history_left
            if name in e.classes
            and e.ingredients not in order_keys
            and e.entry_id not in substituted
        ]
        added = [
            e
            for e in orders_left
            if name in e.classes
            and e.ingredients not in history_keys
            and e.entry_id not in substituted
        ]
        if len(omitted) == 1 and len(added) == 1:
            before, after = omitted[0], added[0]
            substituted.update({before.entry_id, after.entry_id})
            found.append(
                Discrepancy(
                    THERAPEUTIC_SUBSTITUTION,
                    _severity(Severity.LOW, (before, after)),
                    (before, after),
                    f"{before.ingredient} -> {after.ingredient}",
                    f"{before.ingredient} ({before.entry_id}) is not ordered while "
                    f"{after.ingredient} ({after.entry_id}), another "
                    f"{name.replace('_', ' ').rstrip('s')}, is new: this looks like a therapeutic "
                    "substitution (for example a formulary interchange); confirm it is intended "
                    "and that the dose is equivalent.",
                    {
                        "class": name,
                        "history_entry": before.entry_id,
                        "order_entry": after.entry_id,
                    },
                )
            )
    for entry in history_left:
        if entry.entry_id in substituted:
            continue
        found.append(
            Discrepancy(
                OMISSION,
                _severity(Severity.MODERATE, (entry,)),
                (entry,),
                entry.ingredient,
                f"{entry.ingredient} ({entry.entry_id}) is in the medication history but no "
                "order continues it: the patient would stop taking it at this transition.",
                {"reason": "not_ordered"},
            )
        )
    for entry in orders_left:
        if entry.entry_id in substituted:
            continue
        found.append(
            Discrepancy(
                NEW_MEDICATION,
                _severity(Severity.MODERATE, (entry,)),
                (entry,),
                entry.ingredient,
                f"{entry.ingredient} ({entry.entry_id}) is ordered but is not in the medication "
                "history: it is new at this transition.",
                {"reason": "not_in_history"},
            )
        )
    order = {name: rank for rank, name in enumerate(DISCREPANCY_TYPES)}
    found.sort(
        key=lambda d: (
            -_RANK[d.severity],
            order[d.type],
            [(e.list_name, int(e.entry_id[1:])) for e in d.entries],
        )
    )
    _assign_ids(found, context)
    return found, matched


def _fingerprint(entry: MedEntry) -> dict[str, Any]:
    data = entry.as_dict()
    data.pop("entry_id")
    return data


def _assign_ids(discrepancies: list[Discrepancy], context: str = "") -> None:
    """Give each discrepancy a stable id from its content and context, not list positions."""
    seen: Counter[str] = Counter()
    for discrepancy in discrepancies:
        base = json.dumps(
            {
                "type": discrepancy.type,
                "entries": sorted(
                    json.dumps(_fingerprint(e), sort_keys=True) for e in discrepancy.entries
                ),
                "details": discrepancy.details.get("basis"),
            },
            sort_keys=True,
        )
        seen[base] += 1
        discrepancy.id = "dsc-" + hash_pii(f"medrec|{context}|{base}|{seen[base]}")[:16]


def _kind(discrepancy: Discrepancy) -> str:
    """The action rules a discrepancy follows (its type, refined by reason or shape)."""
    if discrepancy.type in (OMISSION, NEW_MEDICATION):
        return f"{discrepancy.type}:{discrepancy.details.get('reason')}"
    if discrepancy.type == UNVERIFIABLE and len(discrepancy.entries) == 1:
        return "unverifiable:entry"
    return discrepancy.type


# Actions a clinician can record for an unintentional discrepancy, by kind.
ALLOWED_ACTIONS: dict[str, frozenset[str]] = {
    "omission:not_ordered": frozenset({"resume", "adjust"}),
    "omission:held": frozenset({"resume", "adjust"}),
    "new_medication:not_in_history": frozenset({"stop", "adjust"}),
    "new_medication:restarted": frozenset({"stop", "adjust"}),
    DOSE_CHANGE: frozenset({"resume", "adjust", "stop"}),
    FREQUENCY_CHANGE: frozenset({"resume", "adjust", "stop"}),
    ROUTE_CHANGE: frozenset({"resume", "adjust", "stop"}),
    FORMULATION_CHANGE: frozenset({"resume", "adjust", "stop"}),
    UNVERIFIABLE: frozenset({"resume", "adjust", "stop"}),
    "unverifiable:entry": frozenset({"adjust"}),
    # The engine cannot know which duplicate to remove: the orders must be edited.
    THERAPEUTIC_DUPLICATION: frozenset({"adjust"}),
    THERAPEUTIC_SUBSTITUTION: frozenset({"resume", "adjust", "stop"}),
}


def apply_decisions(
    discrepancies: list[Discrepancy],
    decisions: Sequence[Mapping[str, Any]],
    clean: Callable[[str], str],
) -> list[str]:
    """Attach clinician decisions by discrepancy id; return ids that match nothing.

    Raises:
        MedRecInputError: For a repeated id, an intentional decision without a
            reason, an unintentional one without an action, an action on any other
            decision, an action that does not fit the discrepancy, or conflicting
            actions for one medication entry.
    """
    by_id = {discrepancy.id: discrepancy for discrepancy in discrepancies}
    seen: set[str] = set()
    unmatched: list[str] = []
    for index, item in enumerate(decisions):
        where = f"decisions[{index}]"
        discrepancy_id = str(item["discrepancy_id"])
        if discrepancy_id in seen:
            raise MedRecInputError(
                "duplicate_decision", f"Invalid arguments: {where} repeats a discrepancy_id."
            )
        seen.add(discrepancy_id)
        decision = str(item["decision"])
        reason = item.get("reason")
        reason = clean(reason).strip() if isinstance(reason, str) else ""
        action = item.get("action")
        if decision == INTENTIONAL and not reason:
            raise MedRecInputError(
                "missing_reason",
                f"Invalid arguments: {where} is intentional and needs a documented reason.",
            )
        if decision == UNINTENTIONAL and action is None:
            raise MedRecInputError(
                "missing_action",
                f"Invalid arguments: {where} is unintentional and needs an action "
                "(resume, adjust or stop).",
            )
        if decision != UNINTENTIONAL and action is not None:
            raise MedRecInputError(
                "unexpected_action",
                f"Invalid arguments: {where} has an action, which is recorded only for "
                "unintentional discrepancies.",
            )
        target = by_id.get(discrepancy_id)
        if target is None:
            unmatched.append(discrepancy_id)
            continue
        allowed = ALLOWED_ACTIONS[_kind(target)]
        if action is not None and action not in allowed:
            raise MedRecInputError(
                "unsupported_action",
                f"Invalid arguments: {where}: {action} is not a valid action for a "
                f"{target.type} discrepancy (allowed: {', '.join(sorted(allowed))}).",
            )
        clinician = item.get("clinician_ref")
        target.decision = Decision(
            decision,
            reason or None,
            str(action) if action is not None else None,
            hash_pii(clinician) if isinstance(clinician, str) else None,
        )
    _reject_conflicting_actions(discrepancies)
    return unmatched


def _reject_conflicting_actions(discrepancies: list[Discrepancy]) -> None:
    """Reject stopping an entry while also resuming or adjusting it, or resuming and adjusting.

    A duplication's ``adjust`` (edit the orders) and lifting a hold are compatible
    with the other decisions on the same entry.
    """
    actions: dict[str, set[str]] = defaultdict(set)
    for discrepancy in discrepancies:
        decision = discrepancy.decision
        if decision is None or decision.action is None:
            continue
        lifts_hold = _kind(discrepancy) == "omission:held" and decision.action == "resume"
        if discrepancy.type == THERAPEUTIC_DUPLICATION or lifts_hold:
            continue
        for entry in discrepancy.entries:
            actions[entry.entry_id].add(decision.action)
    for entry_id, chosen in sorted(actions.items()):
        if ("stop" in chosen and len(chosen) > 1) or {"resume", "adjust"} <= chosen:
            raise MedRecInputError(
                "conflicting_actions",
                f"Invalid arguments: decisions give conflicting actions "
                f"({', '.join(sorted(chosen))}) for entry {entry_id}; choose one.",
            )


def proposed_list(
    history: list[MedEntry], orders: list[MedEntry], discrepancies: list[Discrepancy]
) -> list[dict[str, Any]]:
    """The medications that may be on the reconciled list, for the safety screen.

    Every order is included, unless an unintentional decision stops it or resumes
    the history regimen instead (then the history entry is screened in its
    place). An omitted history medication is included while its decision is open
    (it may be resumed) or after a decision to resume or adjust it. Orders marked
    for adjustment stay on the list with that basis.
    """
    excluded: set[str] = set()
    order_basis: dict[str, str] = {}
    included_history: dict[str, str] = {}
    for discrepancy in discrepancies:
        decision = discrepancy.decision
        open_decision = decision is None or decision.decision == NEEDS_CLARIFICATION
        action = decision.action if decision is not None else None
        kind = _kind(discrepancy)
        history_entry = next((e for e in discrepancy.entries if e.list_name == HISTORY), None)
        order_entry = next((e for e in discrepancy.entries if e.list_name == ORDERS), None)
        if kind == "omission:not_ordered" and history_entry is not None:
            if open_decision:
                included_history[history_entry.entry_id] = "history, omission awaiting a decision"
            elif action in ("resume", "adjust"):
                included_history[history_entry.entry_id] = "history, to be resumed"
            continue
        if order_entry is None or action is None:
            continue
        if action == "stop":
            excluded.add(order_entry.entry_id)
        elif action == "adjust":
            order_basis[order_entry.entry_id] = "order, to be adjusted"
        elif kind == "omission:held":
            order_basis[order_entry.entry_id] = "order, hold to be lifted"
        elif history_entry is not None:
            excluded.add(order_entry.entry_id)
            included_history[history_entry.entry_id] = (
                "history, resumed instead of its substitute"
                if discrepancy.type == THERAPEUTIC_SUBSTITUTION
                else "history, resumed instead of the order"
            )
    result = [
        {
            "entry_id": entry.entry_id,
            "ingredient": entry.ingredient,
            "basis": order_basis.get(
                entry.entry_id, "order on hold" if entry.status == "on-hold" else "order"
            ),
        }
        for entry in orders
        if entry.entry_id not in excluded
    ]
    result += [
        {
            "entry_id": entry.entry_id,
            "ingredient": entry.ingredient,
            "basis": included_history[entry.entry_id],
        }
        for entry in history
        if entry.entry_id in included_history
    ]
    return result


def pending_substitutions(discrepancies: list[Discrepancy]) -> list[tuple[MedEntry, MedEntry]]:
    """(history, order) pairs of substitutions whose decision is still open."""
    return [
        (d.entries[0], d.entries[1])
        for d in discrepancies
        if d.type == THERAPEUTIC_SUBSTITUTION
        and (d.decision is None or d.decision.decision == NEEDS_CLARIFICATION)
    ]


def _screen_item(entry: MedEntry) -> dict[str, str]:
    item = {"name": entry.ingredient[:200]}
    if entry.dose is not None:
        item["dosage"] = entry.dose.amount.text[:200]
    if entry.route is not None:
        item["route"] = entry.route
    if entry.frequency is not None:
        item["frequency"] = entry.frequency.label
    return item


@dataclass(frozen=True)
class Reconciliation:
    """The reconciliation result for one patient and one transition of care."""

    transition: str
    input_format: str
    history: tuple[MedEntry, ...]
    orders: tuple[MedEntry, ...]
    matched: tuple[dict[str, Any], ...]
    discrepancies: tuple[Discrepancy, ...]
    unmatched_decisions: tuple[str, ...]
    proposed: tuple[dict[str, Any], ...]
    safety_screen: dict[str, Any] | None
    alternative_screen: dict[str, Any] | None
    notes: tuple[str, ...]
    inputs_hash: str
    patient_id_hash: str | None
    patient_ref_hash: str | None

    @property
    def counts_by_status(self) -> dict[str, int]:
        """Number of discrepancies per status, in status order."""
        counts = Counter(discrepancy.status for discrepancy in self.discrepancies)
        return {name: counts.get(name, 0) for name in DISCREPANCY_STATUSES}

    @property
    def unresolved_count(self) -> int:
        """Discrepancies without a final (intentional or unintentional) decision."""
        counts = self.counts_by_status
        return counts[UNRESOLVED] + counts[NEEDS_CLARIFICATION]

    @property
    def status(self) -> str:
        """``complete`` once every discrepancy is intentional or unintentional."""
        return "incomplete" if self.unresolved_count else "complete"

    def structured(self) -> dict[str, Any]:
        """The JSON result (``RECONCILE_OUTPUT_SCHEMA``)."""
        counts = Counter(discrepancy.type for discrepancy in self.discrepancies)
        screen = self.safety_screen
        return {
            "transition": self.transition,
            "input_format": self.input_format,
            "status": self.status,
            "inputs_hash": self.inputs_hash,
            "patient_id_hash": self.patient_id_hash,
            "patient_ref_hash": self.patient_ref_hash,
            "history": [entry.as_dict() for entry in self.history],
            "orders": [entry.as_dict() for entry in self.orders],
            "matched": [dict(pair) for pair in self.matched],
            "discrepancy_count": len(self.discrepancies),
            "unresolved_count": self.unresolved_count,
            "counts_by_type": {name: counts.get(name, 0) for name in DISCREPANCY_TYPES},
            "counts_by_status": self.counts_by_status,
            "discrepancies": [discrepancy.as_dict() for discrepancy in self.discrepancies],
            "unmatched_decisions": list(self.unmatched_decisions),
            "proposed_list": [dict(item) for item in self.proposed],
            "safety_screen": screen,
            "alternative_screen": self.alternative_screen,
            "finding_count": screen["finding_count"] if screen else None,
            "highest_severity": screen["highest_severity"] if screen else None,
            "escalation_recommended": any(
                bool(result and result["escalation_recommended"])
                for result in (screen, self.alternative_screen)
            ),
            "notes": list(self.notes),
            "network_used": False,
            "coverage_note": COVERAGE_NOTE,
            "disclaimer": MANDATORY_DISCLAIMER,
        }

    def summary(self) -> str:
        """Human-readable text block for MCP clients; ends with the disclaimer."""
        lines = [
            f"medagent reconcile_medications ({self.transition}): {len(self.history)} history "
            f"entr{'y' if len(self.history) == 1 else 'ies'}, {len(self.orders)} order(s); "
            f"{len(self.discrepancies)} discrepanc{'y' if len(self.discrepancies) == 1 else 'ies'}"
            f", {self.unresolved_count} awaiting a clinician decision; reconciliation "
            f"{self.status}."
        ]
        for discrepancy in self.discrepancies:
            lines.append(
                f"[{discrepancy.severity.value}] {discrepancy.id} {discrepancy.type} "
                f"({_ids(discrepancy.entries)}) {discrepancy.status}: {discrepancy.explanation}"
            )
        if self.unmatched_decisions:
            lines.append(
                f"{len(self.unmatched_decisions)} decision(s) match no current discrepancy "
                "(the lists changed?): " + ", ".join(self.unmatched_decisions) + "."
            )
        screen = self.safety_screen
        if screen is None:
            lines.append("Safety screen not run on the proposed list.")
        else:
            highest = screen["highest_severity"] or "none"
            lines.append(
                f"Safety screen of the proposed list ({len(self.proposed)} medication(s)): "
                f"{screen['finding_count']} finding(s), highest severity {highest}"
                + (" (escalation recommended)." if screen["escalation_recommended"] else ".")
            )
            for finding in screen["findings"][:10]:
                involved = ", ".join(finding["medications"]) or "medication list"
                lines.append(f"  [{finding['severity']}] {finding['check_id']} ({involved})")
        alternative = self.alternative_screen
        if alternative is not None:
            highest = alternative["highest_severity"] or "none"
            lines.append(
                "Alternative screen with undecided substitutions reverted to the history "
                f"medication: {alternative['finding_count']} finding(s), highest severity "
                f"{highest}."
            )
        lines.extend([COVERAGE_NOTE, MANDATORY_DISCLAIMER])
        return "\n".join(lines)

    def audit_events(self, reconciliation_id: str) -> list[dict[str, Any]]:
        """De-identified audit rows: one ``reconciliation`` row and one per discrepancy.

        Rows hold hashes, server-defined codes and counts only: never medication
        names, doses, reasons or other caller text.
        """
        screen = self.safety_screen
        rows: list[dict[str, Any]] = [
            {
                "event": "reconciliation",
                "reconciliation_id": reconciliation_id,
                "inputs_hash": self.inputs_hash,
                "patient_id_hash": self.patient_id_hash,
                "patient_ref_hash": self.patient_ref_hash,
                "transition": self.transition,
                "input_format": self.input_format,
                "history_count": len(self.history),
                "orders_count": len(self.orders),
                "discrepancy_count": len(self.discrepancies),
                "unresolved_count": self.unresolved_count,
                "status": self.status,
                "finding_count": screen["finding_count"] if screen else None,
                "highest_severity": screen["highest_severity"] if screen else None,
            }
        ]
        for discrepancy in self.discrepancies:
            decision = discrepancy.decision
            rows.append(
                {
                    "event": "discrepancy",
                    "reconciliation_id": reconciliation_id,
                    "patient_id_hash": self.patient_id_hash,
                    "discrepancy_id": discrepancy.id,
                    "discrepancy_type": discrepancy.type,
                    "severity_hint": discrepancy.severity.value,
                    "status": discrepancy.status,
                    "action": decision.action if decision else None,
                    "clinician_ref_hash": decision.clinician_ref_hash if decision else None,
                }
            )
        return rows


def canonical_json(value: Any) -> str:
    """Serialise ``value`` deterministically, as the MCP audit log does before hashing."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _has_lone_surrogate(value: Any) -> bool:
    """True when any string or key in ``value`` cannot be encoded as UTF-8."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend([*item.keys(), *item.values()])
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return True
    return False


def _free_text(arguments: Mapping[str, Any]) -> list[str]:
    """Every caller string that is read or echoed (scope enforcement, SAFETY.md §3.6)."""
    texts: list[str] = []
    for key in ("history", "orders"):
        for item in arguments.get(key, []):
            if isinstance(item, str):
                texts.append(item)
            else:
                texts += [value for value in item.values() if isinstance(value, str)]
    texts += [
        d["reason"] for d in arguments.get("decisions", []) if isinstance(d.get("reason"), str)
    ]
    texts += list(arguments.get("patient", {}).get("allergies", []))
    return texts


def _screen_patient(
    derived: Mapping[str, Any],
    supplied: Mapping[str, Any],
    notes: list[str],
    clean: Callable[[str], str],
) -> dict[str, Any]:
    """Caller context overrides bundle-derived context; allergies are combined.

    Caller allergies are de-identified with the bundle's patient-aware cleaner, and
    the combined list is never truncated (the screen has no length limit).
    """
    patient = {**derived, **supplied}
    allergies = [
        *derived.get("allergies", []),
        *(clean(allergy) for allergy in supplied.get("allergies", [])),
    ]
    patient.pop("allergies", None)
    if allergies:
        patient["allergies"] = [a for a in dict.fromkeys(allergies) if a.strip()]
    for key in sorted(patient):
        if key != "allergies" and validate({key: patient[key]}, PATIENT_CONTEXT_SCHEMA):
            notes.append(f"patient context {key} is out of range and was not used")
            del patient[key]
    return patient


def reconcile_request(arguments: Mapping[str, Any], *, path: str = "arguments") -> Reconciliation:
    """Reconcile a request shaped like ``RECONCILE_INPUT_SCHEMA`` (MCP arguments or HTTP body).

    Raises:
        MedRecInputError: For invalid arguments, a rejected FHIR bundle, out-of-scope
            text or inconsistent decisions; the message never contains caller values.
    """
    problems = validate(dict(arguments), RECONCILE_INPUT_SCHEMA, path)
    if problems:
        shown = problems[:MAX_REPORTED_PROBLEMS]
        more = f"; and {len(problems) - len(shown)} more" if len(problems) > len(shown) else ""
        raise MedRecInputError("invalid_arguments", "Invalid arguments: " + "; ".join(shown) + more)
    if _has_lone_surrogate(arguments):
        raise MedRecInputError(
            "invalid_arguments",
            "Invalid arguments: strings must be valid Unicode (no unpaired surrogates).",
        )
    has_bundle = "bundle" in arguments
    if has_bundle and ("history" in arguments or "orders" in arguments):
        raise MedRecInputError(
            "invalid_arguments",
            "Invalid arguments: send either history and orders, or a FHIR bundle, not both.",
        )
    if not has_bundle and not ("history" in arguments and "orders" in arguments):
        raise MedRecInputError(
            "invalid_arguments",
            "Invalid arguments: history and orders are both required (an empty list is "
            "allowed), or send a FHIR bundle.",
        )
    notes: list[str] = []
    patient_id_hash: str | None = None
    derived_patient: dict[str, Any] = {}
    clean: Callable[[str], str] = _clean_text
    try:
        _enforce_scope(_free_text(arguments))
        if has_bundle:
            lists = read_bundle(arguments["bundle"])
            # Drafts and the dose, route and timing strings are read here, not by
            # parse_fhir_bundle, so they are scope-checked here too.
            _enforce_scope(
                [
                    value
                    for item in [*lists.history, *lists.orders]
                    for value in item.values()
                    if isinstance(value, str)
                ]
            )
            history_items: list[Any] = lists.history
            order_items: list[Any] = lists.orders
            sources = ("MedicationStatement", "MedicationRequest")
            clean, patient_id_hash = lists.clean, lists.patient_id_hash
            derived_patient = lists.patient
            notes += lists.notes
        else:
            history_items, order_items = list(arguments["history"]), list(arguments["orders"])
            sources = ("json", "json")
    except ToolInputError as exc:
        raise MedRecInputError("rejected_input", str(exc)) from None
    history = [
        normalise_entry(item, entry_id=f"H{i}", list_name=HISTORY, clean=clean, source=sources[0])
        for i, item in enumerate(history_items, 1)
    ]
    orders = [
        normalise_entry(item, entry_id=f"O{i}", list_name=ORDERS, clean=clean, source=sources[1])
        for i, item in enumerate(order_items, 1)
    ]
    patient_ref = arguments.get("patient_ref")
    patient_ref_hash = hash_pii(patient_ref) if isinstance(patient_ref, str) else None
    transition = str(arguments.get("transition", "admission"))
    context = canonical_json(
        {"transition": transition, "patient": patient_id_hash, "patient_ref": patient_ref_hash}
    )
    discrepancies, matched = detect(history, orders, context=context)
    unmatched = apply_decisions(discrepancies, arguments.get("decisions", []), clean)
    proposed = proposed_list(history, orders, discrepancies)
    if not history:
        notes.append(
            "The medication history is empty: confirm with the patient and a second source "
            "that they take no medications before relying on this reconciliation."
        )
    unread = sum(1 for entry in [*history, *orders] if entry.issues)
    if unread:
        notes.append(
            f"{unread} entr{'y has' if unread == 1 else 'ies have'} parts that could not be read; "
            "see each entry's issues."
        )
    screen: dict[str, Any] | None = None
    alternative: dict[str, Any] | None = None
    if not arguments.get("safety_screen", True):
        notes.append("The safety screen was turned off by the caller.")
    elif not proposed:
        notes.append("The proposed list is empty, so no safety screen was run.")
    else:
        lookup = {entry.entry_id: entry for entry in [*history, *orders]}
        patient = _screen_patient(derived_patient, arguments.get("patient", {}), notes, clean)

        def run_screen(entry_ids: list[str]) -> dict[str, Any]:
            screen_arguments: dict[str, Any] = {
                "medications": [_screen_item(lookup[entry_id]) for entry_id in entry_ids],
                "include_interactions": bool(arguments.get("include_interactions", True)),
            }
            if patient:
                screen_arguments["patient"] = patient
            return TOOLS_BY_NAME["screen_medications"].handler(screen_arguments).structured

        listed = [item["entry_id"] for item in proposed]
        screen = run_screen(listed)
        swaps = {o.entry_id: h.entry_id for h, o in pending_substitutions(discrepancies)}
        if any(entry_id in swaps for entry_id in listed):
            # Undecided substitutions: screen the alternative in which each history
            # medication is resumed instead of its substitute (never both at once).
            alternative = run_screen([swaps.get(entry_id, entry_id) for entry_id in listed])
            notes.append(
                f"{len(swaps)} undecided substitution(s): alternative_screen screens the list "
                "with the history medication(s) instead of the substitute(s)."
            )
    reconciliation = Reconciliation(
        transition=transition,
        input_format="fhir" if has_bundle else "json",
        history=tuple(history),
        orders=tuple(orders),
        matched=tuple(matched),
        discrepancies=tuple(discrepancies),
        unmatched_decisions=tuple(unmatched),
        proposed=tuple(proposed),
        safety_screen=screen,
        alternative_screen=alternative,
        notes=tuple(notes),
        inputs_hash=hash_pii(canonical_json(dict(arguments))),
        patient_id_hash=patient_id_hash,
        patient_ref_hash=patient_ref_hash,
    )
    logger.info(
        "medication_reconciliation_completed",
        history=len(history),
        orders=len(orders),
        discrepancies=len(discrepancies),
        unresolved=reconciliation.unresolved_count,
        status=reconciliation.status,
    )
    return reconciliation


def reconcile(
    history: Sequence[str | Mapping[str, Any]],
    orders: Sequence[str | Mapping[str, Any]],
    *,
    decisions: Sequence[Mapping[str, Any]] | None = None,
    transition: str = "admission",
    patient: Mapping[str, Any] | None = None,
    patient_ref: str | None = None,
    safety_screen: bool = True,
) -> Reconciliation:
    """Reconcile two plain medication lists (Python entry point).

    Args:
        history: Pre-admission medication history (strings or entry objects).
        orders: Admission, transfer or discharge orders.
        decisions: Clinician decisions from an earlier result, by discrepancy id.
        transition: ``admission``, ``transfer`` or ``discharge``.
        patient: Optional de-identified context for the safety screen.
        patient_ref: Optional caller reference, hashed for audit linkage only.
        safety_screen: Screen the proposed reconciled list.

    Returns:
        The reconciliation; it is ``incomplete`` until every discrepancy has a
        clinician decision.
    """
    arguments: dict[str, Any] = {
        "history": [item if isinstance(item, str) else dict(item) for item in history],
        "orders": [item if isinstance(item, str) else dict(item) for item in orders],
        "transition": transition,
        "safety_screen": safety_screen,
    }
    if decisions:
        arguments["decisions"] = [dict(decision) for decision in decisions]
    if patient is not None:
        arguments["patient"] = dict(patient)
    if patient_ref is not None:
        arguments["patient_ref"] = patient_ref
    return reconcile_request(arguments)
