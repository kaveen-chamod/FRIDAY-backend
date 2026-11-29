"""Result processing, structured evidence validation, and device profiling for Network Security Lab."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.network_lab.schemas import (
    DeviceProfileResponse,
    FindingSchema,
    FindingSeverity,
    ScopeConfig,
    TaskResultSubmissionRequest,
)
from app.network_lab.scope_validator import (
    ScopeValidationError,
    validate_cidr_block,
    validate_ip_address,
)

_LOG = logging.getLogger("friday.network_lab.results")
_MAX_EVIDENCE_LENGTH = 16_384


class ResultValidationError(ValueError):
    """Raised when submitted scan results violate validation boundaries."""


class ResultAnalyzer:
    """Validates and persists structured discovery and assessment findings."""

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
                    CREATE TABLE IF NOT EXISTS network_lab_findings (
                        finding_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        agent_id TEXT NOT NULL,
                        device_ip TEXT NOT NULL,
                        port INTEGER,
                        protocol TEXT DEFAULT 'tcp',
                        service_name TEXT,
                        service_version TEXT,
                        confidence REAL DEFAULT 1.0,
                        evidence TEXT,
                        cve_id TEXT,
                        severity TEXT,
                        attack_path_summary TEXT,
                        remediation_guide TEXT,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS network_lab_devices (
                        device_ip TEXT PRIMARY KEY,
                        first_seen TEXT NOT NULL,
                        last_seen TEXT NOT NULL,
                        open_ports_json TEXT DEFAULT '[]',
                        services_json TEXT DEFAULT '[]'
                    );
                    """
                )

    def validate_and_record_results(
        self,
        task_id: str,
        agent_id: str,
        submission: TaskResultSubmissionRequest,
        target_scope: ScopeConfig | None = None,
    ) -> int:
        """Validate result structure, sanitize evidence, and persist findings.

        Enforces task-specific scope validation when target_scope is provided.
        Ensures zero partial persistence: all devices and findings are validated
        strictly before any database persistence occurs.
        """
        # Parse approved scope boundaries if provided
        approved_ips: set[ipaddress.IPv4Address] = set()
        approved_cidrs: list[ipaddress.IPv4Network] = []

        if target_scope is not None:
            for ip in target_scope.ips:
                try:
                    approved_ips.add(validate_ip_address(ip))
                except Exception:
                    pass
            for cidr in target_scope.cidrs:
                try:
                    approved_cidrs.append(validate_cidr_block(cidr))
                except Exception:
                    pass

        def _assert_in_scope(addr: ipaddress.IPv4Address, raw_label: str, item_type: str) -> None:
            if target_scope is None:
                return
            if addr in approved_ips:
                return
            if any(addr in net for net in approved_cidrs):
                return
            raise ScopeValidationError(
                f"{item_type} IP '{raw_label}' is outside authorized task scope."
            )

        # 1. Validate all discovered devices IPs against general boundaries and task scope
        clean_devices: list[str] = []
        for raw_ip in submission.devices_discovered:
            addr = validate_ip_address(raw_ip)
            _assert_in_scope(addr, raw_ip, "Discovered device")
            clean_devices.append(str(addr))

        # 2. Validate all findings against general boundaries, evidence length, and task scope
        clean_findings: list[tuple[FindingSchema, str, str, str | None]] = []
        for f in submission.findings:
            addr = validate_ip_address(f.device_ip)
            _assert_in_scope(addr, f.device_ip, "Finding device")
            dev_ip = str(addr)

            # Sanitize and truncate evidence if necessary
            evidence_clean = str(f.evidence or "")
            if len(evidence_clean) > _MAX_EVIDENCE_LENGTH:
                evidence_clean = evidence_clean[:_MAX_EVIDENCE_LENGTH] + "... [truncated]"

            severity_val = f.severity.value if f.severity else None
            clean_findings.append((f, dev_ip, evidence_clean, severity_val))

        now_iso = datetime.now(timezone.utc).isoformat()
        recorded_findings = 0

        # 3. Atomically persist validated records
        with self._lock:
            conn = self._get_connection()
            with conn:
                # Record / update devices
                for dev_ip in clean_devices:
                    conn.execute(
                        """
                        INSERT INTO network_lab_devices (device_ip, first_seen, last_seen)
                        VALUES (?, ?, ?)
                        ON CONFLICT(device_ip) DO UPDATE SET
                            last_seen = excluded.last_seen;
                        """,
                        (dev_ip, now_iso, now_iso),
                    )

                # Record individual findings
                for f, dev_ip, evidence_clean, severity_val in clean_findings:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO network_lab_findings (
                            finding_id, task_id, agent_id, device_ip, port, protocol,
                            service_name, service_version, confidence, evidence,
                            cve_id, severity, attack_path_summary, remediation_guide, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            f.finding_id,
                            task_id,
                            agent_id,
                            dev_ip,
                            f.port,
                            f.protocol,
                            f.service_name,
                            f.service_version,
                            max(0.0, min(1.0, f.confidence)),
                            evidence_clean,
                            f.cve_id,
                            severity_val,
                            f.attack_path_summary,
                            f.remediation_guide,
                            now_iso,
                        ),
                    )
                    recorded_findings += 1

        _LOG.info(
            "Persisted results for task %s (agent=%s, devices=%d, findings=%d).",
            task_id,
            agent_id,
            len(clean_devices),
            recorded_findings,
        )
        return recorded_findings

    def list_findings(
        self,
        device_ip: str | None = None,
        task_id: str | None = None,
        limit: int = 100,
    ) -> list[FindingSchema]:
        """List persisted findings with optional filtering."""
        with self._lock:
            conn = self._get_connection()
            query = "SELECT finding_id, device_ip, port, protocol, service_name, service_version, confidence, evidence, cve_id, severity, attack_path_summary, remediation_guide FROM network_lab_findings"
            clauses = []
            params: list[Any] = []
            if device_ip:
                clauses.append("device_ip = ?")
                params.append(device_ip)
            if task_id:
                clauses.append("task_id = ?")
                params.append(task_id)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY created_at DESC LIMIT ?"
            params.append(max(1, min(limit, 200)))

            cursor = conn.execute(query, params)
            rows = cursor.fetchall()

        results: list[FindingSchema] = []
        for r in rows:
            results.append(
                FindingSchema(
                    finding_id=r[0],
                    device_ip=r[1],
                    port=r[2],
                    protocol=r[3],
                    service_name=r[4],
                    service_version=r[5],
                    confidence=r[6],
                    evidence=r[7] or "",
                    cve_id=r[8],
                    severity=FindingSeverity(r[9]) if r[9] else None,
                    attack_path_summary=r[10],
                    remediation_guide=r[11],
                )
            )
        return results

    def get_device_profiles(self) -> list[DeviceProfileResponse]:
        """List active device profiles with associated finding counts."""
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute(
                """
                SELECT d.device_ip, d.first_seen, d.last_seen,
                       COUNT(f.finding_id) as findings_count
                FROM network_lab_devices d
                LEFT JOIN network_lab_findings f ON d.device_ip = f.device_ip
                GROUP BY d.device_ip
                ORDER BY d.last_seen DESC;
                """
            )
            rows = cursor.fetchall()

        profiles: list[DeviceProfileResponse] = []
        for r in rows:
            dev_ip = r[0]
            # Fetch open ports and services
            ports_cursor = conn.execute(
                """
                SELECT DISTINCT port, service_name
                FROM network_lab_findings
                WHERE device_ip = ? AND port IS NOT NULL
                ORDER BY port ASC;
                """,
                (dev_ip,),
            )
            port_rows = ports_cursor.fetchall()
            open_ports = [pr[0] for pr in port_rows]
            services = [pr[1] for pr in port_rows if pr[1]]

            profiles.append(
                DeviceProfileResponse(
                    device_ip=dev_ip,
                    first_seen=r[1],
                    last_seen=r[2],
                    open_ports=open_ports,
                    services=sorted(list(set(services))),
                    findings_count=r[3],
                )
            )
        return profiles
