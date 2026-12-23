# F.R.I.D.A.Y. Backup Setup & Disaster Recovery Guide

## 1. Environment Variables (Local `.env` & Render Dashboard)
Configure these server-side environment variables (**never commit to GitHub**):

```env
SUPABASE_URL=https://your-project-ref.supabase.co
SUPABASE_SERVICE_ROLE_KEY=your-service-role-secret-key
SUPABASE_BACKUP_BUCKET=jarvis-backups
SUPABASE_BACKUP_REQUEST_TIMEOUT_SECONDS=5
MASTER_VAULT_KEY=your-high-entropy-secret-backup-key
```

> **Note:** `MASTER_VAULT_KEY` derives the AES-128-CBC + HMAC-SHA256 Fernet backup encryption key using PBKDF2-HMAC-SHA256 (`390,000` iterations). Keep an offline copy in your password manager — losing `MASTER_VAULT_KEY` makes cloud backups permanently unreadable.
> `SUPABASE_BACKUP_REQUEST_TIMEOUT_SECONDS` is optional (default 5, maximum 30). TLS certificate verification remains enabled.

## 2. Private Supabase Storage Bucket Setup
1. Open your Supabase Dashboard → **Storage** → **New bucket**.
2. Name the bucket `jarvis-backups` (or match `SUPABASE_BACKUP_BUCKET`).
3. Leave **Public bucket OFF** (strictly **Private**).
4. Do not add anonymous/public RLS policies. Only the backend's `SUPABASE_SERVICE_ROLE_KEY` accesses the bucket.

## 3. Startup Verification
After deploying on Render:
1. Check `GET /health` → verify `"status": "ok"` and `"backup"` diagnostics (`restore_status`, `restore_verified: true`, `last_restore_at`, `uploads_blocked: false`).
2. Check `"supabase_sync"` for pending or failed local outbox writes; those operations remain stored in SQLite if cloud sync is unavailable.
3. Inspect server logs for `[backup]` startup lines (`FIRST_DEPLOY_CLEAN` on initial boot, `RESTORED_LATEST` on subsequent restarts).

## 4. Recovery Procedures

### Scenario A: `backup_latest.zip` Corrupted
Automatic recovery runs during startup: `BackupManager` detects the invalid decryption/CRC/SHA-256 and automatically downloads, validates, and restores `backup_previous.zip` (`RESTORED_PREVIOUS_FALLBACK`).

### Scenario B: Temporary Network / Auth Outage on Startup
`BackupManager` sets `restore_failed=True` and `uploads_blocked=True`, preventing fresh empty local databases from overwriting valid cloud archives. Fix the network/credential issue (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, or `MASTER_VAULT_KEY`) and restart the service so a clean restore completes before uploads resume.

### Scenario C: Both `backup_latest.zip` and `backup_previous.zip` Corrupted
1. Stop the Render service to preserve any remaining local data or inspect Supabase object history.
2. Delete or quarantine the two corrupted objects inside Supabase Storage only if you intentionally want a fresh clean initialization (`FIRST_DEPLOY_CLEAN`), OR upload a known-good local `.zip` backup (encrypted with `MASTER_VAULT_KEY`) as `backup_latest.zip`.
3. Restart the Render service and verify `GET /health` shows `"restore_failed": false`.
