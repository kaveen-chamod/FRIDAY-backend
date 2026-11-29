# F.R.I.D.A.Y. — SELF-CODING USER & DEVELOPER GUIDE
## Comprehensive Operating Manual for PWA, Telegram & Laptop Bridge

- **System**: F.R.I.D.A.Y. (JarvisAI)
- **Target Audience**: System Owner & Authorized Maintainer

---

## 1. Quick Start: Local Execution

### 1.1 Starting the Cloud/Local Backend
From your terminal in the backend root directory (`D:\MERN_development\Jarvis-AI-main\Jarvis-AI-main\JarvisAI`):

```bash
# Activate your Python virtual environment
.\.venv\Scripts\Activate.ps1    # PowerShell (Windows)
# or: source .venv/bin/activate  # Linux / macOS

# Start the FastAPI backend server
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

### 1.2 Starting the Frontend Tactical HUD (PWA)
In a separate terminal window:

```bash
cd "D:\MERN_development\Jarvis-AI-main\Jarvis-AI-main\JarvisAI\Front End"

# Install dependencies (if first time)
npm install

# Start Vite dev server
npm run dev
```
Open your browser at `http://localhost:5173`. Click the **Dev Studio** tab in the sidebar navigation.

### 1.3 Starting the Laptop Workspace Agent (Outbound Bridge)
To enable the Cloud backend to modify and test code on your actual laptop workspace:

```bash
# In the backend directory:
python friday_workspace_agent.py \
  --cloud-url "ws://127.0.0.1:8000/api/self-coding/ws/agent" \
  --agent-token "your_workspace_agent_token" \
  --agent-id "laptop_primary" \
  --workspace-root "D:\MERN_development\Jarvis-AI-main\Jarvis-AI-main\JarvisAI"
```
> [!NOTE]
> The agent initiates an **outbound** WebSocket connection. It does not open any incoming ports and works seamlessly through NAT, mobile hotspots, or standard home Wi-Fi.

---

## 2. Using the PWA Development Studio

The **Development Studio** provides a unified graphical environment for autonomous development and code review:

### Step 1: Select Your Workspace Target
- **Cloud Workspace**: Edits, tests, and maintains the cloud repository directly (ideal for cloud server maintenance when your laptop is offline).
- **Connected Laptop**: Targets your local laptop's filesystem via the outbound WSS bridge.

### Step 2: Prompt F.R.I.D.A.Y.
Enter your feature request or bugfix prompt into the Prompt Console. For example:
> *"Add a helper function `format_timestamp()` to `app/utils.py` that formats ISO timestamps into friendly strings, with unit tests."*

Click **Propose Changes**.

### Step 3: Inspect the Unified Diff
- F.R.I.D.A.Y. gathers repository context, generates the Python AST-validated patch, and stages it.
- The **Unified Diff Viewer** displays the modifications with standard green/red styling for added/removed lines.
- Validation cards confirm whether syntax, imports, and security boundaries passed inspection.

### Step 4: Authorize with Master Passphrase
1. Click **Apply to Repository**.
2. Enter your secret Master Passphrase into the authorization modal.
3. F.R.I.D.A.Y. creates a Git safety checkpoint, commits the patch to disk, and automatically executes unit tests.
4. Test results appear in the real-time execution viewer.

### Step 5: Rollback Anytime
If an issue occurs:
- Click **Rollback** on the applied job.
- Re-enter your Master Passphrase.
- The engine safely restores the pre-patch disk state.

---

## 3. Remote Maintenance via Telegram

When away from your desk, use Telegram to maintain F.R.I.D.A.Y.:

| Command | Syntax | Description | Example |
|---|---|---|---|
| `/code` | `/code <prompt>` | Prompts F.R.I.D.A.Y. to generate a patch proposal | `/code Add ping endpoint to health router` |
| `/diff` | `/diff [job_id]` | Displays the unified diff of the pending or latest job | `/diff` |
| `/approve_patch` | `/approve_patch <passphrase>` | Authorizes and applies the proposed patch | `/approve_patch MySecretPass123` |
| `/rollback` | `/rollback <job_id> <passphrase>` | Reverts an applied job back to original state | `/rollback job_abc123 MySecretPass123` |

> [!IMPORTANT]
> The Telegram bot immediately masks and sanitizes any sensitive tokens or passphrases. Commands from unauthorized Telegram IDs are silently dropped or rejected.

---

## 4. Best Practices & Security Guidelines

1. **Keep Category A Untouched**: Never instruct F.R.I.D.A.Y. to alter `core/security.py`, `core/confirm.py`, `core/path_guard.py`, or `core/sandbox.py`. The patch engine will automatically reject such attempts.
2. **Never Commit Secrets**: Do not store real tokens in source files. Keep secrets exclusively inside `.env` or system environment variables.
3. **Keep Passphrase Private**: Your Master Passphrase is the root of authority. Never share it, write it into code, or send it in unencrypted channels.
4. **Inspect Diffs Before Approving**: Always glance through the unified diff viewer in the PWA or via `/diff` on Telegram before approving patch execution.
