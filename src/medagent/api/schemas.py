"""FastAPI request/response schemas for the medagent API.

These are separate from the core domain models to allow the API contract
to evolve independently of the internal model structure.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from medagent.models import (
    ClinicalReasoning,
    DrugInteractionWarning,
    FHIRPatientContext,
    Medication,
    UncheckedDrugPair,
)
from medagent.retrieval.drug_interaction import MAX_NAME_LENGTH


class AnalyzeRequest(BaseModel):
    """Request body for POST /analyze."""

    patient_context: FHIRPatientContext = Field(
        description="FHIR-compatible patient context (PII fields must be pre-hashed)"
    )
    query: str = Field(
        description="Clinician question or reasoning task",
        min_length=5,
        max_length=2000,
    )


class AnalyzeResponse(BaseModel):
    """Response body for POST /analyze."""

    session_id: str
    result: ClinicalReasoning
    elapsed_seconds: float
    api_version: str = "0.1.0"
    generated_at: datetime = Field(default_factory=datetime.utcnow)


class DrugInteractionRequest(BaseModel):
    """Request body for POST /drug-interactions."""

    medications: list[Medication] = Field(
        min_length=2,
        max_length=30,
        description="List of medications to check (minimum 2 required, each with a name)",
    )

    @field_validator("medications")
    @classmethod
    def _names_must_not_be_blank(cls, medications: list[Medication]) -> list[Medication]:
        """Refuse a blank or overlong name: nothing could be said about its pairs."""
        if any(not m.name.strip() or len(m.name) > MAX_NAME_LENGTH for m in medications):
            raise ValueError(f"every medication needs a name of 1 to {MAX_NAME_LENGTH} characters")
        return medications


class DrugInteractionResponse(BaseModel):
    """Response body for POST /drug-interactions."""

    medications_checked: list[str] = Field(
        description="Every submitted medication; see unchecked_pairs for what is still open"
    )
    interactions_found: int
    warnings: list[DrugInteractionWarning]
    unchecked_pairs: list[UncheckedDrugPair] = Field(
        default_factory=list,
        description=(
            "Pairs without a warning. No rule matches them, which does not rule out an "
            "interaction, so nothing is known about them"
        ),
    )
    disclaimer: str
    generated_at: datetime = Field(default_factory=datetime.utcnow)


class HealthResponse(BaseModel):
    """Response body for GET /health."""

    status: str
    agent_ready: bool
    version: str = "0.1.0"
    timestamp: datetime = Field(default_factory=datetime.utcnow)
