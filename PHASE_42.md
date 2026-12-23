# Phase 42 — Telegram follow-ups and clock recovery

The configured owner can ask about a signal by number or entry range, for example
"Entry Zone 3594.00 - 3597.00 me trade eke tatweya kohomadda". A verified
answer comes from the existing watch and order ledgers. Multiple candidates
require the owner to identify the signal. No order or arbitrary AI instruction
is replayed. Group replies use the verified Forex group. Private replies stay
in the owner's chat.

Private examples

- "Notify me when task_123456789abc finishes" checks the local scheduler mirror.
- "Notify me in 20 minutes" links a reminder to the original request.
- "followups" lists the latest ten requests and their delivery states.

The rule-based detector handles supported Telegram text patterns. It does not
monitor web/voice conversations or execute open-ended promises. Unknown
conditions receive a limitation notice. The journal in config/friday-followups.sqlite3
stores the owner, chat, message ID, typed selector, timestamps and outbox ID.
Condition checks repeat about every ten seconds while Friday is running.
After 24 hours without a verified result the owner receives an unresolved
notice. Delivery uses the existing retry queue and an idempotency key per
request. A deleted original message can cause a failed delivery. Delivered
means Telegram accepted the send, not that a person read it. An ambiguous
network timeout after acceptance can still produce a duplicate.

## Clock incident on 22 December 2026, Sri Lanka time

Windows time adjustment at 08:24:13, feed clock_jump at 08:24:15. The fault
previously persisted even after reference refresh. The archive received
activation #4639 at 13:05:23.273. The recovery ledger processed it at
14:45:14.882. The fix requests a fresh poll, rejects overlapping probes,
drops tick evidence and rebuilds consensus using the unchanged clock and
offset policy. No trade eligibility check is waived. An offset change
remains blocked. A feed outage can still delay processing.

## Activation

Load both the backend and its managed market worker during the next safe
restart. No historical promises are backfilled. Validate real Telegram
reply threading with an owner-initiated reminder and check followups after
delivery. Do not change Windows time or disconnect MT5 to simulate a fault.
Use the synthetic clock tests in test_phase42.py.
