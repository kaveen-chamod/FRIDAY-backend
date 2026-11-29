"""
Action: hangup_voice_call
F.R.I.D.A.Y. Action for terminating or disconnecting an ongoing Telegram voice call cleanly.
Auto-discovered by core/action_loader.py and registered with CapabilityEngine.
"""
from __future__ import annotations

import logging
from typing import Any

from app import access_control

_LOG = logging.getLogger("friday.actions.hangup_voice_call")


def hangup_voice_call(
    immediate: bool = False,
    reason: str = "NORMAL_HANGUP",
    target_user_id: int | None = None,
    **kwargs: Any,
) -> str:
    """
    Terminate or disconnect an ongoing Telegram voice call cleanly.
    Enforces RBAC: GUEST callers cannot terminate another user's call.
    """
    role = access_control.current_role()
    from app.telegram_voice.call_manager import CallManager

    cm = CallManager.get_active_instance()
    if cm is None:
        return "No active Telegram voice call manager is currently available."

    active_session = cm.get_active_session(target_user_id)
    if active_session is None:
        return "No active voice call found to terminate."

    # RBAC check: GUEST callers may only hang up their own active call
    if target_user_id is not None and target_user_id != active_session.numeric_user_id:
        if role != "MASTER":
            _LOG.warning(
                "Unauthorized hangup attempt in action: role=%s tried to terminate user_id=%d",
                role,
                target_user_id,
            )
            return "Permission denied: Guest callers cannot terminate another user's call."

    uid = active_session.numeric_user_id
    cm.schedule_hangup(
        uid,
        immediate=immediate,
        reason=reason,
        caller_id=uid if role == "GUEST" else None,
        caller_role=role,
    )

    if immediate:
        return "Sir, terminating the voice call immediately." if role == "MASTER" else "Terminating the voice call immediately."
    return "Sir, ending the voice call now. Goodbye." if role == "MASTER" else "Ending the voice call now. Goodbye."


TOOL = {
    "name": "hangup_voice_call",
    "description": (
        "Terminate or disconnect an ongoing Telegram voice call cleanly. "
        "Use when the caller says goodbye, asks to hang up, end the call, disconnect, "
        "or when the voice conversation is finished."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "immediate": {
                "type": "BOOLEAN",
                "description": "If true, terminates the call immediately without waiting for goodbye audio. If false (default), allows final goodbye audio to finish playing.",
            },
            "reason": {
                "type": "STRING",
                "description": "Reason for ending the call (e.g. 'USER_REQUESTED', 'CONVERSATION_FINISHED', 'NORMAL_HANGUP').",
            },
            "target_user_id": {
                "type": "INTEGER",
                "description": "Optional numeric Telegram user ID to terminate. If omitted, targets the caller's active voice session.",
            },
        },
    },
    "handler": hangup_voice_call,
}
