# Phase 25 · Forex conversations

The authorized Friday owner route, verified group handler, the forex_report voice tool and dashboard Ask Friday share the same read-only signal lookup. The existing explicit private owner draft and confirmation flow remains separate. No conversation tool imports MT5, edits a watch, modifies an order or adjusts risk settings.

## Asking questions

- "Signal ekak awilla neda" shows the latest local agent setup and its linked activation, if recorded.
- "Activate mssg ekk ekka signal ekk awot mokada karanne" explains Strict Entry and recovery.
- "Waiting signal eka mona currency ekakda" filters waiting setups. Select a specific setup by replying with its #ID when several match.
- "Eke entry eka?", "SL eka?", "TP2 eka?", "Eka activate unada?" and "Ai eka gatte natte?" follow the selected setup.
- "Signal #4551 timeline" accepts the original or activation ID. Signal counts are local setup and activation counts, not counts of edits or every raw post.
- "Eke SL hit unot mata kochchara loss weida?" uses verified tick values in USD and exact lot splits. Waiting estimates are conditional on execution in the zone, exclude fees and slippage, and preserve the setup volume. Open-position risk uses the matched ticket. Estimates do not predict outcomes.
- "Iye trades kohomada" reads the prior Colombo date. "forex cloud report" and "forex cloud balance" request explicitly labeled historical cloud data on authorized private surfaces.

## Boundaries

Only a setup ID and monotonic timestamp are retained by the new conversational reference cache. It is scoped by ledger, owner, session and group flag. It expires after ten minutes of inactivity and resets on restart. The initial record comes from demo_signals.sqlite3 and channel.sqlite3. Unknown or old data must never be interpreted as a zero balance or confirmed execution. The archive describes the agent ledger, not a live Telegram inbox search.

Known requests use Python. When FOREX_AI_ENABLED is true, sanitized ambiguous Forex questions may use the configured Friday provider to choose a read-only tool. The report classifier ignores generated prose, numbers and action names. Conversation usage is tracked in replay-private/conversation-usage.sqlite3. Optional FOREX_CHAT_MAX_REQUESTS_PER_HOUR and FOREX_CHAT_MAX_REQUESTS_PER_DAY settings default to the configured Forex limits and are capped at 20 and 40. These counters are independent of signal analysis. The provider account itself can still have shared limits.

## Verification

Run unittest discovery in the agent environment. Build the Friday frontend using npm run build -- --outDir .qa23 and run tests/forex_dashboard_smoke.py from JarvisAI with its main venv. The browser harness uses test authentication and real read-only ledger projections. No external Telegram delivery, live model calls or recorded audio is required. A normal Friday restart loads Python changes. Defer deployment while open positions require uninterrupted monitoring.
