"""
actions/agent_manager.py — F.R.I.D.A.Y. Central Manager Tool for the Universal AI Agent Ecosystem.

Allows the verified MASTER owner (via Telegram text/voice notes, Web, or verified Voice HUD) to:
- list_templates / create_from_template / create_from_prompt / approve_agent
- list_agents / inspect_agent / pause / resume / disable / archive / monitoring_summary
- register_credential (EncryptedCredentialVault + confirm_gate)
- browser_task (headless or Owner interactive MFA handoff using saved encrypted session & auto-login)
- run_task / delegate_task / list_approvals / resolve_approval / add_memory / add_knowledge
"""

from __future__ import annotations

import json
from typing import Any

from app import access_control
from app.agent_ecosystem.factory import UniversalAgentFactory
from app.agent_ecosystem.runtime import SharedAgentRuntime
from app.agent_ecosystem.templates import list_templates
from app.agent_ecosystem.vault import EncryptedCredentialVault
from core import confirm as confirm_gate


def _is_master() -> bool:
    if access_control.current_role() == "MASTER":
        return True
    return access_control.is_verified_telegram_owner()


def _execute_or_confirm(key: str, title: str, detail: str, run: Any) -> str:
    """
    When invoked from Master's verified Telegram Live Voice Call or when no UI confirm banner
    is attached (headless standalone mode), execute directly for verified Master ID.
    Otherwise route through confirm_gate.request for 1-tap HUD / Telegram /confirm approval.
    """
    tg = access_control.current_telegram_identity()
    is_tg_owner = access_control.is_verified_telegram_owner(tg)
    if is_tg_owner and isinstance(tg, dict) and tg.get("channel") == "telegram_voice":
        return str(run())
    if is_tg_owner and getattr(confirm_gate, "_show_cb", None) is None:
        return str(run())
    return confirm_gate.request(key=key, title=title, detail=detail, run=run)


def _split_csv(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [s.strip() for s in val.split(",") if s.strip()]
    return []


def agent_manager(
    parameters: dict[str, Any] | None = None,
    response: Any = None,
    player: Any = None,
    session_memory: Any = None,
    **kwargs: Any,
) -> str:
    """MASTER-only Central Manager action for creating, approving, running, and monitoring independent agents."""
    if not _is_master():
        return "[SECURITY ERROR] Only the verified MASTER owner can manage independent AI agents."

    p = parameters or {}
    action = str(p.get("action") or "list_agents").strip().lower()
    tenant_id = str(p.get("tenant_id") or "master_default").strip() or "master_default"
    factory = UniversalAgentFactory()
    vault = EncryptedCredentialVault(store=factory.store)
    runtime = SharedAgentRuntime(store=factory.store, vault=vault)

    if action == "list_templates":
        tpls = list_templates(category=p.get("category"))
        return "Available Agent Templates:\n" + "\n".join(
            f"- {t['template_id']} [{t['category']}]: {t['description']}" for t in tpls
        )

    if action == "create_from_template":
        tpl_id = str(p.get("template_id") or "").strip()
        if not tpl_id:
            return "Please provide template_id."
        rec = factory.create_from_template(
            template_id=tpl_id,
            name=str(p.get("name") or "").strip(),
            tenant_id=tenant_id,
            purpose=str(p.get("purpose") or p.get("prompt") or "").strip(),
        )
        return (
            f"Created agent '{rec['name']}' (ID: {rec['agent_id']}, status={rec['status']}). "
            f"Use approve_agent with agent_id='{rec['agent_id']}' to activate."
        )

    if action == "create_from_prompt":
        prompt_txt = str(p.get("prompt") or p.get("purpose") or "").strip()
        res = factory.create_from_prompt(
            prompt_text=prompt_txt,
            name=str(p.get("name") or "").strip(),
            tenant_id=tenant_id,
        )
        if res.get("status") == "NEEDS_CLARIFICATION":
            return "Clarification needed:\n" + "\n".join(f"- {q}" for q in res.get("questions", []))
        ag = res["agent"]
        msg = f"Designed & staged agent '{ag['name']}' (ID: {ag['agent_id']}, template={ag['template_id']}, status={ag['status']})."
        if res.get("follow_up_questions"):
            msg += "\nOptional details: " + "; ".join(res["follow_up_questions"])
        return msg

    if action == "approve_agent":
        agent_id = str(p.get("agent_id") or "").strip()
        if not agent_id:
            return "Please provide agent_id."

        reviewed = factory.store.get_agent_record(agent_id, tenant_id)
        if not reviewed:
            return "No matching agent."
        def _do_approve() -> str:
            deployed = factory.approve_and_deploy(agent_id, tenant_id=tenant_id, approved_by="MASTER",
                                                   expected_version=reviewed["version"])
            return f"Agent '{deployed['name']}' ({deployed['agent_id']}) is now ACTIVE."

        return _execute_or_confirm(
            key=f"sec-agent_deploy_{agent_id}",
            title=f"Deploy AI Agent {agent_id}",
            detail=f"Activate isolated agent {agent_id} in tenant '{tenant_id}'?",
            run=_do_approve,
        )

    if action == "list_agents":
        agents = factory.store.list_agent_records(tenant_id=tenant_id, status=p.get("status"))
        if not agents:
            return "No independent AI agents registered yet."
        return "Registered AI Agents:\n" + "\n".join(
            f"- {a['agent_id']} | {a['name']} [{a['category']}] — {a['status']} (v{a['version']})"
            for a in agents
        )

    if action == "inspect_agent":
        agent_id = str(p.get("agent_id") or "").strip()
        rec = factory.store.get_agent_record(agent_id, tenant_id=tenant_id) if agent_id else None
        if not rec:
            return f"Agent '{agent_id}' not found."
        creds = vault.list_credentials(agent_id, tenant_id)
        approvals = factory.store.list_agent_approvals(agent_id=agent_id, status="PENDING")
        runs = factory.store.list_agent_runs(agent_id=agent_id, limit=5)
        cfg = rec.get("config") or {}
        return json.dumps(
            {
                "agent_id": rec["agent_id"],
                "name": rec["name"],
                "status": rec["status"],
                "version": rec["version"],
                "allowed_tools": cfg.get("allowed_tools", []),
                "restricted_actions": cfg.get("restricted_actions", []),
                "credentials": [
                    {
                        "cred_id": c["cred_id"],
                        "provider": c["provider"],
                        "site_url": c["site_url"],
                        "username": c["username"],
                        "status": c["status"],
                    }
                    for c in creds
                ],
                "pending_approvals": len(approvals),
                "recent_runs": len(runs),
            },
            ensure_ascii=False,
            indent=2,
        )

    if action in {"pause", "resume", "disable", "archive"}:
        agent_id = str(p.get("agent_id") or "").strip()
        if not agent_id:
            return "Please provide agent_id."
        updated = factory.set_lifecycle_state(agent_id, action, tenant_id=tenant_id)
        return f"Agent '{updated['name']}' ({updated['agent_id']}) is now {updated['status']}."

    if action == "register_credential":
        agent_id = str(p.get("agent_id") or "").strip()
        provider = str(p.get("provider") or "").strip()
        site_url = str(p.get("site_url") or "").strip()
        username = str(p.get("username") or "").strip()
        password = str(p.get("password") or "").strip()
        secret_payload = p.get("secret_payload") if isinstance(p.get("secret_payload"), dict) else ({"password": password} if password else {})
        if not agent_id or not provider or not username or not secret_payload:
            return "Please provide agent_id, provider, username, and password/secret_payload."

        def _do_register() -> str:
            ref = vault.register_credential(
                agent_id=agent_id,
                tenant_id=tenant_id,
                provider=provider,
                site_url=site_url,
                username=username,
                secret_payload=secret_payload,
                mfa_required=bool(p.get("mfa_required", False)),
                allowed_ops=_split_csv(p.get("allowed_ops")),
                restricted_ops=_split_csv(p.get("restricted_ops")),
            )
            return (
                f"Encrypted credential '{ref['cred_id']}' saved for agent '{agent_id}' ({provider}). "
                f"Tip: delete any plaintext message from your chat history if sent via messaging."
            )

        return _execute_or_confirm(
            key=f"sec-agent_cred_{agent_id}_{provider}",
            title=f"Bind Encrypted Credential to {agent_id}",
            detail=f"Encrypt & bind {provider} ({site_url or 'no URL'}) credential for user '{username}'?",
            run=_do_register,
        )

    if action in {"browser_task", "browser_login"}:
        agent_id = str(p.get("agent_id") or "").strip()
        cred_id = str(p.get("cred_id") or "").strip()
        target_url = str(p.get("target_url") or p.get("site_url") or "").strip()
        operation = str(p.get("operation") or "read_page").strip()
        headless = bool(p.get("headless", True))
        mfa_wait = int(p.get("mfa_wait_seconds") or 0)
        if not cred_id and agent_id:
            creds = [c for c in vault.list_credentials(agent_id, tenant_id) if c["status"] == "ACTIVE"]
            if len(creds) == 1:
                cred_id = creds[0]["cred_id"]
                if not target_url:
                    target_url = creds[0].get("site_url") or ""
        if not agent_id or not cred_id or not target_url:
            return "Please provide agent_id, cred_id, and target_url."
        res = runtime.execute_browser_task(
            agent_id=agent_id,
            tenant_id=tenant_id,
            cred_id=cred_id,
            target_url=target_url,
            operation=operation,
            headless=headless,
            auto_login=True,
            mfa_wait_seconds=mfa_wait,
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if action == "run_task":
        agent_id = str(p.get("agent_id") or "").strip()
        task_prompt = str(p.get("prompt") or p.get("task_prompt") or "").strip()
        if not agent_id:
            return "Please provide agent_id."
        res = runtime.run_task(
            agent_id=agent_id,
            tenant_id=tenant_id,
            task_prompt=task_prompt,
            tool_name=p.get("tool_name"),
            tool_args=p.get("tool_args") if isinstance(p.get("tool_args"), dict) else None,
            approval_id=p.get("approval_id"),
        )
        return json.dumps(res, ensure_ascii=False, indent=2)

    if action == "delegate_task":
        target_id = str(p.get("agent_id") or p.get("target_agent_id") or "").strip()
        title = str(p.get("prompt") or p.get("title") or "").strip()
        if not target_id or not title:
            return "Please provide agent_id (target) and prompt/title."
        task = runtime.delegate_task(
            source_agent_id=str(p.get("source_agent_id") or "FRIDAY_MANAGER").strip(),
            target_agent_id=target_id,
            tenant_id=tenant_id,
            title=title,
            payload=p.get("payload") if isinstance(p.get("payload"), dict) else {},
            permission_scope=str(p.get("permission_scope") or "READ_ONLY"),
        )
        return json.dumps(task, ensure_ascii=False, indent=2)

    if action == "list_approvals":
        pending = factory.store.list_agent_approvals(
            agent_id=p.get("agent_id"),
            status=str(p.get("status") or "PENDING"),
        )
        if not pending:
            return "No pending agent action approvals."
        return json.dumps(pending, ensure_ascii=False, indent=2)

    if action == "resolve_approval":
        approval_id = str(p.get("approval_id") or "").strip()
        if not approval_id:
            return "Please provide approval_id."
        approved = bool(p.get("approved", True))

        def _do_resolve() -> str:
            resolved = factory.store.resolve_agent_approval(approval_id, approved=approved, resolved_by="MASTER")
            if not resolved:
                return f"Pending approval '{approval_id}' not found."
            return f"Approval '{approval_id}' marked as {resolved['status']}."

        return _execute_or_confirm(
            key=f"sec-agent_apr_{approval_id}",
            title=f"{'Approve' if approved else 'Reject'} Agent Action {approval_id}",
            detail=f"Set approval '{approval_id}' to {'APPROVED' if approved else 'REJECTED'}?",
            run=_do_resolve,
        )

    if action == "add_memory":
        agent_id = str(p.get("agent_id") or "").strip()
        mem_key = str(p.get("mem_key") or "").strip()
        mem_val = str(p.get("mem_value") or p.get("prompt") or "").strip()
        if not agent_id or not mem_key or not mem_val:
            return "Please provide agent_id, mem_key, and mem_value."
        row = factory.store.set_agent_memory(agent_id, tenant_id, mem_key, mem_val)
        return f"Saved isolated memory '{row['mem_key']}' for agent '{agent_id}'."

    if action == "add_knowledge":
        agent_id = str(p.get("agent_id") or "").strip()
        title = str(p.get("title") or "Owner Note").strip()
        text = str(p.get("content") or p.get("prompt") or "").strip()
        if not agent_id or not text:
            return "Please provide agent_id and content."
        row = factory.store.add_agent_knowledge(agent_id, tenant_id, title, text)
        return f"Added scoped knowledge '{row['title']}' ({row['knowledge_id']}) to agent '{agent_id}'."

    if action == "team_report":
        return json.dumps(runtime.team_report(tenant_id, str(p.get("source_agent_id") or ""),
            str(p.get("target_agent_id") or ""), str(p.get("content") or "")), ensure_ascii=False)

    if action == "monitoring_summary":
        return json.dumps(runtime.get_monitoring_summary(tenant_id=tenant_id), ensure_ascii=False, indent=2)

    return f"Unknown agent_manager action '{action}'."


TOOL = {
    "name": "agent_manager",
    "description": (
        "MASTER Central Manager for the Universal AI Agent Ecosystem (works via Telegram, Voice HUD, and Web): "
        "list templates, create/approve/pause/resume independent AI agents, encrypt & bind website credentials, "
        "run headless Playwright vault logins (saving encrypted session cookies across restarts and handing off MFA/CAPTCHA to Owner), "
        "manage isolated memory/knowledge, resolve high-risk approvals, delegate tasks, and monitor fleet health."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "list_templates | create_from_template | create_from_prompt | approve_agent | "
                    "list_agents | inspect_agent | pause | resume | disable | archive | "
                    "register_credential | browser_task | browser_login | run_task | delegate_task | "
                    "list_approvals | resolve_approval | add_memory | add_knowledge | monitoring_summary | team_report (deduplicate and number supplied content with source_agent_id and target_agent_id)"
                ),
            },
            "template_id": {"type": "STRING", "description": "Template ID for create_from_template."},
            "name": {"type": "STRING", "description": "Display name for the new agent."},
            "prompt": {"type": "STRING", "description": "Natural language description, task prompt, or instruction."},
            "agent_id": {"type": "STRING", "description": "Target agent ID."},
            "source_agent_id": {"type": "STRING", "description": "Document processor ID for team_report."},
            "target_agent_id": {"type": "STRING", "description": "Reporting agent ID for team_report."},
            "cred_id": {"type": "STRING", "description": "Encrypted credential ID from vault."},
            "provider": {"type": "STRING", "description": "Provider/site name for register_credential (e.g. 'university_lms')."},
            "site_url": {"type": "STRING", "description": "Authorized website URL."},
            "target_url": {"type": "STRING", "description": "Target webpage URL for browser_task."},
            "operation": {"type": "STRING", "description": "Allowed operation name for browser_task."},
            "username": {"type": "STRING", "description": "Account username/email for register_credential."},
            "password": {"type": "STRING", "description": "Account secret/password to encrypt immediately in vault."},
            "allowed_ops": {"type": "STRING", "description": "Comma-separated allowed browser operations."},
            "restricted_ops": {"type": "STRING", "description": "Comma-separated forbidden browser operations."},
            "headless": {"type": "BOOLEAN", "description": "Run Playwright invisibly in background (default true). Set false only for Owner MFA/CAPTCHA handoff."},
            "mfa_wait_seconds": {"type": "INTEGER", "description": "Seconds to wait for Owner to finish MFA/CAPTCHA when headless=false."},
            "category": {"type": "STRING", "description": "Optional template category filter."},
            "tool_name": {"type": "STRING", "description": "Optional allowed tool name to execute in run_task."},
            "approval_id": {"type": "STRING", "description": "Approval ID for HIGH-risk execution or resolve_approval."},
            "approved": {"type": "BOOLEAN", "description": "Approve (true) or reject (false) in resolve_approval."},
            "mem_key": {"type": "STRING", "description": "Memory key for add_memory."},
            "mem_value": {"type": "STRING", "description": "Memory value for add_memory."},
            "title": {"type": "STRING", "description": "Title for add_knowledge or delegate_task."},
            "content": {"type": "STRING", "description": "Knowledge content for add_knowledge."},
        },
        "required": ["action"],
    },
    "handler": agent_manager,
}
