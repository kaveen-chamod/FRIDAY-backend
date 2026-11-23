"""
Automated unit tests for F.R.I.D.A.Y. Telegram MTProto Voice Calling Phase 3.2.

Covers:
- NTgCallsAdapter initialization and graceful degradation.
- CallManager lifecycle (ringing, active, timeout, discard, cleanup).
- Guest auto-registration, RBAC, and rate limit gating.
- Concurrency limit enforcement.
- Outbound call authorization (Master-only vs Guest rejection).
- Bidirectional audio streaming between AudioBridge and NTgCallsAdapter.
- Telethon client event wiring.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import (
    AcceptCallRequest,
    DiscardCallRequest,
    SendSignalingDataRequest,
)
from telethon.tl.types import (
    PhoneCall,
    PhoneCallAccepted,
    PhoneCallDiscarded,
    PhoneCallDiscardReasonBusy,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscardReasonMissed,
    PhoneCallRequested,
    UpdatePhoneCall,
    UpdatePhoneCallSignalingData,
)

from app.telegram_voice.audio_bridge import (
    GEMINI_OUT_FRAME_BYTES,
    TG_FRAME_BYTES,
    AudioBridge,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.guest_registry import GuestRegistry
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from app.telegram_voice.client import TelegramVoiceClient
from memory.persistence import PersistenceStore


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
def mock_telethon():
    client = AsyncMock()
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=NTgCallsAdapter)
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.initialize.return_value = True
    adapter.create_p2p_call.return_value = True
    adapter.init_exchange.return_value = b"\x01" * 256
    adapter.exchange_keys.return_value = True
    adapter.connect_p2p.return_value = True
    adapter.send_signaling_data.return_value = True
    adapter.send_audio_frame.return_value = True
    adapter.stop_call.return_value = True

    # Keep track of registered callbacks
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
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    monkeypatch.setenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", "true")
    return get_telegram_voice_settings()


@pytest.fixture(autouse=True)
def mock_gemini_live_session():
    with patch("app.telegram_voice.call_manager.GeminiLiveSession") as mock_cls:
        session_instance = AsyncMock()
        session_instance.is_active = True
        session_instance.metrics = {"inbound_frames_sent": 0, "outbound_chunks_received": 0}
        session_instance.start = AsyncMock(return_value=True)
        session_instance.close = AsyncMock()
        mock_cls.return_value = session_instance
        yield mock_cls


# -----------------------------------------------------------------------------
# 1. Adapter Initialization & Graceful Fallback
# -----------------------------------------------------------------------------

def test_ntgcalls_adapter_initialization_native():
    adapter = NTgCallsAdapter()
    if adapter.is_available:
        success = adapter.initialize()
        assert success is True
        assert adapter.is_initialized is True
        adapter.close()
        assert adapter.is_initialized is False


def test_ntgcalls_adapter_fallback_when_unavailable():
    with patch("app.telegram_voice.ntgcalls_adapter._NTGCALLS_AVAILABLE", False):
        adapter = NTgCallsAdapter()
        assert adapter.is_available is False
        assert adapter.initialize() is False
        assert asyncio.run(adapter.create_p2p_call(12345)) is False
        assert adapter.send_audio_frame(12345, b"\x00" * TG_FRAME_BYTES) is False


# -----------------------------------------------------------------------------
# 2. Inbound Call: Unknown User Auto-Registration and Acceptance
# -----------------------------------------------------------------------------

def test_inbound_call_unknown_user_auto_registers_and_accepts(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        caller_id = 1000001
        call_req = PhoneCallRequested(
            id=777,
            access_hash=888,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        update = UpdatePhoneCall(phone_call=call_req)
        await manager.handle_update_phone_call(update)

        # 1. User auto-registered in guest directory
        guest = temp_db.get_guest(caller_id)
        assert guest is not None
        assert guest["user_id"] == caller_id
        assert guest["role"] == "GUEST"

        # 2. Active session created with isolated AudioBridge
        session = manager.get_session(caller_id)
        assert session is not None
        assert session.numeric_user_id == caller_id
        assert session.role == "GUEST"
        assert session.direction == "INCOMING_GUEST"
        assert session.state == "RINGING"
        assert isinstance(session.audio_bridge, AudioBridge)

        # 3. Telethon AcceptCallRequest was called
        mock_telethon.assert_awaited()
        sent_request = mock_telethon.call_args[0][0]
        assert isinstance(sent_request, AcceptCallRequest)
        assert sent_request.peer.id == 777

        # Cleanup
        await manager.terminate_call(caller_id)
        assert manager.get_session(caller_id) is None

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 3. Inbound Call: Blocked Guest Rejected with Busy
# -----------------------------------------------------------------------------

def test_inbound_call_blocked_guest_rejected_busy(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        caller_id = 1000002
        temp_db.register_or_update_guest(user_id=caller_id, username="spammer")
        temp_db.set_guest_blocked(caller_id, True)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        call_req = PhoneCallRequested(
            id=778,
            access_hash=889,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        update = UpdatePhoneCall(phone_call=call_req)
        await manager.handle_update_phone_call(update)

        # Must NOT be in active sessions
        assert manager.get_session(caller_id) is None

        # Telethon DiscardCallRequest with PhoneCallDiscardReasonBusy
        mock_telethon.assert_awaited_once()
        discard_req = mock_telethon.call_args[0][0]
        assert isinstance(discard_req, DiscardCallRequest)
        assert isinstance(discard_req.reason, PhoneCallDiscardReasonBusy)

        # Persistence store records rejection
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        assert calls[0]["status"] == "REJECTED_GUEST_BLOCKED"
        assert "GUEST_BLOCKED" in calls[0]["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 4. Inbound Call: Rate-Limited Guest Rejected with Missed
# -----------------------------------------------------------------------------

def test_inbound_call_rate_limited_guest_rejected_missed(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        caller_id = 1000003
        temp_db.register_or_update_guest(user_id=caller_id, username="frequent_caller")

        registry = GuestRegistry(store=temp_db)
        # Saturate hourly rate limit (max 3 calls)
        for _ in range(3):
            registry.check_admission(caller_id, active_calls_count=0, max_user_hour=3)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        call_req = PhoneCallRequested(
            id=779,
            access_hash=890,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        update = UpdatePhoneCall(phone_call=call_req)
        await manager.handle_update_phone_call(update)

        assert manager.get_session(caller_id) is None
        mock_telethon.assert_awaited_once()
        discard_req = mock_telethon.call_args[0][0]
        assert isinstance(discard_req, DiscardCallRequest)
        assert isinstance(discard_req.reason, PhoneCallDiscardReasonMissed)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 5. Inbound Call: Concurrency Limit Enforcement
# -----------------------------------------------------------------------------

def test_inbound_call_concurrency_limit_rejected(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,  # max_concurrent_calls = 1
        )

        caller_1 = 1000004
        call_req_1 = PhoneCallRequested(
            id=101,
            access_hash=201,
            date=123456,
            admin_id=caller_1,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_1))
        assert manager.active_call_count == 1

        # Second caller arrives while first is active
        caller_2 = 1000005
        call_req_2 = PhoneCallRequested(
            id=102,
            access_hash=202,
            date=123457,
            admin_id=caller_2,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_2))

        # Second caller rejected
        assert manager.active_call_count == 1
        assert manager.get_session(caller_2) is None

        # Check store recorded rejection for caller 2
        calls_2 = temp_db.list_recent_calls(peer_user_id=caller_2)
        assert len(calls_2) == 1
        assert calls_2[0]["status"] == "REJECTED_CONCURRENCY"

        await manager.terminate_call(caller_1)
        assert manager.active_call_count == 0

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 6. Active Call State Transition and P2P Connection
# -----------------------------------------------------------------------------

def test_call_state_transitions_to_active_and_p2p(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        caller_id = 1000006
        call_req = PhoneCallRequested(
            id=555,
            access_hash=666,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(caller_id)
        assert session.state == "RINGING"

        # Transition to ACTIVE via PhoneCall
        active_call = PhoneCall(
            id=555,
            access_hash=666,
            date=123457,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_or_b=b"\x02" * 256,
            key_fingerprint=123456789012345,
            protocol=MagicMock(),
            connections=[],
            start_date=123457,
            p2p_allowed=True,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))

        assert session.state == "CONNECTING"
        mock_adapter.exchange_keys.assert_called_once_with(caller_id, b"\x02" * 256, 123456789012345)
        mock_adapter.connect_p2p.assert_called_once()

        # Simulate NTgCalls connection established
        manager._on_adapter_connection_change(caller_id, "CONNECTED")
        assert session.state == "ACTIVE"
        assert session.started_at is not None

        await manager.terminate_call(caller_id)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 7. Signaling Data Forwarding
# -----------------------------------------------------------------------------

def test_signaling_data_forwarding(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        caller_id = 1000007
        call_req = PhoneCallRequested(
            id=888,
            access_hash=999,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        # Remote MTProto signaling update -> forward to NTgCalls
        sig_update = UpdatePhoneCallSignalingData(
            phone_call_id=888,
            data=b"mock_signaling_payload_123",
        )
        await manager.handle_signaling_data(sig_update)
        mock_adapter.send_signaling_data.assert_called_once_with(caller_id, b"mock_signaling_payload_123")

        # Native NTgCalls signaling event -> forward to Telethon
        assert len(mock_adapter._sig_handlers) > 0
        native_sig_handler = mock_adapter._sig_handlers[0]
        native_sig_handler(caller_id, b"outbound_native_signaling")

        # Give event loop a cycle to schedule the task
        await asyncio.sleep(0.05)
        # Verify SendSignalingDataRequest was sent
        sent_calls = [
            c[0][0] for c in mock_telethon.call_args_list if isinstance(c[0][0], SendSignalingDataRequest)
        ]
        assert len(sent_calls) == 1
        assert sent_calls[0].peer.id == 888
        assert sent_calls[0].data == b"outbound_native_signaling"

        await manager.terminate_call(caller_id)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 8. Bidirectional Audio Streaming Bridge
# -----------------------------------------------------------------------------

def test_bidirectional_audio_streaming(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        caller_id = 1000008
        call_req = PhoneCallRequested(
            id=444,
            access_hash=555,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(caller_id)
        session.state = "ACTIVE"

        # A: Gemini (24 kHz) -> AudioBridge -> Outbound Worker -> NTgCalls (48 kHz)
        gemini_frame = b"\x10\x00" * (GEMINI_OUT_FRAME_BYTES // 2)
        await session.audio_bridge.push_gemini_audio(gemini_frame)

        # Let the worker run
        await asyncio.sleep(0.1)
        mock_adapter.send_audio_frame.assert_called()
        call_args = mock_adapter.send_audio_frame.call_args[0]
        assert call_args[0] == caller_id
        assert len(call_args[1]) == TG_FRAME_BYTES  # Exactly 1,920 bytes (48 kHz 20 ms)

        # B: NTgCalls (48 kHz) -> Callback -> AudioBridge -> Gemini (16 kHz)
        assert len(mock_adapter._audio_handlers) > 0
        audio_cb = mock_adapter._audio_handlers[0]
        pcm_48k = b"\x20\x00" * (TG_FRAME_BYTES // 2)
        audio_cb(caller_id, pcm_48k)

        await asyncio.sleep(0.05)
        gemini_in = await session.audio_bridge.get_gemini_frame()
        assert gemini_in is not None
        assert len(gemini_in) == 640  # Exactly 640 bytes (16 kHz 20 ms)

        await manager.terminate_call(caller_id)

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 9. Call Duration Timeout Monitor
# -----------------------------------------------------------------------------

def test_call_duration_timeout(temp_db, mock_telethon, mock_adapter, monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "123")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "abc")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "xyz")
        monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
        monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")  # overridden in test
        monkeypatch.setenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", "true")
        settings = get_telegram_voice_settings()
        # Create custom settings with 1 second timeout
        object.__setattr__(settings, "max_call_seconds", 1)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=settings,
        )

        caller_id = 1000009
        call_req = PhoneCallRequested(
            id=333,
            access_hash=444,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        assert manager.get_session(caller_id) is not None

        # Wait for the 1-second timeout task to fire
        await asyncio.sleep(1.2)

        # Call should have been automatically terminated
        assert manager.get_session(caller_id) is None
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        assert calls[0]["status"] == "COMPLETED"
        assert "TIMEOUT" in calls[0]["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 10. Outbound Call Preparation: Master vs Guest Authorization
# -----------------------------------------------------------------------------

def test_outbound_call_authorization_master_vs_guest(temp_db, voice_settings, monkeypatch):
    master_id = 999999999
    guest_id = 111111111
    target_id = 888888888

    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(master_id))
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    manager = CallManager(
        persistence_store=temp_db,
        settings=voice_settings,
    )

    # 1. Master authorization succeeds
    prep = manager.prepare_outbound_call(caller_user_id=master_id, target_user_id=target_id)
    assert prep["authorized"] is True
    assert prep["status"] == "AWAITING_MASTER_CONFIRMATION"

    # 2. Guest authorization strictly rejected with PermissionError
    with pytest.raises(PermissionError, match="Only the MASTER owner"):
        manager.prepare_outbound_call(caller_user_id=guest_id, target_user_id=target_id)


# -----------------------------------------------------------------------------
# 11. Call Termination & Resource Cleanup
# -----------------------------------------------------------------------------

def test_call_termination_and_cleanup(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        caller_id = 1000010
        call_req = PhoneCallRequested(
            id=222,
            access_hash=333,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(caller_id)
        assert session is not None

        # Simulate remote hangup
        discarded = PhoneCallDiscarded(
            id=222,
            reason=PhoneCallDiscardReasonHangup(),
            need_rating=False,
            need_debug=False,
            video=False,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=discarded))

        # Session removed
        assert manager.get_session(caller_id) is None

        # Adapter stopped
        mock_adapter.stop_call.assert_called_with(caller_id)

        # AudioBridge closed
        assert session.audio_bridge.is_active is False

        # Store updated
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        assert calls[0]["status"] == "COMPLETED"
        assert "HANGUP" in calls[0]["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 12. TelegramVoiceClient Raw Event Dispatching
# -----------------------------------------------------------------------------

def test_telegram_voice_client_event_dispatch():
    async def _run():
        mock_call_mgr = AsyncMock(spec=CallManager)
        client = TelegramVoiceClient(call_manager=mock_call_mgr)

        hook_called = False

        def hook(upd):
            nonlocal hook_called
            hook_called = True

        client.register_call_handler(hook)

        # Test UpdatePhoneCall dispatch
        upd_call = UpdatePhoneCall(phone_call=MagicMock())
        await client._handle_raw_update(upd_call)
        assert hook_called is True
        mock_call_mgr.handle_update_phone_call.assert_awaited_once_with(upd_call)

        # Test UpdatePhoneCallSignalingData dispatch
        upd_sig = UpdatePhoneCallSignalingData(phone_call_id=123, data=b"sig")
        await client._handle_raw_update(upd_sig)
        mock_call_mgr.handle_signaling_data.assert_awaited_once_with(upd_sig)

    asyncio.run(_run())
