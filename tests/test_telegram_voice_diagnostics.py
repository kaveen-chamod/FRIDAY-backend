"""
Unit and Integration Tests for Telegram Voice Audio Diagnostics.
Verifies safe per-call audio counters, periodic aggregation logging,
reset per call, zero raw audio/PII leakage, and clean worker cancellation.
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.telegram_voice.audio_bridge import AudioBridge, TG_FRAME_BYTES
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.guest_registry import GuestRegistry
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
TARGET_ID = 987654321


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
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_123")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_string")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "2")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    return get_telegram_voice_settings()


class TestTelegramVoiceAudioDiagnostics:
    """Test suite for live audio pipeline telemetry and diagnostic monitoring."""

    def test_call_session_diagnostics_initial_state(self):
        """Counters must initialize strictly to zero and have clean telemetry."""
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_test_001",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="RINGING",
        )
        assert session.tg_inbound_frames == 0
        assert session.tg_inbound_bytes == 0
        assert session.tg_outbound_frames == 0
        assert session.tg_outbound_bytes == 0

        diag = session.get_audio_diagnostics()
        assert diag["call_id"] == "call_test_001"
        assert diag["state"] == "RINGING"
        assert diag["tg_inbound_frames"] == 0
        assert diag["tg_inbound_bytes"] == 0
        assert diag["gemini_inbound_frames"] == 0
        assert diag["gemini_outbound_chunks"] == 0
        assert diag["tg_outbound_frames"] == 0
        assert diag["bridge_inbound_drops"] == 0
        assert diag["bridge_outbound_drops"] == 0

    def test_inbound_adapter_audio_frame_increments_counters(self, temp_db, voice_settings):
        """NTgCalls incoming PCM frames increment tg_inbound_frames and tg_inbound_bytes."""
        registry = GuestRegistry(store=temp_db)
        mock_adapter = MagicMock()
        manager = CallManager(
            telethon_client=AsyncMock(),
            ntgcalls_adapter=mock_adapter,
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        bridge = AudioBridge()
        session = CallSession(
            call_id="call_test_inbound",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        manager._active_sessions[MASTER_ID] = session

        pcm_frame = b"\x00" * TG_FRAME_BYTES
        # Inactive session ignores frame
        session.state = "RINGING"
        manager._on_adapter_audio_frame(MASTER_ID, pcm_frame)
        assert session.tg_inbound_frames == 0
        assert session.tg_inbound_bytes == 0

        # ACTIVE session counts frame
        session.state = "ACTIVE"
        manager._on_adapter_audio_frame(MASTER_ID, pcm_frame)
        assert session.tg_inbound_frames == 1
        assert session.tg_inbound_bytes == TG_FRAME_BYTES

        manager._on_adapter_audio_frame(MASTER_ID, pcm_frame)
        assert session.tg_inbound_frames == 2
        assert session.tg_inbound_bytes == TG_FRAME_BYTES * 2

    def test_outbound_worker_increments_counters(self, temp_db, voice_settings):
        """Outbound audio worker increments tg_outbound_frames and tg_outbound_bytes when sent."""
        async def _run():
            registry = GuestRegistry(store=temp_db)
            mock_adapter = MagicMock()
            mock_adapter.send_audio_frame.return_value = True

            manager = CallManager(
                telethon_client=AsyncMock(),
                ntgcalls_adapter=mock_adapter,
                guest_registry=registry,
                persistence_store=temp_db,
                settings=voice_settings,
            )

            bridge = AudioBridge()
            session = CallSession(
                call_id="call_test_outbound",
                numeric_user_id=MASTER_ID,
                direction="OUTBOUND_MASTER",
                role="MASTER",
                audio_bridge=bridge,
                state="ACTIVE",
            )
            manager._active_sessions[MASTER_ID] = session

            worker_task = asyncio.create_task(manager._run_outbound_audio_worker(session))

            # Push a frame into bridge for transmission
            await bridge.push_gemini_audio(b"\x00" * 960)  # 24k frame -> produces 48k frame
            await asyncio.sleep(0.05)

            assert session.tg_outbound_frames == 1
            assert session.tg_outbound_bytes == TG_FRAME_BYTES
            mock_adapter.send_audio_frame.assert_called_once_with(MASTER_ID, b"\x00" * TG_FRAME_BYTES)

            # Close bridge to terminate worker cleanly
            await bridge.close()
            await worker_task

        asyncio.run(_run())

    def test_get_audio_diagnostics_aggregation(self):
        """Diagnostics dictionary aggregates across session, bridge, and gemini session."""
        bridge = AudioBridge()
        gemini = MagicMock()
        gemini.inbound_frames_sent = 42
        gemini.inbound_bytes_sent = 42 * 640
        gemini.outbound_chunks_received = 15
        gemini.outbound_bytes_received = 15 * 960

        session = CallSession(
            call_id="call_agg_01",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
            started_at=100.0,
            gemini_session=gemini,
        )
        session.tg_inbound_frames = 50
        session.tg_inbound_bytes = 50 * 1920
        session.tg_outbound_frames = 30
        session.tg_outbound_bytes = 30 * 1920

        diag = session.get_audio_diagnostics()
        assert diag["call_id"] == "call_agg_01"
        assert diag["tg_inbound_frames"] == 50
        assert diag["tg_inbound_bytes"] == 50 * 1920
        assert diag["gemini_inbound_frames"] == 42
        assert diag["gemini_inbound_bytes"] == 42 * 640
        assert diag["gemini_outbound_chunks"] == 15
        assert diag["gemini_outbound_bytes"] == 15 * 960
        assert diag["tg_outbound_frames"] == 30
        assert diag["tg_outbound_bytes"] == 30 * 1920

        # Verify no audio data or secret keys in telemetry
        for k, v in diag.items():
            assert not isinstance(v, (bytes, bytearray))
            assert "key" not in k.lower()
            assert "secret" not in k.lower()
            assert "token" not in k.lower()

    def test_call_manager_get_call_audio_diagnostics(self, temp_db, voice_settings):
        """Manager lookup retrieves diagnostics for active calls and returns None otherwise."""
        registry = GuestRegistry(store=temp_db)
        manager = CallManager(
            telethon_client=AsyncMock(),
            ntgcalls_adapter=MagicMock(),
            guest_registry=registry,
            persistence_store=temp_db,
            settings=voice_settings,
        )

        assert manager.get_call_audio_diagnostics(MASTER_ID) is None

        session = CallSession(
            call_id="call_lookup",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=AudioBridge(),
            state="ACTIVE",
        )
        manager._active_sessions[MASTER_ID] = session

        diag = manager.get_call_audio_diagnostics(MASTER_ID)
        assert diag is not None
        assert diag["call_id"] == "call_lookup"

    def test_monitor_call_diagnostics_periodic_logging(self, caplog):
        """Diagnostic monitor logs periodic aggregate metrics without error."""
        async def _run():
            manager = CallManager(
                telethon_client=AsyncMock(),
                ntgcalls_adapter=MagicMock(),
                settings=get_telegram_voice_settings(),
            )
            session = CallSession(
                call_id="call_diag_log",
                numeric_user_id=MASTER_ID,
                direction="INCOMING_MASTER",
                role="MASTER",
                audio_bridge=AudioBridge(),
                state="ACTIVE",
            )
            session.tg_inbound_frames = 10
            session.tg_inbound_bytes = 19200

            with caplog.at_level(logging.INFO):
                task = asyncio.create_task(
                    manager._monitor_call_diagnostics(session, interval_seconds=0.02)
                )
                await asyncio.sleep(0.06)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            assert any("Telegram Voice Audio Diagnostics" in rec.message for rec in caplog.records)
            assert any("TG_IN(frames=10, bytes=19200)" in rec.message for rec in caplog.records)

        asyncio.run(_run())

    def test_cleanup_session_logs_final_summary_and_cancels_diagnostic_task(self, temp_db, voice_settings, caplog):
        """Cleanup logs final summary and cancels diagnostic monitor."""
        async def _run():
            registry = GuestRegistry(store=temp_db)
            mock_adapter = MagicMock()
            mock_adapter.stop_call = AsyncMock(return_value=True)

            manager = CallManager(
                telethon_client=AsyncMock(),
                ntgcalls_adapter=mock_adapter,
                guest_registry=registry,
                persistence_store=temp_db,
                settings=voice_settings,
            )

            diag_task = asyncio.create_task(asyncio.sleep(100))
            session = CallSession(
                call_id="call_cleanup_summary",
                numeric_user_id=MASTER_ID,
                direction="INCOMING_MASTER",
                role="MASTER",
                audio_bridge=AudioBridge(),
                state="ACTIVE",
                diagnostic_task=diag_task,
            )
            session.tg_inbound_frames = 100
            session.tg_inbound_bytes = 192000
            manager._active_sessions[MASTER_ID] = session

            with caplog.at_level(logging.INFO):
                await manager.terminate_call(MASTER_ID, reason="NORMAL")

            assert diag_task.cancelled()
            assert any("Final Telegram Voice Audio Summary" in rec.message for rec in caplog.records)
            assert any("TG_IN(frames=100, bytes=192000)" in rec.message for rec in caplog.records)

        asyncio.run(_run())
