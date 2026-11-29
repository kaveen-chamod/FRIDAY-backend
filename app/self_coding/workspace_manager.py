"""Cloud-side Workspace Connection Manager for F.R.I.D.A.Y. Secure Self-Coding Bridge.

Manages authenticated outbound WebSocket connections from laptop workspace agents,
handles request-response correlation, heartbeat tracking, and isolated RPC dispatch.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import WebSocket

_LOG = logging.getLogger("friday.self_coding.workspace_manager")


class WorkspaceBridgeError(Exception):
    """Base error for workspace bridge operations."""
    pass


class WorkspaceNotFoundError(WorkspaceBridgeError):
    """Raised when an operation targets an unmanaged workspace ID."""
    pass


class WorkspaceOfflineError(WorkspaceBridgeError):
    """Raised when an operation targets an offline or disconnected workspace agent."""
    pass


class WorkspaceCommandTimeoutError(WorkspaceBridgeError):
    """Raised when a command sent to a workspace agent exceeds its execution deadline."""
    pass


@dataclass
class WorkspaceAgentSession:
    """Represents an active, authenticated outbound connection from a local workspace agent."""
    workspace_id: str
    websocket: WebSocket
    connected_at: float
    last_heartbeat: float
    metadata: dict[str, Any] = field(default_factory=dict)
    is_active: bool = True
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class WorkspaceBridgeManager:
    """Central registry and message correlation broker for connected workspace agents."""

    def __init__(self, heartbeat_timeout_seconds: float = 60.0) -> None:
        self.heartbeat_timeout_seconds = heartbeat_timeout_seconds
        self._sessions: dict[str, WorkspaceAgentSession] = {}
        self._pending_requests: dict[str, tuple[asyncio.Future, float]] = {}
        self._lock = asyncio.Lock()

    async def register_agent(
        self,
        workspace_id: str,
        websocket: WebSocket,
        metadata: dict[str, Any] | None = None,
    ) -> WorkspaceAgentSession:
        """Registers a newly connected workspace agent."""
        clean_id = workspace_id.strip()
        if not clean_id:
            raise ValueError("workspace_id cannot be empty.")

        now = time.monotonic()
        session = WorkspaceAgentSession(
            workspace_id=clean_id,
            websocket=websocket,
            connected_at=now,
            last_heartbeat=now,
            metadata=metadata or {},
            is_active=True,
        )

        async with self._lock:
            # If an existing session exists for this workspace, mark it replaced
            existing = self._sessions.get(clean_id)
            if existing and existing.is_active:
                existing.is_active = False
                try:
                    await existing.websocket.close(code=4409, reason="Replaced by new connection")
                except Exception:
                    pass

            self._sessions[clean_id] = session

        _LOG.info("Workspace agent connected: %s (metadata=%s)", clean_id, metadata)
        return session

    async def unregister_agent(self, workspace_id: str, session: WorkspaceAgentSession | None = None) -> None:
        """Unregisters a disconnecting workspace agent and cleans up pending requests."""
        clean_id = workspace_id.strip()
        async with self._lock:
            current = self._sessions.get(clean_id)
            if current and (session is None or current is session):
                current.is_active = False
                self._sessions.pop(clean_id, None)

        # Cancel any pending futures associated with this workspace
        to_cancel: list[tuple[str, asyncio.Future]] = []
        for req_id, (fut, _) in list(self._pending_requests.items()):
            if not fut.done():
                to_cancel.append((req_id, fut))

        for req_id, fut in to_cancel:
            self._pending_requests.pop(req_id, None)
            fut.set_exception(WorkspaceOfflineError(f"Workspace '{clean_id}' disconnected while request was pending."))

        _LOG.info("Workspace agent disconnected: %s", clean_id)

    async def record_heartbeat(self, workspace_id: str) -> bool:
        """Updates the last heartbeat timestamp for a connected agent."""
        async with self._lock:
            session = self._sessions.get(workspace_id)
            if session and session.is_active:
                session.last_heartbeat = time.monotonic()
                return True
            return False

    def is_agent_online(self, workspace_id: str) -> bool:
        """Returns True if the workspace agent is connected and has sent a recent heartbeat."""
        session = self._sessions.get(workspace_id)
        if not session or not session.is_active:
            return False
        return (time.monotonic() - session.last_heartbeat) <= self.heartbeat_timeout_seconds

    def get_workspace(self, workspace_id: str) -> Optional[dict[str, Any]]:
        """Returns summary status for a specific workspace ID."""
        session = self._sessions.get(workspace_id)
        if not session:
            return None
        return {
            "workspace_id": session.workspace_id,
            "is_online": self.is_agent_online(workspace_id),
            "connected_at": session.connected_at,
            "last_heartbeat": session.last_heartbeat,
            "metadata": session.metadata,
        }

    def list_workspaces(self) -> list[dict[str, Any]]:
        """Lists all registered workspace agents and their online states."""
        return [
            {
                "workspace_id": s.workspace_id,
                "is_online": self.is_agent_online(s.workspace_id),
                "connected_at": s.connected_at,
                "last_heartbeat": s.last_heartbeat,
                "metadata": s.metadata,
            }
            for s in self._sessions.values()
        ]

    def handle_agent_response(self, response_msg: dict[str, Any]) -> bool:
        """Delivers an incoming agent response to the waiting asyncio.Future."""
        req_id = response_msg.get("request_id")
        if not req_id:
            _LOG.warning("Received agent message without request_id: %s", response_msg)
            return False

        pending = self._pending_requests.pop(req_id, None)
        if not pending:
            _LOG.warning("Received correlated response for unknown or expired request: %s", req_id)
            return False

        future, _ = pending
        if not future.done():
            if response_msg.get("success", False):
                future.set_result(response_msg.get("data", {}))
            else:
                err = response_msg.get("error", "Unknown workspace error")
                future.set_exception(WorkspaceBridgeError(str(err)))
            return True
        return False

    async def send_command(
        self,
        workspace_id: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Dispatches an authorized command to a connected workspace agent and awaits correlated response."""
        session = self._sessions.get(workspace_id)
        if not session or not session.is_active or not self.is_agent_online(workspace_id):
            raise WorkspaceOfflineError(f"Workspace agent '{workspace_id}' is offline or disconnected.")

        req_id = f"req_{secrets.token_hex(8)}"
        now = time.time()
        expires_at = now + timeout

        request_payload = {
            "type": "request",
            "request_id": req_id,
            "action": action,
            "params": params or {},
            "timestamp": now,
            "expires_at": expires_at,
        }

        # Housekeeping: purge any stale or completed requests
        stale = [k for k, (f, exp) in self._pending_requests.items() if (f.done() or now > exp + 30.0)]
        for k in stale:
            self._pending_requests.pop(k, None)

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending_requests[req_id] = (future, expires_at)

        try:
            async with session.send_lock:
                await session.websocket.send_json(request_payload)
        except Exception as exc:
            self._pending_requests.pop(req_id, None)
            await self.unregister_agent(workspace_id, session)
            raise WorkspaceOfflineError(f"Failed to transmit command to workspace '{workspace_id}': {exc}") from exc

        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending_requests.pop(req_id, None)
            raise WorkspaceCommandTimeoutError(
                f"Command '{action}' to workspace '{workspace_id}' timed out after {timeout:.1f}s."
            )
