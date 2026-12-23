# Friday phases 27–29

## Runtime

The backend can start without a Gemini key. Gemini voice, transcription and tool generation still require a configured client. Text chat uses the existing selected provider. OpenAI and Anthropic adapters use the reasoning model setting and permitted function declarations. No automatic cross-provider retry or replay of previous actions. Only use a provider approved to receive the session context, instructions and applicable tool results. Remote model availability was not tested.

The scheduler and proactive daemon isolate independent steps. Failure counters are local to the process. Failed loops restart with delays from 2 to 60 seconds while active. Cancellation stops supervision. Existing lease and delivery rules remain in charge of individual tasks. Service snapshots distinguish degraded and recovering loops. Forex workers and trading rules were not changed.

## Conversation

Skill answers use the current permitted declarations. Owner service replies check local prerequisites and worker state on demand. Configuration and stored tokens are not proof of delivery. Status follow-ups use a bounded, ten-minute context scoped by session, role and owner status. They re-read local metadata. They never replay a transaction. General text uses prompt guidance plus a conservative check for selected unsupported completion claims. This heuristic cannot verify every possible phrasing. Voice uses shared guidance where the main agent builds the prompt. Dedicated Forex reports retain their own templates.

## Checks

Selected core suites ran in a temporary copy with synthetic credentials and blocked external Python socket connections. 267 passed, plus two subtests. Two provider adapters used simulated responses. Forex 420 passed and frontend 18 passed. The revised wording received a further focused run of 33 overlapping tests. An isolated FastAPI TestClient lifespan without Gemini returned 200 for health and five chat turns, including the expected unavailable answer. Production processes were not restarted. No real calls, messages or orders were sent.

## Optional acceptance

During normal startup, ask What can you do?, then sinhalen and ketiyen. In an existing owner conversation ask Telegram status, then check again. Check Settings for service state. A running worker does not confirm delivery. Do not use a real order or private data as a test. If the configured model fails, check its settings before repeating any action. No live backup restore, cloud changes or OS permission changes were made.
