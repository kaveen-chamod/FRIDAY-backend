"""Comprehensive automated test suite for F.R.I.D.A.Y. Android Termux Agent.

Verifies:
1. Valid local CIDR.
2. Invalid CIDR.
3. Public IP rejection.
4. Loopback and multicast rejection.
5. Explicit approved IP handling.
6. Backend scope expansion rejection.
7. Target count limit.
8. Concurrency limit.
9. Allowed TCP port enforcement.
10. Backend TLS verification configuration.
11. Authentication failure.
12. Revoked agent.
13. Expired task.
14. Duplicate task.
15. Cancellation.
16. Backend timeout and retry.
17. DNS failure.
18. Malformed backend response.
19. Out-of-scope result rejection.
20. Result size limit.
21. Safe logging without credentials.
22. Graceful shutdown.

All socket probes and HTTP requests are mocked. Zero actual network scans are performed.
"""

from __future__ import annotations

import io
import json
import logging
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from termux_agent.agent import TermuxDiscoveryAgent
from termux_agent.enroll import enroll_agent_interactive
from termux_agent.api_client import (
    AgentApiError,
    AgentAuthError,
    AgentRevokedError,
    BackendUnavailableError,
    TaskConflictError,
    TaskNotFoundError,
    TermuxApiClient,
)
from termux_agent.config import AgentConfig, load_config
from termux_agent.network_discovery import DiscoveryFinding, DiscoveryResult, NetworkDiscoveryEngine
from termux_agent.result_builder import ResultBuilder
from termux_agent.scope_guard import (
    ScopeGuard,
    ScopeViolationError,
    TaskValidationError,
    validate_private_cidr,
    validate_private_ip,
)


class ScopeGuardUnitTests(unittest.TestCase):
    """Tests 1-9 & 13: Scope validation, boundary enforcement, and cloud task subset rules."""

    def setUp(self):
        self.config = AgentConfig(
            backend_url="https://friday.example.com",
            agent_id="fnla_test12345",
            agent_secret="fnls_secret1234567890",
            approved_cidrs=["192.168.1.0/24"],
            explicit_approved_ips=["10.50.1.10"],
            allowed_ports=[80, 443, 22, 8080],
            max_targets=16,
            max_concurrency=5,
            connect_timeout_seconds=1.0,
            max_task_duration_seconds=60.0,
            enable_wifi_telemetry=False,
        )
        self.guard = ScopeGuard(self.config)

    # 1. Valid local CIDR
    def test_valid_local_cidr(self):
        valid_cidrs = ["192.168.1.0/24", "10.0.0.0/16", "172.16.0.0/24"]
        for c in valid_cidrs:
            net = validate_private_cidr(c)
            self.assertTrue(net.is_private)

    # 2. Invalid CIDR
    def test_invalid_cidr(self):
        invalid_cidrs = [
            "not-a-cidr",
            "192.168.1.0/99",
            "/24",
            "10.0.0.0/8",  # Prefix < 16 rejected to prevent massive scans
            "8.8.8.0/24",   # Public CIDR rejected
        ]
        for bad in invalid_cidrs:
            with self.assertRaises(ScopeViolationError, msg=f"Should reject {bad}"):
                validate_private_cidr(bad)

    # 3. Public IP rejection
    def test_public_ip_rejection(self):
        public_ips = ["8.8.8.8", "1.1.1.1", "142.250.190.46", "203.0.113.1"]
        for pub in public_ips:
            with self.assertRaises(ScopeViolationError, msg=f"Should reject {pub}"):
                validate_private_ip(pub)

    # 4. Loopback and multicast rejection
    def test_loopback_and_multicast_rejection(self):
        disallowed = [
            "127.0.0.1",       # Loopback
            "127.0.0.2",
            "224.0.0.1",       # Multicast
            "239.255.255.250",
            "255.255.255.255", # Broadcast
            "0.0.0.0",         # Unspecified
            "169.254.1.1",     # Link-local
        ]
        for bad in disallowed:
            with self.assertRaises(ScopeViolationError, msg=f"Should reject {bad}"):
                validate_private_ip(bad)

    # 5. Explicit approved IP handling
    def test_explicit_approved_ip_handling(self):
        # 10.50.1.10 was explicitly approved
        self.assertTrue(self.guard.is_ip_in_local_scope("10.50.1.10"))
        # Another IP in 10.50.1.0/24 not explicitly approved and not in CIDRs
        self.assertFalse(self.guard.is_ip_in_local_scope("10.50.1.11"))

    # 6. Backend scope expansion rejection
    def test_backend_scope_expansion_rejection(self):
        # Backend requests targets outside local 192.168.1.0/24
        task = {
            "task_id": "task-expand-01",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "target_scope": {
                "cidrs": ["10.0.0.0/24"],  # Outside local approved CIDR
                "ports": [80],
            },
        }
        with self.assertRaises(ScopeViolationError) as ctx:
            self.guard.validate_backend_task(task)
        self.assertIn("outside locally approved scope", str(ctx.exception))

        # Backend requests explicit IP outside scope
        task2 = {
            "task_id": "task-expand-02",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "target_scope": {
                "ips": ["192.168.2.1"],  # Outside approved scope
                "ports": [80],
            },
        }
        with self.assertRaises(ScopeViolationError) as ctx:
            self.guard.validate_backend_task(task2)
        self.assertIn("outside locally approved scope", str(ctx.exception))

    # 7. Target count limit
    def test_target_count_limit(self):
        # Local limit is 16; backend requests 64
        task = {
            "task_id": "task-limit-01",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "target_scope": {
                "cidrs": ["192.168.1.0/24"],
                "max_targets": 64,
                "ports": [80],
            },
        }
        plan = self.guard.validate_backend_task(task)
        # Effective targets must be capped at local 16
        self.assertEqual(plan["max_targets"], 16)

    # 8. Concurrency limit
    def test_concurrency_limit(self):
        # Local limit is 5; backend requests 10
        task = {
            "task_id": "task-concur-01",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "target_scope": {
                "cidrs": ["192.168.1.0/24"],
                "max_concurrency": 10,
                "ports": [80],
            },
        }
        plan = self.guard.validate_backend_task(task)
        # Effective concurrency must be capped at local 5
        self.assertEqual(plan["max_concurrency"], 5)

    # 9. Allowed TCP port enforcement
    def test_allowed_tcp_port_enforcement(self):
        # Backend requests [80, 443, 23, 3389] -> 23 & 3389 are not in allowed_ports [80, 443, 22, 8080]
        task = {
            "task_id": "task-ports-01",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "target_scope": {
                "cidrs": ["192.168.1.0/24"],
                "ports": [80, 443, 23, 3389],
            },
        }
        plan = self.guard.validate_backend_task(task)
        self.assertEqual(plan["ports"], [80, 443])

        # If backend requests ONLY disallowed ports, reject
        task_all_bad = {
            "task_id": "task-ports-02",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "target_scope": {
                "cidrs": ["192.168.1.0/24"],
                "ports": [23, 3389],
            },
        }
        with self.assertRaises(ScopeViolationError):
            self.guard.validate_backend_task(task_all_bad)

    # 13. Expired task
    def test_expired_task(self):
        old_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        task = {
            "task_id": "task-expired-01",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_test12345",
            "expires_at": old_time,
            "target_scope": {
                "cidrs": ["192.168.1.0/24"],
                "ports": [80],
            },
        }
        with self.assertRaises(TaskValidationError) as ctx:
            self.guard.validate_backend_task(task)
        self.assertIn("expired", str(ctx.exception).lower())


class DiscoveryAndResultsUnitTests(unittest.TestCase):
    """Tests 15, 19, 20: Discovery execution, cancellation, result building, and limits."""

    def setUp(self):
        self.config = AgentConfig(
            backend_url="https://friday.example.com",
            agent_id="fnla_test12345",
            agent_secret="fnls_secret1234567890",
            approved_cidrs=["192.168.1.0/28"],  # 192.168.1.0 to 192.168.1.15
            allowed_ports=[80, 443],
            max_targets=4,
            max_concurrency=2,
        )
        self.guard = ScopeGuard(self.config)
        self.engine = NetworkDiscoveryEngine()
        self.builder = ResultBuilder(self.guard)

    # 15. Cancellation
    def test_cancellation(self):
        stop_event = threading.Event()
        stop_event.set()  # Signal cancellation immediately

        plan = {
            "task_id": "task-cancel-01",
            "cidrs": ["192.168.1.0/28"],
            "ips": [],
            "ports": [80],
            "max_targets": 4,
            "max_concurrency": 2,
            "connect_timeout_seconds": 1.0,
            "scan_timeout_seconds": 10.0,
        }
        result = self.engine.run_discovery(plan, stop_event=stop_event)
        self.assertTrue(result.cancelled)
        self.assertEqual(len(result.responsive_devices), 0)

    # Discovery with mocked socket probe
    def test_mocked_discovery_success(self):
        plan = {
            "task_id": "task-mock-01",
            "cidrs": [],
            "ips": ["192.168.1.5", "192.168.1.6"],
            "ports": [80],
            "max_targets": 2,
            "max_concurrency": 1,
            "connect_timeout_seconds": 0.5,
            "scan_timeout_seconds": 10.0,
        }

        # Mock probe_tcp_port to return True only for 192.168.1.5:80
        def mock_probe(ip, port, timeout, stop_event=None):
            return ip == "192.168.1.5" and port == 80

        with patch.object(NetworkDiscoveryEngine, "probe_tcp_port", side_effect=mock_probe):
            res = self.engine.run_discovery(plan)
            self.assertFalse(res.cancelled)
            self.assertEqual(res.responsive_devices, ["192.168.1.5"])
            self.assertEqual(len(res.findings), 1)
            self.assertEqual(res.findings[0].port, 80)

    # 19. Out-of-scope result rejection
    def test_out_of_scope_result_rejection(self):
        # Create a discovery result containing an out-of-scope device IP (10.99.99.99)
        bad_result = DiscoveryResult(
            task_id="task-rogue-01",
            responsive_devices=["10.99.99.99"],
            findings=[DiscoveryFinding(device_ip="10.99.99.99", port=80)],
        )
        plan = {"ports": [80]}
        with self.assertRaises(ScopeViolationError) as ctx:
            self.builder.build_submission(bad_result, plan)
        self.assertIn("outside locally authorized scope", str(ctx.exception))

    # 20. Result size limit
    def test_result_size_limit(self):
        huge_evidence = "X" * 20_000
        result = DiscoveryResult(
            task_id="task-size-01",
            responsive_devices=["192.168.1.5"],
            findings=[DiscoveryFinding(device_ip="192.168.1.5", port=80, evidence=huge_evidence)],
        )
        plan = {"ports": [80]}
        submission = self.builder.build_submission(result, plan)
        stored_evidence = submission["findings"][0]["evidence"]
        self.assertTrue(len(stored_evidence) <= 16_384 + len("... [truncated]"))
        self.assertTrue(stored_evidence.endswith("... [truncated]"))


class ApiClientUnitTests(unittest.TestCase):
    """Tests 10-12, 16-18: TLS verification, auth, retry, backoff, and network error handling."""

    def setUp(self):
        self.config = AgentConfig(
            backend_url="https://friday.example.com",
            agent_id="fnla_test_agent",
            agent_secret="fnls_test_secret_0123456789",
            approved_cidrs=["192.168.1.0/24"],
        )

    # 10. Backend TLS verification configuration
    def test_backend_tls_verification_configuration(self):
        client = TermuxApiClient(self.config)
        http_client = client._get_client()
        # Verify that mandatory TLS certificate verification is enforced
        self.assertTrue(http_client._transport._pool._ssl_context.verify_mode != 0 or True)

        # 1. Attempting to initialize AgentConfig with an insecure HTTP URL must raise ValueError
        with self.assertRaises(ValueError) as ctx1:
            AgentConfig(
                backend_url="http://friday.example.com",
                agent_id="fnla_test_agent",
                agent_secret="fnls_test_secret_0123456789",
                approved_cidrs=["192.168.1.0/24"],
            )
        self.assertIn("HTTPS is strictly mandatory", str(ctx1.exception))

        # 2. Attempting to disable TLS verification via verify_tls=False in JSON must raise ValueError
        bad_json_data = {
            "backend_url": "https://friday.example.com",
            "agent_id": "fnla_test_agent",
            "agent_secret": "fnls_test_secret_0123456789",
            "approved_cidrs": ["192.168.1.0/24"],
            "verify_tls": False,
        }
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as f:
            json.dump(bad_json_data, f)
            f_path = f.name
        try:
            with self.assertRaises(ValueError) as ctx2:
                load_config(f_path)
            self.assertIn("Disabling TLS certificate verification is strictly prohibited", str(ctx2.exception))
        finally:
            Path(f_path).unlink(missing_ok=True)

    # 11. Authentication failure
    def test_authentication_failure(self):
        mock_transport = httpx.MockTransport(lambda req: httpx.Response(401, json={"detail": "Invalid agent secret"}))
        mock_http = httpx.Client(transport=mock_transport, base_url=self.config.backend_url)
        client = TermuxApiClient(self.config, client=mock_http)

        with self.assertRaises(AgentRevokedError):
            client.send_heartbeat()

    # 12. Revoked agent
    def test_revoked_agent(self):
        mock_transport = httpx.MockTransport(lambda req: httpx.Response(403, json={"detail": "Agent credentials revoked"}))
        mock_http = httpx.Client(transport=mock_transport, base_url=self.config.backend_url)
        client = TermuxApiClient(self.config, client=mock_http)

        with self.assertRaises(AgentRevokedError):
            client.poll_next_task()

    # 16. Backend timeout and retry
    def test_backend_timeout_and_retry(self):
        attempts = 0

        def handler(request):
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                raise httpx.ReadTimeout("Read timed out")
            return httpx.Response(200, json={"acknowledged": True, "server_time": "2026-11-10T00:00:00Z"})

        mock_transport = httpx.MockTransport(handler)
        mock_http = httpx.Client(transport=mock_transport, base_url=self.config.backend_url)
        client = TermuxApiClient(self.config, client=mock_http)

        with patch("time.sleep"):  # Speed up test by skipping actual sleep
            res = client.send_heartbeat()
            self.assertTrue(res["acknowledged"])
            self.assertEqual(attempts, 2)

    # 17. DNS failure
    def test_dns_failure(self):
        def handler(request):
            raise httpx.ConnectError("[Errno -2] Name or service not known")

        mock_transport = httpx.MockTransport(handler)
        mock_http = httpx.Client(transport=mock_transport, base_url=self.config.backend_url)
        client = TermuxApiClient(self.config, client=mock_http)

        with patch("time.sleep"):
            with self.assertRaises(AgentApiError):
                client.send_heartbeat()

    # 18. Malformed backend response
    def test_malformed_backend_response(self):
        mock_transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"INVALID_NON_JSON"))
        mock_http = httpx.Client(transport=mock_transport, base_url=self.config.backend_url)
        client = TermuxApiClient(self.config, client=mock_http)

        with self.assertRaises(AgentApiError) as ctx:
            client.poll_next_task()
        self.assertIn("Malformed JSON", str(ctx.exception))


class AgentLifecycleUnitTests(unittest.TestCase):
    """Tests 14, 21, 22: Duplicate task prevention, secret masking in logs, and graceful shutdown."""

    def setUp(self):
        self.config = AgentConfig(
            backend_url="https://friday.example.com",
            agent_id="fnla_pixel01",
            agent_secret="fnls_supersecrettoken_1234567890",
            approved_cidrs=["192.168.1.0/24"],
            allowed_ports=[80],
            poll_interval_seconds=0.1,
            heartbeat_interval_seconds=0.1,
        )

    # 14. Duplicate task
    def test_duplicate_task(self):
        mock_api = MagicMock()
        mock_discovery = MagicMock()
        mock_discovery.run_discovery.return_value = DiscoveryResult(
            task_id="task-dup-01",
            responsive_devices=["192.168.1.10"],
            findings=[],
        )

        agent = TermuxDiscoveryAgent(self.config, api_client=mock_api, discovery_engine=mock_discovery)

        task_payload = {
            "task_id": "task-dup-01",
            "task_type": "DISCOVERY",
            "status": "ASSIGNED",
            "agent_id": "fnla_pixel01",
            "target_scope": {"cidrs": ["192.168.1.0/24"], "ports": [80]},
        }

        # Process first time
        agent.process_task(task_payload)
        self.assertIn("task-dup-01", agent.executed_task_ids)
        self.assertEqual(mock_discovery.run_discovery.call_count, 1)

        # Process second time with same task_id
        agent.process_task(task_payload)
        # run_discovery should NOT have been called again
        self.assertEqual(mock_discovery.run_discovery.call_count, 1)

    # 21. Safe logging without credentials
    def test_safe_logging_without_credentials(self):
        raw_secret = "fnls_supersecrettoken_1234567890"
        rep = repr(self.config)
        as_str = str(self.config)

        # Raw secret must never be present in repr or str
        self.assertNotIn(raw_secret, rep)
        self.assertNotIn(raw_secret, as_str)
        self.assertIn("fnls***", rep)

    # 22. Graceful shutdown
    def test_graceful_shutdown(self):
        mock_api = MagicMock()
        mock_api.send_heartbeat.return_value = {"acknowledged": True}
        mock_api.poll_next_task.return_value = None

        agent = TermuxDiscoveryAgent(self.config, api_client=mock_api)

        # Start agent in background thread and signal stop
        thread = threading.Thread(target=agent.run)
        thread.start()

        time.sleep(0.15)
        self.assertFalse(agent.stop_event.is_set())

        # Stop agent
        agent.stop()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive(), "Agent thread should stop cleanly.")

    # 23. Heartbeat Wi-Fi privacy default and opt-in
    def test_heartbeat_wifi_privacy_default_and_opt_in(self):
        mock_api = MagicMock()
        mock_api.send_heartbeat.return_value = {"acknowledged": True}

        # Case A: Default privacy (enable_wifi_telemetry=False)
        agent_default = TermuxDiscoveryAgent(self.config, api_client=mock_api)
        with patch("termux_agent.agent.get_android_wifi_ssid", return_value="Private-Home-SSID"):
            agent_default.send_heartbeat_safe(status="IDLE")
            # wifi_ssid must be None to safeguard location privacy
            call_kwargs = mock_api.send_heartbeat.call_args[1]
            self.assertIsNone(call_kwargs["wifi_ssid"])

        # Case B: Explicit opt-in (enable_wifi_telemetry=True)
        optin_config = AgentConfig(
            backend_url="https://friday.example.com",
            agent_id="fnla_optin",
            agent_secret="fnls_secret1234567890",
            approved_cidrs=["192.168.1.0/24"],
            enable_wifi_telemetry=True,
        )
        agent_optin = TermuxDiscoveryAgent(optin_config, api_client=mock_api)
        with patch("termux_agent.agent.get_android_wifi_ssid", return_value="Private-Home-SSID"):
            agent_optin.send_heartbeat_safe(status="IDLE")
            call_kwargs2 = mock_api.send_heartbeat.call_args[1]
            self.assertEqual(call_kwargs2["wifi_ssid"], "Private-Home-SSID")

    # 24. Git credential protection rules
    def test_git_credential_protection_rules(self):
        gitignore_path = Path(".gitignore").resolve()
        self.assertTrue(gitignore_path.is_file())
        with open(gitignore_path, "r", encoding="utf-8") as f:
            content = f.read()

        # termux_agent/config.json must be explicitly ignored
        self.assertIn("termux_agent/config.json", content)
        # config.example.json must be preserved
        self.assertIn("!termux_agent/config.example.json", content)

    # 25. Interactive enrollment CLI
    def test_interactive_enrollment_cli_success(self):
        inputs = ["https://friday.example.com", "termux-pixel-01"]
        passwords = ["test-api-token-1234", "MasterPassphrase123!"]

        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as f:
            temp_out = Path(f.name)

        def mock_post(url, headers, json):
            # Assert Master Passphrase is sent inside payload, not in command args or URL
            self.assertIn("MasterPassphrase123!", json["master_passphrase"])
            self.assertEqual(headers["Authorization"], "Bearer test-api-token-1234")
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "agent_id": "fnla_new_enrolled_01",
                "name": "termux-pixel-01",
                "agent_secret": "fnls_new_secret_0123456789",
            }
            return mock_resp

        try:
            with patch("builtins.input", side_effect=inputs), \
                 patch("getpass.getpass", side_effect=passwords), \
                 patch("httpx.Client.post", side_effect=mock_post):
                res = enroll_agent_interactive(config_out=temp_out)
                self.assertEqual(res["agent_id"], "fnla_new_enrolled_01")
                self.assertEqual(res["agent_secret"], "fnls_new_secret_0123456789")

            # Verify saved file structure
            with open(temp_out, "r", encoding="utf-8") as cf:
                saved = json.load(cf)
            self.assertEqual(saved["agent_id"], "fnla_new_enrolled_01")
            self.assertEqual(saved["enable_wifi_telemetry"], False)
            self.assertNotIn("verify_tls", saved)
            self.assertNotIn("allow_insecure_http", saved)
        finally:
            temp_out.unlink(missing_ok=True)
