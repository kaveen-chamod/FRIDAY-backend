"""Result structure construction and evidence sanitation for Termux Agent.

Converts discovery results into Stage B TaskResultSubmissionRequest payloads,
enforces evidence size limits, and verifies scope boundaries before submission.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from termux_agent.network_discovery import DiscoveryResult
from termux_agent.scope_guard import ScopeGuard, ScopeViolationError, validate_private_ip

_LOG = logging.getLogger("friday.termux_agent.results")
_MAX_EVIDENCE_LENGTH = 16_384


class ResultBuilder:
    """Builds and validates structured scan results for the backend."""

    def __init__(self, scope_guard: ScopeGuard) -> None:
        self.scope_guard = scope_guard

    def build_submission(
        self,
        discovery_result: DiscoveryResult,
        task_plan: dict[str, Any],
        error_message: str | None = None,
    ) -> dict[str, Any]:
        """Convert a DiscoveryResult into a verified submission dictionary."""
        # Determine status
        if discovery_result.cancelled:
            status = "FAILED"
            final_error = error_message or "Discovery was cancelled before completion."
        elif error_message:
            status = "FAILED"
            final_error = error_message
        else:
            status = "COMPLETED"
            final_error = None

        # Pre-validate all responsive devices against local scope
        clean_devices: list[str] = []
        for raw_ip in discovery_result.responsive_devices:
            addr = validate_private_ip(raw_ip)
            if not self.scope_guard.is_ip_in_local_scope(addr):
                raise ScopeViolationError(
                    f"Discovered device IP '{raw_ip}' is outside locally authorized scope. "
                    "Halting submission to protect network boundaries."
                )
            clean_devices.append(str(addr))

        # Build and validate findings
        clean_findings: list[dict[str, Any]] = []
        for f in discovery_result.findings:
            addr = validate_private_ip(f.device_ip)
            if not self.scope_guard.is_ip_in_local_scope(addr):
                raise ScopeViolationError(
                    f"Finding device IP '{f.device_ip}' is outside locally authorized scope."
                )

            evidence = str(f.evidence or "")
            if len(evidence) > _MAX_EVIDENCE_LENGTH:
                evidence = evidence[:_MAX_EVIDENCE_LENGTH] + "... [truncated]"

            finding_id = f"fnlf_{uuid.uuid4().hex[:16]}"
            clean_findings.append(
                {
                    "finding_id": finding_id,
                    "device_ip": str(addr),
                    "port": f.port,
                    "protocol": f.protocol or "tcp",
                    "confidence": 1.0,
                    "evidence": evidence,
                }
            )

        raw_metadata = {
            "total_targets_probed": discovery_result.total_targets_probed,
            "duration_seconds": discovery_result.duration_seconds,
            "probed_ports": task_plan.get("ports", []),
            "agent_type": "termux_python",
        }

        return {
            "status": status,
            "error_message": final_error,
            "devices_discovered": clean_devices,
            "findings": clean_findings,
            "raw_metadata": raw_metadata,
        }

