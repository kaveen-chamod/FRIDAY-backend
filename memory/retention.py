"""
memory/retention.py — Configurable database retention policies, audit-aware safety guards,
and dry-run preview capabilities for F.R.I.D.A.Y. persistence.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

_LOG = logging.getLogger("friday.retention")


@dataclass
class RetentionPolicy:
    """
    Retention policy configuration for F.R.I.D.A.Y. database records.
    Defaults to enabled=False to strictly prevent unconfigured deletions.
    """
    enabled: bool = False
    chat_history_days: int = 90
    call_records_days: int = 90
    guest_inactive_days: int = 180
    max_batch_size: int = 500
    preserve_emergencies: bool = True
    preserve_security_audits: bool = True
    preserve_blocked_guests: bool = True
    preserve_family_and_master_guests: bool = True
    preserve_flagged_sessions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RetentionPolicy:
        valid_keys = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid_keys)

    def get_cutoffs(self, now: datetime | None = None) -> dict[str, datetime]:
        base = now or datetime.now(timezone.utc)
        return {
            "chat_history": base - timedelta(days=max(1, self.chat_history_days)),
            "telegram_call_records": base - timedelta(days=max(1, self.call_records_days)),
            "telegram_guests": base - timedelta(days=max(1, self.guest_inactive_days)),
        }


@dataclass
class RetentionPreview:
    """Result of a dry-run retention inspection."""
    enabled: bool
    cutoffs: dict[str, str]
    eligible_counts: dict[str, int]
    sample_ids: dict[str, list[str | int]]
    preserved_counts: dict[str, int]
    policy: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RetentionResult:
    """Result of an applied retention cleanup run."""
    enabled: bool
    dry_run: bool
    deleted_counts: dict[str, int]
    preserved_counts: dict[str, int]
    duration_seconds: float
    errors: list[str] = field(default_factory=list)
    status: str = "SUCCESS"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
