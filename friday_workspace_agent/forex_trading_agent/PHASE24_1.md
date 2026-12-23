# Phase 24.1 — Strict entry and history recovery

The MT5 tick reader requests through the next integer second and then filters at the exact decision millisecond. Keep the current endpoint, price, anchor, sequencing, session, clock and final order checks. An observation inside the zone is only an eligible price, never a guaranteed fill.

A gap over 5000 ms blocks entry. Each retry checks the original interval first. If the gap persists, a separate forward scan can only invalidate the setup, never approve it. A later observed TP1 or SL produces expired_history_gap. The boundary is evidence of expiration, not proof of which level came first, a trade or a profit. No crossing and no recovery means the setup stays blocked. Restart reconstructs the original activation and rechecks history. No direct edits to active ledgers are required.

The dashboard and cloud reporting layer prefer the closed ledger state over demo_open on a completed watch. The conditional instruction “close buy trade at tp 01” goes to review without closing immediately or changing a broker target. Channel announcements alone cannot prove a broker price.

## Read-only replay on 18 December 2026

Local Colombo observations from XM Demo tick history, using the recorded offset for that session only.

- 4543 first sampled in-zone BUY Ask 3681.52 at 08:07:07.839.
- 4545 history gap 5481 ms. The independent invalidation scan observed SELL TP1 at 09:30:56.687.
- 4551 first sampled in-zone SELL Bid 3674.18 at 10:09:16.488.

Run unittest discovery in the Forex environment and npm test plus npm run build in Front End. Load the new Python modules with a normal Friday restart when safe. Verify new live behavior on the next natural signal. Do not replay historical orders into the live executor.
