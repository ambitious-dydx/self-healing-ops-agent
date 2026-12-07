"""Domain models shared by ingestion, correlation, planning, and execution."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utc_now() -> datetime:
    """Return an aware UTC timestamp."""

    return datetime.now(UTC)


def _bounded_mapping(
    value: dict[str, str], key_limit: int = 128, value_limit: int = 512
) -> dict[str, str]:
    for key, item in value.items():
        if len(key) > key_limit or len(item) > value_limit:
            raise ValueError(
                f"mapping keys must be <= {key_limit} chars and values <= {value_limit} chars"
            )
    return value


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

    trace_id: str = Field(min_length=1, max_length=128)
    span_id: str = Field(min_length=1, max_length=128)
    parent_span_id: str | None = Field(default=None, max_length=128)
    service: str = Field(min_length=1, max_length=128)
    operation: str = Field(min_length=1, max_length=256)
    start_time: datetime
    duration_ms: float = Field(ge=0, le=3_600_000, allow_inf_nan=False)
    status: str = Field(default="ok", max_length=64)
    error: str | None = Field(default=None, max_length=2000)
    attributes: dict[str, str] = Field(default_factory=dict, max_length=64)

    @field_validator("attributes")
    @classmethod
    def _bounded_attributes(cls, value: dict[str, str]) -> dict[str, str]:
        return _bounded_mapping(value)

    def is_error(self) -> bool:
        if self.error:
            return True
        return self.status.strip().lower() in {"error", "failed", "failure", "fault"}


class Metric(BaseModel):
    """A point-in-time service metric."""

    model_config = ConfigDict(extra="ignore")

    service: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=128)
    value: float = Field(allow_inf_nan=False)
    timestamp: datetime
    labels: dict[str, str] = Field(default_factory=dict, max_length=64)

    @field_validator("labels")
    @classmethod
    def _bounded_labels(cls, value: dict[str, str]) -> dict[str, str]:
        return _bounded_mapping(value)


class SpanBatch(BaseModel):
    spans: list[Span] = Field(min_length=1, max_length=1000)


class MetricBatch(BaseModel):
    metrics: list[Metric] = Field(min_length=1, max_length=5000)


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
    name: str = Field(min_length=1, max_length=128)
    replicas: int = Field(ge=0, le=10_000)
    version: str = Field(min_length=1, max_length=64)
    previous_version: str | None = Field(default=None, max_length=64)
    cpu: float = Field(ge=0, le=1, allow_inf_nan=False)
    error_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    latency_ms: float = Field(ge=0, le=3_600_000, allow_inf_nan=False)
    circuit_breaker_open: bool = False
    status: str = Field(default="healthy", max_length=64)
    updated_at: datetime = Field(default_factory=utc_now)


class ClusterSnapshot(BaseModel):
    taken_at: datetime = Field(default_factory=utc_now)
    services: dict[str, ServiceState]


class FaultRequest(BaseModel):
    scenario: FaultScenario
    service: str | None = Field(default=None, max_length=128)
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
    cause_id: str = Field(max_length=128)
    service: str = Field(max_length=128)
    action_type: ActionType
    parameters: dict[str, Any] = Field(default_factory=dict, max_length=32)
    rationale: str = Field(max_length=2000)
    source: str = Field(default="rules", max_length=64)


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
    decided_by: str = Field(default="operator", min_length=1, max_length=128)
    note: str | None = Field(default=None, max_length=2000)


class ActorRequest(BaseModel):
    actor: str = Field(default="operator", min_length=1, max_length=128)
    note: str | None = Field(default=None, max_length=2000)
