from __future__ import annotations

import asyncio
import email.utils
import logging
import os
import random
import re
import ssl
import time
from enum import Enum
from typing import Any, Callable, Coroutine, TypeVar

try:
    import httpx
except ImportError:
    httpx = None

try:
    from google.genai import errors as genai_errors
except ImportError:
    genai_errors = None

try:
    from telegram import error as tg_error
except ImportError:
    tg_error = None


_LOG = logging.getLogger("friday.network_resilience")
_LOG.setLevel(logging.INFO)

T = TypeVar("T")


class NetworkFailureCategory(str, Enum):
    TELEGRAM_CONNECTION_ERROR = "telegram_connection_error"
    TELEGRAM_AUTH_ERROR = "telegram_auth_error"
    TELEGRAM_API_REJECTION = "telegram_api_rejection"
    TELEGRAM_RATE_LIMITED = "telegram_rate_limited"
    GEMINI_CONNECTION_ERROR = "gemini_connection_error"
    GEMINI_AUTH_ERROR = "gemini_auth_error"
    GEMINI_RATE_LIMITED = "gemini_rate_limited"
    GEMINI_SERVER_ERROR = "gemini_server_error"
    GEMINI_CLIENT_ERROR = "gemini_client_error"
    UNKNOWN = "unknown"


# ── SECRET REDACTION PATTERNS ────────────────────────────────────────────────
_PATTERNS = [
    # Telegram Bot Token in URLs: https://api.telegram.org/bot<TOKEN>/...
    (re.compile(r"(https?://api\.telegram\.org/bot)[^/\s?]+", re.IGNORECASE), r"\1[REDACTED_TELEGRAM_TOKEN]"),
    # Bare Telegram Bot Token: 123456789:ABCDefgh...
    (re.compile(r"\b([0-9]{5,16}:[A-Za-z0-9_-]{10,})\b"), "[REDACTED_TELEGRAM_TOKEN]"),
    # Google Gemini API Keys (AIzaSy...)
    (re.compile(r"\b(AIza[0-9A-Za-z_-]{35})\b"), "[REDACTED_GEMINI_KEY]"),
    # Query param keys: ?key=AIza... or &key=...
    (re.compile(r"([?&]key=)[^&\s]+", re.IGNORECASE), r"\1[REDACTED_API_KEY]"),
    # Authorization header / Bearer token
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{10,}", re.IGNORECASE), r"\1[REDACTED_BEARER_TOKEN]"),
    # Basic Authorization or passwords in URLs
    (re.compile(r"://([^:@\s]+):([^@\s]+)@"), r"://\1:[REDACTED_PASSWORD]@"),
]


def redact_secrets(content: Any) -> str:
    """Redact sensitive credentials, API keys, tokens, and passphrases from text,

    URLs, exceptions, or mappings before logging or storing.
    """
    if content is None:
        return ""
    text = str(content)
    if not text:
        return ""

    # Redact known static secrets from environment if set
    for env_var in (
        "FRIDAY_TELEGRAM_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "FRIDAY_GEMINI_API_KEY",
        "GEMINI_API_KEY",
        "FRIDAY_API_TOKEN",
        "FRIDAY_MASTER_PASSPHRASE",
        "FRIDAY_TELEGRAM_WEBHOOK_SECRET",
    ):
        val = (os.environ.get(env_var) or "").strip()
        if val and len(val) >= 4 and val in text:
            text = text.replace(val, f"[REDACTED_{env_var}]")

    # Apply regex patterns for dynamic/unregistered credentials
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)

    # Redact Master Passphrase via access control if available
    try:
        from app import access_control
        text = access_control.redact_passphrase_from_text(text)
    except Exception:
        pass

    return text


def parse_retry_after(header_value: str | None, default_max: float = 15.0) -> float | None:
    """Parse HTTP Retry-After header as integer seconds or HTTP date.

    Returns the delay in seconds bounded to default_max, or None if unparseable.
    """
    if not header_value:
        return None
    header_str = str(header_value).strip()
    if not header_str:
        return None

    # Try numeric seconds first
    try:
        secs = float(header_str)
        return max(0.1, min(default_max, secs))
    except ValueError:
        pass

    # Try HTTP date format
    try:
        parsed_time = email.utils.parsedate_to_datetime(header_str)
        delay = (parsed_time.timestamp() - time.time())
        return max(0.1, min(default_max, delay))
    except Exception:
        return None


def get_safe_proxy_url() -> str | None:
    """Read and validate proxy settings from environment.

    Returns sanitized proxy URL or None.
    """
    for var in ("HTTPS_PROXY", "https_proxy", "TELEGRAM_PROXY", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        val = (os.environ.get(var) or "").strip()
        if val:
            return val
    return None


def classify_network_error(exc: Exception, service: str = "Gemini") -> tuple[NetworkFailureCategory, int | None, bool]:
    """Classify an exception into a FailureCategory, HTTP status code (if available),

    and a boolean indicating whether the error is transient (safe to retry).
    """
    svc_lower = service.strip().lower()

    # 1. Telegram Service Classification
    if "telegram" in svc_lower:
        if tg_error is not None:
            if isinstance(exc, tg_error.InvalidToken):
                return NetworkFailureCategory.TELEGRAM_AUTH_ERROR, 401, False
            if isinstance(exc, tg_error.Forbidden):
                return NetworkFailureCategory.TELEGRAM_API_REJECTION, 403, False
            if isinstance(exc, tg_error.BadRequest):
                return NetworkFailureCategory.TELEGRAM_API_REJECTION, 400, False
            if isinstance(exc, tg_error.RetryAfter):
                return NetworkFailureCategory.TELEGRAM_RATE_LIMITED, 429, True
            if isinstance(exc, (tg_error.TimedOut, tg_error.NetworkError)):
                return NetworkFailureCategory.TELEGRAM_CONNECTION_ERROR, None, True

        # HTTPX errors under Telegram
        if httpx is not None and isinstance(exc, (httpx.ConnectError, httpx.TimeoutException, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
            return NetworkFailureCategory.TELEGRAM_CONNECTION_ERROR, None, True
        if isinstance(exc, (ssl.SSLError, ConnectionResetError, BrokenPipeError, ConnectionRefusedError, socket_timeout_types())):
            return NetworkFailureCategory.TELEGRAM_CONNECTION_ERROR, None, True

        return NetworkFailureCategory.UNKNOWN, None, False

    # 2. Gemini Service Classification
    # Check GenAI APIError / ClientError / ServerError
    if genai_errors is not None and isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if code in (401, 403):
            return NetworkFailureCategory.GEMINI_AUTH_ERROR, code, False
        if code == 429:
            msg = str(exc).lower()
            if any(k in msg for k in ("perday", "daily", "quota", "free tier", "freetier", "resource_exhausted")):
                return NetworkFailureCategory.GEMINI_RATE_LIMITED, 429, False
            return NetworkFailureCategory.GEMINI_RATE_LIMITED, 429, True
        if code in (408, 500, 502, 503, 504):
            return NetworkFailureCategory.GEMINI_SERVER_ERROR, code, True
        if code in (400, 404):
            return NetworkFailureCategory.GEMINI_CLIENT_ERROR, code, False
        if code is not None and 500 <= code < 600:
            return NetworkFailureCategory.GEMINI_SERVER_ERROR, code, True

    # HTTPX errors for Gemini
    if httpx is not None:
        if isinstance(exc, httpx.HTTPStatusError):
            code = exc.response.status_code
            if code in (401, 403):
                return NetworkFailureCategory.GEMINI_AUTH_ERROR, code, False
            if code == 429:
                return NetworkFailureCategory.GEMINI_RATE_LIMITED, 429, True
            if code in (408, 500, 502, 503, 504) or (500 <= code < 600):
                return NetworkFailureCategory.GEMINI_SERVER_ERROR, code, True
            if 400 <= code < 500:
                return NetworkFailureCategory.GEMINI_CLIENT_ERROR, code, False
        if isinstance(exc, (httpx.ConnectError, httpx.TimeoutException, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)):
            return NetworkFailureCategory.GEMINI_CONNECTION_ERROR, None, True

    # Low-level network / SSL socket errors
    if isinstance(exc, (ssl.SSLError, ConnectionResetError, BrokenPipeError, ConnectionRefusedError, socket_timeout_types())):
        return NetworkFailureCategory.GEMINI_CONNECTION_ERROR, None, True

    # Generic check on exception message for TLS EOF or connection reset
    msg = str(exc).lower()
    if any(sig in msg for sig in ("unexpected_eof", "connection reset", "broken pipe", "connection refused", "timeout")):
        return NetworkFailureCategory.GEMINI_CONNECTION_ERROR, None, True

    return NetworkFailureCategory.UNKNOWN, None, False


def socket_timeout_types() -> tuple[type, ...]:
    import socket
    types_list = [socket.timeout, TimeoutError]
    return tuple(types_list)


def log_network_event(
    logger: logging.Logger,
    level: int,
    *,
    service: str,
    category: NetworkFailureCategory | str,
    attempt: int,
    max_attempts: int,
    delay: float | None = None,
    status_code: int | None = None,
    duration_ms: float | None = None,
    outcome: str,
    error_msg: str | None = None,
    session: str | None = None,
) -> None:
    """Emit a structured, sanitized log record for network attempts and retries."""
    cat_str = category.value if isinstance(category, NetworkFailureCategory) else str(category)
    parts = [
        f"[NetworkResilience] service={service}",
        f"category={cat_str}",
        f"attempt={attempt}/{max_attempts}",
        f"outcome={outcome}",
    ]
    if status_code is not None:
        parts.append(f"http_status={status_code}")
    if delay is not None:
        parts.append(f"retry_delay={delay:.2f}s")
    if duration_ms is not None:
        parts.append(f"duration_ms={duration_ms:.1f}")
    if session:
        parts.append(f"session={session}")
    if error_msg:
        parts.append(f'reason="{redact_secrets(error_msg)}"')

    logger.log(level, " ".join(parts))


# ── RESILIENT GEMINI CALLERS ──────────────────────────────────────────────────

def call_gemini_with_retry(
    call_fn: Callable[[], T],
    *,
    description: str = "generate_content",
    max_attempts: int = 3,
    initial_delay: float = 1.0,
    max_delay: float = 8.0,
    backoff_factor: float = 2.0,
    jitter: float = 0.5,
    logger: logging.Logger = _LOG,
) -> T:
    """Synchronously invoke a Gemini API callable with bounded exponential

    backoff and jitter for transient network/server failures.
    Respects Retry-After headers when returned by 429/503 responses.
    Does NOT retry non-transient errors (auth, client errors).
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        t0 = time.monotonic()
        try:
            result = call_fn()
            duration_ms = (time.monotonic() - t0) * 1000.0
            log_network_event(
                logger,
                logging.DEBUG,
                service="Gemini",
                category="ok",
                attempt=attempt,
                max_attempts=max_attempts,
                duration_ms=duration_ms,
                outcome="success",
            )
            return result
        except Exception as exc:
            duration_ms = (time.monotonic() - t0) * 1000.0
            last_exc = exc
            category, status_code, is_transient = classify_network_error(exc, service="Gemini")

            # Check if this error is retryable and we have attempts remaining
            if not is_transient or attempt >= max_attempts:
                log_network_event(
                    logger,
                    logging.ERROR,
                    service="Gemini",
                    category=category,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    status_code=status_code,
                    duration_ms=duration_ms,
                    outcome="failed",
                    error_msg=str(exc),
                )
                raise

            # Determine retry delay: check Retry-After header first, else exponential backoff with jitter
            retry_after_delay: float | None = None
            response_obj = getattr(exc, "response", None)
            if response_obj and hasattr(response_obj, "headers"):
                retry_after_delay = parse_retry_after(response_obj.headers.get("retry-after"))

            if retry_after_delay is not None:
                sleep_delay = retry_after_delay + random.uniform(0.1, jitter)
            else:
                sleep_delay = min(
                    max_delay,
                    initial_delay * (backoff_factor ** (attempt - 1))
                ) + random.uniform(0.0, jitter)

            log_network_event(
                logger,
                logging.WARNING,
                service="Gemini",
                category=category,
                attempt=attempt,
                max_attempts=max_attempts,
                delay=sleep_delay,
                status_code=status_code,
                duration_ms=duration_ms,
                outcome="retrying",
                error_msg=str(exc),
            )
            time.sleep(sleep_delay)

    raise last_exc or RuntimeError("Gemini retry attempts exhausted.")


async def async_call_gemini_with_retry(
    call_fn: Callable[[], T],
    *,
    description: str = "generate_content",
    max_attempts: int = 3,
    initial_delay: float = 1.0,
    max_delay: float = 8.0,
    backoff_factor: float = 2.0,
    jitter: float = 0.5,
    logger: logging.Logger = _LOG,
) -> T:
    """Asynchronously invoke a Gemini callable with non-blocking sleeps

    on backoff. Runs call_fn via asyncio.to_thread if synchronous.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        t0 = time.monotonic()
        try:
            if asyncio.iscoroutinefunction(call_fn):
                result = await call_fn()
            else:
                result = await asyncio.to_thread(call_fn)
            duration_ms = (time.monotonic() - t0) * 1000.0
            log_network_event(
                logger,
                logging.DEBUG,
                service="Gemini",
                category="ok",
                attempt=attempt,
                max_attempts=max_attempts,
                duration_ms=duration_ms,
                outcome="success",
            )
            return result
        except Exception as exc:
            duration_ms = (time.monotonic() - t0) * 1000.0
            last_exc = exc
            category, status_code, is_transient = classify_network_error(exc, service="Gemini")

            if not is_transient or attempt >= max_attempts:
                log_network_event(
                    logger,
                    logging.ERROR,
                    service="Gemini",
                    category=category,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    status_code=status_code,
                    duration_ms=duration_ms,
                    outcome="failed",
                    error_msg=str(exc),
                )
                raise

            retry_after_delay: float | None = None
            response_obj = getattr(exc, "response", None)
            if response_obj and hasattr(response_obj, "headers"):
                retry_after_delay = parse_retry_after(response_obj.headers.get("retry-after"))

            if retry_after_delay is not None:
                sleep_delay = retry_after_delay + random.uniform(0.1, jitter)
            else:
                sleep_delay = min(
                    max_delay,
                    initial_delay * (backoff_factor ** (attempt - 1))
                ) + random.uniform(0.0, jitter)

            log_network_event(
                logger,
                logging.WARNING,
                service="Gemini",
                category=category,
                attempt=attempt,
                max_attempts=max_attempts,
                delay=sleep_delay,
                status_code=status_code,
                duration_ms=duration_ms,
                outcome="retrying",
                error_msg=str(exc),
            )
            await asyncio.sleep(sleep_delay)

    raise last_exc or RuntimeError("Gemini retry attempts exhausted.")


# ── RESILIENT TELEGRAM CALLER ─────────────────────────────────────────────────

async def send_telegram_with_retry(
    send_fn: Callable[[], Coroutine[Any, Any, T]],
    *,
    description: str = "Telegram message",
    max_attempts: int = 3,
    initial_delay: float = 1.0,
    max_delay: float = 6.0,
    backoff_factor: float = 2.0,
    jitter: float = 0.5,
    logger: logging.Logger = _LOG,
) -> T:
    """Asynchronously execute a Telegram send operation (sendMessage, reply_text,

    etc.) with bounded retries for transient connection errors and RetryAfter rate limits.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        t0 = time.monotonic()
        try:
            res = await send_fn()
            duration_ms = (time.monotonic() - t0) * 1000.0
            log_network_event(
                logger,
                logging.DEBUG,
                service="Telegram",
                category="ok",
                attempt=attempt,
                max_attempts=max_attempts,
                duration_ms=duration_ms,
                outcome="success",
            )
            return res
        except Exception as exc:
            duration_ms = (time.monotonic() - t0) * 1000.0
            last_exc = exc
            category, status_code, is_transient = classify_network_error(exc, service="Telegram")

            # Check if Telegram returned RetryAfter
            retry_after_delay: float | None = None
            if tg_error is not None and isinstance(exc, tg_error.RetryAfter):
                retry_after_delay = float(getattr(exc, "retry_after", 1.0))

            if not is_transient or attempt >= max_attempts:
                log_network_event(
                    logger,
                    logging.ERROR,
                    service="Telegram",
                    category=category,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    status_code=status_code,
                    duration_ms=duration_ms,
                    outcome="failed",
                    error_msg=str(exc),
                )
                raise

            if retry_after_delay is not None:
                sleep_delay = retry_after_delay + random.uniform(0.1, jitter)
            else:
                sleep_delay = min(
                    max_delay,
                    initial_delay * (backoff_factor ** (attempt - 1))
                ) + random.uniform(0.0, jitter)

            log_network_event(
                logger,
                logging.WARNING,
                service="Telegram",
                category=category,
                attempt=attempt,
                max_attempts=max_attempts,
                delay=sleep_delay,
                status_code=status_code,
                duration_ms=duration_ms,
                outcome="retrying",
                error_msg=str(exc),
            )
            await asyncio.sleep(sleep_delay)

    raise last_exc or RuntimeError("Telegram send retry attempts exhausted.")
