# Phase 32.2 — AI-assisted private report jobs

Use Friday web text chat with the existing master passphrase, or the verified owner's private Telegram chat.

- Friday, delegate: check system health and show my projects.
- මේ වැඩ ටික කරන්න මගේ පොරොන්දු තීරණ සහ හැකියා බලන්න.
- Me wada tika karanna mage projects saha theerana balanna.
- Delegate: find out whether everything is running normally.
- Use `task status ID` to read a result, `task cancel ID` to invalidate a claim, or `task retry ID` for a failed job.

## Boundaries

Explicit delegation and recognized multi-topic reports can send the request text to the selected Friday text provider. Do not include credentials or private material in the request. Stored report content and Telegram destinations are not included in the prompt. Normal quick commands keep their existing routes.

The model returns JSON with ordered report names. Requests with recognized topics require an exact match to those topics. Free-form requests with an explicit delegation prefix and no known topics require supporting quotes. A quote validates the text origin, not the interpretation. The plan is restricted to local reads. Unknown names, duplicates, extra fields or missing evidence stop the plan. If the provider is unavailable, recognized immediate reads can use the local plan. A planning timeout can require a new request. Model calls may consume normal provider quota.

| Skill | Scope |
| --- | --- |
| agenda | Up to ten open commitments, with the existing Colombo creation-day filter |
| health | Local service status and existing snapshot metadata |
| project | Latest five saved project labels and references |
| decision | Latest five saved decision labels and references |
| capabilities | Skill domains with registered tool declarations, without running tools |

The queue stores the plan and results encrypted under the existing local vault key. Each step checks its output before checkpointing. Final checks validate the result count, size and expected report sections. They cannot certify source accuracy. Reports reflect the time each step was collected. Only the agenda uses a date filter.

When a positive Telegram owner ID is configured at submission, the queue binds the notification to that ID. The worker waits for the Telegram service and checks the ID again. Completion and failure notices contain status and a job ID only. A recipient change blocks delivery. The worker records a claim before sending. An uncertain delivery is not automatically resent. A crash during sending can leave delivery claimed. Check the job status directly in that case. Cancelled jobs do not send completion alerts.

This feature does not grant the model access to dispatch tools, arbitrary Python, files, trading actions or third-party messaging. Test providers and Telegram senders are simulated in tests/test_phase32_2.py.
