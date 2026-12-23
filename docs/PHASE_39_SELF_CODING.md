# Phase 39 · Owner-approved development jobs

## Audit and scope

The existing development engine gathered context, requested a model patch, staged diffs, checked the owner passphrase and kept backup manifests. Review found that a failed test result could be recorded as tested, the test flag could skip the check, a newly created file could replace an absent target, and a damaged backup could be restored without checking the original digest. Running tests against the active cloud tree also mixed project state and test state.

Use the existing self-coding development jobs API. Inspect the job description, validation, warnings, file diffs and content hash before approving. Submit the existing apply request only for the intended job with run_tests enabled. Check the job again after completion. The service never restarts Friday as part of a job.

| Part | Implementation |
| --- | --- |
| 39.1 | Review of the development, generation, approval, patch, backup and test paths. |
| 39.2 | Map top-level Python classes and functions in selected, sanitized context files. |
| 39.3 | Flag syntax problems, mutable literal defaults, swallowed exceptions and possible literal division by zero for review. Partial context can produce false positives. |
| 39.4 | Supply findings to the existing generator and request a change and test plan. Surface observations alongside its description. |
| 39.5 | Stage the existing generator's proposal and unified diffs. Protected targets include Forex paths and the self-coding engine. Regenerate old unapproved proposals because the digest now includes original file hashes. |
| 39.6 | Compile temporary candidate copies with Python isolated mode without importing them. Parse JSON candidates. Other formats require manual review. |
| 39.7 | Check written bytes and run the self-coding unittest suite in a fresh local source copy after approval. The laptop route requests its existing default suite. Require successful verification before marking a job tested. |
| 39.8 | Use the existing owner approval and require unchanged content and source files. An approval does not authorize a different proposal. |
| 39.9 | Check backup bytes, reject changed targets during automatic rollback and verify the restored contents. Failed or unavailable verification triggers a rollback attempt. |
| 39.10 | Job responses include a persisted UTC history with patch references and status transitions. Tests cover approval, generation with a simulated provider, isolated checks, integrity and recovery. |

## Operations and limitations

- A source copy and filtered environment are development hygiene. They do not provide OS isolation from hostile code. Review all code before approval. Use a disposable VM for untrusted changes. The subprocess audit hook limits ordinary Python connections only.
- Full automatic post-apply testing and recovery belong to development jobs. Low-level patch endpoints perform validation and read-back but do not run the full job workflow. The default suite covers self-coding infrastructure. Run feature-specific tests separately.
- A disconnected laptop, interrupted process, altered target or damaged backup can prevent automatic recovery. Inspect job error, current diff and backup before further changes. Never force rollback over user edits. The in-process patch lock cannot serialize independent operating-system processes.
- No live model, production patch, remote laptop or live trading integration is required for the automated fixtures. Apply the new code only during an appropriate future maintenance window.
