"""
Automated unit tests for F.R.I.D.A.Y. Telegram MTProto Voice Calling Phase 3.4:
MASTER-Only Outbound Telegram Calling & Third-Party Messaging.

Test Scenarios (24 total):
1. MASTER outbound call authorization.
2. GUEST outbound call rejection (PermissionError).
3. Unknown/invalid user destination rejection (ValueError / PermissionError).
4. Confirmation required before calling (confirm.request invoked, no call before confirm).
5. Confirmation denied (confirm.resolve(False) cancels request, no call placed).
6. Expired confirmation rejected.
7. Confirmation replay rejected.
8. Confirmation destination mismatch rejected.
9. Successful mocked outbound call lifecycle (requested -> accepted -> confirmed -> active -> ended).
10. Recipient rejection (PhoneCallDiscardReasonBusy).
11. Recipient unavailable / missed (PhoneCallDiscardReasonMissed).
12. Telegram signaling failure during RequestCallRequest or ConfirmCallRequest.
13. NTgCalls failure during outbound allocation/exchange.
14. Gemini initialization failure during outbound call setup.
15. Call timeout and cleanup.
16. MASTER call notification sent with destination, status, duration, summary.
17. Call record persistence (direction="OUTBOUND_MASTER").
18. MASTER-only third-party message authorization.
19. Guest third-party message rejection (PermissionError).
20. Confirmation required before third-party messaging.
21. Message delivery failure handling.
22. No credentials or session strings in logs.
23. No raw audio persistence.
24. No unauthorized tool execution by caller.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import (
    ConfirmCallRequest,
    RequestCallRequest,
)
from telethon.tl.types import (
    PhoneCall,
    PhoneCallAccepted,
    PhoneCallDiscarded,
    PhoneCallDiscardReasonBusy,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscardReasonMissed,
    PhoneCallWaiting,
    UpdatePhoneCall,
)

from app.telegram_voice.audio_bridge import (
    GEMINI_IN_FRAME_BYTES,
    TG_FRAME_BYTES,
    AudioBridge,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.client import TelegramVoiceClient
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.guest_registry import GuestRegistry
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from core import confirm
from memory.persistence import PersistenceStore

MASTER_ID = 9990001
GUEST_ID = 8880002
TARGET_ID = 7770003


# -----------------------------------------------------------------------------
# Fixtures & Mocks
# -----------------------------------------------------------------------------

@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_persistence.db"
        store = PersistenceStore(db_path=db_path)
        try:
            yield store
        finally:
            store.close()


@pytest.fixture
def confirm_gate():
    show_mock = MagicMock()
    hide_mock = MagicMock()
    log_mock = MagicMock()
    confirm.bind(show_mock, hide_mock, log_mock)
    try:
        yield {
            "show": show_mock,
            "hide": hide_mock,
            "log": log_mock,
        }
    finally:
        confirm.bind(None, None, None)
        with confirm._lock:
            confirm._pending = None


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    # Mock send_message and get_input_entity
    client.send_message = AsyncMock(return_value=MagicMock(id=101))
    client.get_input_entity = AsyncMock(return_value=MagicMock(user_id=TARGET_ID))
    # When called as client(RequestCallRequest(...)), return PhoneCallWaiting
    waiting_call = PhoneCallWaiting(
        id=555123,
        access_hash=999888777,
        date=None,
        admin_id=MASTER_ID,
        participant_id=TARGET_ID,
        protocol=MagicMock(),
        receive_date=None,
    )
    client.return_value = waiting_call
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=NTgCallsAdapter)
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.initialize.return_value = True
    adapter.create_p2p_call.return_value = True
    adapter.init_exchange.return_value = b"\x01" * 32  # 32-byte g_a_hash
    adapter.exchange_keys.return_value = MagicMock(
        g_a_or_b=b"\x02" * 256,
        key_fingerprint=123456789,
    )
    adapter.connect_p2p.return_value = True
    adapter.send_signaling_data.return_value = True
    adapter.send_audio_frame.return_value = True
    adapter.stop_call.return_value = True

    conn_handlers = []
    sig_handlers = []
    audio_handlers = []

    adapter.register_connection_handler.side_effect = lambda h: conn_handlers.append(h)
    adapter.register_signaling_handler.side_effect = lambda h: sig_handlers.append(h)
    adapter.register_audio_frame_handler.side_effect = lambda h: audio_handlers.append(h)

    adapter._conn_handlers = conn_handlers
    adapter._sig_handlers = sig_handlers
    adapter._audio_handlers = audio_handlers

    return adapter


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "test_hash")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "test_str")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "2")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


class MockLiveSession:
    """In-memory mock of google.genai.live.AsyncSession."""

    def __init__(self, response_queue: asyncio.Queue | None = None) -> None:
        self.response_queue = response_queue or asyncio.Queue()
        self.send_realtime_input = AsyncMock()
        self.send_tool_response = AsyncMock()
        self.close = AsyncMock()
        self._is_open = True

    async def receive(self):
        while self._is_open:
            try:
                msg = await self.response_queue.get()
                if msg is None:
                    break
                yield msg
            except asyncio.CancelledError:
                break


class MockLiveContext:
    def __init__(self, session: MockLiveSession) -> None:
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.session._is_open = False
        return None


def create_mock_genai_client(session: MockLiveSession | None = None):
    mock_session = session or MockLiveSession()
    mock_context = MockLiveContext(mock_session)
    client = MagicMock()
    client.aio.live.connect = MagicMock(return_value=mock_context)
    return client, mock_session


def create_mock_gemini_factory(mock_client=None):
    client, sess = create_mock_genai_client() if mock_client is None else (mock_client, MockLiveSession())

    def _factory(**kwargs):
        kwargs["client"] = client
        return GeminiLiveSession(**kwargs)

    return _factory, client, sess


# -----------------------------------------------------------------------------
# 1. MASTER Outbound Call Authorization
# -----------------------------------------------------------------------------

def test_master_outbound_call_authorization(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 1: Configured MASTER Telegram ID can prepare an outbound call."""
    registry = GuestRegistry(store=temp_db)
    bot_notify = AsyncMock()
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
        bot_notifier=bot_notify,
    )

    res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID, purpose="Testing")
    assert res["authorized"] is True
    assert res["caller_user_id"] == MASTER_ID
    assert res["target_user_id"] == TARGET_ID
    assert res["status"] == "AWAITING_MASTER_CONFIRMATION"
    assert "req_id" in res
    assert "confirm_key" in res
    assert confirm_gate["show"].called


# -----------------------------------------------------------------------------
# 2. GUEST Outbound Call Rejection
# -----------------------------------------------------------------------------

def test_guest_outbound_call_rejection(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 2: Non-master/GUEST attempting outbound call raises PermissionError."""
    registry = GuestRegistry(store=temp_db)
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    with pytest.raises(PermissionError, match="Only the MASTER owner can initiate outbound calls"):
        manager.prepare_outbound_call(caller_user_id=GUEST_ID, target_user_id=TARGET_ID)

    assert not confirm_gate["show"].called
    assert len(manager._pending_outbound_calls) == 0


# -----------------------------------------------------------------------------
# 3. Unknown or Invalid User Destination Rejection
# -----------------------------------------------------------------------------

def test_unknown_or_invalid_destination_rejection(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 3: Non-positive or blocked target IDs are rejected."""
    registry = GuestRegistry(store=temp_db)
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    # Invalid user ID (0 or negative)
    with pytest.raises(ValueError, match="Invalid target user ID"):
        manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=0)

    with pytest.raises(ValueError, match="Invalid target user ID"):
        manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=-99)

    # Blocked user ID
    temp_db.register_or_update_guest(user_id=TARGET_ID, username="bad_actor")
    temp_db.set_guest_blocked(TARGET_ID, True)
    with pytest.raises(PermissionError, match="blocked"):
        manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)


# -----------------------------------------------------------------------------
# 4. Confirmation Required Before Calling
# -----------------------------------------------------------------------------

def test_confirmation_required_before_calling(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 4: Preparing call requests confirmation but does NOT place network call."""
    registry = GuestRegistry(store=temp_db)
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
    assert res["status"] == "AWAITING_MASTER_CONFIRMATION"

    # Telethon client must NOT have received any request call yet
    mock_telethon.assert_not_called()
    assert manager.active_call_count == 0


# -----------------------------------------------------------------------------
# 5. Confirmation Denied
# -----------------------------------------------------------------------------

def test_confirmation_denied(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 5: Denying confirmation via confirm.resolve(False) cancels request without calling."""
    registry = GuestRegistry(store=temp_db)
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
    assert confirm_gate["show"].called

    # Resolve with denial
    confirm.resolve(False, source="HUD")
    assert confirm_gate["hide"].called
    mock_telethon.assert_not_called()
    assert manager.active_call_count == 0


# -----------------------------------------------------------------------------
# 6. Expired Confirmation Rejected
# -----------------------------------------------------------------------------

def test_expired_confirmation_rejected(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 6: Confirmation token past TIMEOUT_SECONDS raises TimeoutError."""
    async def _run():
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        req_id = res["req_id"]

        # Artificially age the request
        manager._pending_outbound_calls[req_id]["created_at"] = time.time() - (confirm.TIMEOUT_SECONDS + 5)

        with pytest.raises(TimeoutError, match="expired"):
            await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=req_id)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 7. Confirmation Replay Rejected
# -----------------------------------------------------------------------------

def test_confirmation_replay_rejected(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 7: Replay of an already-consumed confirmation token is rejected."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        req_id = res["req_id"]

        # First consumption succeeds
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=req_id)
        assert session is not None

        # Second consumption with same req_id must fail
        with pytest.raises(ValueError, match="already-consumed"):
            await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=req_id)

        await manager.terminate_call(TARGET_ID)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 8. Confirmation Destination Mismatch Rejected
# -----------------------------------------------------------------------------

def test_confirmation_destination_mismatch_rejected(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 8: Invoking confirmed call with a different user ID than confirmed raises ValueError."""
    async def _run():
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        req_id = res["req_id"]

        # Attempt to use req_id for a different target
        with pytest.raises(ValueError, match="Destination mismatch"):
            await manager.initiate_confirmed_outbound_call(target_user_id=GUEST_ID, req_id=req_id)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 9. Successful Mocked Outbound Call Lifecycle
# -----------------------------------------------------------------------------

def test_successful_mocked_outbound_call_lifecycle(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 9: Full lifecycle: prepared -> confirmed -> waiting -> accepted -> active -> ended."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )

        # 1. Prepare
        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID, purpose="Briefing")
        req_id = res["req_id"]

        # 2. Initiate confirmed call
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=req_id)
        assert session.state == "RINGING"
        assert session.direction == "OUTBOUND_MASTER"
        assert session.telethon_call_id == 555123
        assert session.telethon_access_hash == 999888777
        assert mock_adapter.init_exchange.called

        # 3. Intermediate waiting signaling
        await manager.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCallWaiting(
                id=555123,
                access_hash=999888777,
                date=None,
                admin_id=MASTER_ID,
                participant_id=TARGET_ID,
                protocol=MagicMock(),
                receive_date=None,
            ))
        )
        assert session.state == "CONNECTING"

        # 4. Peer accepts -> triggers DH key exchange and ConfirmCallRequest
        await manager.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCallAccepted(
                id=555123,
                access_hash=999888777,
                date=None,
                admin_id=MASTER_ID,
                participant_id=TARGET_ID,
                g_b=b"\x03" * 256,
                protocol=MagicMock(),
            ))
        )
        assert session.state == "ACCEPTED"
        assert mock_adapter.exchange_keys.called
        # ConfirmCallRequest sent via Telethon
        telethon_calls = [c.args[0] for c in mock_telethon.call_args_list if len(c.args) > 0]
        confirm_reqs = [r for r in telethon_calls if isinstance(r, ConfirmCallRequest)]
        assert len(confirm_reqs) == 1
        assert confirm_reqs[0].key_fingerprint == 123456789

        # 5. Active call event from Telegram
        await manager.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCall(
                id=555123,
                access_hash=999888777,
                date=None,
                admin_id=MASTER_ID,
                participant_id=TARGET_ID,
                g_a_or_b=b"\x04" * 256,
                key_fingerprint=123456789,
                protocol=MagicMock(),
                connections=[],
                start_date=None,
            ))
        )
        assert session.state == "CONNECTING"
        assert mock_adapter.connect_p2p.called
        manager._on_adapter_connection_change(TARGET_ID, "CONNECTED")
        assert session.state == "ACTIVE"

        # 6. Audio frame transmission
        audio_frame = b"\x11\x22" * (TG_FRAME_BYTES // 2)
        await session.audio_bridge.push_telegram_audio(audio_frame)
        await asyncio.sleep(0.05)

        # 7. Normal hangup
        await manager.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCallDiscarded(
                id=555123,
                reason=PhoneCallDiscardReasonHangup(),
                need_rating=False,
                need_debug=False,
                video=False,
            ))
        )

        assert manager.active_call_count == 0
        assert bot_notify.called
        notify_msg = bot_notify.call_args.args[0]
        assert "Outbound Call Report" in notify_msg
        assert str(TARGET_ID) in notify_msg
        assert "COMPLETED" in notify_msg

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 10. Recipient Rejection (Busy)
# -----------------------------------------------------------------------------

def test_recipient_rejection_busy(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 10: Remote peer rejects call with BUSY."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])

        # Discarded with Busy
        await manager.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCallDiscarded(
                id=555123,
                reason=PhoneCallDiscardReasonBusy(),
                need_rating=False,
                need_debug=False,
                video=False,
            ))
        )

        assert manager.active_call_count == 0
        assert bot_notify.called
        notify_msg = bot_notify.call_args.args[0]
        assert "BUSY" in notify_msg

        # Persistence check
        records = temp_db.list_recent_calls(peer_user_id=TARGET_ID)
        assert len(records) == 1
        assert records[0]["status"] == "BUSY"
        assert records[0]["direction"] == "OUTBOUND_MASTER"

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 11. Recipient Unavailable / Missed
# -----------------------------------------------------------------------------

def test_recipient_unavailable_missed(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 11: Remote peer misses or does not answer call."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])

        # Discarded with Missed
        await manager.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCallDiscarded(
                id=555123,
                reason=PhoneCallDiscardReasonMissed(),
                need_rating=False,
                need_debug=False,
                video=False,
            ))
        )

        assert manager.active_call_count == 0
        assert bot_notify.called
        notify_msg = bot_notify.call_args.args[0]
        assert "MISSED" in notify_msg

        records = temp_db.list_recent_calls(peer_user_id=TARGET_ID)
        assert len(records) == 1
        assert records[0]["status"] == "MISSED"

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 12. Telegram Signaling Failure
# -----------------------------------------------------------------------------

def test_telegram_signaling_failure(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 12: Telegram signaling failure during RequestCallRequest or ConfirmCallRequest."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()

        # Part A: Telethon raises during RequestCallRequest
        mock_telethon.side_effect = RuntimeError("Telethon connection reset")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        with pytest.raises(RuntimeError, match="Telethon connection reset"):
            await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])

        assert manager.active_call_count == 0
        assert bot_notify.called
        assert "FAILED_SIGNALING" in bot_notify.call_args.args[0]

        # Reset mock for Part B
        mock_telethon.side_effect = None
        mock_telethon.return_value = PhoneCallWaiting(
            id=555124,
            access_hash=999888778,
            date=None,
            admin_id=MASTER_ID,
            participant_id=TARGET_ID,
            protocol=MagicMock(),
            receive_date=None,
        )
        bot_notify.reset_mock()

        # Part B: Telethon raises during ConfirmCallRequest in _handle_call_accepted
        # Fresh manager for Part B to simulate process restart post-quarantine
        manager_b = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )
        res2 = manager_b.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        session = await manager_b.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res2["req_id"])

        mock_telethon.side_effect = RuntimeError("Signaling timeout on confirm")
        await manager_b.handle_update_phone_call(
            UpdatePhoneCall(phone_call=PhoneCallAccepted(
                id=555124,
                access_hash=999888778,
                date=None,
                admin_id=MASTER_ID,
                participant_id=TARGET_ID,
                g_b=b"\x03" * 256,
                protocol=MagicMock(),
            ))
        )

        assert manager_b.active_call_count == 0
        assert bot_notify.called
        assert "FAILED_SIGNALING" in bot_notify.call_args.args[0]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 13. NTgCalls Failure During Outbound Allocation/Exchange
# -----------------------------------------------------------------------------

def test_ntgcalls_failure_during_outbound_allocation_or_exchange(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 13: Media adapter failure during outbound allocation or DH init."""
    async def _run():
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()

        # Part A: create_p2p_call fails
        mock_adapter.create_p2p_call.return_value = False
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        with pytest.raises(RuntimeError, match="Failed to allocate NTgCalls P2P call"):
            await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])

        assert manager.active_call_count == 0
        assert bot_notify.called
        assert "FAILED_NTGCALLS_ALLOCATION" in bot_notify.call_args.args[0]

        # Part B: init_exchange raises
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.side_effect = RuntimeError("DH computation error")
        bot_notify.reset_mock()

        # Fresh manager for Part B to simulate process restart post-quarantine
        manager_b = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            bot_notifier=bot_notify,
        )
        res2 = manager_b.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        with pytest.raises(RuntimeError, match="DH computation error"):
            await manager_b.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res2["req_id"])

        assert manager_b.active_call_count == 0
        assert bot_notify.called
        assert "FAILED_DH_INIT" in bot_notify.call_args.args[0]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 14. Gemini Initialization Failure During Outbound Call Setup
# -----------------------------------------------------------------------------

def test_gemini_initialization_failure_outbound(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 14: Gemini Live connection failure cleanly aborts call and notifies Master."""
    async def _run():
        def failing_factory(**kwargs):
            session = MagicMock()
            session.start = AsyncMock(side_effect=ConnectionError("Gemini endpoint unreachable"))
            session.close = AsyncMock()
            return session

        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=failing_factory,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        with pytest.raises(ConnectionError, match="Gemini endpoint unreachable"):
            await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])

        assert manager.active_call_count == 0
        assert bot_notify.called
        assert "FAILED_GEMINI_INIT" in bot_notify.call_args.args[0]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 15. Call Timeout and Cleanup
# -----------------------------------------------------------------------------

def test_call_timeout_and_cleanup(temp_db, monkeypatch, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 15: Outbound call duration timeout triggers automatic termination and report."""
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    settings = get_telegram_voice_settings()
    object.__setattr__(settings, "max_call_seconds", 1)

    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])
        session.started_at = time.time()

        # Wait for timeout to fire (max 1 second in settings)
        await asyncio.sleep(1.2)

        assert manager.active_call_count == 0
        assert bot_notify.called
        notify_msg = bot_notify.call_args.args[0]
        assert "TIMEOUT" in notify_msg

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 16. MASTER Call Notification Sent
# -----------------------------------------------------------------------------

def test_master_call_notification_sent(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 16: Master notification contains destination, status, duration, summary."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])
        session.started_at = time.time() - 42.0

        await manager.terminate_call(TARGET_ID, reason="NORMAL")

        assert bot_notify.called
        msg = bot_notify.call_args.args[0]
        assert f"Target User ID: {TARGET_ID}" in msg
        assert "Status: COMPLETED" in msg
        assert "Termination Reason: NORMAL" in msg
        assert "Duration: 42s" in msg
        assert "Summary:" in msg

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 17. Call Record Persistence (direction="OUTBOUND_MASTER")
# -----------------------------------------------------------------------------

def test_call_record_persistence_direction_outbound_master(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 17: Database record contains peer_user_id, status, duration, direction='OUTBOUND_MASTER'."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])
        session.started_at = time.time() - 15.0

        await manager.terminate_call(TARGET_ID, reason="FINISHED")

        records = temp_db.list_recent_calls(peer_user_id=TARGET_ID)
        assert len(records) == 1
        rec = records[0]
        assert rec["peer_user_id"] == TARGET_ID
        assert rec["direction"] == "OUTBOUND_MASTER"
        assert rec["status"] == "COMPLETED"
        assert rec["duration_seconds"] >= 15
        assert "FINISHED" in rec["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 18. MASTER-Only Third-Party Message Authorization
# -----------------------------------------------------------------------------

def test_master_only_third_party_message_authorization(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 18: MASTER can prepare third-party message; enters confirmation gate."""
    registry = GuestRegistry(store=temp_db)
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    res = manager.prepare_outbound_message(
        caller_user_id=MASTER_ID,
        target_user_id=TARGET_ID,
        message_text="Hello, this is an update.",
    )
    assert res["authorized"] is True
    assert res["caller_user_id"] == MASTER_ID
    assert res["target_user_id"] == TARGET_ID
    assert res["message_text"] == "Hello, this is an update."
    assert res["status"] == "AWAITING_MASTER_CONFIRMATION"
    assert confirm_gate["show"].called


# -----------------------------------------------------------------------------
# 19. Guest Third-Party Message Rejection
# -----------------------------------------------------------------------------

def test_guest_third_party_message_rejection(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 19: GUEST attempting to send third-party message raises PermissionError."""
    registry = GuestRegistry(store=temp_db)
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        guest_registry=registry,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    with pytest.raises(PermissionError, match="Only the MASTER owner can command F.R.I.D.A.Y. to send outbound messages"):
        manager.prepare_outbound_message(
            caller_user_id=GUEST_ID,
            target_user_id=TARGET_ID,
            message_text="Unauthorized spam",
        )

    assert not confirm_gate["show"].called
    assert len(manager._pending_outbound_messages) == 0


# -----------------------------------------------------------------------------
# 20. Confirmation Required Before Third-Party Messaging
# -----------------------------------------------------------------------------

def test_confirmation_required_before_third_party_messaging(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 20: Message is NOT sent before confirmation; delivered upon confirmation."""
    async def _run():
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_message(
            caller_user_id=MASTER_ID,
            target_user_id=TARGET_ID,
            message_text="Mission briefing details.",
        )
        req_id = res["req_id"]

        # Telethon client must NOT have sent anything yet
        mock_telethon.send_message.assert_not_called()

        # Send confirmed message
        deliver_res = await manager.send_confirmed_message(target_user_id=TARGET_ID, req_id=req_id)
        assert deliver_res["status"] == "DELIVERED"
        mock_telethon.send_message.assert_awaited_once_with(TARGET_ID, "Mission briefing details.")

        # Master notified of delivery
        assert bot_notify.called
        assert "DELIVERED" in bot_notify.call_args.args[0]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 21. Message Delivery Failure Handling
# -----------------------------------------------------------------------------

def test_message_delivery_failure_handling(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 21: Failure to send message via Telethon is caught, Master notified, and raised."""
    async def _run():
        registry = GuestRegistry(store=temp_db)
        bot_notify = AsyncMock()
        mock_telethon.send_message.side_effect = RuntimeError("Peer user is deactivated or privacy restricted")

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            bot_notifier=bot_notify,
        )

        res = manager.prepare_outbound_message(
            caller_user_id=MASTER_ID,
            target_user_id=TARGET_ID,
            message_text="Will fail delivery.",
        )
        req_id = res["req_id"]

        with pytest.raises(RuntimeError, match="Peer user is deactivated"):
            await manager.send_confirmed_message(target_user_id=TARGET_ID, req_id=req_id)

        assert bot_notify.called
        notify_text = bot_notify.call_args.args[0]
        assert "FAILED" in notify_text
        assert "Peer user is deactivated" in notify_text

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 22. No Credentials or Session Strings in Logs
# -----------------------------------------------------------------------------

def test_no_credentials_or_session_strings_in_logs(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter, caplog):
    """Scenario 22: Verify sensitive API hash, session strings, and bot tokens never appear in logs."""
    async def _run():
        caplog.set_level(logging.DEBUG)
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])
        await manager.terminate_call(TARGET_ID)

        logs = caplog.text
        # Assert secrets are absent
        assert "test_hash" not in logs
        assert "test_str" not in logs
        assert "FRIDAY_TELEGRAM_USER_API_HASH" not in logs

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 23. No Raw Audio Persistence
# -----------------------------------------------------------------------------

def test_no_raw_audio_persistence(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter, tmp_path):
    """Scenario 23: Outbound audio flows through RAM queues with zero disk audio files."""
    async def _run():
        factory, _, _ = create_mock_gemini_factory()
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
        )

        res = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        session = await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=res["req_id"])

        # Stream audio chunks into bridge
        for _ in range(5):
            await session.audio_bridge.push_telegram_audio(b"\x00\x05" * (TG_FRAME_BYTES // 2))
        await asyncio.sleep(0.05)

        await manager.terminate_call(TARGET_ID)

        # Verify no audio files on disk
        for p in Path(tempfile.gettempdir()).glob("*.wav"):
            assert False, f"Found leaked WAV file: {p}"
        for p in Path(tempfile.gettempdir()).glob("*.pcm"):
            assert False, f"Found leaked PCM file: {p}"

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 24. No Unauthorized Tool Execution by Caller
# -----------------------------------------------------------------------------

def test_no_unauthorized_tool_execution_by_caller(temp_db, voice_settings, confirm_gate, mock_telethon, mock_adapter):
    """Scenario 24: Role-based tool filtering enforces strict bounds on call interactions."""
    async def _run():
        registry = GuestRegistry(store=temp_db)
        client = TelegramVoiceClient(
            settings=voice_settings,
            call_manager=CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                guest_registry=registry,
                persistence_store=temp_db,
                settings=voice_settings,
            ),
        )

        # Check client facade methods
        # Master can prepare
        outbound_res = client.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        assert outbound_res["authorized"] is True

        # Guest cannot prepare
        with pytest.raises(PermissionError):
            client.prepare_outbound_call(caller_user_id=GUEST_ID, target_user_id=TARGET_ID)

        # Guest cannot prepare outbound message
        with pytest.raises(PermissionError):
            client.prepare_outbound_message(caller_user_id=GUEST_ID, target_user_id=TARGET_ID, message_text="No")

    asyncio.run(_run())
