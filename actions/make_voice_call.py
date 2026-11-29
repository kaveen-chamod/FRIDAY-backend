"""
actions/make_voice_call.py — Outbound & Scheduled Telegram Voice Call action for F.R.I.D.A.Y.

Routes Master-authorized outbound Telegram voice call requests to the active
CallManager, supporting immediate calls and scheduled calls (e.g. wake-up calls),
resolving targets ('me', numeric Telegram user ID, @username, or saved Telegram
contact phone number), and gating creation behind core/confirm.py.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app import access_control

_LOG = logging.getLogger("friday.actions.make_voice_call")

_SELF_ALIASES = frozenset({"", "me", "self", "owner", "myself", "master", "sir"})
_NUMERIC_ID_RE = re.compile(r"^[1-9]\d{4,12}$")


def make_voice_call(
    target: str = "me",
    purpose: str = "",
    schedule_at: str = "",
    parameters: dict[str, Any] | None = None,
    **kwargs: Any,
) -> str:
    """
    Prepare a Master-authorized immediate or scheduled outbound Telegram voice call.

    If schedule_at is provided (e.g. '9:53 PM', 'in 10 minutes', or ISO timestamp),
    stages a scheduled call that fires automatically at the scheduled time once
    confirmed upfront. Otherwise prepares an immediate outbound call.
    """
    params = parameters if isinstance(parameters, dict) else kwargs.get("parameters")
    if isinstance(params, dict):
        if target == "me" and params.get("target") is not None:
            target = str(params["target"])
        if not purpose and params.get("purpose") is not None:
            purpose = str(params["purpose"])
        if not schedule_at and params.get("schedule_at") is not None:
            schedule_at = str(params["schedule_at"])
    role = access_control.current_role()
    tg_identity = access_control.current_telegram_identity()
    is_verified_tg_owner = bool(
        tg_identity
        and tg_identity.get("is_owner")
        and tg_identity.get("enrolled_role") == "MASTER"
    )

    if role != "MASTER" and not is_verified_tg_owner:
        return (
            "Permission denied: Only the verified MASTER owner can place "
            "outbound Telegram voice calls."
        )

    caller_user_id: int | None = None
    if tg_identity and isinstance(tg_identity.get("telegram_user_id"), int):
        caller_user_id = tg_identity["telegram_user_id"]
    if not caller_user_id:
        caller_user_id = access_control.get_configured_telegram_owner_id()
    if not caller_user_id or caller_user_id <= 0:
        return (
            "Cannot initiate outbound voice call: FRIDAY_TELEGRAM_OWNER_ID is not configured."
        )

    try:
        from app.telegram_voice.call_manager import CallManager
        cm = CallManager.get_active_instance()
    except Exception as exc:
        _LOG.warning("Failed to access CallManager: %s", exc)
        cm = None

    if cm is None:
        return (
            "Telegram Voice Call service is currently offline or not configured. "
            "Ensure FRIDAY_TG_API_ID, FRIDAY_TG_API_HASH, and FRIDAY_TG_SESSION are configured."
        )

    raw_target = "" if target is None else str(target).strip()
    lowered_target = raw_target.lower()
    target_user_id: int | None = None

    if lowered_target in _SELF_ALIASES:
        target_user_id = caller_user_id
    elif _NUMERIC_ID_RE.fullmatch(raw_target):
        target_user_id = int(raw_target)
    else:
        loop = cm._get_loop() if hasattr(cm, "_get_loop") else None
        if hasattr(cm, "resolve_target_user_id") and loop is not None and loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    cm.resolve_target_user_id(raw_target, caller_user_id),
                    loop,
                )
                target_user_id = fut.result(timeout=15.0)
            except Exception as exc:
                return f"Could not place outbound Telegram voice call: {exc}"
        else:
            return (
                f"Could not resolve target '{raw_target}' because the Telegram voice event loop is unavailable. "
                "Try using 'me' or a numeric Telegram user ID."
            )

    effective_purpose = str(purpose or "").strip()
    clean_schedule = str(schedule_at or "").strip()
    try:
        from app.scheduler import current_turn_user_text
        _turn_text = current_turn_user_text()
    except Exception:
        _turn_text = ""

    if not effective_purpose and _turn_text:
        effective_purpose = _turn_text.strip()

    if not clean_schedule:
        try:
            from app.scheduler import (
                extract_call_schedule_expression,
                parse_time_expression,
            )
            from datetime import datetime, timezone
            inferred_schedule = extract_call_schedule_expression(
                _turn_text,
                effective_purpose,
            )
            if inferred_schedule:
                candidate_dt = parse_time_expression(inferred_schedule)
                if (candidate_dt - datetime.now(timezone.utc)).total_seconds() > 20.0:
                    clean_schedule = inferred_schedule
                    _LOG.info(
                        "Promoted omitted schedule_at to '%s' from turn/purpose text.",
                        clean_schedule,
                    )
        except Exception as exc:
            _LOG.debug("Fallback schedule extraction skipped: %s", exc)

    if clean_schedule:
        from app.scheduler import get_user_timezone, parse_time_expression
        try:
            trigger_dt = parse_time_expression(clean_schedule)
        except Exception as exc:
            return f"Could not schedule outbound Telegram voice call: {exc}"

        local_display = trigger_dt.astimezone(get_user_timezone()).strftime("%Y-%m-%d %I:%M %p %Z")
        try:
            prepared = cm.prepare_scheduled_outbound_call(
                caller_user_id=caller_user_id,
                target_user_id=target_user_id,
                trigger_time_iso=trigger_dt.isoformat(),
                purpose=effective_purpose,
                display_time=local_display,
            )
        except Exception as exc:
            return f"Could not schedule outbound Telegram voice call: {exc}"

        confirm_msg = str(prepared.get("confirmation_message") or "").strip()
        clean_purpose = str(prepared.get("purpose") or "Scheduled voice check-in").strip()
        if tg_identity is not None:
            return (
                f"SCHEDULED OUTBOUND CALL ARMED (NOT DIALING NOW — will trigger ONLY at {local_display}).\n"
                f"{confirm_msg}\n"
                f"Scheduled Time: {local_display} | Destination: Telegram user {target_user_id} | Purpose: {clean_purpose}\n"
                "Confirm ONCE now (tap Confirm or send /confirm). Once confirmed, F.R.I.D.A.Y. will automatically "
                "place the voice call at the scheduled time without asking for /confirm again."
            )
        return (
            f"SCHEDULED OUTBOUND CALL ARMED (NOT DIALING NOW — will trigger ONLY at {local_display}). "
            f"{confirm_msg} Scheduled Time: {local_display}. "
            f"Destination: Telegram user {target_user_id}. Purpose: {clean_purpose}."
        )

    # Calls from F.R.I.D.A.Y. to the MASTER owner himself need no confirmation
    # (urgent / emergency calls while the owner is busy or away from the UI).
    # Any other destination keeps the normal confirmation flow.
    is_master_self_call = bool(
        target_user_id == caller_user_id
        and hasattr(cm, "registry")
        and cm.registry.is_master(target_user_id)
    )

    try:
        prepared = cm.prepare_outbound_call(
            caller_user_id=caller_user_id,
            target_user_id=target_user_id,
            purpose=effective_purpose,
            auto_confirm_master_self=is_master_self_call,
        )
    except Exception as exc:
        return f"Could not prepare outbound Telegram voice call: {exc}"

    confirm_msg = str(prepared.get("confirmation_message") or "").strip()
    clean_purpose = str(prepared.get("purpose") or "Direct voice conversation").strip()

    if prepared.get("status") == "INITIATING_MASTER_CALL":
        return (
            f"IMMEDIATE OUTBOUND CALL INITIATED RIGHT NOW (NOT SCHEDULED FOR LATER). "
            f"{confirm_msg} Destination: Telegram user {target_user_id}. "
            f"Purpose: {clean_purpose}. The phone is ringing now; do not claim it was scheduled for a later time."
        )

    if tg_identity is not None:
        return (
            f"{confirm_msg}\n"
            f"Destination: Telegram user {target_user_id} | Purpose: {clean_purpose}\n"
            "Tap the Confirm button below (or reply /confirm) to place the call, or Cancel (/cancel) to abort."
        )
    return (
        f"{confirm_msg} Destination: Telegram user {target_user_id}. "
        f"Purpose: {clean_purpose}."
    )


TOOL = {
    "name": "make_voice_call",
    "description": (
        "Place an immediate or scheduled live outbound Telegram voice call to the Master owner ('me'), "
        "a Telegram @username, a saved Telegram contact phone number, or a numeric Telegram user ID, "
        "carry out a specified conversational task/purpose during the call, and end the call cleanly afterward. "
        "CRITICAL SCHEDULING RULE: Whenever the user mentions ANY future clock time or delay for the call "
        "(e.g. '2.24Am', 'අද 2.24Am වෙලාවට', '9:53 PM', 'in 10 minutes'), you MUST pass `schedule_at` with that time expression. "
        "NEVER omit `schedule_at` when a call time is specified, or it will dial immediately! "
        "For complex scheduled checks/conditions (e.g. 'check weather at 10:10 AM and call me ONLY if raining'), "
        "use `schedule_automated_task` instead of `make_voice_call` or `schedule_reminder`."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "target": {
                "type": "STRING",
                "description": (
                    "Who to call via Telegram: 'me' (default, calls the Master owner), "
                    "a Telegram '@username', a saved Telegram contact phone number in E.164 international format, "
                    "or a numeric Telegram user ID."
                ),
            },
            "purpose": {
                "type": "STRING",
                "description": (
                    "The conversational task, message, or instructions F.R.I.D.A.Y. should "
                    "deliver or complete during the call before hanging up politely."
                ),
            },
            "schedule_at": {
                "type": "STRING",
                "description": (
                    "REQUIRED whenever a future time is requested for the call (e.g. '2.24Am', '9:53 PM', "
                    "'in 10 minutes', '21:53', or ISO timestamp). Leave empty ONLY when the user wants an immediate call right now."
                ),
            },
        },
    },
    "handler": make_voice_call,
}