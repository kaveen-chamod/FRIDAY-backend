"""FastAPI router for F.R.I.D.A.Y. Secure Self-Coding Architecture.

Exposes protected REST endpoints and authenticated WebSocket bridge for:
- Environment & Git status inspection
- Outbound WebSocket connection management from local workspace agents
- Remote workspace inspection (file tree, read, file-info, test execution)
- Patch proposal staging, AST validation, and diff inspection
- Master Passphrase approval gateway
- Atomic patch deployment with backup snapshots
- Verified transactional rollback
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import platform
import time
from typing import Any, Optional

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)

from app import access_control
from app.self_coding.git_manager import GitManager
from app.self_coding.patch_engine import (
    CategoryViolationError,
    ConcurrencyConflictError,
    InvalidPatchStateError,
    PatchEngine,
    PatchEngineError,
)
from app.self_coding.schemas import (
    Checkpoint,
    EngineStatusResponse,
    PatchApplyRequest,
    PatchApprovalRequest,
    PatchDiff,
    PatchProposal,
    PatchRollbackRequest,
    PatchStatusResponse,
    PatchValidationResult,
    RollbackResult,
    WorkspaceFileInfoRequest,
    WorkspacePatchApproveRequest,
    WorkspacePatchApplyRequest,
    WorkspacePatchRollbackRequest,
    WorkspaceReadFileRequest,
    WorkspaceRunTestsRequest,
    WorkspaceSummaryResponse,
    WorkspaceTreeRequest,
    DevApplyRequest,
    DevExplainRequest,
    DevJobResponse,
    DevRequestPayload,
    DevRollbackRequest,
)
from app.self_coding.workspace_manager import (
    WorkspaceBridgeError,
    WorkspaceBridgeManager,
    WorkspaceCommandTimeoutError,
    WorkspaceNotFoundError,
    WorkspaceOfflineError,
)
from app.self_coding.development_engine import DevelopmentEngine

_LOG = logging.getLogger("friday.self_coding.router")

router = APIRouter(prefix="/api/self-coding", tags=["Self-Coding & Maintenance"])

_default_engine: PatchEngine | None = None
_default_bridge_manager: WorkspaceBridgeManager | None = None
_default_dev_engine: DevelopmentEngine | None = None


def get_patch_engine() -> PatchEngine:
    """Dependency provider for the singleton PatchEngine instance."""
    global _default_engine
    if _default_engine is None:
        _default_engine = PatchEngine()
    return _default_engine


def set_patch_engine(engine: PatchEngine | None) -> None:
    """Allows test fixtures to inject an isolated test PatchEngine instance."""
    global _default_engine
    _default_engine = engine


def get_workspace_bridge_manager() -> WorkspaceBridgeManager:
    """Dependency provider for the singleton WorkspaceBridgeManager instance."""
    global _default_bridge_manager
    if _default_bridge_manager is None:
        _default_bridge_manager = WorkspaceBridgeManager()
    return _default_bridge_manager


def set_workspace_bridge_manager(manager: WorkspaceBridgeManager | None) -> None:
    """Allows test fixtures to inject an isolated WorkspaceBridgeManager instance."""
    global _default_bridge_manager
    _default_bridge_manager = manager


def get_development_engine() -> DevelopmentEngine:
    """Dependency provider for the singleton DevelopmentEngine instance."""
    global _default_dev_engine
    if _default_dev_engine is None:
        patch_eng = get_patch_engine()
        bridge_mgr = get_workspace_bridge_manager()
        _default_dev_engine = DevelopmentEngine(
            workspace_root=patch_eng.workspace_root,
            patch_engine=patch_eng,
            bridge_manager=bridge_mgr,
        )
    return _default_dev_engine


def set_development_engine(engine: DevelopmentEngine | None) -> None:
    """Allows test fixtures to inject an isolated DevelopmentEngine instance."""
    global _default_dev_engine
    _default_dev_engine = engine


def require_owner_authentication(request: Request) -> None:
    """Ensures caller provides a valid Bearer token and Sanctuary Lockdown is not active."""
    app_state = getattr(getattr(request, "app", None), "state", None)
    expected_token = getattr(app_state, "api_token", None) if app_state else None
    if not expected_token:
        expected_token = os.environ.get("FRIDAY_API_TOKEN", "my-super-secret-friday-token-1234567890").strip()

    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        auth_header = auth_header[7:].strip()

    if not auth_header or not hmac.compare_digest(auth_header, expected_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid owner API credentials are required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check Sanctuary Lockdown
    succession = getattr(app_state, "succession", None)
    if succession is not None and getattr(succession, "is_locked_down", lambda: False)():
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="F.R.I.D.A.Y. is in SANCTUARY_LOCKDOWN. Self-coding operations are disabled.",
        )


def _authenticate_agent_connection(websocket: WebSocket) -> bool:
    """Verifies agent credential strictly from secure Authorization or X-Agent-Secret headers.
    
    Tokens in query parameters are explicitly prohibited to prevent exposure in logs.
    """
    expected_token = os.environ.get("FRIDAY_WORKSPACE_AGENT_TOKEN", "").strip()
    if not expected_token:
        expected_token = os.environ.get("FRIDAY_API_TOKEN", "my-super-secret-friday-token-1234567890").strip()

    supplied = (
        websocket.headers.get("authorization")
        or websocket.headers.get("x-agent-secret")
        or websocket.headers.get("x-workspace-token")
        or ""
    ).strip()

    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:].strip()

    if not supplied or not hmac.compare_digest(supplied, expected_token):
        return False

    app_state = getattr(getattr(websocket, "app", None), "state", None)
    succession = getattr(app_state, "succession", None)
    if succession is not None and getattr(succession, "is_locked_down", lambda: False)():
        return False

    return True


# ---------------------------------------------------------------------------
# Outbound Agent WebSocket Endpoint
# ---------------------------------------------------------------------------

@router.websocket("/ws/agent")
async def workspace_agent_socket(
    websocket: WebSocket,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
) -> None:
    """Authenticated WebSocket endpoint for outbound connections from laptop workspace agents."""
    if not _authenticate_agent_connection(websocket):
        await websocket.close(code=4401, reason="Authentication failed or sanctuary lockdown")
        return

    await websocket.accept()
    session = None
    workspace_id = None

    try:
        while True:
            msg = await websocket.receive_json()
            msg_type = msg.get("type")

            if msg_type == "register":
                workspace_id = str(msg.get("workspace_id") or "").strip()
                if not workspace_id:
                    await websocket.send_json({"type": "error", "message": "workspace_id required"})
                    continue
                metadata = msg.get("metadata", {})
                session = await bridge.register_agent(workspace_id, websocket, metadata)
                async with session.send_lock:
                    await websocket.send_json({
                        "type": "register_ack",
                        "workspace_id": workspace_id,
                        "timestamp": time.time(),
                    })

            elif msg_type == "heartbeat":
                if workspace_id:
                    await bridge.record_heartbeat(workspace_id)
                if session:
                    async with session.send_lock:
                        await websocket.send_json({
                            "type": "heartbeat_ack",
                            "timestamp": time.time(),
                        })
                else:
                    await websocket.send_json({
                        "type": "heartbeat_ack",
                        "timestamp": time.time(),
                    })

            elif msg_type == "response":
                bridge.handle_agent_response(msg)

            else:
                _LOG.warning("Unknown message type from agent %s: %s", workspace_id, msg_type)

    except WebSocketDisconnect:
        _LOG.info("Workspace agent socket disconnected: %s", workspace_id)
    except Exception as exc:
        _LOG.warning("Workspace agent socket error for %s: %s", workspace_id, exc)
    finally:
        if workspace_id:
            await bridge.unregister_agent(workspace_id, session)


# ---------------------------------------------------------------------------
# Status & Inspection Endpoints
# ---------------------------------------------------------------------------

@router.get("/status", response_model=EngineStatusResponse, dependencies=[Depends(require_owner_authentication)])
async def get_engine_status(engine: PatchEngine = Depends(get_patch_engine)) -> EngineStatusResponse:
    """Returns runtime status of the self-coding engine, Git repository, and active patches."""
    git = engine.git_mgr
    is_git_avail = git.is_git_available()
    is_repo = git.is_git_repo()
    current_branch = git.get_current_branch() if is_repo else None
    has_uncommitted = git.has_uncommitted_changes() if is_repo else False
    uncommitted_files = git.get_uncommitted_files() if is_repo else []

    with engine._lock:
        active_patches_count = len(engine._patches)

    checkpoints = engine.list_checkpoints()

    return EngineStatusResponse(
        engine_enabled=True,
        git_available=is_git_avail,
        is_git_repo=is_repo,
        current_branch=current_branch,
        has_uncommitted_changes=has_uncommitted,
        uncommitted_files_count=len(uncommitted_files),
        active_patches_count=active_patches_count,
        checkpoints_count=len(checkpoints),
    )


# ---------------------------------------------------------------------------
# Workspace Remote Proxy Endpoints (Cloud -> Laptop Agent)
# ---------------------------------------------------------------------------

@router.get("/workspaces", response_model=list[WorkspaceSummaryResponse], dependencies=[Depends(require_owner_authentication)])
async def list_workspaces(bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager)) -> list[WorkspaceSummaryResponse]:
    """Lists all registered workspace agents and their online/offline states."""
    return [WorkspaceSummaryResponse(**w) for w in bridge.list_workspaces()]


@router.get("/workspaces/{workspace_id}/status", dependencies=[Depends(require_owner_authentication)])
async def get_workspace_live_status(
    workspace_id: str,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Queries live runtime status from the specified connected workspace agent."""
    if workspace_id.lower().strip() == "cloud":
        git = engine.git_mgr
        is_repo = git.is_git_repo()
        return {
            "workspace_id": "cloud",
            "workspace_root": str(engine.workspace_root),
            "os": f"{platform.system()} {platform.release()}",
            "architecture": platform.machine(),
            "python_version": platform.python_version(),
            "git": {
                "branch": git.get_current_branch() if is_repo else None,
                "is_clean": not git.has_uncommitted_changes() if is_repo else True,
                "uncommitted_count": len(git.get_uncommitted_files()) if is_repo else 0,
            },
            "active_patches": len(engine._patches),
        }
    try:
        return await bridge.send_command(workspace_id, "status")
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/tree", dependencies=[Depends(require_owner_authentication)])
async def inspect_workspace_tree(
    workspace_id: str,
    payload: WorkspaceTreeRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Inspects directory structure on the connected workspace with secrets excluded."""
    if workspace_id.lower().strip() == "cloud":
        from friday_workspace_agent.config import WorkspaceConfig
        from friday_workspace_agent.handlers import WorkspaceHandler
        handler = WorkspaceHandler(WorkspaceConfig(workspace_root=engine.workspace_root))
        try:
            return handler.handle_list_files(payload.model_dump())
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    try:
        return await bridge.send_command(workspace_id, "list_files", payload.model_dump())
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/read", dependencies=[Depends(require_owner_authentication)])
async def read_workspace_file(
    workspace_id: str,
    payload: WorkspaceReadFileRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Reads a permitted text source file from the workspace with secrets redacted."""
    if workspace_id.lower().strip() == "cloud":
        from friday_workspace_agent.config import WorkspaceConfig
        from friday_workspace_agent.handlers import WorkspaceHandler
        handler = WorkspaceHandler(WorkspaceConfig(workspace_root=engine.workspace_root))
        try:
            return handler.handle_read_file(payload.model_dump())
        except FileNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    try:
        return await bridge.send_command(workspace_id, "read_file", payload.model_dump())
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/file-info", dependencies=[Depends(require_owner_authentication)])
async def get_workspace_file_info(
    workspace_id: str,
    payload: WorkspaceFileInfoRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Retrieves file metadata and SHA-256 hash from the remote workspace."""
    if workspace_id.lower().strip() == "cloud":
        from friday_workspace_agent.config import WorkspaceConfig
        from friday_workspace_agent.handlers import WorkspaceHandler
        handler = WorkspaceHandler(WorkspaceConfig(workspace_root=engine.workspace_root))
        try:
            return handler.handle_file_info(payload.model_dump())
        except FileNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    try:
        return await bridge.send_command(workspace_id, "file_info", payload.model_dump())
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/tests", dependencies=[Depends(require_owner_authentication)])
async def run_workspace_tests(
    workspace_id: str,
    payload: WorkspaceRunTestsRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> dict[str, Any]:
    """Runs an approved test suite on the workspace inside a sandboxed child process."""
    if workspace_id.lower().strip() == "cloud":
        return dev_engine._run_local_tests()

    requested_timeout = payload.timeout or 60.0
    agent_timeout = min(max(1.0, requested_timeout), 105.0)
    bridge_timeout = agent_timeout + 15.0

    cmd_payload = payload.model_dump()
    cmd_payload["timeout"] = agent_timeout

    try:
        return await bridge.send_command(workspace_id, "run_tests", cmd_payload, timeout=bridge_timeout)
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/patch/propose", dependencies=[Depends(require_owner_authentication)])
async def propose_workspace_patch(
    workspace_id: str,
    payload: PatchProposal,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Stages a patch proposal on the remote workspace and returns diff and validation."""
    if workspace_id.lower().strip() == "cloud":
        res = engine.propose_patch(payload, created_by="api_owner")
        return res.model_dump()
    try:
        return await bridge.send_command(workspace_id, "patch_propose", payload.model_dump(), timeout=60.0)
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/patch/approve", dependencies=[Depends(require_owner_authentication)])
async def approve_workspace_patch(
    workspace_id: str,
    payload: WorkspacePatchApproveRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Privileged endpoint to approve a staged patch on the remote workspace."""
    if not access_control.verify_master_passphrase(payload.master_passphrase):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Master Passphrase.")
    if workspace_id.lower().strip() == "cloud":
        res = engine.approve_patch(
            patch_id=payload.patch_id,
            master_passphrase=payload.master_passphrase,
            approver_id=payload.approver_id or "master",
            expected_content_hash=payload.expected_content_hash,
        )
        return res.model_dump()
    try:
        return await bridge.send_command(workspace_id, "patch_approve", payload.model_dump(), timeout=30.0)
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/patch/apply", dependencies=[Depends(require_owner_authentication)])
async def apply_workspace_patch(
    workspace_id: str,
    payload: WorkspacePatchApplyRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Privileged endpoint to apply an approved patch on the remote workspace."""
    if not access_control.verify_master_passphrase(payload.master_passphrase):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Master Passphrase.")
    if workspace_id.lower().strip() == "cloud":
        res = engine.apply_patch(payload.patch_id, master_passphrase=payload.master_passphrase)
        return res.model_dump()
    try:
        return await bridge.send_command(workspace_id, "patch_apply", payload.model_dump(), timeout=60.0)
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/workspaces/{workspace_id}/patch/rollback", dependencies=[Depends(require_owner_authentication)])
async def rollback_workspace_patch(
    workspace_id: str,
    payload: WorkspacePatchRollbackRequest,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
) -> dict[str, Any]:
    """Privileged endpoint to rollback an applied patch on the remote workspace."""
    if not access_control.verify_master_passphrase(payload.master_passphrase):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Master Passphrase.")
    if workspace_id.lower().strip() == "cloud":
        res = engine.rollback_patch(
            patch_id=payload.patch_id,
            master_passphrase=payload.master_passphrase,
            reason=payload.reason or "Owner requested rollback",
        )
        return res.model_dump()
    try:
        return await bridge.send_command(workspace_id, "patch_rollback", payload.model_dump(), timeout=60.0)
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceCommandTimeoutError as exc:
        raise HTTPException(status_code=status.HTTP_504_GATEWAY_TIMEOUT, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/workspaces/{workspace_id}/patches", dependencies=[Depends(require_owner_authentication)])
async def list_workspace_patches(
    workspace_id: str,
    status_filter: Optional[str] = Query(default=None, alias="status"),
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> list[dict[str, Any]]:
    """Lists pending or tracked patches on a target workspace (cloud or connected laptop agent)."""
    if workspace_id.lower().strip() == "cloud":
        patches = engine.list_patches(status=status_filter)
        return [p.model_dump() for p in patches]

    # Laptop workspace
    if not bridge.is_agent_online(workspace_id):
        # If agent is offline, check if we have any persisted jobs for this workspace
        persisted_patches: list[dict[str, Any]] = []
        for job in dev_engine.list_jobs(limit=100):
            if job.workspace_id == workspace_id and job.patch_id:
                if not status_filter or (job.status and job.status.lower() == status_filter.lower()):
                    persisted_patches.append({
                        "patch_id": job.patch_id,
                        "title": job.title or job.request_text,
                        "description": job.description,
                        "status": "AWAITING_APPROVAL" if job.status == "awaiting_approval" else job.status.upper(),
                        "created_at": job.created_at,
                        "updated_at": job.updated_at,
                        "content_hash": job.content_hash,
                        "validation": job.validation,
                        "files": [d.get("path") for d in job.diffs if isinstance(d, dict)] if job.diffs else [],
                    })
        if persisted_patches:
            return persisted_patches
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Target laptop workspace '{workspace_id}' is offline.",
        )

    try:
        res = await bridge.send_command(
            workspace_id,
            "list_patches",
            {"status": status_filter},
            timeout=15.0,
        )
        if isinstance(res, dict) and "patches" in res:
            return res["patches"]
        elif isinstance(res, list):
            return res
        return []
    except (WorkspaceCommandTimeoutError, WorkspaceBridgeError) as exc:
        _LOG.warning("Agent list_patches RPC failed on %s: %s", workspace_id, exc)
        # Fallback to persisted jobs
        persisted_patches = []
        for job in dev_engine.list_jobs(limit=100):
            if job.workspace_id == workspace_id and job.patch_id:
                if not status_filter or (job.status and job.status.lower() == status_filter.lower()):
                    persisted_patches.append({
                        "patch_id": job.patch_id,
                        "title": job.title or job.request_text,
                        "description": job.description,
                        "status": "AWAITING_APPROVAL" if job.status == "awaiting_approval" else job.status.upper(),
                        "created_at": job.created_at,
                        "updated_at": job.updated_at,
                        "content_hash": job.content_hash,
                        "validation": job.validation,
                        "files": [d.get("path") for d in job.diffs if isinstance(d, dict)] if job.diffs else [],
                    })
        if persisted_patches:
            return persisted_patches
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/workspaces/{workspace_id}/patches/{patch_id}", dependencies=[Depends(require_owner_authentication)])
async def get_workspace_patch(
    workspace_id: str,
    patch_id: str,
    bridge: WorkspaceBridgeManager = Depends(get_workspace_bridge_manager),
    engine: PatchEngine = Depends(get_patch_engine),
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> dict[str, Any]:
    """Retrieves metadata and validation for a specific patch on a target workspace."""
    if workspace_id.lower().strip() == "cloud":
        patch = engine.get_patch(patch_id)
        if not patch:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Patch '{patch_id}' not found.")
        return patch.model_dump()

    # Laptop workspace
    if not bridge.is_agent_online(workspace_id):
        # Check persisted jobs
        for job in dev_engine.list_jobs(limit=100):
            if job.workspace_id == workspace_id and job.patch_id == patch_id:
                return {
                    "patch_id": job.patch_id,
                    "title": job.title or job.request_text,
                    "description": job.description,
                    "status": "AWAITING_APPROVAL" if job.status == "awaiting_approval" else job.status.upper(),
                    "created_at": job.created_at,
                    "updated_at": job.updated_at,
                    "content_hash": job.content_hash,
                    "validation": job.validation,
                    "files": [d.get("path") for d in job.diffs if isinstance(d, dict)] if job.diffs else [],
                }
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Target laptop workspace '{workspace_id}' is offline.",
        )

    try:
        res = await bridge.send_command(
            workspace_id,
            "get_patch",
            {"patch_id": patch_id},
            timeout=15.0,
        )
        if isinstance(res, dict):
            return res
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Patch '{patch_id}' not found.")
    except WorkspaceBridgeError as exc:
        err_msg = str(exc)
        if "not found" in err_msg.lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=err_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err_msg)


# ---------------------------------------------------------------------------
# Local Patch Lifecycle Endpoints (Direct Cloud Staging)
# ---------------------------------------------------------------------------

@router.post("/patch/propose", response_model=PatchStatusResponse, dependencies=[Depends(require_owner_authentication)])
async def propose_patch(
    proposal: PatchProposal,
    engine: PatchEngine = Depends(get_patch_engine),
) -> PatchStatusResponse:
    """Stages a new patch proposal, creates staging copies, and computes initial validation."""
    try:
        return engine.propose_patch(proposal, created_by="master_api")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        _LOG.exception("Failed to stage patch proposal: %s", exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.get("/patch/{patch_id}", response_model=PatchStatusResponse, dependencies=[Depends(require_owner_authentication)])
async def get_patch_status(
    patch_id: str,
    engine: PatchEngine = Depends(get_patch_engine),
) -> PatchStatusResponse:
    """Retrieves full status and audit history of a patch."""
    patch = engine.get_patch(patch_id)
    if not patch:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Patch '{patch_id}' not found.")
    return patch


@router.get("/patch/{patch_id}/diff", response_model=list[PatchDiff], dependencies=[Depends(require_owner_authentication)])
async def get_patch_diff(
    patch_id: str,
    engine: PatchEngine = Depends(get_patch_engine),
) -> list[PatchDiff]:
    """Retrieves unified diffs and secret scan results for all files in a patch."""
    try:
        return engine.get_patch_diff(patch_id)
    except PatchEngineError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/patch/{patch_id}/validate", response_model=PatchValidationResult, dependencies=[Depends(require_owner_authentication)])
async def validate_patch(
    patch_id: str,
    engine: PatchEngine = Depends(get_patch_engine),
) -> PatchValidationResult:
    """Forces re-validation of a patch (AST syntax check, secret scan, category checks)."""
    try:
        return engine.validate_patch(patch_id)
    except PatchEngineError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/patch/{patch_id}/approve", response_model=PatchStatusResponse, dependencies=[Depends(require_owner_authentication)])
async def approve_patch(
    patch_id: str,
    payload: PatchApprovalRequest,
    engine: PatchEngine = Depends(get_patch_engine),
) -> PatchStatusResponse:
    """Privileged endpoint to approve a patch using the Master Passphrase."""
    try:
        return engine.approve_patch(
            patch_id=patch_id,
            master_passphrase=payload.master_passphrase,
            approver_id="master_api",
            expected_content_hash=payload.expected_content_hash,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    except InvalidPatchStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PatchEngineError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/patch/{patch_id}/apply", response_model=PatchStatusResponse, dependencies=[Depends(require_owner_authentication)])
async def apply_patch(
    patch_id: str,
    payload: PatchApplyRequest,
    engine: PatchEngine = Depends(get_patch_engine),
) -> PatchStatusResponse:
    """Privileged endpoint to apply an approved patch atomically to the repository."""
    try:
        return engine.apply_patch(
            patch_id=patch_id,
            master_passphrase=payload.master_passphrase,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    except ConcurrencyConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except CategoryViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except InvalidPatchStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PatchEngineError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/patch/{patch_id}/rollback", response_model=RollbackResult, dependencies=[Depends(require_owner_authentication)])
async def rollback_patch(
    patch_id: str,
    payload: PatchRollbackRequest,
    engine: PatchEngine = Depends(get_patch_engine),
) -> RollbackResult:
    """Privileged endpoint to restore repository files from a patch backup snapshot."""
    try:
        return engine.rollback_patch(
            patch_id=patch_id,
            master_passphrase=payload.master_passphrase,
            reason=payload.reason or "Owner requested rollback",
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    except InvalidPatchStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PatchEngineError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/checkpoints", response_model=list[Checkpoint], dependencies=[Depends(require_owner_authentication)])
async def list_checkpoints(engine: PatchEngine = Depends(get_patch_engine)) -> list[Checkpoint]:
    """Lists all available safety checkpoints and backup snapshots."""
    return engine.list_checkpoints()


# ---------------------------------------------------------------------------
# Development Engine Endpoints (Stage 3)
# ---------------------------------------------------------------------------

@router.post("/dev/request", response_model=DevJobResponse, dependencies=[Depends(require_owner_authentication)])
async def create_development_request(
    payload: DevRequestPayload,
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> DevJobResponse:
    """Creates a new AI development job and begins analysis and patch proposal generation."""
    try:
        job = dev_engine.create_job(
            request_text=payload.request_text,
            workspace_type=payload.workspace_type,
            workspace_id=payload.workspace_id,
        )
        # Asynchronously run the generation pipeline
        asyncio.create_task(dev_engine.run_job_pipeline(job.job_id))
        return DevJobResponse(**job.to_dict())
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        _LOG.exception("Failed to create development request: %s", exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.get("/dev/jobs", response_model=list[DevJobResponse], dependencies=[Depends(require_owner_authentication)])
async def list_development_jobs(
    limit: int = 50,
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> list[DevJobResponse]:
    """Lists recent self-coding development jobs and their status."""
    jobs = dev_engine.list_jobs(limit=limit)
    return [DevJobResponse(**j.to_dict()) for j in jobs]


@router.get("/dev/jobs/{job_id}", response_model=DevJobResponse, dependencies=[Depends(require_owner_authentication)])
async def get_development_job(
    job_id: str,
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> DevJobResponse:
    """Retrieves full details, diffs, and validation results for a development job."""
    job = dev_engine.get_job(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job not found: {job_id}")
    job = await dev_engine.reconcile_job(job)
    return DevJobResponse(**job.to_dict())


@router.post("/dev/jobs/{job_id}/apply", response_model=DevJobResponse, dependencies=[Depends(require_owner_authentication)])
async def apply_development_job(
    job_id: str,
    payload: DevApplyRequest,
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> DevJobResponse:
    """Privileged endpoint to apply an approved AI-generated patch and run automated tests."""
    try:
        job = await dev_engine.approve_and_apply_job(
            job_id=job_id,
            master_passphrase=payload.master_passphrase,
            approver_id="master_api",
            run_tests=payload.run_tests,
        )
        return DevJobResponse(**job.to_dict())
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        _LOG.exception("Failed to apply job %s: %s", job_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.post("/dev/jobs/{job_id}/rollback", response_model=DevJobResponse, dependencies=[Depends(require_owner_authentication)])
async def rollback_development_job(
    job_id: str,
    payload: DevRollbackRequest,
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> DevJobResponse:
    """Privileged endpoint to roll back an applied AI-generated patch."""
    try:
        job = await dev_engine.rollback_job(
            job_id=job_id,
            master_passphrase=payload.master_passphrase,
            reason=payload.reason or "Owner rollback",
        )
        return DevJobResponse(**job.to_dict())
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    except WorkspaceOfflineError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    except WorkspaceBridgeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        _LOG.exception("Failed to rollback job %s: %s", job_id, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.post("/dev/explain", dependencies=[Depends(require_owner_authentication)])
async def explain_code(
    payload: DevExplainRequest,
    dev_engine: DevelopmentEngine = Depends(get_development_engine),
) -> dict[str, str]:
    """Generates an architectural explanation of a workspace file or module."""
    try:
        # Resolve content through WorkspaceHandler to enforce root containment, Category C guards, size limit, and redaction
        if payload.workspace_type == "cloud":
            from friday_workspace_agent.config import WorkspaceConfig
            from friday_workspace_agent.handlers import WorkspaceHandler
            handler = WorkspaceHandler(WorkspaceConfig(workspace_root=dev_engine.workspace_root))
            try:
                res = handler.handle_read_file({"path": payload.path})
            except FileNotFoundError as exc:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
            except PermissionError as exc:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
            content = res.get("content", "")
        else:
            ws_id = payload.workspace_id or "laptop_primary"
            if not dev_engine.bridge_manager.is_agent_online(ws_id):
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Laptop workspace is offline.")
            res = await dev_engine.bridge_manager.send_command(ws_id, "read_file", {"path": payload.path})
            content = res.get("content", "")

        explanation = await asyncio.to_thread(
            dev_engine.code_generator.explain_code,
            payload.path,
            content,
            payload.query,
        )
        return {"path": payload.path, "explanation": explanation}
    except HTTPException:
        raise
    except Exception as exc:
        _LOG.exception("Code explanation failed for %s: %s", payload.path, exc)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))

