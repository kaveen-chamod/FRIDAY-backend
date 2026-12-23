# Phase 33.2 — Performance and stability

Single recognized report requests with a request verb, and combinations of health and capabilities, use local planning. The same safety checks still apply. Other delegated plans use a private single-worker executor with no provider backlog. The caller waits at most six seconds for planning. Known report requests can use the existing local fallback. An unknown request times out without creating a job. The provider may finish later, consuming quota, but its late output cannot enqueue work. This budget is separate from the Forex clock and the total job time.

Private task notifications use their own worker. An explicit Telegram RetryAfter delays further private job alerts, including after a restart. Two retries are permitted. Ambiguous delivery is marked unknown without automatic replay. This only covers private task alerts.

Startup restores deployed tools with a statically detectable module or class TOOL assignment. Staged, malformed and inactive records are left in storage. This preflight does not replace security checks or sandbox untrusted code. The precise optional Telethon native-library lookup message is clarified at INFO level. Python TLS settings, libraries and certificate checks are unchanged.

Run the backend tests in an isolated copy with outbound connections blocked. Phase 33.2 tests stub the model and Telegram. The local timing test measures planning only. A full production timing measurement requires a later safe backend restart.
