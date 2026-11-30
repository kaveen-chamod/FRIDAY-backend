"""Proactive Scheduler & Contextual Reminder Subsystem for F.R.I.D.A.Y.

Handles time-based reminders, task scheduling, repeat intervals,
and proactive talk-back over live WebSockets and Telegram.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

_LOG = logging.getLogger("friday.scheduler")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = PROJECT_ROOT / "config" / "tasks.db"

_ACTIVE_SCHEDULER: SchedulerService | None = None
_TURN_USER_TEXT: ContextVar[str] = ContextVar("friday_turn_user_text", default="")


def enter_turn_user_text(text: str) -> Any:
    return _TURN_USER_TEXT.set(str(text or ""))


def leave_turn_user_text(token: Any) -> None:
    try:
        _TURN_USER_TEXT.reset(token)
    except Exception:
        pass


def current_turn_user_text() -> str:
    return _TURN_USER_TEXT.get()


def get_user_timezone() -> Any:
    """Resolve user timezone from environment or system local, defaulting to Asia/Colombo (UTC+5:30)."""
    raw = (
        os.getenv("FRIDAY_TIMEZONE")
        or os.getenv("USER_TIMEZONE")
        or os.getenv("TIMEZONE")
        or ""
    ).strip()
    if raw:
        try:
            import zoneinfo
            return zoneinfo.ZoneInfo(raw)
        except Exception:
            pass

        known = {
            "Asia/Colombo": timedelta(hours=5, minutes=30),
            "Sri Lanka Standard Time": timedelta(hours=5, minutes=30),
            "Asia/Kolkata": timedelta(hours=5, minutes=30),
            "UTC": timedelta(0),
        }
        if raw in known:
            return timezone(known[raw], name=raw)

    try:
        local_tz = datetime.now().astimezone().tzinfo
        if local_tz is not None:
            return local_tz
    except Exception:
        pass
    return timezone(timedelta(hours=5, minutes=30), name="Asia/Colombo")


def parse_time_expression(expr: str, now: datetime | None = None) -> datetime:
    """Parse relative, absolute, English, Sinhala, or ISO time expression into UTC datetime.
    
    Temporal grounding is anchored in the user's local timezone (Asia/Colombo by default),
    or the caller-provided reference timezone when now is explicitly provided.
    """
    user_tz = get_user_timezone()
    if now is None:
        now = datetime.now(user_tz)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=user_tz)

    expr = str(expr).strip()
    if not expr:
        raise ValueError("Time expression cannot be empty.")

    # 1. ISO 8601 string parsing
    try:
        dt = datetime.fromisoformat(expr)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=now.tzinfo or user_tz)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # 2. Relative offsets (English & Sinhala)
    # Pattern A: Number before unit (e.g., "in 10 minutes", "10 mins", "1 hour", "30 seconds")
    rel_a = re.search(
        r"(?:in\s+|after\s+|තව\s+)?(\d+)\s*(minutes?|mins?|min|hours?|hrs?|hr|seconds?|secs?|sec|days?|weeks?|විනාඩි|පැය|තත්පර|දවස්|සති)(?:කින්)?",
        expr,
        re.IGNORECASE,
    )
    # Pattern B: Unit before number in Sinhala (e.g., "තව විනාඩි 10කින්", "විනාඩි 10", "පැය 2කින්")
    rel_b = re.search(
        r"(?:in\s+|after\s+|තව\s+)?(minutes?|mins?|min|hours?|hrs?|hr|seconds?|secs?|sec|days?|weeks?|විනාඩි|පැය|තත්පර|දවස්|සති)\s*(\d+)(?:කින්)?",
        expr,
        re.IGNORECASE,
    )

    rel_match = rel_a or rel_b
    if rel_match:
        if rel_a:
            qty = int(rel_a.group(1))
            unit = rel_a.group(2).lower()
        else:
            unit = rel_b.group(1).lower()
            qty = int(rel_b.group(2))

        target = now
        if unit in {"minute", "minutes", "min", "mins", "විනාඩි"}:
            target = now + timedelta(minutes=qty)
        elif unit in {"hour", "hours", "hr", "hrs", "පැය"}:
            target = now + timedelta(hours=qty)
        elif unit in {"second", "seconds", "sec", "secs", "තත්පර"}:
            target = now + timedelta(seconds=qty)
        elif unit in {"day", "days", "දවස්"}:
            target = now + timedelta(days=qty)
        elif unit in {"week", "weeks", "සති"}:
            target = now + timedelta(weeks=qty)
        return target.astimezone(timezone.utc)

    # 3. Day offsets (e.g., 'හෙට' = tomorrow, 'අනිද්දා' = day after tomorrow)
    day_offset = 0
    if re.search(r"\b(?:tomorrow)\b|හෙට", expr, re.IGNORECASE):
        day_offset = 1
    elif re.search(r"\b(?:day after tomorrow)\b|අනිද්දා", expr, re.IGNORECASE):
        day_offset = 2

    # 4. Absolute time: "4 PM", "4:30 PM", "16:00", "7:20 ට", "2.24Am", "හවස 4ට", "උදේ 8ට", "රෑ 9:30"
    is_pm = bool(re.search(r"(?<![a-z])(?:pm|p\.m\.)\b|\b(?:afternoon|evening|tonight|night)\b|හවස|සවස|රෑ|රාත්‍රී|දවල්", expr, re.IGNORECASE))
    is_am = bool(re.search(r"(?<![a-z])(?:am|a\.m\.)\b|\b(?:morning)\b|උදේ|උදෑසන|පාන්දර", expr, re.IGNORECASE))

    time_match = re.search(r"(\d{1,2})(?:[:.](\d{1,2}))?", expr)
    if time_match:
        hours = int(time_match.group(1))
        minutes = int(time_match.group(2)) if time_match.group(2) else 0
        if hours > 23 or minutes > 59:
            raise ValueError(f"Invalid clock time in '{expr}'.")

        if is_pm and hours < 12:
            hours += 12
        elif is_am and hours == 12:
            hours = 0
        elif not is_pm and not is_am:
            # Conversational AM/PM disambiguation:
            if hours < 12:
                if now.hour >= 12:
                    # Current local time is afternoon/evening: check if hours+12 is upcoming today
                    cand_pm = now.replace(hour=hours + 12, minute=minutes, second=0, microsecond=0)
                    if cand_pm > now or day_offset > 0:
                        hours += 12
                else:
                    # Current local time is morning: if hours:minutes already passed today, assume PM
                    cand_am = now.replace(hour=hours, minute=minutes, second=0, microsecond=0)
                    if cand_am <= now and day_offset == 0:
                        cand_pm = now.replace(hour=hours + 12, minute=minutes, second=0, microsecond=0)
                        if cand_pm > now:
                            hours += 12

        base_date = now + timedelta(days=day_offset)
        target = base_date.replace(hour=hours, minute=minutes, second=0, microsecond=0)

        # If day_offset == 0 and target time has already passed today, advance to tomorrow
        if day_offset == 0 and target <= now:
            target += timedelta(days=1)

        return target.astimezone(timezone.utc)

    raise ValueError(
        f"Could not parse time expression: '{expr}'. "
        "Expected formats like '4 PM', 'in 10 minutes', '7:20 ට', 'හවස 4ට', 'තව විනාඩි 10කින්', or an ISO timestamp."
    )


_IMMEDIATE_CALL_RE = re.compile(
    r"(?:\bcall\s+me\s+(?:right\s+)?now\b|\bright\s+now\b|\bimmediately\b|දැන්ම|මේ\s*දැන්)",
    re.IGNORECASE,
)
_REL_CALL_DELAY_RE = re.compile(
    r"(?:(?:\b(?:in|after)\s+|තව\s+)(\d+\s*(?:minutes?|mins?|min|hours?|hrs?|hr|seconds?|secs?|sec|විනාඩි|පැය|තත්පර)(?:කින්)?)|"
    r"තව\s+(?:විනාඩි|පැය|තත්පර)\s*\d+(?:කින්)?)",
    re.IGNORECASE,
)
_CLOCK_CORE = (
    r"(?:(?:අද|හෙට|අනිද්දා|tomorrow)\s+)?"
    r"(?:(?:හවස|සවස|උදේ|උදෑසන|පාන්දර|රෑ|රාත්‍රී|morning|evening|afternoon|tonight|night)\s+)?"
    r"(?:\d{1,2}[:.]\d{1,2}(?:\s*(?:am|pm|a\.m\.|p\.m\.))?|(?<![.:0-9])\d{1,2}\s*(?:am|pm|a\.m\.|p\.m\.))"
)
_SINHALA_CALL_TIME_RE = re.compile(
    rf"({_CLOCK_CORE})\s*(?:ට|වෙලාවට|වෙද්දි|වෙද්දී)\s*(?:මට\s*|ඔයා\s*)?(?:.*?\bcall\b|.*?කෝල්|.*?ඇමතුම)?",
    re.IGNORECASE,
)
_ENGLISH_CALL_AT_RE = re.compile(
    rf"(?:\b(?:call|ring|wake)\b[^.!?\n]{{0,40}}?\b(?:at|for|around|@)\s*({_CLOCK_CORE})|"
    rf"\b(?:at|for)\s*({_CLOCK_CORE})\s*[^.!?\n]{{0,30}}?\b(?:call|ring|wake)\b)",
    re.IGNORECASE,
)


def extract_call_schedule_expression(user_text: str, purpose: str = "") -> str:
    """
    Deterministically detect an omitted scheduled call time from the active user utterance
    (e.g. 'මට 2.44 Am ට කෝල් එකක් අරගෙන...') so future calls are never dialed immediately.
    Returns '' for explicit immediate requests ('call me now' / 'දැන්ම කෝල්').
    """
    for source, require_call_link in ((str(user_text or "").strip(), True), (str(purpose or "").strip(), False)):
        if not source:
            continue
        if _IMMEDIATE_CALL_RE.search(source):
            return ""

        m_rel = _REL_CALL_DELAY_RE.search(source)
        if m_rel:
            candidate = m_rel.group(0).strip()
            try:
                parse_time_expression(candidate)
                return candidate
            except Exception:
                pass

        for pat in (_ENGLISH_CALL_AT_RE, _SINHALA_CALL_TIME_RE):
            for m in pat.finditer(source):
                matched_time = next((g for g in m.groups() if g), "").strip()
                if not matched_time:
                    continue
                if require_call_link:
                    tail_slice = source[m.start(): min(len(source), m.end() + 45)]
                    has_call_nearby = bool(
                        re.search(r"කෝල්|ඇමතුම|\bcall\b|\bring\b|\bwake\b", source, re.IGNORECASE)
                    )
                    looks_like_event_only = bool(
                        re.search(r"ට\s+තියෙන\s+(?:meeting|class|ක්ලාස්)", tail_slice, re.IGNORECASE)
                    )
                    if not has_call_nearby or looks_like_event_only:
                        continue
                try:
                    parse_time_expression(matched_time)
                    return matched_time
                except Exception:
                    continue
    return ""


def compute_next_trigger(current_trigger_iso: str, repeat_interval: str) -> str:
    """Calculate the next trigger ISO timestamp based on repeat interval."""
    try:
        base_dt = datetime.fromisoformat(current_trigger_iso)
    except ValueError:
        base_dt = datetime.now(timezone.utc)

    interval = str(repeat_interval).strip().lower()
    if interval in {"daily", "day", "24h", "1d"}:
        next_dt = base_dt + timedelta(days=1)
    elif interval in {"hourly", "hour", "1h"}:
        next_dt = base_dt + timedelta(hours=1)
    elif interval in {"weekly", "week", "7d"}:
        next_dt = base_dt + timedelta(weeks=1)
    elif re.match(r"^\d+m(?:in(?:ute)?s?)?$", interval):
        mins = int(re.match(r"^(\d+)", interval).group(1))
        next_dt = base_dt + timedelta(minutes=mins)
    elif re.match(r"^\d+h(?:(?:ou)?rs?)?$", interval):
        hrs = int(re.match(r"^(\d+)", interval).group(1))
        next_dt = base_dt + timedelta(hours=hrs)
    elif re.match(r"^\d+s(?:ec(?:ond)?s?)?$", interval):
        secs = int(re.match(r"^(\d+)", interval).group(1))
        next_dt = base_dt + timedelta(seconds=secs)
    elif interval.isdigit():
        secs = int(interval)
        next_dt = base_dt + timedelta(seconds=secs)
    else:
        next_dt = base_dt + timedelta(days=1)

    return next_dt.isoformat()


def _scheduled_call_payload(
    schedule_id: str,
    req_id: str,
    caller_user_id: int,
    target_user_id: int,
    purpose: str,
    trigger_time: str,
) -> bytes:
    return (
        f"{schedule_id}|{req_id}|{caller_user_id}|{target_user_id}|"
        f"{purpose}|{trigger_time}"
    ).encode("utf-8")


def _sign_scheduled_call(
    schedule_id: str,
    req_id: str,
    caller_user_id: int,
    target_user_id: int,
    purpose: str,
    trigger_time: str,
) -> str:
    from app import access_control
    secret = access_control.load_speaker_signing_secret().encode("utf-8")
    msg = _scheduled_call_payload(
        schedule_id, req_id, caller_user_id, target_user_id, purpose, trigger_time
    )
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _verify_scheduled_call(record: dict[str, Any]) -> bool:
    try:
        expected = _sign_scheduled_call(
            str(record["schedule_id"]),
            str(record["req_id"]),
            int(record["caller_user_id"]),
            int(record["target_user_id"]),
            str(record["purpose"]),
            str(record["trigger_time"]),
        )
        return hmac.compare_digest(expected, str(record.get("signature") or ""))
    except Exception:
        return False


def _automated_task_payload(
    auto_id: str,
    caller_user_id: int,
    task_instruction: str,
    trigger_time: str,
    repeat_interval: str | None,
    stop_when_triggered: bool,
) -> bytes:
    return (
        f"auto|{auto_id}|{caller_user_id}|{task_instruction}|"
        f"{trigger_time}|{repeat_interval or ''}|{int(bool(stop_when_triggered))}"
    ).encode("utf-8")


def _sign_automated_task(
    auto_id: str,
    caller_user_id: int,
    task_instruction: str,
    trigger_time: str,
    repeat_interval: str | None,
    stop_when_triggered: bool,
) -> str:
    from app import access_control
    secret = access_control.load_speaker_signing_secret().encode("utf-8")
    msg = _automated_task_payload(
        auto_id,
        caller_user_id,
        task_instruction,
        trigger_time,
        repeat_interval,
        stop_when_triggered,
    )
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _verify_automated_task(record: dict[str, Any]) -> bool:
    try:
        expected = _sign_automated_task(
            str(record["auto_id"]),
            int(record["caller_user_id"]),
            str(record["task_instruction"]),
            str(record["trigger_time"]),
            record.get("repeat_interval"),
            bool(record.get("stop_when_triggered", 1)),
        )
        return hmac.compare_digest(expected, str(record.get("signature") or ""))
    except Exception:
        return False


class TaskStore:
    """Storage manager for tasks_db with Supabase REST API & resilient local SQLite fallback."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        from memory.persistence import resolve_supabase_credentials
        url, key, reason = resolve_supabase_credentials()
        self.supabase_url = url
        self.supabase_key = key
        self.credential_status = reason
        self.last_error: Exception | None = None
        self.last_error_details: dict[str, Any] | None = None
        self.db_path = str(db_path or DEFAULT_DB_PATH)
        self._mem_conn: sqlite3.Connection | None = None
        self._init_sqlite()

    def get_headers(
        self,
        include_content_type: bool = False,
        prefer: str | None = None,
    ) -> dict[str, str]:
        """Generate consistent HTTP headers using the centralized persistence helper."""
        from memory.persistence import get_supabase_headers
        return get_supabase_headers(
            self.supabase_key,
            include_content_type=include_content_type,
            prefer=prefer,
        )

    def _get_connection(self) -> sqlite3.Connection:
        if self.db_path == ":memory:":
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(":memory:")
            return self._mem_conn
        return sqlite3.connect(self.db_path)

    def _init_sqlite(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks_db (
                    task_id TEXT PRIMARY KEY,
                    trigger_time TEXT NOT NULL,
                    task_description TEXT NOT NULL,
                    is_completed BOOLEAN NOT NULL DEFAULT 0,
                    repeat_interval TEXT,
                    created_at TEXT NOT NULL,
                    status TEXT DEFAULT 'pending',
                    last_dispatched_at TEXT,
                    delivery_count INTEGER DEFAULT 0
                );
                """
            )
            # Safe migration for existing schemas
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks_db);").fetchall()}
            if "status" not in cols:
                conn.execute("ALTER TABLE tasks_db ADD COLUMN status TEXT DEFAULT 'pending';")
            if "last_dispatched_at" not in cols:
                conn.execute("ALTER TABLE tasks_db ADD COLUMN last_dispatched_at TEXT;")
            if "delivery_count" not in cols:
                conn.execute("ALTER TABLE tasks_db ADD COLUMN delivery_count INTEGER DEFAULT 0;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_calls (
                    schedule_id TEXT PRIMARY KEY,
                    req_id TEXT NOT NULL,
                    caller_user_id INTEGER NOT NULL,
                    target_user_id INTEGER NOT NULL,
                    purpose TEXT NOT NULL,
                    trigger_time TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending_confirm',
                    created_at TEXT NOT NULL,
                    last_attempt_at TEXT,
                    error_message TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS automated_tasks (
                    auto_id TEXT PRIMARY KEY,
                    caller_user_id INTEGER NOT NULL,
                    task_instruction TEXT NOT NULL,
                    trigger_time TEXT NOT NULL,
                    repeat_interval TEXT,
                    stop_when_triggered INTEGER NOT NULL DEFAULT 1,
                    remaining_runs INTEGER NOT NULL DEFAULT 1,
                    signature TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    last_run_at TEXT,
                    last_result TEXT
                );
                """
            )

    @property
    def has_supabase(self) -> bool:
        try:
            is_default = Path(self.db_path).resolve() == Path(DEFAULT_DB_PATH).resolve()
        except Exception:
            is_default = False
        return bool(self.supabase_url and self.supabase_key and self.db_path != ":memory:" and is_default)

    def add_task(
        self,
        task_description: str,
        trigger_time: str,
        repeat_interval: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a scheduled task into Supabase or local SQLite fallback."""
        from memory.persistence import (
            execute_supabase_request,
            format_supabase_error_log,
            parse_supabase_error_details,
        )

        task_id = task_id or f"task_{uuid4().hex[:12]}"
        now_iso = datetime.now(timezone.utc).isoformat()
        record = {
            "task_id": task_id,
            "trigger_time": trigger_time,
            "task_description": task_description,
            "is_completed": False,
            "repeat_interval": repeat_interval,
            "created_at": now_iso,
            "status": "pending",
            "last_dispatched_at": None,
            "delivery_count": 0,
        }

        remote_persisted = False
        # 1. Attempt Supabase insert if credentials are provided (send only remote schema fields)
        if self.has_supabase:
            try:
                remote_record = {
                    "task_id": record["task_id"],
                    "trigger_time": record["trigger_time"],
                    "task_description": record["task_description"],
                    "is_completed": record["is_completed"],
                    "repeat_interval": record["repeat_interval"],
                    "created_at": record["created_at"],
                }
                url = f"{self.supabase_url}/rest/v1/tasks_db"
                headers = self.get_headers(include_content_type=True, prefer="return=representation")
                req = urllib.request.Request(
                    url,
                    data=json.dumps([remote_record]).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                status, _ = execute_supabase_request(req, timeout=5.0)
                if status in (200, 201):
                    remote_persisted = True
            except Exception as exc:
                self.last_error = exc
                self.last_error_details = parse_supabase_error_details(exc)
                _LOG.warning(
                    "%s; using SQLite fallback: %s",
                    format_supabase_error_log("add_task", "tasks_db", exc),
                    exc,
                )

        # 2. Local SQLite mirror/fallback
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO tasks_db (task_id, trigger_time, task_description, is_completed, repeat_interval, created_at, status, last_dispatched_at, delivery_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record["task_id"],
                    record["trigger_time"],
                    record["task_description"],
                    int(record["is_completed"]),
                    record["repeat_interval"],
                    record["created_at"],
                    record.get("status", "pending"),
                    record.get("last_dispatched_at"),
                    record.get("delivery_count", 0),
                ),
            )
        record["_remote_persisted"] = remote_persisted
        return record

    def claim_task(self, task_id: str, lease_seconds: int = 300) -> bool:
        """Atomically claim a task for dispatch to guarantee single-execution and eliminate duplicate notifications."""
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        stale_threshold_iso = (now_dt - timedelta(seconds=lease_seconds)).isoformat()

        conn = self._get_connection()
        with conn:
            cursor = conn.execute(
                """
                UPDATE tasks_db
                SET status = 'claimed', last_dispatched_at = ?
                WHERE task_id = ?
                  AND is_completed = 0
                  AND (
                    status IS NULL
                    OR status = 'pending'
                    OR (status = 'claimed' AND last_dispatched_at < ?)
                  );
                """,
                (now_iso, task_id, stale_threshold_iso),
            )
            return cursor.rowcount > 0

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Fetch a single task record by ID."""
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute("SELECT * FROM tasks_db WHERE task_id = ?;", (task_id,))
        r = cursor.fetchone()
        if not r:
            return None
        return {
            "task_id": r["task_id"],
            "trigger_time": r["trigger_time"],
            "task_description": r["task_description"],
            "is_completed": bool(r["is_completed"]),
            "repeat_interval": r["repeat_interval"],
            "created_at": r["created_at"],
            "status": r["status"] if "status" in r.keys() else "pending",
            "last_dispatched_at": r["last_dispatched_at"] if "last_dispatched_at" in r.keys() else None,
            "delivery_count": r["delivery_count"] if "delivery_count" in r.keys() else 0,
        }

    def recover_stale_leases(self, lease_seconds: int = 300) -> int:
        """Reset expired claimed leases to pending so unacknowledged reminders are recovered on restart or polling."""
        now_dt = datetime.now(timezone.utc)
        stale_threshold_iso = (now_dt - timedelta(seconds=lease_seconds)).isoformat()
        conn = self._get_connection()
        with conn:
            cursor = conn.execute(
                """
                UPDATE tasks_db
                SET status = 'pending'
                WHERE is_completed = 0
                  AND status = 'claimed'
                  AND last_dispatched_at IS NOT NULL
                  AND last_dispatched_at < ?;
                """,
                (stale_threshold_iso,),
            )
            recovered = cursor.rowcount
            if recovered > 0:
                _LOG.info("Recovered %d stale task leases older than %ds.", recovered, lease_seconds)
            return recovered

    def record_delivery_failure(
        self,
        task_id: str,
        current_trigger: str | None = None,
        max_retries: int = 5,
    ) -> bool:
        """Record delivery failure and reschedule task with bounded exponential backoff."""
        conn = self._get_connection()
        with conn:
            cursor = conn.execute("SELECT delivery_count, trigger_time FROM tasks_db WHERE task_id = ?;", (task_id,))
            row = cursor.fetchone()
            if not row:
                return False
            cur_count = int(row[0] or 0)
            new_count = cur_count + 1
            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.isoformat()

            if new_count >= max_retries:
                conn.execute(
                    "UPDATE tasks_db SET status = 'failed', is_completed = 1, delivery_count = ?, last_dispatched_at = ? WHERE task_id = ?;",
                    (new_count, now_iso, task_id),
                )
                _LOG.error("Task %s failed permanently after %d delivery attempts.", task_id, new_count)
                return False
            else:
                backoff_seconds = min(30 * (2 ** (new_count - 1)), 3600)
                next_trigger_dt = now_dt + timedelta(seconds=backoff_seconds)
                next_trigger_iso = next_trigger_dt.isoformat()

                conn.execute(
                    "UPDATE tasks_db SET status = 'pending', trigger_time = ?, delivery_count = ?, last_dispatched_at = ? WHERE task_id = ?;",
                    (next_trigger_iso, new_count, now_iso, task_id),
                )
                _LOG.info(
                    "Task %s delivery failed; scheduled retry attempt %d in %ds (trigger_time=%s).",
                    task_id, new_count, backoff_seconds, next_trigger_iso,
                )
                if self.has_supabase:
                    try:
                        encoded_id = urllib.parse.quote(str(task_id))
                        url = f"{self.supabase_url}/rest/v1/tasks_db?task_id=eq.{encoded_id}"
                        headers = self.get_headers(include_content_type=True)
                        req = urllib.request.Request(
                            url,
                            data=json.dumps({"trigger_time": next_trigger_iso}).encode("utf-8"),
                            headers=headers,
                            method="PATCH",
                        )
                        from memory.persistence import execute_supabase_request
                        execute_supabase_request(req, timeout=5.0)
                    except Exception as exc:
                        _LOG.debug("Supabase retry sync deferred: %s", exc)

                return True

    def get_due_tasks(self, now_iso: str | None = None) -> list[dict[str, Any]]:
        """Retrieve tasks where trigger_time <= now and is_completed == False."""
        from memory.persistence import (
            execute_supabase_request,
            format_supabase_error_log,
            parse_supabase_error_details,
        )

        if now_iso is None:
            now_iso = datetime.now(timezone.utc).isoformat()

        encoded_now = urllib.parse.quote(now_iso)

        if self.has_supabase:
            try:
                url = (
                    f"{self.supabase_url}/rest/v1/tasks_db"
                    f"?is_completed=eq.false&trigger_time=lte.{encoded_now}&order=trigger_time.asc&select=*"
                )
                headers = self.get_headers()
                req = urllib.request.Request(url, headers=headers, method="GET")
                status, body = execute_supabase_request(req, timeout=5.0)
                if status == 200:
                    raw = body.decode("utf-8")
                    return json.loads(raw)
            except Exception as exc:
                self.last_error = exc
                self.last_error_details = parse_supabase_error_details(exc)
                _LOG.warning(
                    "%s; using SQLite fallback: %s",
                    format_supabase_error_log("get_due_tasks", "tasks_db", exc),
                    exc,
                )

        # SQLite query fallback
        results: list[dict[str, Any]] = []
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT task_id, trigger_time, task_description, is_completed, repeat_interval, created_at
            FROM tasks_db
            WHERE is_completed = 0 AND trigger_time <= ?
            ORDER BY trigger_time ASC;
            """,
            (now_iso,),
        )
        for row in cursor.fetchall():
            results.append({
                "task_id": row["task_id"],
                "trigger_time": row["trigger_time"],
                "task_description": row["task_description"],
                "is_completed": bool(row["is_completed"]),
                "repeat_interval": row["repeat_interval"],
                "created_at": row["created_at"],
            })
        return results

    def mark_completed(self, task_id: str) -> bool:
        """Mark a task as completed."""
        from memory.persistence import (
            execute_supabase_request,
            format_supabase_error_log,
            parse_supabase_error_details,
        )

        encoded_id = urllib.parse.quote(str(task_id))
        if self.has_supabase:
            try:
                url = f"{self.supabase_url}/rest/v1/tasks_db?task_id=eq.{encoded_id}"
                headers = self.get_headers(include_content_type=True)
                req = urllib.request.Request(
                    url,
                    data=json.dumps({"is_completed": True}).encode("utf-8"),
                    headers=headers,
                    method="PATCH",
                )
                execute_supabase_request(req, timeout=5.0)
            except Exception as exc:
                self.last_error = exc
                self.last_error_details = parse_supabase_error_details(exc)
                _LOG.warning(
                    "%s; updating local SQLite: %s",
                    format_supabase_error_log("mark_completed", "tasks_db", exc),
                    exc,
                )

        conn = self._get_connection()
        with conn:
            cursor = conn.execute(
                """
                UPDATE tasks_db
                SET is_completed = 1, status = 'completed', delivery_count = delivery_count + 1
                WHERE task_id = ?;
                """,
                (task_id,),
            )
            return cursor.rowcount > 0

    def reschedule_task(self, task_id: str, next_trigger_time: str) -> bool:
        """Update trigger_time and reset is_completed for recurring tasks."""
        from memory.persistence import (
            execute_supabase_request,
            format_supabase_error_log,
            parse_supabase_error_details,
        )

        encoded_id = urllib.parse.quote(str(task_id))
        if self.has_supabase:
            try:
                url = f"{self.supabase_url}/rest/v1/tasks_db?task_id=eq.{encoded_id}"
                headers = self.get_headers(include_content_type=True)
                req = urllib.request.Request(
                    url,
                    data=json.dumps({
                        "trigger_time": next_trigger_time,
                        "is_completed": False,
                    }).encode("utf-8"),
                    headers=headers,
                    method="PATCH",
                )
                execute_supabase_request(req, timeout=5.0)
            except Exception as exc:
                self.last_error = exc
                self.last_error_details = parse_supabase_error_details(exc)
                _LOG.warning(
                    "%s; updating local SQLite: %s",
                    format_supabase_error_log("reschedule_task", "tasks_db", exc),
                    exc,
                )

        conn = self._get_connection()
        with conn:
            cursor = conn.execute(
                """
                UPDATE tasks_db
                SET trigger_time = ?, is_completed = 0, status = 'pending', delivery_count = delivery_count + 1
                WHERE task_id = ?;
                """,
                (next_trigger_time, task_id),
            )
            return cursor.rowcount > 0

    def list_tasks(self, include_completed: bool = False) -> list[dict[str, Any]]:
        """List tasks ordered by trigger time."""
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        if include_completed:
            cursor = conn.execute("SELECT * FROM tasks_db ORDER BY trigger_time ASC;")
        else:
            cursor = conn.execute("SELECT * FROM tasks_db WHERE is_completed = 0 ORDER BY trigger_time ASC;")
        return [
            {
                "task_id": r["task_id"],
                "trigger_time": r["trigger_time"],
                "task_description": r["task_description"],
                "is_completed": bool(r["is_completed"]),
                "repeat_interval": r["repeat_interval"],
                "created_at": r["created_at"],
                "status": r["status"] if "status" in r.keys() else "pending",
                "last_dispatched_at": r["last_dispatched_at"] if "last_dispatched_at" in r.keys() else None,
                "delivery_count": r["delivery_count"] if "delivery_count" in r.keys() else 0,
            }
            for r in cursor.fetchall()
        ]

    def delete_task(self, task_id: str) -> bool:
        """Delete a task by task_id in Supabase and local SQLite."""
        from memory.persistence import (
            execute_supabase_request,
            format_supabase_error_log,
            parse_supabase_error_details,
        )

        encoded_id = urllib.parse.quote(str(task_id))
        if self.has_supabase:
            try:
                url = f"{self.supabase_url}/rest/v1/tasks_db?task_id=eq.{encoded_id}"
                headers = self.get_headers()
                req = urllib.request.Request(url, headers=headers, method="DELETE")
                execute_supabase_request(req, timeout=5.0)
            except Exception as exc:
                self.last_error = exc
                self.last_error_details = parse_supabase_error_details(exc)
                _LOG.warning(
                    "%s; deleting from local SQLite: %s",
                    format_supabase_error_log("delete_task", "tasks_db", exc),
                    exc,
                )

        conn = self._get_connection()
        with conn:
            cursor = conn.execute("DELETE FROM tasks_db WHERE task_id = ?;", (task_id,))
            return cursor.rowcount > 0

    # --- Confirmed Scheduled Outbound Voice Calls ---

    def stage_scheduled_call(
        self,
        caller_user_id: int,
        target_user_id: int,
        purpose: str,
        trigger_time: str,
        req_id: str | None = None,
        schedule_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a scheduled call pending Master confirmation (HMAC-signed locally)."""
        sid = schedule_id or f"sched_call_{uuid4().hex[:12]}"
        rid = req_id or f"tg_call_{uuid4().hex[:8]}"
        clean_purpose = (purpose or "Scheduled voice check-in").strip()
        sig = _sign_scheduled_call(
            sid, rid, int(caller_user_id), int(target_user_id), clean_purpose, trigger_time
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO scheduled_calls
                (schedule_id, req_id, caller_user_id, target_user_id, purpose, trigger_time, signature, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending_confirm', ?);
                """,
                (
                    sid,
                    rid,
                    int(caller_user_id),
                    int(target_user_id),
                    clean_purpose,
                    trigger_time,
                    sig,
                    now_iso,
                ),
            )
        return {
            "schedule_id": sid,
            "req_id": rid,
            "caller_user_id": int(caller_user_id),
            "target_user_id": int(target_user_id),
            "purpose": clean_purpose,
            "trigger_time": trigger_time,
            "status": "pending_confirm",
            "created_at": now_iso,
        }

    def confirm_scheduled_call(self, schedule_id: str, req_id: str) -> dict[str, Any] | None:
        """Promote an HMAC-valid staged call from pending_confirm to confirmed."""
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        with conn:
            row = conn.execute(
                "SELECT * FROM scheduled_calls WHERE schedule_id = ? AND req_id = ? AND status = 'pending_confirm';",
                (schedule_id, req_id),
            ).fetchone()
            if not row:
                return None
            rec = dict(row)
            if not _verify_scheduled_call(rec):
                _LOG.error("Scheduled call HMAC verification failed on confirm for %s", schedule_id)
                return None
            conn.execute(
                "UPDATE scheduled_calls SET status = 'confirmed' WHERE schedule_id = ? AND req_id = ? AND status = 'pending_confirm';",
                (schedule_id, req_id),
            )
            rec["status"] = "confirmed"
            return rec

    def get_due_scheduled_calls(self, now_iso: str | None = None) -> list[dict[str, Any]]:
        """Return all confirmed, HMAC-verified scheduled calls whose trigger_time <= now."""
        if now_iso is None:
            now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM scheduled_calls
            WHERE status = 'confirmed' AND trigger_time <= ?
            ORDER BY trigger_time ASC;
            """,
            (now_iso,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            rec = dict(row)
            if _verify_scheduled_call(rec):
                out.append(rec)
            else:
                _LOG.error("Rejecting tampered/invalid HMAC scheduled call %s", rec.get("schedule_id"))
        return out

    def claim_scheduled_call(self, schedule_id: str) -> bool:
        """Atomically claim a confirmed scheduled call so it fires at most once."""
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        with conn:
            cursor = conn.execute(
                """
                UPDATE scheduled_calls
                SET status = 'claimed', last_attempt_at = ?
                WHERE schedule_id = ? AND status = 'confirmed';
                """,
                (now_iso, schedule_id),
            )
            return cursor.rowcount > 0

    def complete_scheduled_call(self, schedule_id: str) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute(
                "UPDATE scheduled_calls SET status = 'completed' WHERE schedule_id = ?;",
                (schedule_id,),
            )

    def fail_scheduled_call(self, schedule_id: str, error: str) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute(
                "UPDATE scheduled_calls SET status = 'failed', error_message = ? WHERE schedule_id = ?;",
                (str(error)[:300], schedule_id),
            )

    def list_scheduled_calls(self, include_finished: bool = False) -> list[dict[str, Any]]:
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        if include_finished:
            rows = conn.execute("SELECT * FROM scheduled_calls ORDER BY trigger_time ASC;").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM scheduled_calls WHERE status IN ('pending_confirm', 'confirmed', 'claimed') ORDER BY trigger_time ASC;"
            ).fetchall()
        return [dict(r) for r in rows]

    def cancel_scheduled_call(self, schedule_id: str) -> bool:
        conn = self._get_connection()
        with conn:
            cur = conn.execute(
                "UPDATE scheduled_calls SET status = 'cancelled' WHERE schedule_id = ? AND status IN ('pending_confirm', 'confirmed');",
                (schedule_id,),
            )
            return cur.rowcount > 0

    # --- Scheduled Automated / Conditional Agentic Tasks ---

    def add_automated_task(
        self,
        caller_user_id: int,
        task_instruction: str,
        trigger_time: str,
        repeat_interval: str | None = None,
        stop_when_triggered: bool = True,
        max_runs: int | None = 1,
        auto_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist an HMAC-signed scheduled multi-step/conditional agent task."""
        aid = auto_id or f"auto_{uuid4().hex[:12]}"
        clean_instr = str(task_instruction or "").strip()
        clean_repeat = (str(repeat_interval).strip() if repeat_interval else None) or None
        runs = int(max_runs) if (isinstance(max_runs, int) and max_runs > 0) else (288 if clean_repeat else 1)
        sig = _sign_automated_task(
            aid,
            int(caller_user_id),
            clean_instr,
            trigger_time,
            clean_repeat,
            bool(stop_when_triggered),
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO automated_tasks
                (auto_id, caller_user_id, task_instruction, trigger_time, repeat_interval, stop_when_triggered, remaining_runs, signature, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?);
                """,
                (
                    aid,
                    int(caller_user_id),
                    clean_instr,
                    trigger_time,
                    clean_repeat,
                    int(bool(stop_when_triggered)),
                    runs,
                    sig,
                    now_iso,
                ),
            )
        return {
            "auto_id": aid,
            "caller_user_id": int(caller_user_id),
            "task_instruction": clean_instr,
            "trigger_time": trigger_time,
            "repeat_interval": clean_repeat,
            "stop_when_triggered": bool(stop_when_triggered),
            "remaining_runs": runs,
            "status": "pending",
            "created_at": now_iso,
        }

    def get_due_automated_tasks(self, now_iso: str | None = None) -> list[dict[str, Any]]:
        if now_iso is None:
            now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM automated_tasks
            WHERE status = 'pending' AND trigger_time <= ? AND remaining_runs > 0
            ORDER BY trigger_time ASC;
            """,
            (now_iso,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            rec = dict(row)
            if _verify_automated_task(rec):
                out.append(rec)
            else:
                _LOG.error("Rejecting tampered/invalid HMAC automated task %s", rec.get("auto_id"))
        return out

    def claim_automated_task(self, auto_id: str) -> bool:
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._get_connection()
        with conn:
            cur = conn.execute(
                "UPDATE automated_tasks SET status = 'claimed', last_run_at = ? WHERE auto_id = ? AND status = 'pending';",
                (now_iso, auto_id),
            )
            return cur.rowcount > 0

    def finish_automated_task_run(
        self,
        auto_id: str,
        *,
        triggered_action: bool,
        repeat_interval: str | None,
        trigger_time: str,
        stop_when_triggered: bool,
        remaining_runs: int,
        caller_user_id: int,
        task_instruction: str,
        result_summary: str = "",
        error: str | None = None,
    ) -> None:
        conn = self._get_connection()
        summary = (error or result_summary or "")[:500]
        if error:
            with conn:
                conn.execute(
                    "UPDATE automated_tasks SET status = 'failed', last_result = ? WHERE auto_id = ?;",
                    (summary, auto_id),
                )
            return

        new_remaining = max(0, int(remaining_runs) - 1)
        should_repeat = bool(
            repeat_interval
            and new_remaining > 0
            and (not stop_when_triggered or not triggered_action)
        )
        if should_repeat and repeat_interval:
            next_trigger = compute_next_trigger(trigger_time, repeat_interval)
            new_sig = _sign_automated_task(
                auto_id,
                int(caller_user_id),
                task_instruction,
                next_trigger,
                repeat_interval,
                stop_when_triggered,
            )
            with conn:
                conn.execute(
                    """
                    UPDATE automated_tasks
                    SET status = 'pending', trigger_time = ?, remaining_runs = ?, signature = ?, last_result = ?
                    WHERE auto_id = ?;
                    """,
                    (next_trigger, new_remaining, new_sig, summary, auto_id),
                )
        else:
            with conn:
                conn.execute(
                    "UPDATE automated_tasks SET status = 'completed', remaining_runs = ?, last_result = ? WHERE auto_id = ?;",
                    (new_remaining, summary, auto_id),
                )

    def list_automated_tasks(self, include_finished: bool = False) -> list[dict[str, Any]]:
        conn = self._get_connection()
        conn.row_factory = sqlite3.Row
        if include_finished:
            rows = conn.execute("SELECT * FROM automated_tasks ORDER BY trigger_time ASC;").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM automated_tasks WHERE status IN ('pending', 'claimed') ORDER BY trigger_time ASC;"
            ).fetchall()
        return [dict(r) for r in rows]

    def cancel_automated_task(self, auto_id: str) -> bool:
        conn = self._get_connection()
        with conn:
            cur = conn.execute(
                "UPDATE automated_tasks SET status = 'cancelled' WHERE auto_id = ? AND status = 'pending';",
                (auto_id,),
            )
            return cur.rowcount > 0


class SchedulerService:
    """Background loop that polls tasks_db every 60s and dispatches proactive voice reminders."""

    def __init__(
        self,
        agent: Any = None,
        bridge: Any = None,
        poll_interval: float = 60.0,
        task_store: TaskStore | None = None,
    ) -> None:
        self.agent = agent
        self.bridge = bridge
        self.poll_interval = poll_interval
        self.store = task_store or TaskStore()
        self._loop_task: asyncio.Task | None = None
        self._running = False
        self._active_sockets: set[Any] = set()
        self._dispatched_cache: dict[str, float] = {}

    def register_socket(self, ws: Any) -> None:
        self._active_sockets.add(ws)

    def unregister_socket(self, ws: Any) -> None:
        self._active_sockets.discard(ws)

    async def start(self) -> None:
        """Start the background checking loop."""
        if self._running:
            return
        self._running = True
        try:
            self.store.recover_stale_leases()
        except Exception as exc:
            _LOG.warning("Could not recover stale task leases on startup: %s", exc)
        self._loop_task = asyncio.create_task(self._run_loop(), name="friday-scheduler-loop")
        _LOG.info("Proactive Scheduler loop started with interval=%.1fs", self.poll_interval)

    async def stop(self) -> None:
        """Gracefully stop the background checking loop."""
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        _LOG.info("Proactive Scheduler loop stopped.")

    async def _run_loop(self) -> None:
        while self._running:
            try:
                await self.check_due_tasks()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _LOG.exception("Scheduler cycle encountered an error: %s", exc)

            try:
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                break

    async def check_due_tasks(self) -> list[dict[str, Any]]:
        """Query tasks_db for due tasks and dispatch proactive talk-back notifications."""
        now_iso = datetime.now(timezone.utc).isoformat()
        due_tasks = self.store.get_due_tasks(now_iso)

        current_time = time.time()
        # Clean expired cache entries (older than 600s)
        self._dispatched_cache = {
            tid: ts for tid, ts in self._dispatched_cache.items() if current_time - ts < 600
        }

        dispatched: list[dict[str, Any]] = []
        for task in due_tasks:
            task_id = task.get("task_id")
            if not task_id:
                continue

            # In-memory deduplication guard: prevent repeated triggers within 300s window
            last_sent = self._dispatched_cache.get(task_id)
            if last_sent and (current_time - last_sent < 300):
                continue

            # Atomic lease claim guard: guarantees single-execution across polling cycles & workers
            claimed = self.store.claim_task(task_id, lease_seconds=300)
            if not claimed:
                continue

            delivery_success = False
            try:
                delivery_success = await self._dispatch_reminder(task)
            except Exception as exc:
                _LOG.exception("Failed to dispatch reminder for task %s: %s", task_id, exc)
                delivery_success = False

            if delivery_success:
                self._dispatched_cache[task_id] = current_time
                dispatched.append(task)
                # Reschedule or mark complete
                repeat = task.get("repeat_interval")
                if repeat:
                    next_trigger = compute_next_trigger(task["trigger_time"], repeat)
                    self.store.reschedule_task(task_id, next_trigger)
                else:
                    self.store.mark_completed(task_id)
            else:
                _LOG.warning("Reminder delivery failed or was cancelled for task %s; recording failure.", task_id)
                self.store.record_delivery_failure(task_id, task.get("trigger_time"))

        await self.check_due_scheduled_calls(now_iso=now_iso)
        await self.check_due_automated_tasks(now_iso=now_iso)
        return dispatched

    async def check_due_scheduled_calls(self, now_iso: str | None = None) -> list[dict[str, Any]]:
        """Dispatch any due, pre-confirmed outbound Telegram voice calls."""
        if now_iso is None:
            now_iso = datetime.now(timezone.utc).isoformat()
        due_calls = self.store.get_due_scheduled_calls(now_iso)
        triggered: list[dict[str, Any]] = []
        if not due_calls:
            return triggered

        from app.telegram_voice.call_manager import CallManager

        for rec in due_calls:
            sid = rec["schedule_id"]
            if not self.store.claim_scheduled_call(sid):
                continue

            cm = CallManager.get_active_instance()
            if cm is None or not hasattr(cm, "initiate_scheduled_outbound_call"):
                err = "Telegram Voice Call service is offline when scheduled call came due."
                _LOG.warning("Scheduled call %s failed: %s", sid, err)
                self.store.fail_scheduled_call(sid, err)
                await self._send_scheduled_call_fallback_alert(rec, err)
                continue

            try:
                await cm.initiate_scheduled_outbound_call(
                    caller_user_id=int(rec["caller_user_id"]),
                    target_user_id=int(rec["target_user_id"]),
                    purpose=str(rec["purpose"]),
                    schedule_id=sid,
                )
                self.store.complete_scheduled_call(sid)
                triggered.append(rec)
                _LOG.info(
                    "Triggered scheduled outbound call %s to user_id=%s",
                    sid,
                    rec["target_user_id"],
                )
            except Exception as exc:
                _LOG.error("Scheduled outbound call %s failed: %s", sid, exc)
                self.store.fail_scheduled_call(sid, str(exc))
                await self._send_scheduled_call_fallback_alert(rec, str(exc))

        return triggered

    async def _send_scheduled_call_fallback_alert(self, rec: dict[str, Any], error: str) -> None:
        if not self.agent or not hasattr(self.agent, "send_telegram_alert"):
            return
        msg = (
            f"Sir, your scheduled Telegram call could not connect ({error}).\n"
            f"Scheduled message: {rec.get('purpose', 'Reminder')}"
        )
        try:
            await self.agent.send_telegram_alert(msg)
        except Exception as exc:
            _LOG.warning("Fallback alert failed for scheduled call %s: %s", rec.get("schedule_id"), exc)

    async def check_due_automated_tasks(self, now_iso: str | None = None) -> list[dict[str, Any]]:
        """Execute due HMAC-verified multi-step/conditional agent tasks via FridayAgent."""
        if now_iso is None:
            now_iso = datetime.now(timezone.utc).isoformat()
        due = self.store.get_due_automated_tasks(now_iso)
        executed: list[dict[str, Any]] = []
        if not due:
            return executed

        from app import access_control
        from core import confirm as confirm_gate
        from core import security

        for rec in due:
            aid = rec["auto_id"]
            if not self.store.claim_automated_task(aid):
                continue

            caller_uid = int(rec["caller_user_id"])
            identity = access_control.resolve_telegram_identity(caller_uid)
            if not identity.get("is_owner") or identity.get("enrolled_role") != "MASTER":
                err = "Automated task rejected: caller is no longer verified Master owner."
                _LOG.warning("Automated task %s blocked: %s", aid, err)
                self.store.finish_automated_task_run(
                    aid,
                    triggered_action=False,
                    repeat_interval=rec.get("repeat_interval"),
                    trigger_time=rec["trigger_time"],
                    stop_when_triggered=bool(rec.get("stop_when_triggered", 1)),
                    remaining_runs=int(rec.get("remaining_runs", 1)),
                    caller_user_id=caller_uid,
                    task_instruction=rec["task_instruction"],
                    error=err,
                )
                continue

            if not self.agent or not hasattr(self.agent, "chat_text"):
                self.store.finish_automated_task_run(
                    aid,
                    triggered_action=False,
                    repeat_interval=rec.get("repeat_interval"),
                    trigger_time=rec["trigger_time"],
                    stop_when_triggered=bool(rec.get("stop_when_triggered", 1)),
                    remaining_runs=int(rec.get("remaining_runs", 1)),
                    caller_user_id=caller_uid,
                    task_instruction=rec["task_instruction"],
                    error="Agent unavailable for automated task execution.",
                )
                continue

            prompt = (
                "[SCHEDULED AUTOMATED TASK - EXECUTING AT DUE TIME]\n"
                f"Instruction: {rec['task_instruction']}\n"
                "Run the required checks/tools right now.\n"
                "- If this task is conditional (e.g. 'call only if raining') and the condition is NOT met, "
                "do NOT place a call or bother the owner; reply starting with 'CONDITION_NOT_MET: '.\n"
                "- If this task asks to call the owner/Master (and any condition is met), gather the required data "
                "first and then immediately call `make_voice_call(target='me', purpose=<brief summary to speak on the call>)` "
                "WITHOUT `schedule_at`.\n"
                "- If the condition IS met or the scheduled task action ran, reply starting with 'ACTION_TRIGGERED: ' followed by a brief summary."
            )

            tok = access_control.enter_telegram_identity_context(identity)
            auto_tok = security.enter_automated_task_context(caller_uid)
            try:
                resp = await self.agent.chat_text(
                    prompt,
                    session_id=f"auto-{aid}",
                    speaker_identity=identity,
                )
                resp_str = str(resp or "").strip()
                triggered = not resp_str.upper().startswith("CONDITION_NOT_MET:")
                self.store.finish_automated_task_run(
                    aid,
                    triggered_action=triggered,
                    repeat_interval=rec.get("repeat_interval"),
                    trigger_time=rec["trigger_time"],
                    stop_when_triggered=bool(rec.get("stop_when_triggered", 1)),
                    remaining_runs=int(rec.get("remaining_runs", 1)),
                    caller_user_id=caller_uid,
                    task_instruction=rec["task_instruction"],
                    result_summary=resp_str,
                )
                executed.append(rec)

                # Deliver alert if action triggered or confirmation is awaiting owner attention
                if triggered and hasattr(self.agent, "send_telegram_alert"):
                    pending_title = confirm_gate.pending_title()
                    alert_text = resp_str
                    if pending_title and "/confirm" not in alert_text:
                        alert_text += f"\n\nPending confirmation: {pending_title}\nReply /confirm to approve or /cancel to cancel."
                    if alert_text:
                        try:
                            await self.agent.send_telegram_alert(alert_text)
                        except Exception as alert_exc:
                            _LOG.warning("Failed sending automated task alert %s: %s", aid, alert_exc)
            except Exception as exc:
                _LOG.error("Automated task %s failed: %s", aid, exc)
                self.store.finish_automated_task_run(
                    aid,
                    triggered_action=False,
                    repeat_interval=rec.get("repeat_interval"),
                    trigger_time=rec["trigger_time"],
                    stop_when_triggered=bool(rec.get("stop_when_triggered", 1)),
                    remaining_runs=int(rec.get("remaining_runs", 1)),
                    caller_user_id=caller_uid,
                    task_instruction=rec["task_instruction"],
                    error=str(exc),
                )
            finally:
                security.leave_automated_task_context(auto_tok)
                access_control.leave_telegram_identity_context(tok)

        return executed

    async def _dispatch_reminder(self, task: dict[str, Any]) -> bool:
        """Proactive talk-back announcement across WebSocket, Telegram, and WebBridge."""
        # 0. Check cancellation: task must exist and not be completed
        current_record = self.store.get_task(task["task_id"])
        if current_record is None or current_record.get("is_completed"):
            _LOG.info("Task %s was cancelled or completed prior to dispatch; skipping.", task["task_id"])
            return False

        desc = task["task_description"]
        # Detect if text contains Sinhala characters (\u0d80 - \u0dff)
        is_sinhala = any("\u0d80" <= char <= "\u0dff" for char in desc)
        if is_sinhala:
            spoken_text = f"Sir, මතක් කිරීමක්: {desc}"
        else:
            spoken_text = f"Sir, a reminder: {desc}"

        _LOG.info("PROACTIVE TALK-BACK TRIGGERED: %s", spoken_text)

        # 1. Synthesize Audio if Agent is available
        audio_bytes: bytes | None = None
        audio_mime: str = "audio/pcm;rate=24000"
        if self.agent and hasattr(self.agent, "_synthesize_sync"):
            try:
                audio_bytes, audio_mime = await asyncio.to_thread(
                    self.agent._synthesize_sync, spoken_text
                )
            except Exception as exc:
                _LOG.warning("Could not synthesize TTS for reminder: %s", exc)

        # 2. Transmit to active WebSocket connections (barge-in / live audio push)
        sent_to_socket = False
        dead_sockets: list[Any] = []
        for ws in list(self._active_sockets):
            try:
                await ws.send_json({
                    "type": "proactive_reminder",
                    "task_id": task["task_id"],
                    "text": spoken_text,
                    "task_description": desc,
                })
                if audio_bytes:
                    await ws.send_json({
                        "type": "audio_chunk",
                        "mime_type": audio_mime or "audio/pcm;rate=24000",
                    })
                    await ws.send_bytes(audio_bytes)
                await ws.send_json({
                    "type": "output_transcription",
                    "text": spoken_text,
                })
                await ws.send_json({"type": "turn_complete"})
                sent_to_socket = True
            except Exception:
                dead_sockets.append(ws)

        for ws in dead_sockets:
            self.unregister_socket(ws)

        telegram_delivered = False
        telegram_attempted = False
        # 3. If no active WebSocket was reached, deliver via Telegram Bot alert
        if not sent_to_socket and self.agent and hasattr(self.agent, "send_telegram_alert"):
            telegram_attempted = True
            try:
                res = await self.agent.send_telegram_alert(spoken_text)
                telegram_delivered = res is not False
            except Exception as exc:
                _LOG.warning("Telegram alert delivery failed for task %s: %s", task["task_id"], exc)
                telegram_delivered = False

        # 4. Web HUD Event Emission
        if self.bridge and hasattr(self.bridge, "_emit"):
            try:
                self.bridge._emit("proactive_reminder", {
                    "task_id": task["task_id"],
                    "text": spoken_text,
                    "task_description": desc,
                    "trigger_time": task["trigger_time"],
                })
            except Exception:
                pass

        if sent_to_socket:
            return True
        if telegram_attempted:
            return telegram_delivered
        if dead_sockets and not sent_to_socket:
            return False
        if self.bridge and hasattr(self.bridge, "_emit"):
            return True
        return True


def bind_default_scheduler(service: SchedulerService | None) -> None:
    global _ACTIVE_SCHEDULER
    _ACTIVE_SCHEDULER = service


def get_default_scheduler() -> SchedulerService | None:
    return _ACTIVE_SCHEDULER


def get_active_task_store() -> TaskStore:
    """Return the active scheduler's TaskStore if running, else a new TaskStore."""
    scheduler = get_default_scheduler()
    if scheduler is None:
        try:
            from app.main import app
            scheduler = getattr(app.state, "scheduler", None)
        except Exception:
            scheduler = None
    if scheduler is not None and getattr(scheduler, "store", None) is not None:
        return scheduler.store
    return TaskStore()


def schedule_reminder_task(
    task_description: str,
    time_expression: str,
    repeat_interval: str | None = None,
) -> dict[str, Any]:
    """Helper to parse time and stage a task in the active Scheduler or local TaskStore."""
    dt = parse_time_expression(time_expression)
    iso_time = dt.isoformat()

    scheduler = get_default_scheduler()
    if scheduler is None:
        try:
            from app.main import app
            scheduler = getattr(app.state, "scheduler", None)
        except Exception:
            scheduler = None

    if scheduler is not None:
        return scheduler.store.add_task(
            task_description=task_description,
            trigger_time=iso_time,
            repeat_interval=repeat_interval,
        )

    store = TaskStore()
    return store.add_task(
        task_description=task_description,
        trigger_time=iso_time,
        repeat_interval=repeat_interval,
    )
