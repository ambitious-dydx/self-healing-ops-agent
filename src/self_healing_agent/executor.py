"""Safety-gated remediation execution.

Invariants:
* Risk is assigned by policy, never by a planner or model.
* High risk always needs an approved human approval record.
* Dry-run never calls the cluster mutation adapter.
* A full cluster snapshot is persisted before every real mutation.
* Every proposal, approval, execution, and rollback is audited.
"""

from __future__ import annotations

from threading import RLock
from uuid import uuid4

from .cluster import DemoCluster
from .config import Settings
from .models import (
    ActionRecord,
    ActionStatus,
    ApprovalRecord,
    ApprovalStatus,
    PlannedRemediation,
    RiskLevel,
    RootCause,
    utc_now,
)
from .policy import may_auto_execute, requires_human_approval, risk_for_action
from .storage import Storage


class ExecutionError(Exception):
    """Base class for expected execution failures."""


class NotFoundError(ExecutionError):
    pass


class InvalidActionState(ExecutionError):
    pass


class ApprovalRequired(ExecutionError):
    pass


class RemediationExecutor:
    def __init__(
        self, cluster: DemoCluster, storage: Storage, settings: Settings
    ) -> None:
        self.cluster = cluster
        self.storage = storage
        self.settings = settings
        self._lock = RLock()

    # ------------------------------------------------------------------
    # Proposal
    # ------------------------------------------------------------------
    def submit(
        self,
        proposal: PlannedRemediation,
        cause: RootCause,
        actor: str = "agent",
    ) -> tuple[ActionRecord, ApprovalRecord | None]:
        with self._lock:
            risk = risk_for_action(proposal.action_type)
            now = utc_now()
            action = ActionRecord(
                id=f"act-{uuid4().hex}",
                service=proposal.service,
                cause_id=cause.id,
                cause_type=cause.cause_type,
                action_type=proposal.action_type,
                risk=risk,
                status=ActionStatus.PROPOSED,
                dry_run=self.settings.dry_run,
                rationale=proposal.rationale,
                parameters=proposal.parameters,
                source=proposal.source,
                created_at=now,
            )
            self.storage.create_action(action)
            self.storage.append_audit(
                "action_proposed",
                actor,
                f"Proposed {action.action_type.value} for {action.service}",
                action_id=action.id,
                details={
                    "cause_id": cause.id,
                    "cause_type": cause.cause_type.value,
                    "cause_score": cause.score,
                    "risk": action.risk.value,
                    "parameters": action.parameters,
                    "dry_run": action.dry_run,
                    "source": action.source,
                },
                timestamp=now,
            )

            auto = proposal.source != "llm" and may_auto_execute(
                action.action_type,
                auto_execute=self.settings.auto_execute,
                max_risk=self.settings.auto_execute_max_risk,
            )
            if auto:
                return self._execute_locked(action, actor), None

            approval = self._create_approval(action, actor)
            action.status = ActionStatus.AWAITING_APPROVAL
            self.storage.update_action(action)
            return action, approval

    def _create_approval(
        self, action: ActionRecord, actor: str
    ) -> ApprovalRecord:
        now = utc_now()
        approval = ApprovalRecord(
            id=f"apr-{uuid4().hex}",
            action_id=action.id,
            status=ApprovalStatus.PENDING,
            requested_at=now,
        )
        self.storage.create_approval(approval)
        reason = (
            "high-risk action requires explicit human approval"
            if requires_human_approval(action.action_type)
            else "automatic execution is disabled for this risk level"
        )
        self.storage.append_audit(
            "approval_requested",
            actor,
            f"Approval requested for {action.action_type.value}: {reason}",
            action_id=action.id,
            approval_id=approval.id,
            details={"risk": action.risk.value, "reason": reason},
            timestamp=now,
        )
        return approval

    # ------------------------------------------------------------------
    # Human decision
    # ------------------------------------------------------------------
    def decide(
        self,
        approval_id: str,
        *,
        approve: bool,
        decided_by: str,
        note: str | None = None,
    ) -> tuple[ActionRecord, ApprovalRecord]:
        with self._lock:
            approval = self.storage.get_approval(approval_id)
            if approval is None:
                raise NotFoundError(f"unknown approval: {approval_id}")
            if approval.status is not ApprovalStatus.PENDING:
                raise InvalidActionState(
                    f"approval {approval.id} is already {approval.status.value}"
                )
            action = self.storage.get_action(approval.action_id)
            if action is None:
                raise NotFoundError(f"unknown action: {approval.action_id}")

            now = utc_now()
            approval.status = (
                ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            )
            approval.decided_at = now
            approval.decided_by = decided_by
            approval.note = note
            self.storage.update_approval(approval)
            self.storage.append_audit(
                "approval_approved" if approve else "approval_rejected",
                decided_by,
                f"Approval {approval.id} {'approved' if approve else 'rejected'}",
                action_id=action.id,
                approval_id=approval.id,
                details={"note": note, "risk": action.risk.value},
                timestamp=now,
            )

            if not approve:
                action.status = ActionStatus.REJECTED
                self.storage.update_action(action)
                self.storage.append_audit(
                    "action_rejected",
                    decided_by,
                    f"Action {action.id} rejected",
                    action_id=action.id,
                    approval_id=approval.id,
                    timestamp=now,
                )
                return action, approval

            action.status = ActionStatus.APPROVED
            self.storage.update_action(action)
            action = self._execute_locked(action, decided_by)
            return action, approval

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def execute(self, action_id: str, actor: str = "operator") -> ActionRecord:
        with self._lock:
            action = self.storage.get_action(action_id)
            if action is None:
                raise NotFoundError(f"unknown action: {action_id}")
            return self._execute_locked(action, actor)

    def _execute_locked(self, action: ActionRecord, actor: str) -> ActionRecord:
        if action.status in {
            ActionStatus.EXECUTED,
            ActionStatus.ROLLED_BACK,
            ActionStatus.REJECTED,
            ActionStatus.DRY_RUN,
            ActionStatus.FAILED,
        }:
            raise InvalidActionState(
                f"action {action.id} is {action.status.value} and cannot execute"
            )

        if action.risk is RiskLevel.HIGH:
            approval = self.storage.get_approval_for_action(action.id)
            if approval is None or approval.status is not ApprovalStatus.APPROVED:
                raise ApprovalRequired(
                    f"high-risk action {action.id} requires an approved human approval"
                )

        now = utc_now()
        if self.settings.dry_run or action.dry_run:
            action.status = ActionStatus.DRY_RUN
            action.result = {
                "dry_run": True,
                "would_execute": action.action_type.value,
                "service": action.service,
                "parameters": action.parameters,
            }
            self.storage.update_action(action)
            self.storage.append_audit(
                "action_dry_run",
                actor,
                f"Dry-run: {action.action_type.value} on {action.service} made no changes",
                action_id=action.id,
                details={
                    "parameters": action.parameters,
                    "risk": action.risk.value,
                },
                timestamp=now,
            )
            return action

        snapshot = self.cluster.snapshot()
        action.snapshot = snapshot
        self.storage.update_action(action)
        self.storage.append_audit(
            "state_snapshot",
            actor,
            f"Snapshot captured for {action.service} before execution",
            action_id=action.id,
            details={
                "taken_at": snapshot.taken_at.isoformat(),
                "services": sorted(snapshot.services),
            },
            timestamp=now,
        )

        try:
            result = self.cluster.apply_action(
                action.action_type, action.service, action.parameters
            )
        except Exception as exc:  # noqa: BLE001 - persist the failure, then surface it
            action.status = ActionStatus.FAILED
            action.result = {"error": f"{type(exc).__name__}: {exc}"}
            self.storage.update_action(action)
            self.storage.append_audit(
                "action_failed",
                actor,
                f"Execution failed for {action.id}: {exc}",
                action_id=action.id,
                details={"error": str(exc)},
            )
            raise ExecutionError(f"action execution failed: {exc}") from exc

        action.status = ActionStatus.EXECUTED
        action.executed_at = utc_now()
        action.result = result
        self.storage.update_action(action)
        self.storage.append_audit(
            "action_executed",
            actor,
            f"Executed {action.action_type.value} on {action.service}",
            action_id=action.id,
            details={
                "risk": action.risk.value,
                "parameters": action.parameters,
                "result": result,
            },
            timestamp=action.executed_at,
        )
        return action

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------
    def rollback(
        self, action_id: str, actor: str = "operator", note: str | None = None
    ) -> ActionRecord:
        with self._lock:
            action = self.storage.get_action(action_id)
            if action is None:
                raise NotFoundError(f"unknown action: {action_id}")
            if action.status is not ActionStatus.EXECUTED:
                raise InvalidActionState(
                    f"action {action.id} is {action.status.value}; "
                    "only executed actions can roll back"
                )
            if action.snapshot is None:
                raise InvalidActionState(f"action {action.id} has no snapshot")

            self.cluster.restore_service(action.snapshot, action.service)
            action.status = ActionStatus.ROLLED_BACK
            action.rolled_back_at = utc_now()
            action.result = {
                **(action.result or {}),
                "rollback": {
                    "restored_snapshot": action.snapshot.taken_at.isoformat(),
                    "actor": actor,
                    "note": note,
                },
            }
            self.storage.update_action(action)
            self.storage.append_audit(
                "action_rolled_back",
                actor,
                f"Rolled back {action.action_type.value} on {action.service}",
                action_id=action.id,
                details={
                    "snapshot_taken_at": action.snapshot.taken_at.isoformat(),
                    "services": sorted(action.snapshot.services),
                    "note": note,
                },
                timestamp=action.rolled_back_at,
            )
            return action
