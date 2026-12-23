# F.R.I.D.A.Y. Persistent Backup & Automatic Recovery Architecture

## 1. Overview
F.R.I.D.A.Y. persists runtime state across SQLite databases, Fernet-encrypted agent credential vaults, JSON configurations, Telethon session files, and append-only audit ledgers. Because Render containers run on an ephemeral filesystem, `app/backup_manager.py` implements an encrypted, rolling ZIP backup and startup auto-restore lifecycle backed by a **Private Supabase Storage bucket** (`SUPABASE_BACKUP_BUCKET`, default `jarvis-backups`).

## 2. Backup Scope & Exclusions

### Included Stateful Artifacts
- **SQLite 3 Databases** (hot-copied via `sqlite3.Connection.backup()` + verified with `PRAGMA integrity_check == 'ok'`):
  - `memory/persistence.db` — Personal Assistant, Agent Ecosystem, Telegram guests/calls, Master rules, Chat history, Experiences, Tools
  - `config/tasks.db` — Reminders, Scheduled calls, Automated tasks
  - `memory/long_term.db` (`WAL` mode + `memory_fts5` full-text search index)
  - `<config_dir>/*.session` — Telethon user session files (when SQLite-backed)
- **Encrypted Agent Vault:** `agent_storage/vault/**/*.vault.enc`
- **Persistent JSON State:** `config/*.json` (and `_CONFIG_ROOT/*.json` if configured separately) + `memory/succession_state.json`
- **Security Audit Ledger:** `audit_log.jsonl` (mapped from `core.security.LOG_FILE` under `security_audit/audit_log.jsonl`)

### Mandatory Exclusions
- `.env`, `.env.*`, `MASTER_VAULT_KEY`, `SUPABASE_SERVICE_ROLE_KEY`
- Key material (`*.key`, `config/.agent_vault.key`, `config/speaker_token.key`, `audit_hmac.key`, `config/certs/jarvis.*`)
- `audit_checkpoint.json`, `memory/tool_manifest.json`, `*.sqlite3.bak`, `-wal`, `-shm`, `-journal`, `.venv`, `__pycache__`, executable/source files (`*.py`, `*.exe`, `*.dll`).

## 3. Startup, Periodic, Instant Trigger & Shutdown Lifecycle

```text
FastAPI lifespan starts (app/main.py)
  ├── BackupManager.restore_from_supabase()   [Runs once BEFORE any DB/agent/scheduler init]
  │     ├── Valid backup_latest.zip     -> Decrypt + verify manifest/SHA-256 -> atomic restore
  │     ├── Missing both backups        -> FIRST_DEPLOY_CLEAN
  │     ├── Corrupted latest            -> Fallback to backup_previous.zip
  │     └── Network/auth/both-bad error -> restore_failed=True, uploads_blocked=True
  ├── FridayAgent / PersistenceStore / MemoryStore / SuccessionManager init
  ├── TelegramBotService / TelegramVoiceClient / SchedulerService / ProactiveDaemon init
  ├── Periodic Backup Loop (every 4h / 14400s default, configurable via SUPABASE_BACKUP_INTERVAL_SECONDS) + Debounced Write Triggers (vault / config / auth / succession)
  └── yield (Serving traffic; /health exposes non-sensitive backup status)
Shutdown (SIGTERM / FastAPI finally)
  ├── Cancel periodic & debounced tasks
  ├── Disconnect TelegramVoiceClient -> Stop TelegramBotService -> Stop SchedulerService & ProactiveDaemon
  ├── Bounded final backup (backup_latest.zip, timeout=12s)
  └── Bounded Supabase outbox flush (4s); remaining work stays in SQLite
```

## 4. Rolling Fixed-Name Bucket Strategy (1GB Quota Protection)
To prevent unlimited file growth, only two fixed object keys exist in the Private Supabase Storage bucket:
1. `backup_latest.zip` — encrypted latest verified snapshot.
2. `backup_previous.zip` — previous validated `backup_latest.zip` promoted before overwriting.

Both uploads use `file_options={"content-type": "application/zip", "upsert": "true"}` and verify post-upload SHA-256 digest consistency.

Uploads require a verified restore state (`FIRST_DEPLOY_CLEAN`, a validated restore, or verified newer local state). A pending or failed restore blocks periodic, debounced, and shutdown uploads; `/health` exposes `restore_verified` and the loop logs when it is idle. Storage calls use `SUPABASE_BACKUP_REQUEST_TIMEOUT_SECONDS` (default 5 seconds, maximum 30); TLS certificate verification remains enabled.

## 5. Local-First Supabase Synchronization

Chat turns, long-term memory snapshots, tools, experiences, adaptations, master rules, and scheduled-task changes are committed to SQLite before cloud synchronization is queued. A durable outbox in `memory/persistence.db` is bounded by `FRIDAY_SUPABASE_WRITE_QUEUE_LIMIT` (default 500). Chat records are batched; memory snapshots replace an identical pending snapshot and are debounced by `FRIDAY_MEMORY_SYNC_DEBOUNCE_SECONDS` (default 1 second). Transient writes retry at most five times with backoff. Failed and overflowed work remains available locally and is surfaced through logs and the `supabase_sync` health diagnostics.

Tools and chat history are hydrated into SQLite during startup; capability discovery and PWA history reads use that local cache. Scheduled tasks are fetched in bounded pages once at scheduler startup instead of querying Supabase on every polling cycle. Local SQLite remains the runtime fallback when Supabase is unavailable.
