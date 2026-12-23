# Friday Phase 26 audit

Scope is the local checkout and an isolated test copy. No production restart, live order, outbound message, cloud write or account change. No new owner, voice or device authentication. The audit is partial where external devices, credentials or a live service are needed.

| Area | Evidence and limitations |
|---|---|
| 26.1 Architecture | app/main.py owns FastAPI lifespan and starts the agent, Telegram, scheduler, proactive daemon, backup and Forex task. app/agent.py routes requests. The separate Forex worker has its own interpreter and SQLite stores. 398 Python files under 12 source/test folders plus five top-level scripts and config/__init__.py parsed successfully on 3.13.7. Excludes private archives, dependencies and generated folders. |
| 26.2 Dependencies | Core Microsoft Store Python 3.12.10 pip check clean. Forex 3.13.7. Windows denied a multiprocessing semaphore in the temporary copy. The identical test passed standalone in the original 3.12 and 3.13 environments. No OS permissions or interpreter defaults changed. |
| 26.3 Models | core/ai_providers.py supports OpenAI and Anthropic paths. app/agent.py still requires a Gemini key at construction. Missing-key failure reproduced in isolated boot. Synthetic test settings only, no live inference. |
| 26.4 Voice | Selected Telegram voice unit tests ran. No microphone, call or speaker verification. |
| 26.5 Memory | Memory and retention tests included. No private memory export or live recovery drill. |
| 26.6 Skills | Static manifest scan found 30 distinct top-level action names and 9 plugin names. Five actions files lacked a literal TOOL assignment. Helpers are permitted by core/action_loader.py. No conclusion about remote readiness from discovery alone. |
| 26.7 Telegram | Local handler tests for group and private replies. No external delivery. Old missing-position ticket resolved to activation 4556. Activation 4564 was a separate no-entry record. |
| 26.8 Browser and desktop | Frontend tests and Vite build ran in temporary output. No interactive desktop manipulation or microphone test. Three bundle about 1,053 kB before gzip. |
| 26.9 Workers | backend_monitor._monitor can return after exceptions or incomplete enrollment. The backend health status alone does not establish worker health. No live Friday or terminal64 process observed during the audit. |
| 26.10 Data | SQLite quick_check ok for channel, demo_orders and demo_signals. Four closed orders in local ledger. The last market snapshot indicated ConnectionError. Neither confirms current broker positions. No remote parity check. |
| 26.11 Configuration | app/main.py permits broad CORS origins and contains a token fallback. Frontend dev and preview scripts bind all interfaces. Review deployment configuration before LAN exposure. No tracked exact .env, .session or .sqlite3 matches in scoped git listing. Findings are source observations only. |
| 26.12 Performance | Temporary frontend production build took 9.84 s on the initial run. No trustworthy steady-state CPU/RAM or production startup benchmark without a running system. |
| 26.13 Duplication | No identical named function ASTs of at least 30 lines in scanned non-test paths. Semantically overlapping helpers and dynamic references require separate review. No dead code deleted. |
| 26.14 Tests | 420 Forex and 18 frontend passed. Final selected core run including service status had 357 passes out of 359. The simulation API returned 429 instead of 202 in a shared batch and the isolated process-pool check failed. Simulation API passed 5/5 in its own process and the pool test passed in the original 3.12 environment. Reflection API also showed a prior mixed-run 429. These are reproducibility issues. Keep production rate limits unchanged. |
| 26.15 Runtime | Real stored data exercised through updated read-only handlers, not a running deployment. Live group delivery, broker state, backup restoration, browser interaction and cloud connections remain unverified. |
| 26.16 Assessment | Historical closure confirmation works offline. Production readiness remains unverified. |
| 26.17 Priorities | Separate process availability from feed freshness. Reproduce the process-pool failure in the target Windows session. Validate provider startup with the configured models and test service recovery in staging. Verify backup integrity by isolated restore before relying on it. |

## Test isolation
Only code, test fixtures, public configuration examples and required assets went to the temporary copy. No production .env, tokens or live databases were copied. The runner blocked non-loopback Python socket connections. The reserved-name fixture now supplies a valid OBJECT schema so it actually tests name collision. No production validation rule changed.

## Follow-up implemented
Settings now requests /api/services/status using the existing token check. The response exposes worker state and MT5 snapshot freshness only. Static security and encryption labels and the unconditional success message were removed. There is no new polling service. The final frontend build took 7.18 s. A running task alone does not verify Telegram delivery or broker connectivity.
