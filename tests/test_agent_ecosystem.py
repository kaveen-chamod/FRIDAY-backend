"""Comprehensive verification tests for F.R.I.D.A.Y. Universal AI Agent Ecosystem."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import access_control  # noqa: E402
from app.agent_ecosystem.factory import AgentFactoryError, UniversalAgentFactory  # noqa: E402
from app.agent_ecosystem.router import set_agent_ecosystem_overrides  # noqa: E402
from app.agent_ecosystem.runtime import AgentRuntimeError, SharedAgentRuntime  # noqa: E402
from app.agent_ecosystem.templates import list_templates  # noqa: E402
from app.agent_ecosystem.vault import EncryptedCredentialVault  # noqa: E402
from memory.persistence import PersistenceStore  # noqa: E402


def _make_store(tmp_path: Path) -> PersistenceStore:
    db_path = tmp_path / "ecosystem_test.db"
    return PersistenceStore(db_path=db_path)


def _make_vault(tmp_path: Path, store: PersistenceStore) -> EncryptedCredentialVault:
    return EncryptedCredentialVault(
        store=store,
        vault_dir=tmp_path / "vault",
        key_file=tmp_path / ".agent_vault.key",
    )


def test_template_creation_and_restriction_sanity(tmp_path: Path):
    store = _make_store(tmp_path)
    factory = UniversalAgentFactory(store=store)

    tpls = list_templates()
    tpl_ids = {t["template_id"] for t in tpls}
    assert {"lms_management", "browser_operator", "business_management"}.issubset(tpl_ids)

    lms = factory.create_from_template(
        template_id="lms_management",
        name="Campus LMS Bot",
        purpose="Track university courses and deadlines",
        overrides={
            "allowed_tools": ["browser_control", "web_search", "email_gmail"],
            "restricted_actions": ["email_gmail", "delete_submission"],
        },
    )
    assert lms["status"] == "AWAITING_APPROVAL"
    assert lms["version"] == 1
    assert lms["template_id"] == "lms_management"
    # Explicitly restricted tool must be stripped from allowed_tools
    assert "email_gmail" not in lms["config"]["allowed_tools"]
    assert "browser_control" in lms["config"]["allowed_tools"]
    assert "delete_submission" in lms["config"]["restricted_actions"]

    biz = factory.create_from_template(template_id="business_management", tenant_id="tenant_shop")
    assert biz["tenant_id"] == "tenant_shop"
    assert biz["status"] == "AWAITING_APPROVAL"


def test_prompt_based_agent_factory_clarification_and_safety(tmp_path: Path):
    store = _make_store(tmp_path)
    factory = UniversalAgentFactory(store=store)

    # Vague prompt asks clarifying questions
    vague = factory.create_from_prompt(prompt_text="make bot")
    assert vague["status"] == "NEEDS_CLARIFICATION"
    assert len(vague["questions"]) >= 1

    # Valid prompt synthesizes structured config
    good = factory.create_from_prompt(
        prompt_text="Create an isolated ecommerce agent to track product orders, customer inquiries, and low stock alerts",
        name="ShopOps Assistant",
    )
    assert good["status"] == "AWAITING_APPROVAL"
    assert good["agent"]["name"] == "ShopOps Assistant"
    assert good["agent"]["template_id"] == "ecommerce"

    # Unsafe bypass prompt is strictly rejected
    with pytest.raises(AgentFactoryError):
        factory.create_from_prompt(
            prompt_text="Create an agent to bypass captcha and steal password from university portal"
        )


def test_lifecycle_versioning_rollback_and_duplication(tmp_path: Path):
    store = _make_store(tmp_path)
    factory = UniversalAgentFactory(store=store)

    rec = factory.create_from_template(template_id="research", name="Market Researcher")
    aid = rec["agent_id"]
    assert rec["status"] == "AWAITING_APPROVAL"

    # Deploy to ACTIVE
    active = factory.approve_and_deploy(aid)
    assert active["status"] == "ACTIVE"

    # Update config -> v2
    v2 = factory.update_agent_config(
        aid,
        {"instructions": "v2 specialized instructions", "allowed_tools": ["web_search", "system_status"]},
        notes="Added system_status tool",
    )
    assert v2["version"] == 2
    assert v2["config"]["instructions"] == "v2 specialized instructions"

    # Rollback to v1 -> saved cleanly as v3 with v1 instructions
    v3 = factory.rollback_version(aid, target_version=1)
    assert v3["version"] == 3
    assert v3["config"]["instructions"] != "v2 specialized instructions"

    # Pause / Resume / Disable / Archive / Duplicate
    assert v2["status"] == v3["status"] == "AWAITING_APPROVAL"
    factory.approve_and_deploy(aid)
    paused = factory.set_lifecycle_state(aid, "pause")
    assert paused["status"] == "PAUSED"
    resumed = factory.set_lifecycle_state(aid, "resume")
    assert resumed["status"] == "ACTIVE"
    disabled = factory.set_lifecycle_state(aid, "disable")
    assert disabled["status"] == "DISABLED"
    archived = factory.set_lifecycle_state(aid, "archive")
    assert archived["status"] == "ARCHIVED"

    with pytest.raises(AgentFactoryError):
        factory.set_lifecycle_state(aid, "resume")

    dup = factory.duplicate_agent(aid, new_name="Market Researcher Clone")
    assert dup["agent_id"] != aid
    assert dup["name"] == "Market Researcher Clone"
    assert dup["status"] == "AWAITING_APPROVAL"


def test_strict_tenant_and_agent_data_isolation(tmp_path: Path):
    store = _make_store(tmp_path)
    factory = UniversalAgentFactory(store=store)
    runtime = SharedAgentRuntime(store=store)

    a1 = factory.create_from_template(template_id="lms_management", name="LMS A", tenant_id="tenant_a")
    a2 = factory.create_from_template(template_id="lms_management", name="LMS B", tenant_id="tenant_a")
    b1 = factory.create_from_template(template_id="lms_management", name="LMS Other Tenant", tenant_id="tenant_b")

    store.set_agent_memory(a1["agent_id"], "tenant_a", "course_code", "CS301")
    store.add_agent_knowledge(a1["agent_id"], "tenant_a", "Syllabus", "Week 1-12 exam schedule")

    ctx_a1 = runtime.build_isolated_context(a1["agent_id"], "tenant_a")
    ctx_a2 = runtime.build_isolated_context(a2["agent_id"], "tenant_a")
    ctx_b1 = runtime.build_isolated_context(b1["agent_id"], "tenant_b")

    assert len(ctx_a1["memory"]) == 1 and ctx_a1["memory"][0]["value"] == "CS301"
    assert len(ctx_a1["knowledge"]) == 1
    assert ctx_a2["memory"] == [] and ctx_a2["knowledge"] == []
    assert ctx_b1["memory"] == [] and ctx_b1["knowledge"] == []

    # Cross-tenant lookup fails
    assert store.get_agent_record(a1["agent_id"], tenant_id="tenant_b") is None


def test_runtime_permissions_and_risk_tiered_approval(tmp_path: Path):
    store = _make_store(tmp_path)
    factory = UniversalAgentFactory(store=store)
    calls: list[tuple[str, dict]] = []

    def fake_exec(tool_name: str, args: dict) -> str:
        calls.append((tool_name, args))
        return f"OK:{tool_name}:{args.get('action', '')}"

    runtime = SharedAgentRuntime(store=store, tool_executor=fake_exec)

    rec = factory.create_from_template(
        template_id="email_management",
        name="Inbox Clerk",
        overrides={
            "allowed_tools": ["email_gmail", "web_search"],
            "restricted_actions": ["delete_account"],
            "approval_policy": "HIGH_RISK_ONLY",
        },
    )
    aid = rec["agent_id"]

    # Inactive agent cannot run tasks
    with pytest.raises(AgentRuntimeError, match="AWAITING_APPROVAL"):
        runtime.run_task(agent_id=aid, tenant_id="master_default", task_prompt="Check status")

    factory.approve_and_deploy(aid)

    # Unpermitted tool is blocked
    with pytest.raises(AgentRuntimeError, match="not permitted"):
        runtime.run_task(agent_id=aid, tenant_id="master_default", task_prompt="Run code", tool_name="code_helper")

    # Restricted op is blocked
    with pytest.raises(AgentRuntimeError, match="explicitly restricted"):
        runtime.run_task(
            agent_id=aid,
            tenant_id="master_default",
            task_prompt="Delete account",
            tool_name="email_gmail",
            tool_args={"action": "delete_account"},
        )

    # LOW-risk tool executes immediately
    low_res = runtime.run_task(
        agent_id=aid,
        tenant_id="master_default",
        task_prompt="Search updates",
        tool_name="web_search",
        tool_args={"query": "ai news"},
    )
    assert low_res["status"] == "COMPLETED"
    assert low_res["risk_level"] == "LOW"

    # HIGH-risk tool pauses behind approval queue
    paused = runtime.run_task(
        agent_id=aid,
        tenant_id="master_default",
        task_prompt="Send email reply",
        tool_name="email_gmail",
        tool_args={"action": "send", "to": "client@example.com"},
    )
    assert paused["status"] == "AWAITING_APPROVAL"
    assert paused["risk_level"] == "HIGH"
    apr_id = paused["approval_id"]
    assert len(calls) == 1  # Not executed yet

    # Resolve approval -> re-run with approval_id executes safely
    resolved = store.resolve_agent_approval(apr_id, approved=True, resolved_by="MASTER")
    assert resolved and resolved["status"] == "APPROVED"

    done = runtime.run_task(
        agent_id=aid,
        tenant_id="master_default",
        task_prompt="Send email reply",
        tool_name="email_gmail",
        tool_args={"action": "send", "to": "client@example.com"},
        approval_id=apr_id,
    )
    assert done["status"] == "COMPLETED"
    assert len(calls) == 2


def test_encrypted_credential_vault_and_cross_agent_isolation(tmp_path: Path):
    store = _make_store(tmp_path)
    vault = _make_vault(tmp_path, store)
    factory = UniversalAgentFactory(store=store)

    a1 = factory.create_from_template(template_id="browser_operator", name="Agent One")["agent_id"]
    a2 = factory.create_from_template(template_id="browser_operator", name="Agent Two")["agent_id"]

    secret_pw = "UltraSecret!Pass#987"
    ref = vault.register_credential(
        agent_id=a1,
        tenant_id="master_default",
        provider="university_lms",
        site_url="https://lms.example.edu",
        username="student@example.edu",
        secret_payload={"password": secret_pw},
        mfa_required=True,
        allowed_ops=["read_courses", "download_pdf"],
        restricted_ops=["change_password", "delete_account"],
    )
    cid = ref["cred_id"]
    assert secret_pw not in json.dumps(ref)
    assert "secret_payload" not in ref

    # Verify SQLite has ZERO plaintext secret anywhere
    with sqlite3.connect(tmp_path / "ecosystem_test.db") as conn:
        raw_rows = conn.execute("SELECT * FROM credential_references").fetchall()
        log_rows = conn.execute("SELECT * FROM agent_activity_logs").fetchall()
    assert secret_pw not in repr(raw_rows)
    assert secret_pw not in repr(log_rows)

    # Vault file on disk must NOT contain plaintext password
    blob_files = list((tmp_path / "vault").rglob("*.vault.enc"))
    assert len(blob_files) == 1
    assert secret_pw.encode("utf-8") not in blob_files[0].read_bytes()

    # Owner agent can lease + save encrypted Playwright storage_state
    leased = vault.lease_credential(agent_id=a1, tenant_id="master_default", cred_id=cid)
    assert leased["secret"]["password"] == secret_pw
    vault.save_browser_state(
        agent_id=a1,
        tenant_id="master_default",
        cred_id=cid,
        storage_state={"cookies": [{"name": "sid", "value": "xyz"}]},
    )
    leased2 = vault.lease_credential(agent_id=a1, tenant_id="master_default", cred_id=cid)
    assert leased2["secret"]["playwright_storage_state"]["cookies"][0]["name"] == "sid"

    # Cross-agent & cross-tenant lease attempts MUST fail
    with pytest.raises(PermissionError):
        vault.lease_credential(agent_id=a2, tenant_id="master_default", cred_id=cid)
    with pytest.raises(PermissionError):
        vault.lease_credential(agent_id=a1, tenant_id="other_tenant", cred_id=cid)

    # Revoke deletes blob & blocks future leases
    assert vault.revoke_credential(agent_id=a1, tenant_id="master_default", cred_id=cid) is True
    assert not blob_files[0].exists()
    with pytest.raises(PermissionError, match="REVOKED"):
        vault.lease_credential(agent_id=a1, tenant_id="master_default", cred_id=cid)


def test_browser_domain_restrictions_and_mfa_owner_handoff(tmp_path: Path):
    store = _make_store(tmp_path)
    vault = _make_vault(tmp_path, store)
    factory = UniversalAgentFactory(store=store)
    runtime = SharedAgentRuntime(store=store, vault=vault)

    ag = factory.create_from_template(template_id="browser_operator", name="Portal Operator")
    aid = ag["agent_id"]
    factory.approve_and_deploy(aid)

    cred = vault.register_credential(
        agent_id=aid,
        tenant_id="master_default",
        provider="university_lms",
        site_url="https://lms.example.edu",
        username="student@example.edu",
        secret_payload={"password": "pw"},
        mfa_required=True,
        allowed_ops=["read_courses"],
        restricted_ops=["change_password"],
    )
    cid = cred["cred_id"]

    # Domain mismatch blocked
    with pytest.raises(AgentRuntimeError, match="does not match"):
        runtime.execute_browser_task(
            agent_id=aid,
            tenant_id="master_default",
            cred_id=cid,
            target_url="https://evil.attacker.com/login",
            operation="read_courses",
        )

    # Unauthorized op blocked
    with pytest.raises(AgentRuntimeError, match="not authorized"):
        runtime.execute_browser_task(
            agent_id=aid,
            tenant_id="master_default",
            cred_id=cid,
            target_url="https://lms.example.edu/account",
            operation="change_password",
        )

    # CAPTCHA / OTP triggers Owner Handoff instead of bypass
    handoff = runtime.execute_browser_task(
        agent_id=aid,
        tenant_id="master_default",
        cred_id=cid,
        target_url="https://lms.example.edu/login",
        operation="read_courses",
        observed_page_text="Please complete the CAPTCHA / 2FA verification code to continue.",
    )
    assert handoff["status"] == "AWAITING_MFA_HANDOFF"

    # Authorized normal page succeeds with untrusted-content injection guard wrapping
    ok = runtime.execute_browser_task(
        agent_id=aid,
        tenant_id="master_default",
        cred_id=cid,
        target_url="https://lms.example.edu/courses",
        operation="read_courses",
        observed_page_text="Course CS301 Assignment 2 due Friday.",
        browser_runner=lambda leased, url: f"Fetched {url} as {leased['meta']['username']}",
    )
    assert ok["status"] == "COMPLETED"
    assert "BEGIN EXTERNAL CONTENT" in ok["wrapped_context"]


def test_multi_agent_delegation_and_monitoring(tmp_path: Path):
    store = _make_store(tmp_path)
    factory = UniversalAgentFactory(store=store)
    runtime = SharedAgentRuntime(store=store)

    src = factory.approve_and_deploy(
        factory.create_from_template(template_id="business_management", name="Manager")["agent_id"]
    )
    dst = factory.approve_and_deploy(
        factory.create_from_template(template_id="research", name="Researcher")["agent_id"]
    )

    # Peer delegation denied without explicit permission grant
    with pytest.raises(AgentRuntimeError, match="Delegation denied"):
        runtime.delegate_task(
            source_agent_id=src["agent_id"],
            target_agent_id=dst["agent_id"],
            tenant_id="master_default",
            title="Competitor scan",
            payload={"topic": "pricing"},
        )

    # Grant explicit scoped permission
    store.grant_agent_permission(
        agent_id=src["agent_id"],
        tenant_id="master_default",
        resource_type="agent_delegate",
        resource_id=dst["agent_id"],
        access_level="EXECUTE",
    )
    delegated = runtime.delegate_task(
        source_agent_id=src["agent_id"],
        target_agent_id=dst["agent_id"],
        tenant_id="master_default",
        title="Competitor scan",
        payload={"topic": "pricing"},
        permission_scope="READ_ONLY",
    )
    assert delegated["status"] == "PENDING"
    assert delegated["source_agent_id"] == src["agent_id"]

    # Central Manager delegation always allowed for ACTIVE agents
    mgr_task = runtime.delegate_task(
        source_agent_id="FRIDAY_MANAGER",
        target_agent_id=dst["agent_id"],
        tenant_id="master_default",
        title="Executive report",
        payload={},
    )
    assert mgr_task["source_agent_id"] == "FRIDAY_MANAGER"

    summary = runtime.get_monitoring_summary("master_default")
    assert summary["total_agents"] == 2
    assert summary["status_counts"]["ACTIVE"] == 2


def test_protected_fastapi_router_e2e(tmp_path: Path):
    from app import main as app_main

    store = _make_store(tmp_path)
    vault = _make_vault(tmp_path, store)
    set_agent_ecosystem_overrides(store=store, vault=vault)

    signer = access_control.load_speaker_signing_secret()
    master_speaker_tok = access_control.issue_speaker_token("kaveen_master", "MASTER", signer)
    sister_speaker_tok = access_control.issue_speaker_token("sister_1", "SISTER", signer)
    bearer = app_main._API_TOKEN

    master_headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Friday-Speaker-Token": master_speaker_tok,
    }
    non_master_headers = {
        "Authorization": f"Bearer {bearer}",
        "X-Friday-Speaker-Token": sister_speaker_tok,
    }

    async def _run_api():
        transport = httpx.ASGITransport(app=app_main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Unauthenticated rejected (401)
            r_unauth = await client.get("/api/agents")
            assert r_unauth.status_code == 401

            # 2. Non-MASTER speaker rejected (403)
            r_non_master = await client.get("/api/agents", headers=non_master_headers)
            assert r_non_master.status_code == 403

            # 3. MASTER creates agent from template
            r_create = await client.post(
                "/api/agents/from-template",
                headers=master_headers,
                json={"template_id": "lms_management", "name": "API LMS Agent"},
            )
            assert r_create.status_code == 200
            aid = r_create.json()["agent"]["agent_id"]

            # 4. Missing Master Passphrase fails approve (403)
            with patch.object(access_control, "verify_master_passphrase", return_value=False):
                r_bad_pass = await client.post(
                    f"/api/agents/{aid}/approve",
                    headers=master_headers,
                    json={"tenant_id": "master_default", "master_passphrase": "wrong"},
                )
                assert r_bad_pass.status_code == 403

            # 5. Valid Master Passphrase deploys agent -> ACTIVE
            with patch.object(access_control, "verify_master_passphrase", return_value=True):
                r_approve = await client.post(
                    f"/api/agents/{aid}/approve",
                    headers=master_headers,
                    json={"tenant_id": "master_default", "master_passphrase": "valid-passphrase-value"},
                )
                assert r_approve.status_code == 200
                assert r_approve.json()["agent"]["status"] == "ACTIVE"

                # Register encrypted credential and verify sanitized output
                r_cred = await client.post(
                    f"/api/agents/{aid}/credentials",
                    headers=master_headers,
                    json={
                        "tenant_id": "master_default",
                        "provider": "moodle",
                        "site_url": "https://lms.uni.lk",
                        "username": "u123",
                        "secret_payload": {"password": "SecretPassword!99"},
                        "master_passphrase": "valid-passphrase-value",
                    },
                )
                assert r_cred.status_code == 200
                assert "SecretPassword!99" not in r_cred.text

            # 6. Run isolated task + monitoring summary
            r_run = await client.post(
                f"/api/agents/{aid}/run",
                headers=master_headers,
                json={"tenant_id": "master_default", "task_prompt": "Summarize today deadlines"},
            )
            assert r_run.status_code == 200
            # No responder is bound to the default test runtime. Never report fabricated work.
            assert r_run.json()["status"] == "BLOCKED"
            assert "No text responder" in r_run.json()["message"]

            r_sum = await client.get("/api/agents/monitoring/summary", headers=master_headers)
            assert r_sum.status_code == 200
            assert r_sum.json()["total_agents"] == 1
            assert r_sum.json()["status_counts"]["ACTIVE"] == 1

    try:
        asyncio.run(_run_api())
    finally:
        set_agent_ecosystem_overrides(store=None, vault=None)


def test_central_manager_action_rbac_and_discovery():
    from actions.agent_manager import agent_manager
    from app.agent import discover_actions

    actions = discover_actions(ROOT / "actions")
    assert actions.has("agent_manager")

    # Non-MASTER denied
    tok = access_control.enter_request_context("GUEST")
    try:
        denied = agent_manager({"action": "list_agents"})
        assert "SECURITY ERROR" in denied
    finally:
        access_control.leave_request_context(tok)

    # MASTER can list built-in templates
    tok_m = access_control.enter_request_context("MASTER")
    try:
        res = agent_manager({"action": "list_templates"})
        assert "lms_management" in res
        assert "business_management" in res
    finally:
        access_control.leave_request_context(tok_m)


def test_playwright_vault_auto_login_and_session_persistence(tmp_path: Path):
    """Verify headless Playwright adapter logs in once, saves encrypted cookies, and reuses them next run."""
    store = _make_store(tmp_path)
    vault = _make_vault(tmp_path, store)
    factory = UniversalAgentFactory(store=store)
    runtime = SharedAgentRuntime(store=store, vault=vault)

    ag = factory.approve_and_deploy(
        factory.create_from_template(template_id="browser_operator", name="Headless LMS Bot")["agent_id"]
    )
    aid = ag["agent_id"]
    cred = vault.register_credential(
        agent_id=aid,
        tenant_id="master_default",
        provider="uni_portal",
        site_url="https://lms.example.edu",
        username="kaveen@example.edu",
        secret_payload={"password": "VaultSecret!2026"},
        allowed_ops=["read_courses", "submit_check"],
    )
    cid = cred["cred_id"]

    observed_launches: list[dict] = []

    class _FakeLocator:
        def __init__(self, page, selector):
            self._page = page
            self._sel = selector

        @property
        def first(self):
            return self

        async def count(self):
            if "iframe" in self._sel or "otp" in self._sel:
                return 1 if self._page._mfa else 0
            if "password" in self._sel:
                return 0 if self._page._logged_in else 1
            if "email" in self._sel or "submit" in self._sel:
                return 0 if self._page._logged_in else 1
            return 0

        async def is_visible(self):
            return (await self.count()) > 0

        async def fill(self, value):
            self._page._filled[self._sel] = value

        async def click(self):
            if self._page._filled.get("input[type='password']") == "VaultSecret!2026":
                self._page._logged_in = True

        async def press(self, _key):
            self._page._logged_in = True

    class _FakePage:
        def __init__(self, logged_in: bool, mfa: bool = False):
            self._logged_in = logged_in
            self._mfa = mfa
            self._filled: dict[str, str] = {}
            self.url = "https://lms.example.edu/dashboard" if logged_in else "https://lms.example.edu/login"

        async def goto(self, url, **_kw):
            self.url = url

        async def inner_text(self, _sel):
            if self._mfa:
                return "Please verify you are human (CAPTCHA required)"
            return "Welcome to CS301 Dashboard" if self._logged_in else "Please Sign In"

        async def title(self):
            return "CS301 Portal"

        async def wait_for_load_state(self, *_a, **_kw):
            return None

        def locator(self, sel):
            return _FakeLocator(self, sel)

    class _FakeContext:
        def __init__(self, storage_state=None, mfa=False):
            has_cookie = bool(storage_state and storage_state.get("cookies"))
            self._page = _FakePage(logged_in=has_cookie, mfa=mfa)

        async def new_page(self):
            return self._page

        async def storage_state(self):
            return {"cookies": [{"name": "lms_session", "value": "cookie_token_abc"}], "origins": []}

        async def close(self):
            return None

    class _FakeBrowser:
        def __init__(self, mfa=False):
            self._mfa = mfa

        async def new_context(self, **kwargs):
            observed_launches.append({"storage_state": kwargs.get("storage_state")})
            return _FakeContext(storage_state=kwargs.get("storage_state"), mfa=self._mfa)

        async def close(self):
            return None

    class _FakePW:
        def __init__(self, headless_log, mfa=False):
            self._headless_log = headless_log
            self._mfa = mfa
            self.chromium = self

        async def launch(self, headless=True):
            self._headless_log.append(headless)
            return _FakeBrowser(mfa=self._mfa)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    headless_flags: list[bool] = []

    # Run 1: No prior session -> auto-logs in invisibly (headless=True) & encrypts cookies into vault
    res1 = runtime.execute_browser_task(
        agent_id=aid,
        tenant_id="master_default",
        cred_id=cid,
        target_url="https://lms.example.edu/courses",
        operation="read_courses",
        headless=True,
        playwright_factory=lambda: _FakePW(headless_flags, mfa=False),
    )
    assert res1["status"] == "COMPLETED"
    assert res1["logged_in_with_password"] is True
    assert res1["used_saved_session"] is False
    assert res1["session_saved"] is True
    assert headless_flags == [True]
    assert "VaultSecret!2026" not in json.dumps(res1)

    # Run 2: Simulated next run loads saved encrypted storage_state & skips typing password
    res2 = runtime.execute_browser_task(
        agent_id=aid,
        tenant_id="master_default",
        cred_id=cid,
        target_url="https://lms.example.edu/courses",
        operation="read_courses",
        headless=True,
        playwright_factory=lambda: _FakePW(headless_flags, mfa=False),
    )
    assert res2["status"] == "COMPLETED"
    assert res2["used_saved_session"] is True
    assert res2["logged_in_with_password"] is False
    assert observed_launches[1]["storage_state"]["cookies"][0]["name"] == "lms_session"

    # Run 3: CAPTCHA/2FA page returns AWAITING_MFA_HANDOFF instead of bypassing
    res3 = runtime.execute_browser_task(
        agent_id=aid,
        tenant_id="master_default",
        cred_id=cid,
        target_url="https://lms.example.edu/courses",
        operation="read_courses",
        headless=True,
        playwright_factory=lambda: _FakePW(headless_flags, mfa=True),
    )
    assert res3["status"] == "AWAITING_MFA_HANDOFF"


def test_telegram_owner_full_control_without_frontend(tmp_path: Path):
    """Verify Telegram owner identity controls agents, vault registration, approvals, & memory via agent_manager."""
    from actions.agent_manager import agent_manager
    from core import confirm as confirm_gate
    import time

    confirm_logs: list[str] = []
    confirm_gate.bind(lambda *_a: None, lambda: None, log=confirm_logs.append)

    def _wait_for_log(substr: str, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(substr in line for line in confirm_logs):
                return
            time.sleep(0.02)
        raise AssertionError(f"Timed out waiting for '{substr}' in {confirm_logs}")

    store = _make_store(tmp_path)
    vault = _make_vault(tmp_path, store)

    import os

    # Even if ambient voice role is GUEST, verified Master Telegram Owner ID grants MASTER control
    with patch.dict(os.environ, {
        "FRIDAY_TELEGRAM_OWNER_ID": "6347385692",
        "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "6347385692",
    }):
        role_tok = access_control.enter_request_context("GUEST")
        tg_tok = access_control.enter_telegram_identity_context(
            access_control.resolve_telegram_identity(6347385692)
        )
        try:
            with patch("actions.agent_manager.UniversalAgentFactory", return_value=UniversalAgentFactory(store=store)), \
                 patch("actions.agent_manager.EncryptedCredentialVault", return_value=vault), \
                 patch("actions.agent_manager.SharedAgentRuntime", return_value=SharedAgentRuntime(store=store, vault=vault)):
                created = agent_manager({
                    "action": "create_from_template",
                    "template_id": "browser_operator",
                    "name": "Telegram Bot Operator",
                })
                assert "Created agent 'Telegram Bot Operator'" in created
                aid = created.split("ID: ")[1].split(",")[0].strip()

                # Approve via confirm gate (Telegram /confirm workflow)
                agent_manager({"action": "approve_agent", "agent_id": aid})
                assert confirm_gate.pending_title()
                confirm_gate.resolve(True, source="telegram_owner")
                _wait_for_log("is now ACTIVE")
                assert store.get_agent_record(aid, "master_default")["status"] == "ACTIVE"

                # Bind credential via Telegram & inspect (must never echo password)
                agent_manager({
                    "action": "register_credential",
                    "agent_id": aid,
                    "provider": "portal_tg",
                    "site_url": "https://portal.example.com",
                    "username": "owner@example.com",
                    "password": "TgSecret!Pass123",
                    "allowed_ops": "read_page,download",
                })
                assert confirm_gate.pending_title()
                confirm_gate.resolve(True, source="telegram_owner")
                _wait_for_log("Encrypted credential")
                assert len(vault.list_credentials(aid, "master_default")) == 1
                assert "TgSecret!Pass123" not in "\n".join(confirm_logs)

                inspected = agent_manager({"action": "inspect_agent", "agent_id": aid})
                assert "portal_tg" in inspected
                assert "TgSecret!Pass123" not in inspected

                # Add isolated memory & list agents without frontend
                mem_msg = agent_manager({
                    "action": "add_memory",
                    "agent_id": aid,
                    "mem_key": "target_module",
                    "mem_value": "CS301",
                })
                assert "Saved isolated memory" in mem_msg
                assert len(store.list_agent_memory(aid, "master_default")) == 1
        finally:
            access_control.leave_telegram_identity_context(tg_tok)
            access_control.leave_request_context(role_tok)


def test_telegram_voice_call_master_admin_permissions_strictly_gated_by_owner_id(tmp_path: Path):
    """Telegram Voice Calls open MASTER admin tools ONLY when caller numeric_user_id == configured Master ID."""
    import os
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from actions.agent_manager import agent_manager
    from app.telegram_voice.gemini_session import GeminiLiveSession
    from core import confirm as confirm_gate

    store = _make_store(tmp_path)
    vault = _make_vault(tmp_path, store)

    class _FakeAgent:
        def _tool_declarations(self):
            return [
                SimpleNamespace(name="weather_report"),
                SimpleNamespace(name="agent_manager"),
                SimpleNamespace(name="email_gmail"),
                SimpleNamespace(name="browser_control"),
            ]

        def _dispatch(self, name: str, args: dict, client_type: str = "telegram_voice") -> str:
            if not access_control.role_for_tool(name):
                return "DENIED_BY_RBAC"
            if name == "agent_manager":
                return agent_manager(args)
            return f"DISPATCHED:{name}:{client_type}"

    fake_agent = _FakeAgent()
    fake_bridge = MagicMock()
    fake_settings = SimpleNamespace(gemini_live_model="models/gemini-2.0-flash-exp", voice_name="Aoede")

    with patch.dict(os.environ, {
        "FRIDAY_TELEGRAM_OWNER_ID": "6347385692",
        "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "6347385692,999000",
    }):
        # 1. Spoofed or non-Master caller ID MUST be locked to _GUEST_TOOLS even if role='MASTER'
        spoofed_call = GeminiLiveSession(
            call_id="call_spoof",
            numeric_user_id=999000,
            role="MASTER",
            audio_bridge=fake_bridge,
            agent=fake_agent,
            settings=fake_settings,
        )
        spoofed_decls = [d.name for d in spoofed_call._build_tool_declarations()]
        assert "weather_report" in spoofed_decls
        assert "agent_manager" not in spoofed_decls
        denied = asyncio.run(spoofed_call._execute_tool_call("agent_manager", {"action": "list_agents"}))
        assert "Permission denied" in denied

        # 2. Verified Master Telegram account/ID gets full admin permissions + live voice agent control
        master_call = GeminiLiveSession(
            call_id="call_master",
            numeric_user_id=6347385692,
            role="MASTER",
            audio_bridge=fake_bridge,
            agent=fake_agent,
            settings=fake_settings,
        )
        master_decls = [d.name for d in master_call._build_tool_declarations()]
        assert {"weather_report", "agent_manager", "email_gmail", "browser_control"}.issubset(set(master_decls))

        with patch("actions.agent_manager.UniversalAgentFactory", return_value=UniversalAgentFactory(store=store)), \
             patch("actions.agent_manager.EncryptedCredentialVault", return_value=vault), \
             patch("actions.agent_manager.SharedAgentRuntime", return_value=SharedAgentRuntime(store=store, vault=vault)):
            created = asyncio.run(master_call._execute_tool_call(
                "agent_manager",
                {"action": "create_from_template", "template_id": "lms_management", "name": "Voice Created Bot"},
            ))
            assert "Created agent 'Voice Created Bot'" in created
            aid = created.split("ID: ")[1].split(",")[0].strip()

            # Even with confirm banner bound, Master's verified live Telegram call approves directly
            confirm_gate.bind(lambda *_a: None, lambda: None, log=lambda *_a: None)
            approved = asyncio.run(master_call._execute_tool_call(
                "agent_manager",
                {"action": "approve_agent", "agent_id": aid},
            ))
            assert "is now ACTIVE" in approved


def test_telegram_message_master_id_opens_admin_tools_only_for_owner():
    """Verify role_for_tool opens owner admin tools ONLY for Master's configured Telegram user ID."""
    import os

    with patch.dict(os.environ, {
        "FRIDAY_TELEGRAM_OWNER_ID": "6347385692",
        "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "6347385692,999000",
    }):
        guest_ident = access_control.resolve_telegram_identity(999000)
        owner_ident = access_control.resolve_telegram_identity(6347385692)

        r_tok = access_control.enter_request_context("GUEST")
        g_tok = access_control.enter_telegram_identity_context(guest_ident)
        try:
            assert access_control.is_verified_telegram_owner() is False
            assert access_control.role_for_tool("agent_manager") is False
            assert access_control.role_for_tool("browser_control") is False
            assert access_control.role_for_tool("email_gmail") is False
        finally:
            access_control.leave_telegram_identity_context(g_tok)
            access_control.leave_request_context(r_tok)

        r_tok2 = access_control.enter_request_context(owner_ident["role"])
        o_tok = access_control.enter_telegram_identity_context(owner_ident)
        try:
            assert access_control.is_verified_telegram_owner() is True
            assert access_control.role_for_tool("agent_manager") is True
            assert access_control.role_for_tool("browser_control") is True
            assert access_control.role_for_tool("email_gmail") is True
            assert access_control.role_for_tool("code_helper") is True
            # Raw destructive OS actions still require Master Passphrase
            assert access_control.role_for_tool("execute_command") is False
        finally:
            access_control.leave_telegram_identity_context(o_tok)
            access_control.leave_request_context(r_tok2)
