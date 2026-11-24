#!/usr/bin/env python3
"""
gemini_live_voice_probe.py - Offline isolation probe for Gemini Live voice generation.

Tests the matrix:
  voices: {Aoede, Kore, Erinome, Iapetus, Puck, Charon}
  languages: {English, Sinhala, Singlish}
  instructions: {production, minimal}

Saves raw 24 kHz mono PCM to WAV in debug_audio/probes/ and runs voice_wav_analyzer.py.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf
from google import genai
from google.genai import types

# Add project root to sys.path
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from app.telegram_voice.gemini_session import _get_gemini_api_key

VOICES = ["Aoede", "Kore", "Erinome", "Iapetus", "Puck", "Charon"]
LANGUAGES = {
    "English": "Hello Sir. I am online and all core systems are operating within normal parameters. How may I assist you today?",
    "Sinhala": "හෙලෝ Sir, මම online ඉන්නේ. ඔක්කොම සිස්ටම්ස් සාමාන්‍ය විදියට වැඩ කරනවා. මම ඔබට අද කොහොමද උදව් කරන්න පුළුවන්?",
    "Singlish": "Hello Sir, mama online inne. Okkoma systems normal widiyata wada karanawa. Mata ada oyata kohomada udaw karanna puluwan?",
}

MINIMAL_INSTRUCTION = "You are F.R.I.D.A.Y., a highly articulate AI assistant. Answer concisely and naturally in 1 to 2 sentences."

PRODUCTION_INSTRUCTION = (
    "You are F.R.I.D.A.Y., a highly capable, articulate, and friendly artificial intelligence assistant.\n\n"
    "CLIENT MODALITY: TELEGRAM_VOICE_CALL (Audio-only 1-on-1 private VoIP call).\n"
    "The caller is verified as the MASTER owner (Sir). Address him respectfully as Sir.\n"
    "CRITICAL MANDATORY RULES FOR TELEGRAM VOICE CALLS:\n"
    "1. MULTILINGUAL FLUENCY & LANGUAGE IDENTIFICATION:\n"
    "   - You are fully fluent in Sinhala (සිංහල), Singlish (Sinhala written or spoken using Latin/English letters or phonetic words), and English.\n"
    "   - Automatically detect the caller's language and respond naturally in that same language:\n"
    "     * If the caller speaks Sinhala: Understand completely and respond in natural, polite colloquial spoken Sinhala (කතා කරන බස). NEVER use stiff book Sinhala (පොත් බස).\n"
    "     * If the caller speaks Singlish: Understand the Romanized Sinhala meaning effortlessly and respond naturally in Singlish or colloquial Sinhala matching the caller's conversational style.\n"
    "     * If the caller speaks English: Respond in clear, crisp, articulate English.\n"
    "     * If the caller speaks mixed Sinhala and English: Understand the full thought seamlessly and respond naturally using a balanced, conversational mixture.\n"
    "   - ABSOLUTE PROHIBITION: NEVER say 'I only understand English', 'I can only speak English', or ask the caller to speak in English. You understand Sinhala and Singlish fluently.\n"
    "   - Maintain the detected language across multiple turns.\n"
    "2. SPEAKING PACE & STYLE:\n"
    "   - Speak in a calm, measured, relaxed, and natural conversational pace. Do NOT speak rapidly or rush through explanations.\n"
    "   - Pronounce words clearly and distinctly in Sinhala, Singlish, and English.\n"
    "   - Use short, natural pauses between clauses and sentences so the listener can easily absorb what you say.\n"
    "3. CONVERSATIONAL BREVITY IN PHONE CALLS:\n"
    "   - Keep voice responses concise, focused, and easy to understand by ear (typically 1 to 3 natural sentences).\n"
)


async def run_single_probe(
    client: genai.Client,
    model: str,
    voice: str,
    lang_name: str,
    prompt: str,
    inst_name: str,
    system_instruction: str,
    output_dir: Path,
) -> dict[str, Any] | None:
    filename = f"{voice}_{lang_name}_{inst_name}.wav"
    out_path = output_dir / filename

    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
            )
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(
            language_codes=["si-LK", "en-US"],
        ),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=system_instruction,
    )

    t0 = time.monotonic()
    raw_audio_chunks: list[bytes] = []

    try:
        async with client.aio.live.connect(model=model, config=config) as session:
            content = types.Content(
                role="user",
                parts=[types.Part.from_text(text=prompt)],
            )
            await session.send_client_content(turns=[content], turn_complete=True)

            async for resp in session.receive():
                server_content = resp.server_content
                if server_content is not None:
                    model_turn = server_content.model_turn
                    if model_turn is not None:
                        for part in model_turn.parts:
                            if part.inline_data is not None and part.inline_data.data:
                                raw_audio_chunks.append(part.inline_data.data)
                    if server_content.turn_complete:
                        break

    except Exception as exc:
        print(f"[-] ERROR probing {voice}/{lang_name}/{inst_name}: {exc}", file=sys.stderr)
        return None

    elapsed = time.monotonic() - t0
    if not raw_audio_chunks:
        print(f"[-] No audio received for {voice}/{lang_name}/{inst_name}", file=sys.stderr)
        return None

    combined_pcm = b"".join(raw_audio_chunks)
    samples = np.frombuffer(combined_pcm, dtype=np.int16)
    sf.write(str(out_path), samples, 24000)

    # Run voice_wav_analyzer on the generated file
    analyzer_script = _PROJECT_ROOT / "tools" / "voice_wav_analyzer.py"
    res = subprocess.run(
        [sys.executable, str(analyzer_script), "analyze", str(out_path)],
        capture_output=True,
        text=True,
    )

    metrics: dict[str, Any] = {
        "voice": voice,
        "language": lang_name,
        "instruction": inst_name,
        "elapsed_s": round(elapsed, 2),
        "wav_path": str(out_path),
        "bytes": len(combined_pcm),
        "samples": len(samples),
        "duration_s": round(len(samples) / 24000.0, 2),
    }

    if res.returncode == 0:
        try:
            analysis = json.loads(res.stdout)
            segs = analysis.get("segments", [])
            if segs:
                # aggregate over segments
                flatness_vals = [s["spectral_flatness"] for s in segs if "spectral_flatness" in s]
                voiced_vals = [s["voiced_fraction"] for s in segs if "voiced_fraction" in s]
                hflf_vals = [s["HF_LF_median_dB"] for s in segs if "HF_LF_median_dB" in s]
                hnr_vals = [s["HNR_median_dB"] for s in segs if s.get("HNR_median_dB") is not None]
                cliffs = [s["bandwidth_cliff_Hz"] for s in segs if s.get("bandwidth_cliff_Hz") is not None]

                metrics["flatness"] = round(float(np.mean(flatness_vals)), 4) if flatness_vals else None
                metrics["voiced_frac"] = round(float(np.mean(voiced_vals)), 2) if voiced_vals else None
                metrics["hf_lf_db"] = round(float(np.mean(hflf_vals)), 1) if hflf_vals else None
                metrics["hnr_db"] = round(float(np.mean(hnr_vals)), 1) if hnr_vals else None
                metrics["cliff_hz"] = cliffs[0] if cliffs else None
        except Exception as exc:
            print(f"[-] Failed to parse analyzer json: {exc}", file=sys.stderr)

    return metrics


async def main():
    parser = argparse.ArgumentParser(description="Gemini Live voice isolation probe")
    parser.add_argument("--voice", choices=VOICES + ["all"], default="all")
    parser.add_argument("--language", choices=list(LANGUAGES.keys()) + ["all"], default="all")
    parser.add_argument("--instruction", choices=["production", "minimal", "all"], default="all")
    parser.add_argument("--model", default="gemini-3.8-live")
    parser.add_argument("--output-dir", default=str(_PROJECT_ROOT / "debug_audio" / "probes"))
    args = parser.parse_args()

    api_key = _get_gemini_api_key()
    if not api_key:
        print("ERROR: Gemini API key not found in environment or config/api_keys.json", file=sys.stderr)
        sys.exit(1)

    client = genai.Client(api_key=api_key)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    voices = VOICES if args.voice == "all" else [args.voice]
    languages = list(LANGUAGES.keys()) if args.language == "all" else [args.language]
    instructions = ["production", "minimal"] if args.instruction == "all" else [args.instruction]

    results = []
    print(f"[*] Starting Gemini Live Voice Isolation Probe Matrix ({len(voices)} voices x {len(languages)} langs x {len(instructions)} insts = {len(voices)*len(languages)*len(instructions)} total)")
    print(f"[*] Output directory: {out_dir}\n")

    for v in voices:
        for lang in languages:
            for inst in instructions:
                inst_text = PRODUCTION_INSTRUCTION if inst == "production" else MINIMAL_INSTRUCTION
                prompt = LANGUAGES[lang]
                print(f"[>] Probing: voice={v}, lang={lang}, inst={inst} ...", flush=True)
                m = await run_single_probe(
                    client=client,
                    model=args.model,
                    voice=v,
                    lang_name=lang,
                    prompt=prompt,
                    inst_name=inst,
                    system_instruction=inst_text,
                    output_dir=out_dir,
                )
                if m:
                    results.append(m)
                    print(f"    -> duration={m.get('duration_s')}s, flatness={m.get('flatness')}, voiced={m.get('voiced_frac')}, HF/LF={m.get('hf_lf_db')}dB, HNR={m.get('hnr_db')}dB, cliff={m.get('cliff_hz')}Hz")
                # Brief sleep between calls to avoid rate limits
                await asyncio.sleep(1.0)

    # Save summary json
    summary_file = out_dir / "probe_results.json"
    with open(summary_file, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    # Print markdown table
    print("\n" + "=" * 90)
    print("PHASE A2: GEMINI LIVE VOICE ISOLATION PROBE MATRIX")
    print("=" * 90)
    header = f"| {'Voice':<10} | {'Lang':<8} | {'Instruction':<10} | {'Dur(s)':<6} | {'Flatness':<9} | {'Voiced':<7} | {'HF/LF dB':<9} | {'HNR dB':<7} | {'Cliff Hz':<8} |"
    print(header)
    print("|" + "-" * 12 + "|" + "-" * 10 + "|" + "-" * 13 + "|" + "-" * 8 + "|" + "-" * 11 + "|" + "-" * 9 + "|" + "-" * 11 + "|" + "-" * 9 + "|" + "-" * 10 + "|")

    for r in results:
        row = (
            f"| {r.get('voice',''):<10} "
            f"| {r.get('language',''):<8} "
            f"| {r.get('instruction',''):<10} "
            f"| {r.get('duration_s',0):<6.1f} "
            f"| {str(r.get('flatness','-')):<9} "
            f"| {str(r.get('voiced_frac','-')):<7} "
            f"| {str(r.get('hf_lf_db','-')):<9} "
            f"| {str(r.get('hnr_db','-')):<7} "
            f"| {str(r.get('cliff_hz','-')):<8} |"
        )
        print(row)
    print("=" * 90 + "\n")


if __name__ == "__main__":
    asyncio.run(main())
