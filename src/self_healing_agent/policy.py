"""Risk policy for remediation actions.

Risk is assigned by code, never by an LLM. High-risk actions always require a
human approval, even when automatic execution is enabled.
"""

from __future__ import annotations

from .models import ActionType, RiskLevel

_ACTION_RISK: dict[ActionType, RiskLevel] = {
    ActionType.NOOP: RiskLevel.LOW,
    ActionType.ENABLE_CIRCUIT_BREAKER: RiskLevel.LOW,
    ActionType.RESTART_SERVICE: RiskLevel.MEDIUM,
    ActionType.SCALE_SERVICE: RiskLevel.MEDIUM,
    ActionType.ROLLBACK_DEPLOYMENT: RiskLevel.HIGH,
}


def risk_for_action(action_type: ActionType) -> RiskLevel:
    return _ACTION_RISK[action_type]


def requires_human_approval(action_type: ActionType) -> bool:
    return risk_for_action(action_type) is RiskLevel.HIGH


def may_auto_execute(
    action_type: ActionType,
    *,
    auto_execute: bool,
    max_risk: RiskLevel,
) -> bool:
    if action_type is ActionType.NOOP:
        return True
    risk = risk_for_action(action_type)
    if risk is RiskLevel.HIGH:
        return False
    return auto_execute and risk.rank <= max_risk.rank
