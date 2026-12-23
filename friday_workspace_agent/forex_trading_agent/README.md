# Friday Forex Agent — offline replay and read-only MT5 diagnostics

## Phase 08 historical replay

See [REPLAY.md](REPLAY.md) for the isolated historical engine and data
requirements. Run directly from this directory using the dedicated environment.

    .\.venv\Scripts\python.exe -B replay.py "export.txt" --zone Asia/Colombo --mode message

Replay defaults to 0.01 and closes all at TP1. Set --lot for a single
market/full run to use the exact multi-TP plan documented in [REPLAY.md](REPLAY.md).
The preview command does not change this default. [TIMING.md](TIMING.md) remains open.

## XM desktop diagnostics

The standalone probe uses a dedicated Windows x64 Python 3.13 environment.
Install requirements-mt5.txt in .venv. Keep mt5.local.json local and ignored.
Keys are terminal (absolute path to terminal64.exe), server (exact server)
and login_sha256 (SHA-256 hex of the ASCII decimal login with no newline).
This fingerprint is an identity check, not a password or anonymization.
Never commit it. No password is needed.

With only the already authenticated XM demo terminal running, run
    .\.venv\Scripts\python.exe -B mt5_adapter.py

The probe checks the Windows process path, demo/hedge window title and
identity before initialization. Do not switch accounts or close the terminal
during the probe. MT5 initialization can launch the app if it exits between
checks. Each API read checks connection, login, server, company, demo,
USD and retail hedging. One retry is allowed after a missing response,
only for the same verified process. Identity failures stop immediately.
The Python bridge disconnects after the snapshot. The probe has no execution,
login, subscription or Market Watch modification path.

All broker symbols are enumerated. The FX list uses broker Forex calculation
modes. Visible exact currency pairs and GOLD aliases are discovery results,
not automatic approvals. Use XAUUSD as the sole canonical gold key in
Snapshot.approved. The probe compares GOLD with REFERENCE and suppresses
estimates on mismatches. The illustrative 0.01 lot loss uses a 100-tick
adverse price difference. Margin is standalone. Neither is an order.
Read [TIMING.md](TIMING.md) for the observed clock discrepancy. Until
independent verification, diagnostics suppress all quote-based estimates.
Run .\.venv\Scripts\python.exe -B time_probe.py to print two-clock
observations without changing Market Watch. Use the same interpreter for
all tests, including the IANA tzdata dependency.

## Offline preview

Run from this folder with Python 3.12+ and a UTF-8 Telegram text export.

    py -B preview.py "export.txt" --minimum 0.01 --step 0.01 --lot 0.01
    .\.venv\Scripts\python.exe -B -m unittest discover -v

The minimum and step above are illustrative. Supply the correct values for
the symbol being evaluated. A run uses one hypothetical volume grid across
all messages. The default lot is 0.01 and closes entirely at TP1 in the plan.
Larger volumes require exact 25%, 60%, 15% legs at TP1, TP2 and the final
target (TP3 or TP4). No rounding, automatic size increase or fallback.
Non-monotonic prices require review.

The CLI previews individual messages. Ledger is a separate SQLite replay
component for ordered, unique message IDs from one channel. Supply a dedicated
file path for persistence. It defaults to memory. WAITING records cannot
activate on price alone. Full activations require identical normalized setup
details. A linked HIGH RISK follows the reply chain, an unlinked one uses
the latest preceding saved setup. Unlinked cancellations pause the replay.
Use receive(mid, body, revision=N) with a monotonically increasing positive
revision for an edit. The original message ID is stable. Revisions update the
signal and never create a position or change a filled contract. Conflicting
or unparseable edits require review. Explicit reactivation remains unsupported.

Position simulates break-even after a confirmed TP1 leg fill. Recognized
admin instructions require caller-supplied verification and position matching.
Exit requests are flags, not fills. No real authentication is implemented.

Counts describe messages, not unique signals or trades. The export lacks
verified private channel IDs, admin identity, reply IDs and broker state.
The CLI only prints preview data. No network, account access or orders.

## Option B portfolio replay

Use one Ledger per demo account and trusted channel. The original WAITING
message ID is the signal key in this scope. Distinct roots can share prices.
An unlinked activation must match exactly one signature across all roots.
When signatures collide, pass the original or linked reply ID as parent.
Repeated activation, stale edits and ticket reuse cannot create a second
position for that root. The original unique-price schema is upgraded on
opening an old replay file. Use only dedicated offline replay databases.

Pass snapshot=Snapshot(...) and fill=DemoFill(...) to receive on activation
to simulate a fill. Without a fill, activation_seen is observation only.
Supply demo=True and an explicit margin_mode from a trusted snapshot.
Unknown mode blocks entries. Only hedging permits two independent positions
on one instrument. Netting blocks overlap with agent or manual positions.
Keep open_symbols empty in portfolio replay. The ledger counts its own
active tickets, with a maximum of two across all symbols. Supply manual_symbols
separately using canonical or approved broker names. Manual positions never
consume capacity or enter agent exposure. Snapshot.check in isolation accepts
agent-only open_symbols for market-only tests. Broker identity, ownership,
mode and fresh quotes are simulated inputs, not live MT5 verification.

Use manage(root, ticket, tp=N) for an externally confirmed target leg or
manage(root, ticket, command=..., verified_admin=True) for a matched command.
Only the matching ticket changes. Call closed(ticket, result, at) once per
final agent result, including after the last TP, before the next activation.
The loss lock expires at Colombo midnight. Weekend and capacity checks only
affect new entries. Standard text parsing needs no AI service.

Each simulated open, stop change, confirmed TP or close records per-ticket
and combined stop exposure in exposure_log, in one account currency.
Gross loss estimate = absolute entry-to-stop distance / tick_size × tick_loss
per full lot × remaining lots. The model supports original stops and break-even.
Opposite positions do not offset each other. This is an estimate at supplied
tick values, excluding fees, gaps, slippage and conversion changes. No monetary
cap was specified. Invalid inputs or mixed currencies raise an error and roll
back the transaction. See test_portfolio.py for complete replay examples.

## Phase 18.1 — Forex group notifications

Friday starts a five-second observer with the Forex analysis task on the next
normal startup. Set FOREX_OWNER_NOTIFICATIONS_ENABLED=false before startup to
disable new alerts. Delivery requires an explicit positive FRIDAY_TELEGRAM_OWNER_ID
accepted by Friday access control and a working Friday Telegram bot. On first
live capture the owner's session looks for exactly one private group named
`📊 FRIDAY | Forex Trading`. The owner must be its creator and the configured
bot an administrator. The signal channel is excluded. The binding is pinned in
`replay-private/forex-group.json`. The bot rechecks group identity, title, privacy
and roles on startup and every five minutes. Unverified routing pauses new alerts
without private fallback. All group members can read posted reports.

Only the owner can request `/forex_report` privately or in the verified group.
The group also accepts `report`, `forex report`, `රිපෝට්` and `/forex_help`.
Send as yourself. The existing durable queue handles retries. Disabling the
observer leaves queued messages intact.

### Phase 18.2 — Group questions

The verified owner can ask in Sinhala, Singlish or English without a command.
Today's realized results, positions, estimated stop exposure, active watches
and MT5 status use local snapshots. Missing or stale snapshots cannot supply
current numbers. Use /forex_help for examples. Private conversation is unchanged.

With FOREX_AI_ENABLED=true, other short questions may be sent to the configured
Friday provider with a language label. Do not include secrets. No channel
history, account data or prior conversation is included. Each question stands
alone. The provider can explain trading concepts or select a local lookup.
Group questions share the Forex AI limits with channel analysis (default 20
per hour and 40 per Colombo day). Direct lookups keep working without AI.
Group messages cannot approve or execute orders. See the owner draft workflow below.

## Phase 19 — Friday integration

Verified owner text and transcribed voice turns use the same local Forex
router as the group. A role-scoped instruction also exposes the forex_report
plugin for live calls and model-assisted requests. The plugin supports topic
lookups for today, week, month, history, status, diagnostics, account, risk,
positions, price, strategy, signals, channel, watches, cohort and skipped.
Week and month start on Colombo Monday and the first of the month. Missing
daily reports are labeled partial. Channel counts are archived posts by kind,
not fills. Cohorts count activation states. A skipped reason is reported only
when recorded. No arbitrary inbox browsing or password access is required.
The router retains the last topic per session in memory for ten minutes.
It refreshes figures for follow-ups and does not retain message text.

### Conditional XM demo plans

An explicit GOLD/XAUUSD/XAU/USD or supported currency pair, one entry, SL
and TP1 can produce a draft. For example, GOLD BUY entry 3456 SL 3450 TP1 3460.
BUY requires SL below entry below TP. SELL requires the opposite. Direction
can be inferred from the levels. Single-target plans require configured 0.01.
Review the canonical figures, especially for speech recognition. Never rely
on a spoken acknowledgment as proof of submission.

Only the configured owner's direct private Telegram commands can arm a plan.
The Forex monitor and notification handler must be running. Use /fx_plans,
/fx_confirm ID within five minutes or /fx_cancel ID before the trigger is
claimed. A confirmed plan lasts 24 hours and persists in the private SQLite
store, bound to the configured owner and demo account. A plan is local, not
a broker pending order. It needs Friday, channel sync and verified demo prices.
Only an observed fresh Ask (BUY) or Bid (SELL) exactly equal to the target
can trigger. Jumps over it and offline touches are not chased. IOC market
fills can differ from the observed price. The normal account, two-position,
daily lock, weekend, volume, tick, spread, margin and reconciliation checks
apply. Checking or uncertain submissions are never resent automatically.
Review /fx_plans and the MT5 ledger before authoring another instruction.
Cancelling a plan does not close an existing position.

The observer reads local demo and channel databases in read-only mode. It keeps
progress in replay-private/owner-notifications.json. First observation baselines
existing trades and inbox posts. Later polls report confirmed entries (including
reversal entries), partial closes, break-even, final TP/SL or other closures,
high-risk messages, review IDs, reconciliation holds, loss lock and MT5 status.
TP3 is not a partial close in a four-target plan. Channel text is never forwarded.
The daily snapshot uses the first fresh Phase 17 report during 23:00–23:59
Asia/Colombo. No backfill occurs if that window is missed.

Snapshot-only events can be missed between polls. Stable queue keys suppress
re-enqueue after a checkpoint failure. Delivery is subject to bot availability
and retry limits. The observer cannot execute trades.

## Offline signal recovery

The MT5 worker restart delay remains 60 seconds. Live Telegram catch-up tags
new channel posts above the previous sync watermark as channel_recovery.
Initial history imports and older overlap rows do not create watches.
The demo observer processes missed WAITING and ACTIVATED posts and delayed
live posts before checking the current quote. It checks verified tick history
from the original activation time. A past SL or TP1 touch ends the watch even
if the price has since returned. Missing history stays under review.

Missed activations retain their source and original timestamp. Recheck the
stored activation and tick history through the current verified quote before
entry, including after restart. Wait for Friday's sync marker to cover receipt
and for all inbox rows to be processed. Skip signals at historical capacity.
The demo entry path uses the current zone price or a confirmed stop-side
reversal. Profit-side prices wait for a return. Existing risk, duplicate,
account, quote and final price checks still apply. Retry delays are unchanged.

## Phases 19.7.2 and 19.8

The Friday market worker requests missing Market Watch subscriptions for waiting
setups, unfinished watches outside review and confirmed active owner plans when
the demo signal processor is running. It selects exact XM Forex names or GOLD
only, never hides a symbol, and waits at least 60 seconds between failed attempts
per name. Check symbol_management in market.live.json. Visibility alone does
not authorize entries. Existing quote, clock, history and risk checks still apply.
Review holds are preserved. Diagnostics and offline replay do not subscribe.

Friday's supervised Windows worker defaults to FOREX_MT5_AUTOSTART_ENABLED=true.
Set it to false in the backend environment for manual startup. Closing MT5 while
Friday runs can cause it to reopen on worker retry (60 seconds after worker exit).
When absent, the worker requires a single matching installation profile with
the pinned saved login and XM server, starts that executable with a minimized
window request and checks the process ID, demo title and account health.
An existing terminal is left in place. No password or Algo Trading setting is
changed. Inspect terminal_startup or last-feed-error.json for diagnostics.
If the saved session expired, sign in to the pinned demo manually. Startup can
resume existing enabled demo automation once checks pass.

## Phase 20 conversations and reporting

Owner questions use local snapshots. Ask “GOLD signal ekak awada?” followed
by “Ai eka gatte natte?” within ten minutes. References are isolated by
owner, conversation and group/private context and expire on restart. A named
signal refers to the latest matching activation visible today in the worker
snapshot. A follow-up stays on that signal even when another one activates.
Floating P/L is account-wide. Closed results and exposure cover agent trades.

Routine signal and trade updates, lock/reset notices, ordinary review digests,
feed status and the 23:00 Colombo snapshot go to the verified Forex group.
Account mismatches, uncertain order outcomes, serious reconciliation holds
and ambiguous admin instructions go privately to the configured owner.
Group drafts send confirmation details privately. Only a fresh private
/fx_confirm can arm a plan. No group fallback to personal chat.

/forex_report uses the latest reconciled day snapshot. Gross results use deal
profits before costs. Days with missing gross history show after-cost winning
and losing totals instead. Drawdown covers closed trades. Balance
change starts at the first observed verified balance that day and can include
manual activity. Missing baselines are left unknown. Restart Friday normally
to load the changes. No new environment variables are required.

## Phase 21 — Strategy evaluation

The owner can request `/fx_analytics` in the verified group or private bot chat.
Use `/fx_analytics today`, `/fx_analytics week GOLD`, `/fx_analytics month EURJPY`
or `/fx_analytics all`. The default is month to date. Weeks begin Monday.
Questions such as “direct vs reversal this week” use the same local report.
No scheduled messages, trading actions or AI calls are needed for these reports.

The report reads only the configured demo account in both SQLite ledgers.
It checks current MT5 and reconciliation snapshots and cross-checks closed
counts and net P/L. An unavailable report must not be interpreted as zero.
Periods use Asia/Colombo. The activation count groups watches by activation,
including those still under review. Its entry percentage counts open or closed
orders divided by those activations. This is not a win rate. A TP1 hit before
entry is not a realized gain. Activation records are not all channel posts.

Results group by close time. Direct and reversal entries form the strategy.
Owner and unknown methods are reported separately. Win rate includes break-even
trades in the denominator. Expectancy is observed net USD per closed trade,
not a forecast. Profit factor divides positive net results by absolute negative
net results. A dash means an undefined ratio or average. Drawdown measures
peak-to-trough cumulative closed net USD starting at zero within each period,
not intratrade equity. Break-even preserves a loss run. Comparisons are
descriptive and do not adjust for size, market regime or different instruments.
No selection, risk, execution or sizing rules are derived from these results.

## Phase 22 — Monitoring only

Friday supervises risk_observer.py separately from the execution worker.
It reuses a running pinned XM demo terminal and reads positions at roughly
five-second intervals. It never sends requests to place, check, modify or
close orders. Missing data disables reports, not trading. Broker account,
terminal, clock and execution checks continue to apply independently.

Owner commands in the bound group and private bot chat

- /fx_risk and /fx_exposure show entry-to-stop loss, remaining target
  rewards, standalone estimated margin and common exposure directions.
  Shared currency directions are not statistical correlations. External
  positions are reported separately. No stop means unknown exposure.
- /fx_drawdown tracks sampled account equity peaks, current and maximum
  drawdown and recovery from the trough. Local day, Monday week, month and
  since-start windows use Colombo dates. Sampling gaps, deposits, withdrawals
  and external positions affect these figures. There is no historical backfill.
- /fx_protection compares open tickets with the agent ledger, including
  remaining volume, SL, TP and confirmed multi-target stages.
- /fx_execution shows today's measured entries. The execution worker records
  timing around its existing call and publishes up to 20 recent confirmed
  fills after commit. The observer stores measurements by account and ticket.
  Timing is the client round trip, not server-only latency. Entry estimates use
  requested prices and the contract available when sampled. Adverse slippage
  is positive. Spread is a full bid/ask estimate. Neither is deducted again
  from broker P/L. Unconfirmed or missed fills are not fabricated.
- /fx_risk_report combines the above. Estimates exclude fees, swap, gaps and
  margin offsets. Candidate previews use fresh, eligible current prices only.

The private replay directory holds risk.live.json and risk-history.sqlite3.
Confirmed repeated protection mismatches are routed privately. Routine risk,
execution and 23:00 summaries use the verified group. No new limits, lot
changes or automatic interventions are introduced.

