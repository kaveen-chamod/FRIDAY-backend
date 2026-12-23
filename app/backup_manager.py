"""
app/backup_manager.py — Encrypted Persistent Backup & Automatic Recovery Manager (Supabase Storage).

Features:
- Encrypts complete ZIP backup archives with Fernet using a key derived via PBKDF2-HMAC-SHA256
  from `MASTER_VAULT_KEY` (never stored inside the archive or logged).
- Hot-snapshots SQLite databases (`persistence.db`, `tasks.db`, `long_term.db`, Telethon `.session`)
  using Python's native `sqlite3.Connection.backup()` API and verifies `PRAGMA integrity_check == 'ok'`.
- Preserves Fernet-encrypted `agent_storage/vault/**/*.vault.enc` blobs, `config/*.json`,
  `memory/succession_state.json`, and `audit_log.jsonl` without including `.env`, keys, or caches.
- Maintains rolling fixed objects (`backup_latest.zip`, `backup_previous.zip`) with `upsert="true"`
  inside a Private Supabase Storage bucket (`SUPABASE_BACKUP_BUCKET`, default `jarvis-backups`).
- Runs fail-closed startup auto-restore before any DB/scheduler/bot initialization, blocking all
  future uploads (`restore_failed=True`) if a cloud restore fails due to network/auth/corruption.
- Supports configurable periodic backups (default 14400s / 4h via `SUPABASE_BACKUP_INTERVAL_SECONDS`), debounced async write triggers, and bounded SIGTERM shutdown backups.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_LOG = logging.getLogger("friday.backup")

_PROJECT_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_BACKUP_BUCKET = "jarvis-backups"
BACKUP_LATEST_OBJECT = "backup_latest.zip"
BACKUP_PREVIOUS_OBJECT = "backup_previous.zip"
BACKUP_INTERVAL_SECONDS = 14400
BACKUP_FORMAT_VERSION = 1


def resolve_backup_interval_seconds(override: float | None = None) -> float:
    """Resolve periodic backup interval from explicit override, env var, or 4h (14400s) default."""
    if override is not None:
        val = float(override)
        if val > 0:
            return val
    raw = os.environ.get("SUPABASE_BACKUP_INTERVAL_SECONDS", "").strip()
    if raw:
        try:
            parsed = float(raw)
            if parsed > 0:
                return parsed
            _LOG.warning(
                "[backup] Ignoring non-positive SUPABASE_BACKUP_INTERVAL_SECONDS=%r; using default %ds.",
                raw,
                BACKUP_INTERVAL_SECONDS,
            )
        except ValueError:
            _LOG.warning(
                "[backup] Invalid SUPABASE_BACKUP_INTERVAL_SECONDS=%r; using default %ds.",
                raw,
                BACKUP_INTERVAL_SECONDS,
            )
    return float(BACKUP_INTERVAL_SECONDS)


def format_interval_label(seconds: float) -> str:
    """Format an interval in seconds cleanly (e.g. '4h / 14400s')."""
    if abs(seconds - round(seconds)) < 1e-6:
        secs = int(round(seconds))
        if secs >= 3600 and secs % 3600 == 0:
            return f"{secs // 3600}h / {secs}s"
        if secs >= 60 and secs % 60 == 0:
            return f"{secs // 60}m / {secs}s"
        return f"{secs}s"
    return f"{seconds:.2f}s"
ENCRYPTION_VERSION = "fernet-pbkdf2-sha256-v1"
_KDF_SALT = b"friday-supabase-backup-archive-v1"
_KDF_ITERATIONS = 390_000

_EXCLUDED_EXACT_NAMES = frozenset({
    ".env",
    ".agent_vault.key",
    "speaker_token.key",
    "tool_manifest.json",
    "jarvis.key",
    "jarvis.crt",
    "short_term.db",
    "semantic.db",
})

_EXCLUDED_SUFFIXES = (
    ".key",
    ".pem",
    ".crt",
    ".p12",
    ".pfx",
    ".sqlite3.bak",
    "-wal",
    "-shm",
    "-journal",
    ".tmp",
    ".log",
    ".py",
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dll",
    ".exe",
)

_EXCLUDED_DIR_PARTS = frozenset({
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    "debug_audio",
    "sandbox_runs",
    "staging",
    "backups",
    "dist",
    "build",
})

_ARCHIVE_SECURITY_AUDIT_REL = "security_audit/audit_log.jsonl"
_ARCHIVE_AUDIT_KEY_REL = "security_audit/audit_hmac.key"
_ARCHIVE_AUDIT_CHECKPOINT_REL = "security_audit/audit_checkpoint.json"
_ARCHIVE_MEMORY_AUDIT_KEY_REL = "config/memory_audit.key"
_ARCHIVE_MEMORY_AUDIT_ANCHOR_REL = "config/memory_audit.anchor"
_ALLOWED_SECURITY_AUDIT_RELS = frozenset({
    _ARCHIVE_SECURITY_AUDIT_REL,
    _ARCHIVE_AUDIT_KEY_REL,
    _ARCHIVE_AUDIT_CHECKPOINT_REL,
})
_ALLOWED_AUDIT_ARCHIVE_RELS = _ALLOWED_SECURITY_AUDIT_RELS | frozenset({
    _ARCHIVE_MEMORY_AUDIT_KEY_REL,
    _ARCHIVE_MEMORY_AUDIT_ANCHOR_REL,
})


class BackupError(RuntimeError):
    """Base error for backup and recovery failures."""


class BackupKeyMissingError(BackupError):
    """Raised when MASTER_VAULT_KEY is missing or invalid."""


class BackupIntegrityError(BackupError):
    """Raised when SQLite, manifest, or archive checksum verification fails."""


class BackupNotFoundError(BackupError):
    """Raised when a remote backup object does not exist."""


class BackupTransportError(BackupError):
    """Raised on network, auth, or bucket access failure."""


class StorageAdapterProtocol(Protocol):
    """Abstract storage interface for Private Supabase Storage bucket operations."""

    def object_exists(self, object_name: str) -> bool:
        ...

    def download_bytes(self, object_name: str) -> bytes:
        ...

    def upload_bytes(self, object_name: str, data: bytes) -> None:
        ...


def _is_not_found_exception(exc: Exception) -> bool:
    status = _extract_storage_status_code(exc)
    if status == 404:
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("not found", "object not found", "404", "no such"))


def _extract_storage_status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "status", "code"):
        raw = getattr(exc, attr, None)
        if raw is not None:
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
    return None


def _is_transient_storage_error(exc: Exception) -> bool:
    """Retry only on transient 5xx/52x server or network/timeout errors, never on 4xx."""
    status = _extract_storage_status_code(exc)
    if status is not None:
        return status >= 500 or status == 429
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    msg = str(exc).lower()
    if any(tok in msg for tok in ("401", "403", "unauthorized", "forbidden", "invalid jwt")):
        return False
    return any(tok in msg for tok in ("500", "502", "503", "504", "526", "timeout", "timed out", "temporarily", "internal server error"))


def _safe_storage_error_summary(exc: Exception) -> str:
    """Return a sanitized error summary without leaking URLs, keys, or tokens."""
    status = _extract_storage_status_code(exc)
    if status is not None:
        return f"{type(exc).__name__}(status={status})"
    return type(exc).__name__


class SupabaseStorageAdapter:
    """Official supabase-py Private Storage bucket client wrapper."""

    def __init__(
        self,
        supabase_url: str,
        service_role_key: str,
        bucket_name: str,
        *,
        max_attempts: int = 3,
        retry_base_delay: float = 0.5,
    ) -> None:
        self.supabase_url = supabase_url.strip()
        self.service_role_key = service_role_key.strip()
        self.bucket_name = bucket_name.strip() or DEFAULT_BACKUP_BUCKET
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self._client: Any = None
        self._lock = threading.Lock()

    def _get_bucket_api(self) -> Any:
        with self._lock:
            if self._client is None:
                from supabase import create_client
                from supabase.lib.client_options import SyncClientOptions

                try:
                    timeout = int(
                        max(
                            1,
                            min(
                                30,
                                float(os.environ.get(
                                    "SUPABASE_BACKUP_REQUEST_TIMEOUT_SECONDS", "5"
                                )),
                            ),
                        )
                    )
                except ValueError:
                    timeout = 5
                self._client = create_client(
                    self.supabase_url,
                    self.service_role_key,
                    options=SyncClientOptions(
                        storage_client_timeout=timeout,
                        postgrest_client_timeout=timeout,
                    ),
                )
            return self._client.storage.from_(self.bucket_name)

    def object_exists(self, object_name: str) -> bool:
        try:
            items = self._get_bucket_api().list()
            for item in items or []:
                name = item.get("name") if isinstance(item, dict) else getattr(item, "name", None)
                if name == object_name:
                    return True
            return False
        except Exception as exc:
            if _is_not_found_exception(exc):
                return False
            raise BackupTransportError(
                f"Failed to query Supabase Storage bucket '{self.bucket_name}': {_safe_storage_error_summary(exc)}"
            ) from exc

    def download_bytes(self, object_name: str) -> bytes:
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                data = self._get_bucket_api().download(object_name)
                if not isinstance(data, (bytes, bytearray)):
                    raise BackupTransportError("Unexpected download payload type.")
                return bytes(data)
            except Exception as exc:
                if _is_not_found_exception(exc):
                    raise BackupNotFoundError(f"Object '{object_name}' not found.") from exc
                last_exc = exc
                if attempt < self.max_attempts and _is_transient_storage_error(exc):
                    delay = self.retry_base_delay * (2 ** (attempt - 1))
                    _LOG.warning(
                        "[backup] Transient storage download error for '%s' (%s), retrying in %.1fs (%d/%d).",
                        object_name,
                        _safe_storage_error_summary(exc),
                        delay,
                        attempt,
                        self.max_attempts,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                break
        raise BackupTransportError(
            f"Download failed for '{object_name}': {_safe_storage_error_summary(last_exc)}"
        ) from last_exc

    def upload_bytes(self, object_name: str, data: bytes) -> None:
        file_options = {
            "content-type": "application/zip",
            "upsert": "true",
        }
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                self._get_bucket_api().upload(
                    path=object_name,
                    file=bytes(data),
                    file_options=file_options,
                )
                return
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_attempts and _is_transient_storage_error(exc):
                    delay = self.retry_base_delay * (2 ** (attempt - 1))
                    _LOG.warning(
                        "[backup] Transient storage upload error for '%s' (%s), retrying in %.1fs (%d/%d).",
                        object_name,
                        _safe_storage_error_summary(exc),
                        delay,
                        attempt,
                        self.max_attempts,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                break
        raise BackupTransportError(
            f"Upload failed for '{object_name}': {_safe_storage_error_summary(last_exc)}"
        ) from last_exc


def derive_backup_fernet(master_vault_key: str) -> Fernet:
    """Derive a strong Fernet key from MASTER_VAULT_KEY via PBKDF2-HMAC-SHA256."""
    clean = str(master_vault_key or "").strip()
    if not clean:
        raise BackupKeyMissingError("MASTER_VAULT_KEY is required for encrypted backups.")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_KDF_SALT,
        iterations=_KDF_ITERATIONS,
    )
    derived = base64.urlsafe_b64encode(kdf.derive(clean.encode("utf-8")))
    return Fernet(derived)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_forbidden_relpath(rel_path: str) -> bool:
    norm = str(rel_path or "").replace("\\", "/").strip()
    if not norm or norm.startswith("/") or "\x00" in norm:
        return True
    if ":" in norm.split("/")[0]:
        return True
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return True
    if any(p.lower() in _EXCLUDED_DIR_PARTS for p in parts[:-1]):
        return True
    fname = parts[-1].lower()
    if any(tok in fname for tok in ("master_vault_key", "service_role")):
        return True
    if norm in _ALLOWED_AUDIT_ARCHIVE_RELS:
        return False
    if fname in _EXCLUDED_EXACT_NAMES or fname.startswith(".env"):
        return True
    if any(fname.endswith(suf) for suf in _EXCLUDED_SUFFIXES):
        return True
    return False


def _hot_sqlite_backup(src_db: Path, dst_db: Path) -> str:
    """Safely snapshot a live SQLite database using sqlite3.Connection.backup() and verify integrity."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_db), timeout=15.0)
    try:
        dst_conn = sqlite3.connect(str(dst_db), timeout=15.0)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
            row = dst_conn.execute("PRAGMA integrity_check;").fetchone()
            integrity = str(row[0] if row else "").strip().lower()
            if integrity != "ok":
                raise BackupIntegrityError(f"SQLite integrity check failed for {src_db.name}: {integrity}")
            return integrity
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def _is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(16).startswith(b"SQLite format 3\x00")
    except OSError:
        return False


def _git_commit_short(root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        val = res.stdout.strip()
        return val if res.returncode == 0 and val else "unknown"
    except Exception:
        return "unknown"


@dataclass
class BackupStatus:
    enabled: bool = False
    bucket: str = DEFAULT_BACKUP_BUCKET
    restore_status: str = "PENDING"
    restore_failed: bool = False
    uploads_blocked: bool = False
    last_restore_at: str | None = None
    last_backup_at: str | None = None
    last_error_category: str | None = None
    next_scheduled_backup_at: str | None = None


class BackupManager:
    """Thread-safe, encryption-first backup & startup recovery coordinator."""

    def __init__(
        self,
        *,
        project_root: Path | None = None,
        config_root: Path | None = None,
        state_root: Path | None = None,
        audit_log_path: Path | None = None,
        supabase_url: str | None = None,
        service_role_key: str | None = None,
        bucket_name: str | None = None,
        master_vault_key: str | None = None,
        storage_adapter: StorageAdapterProtocol | None = None,
        debounce_seconds: float = 5.0,
        periodic_interval_seconds: float | None = None,
    ) -> None:
        self.project_root = (project_root or _PROJECT_ROOT).resolve()
        self.config_root_override = config_root.resolve() if config_root else None
        self.state_root_override = state_root.resolve() if state_root else None
        self.audit_log_override = audit_log_path.resolve() if audit_log_path else None

        self._supabase_url_override = supabase_url
        self._service_role_override = service_role_key
        self._bucket_override = bucket_name
        self._master_key_override = master_vault_key
        self._storage_adapter_override = storage_adapter

        self.debounce_seconds = max(0.05, float(debounce_seconds))
        self._periodic_interval_override = periodic_interval_seconds
        self.periodic_interval_seconds = resolve_backup_interval_seconds(periodic_interval_seconds)
        self._op_lock = threading.Lock()
        self._debounce_lock = threading.Lock()
        self._debounce_task: asyncio.Task[Any] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopped = False
        self._fernet_cache: tuple[str, Fernet] | None = None

        self.status = BackupStatus(bucket=self._bucket_name())

    def _get_fernet(self) -> Fernet:
        key = self._master_vault_key()
        digest = _sha256_bytes(key.encode("utf-8"))
        cached = self._fernet_cache
        if cached is not None and cached[0] == digest:
            return cached[1]
        fernet = derive_backup_fernet(key)
        self._fernet_cache = (digest, fernet)
        return fernet

    def _supabase_url(self) -> str:
        if self._supabase_url_override is not None:
            return self._supabase_url_override.strip()
        return os.environ.get("SUPABASE_URL", "").strip()

    def _service_role_key(self) -> str:
        if self._service_role_override is not None:
            return self._service_role_override.strip()
        return os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()

    def _bucket_name(self) -> str:
        if self._bucket_override is not None:
            return self._bucket_override.strip() or DEFAULT_BACKUP_BUCKET
        return os.environ.get("SUPABASE_BACKUP_BUCKET", DEFAULT_BACKUP_BUCKET).strip() or DEFAULT_BACKUP_BUCKET

    def _master_vault_key(self) -> str:
        if self._master_key_override is not None:
            return self._master_key_override.strip()
        return os.environ.get("MASTER_VAULT_KEY", "").strip()

    def _get_storage(self) -> StorageAdapterProtocol | None:
        if self._storage_adapter_override is not None:
            return self._storage_adapter_override
        url = self._supabase_url()
        key = self._service_role_key()
        if not url or not key:
            return None
        return SupabaseStorageAdapter(url, key, self._bucket_name())

    def is_configured(self) -> bool:
        if self._storage_adapter_override is not None:
            return True
        return bool(self._supabase_url() and self._service_role_key())

    def _uploads_are_safe(self) -> bool:
        verified_states = {
            "FIRST_DEPLOY_CLEAN",
            "RESTORED_LATEST",
            "RESTORED_PREVIOUS_FALLBACK",
            "LOCAL_STATE_NEWER_PRESERVED",
        }
        return (
            self.status.restore_status in verified_states
            and not self.status.restore_failed
            and not self.status.uploads_blocked
        )

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    def _resolve_runtime_config_root(self) -> Path:
        if self.config_root_override is not None:
            return self.config_root_override
        custom = os.environ.get("FRIDAY_CONFIG_DIR", "").strip()
        if custom:
            return Path(custom).expanduser().resolve()
        return (self.project_root / "config").resolve()

    def _resolve_state_root(self) -> Path:
        if self.state_root_override is not None:
            return self.state_root_override
        custom = os.environ.get("FRIDAY_STATE_DIR", "").strip()
        if custom:
            return Path(custom).expanduser().resolve()
        return (self.project_root / "memory").resolve()

    def _resolve_audit_log_path(self) -> Path | None:
        if self.audit_log_override is not None:
            return self.audit_log_override
        try:
            from core import security
            return Path(security.LOG_FILE).resolve()
        except Exception:
            return None

    def _resolve_audit_companion_paths(self, audit_file: Path) -> tuple[Path, Path]:
        """Return (audit_hmac.key, audit_checkpoint.json) matching the audit log directory."""
        if self.audit_log_override is None:
            try:
                from core import security
                return (
                    Path(security._AUDIT_KEY_FILE).resolve(),
                    Path(security._AUDIT_CHECKPOINT_FILE).resolve(),
                )
            except Exception:
                pass
        return (
            (audit_file.parent / "audit_hmac.key").resolve(),
            (audit_file.parent / "audit_checkpoint.json").resolve(),
        )

    def _collect_backup_sources(self) -> list[tuple[Path, str, str]]:
        """Return deduplicated list of (source_path, archive_relpath, category)."""
        items: dict[str, tuple[Path, str, str]] = {}

        def _add(src: Path, rel: str, cat: str) -> None:
            norm = rel.replace("\\", "/").lstrip("/")
            if _is_forbidden_relpath(norm):
                return
            if src.is_file():
                items[norm] = (src.resolve(), norm, cat)

        # 1. Core SQLite DBs
        for src, rel in (
            (self.project_root / "memory" / "persistence.db", "memory/persistence.db"),
            (self.project_root / "config" / "tasks.db", "config/tasks.db"),
            (self.project_root / "memory" / "long_term.db", "memory/long_term.db"),
        ):
            _add(src, rel, "sqlite")

        # 2. Encrypted Vault Blobs
        vault_dir = self.project_root / "agent_storage" / "vault"
        if vault_dir.is_dir():
            for p in vault_dir.rglob("*.vault.enc"):
                rel = str(p.resolve().relative_to(self.project_root)).replace("\\", "/")
                _add(p, rel, "vault")

        # 3. Project config JSONs & Telethon .session files
        proj_cfg = (self.project_root / "config").resolve()
        runtime_cfg = self._resolve_runtime_config_root()
        for cfg_dir, prefix in (
            (proj_cfg, "config"),
            (runtime_cfg, "config" if runtime_cfg == proj_cfg else "runtime_config"),
        ):
            if cfg_dir.is_dir():
                for p in cfg_dir.iterdir():
                    if not p.is_file():
                        continue
                    low = p.name.lower()
                    if low.endswith(".json"):
                        _add(p, f"{prefix}/{p.name}", "config_json")
                    elif low.endswith(".session"):
                        _add(p, f"{prefix}/{p.name}", "telethon_session")
            for fname, rel in (
                ("memory_audit.key", _ARCHIVE_MEMORY_AUDIT_KEY_REL),
                ("memory_audit.anchor", _ARCHIVE_MEMORY_AUDIT_ANCHOR_REL),
            ):
                p = proj_cfg / fname
                if p.is_file():
                    _add(p, rel, "security_audit")

        # 4. Succession State JSON
        state_root = self._resolve_state_root()
        succ = state_root / "succession_state.json"
        if succ.is_file():
            try:
                rel = str(succ.resolve().relative_to(self.project_root)).replace("\\", "/")
            except ValueError:
                rel = "memory/succession_state.json"
            _add(succ, rel, "state_json")

        # 5. Append-only Security Audit Ledger, HMAC Key, and Checkpoint
        audit_file = self._resolve_audit_log_path()
        if audit_file is not None:
            key_file, checkpoint_file = self._resolve_audit_companion_paths(audit_file)
            for src, rel in (
                (audit_file, _ARCHIVE_SECURITY_AUDIT_REL),
                (key_file, _ARCHIVE_AUDIT_KEY_REL),
                (checkpoint_file, _ARCHIVE_AUDIT_CHECKPOINT_REL),
            ):
                if src.is_file():
                    items[rel] = (src.resolve(), rel, "security_audit")

        return sorted(items.values(), key=lambda x: x[1])

    def _target_path_for_archive_member(self, rel_path: str) -> Path:
        norm = str(rel_path or "").replace("\\", "/").lstrip("/")
        if _is_forbidden_relpath(norm):
            raise BackupIntegrityError(f"Refusing unsafe or forbidden archive path: '{rel_path}'")

        if norm in _ALLOWED_SECURITY_AUDIT_RELS:
            audit_target = self._resolve_audit_log_path()
            if audit_target is None:
                raise BackupIntegrityError("Security audit log destination unavailable.")
            if norm == _ARCHIVE_SECURITY_AUDIT_REL:
                return audit_target
            key_target, checkpoint_target = self._resolve_audit_companion_paths(audit_target)
            if norm == _ARCHIVE_AUDIT_KEY_REL:
                return key_target
            return checkpoint_target

        if norm.startswith("runtime_config/"):
            sub = norm[len("runtime_config/"):]
            cfg_root = self._resolve_runtime_config_root()
            dest = (cfg_root / sub).resolve()
            dest.relative_to(cfg_root)
            return dest

        if norm == "memory/succession_state.json" and self.state_root_override is not None:
            dest = (self.state_root_override / "succession_state.json").resolve()
            dest.relative_to(self.state_root_override)
            return dest

        dest = (self.project_root / norm).resolve()
        # Ensure destination remains strictly within workspace root
        dest.relative_to(self.project_root)
        # Never permit overwriting core security source modules
        for protected in ("core/security.py", "core/confirm.py", "core/path_guard.py", "core/sandbox.py"):
            if norm == protected:
                raise BackupIntegrityError(f"Refusing to overwrite protected file: {norm}")
        return dest

    def build_encrypted_archive(self) -> tuple[bytes, dict[str, Any]]:
        """
        Stage hot SQLite snapshots, compute manifest & SHA-256 checksums, pack ZIP,
        verify archive integrity locally, encrypt with MASTER_VAULT_KEY, and return
        `(encrypted_bytes, manifest)`.
        """
        fernet = self._get_fernet()
        sources = self._collect_backup_sources()

        with tempfile.TemporaryDirectory(prefix="friday_backup_stage_") as tmp_str:
            stage_root = Path(tmp_str)
            sqlite_integrity: dict[str, str] = {}
            manifest_files: list[dict[str, Any]] = []

            for src_path, rel_path, category in sources:
                staged_file = (stage_root / rel_path).resolve()
                staged_file.relative_to(stage_root.resolve())
                staged_file.parent.mkdir(parents=True, exist_ok=True)

                if category == "sqlite" or (category == "telethon_session" and _is_sqlite_file(src_path)):
                    status = _hot_sqlite_backup(src_path, staged_file)
                    sqlite_integrity[rel_path] = status
                else:
                    shutil.copyfile(src_path, staged_file)

                data = staged_file.read_bytes()
                manifest_files.append({
                    "path": rel_path,
                    "size": len(data),
                    "sha256": _sha256_bytes(data),
                    "category": category,
                })

            manifest: dict[str, Any] = {
                "backup_format_version": BACKUP_FORMAT_VERSION,
                "encryption_version": ENCRYPTION_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "app_version": "1.0.0",
                "git_commit": _git_commit_short(self.project_root),
                "sqlite_integrity": sqlite_integrity,
                "files": manifest_files,
            }

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
                for entry in manifest_files:
                    rel = entry["path"]
                    zf.write(stage_root / rel, arcname=rel)
            zip_bytes = zip_buf.getvalue()

        # Verify encrypted round-trip locally before ever touching Supabase
        encrypted_bytes = fernet.encrypt(zip_bytes)
        self.decrypt_and_validate_archive(encrypted_bytes)
        return encrypted_bytes, manifest

    def decrypt_and_validate_archive(self, encrypted_bytes: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
        """Decrypt Fernet archive and validate ZIP structure, manifest, safe paths, & SHA-256 checksums."""
        fernet = self._get_fernet()
        try:
            zip_bytes = fernet.decrypt(encrypted_bytes)
        except InvalidToken as exc:
            raise BackupIntegrityError("Backup decryption failed: wrong MASTER_VAULT_KEY or corrupted archive.") from exc

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
        except zipfile.BadZipFile as exc:
            raise BackupIntegrityError("Decrypted payload is not a valid ZIP archive.") from exc

        with zf:
            bad = zf.testzip()
            if bad is not None:
                raise BackupIntegrityError(f"ZIP CRC verification failed on member '{bad}'.")
            names = set(zf.namelist())
            if "manifest.json" not in names:
                raise BackupIntegrityError("Backup archive is missing manifest.json.")

            try:
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            except Exception as exc:
                raise BackupIntegrityError("Corrupted manifest.json in backup archive.") from exc

            if not isinstance(manifest, dict) or manifest.get("backup_format_version") != BACKUP_FORMAT_VERSION:
                raise BackupIntegrityError("Unsupported or invalid backup manifest format.")

            entries = manifest.get("files")
            if not isinstance(entries, list):
                raise BackupIntegrityError("Invalid manifest file table.")

            expected_paths: set[str] = {"manifest.json"}
            payloads: dict[str, bytes] = {}
            for item in entries:
                if not isinstance(item, dict):
                    raise BackupIntegrityError("Malformed manifest entry.")
                rel = str(item.get("path") or "")
                expected_sha = str(item.get("sha256") or "")
                expected_size = int(item.get("size") or 0)
                if _is_forbidden_relpath(rel):
                    raise BackupIntegrityError(f"Forbidden path inside archive: '{rel}'.")
                # Also ensure destination resolves safely
                self._target_path_for_archive_member(rel)
                if rel not in names:
                    raise BackupIntegrityError(f"Manifest entry '{rel}' missing from ZIP archive.")
                raw = zf.read(rel)
                if len(raw) != expected_size or _sha256_bytes(raw) != expected_sha:
                    raise BackupIntegrityError(f"Checksum mismatch for archived file '{rel}'.")
                payloads[rel] = raw
                expected_paths.add(rel)

            # Reject unexpected unlisted files inside the ZIP
            extra = names - expected_paths
            if extra:
                raise BackupIntegrityError(f"Unexpected unlisted files in archive: {sorted(extra)}")

            return manifest, payloads

    def _apply_validated_payloads(self, manifest: dict[str, Any], payloads: dict[str, bytes]) -> int:
        """Stage validated archive payloads and atomically move them into target paths."""
        entries = manifest.get("files") or []
        restored_count = 0

        with tempfile.TemporaryDirectory(prefix="friday_restore_stage_") as tmp_str:
            stage_root = Path(tmp_str)
            prepared: list[tuple[Path, Path, str]] = []

            for item in entries:
                rel = str(item["path"])
                cat = str(item.get("category") or "")
                dest = self._target_path_for_archive_member(rel)
                staged = (stage_root / rel).resolve()
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(payloads[rel])

                if cat == "sqlite" or (cat == "telethon_session" and _is_sqlite_file(staged)):
                    conn = sqlite3.connect(str(staged), timeout=10.0)
                    try:
                        row = conn.execute("PRAGMA integrity_check;").fetchone()
                        if str(row[0] if row else "").lower() != "ok":
                            raise BackupIntegrityError(f"Restored SQLite integrity failed for '{rel}'.")
                    finally:
                        conn.close()
                prepared.append((staged, dest, cat))

            restored_audit = False
            for staged, dest, cat in prepared:
                dest.parent.mkdir(parents=True, exist_ok=True)
                # Remove stale WAL/SHM sidecars if replacing a SQLite database
                if cat in ("sqlite", "telethon_session"):
                    for side in (f"{dest}-wal", f"{dest}-shm", f"{dest}-journal"):
                        try:
                            Path(side).unlink(missing_ok=True)
                        except OSError:
                            pass
                tmp_dest = dest.with_name(f".{dest.name}.restore.tmp")
                try:
                    shutil.copyfile(staged, tmp_dest)
                    os.replace(tmp_dest, dest)
                except Exception:
                    try:
                        tmp_dest.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                try:
                    if cat in ("vault", "config_json", "telethon_session", "security_audit"):
                        os.chmod(dest, 0o600)
                except OSError:
                    pass
                if cat == "security_audit":
                    restored_audit = True
                restored_count += 1

            if restored_audit and self.audit_log_override is None:
                try:
                    from core import security
                    security.reset_audit_cache()
                except Exception:
                    pass

        return restored_count

    def _should_prefer_local_storage(self, manifest: dict[str, Any]) -> bool:
        """
        If all core local SQLite databases already exist locally, pass PRAGMA integrity_check,
        and have newer modification times than the cloud manifest (e.g. local desktop work or
        Render persistent disk), preserve local storage instead of overwriting with older cloud data.
        """
        if os.environ.get("FRIDAY_FORCE_CLOUD_RESTORE", "").strip().lower() in ("1", "true", "yes"):
            return False

        raw_ts = str(manifest.get("created_at") or "").strip()
        if not raw_ts:
            return False
        try:
            cloud_dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            if cloud_dt.tzinfo is None:
                cloud_dt = cloud_dt.replace(tzinfo=timezone.utc)
            cloud_epoch = cloud_dt.timestamp()
        except Exception:
            return False

        core_dbs = (
            self.project_root / "memory" / "persistence.db",
            self.project_root / "config" / "tasks.db",
            self.project_root / "memory" / "long_term.db",
        )
        newest_local_epoch = 0.0
        for db in core_dbs:
            if not db.is_file() or db.stat().st_size == 0:
                return False
            conn = None
            try:
                conn = sqlite3.connect(str(db), timeout=5.0)
                row = conn.execute("PRAGMA integrity_check;").fetchone()
                if str(row[0] if row else "").strip().lower() != "ok":
                    return False
            except Exception:
                return False
            finally:
                if conn is not None:
                    conn.close()
            newest_local_epoch = max(newest_local_epoch, db.stat().st_mtime)
            wal_path = Path(f"{db}-wal")
            if wal_path.is_file():
                newest_local_epoch = max(newest_local_epoch, wal_path.stat().st_mtime)

        return newest_local_epoch > (cloud_epoch + 2.0)

    def restore_from_supabase(self) -> BackupStatus:
        """
        Execute fail-closed startup restoration BEFORE databases or services initialize.
        Sets restore_failed=True & uploads_blocked=True on network/auth/unrecoverable failure.
        """
        with self._op_lock:
            self.status.bucket = self._bucket_name()
            storage = self._get_storage()
            if storage is None:
                self.status.enabled = False
                self.status.restore_status = "DISABLED"
                _LOG.info("[backup] Supabase backup disabled (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY unset).")
                return self.status

            self.status.enabled = True
            if not self._master_vault_key():
                self.status.restore_failed = True
                self.status.uploads_blocked = True
                self.status.restore_status = "FAILED_KEY_MISSING"
                self.status.last_error_category = "MASTER_VAULT_KEY_MISSING"
                _LOG.error("[backup] Restore aborted: MASTER_VAULT_KEY is missing. Uploads disabled.")
                return self.status

            # Attempt primary backup_latest.zip
            latest_missing = False
            latest_corrupted = False
            try:
                latest_bytes = storage.download_bytes(BACKUP_LATEST_OBJECT)
                manifest, payloads = self.decrypt_and_validate_archive(latest_bytes)
                if self._should_prefer_local_storage(manifest):
                    self.status.restore_failed = False
                    self.status.uploads_blocked = False
                    self.status.restore_status = "LOCAL_STATE_NEWER_PRESERVED"
                    self.status.last_error_category = None
                    _LOG.info("[backup] Valid local storage is newer than %s; preserving local state.", BACKUP_LATEST_OBJECT)
                    return self.status
                count = self._apply_validated_payloads(manifest, payloads)
                self.status.restore_failed = False
                self.status.uploads_blocked = False
                self.status.restore_status = "RESTORED_LATEST"
                self.status.last_restore_at = datetime.now(timezone.utc).isoformat()
                self.status.last_error_category = None
                _LOG.info("[backup] Startup restore succeeded from %s (%d files restored).", BACKUP_LATEST_OBJECT, count)
                return self.status
            except BackupNotFoundError:
                latest_missing = True
                _LOG.info("[backup] %s not found in bucket '%s'; checking %s.", BACKUP_LATEST_OBJECT, self.status.bucket, BACKUP_PREVIOUS_OBJECT)
            except BackupIntegrityError as exc:
                latest_corrupted = True
                self.status.last_error_category = "CORRUPTED_LATEST"
                _LOG.warning("[backup] %s failed validation (%s); falling back to %s.", BACKUP_LATEST_OBJECT, exc, BACKUP_PREVIOUS_OBJECT)
            except (BackupTransportError, BackupKeyMissingError) as exc:
                self.status.restore_failed = True
                self.status.uploads_blocked = True
                self.status.restore_status = "FAILED_NETWORK_OR_AUTH"
                self.status.last_error_category = type(exc).__name__
                _LOG.error("[backup] Startup restore failed (%s). Disabling background uploads to protect cloud data.", exc)
                return self.status

            # Fallback / first-deploy check against backup_previous.zip
            try:
                prev_bytes = storage.download_bytes(BACKUP_PREVIOUS_OBJECT)
                manifest, payloads = self.decrypt_and_validate_archive(prev_bytes)
                count = self._apply_validated_payloads(manifest, payloads)
                self.status.restore_failed = False
                self.status.uploads_blocked = False
                self.status.restore_status = "RESTORED_PREVIOUS_FALLBACK"
                self.status.last_restore_at = datetime.now(timezone.utc).isoformat()
                _LOG.warning("[backup] Restored from fallback %s (%d files restored).", BACKUP_PREVIOUS_OBJECT, count)
                return self.status
            except BackupNotFoundError:
                if latest_missing and not latest_corrupted:
                    self.status.restore_failed = False
                    self.status.uploads_blocked = False
                    self.status.restore_status = "FIRST_DEPLOY_CLEAN"
                    _LOG.info("[backup] First deployment detected (no cloud backups yet). Allowing clean initialization.")
                    return self.status
                self.status.restore_failed = True
                self.status.uploads_blocked = True
                self.status.restore_status = "FAILED_CORRUPTED"
                self.status.last_error_category = "BOTH_BACKUPS_UNUSABLE"
                _LOG.error("[backup] %s corrupted and %s missing! Uploads blocked.", BACKUP_LATEST_OBJECT, BACKUP_PREVIOUS_OBJECT)
                return self.status
            except (BackupIntegrityError, BackupTransportError, BackupKeyMissingError) as exc:
                self.status.restore_failed = True
                self.status.uploads_blocked = True
                self.status.restore_status = "FAILED_CORRUPTED" if isinstance(exc, BackupIntegrityError) else "FAILED_NETWORK_OR_AUTH"
                self.status.last_error_category = type(exc).__name__
                _LOG.error("[backup] Fallback restore failed (%s). Uploads disabled for this lifecycle.", exc)
                return self.status

    def run_backup_now(
        self,
        *,
        reason: str = "periodic",
        max_retries: int = 3,
        verify_after_upload: bool = True,
    ) -> bool:
        """
        Execute a thread-safe encrypted rolling backup:
        1. Validates restore_failed / uploads_blocked guard.
        2. Builds encrypted archive + verifies SQLite & SHA-256 locally.
        3. Preserves valid existing backup_latest.zip into backup_previous.zip (upsert=true).
        4. Uploads new archive as backup_latest.zip (upsert=true) with bounded backoff retries.
        """
        with self._op_lock:
            storage = self._get_storage()
            if storage is None:
                return False
            if not self._uploads_are_safe():
                _LOG.warning(
                    "[backup] Skipping '%s' backup: restore/integrity state is not verified (%s).",
                    reason, self.status.restore_status,
                )
                return False

            _LOG.info("[backup] Starting backup (reason=%s)...", reason)
            try:
                encrypted_new, manifest = self.build_encrypted_archive()
            except Exception as exc:
                self.status.last_error_category = type(exc).__name__
                _LOG.error("[backup] Backup staging/encryption failed securely (%s): %s", type(exc).__name__, exc)
                return False

            _LOG.info(
                "[backup] Archive verified & encrypted (%d files, %d SQLite DBs).",
                len(manifest["files"]),
                len(manifest["sqlite_integrity"]),
            )

            # Promote current valid backup_latest.zip -> backup_previous.zip before overwriting
            try:
                existing_latest = storage.download_bytes(BACKUP_LATEST_OBJECT)
                self.decrypt_and_validate_archive(existing_latest)
                storage.upload_bytes(BACKUP_PREVIOUS_OBJECT, existing_latest)
                _LOG.info("[backup] Previous backup preserved in %s.", BACKUP_PREVIOUS_OBJECT)
            except BackupNotFoundError:
                pass
            except BackupIntegrityError:
                _LOG.warning("[backup] Existing remote %s failed integrity; preserving existing %s untouched.", BACKUP_LATEST_OBJECT, BACKUP_PREVIOUS_OBJECT)
            except BackupTransportError as exc:
                _LOG.warning("[backup] Could not promote %s to %s (%s); aborting overwrite.", BACKUP_LATEST_OBJECT, BACKUP_PREVIOUS_OBJECT, exc)
                self.status.last_error_category = "ROLLING_PROMOTION_FAILED"
                return False

            # Upload new archive to backup_latest.zip with bounded exponential backoff
            expected_sha = _sha256_bytes(encrypted_new)
            last_exc: Exception | None = None
            for attempt in range(max_retries):
                try:
                    storage.upload_bytes(BACKUP_LATEST_OBJECT, encrypted_new)
                    if verify_after_upload:
                        remote_bytes = storage.download_bytes(BACKUP_LATEST_OBJECT)
                        if _sha256_bytes(remote_bytes) != expected_sha:
                            raise BackupTransportError("Post-upload checksum verification mismatch.")
                    self.status.last_backup_at = datetime.now(timezone.utc).isoformat()
                    self.status.last_error_category = None
                    _LOG.info("[backup] Latest backup uploaded successfully (%s, %d bytes).", BACKUP_LATEST_OBJECT, len(encrypted_new))
                    return True
                except BackupTransportError as exc:
                    last_exc = exc
                    if attempt + 1 < max_retries:
                        time.sleep(min(2.0 ** attempt, 4.0))

            self.status.last_error_category = type(last_exc).__name__ if last_exc else "UPLOAD_FAILED"
            _LOG.error("[backup] Failed uploading %s after %d attempts: %s", BACKUP_LATEST_OBJECT, max_retries, last_exc)
            return False

    def schedule_debounced_backup(self, reason: str = "write_trigger") -> None:
        """Queue a non-blocking debounced async backup after config/vault persistence updates."""
        if self._stopped or not self._uploads_are_safe() or not self.is_configured():
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def _schedule() -> None:
            with self._debounce_lock:
                if self._stopped:
                    return
                if self._debounce_task is not None and not self._debounce_task.done():
                    self._debounce_task.cancel()

                async def _delayed() -> None:
                    try:
                        await asyncio.sleep(self.debounce_seconds)
                        if not self._stopped:
                            await asyncio.to_thread(self.run_backup_now, reason=reason, max_retries=2)
                    except asyncio.CancelledError:
                        return

                self._debounce_task = asyncio.create_task(_delayed(), name=f"friday-backup-{reason}")

        try:
            loop.call_soon_threadsafe(_schedule)
        except Exception:
            pass

    async def periodic_loop(self, interval_seconds: float | None = None) -> None:
        """Background periodic backup loop (default 14400s = 4 hours, configurable via SUPABASE_BACKUP_INTERVAL_SECONDS)."""
        effective_interval = resolve_backup_interval_seconds(
            interval_seconds if interval_seconds is not None else self._periodic_interval_override
        )
        self.periodic_interval_seconds = effective_interval
        uploads_permitted = self._uploads_are_safe()
        if uploads_permitted:
            _LOG.info(
                "[backup] Periodic Supabase background backup enabled (every %s).",
                format_interval_label(effective_interval),
            )
        else:
            _LOG.warning(
                "[backup] Periodic backup loop is idle (every %s); uploads remain blocked until backup state is verified.",
                format_interval_label(effective_interval),
            )
        while not self._stopped:
            next_ts = datetime.fromtimestamp(time.time() + effective_interval, tz=timezone.utc).isoformat()
            self.status.next_scheduled_backup_at = next_ts
            try:
                await asyncio.sleep(effective_interval)
                if self._stopped:
                    break
                if (
                    self.is_configured()
                    and self._uploads_are_safe()
                ):
                    await asyncio.to_thread(
                        self.run_backup_now,
                        reason=f"periodic_{int(round(effective_interval))}s",
                        max_retries=3,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.status.last_error_category = type(exc).__name__
                _LOG.warning("[backup] Periodic backup loop error: %s", exc)

    async def shutdown(self, timeout_seconds: float = 12.0) -> bool:
        """Cancel timers and perform one bounded final backup before Render SIGTERM exit."""
        self._stopped = True
        with self._debounce_lock:
            if self._debounce_task is not None and not self._debounce_task.done():
                self._debounce_task.cancel()
        if not self.is_configured() or not self._uploads_are_safe():
            return False
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self.run_backup_now, reason="graceful_shutdown", max_retries=1),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            self.status.last_error_category = "SHUTDOWN_TIMEOUT"
            _LOG.error("[backup] Final shutdown backup timed out after %.1fs.", timeout_seconds)
            return False

    def get_diagnostics(self) -> dict[str, Any]:
        """Return strictly non-sensitive backup diagnostics for /health."""
        return {
            "enabled": self.status.enabled,
            "bucket": self.status.bucket,
            "restore_status": self.status.restore_status,
            "restore_failed": self.status.restore_failed,
            "uploads_blocked": self.status.uploads_blocked,
            "restore_verified": self._uploads_are_safe(),
            "last_restore_at": self.status.last_restore_at,
            "last_backup_at": self.status.last_backup_at,
            "last_error_category": self.status.last_error_category,
            "next_scheduled_backup_at": self.status.next_scheduled_backup_at,
            "periodic_interval_seconds": self.periodic_interval_seconds,
        }


_DEFAULT_MANAGER: BackupManager | None = None
_DEFAULT_LOCK = threading.Lock()


def bind_default_backup_manager(manager: BackupManager | None) -> None:
    global _DEFAULT_MANAGER
    with _DEFAULT_LOCK:
        _DEFAULT_MANAGER = manager


def get_default_backup_manager() -> BackupManager | None:
    with _DEFAULT_LOCK:
        return _DEFAULT_MANAGER


def notify_persistent_write(reason: str = "state_update") -> None:
    """Safely notify the bound BackupManager (if any) without blocking callers."""
    mgr = get_default_backup_manager()
    if mgr is not None:
        mgr.schedule_debounced_backup(reason=reason)
