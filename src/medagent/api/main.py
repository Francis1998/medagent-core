"""FastAPI application entry point.

Provides these endpoints:
  POST /analyze                       — full clinical reasoning run
  POST /drug-interactions             — targeted drug interaction check
  GET  /health                        — readiness probe
  GET  /cds-services                  — HL7 CDS Hooks 2.0 discovery
  POST /cds-services/{id}             — CDS Hooks order-sign / order-select service call
  POST /cds-services/{id}/feedback    — CDS Hooks card feedback
  POST /trials/eligibility            — research-only clinical-trial eligibility pre-screen
  POST /medication-reconciliation     — research-only medication reconciliation
  POST /labs/creatinine-trend         — research-only KDIGO review of repeated creatinine
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from medagent.agent.audit import persist_run, safe_error_fields
from medagent.agent.state_machine import ClinicalAgentStateMachine
from medagent.api import calculators as calculators_api
from medagent.api import care_gaps as care_gaps_api
from medagent.api import cds_hooks
from medagent.api import labs as labs_api
from medagent.api import medrec as medrec_api
from medagent.api import trials as trials_api
from medagent.api.schemas import (
    AnalyzeRequest,
    AnalyzeResponse,
    DrugInteractionRequest,
    DrugInteractionResponse,
    HealthResponse,
)
from medagent.config import settings
from medagent.extraction.ner import EntityExtractor
from medagent.llm.router import MedicalRouter
from medagent.logging_config import configure_logging, exception_fields, get_logger
from medagent.models import ClinicalQuery, ClinicalReasoning, UncheckedDrugPair
from medagent.reasoning.engine import ReasoningEngine
from medagent.retrieval.drug_interaction import (
    DrugInteractionClient,
    InteractionCheckIncompleteError,
)
from medagent.retrieval.local_kb import LocalKnowledgeBase, build_sample_index
from medagent.retrieval.orchestrator import RetrievalOrchestrator
from medagent.retrieval.pubmed import PubMedClient
from medagent.safety.scope_enforcer import ScopeEnforcer, ScopeViolationError

logger = get_logger(__name__)

# Module-level agent singleton (initialised in lifespan)
_agent: ClinicalAgentStateMachine | None = None
# Shared by the /analyze pre-check and the agent's INTAKE check.
_SCOPE_ENFORCER = ScopeEnforcer()

# Upper bound on how long shutdown waits for in-flight audit writes.
AUDIT_DRAIN_TIMEOUT_SECONDS = 10.0

# Strong references to in-flight audit writes. The event loop only keeps weak
# references to tasks, so an untracked write can be garbage collected mid-flight.
_pending_audit_tasks: set[asyncio.Task[None]] = set()


def _on_audit_task_done(task: asyncio.Task[None], *, session_id: str) -> None:
    """Release a finished audit write and surface any failure as an error log."""
    _pending_audit_tasks.discard(task)
    if task.cancelled():
        logger.error("audit_persist_cancelled", session_id=session_id)
        return
    exc = task.exception()
    if exc is not None:
        # Never log str(exc): database errors can embed clinical parameters.
        logger.error("audit_persist_failed", session_id=session_id, **safe_error_fields(exc))


def schedule_audit_write(result: ClinicalReasoning) -> asyncio.Task[None]:
    """Persist ``result`` to the audit log in a tracked background task.

    Args:
        result: Completed agent run to record.

    Returns:
        The scheduled task; it stays referenced until it finishes.
    """
    task = asyncio.create_task(persist_run(result))
    _pending_audit_tasks.add(task)
    task.add_done_callback(functools.partial(_on_audit_task_done, session_id=result.session_id))
    return task


async def drain_audit_tasks(timeout: float = AUDIT_DRAIN_TIMEOUT_SECONDS) -> int:
    """Wait for in-flight audit writes on the running loop to finish.

    Args:
        timeout: Maximum seconds to wait before giving up.

    Returns:
        Number of audit writes still pending when the timeout expired.
    """
    loop = asyncio.get_running_loop()
    pending = {task for task in _pending_audit_tasks if task.get_loop() is loop}
    if not pending:
        return 0
    _, still_pending = await asyncio.wait(pending, timeout=timeout)
    if still_pending:
        logger.error(
            "audit_drain_timeout",
            pending=len(still_pending),
            timeout_seconds=timeout,
        )
    return len(still_pending)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Initialise shared resources on startup and clean up on shutdown."""
    global _agent
    configure_logging(settings.log_level)
    logger.info("medagent_startup", version="0.1.0")

    # Build sample KB index if missing (dev convenience)
    build_sample_index()

    extractor = EntityExtractor(use_fallback=True)  # fallback mode avoids spaCy dependency
    retriever = RetrievalOrchestrator(
        pubmed=PubMedClient(),
        drug_client=DrugInteractionClient(),
        local_kb=LocalKnowledgeBase(),
    )
    reasoner = ReasoningEngine(timeout_seconds=settings.agent_reasoning_timeout)
    router = MedicalRouter.from_settings()

    _agent = ClinicalAgentStateMachine(
        extractor=extractor,
        retriever=retriever,
        reasoner=reasoner,
        router=router,
        enforcer=_SCOPE_ENFORCER,
        confidence_threshold=settings.agent_confidence_threshold,
    )

    logger.info("medagent_ready")
    try:
        yield
    finally:
        await drain_audit_tasks()
        await cds_hooks.drain_audit_writes()
        await trials_api.drain_audit_writes()
        await medrec_api.drain_audit_writes()
        await labs_api.drain_audit_writes()
        logger.info("medagent_shutdown")


app = FastAPI(
    title="medagent-core",
    description=(
        "Auditable biomedical AI decision support agent — multi-hop clinical reasoning, "
        "drug interaction detection, and safety-first agentic architecture. "
        "RESEARCH USE ONLY — NOT FDA-cleared."
    ),
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# The app-wide policy below is unchanged; /cds-services gets no CORS headers unless
# MEDAGENT_CDS_HOOKS_CORS_ORIGINS lists the browser origins allowed to call it.
app.add_middleware(
    cds_hooks.CdsHooksCORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


class _SanitisedServerErrors:
    """Turn unhandled exceptions into a safe 500 response inside the application.

    Starlette's ``ServerErrorMiddleware`` re-raises an exception after any
    ``Exception`` handler runs, so the server would log the original traceback,
    whose message can contain clinical text. Catching it here means only the
    exception class and status are ever logged.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started = completed = False

        async def tracking_send(message: Message) -> None:
            nonlocal started, completed
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                completed = True
            await send(message)

        try:
            await self._app(scope, receive, tracking_send)
        except Exception as exc:
            # The request path is caller-controlled text; log the route template.
            route = getattr(scope.get("route"), "path", None)
            logger.error("unhandled_exception", route=route, **exception_fields(exc))
            if completed:
                return
            if started:
                # Headers are already sent, so no 500 can follow: abort the
                # response without the original exception or its message.
                raise RuntimeError("Response aborted after an unhandled error") from None
            response = JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={
                    "error": "internal_server_error",
                    "message": "An unexpected error occurred. Please try again.",
                },
            )
            await response(scope, receive, send)


app.add_middleware(_SanitisedServerErrors)
app.include_router(cds_hooks.router)
app.include_router(trials_api.router)
app.include_router(calculators_api.router)
app.include_router(care_gaps_api.router)
app.include_router(medrec_api.router)
app.include_router(labs_api.router)


@app.get("/health", response_model=HealthResponse, tags=["Operations"])
async def health() -> HealthResponse:
    """Readiness probe.

    Returns:
        JSON with status=ok and the current timestamp.
    """
    return HealthResponse(status="ok", agent_ready=_agent is not None)


@app.post("/analyze", response_model=AnalyzeResponse, tags=["Clinical Reasoning"])
async def analyze(request: AnalyzeRequest) -> AnalyzeResponse:
    """Run a full clinical reasoning agent pass on the submitted patient context.

    The agent executes the full INTAKE → ENTITY_EXTRACTION → KNOWLEDGE_RETRIEVAL
    → REASONING → SAFETY_CHECK → OUTPUT | ESCALATE state machine.

    Args:
        request: Structured clinical query with FHIR-compatible patient context.

    Returns:
        ClinicalReasoning output with ranked hypotheses, drug interactions,
        confidence scores, evidence chain, and mandatory disclaimer.

    Raises:
        HTTPException 503: If the agent has not been initialised.
        HTTPException 400: If the request scope is violated.
    """
    if _agent is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent not ready. Please retry in a moment.",
        )

    # Out-of-scope queries are rejected before the agent runs (SAFETY.md §3.6).
    # The agent's own INTAKE check keeps its ERROR-state contract for library use.
    try:
        _SCOPE_ENFORCER.check_query_in_scope(request.query)
    except ScopeViolationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    start = time.monotonic()

    query = ClinicalQuery(
        patient_context=request.patient_context,
        query=request.query,
    )

    try:
        import async_timeout  # noqa: F401
    except ImportError:
        pass

    try:
        result = await asyncio.wait_for(
            _agent.run(query),
            timeout=settings.agent_total_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_408_REQUEST_TIMEOUT,
            detail=f"Agent run exceeded {settings.agent_total_timeout_seconds}s hard timeout.",
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    # Persist to audit log (non-blocking, tracked so failures are logged and
    # shutdown drains pending writes)
    schedule_audit_write(result)

    return AnalyzeResponse(
        session_id=result.session_id,
        result=result,
        elapsed_seconds=round(time.monotonic() - start, 3),
    )


@app.post(
    "/drug-interactions",
    response_model=DrugInteractionResponse,
    tags=["Drug Interactions"],
)
async def drug_interactions(request: DrugInteractionRequest) -> DrugInteractionResponse:
    """Check drug-drug interactions for a supplied medication list.

    Each interaction is validated against at least 2 independent data sources
    before being included in the response. Unvalidated interactions are silently
    suppressed per the safety invariant.

    Args:
        request: List of medications to check.

    Returns:
        Validated drug interaction warnings, plus any pair that could not be checked.

    Raises:
        HTTPException 502: If a pair could not be checked and no warning was
            validated, because "0 interactions found" would be false.
    """
    client = DrugInteractionClient()
    unchecked_pairs: list[UncheckedDrugPair] = []
    try:
        warnings = await client.check_interactions(request.medications)
    except InteractionCheckIncompleteError as exc:
        if not exc.warnings:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"Drug interaction check incomplete: {exc}. "
                    "This is not a finding of no interactions."
                ),
            ) from exc
        warnings, unchecked_pairs = exc.warnings, exc.unchecked_pairs
    except Exception as exc:
        logger.error("drug_interaction_endpoint_error", **exception_fields(exc))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Drug interaction service temporarily unavailable.",
        ) from exc

    return DrugInteractionResponse(
        medications_checked=[m.name for m in request.medications],
        interactions_found=len(warnings),
        warnings=warnings,
        unchecked_pairs=unchecked_pairs,
        disclaimer=(
            "Drug interaction data is sourced from public APIs and has NOT been reviewed "
            "by a pharmacist. Always verify with a clinical pharmacist before any "
            "clinical decision."
        ),
    )


def main(argv: Sequence[str] | None = None) -> None:
    """Serve the API with uvicorn; entry point of the ``medagent`` console script.

    Args:
        argv: Command-line arguments; ``None`` reads ``sys.argv``.
    """
    parser = argparse.ArgumentParser(
        prog="medagent",
        description="Serve the medagent-core clinical reasoning API (RESEARCH USE ONLY).",
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="interface to bind (default: 127.0.0.1)"
    )
    parser.add_argument("--port", type=int, default=8000, help="port to listen on (default: 8000)")
    parser.add_argument(
        "--reload", action="store_true", help="restart on code changes (development)"
    )
    args = parser.parse_args(argv)

    import uvicorn

    uvicorn.run("medagent.api.main:app", host=args.host, port=args.port, reload=args.reload)
