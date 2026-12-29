"""Research-only review of repeated creatinine results from FHIR R4 data.

Applies the KDIGO 2012 serum-creatinine criteria for acute kidney injury to the results in
one patient's Bundle. It describes which published criteria the numbers meet; it never
diagnoses, never recommends treatment and never reports that a patient is well.

Import from the submodules, e.g. ``from medagent.labs.review import
review_creatinine_trend``. This package module deliberately imports nothing:
``medagent.mcp.tools`` registers the ``review_creatinine_trend`` tool from
``medagent.labs.schema``, while the review code reuses the MCP layer's FHIR
normalisation, so eager re-exports here would create an import cycle.

RESEARCH USE ONLY. Not FDA-cleared.
"""
