# Phase 33 — Parallel private tasks

The backend starts the existing private worker at its normal startup. No additional service, API key or database migration is needed. Use the existing approved task flow, for example `Delegate: check Gmail, calendar and reminders and save a report`. Confirm the preview using `task approve ID` and use `task status ID` to retrieve the result.

## Scheduling

- One dedicated coordinator claims a batch under SQLite BEGIN IMMEDIATE. Two private read threads are available. Existing Friday services keep their own executors. No Forex code or trading settings are involved.
- Pick by priority and then submission order. When two eligible jobs are first in line, run one step from each. Otherwise two consecutive independent reads in one plan may overlap. A busy batch finishes before another starts. A slow read can delay subsequent work.
- The explicitly allowed reads include local reports, Gmail metadata, calendar entries, reminders, file listings and web searches. Google credential loading and token refresh share a lock inside this process. The two services use separate clients.
- Exports, app launches, reminder creation and development planning are exclusive within this queue. Existing approval and retry policies still apply. The change does not parallelize the AI planning stage or increase provider quotas.
- Results from one plan are checked and committed in plan order as one batch. If a required read fails, no dependent export is run. A separate job can finish independently. Lease checks reject late results from cancelled local jobs. Already executing reviewed work cannot be interrupted safely.
- Resource checks occur only when work is due. Use a single slot when CPU usage is at least 80%, memory usage is at least 85%, available RAM is below 1 GiB, fewer than two logical CPUs are reported or diagnostics fail. These are dispatch thresholds, not OS resource reservations. No running request is terminated due to load.

## Verification

Run tests/test_phase33.py in the backend environment. Synchronization barriers verify real overlap. Temporary queues and mocked service calls exercise dependency ordering, cancellation, failure isolation, exclusive operations, resource fallback and default executor availability without live trading or external messages.
