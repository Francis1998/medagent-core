"""Research-only longitudinal review of repeated lab results from FHIR R4 data.

Builds one time series per analyte from a patient's Bundle, stages serum
creatinine by the KDIGO 2012 creatinine criteria, and compares the last two
results of an analyte with a reference change value where a published variation
figure was verified. It describes which published criteria the numbers meet; it
never diagnoses, never recommends treatment and never reports that a patient is
well.

Import from the submodules, e.g. ``from medagent.labs.review import
review_lab_trends``. This package module deliberately imports nothing:
``medagent.mcp.tools`` registers the ``review_lab_trends`` tool from
``medagent.labs.schema``, while the review code reuses the MCP layer's FHIR
normalisation, so eager re-exports here would create an import cycle.

RESEARCH USE ONLY. Not FDA-cleared.
"""
