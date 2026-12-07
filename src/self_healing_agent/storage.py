"""SQLite persistence for durable safety records.

Only actions, approvals, and audit events are persisted. Telemetry stays in
memory. Tests use ``:memory:`` so no file state leaks between cases.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any

from .models import (
    ActionRecord,
    ActionStatus,
    ApprovalRecord,
    ApprovalStatus,
    AuditRecord,
    ClusterSnapshot,
    utc_now,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    service TEXT NOT NULL,
    cause_id TEXT,
    cause_type TEXT,
    action_type TEXT NOT NULL,
    risk TEXT NOT NULL,
    status TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    rationale TEXT NOT NULL,
    parameters TEXT NOT NULL,
    snapshot TEXT,
    result TEXT,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    executed_at TEXT,
    rolled_back_at TEXT
);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL REFERENCES actions(id),
    status TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by TEXT,
    note TEXT
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    action_id TEXT,
    approval_id TEXT,
    actor TEXT NOT NULL,
    message TEXT NOT NULL,
    details TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_actions_created ON actions(created_at);
CREATE INDEX IF NOT EXISTS idx_approvals_action ON approvals(action_id);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit(action_id);
"""


def _json(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Storage:
    def __init__(self, database_path: str = ":memory:") -> None:
        self.database_path = database_path
        if database_path != ":memory:":
            Path(database_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._conn = sqlite3.connect(database_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if database_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def create_action(self, action: ActionRecord) -> ActionRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO actions (
                    id, service, cause_id, cause_type, action_type, risk, status,
                    dry_run, rationale, parameters, snapshot, result, source,
                    created_at, executed_at, rolled_back_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    action.id,
                    action.service,
                    action.cause_id,
                    action.cause_type.value if action.cause_type else None,
                    action.action_type.value,
                    action.risk.value,
                    action.status.value,
                    int(action.dry_run),
                    action.rationale,
                    _json(action.parameters),
                    _json(action.snapshot) if action.snapshot else None,
                    _json(action.result) if action.result is not None else None,
                    action.source,
                    action.created_at.isoformat(),
                    action.executed_at.isoformat() if action.executed_at else None,
                    action.rolled_back_at.isoformat() if action.rolled_back_at else None,
                ),
            )
        return action

    def update_action(self, action: ActionRecord) -> ActionRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE actions SET
                    service = ?, cause_id = ?, cause_type = ?, action_type = ?,
                    risk = ?, status = ?, dry_run = ?, rationale = ?,
                    parameters = ?, snapshot = ?, result = ?, source = ?,
                    executed_at = ?, rolled_back_at = ?
                WHERE id = ?
                """,
                (
                    action.service,
                    action.cause_id,
                    action.cause_type.value if action.cause_type else None,
                    action.action_type.value,
                    action.risk.value,
                    action.status.value,
                    int(action.dry_run),
                    action.rationale,
                    _json(action.parameters),
                    _json(action.snapshot) if action.snapshot else None,
                    _json(action.result) if action.result is not None else None,
                    action.source,
                    action.executed_at.isoformat() if action.executed_at else None,
                    action.rolled_back_at.isoformat() if action.rolled_back_at else None,
                    action.id,
                ),
            )
        return action

    def get_action(self, action_id: str) -> ActionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM actions WHERE id = ?", (action_id,)
            ).fetchone()
        return self._row_to_action(row) if row else None

    def list_actions(
        self,
        limit: int = 100,
        offset: int = 0,
        status: ActionStatus | None = None,
    ) -> list[ActionRecord]:
        query = "SELECT * FROM actions"
        params: list[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status.value)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_action(row) for row in rows]

    @staticmethod
    def _row_to_action(row: sqlite3.Row) -> ActionRecord:
        return ActionRecord(
            id=row["id"],
            service=row["service"],
            cause_id=row["cause_id"],
            cause_type=row["cause_type"],
            action_type=row["action_type"],
            risk=row["risk"],
            status=row["status"],
            dry_run=bool(row["dry_run"]),
            rationale=row["rationale"],
            parameters=json.loads(row["parameters"]),
            snapshot=(
                ClusterSnapshot.model_validate(json.loads(row["snapshot"]))
                if row["snapshot"]
                else None
            ),
            result=json.loads(row["result"]) if row["result"] else None,
            source=row["source"],
            created_at=datetime.fromisoformat(row["created_at"]),
            executed_at=_parse_dt(row["executed_at"]),
            rolled_back_at=_parse_dt(row["rolled_back_at"]),
        )

    # ------------------------------------------------------------------
    # Approvals
    # ------------------------------------------------------------------
    def create_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO approvals (
                    id, action_id, status, requested_at, decided_at,
                    decided_by, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.id,
                    approval.action_id,
                    approval.status.value,
                    approval.requested_at.isoformat(),
                    approval.decided_at.isoformat() if approval.decided_at else None,
                    approval.decided_by,
                    approval.note,
                ),
            )
        return approval

    def update_approval(self, approval: ApprovalRecord) -> ApprovalRecord:
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE approvals SET
                    status = ?, decided_at = ?, decided_by = ?, note = ?
                WHERE id = ?
                """,
                (
                    approval.status.value,
                    approval.decided_at.isoformat() if approval.decided_at else None,
                    approval.decided_by,
                    approval.note,
                    approval.id,
                ),
            )
        return approval

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        return self._row_to_approval(row) if row else None

    def get_approval_for_action(self, action_id: str) -> ApprovalRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM approvals WHERE action_id = ?
                ORDER BY requested_at DESC LIMIT 1
                """,
                (action_id,),
            ).fetchone()
        return self._row_to_approval(row) if row else None

    def list_approvals(
        self, status: ApprovalStatus | None = None, limit: int = 100, offset: int = 0
    ) -> list[ApprovalRecord]:
        query = "SELECT * FROM approvals"
        params: list[Any] = []
        if status is not None:
            query += " WHERE status = ?"
            params.append(status.value)
        query += " ORDER BY requested_at DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_approval(row) for row in rows]

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            id=row["id"],
            action_id=row["action_id"],
            status=row["status"],
            requested_at=datetime.fromisoformat(row["requested_at"]),
            decided_at=_parse_dt(row["decided_at"]),
            decided_by=row["decided_by"],
            note=row["note"],
        )

    # ------------------------------------------------------------------
    # Audit
    # ------------------------------------------------------------------
    def append_audit(
        self,
        event_type: str,
        actor: str,
        message: str,
        *,
        action_id: str | None = None,
        approval_id: str | None = None,
        details: dict[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> AuditRecord:
        when = timestamp or utc_now()
        details = details or {}
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO audit (
                    timestamp, event_type, action_id, approval_id,
                    actor, message, details
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    when.isoformat(),
                    event_type,
                    action_id,
                    approval_id,
                    actor,
                    message,
                    _json(details),
                ),
            )
            audit_id = int(cursor.lastrowid)
        return AuditRecord(
            id=audit_id,
            timestamp=when,
            event_type=event_type,
            action_id=action_id,
            approval_id=approval_id,
            actor=actor,
            message=message,
            details=details,
        )

    def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [
            AuditRecord(
                id=row["id"],
                timestamp=datetime.fromisoformat(row["timestamp"]),
                event_type=row["event_type"],
                action_id=row["action_id"],
                approval_id=row["approval_id"],
                actor=row["actor"],
                message=row["message"],
                details=json.loads(row["details"]),
            )
            for row in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
