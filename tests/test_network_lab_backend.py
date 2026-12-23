"""Comprehensive test suite for F.R.I.D.A.Y. Network Security Lab Backend Foundation.

Verifies:
- RFC 1918 private scope validation & rejection of public/loopback/multicast/malformed IPs.
- Salted PBKDF2 agent credential hashing, constant-time verification, and revocation.
- Strict task lifecycle state machine, atomic polling, TTL expiration, and cancellation.
- Result evidence validation, device profiling, and boundary enforcement.
- Educational vulnerability intelligence enrichment and strictly defensive posture.
- Secret redaction and report generation in JSON and Markdown.
- FastAPI endpoints with feature flag enforcement, Owner token auth, Master Passphrase check,
  and cross-agent isolation.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from app import access_control
from app.main import app
from app.network_lab import (
    AgentHeartbeatRequest,
    AgentRecord,
    AgentRegistry,
    DeviceProfileResponse,
    FindingSchema,
    FindingSeverity,
    ReportGenerator,
    ResultAnalyzer,
    ResultValidationError,
    ScopeConfig,
    ScopeValidationError,
    TaskManager,
    TaskNotFoundError,
    TaskResponse,
    TaskResultSubmissionRequest,
    TaskStateError,
    TaskStatus,
    TaskType,
    VulnerabilityIntelligence,
    set_network_lab_components,
    validate_cidr_block,
    validate_ip_address,
    validate_scope_targets,
)


class ScopeValidatorUnitTests(unittest.TestCase):
    """Test strict private network boundary enforcement."""

    def test_accepts_valid_rfc1918_private_ips(self):
        valid_ips = [
            "10.0.0.1",
            "10.254.100.5",
            "172.16.0.1",
            "172.31.255.254",
            "192.168.1.1",
            "192.168.100.254",
        ]
        for ip_str in valid_ips:
            res = validate_ip_address(ip_str)
            self.assertTrue(res.is_private)
            self.assertEqual(str(res), ip_str)

    def test_rejects_public_loopback_and_multicast_ips(self):
        invalid_ips = [
            "8.8.8.8",           # Public DNS
            "1.1.1.1",           # Public DNS
            "127.0.0.1",         # Loopback
            "127.0.0.2",         # Loopback
            "224.0.0.1",         # Multicast
            "239.255.255.250",   # SSDP Multicast
            "255.255.255.255",   # Broadcast
            "0.0.0.0",           # Unspecified
            "::1",               # IPv6 loopback
            "fe80::1",           # IPv6 link-local
            "not-an-ip",         # Malformed
            "192.168.1.300",     # Out of range
            "192.168.1.1; rm -rf /",  # Injection payload
        ]
        for bad_ip in invalid_ips:
            with self.assertRaises(ScopeValidationError, msg=f"Should reject {bad_ip}"):
                validate_ip_address(bad_ip)

    def test_accepts_valid_rfc1918_cidr_blocks(self):
        valid_cidrs = [
            "192.168.1.0/24",
            "192.168.0.0/20",
            "10.0.0.0/24",
            "10.10.0.0/16",
            "172.16.0.0/24",
        ]
        for cidr_str in valid_cidrs:
            net = validate_cidr_block(cidr_str)
            self.assertTrue(net.is_private)

    def test_rejects_broad_or_public_cidrs(self):
        invalid_cidrs = [
            "0.0.0.0/0",       # Entire internet
            "10.0.0.0/8",       # Too broad (< /16)
            "8.8.8.0/24",       # Public CIDR
            "127.0.0.0/8",      # Loopback CIDR
            "224.0.0.0/4",      # Multicast CIDR
            "192.168.1.0/33",   # Invalid prefix
            "invalid-cidr",     # Malformed
        ]
        for bad_cidr in invalid_cidrs:
            with self.assertRaises(ScopeValidationError, msg=f"Should reject {bad_cidr}"):
                validate_cidr_block(bad_cidr)

    def test_validate_scope_targets_with_limits(self):
        # Valid batch
        ips = ["192.168.1.10", "192.168.1.11"]
        cidrs = ["192.168.1.0/28"]
        ports = [80, 443, 8080]
        cleaned_ips, cleaned_cidrs, cleaned_ports = validate_scope_targets(
            ips=ips, cidrs=cidrs, ports=ports, max_targets=16
        )
        self.assertEqual(len(cleaned_ips), 2)
        self.assertEqual(len(cleaned_cidrs), 1)
        self.assertEqual(cleaned_ports, [80, 443, 8080])

        # Exceeding max targets ceiling
        with self.assertRaises(ScopeValidationError):
            excess_ips = [f"192.168.1.{i}" for i in range(1, 20)]
            validate_scope_targets(ips=excess_ips, max_targets=10)


class AgentRegistryUnitTests(unittest.TestCase):
    """Test agent registration, PBKDF2 hashing, and lifecycle."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_agents.db"
        self.registry = AgentRegistry(db_path=self.db_path)

    def tearDown(self):
        self.registry.close()
        self.temp_dir.cleanup()

    def test_registration_and_verification(self):
        agent_id, raw_secret = self.registry.register_agent("termux-pixel-01")
        self.assertTrue(agent_id.startswith("fnla_"))
        self.assertTrue(len(raw_secret) > 32)

        # Verification with correct secret succeeds
        agent = self.registry.verify_agent_secret(raw_secret)
        self.assertIsNotNone(agent)
        self.assertEqual(agent.agent_id, agent_id)
        self.assertEqual(agent.name, "termux-pixel-01")
        self.assertEqual(agent.status, "ACTIVE")

        # Verification with incorrect secret fails
        self.assertIsNone(self.registry.verify_agent_secret("wrong-secret-token"))

    def test_revocation_invalidates_agent(self):
        agent_id, raw_secret = self.registry.register_agent("termux-test")
        self.assertIsNotNone(self.registry.verify_agent_secret(raw_secret))

        # Revoke
        revoked = self.registry.revoke_agent(agent_id)
        self.assertTrue(revoked)

        # Verify now fails
        self.assertIsNone(self.registry.verify_agent_secret(raw_secret))

    def test_heartbeat_updates_telemetry(self):
        agent_id, raw_secret = self.registry.register_agent("termux-heartbeat")
        self.registry.record_heartbeat(
            agent_id=agent_id,
            ip_address="192.168.1.150",
            battery_pct=88.5,
            wifi_ssid="HomeLab_5G",
            status="IDLE",
        )
        agent = self.registry.get_agent(agent_id)
        self.assertIsNotNone(agent)
        self.assertEqual(agent.ip_address, "192.168.1.150")
        self.assertEqual(agent.battery_pct, 88.5)
        self.assertEqual(agent.wifi_ssid, "HomeLab_5G")
        self.assertIsNotNone(agent.last_heartbeat)

    def test_persistence_across_instances(self):
        agent_id, raw_secret = self.registry.register_agent("persistent-agent")
        self.registry.close()

        # Create new instance with same DB
        new_registry = AgentRegistry(db_path=self.db_path)
        try:
            agent = new_registry.verify_agent_secret(raw_secret)
            self.assertIsNotNone(agent)
            self.assertEqual(agent.agent_id, agent_id)
        finally:
            new_registry.close()



class TaskManagerUnitTests(unittest.TestCase):
    """Test task queue, strict state transitions, and TTL expiration."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_tasks.db"
        self.task_mgr = TaskManager(db_path=self.db_path)

    def tearDown(self):
        self.task_mgr.close()
        self.temp_dir.cleanup()

    def test_task_creation_and_polling(self):
        scope = ScopeConfig(ips=["192.168.1.10"], ports=[80, 443])
        task = self.task_mgr.create_task(
            task_type=TaskType.DISCOVERY,
            target_scope=scope,
            description="Discovery test",
        )
        self.assertTrue(task.task_id.startswith("fnlt_"))
        self.assertEqual(task.status, TaskStatus.QUEUED)

        # Poll task for an agent
        polled = self.task_mgr.poll_next_task("agent-123")
        self.assertIsNotNone(polled)
        self.assertEqual(polled.task_id, task.task_id)
        self.assertEqual(polled.status, TaskStatus.ASSIGNED)
        self.assertEqual(polled.agent_id, "agent-123")

        # Second poll returns None (no more tasks)
        self.assertIsNone(self.task_mgr.poll_next_task("agent-123"))

    def test_task_completion_lifecycle(self):
        scope = ScopeConfig(ips=["192.168.1.20"])
        task = self.task_mgr.create_task(
            task_type=TaskType.PORT_CHECK,
            target_scope=scope,
        )
        self.task_mgr.poll_next_task("agent-abc")

        # Complete task
        completed = self.task_mgr.complete_task(
            task_id=task.task_id,
            agent_id="agent-abc",
            status=TaskStatus.COMPLETED,
        )
        self.assertEqual(completed.status, TaskStatus.COMPLETED)
        self.assertIsNotNone(completed.completed_at)

        # Attempting to complete already completed task raises error
        with self.assertRaises(TaskStateError):
            self.task_mgr.complete_task(
                task_id=task.task_id,
                agent_id="agent-abc",
                status=TaskStatus.COMPLETED,
            )

    def test_task_cancellation(self):
        scope = ScopeConfig(ips=["192.168.1.30"])
        task = self.task_mgr.create_task(
            task_type=TaskType.SERVICE_INSPECT,
            target_scope=scope,
        )
        cancelled = self.task_mgr.cancel_task(task.task_id)
        self.assertEqual(cancelled.status, TaskStatus.CANCELLED)

        # Cancelled task cannot be claimed
        self.assertIsNone(self.task_mgr.poll_next_task("agent-any"))

    def test_task_ttl_expiration(self):
        scope = ScopeConfig(ips=["192.168.1.40"])
        task = self.task_mgr.create_task(
            task_type=TaskType.DISCOVERY,
            target_scope=scope,
            ttl_seconds=60,
        )

        # Simulate past creation & expiration time
        old_time = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
        with self.task_mgr._lock:
            conn = self.task_mgr._get_connection()
            with conn:
                conn.execute(
                    "UPDATE network_lab_tasks SET created_at = ?, expires_at = ? WHERE task_id = ?",
                    (old_time, old_time, task.task_id),
                )

        # Polling should trigger expiration and return None
        self.assertIsNone(self.task_mgr.poll_next_task("agent-ttl"))
        expired = self.task_mgr.get_task(task.task_id)
        self.assertEqual(expired.status, TaskStatus.EXPIRED)


class ResultAnalyzerUnitTests(unittest.TestCase):
    """Test result evidence ingestion, boundaries, and device profiles."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_results.db"
        self.analyzer = ResultAnalyzer(db_path=self.db_path)

    def tearDown(self):
        self.analyzer.close()
        self.temp_dir.cleanup()


    def test_record_and_query_results(self):
        finding = FindingSchema(
            finding_id="find-01",
            device_ip="192.168.1.50",
            port=23,
            protocol="tcp",
            service_name="telnet",
            service_version="Linux Telnet 1.0",
            confidence=1.0,
            evidence="Telnet greeting: Welcome to Lab Device",
            severity=FindingSeverity.HIGH,
            attack_path_summary="Cleartext credentials",
            remediation_guide="Disable Telnet, use SSH",
        )
        submission = TaskResultSubmissionRequest(
            status=TaskStatus.COMPLETED,
            devices_discovered=["192.168.1.50", "192.168.1.51"],
            findings=[finding],
        )

        count = self.analyzer.validate_and_record_results(
            task_id="task-01",
            agent_id="agent-01",
            submission=submission,
        )
        self.assertEqual(count, 1)

        # Query findings
        findings = self.analyzer.list_findings(device_ip="192.168.1.50")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].port, 23)
        self.assertEqual(findings[0].severity, FindingSeverity.HIGH)

        # Query device profiles
        profiles = self.analyzer.get_device_profiles()
        self.assertEqual(len(profiles), 2)
        dev50 = next(p for p in profiles if p.device_ip == "192.168.1.50")
        self.assertEqual(dev50.open_ports, [23])
        self.assertIn("telnet", dev50.services)
        self.assertEqual(dev50.findings_count, 1)

    def test_rejects_public_ip_in_results(self):
        finding = FindingSchema(
            finding_id="find-public",
            device_ip="8.8.8.8",  # Public IP prohibited
            port=53,
        )
        submission = TaskResultSubmissionRequest(
            status=TaskStatus.COMPLETED,
            devices_discovered=["8.8.8.8"],
            findings=[finding],
        )
        with self.assertRaises(ScopeValidationError):
            self.analyzer.validate_and_record_results("task-x", "agent-x", submission)

    def test_in_scope_submission_with_explicit_ips_and_cidrs(self):
        scope = ScopeConfig(cidrs=["192.168.1.0/24"], ips=["10.0.0.5"])
        finding1 = FindingSchema(
            finding_id="find-inscope-1",
            device_ip="192.168.1.50",
            port=80,
            service_name="http",
        )
        finding2 = FindingSchema(
            finding_id="find-inscope-2",
            device_ip="10.0.0.5",
            port=22,
            service_name="ssh",
        )
        submission = TaskResultSubmissionRequest(
            status=TaskStatus.COMPLETED,
            devices_discovered=["192.168.1.50", "10.0.0.5"],
            findings=[finding1, finding2],
        )
        count = self.analyzer.validate_and_record_results(
            task_id="task-inscope",
            agent_id="agent-01",
            submission=submission,
            target_scope=scope,
        )
        self.assertEqual(count, 2)
        profiles = self.analyzer.get_device_profiles()
        self.assertEqual(len(profiles), 2)
        dev_ips = {p.device_ip for p in profiles}
        self.assertEqual(dev_ips, {"192.168.1.50", "10.0.0.5"})

    def test_rejects_discovered_device_outside_task_scope(self):
        scope = ScopeConfig(cidrs=["192.168.1.0/24"])
        submission = TaskResultSubmissionRequest(
            status=TaskStatus.COMPLETED,
            devices_discovered=["192.168.2.1"],  # Valid private RFC 1918, but outside assigned CIDR
            findings=[],
        )
        with self.assertRaises(ScopeValidationError) as ctx:
            self.analyzer.validate_and_record_results(
                task_id="task-outscope",
                agent_id="agent-01",
                submission=submission,
                target_scope=scope,
            )
        self.assertIn("Discovered device IP '192.168.2.1' is outside authorized task scope", str(ctx.exception))

    def test_rejects_finding_device_outside_task_scope(self):
        scope = ScopeConfig(ips=["192.168.1.50"])
        finding = FindingSchema(
            finding_id="find-outscope",
            device_ip="192.168.1.51",  # Outside explicit allowed IP
            port=443,
        )
        submission = TaskResultSubmissionRequest(
            status=TaskStatus.COMPLETED,
            devices_discovered=["192.168.1.50"],
            findings=[finding],
        )
        with self.assertRaises(ScopeValidationError) as ctx:
            self.analyzer.validate_and_record_results(
                task_id="task-outscope-finding",
                agent_id="agent-01",
                submission=submission,
                target_scope=scope,
            )
        self.assertIn("Finding device IP '192.168.1.51' is outside authorized task scope", str(ctx.exception))

    def test_rejects_malformed_and_injected_ips_in_results(self):
        scope = ScopeConfig(cidrs=["192.168.1.0/24"])
        malformed_targets = [
            "192.168.1.1; cat /etc/passwd",
            "not-an-ip",
            "127.0.0.1",
            "224.0.0.1",
            "300.300.300.300",
        ]
        for bad_target in malformed_targets:
            submission = TaskResultSubmissionRequest(
                status=TaskStatus.COMPLETED,
                devices_discovered=[bad_target],
                findings=[],
            )
            with self.assertRaises(ScopeValidationError):
                self.analyzer.validate_and_record_results(
                    task_id="task-malformed",
                    agent_id="agent-01",
                    submission=submission,
                    target_scope=scope,
                )

    def test_zero_partial_persistence_on_validation_failure(self):
        scope = ScopeConfig(cidrs=["192.168.1.0/24"])
        valid_finding = FindingSchema(
            finding_id="find-valid-partial",
            device_ip="192.168.1.10",
            port=80,
            service_name="http",
        )
        # Submission contains 1 in-scope device and 1 out-of-scope device
        submission = TaskResultSubmissionRequest(
            status=TaskStatus.COMPLETED,
            devices_discovered=["192.168.1.10", "10.0.0.99"],
            findings=[valid_finding],
        )
        with self.assertRaises(ScopeValidationError):
            self.analyzer.validate_and_record_results(
                task_id="task-partial",
                agent_id="agent-01",
                submission=submission,
                target_scope=scope,
            )

        # Confirm ZERO partial persistence in the database
        findings = self.analyzer.list_findings()
        self.assertEqual(len(findings), 0, "No findings should be persisted on partial failure.")
        profiles = self.analyzer.get_device_profiles()
        self.assertEqual(len(profiles), 0, "No devices should be persisted on partial failure.")


class VulnerabilityIntelligenceUnitTests(unittest.TestCase):
    """Verify defensive educational guidance mapping and safety boundaries."""

    def test_lookup_intel_for_known_services(self):
        telnet_intel = VulnerabilityIntelligence.lookup_intel(port=23)
        self.assertIsNotNone(telnet_intel)
        self.assertEqual(telnet_intel["severity"], FindingSeverity.HIGH)
        self.assertIn("Telnet", telnet_intel["title"])
        self.assertIn("remediation_guide", telnet_intel)

        smb_intel = VulnerabilityIntelligence.lookup_intel(port=445)
        self.assertIsNotNone(smb_intel)
        self.assertEqual(smb_intel["severity"], FindingSeverity.HIGH)

        rtsp_intel = VulnerabilityIntelligence.lookup_intel(service_name="rtsp")
        self.assertIsNotNone(rtsp_intel)
        self.assertEqual(rtsp_intel["port"], 554)

    def test_enrich_finding_populates_defensive_fields(self):
        raw_finding = FindingSchema(
            finding_id="f-test",
            device_ip="192.168.1.100",
            port=23,
            service_name="telnet",
        )
        enriched = VulnerabilityIntelligence.enrich_finding(raw_finding)
        self.assertEqual(enriched.severity, FindingSeverity.HIGH)
        self.assertEqual(enriched.cve_id, "CWE-319")
        self.assertIsNotNone(enriched.remediation_guide)
        self.assertIn("Disable the Telnet service", enriched.remediation_guide)

    def test_catalog_contains_strictly_defensive_content(self):
        catalog = VulnerabilityIntelligence.get_catalog()
        self.assertTrue(len(catalog) >= 5)
        for item in catalog:
            # Must contain defensive guidance
            self.assertIn("remediation_guide", item)
            self.assertIn("safe_validation", item)
            # Must NOT contain malicious exploit code or attack payloads
            content = str(item).lower()
            self.assertNotIn("exploit_payload", content)
            self.assertNotIn("shellcode", content)
            self.assertNotIn("msfvenom", content)


class ReportGeneratorUnitTests(unittest.TestCase):
    """Test report synthesis, secret redaction, and formatting."""

    def test_json_and_markdown_report_generation(self):
        devices = [
            DeviceProfileResponse(
                device_ip="192.168.1.10",
                first_seen="2026-11-09T10:00:00Z",
                last_seen="2026-11-09T10:05:00Z",
                open_ports=[80, 443],
                services=["http", "https"],
                findings_count=1,
            )
        ]
        findings = [
            FindingSchema(
                finding_id="f-http",
                device_ip="192.168.1.10",
                port=80,
                service_name="http",
                severity=FindingSeverity.LOW,
                attack_path_summary="Cleartext HTTP administration console.",
                remediation_guide="Enforce HTTPS redirect.",
                evidence="Server: Apache/2.4 with token=supersecrettoken123456",
            )
        ]

        # JSON report
        json_rep = ReportGenerator.generate_json_report(devices, findings)
        self.assertEqual(json_rep["summary"]["total_devices_discovered"], 1)
        self.assertEqual(json_rep["summary"]["total_findings"], 1)
        self.assertEqual(json_rep["summary"]["severity_breakdown"]["LOW"], 1)
        # Secret in evidence should be redacted
        evidence_text = json_rep["findings"][0]["evidence"]
        self.assertNotIn("supersecrettoken123456", evidence_text)
        self.assertIn("[REDACTED]", evidence_text)

        # Markdown report
        md_rep = ReportGenerator.generate_markdown_report(devices, findings)
        self.assertIn("# 🛡️ F.R.I.D.A.Y. Network Security Lab — Assessment Report", md_rep)
        self.assertIn("192.168.1.10", md_rep)
        self.assertIn("Enforce HTTPS redirect.", md_rep)
        self.assertIn("Vendor-Aligned Remediation Checklist", md_rep)


class NetworkLabApiIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """FastAPI integration tests verifying auth, feature flags, and API flows."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "test_api_lab.db"

        self.registry = AgentRegistry(db_path=self.db_path)
        self.task_mgr = TaskManager(db_path=self.db_path)
        self.analyzer = ResultAnalyzer(db_path=self.db_path)

        set_network_lab_components(
            registry=self.registry,
            task_mgr=self.task_mgr,
            analyzer=self.analyzer,
        )

        self.api_token = "valid-test-owner-token-" + "x" * 32
        self.master_passphrase = "CorrectHorseBatteryStaple123!"

        # Patch environment and Master Passphrase check
        self.env_patch = patch.dict(
            os.environ,
            {
                "FRIDAY_API_TOKEN": self.api_token,
                "FRIDAY_NETWORK_LAB_ENABLED": "true",
            },
        )
        self.env_patch.start()

        # Mock master passphrase verification
        self.passphrase_patch = patch(
            "app.access_control.verify_master_passphrase",
            side_effect=lambda p: p == self.master_passphrase,
        )
        self.passphrase_patch.start()

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        self.passphrase_patch.stop()
        self.env_patch.stop()
        self.registry.close()
        self.task_mgr.close()
        self.analyzer.close()
        set_network_lab_components(None, None, None)
        self.temp_dir.cleanup()

    async def test_feature_flag_disabled_returns_503(self):
        with patch.dict(os.environ, {"FRIDAY_NETWORK_LAB_ENABLED": "false"}):
            resp = await self.client.get(
                "/api/network-lab/devices",
                headers={"Authorization": f"Bearer {self.api_token}"},
            )
            self.assertEqual(resp.status_code, 503)
            self.assertIn("Network Security Lab is disabled", resp.json()["detail"])

    async def test_owner_token_enforcement(self):
        # Missing auth header
        resp = await self.client.get("/api/network-lab/devices")
        self.assertEqual(resp.status_code, 401)

        # Invalid token
        resp = await self.client.get(
            "/api/network-lab/devices",
            headers={"Authorization": "Bearer invalid-token"},
        )
        self.assertEqual(resp.status_code, 401)

    async def test_agent_registration_requires_master_passphrase(self):
        # Invalid Master Passphrase -> 403 Forbidden
        bad_req = {
            "name": "termux-agent-01",
            "master_passphrase": "WrongPassphrase123!",
        }
        resp = await self.client.post(
            "/api/network-lab/agents/register",
            json=bad_req,
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(resp.status_code, 403)

        # Valid Master Passphrase -> 200 OK with secret
        good_req = {
            "name": "termux-agent-01",
            "master_passphrase": self.master_passphrase,
        }
        resp = await self.client.post(
            "/api/network-lab/agents/register",
            json=good_req,
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["agent_id"].startswith("fnla_"))
        self.assertTrue(len(data["agent_secret"]) > 32)
        self.assertEqual(data["name"], "termux-agent-01")

    async def test_agent_end_to_end_polling_and_result_submission(self):
        # 1. Register agent
        reg_resp = await self.client.post(
            "/api/network-lab/agents/register",
            json={"name": "e2e-agent", "master_passphrase": self.master_passphrase},
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        agent_data = reg_resp.json()
        agent_id = agent_data["agent_id"]
        agent_secret = agent_data["agent_secret"]

        agent_headers = {"X-Agent-Secret": agent_secret}

        # 2. Agent heartbeat
        hb_resp = await self.client.post(
            "/api/network-lab/agents/heartbeat",
            json={"ip_address": "192.168.1.100", "battery_pct": 95.0, "status": "IDLE"},
            headers=agent_headers,
        )
        self.assertEqual(hb_resp.status_code, 200)
        self.assertTrue(hb_resp.json()["acknowledged"])

        # 3. Owner creates a task with valid private RFC1918 scope
        task_req = {
            "task_type": "DISCOVERY",
            "target_scope": {
                "cidrs": ["192.168.1.0/28"],
                "ports": [80, 443, 22],
            },
            "description": "Subnet discovery",
        }
        create_resp = await self.client.post(
            "/api/network-lab/tasks",
            json=task_req,
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(create_resp.status_code, 200)
        task_id = create_resp.json()["task_id"]

        # 4. Agent polls for task -> claims task
        poll_resp = await self.client.get(
            "/api/network-lab/agents/tasks",
            headers=agent_headers,
        )
        self.assertEqual(poll_resp.status_code, 200)
        polled_task = poll_resp.json()
        self.assertEqual(polled_task["task_id"], task_id)
        self.assertEqual(polled_task["status"], "ASSIGNED")

        # 5. Agent submits results
        result_req = {
            "status": "COMPLETED",
            "devices_discovered": ["192.168.1.5", "192.168.1.6"],
            "findings": [
                {
                    "finding_id": "find-e2e-1",
                    "device_ip": "192.168.1.5",
                    "port": 23,
                    "service_name": "telnet",
                    "confidence": 1.0,
                    "evidence": "Telnet banner response",
                }
            ],
        }
        submit_resp = await self.client.post(
            f"/api/network-lab/agents/tasks/{task_id}/results",
            json=result_req,
            headers=agent_headers,
        )
        self.assertEqual(submit_resp.status_code, 200)
        self.assertTrue(submit_resp.json()["success"])
        self.assertEqual(submit_resp.json()["findings_recorded"], 1)

        # 6. Verify task is COMPLETED in Task Manager
        task_detail = await self.client.get(
            f"/api/network-lab/tasks/{task_id}",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(task_detail.json()["status"], "COMPLETED")

        # 7. Owner inspects devices, vulnerabilities, and reports
        devices_resp = await self.client.get(
            "/api/network-lab/devices",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(len(devices_resp.json()), 2)

        vuln_resp = await self.client.get(
            "/api/network-lab/vulnerabilities",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(len(vuln_resp.json()), 1)
        # Verify enrichment happened
        self.assertEqual(vuln_resp.json()[0]["severity"], "HIGH")

        report_resp = await self.client.get(
            "/api/network-lab/reports?format=markdown",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(report_resp.status_code, 200)
        self.assertIn("F.R.I.D.A.Y. Network Security Lab", report_resp.text)

    async def test_agent_isolation_prevents_submitting_for_foreign_task(self):
        # Register Agent A
        reg_a = await self.client.post(
            "/api/network-lab/agents/register",
            json={"name": "agent-a", "master_passphrase": self.master_passphrase},
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        agent_a_secret = reg_a.json()["agent_secret"]

        # Register Agent B
        reg_b = await self.client.post(
            "/api/network-lab/agents/register",
            json={"name": "agent-b", "master_passphrase": self.master_passphrase},
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        agent_b_secret = reg_b.json()["agent_secret"]

        # Create task assigned specifically to Agent A
        task_resp = await self.client.post(
            "/api/network-lab/tasks",
            json={
                "task_type": "DISCOVERY",
                "target_scope": {"ips": ["192.168.1.20"]},
                "assigned_agent_id": reg_a.json()["agent_id"],
            },
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        task_id = task_resp.json()["task_id"]

        # Agent B polls -> should NOT get task assigned to Agent A
        poll_b = await self.client.get(
            "/api/network-lab/agents/tasks",
            headers={"X-Agent-Secret": agent_b_secret},
        )
        self.assertIsNone(poll_b.json())

        # Agent A polls -> claims task
        poll_a = await self.client.get(
            "/api/network-lab/agents/tasks",
            headers={"X-Agent-Secret": agent_a_secret},
        )
        self.assertEqual(poll_a.json()["task_id"], task_id)

        # Agent B attempts to submit results for Agent A's task -> 403 Forbidden
        submit_b = await self.client.post(
            f"/api/network-lab/agents/tasks/{task_id}/results",
            json={"status": "COMPLETED", "devices_discovered": ["192.168.1.20"]},
            headers={"X-Agent-Secret": agent_b_secret},
        )
        self.assertEqual(submit_b.status_code, 403)

    async def test_result_submission_rejects_out_of_scope_device_and_finding(self):
        # Register Agent
        reg = await self.client.post(
            "/api/network-lab/agents/register",
            json={"name": "agent-scope-test", "master_passphrase": self.master_passphrase},
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        agent_secret = reg.json()["agent_secret"]
        agent_id = reg.json()["agent_id"]

        # Create task strictly bounded to 192.168.1.0/28 (192.168.1.0 to 192.168.1.15)
        task_resp = await self.client.post(
            "/api/network-lab/tasks",
            json={
                "task_type": "DISCOVERY",
                "target_scope": {"cidrs": ["192.168.1.0/28"]},
                "assigned_agent_id": agent_id,
            },
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        task_id = task_resp.json()["task_id"]

        # Agent claims task
        poll_resp = await self.client.get(
            "/api/network-lab/agents/tasks",
            headers={"X-Agent-Secret": agent_secret},
        )
        self.assertEqual(poll_resp.status_code, 200)

        # 1. Agent submits out-of-scope device IP (192.168.1.100 is outside /28)
        bad_device_resp = await self.client.post(
            f"/api/network-lab/agents/tasks/{task_id}/results",
            json={
                "status": "COMPLETED",
                "devices_discovered": ["192.168.1.100"],
            },
            headers={"X-Agent-Secret": agent_secret},
        )
        self.assertEqual(bad_device_resp.status_code, 400)
        self.assertIn("outside authorized task scope", bad_device_resp.json()["detail"])

        # 2. Agent submits in-scope device but out-of-scope finding IP
        bad_finding_resp = await self.client.post(
            f"/api/network-lab/agents/tasks/{task_id}/results",
            json={
                "status": "COMPLETED",
                "devices_discovered": ["192.168.1.5"],
                "findings": [
                    {
                        "finding_id": "find-rogue-1",
                        "device_ip": "10.0.0.1",  # Outside task scope
                        "port": 80,
                    }
                ],
            },
            headers={"X-Agent-Secret": agent_secret},
        )
        self.assertEqual(bad_finding_resp.status_code, 400)
        self.assertIn("outside authorized task scope", bad_finding_resp.json()["detail"])

        # 3. Verify task was NOT completed and remains ASSIGNED
        task_check = await self.client.get(
            f"/api/network-lab/tasks/{task_id}",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(task_check.json()["status"], "ASSIGNED")

        # 4. Verify ZERO devices and findings were persisted
        devs_resp = await self.client.get(
            "/api/network-lab/devices",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(len(devs_resp.json()), 0)

        # 5. Now submit strictly valid in-scope results -> succeeds
        valid_resp = await self.client.post(
            f"/api/network-lab/agents/tasks/{task_id}/results",
            json={
                "status": "COMPLETED",
                "devices_discovered": ["192.168.1.5"],
                "findings": [
                    {
                        "finding_id": "find-valid-1",
                        "device_ip": "192.168.1.5",
                        "port": 80,
                    }
                ],
            },
            headers={"X-Agent-Secret": agent_secret},
        )
        self.assertEqual(valid_resp.status_code, 200)
        self.assertTrue(valid_resp.json()["success"])

        # Task is now COMPLETED
        task_check2 = await self.client.get(
            f"/api/network-lab/tasks/{task_id}",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(task_check2.json()["status"], "COMPLETED")

    async def test_scope_tampering_attempt_rejected_with_zero_persistence(self):
        # Register Agent
        reg = await self.client.post(
            "/api/network-lab/agents/register",
            json={"name": "agent-tamper-test", "master_passphrase": self.master_passphrase},
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        agent_secret = reg.json()["agent_secret"]
        agent_id = reg.json()["agent_id"]

        # Server creates task restricted strictly to 192.168.1.50
        task_resp = await self.client.post(
            "/api/network-lab/tasks",
            json={
                "task_type": "DISCOVERY",
                "target_scope": {"ips": ["192.168.1.50"]},
                "assigned_agent_id": agent_id,
            },
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        task_id = task_resp.json()["task_id"]

        # Agent claims task
        poll_resp = await self.client.get(
            "/api/network-lab/agents/tasks",
            headers={"X-Agent-Secret": agent_secret},
        )
        self.assertEqual(poll_resp.status_code, 200)

        # Agent attempts scope tampering by supplying an unauthorized IP (10.0.0.1)
        # and attempting to pass an injected target_scope in the payload
        tampered_submission = {
            "status": "COMPLETED",
            "devices_discovered": ["10.0.0.1"],
            "findings": [
                {
                    "finding_id": "find-tampered-1",
                    "device_ip": "10.0.0.1",
                    "port": 22,
                }
            ],
            "raw_metadata": {"injected_scope": "10.0.0.0/8"},
        }
        tamper_resp = await self.client.post(
            f"/api/network-lab/agents/tasks/{task_id}/results",
            json=tampered_submission,
            headers={"X-Agent-Secret": agent_secret},
        )
        # Server must reject based on server-persisted task scope
        self.assertEqual(tamper_resp.status_code, 400)
        self.assertIn("outside authorized task scope", tamper_resp.json()["detail"])

        # Verify task is not marked completed
        task_check = await self.client.get(
            f"/api/network-lab/tasks/{task_id}",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(task_check.json()["status"], "ASSIGNED")

        # Verify ZERO devices or findings were recorded (no partial persistence)
        devs_resp = await self.client.get(
            "/api/network-lab/devices",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(len(devs_resp.json()), 0)

        vuln_resp = await self.client.get(
            "/api/network-lab/vulnerabilities",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(len(vuln_resp.json()), 0)

        # Verify GET /api/network-lab/tasks lists created tasks
        tasks_list_resp = await self.client.get(
            "/api/network-lab/tasks",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        self.assertEqual(tasks_list_resp.status_code, 200)
        tasks_list = tasks_list_resp.json()
        self.assertIsInstance(tasks_list, list)
        self.assertTrue(any(t["task_id"] == task_id for t in tasks_list))
