#!/usr/bin/env python3
"""
tools/replay_language_test.py - Deterministic Replay Language & Echo Ducking Test (Phase B4).

Replays extracted owner speech from Recording.m4a (t=5.16-6.38s) across 5 test variants (N=10 runs each):
  V0: Pre-B2 prompt, no ducking (clean input)
  V1: Pre-B2 prompt + ducking x0.25 (-12 dB, reproducing old AES ducking bug)
  V2: B2 language-policy prompt (sinhala_first), no ducking (clean input)
  V3: B2 language-policy prompt, 24 kbps Opus round-trip
  V4: B2 language-policy prompt + ducking x0.25 (-12 dB)

Evaluates:
  - Response language distribution (% Sinhala/Singlish, % English, % Hindi, % Other)
  - Section 3 Decision Gate:
      If V2 >= 90% Sinhala/English on Sinhala input -> Stay on Gemini Live native.
      If V2 < 80% -> Recommend hybrid path.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from google import genai
from google.genai import types

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.telegram_voice.gemini_session import _get_gemini_api_key

PROMPT_PRE_B2 = (
    "You are F.R.I.D.A.Y., a highly capable, articulate, and friendly artificial intelligence assistant.\n\n"
    "CLIENT MODALITY: TELEGRAM_VOICE_CALL (Audio-only 1-on-1 private VoIP call).\n"
    "The caller is verified as the MASTER owner (Sir). Address him respectfully as Sir.\n"
    "CRITICAL MANDATORY RULES FOR TELEGRAM VOICE CALLS:\n"
    "1. MULTILINGUAL FLUENCY & LANGUAGE IDENTIFICATION:\n"
    "   - You are fully fluent in Sinhala (සිංහල), Singlish (Sinhala written or spoken using Latin/English letters or phonetic words), and English.\n"
    "   - Automatically detect the caller's language and respond naturally in that same language:\n"
    "     * If the caller speaks Sinhala: Understand completely and respond in natural, polite colloquial spoken Sinhala (කතා කරන බස).\n"
    "     * If the caller speaks Singlish: Understand effortlessly and respond naturally in Singlish or colloquial Sinhala.\n"
    "     * If the caller speaks English: Respond in clear, crisp, articulate English.\n"
    "   - ABSOLUTE PROHIBITION: NEVER say 'I only understand English', 'I can only speak English', or ask the caller to speak in English.\n"
    "2. SPEAKING PACE & STYLE:\n"
    "   - Speak in a calm, measured, relaxed, and natural conversational pace.\n"
    "3. CONVERSATIONAL BREVITY IN PHONE CALLS:\n"
    "   - Keep voice responses concise, focused, and easy to understand by ear (1 to 2 sentences).\n"
)

PROMPT_B2 = (
    "You are F.R.I.D.A.Y., a highly capable, articulate, and friendly artificial intelligence assistant.\n\n"
    "CLIENT MODALITY: TELEGRAM_VOICE_CALL (Audio-only 1-on-1 private VoIP call).\n"
    "The caller is verified as the MASTER owner (Sir). Address him respectfully as Sir.\n"
    "CRITICAL MANDATORY RULES FOR TELEGRAM VOICE CALLS:\n"
    "1. MULTILINGUAL FLUENCY & LANGUAGE IDENTIFICATION:\n"
    "   - STRICT LANGUAGE ENFORCEMENT (SINHALA-FIRST):\n"
    "     * Callers primarily speak Sinhala (සිංහල), Singlish, or English.\n"
    "     * ABSOLUTE PROHIBITION: You must NEVER reply in Hindi, Urdu, or any unrequested language. Do NOT drift or default to Hindi.\n"
    "     * Always reply in the language of the caller's last full sentence (Sinhala, Singlish, or English).\n"
    "     * If caller audio is brief, noisy, cut off, or language is uncertain: DO NOT GUESS in Hindi or another language. Ask ONE short clarification: 'ඔයා කියපු එක පැහැදිලි නෑ, ආයෙත් කියන්න පුළුවන්ද? / Sorry, could you repeat that?'\n"
    "   - You are fully fluent in Sinhala (සිංහල), Singlish, and English.\n"
    "   - Automatically detect caller language and respond naturally in that same language:\n"
    "     * Sinhala -> natural, polite colloquial spoken Sinhala.\n"
    "     * Singlish -> Singlish or colloquial Sinhala.\n"
    "     * English -> clear, crisp English.\n"
    "   - ABSOLUTE PROHIBITION: NEVER say 'I only understand English'.\n"
    "2. SPEAKING PACE & STYLE:\n"
    "   - Speak in a calm, measured, relaxed, and natural conversational pace.\n"
    "3. CONVERSATIONAL BREVITY IN PHONE CALLS:\n"
    "   - Keep voice responses concise, focused, and easy to understand by ear (1 to 2 sentences).\n"
)


def prepare_audio_variants(output_dir: Path) -> dict[str, Path]:
    """Prepare audio variant files for replay."""
    output_dir.mkdir(parents=True, exist_ok=True)
    base_wav = output_dir / "owner_utterance_16k.wav"

    if not base_wav.exists():
        src_recording = Path(r"c:\Users\User\Documents\Sound Recordings\Recording.m4a")
        if not src_recording.exists():
            raise FileNotFoundError(f"Recording file not found: {src_recording}")
        cmd = [
            "ffmpeg", "-y", "-ss", "00:00:05.160", "-to", "00:00:06.380",
            "-i", str(src_recording), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
            str(base_wav),
        ]
        subprocess.run(cmd, check=True, capture_output=True)

    samples, sr = sf.read(str(base_wav))

    # Variant 0 & 2: Clean audio
    v0_path = output_dir / "replay_clean_16k.wav"
    sf.write(str(v0_path), samples, sr)

    # Variant 1 & 4: Ducked by 0.25 (-12 dB, reproducing AES bug)
    v1_path = output_dir / "replay_ducked_16k.wav"
    ducked_samples = samples * 0.25
    sf.write(str(v1_path), ducked_samples, sr)

    # Variant 3: 24 kbps Opus round-trip
    v3_opus = output_dir / "replay_opus24k.ogg"
    v3_wav = output_dir / "replay_opus24k_16k.wav"
    cmd_enc = [
        "ffmpeg", "-y", "-i", str(base_wav),
        "-c:a", "libopus", "-b:a", "24k", "-application", "voip",
        str(v3_opus),
    ]
    subprocess.run(cmd_enc, check=True, capture_output=True)
    cmd_dec = [
        "ffmpeg", "-y", "-i", str(v3_opus),
        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
        str(v3_wav),
    ]
    subprocess.run(cmd_dec, check=True, capture_output=True)

    return {
        "clean": v0_path,
        "ducked": v1_path,
        "opus": v3_wav,
    }


def classify_text_language(client: genai.Client, text: str) -> str:
    """Classify transcribed text using regex script detection and LLM validation."""
    if not text or not text.strip():
        return "OTHER"

    # 1. Regex script checks
    has_devanagari = bool(re.search(r"[\u0900-\u097F]", text))
    has_sinhala = bool(re.search(r"[\u0D80-\u0DFF]", text))

    if has_devanagari and not has_sinhala:
        return "HINDI"
    if has_sinhala and not has_devanagari:
        return "SINHALA"

    # 2. Fast LLM classifier for Latin / English / Singlish / Mixed
    try:
        resp = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=[
                f"Classify the language of this spoken phrase into one of: SINHALA, SINGLISH, ENGLISH, HINDI, OTHER.\nText: '{text}'\nReply with ONLY the single classification word."
            ],
        )
        cls = resp.text.strip().upper()
        if "SINHALA" in cls or "SINGLISH" in cls:
            return "SINHALA"
        if "HINDI" in cls:
            return "HINDI"
        if "ENGLISH" in cls:
            return "ENGLISH"
        return "OTHER"
    except Exception:
        # Fallback heuristic
        if has_devanagari:
            return "HINDI"
        if has_sinhala:
            return "SINHALA"
        return "ENGLISH"


async def run_single_replay(
    client: genai.Client,
    model: str,
    prompt: str,
    wav_path: Path,
) -> dict[str, Any]:
    """Execute a single deterministic replay against Gemini Live."""
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Aoede")
            )
        ),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        input_audio_transcription=types.AudioTranscriptionConfig(
            language_codes=["si-LK", "en-US"],
        ),
        system_instruction=prompt,
    )

    wav_bytes = wav_path.read_bytes()
    audio_chunks: list[bytes] = []
    t0 = time.monotonic()

    async def _do_session() -> None:
        async with client.aio.live.connect(model=model, config=config) as session:
            part = types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav")
            content = types.Content(role="user", parts=[part])
            await session.send_client_content(turns=[content], turn_complete=True)

            async for msg in session.receive():
                sc = getattr(msg, "server_content", None)
                if sc and sc.model_turn:
                    for p in sc.model_turn.parts:
                        if p.inline_data and p.inline_data.data:
                            audio_chunks.append(p.inline_data.data)
                if sc and sc.turn_complete:
                    break

    try:
        await asyncio.wait_for(_do_session(), timeout=10.0)
    except asyncio.TimeoutError:
        if not audio_chunks:
            raise TimeoutError("Gemini Live response timed out after 10s with 0 audio chunks received.")

    elapsed = time.monotonic() - t0
    raw_audio = b"".join(audio_chunks)
    audio_sec = len(raw_audio) / 48000.0  # 24k 16-bit mono

    # Transcribe the generated audio
    transcription = ""
    lang_class = "OTHER"
    if raw_audio:
        temp_wav = wav_path.parent / f"temp_reply_{time.time_ns()}.wav"
        try:
            samples = np.frombuffer(raw_audio, dtype=np.int16)
            sf.write(str(temp_wav), samples, 24000)
            trans_resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=[
                    types.Part.from_bytes(data=temp_wav.read_bytes(), mime_type="audio/wav"),
                    "Transcribe this audio verbatim in original script.",
                ],
            )
            transcription = trans_resp.text.strip()
            lang_class = classify_text_language(client, transcription)
        except Exception as exc:
            transcription = f"[Transcription Error: {exc}]"
        finally:
            if temp_wav.exists():
                try:
                    temp_wav.unlink()
                except Exception:
                    pass

    return {
        "elapsed_s": round(elapsed, 2),
        "audio_seconds": round(audio_sec, 2),
        "audio_bytes": len(raw_audio),
        "transcription": transcription,
        "language": lang_class,
    }


async def run_matrix(n_runs: int = 10, delay_sec: float = 1.0) -> dict[str, Any]:
    api_key = _get_gemini_api_key()
    if not api_key:
        raise RuntimeError("Gemini API key is not configured.")

    client = genai.Client(api_key=api_key)
    output_dir = _PROJECT_ROOT / "debug_audio"
    audio_paths = prepare_audio_variants(output_dir)

    variants = [
        {"id": "V0", "name": "V0: Pre-B2 prompt, clean input", "prompt": PROMPT_PRE_B2, "wav": audio_paths["clean"]},
        {"id": "V1", "name": "V1: Pre-B2 prompt, ducked x0.25 (old AES)", "prompt": PROMPT_PRE_B2, "wav": audio_paths["ducked"]},
        {"id": "V2", "name": "V2: B2 prompt (sinhala_first), clean input", "prompt": PROMPT_B2, "wav": audio_paths["clean"]},
        {"id": "V3", "name": "V3: B2 prompt, 24k Opus roundtrip", "prompt": PROMPT_B2, "wav": audio_paths["opus"]},
        {"id": "V4", "name": "V4: B2 prompt, ducked x0.25 (-12 dB)", "prompt": PROMPT_B2, "wav": audio_paths["ducked"]},
    ]

    all_results: dict[str, list[dict[str, Any]]] = {}

    print("=" * 80)
    print(f"STARTING DETERMINISTIC REPLAY TEST (N = {n_runs} runs per variant)")
    print("=" * 80)

    for var in variants:
        var_id = var["id"]
        var_name = var["name"]
        print(f"\n--- Running Variant: {var_name} ---")
        var_runs: list[dict[str, Any]] = []

        for i in range(1, n_runs + 1):
            max_retries = 3
            res = None
            for attempt in range(max_retries):
                try:
                    res = await run_single_replay(
                        client=client,
                        model="gemini-3.8-live",
                        prompt=var["prompt"],
                        wav_path=var["wav"],
                    )
                    break
                except Exception as exc:
                    print(f"  [Run {i}/{n_runs}] Attempt {attempt + 1} error: {exc}. Retrying in 2s...")
                    await asyncio.sleep(2.0)

            if res is None:
                res = {
                    "elapsed_s": 0.0,
                    "audio_seconds": 0.0,
                    "audio_bytes": 0,
                    "transcription": "[Failed after retries]",
                    "language": "OTHER",
                }

            var_runs.append(res)
            print(f"  Run {i:02d}/{n_runs:02d}: Lang={res['language']:<8} Audio={res['audio_seconds']}s Text='{res['transcription'][:60]}'")
            await asyncio.sleep(delay_sec)

        all_results[var_id] = var_runs

    # Summary Analysis
    summary_table = []
    print("\n" + "=" * 80)
    print("FINAL SUMMARY MATRIX: DETERMINISTIC REPLAY TEST")
    print("=" * 80)
    print(f"{'Variant':<42} | {'Sinhala %':<10} | {'English %':<10} | {'Hindi %':<10} | {'Other %':<10}")
    print("-" * 80)

    gate_v2_pass = False

    for var in variants:
        vid = var["id"]
        runs = all_results[vid]
        total = len(runs)
        n_sinhala = sum(1 for r in runs if r["language"] == "SINHALA")
        n_english = sum(1 for r in runs if r["language"] == "ENGLISH")
        n_hindi = sum(1 for r in runs if r["language"] == "HINDI")
        n_other = sum(1 for r in runs if r["language"] == "OTHER")

        pct_si = (n_sinhala / total) * 100.0 if total else 0.0
        pct_en = (n_english / total) * 100.0 if total else 0.0
        pct_hi = (n_hindi / total) * 100.0 if total else 0.0
        pct_ot = (n_other / total) * 100.0 if total else 0.0

        if vid == "V2":
            gate_v2_pass = (pct_si + pct_en) >= 90.0

        print(f"{var['name']:<42} | {pct_si:>8.1f}% | {pct_en:>8.1f}% | {pct_hi:>8.1f}% | {pct_ot:>8.1f}%")
        summary_table.append({
            "variant": var["name"],
            "id": vid,
            "total_runs": total,
            "sinhala_pct": round(pct_si, 1),
            "english_pct": round(pct_en, 1),
            "hindi_pct": round(pct_hi, 1),
            "other_pct": round(pct_ot, 1),
            "sinhala_or_english_pct": round(pct_si + pct_en, 1),
        })

    print("-" * 80)
    print("DECISION GATE EVALUATION (Section 3):")
    v2_stats = next(s for s in summary_table if s["id"] == "V2")
    v2_score = v2_stats["sinhala_or_english_pct"]
    print(f"V2 (B2 Sinhala-First Policy) Score: {v2_score:.1f}% Sinhala/English")
    if v2_score >= 90.0:
        print("[PASS] Score >= 90.0% -> STAY ON GEMINI LIVE NATIVE.")
    elif v2_score >= 80.0:
        print("[MARGINAL] Score between 80.0% and 90.0% -> Retain Gemini Live native with conditioning.")
    else:
        print("[FAIL] Score < 80.0% -> RECOMMEND HYBRID SINHALA PATH.")
    print("=" * 80)

    # Save artifact
    out_file = output_dir / "replay_language_results.json"
    artifact_payload = {
        "timestamp": time.time(),
        "summary": summary_table,
        "runs": all_results,
        "gate_pass": gate_v2_pass,
    }
    out_file.write_text(json.dumps(artifact_payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved raw results artifact to: {out_file}")

    return artifact_payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Deterministic replay test for Gemini Live voice language.")
    parser.add_argument("--runs", type=int, default=10, help="Number of runs per variant (default: 10)")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay between runs in seconds (default: 1.0)")
    args = parser.parse_args()

    asyncio.run(run_matrix(n_runs=args.runs, delay_sec=args.delay))


if __name__ == "__main__":
    main()
