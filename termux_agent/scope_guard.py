"""Authoritative local scope enforcement for F.R.I.D.A.Y. Android Termux Agent.

Enforces defense-in-depth: the local Android configuration is the ultimate authority.
Cloud backend tasks cannot expand permissions beyond the locally authorized boundary.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from datetime import datetime, timezone
from typing import Any

from termux_agent.config import AgentConfig

_LOG = logging.getLogger("friday.termux_agent.scope")

_SAFE_IP_PATTERN = re.compile(
    r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$"
)
_SAFE_CIDR_PATTERN = re.compile(
    r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)/(?:[0-9]|[12][0-9]|3[0-2])$"
)

_RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)


class ScopeViolationError(ValueError):
    """Raised when an IP, CIDR, port, or task violates local security boundaries."""


class TaskValidationError(ValueError):
    """Raised when a task is malformed, unsupported, or expired."""


def validate_private_ip(ip_str: str) -> ipaddress.IPv4Address:
    """Validate that an IP is a valid private RFC 1918 IPv4 address.
    
    Rejects public, loopback, multicast, link-local, unspecified, and malformed strings.
    """
    s = str(ip_str).strip()
    if not _SAFE_IP_PATTERN.fullmatch(s):
        raise ScopeViolationError(f"Target '{s}' is not a syntactically valid IPv4 address.")

    try:
        addr = ipaddress.IPv4Address(s)
    except ValueError as exc:
        raise ScopeViolationError(f"Invalid IPv4 address '{s}': {exc}") from exc

    if addr.is_loopback:
        raise ScopeViolationError(
            f"Target IP '{s}' is a loopback address (127.0.0.0/8). Local host scans are disallowed."
        )
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified or addr.is_link_local:
        raise ScopeViolationError(
            f"Target IP '{s}' is a multicast/reserved/link-local address and cannot be assessed."
        )
    if not any(addr in net for net in _RFC1918_NETWORKS):
        raise ScopeViolationError(
            f"Target IP '{s}' is not an RFC 1918 private LAN address. Public and non-LAN scanning is strictly prohibited."
        )
    return addr


def validate_private_cidr(cidr_str: str) -> ipaddress.IPv4Network:
    """Validate that a CIDR string is a valid private RFC 1918 IPv4 network.
    
    Rejects public ranges and prefixes broader than /16 to prevent excessive network load.
    """
    s = str(cidr_str).strip()
    if not _SAFE_CIDR_PATTERN.fullmatch(s):
        raise ScopeViolationError(f"CIDR '{s}' is not a syntactically valid IPv4 network.")

    try:
        net = ipaddress.IPv4Network(s, strict=False)
    except ValueError as exc:
        raise ScopeViolationError(f"Invalid IPv4 CIDR '{s}': {exc}") from exc

    if not any(net.subnet_of(rfc_net) for rfc_net in _RFC1918_NETWORKS):
        raise ScopeViolationError(
            f"CIDR range '{s}' is not within RFC 1918 private subnets. Only 10.0.0.0/8, 172.16.0.0/12, or 192.168.0.0/16 are permitted."
        )
    if net.prefixlen < 16:
        raise ScopeViolationError(
            f"CIDR range '{s}' is excessively broad (/{net.prefixlen}). Minimum prefix is /16."
        )
    return net


class ScopeGuard:
    """Evaluates and enforces authoritative local boundaries against backend tasks."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.approved_networks: list[ipaddress.IPv4Network] = []
        self.approved_explicit_ips: set[ipaddress.IPv4Address] = set()

        # Parse and validate local approved CIDRs
        if not config.approved_cidrs and not config.explicit_approved_ips:
            raise ScopeViolationError("Local configuration must approve at least one CIDR range or explicit IP.")

        for c in config.approved_cidrs:
            net = validate_private_cidr(c)
            self.approved_networks.append(net)

        for ip in config.explicit_approved_ips:
            addr = validate_private_ip(ip)
            self.approved_explicit_ips.add(addr)

    def is_ip_in_local_scope(self, ip: str | ipaddress.IPv4Address) -> bool:
        """Check whether an IP address belongs to locally approved CIDRs or explicit IPs."""
        if isinstance(ip, str):
            try:
                addr = validate_private_ip(ip)
            except ScopeViolationError:
                return False
        else:
            addr = ip

        if addr in self.approved_explicit_ips:
            return True
        return any(addr in net for net in self.approved_networks)

    def is_cidr_in_local_scope(self, cidr: str | ipaddress.IPv4Network) -> bool:
        """Check whether a CIDR network is a subnetwork of any locally approved CIDR."""
        if isinstance(cidr, str):
            try:
                net = validate_private_cidr(cidr)
            except ScopeViolationError:
                return False
        else:
            net = cidr

        return any(net.subnet_of(approved_net) for approved_net in self.approved_networks)

    def validate_backend_task(self, task_data: dict[str, Any]) -> dict[str, Any]:
        """Validate an incoming task from the backend against local authoritative scope.
        
        Returns a normalized, bounded execution plan or raises ScopeViolationError/TaskValidationError.
        """
        task_id = str(task_data.get("task_id") or "")
        if not task_id:
            raise TaskValidationError("Task is missing 'task_id'.")

        # 1. Supported task type check: Stage C supports DISCOVERY only
        raw_type = str(task_data.get("task_type") or "").upper()
        if raw_type != "DISCOVERY":
            raise TaskValidationError(
                f"Task type '{raw_type}' is not supported by this agent. "
                "Stage C supports 'DISCOVERY' tasks only."
            )

        # 2. Status check: task must be ASSIGNED
        status = str(task_data.get("status") or "").upper()
        if status != "ASSIGNED":
            raise TaskValidationError(f"Cannot execute task '{task_id}' with status '{status}'. Must be ASSIGNED.")

        # 3. Agent assignment check
        assigned_agent = task_data.get("agent_id")
        if assigned_agent and assigned_agent != self.config.agent_id:
            raise TaskValidationError(
                f"Task '{task_id}' is assigned to agent '{assigned_agent}', not this agent ('{self.config.agent_id}')."
            )

        # 4. Check expiration if provided
        created_at_str = task_data.get("created_at")
        expires_at_str = task_data.get("expires_at")
        now = datetime.now(timezone.utc)
        if expires_at_str:
            expires_at = None
            try:
                expires_at = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
            except (ValueError, TypeError) as exc:
                _LOG.warning("Could not parse task expiration '%s': %s", expires_at_str, exc)
            if expires_at is not None and now >= expires_at:
                raise TaskValidationError(f"Task '{task_id}' expired at {expires_at_str}.")

        # 5. Extract and validate target scope
        scope_dict = task_data.get("target_scope") or {}
        task_cidrs = scope_dict.get("cidrs") or []
        task_ips = scope_dict.get("ips") or []

        if not task_cidrs and not task_ips:
            raise ScopeViolationError(f"Task '{task_id}' contains no target CIDRs or IPs.")

        validated_task_cidrs: list[ipaddress.IPv4Network] = []
        for c in task_cidrs:
            net = validate_private_cidr(c)
            # Verify backend CIDR is within locally approved CIDRs
            if not self.is_cidr_in_local_scope(net):
                raise ScopeViolationError(
                    f"Task '{task_id}' requested CIDR '{c}' which is outside locally approved scope "
                    f"({self.config.approved_cidrs}). Local scope is authoritative."
                )
            validated_task_cidrs.append(net)

        validated_task_ips: list[ipaddress.IPv4Address] = []
        for ip in task_ips:
            addr = validate_private_ip(ip)
            # Verify backend explicit IP is within locally approved scope
            if not self.is_ip_in_local_scope(addr):
                raise ScopeViolationError(
                    f"Task '{task_id}' requested explicit IP '{ip}' which is outside locally approved scope. "
                    "Local scope is authoritative."
                )
            validated_task_ips.append(addr)

        # 6. Validate & intersect requested ports with local allowed ports
        requested_ports = scope_dict.get("ports") or []
        if requested_ports:
            clean_requested = []
            for p in requested_ports:
                if 1 <= int(p) <= 65535:
                    clean_requested.append(int(p))
            effective_ports = sorted(list(set(clean_requested).intersection(self.config.allowed_ports)))
            if not effective_ports:
                raise ScopeViolationError(
                    f"Task '{task_id}' requested ports {requested_ports}, but none fall within locally "
                    f"allowed ports ({self.config.allowed_ports})."
                )
        else:
            effective_ports = list(self.config.allowed_ports)

        # 7. Apply local caps to concurrency, targets, and timeout (local config overrides cloud)
        task_max_targets = int(scope_dict.get("max_targets") or self.config.max_targets)
        effective_max_targets = min(task_max_targets, self.config.max_targets)

        task_concurrency = int(scope_dict.get("max_concurrency") or self.config.max_concurrency)
        effective_concurrency = min(task_concurrency, self.config.max_concurrency)

        task_timeout = float(scope_dict.get("scan_timeout_seconds") or self.config.max_task_duration_seconds)
        effective_timeout = min(task_timeout, self.config.max_task_duration_seconds)

        return {
            "task_id": task_id,
            "task_type": "DISCOVERY",
            "cidrs": [str(net) for net in validated_task_cidrs],
            "ips": [str(addr) for addr in validated_task_ips],
            "ports": effective_ports,
            "max_targets": effective_max_targets,
            "max_concurrency": effective_concurrency,
            "scan_timeout_seconds": effective_timeout,
            "connect_timeout_seconds": self.config.connect_timeout_seconds,
        }
