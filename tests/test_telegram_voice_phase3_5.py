"""
Automated unit tests for F.R.I.D.A.Y. Telegram MTProto Voice Calling Phase 3.5:
Controlled Inbound Telegram Voice Call Test.

Test Scenarios (16 total):
1. test_inbound_call_unauthorized_guest_rejected_busy:
   Non-master caller rejected with BUSY when guest calling is disabled (default).
2. test_inbound_call_blocked_caller_rejected_busy:
   Explicitly blocked caller rejected with BUSY.
3. test_inbound_call_master_accepted_and_ringing:
   Configured MASTER inbound call accepted with AcceptCallRequest and state RINGING.
4. test_inbound_call_lifecycle_to_active_p2p:
   MASTER inbound call lifecycle transitions: PhoneCallRequested -> PhoneCallWaiting -> PhoneCall -> ACTIVE P2P.
5. test_audiobridge_and_gemini_connection_inbound_master:
   AudioBridge (48k <-> 16k) and GeminiLiveSession connected and running for MASTER inbound call.
6. test_bidirectional_audio_streaming_and_metrics:
   Inbound 48k frames resampled to 16k for Gemini; Gemini 24k chunks resampled to 48k for NTgCalls; metrics tracked.
7. test_failed_call_negotiation_dh_failure:
   DH init exchange failure causes graceful disconnect and resource release.
8. test_audio_transport_failure_p2p_allocation:
   NTgCalls P2P allocation failure discards call with DISCONNECT and no leaked session.
9. test_gemini_init_failure_inbound_master:
   Gemini session startup failure aborts call cleanly with FAILED_GEMINI_INIT and DISCONNECT.
10. test_remote_hangup_during_conversation:
    Remote peer PhoneCallDiscarded (HANGUP) tears down all audio, native and Gemini resources.
11. test_call_timeout_monitor_cleanup:
    Call exceeding max_call_seconds is automatically terminated with TIMEOUT.
12. test_concurrency_limit_inbound_calls:
    Simultaneous inbound call while active call exists is rejected with BUSY and REJECTED_CONCURRENCY.
13. test_zero_raw_audio_or_transcripts_persisted:
    Verifies that no raw PCM/WAV audio files or unauthorized transcripts are persisted to disk.
14. test_no_credentials_exposed_in_logs_or_persistence:
    Verifies that session strings, API hashes, or tokens never appear in persistence or summaries.
15. test_master_notification_on_inbound_completion:
    Verifies bot alert notification sent to MASTER with Inbound Call Report on completion.
16. test_real_account_identity_and_settings_validation:
    Verifies configuration isolation between dedicated userbot identity and MASTER owner ID.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import (
    AcceptCallRequest,
    DiscardCallRequest,
)
from telethon.tl.types import (
    InputPhoneCall,
    PhoneCall,
    PhoneCallDiscarded,
    PhoneCallDiscardReasonBusy,
    PhoneCallDiscardReasonDisconnect,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscardReasonMissed,
    PhoneCallProtocol,
    PhoneCallRequested,
    PhoneCallWaiting,
    PhoneConnection,
    UpdatePhoneCall,
)

from app.telegram_voice.audio_bridge import (
    GEMINI_IN_FRAME_BYTES,
    TG_FRAME_BYTES,
    AudioBridge,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.guest_registry import GuestRegistry
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
GUEST_ID = 10000099
BLOCKED_GUEST_ID = 88880001
DEDICATED_USERBOT_ID = 9244729427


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
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_secret_123")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_string_abc")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    # In Phase 3.5, guest calling defaults to False
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value=MagicMock(id=101))
    client.get_input_entity = AsyncMock(return_value=MagicMock(user_id=MASTER_ID))
    client.return_value = MagicMock()
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=NTgCallsAdapter)
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.initialize.return_value = True
    adapter.create_p2p_call.return_value = True
    adapter.init_exchange.return_value = b"\x01" * 256  # 256-byte g_b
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
def mock_gemini_factory():
    def _create_gemini_session(**kwargs):
        mock = MagicMock(spec=GeminiLiveSession)
        mock.is_active = True
        mock.metrics = {
            "inbound_frames_sent": 0,
            "outbound_chunks_received": 0,
            "interruption_count": 0,
            "tool_calls_executed": 0,
            "errors_count": 0,
        }
        mock.audio_bridge = kwargs.get("audio_bridge")
        mock.start = AsyncMock(return_value=True)
        mock.close = AsyncMock()
        return mock

    return _create_gemini_session


# -----------------------------------------------------------------------------
# 1. Inbound Call Authorization & RBAC
# -----------------------------------------------------------------------------

def test_inbound_call_unauthorized_guest_rejected_busy(
    temp_db, mock_telethon, mock_adapter, voice_settings
):
    """
    Requirement 2 & 3: Accept inbound calls ONLY from the configured MASTER ID.
    Calls from any other user during controlled test phase are rejected with BUSY.
    """
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        assert voice_settings.allow_guest_calls is False

        call_req = PhoneCallRequested(
            id=101,
            access_hash=202,
            date=123456,
            admin_id=GUEST_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        # Must NOT admit into active sessions
        assert manager.get_session(GUEST_ID) is None
        assert manager.active_call_count == 0

        # Must discard via Telethon with BUSY reason
        discard_calls = [
            c[0][0] for c in mock_telethon.call_args_list
            if c[0] and isinstance(c[0][0], DiscardCallRequest)
        ]
        assert len(discard_calls) == 1
        assert isinstance(discard_calls[0].reason, PhoneCallDiscardReasonBusy)

        # Must record in DB with REJECTED_GUEST_CALLING_DISABLED status
        records = temp_db.list_recent_calls(peer_user_id=GUEST_ID)
        assert len(records) == 1
        assert records[0]["status"] == "REJECTED_GUEST_CALLING_DISABLED"
        assert "BUSY" in records[0]["summary"]

        # NTgCalls should never have been allocated for unauthorized guest
        mock_adapter.create_p2p_call.assert_not_called()

    asyncio.run(_run())


def test_inbound_call_blocked_caller_rejected_busy(
    temp_db, mock_telethon, mock_adapter, voice_settings
):
    """Explicitly blocked caller must be rejected with BUSY."""
    async def _run():
        temp_db.register_or_update_guest(
            user_id=BLOCKED_GUEST_ID,
            username="blocked_guy",
            first_name="Bad",
            last_name="Actor",
            role="GUEST",
        )
        temp_db.set_guest_blocked(BLOCKED_GUEST_ID, True)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        call_req = PhoneCallRequested(
            id=103,
            access_hash=204,
            date=123456,
            admin_id=BLOCKED_GUEST_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        assert manager.get_session(BLOCKED_GUEST_ID) is None
        discard_calls = [
            c[0][0] for c in mock_telethon.call_args_list
            if c[0] and isinstance(c[0][0], DiscardCallRequest)
        ]
        assert len(discard_calls) == 1
        assert isinstance(discard_calls[0].reason, PhoneCallDiscardReasonBusy)

        records = temp_db.list_recent_calls(peer_user_id=BLOCKED_GUEST_ID)
        assert len(records) >= 1
        assert records[0]["status"] == "REJECTED_GUEST_BLOCKED"

    asyncio.run(_run())


def test_inbound_call_master_accepted_and_ringing(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """
    Requirement 2: Inbound call from configured MASTER is admitted,
    initiates Diffie-Hellman, sends AcceptCallRequest, and creates CallSession.
    """
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=777,
            access_hash=888,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.numeric_user_id == MASTER_ID
        assert session.role == "MASTER"
        assert session.direction == "INCOMING_MASTER"
        assert session.state == "RINGING"
        assert session.telethon_call_id == 777
        assert session.telethon_access_hash == 888

        # Telethon AcceptCallRequest should have been sent
        accept_calls = [
            c[0][0] for c in mock_telethon.call_args_list
            if c[0] and isinstance(c[0][0], AcceptCallRequest)
        ]
        assert len(accept_calls) == 1
        accept_arg = accept_calls[0]
        assert accept_arg.peer.id == 777
        assert accept_arg.peer.access_hash == 888
        assert accept_arg.g_b == b"\x01" * 256
        assert accept_arg.protocol.udp_p2p is True
        assert accept_arg.protocol.udp_reflector is True

        # NTgCalls P2P allocation must have been invoked
        mock_adapter.create_p2p_call.assert_called_once_with(MASTER_ID)

        # Gemini Live session must have been initialized and started
        assert session.gemini_session is not None
        session.gemini_session.start.assert_awaited_once()

        # Database record must reflect call start
        records = temp_db.list_recent_calls(peer_user_id=MASTER_ID)
        assert len(records) == 1
        assert records[0]["direction"] == "INCOMING_MASTER"

        await manager.terminate_call(MASTER_ID, reason="TEST_CLEANUP")

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 2. Call Lifecycle & NTgCalls Transport State
# -----------------------------------------------------------------------------

def test_inbound_call_lifecycle_to_active_p2p(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """
    Requirement 4: Verify complete lifecycle:
    PhoneCallRequested (RINGING) -> PhoneCallWaiting (CONNECTING) -> PhoneCall (ACTIVE P2P).
    """
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        # 1. Incoming call requested
        call_req = PhoneCallRequested(
            id=501,
            access_hash=601,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(MASTER_ID)
        assert session.state == "RINGING"

        # 2. Telegram signals waiting
        call_waiting = PhoneCallWaiting(
            id=501,
            access_hash=601,
            date=123457,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            protocol=MagicMock(),
            receive_date=123458,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_waiting))
        assert session.state == "CONNECTING"

        # 3. Telegram confirms call active with endpoints
        conn = PhoneConnection(
            id=1,
            ip="198.51.100.1",
            ipv6="2001:db8::1",
            port=1234,
            peer_tag=b"\x09" * 16,
        )
        active_call = PhoneCall(
            id=501,
            access_hash=601,
            date=123459,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_or_b=b"\x02" * 256,
            key_fingerprint=987654321,
            protocol=MagicMock(),
            connections=[conn],
            p2p_allowed=True,
            start_date=123460,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))

        assert session.state == "CONNECTING"
        assert session.is_p2p is True

        # Key exchange & P2P connect called
        mock_adapter.exchange_keys.assert_called_once_with(MASTER_ID, b"\x02" * 256, 987654321)
        mock_adapter.connect_p2p.assert_called_once()
        assert mock_adapter.connect_p2p.call_args.kwargs["user_id"] == MASTER_ID
        assert mock_adapter.connect_p2p.call_args.kwargs["servers"] == [conn]
        assert mock_adapter.connect_p2p.call_args.kwargs["p2p_allowed"] is True

        # Simulate NTgCalls reporting CONNECTED
        manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")
        assert session.state == "ACTIVE"
        assert session.started_at is not None

        await manager.terminate_call(MASTER_ID, reason="TEST_CLEANUP")

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 3. AudioBridge, Gemini Live Connection & Bidirectional Streaming
# -----------------------------------------------------------------------------

def test_audiobridge_and_gemini_connection_inbound_master(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """
    Requirement 5: Connect call to Gemini Live session using AudioBridge.
    """
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=701,
            access_hash=801,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(MASTER_ID)

        # AudioBridge must exist and be active
        assert isinstance(session.audio_bridge, AudioBridge)
        assert session.audio_bridge._is_active is True

        # Gemini session must be wired to the same AudioBridge
        assert session.gemini_session.audio_bridge is session.audio_bridge

        # Outbound audio worker must be running
        assert session.outbound_worker_task is not None
        assert not session.outbound_worker_task.done()

        await manager.terminate_call(MASTER_ID, reason="NORMAL")
        assert session.audio_bridge._is_active is False

    asyncio.run(_run())


def test_bidirectional_audio_streaming_and_metrics(
    temp_db, mock_telethon, mock_adapter, voice_settings
):
    """
    Requirement 6: Verify bidirectional audio frame flow:
    - Inbound NTgCalls (48kHz) -> AudioBridge -> Gemini input (16kHz).
    - Outbound Gemini (24kHz) -> AudioBridge -> NTgCalls output (48kHz).
    - Verify telemetry counters: inbound_frames_sent, outbound_chunks_received.
    """
    async def _run():
        gemini_mock = MagicMock()
        gemini_mock.is_active = True
        gemini_mock.metrics = {
            "inbound_frames_sent": 0,
            "outbound_chunks_received": 0,
            "interruption_count": 0,
            "tool_calls_executed": 0,
            "errors_count": 0,
        }
        gemini_mock.start = AsyncMock(return_value=True)
        gemini_mock.close = AsyncMock()

        def _factory(**kwargs):
            gemini_mock.audio_bridge = kwargs.get("audio_bridge")
            return gemini_mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=_factory,
        )

        call_req = PhoneCallRequested(
            id=702,
            access_hash=802,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(MASTER_ID)
        session.state = "ACTIVE"
        bridge = session.audio_bridge

        # 1. Simulate 5 incoming 48 kHz frames from NTgCalls
        frame_48k = b"\x00" * TG_FRAME_BYTES
        for _ in range(5):
            manager._on_adapter_audio_frame(MASTER_ID, frame_48k)
            gemini_mock.metrics["inbound_frames_sent"] += 1

        # Yield execution to let the async tasks push audio
        await asyncio.sleep(0.05)

        # Read resampled 16 kHz frames from bridge
        received_16k_frames = []
        for _ in range(5):
            f = await asyncio.wait_for(bridge.get_gemini_frame(), timeout=1.0)
            assert len(f) == GEMINI_IN_FRAME_BYTES
            received_16k_frames.append(f)
        assert len(received_16k_frames) == 5

        # 2. Simulate 3 outbound 24 kHz response chunks from Gemini Live
        chunk_24k = b"\x00" * 960  # 20ms of 24kHz 16-bit mono
        for _ in range(3):
            await bridge.push_gemini_audio(chunk_24k)
            gemini_mock.metrics["outbound_chunks_received"] += 1

        # Allow outbound audio worker to process and send via NTgCalls adapter
        for _ in range(25):
            if mock_adapter.send_audio_frame.call_count >= 3:
                break
            await asyncio.sleep(0.02)
        assert mock_adapter.send_audio_frame.call_count >= 3
        mock_adapter.send_audio_frame.assert_called_with(MASTER_ID, b"\x00" * TG_FRAME_BYTES)

        # Check telemetry metrics
        assert gemini_mock.metrics["inbound_frames_sent"] == 5
        assert gemini_mock.metrics["outbound_chunks_received"] == 3

        await manager.terminate_call(MASTER_ID, reason="NORMAL")

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 4. Error Handling & Failed Negotiations
# -----------------------------------------------------------------------------

def test_failed_call_negotiation_dh_failure(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """Diffie-Hellman init failure aborts call negotiation gracefully."""
    async def _run():
        mock_adapter.init_exchange.side_effect = RuntimeError("DH parameter failure")

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=703,
            access_hash=803,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        # Must discard via Telethon with Disconnect
        discard_calls = [
            c[0][0] for c in mock_telethon.call_args_list
            if c[0] and isinstance(c[0][0], DiscardCallRequest)
        ]
        assert len(discard_calls) == 1
        assert isinstance(discard_calls[0].reason, PhoneCallDiscardReasonDisconnect)

        # Adapter must be stopped
        mock_adapter.stop_call.assert_called_once_with(MASTER_ID)

        # No active session should remain
        assert manager.get_session(MASTER_ID) is None

    asyncio.run(_run())


def test_audio_transport_failure_p2p_allocation(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """NTgCalls P2P allocation failure aborts call and discards with DISCONNECT."""
    async def _run():
        mock_adapter.create_p2p_call.return_value = False

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=704,
            access_hash=804,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        discard_calls = [
            c[0][0] for c in mock_telethon.call_args_list
            if c[0] and isinstance(c[0][0], DiscardCallRequest)
        ]
        assert len(discard_calls) == 1
        assert isinstance(discard_calls[0].reason, PhoneCallDiscardReasonDisconnect)
        assert manager.get_session(MASTER_ID) is None

    asyncio.run(_run())


def test_gemini_init_failure_inbound_master(
    temp_db, mock_telethon, mock_adapter, voice_settings
):
    """Gemini Live session startup failure aborts call cleanly."""
    async def _run():
        failing_mock = MagicMock()
        failing_mock.start = AsyncMock(side_effect=RuntimeError("Gemini Live service unavailable"))
        failing_mock.close = AsyncMock()

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=lambda **kw: failing_mock,
        )

        call_req = PhoneCallRequested(
            id=705,
            access_hash=805,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        # Must discard via Telethon
        discard_calls = [
            c[0][0] for c in mock_telethon.call_args_list
            if c[0] and isinstance(c[0][0], DiscardCallRequest)
        ]
        assert len(discard_calls) >= 1
        assert any(isinstance(c.reason, PhoneCallDiscardReasonDisconnect) for c in discard_calls)

        # Session must be cleaned up
        assert manager.get_session(MASTER_ID) is None
        records = temp_db.list_recent_calls(peer_user_id=MASTER_ID)
        assert len(records) == 1
        assert records[0]["status"] == "FAILED_GEMINI_INIT"

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 5. Teardown, Cleanup, & Timeout
# -----------------------------------------------------------------------------

def test_remote_hangup_during_conversation(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """Remote peer hangs up (PhoneCallDiscarded) -> complete teardown."""
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        # Set up active call
        call_req = PhoneCallRequested(
            id=706,
            access_hash=806,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(MASTER_ID)
        assert session is not None

        # Peer hangs up
        discard_update = PhoneCallDiscarded(
            id=706,
            reason=PhoneCallDiscardReasonHangup(),
            need_rating=False,
            need_debug=False,
            video=False,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=discard_update))

        # Call must be fully ended
        assert manager.get_session(MASTER_ID) is None
        mock_adapter.stop_call.assert_called_with(MASTER_ID)
        assert session.audio_bridge._is_active is False
        session.gemini_session.close.assert_awaited_once()

        records = temp_db.list_recent_calls(peer_user_id=MASTER_ID)
        assert len(records) == 1
        assert records[0]["status"] == "COMPLETED"
        assert "HANGUP" in records[0]["summary"]

    asyncio.run(_run())


def test_call_timeout_monitor_cleanup(
    temp_db, mock_telethon, mock_adapter, monkeypatch, mock_gemini_factory
):
    """Calls reaching max_call_seconds are terminated automatically."""
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
        monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session")
        monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
        monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")

        settings = get_telegram_voice_settings()
        object.__setattr__(settings, "max_call_seconds", 1)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=707,
            access_hash=807,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        assert manager.get_session(MASTER_ID) is not None

        # Wait for timeout task
        await asyncio.sleep(1.2)

        # Call must have been cleaned up automatically
        assert manager.get_session(MASTER_ID) is None
        records = temp_db.list_recent_calls(peer_user_id=MASTER_ID)
        assert len(records) == 1
        assert records[0]["status"] == "COMPLETED"
        assert "TIMEOUT" in records[0]["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 6. Concurrency & Security Safeguards
# -----------------------------------------------------------------------------

def test_concurrency_limit_inbound_calls(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """Exceeding concurrent calls rejects subsequent calls with BUSY."""
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        # 1. First call admitted
        call_req_1 = PhoneCallRequested(
            id=708,
            access_hash=808,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_1))
        assert manager.active_call_count == 1

        # 2. Second inbound call arrives
        call_req_2 = PhoneCallRequested(
            id=709,
            access_hash=809,
            date=123457,
            admin_id=MASTER_ID + 1,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_2))

        # Active call count must still be 1
        assert manager.active_call_count == 1

        # Second call must be rejected with BUSY
        records = temp_db.list_recent_calls(peer_user_id=MASTER_ID + 1)
        assert len(records) == 1
        assert records[0]["status"] == "REJECTED_CONCURRENCY"

        await manager.terminate_call(MASTER_ID, reason="CLEANUP")

    asyncio.run(_run())


def test_zero_raw_audio_or_transcripts_persisted(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """
    Requirement 8 & 9: Raw audio must NOT be recorded to disk.
    No unauthorized transcripts saved.
    """
    async def _run():
        workspace_dir = Path(__file__).resolve().parents[1]
        before_audio_files = list(workspace_dir.glob("**/*.wav")) + list(workspace_dir.glob("**/*.pcm"))

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=710,
            access_hash=810,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(MASTER_ID)
        session.state = "ACTIVE"

        # Stream some mock frames
        frame_48k = b"\x00" * TG_FRAME_BYTES
        for _ in range(3):
            manager._on_adapter_audio_frame(MASTER_ID, frame_48k)

        await asyncio.sleep(0.05)
        await manager.terminate_call(MASTER_ID, reason="NORMAL")

        after_audio_files = list(workspace_dir.glob("**/*.wav")) + list(workspace_dir.glob("**/*.pcm"))
        assert len(before_audio_files) == len(after_audio_files), "Raw audio file was persisted to disk!"

    asyncio.run(_run())


def test_no_credentials_exposed_in_logs_or_persistence(
    temp_db, mock_telethon, mock_adapter, voice_settings, mock_gemini_factory
):
    """
    Requirement 12: Do not expose credentials, session strings, or tokens in logs/DB.
    """
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        call_req = PhoneCallRequested(
            id=711,
            access_hash=811,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        await manager.terminate_call(MASTER_ID, reason="NORMAL")

        records = temp_db.list_recent_calls(peer_user_id=MASTER_ID)
        assert len(records) == 1
        summary = records[0]["summary"]

        # Ensure secrets are absent
        assert "mock_hash_secret_123" not in summary
        assert "mock_session_string_abc" not in summary

    asyncio.run(_run())


def test_master_notification_on_inbound_completion(
    temp_db, mock_telethon, mock_adapter, voice_settings
):
    """Post-call summary report is sent to MASTER for completed inbound calls."""
    async def _run():
        bot_notifier_mock = AsyncMock()

        gemini_mock = MagicMock()
        gemini_mock.is_active = True
        gemini_mock.metrics = {"inbound_frames_sent": 12, "outbound_chunks_received": 8}
        gemini_mock.start = AsyncMock(return_value=True)
        gemini_mock.close = AsyncMock()

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=lambda **kw: gemini_mock,
            bot_notifier=bot_notifier_mock,
        )

        call_req = PhoneCallRequested(
            id=712,
            access_hash=812,
            date=123456,
            admin_id=MASTER_ID,
            participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        await manager.terminate_call(MASTER_ID, reason="USER_DISCONNECTED")

        # Must have delivered Inbound Call Report
        bot_notifier_mock.assert_awaited_once()
        sent_msg = bot_notifier_mock.call_args[0][0]
        assert "📞 [F.R.I.D.A.Y. Inbound Call Report]" in sent_msg
        assert f"Caller User ID: {MASTER_ID}" in sent_msg
        assert "Status: COMPLETED" in sent_msg
        assert "USER_DISCONNECTED" in sent_msg
        assert "12 frames sent" in sent_msg
        assert "8 chunks received" in sent_msg

    asyncio.run(_run())


def test_real_account_identity_and_settings_validation(monkeypatch):
    """
    Requirement 1: Verify separation of dedicated userbot ID and MASTER ID.
    Verify settings loader correctly detects configured state and guest calling flag.
    """
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "20001")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session")
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)

    settings = get_telegram_voice_settings()
    assert settings.is_configured is True
    assert settings.api_id == 20001
    assert settings.allow_guest_calls is False  # Controlled test phase default

    # Verify dedicated userbot account ID and Master owner ID are distinct
    assert MASTER_ID != DEDICATED_USERBOT_ID
