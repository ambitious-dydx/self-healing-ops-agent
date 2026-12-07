"""Domain models shared by ingestion, correlation, planning, and execution."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""

    return datetime.now(UTC)


class CauseType(StrEnum):
    ERROR_BURST = "error_burst"
    LATENCY_DEGRADATION = "latency_degradation"
    RESOURCE_SATURATION = "resource_saturation"
    DEPLOYMENT_REGRESSION = "deployment_regression"
    HEALTHY = "healthy"


class ActionType(StrEnum):
    RESTART_SERVICE = "restart_service"
    SCALE_SERVICE = "scale_service"
    ROLLBACK_DEPLOYMENT = "rollback_deployment"
    ENABLE_CIRCUIT_BREAKER = "enable_circuit_breaker"
    NOOP = "noop"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @property
    def rank(self) -> int:
        return {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}[self]


class ActionStatus(StrEnum):
    PROPOSED = "proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    DRY_RUN = "dry_run"
    EXECUTED = "executed"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class FaultScenario(StrEnum):
    LATENCY_SPIKE = "latency_spike"
    ERROR_BURST = "error_burst"
    CPU_SATURATION = "cpu_saturation"
    BAD_DEPLOY = "bad_deploy"


# ---------------------------------------------------------------------------
# Observability ingestion
# ---------------------------------------------------------------------------


class Span(BaseModel):
    """A single distributed trace span."""

    model_config = ConfigDict(extra="ignore")

    trace_id: str = Field(min_length=1)
    span_id: str = Field(min_length=1)
    parent_span_id: str | None = None
    service: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    start_time: datetime
    duration_ms: float = Field(ge=0)
    status: str = "ok"
    error: str | None = None
    attributes: dict[str, str] = Field(default_factory=dict)

    def is_error(self) -> bool:
        if self.error:
            return True
        return self.status.strip().lower() in {"error", "failed", "failure", "fault"}


class Metric(BaseModel):
    """A point-in-time service metric."""

    model_config = ConfigDict(extra="ignore")

    service: str = Field(min_length=1)
    name: str = Field(min_length=1)
    value: float
    timestamp: datetime
    labels: dict[str, str] = Field(default_factory=dict)


class SpanBatch(BaseModel):
    spans: list[Span] = Field(min_length=1)


class MetricBatch(BaseModel):
    metrics: list[Metric] = Field(min_length=1)


class IngestResponse(BaseModel):
    accepted: int
    total_spans: int = 0
    total_metrics: int = 0


# ---------------------------------------------------------------------------
# Correlation
# ---------------------------------------------------------------------------


class Evidence(BaseModel):
    signal: str
    value: float | int | str
    detail: str


class ServiceWindowMetrics(BaseModel):
    service: str
    window_start: datetime
    window_end: datetime
    span_count: int
    error_count: int
    error_rate: float
    p95_latency_ms: float
    avg_latency_ms: float
    saturation: float
    caller_error_rate: float
    callee_error_rate: float
    upstream_propagation_factor: float
    downstream_propagation_factor: float
    anomaly_score: float


class RootCause(BaseModel):
    id: str
    service: str
    cause_type: CauseType
    score: float
    reasons: list[str]
    evidence: list[Evidence]
    metrics: ServiceWindowMetrics


class AnalysisResult(BaseModel):
    generated_at: datetime
    window_start: datetime
    window_end: datetime
    window_seconds: int
    services_analyzed: int
    root_causes: list[RootCause]
    service_metrics: list[ServiceWindowMetrics]
    summary: str


# ---------------------------------------------------------------------------
# Demo cluster
# ---------------------------------------------------------------------------


class ServiceState(BaseModel):
    name: str
    replicas: int = Field(ge=0)
    version: str
    previous_version: str | None = None
    cpu: float = Field(ge=0, le=1)
    error_rate: float = Field(ge=0, le=1)
    latency_ms: float = Field(ge=0)
    circuit_breaker_open: bool = False
    status: str = "healthy"
    updated_at: datetime = Field(default_factory=utc_now)


class ClusterSnapshot(BaseModel):
    taken_at: datetime = Field(default_factory=utc_now)
    services: dict[str, ServiceState]


class FaultRequest(BaseModel):
    scenario: FaultScenario
    service: str | None = None
    seed_telemetry: bool = True
    reset_telemetry: bool = False


class FaultResponse(BaseModel):
    scenario: FaultScenario
    service: str
    before: ServiceState
    after: ServiceState
    seeded_spans: int
    seeded_metrics: int


# ---------------------------------------------------------------------------
# Remediation and safety
# ---------------------------------------------------------------------------


class PlannedRemediation(BaseModel):
    cause_id: str
    service: str
    action_type: ActionType
    parameters: dict[str, Any] = Field(default_factory=dict)
    rationale: str
    source: str = "rules"


class ActionRecord(BaseModel):
    id: str
    service: str
    cause_id: str | None = None
    cause_type: CauseType | None = None
    action_type: ActionType
    risk: RiskLevel
    status: ActionStatus
    dry_run: bool
    rationale: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    snapshot: ClusterSnapshot | None = None
    result: dict[str, Any] | None = None
    source: str = "rules"
    created_at: datetime
    executed_at: datetime | None = None
    rolled_back_at: datetime | None = None


class ApprovalRecord(BaseModel):
    id: str
    action_id: str
    status: ApprovalStatus
    requested_at: datetime
    decided_at: datetime | None = None
    decided_by: str | None = None
    note: str | None = None


class AuditRecord(BaseModel):
    id: int
    timestamp: datetime
    event_type: str
    action_id: str | None = None
    approval_id: str | None = None
    actor: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class CycleResult(BaseModel):
    analysis: AnalysisResult
    cause: RootCause
    proposal: PlannedRemediation
    action: ActionRecord
    approval: ApprovalRecord | None = None


class DecisionRequest(BaseModel):
    decided_by: str = Field(default="operator", min_length=1)
    note: str | None = None


class ActorRequest(BaseModel):
    actor: str = Field(default="operator", min_length=1)
    note: str | None = None
