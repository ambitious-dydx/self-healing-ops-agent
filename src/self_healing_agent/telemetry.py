"""Thread-safe in-memory telemetry buffer.

SQLite is deliberately reserved for durable safety records (actions, approvals,
and audit events). Observability payloads are high-volume and short-lived, so the
demo keeps them in memory and correlation runs over a bounded time window.
"""

from __future__ import annotations

from collections.abc import Iterable
from threading import RLock

from .models import Metric, Span


class TelemetryStore:
    def __init__(self) -> None:
        self._lock = RLock()
        self._spans: dict[tuple[str, str], Span] = {}
        self._metrics: list[Metric] = []

    def ingest_spans(self, spans: Iterable[Span]) -> int:
        accepted = 0
        with self._lock:
            for span in spans:
                key = (span.trace_id, span.span_id)
                if key not in self._spans:
                    self._spans[key] = span
                    accepted += 1
        return accepted

    def ingest_metrics(self, metrics: Iterable[Metric]) -> int:
        items = list(metrics)
        with self._lock:
            self._metrics.extend(items)
        return len(items)

    @property
    def spans(self) -> list[Span]:
        with self._lock:
            return list(self._spans.values())

    @property
    def metrics(self) -> list[Metric]:
        with self._lock:
            return list(self._metrics)

    @property
    def span_count(self) -> int:
        with self._lock:
            return len(self._spans)

    @property
    def metric_count(self) -> int:
        with self._lock:
            return len(self._metrics)

    def clear(self) -> None:
        with self._lock:
            self._spans.clear()
            self._metrics.clear()
