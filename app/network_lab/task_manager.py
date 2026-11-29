"""Task lifecycle, state transitions, scheduling, and persistence for Network Security Lab."""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.network_lab.schemas import (
    ScopeConfig,
    TaskResponse,
    TaskStatus,
    TaskType,
)
from app.network_lab.scope_validator import validate_scope_config

_LOG = logging.getLogger("friday.network_lab.tasks")

VALID_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.QUEUED: {TaskStatus.ASSIGNED, TaskStatus.CANCELLED, TaskStatus.EXPIRED},
    TaskStatus.ASSIGNED: {TaskStatus.RUNNING, TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.EXPIRED},
    TaskStatus.RUNNING: {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED},
    TaskStatus.COMPLETED: set(),
    TaskStatus.FAILED: set(),
    TaskStatus.CANCELLED: set(),
    TaskStatus.EXPIRED: set(),
}


class TaskError(Exception):
    """Raised for task lifecycle and state transition violations."""


class TaskNotFoundError(TaskError):
    """Raised when a task is not found."""


class TaskStateError(TaskError):
    """Raised when an invalid task state transition is attempted."""



class TaskManager:
    """Thread-safe persistent task manager enforcing strict lifecycle transitions."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        if db_path is not None:
            self.db_path = str(db_path)
        else:
            state_dir = Path(os.environ.get("FRIDAY_CONFIG_DIR") or Path(__file__).resolve().parents[2] / "config")
            self.db_path = str(state_dir / "network_lab.db")

        self._conn: sqlite3.Connection | None = None
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        return self._conn

    def close(self) -> None:
        """Close database connection and release file locks."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


    def _init_db(self) -> None:
        with self._lock:
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS network_lab_tasks (
                        task_id TEXT PRIMARY KEY,
                        agent_id TEXT,
                        task_type TEXT NOT NULL,
                        target_scope_json TEXT NOT NULL,
                        description TEXT DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'QUEUED',
                        created_at TEXT NOT NULL,
                        expires_at TEXT NOT NULL,
                        assigned_at TEXT,
                        completed_at TEXT,
                        error_message TEXT
                    );
                    """
                )

    def create_task(
        self,
        task_type: TaskType,
        target_scope: ScopeConfig,
        *,
        description: str = "",
        ttl_seconds: int = 1800,
        assigned_agent_id: str | None = None,
    ) -> TaskResponse:
        """Create and queue a validated task."""
        validated_scope_dict = validate_scope_config(target_scope)
        task_id = f"fnlt_{secrets.token_hex(8)}"
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        expires_iso = (now + timedelta(seconds=max(60, ttl_seconds))).isoformat()

        scope_json = json.dumps(validated_scope_dict)

        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO network_lab_tasks (
                        task_id, agent_id, task_type, target_scope_json, description,
                        status, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, 'QUEUED', ?, ?);
                    """,
                    (task_id, assigned_agent_id, task_type.value, scope_json, description, now_iso, expires_iso),
                )

        _LOG.info("Created Network Lab task (task_id=%s, type=%s, agent=%s).", task_id, task_type.value, assigned_agent_id)
        return TaskResponse(
            task_id=task_id,
            agent_id=assigned_agent_id,
            task_type=task_type,
            target_scope=ScopeConfig(**validated_scope_dict),
            status=TaskStatus.QUEUED,
            description=description,
            created_at=now_iso,
        )

    def poll_next_task(self, agent_id: str) -> TaskResponse | None:
        """Poll the next pending task for an authenticated agent.
        
        Transitions state from QUEUED to ASSIGNED atomically.
        """
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        with self._lock:
            self.check_expirations()
            conn = self._get_connection()

            # Find next task either explicitly assigned to this agent or unassigned
            cursor = conn.execute(
                """
                SELECT task_id, agent_id, task_type, target_scope_json, description,
                       status, created_at, assigned_at, completed_at, error_message
                FROM network_lab_tasks
                WHERE status = 'QUEUED'
                  AND (agent_id = ? OR agent_id IS NULL)
                  AND expires_at > ?
                ORDER BY created_at ASC
                LIMIT 1;
                """,
                (agent_id, now_iso),
            )
            row = cursor.fetchone()
            if not row:
                return None

            task_id = row[0]
            with conn:
                conn.execute(
                    """
                    UPDATE network_lab_tasks
                    SET status = 'ASSIGNED',
                        agent_id = ?,
                        assigned_at = ?
                    WHERE task_id = ? AND status = 'QUEUED';
                    """,
                    (agent_id, now_iso, task_id),
                )

            scope_dict = json.loads(row[3])
            _LOG.info("Assigned task %s to agent %s.", task_id, agent_id)
            return TaskResponse(
                task_id=task_id,
                agent_id=agent_id,
                task_type=TaskType(row[2]),
                target_scope=ScopeConfig(**scope_dict),
                status=TaskStatus.ASSIGNED,
                description=row[4] or "",
                created_at=row[6],
                assigned_at=now_iso,
            )

    def get_task(self, task_id: str) -> TaskResponse | None:
        """Retrieve task details by ID."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT task_id, agent_id, task_type, target_scope_json, description,
                       status, created_at, assigned_at, completed_at, error_message
                FROM network_lab_tasks
                WHERE task_id = ?;
                """,
                (task_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None

            scope_dict = json.loads(row[3])
            return TaskResponse(
                task_id=row[0],
                agent_id=row[1],
                task_type=TaskType(row[2]),
                target_scope=ScopeConfig(**scope_dict),
                status=TaskStatus(row[5]),
                description=row[4] or "",
                created_at=row[6],
                assigned_at=row[7],
                completed_at=row[8],
                error_message=row[9],
            )

    def cancel_task(self, task_id: str) -> TaskResponse:
        """Cancel a pending, assigned, or running task."""
        existing = self.get_task(task_id)
        if not existing:
            raise TaskNotFoundError(f"Task '{task_id}' not found.")

        if existing.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.EXPIRED):
            raise TaskStateError(f"Task '{task_id}' is already finalized in state {existing.status.value}.")

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    UPDATE network_lab_tasks
                    SET status = 'CANCELLED',
                        completed_at = ?
                    WHERE task_id = ?;
                    """,
                    (now_iso, task_id),
                )
                _LOG.info("Task %s cancelled by operator.", task_id)

        res = self.get_task(task_id)
        if not res:
            raise TaskNotFoundError(f"Task '{task_id}' not found after update.")
        return res

    def complete_task(
        self,
        task_id: str,
        agent_id: str,
        *,
        status: TaskStatus = TaskStatus.COMPLETED,
        error_message: str | None = None,
    ) -> TaskResponse:
        """Mark a task completed or failed by the assigned agent."""
        if status not in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            raise TaskError("Task completion status must be COMPLETED or FAILED.")

        existing = self.get_task(task_id)
        if not existing:
            raise TaskNotFoundError(f"Task '{task_id}' not found.")

        if existing.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.EXPIRED):
            raise TaskStateError(f"Task '{task_id}' is already finalized in state {existing.status.value}.")

        if existing.agent_id != agent_id:
            raise TaskStateError(f"Task '{task_id}' is assigned to {existing.agent_id}, not {agent_id}.")

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    UPDATE network_lab_tasks
                    SET status = ?,
                        completed_at = ?,
                        error_message = ?
                    WHERE task_id = ?
                      AND agent_id = ?;
                    """,
                    (status.value, now_iso, error_message, task_id, agent_id),
                )
                _LOG.info("Task %s transitioned to %s by agent %s.", task_id, status.value, agent_id)

        res = self.get_task(task_id)
        if not res:
            raise TaskNotFoundError(f"Task '{task_id}' not found after update.")
        return res

    def check_expirations(self) -> int:
        """Expire overdue tasks that have exceeded their TTL."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE network_lab_tasks
                    SET status = 'EXPIRED'
                    WHERE status IN ('QUEUED', 'ASSIGNED')
                      AND expires_at <= ?;
                    """,
                    (now_iso,),
                )
                expired_count = cursor.rowcount
                if expired_count > 0:
                    _LOG.info("Expired %d overdue Network Lab tasks.", expired_count)
                return expired_count

    def list_tasks(
        self,
        status: TaskStatus | None = None,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> list[TaskResponse]:
        """List recent tasks, optionally filtered by status or agent."""
        with self._lock:
            conn = self._get_connection()
            query = "SELECT task_id, agent_id, task_type, target_scope_json, description, status, created_at, assigned_at, completed_at, error_message FROM network_lab_tasks"
            clauses = []
            params: list[Any] = []
            if status:
                clauses.append("status = ?")
                params.append(status.value)
            if agent_id:
                clauses.append("agent_id = ?")
                params.append(agent_id)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(max(1, min(limit, 100)))

            cursor = conn.execute(query, params)
            rows = cursor.fetchall()

        results: list[TaskResponse] = []
        for r in rows:
            scope_dict = json.loads(r[3])
            results.append(
                TaskResponse(
                    task_id=r[0],
                    agent_id=r[1],
                    task_type=TaskType(r[2]),
                    target_scope=ScopeConfig(**scope_dict),
                    status=TaskStatus(r[5]),
                    description=r[4] or "",
                    created_at=r[6],
                    assigned_at=r[7],
                    completed_at=r[8],
                    error_message=r[9],
                )
            )
        return results
