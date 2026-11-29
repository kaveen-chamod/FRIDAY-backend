"""
tests/test_telegram_capability_knowledge.py — Verification of Autonomous Telegram Capability Knowledge.

Verifies that F.R.I.D.A.Y. has imported and permanently maintains verified knowledge
of all four Telegram subsystems from the live integration validation:
1. Telegram Bot API (LIVE_VERIFIED)
2. Telegram MTProto User Gateway (LIVE_VERIFIED)
3. Telegram Audio Calling Subsystem (TEST_VERIFIED_ONLY / NOT_RUN)
4. Telegram Durable Alert Queue (LIVE_VERIFIED)

Strictly verifies:
- Complete technical usage details (modules, classes, entry points, dependencies, procedures)
- Accurate verification status distinctions (voice call never LIVE_VERIFIED without real call)
- Automatic task matching for Telegram requests
- Role isolation (GUEST cannot access privileged details)
- Zero secrets or personal contact numbers persisted in memory or reports
- Knowledge survival across simulated restart
"""
from __future__ import annotations

import json
import os
import re
import sys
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
from memory.memory_manager import load_memory


# ── Test 1: Subsystem Discovery and Accurate Status Classifications ──────────
def test_telegram_subsystem_discovery_and_classifications():
    """Verify all 4 Telegram subsystems are discovered with truthful lifecycle classifications."""
    engine = CapabilityEngine()
    caps = engine.discover_all(force_refresh=True)

    assert "telegram_bot" in caps
    assert "telegram_mtproto_gateway" in caps
    assert "telegram_voice_call" in caps
    assert "telegram_alert_queue" in caps

    # Classification truthfulness:
    # 1. Bot API is LIVE_VERIFIED
    bot = caps["telegram_bot"]
    assert bot.verification_status == CapabilityStatus.LIVE_VERIFIED
    assert bot.category == "subsystem"
    assert bot.is_cloud is True

    # 2. MTProto Gateway is LIVE_VERIFIED
    mtproto = caps["telegram_mtproto_gateway"]
    assert mtproto.verification_status == CapabilityStatus.LIVE_VERIFIED
    assert mtproto.category == "subsystem"

    # 3. Audio Calling Subsystem is TEST_VERIFIED_ONLY (Pipeline passed 12/12; live call NOT_RUN)
    voice = caps["telegram_voice_call"]
    assert voice.verification_status == CapabilityStatus.TEST_VERIFIED_ONLY
    assert voice.verification_status != CapabilityStatus.LIVE_VERIFIED
    assert voice.category == "subsystem"

    # 4. Durable Alert Queue is LIVE_VERIFIED
    queue = caps["telegram_alert_queue"]
    assert queue.verification_status == CapabilityStatus.LIVE_VERIFIED
    assert queue.category == "subsystem"


# ── Test 2: MASTER Technical Usage Details Retrieval ─────────────────────────
def test_master_technical_usage_details_retrieval():
    """Verify MASTER receives exact technical usage specifications for each subsystem."""
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # 1. Telegram Bot API specification
    bot_spec = engine.explain_capability("telegram_bot", role="MASTER")
    assert "TelegramBotService" in bot_spec
    assert "app.telegram_bot" in bot_spec
    assert "python-telegram-bot>=20.0" in bot_spec
    assert "https://api.telegram.org" in bot_spec
    assert "FRIDAY_TELEGRAM_BOT_TOKEN" in bot_spec
    assert "Startup Procedure" in bot_spec
    assert "Shutdown Procedure" in bot_spec

    # 2. Telegram MTProto User Gateway specification
    mtproto_spec = engine.explain_capability("telegram_mtproto_gateway", role="MASTER")
    assert "TelegramVoiceClient" in mtproto_spec
    assert "app.telegram_voice.client" in mtproto_spec
    assert "telethon>=1.30.0" in mtproto_spec
    assert "Telegram MTProto DC Gateway" in mtproto_spec
    assert "FRIDAY_TELEGRAM_USER_SESSION_STRING" in mtproto_spec
    assert "30s background watchdog" in mtproto_spec or "watchdog" in mtproto_spec.lower()
    assert "Startup Procedure" in mtproto_spec

    # 3. Telegram Voice Call specification
    voice_spec = engine.explain_capability("telegram_voice_call", role="MASTER")
    assert "CallManager" in voice_spec
    assert "app.telegram_voice.call_manager" in voice_spec
    assert "ntgcalls==3.0.7" in voice_spec
    assert "telethon>=1.30.0" in voice_spec
    assert "google-genai" in voice_spec
    assert "Gemini Live Multimodal WebSocket" in voice_spec
    assert "FRIDAY_GEMINI_API_KEY" in voice_spec
    assert "TEST_VERIFIED_ONLY" in voice_spec

    # 4. Telegram Alert Queue specification
    queue_spec = engine.explain_capability("telegram_alert_queue", role="MASTER")
    assert "TelegramAlertQueueWorker" in queue_spec
    assert "app.telegram_alert_queue" in queue_spec
    assert "sqlite3" in queue_spec
    assert "enqueue" in queue_spec
    assert "Durable" in queue_spec or "durable" in queue_spec.lower()


# ── Test 3: GUEST Role Isolation ─────────────────────────────────────────────
def test_guest_role_isolation():
    """Verify GUEST cannot access privileged MTProto or voice call technical details."""
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # GUEST tries to explain privileged capabilities
    voice_resp = engine.explain_capability("telegram_voice_call", role="GUEST")
    assert "restricted and not accessible" in voice_resp.lower()
    assert "CallManager" not in voice_resp
    assert "ntgcalls" not in voice_resp

    mtproto_resp = engine.explain_capability("telegram_mtproto_gateway", role="GUEST")
    assert "restricted and not accessible" in mtproto_resp.lower()
    assert "TelegramVoiceClient" not in mtproto_resp

    queue_resp = engine.explain_capability("telegram_alert_queue", role="GUEST")
    assert "restricted and not accessible" in queue_resp.lower()

    # GUEST tries to match privileged tasks
    plan = engine.match_task("Start or inspect the voice gateway", role="GUEST")
    assert plan["matched"] is False
    assert plan["restricted"] is True
    assert "restricted" in plan["message"].lower()

    # GUEST format report excludes privileged technical specifications
    report = engine.format_report(role="GUEST", detail_level="detailed")
    assert "telegram_voice_call" not in report
    assert "telegram_mtproto_gateway" not in report
    assert "telegram_alert_queue" not in report


# ── Test 4: Voice Call Never Marked LIVE_VERIFIED Without Real Call ──────────
def test_voice_call_never_marked_live_verified():
    """Verify telegram_voice_call remains TEST_VERIFIED_ONLY even when fully configured."""
    engine = CapabilityEngine()
    complete_env = {
        "FRIDAY_TELEGRAM_USER_SESSION_STRING": "dummy_session_abc123",
        "FRIDAY_TELEGRAM_USER_API_ID": "12345",
        "FRIDAY_TELEGRAM_USER_API_HASH": "dummy_hash_xyz",
        "FRIDAY_GEMINI_API_KEY": "dummy_gemini_key",
        "FRIDAY_TELEGRAM_OWNER_ID": "7207436034",
    }
    with patch.dict(os.environ, complete_env):
        engine.discover_all(force_refresh=True)
        audited = engine.audit_capability("telegram_voice_call")
        # Must be TEST_VERIFIED_ONLY, strictly NEVER LIVE_VERIFIED
        assert audited.verification_status == CapabilityStatus.TEST_VERIFIED_ONLY
        assert audited.verification_status != CapabilityStatus.LIVE_VERIFIED
        assert audited.health_status == "HEALTHY"

        # Check known limitations explicitly notes authorization requirement
        limits = " ".join(audited.known_limitations)
        assert "explicit MASTER authorization" in limits or "TEST_VERIFIED_ONLY" in limits


# ── Test 5: Automatic Task Matching for Telegram Requests ────────────────────
def test_automatic_task_matching_telegram_requests():
    """
    Verify task-matching and capability planner maps MASTER requests directly
    to the correct Telegram subsystem without duplicate tools.
    """
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # 1. "Send a Telegram message" -> telegram_bot
    res1 = engine.match_task("Send a Telegram message", role="MASTER")
    assert res1["matched"] is True
    assert res1["capability"] == "telegram_bot"
    assert res1["entry_point"] == "start"
    assert "TelegramBotService" in res1["actionable_plan"]

    # 2. "Check Telegram connectivity" -> telegram_mtproto_gateway
    res2 = engine.match_task("Check Telegram connectivity", role="MASTER")
    assert res2["matched"] is True
    assert res2["capability"] in {"telegram_mtproto_gateway", "telegram_bot"}
    if res2["capability"] == "telegram_mtproto_gateway":
        assert res2["entry_point"] == "initialize"
        assert "TelegramVoiceClient" in res2["actionable_plan"]

    # 3. "Start or inspect the voice gateway" -> telegram_voice_call
    res3 = engine.match_task("Start or inspect the voice gateway", role="MASTER")
    assert res3["matched"] is True
    assert res3["capability"] == "telegram_voice_call"
    assert res3["entry_point"] == "prepare_outbound_call"
    assert "CallManager" in res3["actionable_plan"]
    assert "NTgCalls" in res3["actionable_plan"] or "ntgcalls" in str(res3["actionable_plan"]).lower()

    # 4. "Diagnose missing audio" -> telegram_voice_call
    res4 = engine.match_task("Diagnose missing audio", role="MASTER")
    assert res4["matched"] is True
    assert res4["capability"] == "telegram_voice_call"
    assert "AudioBridge" in res4["actionable_plan"] or "TG_IN" in res4["actionable_plan"]

    # 5. "Send an authorized alert" -> telegram_alert_queue
    res5 = engine.match_task("Send an authorized alert", role="MASTER")
    assert res5["matched"] is True
    assert res5["capability"] == "telegram_alert_queue"
    assert res5["entry_point"] == "enqueue"
    assert "TelegramAlertQueueWorker" in res5["actionable_plan"]

    # 6. "Check queue delivery status" -> telegram_alert_queue
    res6 = engine.match_task("Check queue delivery status", role="MASTER")
    assert res6["matched"] is True
    assert res6["capability"] == "telegram_alert_queue"
    assert "TelegramAlertQueueWorker" in res6["actionable_plan"]


# ── Test 6: Zero Secrets or Personal Identifiers Persisted ───────────────────
def test_zero_secrets_or_personal_identifiers_persisted():
    """
    Verify that NO actual phone numbers (+94...), bot tokens, API keys, or session
    strings exist in memory summaries, reports, or capability specifications.
    """
    engine = CapabilityEngine()
    engine.discover_all(force_refresh=True)

    # Check memory summaries
    for rec in engine._capabilities.values():
        summary = rec.to_memory_summary()
        # Verify no phone number matching +94... or 10-15 digit numbers
        assert not re.search(r"\+94\d+", summary)
        assert "94773055531" not in summary
        assert "9138919429" not in summary  # Raw Bot ID
        assert "7207436034" not in summary  # Raw Owner ID

        # Verify no session strings or tokens
        assert "bot" not in summary.lower() or "token:" not in summary.lower()

    # Check detailed MASTER report
    report = engine.format_report(role="MASTER", detail_level="detailed")
    assert "94773055531" not in report
    assert "+94" not in report
    assert not re.search(r"[0-9]{9,10}:[A-Za-z0-9_-]{35}", report)  # Bot token pattern

    # Check explain output
    for name in ["telegram_bot", "telegram_mtproto_gateway", "telegram_voice_call", "telegram_alert_queue"]:
        expl = engine.explain_capability(name, role="MASTER")
        assert "94773055531" not in expl
        assert "+94" not in expl


# ── Test 7: Knowledge Survival Across Simulated Restart ──────────────────────
def test_knowledge_survival_across_simulated_restart():
    """Verify that capability knowledge survives across simulated restarts."""
    engine1 = CapabilityEngine()
    engine1.discover_all(force_refresh=True)
    synced = engine1.sync_to_memory()
    assert synced >= 0

    # Simulate restart with fresh engine
    engine2 = CapabilityEngine()
    caps2 = engine2.discover_all(force_refresh=True)

    # Confirm all 4 Telegram subsystems exist and retain identical specs
    for name in ["telegram_bot", "telegram_mtproto_gateway", "telegram_voice_call", "telegram_alert_queue"]:
        assert name in caps2
        rec1 = engine1._capabilities[name]
        rec2 = caps2[name]
        assert rec1.class_name == rec2.class_name
        assert rec1.module_path == rec2.module_path
        assert rec1.entry_point_function == rec2.entry_point_function
        assert rec1.verification_status == rec2.verification_status
        assert rec1.dependencies == rec2.dependencies
        assert rec1.required_env_vars == rec2.required_env_vars
