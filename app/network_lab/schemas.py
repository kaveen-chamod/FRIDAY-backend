"""Pydantic schemas and data contracts for F.R.I.D.A.Y. Network Security Lab."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field, field_validator


class TaskType(str, Enum):
    DISCOVERY = "DISCOVERY"
    PORT_CHECK = "PORT_CHECK"
    SERVICE_INSPECT = "SERVICE_INSPECT"


class TaskStatus(str, Enum):
    QUEUED = "QUEUED"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class FindingSeverity(str, Enum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class ScopeConfig(BaseModel):
    cidrs: list[str] = Field(default_factory=list, max_length=16)
    ips: list[str] = Field(default_factory=list, max_length=64)
    ports: list[int] = Field(default_factory=list, max_length=100)
    max_targets: int = Field(default=16, ge=1, le=64)
    max_concurrency: int = Field(default=5, ge=1, le=10)
    scan_timeout_seconds: float = Field(default=180.0, ge=5.0, le=600.0)

    @field_validator("ports")
    @classmethod
    def validate_port_numbers(cls, ports: list[int]) -> list[int]:
        for p in ports:
            if not (1 <= p <= 65535):
                raise ValueError(f"Port number {p} is outside valid TCP range (1-65535).")
        return sorted(list(set(ports)))


class AgentRegistrationRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    master_passphrase: str = Field(min_length=1, max_length=1024)

    @field_validator("name")
    @classmethod
    def validate_agent_name(cls, v: str) -> str:
        s = v.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", s):
            raise ValueError("Agent name must be 1-64 alphanumeric characters, underscores, or hyphens.")
        return s


class AgentRegistrationResponse(BaseModel):
    agent_id: str
    name: str
    agent_secret: str
    created_at: str
    message: str = "Store the agent_secret securely. It will never be displayed again."


class AgentHeartbeatRequest(BaseModel):
    ip_address: str | None = Field(default=None, max_length=64)
    battery_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    wifi_ssid: str | None = Field(default=None, max_length=128)
    status: str = Field(default="IDLE", max_length=32)


class AgentHeartbeatResponse(BaseModel):
    acknowledged: bool = True
    server_time: str
    has_pending_tasks: bool = False


class AgentStatusResponse(BaseModel):
    agent_id: str
    name: str
    status: str
    created_at: str
    last_heartbeat: str | None = None
    ip_address: str | None = None
    battery_pct: float | None = None
    wifi_ssid: str | None = None
    assigned_tasks_count: int = 0


class TaskCreateRequest(BaseModel):
    task_type: TaskType
    target_scope: ScopeConfig
    description: str = Field(default="", max_length=500)
    ttl_seconds: int = Field(default=1800, ge=60, le=86400)
    assigned_agent_id: str | None = Field(default=None, max_length=64)


class TaskResponse(BaseModel):
    task_id: str
    agent_id: str | None = None
    task_type: TaskType
    target_scope: ScopeConfig
    status: TaskStatus
    description: str = ""
    created_at: str
    assigned_at: str | None = None
    completed_at: str | None = None
    error_message: str | None = None


class FindingSchema(BaseModel):
    finding_id: str = Field(min_length=1, max_length=128)
    device_ip: str = Field(min_length=7, max_length=45)
    port: int | None = Field(default=None, ge=1, le=65535)
    protocol: str = Field(default="tcp", max_length=16)
    service_name: str | None = Field(default=None, max_length=64)
    service_version: str | None = Field(default=None, max_length=128)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    evidence: str = Field(default="", max_length=16384)
    cve_id: str | None = Field(default=None, max_length=64)
    severity: FindingSeverity | None = None
    attack_path_summary: str | None = Field(default=None, max_length=2048)
    remediation_guide: str | None = Field(default=None, max_length=2048)


class TaskResultSubmissionRequest(BaseModel):
    status: TaskStatus
    error_message: str | None = Field(default=None, max_length=1000)
    devices_discovered: list[str] = Field(default_factory=list, max_length=256)
    findings: list[FindingSchema] = Field(default_factory=list, max_length=256)
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("status")
    @classmethod
    def validate_terminal_status(cls, v: TaskStatus) -> TaskStatus:
        if v not in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            raise ValueError("Result submission status must be COMPLETED or FAILED.")
        return v


class DeviceProfileResponse(BaseModel):
    device_ip: str
    first_seen: str
    last_seen: str
    open_ports: list[int] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)
    findings_count: int = 0

