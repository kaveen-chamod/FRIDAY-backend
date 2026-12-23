# Phase 32 · Private tasks

Use the Friday web text chat with the existing master passphrase or the verified owner's private Telegram text chat. Type `task` for help. Use plain text, without a bot slash command.

- `task high brief` collects pending commitments and then samples service status.
- `task pending` reports the count and first ten pending commitment labels.
- `task low health` reads local service state without connecting to MT5.
- `task compare | speed=60, battery=40 | A: 9,6 | B: 7,10` ranks supplied options using the existing decision matrix.
- `task list` shows the last 20 jobs. Use `task status ID` for progress and final output. Results are retrieved on demand.
- `task cancel ID` invalidates a pending or running claim. A local read already in progress can finish but cannot publish a cancelled result.
- `task retry ID` retries a failed step. Submit a fresh job for a new snapshot.

One worker per backend checks for work every three seconds. It chooses high, normal (default), then low priority in submission order at step boundaries. Identical active requests reuse their ID. Capacity is 100 active jobs. A successful step saves its output before the next claim. The report reflects collection time, including checkpoints saved before a restart. Completion means all local steps returned nonempty bounded output. A service can still be stopped or unknown.

A crashed worker's claim expires after 60 seconds. Its unfinished read may repeat. Transient storage or OS failures during a step allow up to three attempts with 5 and 10 second delays. Database unavailability pauses processing. No arbitrary commands, AI calls, trading actions or outgoing notifications are dispatched by this queue.

The local owner vault directory holds jobs.sqlite3. Input and output use the existing context.key. Keep the key with secure backups. IDs, job types, priority, timing and status are plaintext. Completed records remain locally until removed by the operator.

## Desktop runtime

Install requirements.txt in the backend virtual environment. The Windows Qt and WebEngine DLLs must match. The tested pair is 6.11.2 with Python bindings 6.11.0. Run `python -m pytest tests/test_phase32.py tests/test_qt_webengine_runtime.py` for local verification. The desktop test renders a local HTML page in an isolated offscreen process.
