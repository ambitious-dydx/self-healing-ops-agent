from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from self_healing_agent.cluster import DemoCluster
from self_healing_agent.config import Settings
from self_healing_agent.llm import OpenAICompatiblePlanner
from self_healing_agent.models import (
    ActionType,
    CauseType,
    Evidence,
    RiskLevel,
    RootCause,
    ServiceWindowMetrics,
)
from self_healing_agent.planner import RuleBasedPlanner
from self_healing_agent.policy import may_auto_execute, requires_human_approval, risk_for_action


def _cause(cause_type: CauseType) -> RootCause:
    now = datetime.now(UTC)
    metrics = ServiceWindowMetrics(
        service="payment-service",
        window_start=now,
        window_end=now,
        span_count=10,
        error_count=4,
        error_rate=0.4,
        p95_latency_ms=900,
        avg_latency_ms=500,
        saturation=0.8,
        caller_error_rate=0.2,
        callee_error_rate=0.0,
        upstream_propagation_factor=0.4,
        downstream_propagation_factor=0.0,
        anomaly_score=0.7,
    )
    return RootCause(
        id=f"rc-payment-{cause_type.value}",
        service="payment-service",
        cause_type=cause_type,
        score=0.7,
        reasons=["synthetic test cause"],
        evidence=[Evidence(signal="error_rate", value=0.4, detail="synthetic")],
        metrics=metrics,
    )


@pytest.mark.parametrize(
    ("cause_type", "action", "risk"),
    [
        (CauseType.DEPLOYMENT_REGRESSION, ActionType.ROLLBACK_DEPLOYMENT, RiskLevel.HIGH),
        (CauseType.RESOURCE_SATURATION, ActionType.SCALE_SERVICE, RiskLevel.MEDIUM),
        (CauseType.ERROR_BURST, ActionType.RESTART_SERVICE, RiskLevel.MEDIUM),
        (CauseType.LATENCY_DEGRADATION, ActionType.ENABLE_CIRCUIT_BREAKER, RiskLevel.LOW),
        (CauseType.HEALTHY, ActionType.NOOP, RiskLevel.LOW),
    ],
)
def test_rule_planner_maps_cause_to_bounded_action(
    cause_type: CauseType, action: ActionType, risk: RiskLevel
) -> None:
    state = DemoCluster().get_service("payment-service")
    proposal = RuleBasedPlanner().plan(_cause(cause_type), state)
    assert proposal.action_type is action
    assert risk_for_action(proposal.action_type) is risk


def test_high_risk_never_auto_executes() -> None:
    assert requires_human_approval(ActionType.ROLLBACK_DEPLOYMENT)
    assert not may_auto_execute(
        ActionType.ROLLBACK_DEPLOYMENT,
        auto_execute=True,
        max_risk=RiskLevel.HIGH,
    )


def test_medium_risk_auto_executes_only_when_configured() -> None:
    assert not may_auto_execute(
        ActionType.RESTART_SERVICE,
        auto_execute=False,
        max_risk=RiskLevel.HIGH,
    )
    assert not may_auto_execute(
        ActionType.RESTART_SERVICE,
        auto_execute=True,
        max_risk=RiskLevel.LOW,
    )
    assert may_auto_execute(
        ActionType.RESTART_SERVICE,
        auto_execute=True,
        max_risk=RiskLevel.MEDIUM,
    )


def test_llm_can_propose_but_cannot_control_mutation_parameters() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("Bearer ")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"action_type":"scale_service",'
                                '"rationale":"Add capacity for the saturated service.",'
                                '"parameters":{"to_replicas":9999}}'
                            )
                        }
                    }
                ]
            },
        )

    settings = Settings(
        _env_file=None,
        database_path=":memory:",
        llm_enabled=True,
        openai_api_key="test-key-not-real",
        openai_base_url="https://llm.example/v1",
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    planner = OpenAICompatiblePlanner(settings, client=client)
    state = DemoCluster().get_service("payment-service")

    proposal = planner.plan(_cause(CauseType.RESOURCE_SATURATION), state)

    assert proposal is not None
    assert proposal.source == "llm"
    assert proposal.action_type is ActionType.SCALE_SERVICE
    assert proposal.parameters["to_replicas"] == 6  # derived from state, not 9999
    assert risk_for_action(proposal.action_type) is RiskLevel.MEDIUM


def test_llm_failure_returns_none_so_rule_planner_can_fallback() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "provider unavailable"})

    settings = Settings(
        _env_file=None,
        database_path=":memory:",
        llm_enabled=True,
        openai_api_key="test-key-not-real",
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    planner = OpenAICompatiblePlanner(settings, client=client)

    assert planner.plan(_cause(CauseType.ERROR_BURST), None) is None
    assert planner.last_error is not None
