"""Bounded non-root TCP discovery engine for F.R.I.D.A.Y. Android Termux Agent.

Discovers responsive LAN hosts using standard TCP connection checks.
Requires zero root permissions, zero raw socket privileges, and zero ICMP packets.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from termux_agent.scope_guard import validate_private_ip

_LOG = logging.getLogger("friday.termux_agent.discovery")


@dataclass
class DiscoveryFinding:
    device_ip: str
    port: int
    protocol: str = "tcp"
    evidence: str = ""


@dataclass
class DiscoveryResult:
    task_id: str
    responsive_devices: list[str] = field(default_factory=list)
    findings: list[DiscoveryFinding] = field(default_factory=list)
    total_targets_probed: int = 0
    duration_seconds: float = 0.0
    cancelled: bool = False


class NetworkDiscoveryEngine:
    """Performs bounded TCP connect checks to discover active LAN hosts."""

    @staticmethod
    def probe_tcp_port(
        ip: str,
        port: int,
        timeout: float,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Attempt a standard TCP connection to a single ip:port.
        
        Returns True if the connection succeeds (SYN-ACK received).
        Returns False on timeout, connection refused, host unreachable, or cancellation.
        """
        if stop_event is not None and stop_event.is_set():
            return False

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(max(0.1, timeout))
        try:
            res = sock.connect_ex((ip, port))
            return res == 0
        except (socket.timeout, socket.error, OSError):
            return False
        finally:
            try:
                sock.close()
            except Exception:
                pass

    @classmethod
    def generate_candidate_targets(
        cls,
        cidrs: list[str],
        explicit_ips: list[str],
        max_targets: int,
    ) -> list[str]:
        """Generate a bounded list of candidate host IP strings within authorized scope."""
        candidates: list[str] = []
        seen: set[str] = set()

        # Add explicit IPs first
        for ip_str in explicit_ips:
            try:
                addr = validate_private_ip(ip_str)
                s = str(addr)
                if s not in seen:
                    candidates.append(s)
                    seen.add(s)
            except Exception as exc:
                _LOG.debug("Skipping invalid target IP '%s': %s", ip_str, exc)
            if len(candidates) >= max_targets:
                return candidates

        # Expand CIDRs if capacity remains
        for cidr_str in cidrs:
            try:
                net = ipaddress.IPv4Network(cidr_str, strict=False)
                for host in net.hosts():
                    s = str(host)
                    if s not in seen:
                        candidates.append(s)
                        seen.add(s)
                    if len(candidates) >= max_targets:
                        return candidates
            except Exception as exc:
                _LOG.debug("Skipping invalid CIDR '%s': %s", cidr_str, exc)

        return candidates

    def run_discovery(
        self,
        plan: dict[str, Any],
        stop_event: threading.Event | None = None,
    ) -> DiscoveryResult:
        """Execute bounded TCP discovery based on validated task plan.
        
        Respects concurrency limits, timeout, and cancellation events.
        """
        task_id = plan["task_id"]
        cidrs = plan.get("cidrs", [])
        explicit_ips = plan.get("ips", [])
        ports = plan.get("ports", [80, 443, 22])
        max_targets = plan.get("max_targets", 16)
        concurrency = plan.get("max_concurrency", 5)
        connect_timeout = plan.get("connect_timeout_seconds", 1.5)
        task_timeout = plan.get("scan_timeout_seconds", 180.0)

        if stop_event is None:
            stop_event = threading.Event()

        start_time = time.monotonic()
        targets = self.generate_candidate_targets(cidrs, explicit_ips, max_targets)
        _LOG.info("Starting discovery for task %s over %d candidate targets on ports %s.", task_id, len(targets), ports)

        responsive_devices: set[str] = set()
        findings: list[DiscoveryFinding] = []
        cancelled = False

        # Create work items: (target_ip, port)
        work_items: list[tuple[str, int]] = []
        for target in targets:
            for port in ports:
                work_items.append((target, port))

        def _worker(item: tuple[str, int]) -> tuple[str, int, bool]:
            ip, port = item
            if stop_event.is_set() or (time.monotonic() - start_time) > task_timeout:
                return ip, port, False
            success = self.probe_tcp_port(ip, port, timeout=connect_timeout, stop_event=stop_event)
            return ip, port, success

        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_item = {executor.submit(_worker, item): item for item in work_items}
            for future in concurrent.futures.as_completed(future_to_item):
                if stop_event.is_set() or (time.monotonic() - start_time) > task_timeout:
                    cancelled = True
                    # Cancel remaining futures
                    for f in future_to_item:
                        f.cancel()
                    break

                try:
                    ip, port, success = future.result()
                    if success:
                        responsive_devices.add(ip)
                        findings.append(
                            DiscoveryFinding(
                                device_ip=ip,
                                port=port,
                                protocol="tcp",
                                evidence=f"TCP connection to {ip}:{port} succeeded (SYN-ACK received).",
                            )
                        )
                except Exception as exc:
                    _LOG.debug("Error during probe: %s", exc)

        duration = round(time.monotonic() - start_time, 2)
        sorted_devices = sorted(list(responsive_devices))
        _LOG.info(
            "Discovery finished for task %s: %d responsive devices, %d open ports in %.2fs (cancelled=%s).",
            task_id,
            len(sorted_devices),
            len(findings),
            duration,
            cancelled,
        )

        return DiscoveryResult(
            task_id=task_id,
            responsive_devices=sorted_devices,
            findings=findings,
            total_targets_probed=len(targets),
            duration_seconds=duration,
            cancelled=cancelled,
        )

