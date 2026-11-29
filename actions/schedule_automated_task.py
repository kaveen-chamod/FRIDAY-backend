"""
actions/schedule_automated_task.py — Scheduled Agentic & Conditional Tasks for F.R.I.D.A.Y.

Allows the verified Master owner to schedule future multi-step or conditional
tasks (e.g. checking weather at 10:10 AM and calling/alerting only if it is raining,
or checking Gmail daily at 5 PM for a report) that SchedulerService executes through
FridayAgent at the exact scheduled time.
"""
from __future__ import annotations

import logging
from typing import Any

from app import access_control

_LOG = logging.getLogger("friday.actions.schedule_automated_task")

_RECURRING_REPORT_INTERVALS = frozenset({"daily", "day", "24h", "1d", "weekly", "week", "7d", "hourly", "hour", "1h"})


def schedule_automated_task(
    task_instruction: str = "",
    schedule_at: str = "",
    repeat_interval: str = "",
    stop_when_triggered: bool | None = None,
    max_runs: int = 0,
    parameters: dict[str, Any] | None = None,
    **kwargs: Any,
) -> str:
    """
    Schedule an automated F.R.I.D.A.Y. task to run at a specified time (and optionally repeat).

    Supports both ActionRegistry's `fn(parameters=dict)` calling convention and
    direct keyword arguments. Strictly restricted to the verified MASTER / Telegram Owner.
    """
    params = parameters if isinstance(parameters, dict) else kwargs.get("parameters")
    if isinstance(params, dict):
        if not task_instruction and params.get("task_instruction") is not None:
            task_instruction = str(params["task_instruction"])
        if not schedule_at and params.get("schedule_at") is not None:
            schedule_at = str(params["schedule_at"])
        if not repeat_interval and params.get("repeat_interval") is not None:
            repeat_interval = str(params["repeat_interval"])
        if stop_when_triggered is None and params.get("stop_when_triggered") is not None:
            stop_when_triggered = bool(params["stop_when_triggered"])
        if not max_runs and params.get("max_runs") is not None:
            try:
                max_runs = int(params["max_runs"])
            except (TypeError, ValueError):
                pass

    role = access_control.current_role()
    tg_identity = access_control.current_telegram_identity()
    is_verified_tg_owner = bool(
        tg_identity
        and tg_identity.get("is_owner")
        and tg_identity.get("enrolled_role") == "MASTER"
    )

    if role != "MASTER" and not is_verified_tg_owner:
        return (
            "Permission denied: Only the verified MASTER owner can schedule "
            "automated agent tasks."
        )

    clean_instruction = str(task_instruction or "").strip()
    if not clean_instruction:
        return "Cannot schedule automated task: `task_instruction` cannot be empty."

    caller_user_id: int | None = None
    if tg_identity and isinstance(tg_identity.get("telegram_user_id"), int):
        caller_user_id = tg_identity["telegram_user_id"]
    if not caller_user_id:
        caller_user_id = access_control.get_configured_telegram_owner_id()
    if not caller_user_id or caller_user_id <= 0:
        return (
            "Cannot schedule automated task: FRIDAY_TELEGRAM_OWNER_ID is not configured."
        )

    from datetime import datetime, timezone
    from app.scheduler import (
        get_active_task_store,
        get_user_timezone,
        parse_time_expression,
    )

    clean_schedule = str(schedule_at or "").strip()
    clean_repeat = str(repeat_interval or "").strip() or None

    if stop_when_triggered is None:
        effective_stop = not (clean_repeat and clean_repeat.lower() in _RECURRING_REPORT_INTERVALS)
    else:
        effective_stop = bool(stop_when_triggered)

    if not clean_schedule or clean_schedule.lower() in {"now", "immediately", "asap"}:
        trigger_dt = datetime.now(timezone.utc)
    else:
        try:
            trigger_dt = parse_time_expression(clean_schedule)
        except Exception as exc:
            return f"Could not parse schedule_at '{clean_schedule}': {exc}"

    if isinstance(max_runs, int) and max_runs > 0:
        effective_max_runs = min(max_runs, 500)
    elif clean_repeat:
        effective_max_runs = 365
    else:
        effective_max_runs = 1

    store = get_active_task_store()
    record = store.add_automated_task(
        caller_user_id=caller_user_id,
        task_instruction=clean_instruction,
        trigger_time=trigger_dt.isoformat(),
        repeat_interval=clean_repeat,
        stop_when_triggered=effective_stop,
        max_runs=effective_max_runs,
    )

    local_display = trigger_dt.astimezone(get_user_timezone()).strftime("%Y-%m-%d %I:%M %p %Z")
    repeat_note = f" (repeats every {clean_repeat})" if clean_repeat else ""
    return (
        f"AUTOMATED TASK SCHEDULED ({record['auto_id']}) for {local_display}{repeat_note}. "
        f"At that time, F.R.I.D.A.Y. will execute: {clean_instruction}"
    )


TOOL = {
    "name": "schedule_automated_task",
    "description": (
        "Schedule a future or recurring multi-step/conditional F.R.I.D.A.Y. task to run automatically at a target time. "
        "Use this whenever the Master asks F.R.I.D.A.Y. to check something at a future or recurring time (e.g. weather, "
        "daily Gmail inbox report at 5 PM, system state, or reminders) and report or call based on the result — for example: "
        "'Check the weather in Anuradhapura at 11:37 AM and call me', 'Check the weather at 10:10 AM and call me only if raining', "
        "or 'Every day at 5 PM check Gmail and send a report' (`repeat_interval='daily'`, `stop_when_triggered=false`)."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "task_instruction": {
                "type": "STRING",
                "description": (
                    "Clear, complete instructions for what F.R.I.D.A.Y. should check and do when triggered "
                    "(e.g. 'Check weather in Anuradhapura with weather_report and call the Master via make_voice_call to report it.' "
                    "or 'Check Gmail inbox with email_gmail and summarize important unread messages.')."
                ),
            },
            "schedule_at": {
                "type": "STRING",
                "description": (
                    "When to run the task (e.g. '11:37 AM', '5:00 PM', 'in 15 minutes', '2.24Am', 'now', or ISO timestamp)."
                ),
            },
            "repeat_interval": {
                "type": "STRING",
                "description": (
                    "Optional repeat/poll interval for recurring tasks (e.g. 'daily', '5m', '15m', '1h', 'weekly'). Omit for one-shot tasks."
                ),
            },
            "stop_when_triggered": {
                "type": "BOOLEAN",
                "description": (
                    "For conditional one-time alerts, true stops after triggering once; set false for recurring daily/hourly reports."
                ),
            },
        },
        "required": ["task_instruction", "schedule_at"],
    },
    "handler": schedule_automated_task,
}
