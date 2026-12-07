from __future__ import annotations

from collections.abc import Callable

from self_healing_agent.config import Settings
from self_healing_agent.models import (
    ActionStatus,
    ActionType,
    ApprovalStatus,
    FaultRequest,
    FaultScenario,
    PlannedRemediation,
    RiskLevel,
)
from self_healing_agent.orchestrator import SelfHealingAgent


def _inject(agent: SelfHealingAgent, scenario: FaultScenario) -> None:
    agent.inject_fault(FaultRequest(scenario=scenario, reset_telemetry=True))


def test_high_risk_requires_approval_even_when_auto_execute_is_on(
    make_agent: Callable[..., SelfHealingAgent],
) -> None:
    agent = make_agent(
        dry_run=False,
        auto_execute=True,
        auto_execute_max_risk=RiskLevel.HIGH,
    )
    _inject(agent, FaultScenario.BAD_DEPLOY)
    faulty_version = agent.cluster.get_service("notification-service").version

    cycle = agent.cycle()

    assert cycle.action.risk is RiskLevel.HIGH
    assert cycle.action.status is ActionStatus.AWAITING_APPROVAL
    assert cycle.approval is not None
    assert cycle.approval.status is ApprovalStatus.PENDING
    assert agent.cluster.get_service("notification-service").version == faulty_version

    action, approval = agent.approve(cycle.approval.id, decided_by="on-call")

    assert approval.status is ApprovalStatus.APPROVED
    assert action.status is ActionStatus.EXECUTED
    assert agent.cluster.get_service("notification-service").version != faulty_version
    events = {record.event_type for record in agent.list_audit(limit=50)}
    assert {
        "action_proposed",
        "approval_requested",
        "approval_approved",
        "state_snapshot",
        "action_executed",
    } <= events


def test_dry_run_makes_no_cluster_mutation(
    make_agent: Callable[..., SelfHealingAgent],
) -> None:
    agent = make_agent(
        dry_run=True,
        auto_execute=True,
        auto_execute_max_risk=RiskLevel.MEDIUM,
    )
    _inject(agent, FaultScenario.CPU_SATURATION)
    before = agent.cluster.get_service("search-service")

    cycle = agent.cycle()

    after = agent.cluster.get_service("search-service")
    assert cycle.action.status is ActionStatus.DRY_RUN
    assert cycle.action.snapshot is None
    assert before == after
    events = {record.event_type for record in agent.list_audit(limit=50)}
    assert "action_dry_run" in events
    assert "state_snapshot" not in events
    assert "action_executed" not in events


def test_rollback_restores_pre_action_snapshot(
    make_agent: Callable[..., SelfHealingAgent],
) -> None:
    agent = make_agent(
        dry_run=False,
        auto_execute=True,
        auto_execute_max_risk=RiskLevel.MEDIUM,
    )
    _inject(agent, FaultScenario.CPU_SATURATION)

    cycle = agent.cycle()
    executed = cycle.action
    assert executed.status is ActionStatus.EXECUTED
    assert executed.snapshot is not None

    rolled_back = agent.rollback(executed.id, actor="on-call", note="test restore")

    assert rolled_back.status is ActionStatus.ROLLED_BACK
    assert agent.cluster.get_service("search-service") == executed.snapshot.services[
        "search-service"
    ]
    events = {record.event_type for record in agent.list_audit(limit=50)}
    assert "action_rolled_back" in events


class _StubLLMPlanner:
    source = "llm"

    def plan(self, cause, service_state):  # noqa: ANN001, ANN201
        return PlannedRemediation(
            cause_id=cause.id,
            service=cause.service,
            action_type=ActionType.ENABLE_CIRCUIT_BREAKER,
            parameters={},
            rationale="stub LLM proposal",
            source="llm",
        )


def test_llm_proposal_never_auto_executes() -> None:
    settings = Settings(
        _env_file=None,
        database_path=":memory:",
        dry_run=False,
        auto_execute=True,
        auto_execute_max_risk=RiskLevel.HIGH,
    )
    agent = SelfHealingAgent(settings, llm_planner=_StubLLMPlanner())
    try:
        _inject(agent, FaultScenario.CPU_SATURATION)
        cycle = agent.cycle()
        assert cycle.action.status is ActionStatus.AWAITING_APPROVAL
        assert cycle.approval is not None
    finally:
        agent.close()


def test_rollback_does_not_clobber_unrelated_service_changes(
    make_agent: Callable[..., SelfHealingAgent],
) -> None:
    agent = make_agent(
        dry_run=False,
        auto_execute=True,
        auto_execute_max_risk=RiskLevel.MEDIUM,
    )
    _inject(agent, FaultScenario.CPU_SATURATION)
    executed = agent.cycle().action

    agent.inject_fault(
        FaultRequest(
            scenario=FaultScenario.BAD_DEPLOY,
            service="notification-service",
            reset_telemetry=False,
        )
    )
    unrelated_after = agent.cluster.get_service("notification-service")

    agent.rollback(executed.id, actor="on-call")

    assert agent.cluster.get_service("notification-service") == unrelated_after


def test_manual_approval_is_required_when_auto_execute_is_disabled(
    make_agent: Callable[..., SelfHealingAgent],
) -> None:
    agent = make_agent(dry_run=False, auto_execute=False)
    _inject(agent, FaultScenario.CPU_SATURATION)
    before = agent.cluster.get_service("search-service")

    cycle = agent.cycle()

    assert cycle.action.status is ActionStatus.AWAITING_APPROVAL
    assert cycle.approval is not None
    assert agent.cluster.get_service("search-service") == before

    action, approval = agent.reject(
        cycle.approval.id, decided_by="on-call", note="not now"
    )
    assert approval.status is ApprovalStatus.REJECTED
    assert action.status is ActionStatus.REJECTED
    assert agent.cluster.get_service("search-service") == before


def test_action_and_audit_records_are_persisted(
    make_agent: Callable[..., SelfHealingAgent],
) -> None:
    agent = make_agent(dry_run=True)
    _inject(agent, FaultScenario.LATENCY_SPIKE)

    cycle = agent.cycle()

    stored = agent.storage.get_action(cycle.action.id)
    assert stored is not None
    assert stored.id == cycle.action.id
    audit = agent.storage.list_audit(limit=20)
    assert any(record.action_id == cycle.action.id for record in audit)
