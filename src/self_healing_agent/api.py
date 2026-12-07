"""FastAPI surface for ingestion, analysis, approvals, and the demo cluster."""

from __future__ import annotations

import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .config import Settings, get_settings
from .executor import ExecutionError, NotFoundError
from .models import (
    ActionRecord,
    ActionStatus,
    ActorRequest,
    AnalysisResult,
    ApprovalRecord,
    ApprovalStatus,
    AuditRecord,
    CycleResult,
    DecisionRequest,
    FaultRequest,
    FaultResponse,
    IngestResponse,
    Metric,
    MetricBatch,
    ServiceState,
    Span,
    SpanBatch,
)
from .orchestrator import SelfHealingAgent
from .ratelimit import SlidingWindowLimiter

STATIC_DIR = Path(__file__).resolve().parent / "static"
_PROTECTED_PREFIXES = ("/agent", "/approvals", "/actions", "/audit", "/ingest", "/demo")

_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


class HealthResponse(BaseModel):
    status: str
    version: str
    auth_enabled: bool
    dry_run: bool
    auto_execute: bool
    auto_execute_max_risk: str
    llm_available: bool
    services: int


class ApprovalDecisionResponse(BaseModel):
    action: ActionRecord
    approval: ApprovalRecord


def _agent(request: Request) -> SelfHealingAgent:
    return request.app.state.agent


AgentDep = Annotated[SelfHealingAgent, Depends(_agent)]
WindowSeconds = Annotated[int | None, Query(ge=10, le=86_400)]


def create_app(
    settings: Settings | None = None,
    agent: SelfHealingAgent | None = None,
    rate_limit_per_minute: int | None = None,
    max_body_bytes: int | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    owns_agent = agent is None
    agent = agent or SelfHealingAgent(settings)
    rate_limit_per_minute = (
        int(os.getenv("AGENT_RATE_LIMIT_PER_MINUTE", "120"))
        if rate_limit_per_minute is None
        else rate_limit_per_minute
    )
    max_body_bytes = (
        int(os.getenv("AGENT_MAX_BODY_BYTES", "10000000"))
        if max_body_bytes is None
        else max_body_bytes
    )
    rate_limiter = (
        SlidingWindowLimiter(rate_limit_per_minute) if rate_limit_per_minute > 0 else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        if owns_agent:
            agent.close()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=(
            "Observability correlation, root-cause ranking, and human-gated "
            "remediation for distributed systems."
        ),
        lifespan=lifespan,
    )
    app.state.agent = agent
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith(_PROTECTED_PREFIXES) and rate_limiter is not None:
            key = request.client.host if request.client else "unknown"
            allowed, retry_after = rate_limiter.allow(key)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "rate limit exceeded"},
                    headers={"Retry-After": str(int(retry_after) + 1)},
                )

        if request.method in {"POST", "PUT", "PATCH"}:
            raw_length = request.headers.get("content-length")
            if raw_length:
                try:
                    length = int(raw_length)
                except ValueError:
                    return JSONResponse(
                        status_code=400, content={"detail": "invalid Content-Length"}
                    )
                if length > max_body_bytes:
                    return JSONResponse(
                        status_code=413, content={"detail": "request body too large"}
                    )

        if path.startswith(_PROTECTED_PREFIXES) and settings.api_key is not None:
            provided = request.headers.get("x-api-key")
            expected = settings.api_key.get_secret_value()
            if not provided or not secrets.compare_digest(provided, expected):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "missing or invalid X-API-Key"},
                    headers={"WWW-Authenticate": "ApiKey"},
                )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if path in {"/", "/dashboard"} or path.startswith("/static/"):
            response.headers.setdefault("Content-Security-Policy", _CSP)
        return response

    @app.exception_handler(ExecutionError)
    async def _execution_error(_: Request, exc: ExecutionError) -> JSONResponse:
        status_code = 404 if isinstance(exc, NotFoundError) else 409
        return JSONResponse(status_code=status_code, content={"detail": str(exc)})

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/dashboard", status_code=307)

    @app.get("/dashboard", include_in_schema=False)
    def dashboard() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "dashboard.html", media_type="text/html"
        )

    @app.get("/healthz", response_model=HealthResponse, tags=["system"])
    def healthz(request: Request) -> HealthResponse:
        current: SelfHealingAgent = request.app.state.agent
        return HealthResponse(
            status="ok",
            version=__version__,
            auth_enabled=current.settings.api_key is not None,
            dry_run=current.settings.dry_run,
            auto_execute=current.settings.auto_execute,
            auto_execute_max_risk=current.settings.auto_execute_max_risk.value,
            llm_available=current.settings.llm_available(),
            services=len(current.cluster.list_services()),
        )

    @app.post(
        "/ingest/traces",
        response_model=IngestResponse,
        tags=["ingestion"],
        summary="Ingest spans (envelope or bare list)",
    )
    def ingest_traces(
        payload: SpanBatch | list[Span],
        current: AgentDep,
    ) -> IngestResponse:
        spans = payload.spans if isinstance(payload, SpanBatch) else payload
        accepted = current.telemetry.ingest_spans(spans)
        return IngestResponse(
            accepted=accepted,
            total_spans=current.telemetry.span_count,
            total_metrics=current.telemetry.metric_count,
        )

    @app.post(
        "/ingest/metrics",
        response_model=IngestResponse,
        tags=["ingestion"],
        summary="Ingest metrics (envelope or bare list)",
    )
    def ingest_metrics(
        payload: MetricBatch | list[Metric],
        current: AgentDep,
    ) -> IngestResponse:
        metrics = payload.metrics if isinstance(payload, MetricBatch) else payload
        accepted = current.telemetry.ingest_metrics(metrics)
        return IngestResponse(
            accepted=accepted,
            total_spans=current.telemetry.span_count,
            total_metrics=current.telemetry.metric_count,
        )

    @app.post("/agent/analyze", response_model=AnalysisResult, tags=["agent"])
    def analyze(
        current: AgentDep,
        window_seconds: WindowSeconds = None,
    ) -> AnalysisResult:
        return current.analyze(window_seconds)

    @app.post(
        "/agent/cycle",
        response_model=CycleResult,
        response_model_exclude={"action": {"snapshot"}},
        tags=["agent"],
    )
    def cycle(
        current: AgentDep,
        window_seconds: WindowSeconds = None,
    ) -> CycleResult:
        return current.cycle(window_seconds)

    @app.get("/approvals", response_model=list[ApprovalRecord], tags=["safety"])
    def list_approvals(
        current: AgentDep,
        status: Annotated[ApprovalStatus | None, Query()] = None,
    ) -> list[ApprovalRecord]:
        return current.list_approvals(status)

    @app.get(
        "/actions",
        response_model=list[ActionRecord],
        response_model_exclude={"snapshot"},
        tags=["safety"],
    )
    def list_actions(
        current: AgentDep,
        status: Annotated[ActionStatus | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[ActionRecord]:
        return current.list_actions(status=status, limit=limit, offset=offset)

    @app.post(
        "/approvals/{approval_id}/approve",
        response_model=ApprovalDecisionResponse,
        response_model_exclude={"action": {"snapshot"}},
        tags=["safety"],
    )
    def approve(
        approval_id: str,
        current: AgentDep,
        decision: DecisionRequest | None = None,
    ) -> ApprovalDecisionResponse:
        decision = decision or DecisionRequest()
        action, approval = current.approve(
            approval_id, decided_by=decision.decided_by, note=decision.note
        )
        return ApprovalDecisionResponse(action=action, approval=approval)

    @app.post(
        "/approvals/{approval_id}/reject",
        response_model=ApprovalDecisionResponse,
        response_model_exclude={"action": {"snapshot"}},
        tags=["safety"],
    )
    def reject(
        approval_id: str,
        current: AgentDep,
        decision: DecisionRequest | None = None,
    ) -> ApprovalDecisionResponse:
        decision = decision or DecisionRequest()
        action, approval = current.reject(
            approval_id, decided_by=decision.decided_by, note=decision.note
        )
        return ApprovalDecisionResponse(action=action, approval=approval)

    @app.post(
        "/actions/{action_id}/rollback",
        response_model=ActionRecord,
        response_model_exclude={"snapshot"},
        tags=["safety"],
    )
    def rollback(
        action_id: str,
        current: AgentDep,
        request: ActorRequest | None = None,
    ) -> ActionRecord:
        request = request or ActorRequest()
        return current.rollback(action_id, actor=request.actor, note=request.note)

    @app.get("/audit", response_model=list[AuditRecord], tags=["safety"])
    def audit(
        current: AgentDep,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[AuditRecord]:
        return current.list_audit(limit=limit, offset=offset)

    @app.post("/demo/fault", response_model=FaultResponse, tags=["demo"])
    def inject_fault(
        request: FaultRequest,
        current: AgentDep,
    ) -> FaultResponse:
        try:
            return current.inject_fault(request)
        except KeyError as exc:
            raise NotFoundError(str(exc)) from exc

    @app.get("/demo/services", response_model=list[ServiceState], tags=["demo"])
    def demo_services(current: AgentDep) -> list[ServiceState]:
        return current.cluster.list_services()

    return app
