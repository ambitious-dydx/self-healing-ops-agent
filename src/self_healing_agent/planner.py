"""Deterministic remediation planning.

The planner is pure: it maps a ranked cause and cluster state to a proposal. It
has no ability to execute anything. Risk classification and execution live in the
policy and executor layers.
"""

from __future__ import annotations

from .models import (
    ActionType,
    CauseType,
    PlannedRemediation,
    RootCause,
    ServiceState,
)


class RuleBasedPlanner:
    source = "rules"

    def plan(
        self, cause: RootCause, service_state: ServiceState | None
    ) -> PlannedRemediation:
        action, parameters, rationale = self._plan(cause, service_state)
        return PlannedRemediation(
            cause_id=cause.id,
            service=cause.service,
            action_type=action,
            parameters=parameters,
            rationale=rationale,
            source=self.source,
        )

    @staticmethod
    def _plan(
        cause: RootCause, service_state: ServiceState | None
    ) -> tuple[ActionType, dict[str, object], str]:
        if cause.cause_type is CauseType.DEPLOYMENT_REGRESSION:
            target = service_state.previous_version if service_state else None
            return (
                ActionType.ROLLBACK_DEPLOYMENT,
                {
                    "from_version": service_state.version if service_state else None,
                    "to_version": target or "previous",
                },
                "A deployment change correlates with the anomaly; "
                "roll back to the last known version.",
            )

        if cause.cause_type is CauseType.RESOURCE_SATURATION:
            current = service_state.replicas if service_state else 1
            target = min(20, max(current + 1, current * 2))
            return (
                ActionType.SCALE_SERVICE,
                {"from_replicas": current, "to_replicas": target},
                "Saturation is above threshold; add capacity before the "
                "service exhausts its queue.",
            )

        if cause.cause_type is CauseType.ERROR_BURST:
            return (
                ActionType.RESTART_SERVICE,
                {"grace_period_seconds": 30},
                "The service has a concentrated error burst; restart to clear poisoned state.",
            )

        if cause.cause_type is CauseType.LATENCY_DEGRADATION:
            return (
                ActionType.ENABLE_CIRCUIT_BREAKER,
                {"failure_threshold": 5, "cooldown_seconds": 30},
                "Latency is degraded without dominant errors; shed failing "
                "calls with a circuit breaker.",
            )

        return (
            ActionType.NOOP,
            {},
            "No significant anomaly is present; no remediation is warranted.",
        )
