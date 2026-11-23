"""
Guest auto-registration, rate-limiting, and identity verification for Telegram voice callers.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from app import access_control
from memory.persistence import get_persistence_store

_LOG = logging.getLogger("friday.telegram_voice.guest_registry")


def _clean_text(value: Any, limit: int = 50) -> str:
    """Sanitize carrier and profile strings to prevent injection or corruption."""
    text = "".join(ch if (ch.isprintable() and ch not in "<>&\"'`{}\\") else " "
                   for ch in str(value or ""))
    return " ".join(text.split())[:limit]


class GuestRegistry:
    def __init__(self, store: Any | None = None, persistence_store: Any | None = None) -> None:
        self.store = store or persistence_store or get_persistence_store()
        self._admission_lock = threading.Lock()
        self._calls_by_user: dict[int, list[float]] = {}
        self._calls_today: list[float] = []

    def resolve_caller(
        self,
        user_id: int,
        username: str = "",
        first_name: str = "",
        last_name: str = "",
        phone_number: str = "",
    ) -> dict[str, Any]:
        """
        Resolve or auto-register a caller.
        Strictly grounds identity in the numeric user_id.
        """
        if not isinstance(user_id, int) or user_id <= 0:
            raise ValueError(f"Invalid Telegram user_id: {user_id}. Must be positive integer.")

        clean_user = _clean_text(username, 40)
        clean_first = _clean_text(first_name, 40)
        clean_last = _clean_text(last_name, 40)
        clean_phone = _clean_text(phone_number, 20)

        # 1. Check if user is Master or recognized Family member
        owner_id = access_control.get_configured_telegram_owner_id()
        identity = access_control.resolve_telegram_identity(user_id, owner_id=owner_id)
        is_owner = identity.get("is_owner", False)
        assigned_role = identity.get("role", "GUEST")

        if is_owner:
            role = "MASTER"
        elif assigned_role and assigned_role != "GUEST":
            role = assigned_role
        else:
            role = "GUEST"

        # 2. Persist or fetch from database
        guest_rec = self.store.register_or_update_guest(
            user_id=user_id,
            username=clean_user,
            first_name=clean_first,
            last_name=clean_last,
            phone_number=clean_phone,
            role=role,
            metadata={
                "is_owner": is_owner,
                "profile_id": identity.get("profile_id", "telegram_guest"),
            },
        )

        display_name = f"{clean_first} {clean_last}".strip() or clean_user or f"User-{user_id}"

        return {
            "user_id": user_id,
            "display_name": display_name,
            "username": clean_user,
            "phone_number": clean_phone,
            "role": role,
            "is_owner": is_owner,
            "is_blocked": guest_rec.get("is_blocked", False),
            "total_calls": guest_rec.get("total_calls", 0),
        }

    def check_admission(
        self,
        user_id: int,
        active_calls_count: int,
        max_concurrent: int = 1,
        max_user_hour: int = 3,
        max_day: int = 30,
    ) -> tuple[bool, str]:
        """
        Check rate limits and admission.
        Master is exempt from rate limit gating.
        """
        if not isinstance(user_id, int) or user_id <= 0:
            return False, "invalid_user_id"

        # Fetch guest to check block status
        guest = self.store.get_guest(user_id)
        if guest and guest.get("is_blocked"):
            _LOG.warning("Voice call rejected for blocked user_id=%s", user_id)
            return False, "user_blocked"

        # Check if caller is Master
        owner_id = access_control.get_configured_telegram_owner_id()
        if owner_id and user_id == owner_id:
            if active_calls_count >= max_concurrent:
                return False, "all_lines_busy"
            return True, "admitted_master"

        now = time.time()
        with self._admission_lock:
            # Clean today calls (last 24 hours)
            self._calls_today[:] = [t for t in self._calls_today if now - t < 86400]
            if len(self._calls_today) >= max_day:
                _LOG.warning("Voice call rejected: daily system limit (%d) reached", max_day)
                return False, "daily_system_limit_reached"

            # Check concurrent calls
            if active_calls_count >= max_concurrent:
                _LOG.warning("Voice call rejected: active calls (%d) >= max (%d)", active_calls_count, max_concurrent)
                return False, "all_lines_busy"

            # Clean and check user's hourly calls
            user_history = self._calls_by_user.get(user_id, [])
            user_history = [t for t in user_history if now - t < 3600]
            if len(user_history) >= max_user_hour:
                _LOG.warning("Voice call rejected for user_id=%d: hourly limit (%d) reached", user_id, max_user_hour)
                return False, "hourly_user_limit_reached"

            # Record call attempt timestamp
            user_history.append(now)
            self._calls_by_user[user_id] = user_history
            self._calls_today.append(now)

        return True, "admitted"

    def is_master(self, user_id: int) -> bool:
        """Check if numeric user_id belongs to the Master owner."""
        owner_id = access_control.get_configured_telegram_owner_id()
        return bool(owner_id and user_id == owner_id)

    def is_blocked(self, user_id: int) -> bool:
        """Check if numeric user_id is explicitly blocked."""
        guest = self.store.get_guest(user_id)
        return bool(guest and guest.get("is_blocked"))

    def can_admit_call(
        self,
        user_id: int,
        active_calls_count: int = 0,
        max_concurrent: int | None = None,
        max_user_hour: int | None = None,
    ) -> tuple[bool, str, str]:
        """
        Check if an incoming call can be admitted.
        Auto-registers unknown callers as GUEST.
        Returns: (can_admit: bool, role: str, reason: str)
        """
        caller_info = self.resolve_caller(user_id)
        role = caller_info["role"]
        is_blocked = caller_info.get("is_blocked", False)

        if is_blocked:
            return False, role, "GUEST_BLOCKED"

        mc = max_concurrent if max_concurrent is not None else 1
        mu = max_user_hour if max_user_hour is not None else 3

        admitted, reason = self.check_admission(
            user_id=user_id,
            active_calls_count=active_calls_count,
            max_concurrent=mc,
            max_user_hour=mu,
        )

        if not admitted:
            return False, role, reason

        return True, role, "ADMITTED"

