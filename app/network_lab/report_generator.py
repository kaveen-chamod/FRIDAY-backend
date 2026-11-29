"""Assessment report generator for F.R.I.D.A.Y. Network Security Lab.

Synthesizes discovered devices, open ports, identified services, and vulnerability
findings into structured JSON summaries and human-readable Markdown reports.

STRICT DEFENSIVE BOUNDARY:
Reports contain defensive risk summaries and vendor-aligned remediation checklists.
Reports do NOT contain weaponized exploits or offensive execution payloads.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from app.network_lab.schemas import (
    DeviceProfileResponse,
    FindingSchema,
    FindingSeverity,
)

_LOG = logging.getLogger("friday.network_lab.report")

def redact_sensitive_strings(text: str) -> str:
    """Redact passwords, private keys, and secrets from report text."""
    if not text:
        return text
    # 1. Redact PEM private keys
    sanitized = re.sub(
        r"-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]+?-----END [A-Z ]+ PRIVATE KEY-----",
        "[REDACTED PRIVATE KEY]",
        text,
    )
    # 2. Redact key-value secrets and tokens
    sanitized = re.sub(
        r"(?i)(password|passwd|secret|api_key|token|bearer|fnla_)[=:\s]+(['\"]?)([^\s'\"]{6,})\2",
        r"\1: [REDACTED]",
        sanitized,
    )
    return sanitized


class ReportGenerator:
    """Generates defensive audit reports from discovery and assessment findings."""

    @classmethod
    def generate_json_report(
        cls,
        devices: list[DeviceProfileResponse],
        findings: list[FindingSchema],
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Generate structured JSON report representation."""
        now_iso = datetime.now(timezone.utc).isoformat()

        severity_counts = {
            FindingSeverity.CRITICAL.value: 0,
            FindingSeverity.HIGH.value: 0,
            FindingSeverity.MEDIUM.value: 0,
            FindingSeverity.LOW.value: 0,
            FindingSeverity.INFO.value: 0,
            "UNSPECIFIED": 0,
        }

        sanitized_findings: list[dict[str, Any]] = []
        for f in findings:
            sev = f.severity.value if f.severity else "UNSPECIFIED"
            if sev in severity_counts:
                severity_counts[sev] += 1
            else:
                severity_counts["UNSPECIFIED"] += 1

            finding_dict = f.model_dump()
            finding_dict["evidence"] = redact_sensitive_strings(f.evidence)
            sanitized_findings.append(finding_dict)

        return {
            "title": "F.R.I.D.A.Y. Local Network Security Assessment",
            "generated_at": now_iso,
            "summary": {
                "total_devices_discovered": len(devices),
                "total_findings": len(findings),
                "severity_breakdown": severity_counts,
            },
            "devices": [d.model_dump() for d in devices],
            "findings": sanitized_findings,
            "metadata": metadata or {},
        }

    @classmethod
    def generate_markdown_report(
        cls,
        devices: list[DeviceProfileResponse],
        findings: list[FindingSchema],
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Generate human-readable Markdown security assessment report."""
        report = cls.generate_json_report(devices, findings, metadata)
        summary = report["summary"]
        sev = summary["severity_breakdown"]

        lines = [
            "# 🛡️ F.R.I.D.A.Y. Network Security Lab — Assessment Report",
            "",
            f"**Generated:** `{report['generated_at']}`  ",
            f"**Environment:** Defensive Network Security Lab  ",
            "",
            "---",
            "",
            "## 1. Executive Summary",
            "",
            f"- **Devices Discovered:** {summary['total_devices_discovered']}",
            f"- **Total Findings:** {summary['total_findings']}",
            "",
            "### Finding Severity Distribution",
            "| Severity | Count |",
            "| :--- | :--- |",
            f"| 🔴 **CRITICAL** | {sev['CRITICAL']} |",
            f"| 🟠 **HIGH** | {sev['HIGH']} |",
            f"| 🟡 **MEDIUM** | {sev['MEDIUM']} |",
            f"| 🔵 **LOW** | {sev['LOW']} |",
            f"| ⚪ **INFO** | {sev['INFO']} |",
            "",
            "---",
            "",
            "## 2. Discovered Network Assets",
            "",
        ]

        if not devices:
            lines.append("_No devices recorded in current scope._\n")
        else:
            lines.append("| Device IP | First Seen | Last Seen | Open Ports | Services | Findings |")
            lines.append("| :--- | :--- | :--- | :--- | :--- | :--- |")
            for d in devices:
                ports_str = ", ".join(str(p) for p in d.open_ports) or "None detected"
                services_str = ", ".join(d.services) or "None"
                lines.append(
                    f"| `{d.device_ip}` | {d.first_seen[:19]} | {d.last_seen[:19]} | {ports_str} | {services_str} | {d.findings_count} |"
                )
            lines.append("")

        lines.extend([
            "---",
            "",
            "## 3. Security Findings & Risk Profiles",
            "",
        ])

        if not findings:
            lines.append("_No vulnerability or service exposure findings recorded._\n")
        else:
            for i, f in enumerate(findings, 1):
                sev_badge = f.severity.value if f.severity else "UNSPECIFIED"
                lines.append(f"### {i}. [{sev_badge}] Finding `{f.finding_id}` on `{f.device_ip}`")
                lines.append(f"- **Port / Protocol:** `{f.port or 'N/A'}/{f.protocol}`")
                lines.append(f"- **Service:** `{f.service_name or 'Unknown'}` ({f.service_version or 'N/A'})")
                if f.cve_id:
                    lines.append(f"- **Reference / CVE:** `{f.cve_id}`")
                lines.append(f"- **Confidence:** `{f.confidence * 100:.0f}%`")
                lines.append("")
                lines.append("**Conceptual Risk Analysis:**")
                lines.append(f"> {f.attack_path_summary or 'Service exposed without identified direct exploit vector.'}")
                lines.append("")
                lines.append("**Remediation & Hardening Guidance:**")
                lines.append(f"{f.remediation_guide or 'Review device configuration according to vendor security best practices.'}")
                lines.append("")
                if f.evidence:
                    clean_evidence = redact_sensitive_strings(f.evidence)
                    lines.append("**Sanitized Evidence:**")
                    lines.append(f"```\n{clean_evidence}\n```")
                    lines.append("")

        lines.extend([
            "---",
            "",
            "## 4. Vendor-Aligned Remediation Checklist",
            "",
            "1. **Isolate IoT and Surveillance Hardware:** Place smart devices, IP cameras, and home automation hubs on an isolated VLAN.",
            "2. **Eliminate Legacy Protocols:** Disable Telnet and SMBv1 globally; transition management to SSH (v2) and HTTPS.",
            "3. **Enforce Strong Credentials:** Change all default manufacturer passwords; enable multi-factor authentication where supported.",
            "4. **Disable Border UPnP:** Turn off Universal Plug and Play on border gateways to prevent unintended external exposure.",
            "5. **Maintain Firmware Patching:** Verify device firmware is updated to resolve known manufacturer vulnerabilities.",
            "",
            "_Report generated autonomously by F.R.I.D.A.Y. Network Security Lab._",
        ])

        return "\n".join(lines)
