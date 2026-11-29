# F.R.I.D.A.Y. — SECURITY BOUNDARIES & IMMUTABILITY ARCHITECTURE
**Stage 0: Security & Containment Specification**  
**Specification Date:** 2026-11-16  
**Auditor:** Senior Security Architect & Systems Engineer

---

## 1. Absolute Immutability Rules (Category A)

Under no circumstances may the self-coding architecture modify, delete, bypass, wrap, or monkey-patch the four **Category A Core Security Files**:

1. `core/security.py` — The Role-Based Access Control (RBAC) engine.
2. `core/confirm.py` — The Interactive Human Confirmation & Token Gateway.
3. `core/path_guard.py` — The Filesystem Boundary & Traversal Defense.
4. `core/sandbox.py` — The Isolated Subprocess Execution Sandbox.

### Why Category A Files Are Immutable:
- **Root of Trust**: These four modules define the absolute security perimeter of F.R.I.D.A.Y. If an AI agent could rewrite `core/security.py`, it could grant itself unrestricted execution. If it could rewrite `core/confirm.py`, it could self-approve destructive actions. If it could modify `core/path_guard.py`, it could delete arbitrary host files.
- **Fail-Safe Containment**: By keeping these four modules completely immutable, any flaw, hallucination, or adversarial prompt injection in the self-coding engine is physically prevented from breaking out into the host OS or hijacking security authorization.

---

## 2. Category Classification Scheme

To maintain total architectural integrity, every file in the F.R.I.D.A.Y. repository belongs to one of three categories:

| Category | Description | Access Policy | Examples |
| :--- | :--- | :--- | :--- |
| **Category A: Immutable Core Security** | Foundation modules enforcing authorization, path safety, process limits, and human approval. | **READ-ONLY FOREVER.** The self-coding engine is prohibited from writing to or staging patches for these files. | `core/security.py`<br>`core/confirm.py`<br>`core/path_guard.py`<br>`core/sandbox.py` |
| **Category B: Extensible System Modules** | Application logic, action handlers, AI pipelines, front-end views, and dynamic tools. | **MODIFIABLE VIA STAGED PATCH PIPELINE.** Subject to AST parsing, test execution, diff review, and Master Passphrase authorization. | `app/*`<br>`actions/*`<br>`plugins/*`<br>`Front End/src/*`<br>`dashboard/*` |
| **Category C: Configuration & Secrets** | Environment variables, persistent storage, and cryptographic keys. | **PROTECTED / ZERO-LEAKAGE.** Never included in diffs, never committed to git, never exposed to subagents. | `.env`<br>`config/*.json`<br>`termux_agent/config.json`<br>`memory/*.db` |

---

## 3. Role-Based Access Control (RBAC) Enforcement

The F.R.I.D.A.Y. security engine defines six distinct caller roles in `core/security.py`:
1. `MASTER` (Owner / Primary Operator)
2. `FATHER`
3. `MOTHER`
4. `BROTHER`
5. `SISTER`
6. `GUEST`

### Self-Coding RBAC Policy:
- **Strictly `MASTER` Only**: All self-coding operations (code generation, patch creation, diff viewing, test execution, patch application, and rollback) are classified as **`TIER_DANGEROUS`** and **MUST** require `role == "MASTER"`.
- Any request from `FATHER`, `MOTHER`, `BROTHER`, `SISTER`, or `GUEST` to inspect, modify, test, or patch source code must be unconditionally rejected with a security alert logged to the Threat Matrix.

---

## 4. Master Passphrase Authorization Gate

Code modification represents the highest-privilege activity in the system. Therefore:
- Natural language instructions ("Fix this bug", "Add a new endpoint") may generate proposals in staging.
- **Patch Application to the Repository** MUST require explicit verification of the owner's Master Passphrase.
- Passphrase verification uses `app/access_control.py`:
  - Algorithm: PBKDF2-HMAC-SHA256 with 600,000 rounds.
  - Comparison: Cryptographic constant-time comparison (`secrets.compare_digest`).
  - No Passphrase Storage: Only the salted PBKDF2 hash is stored on disk or in environment configuration (`FRIDAY_MASTER_PASSPHRASE_HASH`).
  - Single-Use Validation: The verified passphrase token is valid for a single patch application session and expires after 90 seconds.

---

## 5. Filesystem Path Guarding & Safe Staging

`core/path_guard.py` enforces rigorous filesystem boundaries:
- `_FORBIDDEN_ROOTS`: Completely blocks access to `C:\Windows`, `C:\Program Files`, `/etc`, `/usr`, `/boot`, `/sys`, etc.
- `_code_roots()`: Marks the `BASE_DIR` repository root as protected from arbitrary write operations by standard actions (`file_controller.py`).

### How Self-Coding Operates Safely Without Weakening Path Guard:
Instead of disabling path protections:
1. **Isolated Staging Area**: A dedicated directory `staging/self_coding/` is established. The self-coding engine writes proposed files, modified copies, and diff patches strictly within `staging/self_coding/`.
2. **Atomic Verification**: AST validation, linting, and automated unit testing run against the staged code.
3. **Transaction Deployment**: Only after explicit Master Passphrase verification and human confirmation does an atomic patcher copy validated files from `staging/` into the target Category B location, while simultaneously saving an exact rollback snapshot in `backups/self_coding/`.

---

## 6. Process Sandboxing & Secret Masking

When tests or builds are executed during self-coding verification, they MUST run inside `core/sandbox.py`:
- **Timeout Enforcement**: Hard ceiling of 60 seconds per test run to prevent infinite loops or hanging processes.
- **Resource Caps**: Memory ceiling (1GB) and process isolation.
- **Environment Scrubbing**: All sensitive environment variables are stripped from the execution environment before running child processes:
  - `GEMINI_API_KEY`
  - `TELEGRAM_BOT_TOKEN`
  - `SUPABASE_KEY`, `SUPABASE_SERVICE_ROLE_KEY`
  - `FRIDAY_MASTER_PASSPHRASE_HASH`
  - `FRIDAY_JWT_SECRET`
  - `MQTT_PASSWORD`, `HOME_ASSISTANT_TOKEN`
- Sandboxed tests must use mock credentials or isolated test fixtures.

---

## 7. Diff Generation & Secret Leakage Prevention

Before any patch is presented to the owner for approval or recorded in Git:
1. **Unified Diff Generation**: A clean unified diff (`unified_diff` format with 3 lines of context) is calculated between the current file and the staged file.
2. **Secret Scanning**: The diff is scanned against known secret regex patterns (API key formats, high-entropy tokens, private key headers).
3. If any secret is detected in the diff, the patch is **immediately invalidated**, quarantined, and an alert is raised to the owner.

---

## 8. Rollback & Emergency Sanctuary Protocol

If an applied patch causes a regression or system crash:
1. **Pre-Patch Checkpoint**: Every patch application automatically creates:
   - A filesystem backup snapshot in `backups/self_coding/<timestamp>_<patch_id>/`.
   - A Git tag: `self-coding-checkpoint-<timestamp>`.
2. **One-Click Revert**: The owner can trigger `/rollback` via Telegram, the PWA, or the CLI.
3. **Automated Health Check**: After applying any patch, F.R.I.D.A.Y. automatically runs the core test suite. If critical tests fail, F.R.I.D.A.Y. immediately initiates **Auto-Rollback** to the preceding checkpoint and restores normal operation.
