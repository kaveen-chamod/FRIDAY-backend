# F.R.I.D.A.Y. Backup Security Audit

## 1. Encryption & Key Separation
- All backup ZIP archives are encrypted client-side with `cryptography.fernet.Fernet` (AES-128-CBC + HMAC-SHA256) using a key derived from `MASTER_VAULT_KEY` via `PBKDF2HMAC(SHA256, 390_000 iterations)`.
- No unencrypted archive is ever uploaded to Supabase; missing `MASTER_VAULT_KEY` fails closed (`BackupKeyMissingError`).
- `MASTER_VAULT_KEY`, `SUPABASE_SERVICE_ROLE_KEY`, `.env`, `config/.agent_vault.key`, `config/speaker_token.key`, `audit_hmac.key`, and TLS private keys (`*.key`, `*.pem`, `*.crt`) are strictly excluded from all archives.

## 2. Archive Integrity & Path-Traversal Prevention
- Every backup embeds `manifest.json` containing file byte sizes, SHA-256 digests, and SQLite `PRAGMA integrity_check` results.
- During `decrypt_and_validate_archive`:
  - Rejects ZIP archives failing CRC (`testzip()`), missing `manifest.json`, containing unlisted ZIP members, or failing size/SHA-256 verification.
  - Rejects absolute paths, Windows drive prefixes, `..` traversal segments, excluded extensions (`*.py`, `*.exe`, `*.key`, `.env*`), and any attempt to write outside `project_root` / configured runtime roots.
  - Explicitly forbids overwriting `core/security.py`, `core/confirm.py`, `core/path_guard.py`, and `core/sandbox.py`.

## 3. Protected Core Files Verification
The backup subsystem integrates strictly at persistence write boundaries and `app/main.py` lifespan/health without modifying any protected Category A security files:
- `core/security.py` — Unmodified
- `core/confirm.py` — Unmodified
- `core/path_guard.py` — Unmodified
- `core/sandbox.py` — Unmodified

## 4. Access & Diagnostics Exposure
- `/health` includes non-sensitive operational fields only (`enabled`, `bucket`, `restore_status`, `restore_failed`, `uploads_blocked`, timestamps, `last_error_category`).
- No backup download/upload endpoints or storage credentials are exposed via REST API or Frontend.
