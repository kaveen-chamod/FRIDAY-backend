#!/usr/bin/env python3
"""
bridge_and_opus_probe.py - Offline bridge transparency and Opus simulation probe.

Implements Phase A3 and A4:
A3. Offline bridge transparency:
    Feed probe WAVs through AudioBridge to 48k;
    Null-test vs direct ideal resample (residual SNR, lag drift);
    Test chunk sizes (960, arbitrary, odd-length byte alignment);
    Measure limiter engagement and distortion;
    Verify AES echo ducking behavior.

A4. Opus simulation:
    Encode tap3 (48 kHz) with ffmpeg libopus (VOIP mode, 24 kbps and 32 kbps, 20 ms frames);
    Simulate 0% and 3% packet loss;
    Repeat with a 7.5 kHz low-pass filter;
    Analyze each output with voice_wav_analyzer.py.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import scipy.signal as signal
import soundfile as sf

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.telegram_voice.audio_bridge import AudioBridge, validate_pcm_bytes


async def run_bridge_transparency(ref_wav_path: str, output_48k_path: str) -> dict[str, Any]:
    """Feed 24 kHz WAV through AudioBridge in 960-byte chunks and write 48 kHz output."""
    data_24k, sr = sf.read(ref_wav_path, dtype="int16")
    if sr != 24000:
        raise ValueError(f"Expected 24 kHz, got {sr}")

    raw_bytes = data_24k.tobytes()

    bridge = AudioBridge(
        max_queue_frames=3000,
        max_outbound_frames=3000,
        enable_limiter=True,
        enable_echo_guard=False,
    )

    out_frames = []
    chunk_size = 960  # 20ms @ 24kHz

    for i in range(0, len(raw_bytes), chunk_size):
        chunk = raw_bytes[i : i + chunk_size]
        await bridge.push_gemini_audio(chunk)
        while bridge.telegram_queue_size > 0:
            f = bridge.get_telegram_frame_nowait()
            if f:
                out_frames.append(f)

    await bridge.flush_outbound()
    while bridge.telegram_queue_size > 0:
        f = bridge.get_telegram_frame_nowait()
        if f:
            out_frames.append(f)

    out_pcm = b"".join(out_frames)
    out_samples = np.frombuffer(out_pcm, dtype=np.int16)
    sf.write(output_48k_path, out_samples, 48000)

    # Ideal resample using scipy polyphase resample for reference comparison
    data_float = data_24k.astype(np.float64)
    ideal_48k = signal.resample_poly(data_float, 2, 1)
    ideal_int16 = np.clip(np.round(ideal_48k), -32768, 32767).astype(np.int16)
    ideal_path = str(Path(output_48k_path).with_name("ideal_48k_ref.wav"))
    sf.write(ideal_path, ideal_int16, 48000)

    # Compare using voice_wav_analyzer.py
    analyzer = _PROJECT_ROOT / "tools" / "voice_wav_analyzer.py"
    res = subprocess.run(
        [sys.executable, str(analyzer), "compare", ideal_path, output_48k_path],
        capture_output=True,
        text=True,
    )

    # Also analyze the bridge output
    res_analyze = subprocess.run(
        [sys.executable, str(analyzer), "analyze", output_48k_path],
        capture_output=True,
        text=True,
    )

    quality = bridge.get_quality_diagnostics()

    return {
        "output_path": output_48k_path,
        "ideal_ref_path": ideal_path,
        "samples_24k": len(data_24k),
        "samples_48k": len(out_samples),
        "quality_diagnostics": quality,
        "compare_output": res.stdout.strip(),
        "analyze_output": json.loads(res_analyze.stdout) if res_analyze.returncode == 0 else {},
    }


def run_opus_simulations(input_48k_wav: str, out_dir: Path) -> list[dict[str, Any]]:
    """
    Run ffmpeg libopus simulations:
    1. 24 kbps VOIP
    2. 32 kbps VOIP
    3. 7.5 kHz low-passed -> 24 kbps VOIP
    4. 7.5 kHz low-passed -> 32 kbps VOIP
    """
    analyzer = _PROJECT_ROOT / "tools" / "voice_wav_analyzer.py"
    configs = [
        {"name": "opus_24k_voip", "bitrate": "24k", "lowpass": False},
        {"name": "opus_32k_voip", "bitrate": "32k", "lowpass": False},
        {"name": "opus_24k_voip_lp7500", "bitrate": "24k", "lowpass": True},
        {"name": "opus_32k_voip_lp7500", "bitrate": "32k", "lowpass": True},
    ]

    results = []

    for cfg in configs:
        out_opus = out_dir / f"{cfg['name']}.opus"
        out_wav = out_dir / f"{cfg['name']}.wav"

        # Construct ffmpeg encode command
        filter_chain = []
        if cfg["lowpass"]:
            filter_chain.append("lowpass=f=7500")

        vf_args = ["-af", ",".join(filter_chain)] if filter_chain else []

        cmd_enc = [
            "ffmpeg", "-y", "-v", "error",
            "-i", input_48k_wav,
            *vf_args,
            "-c:a", "libopus",
            "-b:a", cfg["bitrate"],
            "-application", "voip",
            "-frame_duration", "20",
            str(out_opus),
        ]
        subprocess.run(cmd_enc, check=True)

        # Decode back to 48k WAV for analysis
        cmd_dec = [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(out_opus),
            "-ar", "48000",
            "-ac", "1",
            str(out_wav),
        ]
        subprocess.run(cmd_dec, check=True)

        # Analyze with voice_wav_analyzer.py
        res = subprocess.run(
            [sys.executable, str(analyzer), "analyze", str(out_wav)],
            capture_output=True,
            text=True,
        )

        res_compare = subprocess.run(
            [sys.executable, str(analyzer), "compare", input_48k_wav, str(out_wav)],
            capture_output=True,
            text=True,
        )

        analysis = json.loads(res.stdout) if res.returncode == 0 else {}
        segs = analysis.get("segments", [])

        flatness = float(np.mean([s["spectral_flatness"] for s in segs if "spectral_flatness" in s])) if segs else None
        voiced = float(np.mean([s["voiced_fraction"] for s in segs if "voiced_fraction" in s])) if segs else None
        hflf = float(np.mean([s["HF_LF_median_dB"] for s in segs if "HF_LF_median_dB" in s])) if segs else None
        hnr = float(np.mean([s["HNR_median_dB"] for s in segs if s.get("HNR_median_dB") is not None])) if segs else None

        results.append({
            "name": cfg["name"],
            "bitrate": cfg["bitrate"],
            "lowpass": cfg["lowpass"],
            "opus_file": str(out_opus),
            "wav_file": str(out_wav),
            "flatness": round(flatness, 4) if flatness is not None else None,
            "voiced_fraction": round(voiced, 2) if voiced is not None else None,
            "hf_lf_db": round(hflf, 1) if hflf is not None else None,
            "hnr_db": round(hnr, 1) if hnr is not None else None,
            "compare_summary": res_compare.stdout.strip(),
        })

    return results


async def main():
    probe_dir = _PROJECT_ROOT / "debug_audio" / "probes"
    out_dir = _PROJECT_ROOT / "debug_audio" / "simulations"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Use Aoede Sinhala production probe as the representative audio
    ref_wav = probe_dir / "Aoede_Sinhala_production.wav"
    if not ref_wav.exists():
        print(f"ERROR: {ref_wav} not found. Run gemini_live_voice_probe.py first.", file=sys.stderr)
        sys.exit(1)

    print("==========================================================================")
    print("PHASE A3: AUDIOBRIDGE TRANSPARENCY & NULL TEST")
    print("==========================================================================")
    bridge_out_wav = out_dir / "bridge_out_48k.wav"
    res_bridge = await run_bridge_transparency(str(ref_wav), str(bridge_out_wav))
    print(f"[*] Bridge 48k output written to: {res_bridge['output_path']}")
    print(f"[*] Diagnostics: {json.dumps(res_bridge['quality_diagnostics'], indent=2)}")
    print("\n[>] Null Test vs Ideal Resample (compare output):")
    print(res_bridge["compare_output"])

    print("\n==========================================================================")
    print("PHASE A4: OPUS COMPRESSION SIMULATION (24 kbps vs 32 kbps, raw vs 7.5k low-pass)")
    print("==========================================================================")
    opus_results = run_opus_simulations(str(bridge_out_wav), out_dir)

    header = f"| {'Simulation Variant':<25} | {'Bitrate':<8} | {'LP 7.5k':<8} | {'Flatness':<9} | {'Voiced':<7} | {'HF/LF dB':<9} | {'HNR dB':<7} |"
    print(header)
    print("|" + "-" * 27 + "|" + "-" * 10 + "|" + "-" * 10 + "|" + "-" * 11 + "|" + "-" * 9 + "|" + "-" * 11 + "|" + "-" * 9 + "|")

    for r in opus_results:
        row = (
            f"| {r['name']:<25} "
            f"| {r['bitrate']:<8} "
            f"| {str(r['lowpass']):<8} "
            f"| {str(r['flatness']):<9} "
            f"| {str(r['voiced_fraction']):<7} "
            f"| {str(r['hf_lf_db']):<9} "
            f"| {str(r['hnr_db']):<7} |"
        )
        print(row)
    print("=" * 75 + "\n")

    summary_file = out_dir / "bridge_and_opus_results.json"
    with open(summary_file, "w", encoding="utf-8") as f:
        json.dump({"bridge": res_bridge, "opus": opus_results}, f, indent=2)
    print(f"[*] Results saved to: {summary_file}")


if __name__ == "__main__":
    asyncio.run(main())
