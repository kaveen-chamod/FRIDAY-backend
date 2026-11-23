"""
Tests for F.R.I.D.A.Y. Telegram Voice NTgCalls Cross-Thread Asyncio Event Loop Integration.

Covers:
1. Event loop capture and retention in NTgCallsAdapter and CallManager.
2. Cross-thread callback dispatching from background worker threads to the main asyncio loop.
3. Thread-safe execution of signaling data handlers (SendSignalingDataRequest).
4. Thread-safe execution of connection change handlers (terminate_call).
5. Thread-safe audio frame push into AudioBridge from worker threads.
6. Support for both synchronous handlers and coroutine-returning handlers.
7. Resilience against closed or closing event loops without unawaited coroutine warnings.
8. Idempotent call stopping and ntgcalls.ConnectionNotFound exception handling.
9. Non-blocking error handling for completed futures.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import SendSignalingDataRequest
from telethon.tl.types import InputPhoneCall

from app.telegram_voice.audio_bridge import AudioBridge
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692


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
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


class FakeConnectionNotFound(Exception):
    """Simulates ntgcalls.ConnectionNotFound."""
    pass


class TestNTgCallsAdapterEventLoop:
    """Tests for loop capture, assignment, and retention in NTgCallsAdapter."""

    def test_adapter_loop_capture_in_initialize(self):
        adapter = NTgCallsAdapter()
        assert adapter.loop is None

        async def _run():
            loop = asyncio.get_running_loop()
            adapter.initialize(loop=loop)
            assert adapter.loop is loop

        asyncio.run(_run())

    def test_adapter_set_loop(self):
        adapter = NTgCallsAdapter()
        fake_loop = MagicMock(spec=asyncio.AbstractEventLoop)
        adapter.set_loop(fake_loop)
        assert adapter.loop is fake_loop

    def test_adapter_close_resets_loop(self):
        adapter = NTgCallsAdapter()
        fake_loop = MagicMock(spec=asyncio.AbstractEventLoop)
        adapter.set_loop(fake_loop)
        adapter.close()
        assert adapter.loop is None

    def test_create_p2p_call_configures_capture_and_playback_stream_sources(self):
        """Verify that create_p2p_call configures both CAPTURE and PLAYBACK stream sources."""
        async def _run():
            import ntgcalls
            adapter = NTgCallsAdapter()
            mock_client = MagicMock()
            mock_fut1 = asyncio.Future()
            mock_fut1.set_result(None)
            mock_fut2 = asyncio.Future()
            mock_fut2.set_result(None)
            mock_client.set_stream_sources.side_effect = [mock_fut1, mock_fut2]
            adapter._client = mock_client
            adapter._is_initialized = True

            assert await adapter.create_p2p_call(12345) is True
            mock_client.create_p2p_call.assert_called_once_with(12345)
            assert mock_client.set_stream_sources.call_count == 2

            # Check call 1: CAPTURE
            call_cap = mock_client.set_stream_sources.call_args_list[0]
            assert call_cap.args[0] == 12345
            assert call_cap.args[1] == ntgcalls.StreamMode.CAPTURE
            assert call_cap.args[2].microphone is not None
            assert call_cap.args[2].speaker is None

            # Check call 2: PLAYBACK (uses microphone device for incoming WebRTC audio sink in NTgCalls 3.0.7)
            call_play = mock_client.set_stream_sources.call_args_list[1]
            assert call_play.args[0] == 12345
            assert call_play.args[1] == ntgcalls.StreamMode.PLAYBACK
            assert call_play.args[2].microphone is not None
            assert call_play.args[2].speaker is None

        asyncio.run(_run())


class TestCrossThreadDispatch:
    """Tests for callbacks triggered from external threads into asyncio loop."""

    def test_cross_thread_signaling_callback_schedules_on_loop(self, temp_db, voice_settings):
        """Simulate NTgCalls signaling callback fired from a C++ worker thread."""
        async def _run():
            loop = asyncio.get_running_loop()
            main_thread_id = threading.get_ident()

            mock_telethon = AsyncMock()
            mock_adapter = NTgCallsAdapter(loop=loop)

            # Track execution thread of telethon request
            called_thread = []

            async def fake_telethon_call(req):
                called_thread.append(threading.get_ident())
                return True

            mock_telethon.side_effect = fake_telethon_call

            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                settings=voice_settings,
                persistence_store=temp_db,
            )
            await manager.initialize()

            user_id = 6347385692
            session = CallSession(
                call_id="call_test_sig",
                numeric_user_id=user_id,
                direction="INCOMING_MASTER",
                role="MASTER",
                audio_bridge=AudioBridge(),
                telethon_call_id=999888,
                telethon_access_hash=777666,
                state="ACTIVE",
            )
            manager._active_sessions[user_id] = session

            # Fire signaling callback from a separate worker thread (no event loop)
            callback_completed = threading.Event()
            worker_thread_id = []

            def worker():
                worker_thread_id.append(threading.get_ident())
                # Ensure worker thread has no running event loop
                with pytest.raises(RuntimeError, match="no running event loop"):
                    asyncio.get_running_loop()

                # Fire native callback
                mock_adapter._handle_native_signaling_data(user_id, b"webrtc_sdp_offer_bytes")
                callback_completed.set()

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=2.0)

            assert callback_completed.is_set()
            assert len(worker_thread_id) == 1
            assert worker_thread_id[0] != main_thread_id

            # Yield to let scheduled coroutine run on main event loop
            for _ in range(20):
                if len(called_thread) > 0:
                    break
                await asyncio.sleep(0.02)

            assert len(called_thread) == 1
            assert called_thread[0] == main_thread_id
            assert mock_telethon.call_count == 1
            call_arg = mock_telethon.call_args[0][0]
            assert isinstance(call_arg, SendSignalingDataRequest)
            assert call_arg.peer.id == 999888
            assert call_arg.peer.access_hash == 777666
            assert call_arg.data == b"webrtc_sdp_offer_bytes"

        asyncio.run(_run())

    def test_cross_thread_connection_change_terminates_call(self, temp_db, voice_settings):
        """Simulate NTgCalls connection timeout fired from a C++ worker thread."""
        async def _run():
            loop = asyncio.get_running_loop()

            mock_telethon = AsyncMock()
            mock_adapter = NTgCallsAdapter(loop=loop)

            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                settings=voice_settings,
                persistence_store=temp_db,
            )
            await manager.initialize()

            user_id = 6347385692
            session = CallSession(
                call_id="call_test_conn_change",
                numeric_user_id=user_id,
                direction="INCOMING_MASTER",
                role="MASTER",
                audio_bridge=AudioBridge(),
                telethon_call_id=123123,
                telethon_access_hash=456456,
                state="ACTIVE",
            )
            manager._active_sessions[user_id] = session

            def worker():
                with pytest.raises(RuntimeError, match="no running event loop"):
                    asyncio.get_running_loop()

                fake_info = MagicMock()
                fake_info.state.name = "TIMEOUT"
                mock_adapter._handle_native_connection_change(user_id, fake_info)

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=2.0)

            # Allow coroutine to complete on main loop
            for _ in range(20):
                if manager.get_session(user_id) is None:
                    break
                await asyncio.sleep(0.02)

            assert manager.get_session(user_id) is None

        asyncio.run(_run())

    def test_cross_thread_audio_frame_pushes_to_bridge(self, temp_db, voice_settings):
        """Simulate incoming WebRTC audio frame fired from a C++ worker thread."""
        async def _run():
            loop = asyncio.get_running_loop()

            mock_adapter = NTgCallsAdapter(loop=loop)
            bridge = AudioBridge()

            manager = CallManager(
                telethon_client=AsyncMock(),
                ntgcalls_adapter=mock_adapter,
                settings=voice_settings,
                persistence_store=temp_db,
            )
            await manager.initialize()

            user_id = 6347385692
            session = CallSession(
                call_id="call_test_frame",
                numeric_user_id=user_id,
                direction="INCOMING_MASTER",
                role="MASTER",
                audio_bridge=bridge,
                state="ACTIVE",
            )
            manager._active_sessions[user_id] = session

            pcm_chunk = b"\x01\x02" * 960  # 1920 bytes

            def worker():
                fake_frame = MagicMock()
                fake_frame.data = pcm_chunk
                mock_adapter._handle_native_frames(user_id, None, None, [fake_frame])

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=2.0)

            # Verify frame was received in bridge
            frame = await asyncio.wait_for(bridge.get_gemini_frame(), timeout=2.0)
            assert frame is not None
            assert len(frame) > 0

        asyncio.run(_run())

    def test_async_handler_scheduled_from_worker_thread(self):
        """Directly register an async coroutine handler with NTgCallsAdapter."""
        async def _run():
            loop = asyncio.get_running_loop()
            adapter = NTgCallsAdapter(loop=loop)

            executed = asyncio.Event()

            async def async_handler(user_id: int, state: str):
                assert user_id == 777
                assert state == "CONNECTED"
                executed.set()

            adapter.register_connection_handler(async_handler)

            def worker():
                info = MagicMock()
                info.state.name = "CONNECTED"
                adapter._handle_native_connection_change(777, info)

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=2.0)

            await asyncio.wait_for(executed.wait(), timeout=2.0)
            assert executed.is_set()

        asyncio.run(_run())


class TestLoopClosedResilience:
    """Tests for safe operation when event loop is closed or closing."""

    def test_schedule_coroutine_closes_coro_when_loop_is_none(self):
        adapter = NTgCallsAdapter(loop=None)

        coro_closed = False

        async def sample_coro():
            nonlocal coro_closed
            try:
                await asyncio.sleep(0.1)
            finally:
                coro_closed = True

        c = sample_coro()
        result = adapter._schedule_coroutine(c)
        assert result is None
        # Coroutine should be closed cleanly to prevent RuntimeWarning
        assert c.cr_frame is None or coro_closed

    def test_schedule_coroutine_closes_coro_when_loop_is_closed(self):
        loop = asyncio.new_event_loop()
        loop.close()

        adapter = NTgCallsAdapter(loop=loop)

        async def sample_coro():
            await asyncio.sleep(0.1)

        c = sample_coro()
        result = adapter._schedule_coroutine(c)
        assert result is None
        assert c.cr_frame is None

    def test_call_manager_schedule_coroutine_when_loop_closed(self, temp_db, voice_settings):
        loop = asyncio.new_event_loop()
        loop.close()

        manager = CallManager(
            telethon_client=AsyncMock(),
            settings=voice_settings,
            persistence_store=temp_db,
        )
        manager._event_loop = loop

        async def sample_coro():
            await asyncio.sleep(0.1)

        c = sample_coro()
        res = manager._schedule_coroutine(c)
        assert res is None


class TestConnectionNotFoundIdempotence:
    """Tests verifying NTgCalls ConnectionNotFound does not crash calls or cleanup."""

    def test_stop_call_catches_connection_not_found(self):
        adapter = NTgCallsAdapter()
        adapter._is_initialized = True
        mock_client = MagicMock()
        mock_client.stop.side_effect = FakeConnectionNotFound("Call not found")
        adapter._client = mock_client

        # Must not raise
        result = asyncio.run(adapter.stop_call(12345))
        assert result is False
        mock_client.stop.assert_called_once_with(12345)

    def test_get_call_state_returns_closed_on_connection_not_found(self):
        adapter = NTgCallsAdapter()
        adapter._is_initialized = True
        mock_client = MagicMock()
        mock_client.get_state.side_effect = FakeConnectionNotFound("Session already closed")
        adapter._client = mock_client

        state = adapter.get_call_state(12345)
        assert state == "CLOSED"

    def test_send_signaling_data_catches_connection_not_found(self):
        adapter = NTgCallsAdapter()
        adapter._is_initialized = True
        mock_client = MagicMock()
        mock_client.send_signaling_data.side_effect = FakeConnectionNotFound("Peer disconnected")
        adapter._client = mock_client

        result = adapter.send_signaling_data(12345, b"data")
        assert result is False

    def test_send_audio_frame_catches_connection_not_found(self):
        adapter = NTgCallsAdapter()
        adapter._is_initialized = True
        mock_client = MagicMock()
        mock_client.send_external_frame.side_effect = FakeConnectionNotFound("Track closed")
        adapter._client = mock_client

        result = adapter.send_audio_frame(12345, b"\x00" * 1920)
        assert result is False

    def test_call_manager_cleanup_survives_adapter_stop_error(self, temp_db, voice_settings):
        """Ensure _cleanup_session completes even if adapter.stop_call raises."""
        async def _run():
            mock_adapter = MagicMock()
            mock_adapter.stop_call.side_effect = FakeConnectionNotFound("Connection already destroyed")

            manager = CallManager(
                telethon_client=AsyncMock(),
                ntgcalls_adapter=mock_adapter,
                settings=voice_settings,
                persistence_store=temp_db,
            )

            user_id = 6347385692
            session = CallSession(
                call_id="call_test_cleanup_err",
                numeric_user_id=user_id,
                direction="INCOMING_MASTER",
                role="MASTER",
                audio_bridge=AudioBridge(),
                telethon_call_id=111,
                telethon_access_hash=222,
                state="ACTIVE",
            )
            manager._active_sessions[user_id] = session

            # Must complete without unhandled exception
            await manager._cleanup_session(user_id, status="COMPLETED", reason="HANGUP")
            assert manager.get_session(user_id) is None
            mock_adapter.stop_call.assert_called_with(user_id)

        asyncio.run(_run())


class TestFutureErrorHandling:
    """Tests for non-blocking error handling in future/task done callbacks."""

    def test_on_future_done_logs_without_raising(self):
        mock_fut = MagicMock(spec=concurrent.futures.Future)
        mock_fut.cancelled.return_value = False
        mock_fut.result.side_effect = RuntimeError("Simulated future exception")

        # Must not raise
        NTgCallsAdapter._on_future_done(mock_fut)
        CallManager._on_future_done(mock_fut)

    def test_on_task_done_logs_without_raising(self):
        mock_task = MagicMock(spec=asyncio.Task)
        mock_task.cancelled.return_value = False
        mock_task.result.side_effect = RuntimeError("Simulated task exception")

        # Must not raise
        NTgCallsAdapter._on_task_done(mock_task)
        CallManager._on_task_done(mock_task)

    def test_on_future_done_cancelled_does_not_call_result(self):
        mock_fut = MagicMock(spec=concurrent.futures.Future)
        mock_fut.cancelled.return_value = True

        NTgCallsAdapter._on_future_done(mock_fut)
        mock_fut.result.assert_not_called()
