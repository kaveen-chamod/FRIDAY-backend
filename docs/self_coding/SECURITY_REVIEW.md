# F.R.I.D.A.Y. — SELF-CODING SECURITY REVIEW
## Strict Boundary & Immutability Verification

- **System**: F.R.I.D.A.Y. (JarvisAI)
- **Review Scope**: Stage 1, Stage 2, and Stage 3 Self-Coding Implementation
- **Review Date**: 2026-11-16
- **Status**: APPROVED & VERIFIED

---

## 1. Executive Summary

This Security Review provides an authoritative audit of the architectural boundaries, credential safety mechanisms, authorization models, and code-generation constraints implemented across F.R.I.D.A.Y.'s self-coding engine.

All operations follow the **SAFE Approval Policy**:
- Read-only operations, context gathering, and staging diff generation can run automatically for authenticated owners.
- Destructive operations, file modifications, patch applications, test execution with external effects, and rollbacks **strictly require** explicit Master Passphrase verification.
- **Zero modification** has occurred or will ever be permitted to Category A immutable security files.

---

## 2. Immutable Security Files (Category A) Audit

The following four core security files are designated as **Category A (Immutable Security Core)**:

1. `core/security.py` — Cryptographic hashing, token verification, master secret management.
2. `core/confirm.py` — Interactive and Master Passphrase confirmation gates.
3. `core/path_guard.py` — Path traversal prevention and filesystem boundary enforcement.
4. `core/sandbox.py` — Subprocess and command execution containment.

### Immutability Verification Check
| File | Git Status | Modified in Stage 1/2/3? | Protection Mechanisms in Place |
|---|---|---|---|
| `core/security.py` | UNTOUCHED | NO | Hardcoded rejection in `PatchEngine._validate_path`, `AICodeGenerator`, `DevelopmentEngine`, and `PathGuard` |
| `core/confirm.py` | UNTOUCHED | NO | Hardcoded rejection in `PatchEngine._validate_path`, `AICodeGenerator`, `DevelopmentEngine`, and `PathGuard` |
| `core/path_guard.py` | UNTOUCHED | NO | Hardcoded rejection in `PatchEngine._validate_path`, `AICodeGenerator`, `DevelopmentEngine`, and `PathGuard` |
| `core/sandbox.py` | UNTOUCHED | NO | Hardcoded rejection in `PatchEngine._validate_path`, `AICodeGenerator`, `DevelopmentEngine`, and `PathGuard` |

Every proposed patch payload is evaluated against Category A paths before creation, before diff generation, and before disk application. If a patch contains even one hunk targeting a Category A file, the entire operation is immediately rejected with HTTP 403 / `SecurityViolationError`.

---

## 3. Secret & Credential Protection (Category C) Audit

Category C encompasses all environment files, credentials, secrets, databases, and cryptographic keys:
- `.env`, `.env.local`, `.env.production`, `.env.*`
- `*.pem`, `*.key`, `*.pfx`, `*.crt`
- `*.db`, `*.sqlite`, `*.sqlite3`
- `config.json` (Termux & workspace agent configs containing secrets)
- `service_account*.json`, `credentials.json`

### Protection Controls Enforced:
1. **Context Builder Exclusion**: `context_builder.py` filters out Category C files during workspace scanning. LLM prompts never receive secrets or environment variables.
2. **AI Code Generator Exclusion**: `code_generator.py` rejects user requests or patch outputs targeting Category C files.
3. **Engine-Level Block**: `patch_engine.py` rejects read, write, diff, or staging operations targeting Category C files with a `PathBlockedError`.
4. **Git Exclusion**: Checkpoint creation and tag management ignore Category C files.
5. **Redaction in Logs & Messages**: Telegram bot, API endpoints, and development engine loggers scrub passphrases and secrets using `core.security.mask_secret()`.

---

## 4. Authentication & Authorization Boundaries

### 4.1 Header-Only WebSocket & REST Authentication
In Stage 3, query-string authentication (`?token=...`) was completely eliminated across all WebSocket and REST endpoints:
- **WebSocket Handshake**: Requires `Authorization: Bearer <token>` or `X-Workspace-Token` / `X-Agent-Secret` in HTTP handshake headers. Handshakes with tokens in query parameters are rejected with code 4401.
- **REST Endpoints**: Enforces `Bearer <token>` in `Authorization` header via `get_current_active_user`.
- **Master Passphrase Authorization**: Constant-time verification against `FRIDAY_MASTER_PASSPHRASE` hash via `secrets.compare_digest`. Passphrases are never stored in memory longer than necessary and are never echoed in logs or responses.

### 4.2 Separation of Owner vs. Agent Roles
- **Owner Role**: Authorized for conversational commands, code generation requests, diff inspection, Master Passphrase gating, patch application, and rollbacks.
- **Agent Role (Laptop Workspace Agent)**: Authorized exclusively to establish outbound WSS connections to `/api/self-coding/ws/agent`, receive authenticated RPC commands, and stream bounded execution results back to the Cloud Backend. The agent cannot initiate arbitrary modifications without Cloud orchestrator instructions.

---

## 5. Laptop Workspace Isolation & Network Security

The connection architecture between Cloud and Laptop strictly prevents incoming firewall holes:
1. **Outbound Only**: The Laptop Workspace Agent connects **outbound** to the Cloud backend over TLS (`wss://`).
2. **Zero Inbound Ports**: The laptop does not expose `127.0.0.1` or any public port to the internet.
3. **Workspace Boundary Enforcement**: The Local Workspace Agent uses `PathGuard` to lock all filesystem reads, writes, and test commands strictly inside the designated `JarvisAI` workspace directory. Parent directory traversals (`../`) and absolute paths outside the root are blocked.
4. **Subprocess Isolation**: Automated test execution uses bounded subprocesses (`sys.executable -m unittest`) with timeout limits (60 seconds) and non-root execution privileges.

---

## 6. PWA & Frontend Security

1. **Service Worker Cache Partitioning**: `public/sw.js` caches only static assets (HTML, CSS, JS, SVG). Dynamic routes (`/api/*`), WebSockets (`/ws/*`), and credential headers are excluded from service worker caching.
2. **Master Passphrase UI Guard**: In `DevelopmentStudioView.jsx`, the Master Passphrase is typed into a masked password input field, sent solely in the HTTPS POST body during application/rollback, and immediately cleared from component state upon response.
3. **XSS & Injection Protection**: Unified diffs are rendered with React JSX text escaping, preventing script execution from patch content.

---

## 7. Security Audit Conclusion

The F.R.I.D.A.Y. self-coding architecture satisfies the highest security posture:
- **Zero modification** to immutable core security infrastructure.
- **Zero leakage** of secrets or credentials to LLMs or client interfaces.
- **Zero unauthorized changes** without explicit Master Passphrase verification.
- **Full determinism and recoverability** via Git safety checkpoints and normalized rollback engines.
