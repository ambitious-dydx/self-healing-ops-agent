from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from self_healing_agent.config import Settings
from self_healing_agent.models import Metric, Span, SpanBatch
from self_healing_agent.telemetry import TelemetryStore


def _span(index: int = 0, **overrides: object) -> Span:
    values: dict[str, object] = {
        "trace_id": f"trace-{index}",
        "span_id": f"span-{index}",
        "parent_span_id": None,
        "service": "api-gateway",
        "operation": "GET /api",
        "start_time": datetime.now(UTC),
        "duration_ms": 10.0,
        "status": "ok",
        "error": None,
    }
    values.update(overrides)
    return Span(**values)


def _metric(index: int = 0) -> Metric:
    return Metric(
        service="api-gateway",
        name=f"metric-{index}",
        value=0.5,
        timestamp=datetime.now(UTC),
    )


def test_telemetry_store_is_bounded() -> None:
    store = TelemetryStore(max_spans=2, max_metrics=2)
    store.ingest_spans([_span(0), _span(1), _span(2)])
    store.ingest_metrics([_metric(0), _metric(1), _metric(2)])
    assert store.span_count == 2
    assert store.metric_count == 2


def test_span_attribute_values_are_bounded() -> None:
    with pytest.raises(ValidationError):
        _span(attributes={"key": "x" * 513})


def test_span_batch_is_bounded() -> None:
    with pytest.raises(ValidationError):
        SpanBatch(spans=[_span(i) for i in range(1001)])


def test_metric_rejects_non_finite_values() -> None:
    with pytest.raises(ValidationError):
        Metric(
            service="api-gateway",
            name="cpu",
            value=float("nan"),
            timestamp=datetime.now(UTC),
        )


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "not-a-url", "https://user:password@example.com/v1"],
)
def test_openai_base_url_is_validated(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, openai_base_url=url)
