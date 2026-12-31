"""Drug interaction retrieval via OpenFDA and DrugBank-compatible REST APIs.

Safety invariant: every DrugInteractionWarning surfaced to the caller must
be validated against AT LEAST 2 independent data sources. Warnings that
cannot be cross-validated are logged and suppressed — never surfaced as
validated=True.

A source that does not answer is not a source that reports no interaction: such
a pair is unchecked, and the check raises instead of returning a short list.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from itertools import combinations
from typing import Any

import aiohttp
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from medagent.config import settings
from medagent.logging_config import exception_fields, get_logger
from medagent.models import DrugInteractionWarning, Medication, Severity, UncheckedDrugPair

logger = get_logger(__name__)

_OPENFDA_BASE = "https://api.fda.gov/drug/label.json"
# NLM discontinued this API on 2024-01-02, so it answers 404 for every request
# (https://lhncbc.nlm.nih.gov/RxNav/information/FAQs.html). Until another second
# source replaces it, no pair can be cross-validated and every check is incomplete.
_RXNORM_INTERACTION_BASE = "https://rxnav.nlm.nih.gov/REST/interaction"


class SourceUnavailableError(Exception):
    """One or more sources gave no usable answer for a drug pair.

    Args:
        sources: Identifiers of the sources that did not answer.
        status_code: HTTP status of the unusable response, when there was one.
    """

    def __init__(self, *sources: str, status_code: int | None = None) -> None:
        super().__init__(f"no answer from {', '.join(sources)}")
        self.sources = sources
        self.status_code = status_code


class InteractionCheckIncompleteError(Exception):
    """At least one medication pair could not be checked against both sources.

    The message holds counts and source names only, never a medication name, so
    it is safe to log and to return to a client.

    Args:
        warnings: Validated warnings for the pairs that were checked.
        unchecked_pairs: Pairs without an answer from every source.
        total_pairs: Number of pairs in the medication list.
        unavailable_sources: Sources that did not answer, when known.
    """

    def __init__(
        self,
        *,
        warnings: Sequence[DrugInteractionWarning],
        unchecked_pairs: Sequence[UncheckedDrugPair],
        total_pairs: int,
        unavailable_sources: Sequence[str] = (),
    ) -> None:
        message = f"{len(unchecked_pairs)} of {total_pairs} medication pairs could not be checked"
        if unavailable_sources:
            message += f" (no answer from {', '.join(unavailable_sources)})"
        super().__init__(message)
        self.warnings = list(warnings)
        self.unchecked_pairs = list(unchecked_pairs)


class DrugInteractionClient:
    """Checks drug-drug interactions via OpenFDA and RxNorm Interaction API.

    Two independent sources are queried and their results cross-validated.
    Only interactions confirmed by both sources are returned as validated=True.

    Args:
        openfda_api_key: OpenFDA API key (optional, extends rate limits).
        timeout: HTTP request timeout in seconds.
    """

    def __init__(
        self,
        openfda_api_key: str = "",
        timeout: int = 20,
    ) -> None:
        self._openfda_key = openfda_api_key or settings.openfda_api_key
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def check_interactions(
        self, medications: list[Medication]
    ) -> list[DrugInteractionWarning]:
        """Check all pairwise drug interactions for a medication list.

        Args:
            medications: List of patient medications.

        Returns:
            List of DrugInteractionWarning objects, each validated by ≥2 sources.
            An empty list means that both sources answered for every pair.

        Raises:
            InteractionCheckIncompleteError: When any pair could not be checked. It
                carries the validated warnings and the unchecked pairs.
        """
        if len(medications) < 2:
            return []

        pairs = list(combinations(medications, 2))
        tasks = [self._check_pair(a, b) for a, b in pairs]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        warnings: list[DrugInteractionWarning] = []
        unchecked: list[UncheckedDrugPair] = []
        unavailable: dict[str, None] = {}
        for (drug_a, drug_b), result in zip(pairs, results, strict=True):
            if isinstance(result, list):
                warnings.extend(result)
                continue
            unchecked.append(UncheckedDrugPair(drug_a=drug_a.name, drug_b=drug_b.name))
            if isinstance(result, SourceUnavailableError):
                unavailable.update(dict.fromkeys(result.sources))
            else:
                logger.warning("interaction_check_error", **exception_fields(result))

        logger.info("drug_interactions_found", count=len(warnings))
        if unchecked:
            logger.warning(
                "interaction_check_incomplete",
                unchecked_pairs=len(unchecked),
                total_pairs=len(pairs),
                unavailable_sources=list(unavailable),
            )
            raise InteractionCheckIncompleteError(
                warnings=warnings,
                unchecked_pairs=unchecked,
                total_pairs=len(pairs),
                unavailable_sources=list(unavailable),
            )
        return warnings

    async def _check_pair(
        self, drug_a: Medication, drug_b: Medication
    ) -> list[DrugInteractionWarning]:
        """Query both sources for a single drug pair and cross-validate.

        Raises:
            SourceUnavailableError: When a source did not answer, whatever the
                other one reported.
        """
        sources_found: list[str] = []
        unavailable: list[str] = []
        interaction_data: list[dict[str, Any]] = []

        # RxNorm Interaction API (no key required), then OpenFDA label search
        for source, query in (("rxnorm", self._query_rxnorm), ("openfda", self._query_openfda)):
            try:
                records = await query(drug_a.name, drug_b.name)
            except SourceUnavailableError:
                unavailable.append(source)
                continue
            if records:
                sources_found.append(source)
                interaction_data.extend(records)

        if unavailable:
            raise SourceUnavailableError(*unavailable)

        if len(sources_found) < 2:
            # Cannot validate with <2 sources — suppress per safety invariant
            if sources_found and interaction_data:
                # Medication names are request text, so only the sources are logged.
                logger.info("interaction_suppressed_insufficient_sources", sources=sources_found)
            return []

        # Cross-validated — build the warning
        combined_mechanism = " | ".join(
            d.get("mechanism", "Unknown mechanism") for d in interaction_data[:2]
        )
        combined_consequence = " | ".join(
            d.get("consequence", "Review required") for d in interaction_data[:2]
        )
        severity = _most_severe(interaction_data)

        return [
            DrugInteractionWarning(
                drug_a=drug_a.name,
                drug_b=drug_b.name,
                severity=severity,
                mechanism=combined_mechanism,
                clinical_consequence=combined_consequence,
                sources=sources_found,
                validated=True,
            )
        ]

    @retry(
        retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError)),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        stop=stop_after_attempt(3),
        reraise=False,
    )
    async def _query_rxnorm(self, drug_a: str, drug_b: str) -> list[dict[str, Any]] | None:
        """Query the NLM RxNorm Interaction API for a drug pair.

        Returns:
            Interaction records, or ``None`` when the API reports none.

        Raises:
            SourceUnavailableError: When the API gives no usable answer.
        """
        url = f"{_RXNORM_INTERACTION_BASE}/list.json"
        params = {"drugList": f"{drug_a};{drug_b}"}

        try:
            async with aiohttp.ClientSession(timeout=self._timeout) as session:
                async with session.get(url, params=params) as resp:
                    # A pair without interactions is a 200 with no groups, so a 404
                    # is a missing API, not an empty answer.
                    if resp.status != 200:
                        raise SourceUnavailableError("rxnorm", status_code=resp.status)
                    data: dict[str, Any] = await resp.json(content_type=None)

            full_result = data.get("fullInteractionTypeGroup", [])
            if not full_result:
                return None

            interactions: list[dict[str, Any]] = []
            for group in full_result:
                for interaction_type in group.get("fullInteractionType", []):
                    for pair in interaction_type.get("interactionPair", []):
                        interactions.append(
                            {
                                "mechanism": pair.get("description", "Unknown"),
                                "consequence": pair.get("severity", "Review required"),
                                "severity": _map_rxnorm_severity(pair.get("severity", "moderate")),
                            }
                        )
            return interactions or None
        except Exception as exc:
            logger.debug("rxnorm_query_failed", **exception_fields(exc))
            raise SourceUnavailableError("rxnorm") from None

    async def _query_openfda(self, drug_a: str, drug_b: str) -> list[dict[str, Any]] | None:
        """Query OpenFDA labels in both directions for a drug pair.

        Interaction text on an FDA label is asymmetric: a pair may be documented
        in either drug's warnings section. Searching only ``drug_a``'s label for
        ``drug_b`` would silently miss interactions recorded solely on
        ``drug_b``'s label, dropping OpenFDA as a confirming source and
        suppressing an otherwise cross-validated warning. Search both
        orientations; the first label that mentions the other drug confirms it.

        Raises:
            SourceUnavailableError: When no label confirms the pair and at least
                one of the two searches got no usable answer.
        """
        unavailable: SourceUnavailableError | None = None
        for label_drug, mentioned_drug in ((drug_a, drug_b), (drug_b, drug_a)):
            try:
                records = await self._query_openfda_label(label_drug, mentioned_drug)
            except SourceUnavailableError as exc:
                unavailable = exc
                continue
            if records:
                return records
        if unavailable is not None:
            raise unavailable
        return None

    @retry(
        retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError)),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        stop=stop_after_attempt(3),
        reraise=False,
    )
    async def _query_openfda_label(
        self, label_drug: str, mentioned_drug: str
    ) -> list[dict[str, Any]] | None:
        """Search one drug's OpenFDA label for a warning mentioning another drug.

        Returns:
            One record, or ``None`` when no label matches.

        Raises:
            SourceUnavailableError: When OpenFDA gives no usable answer.
        """
        search_query = f'openfda.brand_name:"{label_drug}" AND warnings:"{mentioned_drug}"'
        params: dict[str, str] = {
            "search": search_query,
            "limit": "1",
        }
        if self._openfda_key:
            params["api_key"] = self._openfda_key

        try:
            async with aiohttp.ClientSession(timeout=self._timeout) as session:
                async with session.get(_OPENFDA_BASE, params=params) as resp:
                    if resp.status not in (200, 404):
                        raise SourceUnavailableError("openfda", status_code=resp.status)
                    data: dict[str, Any] = await resp.json(content_type=None)

            if resp.status == 404:
                # OpenFDA answers "no label matches" with a 404 and this error code.
                if data["error"]["code"] == "NOT_FOUND":
                    return None
                raise SourceUnavailableError("openfda", status_code=resp.status)

            results = data.get("results", [])
            if not results:
                return None

            warnings_text = results[0].get("warnings", [""])[0]
            if mentioned_drug.lower() not in warnings_text.lower():
                return None

            return [
                {
                    "mechanism": "See FDA label warnings section",
                    "consequence": f"Potential interaction noted in {label_drug} label",
                    # A label mention confirms the pair but does not rate its severity.
                    "severity": "UNKNOWN",
                }
            ]
        except Exception as exc:
            logger.debug("openfda_query_failed", **exception_fields(exc))
            raise SourceUnavailableError("openfda") from None


def _record_severity(record: dict[str, Any]) -> Severity:
    """Return a source record's severity; a missing or unrecognised one counts as MODERATE."""
    try:
        return Severity(str(record.get("severity", "MODERATE")).upper())
    except ValueError:
        return Severity.MODERATE


def _most_severe(records: list[dict[str, Any]]) -> Severity:
    """Return the most severe rating across a validated pair's source records.

    Severities rank in ``Severity`` declaration order (``CRITICAL`` first), which
    puts ``UNKNOWN`` last: an unrated record never masks a rated one, and the
    result is ``UNKNOWN`` only when no record carries a rating.
    """
    order = list(Severity)
    return min((_record_severity(r) for r in records), key=order.index, default=Severity.UNKNOWN)


def _map_rxnorm_severity(rxnorm_severity: str) -> str:
    """Map an RxNav interaction severity to a ``Severity`` value.

    RxNav rated ONCHigh interactions (an expert-panel list of high-priority
    pairs) ``high``, which maps to ``HIGH``, and reported ``N/A`` for DrugBank,
    whose non-commercial data carries no severity, which maps to ``UNKNOWN``.
    DrugBank-style ``minor``/``moderate``/``major`` grades map to ``LOW``/
    ``MODERATE``/``HIGH`` and ``contraindicated`` to ``CRITICAL``; any other value
    defaults to ``MODERATE``. The lookup is case-insensitive, so keys are lowercase.
    """
    mapping = {
        "n/a": "UNKNOWN",
        "minor": "LOW",
        "moderate": "MODERATE",
        "high": "HIGH",
        "major": "HIGH",
        "contraindicated": "CRITICAL",
    }
    return mapping.get(rxnorm_severity.lower(), "MODERATE")
