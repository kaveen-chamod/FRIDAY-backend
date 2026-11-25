"""
Controlled two-peer NTgCalls loopback probe (Phase D, Step 1d).
Measures how real NTgCalls 3.0.7 behaves under strictly paced 20 ms audio vs bursts
of 0.1 s, 0.3 s, 0.7 s, and 1.5 s using a real speech signal (not stationary tones).
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import time
from typing import Any

import numpy as np
import soundfile as sf
from scipy import signal


def load_real_speech_48k(duration_s: float = 2.4) -> np.ndarray:
    """Load real Gemini speech from live tap2 and resample cleanly to 48 kHz int16."""
    data_24k, sr = sf.read("debug_audio/live_test/gemini_24k_call_678379b28cf4.wav")
    start_idx = int(2.66 * sr)
    end_idx = int(5.46 * sr)
    seg = data_24k[start_idx:end_idx]
    if len(seg) == 0:
        seg = data_24k
    seg_48k = signal.resample_poly(seg, 2, 1)
    target_frames = int(duration_s / 0.020)
    target_samples = target_frames * 960
    if len(seg_48k) < target_samples:
        reps = (target_samples // len(seg_48k)) + 1
        seg_48k = np.tile(seg_48k, reps)
    seg_48k = seg_48k[:target_samples]
    pcm = np.clip(np.round(seg_48k * 32767.0), -32768, 32767).astype(np.int16)
    return pcm


async def precise_wait_until(target_perf: float) -> None:
    """Hybrid sleep + spin-wait on perf_counter to eliminate Windows 15.6 ms timer jitter."""
    while True:
        rem = target_perf - time.perf_counter()
        if rem <= 0.0:
            break
        if rem > 0.005:
            await asyncio.sleep(0.001)
        else:
            while time.perf_counter() < target_perf:
                pass
            break


def _block_spec_corr(a: np.ndarray, b: np.ndarray, sr: int = 48000) -> float:
    """Compute correlation of log-magnitude STFT spectra (phase-invariant across Opus MDCT)."""
    # 10 ms frames (480 samples) inside block
    f_a, _, Za = signal.stft(a, fs=sr, nperseg=480, noverlap=240)
    _, _, Zb = signal.stft(b, fs=sr, nperseg=480, noverlap=240)
    # Focus on speech band 100 Hz .. 7500 Hz
    band = (f_a >= 100) & (f_a <= 7500)
    ma = np.log1p(np.abs(Za[band, :]) * 1e-2).ravel()
    mb = np.log1p(np.abs(Zb[band, :]) * 1e-2).ravel()
    ma_z = ma - np.mean(ma)
    mb_z = mb - np.mean(mb)
    denom = np.linalg.norm(ma_z) * np.linalg.norm(mb_z)
    if denom < 1e-9:
        return 0.0
    return float(np.dot(ma_z, mb_z) / denom)


def evaluate_loopback_correlation(
    sent_pcm: np.ndarray,
    recv_pcm: np.ndarray,
    block_ms: int = 100,
    sr: int = 48000,
) -> dict[str, Any]:
    """
    Correlate received audio against sent audio per block.
    Measures BOTH waveform Pearson corr and phase-invariant STFT spectral corr.
    """
    if len(recv_pcm) < 960:
        return {"recv_samples": len(recv_pcm), "active_blocks": 0, "spec_arrived_pct": 0.0}

    x = sent_pcm.astype(np.float64)
    y = recv_pcm.astype(np.float64)

    # Envelope-based global alignment (insensitive to Opus phase shifts)
    hop = 480  # 10 ms
    def env10(arr):
        n = len(arr) // hop
        return np.sqrt(np.mean(arr[: n * hop].reshape(n, hop) ** 2, axis=1))

    ex = env10(x)
    ey = env10(y)
    ex_z = ex - np.mean(ex)
    ey_z = ey - np.mean(ey)
    # Coarse lock on first 1.0 s of speech envelope
    lock_hops = min(len(ex_z), 100)
    if len(ey_z) >= lock_hops:
        cc_env = signal.correlate(ey_z, ex_z[:lock_hops], mode="valid")
        lag_hops = int(np.argmax(cc_env))
        lag_samples = lag_hops * hop
    else:
        lag_samples = 0

    block_len = int((block_ms / 1000.0) * sr)
    num_blocks = len(x) // block_len

    spec_fixed_corrs = []
    spec_best_corrs = []
    wave_best_corrs = []
    block_shifts_ms = []
    active_blocks = 0

    for b in range(num_blocks):
        xs = x[b * block_len : (b + 1) * block_len]
        if np.sqrt(np.mean(xs**2)) < 250.0:
            continue
        active_blocks += 1

        center = lag_samples + b * block_len

        # 1) Fixed-lag check (+/- 20 ms jitter tolerance around initial lag)
        best_spec_fixed = -1.0
        for delta in range(-int(0.020 * sr), int(0.020 * sr) + 1, 240):
            pos = center + delta
            if 0 <= pos and pos + block_len <= len(y):
                sc = _block_spec_corr(xs, y[pos : pos + block_len], sr=sr)
                if sc > best_spec_fixed:
                    best_spec_fixed = sc
        spec_fixed_corrs.append(max(0.0, best_spec_fixed))

        # 2) Wide sliding search via envelope match first, then fine STFT + waveform check
        b_hop = (b * block_len) // hop
        bh_len = block_len // hop
        ex_b = ex[b_hop : b_hop + bh_len] - np.mean(ex[b_hop : b_hop + bh_len])
        if len(ey) >= bh_len:
            cc_b = signal.correlate(ey - np.mean(ey), ex_b, mode="valid")
            # Search top 3 candidate positions
            top_hops = np.argsort(cc_b)[-5:][::-1]
            best_sc = -1.0
            best_wc = -1.0
            best_shift_ms = 0.0
            xs_z = xs - np.mean(xs)
            xs_n = np.linalg.norm(xs_z)
            for h_idx in top_hops:
                pos0 = int(h_idx) * hop
                for d in range(-480, 481, 120):
                    p = pos0 + d
                    if 0 <= p and p + block_len <= len(y):
                        ys = y[p : p + block_len]
                        sc = _block_spec_corr(xs, ys, sr=sr)
                        ys_z = ys - np.mean(ys)
                        denom = xs_n * np.linalg.norm(ys_z)
                        wc = float(np.dot(xs_z, ys_z) / denom) if denom > 1e-9 else 0.0
                        if sc > best_sc:
                            best_sc = sc
                            best_shift_ms = ((p - center) / sr) * 1000.0
                        if wc > best_wc:
                            best_wc = wc
            spec_best_corrs.append(max(0.0, best_sc))
            wave_best_corrs.append(max(0.0, best_wc))
            block_shifts_ms.append(round(best_shift_ms, 1))
        else:
            spec_best_corrs.append(0.0)
            wave_best_corrs.append(0.0)

    sf_arr = np.array(spec_fixed_corrs) if spec_fixed_corrs else np.array([0.0])
    sb_arr = np.array(spec_best_corrs) if spec_best_corrs else np.array([0.0])
    wb_arr = np.array(wave_best_corrs) if wave_best_corrs else np.array([0.0])

    return {
        "recv_dur_s": round(len(recv_pcm) / sr, 3),
        "global_lag_ms": round((lag_samples / sr) * 1000.0, 1),
        "active_blocks": active_blocks,
        "fixed_spec_ge_0_6_pct": round(float(np.mean(sf_arr >= 0.60) * 100.0), 1),
        "fixed_spec_ge_0_7_pct": round(float(np.mean(sf_arr >= 0.70) * 100.0), 1),
        "sliding_spec_ge_0_6_pct": round(float(np.mean(sb_arr >= 0.60) * 100.0), 1),
        "sliding_spec_ge_0_7_pct": round(float(np.mean(sb_arr >= 0.70) * 100.0), 1),
        "mean_fixed_spec_corr": round(float(np.mean(sf_arr)), 3),
        "mean_sliding_spec_corr": round(float(np.mean(sb_arr)), 3),
        "mean_sliding_wave_corr": round(float(np.mean(wb_arr)), 3),
        "lag_shift_range_ms": (round(min(block_shifts_ms), 1), round(max(block_shifts_ms), 1)) if block_shifts_ms else (0.0, 0.0),
    }


async def run_one_trial(speech_pcm: np.ndarray, burst_s: float) -> dict[str, Any]:
    import ntgcalls

    loop = asyncio.get_running_loop()
    client_a = ntgcalls.NTgCalls()
    client_b = ntgcalls.NTgCalls()

    user_a = 88801
    user_b = 88802

    recv_chunks: list[bytes] = []

    def on_frames_a(uid: int, m: Any, d: Any, frames: list[Any]) -> None:
        for f in frames:
            data = getattr(f, "data", None)
            if data:
                recv_chunks.append(bytes(data))

    client_a.on_frames(on_frames_a)
    client_b.on_frames(lambda u, m, d, f: None)
    client_a.on_signaling_data(lambda uid, data: loop.call_soon_threadsafe(client_b.send_signaling_data, user_a, data))
    client_b.on_signaling_data(lambda uid, data: loop.call_soon_threadsafe(client_a.send_signaling_data, user_b, data))

    client_a.create_p2p_call(user_b)
    client_b.create_p2p_call(user_a)

    ad = ntgcalls.AudioDescription(ntgcalls.MediaSource.EXTERNAL, 48000, 1, "", True)
    md = ntgcalls.MediaDescription(microphone=ad, speaker=None, camera=None, screen=None)

    await client_a.set_stream_sources(user_b, ntgcalls.StreamMode.CAPTURE, md)
    await client_a.set_stream_sources(user_b, ntgcalls.StreamMode.PLAYBACK, md)
    await client_b.set_stream_sources(user_a, ntgcalls.StreamMode.CAPTURE, md)
    await client_b.set_stream_sources(user_a, ntgcalls.StreamMode.PLAYBACK, md)

    key = b"\x42" * 256
    client_a.skip_exchange(user_b, key, True)
    client_b.skip_exchange(user_a, key, False)

    server = ntgcalls.RTCServer(1, "127.0.0.1", "", 12345, "u", "p", False, False, False, b"\x00" * 16)
    client_a.connect_p2p(user_b, [server], ["13.0.0"], True, None)
    client_b.connect_p2p(user_a, [server], ["13.0.0"], True, None)

    await asyncio.sleep(0.5)

    # Warm-up Opus/WebRTC with 300 ms pre-roll (distinct low-level speech so ICE & Opus DTX stabilize)
    fdata = ntgcalls.FrameData()
    preroll_deadline = time.perf_counter()
    for i in range(15):
        preroll_deadline += 0.020
        await precise_wait_until(preroll_deadline)
        f_bytes = speech_pcm[(i % 10) * 960 : ((i % 10) + 1) * 960].tobytes()
        client_b.send_external_frame(user_a, ntgcalls.StreamDevice.MICROPHONE, f_bytes, fdata)

    # Brief 100 ms silence gap marker
    for _ in range(5):
        preroll_deadline += 0.020
        await precise_wait_until(preroll_deadline)
        client_b.send_external_frame(user_a, ntgcalls.StreamDevice.MICROPHONE, b"\x00" * 1920, fdata)

    recv_chunks.clear()

    total_frames = len(speech_pcm) // 960
    burst_frames = int(round(burst_s / 0.020))

    send_times: list[float] = []
    t_base = time.perf_counter()
    next_deadline = t_base

    for idx in range(total_frames):
        frame_bytes = speech_pcm[idx * 960 : (idx + 1) * 960].tobytes()
        if idx < burst_frames:
            # Fire burst frames immediately (as NTgCallsAdapter does when pacer runs ahead)
            pass
        else:
            if idx == burst_frames and burst_frames > 0:
                next_deadline = time.perf_counter() + 0.020
            else:
                next_deadline += 0.020
            await precise_wait_until(next_deadline)

        send_times.append(time.perf_counter())
        # Note: NTgCallsAdapter calls send_external_frame fire-and-forget!
        fut = client_b.send_external_frame(user_a, ntgcalls.StreamDevice.MICROPHONE, frame_bytes, fdata)
        if hasattr(fut, "add_done_callback"):
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)

    # Flush with 2.5 s of silence at strict 20 ms pacing so any queued burst frames can drain
    silence = b"\x00" * 1920
    tail_deadline = time.perf_counter()
    for _ in range(125):
        tail_deadline += 0.020
        await precise_wait_until(tail_deadline)
        fut = client_b.send_external_frame(user_a, ntgcalls.StreamDevice.MICROPHONE, silence, fdata)
        if hasattr(fut, "add_done_callback"):
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)

    await client_a.stop(user_b)
    await client_b.stop(user_a)

    recv_bytes = b"".join(recv_chunks)
    recv_pcm = np.frombuffer(recv_bytes, dtype=np.int16)

    send_dts = [(b - a) * 1000.0 for a, b in zip(send_times, send_times[1:])]
    metrics = evaluate_loopback_correlation(speech_pcm, recv_pcm, block_ms=100)
    metrics["burst_s"] = burst_s
    metrics["burst_frames"] = burst_frames
    metrics["sent_frames"] = total_frames
    metrics["send_total_s"] = round(send_times[-1] - send_times[0], 3)
    metrics["send_dt_min_ms"] = round(min(send_dts), 2) if send_dts else 0.0
    metrics["send_dt_p50_ms"] = round(float(np.percentile(send_dts, 50)), 2) if send_dts else 0.0
    metrics["send_dt_p95_ms"] = round(float(np.percentile(send_dts, 95)), 2) if send_dts else 0.0
    return metrics


async def main() -> None:
    if os.name == "nt":
        ctypes.windll.winmm.timeBeginPeriod(1)
    try:
        speech_pcm = load_real_speech_48k(duration_s=2.4)
        print(f"Loaded real speech: {len(speech_pcm)} samples ({len(speech_pcm)/48000:.2f}s, {len(speech_pcm)//960} frames)")
        for burst_s in [0.0, 0.1, 0.3, 0.7, 1.5]:
            res = await run_one_trial(speech_pcm, burst_s=burst_s)
            print(f"burst={burst_s:.1f}s -> {res}")
    finally:
        if os.name == "nt":
            ctypes.windll.winmm.timeEndPeriod(1)


if __name__ == "__main__":
    asyncio.run(main())
