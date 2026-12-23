# XM demo timing investigation · 2026-12-15

## Phase 19.7 · 2026-12-17

At 14:10:01 LK the worker recorded ValueError at live_paper.py:88,
the backwards-time guard. Before the fix, unverified system UTC was
committed to the signal cursor while references were pending. A negative
correction larger than one sample interval then moved the next update
behind the cursor. This is distinct from actual overnight loss of service.

Keep the inbox baseline and raw tick collection during clock warmup. Wait
for dual references, advancing symbols and verified UTC before advancing
either consumer. A future saved cursor waits for corrected time to catch up.
No clamping, fixed broker offset or relaxed quote validation. The independent
60-second worker retry is unchanged.

Read-only 158-second XM demo check: 274 frames, 250 time-verified, 249
with eligible instruments, two reference batches. Observed correction
-1.10620395 s and broker offset +7200 s for this run only. AUDUSD raw
1797504240387 ms normalized to 2026-12-17T08:44:00.387Z, received at
08:44:00.873349Z. The old failure file is retained as historical evidence.
This test did not simulate a router outage or a seasonal cutover.

## Follow-up at 09:31 Sri Lanka time

Reiner confirmed winter +02 and summer +03. [XMTrading](https://www.xmtrading.com/platforms)
confirms the seasonal display. Its [calendar](https://fxplus.xmtrading.com/en/trading-hours/)
lists the last Sundays of March and October (29 March and 25 October 2026).
These are review dates. Exact UTC cutovers for XMGlobal-MT5 10 remain unverified.
[Python tick history docs](https://www.mql5.com/en/docs/python_metatrader5/mt5copyticksfrom_py)
describe UTC. Do not extrapolate this live observation to historical data.

Windows Sri Lanka Standard Time, 09:30:59 +05:30. time.windows.com stripchart
offsets -0.0033621, +0.0800144, +0.1295134 s. Four reads each of GOLD,
EURUSD, USDJPY and EURJPY at 04:01:05–14 UTC (xm_dec15.csv), repeated at
04:02:50–59 (xm_dec15_recheck.json). Both connected with Algo disabled.
All 32 raw seconds match symbol_info.time and the millisecond field.
The terminal property is a cross-check, not an independent UTC source.
Advancing ticks and independent clock checks support server wall time encoded
as epoch values in these samples. First batch raw leads 7195.647–7199.747 s.
The CSV window_utc is a diagnostic reconstruction for this capture only.
Subtracting 7200 s gives ages 0.253–4.353 s. Second batch ages 0.266–3.362 s.
No session authorization or historical verification follows from this.

XMClock accepts externally verified bounded Evidence windows for native UTC,
winter or summer. Provide adjacent windows around transitions. Missing evidence,
conflicting intervals and ambiguous candidates block validation. The adapter
ships with no windows. Never infer them from a calendar date or a single tick.
Obtain UTC cutovers from XMGlobal and repeat captures on both sides, including
summer. Asia/Colombo midnight and 23:00 reporting are independent of this clock.

**Open issue.** The discrepancy is present in the terminal data before Python
conversion. No fixed correction has been installed. Automatic execution is off.

Windows reported Sri Lanka Standard Time (+05:30). W32Time was stopped,
so a last successful sync was unavailable. Read-only time.windows.com stripchart
samples in seconds at 08:38 local were -0.031695, +0.1728831, -0.0187451.
At 08:45 they were +0.0206422, +0.0282006, +0.0557590. These are independent
spot checks, not assurance of continuous synchronization.

[timing_evidence.csv](timing_evidence.csv) contains two four-round runs.
Each elapsed column restarts at the beginning of its run. For GOLD, EURUSD and
USDJPY, all 24 raw seconds matched the terminal symbol_info.time and the whole
seconds of time_msc. The terminal property is an API comparison, not an
independent UTC reference or a simultaneous visual reading of the GUI.
EURJPY was hidden, with terminal time 0. No subscriptions were changed.
The observed deltas were +7196.058 to +7199.725 seconds. Advancing ticks
rule out a single frozen quote. One repeated millisecond value is consistent
with a quieter symbol. Staleness alone cannot explain future ticks.

The previous adapter converted the integer epoch directly with an aware UTC
datetime. No Sri Lanka adjustment was applied. The most likely explanation is
server wall-clock encoding on this feed, but the originating component and
offset transition schedule are unverified. MetaQuotes describes UTC in
[copy_ticks_from](https://www.mql5.com/en/docs/python_metatrader5/mt5copyticksfrom_py)
and broker time for [Market Watch](https://www.metatrader5.com/en/terminal/help/trading/market_watch).
Neither establishes the historical and future offset for this specific feed.

For GOLD at 03:13:16.944534Z, raw 1797311596640 decodes to 05:13:16.640Z.
Subtracting two hours would give 03:13:16.640Z (304.534 ms old), a diagnostic
hypothesis only. The actual normalized field stays null. Final probe at
03:15:42.617122Z saw raw 1797311742278, flagged raw_future, unverified_time
and session_unknown and returned no estimates.

## Boundaries

Store UTC ISO instants and raw values separately. Telegram API dates must
include an offset. UI display text alone is insufficient. Loss days, weekend
checks and 23:00 report scheduling use Asia/Colombo. Broker session time
requires an independently identified zone and an explicit open status.
No calendar is inferred from local weekdays. No notification is sent.

TimeManager accepts external Evidence scoped to a server and validity interval.
Obtain a verified XM feed timestamp convention, transition schedule, accurate
clock measurement and session calendar before supplying it. Revalidate with
fresh ticks around transitions. Only subtract the independently verified
offset from the original integer timestamp, once. No automatic fitting.
A restart discards the monotonic anchor and cached trust. Never replay a
stored quote as live. SQLite time_audit stores receipt, original Telegram
offset, UTC and quote diagnostics. The result day remains a local business key.

Provisional diagnostic limits are 5 seconds stale, 250 ms future and 500 ms
clock error or wall/monotonic divergence. A 60-second or larger residual
in a known open session latches a possible offset-change warning, not a
timezone conclusion. Stale or closed sessions cannot authorize an entry.
A time fault does not change broker protection or prevent signal recording.
Monitoring and the CLI are read-only. No broker calendar, automatic offset
authority or continuous time synchronization service is configured.

## Phase 21.2 worker calibration

The Windows live worker reads w32tm stripchart offsets without setting the
system clock. A partial batch can be completed within a single monotonic
45-second probe, with up to five rounds and three parallel sources. The
worker requires at least three samples from each of two distinct hosts.
Every returned valid measurement, including partial third-source data,
must be within ±5 seconds and the combined range must not exceed 250 ms.
No cached samples are carried into the next probe. Trust expires after
180 seconds from probe start. Re-probe after 90 seconds on success or 15
seconds after failure. Broker consensus, price age, clock jump checks,
the 60-second worker restart and Telegram recovery remain independent.

See calibration.probe in market.live.json and the last 5000 transitions
in replay-private/connection-health.sqlite3 (health_events). A reference
timeout does not identify the failing network hop. The journal uses PC UTC
observation times which may themselves be unverified. Watch states are last
observed context, not evidence that a trade would otherwise have filled.
Routine clock notifications wait 30 seconds and rearm after 60 seconds of
advancing healthy snapshots. Limit breaches, clock jumps and broker offset
changes bypass that initial delay. Execution blocks are never delayed.
