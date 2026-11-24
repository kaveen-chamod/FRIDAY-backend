"""
Configuration and resource limits for F.R.I.D.A.Y. Telegram MTProto Voice Calling.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_LOG = logging.getLogger("friday.telegram_voice.config")
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_CONFIG_DIR = _PROJECT_ROOT / "config"


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.environ.get(name, default))
        return max(lo, min(val, hi))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(os.environ.get(name, default))
        return max(lo, min(val, hi))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class TelegramVoiceSettings:
    api_id: int | None
    api_hash: str
    phone_number: str
    session_string: str
    session_file_path: Path
    max_call_seconds: int
    max_concurrent_calls: int
    max_calls_per_user_hour: int
    max_calls_per_day: int
    is_configured: bool
    allow_guest_calls: bool = False
    voice_name: str = "Aoede"
    debug_audio_dir: str = ""
    playout_max_buffer_s: float = 60.0
    prefill_ms: float = 400.0
    start_sensitivity: str = "LOW"
    end_sensitivity: str = "LOW"
    prefix_padding_ms: int = 150
    silence_duration_ms: int = 600
    enable_echo_guard: bool = False
    language_policy: str = "sinhala_first"
    out_lpf_hz: int = 7500
    watchdog_enabled: bool = True
    watchdog_interval_sec: float = 30.0
    watchdog_max_reconnect_attempts: int = 5
    watchdog_backoff_base_sec: float = 5.0
    watchdog_backoff_max_sec: float = 60.0


def get_telegram_voice_settings() -> TelegramVoiceSettings:
    """Load, validate, and return the Telegram Voice calling settings."""
    raw_api_id = os.environ.get("FRIDAY_TELEGRAM_USER_API_ID", "").strip()
    api_id: int | None = None
    if raw_api_id and re.fullmatch(r"[1-9]\d*", raw_api_id):
        api_id = int(raw_api_id)

    api_hash = os.environ.get("FRIDAY_TELEGRAM_USER_API_HASH", "").strip()
    phone_number = os.environ.get("FRIDAY_TELEGRAM_USER_PHONE", "").strip()
    session_string = os.environ.get("FRIDAY_TELEGRAM_USER_SESSION_STRING", "").strip()

    custom_dir = os.environ.get("FRIDAY_CONFIG_DIR", "").strip()
    config_dir = Path(custom_dir).expanduser().resolve() if custom_dir else _CONFIG_DIR.resolve()
    config_dir.mkdir(parents=True, exist_ok=True)

    session_name = os.environ.get("FRIDAY_TELEGRAM_USER_SESSION_NAME", "friday_user_voice").strip()
    session_file = config_dir / f"{session_name}.session"

    max_seconds = _env_int("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", 300, 30, 900)
    max_concurrent = _env_int("FRIDAY_TG_VOICE_MAX_CONCURRENT", 1, 1, 5)
    max_user_hour = _env_int("FRIDAY_TG_VOICE_MAX_CALLS_PER_USER_HOUR", 3, 1, 50)
    max_day = _env_int("FRIDAY_TG_VOICE_MAX_CALLS_PER_DAY", 30, 1, 500)
    raw_allow_guest = os.environ.get("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", "false").strip().lower()
    allow_guest_calls = raw_allow_guest in ("1", "true", "yes")

    raw_voice_name = os.environ.get("FRIDAY_TG_VOICE_NAME", "Aoede").strip()
    voice_name = raw_voice_name or "Aoede"

    debug_audio_dir = os.environ.get("FRIDAY_TG_VOICE_DEBUG_AUDIO_DIR", "").strip()
    playout_max_buffer_s = _env_float("FRIDAY_TG_VOICE_PLAYOUT_MAX_BUFFER_S", 60.0, 5.0, 300.0)
    prefill_ms = _env_float("FRIDAY_TG_VOICE_PREFILL_MS", 400.0, 120.0, 800.0)

    start_sensitivity = os.environ.get("FRIDAY_TG_VOICE_START_SENSITIVITY", "LOW").strip().upper()
    if start_sensitivity not in ("LOW", "HIGH"):
        start_sensitivity = "LOW"

    end_sensitivity = os.environ.get("FRIDAY_TG_VOICE_END_SENSITIVITY", "LOW").strip().upper()
    if end_sensitivity not in ("LOW", "HIGH"):
        end_sensitivity = "LOW"

    prefix_padding_ms = _env_int("FRIDAY_TG_VOICE_PREFIX_PADDING_MS", 150, 0, 1000)
    silence_duration_ms = _env_int("FRIDAY_TG_VOICE_SILENCE_DURATION_MS", 600, 100, 3000)
    raw_echo_guard = os.environ.get("FRIDAY_TG_VOICE_ENABLE_ECHO_GUARD", "false").strip().lower()
    enable_echo_guard = raw_echo_guard in ("1", "true", "yes")

    raw_lang_policy = os.environ.get("FRIDAY_TG_VOICE_LANGUAGE_POLICY", "sinhala_first").strip().lower()
    language_policy = raw_lang_policy if raw_lang_policy in ("sinhala_first", "english", "auto") else "sinhala_first"

    out_lpf_hz = _env_int("FRIDAY_TG_VOICE_OUT_LPF_HZ", 7500, 0, 24000)

    watchdog_enabled = os.environ.get("FRIDAY_TG_VOICE_WATCHDOG_ENABLED", "true").strip().lower() in ("1", "true", "yes")
    watchdog_interval = _env_float("FRIDAY_TG_VOICE_WATCHDOG_INTERVAL", 30.0, 2.0, 300.0)
    watchdog_max_attempts = _env_int("FRIDAY_TG_VOICE_WATCHDOG_MAX_ATTEMPTS", 5, 1, 20)
    watchdog_base_sec = _env_float("FRIDAY_TG_VOICE_WATCHDOG_BASE_SEC", 5.0, 0.5, 60.0)
    watchdog_max_sec = _env_float("FRIDAY_TG_VOICE_WATCHDOG_MAX_SEC", 60.0, 1.0, 300.0)

    # A voice userbot is considered configured if api_id and api_hash exist
    # AND either a session_string is supplied or credentials exist to log in.
    is_configured = bool(api_id and api_hash and (session_string or session_file.exists() or phone_number))

    return TelegramVoiceSettings(
        api_id=api_id,
        api_hash=api_hash,
        phone_number=phone_number,
        session_string=session_string,
        session_file_path=session_file,
        max_call_seconds=max_seconds,
        max_concurrent_calls=max_concurrent,
        max_calls_per_user_hour=max_user_hour,
        max_calls_per_day=max_day,
        is_configured=is_configured,
        allow_guest_calls=allow_guest_calls,
        voice_name=voice_name,
        debug_audio_dir=debug_audio_dir,
        playout_max_buffer_s=playout_max_buffer_s,
        prefill_ms=prefill_ms,
        start_sensitivity=start_sensitivity,
        end_sensitivity=end_sensitivity,
        prefix_padding_ms=prefix_padding_ms,
        silence_duration_ms=silence_duration_ms,
        enable_echo_guard=enable_echo_guard,
        language_policy=language_policy,
        out_lpf_hz=out_lpf_hz,
        watchdog_enabled=watchdog_enabled,
        watchdog_interval_sec=watchdog_interval,
        watchdog_max_reconnect_attempts=watchdog_max_attempts,
        watchdog_backoff_base_sec=watchdog_base_sec,
        watchdog_backoff_max_sec=watchdog_max_sec,
    )


class TelegramTokenRedactingFilter(logging.Filter):
    """
    Log filter that redacts Telegram bot tokens in URLs (e.g. /bot123456:ABC-DEF...).
    Prevents token leakage in httpx, httpcore, and telegram log streams.
    """
    _PATTERN = re.compile(r"/bot\d+:[A-Za-z0-9_-]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "/bot" in record.msg:
            record.msg = self._PATTERN.sub("/bot[REDACTED_TOKEN]", record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: (self._PATTERN.sub("/bot[REDACTED_TOKEN]", v) if isinstance(v, str) and "/bot" in v else v)
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    (self._PATTERN.sub("/bot[REDACTED_TOKEN]", v) if isinstance(v, str) and "/bot" in v else v)
                    for v in record.args
                )
        return True


def apply_telegram_log_redaction() -> None:
    """Set external HTTP/Telegram loggers to WARNING and install token redaction filter."""
    for logger_name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        log = logging.getLogger(logger_name)
        log.setLevel(logging.WARNING)

    token_filter = TelegramTokenRedactingFilter()
    root_log = logging.getLogger()
    if not any(isinstance(f, TelegramTokenRedactingFilter) for f in root_log.filters):
        root_log.addFilter(token_filter)
    for h in root_log.handlers:
        if not any(isinstance(f, TelegramTokenRedactingFilter) for f in h.filters):
            h.addFilter(token_filter)


# Proactively apply on module import
apply_telegram_log_redaction()
