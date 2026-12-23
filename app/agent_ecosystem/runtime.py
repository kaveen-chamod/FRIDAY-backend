"""
app/agent_ecosystem/runtime.py — Shared Isolated AgentRuntime, Skills/Risk Gate & Multi-Agent Delegation (Stages 4, 5, 6, 9, 10).

Guarantees:
- Only ACTIVE agents can execute tasks.
- Strict per-agent & per-tenant isolation (memory, knowledge, credentials, tools).
- Risk-tiered approval gates (LOW / MEDIUM / HIGH): HIGH-risk actions never execute without
  an explicit MASTER approval record in agent_approvals.
- Authorized browser automation wraps untrusted web content via core/injection_guard and
  triggers Owner MFA/OTP/CAPTCHA handoff instead of ever attempting bypass.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from app.agent_ecosystem.browser_adapter import run_playwright_vault_task
from app.agent_ecosystem.vault import EncryptedCredentialVault
from core import injection_guard
from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.agent_ecosystem.runtime")

_HIGH_RISK_TOOL_ACTIONS = {
    ("email_gmail", "send"),
    ("calendar_google", "create"),
    ("instagram_account", "post"),
    ("instagram_account", "comment"),
    ("instagram_account", "dm"),
    ("browser_control", "submit_payment"),
    ("browser_control", "delete_record"),
}
_HIGH_RISK_KEYWORDS = (
    "publish", "send_email", "delete", "purchase", "payment", "transfer", "deploy", "change_password",
)
_MEDIUM_RISK_KEYWORDS = ("create", "update", "schedule", "fill_form", "upload", "edit")

_MFA_CAPTCHA_SIGNALS = re.compile(
    r"(captcha|recaptcha|hcaptcha|turnstile|verify\s+you\s+are\s+human|two[- ]factor|2fa|otp|verification\s+code)",
    re.IGNORECASE,
)


def classify_action_risk(tool_name: str, tool_args: dict[str, Any] | None = None) -> str:
    """Classify an isolated agent tool invocation into LOW, MEDIUM, or HIGH risk."""
    t = str(tool_name or "").strip().lower()
    args = tool_args or {}
    act = str(args.get("action") or args.get("operation") or "").strip().lower()
    if (t, act) in _HIGH_RISK_TOOL_ACTIONS:
        return "HIGH"
    combined = f"{t}:{act}"
    if any(k in combined for k in _HIGH_RISK_KEYWORDS):
        return "HIGH"
    if any(k in combined for k in _MEDIUM_RISK_KEYWORDS):
        return "MEDIUM"
    return "LOW"


class AgentRuntimeError(PermissionError):
    """Raised on tenant/agent isolation violation, unauthorized tool use, or inactive agent."""


class SharedAgentRuntime:
    """Shared execution runtime enforcing strict per-agent isolation and risk-tiered approvals."""

    def __init__(
        self,
        store: PersistenceStore | None = None,
        vault: EncryptedCredentialVault | None = None,
        tool_executor: Callable[[str, dict[str, Any]], str] | None = None,
        llm_responder: Callable[[str, str], str] | None = None,
    ) -> None:
        self._store_override = store
        self._vault_override = vault
        self._tool_executor = tool_executor
        self._llm_responder = llm_responder

    @property
    def store(self) -> PersistenceStore:
        return self._store_override or get_persistence_store()

    @property
    def vault(self) -> EncryptedCredentialVault:
        if self._vault_override is None:
            self._vault_override = EncryptedCredentialVault(store=self.store)
        return self._vault_override

    def _require_active_agent(self, agent_id: str, tenant_id: str) -> dict[str, Any]:
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        if not rec:
            raise AgentRuntimeError(f"Agent '{agent_id}' not found in tenant '{tenant_id}'.")
        if rec["status"] != "ACTIVE":
            raise AgentRuntimeError(f"Agent '{agent_id}' is '{rec['status']}' and cannot run tasks until ACTIVE.")
        return rec

    def build_isolated_context(self, agent_id: str, tenant_id: str) -> dict[str, Any]:
        """Build agent context containing ONLY this agent's instructions, memory, and knowledge."""
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        if not rec:
            raise AgentRuntimeError(f"Agent '{agent_id}' not found in tenant '{tenant_id}'.")
        cfg = rec.get("config") or {}
        mem_rows = self.store.list_agent_memory(agent_id, tenant_id)
        know_rows = self.store.list_agent_knowledge(agent_id, tenant_id)
        return {
            "agent_id": agent_id,
            "tenant_id": tenant_id,
            "name": rec["name"],
            "instructions": cfg.get("instructions", ""),
            "allowed_tools": list(cfg.get("allowed_tools") or []),
            "restricted_actions": list(cfg.get("restricted_actions") or []),
            "approval_policy": cfg.get("approval_policy", "HIGH_RISK_ONLY"),
            "memory": [{"key": m["mem_key"], "value": m["mem_value"], "category": m["category"]} for m in mem_rows],
            "knowledge": [{"title": k["title"], "excerpt": k["content_excerpt"], "type": k["source_type"]} for k in know_rows],
        }

    def _authorize_tool_and_risk(
        self,
        *,
        rec: dict[str, Any],
        agent_id: str,
        tenant_id: str,
        tool_name: str,
        args: dict[str, Any],
        approval_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Enforce agent tool allowlist, restricted actions, and HIGH/MEDIUM risk approval gates."""
        cfg = rec.get("config") or {}
        allowed = set(cfg.get("allowed_tools") or [])
        restricted = set(cfg.get("restricted_actions") or [])
        act = str(args.get("action") or args.get("operation") or "").strip()

        if tool_name in restricted or (act and act in restricted):
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                level="WARNING",
                event_type="RESTRICTED_ACTION_BLOCKED",
                message=f"Blocked restricted operation '{tool_name}:{act}'.",
            )
            raise AgentRuntimeError(f"Operation '{tool_name}' is explicitly restricted for agent '{agent_id}'.")

        if tool_name not in allowed:
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                level="WARNING",
                event_type="UNPERMITTED_TOOL_BLOCKED",
                message=f"Blocked tool '{tool_name}' (not in agent allowlist).",
            )
            raise AgentRuntimeError(f"Tool '{tool_name}' is not permitted for agent '{agent_id}'.")

        risk = classify_action_risk(tool_name, args)
        policy = str(cfg.get("approval_policy") or "HIGH_RISK_ONLY").upper()
        needs_approval = (risk == "HIGH") or (policy == "ALL_WRITES" and risk in {"MEDIUM", "HIGH"})

        if needs_approval:
            payload = {"tool_name":tool_name, "version":rec["version"],
                       "tool_args":{k:v for k,v in sorted(args.items()) if k != "_task_id"}}
            if not approval_id or not self.store.consume_agent_approval(
                    approval_id, agent_id, tenant_id, payload):
                apr = self.store.create_agent_approval(
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    action_name=f"{tool_name}:{act}" if act else tool_name,
                    risk_level=risk,
                    payload=payload,
                )
                self.store.log_agent_activity(
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    event_type="APPROVAL_REQUESTED",
                    message=f"Paused {risk}-risk tool '{tool_name}' awaiting MASTER approval ({apr['approval_id']}).",
                )
                return risk, {
                    "status": "AWAITING_APPROVAL",
                    "risk_level": risk,
                    "approval_id": apr["approval_id"],
                    "message": f"Action '{tool_name}' ({risk} risk) requires MASTER approval ({apr['approval_id']}).",
                }
        return risk, None

    def execute_tool(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        tool_name: str,
        tool_args: dict[str, Any] | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Execute a tool strictly inside the agent's allowlist and approval policy.
        HIGH-risk actions (or MEDIUM under ALL_WRITES) pause behind agent_approvals until approved.
        """
        rec = self._require_active_agent(agent_id, tenant_id)
        args = dict(tool_args or {})
        risk, paused = self._authorize_tool_and_risk(
            rec=rec,
            agent_id=agent_id,
            tenant_id=tenant_id,
            tool_name=tool_name,
            args=args,
            approval_id=approval_id,
        )
        if paused is not None:
            return paused

        t0 = time.monotonic()
        try:
            output = self._invoke_underlying_tool(tool_name, args)
            dur_ms = int((time.monotonic() - t0) * 1000)
            self.store.record_agent_run(
                agent_id=agent_id,
                tenant_id=tenant_id,
                task_id=str(args.get("_task_id") or ""),
                status="COMPLETED",
                duration_ms=dur_ms,
                summary=str(output)[:500],
            )
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                event_type="TOOL_EXECUTED",
                message=f"Executed '{tool_name}' ({risk} risk) in {dur_ms}ms.",
            )
            return {"status": "COMPLETED", "risk_level": risk, "output": output}
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            self.store.record_agent_run(
                agent_id=agent_id,
                tenant_id=tenant_id,
                task_id="",
                status="FAILED",
                duration_ms=dur_ms,
                error_text=str(exc),
            )
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                level="ERROR",
                event_type="TOOL_FAILED",
                message=f"Tool '{tool_name}' failed: {exc}",
            )
            return {"status": "ERROR", "risk_level": risk, "error": str(exc)}

    def _invoke_underlying_tool(self, tool_name: str, args: dict[str, Any]) -> str:
        if self._tool_executor is not None:
            return str(self._tool_executor(tool_name, args))
        if tool_name == "system_status":
            from actions.system_monitor import get_system_status
            return json.dumps(get_system_status(), ensure_ascii=False, default=str)
        if tool_name == "weather_report":
            from actions.weather_report import weather_report
            return str(weather_report(args))
        if tool_name == "web_search":
            from actions.web_search import web_search
            return str(web_search(args))
        if tool_name == "personal_planner":
            from actions.personal_planner import personal_planner
            return str(personal_planner(args))
        if tool_name == "browser_control":
            from actions.browser_control import browser_control
            return str(browser_control(args))
        if tool_name == "email_gmail":
            from plugins.email_gmail import run as gmail_run
            return str(gmail_run(args))
        if tool_name == "calendar_google":
            from plugins.calendar_google import run as cal_run
            return str(cal_run(args))
        raise RuntimeError(f"No runtime adapter bound for tool '{tool_name}'.")

    def execute_browser_task(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        cred_id: str,
        target_url: str,
        operation: str,
        observed_page_text: str = "",
        browser_runner: Callable[[dict[str, Any], str], str] | None = None,
        headless: bool = True,
        auto_login: bool = True,
        mfa_wait_seconds: int = 0,
        form_inputs: dict[str, str] | None = None,
        playwright_factory: Callable[[], Any] | None = None,
    ) -> dict[str, Any]:
        """
        Execute an authorized website operation using an encrypted vault lease.
        Enforces domain + operation allowlists, hands off MFA/CAPTCHA to Owner (never bypasses),
        and persists refreshed Playwright storage_state cookies back into EncryptedCredentialVault.
        """
        rec = self._require_active_agent(agent_id, tenant_id)
        leased = self.vault.lease_credential(agent_id=agent_id, tenant_id=tenant_id, cred_id=cred_id, purpose=f"browser:{operation}")
        meta = leased["meta"]

        expected_host = (urlsplit(meta["site_url"]).hostname or "").lower()
        target_host = (urlsplit(target_url).hostname or "").lower()
        if expected_host and target_host and expected_host != target_host and not target_host.endswith("." + expected_host):
            raise AgentRuntimeError(f"Target host '{target_host}' does not match authorized site '{expected_host}'.")

        allowed_ops = set(meta.get("allowed_ops") or [])
        restricted_ops = set(meta.get("restricted_ops") or [])
        if operation in restricted_ops or (allowed_ops and operation not in allowed_ops):
            raise AgentRuntimeError(f"Operation '{operation}' is not authorized for credential '{cred_id}'.")

        # Enforce agent-level tool allowlist + risk approval policy on browser_control operations
        _, paused = self._authorize_tool_and_risk(
            rec=rec,
            agent_id=agent_id,
            tenant_id=tenant_id,
            tool_name="browser_control",
            args={"action": operation, "target_url": target_url, "cred_id": cred_id},
        )
        if paused is not None:
            return paused

        # Never bypass MFA/OTP/CAPTCHA challenges: pause cleanly for Owner handoff
        safe_page_text = injection_guard.wrap_untrusted(observed_page_text, source="browser_control") if observed_page_text else ""
        if observed_page_text and _MFA_CAPTCHA_SIGNALS.search(observed_page_text):
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                level="WARNING",
                event_type="MFA_CAPTCHA_HANDOFF",
                message=f"Encountered MFA/OTP/CAPTCHA on '{target_host}'; requesting Owner assistance.",
            )
            return {
                "status": "AWAITING_MFA_HANDOFF",
                "target_url": target_url,
                "message": "Owner action required: website prompted for MFA / OTP / CAPTCHA verification. Please complete it directly.",
            }

        if browser_runner is not None:
            res = browser_runner(leased, target_url)
            if _MFA_CAPTCHA_SIGNALS.search(str(res or "")):
                return {
                    "status": "AWAITING_MFA_HANDOFF",
                    "target_url": target_url,
                    "message": "Owner action required: website prompted for MFA / OTP / CAPTCHA verification.",
                }
            return {"status": "COMPLETED", "output": str(res), "wrapped_context": safe_page_text}

        if auto_login:
            t0 = time.monotonic()
            pw_res = run_playwright_vault_task(
                leased_cred=leased,
                target_url=target_url,
                operation=operation,
                vault=self.vault,
                agent_id=agent_id,
                tenant_id=tenant_id,
                cred_id=cred_id,
                headless=headless,
                form_inputs=form_inputs,
                mfa_wait_seconds=mfa_wait_seconds,
                playwright_factory=playwright_factory,
            )
            dur_ms = int((time.monotonic() - t0) * 1000)
            if pw_res.get("status") == "AWAITING_MFA_HANDOFF":
                self.store.log_agent_activity(
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    level="WARNING",
                    event_type="MFA_CAPTCHA_HANDOFF",
                    message=f"Playwright encountered MFA/OTP/CAPTCHA on '{target_host}'; requesting Owner assistance.",
                )
            else:
                self.store.record_agent_run(
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    task_id="",
                    status="COMPLETED",
                    duration_ms=dur_ms,
                    summary=str(pw_res.get("output") or "")[:500],
                )
                self.store.log_agent_activity(
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    event_type="BROWSER_TASK_COMPLETED",
                    message=f"Executed headless={headless} browser operation '{operation}' on '{target_host}'.",
                )
            return pw_res

        return {
            "status": "READY",
            "target_url": target_url,
            "username": meta["username"],
            "has_saved_session": "playwright_storage_state" in leased["secret"],
            "wrapped_context": safe_page_text,
        }

    @staticmethod
    def text_reply(ctx, task):
        from core import gemini
        from memory.private_context import safe
        try:
            prompt = safe(task, 3000)
            instructions = safe(ctx["instructions"], 2500)
            response = gemini.call("Answer only in text. You cannot call tools, change files or perform actions. "
                                   "Never claim external work was done.\nRole: " + instructions +
                                   "\nOwner task: " + prompt)
            reply = str(getattr(response, "text", "") or "").strip()
        except Exception:
            reply = ""
        if not reply:
            raise AgentRuntimeError("No verified text response. Check input and provider availability.")
        return reply

    def run_task(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        task_prompt: str,
        tool_name: str | None = None,
        tool_args: dict[str, Any] | None = None,
        approval_id: str | None = None,
        use_provider: bool = False,
    ) -> dict[str, Any]:
        """Run a task inside an isolated agent context (using tool execution or isolated LLM reasoning)."""
        if use_provider and tool_name:
            raise AgentRuntimeError("Choose either text generation or a tool.")
        ctx = self.build_isolated_context(agent_id, tenant_id)
        self._require_active_agent(agent_id, tenant_id)

        task_rec = self.store.create_agent_task(
            agent_id=agent_id,
            tenant_id=tenant_id,
            source_agent_id="FRIDAY_MANAGER",
            title=str(task_prompt or tool_name or "Agent Task")[:200],
            input_payload={"prompt": task_prompt, "tool_name": tool_name, "tool_args": tool_args or {}},
        )

        try:
            if tool_name:
                t_args = dict(tool_args or {})
                if tool_name == "browser_control" and t_args.get("cred_id") and t_args.get("target_url"):
                    res = self.execute_browser_task(
                        agent_id=agent_id,
                        tenant_id=tenant_id,
                        cred_id=str(t_args["cred_id"]),
                        target_url=str(t_args["target_url"]),
                        operation=str(t_args.get("operation") or t_args.get("action") or "read_page"),
                        observed_page_text=str(t_args.get("observed_page_text") or ""),
                        headless=bool(t_args.get("headless", True)),
                        auto_login=bool(t_args.get("auto_login", True)),
                        mfa_wait_seconds=int(t_args.get("mfa_wait_seconds") or 0),
                        form_inputs=t_args.get("form_inputs") if isinstance(t_args.get("form_inputs"), dict) else None,
                    )
                else:
                    res = self.execute_tool(
                        agent_id=agent_id,
                        tenant_id=tenant_id,
                        tool_name=tool_name,
                        tool_args={**t_args, "_task_id": task_rec["task_id"]},
                        approval_id=approval_id,
                    )
                final_status = "DONE" if res.get("status") == "COMPLETED" else str(res.get("status") or "ERROR")
                self.store.complete_agent_task(task_rec["task_id"], final_status, result_text=str(res.get("output") or res.get("message") or ""), error_text=str(res.get("error") or ""))
                return {"task_id": task_rec["task_id"], "agent_id": agent_id, **res}

            # Isolated LLM / contextual response
            system_ctx = (
                f"Agent Name: {ctx['name']}\n"
                f"Instructions: {ctx['instructions']}\n"
                f"Memory: {json.dumps(ctx['memory'], ensure_ascii=False)}\n"
                f"Knowledge: {json.dumps(ctx['knowledge'], ensure_ascii=False)}"
            )
            t0 = time.monotonic()
            if use_provider:
                reply = self.text_reply(ctx, task_prompt)
            elif self._llm_responder is not None:
                reply = str(self._llm_responder(system_ctx, task_prompt))
            else:
                message = "No text responder configured. Choose an available tool or team report."
                self.store.complete_agent_task(task_rec["task_id"],"BLOCKED",error_text=message)
                return {"status":"BLOCKED","task_id":task_rec["task_id"],"agent_id":agent_id,"message":message}
            dur_ms = int((time.monotonic() - t0) * 1000)
            self.store.complete_agent_task(task_rec["task_id"], "DONE", result_text=reply)
            self.store.record_agent_run(
                agent_id=agent_id,
                tenant_id=tenant_id,
                task_id=task_rec["task_id"],
                status="COMPLETED",
                duration_ms=dur_ms,
                summary=reply[:500],
            )
            return {"task_id": task_rec["task_id"], "agent_id": agent_id, "status": "COMPLETED", "output": reply}
        except Exception as error:
            self.store.complete_agent_task(task_rec["task_id"], "FAILED", error_text=type(error).__name__)
            self.store.record_agent_run(agent_id=agent_id, tenant_id=tenant_id, task_id=task_rec["task_id"],
                                        status="FAILED", error_text=type(error).__name__)
            raise

    def delegate_task(
        self,
        *,
        source_agent_id: str,
        target_agent_id: str,
        tenant_id: str,
        title: str,
        payload: dict[str, Any],
        permission_scope: str = "READ_ONLY",
        deadline_at: str = "",
    ) -> dict[str, Any]:
        """
        Controlled agent-to-agent delegation.
        FRIDAY_MANAGER can delegate to any ACTIVE agent; peer agents require an explicit agent_permissions grant.
        """
        if source_agent_id != "FRIDAY_MANAGER":
            self._require_active_agent(source_agent_id, tenant_id)
            if not self.store.has_agent_permission(source_agent_id, tenant_id, "agent_delegate", target_agent_id):
                raise AgentRuntimeError(
                    f"Delegation denied: '{source_agent_id}' lacks explicit permission to delegate to '{target_agent_id}'."
                )
        self._require_active_agent(target_agent_id, tenant_id)
        task = self.store.create_agent_task(
            agent_id=target_agent_id,
            tenant_id=tenant_id,
            source_agent_id=source_agent_id,
            title=title,
            input_payload=payload,
            permission_scope=permission_scope,
            deadline_at=deadline_at,
        )
        self.store.log_agent_activity(
            agent_id=target_agent_id,
            tenant_id=tenant_id,
            event_type="TASK_DELEGATED",
            message=f"Received delegated task '{title}' from {source_agent_id} (scope={permission_scope}).",
        )
        return task

    def team_report(self, tenant_id, editor_id, writer_id, text):
        """Owner-directed two-step workflow over supplied text. No tools or private context."""
        if editor_id == writer_id or not text.strip() or len(text) > 3000:
            raise AgentRuntimeError("Select two distinct agents and provide 1–3000 characters.")
        steps = [(editor_id,"document_processing"), (writer_id,"reporting")]

        def ready(ident, skill):
            agent = self._require_active_agent(ident, tenant_id)
            cfg = agent["config"]
            if skill not in cfg["allowed_skills"] or skill in cfg["restricted_actions"]:
                raise AgentRuntimeError("Required skill unavailable: " + skill)
            return agent["version"]

        versions = [ready(*step) for step in steps]
        completed = []
        lines = []
        for index, (ident, skill) in enumerate(steps):
            if ready(ident, skill) != versions[index]:
                raise AgentRuntimeError("Agent changed. Review the team again.")
            task = self.store.create_agent_task(agent_id=ident, tenant_id=tenant_id,
                source_agent_id="FRIDAY_MANAGER", title="Team report · " + skill,
                input_payload={"previous_task":completed[-1] if completed else "", "skill":skill},
                permission_scope="READ_ONLY")
            tid = task["task_id"]
            try:
                if index == 0:
                    lines = list(dict.fromkeys(line.strip() for line in text.splitlines() if line.strip()))
                    output = f"{len(lines)} distinct lines"
                else:
                    output = "\n".join(f"{n}. {line}" for n,line in enumerate(lines,1))
                self.store.complete_agent_task(tid,"DONE",result_text=f"{skill} · {len(lines)} lines")
                self.store.record_agent_run(agent_id=ident,tenant_id=tenant_id,task_id=tid,
                                            status="COMPLETED",summary=skill)
                completed.append(tid)
            except Exception as exc:
                self.store.complete_agent_task(tid,"FAILED",error_text=type(exc).__name__)
                raise
        return {"tasks":completed,"output":output}

    def get_monitoring_summary(self, tenant_id: str = "master_default") -> dict[str, Any]:
        """Return health, run metrics, token/cost totals, and pending approvals across all agents."""
        agents = self.store.list_agent_records(tenant_id=tenant_id)
        runs, pending_approvals, counts = self.store.agent_operations(tenant_id)
        tasks, latest = {}, {}
        for row in counts:
            tasks.setdefault(row["agent_id"], {})[row["status"]] = row["n"]
        for row in runs:
            latest.setdefault(row["agent_id"], row)
        def snapshot(agent):
            ident = agent["agent_id"]
            last = latest.get(ident, {})
            pending = pending_approvals.get(ident, 0)
            state = agent["status"]
            if state == "ACTIVE":
                state = ("REVIEW" if last.get("status") == "FAILED" else
                         "WAITING_APPROVAL" if pending else
                         "LAST_RUN_OK" if last.get("status") == "COMPLETED" else "NO_RECENT_RUN")
            return {"health":state, "task_counts":tasks.get(ident, {}),
                    "pending_approvals":pending, "last_run":last.get("started_at")}
        status_counts: dict[str, int] = {}
        for a in agents:
            st = a["status"]
            status_counts[st] = status_counts.get(st, 0) + 1
        failed_runs = sum(1 for r in runs if r.get("status") == "FAILED")
        total_tokens = sum(int(r.get("tokens_used") or 0) for r in runs)
        total_cost = round(sum(float(r.get("estimated_cost_usd") or 0.0) for r in runs), 6)
        return {
            "tenant_id": tenant_id,
            "total_agents": len(agents),
            "status_counts": status_counts,
            "recent_runs_count": len(runs),
            "failed_runs_count": failed_runs,
            "total_tokens_used": total_tokens,
            "estimated_cost_usd": total_cost,
            "pending_approvals_count": sum(pending_approvals.values()),
            "agents": [
                {
                    "agent_id": a["agent_id"],
                    "name": a["name"],
                    "category": a["category"],
                    "status": a["status"],
                    "version": a["version"],
                    "updated_at": a["updated_at"],
                    **snapshot(a),
                }
                for a in agents
            ],
        }
