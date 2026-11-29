"""
tests/test_capability_intelligence.py — Comprehensive unit and integration tests
for F.R.I.D.A.Y.'s Autonomous Capability Knowledge, Skill Awareness & Task Execution Intelligence.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import access_control
from app.capability_engine import (
    CapabilityEngine,
    CapabilityRecord,
    CapabilityStatus,
    _CORE_CAPABILITY_SPECS,
)
from core import security


# ── Test 1: Grounded Capability Usage Specifications ─────────────────────────
def test_grounded_capability_usage_specifications():
    """
    Verify that capabilities maintain complete, grounded usage specifications:
    entry points, module paths, supported tasks, required env vars, and procedures.
    """
    engine = CapabilityEngine()
    caps = engine.discover_all(force_refresh=True)

    # Core tool specification
    assert "schedule_reminder" in caps
    rem_rec = caps["schedule_reminder"]
    assert rem_rec.entry_point_function == "schedule_reminder"
    assert rem_rec.module_path == "app.agent"
    assert len(rem_rec.supported_tasks) >= 3
    assert "schedule reminder" in rem_rec.supported_tasks
    assert len(rem_rec.execution_procedure) >= 2
    assert rem_rec.expected_result != ""

    # Subsystem specification
    assert "telegram_voice_call" in caps
    voice_rec = caps["telegram_voice_call"]
    assert voice_rec.category == "subsystem"
    assert voice_rec.entry_point_function == "prepare_outbound_call"
    assert voice_rec.module_path == "app.telegram_voice.call_manager"
    assert "FRIDAY_TELEGRAM_USER_SESSION_STRING" in voice_rec.required_env_vars
    assert "FRIDAY_GEMINI_API_KEY" in voice_rec.required_env_vars
    assert "Telegram MTProto DC Gateway" in voice_rec.api_endpoints
    assert voice_rec.security_tier == security.TIER_DANGEROUS
    assert "MASTER" in voice_rec.permissions
    assert "GUEST" not in voice_rec.permissions

    # Action specification
    assert "battery_status" in caps
    bat_rec = caps["battery_status"]
    assert bat_rec.category == "action"
    assert bat_rec.entry_point_function in {"run", "execute"}
    assert bat_rec.module_path == "actions.battery_status"
    assert "battery status" in bat_rec.supported_tasks


# ── Test 2: Subsystem Discovery and Audit ─────────────────────────────────────
def test_subsystem_discovery_and_audit():
    """Verify integrated Friday subsystems are discovered and truthfully audited."""
    engine = CapabilityEngine()
    caps = engine.discover_all(force_refresh=True)

    assert "telegram_voice_call" in caps
    assert "telegram_bot" in caps
    assert "telegram_alert_queue" in caps

    # Audit telegram_voice_call with missing env vars
    voice_rec = caps["telegram_voice_call"]
    env_missing = {v: "" for v in voice_rec.required_env_vars}
    with patch.dict(os.environ, env_missing):
        engine.discover_all(force_refresh=True)
        audited = engine.audit_capability("telegram_voice_call")
        assert audited.category == "subsystem"
        # Should report configured and degraded due to missing session string
        assert audited.verification_status == CapabilityStatus.CONFIGURED
        assert audited.health_status == "DEGRADED"
        assert "Missing required environment variables" in str(audited.last_error)

    # Audit telegram_voice_call with all required env vars configured
    complete_env = {
        "FRIDAY_TELEGRAM_USER_SESSION_STRING": "dummy_session",
        "FRIDAY_TELEGRAM_USER_API_ID": "12345",
        "FRIDAY_TELEGRAM_USER_API_HASH": "dummy_hash",
        "FRIDAY_GEMINI_API_KEY": "dummy_gemini",
        "FRIDAY_TELEGRAM_OWNER_ID": "99999",
    }
    with patch.dict(os.environ, complete_env):
        engine.discover_all(force_refresh=True)
        audited_ready = engine.audit_capability("telegram_voice_call")
        assert audited_ready.verification_status == CapabilityStatus.TEST_VERIFIED_ONLY
        assert audited_ready.verification_status != CapabilityStatus.LIVE_VERIFIED
        assert audited_ready.health_status == "HEALTHY"
        assert audited_ready.last_error is None


# ── Test 3: Environment and Configuration Awareness (No Secret Leakage) ──────
def test_environment_and_config_awareness_no_secret_leak():
    """
    Verify environment variable presence checking without exposing secret values.
    STRICTLY verifies no passwords, tokens, or values appear in output.
    """
    fake_token = "SECRET_SUPER_CONFIDENTIAL_TOKEN_XYZ123"
    env_mock = {
        "FRIDAY_TELEGRAM_BOT_TOKEN": fake_token,
        "FRIDAY_GEMINI_API_KEY": "AIzaSy_FAKE_SECRET_KEY_abc456",
    }
    with patch.dict(os.environ, env_mock):
        engine = CapabilityEngine()
        status = engine.check_environment_and_config()

        assert "total_required_vars" in status
        assert "configured_count" in status
        assert "missing_count" in status
        assert "configured_vars" in status
        assert "missing_vars" in status
        assert "connected_apis" in status
        assert "missing_by_capability" in status

        assert "FRIDAY_TELEGRAM_BOT_TOKEN" in status["configured_vars"]
        assert "FRIDAY_GEMINI_API_KEY" in status["configured_vars"]

        # Serialization check: Verify secret values NEVER appear anywhere in dict or json dump
        status_json = json.dumps(status)
        assert fake_token not in status_json
        assert "AIzaSy_FAKE_SECRET_KEY" not in status_json


# ── Test 4: Task-to-Capability Matching for Known Tasks ───────────────────────
def test_task_to_capability_matching_known_tasks():
    """Verify natural-language tasks are accurately matched to verified capabilities."""
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # 1. Telegram voice call
    plan_voice = engine.match_task("make a telegram voice call to Master", role="MASTER")
    assert plan_voice["matched"] is True
    assert plan_voice["capability"] == "telegram_voice_call"
    assert plan_voice["module_path"] == "app.telegram_voice.call_manager"
    assert plan_voice["entry_point"] == "prepare_outbound_call"
    assert len(plan_voice["execution_procedure"]) >= 3
    assert "actionable_plan" in plan_voice

    # 2. System Status check
    plan_sys = engine.match_task("check cpu usage and memory", role="MASTER")
    assert plan_sys["matched"] is True
    assert plan_sys["capability"] == "system_status"
    assert plan_sys["module_path"] == "app.agent"
    assert plan_sys["entry_point"] == "system_status"

    # 3. Schedule reminder
    plan_rem = engine.match_task("schedule a reminder for 5pm tomorrow", role="MASTER")
    assert plan_rem["matched"] is True
    assert plan_rem["capability"] == "schedule_reminder"

    # 4. Web search
    plan_search = engine.match_task("search online for latest news", role="MASTER")
    assert plan_search["matched"] is True
    assert plan_search["capability"] == "web_search"


# ── Test 5: Missing Capability Handling: MASTER vs GUEST ─────────────────────
def test_missing_capability_handling():
    """
    Verify unknown/unsupported tasks:
    - Never hallucinate non-existent tools.
    - Propose stage_tool_proposal workflow for MASTER.
    - Inform GUEST politely without exposing internal dev tools.
    """
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    unsupported_task = "synthesize quantum graviton beam simulation"

    # For MASTER: investigates and suggests tool development
    master_res = engine.match_task(unsupported_task, role="MASTER")
    assert master_res["matched"] is False
    assert master_res["investigated"] is True
    assert master_res["suggested_action"] == "stage_tool_proposal"
    assert master_res["requires_master_passphrase"] is True
    assert "stage_tool_proposal" in master_res["message"]
    assert "Master Passphrase" in master_res["message"]

    # For GUEST: returns unavailable without revealing tool fabrication
    guest_res = engine.match_task(unsupported_task, role="GUEST")
    assert guest_res["matched"] is False
    assert guest_res["investigated"] is False
    assert "stage_tool_proposal" not in guest_res["message"]
    assert "restricted to MASTER" in guest_res["message"]


# ── Test 6: Task Matching Role Isolation (GUEST Blocked from Privileged) ──────
def test_task_matching_role_isolation():
    """Verify GUEST cannot generate execution plans for privileged/dangerous capabilities."""
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # 1. Telegram voice call (Privileged to MASTER)
    guest_voice = engine.match_task("make a telegram voice call", role="GUEST")
    assert guest_voice["matched"] is False
    assert guest_voice["restricted"] is True
    assert guest_voice["capability"] == "telegram_voice_call"
    assert "restricted and not accessible for role 'GUEST'" in guest_voice["message"]

    # 2. Open desktop app (Privileged to MASTER)
    guest_app = engine.match_task("launch application notepad", role="GUEST")
    assert guest_app["matched"] is False
    assert guest_app["restricted"] is True
    assert "restricted and not accessible for role 'GUEST'" in guest_app["message"]

    # 3. Schedule reminder (Permitted to GUEST)
    guest_rem = engine.match_task("schedule reminder for tea", role="GUEST")
    assert guest_rem["matched"] is True
    assert guest_rem["restricted"] is False
    assert guest_rem["capability"] == "schedule_reminder"


# ── Test 7: Natural Language Queries from MASTER ─────────────────────────────
def test_natural_language_queries_master():
    """Verify Friday accurately answers the canonical natural language MASTER questions."""
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # 1. "What can you do?"
    res_what = engine.query_capabilities("What can you do?", role="MASTER")
    assert "F.R.I.D.A.Y. Capability Report" in res_what
    assert "Core System Tools" in res_what

    # 2. "Can you make Telegram voice calls?"
    res_tg = engine.query_capabilities("Can you make Telegram voice calls?", role="MASTER")
    assert "telegram_voice_call" in res_tg
    assert "prepare_outbound_call" in res_tg
    assert "app.telegram_voice.call_manager" in res_tg
    assert "Telegram MTProto DC Gateway" in res_tg

    # 3. "Can you control my PC?"
    res_pc = engine.query_capabilities("Can you control my PC?", role="MASTER")
    assert "control pc" in res_pc.lower() or "computer_control" in res_pc or "desktop" in res_pc.lower()

    # 4. "Which APIs are connected?"
    res_apis = engine.query_capabilities("Which APIs are connected?", role="MASTER")
    assert "API" in res_apis

    # 5. "What configuration is missing?"
    res_missing = engine.query_capabilities("What configuration is missing?", role="MASTER")
    assert "environment variables" in res_missing.lower() or "configured" in res_missing.lower()

    # 6. "Why did this task fail?"
    res_fail = engine.query_capabilities("Why did this task fail?", role="MASTER")
    assert "environment variables" in res_fail.lower()
    assert "network" in res_fail.lower()
    assert "RBAC" in res_fail

    # 7. "Can you build the missing capability?"
    res_build = engine.query_capabilities("Can you build the missing capability?", role="MASTER")
    assert "stage_tool_proposal" in res_build
    assert "Master Passphrase" in res_build

    # 8. "How do you perform schedule reminder?"
    res_how = engine.query_capabilities("How do you perform schedule reminder?", role="MASTER")
    assert "schedule_reminder" in res_how


# ── Test 8: Capability Explanation (explain_capability) ──────────────────────
def test_explain_capability_specifications():
    """Verify explain_capability formats a complete usage specification."""
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # Master explanation of telegram_voice_call
    spec_text = engine.explain_capability("telegram_voice_call", role="MASTER")
    assert "telegram_voice_call" in spec_text
    assert "prepare_outbound_call" in spec_text
    assert "app.telegram_voice.call_manager" in spec_text
    assert "Telegram MTProto DC Gateway" in spec_text
    assert "Execution Procedure:" in spec_text
    assert "Error Handling:" in spec_text

    # Guest explanation of telegram_voice_call is blocked
    guest_spec = engine.explain_capability("telegram_voice_call", role="GUEST")
    assert "restricted and not accessible for role 'GUEST'" in guest_spec

    # Guest explanation of schedule_reminder is allowed
    guest_rem_spec = engine.explain_capability("schedule_reminder", role="GUEST")
    assert "schedule_reminder" in guest_rem_spec
    assert "Execution Procedure:" in guest_rem_spec


# ── Test 9: Execution Efficiency & Caching ───────────────────────────────────
def test_execution_efficiency_and_caching():
    """Verify capability caching prevents redundant disk scans and AST parsing."""
    engine = CapabilityEngine()

    # First discovery
    t0 = time.perf_counter()
    caps1 = engine.discover_all(force_refresh=True)
    t1 = time.perf_counter()
    dur_first = t1 - t0

    # Second discovery (cached)
    t2 = time.perf_counter()
    caps2 = engine.discover_all(force_refresh=False)
    t3 = time.perf_counter()
    dur_cached = t3 - t2

    assert len(caps1) == len(caps2)
    # Cached run should be virtually instantaneous (< 0.05s)
    assert dur_cached < 0.05 or dur_cached < dur_first


# ── Test 10: Agent Core Tool Dispatch for plan_task_execution ────────────────
def test_agent_core_tool_dispatch_plan_task_execution():
    """Verify FridayAgent dispatches plan_task_execution tool to CapabilityEngine.match_task."""
    from app.agent import FridayAgent

    mock_bridge = MagicMock()
    with patch("app.agent._api_key", return_value="dummy_key_12345"), \
         patch("google.genai.Client"):
        agent = FridayAgent(bridge=mock_bridge)
        agent.capability_engine.discover_all(force_refresh=True)

        # Dispatch as MASTER
        tokens = access_control.enter_request_context("MASTER")
        try:
            raw_res = agent._dispatch_core_tool("plan_task_execution", {"task_description": "check system status"})
            res = json.loads(raw_res)
            assert res["matched"] is True
            assert res["capability"] == "system_status"
            assert res["role"] == "MASTER"
            assert "actionable_plan" in res
        finally:
            access_control.leave_request_context(tokens)

        # Dispatch as GUEST requesting privileged capability
        tokens = access_control.enter_request_context("GUEST")
        try:
            raw_guest_res = agent._dispatch_core_tool("plan_task_execution", {"task_description": "make a telegram voice call"})
            guest_res = json.loads(raw_guest_res)
            assert guest_res["matched"] is False
            assert guest_res["restricted"] is True
            assert "restricted and not accessible for role 'GUEST'" in guest_res["message"]
        finally:
            access_control.leave_request_context(tokens)
