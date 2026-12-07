"""Fault injection plus synthetic observability evidence for the demo cluster."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from .cluster import DemoCluster
from .models import (
    FaultRequest,
    FaultResponse,
    FaultScenario,
    Metric,
    Span,
    utc_now,
)
from .telemetry import TelemetryStore

DEFAULT_FAULT_SERVICE: dict[FaultScenario, str] = {
    FaultScenario.LATENCY_SPIKE: "payment-service",
    FaultScenario.ERROR_BURST: "inventory-service",
    FaultScenario.CPU_SATURATION: "search-service",
    FaultScenario.BAD_DEPLOY: "notification-service",
}

_OPERATIONS = {
    "api-gateway": "GET /api/v1/request",
    "checkout-service": "POST /checkout",
    "payment-service": "POST /payments/charge",
    "inventory-service": "GET /inventory/reserve",
    "search-service": "GET /search",
    "notification-service": "POST /notifications/send",
}

_TARGET_LATENCY = {
    FaultScenario.LATENCY_SPIKE: 1850.0,
    FaultScenario.ERROR_BURST: 420.0,
    FaultScenario.CPU_SATURATION: 950.0,
    FaultScenario.BAD_DEPLOY: 700.0,
}

_TARGET_ERRORS = {
    FaultScenario.LATENCY_SPIKE: 1,
    FaultScenario.ERROR_BURST: 10,
    FaultScenario.CPU_SATURATION: 4,
    FaultScenario.BAD_DEPLOY: 9,
}


class DemoFaultInjector:
    def __init__(self, cluster: DemoCluster, telemetry: TelemetryStore) -> None:
        self.cluster = cluster
        self.telemetry = telemetry

    def inject(self, request: FaultRequest) -> FaultResponse:
        service = request.service or DEFAULT_FAULT_SERVICE[request.scenario]
        if not self.cluster.has_service(service):
            raise KeyError(f"unknown service: {service}")

        if request.reset_telemetry:
            self.telemetry.clear()

        before, after = self.cluster.inject_fault(request.scenario, service)
        seeded_spans = 0
        seeded_metrics = 0
        if request.seed_telemetry:
            spans, metrics = self._evidence(request.scenario, service)
            seeded_spans = self.telemetry.ingest_spans(spans)
            seeded_metrics = self.telemetry.ingest_metrics(metrics)

        return FaultResponse(
            scenario=request.scenario,
            service=service,
            before=before,
            after=after,
            seeded_spans=seeded_spans,
            seeded_metrics=seeded_metrics,
        )

    def _evidence(
        self, scenario: FaultScenario, target: str
    ) -> tuple[list[Span], list[Metric]]:
        path = self.cluster.path_between("api-gateway", target)
        now = utc_now()
        target_latency = _TARGET_LATENCY[scenario]
        target_errors = _TARGET_ERRORS[scenario]
        spans: list[Span] = []
        metrics: list[Metric] = []
        trace_count = 12

        target_state = self.cluster.get_service(target)

        for trace_number in range(trace_count):
            trace_id = f"demo-{scenario.value}-{uuid4().hex[:12]}"
            base = now - timedelta(seconds=(trace_count - 1 - trace_number) * 5)
            parent_span_id: str | None = None
            for path_index, service in enumerate(path):
                distance_from_target = len(path) - 1 - path_index
                is_target = service == target
                duration = target_latency + distance_from_target * 25.0
                if not is_target:
                    duration += 10.0
                error = trace_number < target_errors
                if not is_target:
                    # Errors propagate to a subset of callers rather than all of
                    # them, which keeps the origin's error rate highest.
                    error = error and trace_number < max(1, target_errors // 2)
                span_id = uuid4().hex[:16]
                spans.append(
                    Span(
                        trace_id=trace_id,
                        span_id=span_id,
                        parent_span_id=parent_span_id,
                        service=service,
                        operation=_OPERATIONS.get(service, f"call {service}"),
                        start_time=base + timedelta(milliseconds=path_index * 3),
                        duration_ms=round(duration, 2),
                        status="error" if error else "ok",
                        error=(
                            f"injected {scenario.value} fault at {target}"
                            if error and is_target
                            else ("downstream dependency failed" if error else None)
                        ),
                        attributes={"demo": "true", "scenario": scenario.value},
                    )
                )
                parent_span_id = span_id

            metrics.extend(
                [
                    Metric(
                        service=target,
                        name="latency_p95_ms",
                        value=target_latency,
                        timestamp=now,
                        labels={"scenario": scenario.value},
                    ),
                    Metric(
                        service=target,
                        name="error_rate",
                        value=round(target_errors / trace_count, 4),
                        timestamp=now,
                        labels={"scenario": scenario.value},
                    ),
                    Metric(
                        service=target,
                        name="cpu_utilization",
                        value=target_state.cpu,
                        timestamp=now,
                        labels={"scenario": scenario.value},
                    ),
                ]
            )
            for service in path[:-1]:
                caller_state = self.cluster.get_service(service)
                metrics.extend(
                    [
                        Metric(
                            service=service,
                            name="latency_p95_ms",
                            value=round(target_latency * 1.05, 2),
                            timestamp=now,
                            labels={"scenario": scenario.value, "role": "caller"},
                        ),
                        Metric(
                            service=service,
                            name="error_rate",
                            value=0.30 if scenario is not FaultScenario.LATENCY_SPIKE else 0.08,
                            timestamp=now,
                            labels={"scenario": scenario.value, "role": "caller"},
                        ),
                        Metric(
                            service=service,
                            name="cpu_utilization",
                            value=caller_state.cpu,
                            timestamp=now,
                            labels={"scenario": scenario.value, "role": "caller"},
                        ),
                    ]
                )

        if scenario is FaultScenario.BAD_DEPLOY:
            metrics.append(
                Metric(
                    service=target,
                    name="deployment_changed",
                    value=1.0,
                    timestamp=now,
                    labels={
                        "version": target_state.version,
                        "previous_version": target_state.previous_version or "unknown",
                    },
                )
            )

        return spans, metrics
