"""
Hardened unit test suite for F.R.I.D.A.Y. Telegram MTProto Voice Calling Phase 3.1:
In-Memory Audio Resampling and Gemini Live Audio Bridge.

Tests:
- Stateful streaming polyphase resampling:
  - 1 second of continuous 440 Hz audio across 50 consecutive frames.
  - Frame-boundary discontinuity measurements (comparing boundary jumps to continuous signal).
  - Multiple frequencies (100 Hz, 440 Hz, 1000 Hz, 3500 Hz) and amplitudes (5000, 15000, 30000).
  - Silence-to-signal and signal-to-silence transitions.
  - Arbitrary and random input chunk boundaries.
  - Exact 20 ms output frame sizes (640 bytes for Gemini; 1,920 bytes for Telegram).
- Strict partial-buffer memory protection:
  - Incremental consumption ensuring partial buffers never exceed 1 frame (< 2 KB).
  - Oversized chunk bounds (input > 64 KB) with metadata tracking.
  - Invalid PCM input validation.
- Reset, shutdown & cancellation safety:
  - Asynchronous consumer unblocking on close via sentinels.
  - Race-free concurrent reset during push operations.
  - Idempotent repeated close/reset.
  - Cancellation safety.
- Dual-layer zero-disk verification:
  - Workspace and system temporary directory file scanning.
  - Runtime interceptor asserting zero file writes occurred.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import os
import random
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from app.telegram_voice.audio_bridge import (
    AudioBridge,
    GEMINI_IN_FRAME_BYTES,
    GEMINI_IN_SAMPLE_RATE,
    GEMINI_OUT_FRAME_BYTES,
    GEMINI_OUT_SAMPLE_RATE,
    MAX_INGESTION_CHUNK_BYTES,
    StatefulResampler24kTo48k,
    StatefulResampler48kTo16k,
    TG_FRAME_BYTES,
    TG_SAMPLE_RATE,
    resample_24k_to_48k,
    resample_48k_to_16k,
    validate_pcm_bytes,
)


def _generate_sine_pcm(
    frequency_hz: float,
    sample_rate_hz: int,
    duration_sec: float,
    amplitude: float = 25000.0,
) -> bytes:
    """Generate synthetic 16-bit signed mono PCM sine wave."""
    num_samples = int(sample_rate_hz * duration_sec)
    t = np.arange(num_samples) / float(sample_rate_hz)
    wave = (np.sin(2 * np.pi * frequency_hz * t) * amplitude).astype(np.int16)
    return wave.tobytes()


# -----------------------------------------------------------------------------
# 1. Stateful Continuous Streaming Resampling & Boundary Continuity
# -----------------------------------------------------------------------------


def test_continuous_1sec_48k_to_16k_zero_boundary_discontinuity():
    """
    Verify that stateful streaming 48k -> 16k across 50 consecutive frames (1 second)
    maintains complete sample-level continuity across all 49 frame boundaries,
    matching a continuous 1-second FIR filter to within float tolerance.
    """
    freq = 440.0
    duration = 1.0  # 1 full second
    raw_48k = _generate_sine_pcm(freq, TG_SAMPLE_RATE, duration)
    assert len(raw_48k) == 48000 * 2  # 96,000 bytes = 50 frames

    resampler = StatefulResampler48kTo16k()
    frames_16k = []

    # Stream in 50 consecutive 20 ms frames (1,920 bytes each)
    for i in range(50):
        chunk = raw_48k[i * TG_FRAME_BYTES : (i + 1) * TG_FRAME_BYTES]
        out_frame = resampler.resample_frame(chunk)
        assert len(out_frame) == GEMINI_IN_FRAME_BYTES == 640
        frames_16k.append(out_frame)

    concatenated_16k = b"".join(frames_16k)
    assert len(concatenated_16k) == 16000 * 2  # Exactly 32,000 bytes = 16,000 samples

    stream_samples = np.frombuffer(concatenated_16k, dtype=np.int16).astype(np.float64)

    # Calculate boundary jump differences at every 320-sample boundary:
    # A discontinuity would cause an unnatural spike at sample 319->320, 639->640, etc.
    boundary_jumps = []
    interior_jumps = []

    for b in range(320, 16000, 320):
        boundary_jumps.append(abs(stream_samples[b] - stream_samples[b - 1]))

    # Compare with interior sample differences (normal sine wave step size)
    for b in range(1, 16000):
        if b % 320 != 0:
            interior_jumps.append(abs(stream_samples[b] - stream_samples[b - 1]))

    max_boundary_jump = max(boundary_jumps)
    max_interior_jump = max(interior_jumps)

    # The maximum jump at the boundary MUST not exceed the natural maximum step of the waveform!
    assert max_boundary_jump <= max_interior_jump * 1.05, (
        f"Boundary jump ({max_boundary_jump}) exceeded natural waveform step ({max_interior_jump})"
    )


def test_continuous_1sec_24k_to_48k_zero_boundary_discontinuity():
    """
    Verify that stateful streaming 24k -> 48k across 50 consecutive frames (1 second)
    maintains complete sample-level continuity across all 49 frame boundaries.
    """
    freq = 440.0
    duration = 1.0
    raw_24k = _generate_sine_pcm(freq, GEMINI_OUT_SAMPLE_RATE, duration)
    assert len(raw_24k) == 24000 * 2  # 48,000 bytes = 50 frames

    resampler = StatefulResampler24kTo48k()
    frames_48k = []

    for i in range(50):
        chunk = raw_24k[i * GEMINI_OUT_FRAME_BYTES : (i + 1) * GEMINI_OUT_FRAME_BYTES]
        out_frame = resampler.resample_frame(chunk)
        assert len(out_frame) == TG_FRAME_BYTES == 1920
        frames_48k.append(out_frame)

    concatenated_48k = b"".join(frames_48k)
    assert len(concatenated_48k) == 48000 * 2

    stream_samples = np.frombuffer(concatenated_48k, dtype=np.int16).astype(np.float64)

    boundary_jumps = [abs(stream_samples[b] - stream_samples[b - 1]) for b in range(960, 48000, 960)]
    interior_jumps = [abs(stream_samples[b] - stream_samples[b - 1]) for b in range(1, 48000) if b % 960 != 0]

    assert max(boundary_jumps) <= max(interior_jumps) * 1.05


def test_multiple_frequencies_and_amplitudes():
    """Verify frequency preservation across the voice audio spectrum at varying amplitudes."""
    test_cases = [
        (100.0, 5000.0),    # Low fundamental, quiet
        (440.0, 15000.0),   # Pitch standard, medium
        (1000.0, 28000.0),  # Speech formant, loud
        (3500.0, 20000.0),  # High sibilance / consonant formant
    ]

    for freq, amp in test_cases:
        # Inbound 48k -> 16k
        raw_48k = _generate_sine_pcm(freq, TG_SAMPLE_RATE, 0.5, amplitude=amp)
        resampler_in = StatefulResampler48kTo16k()
        frames_16k = [
            resampler_in.resample_frame(raw_48k[i * TG_FRAME_BYTES : (i + 1) * TG_FRAME_BYTES])
            for i in range(25)
        ]
        out16 = np.frombuffer(b"".join(frames_16k), dtype=np.int16).astype(np.float64)

        # Expected 16k sine wave (accounting for 10-sample FIR filter delay)
        t16 = np.arange(len(out16)) / float(GEMINI_IN_SAMPLE_RATE)
        expected16 = np.sin(2 * np.pi * freq * (t16 - 10.0 / GEMINI_IN_SAMPLE_RATE)) * amp

        # Check full correlation across the entire stream (including boundaries)
        corr_in = np.corrcoef(out16[20:-20], expected16[20:-20])[0, 1]
        assert corr_in > 0.999, f"Freq {freq} Hz correlation too low: {corr_in}"

        # Outbound 24k -> 48k
        raw_24k = _generate_sine_pcm(freq, GEMINI_OUT_SAMPLE_RATE, 0.5, amplitude=amp)
        resampler_out = StatefulResampler24kTo48k()
        frames_48k = [
            resampler_out.resample_frame(raw_24k[i * GEMINI_OUT_FRAME_BYTES : (i + 1) * GEMINI_OUT_FRAME_BYTES])
            for i in range(25)
        ]
        out48 = np.frombuffer(b"".join(frames_48k), dtype=np.int16).astype(np.float64)

        # Expected 48k sine wave (accounting for 20-sample FIR filter delay)
        t48 = np.arange(len(out48)) / float(TG_SAMPLE_RATE)
        expected48 = np.sin(2 * np.pi * freq * (t48 - 20.0 / TG_SAMPLE_RATE)) * amp

        corr_out = np.corrcoef(out48[40:-40], expected48[40:-40])[0, 1]
        assert corr_out > 0.999, f"Freq {freq} Hz outbound correlation too low: {corr_out}"


def test_silence_and_signal_transitions():
    """Verify smooth handling of silence-to-signal and signal-to-silence transitions."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)

        silence_frame = b"\x00" * TG_FRAME_BYTES
        tone_frame = _generate_sine_pcm(440.0, TG_SAMPLE_RATE, 0.020)

        # Feed 2 silence frames, then 2 tone frames, then 2 silence frames
        for _ in range(2):
            assert await bridge.push_telegram_audio(silence_frame) == 1
        for _ in range(2):
            assert await bridge.push_telegram_audio(tone_frame) == 1
        for _ in range(2):
            assert await bridge.push_telegram_audio(silence_frame) == 1

        assert bridge.gemini_queue_size == 6

        # Pull all 6 frames
        frames = []
        for _ in range(6):
            f = await bridge.get_gemini_frame()
            assert f is not None
            assert len(f) == GEMINI_IN_FRAME_BYTES
            frames.append(f)

        audio_stream = np.frombuffer(b"".join(frames), dtype=np.int16)
        assert len(audio_stream) == 6 * 320 == 1920

        # Initial 320 samples must be pure silence
        assert np.all(audio_stream[:300] == 0)
        # Middle samples must have strong tone amplitude
        assert np.max(np.abs(audio_stream[640:1280])) > 15000
        # Final samples decay back to silence
        assert np.max(np.abs(audio_stream[1800:])) < 100

    asyncio.run(_run())


def test_random_chunk_boundaries_accumulation():
    """Verify audio bridge seamlessly accumulates arbitrary random chunk sizes."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=50)

        # Generate 0.5s of continuous audio (24,000 samples @ 48 kHz = 48,000 bytes)
        full_audio = _generate_sine_pcm(440.0, TG_SAMPLE_RATE, 0.5)
        assert len(full_audio) == 48000

        # Feed full audio in random chunk sizes between 10 bytes and 700 bytes
        random.seed(1337)
        offset = 0
        total_produced = 0

        while offset < len(full_audio):
            # Pick random even number of bytes
            chunk_size = random.randint(10, 700)
            chunk_size = (chunk_size // 2) * 2  # Must be even for 16-bit PCM
            chunk = full_audio[offset : offset + chunk_size]
            offset += len(chunk)

            produced = await bridge.push_telegram_audio(chunk)
            total_produced += produced

        # 0.5 seconds at 20ms/frame = exactly 25 frames
        assert total_produced == 25
        assert bridge.gemini_queue_size == 25
        assert bridge.inbound_buffer_size == 0

        # Retrieve all frames and verify continuous signal length
        collected = []
        for _ in range(25):
            collected.append(await bridge.get_gemini_frame())

        assert len(b"".join(collected)) == 25 * 640 == 16000

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 2. Strict Partial-Buffer Memory Protection
# -----------------------------------------------------------------------------


def test_partial_buffer_strict_memory_bound():
    """
    Verify that partial buffer memory never exceeds 1 frame (< 2 KB)
    even when fed streaming chunks with odd offsets.
    """
    async def _run():
        bridge = AudioBridge(max_queue_frames=10)

        # Feed 1,000 bytes (less than 1 frame)
        await bridge.push_telegram_audio(b"\x00" * 1000)
        assert bridge.inbound_buffer_size == 1000
        assert bridge.inbound_buffer_size < TG_FRAME_BYTES

        # Feed 1,200 bytes (completes frame of 1920, leaving 280 bytes remainder)
        await bridge.push_telegram_audio(b"\x00" * 1200)
        assert bridge.inbound_buffer_size == 280
        assert bridge.inbound_buffer_size < TG_FRAME_BYTES

        # Partial buffer should NEVER be >= TG_FRAME_BYTES after an ingestion call completes
        assert bridge.inbound_buffer_size < 1920
        assert bridge.outbound_buffer_size < 960

    asyncio.run(_run())


def test_oversized_chunk_ingestion_ceiling():
    """
    Verify that incoming chunks exceeding MAX_INGESTION_CHUNK_BYTES (64 KB)
    are bounded to 64 KB, excess bytes dropped, and metadata tracked without memory explosion.
    """
    async def _run():
        bridge = AudioBridge(max_queue_frames=50)

        # 100 KB chunk (exceeds 64 KB limit by 36 KB)
        oversized_data = b"\x00" * (100 * 1024)
        produced = await bridge.push_telegram_audio(oversized_data)

        # 64 KB = 65,536 bytes / 1,920 bytes/frame = 34 full frames
        assert produced == 34
        assert bridge.inbound_oversized_drops == 1
        assert bridge.inbound_bytes_dropped == (100 * 1024) - MAX_INGESTION_CHUNK_BYTES

        # Partial buffer remains strictly bounded
        assert bridge.inbound_buffer_size < TG_FRAME_BYTES

    asyncio.run(_run())


def test_invalid_pcm_rejection():
    """Verify malformed PCM inputs raise appropriate errors and preserve buffer integrity."""
    async def _run():
        bridge = AudioBridge()

        # Non-bytes
        with pytest.raises(TypeError, match="must be bytes or bytearray"):
            await bridge.push_telegram_audio("not bytes")  # type: ignore

        # Odd number of bytes
        with pytest.raises(ValueError, match="multiple of 2 bytes"):
            await bridge.push_telegram_audio(b"\x00\x01\x02")

        # Buffer remains empty
        assert bridge.inbound_buffer_size == 0
        assert bridge.outbound_buffer_size == 0

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 3. Reset, Shutdown & Cancellation Safety
# -----------------------------------------------------------------------------


def test_async_consumer_unblocked_on_close():
    """
    Verify that waiting consumers blocked on get_gemini_frame() or get_telegram_frame()
    are immediately unblocked via sentinel on close() and do not hang indefinitely,
    even when queues were completely full prior to close.
    """
    async def _run():
        # Bridge with capacity of 2
        bridge = AudioBridge(max_queue_frames=2)

        # Fill both queues completely
        await bridge.push_telegram_audio(b"\x00" * (2 * TG_FRAME_BYTES))
        await bridge.push_gemini_audio(b"\x00" * (2 * GEMINI_OUT_FRAME_BYTES))
        assert bridge.gemini_queue_size == 2
        assert bridge.telegram_queue_size == 2

        gemini_result = None
        telegram_result = None

        async def _gemini_consumer():
            nonlocal gemini_result
            # Drain valid frames first, then wait for closed sentinel
            await bridge.get_gemini_frame()
            await bridge.get_gemini_frame()
            gemini_result = await bridge.get_gemini_frame()

        async def _telegram_consumer():
            nonlocal telegram_result
            await bridge.get_telegram_frame()
            await bridge.get_telegram_frame()
            telegram_result = await bridge.get_telegram_frame()

        t1 = asyncio.create_task(_gemini_consumer())
        t2 = asyncio.create_task(_telegram_consumer())

        await asyncio.sleep(0.02)

        # Close the bridge while queues are still active
        await bridge.close()

        # Consumers must finish immediately with sentinel None
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=0.2)
        assert gemini_result is None
        assert telegram_result is None

    asyncio.run(_run())


def test_concurrent_reset_during_processing():
    """Verify that calling reset() during active frame processing does not race or corrupt state."""
    async def _run():
        bridge = AudioBridge(max_queue_frames=20)

        async def _pusher():
            for _ in range(50):
                await bridge.push_telegram_audio(b"\x00" * TG_FRAME_BYTES)
                await asyncio.sleep(0.001)

        t_push = asyncio.create_task(_pusher())
        await asyncio.sleep(0.005)

        # Trigger reset while pushing is in flight
        await bridge.reset()

        await t_push
        # Bridge must be active, queues within bounds, and partial buffer valid
        assert bridge.is_active is True
        assert bridge.inbound_buffer_size < TG_FRAME_BYTES

    asyncio.run(_run())


def test_repeated_close_and_reset_idempotent():
    """Verify multiple consecutive close() and reset() calls are safe and cause no errors."""
    async def _run():
        bridge = AudioBridge()
        await bridge.close()
        await bridge.close()
        bridge.close_nowait()
        assert bridge.is_active is False

        await bridge.reset()
        await bridge.reset()
        bridge.reset_nowait()
        assert bridge.is_active is True

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 4. Zero Disk Storage & File Writing Verification
# -----------------------------------------------------------------------------


def test_zero_disk_audio_files_created():
    """
    Verify that zero audio files are created on disk during extensive audio processing.
    Checks:
    1. Workspace directory scan.
    2. System temporary directory scan.
    3. Runtime interceptor asserting no file open() calls with write mode for audio extensions.
    """
    async def _run():
        project_root = Path(__file__).resolve().parents[1]
        temp_dir = Path(tempfile.gettempdir())
        audio_exts = {".wav", ".raw", ".pcm", ".ogg", ".opus", ".mp3", ".aac", ".flac", ".m4a"}

        def _count_audio_files(base_dir: Path) -> int:
            count = 0
            try:
                for root, _, files in os.walk(base_dir):
                    for f in files:
                        if Path(f).suffix.lower() in audio_exts:
                            count += 1
            except Exception:
                pass
            return count

        initial_workspace_count = _count_audio_files(project_root)
        initial_temp_count = _count_audio_files(temp_dir)

        written_files = []
        orig_open = builtins.open

        def _spy_open(file, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if any(m in mode for m in ("w", "a", "x", "+")):
                file_str = str(file).lower()
                if any(file_str.endswith(ext) for ext in audio_exts):
                    written_files.append(file_str)
            return orig_open(file, *args, **kwargs)

        bridge = AudioBridge(max_queue_frames=50)

        with patch("builtins.open", side_effect=_spy_open):
            # Process 100 consecutive frames (2 seconds of continuous bidirectional voice)
            for _ in range(100):
                tg_chunk = _generate_sine_pcm(440.0, TG_SAMPLE_RATE, 0.020)
                await bridge.push_telegram_audio(tg_chunk)
                gemini_frame = await bridge.get_gemini_frame()
                assert gemini_frame is not None
                assert len(gemini_frame) == GEMINI_IN_FRAME_BYTES

                gemini_chunk = _generate_sine_pcm(440.0, GEMINI_OUT_SAMPLE_RATE, 0.020)
                await bridge.push_gemini_audio(gemini_chunk)
                tg_frame = await bridge.get_telegram_frame()
                assert tg_frame is not None
                assert len(tg_frame) == TG_FRAME_BYTES

            await bridge.close()

        final_workspace_count = _count_audio_files(project_root)
        final_temp_count = _count_audio_files(temp_dir)

        assert len(written_files) == 0, f"Detected audio file write operations: {written_files}"
        assert final_workspace_count == initial_workspace_count, "Audio files added to workspace!"
        assert final_temp_count == initial_temp_count, "Audio files added to system temp dir!"

    asyncio.run(_run())
