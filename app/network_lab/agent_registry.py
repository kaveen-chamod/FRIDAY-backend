"""Agent registration, credential generation, authentication, and lifecycle management."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.network_lab.schemas import AgentRegistrationResponse, AgentStatusResponse

_LOG = logging.getLogger("friday.network_lab.agents")
_PBKDF2_ITERATIONS = 100_000


class AgentAuthError(Exception):
    """Raised for agent credential failures."""


@dataclass
class AgentRecord:
    """Safe internal record of an authenticated agent."""
    agent_id: str
    name: str
    status: str
    created_at: str
    last_heartbeat: str | None = None
    ip_address: str | None = None
    battery_pct: float | None = None
    wifi_ssid: str | None = None


class AgentRegistry:
    """Thread-safe registry for Termux agent authentication and state tracking."""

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
        """Close database connection and release locks."""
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
                    CREATE TABLE IF NOT EXISTS network_lab_agents (
                        agent_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        salt_hex TEXT NOT NULL,
                        key_hex TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'ACTIVE',
                        created_at TEXT NOT NULL,
                        last_heartbeat TEXT,
                        ip_address TEXT,
                        battery_pct REAL,
                        wifi_ssid TEXT,
                        metadata_json TEXT DEFAULT '{}'
                    );
                    """
                )

    def register_agent(
        self,
        name: str,
        *,
        master_authorized: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Register a new Termux agent with a cryptographically secure credential.
        
        Requires master_authorized=True (enforced by caller via Master Passphrase).
        The raw secret is returned ONLY in the registration response and never logged or stored.
        """
        if not master_authorized:
            raise AgentAuthError("Master Passphrase authorization is required to register an agent.")

        clean_name = name.strip()
        raw_secret = f"fnla_{secrets.token_urlsafe(32)}"
        salt = secrets.token_bytes(16)
        derived_key = hashlib.pbkdf2_hmac(
            "sha256", raw_secret.encode("utf-8"), salt, _PBKDF2_ITERATIONS
        )

        agent_id = f"fnla_{secrets.token_hex(8)}"
        now_iso = datetime.now(timezone.utc).isoformat()
        metadata_json = json.dumps(metadata or {})

        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO network_lab_agents (
                        agent_id, name, salt_hex, key_hex, status, created_at, metadata_json
                    ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?);
                    """,
                    (agent_id, clean_name, salt.hex(), derived_key.hex(), now_iso, metadata_json),
                )

        _LOG.info("Registered new Network Lab agent (agent_id=%s, name=%s).", agent_id, clean_name)
        return agent_id, raw_secret

    def verify_agent_secret(self, raw_secret: str | None) -> AgentRecord | None:
        """Verify candidate raw secret using constant-time comparison against stored PBKDF2 hash.
        
        Returns the AgentRecord if valid and ACTIVE, or None.
        Never logs or exposes the secret.
        """
        if not raw_secret or not isinstance(raw_secret, str):
            return None

        secret_bytes = raw_secret.strip().encode("utf-8")

        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT agent_id, name, salt_hex, key_hex, status, created_at, last_heartbeat, ip_address, battery_pct, wifi_ssid
                FROM network_lab_agents
                WHERE status != 'REVOKED';
                """
            )
            rows = cursor.fetchall()

        for agent_id, name, salt_hex, key_hex, status, created_at, last_heartbeat, ip_addr, batt, ssid in rows:
            try:
                salt = bytes.fromhex(salt_hex)
                expected_key = bytes.fromhex(key_hex)
                candidate_key = hashlib.pbkdf2_hmac(
                    "sha256", secret_bytes, salt, _PBKDF2_ITERATIONS
                )
                if hmac.compare_digest(candidate_key, expected_key):
                    return AgentRecord(
                        agent_id=agent_id,
                        name=name,
                        status=status,
                        created_at=created_at,
                        last_heartbeat=last_heartbeat,
                        ip_address=ip_addr,
                        battery_pct=batt,
                        wifi_ssid=ssid,
                    )
            except Exception:
                continue

        return None

    def authenticate_agent(self, raw_secret: str | None) -> AgentRecord | None:
        """Alias for verify_agent_secret."""
        return self.verify_agent_secret(raw_secret)

    def record_heartbeat(
        self,
        agent_id: str,
        *,
        ip_address: str | None = None,
        battery_pct: float | None = None,
        wifi_ssid: str | None = None,
        status: str | None = None,
    ) -> bool:
        """Update last heartbeat timestamp and telemetry for an active agent."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE network_lab_agents
                    SET last_heartbeat = ?,
                        ip_address = COALESCE(?, ip_address),
                        battery_pct = COALESCE(?, battery_pct),
                        wifi_ssid = COALESCE(?, wifi_ssid),
                        status = COALESCE(?, status)
                    WHERE agent_id = ? AND status != 'REVOKED';
                    """,
                    (now_iso, ip_address, battery_pct, wifi_ssid, status, agent_id),
                )
                return cursor.rowcount > 0

    def revoke_agent(self, agent_id: str) -> bool:
        """Revoke an agent's credential so it can no longer authenticate."""
        with self._lock:
            conn = self._get_connection()
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE network_lab_agents
                    SET status = 'REVOKED'
                    WHERE agent_id = ?;
                    """,
                    (agent_id,),
                )
                revoked = cursor.rowcount > 0
                if revoked:
                    _LOG.warning("Revoked Network Lab agent credentials (agent_id=%s).", agent_id)
                return revoked

    def get_agent(self, agent_id: str) -> AgentRecord | None:
        """Retrieve safe public details of an agent (without salt or key)."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT agent_id, name, status, created_at, last_heartbeat, ip_address, battery_pct, wifi_ssid
                FROM network_lab_agents
                WHERE agent_id = ?;
                """,
                (agent_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return AgentRecord(
                agent_id=row[0],
                name=row[1],
                status=row[2],
                created_at=row[3],
                last_heartbeat=row[4],
                ip_address=row[5],
                battery_pct=row[6],
                wifi_ssid=row[7],
            )

    def list_agents(self) -> list[AgentStatusResponse]:
        """List safe status records for all registered agents."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT agent_id, name, status, created_at, last_heartbeat, ip_address, battery_pct, wifi_ssid
                FROM network_lab_agents
                ORDER BY created_at DESC;
                """
            )
            rows = cursor.fetchall()

        results: list[AgentStatusResponse] = []
        for r in rows:
            results.append(
                AgentStatusResponse(
                    agent_id=r[0],
                    name=r[1],
                    status=r[2],
                    created_at=r[3],
                    last_heartbeat=r[4],
                    ip_address=r[5],
                    battery_pct=r[6],
                    wifi_ssid=r[7],
                )
            )
        return results
