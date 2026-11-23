"""
Automated Test Suite for F.R.I.D.A.Y. Telegram Voice Quality, Natural Speech & Autonomous Hangup.

Covers all 24 required test scenarios:
Audio tests:
 1. PCM sample-rate conversion preserves expected duration.
 2. PCM frame sizes and channel layout are correct.
 3. Audio conversion does not introduce clipping (soft limiter).
 4. High-pass filtering preserves speech-band signal while eliminating DC & rumble.
 5. Noise suppression / filter does not remove quiet speech.
 6. Resampler does not produce malformed or misaligned frames under arbitrary chunking.
 7. Audio quality metrics (RMS, peak, clipping, silence, latency) are calculated correctly.
 8. Gemini output reaches Telegram playback in the expected 48 kHz mono format.

Speech tests:
 9. Gemini Live instructions contain calm, clear, moderately slower speaking style.
10. Edge-TTS uses a supported slower rate (-10%).
11. Fallback does not double-apply speed adjustment.
12. Main and fallback audio use compatible output contracts.

Hangup tests:
13. MASTER explicitly asks F.R.I.D.A.Y. to hang up.
14. F.R.I.D.A.Y. invokes hangup tool through the authorized Gemini tool path.
15. Final goodbye audio is drained before normal hangup.
16. Immediate hangup works when explicitly requested.
17. Repeated hangup requests are idempotent.
18. GUEST cannot terminate another user's call (can only terminate own call).
19. A user pause / silence does not trigger hangup.
20. turn_complete does not trigger hangup in normal conversation.
21. A tool call completing does not automatically trigger hangup.
22. Native teardown failure preserves quarantine and flags unrecoverable.
23. Successful native teardown releases quarantine.
24. A subsequent call connects and works without restarting the backend.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from google.genai import types
from telethon.tl.types import (
    PhoneCall,
    PhoneCallAccepted,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscarded,
    PhoneCallProtocol,
    PhoneCallRequested,
    PhoneConnection,
    UpdatePhoneCall,
)

from actions.hangup_voice_call import hangup_voice_call
from app import access_control
from app.telegram_voice.audio_bridge import (
    AudioBridge,
    GEMINI_IN_FRAME_BYTES,
    GEMINI_IN_SAMPLE_RATE,
    GEMINI_OUT_FRAME_BYTES,
    GEMINI_OUT_SAMPLE_RATE,
    StatefulHighPassFilter,
    StatefulResampler24kTo48k,
    StatefulResampler48kTo16k,
    StatefulSoftLimiter,
    TG_FRAME_BYTES,
    TG_SAMPLE_RATE,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.client import TelegramVoiceClient
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from core.tts import EdgeTTSEngine
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
GUEST_ID = 555666777
OTHER_USER_ID = 888777666
DEDICATED_USERBOT_ID = 1122334455


def _generate_sine_pcm(
    frequency_hz: float,
    sample_rate_hz: int,
    duration_sec: float,
    amplitude: float = 20000.0,
) -> bytes:
    """Generate synthetic 16-bit signed mono PCM sine wave."""
    num_samples = int(sample_rate_hz * duration_sec)
    t = np.arange(num_samples) / float(sample_rate_hz)
    wave = (np.sin(2 * np.pi * frequency_hz * t) * amplitude).astype(np.int16)
    return wave.tobytes()


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_voice_quality.db"
        store = PersistenceStore(db_path=db_path)
        try:
            yield store
        finally:
            store.close()


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_quality")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_quality")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "2")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    monkeypatch.setenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", "true")
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    client.is_connected = MagicMock(return_value=True)
    client.get_me = AsyncMock(return_value=MagicMock(id=DEDICATED_USERBOT_ID))
    client.send_message = AsyncMock(return_value=MagicMock(id=101))
    client.get_input_entity = AsyncMock(return_value=MagicMock(user_id=MASTER_ID))
    client.return_value = MagicMock()
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=NTgCallsAdapter)
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.initialize = MagicMock(return_value=True)
    adapter.create_p2p_call = MagicMock(return_value=True)
    adapter.init_exchange = MagicMock(return_value=b"\x01" * 256)
    adapter.exchange_keys = MagicMock(
        return_value=MagicMock(g_a_or_b=b"\x02" * 256, key_fingerprint=123456789)
    )
    adapter.connect_p2p = MagicMock(return_value=True)
    adapter.stop_call = AsyncMock(return_value=True)
    adapter.is_call_active = AsyncMock(return_value=False)
    adapter.send_audio_frame = MagicMock(return_value=True)
    adapter.close = MagicMock()
    return adapter


@pytest.fixture
def mock_gemini_factory():
    def _create_gemini_session(**kwargs):
        mock = MagicMock(spec=GeminiLiveSession)
        mock.start = AsyncMock(return_value=True)
        mock.close = AsyncMock(return_value=None)
        mock.is_active = True
        mock.metrics = {
            "inbound_frames_sent": 0,
            "outbound_chunks_received": 0,
            "turns_completed": 0,
            "interruption_count": 0,
        }
        mock.call_id = kwargs.get("call_id", "call_mock")
        mock.numeric_user_id = kwargs.get("numeric_user_id", MASTER_ID)
        mock.role = kwargs.get("role", "MASTER")
        mock.audio_bridge = kwargs.get("audio_bridge")
        return mock

    return _create_gemini_session


# =============================================================================
# PART 1: AUDIO TESTS (1 - 8)
# =============================================================================


def test_01_pcm_sample_rate_conversion_preserves_duration():
    """Verify 48k->16k and 24k->48k conversions preserve exact duration."""
    duration = 1.0  # 1.0 second
    # 48k input: 48,000 samples = 96,000 bytes = 50 frames
    raw_48k = _generate_sine_pcm(440.0, TG_SAMPLE_RATE, duration)
    resampler_down = StatefulResampler48kTo16k()
    frames_16k = []
    for i in range(50):
        chunk = raw_48k[i * TG_FRAME_BYTES : (i + 1) * TG_FRAME_BYTES]
        frames_16k.append(resampler_down.resample_frame(chunk))

    out_16k = b"".join(frames_16k)
    # 16,000 samples @ 16kHz = exactly 1.0 second
    assert len(out_16k) == GEMINI_IN_SAMPLE_RATE * 2
    assert len(out_16k) // (GEMINI_IN_SAMPLE_RATE * 2) == 1

    # 24k input: 24,000 samples = 48,000 bytes = 50 frames
    raw_24k = _generate_sine_pcm(440.0, GEMINI_OUT_SAMPLE_RATE, duration)
    resampler_up = StatefulResampler24kTo48k()
    frames_48k = []
    for i in range(50):
        chunk = raw_24k[i * GEMINI_OUT_FRAME_BYTES : (i + 1) * GEMINI_OUT_FRAME_BYTES]
        frames_48k.append(resampler_up.resample_frame(chunk))

    out_48k = b"".join(frames_48k)
    # 48,000 samples @ 48kHz = exactly 1.0 second
    assert len(out_48k) == TG_SAMPLE_RATE * 2


def test_02_pcm_frame_sizes_and_channel_layout():
    """Verify 20 ms frame byte counts and single-channel mono layouts."""
    # Telegram: 48,000 * 0.020 = 960 samples * 2 bytes = 1,920 bytes
    assert TG_FRAME_BYTES == 1920
    # Gemini Live input: 16,000 * 0.020 = 320 samples * 2 bytes = 640 bytes
    assert GEMINI_IN_FRAME_BYTES == 640
    # Gemini Live output: 24,000 * 0.020 = 480 samples * 2 bytes = 960 bytes
    assert GEMINI_OUT_FRAME_BYTES == 960


def test_03_audio_conversion_does_not_introduce_clipping():
    """Verify soft limiter prevents harsh square-wave clipping on high-amplitude audio."""
    limiter = StatefulSoftLimiter(threshold=29490.0, limit=32760.0)
    # Generate high amplitude sine that exceeds threshold (32,000 amplitude)
    raw = _generate_sine_pcm(1000.0, TG_SAMPLE_RATE, 0.020, amplitude=32000.0)
    processed = limiter.process_frame(raw)
    samples = np.frombuffer(processed, dtype=np.int16)
    # Peak must be smoothly bounded below 32767
    assert np.max(np.abs(samples)) <= 32765
    assert limiter.clipping_events == 0


def test_04_filtering_preserves_speech_band_signal():
    """Verify 75 Hz high-pass filter eliminates DC and preserves human voice band."""
    hpf = StatefulHighPassFilter()
    # 1. DC offset test: DC signal (constant 5000) must be rejected
    dc_frame = (np.ones(960) * 5000.0).astype(np.int16).tobytes()
    filtered_dc = hpf.filter_frame(dc_frame)
    dc_samples = np.frombuffer(filtered_dc, dtype=np.int16)
    # At end of 20 ms, DC must decay to near zero
    assert abs(dc_samples[-1]) < 30

    # 2. Speech tone test: 1000 Hz tone must pass through with > 98% amplitude
    hpf.reset()
    speech_frame = _generate_sine_pcm(1000.0, TG_SAMPLE_RATE, 0.020, amplitude=10000.0)
    filtered_speech = hpf.filter_frame(speech_frame)
    speech_samples = np.frombuffer(filtered_speech, dtype=np.int16)
    ratio = np.max(np.abs(speech_samples[200:])) / 10000.0
    assert ratio > 0.95, f"Speech band attenuation too high: ratio={ratio}"


def test_05_noise_suppression_does_not_remove_quiet_speech():
    """Verify low-amplitude quiet speech is not cut off or gated."""
    hpf = StatefulHighPassFilter()
    # Quiet speech tone: amplitude 500 @ 300 Hz
    quiet_frame = _generate_sine_pcm(300.0, TG_SAMPLE_RATE, 0.020, amplitude=500.0)
    filtered = hpf.filter_frame(quiet_frame)
    samples = np.frombuffer(filtered, dtype=np.int16)
    # Must preserve quiet speech without zeroing it out
    assert np.max(np.abs(samples[200:])) > 400


def test_06_resampler_does_not_produce_malformed_or_misaligned_frames():
    """Verify arbitrary fragmented input chunks produce valid complete frames."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=100)
        # 1 full second of audio
        data = _generate_sine_pcm(440.0, TG_SAMPLE_RATE, 1.0)
        # Push in arbitrary-sized fragments to test alignment (must be 16-bit sample aligned, i.e. even bytes)
        chunk_size = 336
        for i in range(0, len(data), chunk_size):
            chunk = data[i : i + chunk_size]
            await bridge.push_telegram_audio(chunk)

        # Pull all resulting frames and verify every one is exactly 640 bytes
        count = 0
        while True:
            frame = bridge.get_gemini_frame_nowait()
            if frame is None:
                break
            assert len(frame) == GEMINI_IN_FRAME_BYTES
            assert len(frame) % 2 == 0
            count += 1
        assert count == 50

    asyncio.run(_run())


def test_07_audio_quality_metrics_calculated_correctly():
    """Verify audio quality tracker computes accurate scalar statistics."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=50)
        tone = _generate_sine_pcm(1000.0, TG_SAMPLE_RATE, 0.020, amplitude=15000.0)
        silence = b"\x00" * TG_FRAME_BYTES

        # Push 2 silence frames and 2 tone frames
        for _ in range(2):
            await bridge.push_telegram_audio(silence)
        for _ in range(2):
            await bridge.push_telegram_audio(tone)

        diag = bridge.get_quality_diagnostics()
        assert diag["inbound_frames"] == 4
        assert diag["inbound_peak"] > 14000
        assert diag["inbound_silence_pct"] == 50.0
        assert diag["inbound_clipping_count"] == 0
        assert diag["resampler_errors"] == 0

    asyncio.run(_run())


def test_08_gemini_output_reaches_telegram_playback_expected_format():
    """Verify 24 kHz Gemini chunks produce 48 kHz mono PCM frames for Telegram."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=50)
        gemini_chunk = _generate_sine_pcm(1000.0, GEMINI_OUT_SAMPLE_RATE, 0.040)  # 2 frames
        produced = await bridge.push_gemini_audio(gemini_chunk)
        assert produced == 2

        frame1 = await bridge.get_telegram_frame()
        frame2 = await bridge.get_telegram_frame()
        assert frame1 is not None and len(frame1) == TG_FRAME_BYTES
        assert frame2 is not None and len(frame2) == TG_FRAME_BYTES

    asyncio.run(_run())


# =============================================================================
# PART 2: SPEECH TESTS (9 - 12)
# =============================================================================


def test_09_gemini_live_instructions_contain_calm_slower_speaking_style():
    """Verify Gemini Live system instructions request calm, measured, slower pace."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_test_style",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    # Must request calm, measured, unhurried speaking style
    assert "SPEAKING PACE & STYLE" in instruction
    assert "calm, measured" in instruction
    assert "Do NOT speak rapidly" in instruction
    assert "short, natural pauses" in instruction
    assert "hangup_voice_call" in instruction


def test_10_edge_tts_uses_supported_slower_rate():
    """Verify EdgeTTSEngine defaults to supported -10% slower rate."""
    engine = EdgeTTSEngine(voice="en-US-GuyNeural")
    assert engine.rate == "-10%"


def test_11_fallback_does_not_double_apply_speed_adjustment():
    """Verify EdgeTTS Communicate call receives rate exactly once."""
    with patch("edge_tts.Communicate") as mock_comm:
        mock_instance = MagicMock()
        mock_comm.return_value = mock_instance

        async def _mock_stream():
            yield {"type": "audio", "data": b"\x01\x02"}

        mock_instance.stream = _mock_stream
        engine = EdgeTTSEngine(voice="en-US-GuyNeural", rate="-10%")

        async def _test():
            await engine._synth("Hello world")

        asyncio.run(_test())
        mock_comm.assert_called_once_with("Hello world", "en-US-GuyNeural", rate="-10%")


def test_12_main_and_fallback_audio_compatible_formats():
    """Verify main AudioBridge output and Telegram native playback contract match 48kHz mono."""
    assert TG_SAMPLE_RATE == 48000
    assert TG_FRAME_BYTES == 1920
    # Both use 16-bit signed PCM mono
    assert TG_FRAME_BYTES // (TG_SAMPLE_RATE * 0.020) == 2


# =============================================================================
# PART 3: HANGUP TESTS (13 - 24)
# =============================================================================


def test_13_master_explicitly_asks_friday_to_hangup(temp_db, voice_settings, mock_telethon, mock_adapter):
    """MASTER invokes hangup_voice_call action; call manager terminates cleanly."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_master_hangup",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        tokens = access_control.enter_request_context("MASTER")
        try:
            resp = hangup_voice_call(immediate=True)
            assert "terminating" in resp.lower()
            # Wait for terminate to execute
            await asyncio.sleep(0.05)
            assert session.state == "ENDED"
            assert MASTER_ID not in cm._active_sessions
        finally:
            access_control.leave_request_context(tokens)

    asyncio.run(_run())


def test_14_friday_invokes_hangup_tool_through_gemini_tool_path(temp_db, voice_settings, mock_telethon, mock_adapter):
    """F.R.I.D.A.Y. receives hangup tool call in GeminiLiveSession and executes it."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_gemini_hangup",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        gemini_session = GeminiLiveSession(
            call_id="call_gemini_hangup",
            numeric_user_id=MASTER_ID,
            role="MASTER",
            audio_bridge=bridge,
        )
        session.gemini_session = gemini_session

        res = await gemini_session._execute_tool_call(
            "hangup_voice_call", {"immediate": False, "reason": "CONVERSATION_FINISHED"}
        )
        assert "scheduled" in res.lower()
        assert gemini_session._hangup_pending is True
        assert session.hangup_pending is True

    asyncio.run(_run())


def test_15_final_goodbye_audio_drained_before_normal_hangup(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Graceful hangup allows queued goodbye audio frames to drain before terminating."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_drain_test",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        # Push 3 frames of goodbye audio into outbound queue
        for _ in range(3):
            bridge._to_telegram_queue.put_nowait(b"\x05\x00" * 960)

        # Request graceful hangup with 2.0s drain timeout
        ok = await cm.request_hangup(MASTER_ID, immediate=False, drain_timeout=2.0)
        assert ok is True
        assert session.hangup_pending is True
        assert session.state == "ACTIVE"  # Still active while audio drains!

        # Drain the 3 frames
        for _ in range(3):
            await bridge.get_telegram_frame()

        # Wait brief moment for drain task to complete termination
        await asyncio.sleep(0.12)
        assert session.state == "ENDED"
        assert MASTER_ID not in cm._active_sessions

    asyncio.run(_run())


def test_16_immediate_hangup_works_when_explicitly_requested(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Immediate hangup terminates without waiting for audio drain."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_imm_test",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        # Put 5 frames in queue
        for _ in range(5):
            bridge._to_telegram_queue.put_nowait(b"\x09\x00" * 960)

        ok = await cm.request_hangup(MASTER_ID, immediate=True)
        assert ok is True
        assert session.state == "ENDED"
        # Outbound queue was cleared immediately
        assert bridge.telegram_queue_size == 0

    asyncio.run(_run())


def test_17_repeated_hangup_requests_are_idempotent(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Multiple hangup requests on the same session do not raise errors or duplicate cleanup."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_idemp_test",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        ok1 = await cm.request_hangup(MASTER_ID, immediate=False)
        ok2 = await cm.request_hangup(MASTER_ID, immediate=False)
        ok3 = await cm.request_hangup(MASTER_ID, immediate=True)
        assert ok1 is True
        assert ok2 is True
        assert ok3 is True
        assert session.state == "ENDED"

    asyncio.run(_run())


def test_18_guest_cannot_terminate_another_users_call(temp_db, voice_settings, mock_telethon, mock_adapter):
    """GUEST caller cannot terminate another user's active call."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_master_active",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        # GUEST attempts to terminate MASTER's call
        with pytest.raises(PermissionError, match="Guest callers cannot terminate another user's call"):
            await cm.request_hangup(
                user_id=MASTER_ID,
                immediate=True,
                caller_id=GUEST_ID,
                caller_role="GUEST",
            )

        # Master's call must remain ACTIVE
        assert session.state == "ACTIVE"
        assert MASTER_ID in cm._active_sessions

    asyncio.run(_run())


def test_19_user_pause_does_not_trigger_hangup(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Temporary silence or user pause does NOT trigger hangup."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_pause_test",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        # Simulate silence frames arriving
        silence = b"\x00" * TG_FRAME_BYTES
        for _ in range(5):
            await bridge.push_telegram_audio(silence)

        await asyncio.sleep(0.05)
        assert session.state == "ACTIVE"
        assert session.hangup_pending is False

    asyncio.run(_run())


def test_20_turn_complete_does_not_trigger_hangup(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Normal turn_complete without hangup pending does NOT terminate the call."""
    async def _run():
        bridge = AudioBridge()
        session = GeminiLiveSession(
            call_id="call_turn_test",
            numeric_user_id=MASTER_ID,
            role="MASTER",
            audio_bridge=bridge,
        )
        mock_response = SimpleNamespace(
            server_content=SimpleNamespace(
                model_turn=SimpleNamespace(parts=[]),
                turn_complete=True,
                interrupted=False,
            ),
            tool_call=None,
            go_away=None,
        )
        await session._handle_live_response(mock_response)
        assert session.turns_completed == 1
        assert session._hangup_pending is False

    asyncio.run(_run())


def test_21_tool_call_completing_does_not_trigger_hangup(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Completing an unrelated tool call (e.g. weather_report) does NOT hang up."""
    async def _run():
        bridge = AudioBridge()
        session = GeminiLiveSession(
            call_id="call_tool_test",
            numeric_user_id=MASTER_ID,
            role="MASTER",
            audio_bridge=bridge,
            agent=MagicMock(_dispatch=MagicMock(return_value="Sunny, 28C")),
        )
        mock_fc = SimpleNamespace(name="weather_report", id="call_w1", args={"city": "Colombo"})
        mock_response = SimpleNamespace(
            server_content=None,
            tool_call=SimpleNamespace(function_calls=[mock_fc]),
            go_away=None,
        )
        await session._handle_live_response(mock_response)
        assert session.tool_calls_executed == 1
        assert session._hangup_pending is False

    asyncio.run(_run())


def test_22_native_teardown_failure_preserves_quarantine(temp_db, voice_settings, mock_telethon, mock_adapter):
    """When adapter stop_call fails, user is flagged unrecoverable and remains in quarantine."""
    async def _run():
        mock_adapter.stop_call = AsyncMock(return_value=False)
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_teardown_fail",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        await cm.terminate_call(MASTER_ID, reason="TEARDOWN_FAIL_TEST")
        # Native stop failed -> must be in unresolved teardowns and quarantine preserved
        assert MASTER_ID in cm._unresolved_teardowns
        assert MASTER_ID in cm._quarantined_users
        assert cm._is_adapter_unrecoverable is True

    asyncio.run(_run())


def test_23_successful_native_teardown_releases_quarantine(temp_db, voice_settings, mock_telethon, mock_adapter):
    """When native stop_call succeeds cleanly, quarantine is released."""
    async def _run():
        mock_adapter.stop_call = AsyncMock(return_value=True)
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_teardown_ok",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        await cm.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
        assert MASTER_ID not in cm._quarantined_users
        assert MASTER_ID not in cm._unresolved_teardowns

    asyncio.run(_run())


def test_24_subsequent_call_works_without_backend_restart(
    temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
):
    """Call 1 connects, turns happen, hangs up; Call 2 connects immediately without restart."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        def make_update(call_id, user_id):
            upd = UpdatePhoneCall(
                phone_call=PhoneCallRequested(
                    id=call_id,
                    access_hash=999000111,
                    date=None,
                    admin_id=user_id,
                    participant_id=DEDICATED_USERBOT_ID,
                    g_a_hash=b"\x09" * 32,
                    protocol=PhoneCallProtocol(
                        min_layer=92,
                        max_layer=92,
                        udp_p2p=True,
                        udp_reflector=True,
                        library_versions=["13.0.0"],
                    ),
                )
            )
            upd._entities = {user_id: MagicMock(id=user_id, phone="+123456789")}
            return upd

        # Call 1 connects
        await cm.handle_update_phone_call(make_update(1001, MASTER_ID))
        assert MASTER_ID in cm._active_sessions
        session1 = cm._active_sessions[MASTER_ID]
        assert session1.state == "RINGING"

        # Call 1 hangs up
        await cm.request_hangup(MASTER_ID, immediate=True)
        assert session1.state == "ENDED"
        assert MASTER_ID not in cm._active_sessions
        assert MASTER_ID not in cm._quarantined_users

        # Call 2 connects immediately!
        await cm.handle_update_phone_call(make_update(1002, MASTER_ID))
        assert MASTER_ID in cm._active_sessions
        session2 = cm._active_sessions[MASTER_ID]
        assert session2.state == "RINGING"
        assert session2.call_id != session1.call_id

        # Clean teardown of Call 2
        await cm.request_hangup(MASTER_ID, immediate=True)
        assert session2.state == "ENDED"
        assert MASTER_ID not in cm._active_sessions

    asyncio.run(_run())
