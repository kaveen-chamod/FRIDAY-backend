"""Scope validation & defense-in-depth policy enforcement for F.R.I.D.A.Y. Network Security Lab.

The cloud backend validates all requested scopes to prevent invalid, public, or malformed
targets from being queued. The future Termux agent's local configuration remains authoritative.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

from app.network_lab.schemas import ScopeConfig


_SAFE_IP_PATTERN = re.compile(r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$")
_SAFE_CIDR_PATTERN = re.compile(r"^(?:(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(?:25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)/(?:[0-9]|[12][0-9]|3[0-2])$")

MAX_ALLOWED_TARGETS = 64
MAX_ALLOWED_CONCURRENCY = 10
MAX_ALLOWED_PORTS = 100
MAX_ALLOWED_TIMEOUT_SECONDS = 600.0


class ScopeValidationError(ValueError):
    """Raised when an IP, CIDR, or port scope violates authorized boundaries."""


def validate_ip_address(ip_str: str) -> ipaddress.IPv4Address:
    """Validate that an IP string is a syntactically valid private IPv4 address.
    
    Rejects public IP addresses, loopback, multicast, and malformed strings.
    """
    s = str(ip_str).strip()
    if not _SAFE_IP_PATTERN.fullmatch(s):
        raise ScopeValidationError(f"Target '{s}' is not a valid IPv4 address.")
    try:
        addr = ipaddress.IPv4Address(s)
    except ValueError as exc:
        raise ScopeValidationError(f"Invalid IPv4 address '{s}': {exc}") from exc

    if not addr.is_private:
        raise ScopeValidationError(
            f"Target IP '{s}' is a public address. The Network Security Lab strictly prohibits scanning public Internet IP addresses."
        )
    if addr.is_loopback:
        raise ScopeValidationError(
            f"Target IP '{s}' is a loopback address (127.0.0.0/8). Scan targets must be valid LAN hosts."
        )
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        raise ScopeValidationError(
            f"Target IP '{s}' is a multicast/reserved address and cannot be assessed."
        )
    return addr


def validate_cidr_range(cidr_str: str) -> ipaddress.IPv4Network:
    """Validate that a CIDR string is a valid private IPv4 network.
    
    Rejects public networks and networks larger than /16 to prevent excessive load.
    """
    s = str(cidr_str).strip()
    if not _SAFE_CIDR_PATTERN.fullmatch(s):
        raise ScopeValidationError(f"CIDR '{s}' is not a valid IPv4 network expression.")
    try:
        network = ipaddress.IPv4Network(s, strict=False)
    except ValueError as exc:
        raise ScopeValidationError(f"Invalid IPv4 CIDR '{s}': {exc}") from exc

    if not network.is_private:
        raise ScopeValidationError(
            f"CIDR range '{s}' contains public IP addresses. Only private RFC 1918 networks are permitted."
        )
    if network.prefixlen < 16:
        raise ScopeValidationError(
            f"CIDR range '{s}' is excessively broad (prefix /{network.prefixlen}). Minimum prefix is /16."
        )
    return network


def validate_scope_config(scope: ScopeConfig) -> dict[str, Any]:
    """Validate an entire ScopeConfig object.
    
    Returns a normalized, canonical scope dictionary or raises ScopeValidationError.
    """
    if not scope.cidrs and not scope.ips:
        raise ScopeValidationError("Scope configuration must specify at least one CIDR range or target IP.")

    normalized_ips: list[str] = []
    for ip in scope.ips:
        addr = validate_ip_address(ip)
        normalized_ips.append(str(addr))

    normalized_cidrs: list[str] = []
    for cidr in scope.cidrs:
        net = validate_cidr_range(cidr)
        normalized_cidrs.append(str(net))

    # Verify that explicit target IPs fall within declared CIDRs if both are specified
    if normalized_cidrs and normalized_ips:
        networks = [ipaddress.IPv4Network(c) for c in normalized_cidrs]
        for ip_text in normalized_ips:
            addr = ipaddress.IPv4Address(ip_text)
            if not any(addr in net for net in networks):
                raise ScopeValidationError(
                    f"Target IP '{ip_text}' does not fall within any of the approved CIDR ranges ({normalized_cidrs})."
                )

    if len(normalized_ips) > scope.max_targets or len(normalized_ips) > MAX_ALLOWED_TARGETS:
        raise ScopeValidationError(
            f"Target IP count ({len(normalized_ips)}) exceeds maximum allowed ceiling of {min(scope.max_targets, MAX_ALLOWED_TARGETS)}."
        )

    if scope.max_concurrency > MAX_ALLOWED_CONCURRENCY:
        raise ScopeValidationError(
            f"Concurrency ({scope.max_concurrency}) exceeds maximum allowed ceiling of {MAX_ALLOWED_CONCURRENCY}."
        )

    if scope.scan_timeout_seconds > MAX_ALLOWED_TIMEOUT_SECONDS:
        raise ScopeValidationError(
            f"Scan timeout ({scope.scan_timeout_seconds}s) exceeds maximum allowed ceiling of {MAX_ALLOWED_TIMEOUT_SECONDS}s."
        )

    return {
        "cidrs": sorted(list(set(normalized_cidrs))),
        "ips": sorted(list(set(normalized_ips))),
        "ports": sorted(list(set(scope.ports))),
        "max_targets": scope.max_targets,
        "max_concurrency": scope.max_concurrency,
        "scan_timeout_seconds": scope.scan_timeout_seconds,
    }


def validate_cidr_block(cidr_str: str) -> ipaddress.IPv4Network:
    """Alias for validate_cidr_range."""
    return validate_cidr_range(cidr_str)


def validate_scope_targets(
    ips: list[str] | None = None,
    cidrs: list[str] | None = None,
    ports: list[int] | None = None,
    max_targets: int = 16,
) -> tuple[list[str], list[str], list[int]]:
    """Validate and normalize scope targets, raising ScopeValidationError on violation."""
    cfg = ScopeConfig(
        ips=ips or [],
        cidrs=cidrs or [],
        ports=ports or [],
        max_targets=max_targets,
    )
    res = validate_scope_config(cfg)
    return res["ips"], res["cidrs"], res["ports"]

