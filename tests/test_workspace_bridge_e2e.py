"""End-to-End and Integration Tests for F.R.I.D.A.Y. Cloud-to-Laptop Workspace Bridge.

Validates:
1. Outbound WebSocket authentication (token validation and Sanctuary Lockdown enforcement).
2. Agent registration, heartbeat tracking, and online status reflection.
3. Asynchronous RPC command dispatch, response correlation, and timeout handling.
4. Offline agent handling and pending request cancellation on disconnect.
5. Cloud REST proxy endpoints (/workspaces, /workspaces/{id}/status, tree, read, patch).
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import app
from app.self_coding.router import get_workspace_bridge_manager, set_workspace_bridge_manager
from app.self_coding.workspace_manager import (
    WorkspaceBridgeError,
    WorkspaceBridgeManager,
    WorkspaceCommandTimeoutError,
    WorkspaceOfflineError,
)


class TestWorkspaceBridgeE2E(unittest.IsolatedAsyncioTestCase):
    """Integration and E2E test suite for the Cloud-to-Laptop Workspace Bridge."""

    async def asyncSetUp(self) -> None:
        self.bridge = WorkspaceBridgeManager(heartbeat_timeout_seconds=2.0)
        set_workspace_bridge_manager(self.bridge)

        self.agent_token = "test-workspace-agent-secret-token-xyz"
        self.master_passphrase = "master_passphrase_secret_e2e_12345"

        self.env_patch = patch.dict(
            os.environ,
            {
                "FRIDAY_WORKSPACE_AGENT_TOKEN": self.agent_token,
                "FRIDAY_API_TOKEN": self.agent_token,
            },
        )
        self.env_patch.start()

        self.passphrase_patch = patch(
            "app.access_control.verify_master_passphrase",
            side_effect=lambda p: p == self.master_passphrase,
        )
        self.passphrase_patch.start()

        self.http_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )
        self.auth_headers = {"Authorization": f"Bearer {self.agent_token}"}

    async def asyncTearDown(self) -> None:
        await self.http_client.aclose()
        self.passphrase_patch.stop()
        self.env_patch.stop()
        set_workspace_bridge_manager(None)

    # -----------------------------------------------------------------------
    # 1. WebSocket Authentication & Sanctuary Lockdown
    # -----------------------------------------------------------------------

    def test_websocket_rejects_unauthenticated(self) -> None:
        """Verifies that WebSocket connections without valid tokens are rejected."""
        client = TestClient(app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect("/api/self-coding/ws/agent", headers={"Authorization": "Bearer wrong-token"}):
                pass
        self.assertEqual(ctx.exception.code, 4401)

    def test_websocket_rejects_query_param_token(self) -> None:
        """Verifies that tokens sent via query parameters are strictly rejected (header required)."""
        client = TestClient(app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(f"/api/self-coding/ws/agent?token={self.agent_token}"):
                pass
        self.assertEqual(ctx.exception.code, 4401)

    def test_websocket_rejects_during_sanctuary_lockdown(self) -> None:
        """Verifies that WebSocket connections are rejected when succession lockdown is active."""
        client = TestClient(app)
        mock_succession = MagicMock()
        mock_succession.is_locked_down.return_value = True

        with patch.object(app.state, "succession", mock_succession, create=True):
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect(
                    "/api/self-coding/ws/agent",
                    headers={"Authorization": f"Bearer {self.agent_token}"},
                ):
                    pass
            self.assertEqual(ctx.exception.code, 4401)

    # -----------------------------------------------------------------------
    # 2. Agent Registration & Heartbeat Handshake
    # -----------------------------------------------------------------------

    def test_websocket_registration_and_heartbeat_handshake(self) -> None:
        """Verifies outbound agent registration and heartbeat roundtrip."""
        client = TestClient(app)
        with client.websocket_connect(
            "/api/self-coding/ws/agent",
            headers={"Authorization": f"Bearer {self.agent_token}"},
        ) as ws:
            # 1. Registration
            ws.send_json({
                "type": "register",
                "workspace_id": "laptop_test_01",
                "metadata": {"os": "Windows 11", "python": "3.12"},
            })
            ack = ws.receive_json()
            self.assertEqual(ack["type"], "register_ack")
            self.assertEqual(ack["workspace_id"], "laptop_test_01")

            # 2. Heartbeat
            ws.send_json({"type": "heartbeat"})
            hb_ack = ws.receive_json()
            self.assertEqual(hb_ack["type"], "heartbeat_ack")

    # -----------------------------------------------------------------------
    # 3. Direct Bridge Manager Lifecycle & Heartbeat Expiration
    # -----------------------------------------------------------------------

    async def test_bridge_manager_online_status_and_expiration(self) -> None:
        """Verifies heartbeat tracking and offline expiration after timeout."""
        mock_ws = AsyncMock()
        session = await self.bridge.register_agent("lap_temp", mock_ws)
        self.assertTrue(self.bridge.is_agent_online("lap_temp"))

        # Immediate check
        ws_info = self.bridge.get_workspace("lap_temp")
        self.assertIsNotNone(ws_info)
        self.assertTrue(ws_info["is_online"])

        # Simulate heartbeat timeout by advancing monotonic time
        with patch("time.monotonic", return_value=session.last_heartbeat + 10.0):
            self.assertFalse(self.bridge.is_agent_online("lap_temp"))

        # Record heartbeat recovers online status
        await self.bridge.record_heartbeat("lap_temp")
        self.assertTrue(self.bridge.is_agent_online("lap_temp"))

        # Unregister cleanly
        await self.bridge.unregister_agent("lap_temp")
        self.assertFalse(self.bridge.is_agent_online("lap_temp"))
        self.assertIsNone(self.bridge.get_workspace("lap_temp"))

    # -----------------------------------------------------------------------
    # 4. Asynchronous RPC Command Dispatch & Response Correlation
    # -----------------------------------------------------------------------

    async def test_send_command_success_correlation(self) -> None:
        """Verifies that send_command transmits request and resolves on matching response."""
        mock_ws = AsyncMock()
        captured_payloads = []

        async def capture_send(payload: dict) -> None:
            captured_payloads.append(payload)

        mock_ws.send_json.side_effect = capture_send
        await self.bridge.register_agent("lap_rpc", mock_ws)

        async def _simulate_agent_reply():
            # Wait for request to be dispatched
            while not captured_payloads:
                await asyncio.sleep(0.01)
            req = captured_payloads[0]
            # Emit correlated agent response
            self.bridge.handle_agent_response({
                "type": "response",
                "request_id": req["request_id"],
                "success": True,
                "data": {"status": "healthy", "files_count": 42},
            })

        asyncio.create_task(_simulate_agent_reply())

        res = await self.bridge.send_command("lap_rpc", "status", timeout=5.0)
        self.assertEqual(res["status"], "healthy")
        self.assertEqual(res["files_count"], 42)

    async def test_send_command_error_propagation(self) -> None:
        """Verifies that agent errors are propagated as WorkspaceBridgeError."""
        mock_ws = AsyncMock()
        captured_payloads = []

        async def capture_send(payload: dict) -> None:
            captured_payloads.append(payload)

        mock_ws.send_json.side_effect = capture_send
        await self.bridge.register_agent("lap_err", mock_ws)

        async def _simulate_agent_error():
            while not captured_payloads:
                await asyncio.sleep(0.01)
            req = captured_payloads[0]
            self.bridge.handle_agent_response({
                "type": "response",
                "request_id": req["request_id"],
                "success": False,
                "error": "Access to secret file strictly prohibited",
            })

        asyncio.create_task(_simulate_agent_error())

        with self.assertRaises(WorkspaceBridgeError) as ctx:
            await self.bridge.send_command("lap_err", "read_file", {"path": ".env"}, timeout=5.0)
        self.assertIn("Access to secret file strictly prohibited", str(ctx.exception))

    async def test_send_command_timeout(self) -> None:
        """Verifies WorkspaceCommandTimeoutError when agent does not reply before deadline."""
        mock_ws = AsyncMock()
        await self.bridge.register_agent("lap_timeout", mock_ws)

        with self.assertRaises(WorkspaceCommandTimeoutError):
            await self.bridge.send_command("lap_timeout", "status", timeout=0.05)

    async def test_send_command_offline_workspace_raises(self) -> None:
        """Verifies WorkspaceOfflineError when attempting to command an unregistered workspace."""
        with self.assertRaises(WorkspaceOfflineError):
            await self.bridge.send_command("nonexistent_laptop", "status")

    # -----------------------------------------------------------------------
    # 5. Cloud REST Proxy Endpoints
    # -----------------------------------------------------------------------

    async def test_list_workspaces_endpoint(self) -> None:
        """Verifies GET /api/self-coding/workspaces lists active and inactive agents."""
        mock_ws = AsyncMock()
        await self.bridge.register_agent("laptop_alpha", mock_ws, {"os": "Windows"})

        resp = await self.http_client.get("/api/self-coding/workspaces", headers=self.auth_headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["workspace_id"], "laptop_alpha")
        self.assertTrue(data[0]["is_online"])

    async def test_workspace_status_proxy_offline_returns_503(self) -> None:
        """Verifies querying status for an offline workspace returns HTTP 503."""
        resp = await self.http_client.get(
            "/api/self-coding/workspaces/offline_laptop/status",
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 503)

    async def test_workspace_patch_apply_requires_master_passphrase(self) -> None:
        """Verifies POST /workspaces/{id}/patch/apply verifies Master Passphrase."""
        # Invalid passphrase
        resp = await self.http_client.post(
            "/api/self-coding/workspaces/laptop_test/patch/apply",
            json={"patch_id": "patch_123", "master_passphrase": "wrong_passphrase"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 401)

    async def test_workspace_run_tests_endpoint_success(self) -> None:
        """Verifies POST /workspaces/{id}/tests receives correlated success result."""
        mock_ws = AsyncMock()
        captured_payloads = []

        async def capture_send(payload: dict) -> None:
            captured_payloads.append(payload)

        mock_ws.send_json.side_effect = capture_send
        await self.bridge.register_agent("laptop_runner_ok", mock_ws)

        async def _simulate_agent_reply():
            while not captured_payloads:
                await asyncio.sleep(0.01)
            req = captured_payloads[0]
            self.bridge.handle_agent_response({
                "type": "response",
                "request_id": req["request_id"],
                "success": True,
                "data": {
                    "exit_code": 0,
                    "stdout": "Ran 19 tests in 1.1s\n\nOK",
                    "stderr": "",
                    "duration_seconds": 1.1,
                },
            })

        asyncio.create_task(_simulate_agent_reply())

        resp = await self.http_client.post(
            "/api/self-coding/workspaces/laptop_runner_ok/tests",
            json={"test_target": "tests/test_workspace_agent_security.py", "timeout": 30.0},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["exit_code"], 0)
        self.assertIn("Ran 19 tests", data["stdout"])

    async def test_workspace_run_tests_endpoint_timeout_result(self) -> None:
        """Verifies POST /workspaces/{id}/tests returns structured timeout failure with exit_code -1."""
        mock_ws = AsyncMock()
        captured_payloads = []

        async def capture_send(payload: dict) -> None:
            captured_payloads.append(payload)

        mock_ws.send_json.side_effect = capture_send
        await self.bridge.register_agent("laptop_runner_to", mock_ws)

        async def _simulate_agent_timeout_reply():
            while not captured_payloads:
                await asyncio.sleep(0.01)
            req = captured_payloads[0]
            self.bridge.handle_agent_response({
                "type": "response",
                "request_id": req["request_id"],
                "success": True,
                "data": {
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": "Test run timed out after 60.0s",
                    "duration_seconds": 60.0,
                },
            })

        asyncio.create_task(_simulate_agent_timeout_reply())

        resp = await self.http_client.post(
            "/api/self-coding/workspaces/laptop_runner_to/tests",
            json={},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["exit_code"], -1)
        self.assertIn("Test run timed out", data["stderr"])

    async def test_late_response_dropped_safely(self) -> None:
        """Verifies that responses for expired or unknown requests are dropped without raising."""
        result = self.bridge.handle_agent_response({
            "type": "response",
            "request_id": "req_nonexistent_or_expired_123",
            "success": True,
            "data": {"exit_code": 0},
        })
        self.assertFalse(result)

    async def test_agent_client_non_blocking_receive_loop(self) -> None:
        """Verifies WorkspaceAgentClient receiver loop processes concurrent requests without blocking."""
        from friday_workspace_agent.client import WorkspaceAgentClient
        from friday_workspace_agent.config import WorkspaceConfig
        import time

        sent_messages = []

        class MockWS:
            def __init__(self):
                self.messages_to_yield = [
                    json.dumps({
                        "type": "request",
                        "request_id": "req_slow",
                        "action": "slow",
                        "params": {},
                        "timestamp": time.time(),
                        "expires_at": time.time() + 30.0,
                    }),
                    json.dumps({
                        "type": "request",
                        "request_id": "req_fast",
                        "action": "fast",
                        "params": {},
                        "timestamp": time.time(),
                        "expires_at": time.time() + 30.0,
                    }),
                ]

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.messages_to_yield:
                    return self.messages_to_yield.pop(0)
                # Keep open briefly then terminate iterator
                await asyncio.sleep(0.1)
                raise StopAsyncIteration

            async def send(self, data: str):
                sent_messages.append(json.loads(data))

        class MockHandler:
            def handle_action(self, action: str, params: dict):
                if action == "slow":
                    time.sleep(0.08)
                    return {"result": "slow_done"}
                elif action == "fast":
                    return {"result": "fast_done"}
                return {}

        cfg = WorkspaceConfig(
            cloud_ws_url="ws://127.0.0.1:8000/api/self-coding/ws/agent",
            workspace_id="test_nonblock",
            agent_token="dummy",
        )
        client = WorkspaceAgentClient(cfg, handler=MockHandler())  # type: ignore
        mock_ws = MockWS()

        # Run receiver loop with simulated incoming messages
        await client._receiver_loop(mock_ws)
        # Allow background tasks to flush
        await asyncio.sleep(0.12)

        # Both responses should have been transmitted
        req_ids = [m.get("request_id") for m in sent_messages if m.get("type") == "response"]
        self.assertIn("req_slow", req_ids)
        self.assertIn("req_fast", req_ids)
        # Fast command should have completed first due to non-blocking concurrency
        self.assertEqual(req_ids[0], "req_fast")
        self.assertEqual(req_ids[1], "req_slow")


if __name__ == "__main__":
    unittest.main()
