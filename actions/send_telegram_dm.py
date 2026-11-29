"""
actions/send_telegram_dm.py — Owner-only Telegram Userbot Direct Message relay tool.

Allows F.R.I.D.A.Y. (on MASTER owner command) to prepare a Telegram direct
message to a numeric user ID, @username, or phone number (+94...) via the
connected Telethon user account, gated by core/confirm.py single-use confirmation.
Replies from the recipient are automatically relayed back to the MASTER owner.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any

from app import access_control
from app.telegram_voice.call_manager import CallManager

_LOG = logging.getLogger("friday.actions.send_telegram_dm")


def _extract_caller_user_id(cm: CallManager) -> int | None:
    tg = access_control.current_telegram_identity()
    if tg and isinstance(tg.get("user_id"), int) and tg["user_id"] > 0:
        return int(tg["user_id"])
    registry = getattr(cm, "registry", None)
    if registry and hasattr(registry, "get_master_user_ids"):
        ids = registry.get_master_user_ids()
        if ids:
            return int(next(iter(ids)))
    return None


def send_telegram_dm(
    parameters: dict[str, Any] | None = None,
    response: Any = None,
    player: Any = None,
    session_memory: Any = None,
    **kwargs: Any,
) -> str:
    """
    Prepare a confirmation-gated Telegram direct message (DM) to a third-party
    contact, phone number, or @username via the Telethon user account.
    """
    if access_control.current_role() != "MASTER":
        tg = access_control.current_telegram_identity()
        is_owner_tg = bool(tg and tg.get("is_owner") and tg.get("enrolled_role") == "MASTER")
        if not is_owner_tg:
            return "[SECURITY ERROR] Only the MASTER owner may send Telegram direct messages."

    params = parameters or {}
    target = (
        params.get("target")
        or params.get("recipient")
        or params.get("phone_number")
        or params.get("user_id")
        or kwargs.get("target")
        or ""
    )
    message = (
        params.get("message")
        or params.get("message_text")
        or params.get("text")
        or kwargs.get("message")
        or ""
    )

    target_str = str(target or "").strip()
    message_str = str(message or "").strip()
    if not target_str:
        return "Please specify a recipient phone number (+94...), @username, or Telegram user ID."
    if not message_str:
        return "Please specify the message text to send."

    cm = CallManager.get_active_instance()
    if cm is None:
        return "Telegram Userbot client is not running right now. Start Telegram Voice/Userbot first."

    caller_id = _extract_caller_user_id(cm)
    if caller_id is None:
        return "[SECURITY ERROR] Could not verify MASTER Telegram identity."

    loop = cm._get_loop() if hasattr(cm, "_get_loop") else None
    try:
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(cm.resolve_target_with_label(target_str, caller_id), loop)
            target_user_id, target_label = fut.result(timeout=15.0)
        else:
            target_user_id, target_label = asyncio.run(cm.resolve_target_with_label(target_str, caller_id))
    except concurrent.futures.TimeoutError:
        return f"Timed out while looking up Telegram contact '{target_str}'."
    except Exception as exc:
        _LOG.warning("Failed to resolve Telegram DM target '%s': %s", target_str, exc)
        return f"Could not resolve Telegram user '{target_str}': {exc}"

    try:
        prep = cm.prepare_outbound_message(
            caller_user_id=caller_id,
            target_user_id=target_user_id,
            message_text=message_str,
            target_label=target_label,
        )
    except Exception as exc:
        _LOG.warning("Failed to prepare outbound Telegram DM for %s: %s", target_str, exc)
        return f"Could not prepare Telegram DM: {exc}"

    display = f"{target_label} (ID: {target_user_id})" if target_label and str(target_user_id) != target_label else str(target_user_id)
    return (
        f"[CONFIRMATION_REQUIRED] Prepared Telegram DM to {display}.\n"
        f"Message: {prep.get('message_text', message_str)}\n"
        f"{prep.get('confirmation_message', 'Please confirm in Telegram to send.')}\n"
        "(Replies from them within 24 hours will automatically be forwarded back to you.)"
    )


TOOL = {
    "name": "send_telegram_dm",
    "description": (
        "Sends a Telegram direct message (DM) to a contact, phone number (international E.164 format), @username, or user ID "
        "via F.R.I.D.A.Y.'s Telegram user account (requires MASTER confirmation). Use this when the owner asks "
        "to text/message someone on Telegram or as a fallback when a Telegram voice call is blocked by recipient privacy settings. "
        "Incoming replies from that person are automatically forwarded back to the owner."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "target": {
                "type": "STRING",
                "description": "Recipient phone number in international format, Telegram @username, or numeric Telegram user ID.",
            },
            "message": {
                "type": "STRING",
                "description": "Message text to send to the recipient.",
            },
        },
        "required": ["target", "message"],
    },
    "handler": send_telegram_dm,
}
