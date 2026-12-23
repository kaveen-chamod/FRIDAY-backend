# Friday Forex dashboard

Use the existing Friday backend and frontend. After loading the updated code, open Forex Trading in the sidebar. The API requires the normal bearer token and Master passphrase on every request. Use a trusted local browser and the same protected transport as Friday. The UI keeps credentials in the existing session.

## Views

- Overview combines XM Demo account values, agent performance, connection checks and recent setups. Account values can include manual trades. The agent position count excludes them.
- Market displays bid candles from captured, normalized ticks over at most 24 hours. Select the contract and interval. Levels toggles recorded signal and position prices. Gaps are omitted and incomplete candles can change.
- Signals shows up to 1,000 archived records and 150 recent watches. Review filters unresolved review records in that window. Missing originals cannot be reconstructed.
- Positions and Risk show the existing observer's protection, exposure, drawdown and cost estimates. These views cannot send orders.
- History uses Colombo calendar dates, daily realized totals and CSV export. Equity recording starts with the updated worker. The plot shows the latest 1,440 minute samples.
- Analytics uses the existing verified strategy reports. Diagnostics shows feed and clock state. Ask Friday uses local Forex reports with order drafting disabled.

## Changing demo channel volume

1. Open Settings with a fresh verified XM Demo feed. Enter a decimal volume and select Preview lot split.
2. Check every relevant symbol. At least one visible contract must support the requested size. An unsupported contract cannot enter at that size. A preview cannot guarantee a future fill.
3. Type SET followed by a space and the exact displayed volume. Select Save new default. A stale preview must be repeated after another save.
4. The versioned account setting in replay-private/dashboard-lots.sqlite3 takes precedence over the environment default for future channel setups only. Restore 0.01 with the same process. Retain the ledger across restarts.

The original setup must be newer than both the saved archive watermark and the effective UTC timestamp. Existing positions, waiting setups, recovered older signals and owner plans keep their original sizing. Existing broker validation, the two agent position cap, daily loss lock and HIGH RISK policy still apply. At 0.01 the full volume exits at TP1. Larger supported multi-target plans require the exact 25/60/15 distribution, moving the remaining stop to break-even after TP1 and using TP4 as the final exit when present.

## Verification

Run unittest discovery in the agent environment. From Front End run npm test and npm run build -- --outDir .qa23. From JarvisAI run .venv\Scripts\python.exe tests/forex_dashboard_smoke.py with Chrome and Playwright available. The smoke test mounts the router with test authentication, uses local read-only data for browser checks, isolates saves in a temporary directory and replaces unrelated network services. It does not prove deployed production authentication, Telegram connectivity or order execution.
