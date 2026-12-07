"""Research-only medication reconciliation at transitions of care.

Compares a patient's pre-admission medication history (the "best possible
medication history", BPMH) with admission, transfer or discharge orders,
classifies every discrepancy (omission, new medication, dose, frequency, route
or formulation change, therapeutic duplication or substitution, and comparisons
that cannot be verified), requires a clinician decision for each one and runs
the repository's deterministic medication-safety screen on the proposed
reconciled list. Nothing is ever resolved automatically.

Import from the submodules, e.g. ``from medagent.medrec.engine import
reconcile``. This package module deliberately imports nothing:
``medagent.mcp.tools`` registers the ``reconcile_medications`` tool from
``medagent.medrec.schema``, while the engine reuses the MCP layer's FHIR
normalisation and safety screen, so eager re-exports here would create an
import cycle.

RESEARCH USE ONLY. Not FDA-cleared.
"""
