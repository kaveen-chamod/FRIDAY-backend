"""
Optional Debug WAV Audio Tap for F.R.I.D.A.Y. Telegram MTProto VoIP Calling.
Disabled by default. Enabled ONLY when FRIDAY_TG_VOICE_DEBUG_AUDIO_DIR is set.
Zero audio logging and zero disk I/O when disabled.
"""

from __future__ import annotations

import logging
import os
import wave
from pathlib import Path

_LOG = logging.getLogger("friday.telegram_voice.debug_tap")


class DebugAudioTap:
    """
    Opt-in debug WAV audio capture for troubleshooting audio clarity.
    Disabled by default. Activated only when FRIDAY_TG_VOICE_DEBUG_AUDIO_DIR is non-empty.
    Captures up to 300 seconds (5 minutes) per audio tap to prevent disk exhaustion.
    """

    def __init__(self, call_id: str, debug_dir: str | None = None) -> None:
        self.call_id = call_id
        env_dir = os.environ.get("FRIDAY_TG_VOICE_DEBUG_AUDIO_DIR", "").strip()
        self._dir_str = (debug_dir or env_dir).strip()
        self.enabled: bool = bool(self._dir_str)

        self._inbound_wav: wave.Wave_write | None = None
        self._gemini_wav: wave.Wave_write | None = None
        self._pacer_wav: wave.Wave_write | None = None

        # Max 300s ceilings (mono 16-bit)
        self._max_bytes_48k = 300 * 48000 * 2  # ~28.8 MB
        self._max_bytes_24k = 300 * 24000 * 2  # ~14.4 MB

        self._written_inbound: int = 0
        self._written_gemini: int = 0
        self._written_pacer: int = 0

        if self.enabled:
            _LOG.warning(
                "SECURITY ALERT: FRIDAY_TG_VOICE_DEBUG_AUDIO_DIR is set to '%s'. "
                "Debug audio capture is ACTIVE for call_id=%s. DO NOT USE IN PRODUCTION.",
                self._dir_str,
                self.call_id,
            )
            try:
                out_dir = Path(self._dir_str).resolve()
                out_dir.mkdir(parents=True, exist_ok=True)

                # Tap 1: Inbound 48k after HPF
                p1 = out_dir / f"inbound_48k_{call_id}.wav"
                self._inbound_wav = wave.open(str(p1), "wb")
                self._inbound_wav.setnchannels(1)
                self._inbound_wav.setsampwidth(2)
                self._inbound_wav.setframerate(48000)

                # Tap 2: Raw Gemini 24k out
                p2 = out_dir / f"gemini_24k_{call_id}.wav"
                self._gemini_wav = wave.open(str(p2), "wb")
                self._gemini_wav.setnchannels(1)
                self._gemini_wav.setsampwidth(2)
                self._gemini_wav.setframerate(24000)

                # Tap 3: Final 48k frames handed to NTgCalls
                p3 = out_dir / f"pacer_out_48k_{call_id}.wav"
                self._pacer_wav = wave.open(str(p3), "wb")
                self._pacer_wav.setnchannels(1)
                self._pacer_wav.setsampwidth(2)
                self._pacer_wav.setframerate(48000)
            except Exception as exc:
                _LOG.error("Failed to initialize debug audio tap files: %s", exc)
                self.enabled = False

    @property
    def is_active(self) -> bool:
        return self.enabled

    def write_inbound_48k(self, data: bytes) -> None:
        """Tap 1: Inbound microphone PCM audio after 65 Hz high-pass filter (48 kHz mono s16le)."""
        if not self.enabled or not self._inbound_wav:
            return
        if self._written_inbound < self._max_bytes_48k:
            to_write = data[: self._max_bytes_48k - self._written_inbound]
            self._inbound_wav.writeframes(to_write)
            self._written_inbound += len(to_write)

    def write_gemini_24k(self, data: bytes) -> None:
        """Tap 2: Raw outbound audio chunks received from Gemini Live (24 kHz mono s16le)."""
        if not self.enabled or not self._gemini_wav:
            return
        if self._written_gemini < self._max_bytes_24k:
            to_write = data[: self._max_bytes_24k - self._written_gemini]
            self._gemini_wav.writeframes(to_write)
            self._written_gemini += len(to_write)

    def write_pacer_out_48k(self, data: bytes) -> None:
        """Tap 3: Resampled and limited 48 kHz frames handed to NTgCalls send_external_frame."""
        if not self.enabled or not self._pacer_wav:
            return
        if self._written_pacer < self._max_bytes_48k:
            to_write = data[: self._max_bytes_48k - self._written_pacer]
            self._pacer_wav.writeframes(to_write)
            self._written_pacer += len(to_write)

    def close(self) -> None:
        """Close all open debug WAV files safely."""
        for f in [self._inbound_wav, self._gemini_wav, self._pacer_wav]:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
        self._inbound_wav = None
        self._gemini_wav = None
        self._pacer_wav = None
        self.enabled = False
