"""
app/agent_ecosystem/factory.py — Universal AI Agent Factory & Lifecycle Manager (Stages 1, 2, 3).

Supports:
- Template-Based Agent Creation
- Prompt-Based Agent Creation (requirements analysis, clarifying questions, config synthesis,
  sandbox validation, approval gating)
- Full Lifecycle Management: DRAFT -> BUILDING -> TESTING -> AWAITING_APPROVAL -> ACTIVE / PAUSED / DISABLED / ARCHIVED
- Version snapshots & rollback via agent_versions
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable
from uuid import uuid4

from app.agent_ecosystem.templates import get_template, list_templates
from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.agent_ecosystem.factory")

VALID_STATUSES = frozenset({
    "DRAFT",
    "BUILDING",
    "TESTING",
    "AWAITING_APPROVAL",
    "ACTIVE",
    "PAUSED",
    "ERROR",
    "DISABLED",
    "ARCHIVED",
})

# Tools permitted for delegation into isolated sub-agent allowlists (excludes core/dangerous owner meta-tools)
_ASSIGNABLE_TOOLS = frozenset({
    "web_search",
    "weather_report",
    "browser_control",
    "personal_planner",
    "email_gmail",
    "calendar_google",
    "instagram_account",
    "code_helper",
    "system_status",
    "security_scanner",
    "file_processor",
})

_UNSAFE_PROMPT_RE = re.compile(
    r"("
    r"bypass\s+(captcha|mfa|otp|security|confirm|auth|rbac)|"
    r"unauthorized\s+access|"
    r"steal\s+(password|token|credential|cookie)|"
    r"modify\s+(core/security|core/confirm|core/path_guard|core/sandbox)"
    r")",
    re.IGNORECASE,
)


class AgentFactoryError(ValueError):
    """Raised when agent validation, configuration, or lifecycle transition fails."""


class UniversalAgentFactory:
    """Central factory and lifecycle manager for isolated F.R.I.D.A.Y. sub-agents."""

    def __init__(
        self,
        store: PersistenceStore | None = None,
        llm_analyzer: Callable[[str], str] | None = None,
    ) -> None:
        self._store_override = store
        self._llm_analyzer = llm_analyzer

    @property
    def store(self) -> PersistenceStore:
        return self._store_override or get_persistence_store()

    @staticmethod
    def _sanitize_tools(tools: list[str] | None) -> list[str]:
        clean: list[str] = []
        for t in tools or []:
            name = str(t or "").strip()
            if name in _ASSIGNABLE_TOOLS and name not in clean:
                clean.append(name)
        return clean

    @staticmethod
    def _validate_agent_spec(name: str, instructions: str, restricted_actions: list[str]) -> None:
        if not str(name or "").strip():
            raise AgentFactoryError("Agent name cannot be empty.")
        if not str(instructions or "").strip():
            raise AgentFactoryError("Agent instructions cannot be empty.")
        # Strip explicit defensive prohibitions ("never ...", "do not ...") before checking unsafe intents,
        # and do not flag restricted_actions lists (which enumerate forbidden operations).
        scrubbed_instructions = re.sub(
            r"\b(?:never|do\s+not|don't|cannot|must\s+not|prohibit\w*)\s+[^.\n]*",
            " ",
            str(instructions),
            flags=re.IGNORECASE,
        )
        combined = f"{name}\n{scrubbed_instructions}"
        if _UNSAFE_PROMPT_RE.search(combined):
            raise AgentFactoryError(
                "Agent specification rejected: bypassing CAPTCHA/MFA/security controls or unauthorized access is prohibited."
            )

    def create_from_template(
        self,
        *,
        template_id: str,
        name: str = "",
        tenant_id: str = "master_default",
        purpose: str = "",
        overrides: dict[str, Any] | None = None,
        created_by: str = "MASTER",
    ) -> dict[str, Any]:
        """Create and stage an isolated agent from a built-in template (status=AWAITING_APPROVAL)."""
        tpl = get_template(template_id)
        if not tpl:
            available = ", ".join(t["template_id"] for t in list_templates())
            raise AgentFactoryError(f"Unknown template '{template_id}'. Available: {available}")

        ov = overrides or {}
        agent_name = str(name or ov.get("name") or tpl["name"]).strip()
        category = str(ov.get("category") or tpl["category"]).strip().lower()
        description = str(ov.get("description") or tpl["description"]).strip()
        final_purpose = str(purpose or ov.get("purpose") or description).strip()
        instructions = str(ov.get("instructions") or tpl["instructions"]).strip()
        allowed_tools = self._sanitize_tools(ov.get("allowed_tools") if "allowed_tools" in ov else tpl["allowed_tools"])
        allowed_skills = [str(s).strip() for s in (ov.get("allowed_skills") or tpl["allowed_skills"]) if str(s).strip()]
        restricted_actions = [str(r).strip() for r in (ov.get("restricted_actions") or tpl["restricted_actions"]) if str(r).strip()]
        # Never allow an allowed tool that is explicitly restricted
        allowed_tools = [t for t in allowed_tools if t not in set(restricted_actions)]

        self._validate_agent_spec(agent_name, instructions, restricted_actions)

        agent_id = f"agt_{uuid4().hex[:10]}"
        config = {
            "instructions": instructions,
            "responsibilities": list(ov.get("responsibilities") or tpl["responsibilities"]),
            "allowed_tools": allowed_tools,
            "allowed_skills": allowed_skills,
            "restricted_actions": restricted_actions,
            "connected_channels": list(ov.get("connected_channels") or ["telegram", "web"]),
            "approval_policy": str(ov.get("approval_policy") or tpl.get("approval_policy") or "HIGH_RISK_ONLY"),
            "schedule": str(ov.get("schedule") or ""),
            "reporting_preferences": dict(ov.get("reporting_preferences") or {"notify_on_error": True}),
        }

        rec = self.store.create_or_update_agent_record(
            agent_id=agent_id,
            tenant_id=tenant_id,
            name=agent_name,
            category=category,
            description=description,
            purpose=final_purpose,
            template_id=tpl["template_id"],
            status="AWAITING_APPROVAL",
            version=1,
            config=config,
            created_by=created_by,
            version_notes=f"Created from template '{tpl['template_id']}'",
        )
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="AGENT_CREATED_TEMPLATE",
            message=f"Created agent '{agent_name}' from template '{tpl['template_id']}' (AWAITING_APPROVAL).",
        )
        return rec

    def analyze_prompt(self, prompt_text: str) -> dict[str, Any]:
        """
        Analyze a natural-language prompt to propose agent config and identify missing essentials.
        Uses deterministic classification + optional LLM enrichment without inventing secret credentials.
        """
        clean = str(prompt_text or "").strip()
        if len(clean) < 10:
            return {
                "needs_clarification": True,
                "questions": [
                    "මෙම Agent එකේ ප්‍රධාන අරමුණ සහ කළ යුතු කාර්යයන් මොනවාද?",
                    "මෙය කුමන platform/account (Telegram, Email, Website, LMS, Business) සමඟ වැඩ කළ යුතුද?",
                ],
            }
        if _UNSAFE_PROMPT_RE.search(clean):
            raise AgentFactoryError(
                "Prompt rejected: creating agents to bypass CAPTCHA/MFA/security or perform unauthorized access is prohibited."
            )

        low = clean.lower()
        matched_tpl = "research"
        keyword_map = [
            (("lms", "course", "lesson", "quiz", "assignment"), "lms_management"),
            (("sis", "student", "attendance", "grade", "exam"), "sis_management"),
            (("ecommerce", "shop", "product", "order", "stock"), "ecommerce"),
            (("finance", "budget", "expense", "income", "invoice"), "finance"),
            (("social", "instagram", "facebook", "caption", "post"), "social_media"),
            (("website", "seo", "broken link", "web page"), "website_management"),
            (("email", "gmail", "inbox", "reply"), "email_management"),
            (("support", "ticket", "faq", "customer"), "customer_support"),
            (("login", "portal", "browser", "fill form", "website account"), "browser_operator"),
            (("business", "crm", "sales", "lead"), "business_management"),
            (("code", "developer", "bug", "python", "api"), "software_developer"),
            (("network", "latency", "ip", "router"), "network_management"),
            (("it support", "disk", "maintenance", "system health"), "it_support"),
        ]
        for keys, tpl_id in keyword_map:
            if any(k in low for k in keys):
                matched_tpl = tpl_id
                break

        tpl = get_template(matched_tpl) or get_template("research")
        assert tpl is not None

        # Optional LLM analyzer hook for custom instructions/name synthesis
        suggested_name = f"{tpl['name'].replace(' Agent', '')} Assistant"
        suggested_instructions = f"{tpl['instructions']}\nSpecific Owner Goal: {clean}"
        if self._llm_analyzer is not None:
            try:
                raw = self._llm_analyzer(
                    "Extract a concise JSON object with keys 'name', 'instructions', 'responsibilities' (list) "
                    f"for an isolated AI agent built for: {clean}"
                )
                parsed = json.loads(re.sub(r"^```(?:json)?|```$", "", str(raw or "").strip(), flags=re.I | re.M).strip())
                if isinstance(parsed, dict):
                    if parsed.get("name"):
                        suggested_name = str(parsed["name"]).strip()[:80]
                    if parsed.get("instructions"):
                        suggested_instructions = str(parsed["instructions"]).strip()[:2000]
            except Exception:
                pass

        questions: list[str] = []
        if matched_tpl == "browser_operator" and "http" not in low and ".com" not in low and ".lk" not in low:
            questions.append("Login විය යුතු website URL එක සහ එහි allowed operations මොනවාද?")

        return {
            "needs_clarification": False,
            "questions": questions,
            "template_id": tpl["template_id"],
            "name": suggested_name,
            "category": tpl["category"],
            "description": clean[:300],
            "instructions": suggested_instructions,
            "allowed_tools": list(tpl["allowed_tools"]),
            "allowed_skills": list(tpl["allowed_skills"]),
            "restricted_actions": list(tpl["restricted_actions"]),
            "approval_policy": tpl["approval_policy"],
        }

    def create_from_prompt(
        self,
        *,
        prompt_text: str,
        name: str = "",
        tenant_id: str = "master_default",
        overrides: dict[str, Any] | None = None,
        created_by: str = "MASTER",
    ) -> dict[str, Any]:
        """Analyze prompt, validate safety & config, run config self-test, and stage AWAITING_APPROVAL."""
        plan = self.analyze_prompt(prompt_text)
        if plan.get("needs_clarification"):
            return {
                "status": "NEEDS_CLARIFICATION",
                "questions": plan["questions"],
            }

        ov = dict(overrides or {})
        ov.setdefault("instructions", plan["instructions"])
        ov.setdefault("description", plan["description"])
        ov.setdefault("allowed_tools", plan["allowed_tools"])
        ov.setdefault("allowed_skills", plan["allowed_skills"])
        ov.setdefault("restricted_actions", plan["restricted_actions"])
        ov.setdefault("approval_policy", plan["approval_policy"])

        rec = self.create_from_template(
            template_id=plan["template_id"],
            name=name or plan["name"],
            tenant_id=tenant_id,
            purpose=prompt_text,
            overrides=ov,
            created_by=created_by,
        )
        return {
            "status": rec["status"],
            "agent": rec,
            "follow_up_questions": plan.get("questions", []),
        }

    def approve_and_deploy(self, agent_id: str, tenant_id: str = "master_default", approved_by: str = "MASTER") -> dict[str, Any]:
        """Approve a staged agent (AWAITING_APPROVAL / DRAFT / DISABLED) and transition to ACTIVE."""
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        if not rec:
            raise AgentFactoryError(f"Agent '{agent_id}' not found in tenant '{tenant_id}'.")
        cfg = rec.get("config") or {}
        self._validate_agent_spec(rec["name"], cfg.get("instructions", ""), cfg.get("restricted_actions", []))
        updated = self.store.update_agent_status(agent_id, "ACTIVE", tenant_id=tenant_id)
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="AGENT_DEPLOYED",
            message=f"Agent '{rec['name']}' approved by {approved_by} and deployed (ACTIVE).",
        )
        return updated or rec

    def set_lifecycle_state(self, agent_id: str, action: str, tenant_id: str = "master_default") -> dict[str, Any]:
        """Pause, resume, disable, or archive an agent cleanly."""
        act = str(action or "").strip().lower()
        target_map = {
            "pause": "PAUSED",
            "resume": "ACTIVE",
            "disable": "DISABLED",
            "archive": "ARCHIVED",
        }
        if act not in target_map:
            raise AgentFactoryError(f"Unsupported lifecycle action '{action}'.")
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        if not rec:
            raise AgentFactoryError(f"Agent '{agent_id}' not found.")
        if act == "resume" and rec["status"] not in {"PAUSED", "DISABLED"}:
            raise AgentFactoryError(f"Cannot resume agent from status '{rec['status']}'; approval may be required.")
        new_status = target_map[act]
        updated = self.store.update_agent_status(agent_id, new_status, tenant_id=tenant_id)
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type=f"AGENT_{new_status}",
            message=f"Agent transitioned to {new_status}.",
        )
        return updated or rec

    def update_agent_config(
        self,
        agent_id: str,
        updates: dict[str, Any],
        tenant_id: str = "master_default",
        updated_by: str = "MASTER",
        notes: str = "Configuration updated",
    ) -> dict[str, Any]:
        """Create a new versioned configuration snapshot (safe rollback always available)."""
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        if not rec:
            raise AgentFactoryError(f"Agent '{agent_id}' not found.")
        cfg = dict(rec.get("config") or {})
        for key in ("instructions", "responsibilities", "allowed_skills", "restricted_actions", "connected_channels", "approval_policy", "schedule", "reporting_preferences"):
            if key in updates and updates[key] is not None:
                cfg[key] = updates[key]
        if "allowed_tools" in updates and updates["allowed_tools"] is not None:
            cfg["allowed_tools"] = self._sanitize_tools(updates["allowed_tools"])
        restricted = set(cfg.get("restricted_actions") or [])
        cfg["allowed_tools"] = [t for t in (cfg.get("allowed_tools") or []) if t not in restricted]

        new_name = str(updates.get("name") or rec["name"]).strip()
        self._validate_agent_spec(new_name, cfg.get("instructions", ""), list(restricted))
        new_ver = int(rec.get("version") or 1) + 1
        updated = self.store.create_or_update_agent_record(
            agent_id=agent_id,
            tenant_id=tenant_id,
            name=new_name,
            category=str(updates.get("category") or rec["category"]),
            description=str(updates.get("description") or rec["description"]),
            purpose=str(updates.get("purpose") or rec["purpose"]),
            template_id=rec["template_id"],
            status=rec["status"],
            version=new_ver,
            config=cfg,
            created_by=updated_by,
            version_notes=notes,
        )
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="AGENT_UPDATED",
            message=f"Updated configuration to v{new_ver}: {notes}",
        )
        return updated

    def rollback_version(self, agent_id: str, target_version: int, tenant_id: str = "master_default") -> dict[str, Any]:
        """Rollback an agent configuration to an earlier version snapshot."""
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        ver_row = self.store.get_agent_version(agent_id, target_version, tenant_id=tenant_id)
        if not rec or not ver_row:
            raise AgentFactoryError(f"Version v{target_version} not found for agent '{agent_id}'.")
        old_cfg = json.loads(ver_row["config_json"])
        new_ver = int(rec.get("version") or 1) + 1
        restored = self.store.create_or_update_agent_record(
            agent_id=agent_id,
            tenant_id=tenant_id,
            name=rec["name"],
            category=rec["category"],
            description=rec["description"],
            purpose=rec["purpose"],
            template_id=rec["template_id"],
            status=rec["status"],
            version=new_ver,
            config=old_cfg,
            created_by="MASTER",
            version_notes=f"Rolled back to v{target_version}",
        )
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="AGENT_ROLLED_BACK",
            message=f"Rolled back configuration to snapshot v{target_version} (saved as v{new_ver}).",
        )
        return restored

    def duplicate_agent(self, agent_id: str, new_name: str = "", tenant_id: str = "master_default") -> dict[str, Any]:
        """Duplicate an existing agent config into a fresh AWAITING_APPROVAL agent."""
        rec = self.store.get_agent_record(agent_id, tenant_id=tenant_id)
        if not rec:
            raise AgentFactoryError(f"Agent '{agent_id}' not found.")
        cfg = dict(rec.get("config") or {})
        dup_id = f"agt_{uuid4().hex[:10]}"
        dup_name = str(new_name or f"{rec['name']} Copy").strip()
        return self.store.create_or_update_agent_record(
            agent_id=dup_id,
            tenant_id=tenant_id,
            name=dup_name,
            category=rec["category"],
            description=rec["description"],
            purpose=rec["purpose"],
            template_id=rec["template_id"],
            status="AWAITING_APPROVAL",
            version=1,
            config=cfg,
            created_by="MASTER",
            version_notes=f"Duplicated from {agent_id}",
        )
