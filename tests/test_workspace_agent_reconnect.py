"""Regression tests for F.R.I.D.A.Y. Workspace Agent WebSocket reconnection lifecycle.

Validates:
1. 4409 close code triggers collision-specific backoff (>= 5.0s) and does not busy-loop.
2. Unexpected normal receiver termination while running triggers backoff.
3. Unexpected WebSocket closure during heartbeat/receiver triggers backoff and cancels pending tasks.
4. Second registration replaces first connection with 4409, and old connection unregister
   cannot evict the new active session.
5. Stopping the agent cancels pending reconnect waits promptly.
6. Healthy connection resets exponential backoff, while brief connections preserve backoff growth.
"""

from __future__ import annotations

import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.self_coding.workspace_manager import WorkspaceBridgeManager
from friday_workspace_agent.client import (
    CLOSE_CODE_COLLISION,
    MIN_COLLISION_BACKOFF_DELAY,
    WorkspaceAgentClient,
    _extract_close_code,
)
from friday_workspace_agent.config import WorkspaceConfig


class MockCloseFrame:
    def __init__(self, code: int, reason: str = "") -> None:
        self.code = code
        self.reason = reason


class MockConnectionClosed(Exception):
    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__(f"Connection closed ({code}): {reason}")
        self.code = code
        self.reason = reason
        self.rcvd = MockCloseFrame(code, reason)


class MockWebSocket:
    """Mock WebSocket client protocol simulating inbound/outbound communication."""

    def __init__(
        self,
        messages: list[str] | None = None,
        close_code: int | None = None,
        close_reason: str = "",
        raise_on_recv: Exception | None = None,
        raise_on_iter: Exception | None = None,
        raise_on_send: Exception | None = None,
    ) -> None:
        self.messages = list(messages or [])
        self.close_code = close_code
        self.close_reason = close_reason
        self.raise_on_recv = raise_on_recv
        self.raise_on_iter = raise_on_iter
        self.raise_on_send = raise_on_send
        self.sent_messages: list[str] = []
        self.closed = False

    async def send(self, data: str) -> None:
        if self.raise_on_send:
            raise self.raise_on_send
        self.sent_messages.append(data)

    async def recv(self) -> str:
        if self.raise_on_recv:
            raise self.raise_on_recv
        if self.messages:
            return self.messages.pop(0)
        await asyncio.sleep(0.01)
        return json.dumps({"type": "register_ack", "workspace_id": "test_ws"})

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if self.raise_on_iter:
            exc = self.raise_on_iter
            self.raise_on_iter = None
            raise exc
        if self.messages:
            return self.messages.pop(0)
        raise StopAsyncIteration

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason


class TestWorkspaceAgentReconnectLifecycle(unittest.IsolatedAsyncioTestCase):
    """Verifies reconnection robustness, collision backoff, and duplicate replacement."""

    def setUp(self) -> None:
        self.cfg = WorkspaceConfig(
            cloud_ws_url="ws://127.0.0.1:8000/api/self-coding/ws/agent",
            workspace_id="laptop_sandbox_test",
            agent_token="test-token",
            reconnect_delay=3.0,
            max_reconnect_delay=30.0,
            heartbeat_interval=15.0,
        )

    # -----------------------------------------------------------------------
    # 1. 4409 Receiver Termination Triggers Collision Backoff
    # -----------------------------------------------------------------------

    async def test_4409_receiver_termination_triggers_collision_backoff(self) -> None:
        """Verifies that close code 4409 enforces minimum 5.0s delay and exponential growth."""
        client = WorkspaceAgentClient(self.cfg)
        mock_ws = MockWebSocket(
            messages=[json.dumps({"type": "register_ack", "workspace_id": "laptop_sandbox_test"})],
            close_code=4409,
            close_reason="Replaced by new connection",
            raise_on_iter=MockConnectionClosed(4409, "Replaced by new connection"),
        )

        delays_intercepted: list[float] = []

        async def fake_wait_for(fut, timeout=None):
            if timeout is not None:
                delays_intercepted.append(timeout)
            if asyncio.iscoroutine(fut):
                fut.close()
            await client.stop()
            raise asyncio.TimeoutError()

        with patch("friday_workspace_agent.client.websockets.connect") as mock_connect, \
             patch("asyncio.wait_for", side_effect=fake_wait_for):
            mock_connect.return_value.__aenter__.return_value = mock_ws
            await client.run()

        self.assertTrue(len(delays_intercepted) >= 1)
        first_delay = delays_intercepted[0]
        # Must enforce minimum 5.0s for code 4409 collision
        self.assertGreaterEqual(first_delay, MIN_COLLISION_BACKOFF_DELAY)
        self.assertEqual(first_delay, 5.0)

    # -----------------------------------------------------------------------
    # 2. Unexpected Normal Receiver Termination Triggers Backoff
    # -----------------------------------------------------------------------

    async def test_unexpected_normal_receiver_termination_triggers_backoff(self) -> None:
        """Verifies that clean iterator termination while running is treated as unexpected closure."""
        client = WorkspaceAgentClient(self.cfg)
        mock_ws = MockWebSocket(
            messages=[json.dumps({"type": "register_ack", "workspace_id": "laptop_sandbox_test"})],
            # Iterator exhausts without exception
        )

        delays_intercepted: list[float] = []

        async def fake_wait_for(fut, timeout=None):
            if timeout is not None:
                delays_intercepted.append(timeout)
            if asyncio.iscoroutine(fut):
                fut.close()
            await client.stop()
            raise asyncio.TimeoutError()

        with patch("friday_workspace_agent.client.websockets.connect") as mock_connect, \
             patch("asyncio.wait_for", side_effect=fake_wait_for):
            mock_connect.return_value.__aenter__.return_value = mock_ws
            await client.run()

        self.assertTrue(len(delays_intercepted) >= 1)
        self.assertEqual(delays_intercepted[0], self.cfg.reconnect_delay)

    # -----------------------------------------------------------------------
    # 3. Unexpected Closure During Heartbeat Triggers Backoff
    # -----------------------------------------------------------------------

    async def test_unexpected_closure_during_heartbeat_triggers_backoff(self) -> None:
        """Verifies that socket failure during heartbeat propagates and triggers backoff."""
        self.cfg.heartbeat_interval = 0.01  # Fire immediately
        client = WorkspaceAgentClient(self.cfg)

        mock_ws = MockWebSocket(
            messages=[json.dumps({"type": "register_ack", "workspace_id": "laptop_sandbox_test"})],
            raise_on_send=ConnectionResetError("Socket broken during heartbeat transmission"),
        )

        delays_intercepted: list[float] = []

        async def fake_wait_for(fut, timeout=None):
            if timeout is not None:
                delays_intercepted.append(timeout)
            if asyncio.iscoroutine(fut):
                fut.close()
            await client.stop()
            raise asyncio.TimeoutError()

        # Let receiver hang waiting for messages so heartbeat triggers FIRST_COMPLETED
        async def mock_recv_loop(ws):
            await asyncio.sleep(10.0)

        with patch("friday_workspace_agent.client.websockets.connect") as mock_connect, \
             patch.object(client, "_receiver_loop", side_effect=mock_recv_loop), \
             patch("asyncio.wait_for", side_effect=fake_wait_for):
            mock_connect.return_value.__aenter__.return_value = mock_ws
            await client.run()

        self.assertTrue(len(delays_intercepted) >= 1)
        self.assertEqual(delays_intercepted[0], self.cfg.reconnect_delay)

    # -----------------------------------------------------------------------
    # 4. Second Registration Replaces First & Old Unregister Is Safe
    # -----------------------------------------------------------------------

    async def test_second_registration_replaces_first_and_old_cannot_unregister_new(self) -> None:
        """Verifies duplicate registration eviction and unregister session protection."""
        bridge = WorkspaceBridgeManager()
        ws1 = AsyncMock()
        ws2 = AsyncMock()

        # 1. Register Session 1
        session1 = await bridge.register_agent("laptop_sandbox", ws1)
        self.assertTrue(bridge.is_agent_online("laptop_sandbox"))
        self.assertIs(bridge._sessions.get("laptop_sandbox"), session1)

        # 2. Register Session 2 (same workspace ID)
        session2 = await bridge.register_agent("laptop_sandbox", ws2)
        self.assertTrue(bridge.is_agent_online("laptop_sandbox"))
        self.assertIs(bridge._sessions.get("laptop_sandbox"), session2)

        # ws1 should have been closed with code 4409
        ws1.close.assert_awaited_once_with(code=4409, reason="Replaced by new connection")
        self.assertFalse(session1.is_active)
        self.assertTrue(session2.is_active)

        # 3. Simulate Session 1 unregistering during connection cleanup
        await bridge.unregister_agent("laptop_sandbox", session=session1)

        # Session 2 MUST REMAIN ONLINE and registered!
        self.assertTrue(bridge.is_agent_online("laptop_sandbox"))
        self.assertIs(bridge._sessions.get("laptop_sandbox"), session2)
        self.assertTrue(session2.is_active)

        # 4. Now unregister Session 2
        await bridge.unregister_agent("laptop_sandbox", session=session2)
        self.assertFalse(bridge.is_agent_online("laptop_sandbox"))
        self.assertNotIn("laptop_sandbox", bridge._sessions)

    # -----------------------------------------------------------------------
    # 4b. Two Different Workspace IDs Stay Connected Simultaneously
    # -----------------------------------------------------------------------

    async def test_two_different_workspace_ids_stay_connected_simultaneously(self) -> None:
        """Verifies that laptop_primary and laptop_sandbox coexist without evicting each other."""
        bridge = WorkspaceBridgeManager()
        ws_primary = AsyncMock()
        ws_sandbox = AsyncMock()

        session_primary = await bridge.register_agent("laptop_primary", ws_primary)
        session_sandbox = await bridge.register_agent("laptop_sandbox", ws_sandbox)

        # Neither socket should be closed
        ws_primary.close.assert_not_called()
        ws_sandbox.close.assert_not_called()

        # Both sessions must be active and online
        self.assertTrue(bridge.is_agent_online("laptop_primary"))
        self.assertTrue(bridge.is_agent_online("laptop_sandbox"))
        self.assertTrue(session_primary.is_active)
        self.assertTrue(session_sandbox.is_active)
        self.assertEqual(len(bridge.list_workspaces()), 2)

    # -----------------------------------------------------------------------
    # 4c. Consecutive Collisions Enforce Exponential Scaling
    # -----------------------------------------------------------------------

    async def test_consecutive_collisions_enforce_exponential_scaling(self) -> None:
        """Verifies that consecutive 4409 close events scale backoff exponentially."""
        client = WorkspaceAgentClient(self.cfg)
        mock_ws = MockWebSocket(
            messages=[json.dumps({"type": "register_ack", "workspace_id": "laptop_sandbox_test"})],
            close_code=4409,
            close_reason="Replaced by new connection",
            raise_on_iter=MockConnectionClosed(4409, "Replaced by new connection"),
        )

        delays: list[float] = []

        async def fake_wait_for(fut, timeout=None):
            if timeout is not None:
                delays.append(timeout)
            if asyncio.iscoroutine(fut):
                fut.close()
            # Stop after 3 iterations
            if len(delays) >= 3:
                await client.stop()
            raise asyncio.TimeoutError()

        with patch("friday_workspace_agent.client.websockets.connect") as mock_connect, \
             patch("asyncio.wait_for", side_effect=fake_wait_for):
            mock_connect.return_value.__aenter__.return_value = mock_ws
            await client.run()

        # Iteration 1: max(3.0, 5.0) = 5.0s
        # Iteration 2: min(5.0 * 1.5, 30.0) = 7.5s
        # Iteration 3: min(7.5 * 1.5, 30.0) = 11.25s
        self.assertEqual(len(delays), 3)
        self.assertEqual(delays[0], 5.0)
        self.assertEqual(delays[1], 7.5)
        self.assertEqual(delays[2], 11.25)

    # -----------------------------------------------------------------------
    # 5. Stopping Agent Cancels Pending Reconnect Promptly
    # -----------------------------------------------------------------------

    async def test_stopping_agent_cancels_pending_reconnect_promptly(self) -> None:
        """Verifies that calling client.stop() breaks out of reconnect backoff immediately."""
        client = WorkspaceAgentClient(self.cfg)
        mock_ws = MockWebSocket(
            messages=[json.dumps({"type": "register_ack", "workspace_id": "laptop_sandbox_test"})],
            raise_on_iter=ConnectionResetError("Forced disconnect"),
        )

        with patch("friday_workspace_agent.client.websockets.connect") as mock_connect:
            mock_connect.return_value.__aenter__.return_value = mock_ws

            # Run client in background task
            run_task = asyncio.create_task(client.run())

            # Wait briefly until client enters reconnect wait (5s delay)
            await asyncio.sleep(0.05)
            self.assertTrue(client._running)

            # Signal stop
            t0 = time.monotonic()
            await client.stop()
            await asyncio.wait_for(run_task, timeout=1.0)
            elapsed = time.monotonic() - t0

            # Must stop promptly (well under the 3.0s reconnect delay)
            self.assertLess(elapsed, 0.5)
            self.assertFalse(client._running)

    # -----------------------------------------------------------------------
    # 6. Healthy Connection Resets Backoff While Brief Fails Grow
    # -----------------------------------------------------------------------

    def test_healthy_connection_backoff_reset_policy(self) -> None:
        """Verifies _is_connection_healthy properly discriminates connection stability."""
        client = WorkspaceAgentClient(self.cfg)
        self.cfg.heartbeat_interval = 15.0

        # Never connected
        self.assertFalse(client._is_connection_healthy(None))

        now = time.monotonic()
        # Brief connection (survived only 2 seconds) -> not healthy
        self.assertFalse(client._is_connection_healthy(now - 2.0))

        # Long-lived connection (survived 20 seconds >= 15s heartbeat_interval) -> healthy
        self.assertTrue(client._is_connection_healthy(now - 20.0))

    def test_extract_close_code_helper(self) -> None:
        """Verifies _extract_close_code extracts codes from varied exception/socket shapes."""
        # From rcvd
        exc_with_rcvd = Exception()
        exc_with_rcvd.rcvd = MockCloseFrame(4409)
        self.assertEqual(_extract_close_code(exc_with_rcvd), 4409)

        # From code attribute directly
        exc_with_code = Exception()
        exc_with_code.code = 4409
        self.assertEqual(_extract_close_code(exc_with_code), 4409)

        # From ws object
        mock_ws = MagicMock()
        mock_ws.close_code = 4409
        self.assertEqual(_extract_close_code(Exception(), mock_ws), 4409)

        # None present
        self.assertIsNone(_extract_close_code(Exception()))


if __name__ == "__main__":
    unittest.main()
