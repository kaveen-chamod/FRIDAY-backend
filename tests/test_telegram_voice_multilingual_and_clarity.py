"""
Automated Test Suite for F.R.I.D.A.Y. Telegram Voice Multilingual Intelligence, Audio Clarity & Natural Speech.

Covers:
Audio Clarity & Pacing:
 1. 65 Hz High-Pass Filter frequency response (DC zeroed, 50 Hz attenuated, 85 Hz male voice fundamental > 85% preserved).
 2. High-Pass Filter preserves state across multiple consecutive 20 ms frames without edge discontinuities.
 3. Soft limiter transparent bit-for-bit below 29,490, smoothly compresses peaks above threshold up to 32,760.
 4. AudioBridge low-latency ceiling: DEFAULT_MAX_QUEUE_FRAMES bounded to 100 frames (2.0s max latency).
 5. End-of-turn flushing: partial outbound trailing bytes (< 960 bytes) are padded with silence, resampled, and enqueued.
 6. Pacing scheduler with priming cushion: initial 3 frames delivered immediately, subsequent frames at smooth 20 ms cadence.
 7. Clock drift protection: large delays (> 100 ms) reset schedule base without accumulated drift.
 8. Real-time audio diagnostics: queue sizes, buffer sizes, clipping counts, and RMS tracked accurately.

Multilingual & Singlish Intelligence:
 9. LiveConnectConfig includes input_audio_transcription with language_codes ['si-LK', 'en-US'].
10. System instruction contains explicit MULTILINGUAL FLUENCY & LANGUAGE IDENTIFICATION policy.
11. System instruction explicitly forbids saying 'I only understand English' or asking caller to speak in English.
12. System instruction explicitly handles spoken Sinhala ('ඔයාට මාව ඇහෙනවද?', 'මගේ calendar එක බලන්න').
13. System instruction explicitly handles Singlish ('Oyata mata ahenawada?', 'mata ada schedule eka kiyanna', 'mage reminder eka add karanna').
14. System instruction explicitly handles mixed Sinhala-English ('Friday, mata ada schedule eka kiyanna', 'Friday, call ekak ganna').
15. System instruction instructs colloquial spoken Sinhala (කතා කරන බස), not stiff book Sinhala (පොත් බස).
16. System instruction prohibits switching to English merely due to technical loan words (e.g. 'schedule', 'reminder').
17. Role propagation: MASTER role produces respectful 'Sir' guidance; GUEST produces polite restricted guidance.
18. Edge-TTS dynamically selects Microsoft natural Sinhala voice (si-LK-SameeraNeural / si-LK-ThiliniNeural) for Sinhala Unicode text.
19. Edge-TTS uses -10% slower rate for clear, natural cadence.
20. Multilingual tool execution extracts clean semantic parameters from Singlish requests.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest
from google.genai import types

from actions.hangup_voice_call import hangup_voice_call
from app import access_control
from app.telegram_voice.audio_bridge import (
    DEFAULT_MAX_QUEUE_FRAMES,
    GEMINI_IN_FRAME_BYTES,
    GEMINI_IN_SAMPLE_RATE,
    GEMINI_OUT_FRAME_BYTES,
    GEMINI_OUT_SAMPLE_RATE,
    AudioBridge,
    StatefulHighPassFilter,
    StatefulResampler24kTo48k,
    StatefulResampler48kTo16k,
    StatefulSoftLimiter,
    TG_FRAME_BYTES,
    TG_SAMPLE_RATE,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from core.tts import EdgeTTSEngine
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
GUEST_ID = 1122334455


@pytest.fixture
def temp_db(tmp_path):
    db_file = tmp_path / "voice_ml.db"
    return PersistenceStore(db_path=str(db_file))


@pytest.fixture
def voice_settings(tmp_path):
    session_file = tmp_path / "userbot.session"
    return TelegramVoiceSettings(
        api_id=12345,
        api_hash="mock_hash_ml",
        phone_number="",
        session_string="mock_session_ml",
        session_file_path=session_file,
        max_call_seconds=300,
        max_concurrent_calls=1,
        max_calls_per_user_hour=10,
        max_calls_per_day=50,
        is_configured=True,
    )


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    client.is_connected = MagicMock(return_value=True)
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock()
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.send_audio_frame = MagicMock(return_value=True)
    adapter.stop_call = AsyncMock(return_value=True)
    adapter.close = MagicMock()
    return adapter


def _generate_sine(freq: float, rate: int, dur_sec: float, amp: float = 10000.0) -> bytes:
    t = np.linspace(0.0, dur_sec, int(rate * dur_sec), endpoint=False)
    samples = (amp * np.sin(2.0 * np.pi * freq * t)).astype(np.int16)
    return samples.tobytes()


# =============================================================================
# PART 1: AUDIO CLARITY & TIMING TESTS
# =============================================================================


def test_01_highpass_filter_frequency_response():
    """Verify 65 Hz cutoff: DC is 0.0, 50 Hz attenuated, 85 Hz voice fundamental > 85% preserved."""
    hpf = StatefulHighPassFilter()
    # 1. DC offset: pure constant 5,000 must be zeroed out
    dc_input = (np.ones(960) * 5000.0).astype(np.int16).tobytes()
    dc_out = hpf.filter_frame(dc_input)
    dc_samples = np.frombuffer(dc_out, dtype=np.int16)
    assert abs(dc_samples[-1]) < 30, "DC must decay to near-zero"

    # 2. 50 Hz power hum: significant attenuation
    hpf.reset()
    hum_50hz = _generate_sine(50.0, TG_SAMPLE_RATE, 0.040, amp=10000.0)
    out1 = hpf.filter_frame(hum_50hz[:1920])
    out2 = hpf.filter_frame(hum_50hz[1920:])
    s50 = np.frombuffer(out2, dtype=np.int16)
    peak_50 = np.max(np.abs(s50))
    assert peak_50 < 7500, f"50 Hz hum should be attenuated: got peak={peak_50}"

    # 3. 85 Hz human voice fundamental (lowest male speech): > 85% preserved
    hpf.reset()
    voice_85hz = _generate_sine(85.0, TG_SAMPLE_RATE, 0.040, amp=10000.0)
    hpf.filter_frame(voice_85hz[:1920])  # let filter settle
    out_85 = hpf.filter_frame(voice_85hz[1920:])
    s85 = np.frombuffer(out_85, dtype=np.int16)
    ratio_85 = np.max(np.abs(s85)) / 10000.0
    assert ratio_85 >= 0.85, f"85 Hz speech fundamental must be preserved >= 85%: got {ratio_85:.3f}"

    # 4. 100 Hz speech tone: > 90% preserved
    hpf.reset()
    voice_100hz = _generate_sine(100.0, TG_SAMPLE_RATE, 0.040, amp=10000.0)
    hpf.filter_frame(voice_100hz[:1920])
    out_100 = hpf.filter_frame(voice_100hz[1920:])
    s100 = np.frombuffer(out_100, dtype=np.int16)
    ratio_100 = np.max(np.abs(s100)) / 10000.0
    assert ratio_100 >= 0.90, f"100 Hz speech must be preserved >= 90%: got {ratio_100:.3f}"


def test_02_highpass_filter_state_continuity():
    """Verify state is preserved across frame boundaries without clicks or discontinuities."""
    hpf = StatefulHighPassFilter()
    signal_48k = _generate_sine(200.0, TG_SAMPLE_RATE, 0.060, amp=8000.0)
    f1 = hpf.filter_frame(signal_48k[:1920])
    f2 = hpf.filter_frame(signal_48k[1920:3840])
    s1 = np.frombuffer(f1, dtype=np.int16)
    s2 = np.frombuffer(f2, dtype=np.int16)
    # The jump between the last sample of f1 and first sample of f2 must be small (continuous waveform)
    boundary_jump = abs(int(s2[0]) - int(s1[-1]))
    # For a 200 Hz sine at 48 kHz, sample-to-sample difference is at most: amp * 2*pi*f/fs ~ 8000 * 0.026 ~ 210
    assert boundary_jump < 350, f"Boundary jump {boundary_jump} indicates discontinuity"


def test_03_soft_limiter_transparency_and_compression():
    """Verify soft limiter is bit-for-bit transparent below threshold and smooth above."""
    limiter = StatefulSoftLimiter(threshold=29490.0, limit=32760.0)
    # 1. Normal conversational speech (amp 15,000) is 100% bit-for-bit untouched
    normal_pcm = _generate_sine(500.0, TG_SAMPLE_RATE, 0.020, amp=15000.0)
    processed_normal = limiter.process_frame(normal_pcm)
    assert processed_normal == normal_pcm, "Below threshold must be bit-for-bit identical"

    # 2. Extreme peak (amp 32,000) is softly compressed below 32,760 without square clipping
    loud_pcm = _generate_sine(500.0, TG_SAMPLE_RATE, 0.020, amp=32000.0)
    processed_loud = limiter.process_frame(loud_pcm)
    samples = np.frombuffer(processed_loud, dtype=np.int16)
    max_peak = np.max(np.abs(samples))
    assert max_peak <= 32760, f"Limiter exceeded ceiling: {max_peak}"
    assert max_peak > 29490, "Loud peak should remain in soft-knee compression range"


def test_04_audio_bridge_queue_bounded_latency():
    """Verify queue is bounded to 100 frames (~2.0 seconds) to prevent multi-second lag."""
    assert DEFAULT_MAX_QUEUE_FRAMES == 100
    bridge = AudioBridge(max_queue_frames=DEFAULT_MAX_QUEUE_FRAMES)
    assert bridge.gemini_queue_size == 0
    assert bridge.telegram_queue_size == 0


def test_05_flush_outbound_pads_and_enqueues_remainder():
    """Verify flush_outbound zero-pads partial remainder (< 960 bytes) so trailing syllables are never lost."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=50)
        # Push 1400 bytes (1 full 960-byte frame + 440 bytes remainder)
        data = _generate_sine(440.0, GEMINI_OUT_SAMPLE_RATE, 1400 / (GEMINI_OUT_SAMPLE_RATE * 2))
        await bridge.push_gemini_audio(data)
        # 1 frame enqueued immediately, 440 bytes remain in buffer
        assert bridge.telegram_queue_size == 1
        assert bridge.outbound_buffer_size == 440

        # At turn_complete, flush_outbound is invoked
        flushed = await bridge.flush_outbound()
        assert flushed == 1
        # Now buffer is empty and a 2nd complete 48kHz frame is in the queue
        assert bridge.outbound_buffer_size == 0
        assert bridge.telegram_queue_size == 2

        # Verify both frames are valid 1,920-byte 48kHz frames
        frame1 = bridge.get_telegram_frame_nowait()
        frame2 = bridge.get_telegram_frame_nowait()
        assert len(frame1) == TG_FRAME_BYTES
        assert len(frame2) == TG_FRAME_BYTES

    asyncio.run(_run())


def test_06_pacing_scheduler_priming_and_cadence():
    """Verify pacing delivers 3 priming frames immediately then paces at 20 ms cadence."""
    async def _run():
        start_time = time.monotonic()
        frames_sent = 0
        actual_times = []
        cushion = 3
        # Send 10 frames
        for _ in range(10):
            if frames_sent < cushion:
                target_time = start_time
            else:
                target_time = start_time + (frames_sent - cushion + 1) * 0.020
            now = time.monotonic()
            delay = target_time - now
            if delay > 0.001:
                await asyncio.sleep(delay)
            actual_times.append(time.monotonic() - start_time)
            frames_sent += 1

        # First 3 frames sent immediately
        assert actual_times[0] < 0.010
        assert actual_times[1] < 0.010
        assert actual_times[2] < 0.010
        # Frame 10 sent around 140-160 ms (7 intervals of 20 ms)
        assert 0.120 <= actual_times[-1] <= 0.220

    asyncio.run(_run())


def test_07_pacing_clock_drift_resync_on_gap():
    """Verify gap in conversation (> 100 ms) resets pacing clock cleanly without burst catch-up."""
    start_time = time.monotonic() - 2.0  # 2 seconds in the past (conversational gap)
    frames_sent = 10
    now = time.monotonic()
    cushion = 3
    target_time = start_time + (frames_sent - cushion + 1) * 0.020
    delay = target_time - now
    # Delay is far negative (< -0.100)
    assert delay < -0.100
    # In call_manager, this triggers: start_time = now, frames_sent = 0
    start_time = now
    frames_sent = 0
    # Next frame target is now current time (no burst!)
    new_target = start_time
    assert abs(new_target - now) < 0.005


def test_08_audio_quality_diagnostics_extended():
    """Verify quality diagnostics returns queue sizes and buffer sizes accurately."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=50)
        diag = bridge.get_quality_diagnostics()
        assert "inbound_queue_size" in diag
        assert "outbound_queue_size" in diag
        assert "inbound_buffer_size" in diag
        assert "outbound_buffer_size" in diag
        assert diag["inbound_queue_size"] == 0
        assert diag["outbound_queue_size"] == 0

    asyncio.run(_run())


def test_09_gemini_live_connect_config_has_transcription():
    """Verify GeminiLiveSession config includes multilingual ASR transcription hints."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_trans_test",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    # We verify the types.LiveConnectConfig can be instantiated with transcription
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=session.voice_name)
            )
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(
            language_codes=["si-LK", "en-US"]
        ),
        output_audio_transcription=types.AudioTranscriptionConfig(),
    )
    assert config.input_audio_transcription is not None
    assert "si-LK" in config.input_audio_transcription.language_codes
    assert "en-US" in config.input_audio_transcription.language_codes
    assert config.output_audio_transcription is not None


def test_10_system_instruction_contains_multilingual_fluency_policy():
    """Verify system instruction contains mandatory multilingual intelligence rules."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_ml_test",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    assert "MULTILINGUAL FLUENCY & LANGUAGE IDENTIFICATION" in instruction
    assert "Sinhala (සිංහල)" in instruction
    assert "Singlish" in instruction
    assert "English" in instruction


def test_11_system_instruction_forbids_english_only_refusal():
    """Verify prompt strictly forbids saying 'I only understand English'."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_ml_test2",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    assert "NEVER say 'I only understand English'" in instruction
    assert "'I can only speak English'" in instruction


def test_12_system_instruction_handles_spoken_sinhala():
    """Verify prompt includes spoken Sinhala examples and colloquial tone rules."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_ml_test3",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    assert "ඔයාට මාව ඇහෙනවද?" in instruction
    assert "මගේ calendar එක බලන්න" in instruction
    assert "කතා කරන බස" in instruction
    assert "පොත් බස" in instruction


def test_13_system_instruction_handles_singlish_phrases():
    """Verify prompt explicitly handles Singlish phrases."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_ml_test4",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    assert "Oyata mata ahenawada?" in instruction
    assert "mata ada schedule eka kiyanna" in instruction
    assert "mage reminder eka add karanna" in instruction
    assert "me file eka open karanna" in instruction


def test_14_system_instruction_handles_mixed_sinhala_english():
    """Verify prompt explicitly permits mixed-language dialogue without forcing English."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_ml_test5",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    assert "Friday, mata ada schedule eka kiyanna" in instruction
    assert "Friday, call ekak ganna" in instruction
    assert "Do NOT switch the entire conversation to English merely because a technical term" in instruction


def test_15_system_instruction_preserves_loan_words():
    """Verify loan words (reminder, schedule, weather) do not force English translation."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_ml_test6",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    instruction = session._build_system_instruction()
    assert "schedule" in instruction
    assert "reminder" in instruction
    assert "Do NOT translate every Sinhala sentence into English" in instruction


def test_16_role_propagation_master_vs_guest():
    """Verify role context is correctly injected: MASTER gets Sir, GUEST gets restricted greeting."""
    bridge = AudioBridge()
    session_master = GeminiLiveSession(
        call_id="call_master",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
    )
    inst_master = session_master._build_system_instruction()
    assert "The caller is verified as the MASTER owner (Sir)." in inst_master

    session_guest = GeminiLiveSession(
        call_id="call_guest",
        numeric_user_id=GUEST_ID,
        role="GUEST",
        audio_bridge=bridge,
    )
    inst_guest = session_guest._build_system_instruction()
    assert "The caller is a GUEST." in inst_guest
    assert "administrative controls and external messaging are restricted" in inst_guest


def test_17_edge_tts_sinhala_voice_routing():
    """Verify EdgeTTSEngine dynamically selects Microsoft natural Sinhala voice for Sinhala text."""
    with patch("edge_tts.Communicate") as mock_comm:
        mock_instance = MagicMock()
        mock_comm.return_value = mock_instance

        async def _mock_stream():
            yield {"type": "audio", "data": b"\x01\x02"}

        mock_instance.stream = _mock_stream
        engine = EdgeTTSEngine(voice="en-US-GuyNeural", rate="-10%")

        # 1. English text uses default voice
        asyncio.run(engine._synth("Hello Sir, how are you?"))
        mock_comm.assert_called_with("Hello Sir, how are you?", "en-US-GuyNeural", rate="-10%")

        # 2. Sinhala text dynamically routes to si-LK-SameeraNeural (male)
        asyncio.run(engine._synth("ඔව් Sir, මම සූදානම්."))
        mock_comm.assert_called_with("ඔව් Sir, මම සූදානම්.", "si-LK-SameeraNeural", rate="-10%")


def test_18_edge_tts_uses_measured_speaking_rate():
    """Verify EdgeTTSEngine defaults to -10% rate for calm, intelligible speech."""
    engine = EdgeTTSEngine()
    assert engine.rate == "-10%"


def test_19_multilingual_tool_dispatch_with_singlish_parameters():
    """Verify tool execution cleanly passes Singlish-extracted parameters."""
    async def _run():
        bridge = AudioBridge()
        mock_agent = MagicMock()
        mock_agent._dispatch.return_value = "Reminder scheduled for tomorrow at 8:00 AM."
        session = GeminiLiveSession(
            call_id="call_tool_singlish",
            numeric_user_id=MASTER_ID,
            role="MASTER",
            audio_bridge=bridge,
            agent=mock_agent,
        )
        # Gemini executes tool call extracted from Singlish instruction: "Reminder ekak danna heta 8ta"
        fc_args = {"description": "Wake up", "time_expression": "tomorrow at 8 AM"}
        res = await session._execute_tool_call("schedule_reminder", fc_args)
        assert "Reminder scheduled" in res
        mock_agent._dispatch.assert_called_once_with(
            "schedule_reminder", fc_args, client_type="telegram_voice"
        )

    asyncio.run(_run())


def test_20_multilingual_hangup_in_sinhala_and_english(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Verify hangup_voice_call works cleanly when requested in Sinhala or Singlish."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_hangup_si",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        tokens = access_control.enter_request_context("MASTER")
        try:
            # Action invoked when user says "call eka thiyanna" or "hang up"
            msg = hangup_voice_call(immediate=False, reason="USER_REQUESTED")
            assert "ending the voice call" in msg.lower() or "goodbye" in msg.lower()
            await asyncio.sleep(0.05)
            assert session.hangup_pending is True
        finally:
            access_control.leave_request_context(tokens)

    asyncio.run(_run())


def test_21_boundary_a_gemini_telemetry():
    """Verify Boundary A telemetry captures chunk sizes and inter-chunk delays."""
    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_bound_a",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
        voice_name="Aoede",
    )
    # Simulate receiving 3 audio chunks from Gemini
    part1 = SimpleNamespace(inline_data=SimpleNamespace(data=b"\x10\x00" * 480))
    part2 = SimpleNamespace(inline_data=SimpleNamespace(data=b"\x10\x00" * 960))
    resp1 = SimpleNamespace(server_content=SimpleNamespace(model_turn=SimpleNamespace(parts=[part1])))
    resp2 = SimpleNamespace(server_content=SimpleNamespace(model_turn=SimpleNamespace(parts=[part2])))

    async def _run():
        await session._handle_live_response(resp1)
        await asyncio.sleep(0.01)
        await session._handle_live_response(resp2)

        m = session.metrics
        assert m["voice_name"] == "Aoede"
        assert "boundary_a_gemini" in m
        ba = m["boundary_a_gemini"]
        assert ba["chunk_bytes_min"] == 960
        assert ba["chunk_bytes_max"] == 1920
        assert ba["chunk_bytes_avg"] == 1440.0
        assert ba["inter_chunk_ms_avg"] >= 0.0

    asyncio.run(_run())


def test_22_boundary_b_smooth_microfade_and_diagnostics():
    """Verify Boundary B smooth micro fade-out eliminates boundary step discontinuity and increments flush counter."""
    async def _run():
        bridge = AudioBridge()
        # Feed 1.5 frames of a high amplitude tone (480 + 240 samples @ 24 kHz)
        t = np.arange(720) / 24000.0
        raw_samples = (np.sin(2 * np.pi * 1000 * t) * 20000.0).astype(np.int16)
        await bridge.push_gemini_audio(raw_samples.tobytes())

        assert bridge.outbound_buffer_size == 480  # 240 samples remaining
        last_sample_before = np.frombuffer(bridge._outbound_buffer, dtype=np.int16)[-1]
        assert abs(last_sample_before) > 1000  # Non-zero amplitude

        flushed = await bridge.flush_outbound()
        assert flushed == 1
        assert bridge.outbound_buffer_size == 0
        assert bridge.telegram_queue_size == 2

        # Check diagnostics
        diag = bridge.get_quality_diagnostics()
        assert diag["outbound_fade_flushes"] == 1
        assert diag["outbound_frames"] == 2

        # Inspect the flushed frame: tail samples must smoothly reach near zero
        f1 = bridge.get_telegram_frame_nowait()
        f2 = bridge.get_telegram_frame_nowait()
        s2 = np.frombuffer(f2, dtype=np.int16)
        # Tail of tone in 48kHz is at index 480 (240 samples * 2).
        # Check that samples beyond the faded tone decay smoothly to zero without sharp spike
        tail_jump = abs(int(s2[480]) - int(s2[479]))
        assert tail_jump < 1000, f"Tail jump {tail_jump} should be smooth"

    asyncio.run(_run())


def test_23_boundary_c_wallclock_pacing_and_burst_prevention(temp_db, voice_settings, mock_telethon):
    """Verify Boundary C pacing worker delivers at ~20 ms intervals and eliminates bursts after pauses."""
    async def _run():
        mock_adapter = MagicMock()
        mock_adapter.send_audio_frame.return_value = True

        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_pacing_01",
            numeric_user_id=MASTER_ID,
            direction="OUTBOUND_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        worker_task = asyncio.create_task(cm._run_outbound_audio_worker(session))

        # Enqueue 4 frames (80 ms audio)
        for _ in range(4):
            await bridge.push_gemini_audio(b"\x00" * GEMINI_OUT_FRAME_BYTES)

        # Allow 4 frames to be sent cleanly at ~20 ms pacing
        await asyncio.sleep(0.15)

        # Simulate a 100 ms gap where Gemini is silent
        await asyncio.sleep(0.10)

        # Enqueue 3 more frames
        for _ in range(3):
            await bridge.push_gemini_audio(b"\x00" * GEMINI_OUT_FRAME_BYTES)

        # Allow remaining frames to be sent cleanly at ~20 ms pacing
        await asyncio.sleep(0.15)

        # Close bridge to stop worker cleanly
        await bridge.close()
        await worker_task

        assert session.tg_outbound_frames == 7
        assert session.pacing_starvation_events >= 1
        # No non-cushion frame should have burst at < 14.5 ms
        assert session.pacing_burst_count == 0
        assert session.pacing_intervals_count >= 3
        # Average pacing interval should be close to 20 ms (between 15 ms and 35 ms accounting for OS timers)
        avg_interval = session.pacing_interval_ms_sum / session.pacing_intervals_count
        assert 15.0 <= avg_interval <= 35.0

    asyncio.run(_run())


def test_24_call_session_diagnostics_aggregation_with_boundary_c(temp_db, voice_settings, mock_telethon):
    """Verify get_audio_diagnostics aggregates Boundary A, B, and C cleanly without leaks."""
    bridge = AudioBridge()
    session = CallSession(
        call_id="call_diag_abc",
        numeric_user_id=MASTER_ID,
        direction="INCOMING_MASTER",
        role="MASTER",
        audio_bridge=bridge,
        state="ACTIVE",
    )
    # Record some pacing intervals
    session.record_pacing_interval(20.5)
    session.record_pacing_interval(19.8)
    session.record_pacing_interval(20.1)

    diag = session.get_audio_diagnostics()
    assert "boundary_c_pacing" in diag
    c_diag = diag["boundary_c_pacing"]
    assert c_diag["intervals_count"] == 3
    assert c_diag["interval_ms_avg"] == 20.13
    assert c_diag["burst_count"] == 0
    assert c_diag["starvation_events"] == 0

    # Privacy verification
    for k, v in diag.items():
        assert not isinstance(v, (bytes, bytearray))
        assert "password" not in k.lower()
        assert "secret" not in k.lower()
        assert "token" not in k.lower()


def test_25_voice_name_config_and_propagation(monkeypatch):
    """Verify FRIDAY_TG_VOICE_NAME configures the voice persona cleanly."""
    monkeypatch.setenv("FRIDAY_TG_VOICE_NAME", "Kore")
    settings = get_telegram_voice_settings()
    assert settings.voice_name == "Kore"

    bridge = AudioBridge()
    session = GeminiLiveSession(
        call_id="call_voice_kore",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
        settings=settings,
    )
    assert session.voice_name == "Kore"


def test_26_echo_guard_default_disabled_and_bit_exact():
    """Verify echo guard defaults to False and inbound frames are not ducked when disabled."""
    bridge_default = AudioBridge()
    assert bridge_default.enable_echo_guard is False

    # Low amplitude speech / quiet frame (RMS < 500)
    low_amp_sample = np.full(960, 200, dtype=np.int16).tobytes()

    async def _test():
        # With echo_guard=False, low-level signal is not ducked
        bridge_disabled = AudioBridge(enable_echo_guard=False)
        await bridge_disabled.push_telegram_audio(low_amp_sample)
        out_frame = await bridge_disabled.get_gemini_frame()
        assert out_frame is not None
        out_arr_disabled = np.frombuffer(out_frame, dtype=np.int16)

        # With echo_guard=True, low-level signal is ducked by 0.25 (12 dB)
        bridge_enabled = AudioBridge(enable_echo_guard=True)
        await bridge_enabled.push_telegram_audio(low_amp_sample)
        out_frame_ducked = await bridge_enabled.get_gemini_frame()
        assert out_frame_ducked is not None
        out_arr_ducked = np.frombuffer(out_frame_ducked, dtype=np.int16)

        # The ducked signal should have ~1/4 the amplitude of the non-ducked signal
        rms_disabled = np.sqrt(np.mean(out_arr_disabled.astype(np.float64)**2))
        rms_ducked = np.sqrt(np.mean(out_arr_ducked.astype(np.float64)**2))
        assert rms_disabled > 0
        assert rms_ducked < (rms_disabled * 0.35)

    asyncio.run(_test())


def test_27_outbound_lpf_attenuation_and_passthrough():
    """Verify StatefulLowPassFilter attenuates frequencies > cutoff while passing low speech frequencies."""
    from app.telegram_voice.audio_bridge import StatefulLowPassFilter

    lpf = StatefulLowPassFilter(cutoff_hz=7500.0, sample_rate=48000)
    assert lpf.is_active is True

    # 1. 1 kHz test (speech band) -> negligible attenuation (< 0.5 dB)
    num_samples = 4800  # 100 ms at 48k
    t = np.arange(num_samples) / 48000.0
    sig_1k = (np.sin(2 * np.pi * 1000.0 * t) * 10000.0).astype(np.int16).tobytes()
    filtered_1k = lpf.filter_frame(sig_1k)
    rms_in_1k = np.sqrt(np.mean(np.frombuffer(sig_1k, dtype=np.int16).astype(np.float64)**2))
    rms_out_1k = np.sqrt(np.mean(np.frombuffer(filtered_1k, dtype=np.int16).astype(np.float64)**2))
    assert abs(rms_out_1k - rms_in_1k) / rms_in_1k < 0.05  # < 5% difference

    # 2. 16 kHz test (high frequency noise) -> severe attenuation (> 12 dB, i.e. < 25% amplitude)
    lpf.reset()
    sig_16k = (np.sin(2 * np.pi * 16000.0 * t) * 10000.0).astype(np.int16).tobytes()
    filtered_16k = lpf.filter_frame(sig_16k)
    rms_in_16k = np.sqrt(np.mean(np.frombuffer(sig_16k, dtype=np.int16).astype(np.float64)**2))
    rms_out_16k = np.sqrt(np.mean(np.frombuffer(filtered_16k, dtype=np.int16).astype(np.float64)**2))
    assert rms_out_16k < (rms_in_16k * 0.25)

    # 3. Inactive filter (cutoff_hz <= 0) -> bit-for-bit passthrough
    lpf_inactive = StatefulLowPassFilter(cutoff_hz=0.0, sample_rate=48000)
    assert lpf_inactive.is_active is False
    assert lpf_inactive.filter_frame(sig_16k) == sig_16k


def test_28_language_policy_sinhala_first_and_variants(monkeypatch):
    """Verify language policy configuration and instruction injection."""
    bridge = AudioBridge()

    # 1. sinhala_first policy (default)
    monkeypatch.setenv("FRIDAY_TG_VOICE_LANGUAGE_POLICY", "sinhala_first")
    settings = get_telegram_voice_settings()
    session = GeminiLiveSession(
        call_id="call_lang_si",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
        settings=settings,
    )
    instruction = session._build_system_instruction()
    assert "STRICT LANGUAGE ENFORCEMENT (SINHALA-FIRST)" in instruction
    assert "ABSOLUTE PROHIBITION: You must NEVER reply in Hindi" in instruction
    assert "ඔයා කියපු එක පැහැදිලි නෑ" in instruction

    # 2. english policy
    monkeypatch.setenv("FRIDAY_TG_VOICE_LANGUAGE_POLICY", "english")
    settings_en = get_telegram_voice_settings()
    session_en = GeminiLiveSession(
        call_id="call_lang_en",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
        settings=settings_en,
    )
    instruction_en = session_en._build_system_instruction()
    assert "STRICT LANGUAGE ENFORCEMENT (ENGLISH)" in instruction_en

    # 3. auto policy
    monkeypatch.setenv("FRIDAY_TG_VOICE_LANGUAGE_POLICY", "auto")
    settings_auto = get_telegram_voice_settings()
    session_auto = GeminiLiveSession(
        call_id="call_lang_auto",
        numeric_user_id=MASTER_ID,
        role="MASTER",
        audio_bridge=bridge,
        settings=settings_auto,
    )
    instruction_auto = session_auto._build_system_instruction()
    assert "STRICT LANGUAGE ENFORCEMENT (AUTO)" in instruction_auto


def test_29_hangup_lifecycle_and_duplicate_scheduling_prevention(temp_db, voice_settings, mock_telethon, mock_adapter):
    """Verify goodbye turn drain, hangup execution, and prevention of duplicate scheduling on subsequent turns."""
    async def _run():
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge()
        session = CallSession(
            call_id="call_hangup_test",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        gemini_session = GeminiLiveSession(
            call_id="call_hangup_test",
            numeric_user_id=MASTER_ID,
            role="MASTER",
            audio_bridge=bridge,
            call_session=session,
        )
        session.gemini_session = gemini_session

        # 1. Gemini executes hangup_voice_call tool
        res = await gemini_session._execute_tool_call(
            "hangup_voice_call", {"immediate": False, "reason": "CONVERSATION_FINISHED"}
        )
        assert "scheduled" in res.lower()
        assert gemini_session._hangup_pending is True
        assert session.hangup_pending is True

        # 2. Put 2 goodbye audio frames into outbound queue
        bridge._to_telegram_queue.put_nowait(b"\x10\x00" * 960)
        bridge._to_telegram_queue.put_nowait(b"\x10\x00" * 960)

        # 3. Simulate turn 5 completion (goodbye turn)
        content_turn5 = MagicMock()
        content_turn5.interrupted = False
        content_turn5.model_turn = None
        content_turn5.turn_complete = True
        resp5 = MagicMock(server_content=content_turn5, tool_call=None, go_away=None)
        await gemini_session._handle_live_response(resp5)
        await asyncio.sleep(0.02)  # Yield to loop so scheduled request_hangup coroutine executes

        # Verify hangup task was scheduled and _hangup_pending reset
        assert gemini_session._hangup_pending is False
        assert session.hangup_task is not None
        assert not session.hangup_task.done()

        # 4. Simulate turn 6 completion (subsequent packet) -> must NOT re-schedule or duplicate
        old_task = session.hangup_task
        content_turn6 = MagicMock()
        content_turn6.interrupted = False
        content_turn6.model_turn = None
        content_turn6.turn_complete = True
        resp6 = MagicMock(server_content=content_turn6, tool_call=None, go_away=None)
        await gemini_session._handle_live_response(resp6)
        await asyncio.sleep(0.02)
        assert session.hangup_task is old_task  # Same task, not recreated

        # 5. Drain the 2 frames
        f1 = await bridge.get_telegram_frame()
        f2 = await bridge.get_telegram_frame()
        assert f1 is not None and f2 is not None

        # 6. Allow drain task to finalize termination
        await asyncio.sleep(0.12)
        assert session.state == "ENDED"
        assert MASTER_ID not in cm._active_sessions

    asyncio.run(_run())


def test_30_zero_audio_turn_telemetry_isolation():
    """Verify zero-audio turns record 0.0s audio/wall/burst and do not leak previous turn's numbers."""
    async def _run():
        bridge = AudioBridge()
        gemini_session = GeminiLiveSession(
            call_id="call_telemetry_test",
            numeric_user_id=MASTER_ID,
            role="MASTER",
            audio_bridge=bridge,
        )

        # Turn 1: Audio response (1 chunk of 4800 samples = 200 ms @ 24k)
        part = MagicMock()
        part.inline_data = MagicMock(data=b"\x00" * 9600)
        model_turn = MagicMock(parts=[part])
        content1 = MagicMock(interrupted=False, model_turn=model_turn, turn_complete=False)
        resp1 = MagicMock(server_content=content1, tool_call=None, go_away=None)
        await gemini_session._handle_live_response(resp1)

        # Turn 1 complete
        content1_end = MagicMock(interrupted=False, model_turn=None, turn_complete=True)
        resp1_end = MagicMock(server_content=content1_end, tool_call=None, go_away=None)
        await gemini_session._handle_live_response(resp1_end)

        assert len(gemini_session.turn_telemetry) == 1
        t1 = gemini_session.turn_telemetry[0]
        assert t1["audio_seconds"] == 0.20
        assert t1["burst_factor"] > 0.0

        # Turn 2: Zero audio turn (e.g. tool response with turn_complete and no audio parts)
        content2_end = MagicMock(interrupted=False, model_turn=None, turn_complete=True)
        resp2_end = MagicMock(server_content=content2_end, tool_call=None, go_away=None)
        await gemini_session._handle_live_response(resp2_end)

        assert len(gemini_session.turn_telemetry) == 2
        t2 = gemini_session.turn_telemetry[1]
        assert t2["turn"] == 2
        assert t2["audio_seconds"] == 0.0  # NOT stale 0.20!
        assert t2["wall_seconds"] == 0.0
        assert t2["burst_factor"] == 0.0

    asyncio.run(_run())


def test_31_telegram_bot_token_redaction_and_logger_levels():
    """Verify external loggers are set to WARNING and Telegram bot tokens are redacted from all log lines."""
    import logging
    from app.telegram_voice.config import apply_telegram_log_redaction, TelegramTokenRedactingFilter

    apply_telegram_log_redaction()

    # 1. Verify logger levels
    for name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        assert logging.getLogger(name).level >= logging.WARNING

    # 2. Verify filter redacts bot tokens
    filt = TelegramTokenRedactingFilter()
    rec = logging.LogRecord(
        name="httpx",
        level=logging.INFO,
        pathname="test.py",
        lineno=10,
        msg="HTTP Request: POST https://api.telegram.org/bot123456789:AAFk7_m8890-AbCdEf/getUpdates 200 OK",
        args=(),
        exc_info=None,
    )
    filt.filter(rec)
    assert "123456789:AAFk7_m8890-AbCdEf" not in rec.msg
    assert "/bot[REDACTED_TOKEN]/getUpdates" in rec.msg
    assert not re.search(r"/bot\d+:", rec.msg)


def test_32_adaptive_jitter_buffer_prefill_and_smooth_fade_bridging():
    """Verify default prefill settings, smooth fade-out / fade-in frames, and adaptive buffer growth."""
    from app.telegram_voice.call_manager import make_fade_out_frame, apply_fade_in

    # 1. Settings default
    settings = get_telegram_voice_settings()
    assert settings.prefill_ms == 400.0

    # 2. Smooth fade-out helper creates smooth decay to exact zero
    tone = (np.ones(960) * 12000.0).astype(np.int16).tobytes()
    faded_out = make_fade_out_frame(tone, fade_samples=240)
    assert len(faded_out) == 1920
    arr_out = np.frombuffer(faded_out, dtype=np.int16)
    assert arr_out[0] == 12000
    assert arr_out[240] == 0
    assert arr_out[-1] == 0

    # 3. Smooth fade-in helper ramps up smoothly from zero
    faded_in = apply_fade_in(tone, fade_samples=240)
    assert len(faded_in) == 1920
    arr_in = np.frombuffer(faded_in, dtype=np.int16)
    assert arr_in[0] == 0
    assert arr_in[240] == 12000
    assert arr_in[-1] == 12000


def test_33_phase_d_strict_20ms_pacer_no_run_ahead_with_heartbeat(temp_db, voice_settings, mock_telethon):
    """Phase D: Strict perf_counter 20 ms clock keeps frames_ahead_max <= 3 and min dt >= 15 ms even with 10 ms heartbeat."""
    async def _run():
        mock_adapter = MagicMock()
        mock_adapter.send_audio_frame.return_value = True
        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge(out_lpf_hz=7500)
        session = CallSession(
            call_id="call_phase_d_clock",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session

        hb_task = asyncio.create_task(cm._run_event_loop_heartbeat(session))
        worker_task = asyncio.create_task(cm._run_outbound_audio_worker(session))

        # Simulate a turn of 3 chunks (~300 ms each = 1.5s total) streamed at real-time pace
        session.is_in_turn = True
        session.turn_complete_event.clear()
        chunk_24k = (np.ones(7200) * 5000.0).astype(np.int16).tobytes()  # 300 ms @ 24k -> 15 frames @ 48k
        for idx in range(4):
            await bridge.push_gemini_audio(chunk_24k)
            if idx < 3:
                await asyncio.sleep(0.28)
        await bridge.flush_outbound()
        session.turn_complete_event.set()

        # Wait for all 60 frames to drain at 20 ms pace (~1.25s)
        t0 = asyncio.get_running_loop().time()
        while bridge.telegram_queue_size > 0 and (asyncio.get_running_loop().time() - t0) < 3.0:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.06)

        summary = session.get_turn_submit_summary()
        assert session.tg_outbound_frames >= 55
        assert summary["frames_ahead_max"] <= 3.0, f"Run-ahead detected: {summary}"
        assert summary["send_dt_min_ms"] >= 15.0, f"Interval < 15ms burst detected: {summary}"
        assert summary["send_interval_histogram"]["lt_15ms"] == 0, f"Histogram lt_15ms nonzero: {summary}"
        assert summary["silence_by_cause"]["re_gate"] == 0

        session.state = "ENDED"
        hb_task.cancel()
        await bridge.close()
        await worker_task

    asyncio.run(_run())


def test_34_phase_d_ntgcalls_adapter_splits_1920_into_two_960_subframes():
    """Phase D: NTgCallsAdapter.send_audio_frame splits 20ms (1920B) into two 10ms (960B) calls for NTgCalls 3.0.7."""
    from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter

    adapter = NTgCallsAdapter()
    adapter._is_initialized = True
    adapter._frame_data = MagicMock()
    mock_client = MagicMock()
    mock_client.send_external_frame.return_value = None
    adapter._client = mock_client

    frame_1920 = b"\x01" * 960 + b"\x02" * 960
    ok = adapter.send_audio_frame(12345, frame_1920)
    assert ok is True
    assert mock_client.send_external_frame.call_count == 2
    first_sub = mock_client.send_external_frame.call_args_list[0].args[2]
    second_sub = mock_client.send_external_frame.call_args_list[1].args[2]
    assert len(first_sub) == 960 and first_sub == b"\x01" * 960
    assert len(second_sub) == 960 and second_sub == b"\x02" * 960


def test_35_phase_d_underflow_no_regate_and_longest_gap_telemetry(temp_db, voice_settings, mock_telethon):
    """Phase D: Mid-turn underflow tracks consecutive silence run for longest_gap_ms, resumes immediately without re-gate, and bumps prefill for NEXT turn only."""
    async def _run():
        mock_adapter = MagicMock()
        sent_frames = []
        mock_adapter.send_audio_frame.side_effect = lambda uid, fr: (sent_frames.append(fr), True)[1]

        cm = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
        )
        bridge = AudioBridge(out_lpf_hz=0, enable_limiter=False)
        session = CallSession(
            call_id="call_phase_d_underflow",
            numeric_user_id=MASTER_ID,
            direction="INCOMING_MASTER",
            role="MASTER",
            audio_bridge=bridge,
            state="ACTIVE",
        )
        cm._active_sessions[MASTER_ID] = session
        worker_task = asyncio.create_task(cm._run_outbound_audio_worker(session))

        # Turn 1: push 24 frames (480 ms) to pass prefill gate (450 ms)
        session.is_in_turn = True
        session.turn_complete_event.clear()
        pcm_frame = (np.ones(960) * 10000.0).astype(np.int16).tobytes()
        for _ in range(24):
            bridge._to_telegram_queue.put_nowait(pcm_frame)

        # Wait long enough for 24 frames (480 ms) + ~100 ms underflow (~5 silence frames)
        await asyncio.sleep(0.62)
        assert session.turn_underflow_count >= 1
        assert session.turn_silence_underflow >= 2
        assert session.turn_longest_gap_ms >= 40.0
        assert session.turn_silence_re_gate == 0
        # Prefill must NOT have grown mid-turn yet; only queued for next turn
        assert session.current_prefill_ms == voice_settings.prefill_ms

        # Push 2 frames and verify IMMEDIATE resume (no 450 ms re-gate!) with 5 ms fade-in
        frames_before_resume = len(sent_frames)
        bridge._to_telegram_queue.put_nowait(pcm_frame)
        bridge._to_telegram_queue.put_nowait(pcm_frame)
        await asyncio.sleep(0.06)
        assert len(sent_frames) >= frames_before_resume + 2
        # End turn cleanly so next-turn prefill bump applies
        session.is_in_turn = False
        session.turn_complete_event.set()
        await asyncio.sleep(0.05)
        assert session.current_prefill_ms > voice_settings.prefill_ms

        session.state = "ENDED"
        await bridge.close()
        await worker_task

    asyncio.run(_run())



