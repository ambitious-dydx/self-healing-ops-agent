"""In-memory demo cluster adapter.

This stands in for Kubernetes, ECS, or a service mesh. The remediation executor
only knows this narrow adapter interface, so a real cluster adapter can replace it
without changing the safety logic.
"""

from __future__ import annotations

from collections import deque
from threading import RLock
from typing import Any

from .models import (
    ActionType,
    ClusterSnapshot,
    FaultScenario,
    ServiceState,
    utc_now,
)


def _default_services() -> dict[str, ServiceState]:
    return {
        "api-gateway": ServiceState(
            name="api-gateway",
            replicas=3,
            version="2.4.1",
            cpu=0.22,
            error_rate=0.01,
            latency_ms=45,
        ),
        "checkout-service": ServiceState(
            name="checkout-service",
            replicas=4,
            version="1.8.0",
            cpu=0.30,
            error_rate=0.02,
            latency_ms=120,
        ),
        "payment-service": ServiceState(
            name="payment-service",
            replicas=3,
            version="3.2.1",
            cpu=0.25,
            error_rate=0.01,
            latency_ms=80,
        ),
        "inventory-service": ServiceState(
            name="inventory-service",
            replicas=2,
            version="2.0.4",
            cpu=0.28,
            error_rate=0.01,
            latency_ms=95,
        ),
        "search-service": ServiceState(
            name="search-service",
            replicas=3,
            version="1.9.2",
            cpu=0.30,
            error_rate=0.01,
            latency_ms=110,
        ),
        "notification-service": ServiceState(
            name="notification-service",
            replicas=2,
            version="1.4.0",
            cpu=0.20,
            error_rate=0.01,
            latency_ms=60,
        ),
    }


def _default_dependencies() -> dict[str, list[str]]:
    # Direction is caller -> callee, matching request flow.
    return {
        "api-gateway": ["checkout-service", "search-service"],
        "checkout-service": ["payment-service", "inventory-service", "notification-service"],
        "payment-service": [],
        "inventory-service": [],
        "search-service": [],
        "notification-service": [],
    }


class DemoCluster:
    def __init__(
        self,
        services: dict[str, ServiceState] | None = None,
        dependencies: dict[str, list[str]] | None = None,
    ) -> None:
        self._lock = RLock()
        self._services = services or _default_services()
        self._dependencies = dependencies or _default_dependencies()

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def list_services(self) -> list[ServiceState]:
        with self._lock:
            return [
                self._services[name].model_copy(deep=True)
                for name in sorted(self._services)
            ]

    def get_service(self, name: str) -> ServiceState:
        with self._lock:
            if name not in self._services:
                raise KeyError(f"unknown service: {name}")
            return self._services[name].model_copy(deep=True)

    def has_service(self, name: str) -> bool:
        with self._lock:
            return name in self._services

    def dependencies_for(self, name: str) -> list[str]:
        with self._lock:
            return list(self._dependencies.get(name, []))

    def callers_of(self, name: str) -> list[str]:
        with self._lock:
            return sorted(
                caller
                for caller, callees in self._dependencies.items()
                if name in callees
            )

    def path_between(self, source: str, target: str) -> list[str]:
        """Shortest caller-to-callee path, inclusive of both endpoints."""

        with self._lock:
            if source not in self._services or target not in self._services:
                raise KeyError(f"unknown service in path {source!r} -> {target!r}")
            queue: deque[list[str]] = deque([[source]])
            seen = {source}
            while queue:
                path = queue.popleft()
                current = path[-1]
                if current == target:
                    return path
                for neighbour in self._dependencies.get(current, []):
                    if neighbour not in seen:
                        seen.add(neighbour)
                        queue.append([*path, neighbour])
        raise KeyError(f"no dependency path from {source!r} to {target!r}")

    # ------------------------------------------------------------------
    # Snapshots and mutations
    # ------------------------------------------------------------------
    def snapshot(self) -> ClusterSnapshot:
        with self._lock:
            return ClusterSnapshot(
                services={
                    name: state.model_copy(deep=True)
                    for name, state in self._services.items()
                }
            )

    def restore(self, snapshot: ClusterSnapshot) -> None:
        with self._lock:
            self._services = {
                name: state.model_copy(deep=True)
                for name, state in snapshot.services.items()
            }

    def restore_service(self, snapshot: ClusterSnapshot, service: str) -> None:
        """Restore one service without clobbering unrelated later changes."""

        with self._lock:
            if service not in snapshot.services:
                raise KeyError(f"service {service!r} is not present in the snapshot")
            self._services[service] = snapshot.services[service].model_copy(deep=True)

    def inject_fault(
        self, scenario: FaultScenario, service: str
    ) -> tuple[ServiceState, ServiceState]:
        with self._lock:
            if service not in self._services:
                raise KeyError(f"unknown service: {service}")
            before = self._services[service].model_copy(deep=True)
            state = self._services[service].model_copy(deep=True)

            if scenario is FaultScenario.LATENCY_SPIKE:
                state.latency_ms = max(state.latency_ms, 1850.0)
                state.cpu = max(state.cpu, 0.45)
                state.error_rate = max(state.error_rate, 0.08)
            elif scenario is FaultScenario.ERROR_BURST:
                state.error_rate = 0.82
                state.latency_ms = max(state.latency_ms, 420.0)
                state.cpu = max(state.cpu, 0.55)
            elif scenario is FaultScenario.CPU_SATURATION:
                state.cpu = 0.97
                state.latency_ms = max(state.latency_ms, 950.0)
                state.error_rate = max(state.error_rate, 0.35)
            elif scenario is FaultScenario.BAD_DEPLOY:
                state.previous_version = state.version
                state.version = self._bump_version(state.version)
                state.error_rate = 0.72
                state.latency_ms = max(state.latency_ms, 700.0)
                state.cpu = max(state.cpu, 0.62)
            else:  # pragma: no cover - enum exhaustiveness
                raise ValueError(f"unsupported scenario: {scenario}")

            state.status = "degraded"
            state.updated_at = utc_now()
            self._services[service] = state
            return before, state.model_copy(deep=True)

    def apply_action(
        self,
        action_type: ActionType,
        service: str,
        parameters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        parameters = parameters or {}
        with self._lock:
            if action_type is ActionType.NOOP:
                current = self._services.get(service)
                return {
                    "adapter": "demo-cluster",
                    "action": action_type.value,
                    "service": service,
                    "before": current.model_dump(mode="json") if current else None,
                    "after": current.model_dump(mode="json") if current else None,
                }
            if service not in self._services:
                raise KeyError(f"unknown service: {service}")
            before = self._services[service].model_copy(deep=True)
            state = self._services[service].model_copy(deep=True)

            if action_type is ActionType.RESTART_SERVICE:
                state.latency_ms = max(10.0, state.latency_ms * 0.35)
                state.error_rate = min(state.error_rate, 0.01)
                state.cpu = max(0.05, state.cpu * 0.5)
                state.circuit_breaker_open = False
                state.status = "healthy"
            elif action_type is ActionType.SCALE_SERVICE:
                target = int(
                    parameters.get("to_replicas", max(1, state.replicas + 1))
                )
                target = max(1, min(target, 20))
                old_replicas = state.replicas
                state.replicas = target
                if old_replicas:
                    state.cpu = min(1.0, state.cpu * old_replicas / target)
                state.latency_ms = max(10.0, state.latency_ms * 0.7)
                state.error_rate = min(state.error_rate, state.error_rate * 0.7)
                state.status = "healthy" if state.error_rate < 0.1 else "degraded"
            elif action_type is ActionType.ROLLBACK_DEPLOYMENT:
                target_version = str(
                    parameters.get("to_version") or state.previous_version or state.version
                )
                from_version = state.version
                state.version = target_version
                state.previous_version = from_version
                state.error_rate = min(state.error_rate, state.error_rate * 0.2)
                state.latency_ms = max(10.0, state.latency_ms * 0.5)
                state.cpu = max(0.05, state.cpu * 0.7)
                state.status = "healthy"
            elif action_type is ActionType.ENABLE_CIRCUIT_BREAKER:
                state.circuit_breaker_open = True
                state.error_rate = min(state.error_rate, state.error_rate * 0.5)
                state.latency_ms = max(10.0, state.latency_ms * 0.8)
                state.status = "protected"
            elif action_type is ActionType.NOOP:
                pass
            else:  # pragma: no cover - enum exhaustiveness
                raise ValueError(f"unsupported action: {action_type}")

            state.updated_at = utc_now()
            self._services[service] = state
            return {
                "adapter": "demo-cluster",
                "action": action_type.value,
                "service": service,
                "before": before.model_dump(mode="json"),
                "after": state.model_dump(mode="json"),
            }

    @staticmethod
    def _bump_version(version: str) -> str:
        parts = version.split(".")
        if parts and parts[-1].isdigit():
            parts[-1] = str(int(parts[-1]) + 1)
            return ".".join(parts)
        return f"{version}-next"
