"""Application service that wires correlation, planning, and guarded execution."""

from __future__ import annotations

from .cluster import DemoCluster
from .config import Settings, get_settings
from .correlation import CorrelationEngine
from .demo import DemoFaultInjector
from .executor import RemediationExecutor
from .llm import OpenAICompatiblePlanner
from .models import (
    ActionRecord,
    ActionStatus,
    AnalysisResult,
    ApprovalRecord,
    ApprovalStatus,
    AuditRecord,
    CycleResult,
    FaultRequest,
    FaultResponse,
    PlannedRemediation,
    RootCause,
    ServiceState,
)
from .planner import RuleBasedPlanner
from .storage import Storage
from .telemetry import TelemetryStore


class SelfHealingAgent:
    def __init__(
        self,
        settings: Settings | None = None,
        *,
        telemetry: TelemetryStore | None = None,
        cluster: DemoCluster | None = None,
        storage: Storage | None = None,
        correlation: CorrelationEngine | None = None,
        planner: RuleBasedPlanner | None = None,
        llm_planner: OpenAICompatiblePlanner | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.telemetry = telemetry or TelemetryStore()
        self.cluster = cluster or DemoCluster()
        self.storage = storage or Storage(self.settings.database_path)
        self.correlation = correlation or CorrelationEngine()
        self.planner = planner or RuleBasedPlanner()
        if llm_planner is not None:
            self.llm_planner = llm_planner
        elif self.settings.llm_available():
            self.llm_planner = OpenAICompatiblePlanner(self.settings)
        else:
            self.llm_planner = None
        self.executor = RemediationExecutor(
            self.cluster, self.storage, self.settings
        )
        self.fault_injector = DemoFaultInjector(self.cluster, self.telemetry)

    # ------------------------------------------------------------------
    # Analysis and cycle
    # ------------------------------------------------------------------
    def analyze(self, window_seconds: int | None = None) -> AnalysisResult:
        window = window_seconds or self.settings.correlation_window_seconds
        return self.correlation.analyze(
            self.telemetry.spans, self.telemetry.metrics, window_seconds=window
        )

    def cycle(
        self, window_seconds: int | None = None, actor: str = "agent"
    ) -> CycleResult:
        analysis = self.analyze(window_seconds)
        cause = analysis.root_causes[0]
        state = self._service_state(cause)
        proposal = self._plan(cause, state)
        action, approval = self.executor.submit(proposal, cause, actor=actor)
        return CycleResult(
            analysis=analysis,
            cause=cause,
            proposal=proposal,
            action=action,
            approval=approval,
        )

    def _plan(
        self, cause: RootCause, state: ServiceState | None
    ) -> PlannedRemediation:
        if self.llm_planner is not None:
            proposal = self.llm_planner.plan(cause, state)
            if proposal is not None:
                return proposal
        return self.planner.plan(cause, state)

    def _service_state(self, cause: RootCause) -> ServiceState | None:
        try:
            return self.cluster.get_service(cause.service)
        except KeyError:
            return None

    # ------------------------------------------------------------------
    # Safety operations
    # ------------------------------------------------------------------
    def approve(
        self, approval_id: str, decided_by: str = "operator", note: str | None = None
    ) -> tuple[ActionRecord, ApprovalRecord]:
        return self.executor.decide(
            approval_id, approve=True, decided_by=decided_by, note=note
        )

    def reject(
        self, approval_id: str, decided_by: str = "operator", note: str | None = None
    ) -> tuple[ActionRecord, ApprovalRecord]:
        return self.executor.decide(
            approval_id, approve=False, decided_by=decided_by, note=note
        )

    def rollback(
        self, action_id: str, actor: str = "operator", note: str | None = None
    ) -> ActionRecord:
        return self.executor.rollback(action_id, actor=actor, note=note)

    def list_approvals(
        self,
        status: ApprovalStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ApprovalRecord]:
        return self.storage.list_approvals(status=status, limit=limit, offset=offset)

    def list_actions(
        self,
        status: ActionStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ActionRecord]:
        return self.storage.list_actions(limit=limit, offset=offset, status=status)

    def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditRecord]:
        return self.storage.list_audit(limit=limit, offset=offset)

    # ------------------------------------------------------------------
    # Demo
    # ------------------------------------------------------------------
    def inject_fault(self, request: FaultRequest) -> FaultResponse:
        return self.fault_injector.inject(request)

    def close(self) -> None:
        self.storage.close()
