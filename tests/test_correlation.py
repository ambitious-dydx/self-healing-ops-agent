from __future__ import annotations

import pytest

from self_healing_agent.cluster import DemoCluster
from self_healing_agent.correlation import CorrelationEngine
from self_healing_agent.demo import DemoFaultInjector
from self_healing_agent.models import CauseType, FaultRequest, FaultScenario
from self_healing_agent.telemetry import TelemetryStore


@pytest.mark.parametrize(
    ("scenario", "expected_service", "expected_type", "evidence_signal"),
    [
        (
            FaultScenario.LATENCY_SPIKE,
            "payment-service",
            CauseType.LATENCY_DEGRADATION,
            "p95_latency_ms",
        ),
        (
            FaultScenario.ERROR_BURST,
            "inventory-service",
            CauseType.ERROR_BURST,
            "error_rate",
        ),
        (
            FaultScenario.CPU_SATURATION,
            "search-service",
            CauseType.RESOURCE_SATURATION,
            "saturation",
        ),
        (
            FaultScenario.BAD_DEPLOY,
            "notification-service",
            CauseType.DEPLOYMENT_REGRESSION,
            "deployment_change",
        ),
    ],
)
def test_ranks_each_fault_scenario_as_primary_root_cause(
    scenario: FaultScenario,
    expected_service: str,
    expected_type: CauseType,
    evidence_signal: str,
) -> None:
    cluster = DemoCluster()
    telemetry = TelemetryStore()
    injector = DemoFaultInjector(cluster, telemetry)
    injector.inject(FaultRequest(scenario=scenario, reset_telemetry=True))

    analysis = CorrelationEngine().analyze(
        telemetry.spans, telemetry.metrics, window_seconds=300
    )

    top = analysis.root_causes[0]
    assert top.service == expected_service
    assert top.cause_type is expected_type
    assert top.score > 0
    assert top.score > analysis.root_causes[1].score
    assert evidence_signal in {item.signal for item in top.evidence}
    assert top.metrics.downstream_propagation_factor == 0.0
    assert top.reasons


def test_healthy_input_has_no_anomalous_root_cause() -> None:
    analysis = CorrelationEngine().analyze([], [], window_seconds=300)
    assert analysis.services_analyzed == 0
    assert analysis.root_causes[0].cause_type is CauseType.HEALTHY
    assert analysis.root_causes[0].score == 0


def test_caller_is_penalised_when_callee_is_the_origin() -> None:
    cluster = DemoCluster()
    telemetry = TelemetryStore()
    DemoFaultInjector(cluster, telemetry).inject(
        FaultRequest(scenario=FaultScenario.ERROR_BURST, reset_telemetry=True)
    )

    analysis = CorrelationEngine().analyze(telemetry.spans, telemetry.metrics, 300)
    by_service = {cause.service: cause for cause in analysis.root_causes}

    assert by_service["inventory-service"].score > by_service["checkout-service"].score
    assert (
        by_service["checkout-service"].metrics.downstream_propagation_factor
        > by_service["inventory-service"].metrics.downstream_propagation_factor
    )
