# Phase 24 · Friday cloud reports

## Boundary

Trading stays on Windows. The mirror reads SQLite in mode=ro and writes only its own replay-private/cloud-*.sqlite3 queue, recovery key and administration files. Never restore cloud data into an active order ledger. History here is a reporting projection, not a trading system restore. No account passwords, broker login IDs, Telegram session files, bot tokens, raw ticks or Friday master credentials are part of the reporting payload. Private channel text can contain personal information even after pattern filtering. Keep access restricted.

FOREX_CLOUD_ENABLED=true starts a task on the next normal Friday startup. FOREX_CLOUD_MODE=backup stages every five minutes, keeps PostgreSQL writes disabled and attempts a verified encrypted backup every 24 hours. The temporary sidecar exits after the Friday process it watches ends. Do not start multiple sidecars. FOREX_CLOUD_MODE=database stages changes on a ten-second loop plus network time. Bars run roughly once a minute, counts and retained tick history reconcile every 15 minutes, and failed requests back off to five minutes. Local reporting updates for one logical row coalesce while offline. Message revisions have separate IDs. This is not a capture of every broker tick or order lifecycle event. A failed or missing source can delay a collection cycle. A stale snapshot is not evidence that the account has no positions.

## Recovery first

Run from JarvisAI in PowerShell using the main Python environment.

```powershell
$module = "friday_workspace_agent.forex_trading_agent.cloud_admin"
.\.venv\Scripts\python.exe -m $module export-key --output E:\Friday-FX-Recovery.key
```

Choose a new path on a secure offline drive. The interactive passphrase must be at least 16 characters. Keep it separately. Windows DPAPI protects the local key. Loss of the original Windows profile without an exported key means loss of access to encrypted backups. The private bucket uses seven UTC weekday slots per key. Each upload is downloaded and compared before marking success.

```powershell
$env:FX_KEY_FILE = "E:\Friday-FX-Recovery.key"
.\.venv\Scripts\python.exe -m $module recover --day 0 --output E:\Friday-Monday.json
```

Use 0 for Monday through 6 for Sunday. On the original profile omit FX_KEY_FILE. Recovery requires the same Supabase project and authorized server credentials. Protect and remove the decrypted report after use. Recovery does not write to the live agent.

## Provision the existing project

Use the Supabase Connect session pooler URI with URL-encoded credentials in JarvisAI/.env under SUPABASE_DB_URL. Use port 5432, same project and no query options. The administrator checks the host, TLS certificate and project reference. The API service key alone cannot create tables. Install psycopg[binary] 3.x in the main venv. Review cloud/migration.sql before provisioning. Only one Windows account ledger per project is supported.

```powershell
.\.venv\Scripts\python.exe -m $module migrate
.\.venv\Scripts\python.exe -m $module sync
```

Migration creates a dedicated schema, a partitioned reporting table, 15 partitions, a single-owner mapping, restricted RPCs, and a separate read-only gateway role. Verify quota in the Supabase project console. If sync reports a nonzero pending count, check schema availability and API access before enabling. Remove SUPABASE_DB_URL after administration. Set FOREX_CLOUD_MODE=database and restart Friday at a safe time. Keep FOREX_CLOUD_ENABLED=true. Check private owner queries “forex cloud balance” and “forex cloud report”. These use stored reports only. Switching to backup mode pauses SQL writes without deleting history. Cloud health events expire after 30 days, M1 after six months and other candles after two years. The agent source databases are not pruned here. Monitor queue growth while SQL is offline.

## Mobile reports

Deploy only cloud/remote using its Dockerfile to a trusted HTTPS host. Supply the four values generated in replay-private/remote.env as hosting secrets. Never deploy the Friday backend .env or the recovery key. Only the restricted reader role connects to PostgreSQL. Its read policy covers the single owner's reporting dataset. Keep it private. Telegram Ed25519 owner checks and the authenticator challenge are enforced by the gateway, not by the reader credential itself.

Use the bot's private menu button in BotFather to set the deployed HTTPS URL. On the Windows machine run the following, then enroll the QR privately in an authenticator. Do not share the QR.

```powershell
.\.venv\Scripts\python.exe -m $module qr
```

Open from the private bot chat. The web app requires fresh signed Telegram data and a one-time code. Sessions expire in 15 minutes. Run one worker and one replica because session and replay state is in memory. Restart clears that state. No public anonymous reports, direct trading commands or lot updates are supported. Verify identity denial, clock and report freshness, totals and logout before use. No Supabase Auth email is required for this path.

## Tests

Run the existing Forex unittest discovery in its own venv. From JarvisAI run the main venv Python with friday_workspace_agent/forex_trading_agent/cloud/check_remote.py. The Chrome test uses signed fixtures and mocks the reporting database. For PostgreSQL checks install @electric-sql/pglite in replay-private/phase24-qa, then run node cloud/check_sql.mjs from the agent folder. This is an isolated role and migration check. A real Supabase migration and external HTTPS client test are separate checks.
