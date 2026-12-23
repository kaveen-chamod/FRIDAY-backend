"""
app/agent_ecosystem/router.py — Protected FastAPI router for F.R.I.D.A.Y. Universal AI Agent Ecosystem.

Authentication:
- Requires Bearer API token matching app.state.api_token / app.main._API_TOKEN / FRIDAY_API_TOKEN.
- Requires verified MASTER speaker token (X-Friday-Speaker-Token) for admin mutations.
- Requires Master Passphrase (X-Friday-Master-Passphrase or body field) for deployment,
  high-risk approvals, and encrypted credential registration/revocation.
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from app import access_control
from app.agent_ecosystem.factory import AgentFactoryError, UniversalAgentFactory
from app.agent_ecosystem.runtime import AgentRuntimeError, SharedAgentRuntime
from app.agent_ecosystem.templates import get_template, list_templates
from app.agent_ecosystem.vault import EncryptedCredentialVault
from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.agent_ecosystem.router")

router = APIRouter(prefix="/api/agents", tags=["Universal AI Agent Ecosystem"])

_store_override: PersistenceStore | None = None
_vault_override: EncryptedCredentialVault | None = None


def set_agent_ecosystem_overrides(
    store: PersistenceStore | None = None,
    vault: EncryptedCredentialVault | None = None,
) -> None:
    """Allow test suites to inject isolated PersistenceStore and EncryptedCredentialVault."""
    global _store_override, _vault_override
    _store_override = store
    _vault_override = vault


def _get_store() -> PersistenceStore:
    return _store_override or get_persistence_store()


def _get_vault() -> EncryptedCredentialVault:
    return _vault_override or EncryptedCredentialVault(store=_get_store())


def _get_factory() -> UniversalAgentFactory:
    return UniversalAgentFactory(store=_get_store())


def _get_runtime() -> SharedAgentRuntime:
    return SharedAgentRuntime(store=_get_store(), vault=_get_vault())


def _expected_api_token(request: Request) -> str:
    app_state = getattr(getattr(request, "app", None), "state", None)
    tok = getattr(app_state, "api_token", None) if app_state else None
    if tok:
        return str(tok).strip()
    try:
        from app import main as app_main
        main_tok = getattr(app_main, "_API_TOKEN", None)
        if main_tok:
            return str(main_tok).strip()
    except Exception:
        pass
    return os.environ.get("FRIDAY_API_TOKEN", "my-super-secret-friday-token-1234567890").strip()


def require_bearer_auth(request: Request) -> None:
    expected = _expected_api_token(request)
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        auth_header = auth_header[7:].strip()
    if not auth_header or not expected or not hmac.compare_digest(auth_header, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Valid API credentials are required.",
        )


def require_master_speaker(
    request: Request,
    x_friday_speaker_token: str | None = Header(default=None),
    _: None = Depends(require_bearer_auth),
) -> dict[str, Any]:
    if not x_friday_speaker_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verified MASTER speaker token is required.",
        )
    try:
        signer = access_control.load_speaker_signing_secret()
        claims = access_control.verify_speaker_token(x_friday_speaker_token, signer)
        if str(claims.get("role", "")).upper() != "MASTER":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only MASTER role can manage the AI Agent Ecosystem.",
            )
        return claims
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Invalid speaker verification: {exc}",
        ) from exc


def _verify_master_passphrase(passphrase: str | None) -> None:
    if not access_control.verify_master_passphrase(passphrase):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Valid Master Passphrase is required for this operation.",
        )


class CreateFromTemplateRequest(BaseModel):
    template_id: str
    name: str = ""
    tenant_id: str = "master_default"
    purpose: str = ""
    overrides: dict[str, Any] = Field(default_factory=dict)


class CreateFromPromptRequest(BaseModel):
    prompt: str
    name: str = ""
    tenant_id: str = "master_default"
    overrides: dict[str, Any] = Field(default_factory=dict)


class ApproveAgentRequest(BaseModel):
    expected_version: int | None = None
    tenant_id: str = "master_default"
    master_passphrase: str = ""


class LifecycleRequest(BaseModel):
    action: str  # pause | resume | disable | archive | duplicate | rollback | delete
    tenant_id: str = "master_default"
    new_name: str = ""
    target_version: int = 1
    master_passphrase: str = ""


class RunAgentRequest(BaseModel):
    use_provider: bool = False
    tenant_id: str = "master_default"
    task_prompt: str = ""
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    approval_id: str | None = None


class DelegateRequest(BaseModel):
    source_agent_id: str = "FRIDAY_MANAGER"
    target_agent_id: str
    tenant_id: str = "master_default"
    title: str
    payload: dict[str, Any] = Field(default_factory=dict)
    permission_scope: str = "READ_ONLY"
    deadline_at: str = ""


class AgentMemoryRequest(BaseModel):
    tenant_id: str = "master_default"
    mem_key: str
    mem_value: str
    category: str = "context"


class AgentKnowledgeRequest(BaseModel):
    tenant_id: str = "master_default"
    title: str
    content_excerpt: str
    source_type: str = "text"
    source_ref: str = ""


class RegisterCredentialRequest(BaseModel):
    tenant_id: str = "master_default"
    provider: str
    site_url: str = ""
    username: str
    secret_payload: dict[str, Any]
    auth_method: str = "password"
    mfa_required: bool = False
    allowed_ops: list[str] = Field(default_factory=list)
    restricted_ops: list[str] = Field(default_factory=list)
    master_passphrase: str = ""


class ResolveApprovalRequest(BaseModel):
    approved: bool = True
    master_passphrase: str = ""


@router.get("/templates")
def api_list_templates(category: str | None = None, _: None = Depends(require_bearer_auth)) -> dict[str, Any]:
    return {"templates": list_templates(category=category)}


@router.get("/monitoring/summary")
def api_monitoring_summary(
    tenant_id: str = "master_default",
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    return _get_runtime().get_monitoring_summary(tenant_id=tenant_id)


@router.get("")
def api_list_agents(
    tenant_id: str = "master_default",
    status_filter: str | None = None,
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    if not tenant_id.strip():
        raise HTTPException(400, "Tenant required.")
    agents = _get_store().list_agent_records(tenant_id=tenant_id, status=status_filter)
    return {"agents": agents}


@router.post("/from-template")
def api_create_from_template(
    payload: CreateFromTemplateRequest,
    claims: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    try:
        rec = _get_factory().create_from_template(
            template_id=payload.template_id,
            name=payload.name,
            tenant_id=payload.tenant_id,
            purpose=payload.purpose,
            overrides=payload.overrides,
            created_by=str(claims.get("profile_id") or "MASTER"),
        )
        return {"agent": rec}
    except AgentFactoryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/from-prompt")
def api_create_from_prompt(
    payload: CreateFromPromptRequest,
    claims: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    try:
        return _get_factory().create_from_prompt(
            prompt_text=payload.prompt,
            name=payload.name,
            tenant_id=payload.tenant_id,
            overrides=payload.overrides,
            created_by=str(claims.get("profile_id") or "MASTER"),
        )
    except AgentFactoryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


class TeamReport(BaseModel):
    tenant_id: str = "master_default"
    editor_id: str
    writer_id: str
    text: str = Field(min_length=1, max_length=3000)


class AgentScope(BaseModel):
    tenant_id: str = "master_default"
    version: int
    tools: list[str]
    skills: list[str]


@router.post("/team/report")
def api_team_report(payload: TeamReport, _: dict = Depends(require_master_speaker)):
    try:
        return _get_runtime().team_report(**payload.model_dump())
    except AgentRuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{agent_id}/scope")
def api_stage_scope(agent_id: str, payload: AgentScope, _: dict = Depends(require_master_speaker)):
    factory = _get_factory()
    rec = factory.store.get_agent_record(agent_id, tenant_id=payload.tenant_id)
    if not rec or rec["version"] != payload.version or rec["status"] == "ARCHIVED":
        raise HTTPException(409, "Refresh the selected agent.")
    tpl = get_template(rec["template_id"])
    if not tpl or not set(payload.tools).issubset(tpl["allowed_tools"]) or not set(payload.skills).issubset(tpl["allowed_skills"]):
        raise HTTPException(400, "Choose only template tools and skills.")
    try:
        return {"agent":factory.update_agent_config(agent_id, {
            "allowed_tools":payload.tools, "allowed_skills":list(dict.fromkeys(payload.skills))
        }, tenant_id=payload.tenant_id, notes="Owner scope review")}
    except AgentFactoryError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{agent_id}")
def api_get_agent(
    agent_id: str,
    tenant_id: str = "master_default",
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    store = _get_store()
    rec = store.get_agent_record(agent_id, tenant_id=tenant_id)
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found.")
    try:
        checks = {"valid":True, **_get_factory().check_configuration(rec)}
    except AgentFactoryError as exc:
        checks = {"valid":False, "reason":str(exc)}
    return {
        "agent": rec,
        "checks": checks,
        "runs": store.list_agent_runs(agent_id=agent_id, limit=25),
        "approvals": store.list_agent_approvals(agent_id=agent_id, status=None),
        "logs": store.list_agent_activity_logs(agent_id=agent_id, tenant_id=tenant_id, limit=30),
        "credentials": _get_vault().list_credentials(agent_id=agent_id, tenant_id=tenant_id),
    }


@router.post("/{agent_id}/approve")
def api_approve_agent(
    agent_id: str,
    payload: ApproveAgentRequest,
    x_friday_master_passphrase: str | None = Header(default=None),
    claims: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    _verify_master_passphrase(payload.master_passphrase or x_friday_master_passphrase)
    try:
        rec = _get_factory().approve_and_deploy(
            agent_id,
            tenant_id=payload.tenant_id,
            approved_by=str(claims.get("profile_id") or "MASTER"),
            expected_version=payload.expected_version,
        )
        return {"agent": rec}
    except AgentFactoryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{agent_id}/lifecycle")
def api_agent_lifecycle(
    agent_id: str,
    payload: LifecycleRequest,
    x_friday_master_passphrase: str | None = Header(default=None),
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    act = payload.action.strip().lower()
    if act in {"delete", "rollback", "archive"}:
        _verify_master_passphrase(payload.master_passphrase or x_friday_master_passphrase)
    factory = _get_factory()
    try:
        if act == "duplicate":
            return {"agent": factory.duplicate_agent(agent_id, new_name=payload.new_name, tenant_id=payload.tenant_id)}
        if act == "rollback":
            return {"agent": factory.rollback_version(agent_id, payload.target_version, tenant_id=payload.tenant_id)}
        if act == "delete":
            ok = _get_store().delete_agent_record(agent_id, tenant_id=payload.tenant_id)
            if not ok:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found.")
            return {"deleted": True, "agent_id": agent_id}
        return {"agent": factory.set_lifecycle_state(agent_id, act, tenant_id=payload.tenant_id)}
    except AgentFactoryError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{agent_id}/run")
def api_run_agent_task(
    agent_id: str,
    payload: RunAgentRequest,
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    try:
        return _get_runtime().run_task(
            agent_id=agent_id,
            tenant_id=payload.tenant_id,
            task_prompt=payload.task_prompt,
            use_provider=payload.use_provider,
            tool_name=payload.tool_name,
            tool_args=payload.tool_args,
            approval_id=payload.approval_id,
        )
    except AgentRuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post("/delegate")
def api_delegate_task(
    payload: DelegateRequest,
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    try:
        task = _get_runtime().delegate_task(
            source_agent_id=payload.source_agent_id,
            target_agent_id=payload.target_agent_id,
            tenant_id=payload.tenant_id,
            title=payload.title,
            payload=payload.payload,
            permission_scope=payload.permission_scope,
            deadline_at=payload.deadline_at,
        )
        return {"task": task}
    except AgentRuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get("/{agent_id}/memory")
def api_get_agent_memory(
    agent_id: str,
    tenant_id: str = "master_default",
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    store = _get_store()
    return {
        "memory": store.list_agent_memory(agent_id, tenant_id),
        "knowledge": store.list_agent_knowledge(agent_id, tenant_id),
    }


@router.post("/{agent_id}/memory")
def api_set_agent_memory(
    agent_id: str,
    payload: AgentMemoryRequest,
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    row = _get_store().set_agent_memory(agent_id, payload.tenant_id, payload.mem_key, payload.mem_value, payload.category)
    return {"memory_item": row}


@router.post("/{agent_id}/knowledge")
def api_add_agent_knowledge(
    agent_id: str,
    payload: AgentKnowledgeRequest,
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    row = _get_store().add_agent_knowledge(
        agent_id, payload.tenant_id, payload.title, payload.content_excerpt, payload.source_type, payload.source_ref
    )
    return {"knowledge_item": row}


@router.post("/{agent_id}/credentials")
def api_register_credential(
    agent_id: str,
    payload: RegisterCredentialRequest,
    x_friday_master_passphrase: str | None = Header(default=None),
    _: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    _verify_master_passphrase(payload.master_passphrase or x_friday_master_passphrase)
    ref = _get_vault().register_credential(
        agent_id=agent_id,
        tenant_id=payload.tenant_id,
        provider=payload.provider,
        site_url=payload.site_url,
        username=payload.username,
        secret_payload=payload.secret_payload,
        auth_method=payload.auth_method,
        mfa_required=payload.mfa_required,
        allowed_ops=payload.allowed_ops,
        restricted_ops=payload.restricted_ops,
    )
    return {"credential": ref}


@router.post("/approvals/{approval_id}/resolve")
def api_resolve_approval(
    approval_id: str,
    payload: ResolveApprovalRequest,
    x_friday_master_passphrase: str | None = Header(default=None),
    claims: dict[str, Any] = Depends(require_master_speaker),
) -> dict[str, Any]:
    _verify_master_passphrase(payload.master_passphrase or x_friday_master_passphrase)
    resolved = _get_store().resolve_agent_approval(
        approval_id,
        approved=payload.approved,
        resolved_by=str(claims.get("profile_id") or "MASTER"),
    )
    if not resolved:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pending approval not found.")
    return {"approval": resolved}
