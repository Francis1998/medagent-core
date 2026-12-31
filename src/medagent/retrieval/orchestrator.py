"""Retrieval orchestrator — fans out to PubMed, drug interaction, and local KB.

Runs all three retrieval sources concurrently and merges results with
deduplication. Each source has an independent timeout so that a slow
external API cannot block the others.
"""

from __future__ import annotations

import asyncio
from itertools import combinations

from medagent.config import settings
from medagent.logging_config import exception_fields, get_logger
from medagent.models import (
    ClinicalEntity,
    DrugInteractionWarning,
    Medication,
    RetrievedDocument,
    UncheckedDrugPair,
)
from medagent.retrieval.drug_interaction import (
    DrugInteractionClient,
    InteractionCheckIncompleteError,
)
from medagent.retrieval.local_kb import LocalKnowledgeBase
from medagent.retrieval.pubmed import PubMedClient

logger = get_logger(__name__)


class InteractionsUncheckedError(Exception):
    """Retrieval finished, but not every medication pair was checked for interactions.

    Args:
        docs: Retrieved documents.
        interactions: Validated warnings for the pairs that were checked.
        reason: Counts and source names only, safe to log and to report.
    """

    def __init__(
        self,
        docs: list[RetrievedDocument],
        interactions: list[DrugInteractionWarning],
        reason: str,
    ) -> None:
        super().__init__(reason)
        self.docs = docs
        self.interactions = interactions


class RetrievalOrchestrator:
    """Coordinates parallel retrieval across all knowledge sources.

    Args:
        pubmed: PubMed client instance.
        drug_client: Drug interaction client instance.
        local_kb: Local knowledge base instance.
        timeout: Per-source timeout in seconds.
    """

    def __init__(
        self,
        pubmed: PubMedClient | None = None,
        drug_client: DrugInteractionClient | None = None,
        local_kb: LocalKnowledgeBase | None = None,
        timeout: int | None = None,
    ) -> None:
        self._pubmed = pubmed or PubMedClient()
        self._drug_client = drug_client or DrugInteractionClient()
        self._local_kb = local_kb or LocalKnowledgeBase()
        self._timeout = timeout or settings.agent_retrieval_timeout

    async def retrieve(
        self,
        entities: list[ClinicalEntity],
        medications: list[Medication],
    ) -> tuple[list[RetrievedDocument], list[DrugInteractionWarning]]:
        """Fan out to all retrieval sources and return merged results.

        Args:
            entities: Clinical entities extracted from patient context.
            medications: Patient medication list for interaction checking.

        Returns:
            Tuple of (deduped_docs, validated_drug_interactions).

        Raises:
            InteractionsUncheckedError: When a medication pair could not be checked,
                so that an empty list always means "checked, none found". It
                carries everything that was retrieved.
        """
        from medagent.extraction.ner import EntityExtractor

        # Derive MeSH terms from entities for PubMed
        dummy_extractor = EntityExtractor(use_fallback=True)
        mesh_terms = dummy_extractor.get_mesh_terms(entities)

        pubmed_task = asyncio.create_task(self._safe_pubmed(mesh_terms))
        interaction_task = asyncio.create_task(self._safe_interactions(medications))
        kb_task = asyncio.create_task(self._safe_local_kb(entities))

        pubmed_docs, (interaction_warnings, incomplete), kb_docs = await asyncio.gather(
            pubmed_task, interaction_task, kb_task
        )

        all_docs = _deduplicate_docs(pubmed_docs + kb_docs)
        logger.info(
            "retrieval_orchestration_complete",
            total_docs=len(all_docs),
            interactions=len(interaction_warnings),
            interactions_complete=incomplete is None,
        )
        if incomplete is not None:
            raise InteractionsUncheckedError(all_docs, interaction_warnings, str(incomplete))
        return all_docs, interaction_warnings

    async def _safe_pubmed(self, mesh_terms: list[str]) -> list[RetrievedDocument]:
        """Run PubMed retrieval with timeout and error suppression."""
        try:
            return await asyncio.wait_for(self._pubmed.search(mesh_terms), timeout=self._timeout)
        except asyncio.TimeoutError:
            logger.warning("pubmed_retrieval_timeout")
            return []
        except Exception as exc:
            logger.warning("pubmed_retrieval_error", **exception_fields(exc))
            return []

    async def _safe_interactions(
        self, medications: list[Medication]
    ) -> tuple[list[DrugInteractionWarning], InteractionCheckIncompleteError | None]:
        """Run the drug interaction check with a timeout.

        Returns:
            The validated warnings, and what was left unchecked (``None`` if nothing).
        """
        if len(medications) < 2:
            return [], None
        try:
            warnings = await asyncio.wait_for(
                self._drug_client.check_interactions(medications),
                timeout=self._timeout,
            )
            return warnings, None
        except InteractionCheckIncompleteError as exc:
            return exc.warnings, exc
        except asyncio.TimeoutError:
            logger.warning("drug_interaction_timeout")
        except Exception as exc:
            logger.warning("drug_interaction_error", **exception_fields(exc))
        unchecked = [
            UncheckedDrugPair(drug_a=a.name, drug_b=b.name) for a, b in combinations(medications, 2)
        ]
        return [], InteractionCheckIncompleteError(
            warnings=[], unchecked_pairs=unchecked, total_pairs=len(unchecked)
        )

    async def _safe_local_kb(self, entities: list[ClinicalEntity]) -> list[RetrievedDocument]:
        """Run local KB search with timeout and error suppression."""
        try:
            return await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(None, self._local_kb.search, entities),
                timeout=self._timeout,
            )
        except asyncio.TimeoutError:
            logger.warning("local_kb_timeout")
            return []
        except Exception as exc:
            logger.warning("local_kb_error", **exception_fields(exc))
            return []


def _deduplicate_docs(docs: list[RetrievedDocument]) -> list[RetrievedDocument]:
    """Remove duplicate documents by (source, doc_id), keeping highest relevance."""
    seen: dict[str, RetrievedDocument] = {}
    for doc in docs:
        key = f"{doc.source}:{doc.doc_id}"
        if key not in seen or doc.relevance_score > seen[key].relevance_score:
            seen[key] = doc
    return sorted(seen.values(), key=lambda d: d.relevance_score, reverse=True)
