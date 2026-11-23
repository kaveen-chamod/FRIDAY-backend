"""
Automated unit tests for F.R.I.D.A.Y. Telegram MTProto Voice Calling Phase 3.3:
Gemini Live Bidirectional Voice Integration.

Covers:
1. Gemini session initialization.
2. Correct 16 kHz input audio forwarding.
3. Correct 24 kHz output audio forwarding.
4. Bidirectional audio pipeline.
5. Continuous streaming across multiple frames.
6. Per-call session isolation.
7. Gemini connection failure.
8. Gemini timeout.
9. Gemini disconnection.
10. Telegram call ending during Gemini response.
11. Queue overflow and dropped-frame metrics.
12. Task cancellation and cleanup.
13. Partial initialization cleanup.
14. Guest permission restrictions.
15. MASTER permission preservation.
16. No raw audio or credentials in logs.
17. No transcript persistence without consent.
18. No orphaned background tasks.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types
from telethon.tl.types import (
    PhoneCallDiscarded,
    PhoneCallDiscardReasonHangup,
    PhoneCallRequested,
    UpdatePhoneCall,
)

from app.telegram_voice.audio_bridge import (
    GEMINI_IN_FRAME_BYTES,
    GEMINI_OUT_FRAME_BYTES,
    TG_FRAME_BYTES,
    AudioBridge,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.guest_registry import GuestRegistry
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore


# -----------------------------------------------------------------------------
# Test Fixtures & Mocks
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
def mock_telethon():
    return AsyncMock()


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


class MockLiveSession:
    """Mock of google.genai.live.AsyncSession."""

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
    """Mock async context manager returned by client.aio.live.connect."""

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


# -----------------------------------------------------------------------------
# 1. Gemini Session Initialization
# -----------------------------------------------------------------------------

def test_gemini_session_initialization():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        mock_client, mock_sess = create_mock_genai_client()

        session = GeminiLiveSession(
            call_id="call_test_init",
            numeric_user_id=12345678,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
            model="gemini-3.8-live",
            voice_name="Aoede",
        )

        success = await session.start()
        assert success is True
        assert session.is_active is True

        # Check connect parameters
        mock_client.aio.live.connect.assert_called_once()
        kwargs = mock_client.aio.live.connect.call_args.kwargs
        assert kwargs["model"] == "gemini-3.8-live"
        config = kwargs["config"]
        assert config.response_modalities == ["AUDIO"]
        assert config.speech_config.voice_config.prebuilt_voice_config.voice_name == "Aoede"

        await session.close()
        assert session.is_active is False
        mock_sess.close.assert_awaited_once()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 2. Correct 16kHz Input Audio Forwarding
# -----------------------------------------------------------------------------

def test_correct_16khz_input_audio_forwarding():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        mock_client, mock_sess = create_mock_genai_client()

        session = GeminiLiveSession(
            call_id="call_test_16k",
            numeric_user_id=12345678,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )
        await session.start()

        # Push one 48 kHz frame (1,920 bytes) from Telegram into bridge
        pcm_48k = b"\x15\x00" * (TG_FRAME_BYTES // 2)
        await bridge.push_telegram_audio(pcm_48k)

        # Allow send worker to process and forward to Gemini
        await asyncio.sleep(0.08)

        mock_sess.send_realtime_input.assert_awaited()
        call_kwargs = mock_sess.send_realtime_input.call_args.kwargs
        audio_blob = call_kwargs["audio"]
        assert isinstance(audio_blob, types.Blob)
        assert audio_blob.mime_type == "audio/pcm;rate=16000"
        assert len(audio_blob.data) == GEMINI_IN_FRAME_BYTES  # Exactly 640 bytes (16 kHz 20 ms)

        await session.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 3. Correct 24kHz Output Audio Forwarding
# -----------------------------------------------------------------------------

def test_correct_24khz_output_audio_forwarding():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        resp_queue = asyncio.Queue()
        mock_sess = MockLiveSession(response_queue=resp_queue)
        mock_client, _ = create_mock_genai_client(session=mock_sess)

        session = GeminiLiveSession(
            call_id="call_test_24k",
            numeric_user_id=12345678,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )
        await session.start()

        # Enqueue 24 kHz audio chunk (960 bytes = 20 ms) from Gemini Live
        chunk_24k = b"\x22\x00" * (GEMINI_OUT_FRAME_BYTES // 2)
        msg = types.LiveServerMessage(
            server_content=types.LiveServerContent(
                model_turn=types.Content(
                    parts=[types.Part(inline_data=types.Blob(data=chunk_24k, mime_type="audio/pcm;rate=24000"))]
                )
            )
        )
        await resp_queue.put(msg)

        # Allow receive worker to process and push to bridge
        await asyncio.sleep(0.08)

        # Verify output frame retrieved from bridge for Telegram is 48 kHz (1,920 bytes)
        frame_48k = await bridge.get_telegram_frame(timeout=0.5)
        assert frame_48k is not None
        assert len(frame_48k) == TG_FRAME_BYTES  # Exactly 1,920 bytes

        await session.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 4. Bidirectional Audio Pipeline
# -----------------------------------------------------------------------------

def test_bidirectional_audio_pipeline():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        resp_queue = asyncio.Queue()
        mock_sess = MockLiveSession(response_queue=resp_queue)
        mock_client, _ = create_mock_genai_client(session=mock_sess)

        session = GeminiLiveSession(
            call_id="call_bidi",
            numeric_user_id=12345678,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )
        await session.start()

        # 1. Inbound: Telegram 48k -> 16k -> Gemini send_realtime_input
        await bridge.push_telegram_audio(b"\x05\x00" * (TG_FRAME_BYTES // 2))

        # 2. Outbound: Gemini 24k -> 48k -> Telegram consumer
        await resp_queue.put(
            types.LiveServerMessage(
                server_content=types.LiveServerContent(
                    model_turn=types.Content(
                        parts=[types.Part(inline_data=types.Blob(data=b"\x07\x00" * (GEMINI_OUT_FRAME_BYTES // 2), mime_type="audio/pcm;rate=24000"))]
                    )
                )
            )
        )

        await asyncio.sleep(0.1)

        # Verify both directions succeeded concurrently
        mock_sess.send_realtime_input.assert_awaited()
        out_frame = await bridge.get_telegram_frame(timeout=0.5)
        assert out_frame is not None
        assert len(out_frame) == TG_FRAME_BYTES

        await session.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 5. Continuous Streaming Across Multiple Frames
# -----------------------------------------------------------------------------

def test_continuous_streaming_multiple_frames():
    async def _run():
        bridge = AudioBridge(max_queue_frames=30)
        resp_queue = asyncio.Queue()
        mock_sess = MockLiveSession(response_queue=resp_queue)
        mock_client, _ = create_mock_genai_client(session=mock_sess)

        session = GeminiLiveSession(
            call_id="call_continuous",
            numeric_user_id=12345678,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )
        await session.start()

        # Stream 10 frames in and out
        num_frames = 10
        for _ in range(num_frames):
            await bridge.push_telegram_audio(b"\x11\x00" * (TG_FRAME_BYTES // 2))
            await resp_queue.put(
                types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        model_turn=types.Content(
                            parts=[types.Part(inline_data=types.Blob(data=b"\x22\x00" * (GEMINI_OUT_FRAME_BYTES // 2), mime_type="audio/pcm;rate=24000"))]
                        )
                    )
                )
            )

        await asyncio.sleep(0.25)

        metrics = session.metrics
        assert metrics["inbound_frames_sent"] == num_frames
        assert metrics["outbound_chunks_received"] == num_frames

        await session.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 6. Per-Call Session Isolation
# -----------------------------------------------------------------------------

def test_per_call_session_isolation():
    async def _run():
        bridge_a = AudioBridge(max_queue_frames=20)
        bridge_b = AudioBridge(max_queue_frames=20)

        client_a, sess_a = create_mock_genai_client()
        client_b, sess_b = create_mock_genai_client()

        sess_1 = GeminiLiveSession("call_A", 101, "GUEST", bridge_a, client=client_a)
        sess_2 = GeminiLiveSession("call_B", 102, "GUEST", bridge_b, client=client_b)

        await sess_1.start()
        await sess_2.start()

        # Send audio ONLY into Call A
        await bridge_a.push_telegram_audio(b"\x99\x00" * (TG_FRAME_BYTES // 2))
        await asyncio.sleep(0.08)

        # Verify Call A forwarded audio, Call B did NOT receive or forward anything
        sess_a.send_realtime_input.assert_awaited_once()
        sess_b.send_realtime_input.assert_not_awaited()
        assert bridge_b.gemini_queue_size == 0

        await sess_1.close()
        await sess_2.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 7. Gemini Connection Failure
# -----------------------------------------------------------------------------

def test_gemini_connection_failure(temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")

        # Mock factory that raises during connect
        def failing_factory(**kwargs):
            mock = MagicMock()
            mock.start = AsyncMock(side_effect=RuntimeError("Google Gemini API connection failed: DNS error"))
            mock.close = AsyncMock()
            return mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=failing_factory,
        )

        caller_id = 1000020
        call_req = PhoneCallRequested(
            id=901,
            access_hash=902,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        # Call must NOT remain in active sessions
        assert manager.get_session(caller_id) is None

        # Rejection recorded in persistence
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        assert calls[0]["status"] == "FAILED_GEMINI_INIT"

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 8. Gemini Timeout
# -----------------------------------------------------------------------------

def test_gemini_timeout(temp_db, mock_telethon, mock_adapter, monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")
        settings = TelegramVoiceSettings(
            api_id=123,
            api_hash="abc",
            phone_number="",
            session_string="xyz",
            session_file_path=Path("fake.session"),
            max_call_seconds=1,  # 1-second timeout
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=True,
        )

        def mock_factory(**kwargs):
            mock = MagicMock()
            mock.start = AsyncMock(return_value=True)
            mock.close = AsyncMock()
            mock.metrics = {"inbound_frames_sent": 5, "outbound_chunks_received": 5}
            return mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=settings,
            gemini_session_factory=mock_factory,
        )

        caller_id = 1000021
        call_req = PhoneCallRequested(
            id=903,
            access_hash=904,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        assert manager.get_session(caller_id) is not None

        # Wait for duration timeout monitor to trigger
        await asyncio.sleep(1.2)

        assert manager.get_session(caller_id) is None
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        assert calls[0]["status"] == "COMPLETED"
        assert "TIMEOUT" in calls[0]["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 9. Gemini Disconnection During Active Call
# -----------------------------------------------------------------------------

def test_gemini_disconnection_during_call(temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")

        saved_on_close = None

        def mock_factory(**kwargs):
            nonlocal saved_on_close
            saved_on_close = kwargs.get("on_close")
            mock = MagicMock()
            mock.start = AsyncMock(return_value=True)
            mock.close = AsyncMock()
            mock.metrics = {"inbound_frames_sent": 2, "outbound_chunks_received": 1}
            return mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_factory,
        )

        caller_id = 1000022
        call_req = PhoneCallRequested(
            id=905,
            access_hash=906,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        session = manager.get_session(caller_id)
        session.state = "ACTIVE"

        # Trigger Gemini unexpected server disconnection
        assert callable(saved_on_close)
        saved_on_close()

        # Allow cleanup task to execute
        await asyncio.sleep(0.1)

        # Call must be terminated
        assert manager.get_session(caller_id) is None
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        assert calls[0]["status"] == "COMPLETED"
        assert "GEMINI_DISCONNECTED" in calls[0]["summary"]

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 10. Telegram Call Ending During Gemini Response
# -----------------------------------------------------------------------------

def test_telegram_call_ending_during_gemini_response(
    temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch
):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")

        gemini_closed = False

        def mock_factory(**kwargs):
            mock = MagicMock()
            mock.start = AsyncMock(return_value=True)

            async def _close():
                nonlocal gemini_closed
                gemini_closed = True

            mock.close = AsyncMock(side_effect=_close)
            mock.metrics = {}
            return mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_factory,
        )

        caller_id = 1000023
        call_req = PhoneCallRequested(
            id=907,
            access_hash=908,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))

        # Remote Telegram peer hangs up
        discarded = PhoneCallDiscarded(
            id=907,
            reason=PhoneCallDiscardReasonHangup(),
            need_rating=False,
            need_debug=False,
            video=False,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=discarded))

        # Verify Gemini session was closed immediately
        assert gemini_closed is True
        assert manager.get_session(caller_id) is None

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 11. Queue Overflow & Dropped Frame Metrics
# -----------------------------------------------------------------------------

def test_queue_overflow_and_dropped_frame_metrics():
    async def _run():
        # Create bridge with small queue bound (3 frames)
        bridge = AudioBridge(max_queue_frames=3, drop_overflow=True)

        # Push 6 frames rapidly into bridge without reading
        for _ in range(6):
            await bridge.push_telegram_audio(b"\x01\x00" * (TG_FRAME_BYTES // 2))

        # Queue depth should never exceed max_queue_frames (3)
        assert bridge.gemini_queue_size <= 3
        # Overflow drops should have been recorded
        assert bridge.inbound_overflow_drops == 3

        await bridge.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 12. Task Cancellation & Cleanup
# -----------------------------------------------------------------------------

def test_task_cancellation_and_cleanup():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        mock_client, _ = create_mock_genai_client()

        session = GeminiLiveSession(
            call_id="call_cancel",
            numeric_user_id=123,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )
        await session.start()

        # Tasks are active
        assert session._send_task is not None and not session._send_task.done()
        assert session._recv_task is not None and not session._recv_task.done()

        # Close session
        await session.close()

        # Both tasks must be cancelled and cleared
        assert session._send_task is None
        assert session._recv_task is None
        assert session.is_active is False

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 13. Partial Initialization Cleanup
# -----------------------------------------------------------------------------

def test_partial_initialization_cleanup():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        mock_client = MagicMock()
        mock_client.aio.live.connect.side_effect = ConnectionResetError("TLS handshake reset")

        session = GeminiLiveSession(
            call_id="call_partial",
            numeric_user_id=123,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )

        with pytest.raises(ConnectionResetError):
            await session.start()

        assert session.is_active is False
        assert session._session is None
        assert session._send_task is None
        assert session._recv_task is None

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 14. Guest Permission Restrictions
# -----------------------------------------------------------------------------

def test_guest_permission_restrictions():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        resp_queue = asyncio.Queue()
        mock_sess = MockLiveSession(response_queue=resp_queue)
        mock_client, _ = create_mock_genai_client(session=mock_sess)

        mock_agent = MagicMock()
        mock_agent._system_instruction.return_value = "Base instructions."
        mock_agent._tool_declarations.return_value = [
            MagicMock(name="weather_report"),
            MagicMock(name="execute_system_command"),
        ]

        session = GeminiLiveSession(
            call_id="call_guest",
            numeric_user_id=555555,
            role="GUEST",
            audio_bridge=bridge,
            agent=mock_agent,
            client=mock_client,
        )
        await session.start()

        # 1. System prompt specifies GUEST restrictions
        sys_instruction = session._build_system_instruction()
        assert "caller is a GUEST" in sys_instruction

        # 2. Privileged tool call attempt by Gemini on behalf of Guest
        res = await session._execute_tool_call("execute_system_command", {"command": "dir"})
        assert "Permission denied" in res

        # 3. Third-party call tool attempt strictly blocked
        res_call = await session._execute_tool_call("phone_call", {"number": "+1234567890"})
        assert "Permission denied: Guest callers cannot initiate third-party calls" in res_call

        await session.close()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 15. MASTER Permission Preservation
# -----------------------------------------------------------------------------

def test_master_permission_preservation():
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        mock_client, _ = create_mock_genai_client()

        session = GeminiLiveSession(
            call_id="call_master",
            numeric_user_id=999999,
            role="MASTER",
            audio_bridge=bridge,
            client=mock_client,
        )

        sys_instruction = session._build_system_instruction()
        assert "MASTER owner (Sir)" in sys_instruction
        assert "Address him respectfully as Sir" in sys_instruction

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 16. No Raw Audio or Credentials in Logs
# -----------------------------------------------------------------------------

def test_no_raw_audio_or_credentials_in_logs(caplog):
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)
        mock_client, _ = create_mock_genai_client()

        with caplog.at_level(logging.DEBUG):
            session = GeminiLiveSession(
                call_id="call_sec",
                numeric_user_id=123,
                role="MASTER",
                audio_bridge=bridge,
                client=mock_client,
            )
            await session.start()

            # Push audio
            await bridge.push_telegram_audio(b"\x00" * TG_FRAME_BYTES)
            await asyncio.sleep(0.05)
            await session.close()

        # Check logs for raw credentials or raw pcm dumps
        log_text = caplog.text
        assert "AIza" not in log_text
        assert "Bearer" not in log_text
        assert "\\x00\\x00\\x00" not in log_text

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 17. No Transcript Persistence Without Consent
# -----------------------------------------------------------------------------

def test_no_transcript_persistence_without_consent(temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")

        def mock_factory(**kwargs):
            mock = MagicMock()
            mock.start = AsyncMock(return_value=True)
            mock.close = AsyncMock()
            mock.metrics = {"inbound_frames_sent": 5, "outbound_chunks_received": 5}
            return mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_factory,
        )

        caller_id = 1000025
        call_req = PhoneCallRequested(
            id=909,
            access_hash=910,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        await manager.terminate_call(caller_id, reason="HANGUP")

        # Check call record in database
        calls = temp_db.list_recent_calls(peer_user_id=caller_id)
        assert len(calls) == 1
        summary = calls[0]["summary"]
        # Summary contains ONLY technical performance counters
        assert "Gemini: 5 frames sent, 5 chunks received." in summary
        # Transcript field is absent or empty
        assert calls[0].get("transcript") is None

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 18. No Orphaned Background Tasks
# -----------------------------------------------------------------------------

def test_no_orphaned_background_tasks(temp_db, mock_telethon, mock_adapter, voice_settings, monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999999")

        created_sessions = []

        def factory(**kwargs):
            bridge = kwargs["audio_bridge"]
            mock_client, _ = create_mock_genai_client()
            s = GeminiLiveSession(
                call_id=kwargs["call_id"],
                numeric_user_id=kwargs["numeric_user_id"],
                role=kwargs["role"],
                audio_bridge=bridge,
                client=mock_client,
            )
            created_sessions.append(s)
            return s

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=factory,
        )

        caller_id = 1000026
        call_req = PhoneCallRequested(
            id=911,
            access_hash=912,
            date=123456,
            admin_id=caller_id,
            participant_id=999999999,
            g_a_hash=b"\x00" * 32,
            protocol=MagicMock(),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        assert len(created_sessions) == 1
        gemini_sess = created_sessions[0]

        # Verify tasks are running
        assert gemini_sess._send_task is not None and not gemini_sess._send_task.done()
        assert gemini_sess._recv_task is not None and not gemini_sess._recv_task.done()

        # Terminate call
        await manager.terminate_call(caller_id, reason="NORMAL")

        # Give loop a brief tick to finalize cancellation
        await asyncio.sleep(0.05)

        # Verify all tasks are cancelled and cleaned up
        assert gemini_sess._send_task is None
        assert gemini_sess._recv_task is None
        assert gemini_sess.is_active is False

    asyncio.run(_run())
