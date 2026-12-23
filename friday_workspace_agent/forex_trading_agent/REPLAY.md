# Phase 08 · local replay

## Phase 17 · XM demo agent performance

The Friday demo worker refreshes replay-private/demo-latest.json and
demo-YYYY-MM-DD.json approximately every 15 seconds with a verified clock.
Dates use Asia/Colombo. A new day creates a separate file. Reconciled late
closures update earlier dates. No midnight or 23:00 delivery is required.
If the worker stops, inspect generated_utc before relying on any saved file.
Check market.live.json performance_report and reconciliation_block for errors.

Only pinned-agent closed tickets count. Entire net (profit, commissions,
swap and fees across all deals) belongs to final close day. No paper P/L,
manual trades, unrealized changes or separate wins per partial exit.
Win rate = wins / all closed tickets, including break-even. Empty rates
are null. Drawdown is the largest decline from the running peak of cumulative
closed net USD within that period, starting at zero, not equity drawdown.
Direct includes returns to zone. Reversal means confirmed out-of-zone
entry. Unclassified historical orders remain unknown. Activation cohorts
group recorded watches by activation date with their latest status, including
capacity skips, missed boundaries and cancellations. Pre-activation messages
without a watch are excluded. Open and pending figures are ledger snapshots.

Friday discovers plugins/forex_report.py on startup. The read-only tool
accepts today, all_time or a YYYY-MM-DD date. It reads local summaries only.
Latest summaries older than 45 seconds are refused. Historical reports
are snapshots, not a guarantee that a full day of market data was observed.

## Phase 16 · persistent XM demo watches

On every worker restart, pending watches revalidate their original Telegram
ACTIVATED post against the local inbox and replay link. The activation UTC
time is the start, not the earlier WAITING setup or last checkpoint. Discard
saved momentum, extremes and cursor. Rescan through the latest verified tick
before evaluating the current price. A prior SL or TP1 touch terminates the
watch even if price returned inside the zone. Historical crossings never
trigger a retroactive fill. Missing or edited origins, offset disagreement
and uncertain history prevent entry. Inspect activation_utc, checked_utc
and rescan in signal_watches. This does not close any broker position.

After Friday restarts, new matched live activations can arm a watch in
demo_signals.sqlite3. This changes the demo worker only. Paper/replay retains
the original baseline. Old skipped activations are never imported. The initial
live post must still arrive within five seconds. Once armed there is no expiry.
Two agent positions at activation permanently exclude the third signal.
High risk, linked cancellation, observed stop or TP1, and owner cancellation
terminate a watch. Daily lock, weekend, invalid quotes and unverified history
prevent entry. Edited setups and ambiguous cancellation need review.

Use replay-private/market.live.json signal_watches for status and signal keys.
From this directory, request cancellation of a watch using

    .\.venv\Scripts\python.exe -B cancel_watch.py SIGNAL_KEY

Replace SIGNAL_KEY with the full 64-character signal value. Confirm
owner_cancelled on the next worker report. This cannot recall a submitted
request or close a position. No voice or chat command is installed.

BUY uses ask for entry and bid for protective boundaries. SELL reverses
those sides. In-zone entries need no reversal. Beyond the profit edge wait
for a return. Beyond the stop-side edge track the executable price extreme.
Require three consecutive directional price changes in five seconds, movement
of at least max(20% of ATR, twice current spread), and current M1 bid direction
from its open. ATR is the simple mean of 14 completed true ranges, with a
preceding close. Missing or misaligned M1 data cannot confirm reversal.
Original stop and targets remain unchanged. Sampling has a 0.5 s wait plus work.

Recheck raw MT5 tick ranges in up to five-minute chunks using the calibrated
offset. Require matching anchors, ordered milliseconds and gaps <=5 seconds.
Ambiguous history remains under review. These checks cannot prove the broker
retained every tick. The worker also requires a recent Telegram recovery sync
and a caught-up inbox. Pre-send check failure waits 30 seconds before another
check. Never automatically resubmit an uncertain broker request.

## Phase 15.1 · corroborated natural-language replies

With both FOREX_AI_ENABLED and FOREX_DEMO_EXECUTION_ENABLED true, new live
replies can reach the existing demo admin checks. The model itself has no
tools. Friday's active Gemini, OpenAI or Anthropic provider interprets
sanitized messages with up to 25 structured summaries, at most 20 calls
per rolling hour and 40 per Colombo day. Credentials stay outside MT5.

Only CLOSE, BREAK_EVEN and CLOSE_AT_ENTRY may pass. Require confidence
at least 0.90, independent whole-message agreement, unchanged prompt and
reply context, matching active signal and ticket, latest inbox record and
the existing five-second live decision window. A newer post supersedes
the outstanding interpretation. No pending AI work resumes on restart.
Conditional, ordinal, hold, numeric AI stop changes and unsupported messages
remain advisory. See market.live.json ai_instruction_status and admin_instruction.
An AI suggestion alone never confirms a broker result. The deterministic
parser remains available during quota exhaustion or provider failure.

## Phase 15 · XM demo admin commands

When demo execution is enabled, a fresh unedited post in the configured
admin-only channel must reply to a known signal chain. Trust is at channel
level. The original signal hash must identify an open ticket in the pinned
account. Forwarded, unlinked, quoted and bulk commands cannot dispatch.
Only deterministic commands are accepted. AI suggestions remain advisory.

Close now requests the remaining volume by ticket. Move SL to entry and
Change SL to a numeric price only tighten protection, retaining broker TP.
Close at entry arms the ticket until bid (buy) or ask (sell) is at entry or
better, including after restart. Slippage and fees can still produce a loss.
Only this conditional command waits for a future quote. Immediate commands
without fresh evidence require review. No delayed replay of old commands.

See market.live.json admin_instruction (last intake), admin_waiting and
reconciliation.admin_actions (broker follow-up). demo_signals.sqlite3
admin_review stores intake decisions. demo_orders.sqlite3 admin_actions
reserves each command before dispatch. A pending request excludes competing
target actions. Confirmation needs observed SL or tagged closing history.
Uncertain replies, partial fills or rejection after dispatch may require
manual review. A closure by another mechanism records position_closed.

## Phases 14.1 and 14.2 · demo partial exits and break-even

The Friday worker reads FOREX_DEMO_LOT from JarvisAI/.env at startup.
Default 0.01 closes fully at broker TP1. FOREX_PAPER_LOT remains independent.
For larger sizes a new activation requires exactly three or four ordered
targets and an exact broker-valid 25/60/15 split. Invalid splits skip the
entry. No rounding or automatic lot increases. Existing positions retain
their original plan across setting changes and restarts.

One hedging ticket carries the original stop and final broker TP (3 or 4).
Friday samples bid for buys and ask for sells. It requests a 25% IOC close
at TP1 and requires the expected remaining position and matching tagged exit
deals. It then requests SL at actual entry, retaining final TP. Only after
observing that SL does it allow 60% of original volume at TP2. The final
15% stays at the broker target. TP3 has no action on a four-target setup.
Break-even refers to price only. Fees, swaps, gaps and slippage still apply.

Watch market.live.json target_management and reconciliation. SQLite targets
stages 0/1/2/3 mean awaiting TP1, awaiting break-even, awaiting TP2 and
final leg. Each request is reserved before sending. Uncertain replies,
rejections after dispatch, altered deal tags or incomplete fills can require
manual review. Never clear reservations just to retry. Intermediate exits
require Friday, verified quotes and trading permissions. A missed crossing
is not replayed. If price reaches the broker stop or final TP first, it
can close all remaining volume. This supersedes earlier 0.01-only notes.

## Phase 14 · XM demo position lifecycle

After worker restart the existing demo_orders.sqlite3 gains a lifecycle table.
Each confirmed ticket links to its original signal. Entry uses broker price_open
or a verified entry deal. Remaining lots are 0.01 until a full confirmed close.
The first_seen and updated fields are UTC observation times. Orders.closed is
the normalized final exit time. Exit price is volume weighted. Exit reason
comes from the final deal, and net includes fees, swap and commission.

Inspect market.live.json → reconciliation for positions (side 0 BUY, 1 SELL),
current estimated stop exposure in USD and the last ten tracked closures.
Risk is recalculated from actual entry to SL. The original combined column
is a submission estimate. Unverified tickets block entries and suppress the
aggregate. Independently verified sibling closures can still be committed.
Legacy open rows without expected protections require review. Partial volume,
changed SL/TP and inconsistent history require review, never automatic repair.
Broker SL/TP remain responsible for exits. No additional trade requests are
made by lifecycle monitoring. Multi-TP and break-even are subsequent phases.

## Phase 13.4 · directional tick values

Eligible visible pairs including EURJPY may have unequal positive finite
profit and loss tick values. Paper estimates use the entry snapshot rates
for favorable and adverse moves respectively, with loss rates for SL exposure.
Older symmetric checkpoints use their saved common value. Demo risk uses
MT5 order_calc_profit in account currency. Realized demo results use deals.

## Phase 13.3 · separate live decisions

Restart Friday to load this update. On first start the new demo_signals.sqlite3
cursor starts at the current inbox tail. Previous WAITING messages are not
imported. Only new live setups and activations can qualify. Subsequent starts
restore this independent checkpoint. Preserve both demo_signals.sqlite3 and
demo_orders.sqlite3. Existing broker reservations remain authoritative.

The two consumers share captured messages and verified market observations.
Demo checks the signal and price without opening a simulated position. Only
broker reconciliation determines demo capacity and realized loss streaks.
activation_seen means the signal passed validation, not that MT5 filled it.
Check demo_status, reconciliation and demo_signal_status in market.live.json.
The execution flag indicates preliminary eligibility, not a fill guarantee.

FOREX_PAPER_LOT affects virtual.sqlite3 only. Demo stays fixed at 0.01 even
if paper trading uses a larger lot or pauses after an error. To stop demo
submissions use FOREX_DEMO_EXECUTION_ENABLED=false and restart Friday.
Paper candidates are disabled previews. A paper error sets paper_status to
paused_until_restart. Reports from a paused paper book may be out of date.

## Phase 13.2 · demo recovery

After restarting Friday with demo execution enabled, the worker checks agent
positions at the first verified clock sample and approximately every two seconds.
See market.live.json → reconciliation for the last check, open count, Colombo
loss streak and block reason. demo_status records the last submission attempt.
Each new submission independently reconciles again under a SQLite write lock.
The protections table stores the requested side, SL, TP and observed clock offset.
Complete position history supplies net P/L including fees, commission and swap.

An uncertain send is never repeated. Automatic matching requires a single
matching entry deal within the seven-day recovery horizon and consistent
broker state. Legacy pending rows, changed offsets, ambiguous or incomplete
history require review. Preserve demo_orders.sqlite3 and compare the broker
history before resolving any discrepancy. No automatic position changes.
Deal timestamps still assume the verified feed offset applies to broker history.

## XM demo execution update

This supersedes the earlier read-only launch and disabled dispatcher notes for
the Friday-managed worker. FOREX_DEMO_EXECUTION_ENABLED=true in JarvisAI/.env
enables demo submissions on the next Friday start. Set false and restart to
disable. Keep the terminal switch off to prevent submissions. Neither Windows
time nor MT5 permissions are changed. The standalone monitor, diagnostics,
offline replay, AI advisor and paper comparison cannot submit orders.

Only the pinned XMGlobal-MT5 10 demo USD hedging account qualifies. Terminal
Algo Trading, Python trading permission and account expert permissions are
required. A newly received live activation must pass independent signal
and broker checks. Only 0.01 lot IOC with attached server SL and TP1 is enabled.
The demo code does not apply later management messages, partial exits or
AI suggestions to broker positions. Virtual results can differ from the broker.
Reconciliation checks magic, tickets, protective levels and closed history
before subsequent submissions. Manual positions do not consume the two slots.
Never delete replay-private/demo_orders.sqlite3 to clear a block. A pending
or ambiguous response needs broker reconciliation before any new submission.

The PC offset limit is inclusive ±5 seconds across all six time samples.
The worker uses their signed median to align PC readings with UTC. The
0.25-second reference agreement test, monotonic discontinuity checks, UTC
quote freshness and activation age limits remain. Offsets beyond five
seconds block new submissions. The correction does not change Windows.
Broker daily loss accounting assumes the observed server offset for deal
times and requires complete close history. Check near seasonal transitions.

## Phase 13.1 · clock correlation and disabled demo requests

These settings supersede the two-second sampling and manual-only timing
policy described in Phase 13. The desktop worker waits 0.5 seconds between
reads. Actual latency includes MT5 and disk work. The live JSON snapshot
is throttled to about two seconds. Raw changes plus available intermediate
ticks are stored in replay-private/quotes.sqlite3 with a rolling 24-hour
retention period. Only ranges matching both endpoint prices and millisecond
times in strict order can provide intermediate observations. No guarantee
of complete history or zero latency is implied.

Telegram UTC and receipt UTC are compared with UTC-normalized tick times.
Sri Lanka local time is used for display and the existing daily schedule.
The Windows worker reads two time sources through w32tm every two minutes
without setting the clock. Six samples must be within 0.5 s and their range
within 0.25 s, with a 180-second expiry. Four advancing ticks per symbol
over at least three seconds, three or more agreeing symbols and terminal
second consistency are required. Offsets considered are UTC, +02 and +03.
The worker never carries a fixed offset across restarts. Unexpected changes
or clock jumps block automatic windows until restart and fresh verification.
This procedure cannot establish exact historical DST cutover times.

Without a manual policy, the sampled virtual book uses five-second windows
for advancing, visible, full-mode weekday symbols, twice the recent median
spread as an experimental cap, and zero additional commission. These are
simulation assumptions. A manual policy limits the set and still needs
live corroboration. Neither approach verifies a broker holiday calendar.

Only an accepted virtual opening can create a disabled demo candidate in
virtual.sqlite3. Request previews are restricted to 0.01, IOC, TP1, SL,
verified demo/hedging, fresh prices, margin and ticket checks. Unknown
agent tickets block preparation. The dispatcher always refuses submission.
No stored preview is executable. Multi-target positions remain virtual.
The evidence file summarizes the temporary read-only run, not a policy.

## Phase 13 · read-only desktop feed

On Windows, while Friday owns the channel monitor, it starts live_feed.py
in the Forex virtual environment. Leave the configured XM demo terminal
open and Algo Trading off. FOREX_MT5_MONITOR_ENABLED=false disables this
worker after restart. No login, symbol selection or order functions are used.
The worker only reads visible supported FX pairs and GOLD. It disconnects
on shutdown. A missing or incompatible terminal causes a retry after 60s.
Standalone one-shot inspection uses the Forex interpreter with -B live_feed.py.

Check read_utc before using replay-private/market.live.json. A stopped worker
leaves its last snapshot on disk. It includes prices, spread range since
startup, contract details, raw timestamps and eligibility. phase13_probe.json
is a fixed diagnostic snapshot, never runtime evidence for future quotes.
No offsets or session schedules ship enabled. A missing live_policy.local.json
leaves monitoring active with no eligible symbols. An authorized verifier
must supply an object keyed by exact broker symbol, each with approved,
max_spread in price units, round_trip_usd per 0.01 lot, and windows.
Each window requires server, verified=true, session_open=true, source,
clock_error_seconds, offset_seconds and aware start/expires. Attest only
independently verified raw semantics, measured clock error and open sessions.
Use short bounded windows, include adjacent intervals and exclude ambiguous
transition hours. Never derive approval from one observed offset. Restart
to reload policy. See Phase 13.4 for directional tick validation.

The separate virtual.sqlite3 book starts at simulated USD 100, using
FOREX_PAPER_LOT (default 0.01). It skips pre-existing archive history on
first launch. It consumes fresh live posts and edits with validated quotes,
using deterministic rules. The Phase 12.1 AI comparison stays offline.
Virtual-YYYY-MM-DD reports (lowercase virtual-) use the Colombo day, with
realized amounts by fill date, win/loss by final close, open positions,
combined SL exposure and indicative equity. Reports refresh within 15s
while connected. Floating P/L excludes future fees. Prices are sampled about
every two seconds. Intraperiod crossings can be missed. Virtual results
are diagnostic only. No sampled prices are marked as complete replay data.
Missing quotes, a feed gap over five seconds or restart with open positions
require review. Previously observed closures and loss counters persist.
No synthetic backfill, account balance changes or trading requests occur.

## Phase 12.1 · AI paper comparison

Friday keeps the original deterministic replay as the baseline. The separate
`ai_paper` field in paper.replay.json compares a second offline run, using
only validated advice recorded after this update. No orders or external AI
requests originate from either replay. Missing verified market data yields
only eligibility checks. The owner queue and baseline remain intact.

The comparison requires a trusted unedited live reply, consistent signal
links in both ledgers, the original prompt digest and a matching AI target.
Confidence must be at least 0.90. Independent whole-message patterns must
corroborate the intent. Only cancel or high-risk holds on waiting setups,
close, close at entry and break-even are supported. No new entries, new
stop prices, size changes or conditional instructions are accepted from AI.
Older advice lacking completion time stays excluded.

Completion must follow receipt within 30 seconds of the post. Advice is
considered only at subsequent replay events, expiring after five seconds.
Position changes need a fresh matching tick within the allowed gap and
spread. Stops and profit targets run first. Late revisions supersede advice
in the next rebuild. The last 100 decisions are included in the comparison
audit. Sequence references are local inbox rows. Simulated outcomes are
not evidence of real fills or classifier accuracy.

## Phase 12 · isolated Friday AI review

The Windows backend starts this advisor alongside the monitor when
FOREX_AI_ENABLED=true. Set it to false and restart Friday to stop cloud
review. The standalone monitor, offline replay, and paper simulator never
invoke this advisor. Only Gemini is supported. It uses Friday's Gemini key,
FAST model order, request pacing and model cooldowns. A change of selected
provider disables new generations on the next candidate.

Eligible inputs are new, authorized, unforwarded live posts since startup
that local parsing classified as other/review with a review outcome. Edits,
backfills, missing originals, and messages over 120 seconds old are excluded.
The provider receives the filtered current text (up to 600 characters) and
up to 25 preceding structured signal summaries with local labels. Historic
raw chat text, personal memory, user/channel IDs and credentials are not
included in the context. The current text can still contain personal details.
Pattern filtering cannot identify every name or sensitive detail.

FOREX_AI_MAX_REQUESTS_PER_DAY=40 resets at Colombo midnight.
FOREX_AI_MAX_REQUESTS_PER_HOUR=20 uses a rolling hour.
FOREX_AI_CONTEXT_MESSAGES=25 excludes the current message.
FOREX_AI_TIMEOUT_SECONDS=10 applies per model attempt. These are upper bounds.
FOREX_AI_CACHE_ENABLED=true reuses validated results for identical prompts
and context. Each attempt reserves quota in SQLite before generation,
including failures and fallback attempts. SDK retries are disabled.
Reservations survive restarts. These limits apply to Forex only. Shared
project quota can still run out. Other Friday features have separate callers.

Local replay-private/ai.review.json shows a snapshot of counts and the latest
25 advisory statuses. Target rows are local archive rows. No provider text
is accepted outside the allowed JSON schema. Even a high-confidence result
cannot close a review, change risk rules, affect baseline trades or send orders.
The local parser continues if AI is offline or its budget is exhausted.

## Phase 11 · channel decisions and automatic paper reports

An authenticated, original channel post can reference a Telegram message by
reply or by a leading `#123` or `Signal #123`. Conflicting references go
to review. Short ACTIVATED needs a linked setup. Full activation templates
still require a matching setup signature. Edits cannot open positions.
Examples include `#123 ACTIVATED`, `#123 GOLD close now`, `XAU/USD BE`
and `EURJPY cancel`. A symbol alone must select exactly one eligible target.
Use replies to distinguish simultaneous positions. BE ALL ENTRIES NOW is
scoped to the linked setup. It never selects every position in the account.
Unlinked HIGH RISK applies only to the last setup. A risk warning does
not authorize a trade. Message-only instruction_linked records context only.

The private SQLite signal_context table maps inbox seq to root_seq and any
advisory label. Both sequence numbers refer to inbox rows, not Telegram IDs.
Use inbox.mid to recover a Telegram ID. The full queue is in decisions.review.
Strict greetings and pip announcements are informational. Missing originals
remain flagged even if the latest text resembles an announcement. The offline
nearest-neighbour classifier compares English character trigrams with a small
set of examples and can abstain. Suggestions never alter setup state, clear
a review, select a position or execute a command. No external model is called.

While the backend owns monitoring, it watches the private folder for
`paper.ticks.jsonl` and `paper.manifest.json` in the market evidence format
below. A changed archive or input triggers an offline full replay through the
last supplied tick. Only use independently verified inputs. No MT5 polling or
automatic timezone correction occurs. `paper.replay.json` reports the latest
status, including waiting_for_verified_ticks when inputs are absent. Results
are simulations and can change when late messages arrive. FOREX_PAPER_LOT
defaults to 0.01. Set it in the backend environment and restart to change it.
No real orders, AI quota or Supabase access are used by this analysis.

### Restartable private channel monitor on Windows

With a saved session, starting `python -m app.main` in JarvisAI starts the
read-only monitor in the FastAPI lifespan on Windows. Set FOREX_MONITOR_ENABLED=false
in JarvisAI/.env and restart to opt out. No interactive login occurs in the backend.
If the manual monitor holds the lock, the backend waits and retries every 15 seconds.
Stop the manual monitor to hand over capture and start automatic analysis.
While the backend owns capture it checks the local archive every five seconds
and refreshes replay-private/monitor.replay.json on changes. Message-only
analysis runs in one worker without AI or execution. Ordinary updates process
only appended records. Restart and late or tied timestamps rebuild the timeline.
The report counts all reviews and previews the latest 100. The complete queue
is available through offline replay. Empty recovery checks no longer print.
Three consecutive one-minute samples of >=75% total CPU capacity or >=25%
physical RAM used by the shared Friday process trigger one local log warning.
Stopping Friday cancels its own tasks and leaves any manual monitor alone.

Run TelegramMonitor.cmd interactively for first enrollment. This authorizes
a personal Telegram session with full account privileges. The importer only
reads dialog metadata and the confirmed channel. Keep the Windows user private.
JarvisAI/.env stores FOREX_TELEGRAM_SESSION_DPAPI, a current-user encrypted
bundle of API credentials, phone, account/channel IDs and the reusable session.
Leave FOREX_TELEGRAM_API_ID, FOREX_TELEGRAM_API_HASH, FOREX_TELEGRAM_PHONE
and FOREX_TELEGRAM_CHANNEL_ID blank for prompts, or fill them for setup only.
Values you type in the file remain plaintext. Clear those four values after
setup. A supplied signed channel ID bypasses the picker and must match a
joined private broadcast channel. Never store OTP or 2FA. Use
`telegram_sync.py status` for an offline check. Never share the file.

For unattended restarts use the same Windows user/profile and working folder
with `.\.venv\Scripts\python.exe -B telegram_sync.py watch` as the server
startup command after setup. No Windows startup task is installed. Use
`once` instead of `watch` for one sync. Stop with Ctrl+C. To revoke, terminate
this session in Telegram Devices and remove only the FOREX_TELEGRAM_SESSION_DPAPI
line before setup. Other Friday accounts use separate keys.
Changing machines or Windows identities requires fresh setup.

Stop any previous polling-only process before starting this version. Look for
`Live capture active` after account and channel verification. Watch and auto
subscribe to NewMessage and MessageEdited, recording text posts with Telegram
timestamps, receipt UTC and source. Originals are retained alongside edits.
Exact repeat deliveries from polling and push updates are merged. Multiple
distinct edits within one Telegram timestamp require review. Identical text
edits with unchanged sender and reply do not reapply instructions. If the
original was never seen, replay still flags missing_original.

Use one writer. The first sync scans 500 messages. Later polls every 30 seconds
catch up new posts and check the most recent 100 message IDs for edits.
Deleted posts, intervening revisions and older edits may be missed.
The plaintext private archive is separate from the original one-shot export.
Run `.\.venv\Scripts\python.exe -B replay.py replay-private/channel.sqlite3`
for offline message analysis. No trading or broker integration is enabled.

### SQLite migration and retention

The first verified sync imports the local channel.json in one transaction,
leaving it unchanged as a snapshot. It is no longer updated. Use the same
Windows user and stop old versions before starting. Never run old JSON
writers against a migrated archive. Keep this private folder protected.
The database uses WAL. Stop the monitor before copying the database and
sidecars. The control row binds one channel and stores the polling watermark.
The inbox keeps IDs, UTC times, reply links and digests across restarts.

The backend checks daily at 00:15 Asia/Colombo, catching up once after downtime.
Eligible standalone announcements and terminal setup bodies move after 30 days
to compressed storage in the same database. Independent other messages require
at least 7 days of age and an explicit review resolution at least 14 days old.
There is no automatic review resolution. Linked posts, revisions, waiting
setups and unresolved reviews stay available. The archive is lossless and
does not impose a disk limit. There is no automatic purge of ads, logs,
financial records or legacy backups. The standalone monitor only collects.

### Optional personal Telegram import

From this folder in a private interactive Windows terminal, install
`requirements-telegram.txt` in the agent venv. Only `--fetch` starts login.

    .\.venv\Scripts\python.exe -B telegram_history.py --fetch --limit 500
    .\.venv\Scripts\python.exe -B replay.py replay-private/telegram.json

Enter API ID, API hash, international phone, login code and optional 2FA
locally. The client lists private broadcast channels using dialog metadata.
Confirm the trusted admin-only channel by number and ID. Only that channel's
latest requested history is queried. Channel posts are trusted at channel
level, individual administrator identity is not proven. Forwards and edits
without originals remain subject to replay checks. Media files are skipped.
Keep the plaintext Git-ignored export private and move it before reimport.
The memory session is logged out on normal exit. Check Telegram Devices after
an interruption. No background listener or trade execution is started.

Add `--step --checkpoint-out pause.json` and press q to pause. Run again with
the same inputs and options (including any start filter), replacing those two
flags with `--resume pause.json`. The virtual clock and ledger rebuild by
replaying the saved event count. Changed input digests are rejected. Use a
new filename for each checkpoint. Only resume trusted local files.

Use the Forex Agent directory and its Windows .venv with tzdata installed.
Run replay.py directly. No Telegram, AI credentials, MT5 terminal or server
are needed. Keep exports and reports private. The replay-private/ folder and
*.replay.json files are ignored by Git. Do not put exports in production DBs.

## Commands in PowerShell

    $python = ".\.venv\Scripts\python.exe"
    & $python -B replay.py "D:\exports\messages.txt" --zone Asia/Colombo --report first.replay.json
    & $python -B replay.py "D:\exports\result.json" --zone Asia/Colombo --step
    & $python -B replay.py "D:\exports\messages.jsonl" --start 2026-12-07T00:00:00Z --speed 600
    & $python -B replay.py "D:\exports\messages.csv" --mode market --ticks "D:\exports\ticks.jsonl" --manifest "D:\exports\verification.json"
    & $python -B replay.py "D:\exports\messages.json" --mode full --ticks "D:\exports\ticks.jsonl" --manifest "D:\exports\verification.json" --report full.replay.json
    & $python -B -m unittest discover -v

Use a fresh output file for each run. Omit speed for immediate deterministic
playback. Positive speed is historical seconds per wall second. Step uses Enter
or q. Start is inclusive and cold, so earlier setups and positions are unknown.
Programmatically save Replay.checkpoint() as JSON, construct a new Replay with
the same files, mode, manifest and range, and call restore(checkpoint) to
rebuild the prefix. Changed inputs fail. Checkpoints are not live credentials.

Message mode ignores tick inputs. Market and full use the same V1 simulator
and checks, with full also intended for end-to-end reports. Both return the
same diagnostics so results can be compared. Use --synthetic only for clearly
labelled generated tests. All synthetic cases in test_replay.py use invented
test data exclusively. None is mixed into the supplied historical export.

## Adjustable volume per simulated position

Omit --lot to use 0.01 every run. Append --lot 0.10 to a market or full
command to override that run only, or pass lot="0.10" to Replay. This is
a simulator parameter, not a live setting. Changing volume invalidates
checkpoints. The default closes 100% at TP1. Larger volumes must support
exact fractions of the original position under each symbol's volume grid.

| Targets | TP1 | TP2 | TP3 | TP4 |
| --- | --- | --- | --- | --- |
| Three | 25% | 60% | 15% | — |
| Four | 25% | 60% | 0% | 15% |

After TP1, the remaining stop moves to entry. An incompatible split or
missing target skips the setup. No rounding, lot increase or fallback.
One tick crossing several targets fills them in order at their target prices.
An SL, close or cancellation uses only remaining volume. Each leg incurs
proportional fees based on round_trip_usd per 0.01. The report's fills
array records price, time, net, closed volume and remainder. Realized balance
changes on each fill. Only the final aggregate result changes the daily lock
counter. An unfinished position is not a completed win or loss.

## Input and identity

Use a single channel per run. Supported forms are Telegram Desktop single-chat
JSON with messages, JSON arrays, one object per JSONL line, CSV with headers
and UTF-8 [M/D/YYYY h:mm AM] Display: text exports. Use --zone only for a
known local display zone. Prefer date_unixtime or offset-bearing ISO timestamps.
Missing timestamps, ambiguous local hours and malformed files stop the import.

Structured columns are chat_id, message_id (or id), sender_id (or from_id),
authorized (true/false/unknown), timestamp (or date), text, reply_to_message_id,
edited_at, original_text and edited_text. Additional fields stay in the local
log. Quoted lines and mentions are retained but never treated as reply IDs.
An edited-only export is first seen at the edit time. Prefer separate records
with the same original ID and distinct edited_at for multiple revisions.
Do not assert authorization based on display name. Telegram Desktop may omit
authorization, original text and revision history. Enrich only from an
independently checked archive. Unknowns cannot create trades. A replay row
number and simulated ticket are internal keys, never invented Telegram IDs.

The simulation ledger is in memory. replay_log and owner_review retain event details
until close. A JSON report contains source row references, not message text.
The owner queue is for inspection only. No approval can dispatch an order.
Only supported deterministic phrases are interpreted. Other text, including
informal chatter, is conservatively queued. Management needs a linked position.
Explicit linked reactivation returns a cancelled setup to waiting. It still
needs a new activation. Edited open signals require review. Telegram TP/SL
claims are informational. No external AI or broker adapter is imported.

## Market evidence

Use JSON or JSONL ticks with offset-aware timestamp, symbol, bid, ask and
session_open (boolean). Mark uncertain data with gap or ambiguous. No bars.
Only already normalized UTC instants with verified semantics are eligible.
Never correct the unresolved XM feed by assuming a fixed offset.
A first pass without a manifest prints the canonical ticks SHA256 and does
not simulate fills. A digest identifies the data but cannot establish its
origin, completeness, order or timezone. Independently validate all of these
before supplying a separate trusted manifest. Never copy a trust flag from
untrusted message content. No historical verification manifest is supplied.

Manifest fields are verified_utc and ordered_complete_ticks (both true),
evidence (independent source reference), ticks_sha256 (canonical digest),
and symbols keyed by canonical pair (GOLD uses XAUUSD). Each symbol requires
broker (exact name), approved and visible booleans, maximum, minimum, step,
tick_size, usd_per_tick_lot, round_trip_usd (total costs per 0.01 position),
max_gap_s and max_spread (price units). Supply validated numeric fields.
Missing contract fields can stop a run. A manifest is a caller attestation,
not external authentication. Historical simulation assumes a constant USD
valuation for each contract over the replay. Do not attest inconsistent data.

Ticks precede messages at the same timestamp, messages retain file order.
Identical-time ticks on a pair, flagged gaps, invalid quotes, unknown sessions
and excessive gaps quarantine exposed positions. No interpolation. V1 opens
at observed ask/bid and exits at bid/ask, targets capped at their prices and
stops at observed price. No pending orders, news filter or dollar cap.
No broker fills are inferred. Stop changes beyond break-even require review.
In 0.01 mode TP2/TP3 hypothetical hits track observed crossings after TP1 until
the simulated stop, gap or data end. Zero observed hits never proves that a
target was impossible. No slippage model beyond observed price gaps.

Signals detected counts parsed setup and activation messages, not unique
trades. Unknown identity includes missing IDs. Unverifiable counts unresolved
activation observations and unsettled positions. Queue categories can overlap
with parser errors. Zero confirmed wins/losses with outcomes_supported=false
means no supporting evidence. No win rate or projected returns are produced.
Drawdown uses realized net balance only and excludes floating equity.
The two-position cap and daily loss lock are applied by the original ledger.
Reports reflect conditional simulation, never live results.
