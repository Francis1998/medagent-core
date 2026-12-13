"""HTTP endpoint for FHIR R4 Preventive Care-Gap evaluation (``POST /care-gaps/evaluate``)."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from medagent.care_gaps.engine import CareGapReport, evaluate_care_gaps, to_cds_cards

router = APIRouter(prefix="/care-gaps", tags=["Preventive Care Gaps"])


class CareGapRequest(BaseModel):
    """Input payload for ``POST /care-gaps/evaluate``."""

    model_config = ConfigDict(extra="forbid")

    fhir_bundle: dict[str, Any] = Field(
        description="FHIR R4 Bundle containing Patient and clinical records."
    )
    as_of: date | None = Field(
        default=None,
        description="Optional ISO-8601 date (YYYY-MM-DD) for deterministic lookback windows.",
    )
    include_cds_cards: bool = Field(
        default=False,
        description="When true, include HL7 CDS Hooks 2.0 patient-view cards for due care gaps.",
    )


class CareGapAPIResponse(BaseModel):
    """Response payload for ``POST /care-gaps/evaluate``."""

    report: CareGapReport
    cds_cards: list[dict[str, Any]] | None = None


@router.post("/evaluate", response_model=CareGapAPIResponse)
async def evaluate_care_gaps_endpoint(payload: CareGapRequest) -> CareGapAPIResponse:
    """Evaluate USPSTF / ADA / CDC preventive care gaps from a FHIR R4 Bundle."""
    try:
        report = evaluate_care_gaps(payload.fhir_bundle, as_of=payload.as_of)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    cards = to_cds_cards(report) if payload.include_cds_cards else None
    return CareGapAPIResponse(report=report, cds_cards=cards)
