"""Configuration management for F.R.I.D.A.Y. Android Termux Network Discovery Agent.

Enforces strict local configuration boundaries and prevents credential leakage.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

_LOG = logging.getLogger("friday.termux_agent.config")


class AgentConfig(BaseModel):
    """Local configuration schema for Termux Agent.
    
    Local configuration is strictly authoritative and defines the maximum permissible
    operational boundaries for the agent.
    """

    backend_url: str = Field(
        ...,
        description="F.R.I.D.A.Y. FastAPI backend HTTPS URL (e.g. https://your-server.com).",
    )
    agent_id: str = Field(
        ...,
        min_length=5,
        max_length=64,
        description="Enrolled Agent ID issued by backend (e.g. fnla_...).",
    )
    agent_secret: str = Field(
        ...,
        min_length=16,
        description="Enrolled Agent raw secret token.",
    )
    approved_cidrs: list[str] = Field(
        default_factory=lambda: ["192.168.1.0/24"],
        description="Local private RFC 1918 CIDR blocks approved for assessment.",
    )
    explicit_approved_ips: list[str] = Field(
        default_factory=list,
        description="Explicit allowed individual private IP addresses.",
    )
    allowed_ports: list[int] = Field(
        default_factory=lambda: [80, 443, 22, 8080],
        description="Allowed TCP ports for bounded discovery probes.",
    )
    max_targets: int = Field(
        default=16,
        ge=1,
        le=64,
        description="Maximum target IP ceiling for a single discovery task.",
    )
    max_concurrency: int = Field(
        default=5,
        ge=1,
        le=10,
        description="Maximum concurrent TCP probes.",
    )
    connect_timeout_seconds: float = Field(
        default=1.5,
        ge=0.1,
        le=10.0,
        description="TCP socket connection timeout in seconds.",
    )
    poll_interval_seconds: float = Field(
        default=10.0,
        ge=0.01,
        le=300.0,
        description="Interval between task polling requests.",
    )
    heartbeat_interval_seconds: float = Field(
        default=30.0,
        ge=0.01,
        le=600.0,
        description="Interval between heartbeat telemetry submissions.",
    )
    max_task_duration_seconds: float = Field(
        default=180.0,
        ge=10.0,
        le=600.0,
        description="Maximum execution wall-clock time per task.",
    )
    enable_wifi_telemetry: bool = Field(
        default=False,
        description="Opt-in to transmit Wi-Fi SSID telemetry. Disabled by default to protect location privacy.",
    )

    @field_validator("backend_url")
    @classmethod
    def validate_backend_url(cls, v: str) -> str:
        s = v.strip().rstrip("/")
        parsed = urlparse(s)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise ValueError(
                f"Insecure or invalid backend URL: '{v}'. HTTPS is strictly mandatory."
            )
        return s

    @field_validator("allowed_ports")
    @classmethod
    def validate_ports(cls, ports: list[int]) -> list[int]:
        if not ports:
            raise ValueError("allowed_ports must contain at least one port.")
        clean = []
        for p in ports:
            if not (1 <= p <= 65535):
                raise ValueError(f"Invalid TCP port: {p}. Must be between 1 and 65535.")
            clean.append(p)
        return sorted(list(set(clean)))

    def __repr__(self) -> str:
        masked_secret = f"{self.agent_secret[:4]}***" if len(self.agent_secret) >= 4 else "***"
        return (
            f"AgentConfig(agent_id='{self.agent_id}', backend_url='{self.backend_url}', "
            f"agent_secret='{masked_secret}', approved_cidrs={self.approved_cidrs}, "
            f"allowed_ports={self.allowed_ports}, max_targets={self.max_targets}, "
            f"enable_wifi_telemetry={self.enable_wifi_telemetry})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def check_file_permissions(path: Path) -> None:
    """Warn if configuration file has overly permissive permissions on POSIX systems."""
    if os.name == "posix":
        try:
            mode = path.stat().st_mode
            if mode & (stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH | stat.S_IWOTH):
                _LOG.warning(
                    "Config file '%s' is readable by group/others (mode=%o). "
                    "Recommend: chmod 600 '%s'",
                    path,
                    mode & 0o777,
                    path,
                )
        except Exception as exc:
            _LOG.debug("Could not inspect config file permissions: %s", exc)


def load_config(config_path: str | Path | None = None) -> AgentConfig:
    """Load and validate agent configuration from a JSON file.
    
    Checks default locations if config_path is not specified.
    """
    if config_path is not None:
        p = Path(config_path).resolve()
    else:
        env_path = os.environ.get("FRIDAY_TERMUX_CONFIG")
        if env_path:
            p = Path(env_path).resolve()
        else:
            p = Path("termux_agent/config.json").resolve()
            if not p.exists():
                p = Path("config.json").resolve()

    if not p.is_file():
        raise FileNotFoundError(f"Configuration file not found at: '{p}'.")

    check_file_permissions(p)

    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in config file '{p}': {exc}") from exc

    if "verify_tls" in data and not bool(data["verify_tls"]):
        raise ValueError("Disabling TLS certificate verification is strictly prohibited.")

    return AgentConfig(**data)
