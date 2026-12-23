"""FastAPI router for F.R.I.D.A.Y. Network Security Lab.

Provides authenticated endpoints for:
- Agent registration with Master Passphrase validation
- Agent heartbeat and state synchronization
- Task queue polling and lifecycle management
- Structured result submission and evidence persistence
- Discovered device inventory and vulnerability queries
- Defensive audit report generation

STRICT DEFENSIVE BOUNDARY:
All endpoints are disabled by default (FRIDAY_NETWORK_LAB_ENABLED=false).
Strict authentication and scope isolation enforced on all operations.
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel

from app import access_control
from app.network_lab.agent_registry import AgentRecord, AgentRegistry
from app.network_lab.report_generator import ReportGenerator
from app.network_lab.result_analyzer import ResultAnalyzer, ResultValidationError
from app.network_lab.schemas import (
    AgentHeartbeatRequest,
    AgentHeartbeatResponse,
    AgentRegistrationRequest,
    AgentRegistrationResponse,
    AgentStatusResponse,
    DeviceProfileResponse,
    FindingSchema,
    TaskCreateRequest,
    TaskResponse,
    TaskResultSubmissionRequest,
    TaskStatus,
)
from app.network_lab.scope_validator import ScopeValidationError, validate_scope_targets
from app.network_lab.task_manager import TaskManager, TaskNotFoundError, TaskStateError
from app.network_lab.vulnerability_intelligence import VulnerabilityIntelligence

_LOG = logging.getLogger("friday.network_lab.router")

router = APIRouter(prefix="/api/network-lab", tags=["Network Security Lab"])

# Singleton / default instances (can be overridden in tests via set_dependencies)
_agent_registry: AgentRegistry | None = None
_task_manager: TaskManager | None = None
_result_analyzer: ResultAnalyzer | None = None


def get_agent_registry() -> AgentRegistry:
    global _agent_registry
    if _agent_registry is None:
        _agent_registry = AgentRegistry()
    return _agent_registry


def get_task_manager() -> TaskManager:
    global _task_manager
    if _task_manager is None:
        _task_manager = TaskManager()
    return _task_manager


def get_result_analyzer() -> ResultAnalyzer:
    global _result_analyzer
    if _result_analyzer is None:
        _result_analyzer = ResultAnalyzer()
    return _result_analyzer


def set_network_lab_components(
    registry: AgentRegistry | None = None,
    task_mgr: TaskManager | None = None,
    analyzer: ResultAnalyzer | None = None,
) -> None:
    """Allow test harnesses to inject isolated or in-memory components."""
    global _agent_registry, _task_manager, _result_analyzer
    _agent_registry = registry
    _task_manager = task_mgr
    _result_analyzer = analyzer


def require_lab_enabled() -> None:
    """Check feature flag; fail safely if disabled."""
    if os.environ.get("FRIDAY_NETWORK_LAB_ENABLED", "false").lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Network Security Lab is disabled. Set FRIDAY_NETWORK_LAB_ENABLED=true to enable.",
        )


def require_owner_token(request: Request) -> None:
    """Validate owner API token and check sanctuary lockdown."""
    require_lab_enabled()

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
            detail="Valid API credentials are required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check Sanctuary Lockdown state
    succession = getattr(app_state, "succession", None)
    if succession is not None and getattr(succession, "is_locked_down", lambda: False)():
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="F.R.I.D.A.Y. is in SANCTUARY_LOCKDOWN.",
        )


def get_authenticated_agent(
    request: Request,
    x_agent_secret: str | None = Header(default=None, alias="X-Agent-Secret"),
    registry: AgentRegistry = Depends(get_agent_registry),
) -> AgentRecord:
    """Authenticate agent via X-Agent-Secret or Authorization Bearer token."""
    require_lab_enabled()

    secret = x_agent_secret
    if not secret:
        auth_header = (request.headers.get("authorization") or "").strip()
        if auth_header.lower().startswith("bearer "):
            secret = auth_header[7:].strip()

    if not secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Agent authentication credentials required (X-Agent-Secret or Bearer).",
        )

    agent = registry.verify_agent_secret(secret)
    if not agent:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked agent credentials.",
        )
    return agent


# ---------------------------------------------------------------------------
# Agent Endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/agents/register",
    response_model=AgentRegistrationResponse,
    summary="Register a new Network Security Lab agent",
)
def register_agent(
    payload: AgentRegistrationRequest,
    _auth: None = Depends(require_owner_token),
    registry: AgentRegistry = Depends(get_agent_registry),
) -> AgentRegistrationResponse:
    """Register a new lab agent. Requires Owner API token + Master Passphrase."""
    try:
        access_control.require_master_passphrase(payload.master_passphrase)
    except Exception as exc:
        _LOG.warning("Agent registration rejected: invalid Master Passphrase (%s).", exc)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Master Passphrase or authorization denied.",
        ) from exc

    agent_id, raw_secret = registry.register_agent(payload.name)
    agent = registry.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=500, detail="Failed to initialize agent record.")

    return AgentRegistrationResponse(
        agent_id=agent_id,
        name=agent.name,
        agent_secret=raw_secret,
        created_at=agent.created_at,
    )


@router.post(
    "/agents/heartbeat",
    response_model=AgentHeartbeatResponse,
    summary="Record agent heartbeat telemetry",
)
def agent_heartbeat(
    payload: AgentHeartbeatRequest,
    agent: AgentRecord = Depends(get_authenticated_agent),
    registry: AgentRegistry = Depends(get_agent_registry),
    task_mgr: TaskManager = Depends(get_task_manager),
) -> AgentHeartbeatResponse:
    """Receive periodic agent health and status telemetry."""
    registry.record_heartbeat(
        agent_id=agent.agent_id,
        ip_address=payload.ip_address,
        battery_pct=payload.battery_pct,
        wifi_ssid=payload.wifi_ssid,
        status=payload.status,
    )

    # Check whether any tasks are currently queued for this agent or general pool
    queued_tasks = task_mgr.list_tasks(status=TaskStatus.QUEUED)
    has_tasks = any(
        t.agent_id is None or t.agent_id == agent.agent_id for t in queued_tasks
    )

    from datetime import datetime, timezone

    return AgentHeartbeatResponse(
        acknowledged=True,
        server_time=datetime.now(timezone.utc).isoformat(),
        has_pending_tasks=has_tasks,
    )


@router.get(
    "/agents/status",
    response_model=list[AgentStatusResponse],
    summary="List registered agents and operational status",
)
def list_agents_status(
    _auth: None = Depends(require_owner_token),
    registry: AgentRegistry = Depends(get_agent_registry),
    task_mgr: TaskManager = Depends(get_task_manager),
) -> list[AgentStatusResponse]:
    """Retrieve operational status and telemetry for all registered agents."""
    agents = registry.list_agents()
    results: list[AgentStatusResponse] = []
    for ag in agents:
        assigned_tasks = task_mgr.list_tasks(agent_id=ag.agent_id)
        results.append(
            AgentStatusResponse(
                agent_id=ag.agent_id,
                name=ag.name,
                status=ag.status,
                created_at=ag.created_at,
                last_heartbeat=ag.last_heartbeat,
                ip_address=ag.ip_address,
                battery_pct=ag.battery_pct,
                wifi_ssid=ag.wifi_ssid,
                assigned_tasks_count=len(assigned_tasks),
            )
        )
    return results


# ---------------------------------------------------------------------------
# Task Management & Execution Endpoints
# ---------------------------------------------------------------------------

@router.get(
    "/agents/tasks",
    response_model=TaskResponse | None,
    summary="Poll next assigned or unassigned task for agent",
)
def poll_agent_tasks(
    agent: AgentRecord = Depends(get_authenticated_agent),
    task_mgr: TaskManager = Depends(get_task_manager),
) -> TaskResponse | None:
    """Agent poll loop: atomically claims the next pending task for this agent."""
    return task_mgr.poll_next_task(agent.agent_id)


@router.post(
    "/agents/tasks/{task_id}/results",
    summary="Submit structured task execution results and findings",
)
def submit_task_results(
    task_id: str,
    payload: TaskResultSubmissionRequest,
    agent: AgentRecord = Depends(get_authenticated_agent),
    task_mgr: TaskManager = Depends(get_task_manager),
    analyzer: ResultAnalyzer = Depends(get_result_analyzer),
) -> dict[str, Any]:
    """Agent submits completed or failed task findings."""
    task = task_mgr.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")

    # Isolation check: verify task was assigned to THIS agent
    if task.agent_id != agent.agent_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent is not authorized to submit results for this task.",
        )

    # State check: prevent re-submission for finished tasks
    if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.EXPIRED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task '{task_id}' is already finalized in state {task.status.value}.",
        )

    # Enrich findings with defensive educational intelligence
    enriched_findings: list[FindingSchema] = []
    for f in payload.findings:
        enriched_findings.append(VulnerabilityIntelligence.enrich_finding(f))
    payload.findings = enriched_findings

    # Validate and record results
    try:
        recorded_count = analyzer.validate_and_record_results(
            task_id=task_id,
            agent_id=agent.agent_id,
            submission=payload,
            target_scope=task.target_scope,
        )
    except (ResultValidationError, ScopeValidationError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # Transition task state
    try:
        task_mgr.complete_task(
            task_id=task_id,
            agent_id=agent.agent_id,
            status=payload.status,
            error_message=payload.error_message,
        )
    except (TaskNotFoundError, TaskStateError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return {
        "success": True,
        "task_id": task_id,
        "status": payload.status.value,
        "findings_recorded": recorded_count,
        "devices_discovered": len(payload.devices_discovered),
    }


@router.post(
    "/tasks",
    response_model=TaskResponse,
    summary="Create a new network assessment task",
)
def create_task(
    payload: TaskCreateRequest,
    _auth: None = Depends(require_owner_token),
    task_mgr: TaskManager = Depends(get_task_manager),
    registry: AgentRegistry = Depends(get_agent_registry),
) -> TaskResponse:
    """Create a new discovery or service inspection task with verified target scope."""
    # Scope validation
    try:
        validate_scope_targets(
            ips=payload.target_scope.ips,
            cidrs=payload.target_scope.cidrs,
            ports=payload.target_scope.ports,
            max_targets=payload.target_scope.max_targets,
        )
    except ScopeValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # If assigned to specific agent, ensure agent exists and is active
    if payload.assigned_agent_id:
        ag = registry.get_agent(payload.assigned_agent_id)
        if not ag or ag.status == "REVOKED":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Target agent '{payload.assigned_agent_id}' does not exist or is revoked.",
            )

    return task_mgr.create_task(
        task_type=payload.task_type,
        target_scope=payload.target_scope,
        description=payload.description,
        ttl_seconds=payload.ttl_seconds,
        assigned_agent_id=payload.assigned_agent_id,
    )


@router.get(
    "/tasks",
    response_model=list[TaskResponse],
    summary="List network assessment tasks",
)
def list_tasks_endpoint(
    status_filter: TaskStatus | None = Query(default=None, alias="status"),
    agent_id: str | None = Query(default=None),
    _auth: None = Depends(require_owner_token),
    task_mgr: TaskManager = Depends(get_task_manager),
) -> list[TaskResponse]:
    """List persisted network security lab tasks with optional status or agent filter."""
    return task_mgr.list_tasks(status=status_filter, agent_id=agent_id)


@router.get(
    "/tasks/{task_id}",
    response_model=TaskResponse,
    summary="Get status and details of a specific task",
)
def get_task(
    task_id: str,
    _auth: None = Depends(require_owner_token),
    task_mgr: TaskManager = Depends(get_task_manager),
) -> TaskResponse:
    """Retrieve task metadata and progress."""
    task = task_mgr.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
    return task


@router.post(
    "/tasks/{task_id}/cancel",
    response_model=TaskResponse,
    summary="Cancel a queued or running task",
)
def cancel_task(
    task_id: str,
    _auth: None = Depends(require_owner_token),
    task_mgr: TaskManager = Depends(get_task_manager),
) -> TaskResponse:
    """Cancel a queued or active task."""
    try:
        return task_mgr.cancel_task(task_id)
    except TaskNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except TaskStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Telemetry, Assets & Reporting Endpoints
# ---------------------------------------------------------------------------

@router.get(
    "/devices",
    response_model=list[DeviceProfileResponse],
    summary="List discovered devices and port profiles",
)
def list_devices(
    _auth: None = Depends(require_owner_token),
    analyzer: ResultAnalyzer = Depends(get_result_analyzer),
) -> list[DeviceProfileResponse]:
    """Retrieve all discovered devices and open ports."""
    return analyzer.get_device_profiles()


@router.get(
    "/vulnerabilities",
    response_model=list[FindingSchema],
    summary="List security findings and exposures",
)
def list_vulnerabilities(
    device_ip: str | None = Query(default=None),
    task_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    _auth: None = Depends(require_owner_token),
    analyzer: ResultAnalyzer = Depends(get_result_analyzer),
) -> list[FindingSchema]:
    """List persisted security findings with optional filters."""
    return analyzer.list_findings(device_ip=device_ip, task_id=task_id, limit=limit)


@router.get(
    "/reports",
    summary="Generate assessment report in Markdown or JSON format",
)
def generate_report(
    format: str = Query(default="markdown", pattern=r"^(markdown|json)$"),
    _auth: None = Depends(require_owner_token),
    analyzer: ResultAnalyzer = Depends(get_result_analyzer),
) -> Any:
    """Generate comprehensive defensive assessment report."""
    devices = analyzer.get_device_profiles()
    findings = analyzer.list_findings(limit=200)

    if format == "json":
        return ReportGenerator.generate_json_report(devices, findings)

    md_content = ReportGenerator.generate_markdown_report(devices, findings)
    return Response(content=md_content, media_type="text/markdown")

