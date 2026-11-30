"""Tests for outbound Telegram voice call action, purpose prompting, target resolution, and /confirm UX."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import access_control
from app.telegram_bot import TelegramBotService
from app.telegram_voice.call_manager import CallManager
from app.telegram_voice.config import TelegramVoiceSettings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.guest_registry import GuestRegistry
from actions.make_voice_call import TOOL as MAKE_CALL_TOOL, make_voice_call
from core import confirm as confirm_gate
from core.action_loader import discover_actions
from memory.persistence import PersistenceStore


@pytest.fixture(autouse=True)
def _reset_confirm_and_active_manager():
    confirm_gate.resolve(False, source="test_reset")
    prev_show = confirm_gate._show_cb
    prev_hide = confirm_gate._hide_cb
    prev_log = confirm_gate._log_cb
    prev_cm = CallManager._active_call_manager
    confirm_gate.bind(show=lambda title, detail: None, hide=lambda: None, log=lambda msg: None)
    yield
    confirm_gate.resolve(False, source="test_cleanup")
    confirm_gate.bind(show=prev_show, hide=prev_hide, log=prev_log)
    CallManager._active_call_manager = prev_cm


def _make_manager(tmp_path: Path, *, owner_id: int = 111222333, telethon_client=None):
    settings = TelegramVoiceSettings(
        api_id=12345,
        api_hash="hash123",
        phone_number="",
        session_string="sess",
        session_file_path=tmp_path / "tg.session",
        max_call_seconds=3600,
        max_concurrent_calls=1,
        max_calls_per_user_hour=10,
        max_calls_per_day=50,
        is_configured=True,
    )
    store = PersistenceStore(tmp_path / "voice_calls.db")
    registry = GuestRegistry(store=store)
    adapter = MagicMock()
    adapter.is_initialized = True
    adapter.create_p2p_call = MagicMock(return_value=True)
    adapter.init_exchange = MagicMock(return_value=b"\x01" * 32)
    adapter.is_call_active = MagicMock(return_value=False)

    cm = CallManager(
        settings=settings,
        telethon_client=telethon_client,
        ntgcalls_adapter=adapter,
        guest_registry=registry,
        persistence_store=store,
    )
    CallManager._active_call_manager = cm
    return cm, settings, adapter


def test_action_loader_discovers_make_voice_call():
    actions_dir = Path(__file__).resolve().parents[1] / "actions"
    registry = discover_actions(actions_dir, reserved_names=set(), logger=lambda m: None)
    assert registry.has("make_voice_call")
    assert MAKE_CALL_TOOL["name"] == "make_voice_call"


def test_access_control_allows_make_voice_call_only_for_master_or_tg_owner():
    t_guest = access_control.enter_request_context("GUEST")
    try:
        assert access_control.role_for_tool("make_voice_call") is False
    finally:
        access_control.leave_request_context(t_guest)

    t_mother = access_control.enter_request_context("MOTHER")
    try:
        assert access_control.role_for_tool("make_voice_call") is False
    finally:
        access_control.leave_request_context(t_mother)

    t_master = access_control.enter_request_context("MASTER")
    try:
        assert access_control.role_for_tool("make_voice_call") is True
    finally:
        access_control.leave_request_context(t_master)

    t_father = access_control.enter_request_context("FATHER")
    t_tg = access_control.enter_telegram_identity_context(
        {
            "profile_id": "master_owner",
            "name": "Sir",
            "role": "FATHER",
            "enrolled_role": "MASTER",
            "is_owner": True,
            "telegram_user_id": 111222333,
            "channel": "telegram",
        }
    )
    try:
        assert access_control.role_for_tool("make_voice_call") is True
    finally:
        access_control.leave_telegram_identity_context(t_tg)
        access_control.leave_request_context(t_father)


def test_make_voice_call_denies_guest_and_prepares_for_tg_owner(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    cm, _, _ = _make_manager(tmp_path, owner_id=111222333)
    cm.prepare_outbound_call = MagicMock(
        return_value={
            "authorized": True,
            "caller_user_id": 111222333,
            "target_user_id": 111222333,
            "purpose": "Remind Sir about 5pm meeting",
            "req_id": "tg_call_test123",
            "confirmation_message": "[CONFIRMATION_PENDING] Put on screen",
        }
    )

    t_guest = access_control.enter_request_context("GUEST")
    try:
        denied = make_voice_call(target="me", purpose="hi")
        assert "Permission denied" in denied
    finally:
        access_control.leave_request_context(t_guest)

    t_father = access_control.enter_request_context("FATHER")
    t_tg = access_control.enter_telegram_identity_context(
        {
            "profile_id": "master_owner",
            "role": "FATHER",
            "enrolled_role": "MASTER",
            "is_owner": True,
            "telegram_user_id": 111222333,
        }
    )
    try:
        out = make_voice_call(target="me", purpose="Remind Sir about 5pm meeting")
        assert "[CONFIRMATION_PENDING]" in out
        assert "/confirm" in out
        cm.prepare_outbound_call.assert_called_once()
        call_kw = cm.prepare_outbound_call.call_args.kwargs
        assert call_kw["caller_user_id"] == 111222333
        assert call_kw["target_user_id"] == 111222333
        assert call_kw["purpose"] == "Remind Sir about 5pm meeting"
    finally:
        access_control.leave_telegram_identity_context(t_tg)
        access_control.leave_request_context(t_father)


def test_resolve_target_user_id_supports_me_id_username_phone_and_rejects_bots(tmp_path: Path):
    async def _run():
        async def fake_get_entity(query):
            if query == "@friend":
                return SimpleNamespace(id=555666777, first_name="Friend", bot=False)
            if query == "+94771234567":
                return SimpleNamespace(id=888999000, first_name="Kamal", bot=False)
            if query == "@mybot":
                return SimpleNamespace(id=999111222, first_name="Bot", bot=True)
            raise ValueError("Cannot find entity")

        telethon = MagicMock()
        telethon.get_entity = AsyncMock(side_effect=fake_get_entity)
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)

        assert await cm.resolve_target_user_id("me", 111222333) == 111222333
        assert await cm.resolve_target_user_id("444555666", 111222333) == 444555666
        assert await cm.resolve_target_user_id("@friend", 111222333) == 555666777
        assert await cm.resolve_target_user_id("0771234567", 111222333) == 888999000

        with pytest.raises(ValueError, match="bot"):
            await cm.resolve_target_user_id("@mybot", 111222333)

        with pytest.raises(ValueError, match="carrier/PSTN"):
            await cm.resolve_target_user_id("+15550000000", 111222333)

    asyncio.run(_run())


def test_gemini_session_includes_outbound_mission_in_instruction(tmp_path: Path):
    _, settings, _ = _make_manager(tmp_path)
    bridge = MagicMock()
    gs = GeminiLiveSession(
        call_id="call_test",
        numeric_user_id=111222333,
        role="MASTER",
        audio_bridge=bridge,
        settings=settings,
        outbound_purpose="Ask Sir whether to start the deployment now and hang up once confirmed",
    )
    instr = gs._build_system_instruction()
    assert "[OUTBOUND CALL MISSION]" in instr
    assert "start the deployment now" in instr
    assert "hangup_voice_call" in instr
    assert "NEVER open with 'How can I assist you?'" in instr
    assert "LIGHT HUMOR" in instr


def test_gemini_session_trigger_outbound_greeting_runs_once():
    async def _run():
        bridge = MagicMock()
        gs = GeminiLiveSession(
            call_id="call_greet",
            numeric_user_id=111222333,
            role="MASTER",
            audio_bridge=bridge,
            outbound_purpose="Remind Sir to drink water",
        )
        fake_live = MagicMock()
        fake_live.send_client_content = AsyncMock()
        gs._session = fake_live
        gs._is_active = True

        first = await gs.trigger_outbound_greeting()
        second = await gs.trigger_outbound_greeting()

        assert first is True
        assert second is False
        fake_live.send_client_content.assert_awaited_once()
        call_kwargs = fake_live.send_client_content.call_args.kwargs
        assert call_kwargs["turn_complete"] is True
        prompt_sent = call_kwargs["turns"].parts[0].text
        assert "Remind Sir to drink water" in prompt_sent
        assert "DO NOT say 'How can I assist you?'" in prompt_sent
        assert "joke" in prompt_sent.lower()

    asyncio.run(_run())


def test_initiated_outbound_call_passes_purpose_and_greets_on_connected(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    async def _run():
        telethon = AsyncMock(return_value=SimpleNamespace(phone_call=SimpleNamespace(id=77, access_hash=88)))
        telethon.get_input_entity = AsyncMock(return_value="input_user")
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm._event_loop = asyncio.get_running_loop()
        cm._get_dh_config = AsyncMock(return_value={"g": 3, "p": b"\x02" * 256, "random": b"\x03" * 32})

        created_sessions = []

        def fake_factory(**kwargs):
            gs = MagicMock()
            gs.outbound_purpose = kwargs.get("outbound_purpose", "")
            gs.start = AsyncMock(return_value=True)
            gs.close = AsyncMock()
            gs.trigger_outbound_greeting = AsyncMock(return_value=True)
            created_sessions.append(gs)
            return gs

        cm.gemini_session_factory = fake_factory
        prepared = cm.prepare_outbound_call(
            caller_user_id=111222333,
            target_user_id=111222333,
            purpose="Deliver today's weather briefing",
        )
        session = await cm.initiate_confirmed_outbound_call(
            target_user_id=111222333,
            req_id=prepared["req_id"],
            purpose="",
        )

        assert session.outbound_purpose == "Deliver today's weather briefing"
        assert len(created_sessions) == 1
        assert created_sessions[0].outbound_purpose == "Deliver today's weather briefing"

        session.state = "CONNECTING"
        session.streams_configured = True
        cm._on_adapter_connection_change(111222333, "CONNECTED")
        await asyncio.sleep(0.05)

        assert session.state == "ACTIVE"
        assert session.outbound_greeting_sent is True
        created_sessions[0].trigger_outbound_greeting.assert_awaited_once()

        await cm._cleanup_session(
            111222333,
            expected_call_id=session.call_id,
            status="COMPLETED",
            reason="TEST_DONE",
        )

    asyncio.run(_run())


def test_telegram_bot_confirm_and_cancel_commands_enforce_owner_only(monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
        monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333,999888777")

        bot = TelegramBotService(agent=MagicMock())
        bot._allowed_user_ids = frozenset({111222333, 999888777})

        executed = []
        confirm_gate.request(
            key="sec-tg_outbound_call_111222333_test",
            title="Telegram Outbound Call to 111222333",
            detail="Purpose: Test call",
            run=lambda: (executed.append("called") or "Initiating"),
        )

        owner_id = {"is_owner": True, "enrolled_role": "MASTER"}
        guest_id = {"is_owner": False, "enrolled_role": "GUEST"}
        assert "/confirm" in bot._append_pending_confirmation_notice("Ok Sir", owner_id)
        assert "/confirm" not in bot._append_pending_confirmation_notice("Hello", guest_id)

        guest_msg = MagicMock()
        guest_msg.reply_text = AsyncMock()
        guest_update = SimpleNamespace(
            effective_message=guest_msg,
            effective_chat=SimpleNamespace(id=999888777, type="private"),
            effective_user=SimpleNamespace(id=999888777),
        )
        await bot._handle_confirm_command(guest_update, None)
        assert "Access denied" in guest_msg.reply_text.call_args[0][0]
        assert confirm_gate.pending_title() == "Telegram Outbound Call to 111222333"
        assert executed == []

        owner_msg = MagicMock()
        owner_msg.reply_text = AsyncMock()
        owner_update = SimpleNamespace(
            effective_message=owner_msg,
            effective_chat=SimpleNamespace(id=111222333, type="private"),
            effective_user=SimpleNamespace(id=111222333),
        )
        await bot._handle_confirm_command(owner_update, None)
        await asyncio.sleep(0.05)

        assert "Confirmed:" in owner_msg.reply_text.call_args[0][0]
        assert executed == ["called"]
        assert confirm_gate.pending_title() == ""

    asyncio.run(_run())


def test_outbound_confirm_call_rpc_response_initiates_p2p_immediately(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    from telethon.tl.types import (
        PhoneCall,
        PhoneCallAccepted,
        PhoneCallProtocol,
        PhoneConnection,
        UpdatePhoneCall,
    )

    async def _run():
        proto = PhoneCallProtocol(
            udp_p2p=True,
            udp_reflector=True,
            min_layer=65,
            max_layer=92,
            library_versions=["13.0.0"],
        )
        returned_phone_call = PhoneCall(
            id=77,
            access_hash=88,
            date=0,
            admin_id=111222333,
            participant_id=111222333,
            g_a_or_b=b"\x04" * 256,
            key_fingerprint=123456,
            protocol=proto,
            connections=[
                PhoneConnection(
                    id=1,
                    ip="149.154.167.50",
                    ipv6="::",
                    port=500,
                    peer_tag=b"\x00" * 16,
                )
            ],
            start_date=0,
            p2p_allowed=True,
        )

        async def fake_telethon(req):
            name = type(req).__name__
            if name == "RequestCallRequest":
                return SimpleNamespace(phone_call=SimpleNamespace(id=77, access_hash=88))
            if name == "ConfirmCallRequest":
                return SimpleNamespace(phone_call=returned_phone_call)
            return SimpleNamespace()

        telethon = AsyncMock(side_effect=fake_telethon)
        telethon.get_input_entity = AsyncMock(return_value="input_user")
        cm, _, adapter = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm._event_loop = asyncio.get_running_loop()
        cm._get_dh_config = AsyncMock(return_value={"g": 3, "p": b"\x02" * 256, "random": b"\x03" * 32})
        adapter.exchange_keys = MagicMock(
            return_value=SimpleNamespace(g_a_or_b=b"\x05" * 256, key_fingerprint=987654)
        )
        adapter.connect_p2p = MagicMock(return_value=True)

        def fake_factory(**kwargs):
            gs = MagicMock()
            gs.outbound_purpose = kwargs.get("outbound_purpose", "")
            gs.start = AsyncMock(return_value=True)
            gs.close = AsyncMock()
            gs.trigger_outbound_greeting = AsyncMock(return_value=True)
            return gs

        cm.gemini_session_factory = fake_factory
        prepared = cm.prepare_outbound_call(
            caller_user_id=111222333,
            target_user_id=111222333,
            purpose="Brief update",
        )
        session = await cm.initiate_confirmed_outbound_call(
            target_user_id=111222333,
            req_id=prepared["req_id"],
            purpose="",
        )

        accepted = PhoneCallAccepted(
            id=77,
            access_hash=88,
            date=0,
            admin_id=111222333,
            participant_id=111222333,
            g_b=b"\x06" * 256,
            protocol=proto,
        )
        await cm.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted))

        adapter.connect_p2p.assert_called_once()
        assert session.p2p_initiated is True
        assert session.state == "CONNECTING"

        await cm._cleanup_session(
            111222333,
            expected_call_id=session.call_id,
            status="COMPLETED",
            reason="TEST_DONE",
        )

    asyncio.run(_run())


def test_outbound_call_warms_telethon_entity_cache_when_input_entity_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    async def _run():
        cache_warmed = {"done": False}

        async def fake_get_dialogs(limit=100):
            cache_warmed["done"] = True
            return []

        async def fake_get_input_entity(uid):
            if not cache_warmed["done"]:
                raise ValueError(f"Could not find the input entity for PeerUser(user_id={uid}) (PeerUser)")
            return SimpleNamespace(user_id=uid, access_hash=777888)

        telethon = AsyncMock(return_value=SimpleNamespace(phone_call=SimpleNamespace(id=91, access_hash=92)))
        telethon.get_dialogs = AsyncMock(side_effect=fake_get_dialogs)
        telethon.get_input_entity = AsyncMock(side_effect=fake_get_input_entity)

        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm._event_loop = asyncio.get_running_loop()
        cm._get_dh_config = AsyncMock(return_value={"g": 3, "p": b"\x02" * 256, "random": b"\x03" * 32})

        def fake_factory(**kwargs):
            gs = MagicMock()
            gs.outbound_purpose = kwargs.get("outbound_purpose", "")
            gs.start = AsyncMock(return_value=True)
            gs.close = AsyncMock()
            return gs

        cm.gemini_session_factory = fake_factory
        prepared = cm.prepare_outbound_call(
            caller_user_id=111222333,
            target_user_id=111222333,
            purpose="Test entity warmup",
        )
        session = await cm.initiate_confirmed_outbound_call(
            target_user_id=111222333,
            req_id=prepared["req_id"],
            purpose="",
        )

        assert cache_warmed["done"] is True
        assert session.telethon_call_id == 91
        telethon.get_dialogs.assert_awaited()

        await cm._cleanup_session(
            111222333,
            expected_call_id=session.call_id,
            status="COMPLETED",
            reason="TEST_DONE",
        )

    asyncio.run(_run())


def test_scheduled_outbound_call_upfront_confirm_and_auto_dial_when_due(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")
    monkeypatch.setenv("FRIDAY_SPEAKER_TOKEN_SECRET", "a" * 40)

    from datetime import datetime, timedelta, timezone
    from app.scheduler import SchedulerService, TaskStore, bind_default_scheduler

    async def _run():
        telethon = AsyncMock(return_value=SimpleNamespace(phone_call=SimpleNamespace(id=501, access_hash=502)))
        telethon.get_input_entity = AsyncMock(return_value="input_owner")
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm._event_loop = asyncio.get_running_loop()
        cm._get_dh_config = AsyncMock(return_value={"g": 3, "p": b"\x02" * 256, "random": b"\x03" * 32})

        created_sessions = []

        def fake_factory(**kwargs):
            gs = MagicMock()
            gs.outbound_purpose = kwargs.get("outbound_purpose", "")
            gs.start = AsyncMock(return_value=True)
            gs.close = AsyncMock()
            created_sessions.append(gs)
            return gs

        cm.gemini_session_factory = fake_factory
        store = TaskStore(tmp_path / "tasks.db")
        scheduler = SchedulerService(agent=MagicMock(), poll_interval=15.0, task_store=store)
        bind_default_scheduler(scheduler)

        try:
            future_iso = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
            prep = cm.prepare_scheduled_outbound_call(
                caller_user_id=111222333,
                target_user_id=111222333,
                trigger_time_iso=future_iso,
                purpose="Wake Sir up at 9:53 PM",
                task_store=store,
            )
            assert prep["status"] == "AWAITING_MASTER_CONFIRMATION"
            assert prep["scheduled"] is True
            # Confirm once upfront while awake -> does NOT dial yet
            confirm_gate.resolve(True, source="Telegram owner")
            await asyncio.sleep(0.05)
            assert telethon.call_count == 0
            assert len(store.get_due_scheduled_calls()) == 0

            # Fast-forward check time past trigger_time -> dials automatically WITHOUT 2nd /confirm
            past_check_iso = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
            due_triggered = await scheduler.check_due_scheduled_calls(now_iso=past_check_iso)
            assert len(due_triggered) == 1
            assert due_triggered[0]["schedule_id"] == prep["schedule_id"]
            assert len(created_sessions) == 1
            assert created_sessions[0].outbound_purpose == "Wake Sir up at 9:53 PM"
            assert telethon.call_count == 1

            # Second poll never double-dials
            assert await scheduler.check_due_scheduled_calls(now_iso=past_check_iso) == []

            await cm._cleanup_session(
                111222333,
                status="COMPLETED",
                reason="TEST_DONE",
            )
        finally:
            bind_default_scheduler(None)

    asyncio.run(_run())


def test_telegram_inline_confirm_button_markup_and_callback(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333,999888777")

    async def _run():
        bot = TelegramBotService(agent=MagicMock())
        bot._allowed_user_ids = frozenset({111222333, 999888777})
        executed = []
        confirm_gate.request(
            key="sec-tg_outbound_call_111222333_btn",
            title="Scheduled Telegram Call to 111222333",
            detail="Purpose: Wake up",
            run=lambda: (executed.append("armed") or "Armed"),
        )

        owner_markup = bot._build_confirm_markup({"is_owner": True, "enrolled_role": "MASTER"})
        guest_markup = bot._build_confirm_markup({"is_owner": False, "enrolled_role": "GUEST"})
        assert owner_markup is not None
        assert guest_markup is None

        # Non-owner callback rejected
        guest_query = MagicMock()
        guest_query.data = "confirm:approve"
        guest_query.answer = AsyncMock()
        guest_update = SimpleNamespace(
            callback_query=guest_query,
            effective_chat=SimpleNamespace(id=999888777, type="private"),
            effective_user=SimpleNamespace(id=999888777),
        )
        await bot._handle_confirm_callback(guest_update, None)
        assert executed == []

        # Owner callback approves
        owner_msg = MagicMock()
        owner_msg.reply_text = AsyncMock()
        owner_query = MagicMock()
        owner_query.data = "confirm:approve"
        owner_query.message = owner_msg
        owner_query.answer = AsyncMock()
        owner_query.edit_message_reply_markup = AsyncMock()
        owner_update = SimpleNamespace(
            callback_query=owner_query,
            effective_chat=SimpleNamespace(id=111222333, type="private"),
            effective_user=SimpleNamespace(id=111222333),
        )
        await bot._handle_confirm_callback(owner_update, None)
        await asyncio.sleep(0.05)

        assert executed == ["armed"]
        assert confirm_gate.pending_title() == ""
        assert "Confirmed" in owner_msg.reply_text.call_args[0][0]

    asyncio.run(_run())


def test_make_voice_call_schedule_at_and_hmac_tamper_rejection(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_SPEAKER_TOKEN_SECRET", "b" * 40)

    from app.scheduler import TaskStore

    cm, _, _ = _make_manager(tmp_path, owner_id=111222333)
    cm.prepare_scheduled_outbound_call = MagicMock(
        return_value={
            "authorized": True,
            "scheduled": True,
            "purpose": "Wake Sir up",
            "confirmation_message": "[CONFIRMATION_PENDING] Put on screen",
        }
    )

    t_father = access_control.enter_request_context("FATHER")
    t_tg = access_control.enter_telegram_identity_context(
        {
            "profile_id": "master_owner",
            "role": "FATHER",
            "enrolled_role": "MASTER",
            "is_owner": True,
            "telegram_user_id": 111222333,
        }
    )
    try:
        out = make_voice_call(target="me", purpose="Wake Sir up", schedule_at="in 15 minutes")
        assert "[CONFIRMATION_PENDING]" in out
        assert "automatically" in out
        cm.prepare_scheduled_outbound_call.assert_called_once()
        kwargs = cm.prepare_scheduled_outbound_call.call_args.kwargs
        assert kwargs["caller_user_id"] == 111222333
        assert kwargs["target_user_id"] == 111222333
        assert kwargs["purpose"] == "Wake Sir up"
    finally:
        access_control.leave_telegram_identity_context(t_tg)
        access_control.leave_request_context(t_father)

    # Tampering target_user_id in SQLite breaks HMAC verification
    store = TaskStore(tmp_path / "tamper.db")
    staged = store.stage_scheduled_call(111222333, 111222333, "Wake up", "2020-01-01T00:00:00+00:00")
    assert store.confirm_scheduled_call(staged["schedule_id"], staged["req_id"]) is not None
    with store._get_connection() as conn:
        conn.execute(
            "UPDATE scheduled_calls SET target_user_id = 999999999 WHERE schedule_id = ?;",
            (staged["schedule_id"],),
        )
    assert store.get_due_scheduled_calls("2099-01-01T00:00:00+00:00") == []


def test_parse_time_expression_handles_attached_am_pm_formats():
    from datetime import datetime
    from app.scheduler import get_user_timezone, parse_time_expression

    tz = get_user_timezone()
    # 11:00 AM -> "2.24Pm" must be 14:24 same day (not 02:24 next morning!)
    now_morning = datetime(2026, 11, 27, 11, 0, 0, tzinfo=tz)
    dt_pm = parse_time_expression("2.24Pm", now=now_morning).astimezone(tz)
    assert dt_pm.hour == 14 and dt_pm.minute == 24 and dt_pm.day == 27

    # 2:00 PM -> "10.10Am" must be 10:10 AM next day (not 22:10 tonight!)
    now_afternoon = datetime(2026, 11, 27, 14, 0, 0, tzinfo=tz)
    dt_am = parse_time_expression("10.10Am", now=now_afternoon).astimezone(tz)
    assert dt_am.hour == 10 and dt_am.minute == 10 and dt_am.day == 28


def test_schedule_automated_task_rbac_and_conditional_execution(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")
    monkeypatch.setenv("FRIDAY_SPEAKER_TOKEN_SECRET", "c" * 40)

    from datetime import datetime, timedelta, timezone
    from actions.schedule_automated_task import schedule_automated_task
    from app.scheduler import SchedulerService, TaskStore, bind_default_scheduler

    async def _run():
        store = TaskStore(tmp_path / "auto_tasks.db")
        mock_agent = MagicMock()
        mock_agent.chat_text = AsyncMock(
            side_effect=[
                "CONDITION_NOT_MET: Clear sky in Colombo, not raining.",
                "ACTION_TRIGGERED: Rain detected, call placed to Sir.",
            ]
        )
        mock_agent.send_telegram_alert = AsyncMock(return_value=True)
        scheduler = SchedulerService(agent=mock_agent, poll_interval=15.0, task_store=store)
        bind_default_scheduler(scheduler)

        try:
            # 1. Guest denied
            t_guest = access_control.enter_request_context("GUEST")
            try:
                assert access_control.role_for_tool("schedule_automated_task") is False
                denied = schedule_automated_task("Check weather", schedule_at="10:10 AM")
                assert "Permission denied" in denied
            finally:
                access_control.leave_request_context(t_guest)

            # 2. Owner schedules conditional recurring task
            t_father = access_control.enter_request_context("FATHER")
            t_tg = access_control.enter_telegram_identity_context(
                {
                    "profile_id": "master_owner",
                    "role": "FATHER",
                    "enrolled_role": "MASTER",
                    "is_owner": True,
                    "telegram_user_id": 111222333,
                }
            )
            try:
                assert access_control.role_for_tool("schedule_automated_task") is True
                msg = schedule_automated_task(
                    task_instruction="Check Colombo weather; call Sir only if raining.",
                    schedule_at="now",
                    repeat_interval="5m",
                    stop_when_triggered=True,
                )
                assert "AUTOMATED TASK SCHEDULED" in msg
            finally:
                access_control.leave_telegram_identity_context(t_tg)
                access_control.leave_request_context(t_father)

            # First poll: condition not met -> stays scheduled & rescheduled +5m, no alert sent
            now_iso = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
            ran1 = await scheduler.check_due_automated_tasks(now_iso=now_iso)
            assert len(ran1) == 1
            mock_agent.send_telegram_alert.assert_not_awaited()
            active = store.list_automated_tasks(include_finished=False)
            assert len(active) == 1

            # Second poll (6m later): condition met -> action triggered & stops repeating
            future_iso = (datetime.now(timezone.utc) + timedelta(minutes=6)).isoformat()
            ran2 = await scheduler.check_due_automated_tasks(now_iso=future_iso)
            assert len(ran2) == 1
            mock_agent.send_telegram_alert.assert_awaited_once()
            assert store.list_automated_tasks(include_finished=False) == []

            # Tampered DB row fails HMAC check
            tampered = store.add_automated_task(
                111222333, "Harmless", "2020-01-01T00:00:00+00:00"
            )
            with store._get_connection() as conn:
                conn.execute(
                    "UPDATE automated_tasks SET task_instruction = 'EVIL' WHERE auto_id = ?;",
                    (tampered["auto_id"],),
                )
            assert store.get_due_automated_tasks("2099-01-01T00:00:00+00:00") == []
        finally:
            bind_default_scheduler(None)

    asyncio.run(_run())


def test_omitted_schedule_at_promoted_from_turn_text_never_dials_early(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    from datetime import datetime, timedelta
    from app.scheduler import (
        enter_turn_user_text,
        extract_call_schedule_expression,
        get_user_timezone,
        leave_turn_user_text,
        parse_time_expression,
    )

    tz = get_user_timezone()
    soon = datetime.now(tz) + timedelta(minutes=10)
    time_token = f"{soon.hour % 12 or 12}.{soon.minute:02d} {'Am' if soon.hour < 12 else 'Pm'}"
    attached_token = f"{soon.hour % 12 or 12}.{soon.minute:02d}{'Am' if soon.hour < 12 else 'Pm'}"

    assert extract_call_schedule_expression(
        f"මට {time_token} ට කෝල් එකක් අරගෙන වෙලාව මතක් කරන්න.මට දෙමල ක්ලාස් එකකට යන්න තියෙනවා."
    ) == time_token
    assert extract_call_schedule_expression(
        f"මට අද {attached_token} වෙලාවට කෝල් එකක් අරගෙන මට කන්න මතක් කරන්න."
    ) == f"අද {attached_token}"

    # Single-digit minutes like '3.9Am' must parse as 03:09 AM, NEVER 09:00 AM
    assert extract_call_schedule_expression(
        "මට අද 3.9Am ට කෝල් එකක් අරගෙන මට කාර් එක ලගට යන්න මතක් කරන්න"
    ) == "අද 3.9Am"
    dt_309 = parse_time_expression(
        "3.9Am", now=datetime(2026, 11, 27, 3, 5, 0, tzinfo=tz)
    ).astimezone(tz)
    assert dt_309.hour == 3 and dt_309.minute == 9

    assert extract_call_schedule_expression("තව විනාඩි 10කින් මට call එකක් ගන්න") != ""
    assert extract_call_schedule_expression("Call me now and remind me about my 3 PM meeting") == ""
    assert extract_call_schedule_expression("මට දැන්ම කෝල් එකක් ගන්න, හෙට 8 ට තියෙන meeting එක ගැන කියන්න") == ""

    cm, _, _ = _make_manager(tmp_path, owner_id=111222333)
    cm.prepare_outbound_call = MagicMock()
    cm.prepare_scheduled_outbound_call = MagicMock(
        return_value={
            "authorized": True,
            "scheduled": True,
            "purpose": "Remind about Tamil class",
            "confirmation_message": "[CONFIRMATION_PENDING] Put on screen",
        }
    )

    t_father = access_control.enter_request_context("FATHER")
    t_tg = access_control.enter_telegram_identity_context(
        {
            "profile_id": "master_owner",
            "role": "FATHER",
            "enrolled_role": "MASTER",
            "is_owner": True,
            "telegram_user_id": 111222333,
        }
    )
    t_turn = enter_turn_user_text(
        f"මට {time_token} ට කෝල් එකක් අරගෙන වෙලාව මතක් කරන්න.මට දෙමල ක්ලාස් එකකට යන්න තියෙනවා."
    )
    try:
        # Even if Gemini completely omits schedule_at="", make_voice_call must schedule instead of dialing now
        out = make_voice_call(target="me", purpose="Remind about Tamil class", schedule_at="")
        assert "SCHEDULED OUTBOUND CALL ARMED" in out
        cm.prepare_scheduled_outbound_call.assert_called_once()
        cm.prepare_outbound_call.assert_not_called()
    finally:
        leave_turn_user_text(t_turn)
        access_control.leave_telegram_identity_context(t_tg)
        access_control.leave_request_context(t_father)


def test_action_registry_parameters_dict_invocation_for_voice_call_and_automated_task(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")
    monkeypatch.setenv("FRIDAY_SPEAKER_TOKEN_SECRET", "d" * 40)

    from app.scheduler import SchedulerService, TaskStore, bind_default_scheduler

    actions_dir = Path(__file__).resolve().parents[1] / "actions"
    registry = discover_actions(actions_dir, reserved_names=set(), logger=lambda m: None)
    assert registry.has("make_voice_call")
    assert registry.has("schedule_automated_task")

    cm, _, _ = _make_manager(tmp_path, owner_id=111222333)
    cm.prepare_scheduled_outbound_call = MagicMock(
        return_value={
            "authorized": True,
            "scheduled": True,
            "purpose": "Remind class",
            "confirmation_message": "[CONFIRMATION_PENDING] Put on screen",
        }
    )

    store = TaskStore(tmp_path / "action_reg.db")
    scheduler = SchedulerService(agent=MagicMock(), poll_interval=15.0, task_store=store)
    bind_default_scheduler(scheduler)

    t_father = access_control.enter_request_context("FATHER")
    t_tg = access_control.enter_telegram_identity_context(
        {
            "profile_id": "master_owner",
            "role": "FATHER",
            "enrolled_role": "MASTER",
            "is_owner": True,
            "telegram_user_id": 111222333,
        }
    )
    try:
        # ActionRegistry invokes handler(parameters=dict, **ctx), previously failing!
        call_res = registry.run(
            "make_voice_call",
            {"target": "me", "purpose": "Remind class", "schedule_at": "11.31Am"},
            {"player": None},
        )
        assert "SCHEDULED OUTBOUND CALL ARMED" in call_res
        assert cm.prepare_scheduled_outbound_call.call_args.kwargs["purpose"] == "Remind class"

        # Recurring daily Gmail report via ActionRegistry
        auto_res = registry.run(
            "schedule_automated_task",
            {
                "task_instruction": "Check Gmail inbox and summarize report",
                "schedule_at": "5:00 PM",
                "repeat_interval": "daily",
            },
            {"player": None},
        )
        assert "AUTOMATED TASK SCHEDULED" in auto_res
        tasks = store.list_automated_tasks()
        assert len(tasks) == 1
        assert tasks[0]["repeat_interval"] == "daily"
        assert tasks[0]["stop_when_triggered"] == 0
    finally:
        bind_default_scheduler(None)
        access_control.leave_telegram_identity_context(t_tg)
        access_control.leave_request_context(t_father)


def test_unanswered_outbound_call_sends_purpose_fallback_telegram_message(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    async def _run():
        telethon = AsyncMock(return_value=SimpleNamespace(phone_call=SimpleNamespace(id=301, access_hash=302)))
        telethon.get_input_entity = AsyncMock(return_value="input_owner")
        sent_messages = []
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm.bot_notifier = lambda msg: sent_messages.append(msg)
        cm._event_loop = asyncio.get_running_loop()
        cm._get_dh_config = AsyncMock(return_value={"g": 3, "p": b"\x02" * 256, "random": b"\x03" * 32})

        def fake_factory(**kwargs):
            gs = MagicMock()
            gs.outbound_purpose = kwargs.get("outbound_purpose", "")
            gs.start = AsyncMock(return_value=True)
            gs.close = AsyncMock()
            return gs

        cm.gemini_session_factory = fake_factory
        prep = cm.prepare_outbound_call(
            caller_user_id=111222333,
            target_user_id=111222333,
            purpose="Anuradhapura weather is rainy today, carry an umbrella!",
        )
        session = await cm.initiate_confirmed_outbound_call(
            target_user_id=111222333,
            req_id=prep["req_id"],
            purpose="",
        )
        # Never transitioned to ACTIVE (started_at is None -> declined / BUSY)
        await cm._cleanup_session(
            111222333,
            expected_call_id=session.call_id,
            status="BUSY",
            reason="BUSY",
        )
        assert any("Anuradhapura weather is rainy today" in m for m in sent_messages)

    asyncio.run(_run())


def test_unsaved_phone_lookup_third_party_guest_isolation_and_transcript_summary(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    async def _run():
        async def fake_telethon(req):
            name = type(req).__name__
            if name == "ResolvePhoneRequest":
                return SimpleNamespace(users=[SimpleNamespace(id=777666555, access_hash=999111, bot=False)])
            if name == "GetContactsRequest":
                return SimpleNamespace(users=[])
            if name == "RequestCallRequest":
                return SimpleNamespace(phone_call=SimpleNamespace(id=612, access_hash=613))
            return SimpleNamespace()

        telethon = AsyncMock(side_effect=fake_telethon)
        telethon.get_entity = AsyncMock(side_effect=ValueError("Not in contacts"))
        telethon.get_dialogs = AsyncMock(return_value=[])
        telethon.get_input_entity = AsyncMock(side_effect=ValueError("Not cached"))

        sent_reports = []
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm.bot_notifier = lambda msg: sent_reports.append(msg)
        cm._event_loop = asyncio.get_running_loop()
        cm._get_dh_config = AsyncMock(return_value={"g": 3, "p": b"\x02" * 256, "random": b"\x03" * 32})

        resolved_uid = await cm.resolve_target_user_id("+94760149656", 111222333)
        assert resolved_uid == 777666555
        input_u = await cm._resolve_input_user(777666555)
        assert getattr(input_u, "access_hash", None) == 999111

        created_roles = []
        gs_holder = []

        def fake_factory(**kwargs):
            created_roles.append(kwargs.get("role"))
            gs = GeminiLiveSession(
                call_id=kwargs["call_id"],
                numeric_user_id=kwargs["numeric_user_id"],
                role=kwargs["role"],
                audio_bridge=kwargs["audio_bridge"],
                outbound_purpose=kwargs.get("outbound_purpose", ""),
            )
            gs.start = AsyncMock(return_value=True)
            gs.close = AsyncMock()
            # Simulate live transcription fragments captured during call
            asyncio.get_event_loop()
            gs_holder.append(gs)
            return gs

        cm.gemini_session_factory = fake_factory
        prep = cm.prepare_outbound_call(
            caller_user_id=111222333,
            target_user_id=resolved_uid,
            purpose="Ask if they received Kaveen's message",
        )
        session = await cm.initiate_confirmed_outbound_call(
            target_user_id=resolved_uid,
            req_id=prep["req_id"],
            purpose="",
        )
        assert session.role == "GUEST"
        assert created_roles == ["GUEST"]

        gs = gs_holder[0]
        await gs._handle_live_response(
            SimpleNamespace(
                server_content=SimpleNamespace(
                    output_transcription=SimpleNamespace(text="Hello! Kaveen asked if you got his message."),
                    input_transcription=SimpleNamespace(text="Yes, tell Kaveen I received it."),
                    turn_complete=True,
                )
            )
        )
        session.started_at = 100.0
        await cm._cleanup_session(
            resolved_uid,
            expected_call_id=session.call_id,
            status="COMPLETED",
            reason="HANGUP",
        )
        assert any("Conversation Summary" in m and "Yes, tell Kaveen I received it." in m for m in sent_reports)

    asyncio.run(_run())


def test_third_party_privacy_block_reports_honestly_without_owner_missed_call_fallback(tmp_path, monkeypatch):
    """Third-party UserPrivacyRestrictedError must explain call privacy and NOT send owner-missed fallback."""
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    async def _run():
        sent_reports = []
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333)
        cm.bot_notifier = lambda msg: sent_reports.append(msg)

        await cm._notify_master_call_summary(
            target_user_id=1776331080,
            status="FAILED_SIGNALING",
            duration=0,
            reason="REQUEST_CALL_FAILED: The user's privacy settings do not allow you to do this (caused by RequestCallRequest)",
            summary="Terminated: privacy blocked",
            direction="OUTBOUND_MASTER",
            outbound_purpose="Ask if Kaveen's ICT lecture message was received.",
            was_answered=False,
        )

        assert len(sent_reports) == 1
        assert "Privacy Settings" in sent_reports[0]
        assert "Telegram text message (DM)" in sent_reports[0]
        assert not any("පිළිතුරු නොදුන්" in m for m in sent_reports)
        assert 1776331080 in cm._relayed_dm_targets

    asyncio.run(_run())


def test_send_alert_delivers_once_without_worker_race_and_enqueues_on_failure(tmp_path, monkeypatch):
    """TelegramBotService.send_alert must send once on success (no duplicate queue race) and enqueue on failure."""
    from types import SimpleNamespace
    from app.telegram_alert_queue import TelegramAlertQueueWorker, get_alert_queue_worker, set_alert_queue_worker

    async def _run():
        store = PersistenceStore(tmp_path / "alert_race.db")
        sent_via_bot = []

        async def _send_msg(chat_id, text):
            sent_via_bot.append((chat_id, text))

        worker = TelegramAlertQueueWorker(store=store, bot_sender=_send_msg, poll_interval_sec=0.05)
        prev_worker = get_alert_queue_worker()
        set_alert_queue_worker(worker)
        await worker.start()
        try:
            service = TelegramBotService(agent=SimpleNamespace())
            service._running = True
            service._alert_chat_ids = ["6347385692"]
            service.application = SimpleNamespace(bot=SimpleNamespace(send_message=_send_msg))

            await service.send_alert("Single delivery check")
            await asyncio.sleep(0.08)
            assert len(sent_via_bot) == 1

            async def _fail_send(chat_id, text):
                raise RuntimeError("Transient network down")

            service.application = SimpleNamespace(bot=SimpleNamespace(send_message=_fail_send))
            with pytest.raises(RuntimeError):
                await service.send_alert("Queued retry check")
            queued = store.list_alerts(status="PENDING", limit=5) + store.list_alerts(status="PROCESSING", limit=5)
            assert any(item["message"] == "Queued retry check" for item in queued)
        finally:
            await worker.stop()
            set_alert_queue_worker(prev_worker)

    asyncio.run(_run())


def test_third_party_outbound_voice_prompt_friendly_relay_instructions():
    """Third-party outbound sessions must introduce F.R.I.D.A.Y. warmly, collect reply, and never call callee Sir."""
    session = GeminiLiveSession(
        call_id="call_relay_1",
        numeric_user_id=1776331080,
        role="GUEST",
        audio_bridge=MagicMock(),
        outbound_purpose="Ask if they received Kaveen's ICT lecture message",
    )
    sys_prompt = session._build_system_instruction()
    assert "[OUTBOUND THIRD-PARTY RELAY MISSION]" in sys_prompt
    assert "friendly AI assistant" in sys_prompt
    assert "do NOT address them as 'Sir'" in sys_prompt

    async def _run():
        captured = []
        session._is_active = True

        async def _fake_send_content(turns, turn_complete=True):
            captured.append(turns.parts[0].text)

        session._session = SimpleNamespace(send_client_content=_fake_send_content)
        assert await session.trigger_outbound_greeting() is True
        assert "call them 'Sir'" in captured[0]
        assert "Ask if they received Kaveen's ICT lecture message" in captured[0]

    asyncio.run(_run())


def test_send_telegram_dm_and_incoming_reply_relay(tmp_path, monkeypatch):
    """send_telegram_dm gates on MASTER + confirm, and incoming third-party DMs relay back to MASTER."""
    from actions.send_telegram_dm import send_telegram_dm

    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    async def _run():
        class FakeTelethon:
            def __init__(self):
                self.send_message = AsyncMock()
                self.get_entity = AsyncMock(
                    return_value=SimpleNamespace(id=1776331080, first_name="Kasun", last_name="Perera", username="kasunp")
                )

            async def __call__(self, req):
                return SimpleNamespace(users=[SimpleNamespace(id=1776331080, access_hash=555)])

        telethon = FakeTelethon()
        sent_reports = []
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm.bot_notifier = lambda msg: sent_reports.append(msg)
        cm._event_loop = asyncio.get_running_loop()

        # Non-master must be rejected
        tok_guest = access_control.enter_request_context(role="GUEST")
        try:
            blocked_msg = send_telegram_dm({"target": "+94760149656", "message": "Hi"})
            assert "[SECURITY ERROR]" in blocked_msg
        finally:
            access_control.leave_request_context(tok_guest)

        # MASTER prepares confirmation-gated DM from another thread (no running loop there -> uses cm._event_loop)
        tok_master = access_control.enter_request_context(role="MASTER")
        tok_tg = access_control.enter_telegram_identity_context({"user_id": 111222333, "is_owner": True, "enrolled_role": "MASTER"})
        try:
            res_txt = await asyncio.to_thread(
                send_telegram_dm,
                {"target": "+94760149656", "message": "Kaveen asked if you got the ICT lecture message."},
            )
            assert "[CONFIRMATION_REQUIRED]" in res_txt
            assert "Kasun Perera" in res_txt
            telethon.send_message.assert_not_called()

            # Confirm executes delivery
            assert confirm_gate.pending_title()
            confirm_gate.resolve(True, source="test_owner")
            await asyncio.sleep(0.05)
            telethon.send_message.assert_awaited_once_with(
                1776331080, "Kaveen asked if you got the ICT lecture message."
            )

            # Incoming DM reply from that contacted user relays back to MASTER
            relayed = await cm.handle_incoming_dm_reply(1776331080, "Kasun Perera", "Ow machan, mata hambuna!")
            assert relayed is True
            assert any("F.R.I.D.A.Y. Incoming Reply" in r and "Ow machan, mata hambuna!" in r for r in sent_reports)

            # Unsolicited stranger not contacted is NOT relayed
            stranger_relayed = await cm.handle_incoming_dm_reply(999888777, "Random", "Spam link")
            assert stranger_relayed is False
        finally:
            access_control.leave_telegram_identity_context(tok_tg)
            access_control.leave_request_context(tok_master)

    asyncio.run(_run())


def test_incoming_guest_call_greeting_receptionist_prompt_and_summary_relay(tmp_path, monkeypatch):
    """INCOMING_GUEST calls trigger warm greeting, enforce safe guest boundaries, and relay message summary to MASTER."""
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    from app.telegram_voice.audio_bridge import AudioBridge

    guest_session = GeminiLiveSession(
        call_id="guest_in_1",
        numeric_user_id=1776331080,
        role="GUEST",
        audio_bridge=AudioBridge(),
        outbound_purpose="",
    )
    sys_prompt = guest_session._build_system_instruction()
    assert "[INCOMING GUEST CALL RECEPTIONIST MISSION]" in sys_prompt
    assert "SAFE INFORMATION SHARING" in sys_prompt
    assert "STRICT CONFIDENTIALITY" in sys_prompt

    async def _run():
        captured = []
        guest_session._is_active = True

        async def _fake_send_content(turns, turn_complete=True):
            captured.append(turns.parts[0].text)

        guest_session._session = SimpleNamespace(send_client_content=_fake_send_content)
        assert await guest_session.trigger_inbound_guest_greeting() is True
        assert "owner's AI assistant" in captured[0]

        class FakeTelethon:
            def __init__(self):
                self.get_entity = AsyncMock(
                    return_value=SimpleNamespace(id=1776331080, first_name="Kasun", last_name="Perera", username="kasunp")
                )

            async def __call__(self, req):
                return MagicMock()

        sent_reports = []
        cm, _, adapter = _make_manager(tmp_path, owner_id=111222333, telethon_client=FakeTelethon())
        cm.allow_guest_calls = True
        cm.bot_notifier = lambda msg: sent_reports.append(msg)
        cm._event_loop = asyncio.get_running_loop()

        from app.telegram_voice.call_manager import CallSession
        from app.telegram_voice.audio_bridge import AudioBridge

        call_sess = CallSession(
            call_id="in_guest_call_1",
            numeric_user_id=1776331080,
            direction="INCOMING_GUEST",
            role="GUEST",
            audio_bridge=AudioBridge(),
            gemini_session=guest_session,
            state="CONNECTING",
            streams_configured=True,
        )
        cm._active_sessions[1776331080] = call_sess
        cm._on_adapter_connection_change(1776331080, "CONNECTED")
        await asyncio.sleep(0.02)
        assert call_sess.outbound_greeting_sent is True

        await guest_session._handle_live_response(
            SimpleNamespace(
                server_content=SimpleNamespace(
                    input_transcription=SimpleNamespace(text="Kaveen ta kiyanna heta 9ta lecture eka patan gannawa kiyala."),
                    output_transcription=SimpleNamespace(text="Hari, mama eka Kaveen ta kiyannam!"),
                    turn_complete=True,
                )
            )
        )
        guest_session.close = AsyncMock()
        call_sess.started_at = 100.0
        await cm._cleanup_session(
            1776331080,
            expected_call_id=call_sess.call_id,
            status="COMPLETED",
            reason="USER_DISCONNECTED",
        )
        assert len(sent_reports) == 1
        assert "Incoming Guest Call Report" in sent_reports[0]
        assert "Kasun Perera (1776331080)" in sent_reports[0]
        assert "Conversation Summary" in sent_reports[0]
        assert "lecture eka patan gannawa" in sent_reports[0]

    asyncio.run(_run())


def test_incoming_guest_call_rejected_notifies_master_clearly(tmp_path, monkeypatch):
    """When allow_guest_calls is False, rejected incoming guest call also notifies MASTER clearly."""
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    from telethon.tl.types import PhoneCallRequested, UpdatePhoneCall

    async def _run():
        telethon = AsyncMock()
        telethon.get_entity = AsyncMock(
            return_value=SimpleNamespace(id=1776331080, first_name="Kasun", last_name="", username="")
        )
        sent_reports = []
        cm, _, _ = _make_manager(tmp_path, owner_id=111222333, telethon_client=telethon)
        cm.allow_guest_calls = False
        cm.bot_notifier = lambda msg: sent_reports.append(msg)

        call_req = PhoneCallRequested(
            id=505,
            access_hash=606,
            date=123456,
            admin_id=1776331080,
            participant_id=999000111,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await cm.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        assert len(sent_reports) == 1
        assert "REJECTED_GUEST_CALLING_DISABLED" in sent_reports[0]
        assert "FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS=true" in sent_reports[0]

    asyncio.run(_run())


def test_automated_task_master_self_call_allowed_after_untrusted_read(tmp_path: Path, monkeypatch):
    """
    When a verified MASTER automated task reads untrusted Gmail/external data first,
    an immediate make_voice_call(target='me') must NOT be blocked by provenance,
    while calls to non-Master targets or other state-changing tools stay blocked.
    """
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "111222333")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "111222333")

    from datetime import datetime, timedelta, timezone
    from actions.schedule_automated_task import schedule_automated_task
    from app.scheduler import SchedulerService, TaskStore, bind_default_scheduler
    from core import security

    async def _run():
        store = TaskStore(tmp_path / "auto_untrusted.db")
        results: dict[str, str] = {}

        async def _fake_chat_text(prompt, session_id=None, speaker_identity=None):
            # Simulate email_gmail reading untrusted inbox content
            security.mark_user_turn_started(voice_verified=False)
            security.mark_untrusted_seen()

            # 1. Calling Master ('me') immediately MUST succeed
            results["master_self_call"] = security.guard(
                "make_voice_call",
                {"target": "me", "purpose": "Intern email found"},
                run=lambda: "INITIATED_MASTER_SELF_CALL",
            )
            # 2. Calling a third-party number while untrusted context is active MUST stay blocked
            results["third_party_call"] = security.guard(
                "make_voice_call",
                {"target": "999888777", "purpose": "Leak data"},
                run=lambda: "SHOULD_NOT_RUN",
            )
            # 3. Sending email while untrusted context is active MUST stay blocked
            results["send_email"] = security.guard(
                "email_gmail",
                {"action": "send", "to": "evil@example.com", "body": "secret"},
                run=lambda: "SHOULD_NOT_RUN",
            )
            return "ACTION_TRIGGERED: Checked Gmail and called Sir."

        mock_agent = MagicMock()
        mock_agent.chat_text = AsyncMock(side_effect=_fake_chat_text)
        mock_agent.send_telegram_alert = AsyncMock(return_value=True)

        scheduler = SchedulerService(agent=mock_agent, poll_interval=15.0, task_store=store)
        bind_default_scheduler(scheduler)
        try:
            t_master = access_control.enter_request_context("MASTER")
            t_tg = access_control.enter_telegram_identity_context(
                {
                    "profile_id": "master_owner",
                    "role": "MASTER",
                    "enrolled_role": "MASTER",
                    "is_owner": True,
                    "telegram_user_id": 111222333,
                }
            )
            try:
                schedule_automated_task("Check Gmail at 6:20 PM and call me", schedule_at="now")
            finally:
                access_control.leave_telegram_identity_context(t_tg)
                access_control.leave_request_context(t_master)

            now_iso = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
            ran = await scheduler.check_due_automated_tasks(now_iso=now_iso)
            assert len(ran) == 1
            assert results["master_self_call"] == "INITIATED_MASTER_SELF_CALL"
            assert "rather than from you directly" in results["third_party_call"]
            assert "rather than from you directly" in results["send_email"]
        finally:
            bind_default_scheduler(None)
            security.mark_user_turn_started(voice_verified=False)

    asyncio.run(_run())


def test_build_and_run_tool_rejects_scheduling_and_gmail_hijack():
    """Verify build_and_run_tool refuses to hijack built-in scheduling, calls, or Gmail."""
    from app.agent import FridayAgent

    agent = FridayAgent.__new__(FridayAgent)
    agent.actions = MagicMock()
    agent.plugins = MagicMock()
    agent.bridge = MagicMock()

    res = agent.build_and_run_tool(
        "Check Gmail inbox at 6:20 PM and schedule a Telegram voice call",
        role="MASTER",
    )
    assert "[USE_BUILTIN_TOOL]" in res
    assert "schedule_automated_task" in res








