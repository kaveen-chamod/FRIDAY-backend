"""Protocol definitions, replay guard, and secret redaction for F.R.I.D.A.Y. Workspace Agent.

Enforces:
1. Strict message typing and schema validation.
2. In-memory replay attack prevention and expiration enforcement.
3. Bidirectional secret redaction so sensitive tokens/keys are never leaked.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

_LOG = logging.getLogger("friday.workspace_agent.protocol")

# ---------------------------------------------------------------------------
# Secret Redaction Patterns
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = [
    # Explicit secret assignments (e.g. API_KEY=xyz, password="xyz", token: xyz, key=xyz)
    re.compile(
        r"""(?i)([\"']?(?:api[_-]?key|secret|token|passphrase|password|auth[_-]?token|bearer|master_passphrase|key)[\"']?\s*[:=]\s*[\"']?)([a-zA-Z0-9_\-\.]{6,})([\"']?)"""
    ),
    # OpenAI / Anthropic / Google / GitHub key patterns
    re.compile(r"sk-[a-zA-Z0-9_\-]{20,}"),
    re.compile(r"sk-ant-[a-zA-Z0-9_\-]{20,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
    re.compile(r"gh[pousr]_[0-9a-zA-Z]{30,}"),
    # JSON Web Tokens (standard 3-part base64)
    re.compile(r"eyJ[a-zA-Z0-9_\-]{10,}\.eyJ[a-zA-Z0-9_\-]{10,}\.[a-zA-Z0-9_\-]{10,}"),
    # Private Key blocks
    re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z ]+ PRIVATE KEY-----"),
    # Bearer tokens in headers
    re.compile(r"(?i)bearer\s+[A-Za-z0-9\._~+\/-]+=*"),
]


def redact_secrets(text: str) -> str:
    """Scans and scrubs sensitive credentials, keys, and tokens from any text string."""
    if not text or not isinstance(text, str):
        return text

    sanitized = text

    # Redact explicit key-value assignments
    def _kv_replacer(match: re.Match) -> str:
        prefix = match.group(1)
        suffix = match.group(3) or ""
        return f"{prefix}[REDACTED]{suffix}"

    sanitized = _SECRET_PATTERNS[0].sub(_kv_replacer, sanitized)

    # Redact raw key tokens (patterns 1 through 4)
    for pattern in _SECRET_PATTERNS[1:5]:
        sanitized = pattern.sub("[REDACTED_API_KEY]", sanitized)

    # Redact JWTs
    sanitized = _SECRET_PATTERNS[5].sub("[REDACTED_JWT]", sanitized)

    # Redact Private Keys
    sanitized = _SECRET_PATTERNS[6].sub("[REDACTED_PRIVATE_KEY]", sanitized)

    # Redact Bearer headers
    sanitized = _SECRET_PATTERNS[7].sub("Bearer [REDACTED_TOKEN]", sanitized)

    return sanitized


def redact_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively redacts secrets within dictionaries and lists."""
    result: dict[str, Any] = {}
    for key, value in data.items():
        # Check if the key itself suggests a sensitive field
        is_sensitive_key = bool(
            re.search(r"(?i)(password|secret|token|passphrase|api_key|credential|private_key)", str(key))
        )
        if is_sensitive_key and isinstance(value, str):
            result[key] = "[REDACTED]"
        elif isinstance(value, str):
            result[key] = redact_secrets(value)
        elif isinstance(value, dict):
            result[key] = redact_dict(value)
        elif isinstance(value, list):
            result[key] = [
                redact_dict(item) if isinstance(item, dict)
                else redact_secrets(item) if isinstance(item, str)
                else item
                for item in value
            ]
        else:
            result[key] = value
    return result


# ---------------------------------------------------------------------------
# Replay Protection & Expiration Guard
# ---------------------------------------------------------------------------

class ReplayGuard:
    """In-memory sliding window cache to reject replayed or expired request IDs."""

    def __init__(self, max_entries: int = 10_000, max_age_seconds: float = 300.0) -> None:
        self.max_entries = max_entries
        self.max_age_seconds = max_age_seconds
        self._seen_requests: dict[str, float] = {}

    def is_valid_and_record(self, request_id: str, timestamp: float, expires_at: Optional[float] = None) -> tuple[bool, str]:
        """Validates that a request has not been seen before and is not expired.

        Returns (is_valid, rejection_reason).
        """
        now = time.time()

        # Check expiration
        if expires_at is not None and now > expires_at:
            return False, f"Request expired (now={now:.2f} > expires_at={expires_at:.2f})"

        # Check timestamp staleness
        if abs(now - timestamp) > self.max_age_seconds:
            return False, f"Request timestamp out of bounds (age={abs(now - timestamp):.1f}s)"

        # Check replay
        if request_id in self._seen_requests:
            return False, f"Duplicate request_id detected (replay attack prevention): {request_id}"

        # Clean old entries if capacity is reached
        if len(self._seen_requests) >= self.max_entries:
            self._prune(now)

        self._seen_requests[request_id] = now
        return True, ""

    def _prune(self, now: float) -> None:
        """Removes entries older than max_age_seconds."""
        cutoff = now - self.max_age_seconds
        self._seen_requests = {
            k: v for k, v in self._seen_requests.items() if v >= cutoff
        }


# ---------------------------------------------------------------------------
# Message Schemas & Types
# ---------------------------------------------------------------------------

class MessageType:
    REGISTER = "register"
    REGISTER_ACK = "register_ack"
    HEARTBEAT = "heartbeat"
    HEARTBEAT_ACK = "heartbeat_ack"
    REQUEST = "request"
    RESPONSE = "response"
    ERROR = "error"


@dataclass
class AgentRequest:
    request_id: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)
    expires_at: Optional[float] = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentRequest:
        req_id = str(data.get("request_id") or "").strip()
        if not req_id:
            raise ValueError("Missing 'request_id' in incoming request")
        action = str(data.get("action") or "").strip()
        if not action:
            raise ValueError("Missing 'action' in incoming request")

        return cls(
            request_id=req_id,
            action=action,
            params=data.get("params") or {},
            timestamp=float(data.get("timestamp", time.time())),
            expires_at=float(data["expires_at"]) if data.get("expires_at") is not None else None,
        )


@dataclass
class AgentResponse:
    request_id: str
    success: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        resp: dict[str, Any] = {
            "type": MessageType.RESPONSE,
            "request_id": self.request_id,
            "success": self.success,
            "data": redact_dict(self.data),
            "timestamp": self.timestamp,
        }
        if self.error:
            resp["error"] = redact_secrets(self.error)
        return resp
