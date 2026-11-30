"""
app/agent_ecosystem/vault.py — Encrypted Credential & Browser Session Vault.

Security Guarantees:
- Never stores passwords, API tokens, or browser session cookies in SQLite or prompts.
- Encrypts secret payloads using Fernet (AES-128-CBC + HMAC-SHA256) with a dedicated
  vault key stored outside the database (0o600 permissions) or FRIDAY_AGENT_VAULT_KEY.
- Strictly binds every credential to (tenant_id, agent_id); cross-agent access raises PermissionError.
- Masks secret values in all logs and activity audit records.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.agent_ecosystem.vault")
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_VAULT_DIR = _PROJECT_ROOT / "agent_storage" / "vault"
_DEFAULT_KEY_FILE = _PROJECT_ROOT / "config" / ".agent_vault.key"

_SECRET_MASK_RE = re.compile(r"(password|secret|token|cookie|api_key)", re.IGNORECASE)


def mask_secret_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Return a log-safe copy of metadata without exposing secret values."""
    out: dict[str, Any] = {}
    for k, v in (data or {}).items():
        if _SECRET_MASK_RE.search(str(k)):
            out[k] = "[REDACTED]"
        else:
            out[k] = v
    return out


def _trigger_backup(reason: str) -> None:
    try:
        from app.backup_manager import notify_persistent_write
        notify_persistent_write(reason)
    except Exception:
        pass


class EncryptedCredentialVault:
    """Per-agent encrypted credential and Playwright session state manager."""

    def __init__(
        self,
        store: PersistenceStore | None = None,
        vault_dir: Path | None = None,
        key_file: Path | None = None,
    ) -> None:
        self._store_override = store
        self.vault_dir = (vault_dir or _DEFAULT_VAULT_DIR).resolve()
        self.key_file = (key_file or _DEFAULT_KEY_FILE).resolve()
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self._fernet = Fernet(self._load_or_create_key())

    @property
    def store(self) -> PersistenceStore:
        return self._store_override or get_persistence_store()

    def _load_or_create_key(self) -> bytes:
        env_key = os.environ.get("FRIDAY_AGENT_VAULT_KEY", "").strip()
        if env_key:
            return env_key.encode("utf-8")
        if self.key_file.exists():
            raw = self.key_file.read_bytes().strip()
            if raw:
                return raw
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key()
        self.key_file.write_bytes(key)
        try:
            os.chmod(self.key_file, 0o600)
        except OSError:
            pass
        return key

    def _blob_path(self, tenant_id: str, agent_id: str, cred_id: str) -> Path:
        safe_tenant = re.sub(r"[^a-zA-Z0-9_-]", "_", tenant_id)
        safe_agent = re.sub(r"[^a-zA-Z0-9_-]", "_", agent_id)
        safe_cred = re.sub(r"[^a-zA-Z0-9_-]", "_", cred_id)
        agent_dir = (self.vault_dir / safe_tenant / safe_agent).resolve()
        agent_dir.mkdir(parents=True, exist_ok=True)
        return (agent_dir / f"{safe_cred}.vault.enc").resolve()

    def register_credential(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        provider: str,
        username: str,
        secret_payload: dict[str, Any],
        site_url: str = "",
        auth_method: str = "password",
        mfa_required: bool = False,
        allowed_ops: list[str] | None = None,
        restricted_ops: list[str] | None = None,
        expires_at: str = "",
        cred_id: str | None = None,
    ) -> dict[str, Any]:
        """Encrypt secret_payload (password/api_key/cookies) and persist metadata reference only."""
        if not agent_id or not tenant_id or not provider:
            raise ValueError("agent_id, tenant_id, and provider are required.")
        if not isinstance(secret_payload, dict) or not secret_payload:
            raise ValueError("secret_payload must be a non-empty dictionary.")

        cid = cred_id or f"cred_{uuid4().hex[:10]}"
        blob_path = self._blob_path(tenant_id, agent_id, cid)
        plaintext = json.dumps(secret_payload, ensure_ascii=False).encode("utf-8")
        encrypted = self._fernet.encrypt(plaintext)
        blob_path.write_bytes(encrypted)
        try:
            os.chmod(blob_path, 0o600)
        except OSError:
            pass

        ref = self.store.upsert_credential_reference(
            cred_id=cid,
            agent_id=agent_id,
            tenant_id=tenant_id,
            provider=provider,
            site_url=site_url,
            username=username,
            auth_method=auth_method,
            vault_ref=str(blob_path),
            mfa_required=mfa_required,
            allowed_ops=allowed_ops or [],
            restricted_ops=restricted_ops or [],
            expires_at=expires_at,
        )
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="CREDENTIAL_REGISTERED",
            message=f"Registered encrypted credential '{cid}' for provider '{provider}'.",
            metadata={"cred_id": cid, "provider": provider, "username": username, "mfa_required": mfa_required},
        )
        _trigger_backup("vault_register")
        return self._sanitize_ref(ref)

    @staticmethod
    def _sanitize_ref(ref: dict[str, Any]) -> dict[str, Any]:
        return {
            "cred_id": ref["cred_id"],
            "agent_id": ref["agent_id"],
            "tenant_id": ref["tenant_id"],
            "provider": ref["provider"],
            "site_url": ref["site_url"],
            "username": ref["username"],
            "auth_method": ref["auth_method"],
            "mfa_required": bool(ref["mfa_required"]),
            "allowed_ops": json.loads(ref.get("allowed_ops_json") or "[]"),
            "restricted_ops": json.loads(ref.get("restricted_ops_json") or "[]"),
            "status": ref["status"],
            "expires_at": ref["expires_at"],
            "updated_at": ref["updated_at"],
        }

    def list_credentials(self, agent_id: str, tenant_id: str) -> list[dict[str, Any]]:
        refs = self.store.list_credential_references(agent_id, tenant_id)
        return [self._sanitize_ref(r) for r in refs]

    def lease_credential(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        cred_id: str,
        purpose: str = "authorized_execution",
    ) -> dict[str, Any]:
        """Decrypt and return credential ONLY if owned by (agent_id, tenant_id) and ACTIVE."""
        ref = self.store.get_credential_reference(cred_id)
        if not ref:
            raise KeyError(f"Credential '{cred_id}' not found.")
        if ref["agent_id"] != agent_id or ref["tenant_id"] != tenant_id:
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                level="WARNING",
                event_type="CREDENTIAL_ACCESS_DENIED",
                message=f"Blocked cross-agent credential lease attempt for '{cred_id}'.",
            )
            raise PermissionError("Cross-agent or cross-tenant credential access denied.")
        if ref["status"] != "ACTIVE":
            raise PermissionError(f"Credential '{cred_id}' is {ref['status']}.")

        blob_path = Path(ref["vault_ref"])
        if not blob_path.is_file():
            raise FileNotFoundError(f"Encrypted vault blob missing for '{cred_id}'.")
        try:
            decrypted = self._fernet.decrypt(blob_path.read_bytes())
            payload = json.loads(decrypted.decode("utf-8"))
        except InvalidToken as exc:
            raise PermissionError("Vault decryption failed due to key mismatch or tampering.") from exc

        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="CREDENTIAL_LEASED",
            message=f"Leased credential '{cred_id}' ({ref['provider']}) for {purpose}.",
        )
        return {
            "meta": self._sanitize_ref(ref),
            "secret": payload,
        }

    def save_browser_state(self, *, agent_id: str, tenant_id: str, cred_id: str, storage_state: dict[str, Any]) -> None:
        """Persist encrypted Playwright authenticated storage_state inside an existing credential blob."""
        leased = self.lease_credential(agent_id=agent_id, tenant_id=tenant_id, cred_id=cred_id, purpose="session_state_update")
        secret = dict(leased["secret"])
        secret["playwright_storage_state"] = storage_state
        blob_path = self._blob_path(tenant_id, agent_id, cred_id)
        blob_path.write_bytes(self._fernet.encrypt(json.dumps(secret, ensure_ascii=False).encode("utf-8")))
        self.store.log_agent_activity(
            agent_id=agent_id,
            tenant_id=tenant_id,
            event_type="BROWSER_SESSION_SAVED",
            message=f"Encrypted Playwright session state updated for '{cred_id}'.",
        )
        _trigger_backup("vault_browser_state")

    def revoke_credential(self, *, agent_id: str, tenant_id: str, cred_id: str) -> bool:
        ref = self.store.get_credential_reference(cred_id, agent_id=agent_id, tenant_id=tenant_id)
        if not ref:
            return False
        ok = self.store.revoke_credential_reference(cred_id, agent_id, tenant_id)
        blob_path = Path(ref["vault_ref"])
        try:
            if blob_path.exists():
                blob_path.unlink()
        except OSError:
            pass
        if ok:
            self.store.log_agent_activity(
                agent_id=agent_id,
                tenant_id=tenant_id,
                event_type="CREDENTIAL_REVOKED",
                message=f"Revoked and wiped encrypted credential '{cred_id}'.",
            )
            _trigger_backup("vault_revoke")
        return ok
