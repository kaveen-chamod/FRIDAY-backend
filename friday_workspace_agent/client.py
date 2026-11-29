"""Outbound WebSocket Bridge Client for F.R.I.D.A.Y. Windows Local Workspace Agent.

Connects OUTBOUND from the user's laptop to the F.R.I.D.A.Y. Cloud Backend via secure
WebSocket (wss://). Eliminates any need for inbound ports, NAT traversal, or public IPs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import time
from typing import Any, Optional

try:
    import websockets
except ImportError:
    websockets = None  # type: ignore

from friday_workspace_agent.config import WorkspaceConfig
from friday_workspace_agent.handlers import WorkspaceHandler
from friday_workspace_agent.protocol import (
    AgentRequest,
    AgentResponse,
    MessageType,
    ReplayGuard,
)

_LOG = logging.getLogger("friday.workspace_agent.client")


CLOSE_CODE_COLLISION = 4409
MIN_COLLISION_BACKOFF_DELAY = 5.0


def _extract_close_code(exc: Optional[BaseException], ws: Any = None) -> Optional[int]:
    """Extracts WebSocket close code from an exception or WebSocket object if present."""
    if exc is not None:
        rcvd = getattr(exc, "rcvd", None)
        if rcvd is not None and hasattr(rcvd, "code") and rcvd.code is not None:
            try:
                return int(rcvd.code)
            except (TypeError, ValueError):
                pass
        code = getattr(exc, "code", None)
        if code is not None:
            try:
                return int(code)
            except (TypeError, ValueError):
                pass
    if ws is not None:
        ws_code = getattr(ws, "close_code", None)
        if ws_code is not None:
            try:
                return int(ws_code)
            except (TypeError, ValueError):
                pass
    return None


class WorkspaceAgentClient:
    """Manages the outbound WebSocket lifecycle, message dispatch, and heartbeat."""

    def __init__(self, config: WorkspaceConfig, handler: Optional[WorkspaceHandler] = None) -> None:
        self.config = config
        self.config.validate()
        self.handler = handler or WorkspaceHandler(config)
        self.replay_guard = ReplayGuard()
        self._running = False
        self._stop_event = asyncio.Event()
        self._current_ws = None
        self._send_lock = asyncio.Lock()
        self._active_tasks: set[asyncio.Task] = set()

    def _is_connection_healthy(self, connected_at: Optional[float]) -> bool:
        """Determines whether a connection survived long enough to be considered healthy."""
        if connected_at is None:
            return False
        return (time.monotonic() - connected_at) >= self.config.heartbeat_interval

    async def run(self) -> None:
        """Runs the agent client main loop with automatic reconnection and exponential backoff."""
        if websockets is None:
            raise RuntimeError("The 'websockets' package is required to run the workspace agent.")

        self._running = True
        self._stop_event.clear()
        reconnect_delay = self.config.reconnect_delay

        _LOG.info(
            "Starting F.R.I.D.A.Y. Workspace Agent '%s' -> %s (root: %s)",
            self.config.workspace_id,
            self.config.cloud_ws_url,
            self.config.workspace_root,
        )

        while self._running:
            connected_at: Optional[float] = None
            current_ws: Any = None
            try:
                headers = {}
                if self.config.agent_token:
                    headers["Authorization"] = f"Bearer {self.config.agent_token}"

                # Connect outbound to Cloud backend
                async with websockets.connect(
                    self.config.cloud_ws_url,
                    additional_headers=headers,
                    ping_interval=None,  # Handled by custom protocol heartbeat
                ) as ws:
                    self._current_ws = ws
                    current_ws = ws
                    _LOG.info("Connected to Cloud WebSocket bridge at %s", self.config.cloud_ws_url)

                    # 1. Registration handshake
                    await self._register(ws)
                    connected_at = time.monotonic()

                    # 2. Start concurrent heartbeat and message processing
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                    receiver_task = asyncio.create_task(self._receiver_loop(ws))

                    done, pending = await asyncio.wait(
                        [heartbeat_task, receiver_task],
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    # Cancel and await pending tasks safely
                    for task in pending:
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
                        except Exception as pend_exc:
                            _LOG.debug("Pending task raised on cancellation: %s", pend_exc)

                    # Retrieve and propagate exceptions from completed tasks
                    done_exc: Optional[BaseException] = None
                    for task in done:
                        if not task.cancelled():
                            exc = task.exception()
                            if exc is not None:
                                done_exc = exc
                                break

                    if done_exc is not None:
                        raise done_exc

                    # If tasks finished normally while still running, treat as unexpected closure
                    if self._running:
                        close_code = getattr(ws, "close_code", None)
                        close_reason = getattr(ws, "close_reason", None)
                        if close_code is not None:
                            raise ConnectionResetError(
                                f"Workspace bridge connection closed by server (code={close_code}, reason={close_reason!r})"
                            )
                        raise ConnectionResetError("Workspace bridge connection closed unexpectedly.")

            except asyncio.CancelledError:
                _LOG.info("Workspace agent client shutting down.")
                break
            except Exception as exc:
                if not self._running:
                    break

                # Reset backoff only if the connection remained healthy according to design
                if self._is_connection_healthy(connected_at):
                    reconnect_delay = self.config.reconnect_delay

                close_code = _extract_close_code(exc, current_ws)
                if close_code == CLOSE_CODE_COLLISION:
                    delay = max(reconnect_delay, MIN_COLLISION_BACKOFF_DELAY)
                    _LOG.warning(
                        "Workspace identity collision: Agent '%s' was disconnected because another connection registered (close code 4409: Replaced by new connection). Backing off for %.1fs...",
                        self.config.workspace_id,
                        delay,
                    )
                else:
                    delay = reconnect_delay
                    _LOG.warning("Bridge connection lost (%s). Reconnecting in %.1fs...", exc, delay)

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

                if not self._running:
                    break

                # Exponential backoff update
                reconnect_delay = min(delay * 1.5, self.config.max_reconnect_delay)
            finally:
                self._current_ws = None

    async def stop(self) -> None:
        """Signals the client to stop running and disconnects immediately."""
        self._running = False
        self._stop_event.set()
        for t in list(self._active_tasks):
            t.cancel()
        if self._current_ws is not None:
            try:
                await self._current_ws.close()
            except Exception:
                pass

    # -----------------------------------------------------------------------
    # Protocol Handlers
    # -----------------------------------------------------------------------

    async def _send_json(self, ws: Any, payload: dict[str, Any]) -> None:
        """Safely serializes and transmits a JSON payload under the outbound send lock."""
        raw = json.dumps(payload)
        async with self._send_lock:
            await ws.send(raw)

    async def _register(self, ws: Any) -> None:
        """Sends the initial registration payload and awaits acknowledgement."""
        metadata = {
            "os": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "workspace_root": str(self.config.workspace_root),
        }
        reg_payload = {
            "type": MessageType.REGISTER,
            "workspace_id": self.config.workspace_id,
            "metadata": metadata,
        }
        await self._send_json(ws, reg_payload)

        # Await register_ack
        raw = await ws.recv()
        ack = json.loads(raw)
        if ack.get("type") != MessageType.REGISTER_ACK:
            raise RuntimeError(f"Unexpected handshake response: {ack}")
        _LOG.info("Workspace agent registered successfully: %s", ack.get("workspace_id"))

    async def _heartbeat_loop(self, ws: Any) -> None:
        """Periodically transmits heartbeats to keep the cloud session alive."""
        try:
            while self._running:
                await asyncio.sleep(self.config.heartbeat_interval)
                msg = {"type": MessageType.HEARTBEAT, "timestamp": time.time()}
                await self._send_json(ws, msg)
                _LOG.debug("Heartbeat transmitted to cloud bridge.")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _LOG.warning("Heartbeat loop encountered error: %s", exc)
            raise

    async def _receiver_loop(self, ws: Any) -> None:
        """Processes inbound RPC requests from the cloud server."""
        try:
            async for raw_message in ws:
                try:
                    data = json.loads(raw_message)
                except Exception as exc:
                    _LOG.warning("Failed to decode JSON from cloud: %s", exc)
                    continue

                msg_type = data.get("type")
                if msg_type == MessageType.HEARTBEAT_ACK:
                    continue

                if msg_type == MessageType.REQUEST:
                    # Non-blocking dispatch: spawn background task so receiver loop stays responsive
                    task = asyncio.create_task(self._handle_inbound_request(ws, data))
                    self._active_tasks.add(task)
                    task.add_done_callback(self._active_tasks.discard)
                else:
                    _LOG.warning("Unknown message type received: %s", msg_type)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _LOG.warning("Receiver loop terminated: %s", exc)
            raise
        finally:
            for t in list(self._active_tasks):
                t.cancel()

    async def _handle_inbound_request(self, ws: Any, raw_data: dict[str, Any]) -> None:
        """Dispatches an inbound command and sends the correlated response."""
        req_id = raw_data.get("request_id", "unknown")
        try:
            request = AgentRequest.from_dict(raw_data)
        except Exception as exc:
            resp = AgentResponse(request_id=req_id, success=False, error=str(exc))
            try:
                await self._send_json(ws, resp.to_dict())
            except Exception as send_exc:
                _LOG.warning("Failed to send error response for %s: %s", req_id, send_exc)
            return

        # 1. Replay and expiration verification
        is_valid, rejection_reason = self.replay_guard.is_valid_and_record(
            request.request_id, request.timestamp, request.expires_at
        )
        if not is_valid:
            _LOG.warning("Rejected invalid request %s: %s", request.request_id, rejection_reason)
            resp = AgentResponse(request_id=request.request_id, success=False, error=rejection_reason)
            try:
                await self._send_json(ws, resp.to_dict())
            except Exception as send_exc:
                _LOG.warning("Failed to send rejection response for %s: %s", request.request_id, send_exc)
            return

        # 2. Asynchronous execution via threadpool to prevent blocking the socket
        try:
            result_data = await asyncio.to_thread(
                self.handler.handle_action, request.action, request.params
            )
            resp = AgentResponse(request_id=request.request_id, success=True, data=result_data)
        except Exception as exc:
            _LOG.warning("Command %s (%s) failed: %s", request.action, request.request_id, exc)
            resp = AgentResponse(request_id=request.request_id, success=False, error=str(exc))

        # 3. Correlated transmission
        try:
            await self._send_json(ws, resp.to_dict())
        except Exception as send_exc:
            _LOG.warning("Failed to send correlated response for %s: %s", request.request_id, send_exc)
