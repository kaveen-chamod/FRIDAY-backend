from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

_LOG = logging.getLogger("friday.persistence")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = PROJECT_ROOT / "memory" / "persistence.db"

_STORE_LOCK = threading.RLock()
_DEFAULT_STORE: PersistenceStore | None = None


def _inspect_jwt_payload(token: str) -> dict[str, Any]:
    """
    Safely inspect non-secret claims in a JWT payload without logging or leaking token contents.

    NOTE: This is a client-side structural sanity check and fail-closed gate only.
    It does NOT perform cryptographic signature validation, which is strictly enforced
    upstream by the Supabase gateway and PostgREST using the project's signing secret.
    """
    if not token or "." not in token:
        return {}
    parts = token.split(".")
    if len(parts) >= 2:
        try:
            b64_str = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
            payload = json.loads(base64.urlsafe_b64decode(b64_str.encode("utf-8")).decode("utf-8"))
            if isinstance(payload, dict):
                return payload
        except Exception:
            return {}
    return {}


def is_supabase_secret_key(key: str) -> bool:
    """Check if key is in the new Supabase Secret API key format (sb_secret_...)."""
    return bool(key and isinstance(key, str) and key.strip().startswith("sb_secret_"))


def get_supabase_headers(
    key: str,
    include_content_type: bool = False,
    prefer: str | None = None,
) -> dict[str, str]:
    """
    Build consistent HTTP headers for Supabase REST requests.

    Security & Protocol Rules:
    - New Supabase Secret API keys ('sb_secret_...'):
      Sent in the 'apikey' header ONLY. Never include 'Authorization: Bearer ...'
      because PostgREST expects secret keys directly in 'apikey' and fails on non-JWT Bearer.
    - Legacy JWT service_role tokens:
      Sent in BOTH 'apikey' and 'Authorization: Bearer <key>' headers.
    """
    cleaned_key = (key or "").strip()
    headers: dict[str, str] = {"apikey": cleaned_key}
    if not is_supabase_secret_key(cleaned_key):
        headers["Authorization"] = f"Bearer {cleaned_key}"
    if include_content_type:
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    return headers


def resolve_supabase_credentials() -> tuple[str, str, str]:
    """
    Safely resolves Supabase URL and credentials enforcing fail-closed security.
    Returns: (supabase_url, supabase_key, diagnostic_reason)

    Supported Credential Formats:
    1. New Supabase Secret API Key (sb_secret_...):
       - Configured via SUPABASE_SECRET_KEY (preferred) or SUPABASE_SERVICE_ROLE_KEY.
       - Treated as an opaque secret API key; JWT decoding is never attempted.
       - Dispatched via 'apikey' header only (no Bearer auth).
    2. Legacy Supabase service_role JWT:
       - Configured via SUPABASE_SERVICE_ROLE_KEY or SUPABASE_SECRET_KEY.
       - Verified to be a 3-part JWT.
       - In production, claims are inspected to verify 'role' == 'service_role'
         and project 'ref' matches host if present.
       - Dispatched via both 'apikey' and 'Authorization: Bearer <jwt>'.

    Security Rules:
    1. If SUPABASE_URL is omitted: returns ("", "", "unconfigured_local_sqlite")
       Operating in explicit, fully supported offline SQLite mode.
    2. In production (FRIDAY_ENV='production' or ENVIRONMENT='production'):
       - SUPABASE_SECRET_KEY or SUPABASE_SERVICE_ROLE_KEY is STRICTLY REQUIRED.
       - Silent fallback to anon/public key is rejected (fails closed).
       - Token must be either a valid 'sb_secret_...' key or a 3-part 'service_role' JWT.
       - If invalid or carrying 'anon' role: returns (url, "", diagnostic_reason)
         which disables remote calls to prevent leaking or unauthorized errors.
    3. In local development / testing:
       - Prefers secret / service-role key if present.
       - Falls back to SUPABASE_KEY / SUPABASE_ANON_KEY only with an explicit warning diagnostic.
    """
    raw_url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    if raw_url.endswith("/rest/v1"):
        raw_url = raw_url[:-8].rstrip("/")

    if not raw_url:
        return "", "", "unconfigured_local_sqlite"

    is_production = (
        os.environ.get("FRIDAY_ENV", "").strip().lower() in ("prod", "production")
        or os.environ.get("ENVIRONMENT", "").strip().lower() in ("prod", "production")
    )

    primary_key = (
        os.environ.get("SUPABASE_SECRET_KEY", "").strip()
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    )
    fallback_key = (
        os.environ.get("SUPABASE_KEY")
        or os.environ.get("SUPABASE_ANON_KEY", "")
    ).strip()

    if primary_key:
        if is_supabase_secret_key(primary_key):
            if len(primary_key) <= len("sb_secret_"):
                _LOG.error("[Security] Supabase secret key is malformed (too short). Rejected.")
                return raw_url, "", "malformed_service_role_token"
            _LOG.info("[Security] Supabase secret API key format detected and accepted.")
            return raw_url, primary_key, "secret_key"

        parts = primary_key.split(".")
        if len(parts) != 3:
            _LOG.error(
                "[Security] Supabase administrative key is malformed "
                "(expected 'sb_secret_...' or 3-part JWT). Rejected."
            )
            return raw_url, "", "malformed_service_role_token"

        payload = _inspect_jwt_payload(primary_key)
        role = str(payload.get("role", "")).strip().lower()
        if role == "anon":
            _LOG.error("[Security] Supabase administrative key contains an 'anon' token. Rejected.")
            return raw_url, "", "invalid_service_role_token_role"

        if is_production and role != "service_role":
            _LOG.error(
                "[Security] Production requires token with 'service_role' claim. Found: '%s'. Rejected.",
                role or "unknown",
            )
            return raw_url, "", "inappropriate_token_role"

        token_ref = str(payload.get("ref", "")).strip().lower()
        if token_ref and ".supabase.co" in raw_url.lower():
            # Extract ref from URL hostname: https://<ref>.supabase.co
            url_ref = raw_url.lower().split("://")[-1].split(".")[0]
            if url_ref and token_ref != url_ref:
                _LOG.error("[Security] Supabase JWT project ref does not match SUPABASE_URL host.")
                return raw_url, "", "project_ref_mismatch"

        return raw_url, primary_key, "service_role"

    if is_production:
        _LOG.error(
            "[Security] Production mode requires SUPABASE_SECRET_KEY or SUPABASE_SERVICE_ROLE_KEY. "
            "Silent fallback to anon key is strictly prohibited. Supabase disabled (using local SQLite)."
        )
        return raw_url, "", "production_missing_service_role_key"

    # Local development fallback
    if fallback_key:
        _LOG.warning(
            "[Security] Local development: Administrative key not configured. "
            "Using development fallback key. Configure SUPABASE_SECRET_KEY before production deployment."
        )
        return raw_url, fallback_key, "dev_fallback"

    return raw_url, "", "missing_credentials"


def parse_supabase_error_details(exc: Exception) -> dict[str, Any]:
    """
    Safely extract diagnostic information from a Supabase / PostgREST HTTP error.
    Never logs or exposes authorization headers, tokens, API keys, or secret values.
    Returns:
        {
            "status": int | None,
            "code": str | None,
            "message": str,
            "details": str | None,
            "hint": str | None,
            "raw_body": str,
        }
    """
    cached = getattr(exc, "_parsed_supabase_error_details", None)
    if isinstance(cached, dict):
        return cached

    info: dict[str, Any] = {
        "status": getattr(exc, "code", None),
        "code": None,
        "message": str(exc),
        "details": None,
        "hint": None,
        "raw_body": "",
    }
    if isinstance(exc, urllib.error.HTTPError):
        body_bytes = b""
        if hasattr(exc, "read"):
            try:
                body_bytes = exc.read()
            except Exception:
                pass
        if not body_bytes and hasattr(exc, "fp") and exc.fp is not None:
            try:
                if hasattr(exc.fp, "seek"):
                    exc.fp.seek(0)
                body_bytes = exc.fp.read()
            except Exception:
                pass
        if body_bytes:
            body_str = body_bytes.decode("utf-8", errors="replace")
            info["raw_body"] = body_str
            try:
                parsed = json.loads(body_str)
                if isinstance(parsed, dict):
                    info["code"] = parsed.get("code")
                    if parsed.get("message"):
                        info["message"] = str(parsed["message"])
                    if parsed.get("details"):
                        info["details"] = str(parsed["details"])
                    if parsed.get("hint"):
                        info["hint"] = str(parsed["hint"])
            except Exception:
                info["message"] = body_str[:300]

    try:
        exc._parsed_supabase_error_details = info
    except Exception:
        pass
    return info


def _redact_supabase_log_value(value: Any) -> str:
    text = str(value or "")
    text = re.sub(
        r"(?i)\b(apikey|api[_-]?key|access[_-]?token|authorization|service[_-]?role[_-]?key|"
        r"supabase[_-]?key|secret[_-]?key)"
        r"([=:]\s*|%3[dD])([^&\s,;]+)",
        r"\1=<redacted>",
        text,
    )
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer <redacted>", text)
    text = re.sub(r"\bsb_secret_[A-Za-z0-9_-]+", "<redacted-secret-key>", text)
    text = re.sub(
        r"(?<![\w-])[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}(?![\w-])",
        "<redacted-jwt>",
        text,
    )
    return text


def format_supabase_error_log(
    operation: str,
    table: str,
    exc: Exception,
    err_details: dict[str, Any] | None = None,
) -> str:
    """Format a safe, high-signal diagnostic log string for Supabase errors."""
    err = err_details if isinstance(err_details, dict) else parse_supabase_error_details(exc)
    status_part = f"HTTP {err['status']}" if err['status'] else "NetworkError"
    code_part = f" [{err['code']}]" if err['code'] else ""
    message = _redact_supabase_log_value(err["message"])
    hint = _redact_supabase_log_value(err["hint"])
    details = _redact_supabase_log_value(err["details"])
    msg_part = f": {message}" if message else ""
    hint_part = f" (hint: {hint})" if hint else ""
    details_part = f" (details: {details})" if details else ""
    return f"Supabase {operation} on '{table}' failed ({status_part}{code_part}){msg_part}{hint_part}{details_part}"


_SUPABASE_WARN_LOCK = threading.Lock()
_SUPABASE_WARN_STATE: dict[tuple[str, str, str], tuple[float, int]] = {}


def log_supabase_fallback_warning(
    logger: logging.Logger,
    operation: str,
    table: str,
    exc: Exception,
    *,
    fallback_note: str = "using local fallback",
    cooldown_seconds: float = 60.0,
) -> None:
    """Rate-limit repeated identical Supabase transient fallback warnings (e.g. HTTP 526 bursts)."""
    err = parse_supabase_error_details(exc)
    key = (operation, table, str(err.get("status") or type(exc).__name__))
    msg = format_supabase_error_log(operation, table, exc, err_details=err)
    now = time.monotonic()
    with _SUPABASE_WARN_LOCK:
        prev_ts, suppressed = _SUPABASE_WARN_STATE.get(key, (0.0, 0))
        if prev_ts == 0.0 or (now - prev_ts) >= cooldown_seconds:
            _SUPABASE_WARN_STATE[key] = (now, 0)
            if suppressed > 0:
                logger.warning(
                    "%s; %s (suppressed %d repeated errors)",
                    msg, fallback_note, suppressed,
                )
            else:
                logger.warning("%s; %s", msg, fallback_note)
            return
        _SUPABASE_WARN_STATE[key] = (prev_ts, suppressed + 1)
    logger.debug("%s; %s (rate-limited)", msg, fallback_note)


def execute_supabase_request(
    req: urllib.request.Request,
    timeout: float = 5.0,
    max_retries: int = 1,
    retry_delay: float = 0.15,
) -> tuple[int, bytes]:
    """
    Execute a Supabase HTTP request with bounded retry for transient errors only.
    
    Retry rules:
    - HTTP 4xx (Client errors like 400, 401, 403, 404, 409):
      Permanent client error. Never retried. Fails immediately.
    - HTTP 5xx (Server errors like 500, 502, 503, 504):
      Transient server error. Retried up to max_retries times.
    - Network / Timeout errors (URLError, TimeoutError, OSError):
      Transient network error. Retried up to max_retries times.
    """
    attempts = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            if 400 <= exc.code < 500:
                raise
            if attempts < max_retries:
                attempts += 1
                time.sleep(retry_delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempts < max_retries:
                attempts += 1
                time.sleep(retry_delay)
                continue
            raise


class PersistenceStore:
    """
    Cloud-ready persistent storage bridge connecting to Supabase (PostgreSQL)
    via REST API, backed by a resilient local SQLite cache for offline / fallback resilience.
    """

    def __init__(self, db_path: Path | str | None = None) -> None:
        url, key, reason = resolve_supabase_credentials()
        self.supabase_url = url
        self.supabase_key = key
        self.credential_status = reason

        self.db_path = str(db_path or DEFAULT_DB_PATH)
        self._mem_conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._unavailable_tables: set[str] = set()
        try:
            self._supabase_queue_limit = max(
                1, int(os.environ.get("FRIDAY_SUPABASE_WRITE_QUEUE_LIMIT", "500"))
            )
        except ValueError:
            self._supabase_queue_limit = 500
        self._supabase_writer: threading.Thread | None = None
        self._supabase_writer_stop = threading.Event()
        self._supabase_writer_wakeup = threading.Event()
        self._supabase_sync_last_error: str | None = None
        self._supabase_sync_last_success: str | None = None
        self._init_sqlite()
        if self.has_supabase:
            with self._lock:
                pending = self._get_connection().execute(
                    "SELECT 1 FROM supabase_write_queue WHERE status = 'pending' LIMIT 1"
                ).fetchone()
            if pending:
                self._ensure_supabase_writer()

    def _get_connection(self) -> sqlite3.Connection:
        if self._mem_conn is None:
            self._mem_conn = sqlite3.connect(self.db_path, check_same_thread=False)
        return self._mem_conn

    def close(self) -> None:
        if not self.shutdown_supabase_writer(timeout_seconds=3.0):
            return
        with self._lock:
            if self._mem_conn is not None:
                try:
                    self._mem_conn.close()
                except Exception:
                    pass
                self._mem_conn = None

    def _init_sqlite(self) -> None:
        with self._lock:
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tools (
                        name TEXT PRIMARY KEY,
                        source TEXT NOT NULL,
                        capability TEXT NOT NULL DEFAULT '',
                        metadata TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'staged',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS chat_history (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL DEFAULT '',
                        speaker TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'GUEST',
                        text TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS long_term_memory (
                        key TEXT PRIMARY KEY,
                        data TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS supabase_write_queue (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        table_name TEXT NOT NULL,
                        endpoint TEXT NOT NULL,
                        method TEXT NOT NULL,
                        prefer_header TEXT NOT NULL DEFAULT '',
                        payload TEXT NOT NULL,
                        dedupe_key TEXT UNIQUE,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at REAL NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_supabase_write_queue_ready "
                    "ON supabase_write_queue(next_attempt_at, id);"
                )
                queue_columns = {
                    row[1] for row in conn.execute(
                        "PRAGMA table_info(supabase_write_queue)"
                    ).fetchall()
                }
                if "status" not in queue_columns:
                    conn.execute(
                        "ALTER TABLE supabase_write_queue "
                        "ADD COLUMN status TEXT NOT NULL DEFAULT 'pending';"
                    )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS experiences (
                        experience_id TEXT PRIMARY KEY,
                        domain TEXT NOT NULL,
                        problem_signature TEXT NOT NULL,
                        context_summary TEXT NOT NULL DEFAULT '',
                        action_taken TEXT NOT NULL DEFAULT '',
                        outcome TEXT NOT NULL DEFAULT 'SUCCESS',
                        lesson_learned TEXT NOT NULL,
                        confidence REAL NOT NULL DEFAULT 1.0,
                        repeat_count INTEGER NOT NULL DEFAULT 1,
                        metadata TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_experiences_domain ON experiences(domain);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_experiences_sig ON experiences(problem_signature);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS system_adaptations (
                        version INTEGER PRIMARY KEY,
                        config_json TEXT NOT NULL,
                        metrics_json TEXT NOT NULL,
                        rationale TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_guests (
                        user_id INTEGER PRIMARY KEY,
                        username TEXT NOT NULL DEFAULT '',
                        first_name TEXT NOT NULL DEFAULT '',
                        last_name TEXT NOT NULL DEFAULT '',
                        phone_number TEXT NOT NULL DEFAULT '',
                        role TEXT NOT NULL DEFAULT 'GUEST',
                        first_seen_at TEXT NOT NULL,
                        last_seen_at TEXT NOT NULL,
                        total_calls INTEGER NOT NULL DEFAULT 0,
                        total_duration_sec INTEGER NOT NULL DEFAULT 0,
                        is_blocked INTEGER NOT NULL DEFAULT 0,
                        metadata TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_guests_seen ON telegram_guests(last_seen_at);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_call_records (
                        call_id TEXT PRIMARY KEY,
                        peer_user_id INTEGER NOT NULL,
                        peer_display_name TEXT NOT NULL DEFAULT '',
                        direction TEXT NOT NULL,
                        status TEXT NOT NULL,
                        started_at TEXT NOT NULL,
                        ended_at TEXT,
                        duration_seconds INTEGER NOT NULL DEFAULT 0,
                        session_id TEXT NOT NULL DEFAULT '',
                        summary TEXT NOT NULL DEFAULT '',
                        intent TEXT NOT NULL DEFAULT '',
                        action_items TEXT NOT NULL DEFAULT '[]',
                        emergency_detected INTEGER NOT NULL DEFAULT 0,
                        emergency_details TEXT NOT NULL DEFAULT '',
                        master_notified INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_calls_peer ON telegram_call_records(peer_user_id);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_calls_created ON telegram_call_records(created_at);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_calls_emergency ON telegram_call_records(emergency_detected);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS telegram_alert_queue (
                        id TEXT PRIMARY KEY,
                        idempotency_key TEXT UNIQUE NOT NULL,
                        chat_id INTEGER NOT NULL,
                        message TEXT NOT NULL,
                        priority INTEGER NOT NULL DEFAULT 10,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        retry_count INTEGER NOT NULL DEFAULT 0,
                        max_retries INTEGER NOT NULL DEFAULT 5,
                        next_retry_at REAL NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        last_error TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_alert_poll ON telegram_alert_queue(status, priority, next_retry_at);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_tg_alert_idem ON telegram_alert_queue(idempotency_key);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS master_rules (
                        rule_id TEXT PRIMARY KEY,
                        rule_key TEXT UNIQUE NOT NULL,
                        rule_text TEXT NOT NULL,
                        scope TEXT NOT NULL DEFAULT 'global',
                        priority INTEGER NOT NULL DEFAULT 10,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        created_by TEXT NOT NULL DEFAULT 'MASTER',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_master_rules_active ON master_rules(enabled, priority, scope);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS personal_profiles (
                        user_id TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL DEFAULT 'Sir',
                        timezone TEXT NOT NULL DEFAULT 'Asia/Colombo',
                        occupation_or_study TEXT NOT NULL DEFAULT '',
                        morning_briefing_time TEXT NOT NULL DEFAULT '07:30',
                        evening_review_time TEXT NOT NULL DEFAULT '20:30',
                        quiet_hours_start INTEGER NOT NULL DEFAULT 22,
                        quiet_hours_end INTEGER NOT NULL DEFAULT 7,
                        preferences_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS personal_tasks (
                        task_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        notes TEXT NOT NULL DEFAULT '',
                        category TEXT NOT NULL DEFAULT 'general',
                        priority INTEGER NOT NULL DEFAULT 2,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        due_at TEXT NOT NULL DEFAULT '',
                        estimated_minutes INTEGER NOT NULL DEFAULT 30,
                        source TEXT NOT NULL DEFAULT 'user',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        completed_at TEXT NOT NULL DEFAULT '',
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_personal_tasks_user_status ON personal_tasks(user_id, status, due_at, priority);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS personal_goals (
                        goal_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'personal',
                        target_value REAL NOT NULL DEFAULT 100.0,
                        current_progress REAL NOT NULL DEFAULT 0.0,
                        unit TEXT NOT NULL DEFAULT '%',
                        deadline_at TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'ACTIVE',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_personal_goals_user_status ON personal_goals(user_id, status);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_plans (
                        plan_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        plan_date TEXT NOT NULL,
                        schedule_json TEXT NOT NULL DEFAULT '[]',
                        summary_text TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'DRAFT',
                        calendar_synced INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        audit_meta TEXT NOT NULL DEFAULT '{}',
                        UNIQUE(user_id, plan_date)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS proactive_events (
                        event_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        source TEXT NOT NULL,
                        dedup_key TEXT UNIQUE NOT NULL,
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'NEW',
                        detected_at TEXT NOT NULL,
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_proactive_events_dedup ON proactive_events(dedup_key);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS proactive_suggestions (
                        suggestion_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        suggestion_type TEXT NOT NULL,
                        title TEXT NOT NULL,
                        body TEXT NOT NULL,
                        proposed_action_json TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'PENDING_APPROVAL',
                        cooldown_key TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        responded_at TEXT NOT NULL DEFAULT '',
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_proactive_suggestions_user ON proactive_suggestions(user_id, status, cooldown_key);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS integration_states (
                        provider TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        mode TEXT NOT NULL DEFAULT 'read_only',
                        status TEXT NOT NULL DEFAULT 'not_connected',
                        cursor TEXT NOT NULL DEFAULT '',
                        last_sync_at TEXT NOT NULL DEFAULT '',
                        last_error TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL,
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                # ── Universal AI Agent Ecosystem Tables ───────────────────
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_agents (
                        agent_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        name TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'general',
                        description TEXT NOT NULL DEFAULT '',
                        purpose TEXT NOT NULL DEFAULT '',
                        template_id TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'DRAFT',
                        version INTEGER NOT NULL DEFAULT 1,
                        created_by TEXT NOT NULL DEFAULT 'MASTER',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        audit_meta TEXT NOT NULL DEFAULT '{}'
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_agents_tenant ON ai_agents(tenant_id, status);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_versions (
                        version_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        version INTEGER NOT NULL,
                        config_json TEXT NOT NULL,
                        notes TEXT NOT NULL DEFAULT '',
                        created_by TEXT NOT NULL DEFAULT 'MASTER',
                        created_at TEXT NOT NULL,
                        UNIQUE(agent_id, version)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_configurations (
                        agent_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        instructions TEXT NOT NULL DEFAULT '',
                        responsibilities_json TEXT NOT NULL DEFAULT '[]',
                        allowed_tools_json TEXT NOT NULL DEFAULT '[]',
                        allowed_skills_json TEXT NOT NULL DEFAULT '[]',
                        restricted_actions_json TEXT NOT NULL DEFAULT '[]',
                        connected_channels_json TEXT NOT NULL DEFAULT '[]',
                        approval_policy TEXT NOT NULL DEFAULT 'HIGH_RISK_ONLY',
                        schedule_expr TEXT NOT NULL DEFAULT '',
                        reporting_prefs_json TEXT NOT NULL DEFAULT '{}',
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_permissions (
                        perm_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        resource_type TEXT NOT NULL,
                        resource_id TEXT NOT NULL,
                        access_level TEXT NOT NULL DEFAULT 'READ',
                        granted_by TEXT NOT NULL DEFAULT 'MASTER',
                        granted_at TEXT NOT NULL,
                        UNIQUE(agent_id, resource_type, resource_id)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_memory (
                        mem_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        mem_key TEXT NOT NULL,
                        mem_value TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'context',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        UNIQUE(agent_id, mem_key)
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_memory_scope ON agent_memory(agent_id, tenant_id);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_knowledge_sources (
                        source_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        source_type TEXT NOT NULL DEFAULT 'text',
                        title TEXT NOT NULL,
                        content_excerpt TEXT NOT NULL DEFAULT '',
                        source_ref TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_knowledge_scope ON agent_knowledge_sources(agent_id, tenant_id);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_tasks (
                        task_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        source_agent_id TEXT NOT NULL DEFAULT 'FRIDAY_MANAGER',
                        title TEXT NOT NULL,
                        input_json TEXT NOT NULL DEFAULT '{}',
                        permission_scope TEXT NOT NULL DEFAULT 'READ_ONLY',
                        deadline_at TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        result_text TEXT NOT NULL DEFAULT '',
                        error_text TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_runs (
                        run_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        task_id TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'RUNNING',
                        tokens_used INTEGER NOT NULL DEFAULT 0,
                        estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        summary TEXT NOT NULL DEFAULT '',
                        error_text TEXT NOT NULL DEFAULT '',
                        started_at TEXT NOT NULL,
                        ended_at TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_approvals (
                        approval_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        run_id TEXT NOT NULL DEFAULT '',
                        action_name TEXT NOT NULL,
                        risk_level TEXT NOT NULL DEFAULT 'HIGH',
                        payload_json TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        requested_at TEXT NOT NULL,
                        resolved_at TEXT NOT NULL DEFAULT '',
                        resolved_by TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_activity_logs (
                        log_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        level TEXT NOT NULL DEFAULT 'INFO',
                        event_type TEXT NOT NULL,
                        message TEXT NOT NULL,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_logs_scope ON agent_activity_logs(agent_id, created_at DESC);"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS credential_references (
                        cred_id TEXT PRIMARY KEY,
                        agent_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL DEFAULT 'master_default',
                        provider TEXT NOT NULL,
                        site_url TEXT NOT NULL DEFAULT '',
                        username TEXT NOT NULL DEFAULT '',
                        auth_method TEXT NOT NULL DEFAULT 'password',
                        vault_ref TEXT NOT NULL,
                        mfa_required INTEGER NOT NULL DEFAULT 0,
                        allowed_ops_json TEXT NOT NULL DEFAULT '[]',
                        restricted_ops_json TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'ACTIVE',
                        expires_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cred_refs_agent ON credential_references(agent_id, tenant_id, status);"
                )

    def _enqueue_supabase_write(
        self,
        table: str,
        payload: dict[str, Any],
        *,
        endpoint: str | None = None,
        method: str = "POST",
        prefer: str = "",
        dedupe_key: str | None = None,
        delay_seconds: float = 0.0,
    ) -> bool:
        """Persist cloud work locally before waking the bounded background writer."""
        now = time.time()
        payload_json = json.dumps(payload, ensure_ascii=False, default=str)
        endpoint = endpoint or table
        try:
            with self._lock:
                conn = self._get_connection()
                with conn:
                    if dedupe_key:
                        existing = conn.execute(
                            "SELECT id FROM supabase_write_queue WHERE dedupe_key = ?",
                            (dedupe_key,),
                        ).fetchone()
                        if existing:
                            conn.execute(
                                """
                                UPDATE supabase_write_queue
                                SET table_name = ?, endpoint = ?, method = ?,
                                    prefer_header = ?, payload = ?, attempts = 0,
                                    next_attempt_at = ?, status = 'pending', created_at = ?
                                WHERE dedupe_key = ?
                                """,
                                (
                                    table, endpoint, method, prefer, payload_json,
                                    now + max(0.0, delay_seconds),
                                    datetime.now(timezone.utc).isoformat(),
                                    dedupe_key,
                                ),
                            )
                        else:
                            pending = conn.execute(
                                "SELECT COUNT(*) FROM supabase_write_queue"
                            ).fetchone()[0]
                            if pending >= self._supabase_queue_limit:
                                _LOG.error(
                                    "Supabase write queue is full (%d/%d); %s remains in SQLite and was not queued.",
                                    pending, self._supabase_queue_limit, table,
                                )
                                return False
                            conn.execute(
                                """
                                INSERT INTO supabase_write_queue
                                    (table_name, endpoint, method, prefer_header, payload,
                                     dedupe_key, next_attempt_at, created_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    table, endpoint, method, prefer, payload_json,
                                    dedupe_key, now + max(0.0, delay_seconds),
                                    datetime.now(timezone.utc).isoformat(),
                                ),
                            )
                    else:
                        pending = conn.execute(
                            "SELECT COUNT(*) FROM supabase_write_queue"
                        ).fetchone()[0]
                        if pending >= self._supabase_queue_limit:
                            _LOG.error(
                                "Supabase write queue is full (%d/%d); %s remains in SQLite and was not queued.",
                                pending, self._supabase_queue_limit, table,
                            )
                            return False
                        conn.execute(
                            """
                            INSERT INTO supabase_write_queue
                                (table_name, endpoint, method, prefer_header, payload,
                                 next_attempt_at, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                table, endpoint, method, prefer, payload_json,
                                now + max(0.0, delay_seconds),
                                datetime.now(timezone.utc).isoformat(),
                            ),
                        )
        except sqlite3.Error:
            _LOG.exception(
                "Could not durably queue Supabase write for table '%s'; local data remains available.",
                table,
            )
            return False

        self._ensure_supabase_writer()
        self._supabase_writer_wakeup.set()
        return True

    def queue_supabase_write(
        self,
        table: str,
        payload: dict[str, Any],
        *,
        endpoint: str | None = None,
        method: str = "POST",
        prefer: str = "",
    ) -> bool:
        """Queue a local-first cloud write for integrations sharing this store."""
        if not self.supabase_url or not self.supabase_key:
            return False
        return self._enqueue_supabase_write(
            table, payload, endpoint=endpoint, method=method, prefer=prefer
        )

    def _ensure_supabase_writer(self) -> None:
        with self._lock:
            if self._supabase_writer is not None and self._supabase_writer.is_alive():
                return
            self._supabase_writer_stop.clear()
            self._supabase_writer = threading.Thread(
                target=self._supabase_writer_loop,
                name="friday-supabase-writer",
                daemon=True,
            )
            self._supabase_writer.start()

    def _next_supabase_write_batch(self) -> tuple[list[dict[str, Any]], float | None]:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            first = conn.execute(
                """
                SELECT current.*
                FROM supabase_write_queue AS current
                WHERE current.status = 'pending'
                  AND NOT EXISTS (
                      SELECT 1 FROM supabase_write_queue AS earlier
                      WHERE earlier.table_name = current.table_name
                        AND earlier.id < current.id
                        AND earlier.status = 'failed'
                  )
                ORDER BY current.id
                LIMIT 1
                """
            ).fetchone()
            if first is None:
                return [], None
            now = time.time()
            stopping = self._supabase_writer_stop.is_set()
            wait_seconds = max(0.0, float(first["next_attempt_at"]) - now)
            if wait_seconds > 0 and not stopping:
                return [], min(wait_seconds, 1.0)

            first_item = dict(first)
            batch = [first_item]
            if first_item["table_name"] == "chat_history" and first_item["method"] == "POST":
                candidates = conn.execute(
                    "SELECT * FROM supabase_write_queue WHERE id > ? ORDER BY id LIMIT 49",
                    (first_item["id"],),
                ).fetchall()
                for candidate in candidates:
                    item = dict(candidate)
                    if (
                        item["status"] != "pending"
                        or item["table_name"] != first_item["table_name"]
                        or item["endpoint"] != first_item["endpoint"]
                        or item["method"] != first_item["method"]
                        or item["prefer_header"] != first_item["prefer_header"]
                        or (item["next_attempt_at"] > now and not stopping)
                    ):
                        break
                    batch.append(item)
            return batch, 0.0

    def _submit_supabase_write_batch(self, batch: list[dict[str, Any]]) -> bool:
        first = batch[0]
        records = [json.loads(item["payload"]) for item in batch]
        try:
            timeout = min(
                5.0,
                max(0.25, float(os.environ.get("FRIDAY_SUPABASE_WRITE_TIMEOUT_SECONDS", "2.5"))),
            )
        except ValueError:
            timeout = 2.5
        try:
            request_payload: Any = records if first["method"] == "POST" else records[0]
            req = urllib.request.Request(
                f"{self.supabase_url}/rest/v1/{first['endpoint']}",
                data=(
                    None if first["method"] == "DELETE"
                    else json.dumps(request_payload).encode("utf-8")
                ),
                headers=self.get_headers(
                    include_content_type=True,
                    prefer=first["prefer_header"] or None,
                ),
                method=first["method"],
            )
            status, _ = execute_supabase_request(req, timeout=timeout, max_retries=0)
            if not 200 <= status < 300:
                raise RuntimeError(f"unexpected HTTP status {status}")
        except Exception as exc:
            retryable = isinstance(
                exc, (urllib.error.URLError, TimeoutError, OSError)
            )
            status_code = getattr(exc, "code", None)
            if status_code is not None:
                retryable = int(status_code) == 429 or int(status_code) >= 500
                if int(status_code) == 404:
                    self.mark_unavailable_if_404(first["table_name"], exc)
            with self._lock:
                conn = self._get_connection()
                with conn:
                    for item in batch:
                        attempts = int(item["attempts"]) + 1
                        failed = not retryable or attempts >= 5
                        delay = min(60.0, 2.0 ** min(attempts - 1, 6))
                        conn.execute(
                            """
                            UPDATE supabase_write_queue
                            SET attempts = ?, next_attempt_at = ?, status = ?
                            WHERE id = ?
                            """,
                            (
                                attempts,
                                time.time() + delay if not failed else 0.0,
                                "failed" if failed else "pending",
                                item["id"],
                            ),
                        )
            self._supabase_sync_last_error = type(exc).__name__
            if failed:
                _LOG.error(
                    "Background Supabase write for '%s' failed permanently (%s) after %d attempt(s); retained in SQLite outbox.",
                    first["table_name"], type(exc).__name__, attempts,
                )
            else:
                _LOG.warning(
                    "Background Supabase write failed for '%s' (%s); retry scheduled in %.1fs (%d/5).",
                    first["table_name"], type(exc).__name__, delay, attempts,
                )
            return False

        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.executemany(
                    """
                    DELETE FROM supabase_write_queue
                    WHERE id = ? AND table_name = ? AND endpoint = ?
                      AND method = ? AND prefer_header = ? AND payload = ?
                    """,
                    [
                        (
                            item["id"], item["table_name"], item["endpoint"],
                            item["method"], item["prefer_header"], item["payload"],
                        )
                        for item in batch
                    ],
                )
        self._supabase_sync_last_success = datetime.now(timezone.utc).isoformat()
        self._supabase_sync_last_error = None
        return True

    def _supabase_writer_loop(self) -> None:
        while True:
            batch, wait_seconds = self._next_supabase_write_batch()
            if batch:
                if batch[0]["table_name"] == "chat_history" and len(batch) < 50:
                    self._supabase_writer_wakeup.clear()
                    self._supabase_writer_wakeup.wait(0.02)
                    newer_batch, _ = self._next_supabase_write_batch()
                    if len(newer_batch) > len(batch):
                        batch = newer_batch
                succeeded = self._submit_supabase_write_batch(batch)
                if not succeeded and self._supabase_writer_stop.is_set():
                    return
                continue
            if self._supabase_writer_stop.is_set():
                return
            if wait_seconds is None:
                self._supabase_writer_wakeup.wait(1.0)
            else:
                self._supabase_writer_wakeup.wait(wait_seconds)
            self._supabase_writer_wakeup.clear()

    def shutdown_supabase_writer(self, timeout_seconds: float = 3.0) -> bool:
        writer = self._supabase_writer
        if writer is None:
            return True
        self._supabase_writer_stop.set()
        self._supabase_writer_wakeup.set()
        writer.join(max(0.0, timeout_seconds))
        if writer.is_alive():
            _LOG.warning(
                "Supabase writer did not stop within %.1fs; pending work remains durable in SQLite.",
                timeout_seconds,
            )
            return False
        return True

    def get_sync_diagnostics(self) -> dict[str, Any]:
        with self._lock:
            pending = self._get_connection().execute(
                "SELECT COUNT(*) FROM supabase_write_queue WHERE status = 'pending'"
            ).fetchone()[0]
            failed = self._get_connection().execute(
                "SELECT COUNT(*) FROM supabase_write_queue WHERE status = 'failed'"
            ).fetchone()[0]
        return {
            "pending_writes": int(pending),
            "failed_writes": int(failed),
            "queue_limit": self._supabase_queue_limit,
            "last_success_at": self._supabase_sync_last_success,
            "last_error": self._supabase_sync_last_error,
        }

    @property
    def has_supabase(self) -> bool:
        try:
            is_default = Path(self.db_path).resolve() == Path(DEFAULT_DB_PATH).resolve()
        except Exception:
            is_default = False
        return bool(self.supabase_url and self.supabase_key and self.db_path != ":memory:" and is_default)

    def can_use_table(self, table: str) -> bool:
        return self.has_supabase and table not in self._unavailable_tables

    def mark_unavailable_if_404(self, table: str, exc: Exception) -> None:
        if isinstance(exc, urllib.error.HTTPError) and exc.code == 404:
            self._unavailable_tables.add(table)
        elif "404" in str(exc):
            self._unavailable_tables.add(table)

    def get_headers(
        self,
        include_content_type: bool = False,
        prefer: str | None = None,
    ) -> dict[str, str]:
        """Generate consistent HTTP headers using the centralized helper."""
        return get_supabase_headers(
            self.supabase_key,
            include_content_type=include_content_type,
            prefer=prefer,
        )

    # ── 1. TOOLS PERSISTENCE ────────────────────────────────────────────────

    def save_tool(
        self,
        name: str,
        source: str,
        capability: str = "",
        metadata: dict[str, Any] | None = None,
        status: str = "staged",
    ) -> dict[str, Any]:
        """Save or update tool source code in Supabase and local cache."""
        now_iso = datetime.now(timezone.utc).isoformat()
        metadata_dict = metadata or {}
        record = {
            "name": name,
            "source": source,
            "capability": capability,
            "metadata": json.dumps(metadata_dict, default=str),
            "status": status,
            "created_at": now_iso,
            "updated_at": now_iso,
        }

        # SQLite is authoritative for the local runtime; cloud mirroring is queued.
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO tools (name, source, capability, metadata, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(name) DO UPDATE SET
                        source=excluded.source,
                        capability=excluded.capability,
                        metadata=excluded.metadata,
                        status=excluded.status,
                        updated_at=excluded.updated_at;
                    """,
                    (name, source, capability, record["metadata"], status, now_iso, now_iso),
                )
        if self.can_use_table("tools"):
            self._enqueue_supabase_write(
                "tools", record, prefer="resolution=merge-duplicates"
            )
        return record

    def update_tool_status(self, name: str, status: str, details: dict[str, Any] | None = None) -> bool:
        """Update tool status (e.g. staged, deployed, quarantined) in Supabase and SQLite."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    "UPDATE tools SET status = ?, updated_at = ? WHERE name = ?",
                    (status, now_iso, name),
                )
        if self.can_use_table("tools"):
            encoded_name = urllib.parse.quote(str(name))
            self._enqueue_supabase_write(
                "tools",
                {"status": status, "updated_at": now_iso},
                endpoint=f"tools?name=eq.{encoded_name}",
                method="PATCH",
            )
        return True

    def load_tools(self, *, use_local_cache: bool = False) -> list[dict[str, Any]]:
        """Fetch all stored tools from Supabase or local SQLite cache."""
        # 1. Attempt Supabase
        if not use_local_cache and self.can_use_table("tools"):
            try:
                url = f"{self.supabase_url}/rest/v1/tools?select=*"
                headers = self.get_headers()
                req = urllib.request.Request(url, headers=headers, method="GET")
                status, body = execute_supabase_request(req, timeout=5)
                if status == 200:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, list) and data:
                        # Sync fetched rows to local SQLite cache
                        with self._lock:
                            conn = self._get_connection()
                            with conn:
                                for row in data:
                                    meta_str = row.get("metadata")
                                    if isinstance(meta_str, dict):
                                        meta_str = json.dumps(meta_str)
                                    conn.execute(
                                        """
                                        INSERT INTO tools (name, source, capability, metadata, status, created_at, updated_at)
                                        VALUES (?, ?, ?, ?, ?, ?, ?)
                                        ON CONFLICT(name) DO UPDATE SET
                                            source=excluded.source,
                                            capability=excluded.capability,
                                            metadata=excluded.metadata,
                                            status=excluded.status,
                                            updated_at=excluded.updated_at;
                                        """,
                                        (
                                            row["name"],
                                            row["source"],
                                            row.get("capability", ""),
                                            meta_str or "{}",
                                            row.get("status", "staged"),
                                            row.get("created_at", datetime.now(timezone.utc).isoformat()),
                                            row.get("updated_at", datetime.now(timezone.utc).isoformat()),
                                        ),
                                    )
                        return data
            except Exception as exc:
                self.mark_unavailable_if_404("tools", exc)
                log_supabase_fallback_warning(_LOG, "load_tools", "tools", exc, fallback_note="using local cache")

        # 2. Local SQLite fallback
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute("SELECT name, source, capability, metadata, status, created_at, updated_at FROM tools")
            rows = cursor.fetchall()
            tools = []
            for r in rows:
                tools.append({
                    "name": r[0],
                    "source": r[1],
                    "capability": r[2],
                    "metadata": json.loads(r[3]) if r[3] else {},
                    "status": r[4],
                    "created_at": r[5],
                    "updated_at": r[6],
                })
            return tools

    # ── 2. CHAT HISTORY PERSISTENCE ─────────────────────────────────────────

    def save_chat_turn(
        self,
        speaker: str,
        role: str,
        text: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Write conversation turn to Supabase chat_history and local SQLite."""
        turn_id = str(uuid4())
        now_iso = datetime.now(timezone.utc).isoformat()
        record = {
            "id": turn_id,
            "session_id": session_id,
            "speaker": speaker,
            "role": role,
            "text": text,
            "sender": speaker,
            "message": text,
            "created_at": now_iso,
        }

        # Local persistence completes before best-effort remote synchronization.
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO chat_history (id, session_id, speaker, role, text, created_at)
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    (turn_id, session_id, speaker, role, text, now_iso),
                )
            if self.can_use_table("chat_history"):
                self._enqueue_supabase_write(
                    "chat_history",
                    record,
                    prefer="resolution=ignore-duplicates",
                )
        return record

    def load_chat_history(
        self,
        session_id: str | int | None = None,
        limit: int = 30,
        role: str | None = None,
        *,
        use_local_cache: bool = False,
    ) -> list[dict[str, Any]]:
        """Load recent chat history ordered chronologically (oldest to newest), optionally filtered by session_id and role."""
        # Backward compatibility for positional callers passing limit as first argument (e.g. store.load_chat_history(30))
        if isinstance(session_id, int):
            limit = session_id
            session_id = None
        elif session_id is not None and not isinstance(session_id, str):
            session_id = str(session_id)

        # Enforce server-side limit ceiling
        limit = max(1, min(int(limit), 200))

        # A GUEST without a session ID is never allowed to inspect global history
        if role == "GUEST" and not session_id:
            return []

        # 1. Supabase attempt
        if not use_local_cache and self.can_use_table("chat_history"):
            try:
                filter_parts = []
                if session_id:
                    filter_parts.append(f"session_id=eq.{urllib.parse.quote(session_id)}")
                if role == "GUEST":
                    filter_parts.append("role=eq.GUEST")
                elif role and role != "MASTER":
                    filter_parts.append(f"role=in.({urllib.parse.quote(role)},GUEST)")

                filter_clause = ("&".join(filter_parts) + "&") if filter_parts else ""
                url = f"{self.supabase_url}/rest/v1/chat_history?{filter_clause}select=*&order=created_at.desc&limit={limit}"
                headers = self.get_headers()
                req = urllib.request.Request(url, headers=headers, method="GET")
                status, body = execute_supabase_request(req, timeout=5)
                if status == 200:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, list) and data:
                        normalized = []
                        for r in data:
                            normalized.append({
                                "id": r.get("id"),
                                "session_id": r.get("session_id", ""),
                                "speaker": r.get("speaker") or r.get("sender") or "User",
                                "role": r.get("role", "GUEST"),
                                "text": r.get("text") or r.get("message") or "",
                                "created_at": r.get("created_at", ""),
                            })
                        # Cache the fetched page locally so later history reads are offline-first.
                        with self._lock:
                            conn = self._get_connection()
                            with conn:
                                conn.executemany(
                                    """
                                    INSERT OR IGNORE INTO chat_history
                                        (id, session_id, speaker, role, text, created_at)
                                    VALUES (?, ?, ?, ?, ?, ?)
                                    """,
                                    [
                                        (
                                            row["id"], row["session_id"], row["speaker"],
                                            row["role"], row["text"], row["created_at"],
                                        )
                                        for row in normalized
                                        if row.get("id")
                                    ],
                                )
                        # Reorder chronological (oldest to newest)
                        return sorted(normalized, key=lambda x: str(x.get("created_at", "")))
            except Exception as exc:
                self.mark_unavailable_if_404("chat_history", exc)
                log_supabase_fallback_warning(_LOG, "load_chat_history", "chat_history", exc, fallback_note="using local cache")

        # 2. SQLite fallback
        with self._lock:
            conn = self._get_connection()
            if session_id:
                if role == "GUEST":
                    cursor = conn.execute(
                        """
                        SELECT id, session_id, speaker, role, text, created_at
                        FROM chat_history
                        WHERE session_id = ? AND role = 'GUEST'
                        ORDER BY created_at DESC, rowid DESC
                        LIMIT ?
                        """,
                        (session_id, limit),
                    )
                elif role and role != "MASTER":
                    cursor = conn.execute(
                        """
                        SELECT id, session_id, speaker, role, text, created_at
                        FROM chat_history
                        WHERE session_id = ? AND (role = ? OR role = 'GUEST')
                        ORDER BY created_at DESC, rowid DESC
                        LIMIT ?
                        """,
                        (session_id, role, limit),
                    )
                else:
                    cursor = conn.execute(
                        """
                        SELECT id, session_id, speaker, role, text, created_at
                        FROM chat_history
                        WHERE session_id = ?
                        ORDER BY created_at DESC, rowid DESC
                        LIMIT ?
                        """,
                        (session_id, limit),
                    )
            else:
                cursor = conn.execute(
                    """
                    SELECT id, session_id, speaker, role, text, created_at
                    FROM chat_history
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            rows = cursor.fetchall()
            turns = []
            for r in rows:
                turns.append({
                    "id": r[0],
                    "session_id": r[1],
                    "speaker": r[2],
                    "role": r[3],
                    "text": r[4],
                    "created_at": r[5],
                })
            # Chronological
            turns.reverse()
            return turns

    # ── 3. LONG-TERM MEMORY SNAPSHOT PERSISTENCE ────────────────────────────

    def save_memory_snapshot(self, memory_data: dict[str, Any]) -> bool:
        """Save long-term memory payload to Supabase and local cache."""
        now_iso = datetime.now(timezone.utc).isoformat()
        payload_str = json.dumps(memory_data, default=str)
        record = {
            "key": "default",
            "data": payload_str,
            "updated_at": now_iso,
        }

        # Keep the local snapshot authoritative; coalesce cloud updates while memory changes.
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO long_term_memory (key, data, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        data=excluded.data,
                        updated_at=excluded.updated_at;
                    """,
                    ("default", payload_str, now_iso),
                )
            if self.can_use_table("long_term_memory"):
                try:
                    debounce_seconds = float(
                        os.environ.get("FRIDAY_MEMORY_SYNC_DEBOUNCE_SECONDS", "1.0")
                    )
                except ValueError:
                    debounce_seconds = 1.0
                self._enqueue_supabase_write(
                    "long_term_memory",
                    record,
                    prefer="resolution=merge-duplicates",
                    dedupe_key="long_term_memory:default",
                    delay_seconds=min(30.0, max(0.1, debounce_seconds)),
                )
        return True

    def load_memory_snapshot(self) -> dict[str, Any] | None:
        """Load long-term memory snapshot from Supabase or local SQLite cache."""
        # 1. Supabase attempt
        if self.can_use_table("long_term_memory"):
            try:
                url = f"{self.supabase_url}/rest/v1/long_term_memory?key=eq.default&select=data"
                headers = self.get_headers()
                req = urllib.request.Request(url, headers=headers, method="GET")
                status, body = execute_supabase_request(req, timeout=5)
                if status == 200:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, list) and data and "data" in data[0]:
                        raw_data = data[0]["data"]
                        if isinstance(raw_data, str):
                            return json.loads(raw_data)
                        elif isinstance(raw_data, dict):
                            return raw_data
            except Exception as exc:
                self.mark_unavailable_if_404("long_term_memory", exc)
                log_supabase_fallback_warning(_LOG, "load_memory_snapshot", "long_term_memory", exc, fallback_note="checking local")

        # 2. SQLite fallback
        with self._lock:
            conn = self._get_connection()
            cursor = conn.execute("SELECT data FROM long_term_memory WHERE key = 'default'")
            row = cursor.fetchone()
            if row and row[0]:
                try:
                    return json.loads(row[0])
                except Exception:
                    pass
        return None

    # ── 4. EXPERIENCES PERSISTENCE ──────────────────────────────────────────
    def save_experience(self, exp: dict[str, Any]) -> bool:
        """Persist an experience record to Supabase if configured, with local SQLite fallback."""
        exp_id = str(exp.get("experience_id") or "").strip()
        if not exp_id:
            return False

        domain = str(exp.get("domain") or "general").strip()
        sig = str(exp.get("problem_signature") or "").strip()
        context_summary = str(exp.get("context_summary") or "").strip()
        action_taken = str(exp.get("action_taken") or "").strip()
        outcome = str(exp.get("outcome") or "SUCCESS").strip()
        lesson_learned = str(exp.get("lesson_learned") or "").strip()
        confidence = float(exp.get("confidence", 1.0))
        repeat_count = int(exp.get("repeat_count", 1))
        meta = json.dumps(exp.get("metadata") or {}, ensure_ascii=False)
        created_at = str(exp.get("created_at") or datetime.now(timezone.utc).isoformat())
        updated_at = str(exp.get("updated_at") or datetime.now(timezone.utc).isoformat())

        body = {
            "experience_id": exp_id,
            "domain": domain,
            "problem_signature": sig,
            "context_summary": context_summary,
            "action_taken": action_taken,
            "outcome": outcome,
            "lesson_learned": lesson_learned,
            "confidence": confidence,
            "repeat_count": repeat_count,
            "metadata": meta,
            "created_at": created_at,
            "updated_at": updated_at,
        }
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO experiences (
                        experience_id, domain, problem_signature, context_summary,
                        action_taken, outcome, lesson_learned, confidence,
                        repeat_count, metadata, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(experience_id) DO UPDATE SET
                        confidence = excluded.confidence,
                        repeat_count = excluded.repeat_count,
                        lesson_learned = excluded.lesson_learned,
                        outcome = excluded.outcome,
                        metadata = excluded.metadata,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        exp_id, domain, sig, context_summary,
                        action_taken, outcome, lesson_learned, confidence,
                        repeat_count, meta, created_at, updated_at,
                    ),
                )
        if self.can_use_table("experiences"):
            self._enqueue_supabase_write(
                "experiences", body, prefer="resolution=merge-duplicates"
            )
        return True

    def load_experiences(
        self, domain: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Retrieve experience records from Supabase or local SQLite cache."""
        # 1. Supabase attempt
        if self.can_use_table("experiences"):
            try:
                query_str = f"order=repeat_count.desc,updated_at.desc&limit={limit}"
                if domain:
                    encoded_dom = urllib.parse.quote(domain)
                    query_str = f"domain=eq.{encoded_dom}&{query_str}"
                url = f"{self.supabase_url}/rest/v1/experiences?{query_str}"
                headers = self.get_headers()
                req = urllib.request.Request(url, headers=headers)
                status, body = execute_supabase_request(req, timeout=5)
                if status == 200:
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, list) and data:
                        results = []
                        for row in data:
                            m = row.get("metadata")
                            if isinstance(m, str):
                                try:
                                    m = json.loads(m)
                                except Exception:
                                    m = {}
                            row["metadata"] = m
                            results.append(row)
                        return results
            except Exception as exc:
                self.mark_unavailable_if_404("experiences", exc)
                log_supabase_fallback_warning(_LOG, "load_experiences", "experiences", exc, fallback_note="using local cache")

        # 2. SQLite fallback
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if domain:
                cursor = conn.execute(
                    """
                    SELECT experience_id, domain, problem_signature, context_summary,
                           action_taken, outcome, lesson_learned, confidence,
                           repeat_count, metadata, created_at, updated_at
                    FROM experiences
                    WHERE domain = ?
                    ORDER BY repeat_count DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (domain, limit),
                )
            else:
                cursor = conn.execute(
                    """
                    SELECT experience_id, domain, problem_signature, context_summary,
                           action_taken, outcome, lesson_learned, confidence,
                           repeat_count, metadata, created_at, updated_at
                    FROM experiences
                    ORDER BY repeat_count DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            rows = cursor.fetchall()
            results = []
            for r in rows:
                meta = {}
                try:
                    meta = json.loads(r["metadata"] or "{}")
                except Exception:
                    pass
                results.append({
                    "experience_id": r["experience_id"],
                    "domain": r["domain"],
                    "problem_signature": r["problem_signature"],
                    "context_summary": r["context_summary"],
                    "action_taken": r["action_taken"],
                    "outcome": r["outcome"],
                    "lesson_learned": r["lesson_learned"],
                    "confidence": r["confidence"],
                    "repeat_count": r["repeat_count"],
                    "metadata": meta,
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                })
            return results

    def save_adaptation(
        self,
        version: int,
        config: dict[str, Any],
        metrics: dict[str, Any],
        rationale: str,
        status: str = "active",
    ) -> dict[str, Any]:
        """Save a configuration adaptation to SQLite and Supabase."""
        now_iso = datetime.now(timezone.utc).isoformat()
        rec = {
            "version": version,
            "config_json": json.dumps(config, default=str),
            "metrics_json": json.dumps(metrics, default=str),
            "rationale": rationale,
            "status": status,
            "created_at": now_iso,
        }

        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO system_adaptations (version, config_json, metrics_json, rationale, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(version) DO UPDATE SET
                        config_json=excluded.config_json,
                        metrics_json=excluded.metrics_json,
                        rationale=excluded.rationale,
                        status=excluded.status;
                    """,
                    (version, rec["config_json"], rec["metrics_json"], rationale, status, now_iso),
                )
            if self.can_use_table("system_adaptations"):
                self._enqueue_supabase_write(
                    "system_adaptations",
                    rec,
                    prefer="resolution=merge-duplicates",
                    dedupe_key=f"system_adaptations:{version}",
                )
        return rec

    def load_adaptations(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch past adaptations from persistence store."""
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "SELECT * FROM system_adaptations ORDER BY version DESC LIMIT ?",
                (limit,),
            )
            rows = cursor.fetchall()
            results = []
            for r in rows:
                cfg = {}
                metrics = {}
                try:
                    cfg = json.loads(r["config_json"])
                except Exception:
                    pass
                try:
                    metrics = json.loads(r["metrics_json"])
                except Exception:
                    pass
                results.append({
                    "version": r["version"],
                    "config": cfg,
                    "metrics": metrics,
                    "rationale": r["rationale"],
                    "status": r["status"],
                    "created_at": r["created_at"],
                })
            return results

    def load_latest_adaptation(self) -> dict[str, Any] | None:
        """Fetch the most recent active adaptation record."""
        results = self.load_adaptations(limit=1)
        return results[0] if results else None

    # ── 6. TELEGRAM GUESTS PERSISTENCE ───────────────────────────────────────
    def register_or_update_guest(
        self,
        user_id: int,
        username: str = "",
        first_name: str = "",
        last_name: str = "",
        phone_number: str = "",
        role: str = "GUEST",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Auto-register or update a Telegram guest identified strictly by numeric user_id."""
        if not isinstance(user_id, int) or user_id <= 0:
            raise ValueError("Telegram guest user_id must be a positive integer.")
        now_iso = datetime.now(timezone.utc).isoformat()
        meta_str = json.dumps(metadata or {}, ensure_ascii=False)
        record = {
            "user_id": user_id,
            "username": (username or "").strip(),
            "first_name": (first_name or "").strip(),
            "last_name": (last_name or "").strip(),
            "phone_number": (phone_number or "").strip(),
            "role": (role or "GUEST").strip().upper(),
            "first_seen_at": now_iso,
            "last_seen_at": now_iso,
            "total_calls": 0,
            "total_duration_sec": 0,
            "is_blocked": 0,
            "metadata": meta_str,
        }

        # 1. Supabase attempt
        if self.can_use_table("telegram_guests"):
            try:
                url = f"{self.supabase_url}/rest/v1/telegram_guests"
                headers = self.get_headers(include_content_type=True, prefer="resolution=merge-duplicates")
                req = urllib.request.Request(
                    url,
                    data=json.dumps([record]).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                execute_supabase_request(req, timeout=5)
            except Exception as exc:
                self.mark_unavailable_if_404("telegram_guests", exc)
                _LOG.debug("%s: %s", format_supabase_error_log("register_guest", "telegram_guests", exc), exc)

        # 2. SQLite fallback / local cache
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO telegram_guests (
                        user_id, username, first_name, last_name, phone_number,
                        role, first_seen_at, last_seen_at, total_calls,
                        total_duration_sec, is_blocked, metadata
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username=CASE WHEN excluded.username != '' THEN excluded.username ELSE telegram_guests.username END,
                        first_name=CASE WHEN excluded.first_name != '' THEN excluded.first_name ELSE telegram_guests.first_name END,
                        last_name=CASE WHEN excluded.last_name != '' THEN excluded.last_name ELSE telegram_guests.last_name END,
                        phone_number=CASE WHEN excluded.phone_number != '' THEN excluded.phone_number ELSE telegram_guests.phone_number END,
                        last_seen_at=excluded.last_seen_at,
                        metadata=CASE WHEN excluded.metadata != '{}' THEN excluded.metadata ELSE telegram_guests.metadata END;
                    """,
                    (
                        user_id,
                        record["username"],
                        record["first_name"],
                        record["last_name"],
                        record["phone_number"],
                        record["role"],
                        now_iso,
                        now_iso,
                        0,
                        0,
                        0,
                        meta_str,
                    ),
                )
        return self.get_guest(user_id) or record

    def get_guest(self, user_id: int) -> dict[str, Any] | None:
        """Fetch a Telegram guest record by numeric user_id."""
        if not isinstance(user_id, int) or user_id <= 0:
            return None
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM telegram_guests WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()
            if not row:
                return None
            meta = {}
            try:
                meta = json.loads(row["metadata"] or "{}")
            except Exception:
                pass
            return {
                "user_id": row["user_id"],
                "username": row["username"],
                "first_name": row["first_name"],
                "last_name": row["last_name"],
                "phone_number": row["phone_number"],
                "role": row["role"],
                "first_seen_at": row["first_seen_at"],
                "last_seen_at": row["last_seen_at"],
                "total_calls": row["total_calls"],
                "total_duration_sec": row["total_duration_sec"],
                "is_blocked": bool(row["is_blocked"]),
                "metadata": meta,
            }

    def set_guest_blocked(self, user_id: int, blocked: bool) -> bool:
        """Block or unblock a Telegram user by numeric user_id."""
        if not isinstance(user_id, int) or user_id <= 0:
            return False
        with self._lock:
            conn = self._get_connection()
            with conn:
                cursor = conn.execute(
                    "UPDATE telegram_guests SET is_blocked = ? WHERE user_id = ?",
                    (1 if blocked else 0, user_id),
                )
                return cursor.rowcount > 0

    def list_guests(self, limit: int = 50) -> list[dict[str, Any]]:
        """List recently seen Telegram guests."""
        limit = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.execute(
                "SELECT * FROM telegram_guests ORDER BY last_seen_at DESC LIMIT ?",
                (limit,),
            )
            rows = cursor.fetchall()
            results = []
            for r in rows:
                meta = {}
                try:
                    meta = json.loads(r["metadata"] or "{}")
                except Exception:
                    pass
                results.append({
                    "user_id": r["user_id"],
                    "username": r["username"],
                    "first_name": r["first_name"],
                    "last_name": r["last_name"],
                    "phone_number": r["phone_number"],
                    "role": r["role"],
                    "first_seen_at": r["first_seen_at"],
                    "last_seen_at": r["last_seen_at"],
                    "total_calls": r["total_calls"],
                    "total_duration_sec": r["total_duration_sec"],
                    "is_blocked": bool(r["is_blocked"]),
                    "metadata": meta,
                })
            return results

    # ── 7. TELEGRAM CALL RECORDS PERSISTENCE ─────────────────────────────────
    def record_call_start(
        self,
        call_id: str,
        peer_user_id: int,
        peer_display_name: str,
        direction: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Record the initiation of a Telegram voice call."""
        if not isinstance(peer_user_id, int) or peer_user_id <= 0:
            raise ValueError("peer_user_id must be a positive integer.")
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_name = (peer_display_name or "").strip()
        record = {
            "call_id": call_id,
            "peer_user_id": peer_user_id,
            "peer_display_name": clean_name,
            "direction": direction,
            "status": "IN_PROGRESS",
            "started_at": now_iso,
            "ended_at": None,
            "duration_seconds": 0,
            "session_id": session_id or f"telegram-call-{peer_user_id}-{call_id}",
            "summary": "",
            "intent": "",
            "action_items": "[]",
            "emergency_detected": 0,
            "emergency_details": "",
            "master_notified": 0,
            "created_at": now_iso,
        }

        # Also increment guest total_calls if registered
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO telegram_call_records (
                        call_id, peer_user_id, peer_display_name, direction,
                        status, started_at, ended_at, duration_seconds,
                        session_id, summary, intent, action_items,
                        emergency_detected, emergency_details, master_notified, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        record["call_id"],
                        record["peer_user_id"],
                        record["peer_display_name"],
                        record["direction"],
                        record["status"],
                        record["started_at"],
                        None,
                        0,
                        record["session_id"],
                        "",
                        "",
                        "[]",
                        0,
                        "",
                        0,
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    UPDATE telegram_guests
                    SET total_calls = total_calls + 1, last_seen_at = ?
                    WHERE user_id = ?;
                    """,
                    (now_iso, peer_user_id),
                )
        return record

    def update_call_completion(
        self,
        call_id: str,
        status: str,
        duration_seconds: int = 0,
        summary: str = "",
        intent: str = "",
        action_items: list[str] | str | None = None,
        emergency_detected: bool = False,
        emergency_details: str = "",
        master_notified: bool = False,
    ) -> dict[str, Any] | None:
        """Update a call record upon call termination."""
        now_iso = datetime.now(timezone.utc).isoformat()
        if isinstance(action_items, list):
            items_str = json.dumps(action_items, ensure_ascii=False)
        elif isinstance(action_items, str):
            items_str = action_items
        else:
            items_str = "[]"

        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    UPDATE telegram_call_records
                    SET status = ?, ended_at = ?, duration_seconds = ?,
                        summary = ?, intent = ?, action_items = ?,
                        emergency_detected = ?, emergency_details = ?,
                        master_notified = ?
                    WHERE call_id = ?;
                    """,
                    (
                        status,
                        now_iso,
                        duration_seconds,
                        summary,
                        intent,
                        items_str,
                        1 if emergency_detected else 0,
                        emergency_details,
                        1 if master_notified else 0,
                        call_id,
                    ),
                )
                # Update guest total duration if available
                conn.execute(
                    """
                    UPDATE telegram_guests
                    SET total_duration_sec = total_duration_sec + ?
                    WHERE user_id = (SELECT peer_user_id FROM telegram_call_records WHERE call_id = ?);
                    """,
                    (duration_seconds, call_id),
                )
        return self.get_call_record(call_id)

    def get_call_record(self, call_id: str) -> dict[str, Any] | None:
        """Fetch a single call record by call_id."""
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cursor = conn.execute("SELECT * FROM telegram_call_records WHERE call_id = ?", (call_id,))
            r = cursor.fetchone()
            if not r:
                return None
            items = []
            try:
                items = json.loads(r["action_items"] or "[]")
            except Exception:
                pass
            return {
                "call_id": r["call_id"],
                "peer_user_id": r["peer_user_id"],
                "peer_display_name": r["peer_display_name"],
                "direction": r["direction"],
                "status": r["status"],
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "duration_seconds": r["duration_seconds"],
                "session_id": r["session_id"],
                "summary": r["summary"],
                "intent": r["intent"],
                "action_items": items,
                "emergency_detected": bool(r["emergency_detected"]),
                "emergency_details": r["emergency_details"],
                "master_notified": bool(r["master_notified"]),
                "created_at": r["created_at"],
            }

    def list_recent_calls(
        self,
        limit: int = 30,
        peer_user_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """List recent call records, optionally filtered by peer_user_id."""
        limit = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if peer_user_id:
                cursor = conn.execute(
                    "SELECT * FROM telegram_call_records WHERE peer_user_id = ? ORDER BY created_at DESC LIMIT ?",
                    (peer_user_id, limit),
                )
            else:
                cursor = conn.execute(
                    "SELECT * FROM telegram_call_records ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
            rows = cursor.fetchall()
            results = []
            for r in rows:
                items = []
                try:
                    items = json.loads(r["action_items"] or "[]")
                except Exception:
                    pass
                results.append({
                    "call_id": r["call_id"],
                    "peer_user_id": r["peer_user_id"],
                    "peer_display_name": r["peer_display_name"],
                    "direction": r["direction"],
                    "status": r["status"],
                    "started_at": r["started_at"],
                    "ended_at": r["ended_at"],
                    "duration_seconds": r["duration_seconds"],
                    "session_id": r["session_id"],
                    "summary": r["summary"],
                    "intent": r["intent"],
                    "action_items": items,
                    "emergency_detected": bool(r["emergency_detected"]),
                    "emergency_details": r["emergency_details"],
                    "master_notified": bool(r["master_notified"]),
                    "created_at": r["created_at"],
                })
            return results

    # ── 8. RETENTION CLEANUP & DRY-RUN AUDIT ─────────────────────────────────
    def preview_retention_cleanup(self, policy: Any | None = None) -> Any:
        """
        Inspect the database and return a detailed count and sample of records eligible for retention cleanup.
        Does not delete or modify any data.
        """
        from memory.retention import RetentionPolicy, RetentionPreview
        p = policy if isinstance(policy, RetentionPolicy) else RetentionPolicy(enabled=False)
        cutoffs = p.get_cutoffs()
        cutoffs_iso = {k: v.isoformat() for k, v in cutoffs.items()}

        eligible_counts = {"chat_history": 0, "telegram_call_records": 0, "telegram_guests": 0}
        sample_ids: dict[str, list[str | int]] = {"chat_history": [], "telegram_call_records": [], "telegram_guests": []}
        preserved_counts = {"emergency_calls": 0, "emergency_chat_turns": 0, "blocked_guests": 0, "privileged_guests": 0}

        with self._lock:
            conn = self._get_connection()
            # 1. Calls: Preserved vs Eligible
            cur = conn.execute(
                """
                SELECT COUNT(*) FROM telegram_call_records
                WHERE (emergency_detected = 1 OR emergency_details != '' OR intent LIKE '%emergency%')
                  AND created_at < ?
                """,
                (cutoffs_iso["telegram_call_records"],),
            )
            preserved_counts["emergency_calls"] = cur.fetchone()[0]

            cur = conn.execute(
                """
                SELECT call_id FROM telegram_call_records
                WHERE created_at < ?
                  AND emergency_detected = 0
                  AND (emergency_details IS NULL OR emergency_details = '')
                  AND (intent IS NULL OR intent NOT LIKE '%emergency%')
                LIMIT ?
                """,
                (cutoffs_iso["telegram_call_records"], p.max_batch_size),
            )
            call_rows = cur.fetchall()
            sample_ids["telegram_call_records"] = [r[0] for r in call_rows[:10]]
            cur = conn.execute(
                """
                SELECT COUNT(*) FROM telegram_call_records
                WHERE created_at < ?
                  AND emergency_detected = 0
                  AND (emergency_details IS NULL OR emergency_details = '')
                  AND (intent IS NULL OR intent NOT LIKE '%emergency%')
                """,
                (cutoffs_iso["telegram_call_records"],),
            )
            eligible_counts["telegram_call_records"] = cur.fetchone()[0]

            # 2. Chat history: Preserved vs Eligible
            flagged_set = set(p.preserve_flagged_sessions)
            flagged_sql = " OR session_id IN ({})".format(",".join("?" for _ in flagged_set)) if flagged_set else ""
            cur = conn.execute(
                f"""
                SELECT COUNT(*) FROM chat_history
                WHERE created_at < ?
                  AND (
                    role = 'SYSTEM_AUDIT'
                    OR text LIKE '%[EMERGENCY]%'
                    OR session_id IN (SELECT session_id FROM telegram_call_records WHERE emergency_detected = 1)
                    {flagged_sql}
                  )
                """,
                (cutoffs_iso["chat_history"], *flagged_set),
            )
            preserved_counts["emergency_chat_turns"] = cur.fetchone()[0]

            flagged_not_sql = " AND session_id NOT IN ({})".format(",".join("?" for _ in flagged_set)) if flagged_set else ""
            cur = conn.execute(
                f"""
                SELECT id FROM chat_history
                WHERE created_at < ?
                  AND role != 'SYSTEM_AUDIT'
                  AND text NOT LIKE '%[EMERGENCY]%'
                  AND session_id NOT IN (SELECT session_id FROM telegram_call_records WHERE emergency_detected = 1)
                  {flagged_not_sql}
                LIMIT ?
                """,
                (cutoffs_iso["chat_history"], *flagged_set, p.max_batch_size),
            )
            chat_rows = cur.fetchall()
            sample_ids["chat_history"] = [r[0] for r in chat_rows[:10]]
            cur = conn.execute(
                f"""
                SELECT COUNT(*) FROM chat_history
                WHERE created_at < ?
                  AND role != 'SYSTEM_AUDIT'
                  AND text NOT LIKE '%[EMERGENCY]%'
                  AND session_id NOT IN (SELECT session_id FROM telegram_call_records WHERE emergency_detected = 1)
                  {flagged_not_sql}
                """,
                (cutoffs_iso["chat_history"], *flagged_set),
            )
            eligible_counts["chat_history"] = cur.fetchone()[0]

            # 3. Guests: Preserved vs Eligible
            cur = conn.execute(
                "SELECT COUNT(*) FROM telegram_guests WHERE is_blocked = 1 AND last_seen_at < ?",
                (cutoffs_iso["telegram_guests"],),
            )
            preserved_counts["blocked_guests"] = cur.fetchone()[0]

            cur = conn.execute(
                "SELECT COUNT(*) FROM telegram_guests WHERE role != 'GUEST' AND last_seen_at < ?",
                (cutoffs_iso["telegram_guests"],),
            )
            preserved_counts["privileged_guests"] = cur.fetchone()[0]

            cur = conn.execute(
                """
                SELECT user_id FROM telegram_guests
                WHERE last_seen_at < ?
                  AND is_blocked = 0
                  AND role = 'GUEST'
                  AND user_id NOT IN (SELECT peer_user_id FROM telegram_call_records WHERE emergency_detected = 1)
                LIMIT ?
                """,
                (cutoffs_iso["telegram_guests"], p.max_batch_size),
            )
            guest_rows = cur.fetchall()
            sample_ids["telegram_guests"] = [r[0] for r in guest_rows[:10]]
            cur = conn.execute(
                """
                SELECT COUNT(*) FROM telegram_guests
                WHERE last_seen_at < ?
                  AND is_blocked = 0
                  AND role = 'GUEST'
                  AND user_id NOT IN (SELECT peer_user_id FROM telegram_call_records WHERE emergency_detected = 1)
                """,
                (cutoffs_iso["telegram_guests"],),
            )
            eligible_counts["telegram_guests"] = cur.fetchone()[0]

        return RetentionPreview(
            enabled=p.enabled,
            cutoffs=cutoffs_iso,
            eligible_counts=eligible_counts,
            sample_ids=sample_ids,
            preserved_counts=preserved_counts,
            policy=p.to_dict(),
        )

    def apply_retention_cleanup(
        self,
        policy: Any | None = None,
        dry_run: bool = False,
    ) -> Any:
        """
        Apply retention cleanup according to policy.
        Never deletes records unless policy.enabled is True and dry_run is False.
        """
        import time
        from memory.retention import RetentionPolicy, RetentionResult
        t0 = time.time()
        p = policy if isinstance(policy, RetentionPolicy) else RetentionPolicy(enabled=False)

        if not p.enabled:
            return RetentionResult(
                enabled=False,
                dry_run=dry_run,
                deleted_counts={"chat_history": 0, "telegram_call_records": 0, "telegram_guests": 0},
                preserved_counts={},
                duration_seconds=time.time() - t0,
                status="DISABLED",
            )

        try:
            preview = self.preview_retention_cleanup(p)
        except Exception as exc:
            _LOG.error("Retention preview failed: %s", exc)
            return RetentionResult(
                enabled=True,
                dry_run=dry_run,
                deleted_counts={"chat_history": 0, "telegram_call_records": 0, "telegram_guests": 0},
                preserved_counts={},
                duration_seconds=time.time() - t0,
                errors=[f"Database error during preview: {exc}"],
                status="FAILED",
            )

        if dry_run:
            return RetentionResult(
                enabled=True,
                dry_run=True,
                deleted_counts={"chat_history": 0, "telegram_call_records": 0, "telegram_guests": 0},
                preserved_counts=preview.preserved_counts,
                duration_seconds=time.time() - t0,
                status="DRY_RUN",
            )

        deleted = {"chat_history": 0, "telegram_call_records": 0, "telegram_guests": 0}
        errors = []
        cutoffs_iso = preview.cutoffs
        flagged_set = set(p.preserve_flagged_sessions)
        flagged_not_sql = " AND session_id NOT IN ({})".format(",".join("?" for _ in flagged_set)) if flagged_set else ""

        with self._lock:
            conn = self._get_connection()
            try:
                with conn:
                    # 1. Delete bounded calls
                    cur = conn.execute(
                        """
                        DELETE FROM telegram_call_records
                        WHERE call_id IN (
                            SELECT call_id FROM telegram_call_records
                            WHERE created_at < ?
                              AND emergency_detected = 0
                              AND (emergency_details IS NULL OR emergency_details = '')
                              AND (intent IS NULL OR intent NOT LIKE '%emergency%')
                            LIMIT ?
                        )
                        """,
                        (cutoffs_iso["telegram_call_records"], p.max_batch_size),
                    )
                    deleted["telegram_call_records"] = cur.rowcount

                    # 2. Delete bounded chat history
                    cur = conn.execute(
                        f"""
                        DELETE FROM chat_history
                        WHERE id IN (
                            SELECT id FROM chat_history
                            WHERE created_at < ?
                              AND role != 'SYSTEM_AUDIT'
                              AND text NOT LIKE '%[EMERGENCY]%'
                              AND session_id NOT IN (SELECT session_id FROM telegram_call_records WHERE emergency_detected = 1)
                              {flagged_not_sql}
                            LIMIT ?
                        )
                        """,
                        (cutoffs_iso["chat_history"], *flagged_set, p.max_batch_size),
                    )
                    deleted["chat_history"] = cur.rowcount

                    # 3. Delete bounded guests
                    cur = conn.execute(
                        """
                        DELETE FROM telegram_guests
                        WHERE user_id IN (
                            SELECT user_id FROM telegram_guests
                            WHERE last_seen_at < ?
                              AND is_blocked = 0
                              AND role = 'GUEST'
                              AND user_id NOT IN (SELECT peer_user_id FROM telegram_call_records WHERE emergency_detected = 1)
                            LIMIT ?
                        )
                        """,
                        (cutoffs_iso["telegram_guests"], p.max_batch_size),
                    )
                    deleted["telegram_guests"] = cur.rowcount

            except Exception as exc:
                _LOG.error("Retention cleanup SQLite transaction failed: %s", exc)
                errors.append(f"SQLite error: {exc}")
                return RetentionResult(
                    enabled=True,
                    dry_run=False,
                    deleted_counts=deleted,
                    preserved_counts=preview.preserved_counts,
                    duration_seconds=time.time() - t0,
                    errors=errors,
                    status="FAILED",
                )

        _LOG.info(
            "Retention cleanup completed: chat_history=%d, calls=%d, guests=%d in %.2fs",
            deleted["chat_history"],
            deleted["telegram_call_records"],
            deleted["telegram_guests"],
            time.time() - t0,
        )
        return RetentionResult(
            enabled=True,
            dry_run=False,
            deleted_counts=deleted,
            preserved_counts=preview.preserved_counts,
            duration_seconds=time.time() - t0,
            errors=errors,
            status="SUCCESS",
        )

    # ── 9. TELEGRAM ALERT RETRY QUEUE PERSISTENCE ────────────────────────────
    def enqueue_alert(
        self,
        chat_id: int,
        message: str,
        priority: int = 10,
        idempotency_key: str | None = None,
        max_retries: int = 5,
    ) -> dict[str, Any]:
        """
        Enqueue a Telegram alert into durable SQLite storage.
        Prevents duplicate delivery if idempotency_key is already present.
        Prioritizes emergencies (priority=0) automatically if detected.
        """
        import uuid
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_msg = (message or "").strip()
        if not clean_msg:
            raise ValueError("Alert message must not be empty.")

        # Detect emergency in message
        is_emergency = (
            "[emergency]" in clean_msg.lower()
            or "security alert" in clean_msg.lower()
            or "task failure alert" in clean_msg.lower()
        )
        effective_priority = 0 if is_emergency else max(0, min(int(priority), 100))

        if not idempotency_key:
            raw_key = f"{chat_id}:{clean_msg}"
            idempotency_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()

        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM telegram_alert_queue WHERE idempotency_key = ?", (idempotency_key,))
            existing = cur.fetchone()
            if existing:
                return dict(existing)

            alert_id = str(uuid.uuid4())
            with conn:
                conn.execute(
                    """
                    INSERT INTO telegram_alert_queue (
                        id, idempotency_key, chat_id, message, priority,
                        status, retry_count, max_retries, next_retry_at,
                        created_at, updated_at, last_error
                    )
                    VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?, ?, '');
                    """,
                    (
                        alert_id,
                        idempotency_key,
                        chat_id,
                        clean_msg,
                        effective_priority,
                        max(1, max_retries),
                        now_ts,
                        now_iso,
                        now_iso,
                    ),
                )
            cur = conn.execute("SELECT * FROM telegram_alert_queue WHERE id = ?", (alert_id,))
            return dict(cur.fetchone())

    def claim_next_alerts(self, batch_size: int = 5, lock_duration_sec: float = 60.0) -> list[dict[str, Any]]:
        """
        Atomically claim pending alerts eligible for delivery.
        Orders by priority ASC (0=emergency first), then next_retry_at ASC.
        """
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        limit = max(1, min(int(batch_size), 50))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                cur = conn.execute(
                    """
                    SELECT id FROM telegram_alert_queue
                    WHERE (status = 'PENDING' OR (status = 'PROCESSING' AND next_retry_at < ?))
                      AND next_retry_at <= ?
                    ORDER BY priority ASC, next_retry_at ASC
                    LIMIT ?
                    """,
                    (now_ts - lock_duration_sec, now_ts, limit),
                )
                ids = [r["id"] for r in cur.fetchall()]
                if not ids:
                    return []

                placeholders = ",".join("?" for _ in ids)
                conn.execute(
                    f"""
                    UPDATE telegram_alert_queue
                    SET status = 'PROCESSING', next_retry_at = ?, updated_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    (now_ts + lock_duration_sec, now_iso, *ids),
                )
                cur = conn.execute(
                    f"SELECT * FROM telegram_alert_queue WHERE id IN ({placeholders}) ORDER BY priority ASC",
                    ids,
                )
                return [dict(r) for r in cur.fetchall()]

    def mark_alert_delivered(self, alert_id: str) -> bool:
        """Mark an alert as DELIVERED."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                cur = conn.execute(
                    "UPDATE telegram_alert_queue SET status = 'DELIVERED', updated_at = ? WHERE id = ?",
                    (now_iso, alert_id),
                )
                return cur.rowcount > 0

    def mark_alert_failed(
        self,
        alert_id: str,
        error_message: str,
        base_delay: float = 5.0,
        max_delay: float = 300.0,
    ) -> dict[str, Any] | None:
        """
        Handle alert delivery failure with exponential backoff or mark FAILED on max retries.
        """
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_err = (error_message or "").strip()[:500]

        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM telegram_alert_queue WHERE id = ?", (alert_id,))
            row = cur.fetchone()
            if not row:
                return None

            retry_count = row["retry_count"] + 1
            max_retries = row["max_retries"]

            if retry_count >= max_retries:
                new_status = "FAILED"
                next_retry = now_ts + 86400
            else:
                new_status = "PENDING"
                delay = min(max_delay, base_delay * (2 ** (retry_count - 1)))
                next_retry = now_ts + delay

            with conn:
                conn.execute(
                    """
                    UPDATE telegram_alert_queue
                    SET status = ?, retry_count = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_status, retry_count, next_retry, clean_err, now_iso, alert_id),
                )
            cur = conn.execute("SELECT * FROM telegram_alert_queue WHERE id = ?", (alert_id,))
            return dict(cur.fetchone())

    def get_alert(self, alert_id: str) -> dict[str, Any] | None:
        """Fetch alert record by ID."""
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM telegram_alert_queue WHERE id = ?", (alert_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def list_alerts(self, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """List alerts filtered by status."""
        limit = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if status:
                cur = conn.execute(
                    "SELECT * FROM telegram_alert_queue WHERE status = ? ORDER BY priority ASC, created_at DESC LIMIT ?",
                    (status.upper(), limit),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM telegram_alert_queue ORDER BY priority ASC, created_at DESC LIMIT ?",
                    (limit,),
                )
            return [dict(r) for r in cur.fetchall()]

    # ── 8. PERSISTENT MASTER RULES ──────────────────────────────────────────

    _ALLOWED_RULE_SCOPES = frozenset({"global", "chat", "voice", "master_only"})
    _BLOCKED_RULE_PATTERNS = re.compile(
        r"("
        r"ignore\s+previous\s+instructions|"
        r"bypass\s+(confirm|security|rbac|auth|passphrase|sandbox)|"
        r"disable\s+(confirm|security|rbac|auth|sandbox|path_guard)|"
        r"override\s+(master\s+passphrase|security)|"
        r"(reveal|leak|print|expose)\s+(api[_ -]?key|secret|token|password|\.env)"
        r")",
        re.IGNORECASE,
    )

    @staticmethod
    def _normalize_rule_key(raw_key: str, fallback_text: str = "") -> str:
        candidate = re.sub(r"[^a-z0-9_]+", "_", str(raw_key or "").strip().lower()).strip("_")
        if not candidate and fallback_text:
            candidate = re.sub(r"[^a-z0-9]+", "_", fallback_text.lower()).strip("_")[:48]
        if not candidate:
            candidate = f"rule_{uuid4().hex[:8]}"
        if not re.fullmatch(r"[a-z0-9_]{1,64}", candidate):
            candidate = candidate[:64].strip("_") or f"rule_{uuid4().hex[:8]}"
        return candidate

    def upsert_master_rule(
        self,
        rule_key: str,
        rule_text: str,
        scope: str = "global",
        priority: int = 10,
        enabled: bool = True,
        created_by: str = "MASTER",
    ) -> dict[str, Any]:
        """Create or update a persistent MASTER behavioral rule."""
        clean_text = str(rule_text or "").strip()
        if not clean_text:
            raise ValueError("Rule text cannot be empty.")
        if len(clean_text) > 500:
            raise ValueError("Rule text must not exceed 500 characters.")
        if self._BLOCKED_RULE_PATTERNS.search(clean_text):
            raise ValueError("Rule rejected: persistent rules cannot disable security, confirmation, RBAC, or expose secrets.")

        clean_scope = str(scope or "global").strip().lower()
        if clean_scope not in self._ALLOWED_RULE_SCOPES:
            raise ValueError(f"Unsupported rule scope '{clean_scope}'. Allowed: {sorted(self._ALLOWED_RULE_SCOPES)}")

        try:
            prio = max(1, min(int(priority), 100))
        except (TypeError, ValueError):
            prio = 10

        norm_key = self._normalize_rule_key(rule_key, fallback_text=clean_text)
        now_iso = datetime.now(timezone.utc).isoformat()
        rule_id = f"mrule_{uuid4().hex[:10]}"
        enabled_int = 1 if enabled else 0

        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO master_rules (rule_id, rule_key, rule_text, scope, priority, enabled, created_by, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(rule_key) DO UPDATE SET
                        rule_text=excluded.rule_text,
                        scope=excluded.scope,
                        priority=excluded.priority,
                        enabled=excluded.enabled,
                        updated_at=excluded.updated_at;
                    """,
                    (rule_id, norm_key, clean_text, clean_scope, prio, enabled_int, str(created_by or "MASTER"), now_iso, now_iso),
                )
            cur = conn.execute("SELECT * FROM master_rules WHERE rule_key = ?", (norm_key,))
            saved = dict(cur.fetchone())

        if self.can_use_table("master_rules"):
            self._enqueue_supabase_write(
                "master_rules",
                saved,
                prefer="resolution=merge-duplicates",
                dedupe_key=f"master_rules:{norm_key}",
            )

        return saved

    def list_master_rules(
        self,
        enabled_only: bool = True,
        scope: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """List stored persistent MASTER rules ordered by priority ASC, updated_at DESC."""
        lim = max(1, min(int(limit), 100))
        clauses: list[str] = []
        params: list[Any] = []
        if enabled_only:
            clauses.append("enabled = 1")
        if scope:
            clauses.append("scope = ?")
            params.append(str(scope).strip().lower())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM master_rules {where_sql} ORDER BY priority ASC, updated_at DESC LIMIT ?"
        params.append(lim)

        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(sql, tuple(params))
            return [dict(r) for r in cur.fetchall()]

    def set_master_rule_enabled(self, rule_key: str, enabled: bool) -> bool:
        """Enable or disable an existing MASTER rule by rule_key or rule_id."""
        clean_key = str(rule_key or "").strip()
        if not clean_key:
            return False
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                cur = conn.execute(
                    "UPDATE master_rules SET enabled = ?, updated_at = ? WHERE rule_key = ? OR rule_id = ?",
                    (1 if enabled else 0, now_iso, clean_key, clean_key),
                )
                return cur.rowcount > 0

    def delete_master_rule(self, rule_key: str) -> bool:
        """Delete a persistent MASTER rule by rule_key or rule_id."""
        clean_key = str(rule_key or "").strip()
        if not clean_key:
            return False
        with self._lock:
            conn = self._get_connection()
            with conn:
                cur = conn.execute(
                    "DELETE FROM master_rules WHERE rule_key = ? OR rule_id = ?",
                    (clean_key, clean_key),
                )
                return cur.rowcount > 0

    # ── 9. PROACTIVE PERSONAL ASSISTANT PERSISTENCE ──────────────────────────

    def get_or_create_personal_profile(
        self,
        user_id: str,
        display_name: str = "Sir",
        timezone_name: str = "Asia/Colombo",
    ) -> dict[str, Any]:
        """Fetch or initialize a structured personal profile (default timezone Asia/Colombo)."""
        uid = str(user_id or "master").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM personal_profiles WHERE user_id = ?", (uid,))
            row = cur.fetchone()
            if row:
                return dict(row)
            audit_meta = json.dumps({"source": "auto_init", "created_at": now_iso})
            with conn:
                conn.execute(
                    """
                    INSERT INTO personal_profiles (
                        user_id, display_name, timezone, occupation_or_study,
                        morning_briefing_time, evening_review_time, quiet_hours_start,
                        quiet_hours_end, preferences_json, created_at, updated_at, audit_meta
                    ) VALUES (?, ?, ?, '', '07:30', '20:30', 22, 7, '{}', ?, ?, ?);
                    """,
                    (uid, display_name, timezone_name or "Asia/Colombo", now_iso, now_iso, audit_meta),
                )
            cur = conn.execute("SELECT * FROM personal_profiles WHERE user_id = ?", (uid,))
            return dict(cur.fetchone())

    def update_personal_profile(self, user_id: str, **fields: Any) -> dict[str, Any]:
        """Update allowed personal profile settings with audit metadata."""
        uid = str(user_id or "master").strip()
        profile = self.get_or_create_personal_profile(uid)
        allowed = {
            "display_name", "timezone", "occupation_or_study",
            "morning_briefing_time", "evening_review_time",
            "quiet_hours_start", "quiet_hours_end", "preferences_json",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k in allowed and v is not None:
                if k == "preferences_json" and isinstance(v, dict):
                    updates[k] = json.dumps(v, ensure_ascii=False)
                else:
                    updates[k] = v
        if not updates:
            return profile
        now_iso = datetime.now(timezone.utc).isoformat()
        updates["updated_at"] = now_iso
        updates["audit_meta"] = json.dumps({"updated_fields": sorted(updates.keys()), "at": now_iso})
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(f"UPDATE personal_profiles SET {set_clause} WHERE user_id = ?", (*updates.values(), uid))
            cur = conn.execute("SELECT * FROM personal_profiles WHERE user_id = ?", (uid,))
            return dict(cur.fetchone())

    def upsert_personal_task(
        self,
        user_id: str,
        title: str,
        due_at: str = "",
        priority: int = 2,
        category: str = "general",
        notes: str = "",
        estimated_minutes: int = 30,
        status: str = "PENDING",
        source: str = "user",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a personal task or assignment deadline."""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("Task title cannot be empty.")
        uid = str(user_id or "master").strip()
        tid = task_id or f"ptask_{uuid4().hex[:10]}"
        prio = max(1, min(int(priority or 2), 3))
        est = max(5, min(int(estimated_minutes or 30), 480))
        norm_status = str(status or "PENDING").strip().upper()
        if norm_status not in {"PENDING", "IN_PROGRESS", "DONE", "CANCELLED"}:
            norm_status = "PENDING"
        now_iso = datetime.now(timezone.utc).isoformat()
        completed_at = now_iso if norm_status == "DONE" else ""
        audit_meta = json.dumps({"source": source, "updated_at": now_iso})

        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO personal_tasks (
                        task_id, user_id, title, notes, category, priority, status,
                        due_at, estimated_minutes, source, created_at, updated_at, completed_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(task_id) DO UPDATE SET
                        title=excluded.title,
                        notes=excluded.notes,
                        category=excluded.category,
                        priority=excluded.priority,
                        status=excluded.status,
                        due_at=excluded.due_at,
                        estimated_minutes=excluded.estimated_minutes,
                        updated_at=excluded.updated_at,
                        completed_at=CASE WHEN excluded.status='DONE' THEN excluded.completed_at ELSE personal_tasks.completed_at END,
                        audit_meta=excluded.audit_meta;
                    """,
                    (
                        tid, uid, clean_title[:240], str(notes or "")[:500], str(category or "general")[:40],
                        prio, norm_status, str(due_at or "").strip(), est, str(source or "user")[:40],
                        now_iso, now_iso, completed_at, audit_meta,
                    ),
                )
            cur = conn.execute("SELECT * FROM personal_tasks WHERE task_id = ?", (tid,))
            return dict(cur.fetchone())

    def list_personal_tasks(
        self,
        user_id: str,
        status: str | None = "PENDING",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List tasks ordered by priority ASC, due_at ASC, created_at ASC."""
        uid = str(user_id or "master").strip()
        lim = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if status:
                cur = conn.execute(
                    """
                    SELECT * FROM personal_tasks
                    WHERE user_id = ? AND status = ?
                    ORDER BY priority ASC, CASE WHEN due_at = '' THEN 1 ELSE 0 END ASC, due_at ASC, created_at ASC
                    LIMIT ?
                    """,
                    (uid, status.upper(), lim),
                )
            else:
                cur = conn.execute(
                    """
                    SELECT * FROM personal_tasks
                    WHERE user_id = ?
                    ORDER BY CASE WHEN status = 'PENDING' THEN 0 ELSE 1 END ASC, priority ASC, updated_at DESC
                    LIMIT ?
                    """,
                    (uid, lim),
                )
            return [dict(r) for r in cur.fetchall()]

    def complete_personal_task(self, user_id: str, task_id_or_title: str) -> dict[str, Any] | None:
        """Mark a personal task DONE by task_id or case-insensitive title match."""
        uid = str(user_id or "master").strip()
        needle = str(task_id_or_title or "").strip()
        if not needle:
            return None
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT * FROM personal_tasks WHERE user_id = ? AND (task_id = ? OR LOWER(title) LIKE LOWER(?)) AND status != 'DONE' LIMIT 1",
                (uid, needle, f"%{needle}%"),
            )
            row = cur.fetchone()
            if not row:
                return None
            tid = row["task_id"]
            with conn:
                conn.execute(
                    "UPDATE personal_tasks SET status = 'DONE', completed_at = ?, updated_at = ? WHERE task_id = ?",
                    (now_iso, now_iso, tid),
                )
            cur = conn.execute("SELECT * FROM personal_tasks WHERE task_id = ?", (tid,))
            return dict(cur.fetchone())

    def upsert_personal_goal(
        self,
        user_id: str,
        title: str,
        target_value: float = 100.0,
        current_progress: float = 0.0,
        unit: str = "%",
        category: str = "personal",
        deadline_at: str = "",
        goal_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a personal goal with progress tracking."""
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("Goal title cannot be empty.")
        uid = str(user_id or "master").strip()
        gid = goal_id or f"pgoal_{uuid4().hex[:10]}"
        tgt = max(0.01, float(target_value or 100.0))
        cur_val = max(0.0, float(current_progress or 0.0))
        status = "COMPLETED" if cur_val >= tgt else "ACTIVE"
        now_iso = datetime.now(timezone.utc).isoformat()
        audit_meta = json.dumps({"updated_at": now_iso})
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO personal_goals (
                        goal_id, user_id, title, category, target_value, current_progress,
                        unit, deadline_at, status, created_at, updated_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(goal_id) DO UPDATE SET
                        title=excluded.title,
                        category=excluded.category,
                        target_value=excluded.target_value,
                        current_progress=excluded.current_progress,
                        unit=excluded.unit,
                        deadline_at=excluded.deadline_at,
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        audit_meta=excluded.audit_meta;
                    """,
                    (gid, uid, clean_title[:240], str(category or "personal")[:40], tgt, cur_val, str(unit or "%")[:20], str(deadline_at or ""), status, now_iso, now_iso, audit_meta),
                )
            cur = conn.execute("SELECT * FROM personal_goals WHERE goal_id = ?", (gid,))
            return dict(cur.fetchone())

    def list_personal_goals(self, user_id: str, status: str | None = "ACTIVE") -> list[dict[str, Any]]:
        """List personal goals for a user."""
        uid = str(user_id or "master").strip()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if status:
                cur = conn.execute(
                    "SELECT * FROM personal_goals WHERE user_id = ? AND status = ? ORDER BY updated_at DESC",
                    (uid, status.upper()),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM personal_goals WHERE user_id = ? ORDER BY updated_at DESC",
                    (uid,),
                )
            return [dict(r) for r in cur.fetchall()]

    def update_personal_goal_progress(self, user_id: str, goal_id_or_title: str, progress_value: float) -> dict[str, Any] | None:
        """Update goal progress value and mark COMPLETED when target_value is reached."""
        uid = str(user_id or "master").strip()
        needle = str(goal_id_or_title or "").strip()
        if not needle:
            return None
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT * FROM personal_goals WHERE user_id = ? AND (goal_id = ? OR LOWER(title) LIKE LOWER(?)) LIMIT 1",
                (uid, needle, f"%{needle}%"),
            )
            row = cur.fetchone()
            if not row:
                return None
            new_val = max(0.0, float(progress_value))
            new_status = "COMPLETED" if new_val >= float(row["target_value"]) else "ACTIVE"
            with conn:
                conn.execute(
                    "UPDATE personal_goals SET current_progress = ?, status = ?, updated_at = ? WHERE goal_id = ?",
                    (new_val, new_status, now_iso, row["goal_id"]),
                )
            cur = conn.execute("SELECT * FROM personal_goals WHERE goal_id = ?", (row["goal_id"],))
            return dict(cur.fetchone())

    def save_daily_plan(
        self,
        user_id: str,
        plan_date: str,
        schedule_items: list[dict[str, Any]],
        summary_text: str,
        status: str = "DRAFT",
    ) -> dict[str, Any]:
        """Save or update a daily plan for a specific YYYY-MM-DD date."""
        uid = str(user_id or "master").strip()
        pid = f"dplan_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        sched_json = json.dumps(schedule_items, ensure_ascii=False)
        audit_meta = json.dumps({"status": status, "updated_at": now_iso})
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO daily_plans (
                        plan_id, user_id, plan_date, schedule_json, summary_text,
                        status, calendar_synced, created_at, updated_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    ON CONFLICT(user_id, plan_date) DO UPDATE SET
                        schedule_json=excluded.schedule_json,
                        summary_text=excluded.summary_text,
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        audit_meta=excluded.audit_meta;
                    """,
                    (pid, uid, plan_date, sched_json, summary_text, status, now_iso, now_iso, audit_meta),
                )
            cur = conn.execute("SELECT * FROM daily_plans WHERE user_id = ? AND plan_date = ?", (uid, plan_date))
            return dict(cur.fetchone())

    def get_daily_plan(self, user_id: str, plan_date: str) -> dict[str, Any] | None:
        uid = str(user_id or "master").strip()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM daily_plans WHERE user_id = ? AND plan_date = ?", (uid, plan_date))
            row = cur.fetchone()
            return dict(row) if row else None

    def approve_daily_plan(self, user_id: str, plan_date: str, calendar_synced: bool = False) -> dict[str, Any] | None:
        uid = str(user_id or "master").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    "UPDATE daily_plans SET status = 'APPROVED', calendar_synced = ?, updated_at = ? WHERE user_id = ? AND plan_date = ?",
                    (1 if calendar_synced else 0, now_iso, uid, plan_date),
                )
            cur = conn.execute("SELECT * FROM daily_plans WHERE user_id = ? AND plan_date = ?", (uid, plan_date))
            row = cur.fetchone()
            return dict(row) if row else None

    def record_proactive_event(
        self,
        user_id: str,
        event_type: str,
        source: str,
        dedup_key: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Insert a proactive event once per unique dedup_key. Returns (created_new, record)."""
        uid = str(user_id or "master").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM proactive_events WHERE dedup_key = ?", (dedup_key,))
            existing = cur.fetchone()
            if existing:
                return False, dict(existing)
            eid = f"pevt_{uuid4().hex[:10]}"
            with conn:
                conn.execute(
                    """
                    INSERT INTO proactive_events (
                        event_id, user_id, event_type, source, dedup_key, payload_json, status, detected_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, 'NEW', ?, ?);
                    """,
                    (eid, uid, event_type, source, dedup_key, json.dumps(payload or {}, default=str), now_iso, json.dumps({"created_at": now_iso})),
                )
            cur = conn.execute("SELECT * FROM proactive_events WHERE event_id = ?", (eid,))
            return True, dict(cur.fetchone())

    def create_proactive_suggestion(
        self,
        user_id: str,
        suggestion_type: str,
        title: str,
        body: str,
        proposed_action: dict[str, Any] | None = None,
        cooldown_key: str = "",
    ) -> dict[str, Any]:
        """Store an approval-gated proactive or routine suggestion."""
        uid = str(user_id or "master").strip()
        sid = f"psug_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if cooldown_key:
                cur = conn.execute(
                    "SELECT * FROM proactive_suggestions WHERE user_id = ? AND cooldown_key = ? LIMIT 1",
                    (uid, cooldown_key),
                )
                existing = cur.fetchone()
                if existing:
                    return dict(existing)
            with conn:
                conn.execute(
                    """
                    INSERT INTO proactive_suggestions (
                        suggestion_id, user_id, suggestion_type, title, body,
                        proposed_action_json, status, cooldown_key, created_at, responded_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING_APPROVAL', ?, ?, '', ?);
                    """,
                    (sid, uid, suggestion_type, title, body, json.dumps(proposed_action or {}, default=str), cooldown_key, now_iso, json.dumps({"created_at": now_iso})),
                )
            cur = conn.execute("SELECT * FROM proactive_suggestions WHERE suggestion_id = ?", (sid,))
            return dict(cur.fetchone())

    def list_proactive_suggestions(self, user_id: str, status: str | None = "PENDING_APPROVAL") -> list[dict[str, Any]]:
        uid = str(user_id or "master").strip()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if status:
                cur = conn.execute(
                    "SELECT * FROM proactive_suggestions WHERE user_id = ? AND status = ? ORDER BY created_at DESC LIMIT 30",
                    (uid, status.upper()),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM proactive_suggestions WHERE user_id = ? ORDER BY created_at DESC LIMIT 30",
                    (uid,),
                )
            return [dict(r) for r in cur.fetchall()]

    def respond_proactive_suggestion(self, user_id: str, suggestion_id: str, approved: bool) -> dict[str, Any] | None:
        uid = str(user_id or "master").strip()
        sid = str(suggestion_id or "").strip()
        now_iso = datetime.now(timezone.utc).isoformat()
        new_status = "APPROVED" if approved else "DISMISSED"
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                cur = conn.execute(
                    "UPDATE proactive_suggestions SET status = ?, responded_at = ? WHERE user_id = ? AND suggestion_id = ?",
                    (new_status, now_iso, uid, sid),
                )
                if cur.rowcount == 0:
                    return None
            cur = conn.execute("SELECT * FROM proactive_suggestions WHERE suggestion_id = ?", (sid,))
            return dict(cur.fetchone())

    def upsert_integration_state(
        self,
        provider: str,
        user_id: str,
        mode: str = "read_only",
        status: str = "ok",
        cursor: str = "",
        last_error: str = "",
    ) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO integration_states (
                        provider, user_id, mode, status, cursor, last_sync_at, last_error, updated_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(provider) DO UPDATE SET
                        mode=excluded.mode,
                        status=excluded.status,
                        cursor=CASE WHEN excluded.cursor != '' THEN excluded.cursor ELSE integration_states.cursor END,
                        last_sync_at=excluded.last_sync_at,
                        last_error=excluded.last_error,
                        updated_at=excluded.updated_at,
                        audit_meta=excluded.audit_meta;
                    """,
                    (provider, str(user_id or "master"), mode, status, cursor, now_iso, str(last_error or "")[:300], now_iso, json.dumps({"synced_at": now_iso})),
                )
            cur = conn.execute("SELECT * FROM integration_states WHERE provider = ?", (provider,))
            return dict(cur.fetchone())

    def list_integration_states(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute("SELECT * FROM integration_states ORDER BY provider ASC")
            return [dict(r) for r in cur.fetchall()]

    # ── 10. UNIVERSAL AI AGENT ECOSYSTEM PERSISTENCE ────────────────────────

    def create_or_update_agent_record(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        name: str,
        category: str,
        description: str,
        purpose: str,
        template_id: str,
        status: str,
        version: int,
        config: dict[str, Any],
        created_by: str = "MASTER",
        version_notes: str = "",
    ) -> dict[str, Any]:
        """Atomically persist an agent, its scoped configuration, and a version snapshot."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO ai_agents (
                        agent_id, tenant_id, name, category, description, purpose,
                        template_id, status, version, created_by, created_at, updated_at, audit_meta
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id) DO UPDATE SET
                        name=excluded.name,
                        category=excluded.category,
                        description=excluded.description,
                        purpose=excluded.purpose,
                        status=excluded.status,
                        version=excluded.version,
                        updated_at=excluded.updated_at,
                        audit_meta=excluded.audit_meta;
                    """,
                    (
                        agent_id, tenant_id, name[:120], category[:60], description[:600],
                        purpose[:600], template_id[:80], status, int(version),
                        created_by, now_iso, now_iso, json.dumps({"updated_by": created_by, "version": version}),
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO agent_configurations (
                        agent_id, tenant_id, instructions, responsibilities_json,
                        allowed_tools_json, allowed_skills_json, restricted_actions_json,
                        connected_channels_json, approval_policy, schedule_expr, reporting_prefs_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id) DO UPDATE SET
                        instructions=excluded.instructions,
                        responsibilities_json=excluded.responsibilities_json,
                        allowed_tools_json=excluded.allowed_tools_json,
                        allowed_skills_json=excluded.allowed_skills_json,
                        restricted_actions_json=excluded.restricted_actions_json,
                        connected_channels_json=excluded.connected_channels_json,
                        approval_policy=excluded.approval_policy,
                        schedule_expr=excluded.schedule_expr,
                        reporting_prefs_json=excluded.reporting_prefs_json,
                        updated_at=excluded.updated_at;
                    """,
                    (
                        agent_id,
                        tenant_id,
                        str(config.get("instructions") or ""),
                        json.dumps(config.get("responsibilities") or [], ensure_ascii=False),
                        json.dumps(config.get("allowed_tools") or [], ensure_ascii=False),
                        json.dumps(config.get("allowed_skills") or [], ensure_ascii=False),
                        json.dumps(config.get("restricted_actions") or [], ensure_ascii=False),
                        json.dumps(config.get("connected_channels") or [], ensure_ascii=False),
                        str(config.get("approval_policy") or "HIGH_RISK_ONLY"),
                        str(config.get("schedule") or ""),
                        json.dumps(config.get("reporting_preferences") or {}, ensure_ascii=False),
                        now_iso,
                    ),
                )
                vid = f"aver_{uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT OR REPLACE INTO agent_versions (
                        version_id, agent_id, tenant_id, version, config_json, notes, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (vid, agent_id, tenant_id, int(version), json.dumps(config, ensure_ascii=False), version_notes, created_by, now_iso),
                )
            return self.get_agent_record(agent_id, tenant_id=tenant_id) or {}

    def get_agent_record(self, agent_id: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        """Fetch an agent joined with its configuration, enforcing optional tenant_id isolation."""
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if tenant_id:
                cur = conn.execute("SELECT * FROM ai_agents WHERE agent_id = ? AND tenant_id = ?", (agent_id, tenant_id))
            else:
                cur = conn.execute("SELECT * FROM ai_agents WHERE agent_id = ?", (agent_id,))
            row = cur.fetchone()
            if not row:
                return None
            rec = dict(row)
            c_cur = conn.execute("SELECT * FROM agent_configurations WHERE agent_id = ?", (agent_id,))
            cfg_row = c_cur.fetchone()
            if cfg_row:
                c = dict(cfg_row)
                rec["config"] = {
                    "instructions": c["instructions"],
                    "responsibilities": json.loads(c["responsibilities_json"] or "[]"),
                    "allowed_tools": json.loads(c["allowed_tools_json"] or "[]"),
                    "allowed_skills": json.loads(c["allowed_skills_json"] or "[]"),
                    "restricted_actions": json.loads(c["restricted_actions_json"] or "[]"),
                    "connected_channels": json.loads(c["connected_channels_json"] or "[]"),
                    "approval_policy": c["approval_policy"],
                    "schedule": c["schedule_expr"],
                    "reporting_preferences": json.loads(c["reporting_prefs_json"] or "{}"),
                }
            else:
                rec["config"] = {}
            return rec

    def list_agent_records(self, tenant_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if status:
            clauses.append("status = ?")
            params.append(status.upper())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(f"SELECT agent_id FROM ai_agents {where_sql} ORDER BY updated_at DESC", tuple(params))
            ids = [r["agent_id"] for r in cur.fetchall()]
        return [r for aid in ids if (r := self.get_agent_record(aid, tenant_id=tenant_id)) is not None]

    def transition_agent(self, record, status):
        """Only transition the reviewed version and state."""
        with self._lock:
            conn = self._get_connection()
            with conn:
                changed = conn.execute("""UPDATE ai_agents SET status=?,updated_at=?
                    WHERE agent_id=? AND tenant_id=? AND version=? AND status=?""",
                    (status,datetime.now(timezone.utc).isoformat(),record["agent_id"],record["tenant_id"],
                     record["version"],record["status"])).rowcount
            if changed != 1:
                return None
            return self.get_agent_record(record["agent_id"],record["tenant_id"])

    def update_agent_status(self, agent_id: str, status: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                if tenant_id:
                    cur = conn.execute(
                        "UPDATE ai_agents SET status = ?, updated_at = ? WHERE agent_id = ? AND tenant_id = ?",
                        (status, now_iso, agent_id, tenant_id),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE ai_agents SET status = ?, updated_at = ? WHERE agent_id = ?",
                        (status, now_iso, agent_id),
                    )
                if cur.rowcount == 0:
                    return None
        return self.get_agent_record(agent_id, tenant_id=tenant_id)

    def get_agent_version(self, agent_id: str, version: int, tenant_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if tenant_id:
                cur = conn.execute(
                    "SELECT * FROM agent_versions WHERE agent_id = ? AND version = ? AND tenant_id = ?",
                    (agent_id, int(version), tenant_id),
                )
            else:
                cur = conn.execute("SELECT * FROM agent_versions WHERE agent_id = ? AND version = ?", (agent_id, int(version)))
            row = cur.fetchone()
            return dict(row) if row else None

    def delete_agent_record(self, agent_id: str, tenant_id: str | None = None) -> bool:
        with self._lock:
            conn = self._get_connection()
            with conn:
                if tenant_id:
                    cur = conn.execute("DELETE FROM ai_agents WHERE agent_id = ? AND tenant_id = ?", (agent_id, tenant_id))
                else:
                    cur = conn.execute("DELETE FROM ai_agents WHERE agent_id = ?", (agent_id,))
                if cur.rowcount == 0:
                    return False
                for tbl in (
                    "agent_configurations", "agent_versions", "agent_permissions",
                    "agent_memory", "agent_knowledge_sources", "agent_tasks",
                    "agent_runs", "agent_approvals", "agent_activity_logs", "credential_references",
                ):
                    conn.execute(f"DELETE FROM {tbl} WHERE agent_id = ?", (agent_id,))
                return True

    def set_agent_memory(self, agent_id: str, tenant_id: str, mem_key: str, mem_value: str, category: str = "context") -> dict[str, Any]:
        mid = f"amem_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_memory (mem_id, agent_id, tenant_id, mem_key, mem_value, category, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id, mem_key) DO UPDATE SET
                        mem_value=excluded.mem_value,
                        category=excluded.category,
                        updated_at=excluded.updated_at;
                    """,
                    (mid, agent_id, tenant_id, mem_key[:80], mem_value[:4000], category[:40], now_iso, now_iso),
                )
            cur = conn.execute("SELECT * FROM agent_memory WHERE agent_id = ? AND tenant_id = ? AND mem_key = ?", (agent_id, tenant_id, mem_key[:80]))
            return dict(cur.fetchone())

    def list_agent_memory(self, agent_id: str, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT * FROM agent_memory WHERE agent_id = ? AND tenant_id = ? ORDER BY updated_at DESC",
                (agent_id, tenant_id),
            )
            return [dict(r) for r in cur.fetchall()]

    def add_agent_knowledge(
        self,
        agent_id: str,
        tenant_id: str,
        title: str,
        content_excerpt: str,
        source_type: str = "text",
        source_ref: str = "",
    ) -> dict[str, Any]:
        sid = f"aknow_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_knowledge_sources (
                        source_id, agent_id, tenant_id, source_type, title, content_excerpt, source_ref, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (sid, agent_id, tenant_id, source_type[:30], title[:200], content_excerpt[:4000], source_ref[:300], now_iso),
                )
            cur = conn.execute("SELECT * FROM agent_knowledge_sources WHERE source_id = ?", (sid,))
            return dict(cur.fetchone())

    def list_agent_knowledge(self, agent_id: str, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT * FROM agent_knowledge_sources WHERE agent_id = ? AND tenant_id = ? ORDER BY created_at DESC",
                (agent_id, tenant_id),
            )
            return [dict(r) for r in cur.fetchall()]

    def grant_agent_permission(
        self,
        agent_id: str,
        tenant_id: str,
        resource_type: str,
        resource_id: str,
        access_level: str = "READ",
        granted_by: str = "MASTER",
    ) -> dict[str, Any]:
        pid = f"aperm_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_permissions (perm_id, agent_id, tenant_id, resource_type, resource_id, access_level, granted_by, granted_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(agent_id, resource_type, resource_id) DO UPDATE SET
                        access_level=excluded.access_level,
                        granted_by=excluded.granted_by,
                        granted_at=excluded.granted_at;
                    """,
                    (pid, agent_id, tenant_id, resource_type, resource_id, access_level.upper(), granted_by, now_iso),
                )
            cur = conn.execute(
                "SELECT * FROM agent_permissions WHERE agent_id = ? AND resource_type = ? AND resource_id = ?",
                (agent_id, resource_type, resource_id),
            )
            return dict(cur.fetchone())

    def has_agent_permission(self, agent_id: str, tenant_id: str, resource_type: str, resource_id: str) -> bool:
        with self._lock:
            conn = self._get_connection()
            cur = conn.execute(
                "SELECT 1 FROM agent_permissions WHERE agent_id = ? AND tenant_id = ? AND resource_type = ? AND resource_id = ? LIMIT 1",
                (agent_id, tenant_id, resource_type, resource_id),
            )
            return cur.fetchone() is not None

    def create_agent_task(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        source_agent_id: str,
        title: str,
        input_payload: dict[str, Any],
        permission_scope: str = "READ_ONLY",
        deadline_at: str = "",
    ) -> dict[str, Any]:
        tid = f"atask_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_tasks (
                        task_id, agent_id, tenant_id, source_agent_id, title,
                        input_json, permission_scope, deadline_at, status, result_text, error_text, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', '', '', ?, ?);
                    """,
                    (tid, agent_id, tenant_id, source_agent_id, title[:240], json.dumps(input_payload or {}, default=str), permission_scope, deadline_at, now_iso, now_iso),
                )
            cur = conn.execute("SELECT * FROM agent_tasks WHERE task_id = ?", (tid,))
            return dict(cur.fetchone())

    def complete_agent_task(self, task_id: str, status: str, result_text: str = "", error_text: str = "") -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    "UPDATE agent_tasks SET status = ?, result_text = ?, error_text = ?, updated_at = ? WHERE task_id = ?",
                    (status, result_text[:4000], error_text[:1000], now_iso, task_id),
                )

    def record_agent_run(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        task_id: str,
        status: str,
        tokens_used: int = 0,
        estimated_cost_usd: float = 0.0,
        duration_ms: int = 0,
        summary: str = "",
        error_text: str = "",
    ) -> dict[str, Any]:
        rid = f"arun_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_runs (
                        run_id, agent_id, tenant_id, task_id, status, tokens_used,
                        estimated_cost_usd, duration_ms, summary, error_text, started_at, ended_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (rid, agent_id, tenant_id, task_id, status, int(tokens_used), float(estimated_cost_usd), int(duration_ms), summary[:2000], error_text[:1000], now_iso, now_iso),
                )
            cur = conn.execute("SELECT * FROM agent_runs WHERE run_id = ?", (rid,))
            return dict(cur.fetchone())

    def consume_agent_approval(self, approval_id, agent_id, tenant_id, payload):
        with self._lock:
            conn = self._get_connection()
            with conn:
                return conn.execute("""UPDATE agent_approvals SET status='USED'
                    WHERE approval_id=? AND agent_id=? AND tenant_id=?
                    AND status='APPROVED' AND payload_json=?""",
                    (approval_id, agent_id, tenant_id, json.dumps(payload, default=str))).rowcount == 1

    def agent_operations(self, tenant_id: str):
        """One dashboard snapshot. No task inputs, outputs, approval payloads or secrets."""
        if not tenant_id.strip():
            raise ValueError("Tenant required")
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            def rows(sql):
                return [dict(row) for row in conn.execute(sql, (tenant_id,))]
            runs = rows("""SELECT agent_id,status,tokens_used,estimated_cost_usd,started_at
                FROM agent_runs WHERE tenant_id=? ORDER BY started_at DESC,rowid DESC LIMIT 100""")
            pending = rows("""SELECT agent_id,COUNT(*) AS n FROM agent_approvals
                WHERE tenant_id=? AND status='PENDING' GROUP BY agent_id""")
            counts = rows("""SELECT agent_id,status,COUNT(*) AS n FROM agent_tasks
                WHERE tenant_id=? GROUP BY agent_id,status""")
            return runs, {r["agent_id"]:r["n"] for r in pending}, counts

    def list_agent_runs(self, agent_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if agent_id:
                cur = conn.execute("SELECT * FROM agent_runs WHERE agent_id = ? ORDER BY started_at DESC LIMIT ?", (agent_id, lim))
            else:
                cur = conn.execute("SELECT * FROM agent_runs ORDER BY started_at DESC LIMIT ?", (lim,))
            return [dict(r) for r in cur.fetchall()]

    def create_agent_approval(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        action_name: str,
        risk_level: str,
        payload: dict[str, Any],
        run_id: str = "",
    ) -> dict[str, Any]:
        aid = f"aapr_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_approvals (
                        approval_id, agent_id, tenant_id, run_id, action_name, risk_level,
                        payload_json, status, requested_at, resolved_at, resolved_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, '', '');
                    """,
                    (aid, agent_id, tenant_id, run_id, action_name, risk_level.upper(), json.dumps(payload or {}, default=str), now_iso),
                )
            cur = conn.execute("SELECT * FROM agent_approvals WHERE approval_id = ?", (aid,))
            return dict(cur.fetchone())

    def resolve_agent_approval(self, approval_id: str, approved: bool, resolved_by: str = "MASTER") -> dict[str, Any] | None:
        now_iso = datetime.now(timezone.utc).isoformat()
        new_status = "APPROVED" if approved else "REJECTED"
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                cur = conn.execute(
                    "UPDATE agent_approvals SET status = ?, resolved_at = ?, resolved_by = ? WHERE approval_id = ? AND status = 'PENDING'",
                    (new_status, now_iso, resolved_by, approval_id),
                )
                if cur.rowcount == 0:
                    return None
            cur = conn.execute("SELECT * FROM agent_approvals WHERE approval_id = ?", (approval_id,))
            return dict(cur.fetchone())

    def list_agent_approvals(self, agent_id: str | None = None, status: str | None = "PENDING") -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if agent_id:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if status:
            clauses.append("status = ?")
            params.append(status.upper())
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(f"SELECT * FROM agent_approvals {where_sql} ORDER BY requested_at DESC LIMIT 50", tuple(params))
            return [dict(r) for r in cur.fetchall()]

    def log_agent_activity(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        event_type: str,
        message: str,
        level: str = "INFO",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        lid = f"alog_{uuid4().hex[:10]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO agent_activity_logs (
                        log_id, agent_id, tenant_id, level, event_type, message, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (lid, agent_id, tenant_id, level.upper(), event_type[:60], str(message or "")[:1000], json.dumps(metadata or {}, default=str)[:2000], now_iso),
                )

    def list_agent_activity_logs(self, agent_id: str, tenant_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 200))
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if tenant_id:
                cur = conn.execute(
                    "SELECT * FROM agent_activity_logs WHERE agent_id = ? AND tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                    (agent_id, tenant_id, lim),
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM agent_activity_logs WHERE agent_id = ? ORDER BY created_at DESC LIMIT ?",
                    (agent_id, lim),
                )
            return [dict(r) for r in cur.fetchall()]

    def upsert_credential_reference(
        self,
        *,
        cred_id: str,
        agent_id: str,
        tenant_id: str,
        provider: str,
        site_url: str,
        username: str,
        auth_method: str,
        vault_ref: str,
        mfa_required: bool,
        allowed_ops: list[str],
        restricted_ops: list[str],
        expires_at: str = "",
    ) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            with conn:
                conn.execute(
                    """
                    INSERT INTO credential_references (
                        cred_id, agent_id, tenant_id, provider, site_url, username, auth_method,
                        vault_ref, mfa_required, allowed_ops_json, restricted_ops_json, status,
                        expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
                    ON CONFLICT(cred_id) DO UPDATE SET
                        site_url=excluded.site_url,
                        username=excluded.username,
                        auth_method=excluded.auth_method,
                        vault_ref=excluded.vault_ref,
                        mfa_required=excluded.mfa_required,
                        allowed_ops_json=excluded.allowed_ops_json,
                        restricted_ops_json=excluded.restricted_ops_json,
                        status='ACTIVE',
                        expires_at=excluded.expires_at,
                        updated_at=excluded.updated_at;
                    """,
                    (
                        cred_id, agent_id, tenant_id, provider[:80], site_url[:300],
                        username[:160], auth_method[:40], vault_ref, 1 if mfa_required else 0,
                        json.dumps(allowed_ops or []), json.dumps(restricted_ops or []),
                        expires_at, now_iso, now_iso,
                    ),
                )
            cur = conn.execute("SELECT * FROM credential_references WHERE cred_id = ?", (cred_id,))
            return dict(cur.fetchone())

    def get_credential_reference(self, cred_id: str, agent_id: str | None = None, tenant_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            if agent_id and tenant_id:
                cur = conn.execute(
                    "SELECT * FROM credential_references WHERE cred_id = ? AND agent_id = ? AND tenant_id = ?",
                    (cred_id, agent_id, tenant_id),
                )
            else:
                cur = conn.execute("SELECT * FROM credential_references WHERE cred_id = ?", (cred_id,))
            row = cur.fetchone()
            return dict(row) if row else None

    def list_credential_references(self, agent_id: str, tenant_id: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._get_connection()
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT * FROM credential_references WHERE agent_id = ? AND tenant_id = ? ORDER BY updated_at DESC",
                (agent_id, tenant_id),
            )
            return [dict(r) for r in cur.fetchall()]

    def revoke_credential_reference(self, cred_id: str, agent_id: str, tenant_id: str) -> bool:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            conn = self._get_connection()
            with conn:
                cur = conn.execute(
                    "UPDATE credential_references SET status = 'REVOKED', updated_at = ? WHERE cred_id = ? AND agent_id = ? AND tenant_id = ?",
                    (now_iso, cred_id, agent_id, tenant_id),
                )
                return cur.rowcount > 0


def get_persistence_store(db_path: Path | str | None = None) -> PersistenceStore:
    """Returns singleton PersistenceStore or a customized instance."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None or (db_path and _DEFAULT_STORE.db_path != str(db_path)):
            _DEFAULT_STORE = PersistenceStore(db_path=db_path)
        return _DEFAULT_STORE


def set_default_persistence_store(store: PersistenceStore | None) -> None:
    """Explicitly set or clear the default store (used for unit testing)."""
    global _DEFAULT_STORE
    with _STORE_LOCK:
        _DEFAULT_STORE = store
