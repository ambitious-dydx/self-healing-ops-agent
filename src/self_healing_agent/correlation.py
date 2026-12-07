"""Deterministic correlation and root-cause ranking.

Signals are grouped by service in one recent time window. A service's own error,
latency, saturation, and deployment signals form its local anomaly. Dependency
direction is caller -> callee: pressure from callees makes a service less likely
to be the origin, while degraded callers are treated as blast-radius evidence.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from .models import (
    AnalysisResult,
    CauseType,
    Evidence,
    Metric,
    RootCause,
    ServiceWindowMetrics,
    Span,
    utc_now,
)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * percentile
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    weight = rank - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _normalise_metric(value: float) -> float:
    """Normalise percent-style metrics and clamp ratios into [0, 1]."""

    normalised = value / 100.0 if value > 1.0 else value
    return _clamp(normalised)


def _latest_metrics(metrics: list[Metric]) -> dict[str, Metric]:
    latest: dict[str, Metric] = {}
    for metric in metrics:
        key = metric.name.lower()
        current = latest.get(key)
        if current is None or _aware(metric.timestamp) >= _aware(current.timestamp):
            latest[key] = metric
    return latest


def _saturation(latest: dict[str, Metric]) -> tuple[float, str | None]:
    best = 0.0
    best_name: str | None = None
    keywords = ("cpu", "saturation", "utilization", "utilisation", "load", "memory", "queue")
    for name, metric in latest.items():
        if any(keyword in name for keyword in keywords):
            value = _normalise_metric(metric.value)
            if value > best:
                best = value
                best_name = metric.name
    return best, best_name


def _deployment_signal(latest: dict[str, Metric]) -> tuple[float, str | None]:
    for name, metric in latest.items():
        if "deploy" in name and metric.value > 0:
            version = (
                metric.labels.get("version")
                or metric.labels.get("deployment")
                or metric.labels.get("revision")
            )
            return 1.0, version
    return 0.0, None


def _empty_result(window_seconds: int, now: datetime) -> AnalysisResult:
    reference = _aware(now)
    start = reference - timedelta(seconds=window_seconds)
    metrics = ServiceWindowMetrics(
        service="system",
        window_start=start,
        window_end=reference,
        span_count=0,
        error_count=0,
        error_rate=0.0,
        p95_latency_ms=0.0,
        avg_latency_ms=0.0,
        saturation=0.0,
        caller_error_rate=0.0,
        callee_error_rate=0.0,
        upstream_propagation_factor=0.0,
        downstream_propagation_factor=0.0,
        anomaly_score=0.0,
    )
    cause = RootCause(
        id="rc-system-healthy",
        service="system",
        cause_type=CauseType.HEALTHY,
        score=0.0,
        reasons=["No spans or metrics have been ingested yet."],
        evidence=[Evidence(signal="telemetry", value=0, detail="No telemetry in the store")],
        metrics=metrics,
    )
    return AnalysisResult(
        generated_at=reference,
        window_start=start,
        window_end=reference,
        window_seconds=window_seconds,
        services_analyzed=0,
        root_causes=[cause],
        service_metrics=[],
        summary="No telemetry available; no remediation is warranted.",
    )


class CorrelationEngine:
    def analyze(
        self,
        spans: list[Span],
        metrics: list[Metric],
        window_seconds: int = 300,
        now: datetime | None = None,
    ) -> AnalysisResult:
        window_seconds = max(1, int(window_seconds))
        all_timestamps = [_aware(span.start_time) for span in spans]
        all_timestamps.extend(_aware(metric.timestamp) for metric in metrics)
        if not all_timestamps:
            return _empty_result(window_seconds, now or utc_now())

        reference = _aware(now) if now else max(all_timestamps)
        window_start = reference - timedelta(seconds=window_seconds)
        window_end = reference

        spans = [
            span
            for span in spans
            if window_start <= _aware(span.start_time) <= window_end
        ]
        metrics = [
            metric
            for metric in metrics
            if window_start <= _aware(metric.timestamp) <= window_end
        ]

        services: set[str] = {span.service for span in spans}
        services.update(metric.service for metric in metrics)

        edges: dict[str, set[str]] = defaultdict(set)
        span_index = {(span.trace_id, span.span_id): span for span in spans}
        for span in spans:
            if not span.parent_span_id:
                continue
            parent = span_index.get((span.trace_id, span.parent_span_id))
            if parent and parent.service != span.service:
                edges[parent.service].add(span.service)
                services.update({parent.service, span.service})

        callers: dict[str, set[str]] = defaultdict(set)
        for caller, callees in edges.items():
            for callee in callees:
                callers[callee].add(caller)

        spans_by_service: dict[str, list[Span]] = defaultdict(list)
        for span in spans:
            spans_by_service[span.service].append(span)

        metrics_by_service: dict[str, list[Metric]] = defaultdict(list)
        for metric in metrics:
            metrics_by_service[metric.service].append(metric)

        # First pass: local signals, independent of the dependency graph.
        local: dict[str, dict[str, Any]] = {}
        for service in sorted(services):
            service_spans = spans_by_service.get(service, [])
            service_metrics = metrics_by_service.get(service, [])
            latest = _latest_metrics(service_metrics)

            span_count = len(service_spans)
            error_count = sum(1 for span in service_spans if span.is_error())
            span_error_rate = error_count / span_count if span_count else 0.0
            metric_error = latest.get("error_rate")
            metric_error_rate = (
                _normalise_metric(metric_error.value) if metric_error else 0.0
            )
            error_rate = _clamp(max(span_error_rate, metric_error_rate))

            durations = [span.duration_ms for span in service_spans]
            span_p95 = _percentile(durations, 0.95)
            metric_latency = latest.get("latency_p95_ms") or latest.get("p95_latency_ms")
            p95_latency = max(span_p95, metric_latency.value if metric_latency else 0.0)
            avg_latency = statistics.fmean(durations) if durations else 0.0

            saturation, saturation_source = _saturation(latest)
            deploy_signal, deploy_version = _deployment_signal(latest)

            local[service] = {
                "span_count": span_count,
                "error_count": error_count,
                "error_rate": error_rate,
                "p95_latency_ms": p95_latency,
                "avg_latency_ms": avg_latency,
                "saturation": saturation,
                "saturation_source": saturation_source,
                "deploy_signal": deploy_signal,
                "deploy_version": deploy_version,
            }

        p95_values = [
            data["p95_latency_ms"]
            for data in local.values()
            if data["span_count"] > 0 and data["p95_latency_ms"] > 0
        ]
        median_p95 = statistics.median(p95_values) if p95_values else 0.0

        for data in local.values():
            p95 = data["p95_latency_ms"]
            if median_p95 > 0:
                ratio = p95 / median_p95
                relative_severity = _clamp((ratio - 1.0) / 6.0)
            else:
                ratio = 0.0
                relative_severity = 0.0
            absolute_severity = _clamp((p95 - 300.0) / 1700.0)
            data["latency_ratio"] = ratio
            data["latency_severity"] = max(relative_severity, absolute_severity)
            data["error_severity"] = _clamp(data["error_rate"])
            data["saturation_severity"] = _clamp(data["saturation"])
            data["raw_anomaly"] = _clamp(
                0.55 * data["error_severity"]
                + 0.30 * data["latency_severity"]
                + 0.15 * data["saturation_severity"]
                + 0.10 * data["deploy_signal"]
            )

        service_metrics: list[ServiceWindowMetrics] = []
        causes: list[RootCause] = []
        for service in sorted(services):
            data = local[service]
            caller_services = sorted(callers.get(service, set()))
            callee_services = sorted(edges.get(service, set()))
            caller_anomaly = max(
                (local[name]["raw_anomaly"] for name in caller_services), default=0.0
            )
            callee_anomaly = max(
                (local[name]["raw_anomaly"] for name in callee_services), default=0.0
            )
            caller_error_rate = max(
                (local[name]["error_rate"] for name in caller_services), default=0.0
            )
            callee_error_rate = max(
                (local[name]["error_rate"] for name in callee_services), default=0.0
            )

            own_anomaly = data["raw_anomaly"]
            denominator = max(own_anomaly, 0.05)
            upstream_factor = _clamp(caller_anomaly / denominator)
            downstream_factor = _clamp(callee_anomaly / denominator)
            score = _clamp(
                own_anomaly + 0.08 * upstream_factor - 0.35 * downstream_factor,
                high=1.25,
            )

            cause_type = self._cause_type(data, score)
            metrics_model = ServiceWindowMetrics(
                service=service,
                window_start=window_start,
                window_end=window_end,
                span_count=data["span_count"],
                error_count=data["error_count"],
                error_rate=round(data["error_rate"], 4),
                p95_latency_ms=round(data["p95_latency_ms"], 2),
                avg_latency_ms=round(data["avg_latency_ms"], 2),
                saturation=round(data["saturation"], 4),
                caller_error_rate=round(caller_error_rate, 4),
                callee_error_rate=round(callee_error_rate, 4),
                upstream_propagation_factor=round(upstream_factor, 4),
                downstream_propagation_factor=round(downstream_factor, 4),
                anomaly_score=round(score, 4),
            )
            reasons, evidence = self._explain(
                service=service,
                data=data,
                cause_type=cause_type,
                caller_services=caller_services,
                callee_services=callee_services,
                caller_error_rate=caller_error_rate,
                callee_error_rate=callee_error_rate,
                upstream_factor=upstream_factor,
                downstream_factor=downstream_factor,
            )
            service_metrics.append(metrics_model)
            causes.append(
                RootCause(
                    id=f"rc-{service}-{cause_type.value}",
                    service=service,
                    cause_type=cause_type,
                    score=round(score, 4),
                    reasons=reasons,
                    evidence=evidence,
                    metrics=metrics_model,
                )
            )

        causes.sort(key=lambda cause: (-cause.score, cause.service))
        service_metrics.sort(key=lambda item: (-item.anomaly_score, item.service))

        top = causes[0] if causes else None
        if top and top.cause_type is not CauseType.HEALTHY:
            summary = (
                f"Most likely origin: {top.service} ({top.cause_type.value}, "
                f"score {top.score:.2f}). {len(causes)} services analyzed."
            )
        else:
            summary = f"No significant anomaly detected across {len(causes)} services."

        return AnalysisResult(
            generated_at=reference,
            window_start=window_start,
            window_end=window_end,
            window_seconds=window_seconds,
            services_analyzed=len(services),
            root_causes=causes,
            service_metrics=service_metrics,
            summary=summary,
        )

    @staticmethod
    def _cause_type(data: dict[str, Any], score: float) -> CauseType:
        if data["deploy_signal"] >= 0.5 and (
            data["error_rate"] >= 0.10 or data["saturation"] >= 0.60
        ):
            return CauseType.DEPLOYMENT_REGRESSION
        if data["saturation"] >= 0.75:
            return CauseType.RESOURCE_SATURATION
        if data["error_rate"] >= 0.25:
            return CauseType.ERROR_BURST
        if data["latency_severity"] >= 0.50 and data["p95_latency_ms"] >= 400:
            return CauseType.LATENCY_DEGRADATION
        if score >= 0.20:
            return CauseType.LATENCY_DEGRADATION
        return CauseType.HEALTHY

    @staticmethod
    def _explain(
        *,
        service: str,
        data: dict[str, Any],
        cause_type: CauseType,
        caller_services: list[str],
        callee_services: list[str],
        caller_error_rate: float,
        callee_error_rate: float,
        upstream_factor: float,
        downstream_factor: float,
    ) -> tuple[list[str], list[Evidence]]:
        reasons: list[str] = []
        evidence: list[Evidence] = [
            Evidence(
                signal="span_count",
                value=data["span_count"],
                detail=f"{data['span_count']} spans observed for {service} in the window",
            )
        ]

        if data["error_count"]:
            reasons.append(
                f"{service} has a {data['error_rate']:.0%} span error rate "
                f"({data['error_count']}/{data['span_count']})."
            )
            evidence.append(
                Evidence(
                    signal="error_rate",
                    value=round(data["error_rate"], 4),
                    detail="Share of spans with error status or error text",
                )
            )

        if data["p95_latency_ms"] >= 300:
            reasons.append(
                f"p95 latency is {data['p95_latency_ms']:.0f} ms "
                f"({data['latency_ratio']:.1f}x the median service p95)."
            )
            evidence.append(
                Evidence(
                    signal="p95_latency_ms",
                    value=round(data["p95_latency_ms"], 2),
                    detail="95th percentile span duration",
                )
            )

        if data["saturation"] >= 0.60:
            reasons.append(
                f"Resource saturation is {data['saturation']:.2f} "
                f"({data['saturation_source'] or 'resource metric'})."
            )
            evidence.append(
                Evidence(
                    signal="saturation",
                    value=round(data["saturation"], 4),
                    detail=data["saturation_source"] or "Normalised saturation metric",
                )
            )

        if data["deploy_signal"]:
            version = data["deploy_version"] or "unknown"
            reasons.append(f"A deployment change is active (version {version}).")
            evidence.append(
                Evidence(
                    signal="deployment_change",
                    value=version,
                    detail="Deployment indicator metric is non-zero",
                )
            )

        if downstream_factor >= 0.5:
            reasons.append(
                f"Callee pressure is {downstream_factor:.2f} "
                f"({callee_error_rate:.0%} callee error rate); this service may be a victim."
            )
        elif upstream_factor >= 0.5 and caller_services:
            reasons.append(
                f"Caller pressure is {upstream_factor:.2f} "
                f"({caller_error_rate:.0%} caller error rate), consistent with blast radius."
            )

        evidence.append(
            Evidence(
                signal="upstream_propagation_factor",
                value=round(upstream_factor, 4),
                detail=(
                    "Caller anomaly relative to this service"
                    + (f" (callers: {', '.join(caller_services)})" if caller_services else "")
                ),
            )
        )
        evidence.append(
            Evidence(
                signal="downstream_propagation_factor",
                value=round(downstream_factor, 4),
                detail=(
                    "Callee anomaly relative to this service"
                    + (f" (callees: {', '.join(callee_services)})" if callee_services else "")
                ),
            )
        )

        if cause_type is CauseType.HEALTHY:
            reasons.append(
                "No error, latency, saturation, or deployment signal crossed its threshold."
            )
        return reasons, evidence
