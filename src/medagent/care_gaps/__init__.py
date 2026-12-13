"""Deterministic FHIR R4 Preventive Care-Gap & Evidence-Based Screening Engine."""

from medagent.care_gaps.engine import (
    CareGapFinding,
    CareGapReport,
    CareGapStatus,
    GuidelineCitation,
    evaluate_care_gaps,
    to_cds_cards,
)

__all__ = [
    "CareGapFinding",
    "CareGapReport",
    "CareGapStatus",
    "GuidelineCitation",
    "evaluate_care_gaps",
    "to_cds_cards",
]
