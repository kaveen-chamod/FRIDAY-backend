from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from contextvars import ContextVar
from pathlib import Path
from typing import Any


_LOG = logging.getLogger("friday.access")
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_CONFIG_ROOT = _PROJECT_ROOT / "config"

# Config directory එක ආරක්ෂිතව තෝරා ගැනීම (Cloud & Local)
_custom_dir = os.environ.get("FRIDAY_CONFIG_DIR", "").strip()
if _custom_dir:
    _CONFIG_ROOT = Path(_custom_dir).expanduser().resolve()
else:
    _CONFIG_ROOT = _DEFAULT_CONFIG_ROOT.resolve()

_CONFIG_ROOT.mkdir(parents=True, exist_ok=True)

MASTER_AUTH_FILE = _CONFIG_ROOT / "master_auth.json"
SPEAKER_KEY_FILE = _CONFIG_ROOT / "speaker_token.key"
_CONFIG_ROOTS = {_DEFAULT_CONFIG_ROOT.resolve(), _CONFIG_ROOT}
_PROTECTED_CORE_FILES = frozenset(
    (_PROJECT_ROOT / "core" / name).resolve()
    for name in ( "path_guard.py", "sandbox.py")
)
_PBKDF2_ITERATIONS = 600_000
_MIN_PASSPHRASE_LENGTH = 16

# Token එක විනාඩි 2කින් expire වීම වළක්වා පැය 24ක් (86400s) වලංගු වන සේ සැකසීම
_SPEAKER_TOKEN_TTL = 86400

_AUTH_LOCK = threading.RLock()
_ATTEMPT_LOCK = threading.Lock()
_FAILED_ATTEMPTS: deque[float] = deque()
_LOCKED_UNTIL = 0.0
_ATTEMPT_WINDOW_SECONDS = 300.0
_MAX_FAILED_ATTEMPTS = 5
_speaker_secret_cache: str | None = None

ROLES = ("MASTER", "FATHER", "MOTHER", "BROTHER", "SISTER", "GUEST")
_role_context: ContextVar[str] = ContextVar("friday_role", default="GUEST")
_passphrase_context: ContextVar[str | None] = ContextVar(
    "friday_master_passphrase", default=None
)

_GUEST_TOOLS = frozenset({
    "weather_report",
    "web_search",
    "transform_visual",
    "simulate_circuit_dynamics",
    "show_visual",
    "schedule_reminder",
    "list_reminders",
    "cancel_reminder",
    "list_capabilities",
    "plan_task_execution",
    "hangup_voice_call",
})
_STANDARD_TOOLS = _GUEST_TOOLS | frozenset({
    "youtube_video", "spotify_control", "flight_finder",
})
_MOTHER_TOOLS = _STANDARD_TOOLS | frozenset({
    "iot_control", "reminder", "remember_intention",
    "proactive_planner", "save_memory", "recall_memory", "memory_health",
    "audit_capabilities",
})
_PARENT_ROLES = frozenset({"FATHER", "MOTHER"})


class MasterAuthError(ValueError):
    pass


def current_role() -> str:
    role = _role_context.get()
    return role if role in ROLES else "GUEST"


def current_master_passphrase() -> str | None:
    return _passphrase_context.get()


def enter_request_context(role: str, passphrase: str | None = None):
    normalized = role.upper() if isinstance(role, str) else "GUEST"
    if normalized not in ROLES:
        normalized = "GUEST"
    return (
        _role_context.set(normalized),
        _passphrase_context.set(passphrase),
    )


def leave_request_context(tokens) -> None:
    role_token, passphrase_token = tokens
    _passphrase_context.reset(passphrase_token)
    _role_context.reset(role_token)


def is_verified_telegram_owner(tg: dict[str, Any] | None = None) -> bool:
    """Return True ONLY when identity is strictly verified as Master's configured Telegram account/ID."""
    ident = tg if tg is not None else current_telegram_identity()
    if not isinstance(ident, dict):
        return False
    if not ident.get("is_owner") or ident.get("enrolled_role") != "MASTER":
        return False
    configured_owner = get_configured_telegram_owner_id()
    uid = ident.get("telegram_user_id") if ident.get("telegram_user_id") is not None else ident.get("user_id")
    if configured_owner is not None:
        return isinstance(uid, int) and uid > 0 and uid == configured_owner
    return True


_OWNER_TELEGRAM_ADMIN_TOOLS = frozenset({
    "make_voice_call",
    "schedule_automated_task",
    "send_telegram_dm",
    "build_and_run_tool",
    "manage_master_rule",
    "personal_planner",
    "email_gmail",
    "calendar_google",
    "agent_manager",
    "browser_control",
    "system_status",
    "security_scanner",
    "code_helper",
    "file_processor",
})


def role_for_tool(name: str, *, mother_home_access: bool = True) -> bool:
    role = current_role()
    if role == "MASTER":
        return True
    if name == "forex_report":
        return is_verified_telegram_owner()
    if name in _OWNER_TELEGRAM_ADMIN_TOOLS:
        return is_verified_telegram_owner()
    if role in {"BROTHER", "SISTER"}:
        return name in _STANDARD_TOOLS
    if role in _PARENT_ROLES:
        return name in (_MOTHER_TOOLS if mother_home_access else _STANDARD_TOOLS)
    return name in _GUEST_TOOLS


def register_dynamic_tool_permission(name: str, allowed_for_standard: bool = True) -> None:
    """Register a dynamically loaded tool into role sets."""
    global _STANDARD_TOOLS, _MOTHER_TOOLS
    if allowed_for_standard:
        _STANDARD_TOOLS = _STANDARD_TOOLS | frozenset({name})
        _MOTHER_TOOLS = _MOTHER_TOOLS | frozenset({name})


_telegram_identity_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "friday_telegram_identity", default=None
)


def current_telegram_identity() -> dict[str, Any] | None:
    return _telegram_identity_context.get()


def enter_telegram_identity_context(identity: dict[str, Any] | None):
    return _telegram_identity_context.set(identity)


def leave_telegram_identity_context(token: Any) -> None:
    try:
        _telegram_identity_context.reset(token)
    except Exception:
        pass


def get_configured_telegram_owner_id(*, allowed_ids: frozenset[int] | None = None) -> int | None:
    """Return the configured Telegram Owner User ID, if any.
    In production, FRIDAY_TELEGRAM_OWNER_ID must be explicitly configured and must
    belong to the allowed Telegram user list. Silent fallback to the first allowed user
    is strictly forbidden in production.
    """
    raw_owner = os.environ.get("FRIDAY_TELEGRAM_OWNER_ID", "").strip()
    raw_allowed = os.environ.get("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "").strip()

    parsed_allowed: set[int] = set()
    if allowed_ids is not None:
        parsed_allowed.update(allowed_ids)
    if raw_allowed:
        for item in raw_allowed.split(","):
            item = item.strip()
            if re.fullmatch(r"[1-9]\d*", item):
                parsed_allowed.add(int(item))

    if raw_owner:
        if not re.fullmatch(r"[1-9]\d*", raw_owner):
            _LOG.warning("FRIDAY_TELEGRAM_OWNER_ID must be a positive numeric Telegram user ID.")
            return None
        owner_id = int(raw_owner)
        if parsed_allowed and owner_id not in parsed_allowed:
            _LOG.warning(
                "Security check failed: FRIDAY_TELEGRAM_OWNER_ID (%d) is not in FRIDAY_TELEGRAM_ALLOWED_USER_IDS. Access denied.",
                owner_id,
            )
            return None
        return owner_id

    # If no explicit owner ID configured:
    is_prod = (
        os.environ.get("FRIDAY_ENV", "").strip().lower() in ("production", "prod")
        or os.environ.get("ENVIRONMENT", "").strip().lower() in ("production", "prod")
    )
    if is_prod:
        _LOG.warning(
            "Production security enforcement: FRIDAY_TELEGRAM_OWNER_ID is not configured. "
            "No Telegram user will be recognized as Master owner (all Telegram users will operate as GUEST)."
        )
        return None

    # In dev/test environments with exactly one allowed user, allow single-user test convenience
    if len(parsed_allowed) == 1:
        return next(iter(parsed_allowed))

    return None


def get_configured_telegram_family_roles() -> dict[int, str]:
    """Parse explicit family role mappings from FRIDAY_TELEGRAM_FAMILY_ROLES.
    Supports either JSON object or comma-delimited 'userid:role' pairs.
    Only valid family roles ('FATHER', 'MOTHER', 'BROTHER', 'SISTER', 'GUEST') are accepted.
    MASTER cannot be statically assigned.
    """
    raw = os.environ.get("FRIDAY_TELEGRAM_FAMILY_ROLES", "").strip()
    if not raw:
        return {}
    mappings: dict[int, str] = {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            for k, v in data.items():
                if str(k).isdigit() and str(v).upper() in ("MOTHER", "BROTHER", "SISTER", "GUEST", "FATHER"):
                    mappings[int(k)] = str(v).upper()
            return mappings
    except Exception:
        pass
    for part in raw.split(","):
        if ":" in part:
            uid_str, role_str = part.split(":", 1)
            uid_str = uid_str.strip()
            role_str = role_str.strip().upper()
            if uid_str.isdigit() and role_str in ("MOTHER", "BROTHER", "SISTER", "GUEST", "FATHER"):
                mappings[int(uid_str)] = role_str
    return mappings


def resolve_telegram_identity(
    user_id: int | None, *, owner_id: int | None = None
) -> dict[str, Any]:
    """Resolves Telegram sender identity strictly from the authenticated numeric user ID.
    Usernames, display names, phone numbers, or message contents are never used.
    
    If user_id matches the configured Telegram owner ID:
      Returns owner identity (profile_id="master_owner", name="Sir", role="FATHER", enrolled_role="MASTER", is_owner=True).
    Otherwise:
      Returns assigned family role from FRIDAY_TELEGRAM_FAMILY_ROLES or GUEST role.
    """
    if not isinstance(user_id, int) or user_id <= 0:
        return {
            "profile_id": "telegram_guest",
            "name": "Guest",
            "role": "GUEST",
            "enrolled_role": "GUEST",
            "is_owner": False,
            "channel": "telegram",
        }

    effective_owner = owner_id if owner_id is not None else get_configured_telegram_owner_id()
    if effective_owner is not None and user_id == effective_owner:
        return {
            "profile_id": "master_owner",
            "name": "Sir",
            "role": "FATHER",
            "enrolled_role": "MASTER",
            "is_owner": True,
            "telegram_user_id": user_id,
            "channel": "telegram",
        }

    family_roles = get_configured_telegram_family_roles()
    assigned_role = family_roles.get(user_id, "GUEST")
    assigned_name = (
        "Madam" if assigned_role == "MOTHER"
        else ("Brother" if assigned_role == "BROTHER"
        else ("Sister" if assigned_role == "SISTER"
        else "Guest"))
    )

    return {
        "profile_id": f"telegram_{user_id}",
        "name": assigned_name,
        "role": assigned_role,
        "enrolled_role": assigned_role,
        "is_owner": False,
        "telegram_user_id": user_id,
        "channel": "telegram",
    }


def assert_safe_write_target(path: str | os.PathLike, *, internal_secret: bool = False) -> Path:
    """Block core-security and config writes outside narrowly named auth stores."""
    target = Path(path).expanduser().resolve(strict=False)
    if target in _PROTECTED_CORE_FILES:
        raise PermissionError("Writes to protected core security files are forbidden.")
    if not any(_is_relative_to(target, root) for root in _CONFIG_ROOTS):
        return target

    allowed_secrets = {MASTER_AUTH_FILE.resolve(), SPEAKER_KEY_FILE.resolve()}

    # නිවැරදි කිරීම: .tmp තාවකාලික auth ගොනු ලිවීමට අවසර ලබා දීම (Fixes PermissionError)
    is_temp_secret = (
        (target.parent == MASTER_AUTH_FILE.parent.resolve() and target.name.startswith(MASTER_AUTH_FILE.name) and target.name.endswith(".tmp")) or
        (target.parent == SPEAKER_KEY_FILE.parent.resolve() and target.name.startswith(SPEAKER_KEY_FILE.name) and target.name.endswith(".tmp"))
    )

    if internal_secret and (target in allowed_secrets or is_temp_secret):
        return target
    raise PermissionError("Writes to root configuration files are forbidden.")


def _is_relative_to(target: Path, parent: Path) -> bool:
    try:
        target.relative_to(parent)
        return True
    except ValueError:
        return False


def permitted_declarations(declarations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        item for item in declarations
        if isinstance(item, dict) and role_for_tool(str(item.get("name", "")))
    ]


def require_master_passphrase(passphrase: str | None) -> None:
    if not verify_master_passphrase(passphrase):
        _LOG.warning("Master authorization denied.")
        raise MasterAuthError("Valid Master Passphrase verification is required.")


def configure_master_passphrase(passphrase: str) -> None:
    if not isinstance(passphrase, str) or len(passphrase) < _MIN_PASSPHRASE_LENGTH:
        raise ValueError("Master Passphrase must contain at least 16 characters.")
    if len(passphrase) > 1024:
        raise ValueError("Master Passphrase is too long.")

    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt, _PBKDF2_ITERATIONS
    )
    record = {
        "version": 1,
        "algorithm": "pbkdf2_sha256",
        "iterations": _PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "digest": base64.b64encode(digest).decode("ascii"),
    }
    with _AUTH_LOCK:
        if MASTER_AUTH_FILE.exists():
            raise MasterAuthError(
                "Master Passphrase is already configured; setup cannot replace it."
            )
        MASTER_AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
        assert_safe_write_target(MASTER_AUTH_FILE, internal_secret=True)
        temporary = MASTER_AUTH_FILE.with_name(
            MASTER_AUTH_FILE.name + "." + secrets.token_hex(8) + ".tmp"
        )
        assert_safe_write_target(temporary, internal_secret=True)
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(record, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, MASTER_AUTH_FILE)
            try:
                from app.backup_manager import notify_persistent_write
                notify_persistent_write("master_auth")
            except Exception:
                pass
        finally:
            temporary.unlink(missing_ok=True)


def master_passphrase_configured() -> bool:
    return MASTER_AUTH_FILE.is_file()


def verify_master_passphrase(passphrase: str | None) -> bool:
    global _LOCKED_UNTIL
    if not isinstance(passphrase, str) or not passphrase or len(passphrase) > 1024:
        return False
    now = time.monotonic()
    with _ATTEMPT_LOCK:
        if now < _LOCKED_UNTIL:
            return False
        while _FAILED_ATTEMPTS and now - _FAILED_ATTEMPTS[0] > _ATTEMPT_WINDOW_SECONDS:
            _FAILED_ATTEMPTS.popleft()
    with _AUTH_LOCK:
        try:
            record = json.loads(MASTER_AUTH_FILE.read_text(encoding="utf-8"))
            if (
                record.get("version") != 1
                or record.get("algorithm") != "pbkdf2_sha256"
                or record.get("iterations") != _PBKDF2_ITERATIONS
            ):
                raise ValueError("Unsupported Master Passphrase record.")
            salt = base64.b64decode(record["salt"], validate=True)
            expected = base64.b64decode(record["digest"], validate=True)
        except FileNotFoundError:
            return False
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Master Passphrase configuration is unreadable.") from exc

    actual = hashlib.pbkdf2_hmac(
        "sha256", passphrase.encode("utf-8"), salt, _PBKDF2_ITERATIONS
    )
    verified = hmac.compare_digest(actual, expected)
    with _ATTEMPT_LOCK:
        if verified:
            _FAILED_ATTEMPTS.clear()
            _LOCKED_UNTIL = 0.0
        else:
            now = time.monotonic()
            _FAILED_ATTEMPTS.append(now)
            if len(_FAILED_ATTEMPTS) >= _MAX_FAILED_ATTEMPTS:
                _LOCKED_UNTIL = now + _ATTEMPT_WINDOW_SECONDS
                _FAILED_ATTEMPTS.clear()
                _LOG.warning("Master authorization temporarily rate-limited.")
    return verified


_REDACTED_PASSPHRASE_PLACEHOLDER = "[REDACTED_MASTER_PASSPHRASE]"

_SPOKEN_PASSPHRASE_PATTERNS = [
    re.compile(
        r"(?:master\s+)?(?:passphrase|password|passcode|pass\s*code|clearance\s*code|auth\s*code|authorization\s*code)\s*(?:is|to|=|:)?\s*['\"]?([A-Za-z0-9@#\$\-_!+=.]{8,})['\"]?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:authenticate|authorize|verify)\s+(?:with\s+)?(?:master\s+)?(?:passphrase|password|code)?\s*[:=]?\s*['\"]?([A-Za-z0-9@#\$\-_!+=.]{8,})['\"]?",
        re.IGNORECASE,
    ),
]


def extract_spoken_passphrase(text: str) -> tuple[str | None, str]:
    """
    Extracts potential Master Passphrase from a spoken transcript or typed text,
    and returns a tuple of (extracted_passphrase, redacted_text).
    """
    if not isinstance(text, str) or not text.strip():
        return None, text

    candidate: str | None = None
    redacted = text

    for pattern in _SPOKEN_PASSPHRASE_PATTERNS:
        match = pattern.search(text)
        if match:
            raw_cand = match.group(1).strip().rstrip(".,!?;:'\"")
            if len(raw_cand) >= 8:
                candidate = raw_cand
                redacted = text[:match.start(1)] + _REDACTED_PASSPHRASE_PLACEHOLDER + text[match.end(1):]
                break

    if not candidate:
        words = text.strip().split()
        if len(words) == 1:
            raw_cand = words[0].strip().rstrip(".,!?;:'\"")
            if len(raw_cand) >= _MIN_PASSPHRASE_LENGTH:
                candidate = raw_cand
                redacted = _REDACTED_PASSPHRASE_PLACEHOLDER

    return candidate, redacted


def redact_passphrase_from_text(text: str, passphrase: str | None = None) -> str:
    """
    Ensures that any cleartext passphrase or spoken passphrase syntax in text
    is sanitized and replaced with [REDACTED_MASTER_PASSPHRASE].
    """
    if not isinstance(text, str) or not text:
        return text
    result = text
    if passphrase and isinstance(passphrase, str) and len(passphrase) >= 4:
        result = result.replace(passphrase, _REDACTED_PASSPHRASE_PLACEHOLDER)
    _, cleaned = extract_spoken_passphrase(result)
    return cleaned


def verify_voice_master_authorization(
    speaker: dict[str, Any] | None, passphrase: str | None
) -> tuple[bool, str]:
    """
    Dual-Factor Voice Master Authorization Gate:
    Requires BOTH Identity Verification (Voice ID as MASTER)
    AND Knowledge Verification (Passphrase matching stored PBKDF2 hash).
    """
    if not passphrase:
        return False, "PASSPHRASE_MISSING"

    # Enforce PBKDF2 verification with built-in rate-limiting
    passphrase_valid = verify_master_passphrase(passphrase)
    if not passphrase_valid:
        return False, "PASSPHRASE_INVALID"

    # Verify Voice Identity
    if not speaker:
        return False, "VOICE_ID_UNAVAILABLE"

    speaker_role = str(speaker.get("role") or "").upper()
    enrolled_role = str(speaker.get("enrolled_role") or "").upper()
    has_profile = bool(speaker.get("profile_id"))

    if not has_profile or (speaker_role != "MASTER" and enrolled_role != "MASTER"):
        return False, "VOICE_ID_UNAUTHORIZED"

    return True, "AUTHORIZED"


def issue_speaker_token(
    profile_id: str, role: str, signing_secret: str, *, now: int | None = None
) -> str:
    if role not in ROLES or role == "GUEST" or not profile_id:
        raise ValueError("A verified enrolled speaker is required.")
    issued_at = int(time.time() if now is None else now)
    payload = {
        "profile_id": profile_id,
        "role": role,
        "iat": issued_at,
        "exp": issued_at + _SPEAKER_TOKEN_TTL,
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    signature = hmac.new(
        signing_secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
    ).digest()
    return f"{encoded}.{base64.urlsafe_b64encode(signature).rstrip(b'=').decode('ascii')}"


def load_speaker_signing_secret() -> str:
    global _speaker_secret_cache
    with _AUTH_LOCK:
        if _speaker_secret_cache:
            return _speaker_secret_cache
        configured = os.environ.get("FRIDAY_SPEAKER_TOKEN_SECRET", "").strip()
        if configured:
            if len(configured) < 32:
                raise RuntimeError(
                    "FRIDAY_SPEAKER_TOKEN_SECRET must contain at least 32 characters."
                )
            _speaker_secret_cache = configured
            return configured
        try:
            encoded = SPEAKER_KEY_FILE.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            try:
                assert_safe_write_target(SPEAKER_KEY_FILE, internal_secret=True)
                SPEAKER_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
                key = secrets.token_bytes(32)
                encoded = base64.b64encode(key).decode("ascii")
                descriptor = os.open(
                    SPEAKER_KEY_FILE,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
            except FileExistsError:
                try:
                    encoded = SPEAKER_KEY_FILE.read_text(encoding="ascii").strip()
                except (OSError, UnicodeDecodeError) as exc:
                    raise RuntimeError(
                        "Could not read the local speaker-token signing key."
                    ) from exc
            except OSError as exc:
                raise RuntimeError(
                    "Could not create the local speaker-token signing key."
                ) from exc
            else:
                try:
                    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                        stream.write(encoded)
                        stream.flush()
                        os.fsync(stream.fileno())
                except OSError as exc:
                    try:
                        SPEAKER_KEY_FILE.unlink(missing_ok=True)
                    except OSError:
                        _LOG.exception("Could not remove incomplete speaker-token key.")
                    raise RuntimeError(
                        "Could not persist the local speaker-token signing key."
                    ) from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError("Could not read the local speaker-token signing key.") from exc
        try:
            raw_key = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise RuntimeError("The local speaker-token signing key is invalid.") from exc
        if len(raw_key) != 32:
            raise RuntimeError("The local speaker-token signing key has an invalid length.")
        _speaker_secret_cache = base64.urlsafe_b64encode(raw_key).decode("ascii")
        return _speaker_secret_cache


def verify_speaker_token(
    token: str | None, signing_secret: str, *, now: int | None = None
) -> dict[str, str] | None:
    if not isinstance(token, str) or len(token) > 2048:
        return None
    try:
        encoded, encoded_signature = token.split(".", 1)
        signature = base64.urlsafe_b64decode(
            encoded_signature + "=" * (-len(encoded_signature) % 4)
        )
        expected = hmac.new(
            signing_secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(payload_bytes.decode("utf-8"))
        current_time = int(time.time() if now is None else now)
        if (
            payload["role"] not in ROLES
            or payload["role"] == "GUEST"
            or not isinstance(payload["profile_id"], str)
            or not payload["profile_id"]
            or not isinstance(payload["iat"], int)
            or not isinstance(payload["exp"], int)
            or payload["iat"] > current_time + 30
            or payload["exp"] <= current_time
            or payload["exp"] - payload["iat"] > _SPEAKER_TOKEN_TTL
        ):
            return None
        return {"profile_id": payload["profile_id"], "role": payload["role"]}
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return None


