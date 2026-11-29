# 🛡️ F.R.I.D.A.Y. Android Termux Network Discovery Agent (Stage C)

A lightweight, non-root Python discovery client designed to run on Android devices via Termux. It connects outbound over HTTPS to your F.R.I.D.A.Y. FastAPI backend, receives authorized Network Lab discovery tasks, performs strictly bounded TCP host discovery within locally authorized LAN boundaries, and returns structured findings.

---

## 🔒 Security Principles & Design

1. **Local Scope is Authoritative**: The local `config.json` on the Android device defines the absolute permissible boundary (`approved_cidrs`, `allowed_ports`, `max_targets`, `max_concurrency`). The cloud backend **cannot expand** permissions beyond what is authorized locally. If a backend task requests targets outside local scope, the agent immediately rejects it.
2. **Outbound HTTPS Only**: Zero inbound ports required on the Android phone. Zero router port forwarding. Standard TLS certificate verification is enforced.
3. **Non-Root & Unprivileged**: Uses standard TCP connection checks (`socket.connect_ex`). Does **not** require root access, raw ICMP sockets, or packet crafting.
4. **Credential Isolation**: The agent secret is stored locally (with `chmod 600` permissions) and is transmitted only as an `X-Agent-Secret` header over outbound HTTPS. It is never logged, printed to console, or passed to third parties.
5. **Safe Defensive Posture**: Only performs device discovery (checks whether ports are open/responsive). Does not run exploit code, does not attempt brute-force authentication, and does not execute arbitrary shell commands.

---

## 📋 Prerequisites & Installation

### Step 1: Install Termux on Android
> [!IMPORTANT]
> Install Termux from **F-Droid** (do **not** install from Google Play Store as the Play Store build is deprecated and unmaintained).
- F-Droid download: [f-droid.org/packages/com.termux/](https://f-droid.org/packages/com.termux/)
- (Optional) Install the **Termux:API** add-on APK from F-Droid to enable battery and Wi-Fi status reporting.

### Step 2: Set Up Python in Termux
Open Termux on your phone and run:
```bash
# Update package repositories
pkg update -y && pkg upgrade -y

# Install Python and git
pkg install -y python git

# (Optional) Install Termux API CLI tools if Termux:API app is installed
pkg install -y termux-api

# Verify Python version (requires Python 3.11+)
python --version
```

### Step 3: Clone or Copy Agent Code
Clone the repository or copy the `termux_agent/` directory to your Termux home directory:
```bash
cd ~
# If using git:
# git clone <your-repo-url>
# cd Jarvis-AI-main/JarvisAI

# Install Python dependencies
pip install -r termux_agent/requirements.txt
```

---

## 🔑 Agent Enrollment & Configuration

### Step 1: Obtain Agent Credentials from F.R.I.D.A.Y. Backend
Agent enrollment uses F.R.I.D.A.Y.'s existing Master Passphrase authentication.

> [!SECURITY]
> To prevent leaking the Master Passphrase into shell history files (`~/.bash_history`) or process argument listings (`/proc/<pid>/cmdline`), **never pass the Master Passphrase directly in command-line arguments**.

#### Recommended: Interactive Enrollment CLI
Run the interactive enrollment tool, which uses non-echoing password prompts (`getpass`) and automatically writes `termux_agent/config.json` with strict `0600` permissions:
```bash
python -m termux_agent.enroll
```
The CLI will interactively prompt:
- Backend URL (e.g. `https://your-friday-instance.com`)
- Agent Name (e.g. `termux-pixel-01`)
- F.R.I.D.A.Y. API Token (hidden input)
- Master Passphrase (hidden input)

#### Alternative: Secure Stdin Shell Pipeline
If enrolling using curl, read the passphrase interactively into a temporary variable and stream via stdin:
```bash
# Read passphrase interactively without echoing
read -s -p "Enter Master Passphrase: " FRIDAY_MP
echo ""

# Stream payload through standard input (-d @-)
jq -n --arg name "termux-pixel-01" --arg mp "$FRIDAY_MP" \
  '{name: $name, master_passphrase: $mp}' | \
  curl -s -X POST "https://your-friday-instance.com/api/network-lab/agents/register" \
    -H "Authorization: Bearer YOUR_FRIDAY_API_TOKEN" \
    -H "Content-Type: application/json" \
    -d @-

# Clean up memory
unset FRIDAY_MP
```

The backend responds with your credentials:
```json
{
  "agent_id": "fnla_a1b2c3d4e5f67890",
  "name": "termux-pixel-01",
  "agent_secret": "fnls_0123456789abcdef0123456789abcdef...",
  "created_at": "2026-11-10T00:00:00Z",
  "message": "Store the agent_secret securely. It will never be displayed again."
}
```

### Step 2: Configure `config.json`
If not created automatically by `python -m termux_agent.enroll`, copy the example configuration:
```bash
cp termux_agent/config.example.json termux_agent/config.json
```

Edit `termux_agent/config.json`:
```json
{
  "backend_url": "https://your-friday-instance.com",
  "agent_id": "fnla_a1b2c3d4e5f67890",
  "agent_secret": "fnls_0123456789abcdef0123456789abcdef...",
  "approved_cidrs": [
    "192.168.1.0/24"
  ],
  "explicit_approved_ips": [],
  "allowed_ports": [
    80,
    443,
    22,
    8080
  ],
  "max_targets": 16,
  "max_concurrency": 5,
  "connect_timeout_seconds": 1.5,
  "poll_interval_seconds": 10.0,
  "heartbeat_interval_seconds": 30.0,
  "max_task_duration_seconds": 180.0,
  "enable_wifi_telemetry": false
}
```
*Note: TLS certificate verification is strictly mandatory and cannot be disabled. Wi-Fi SSID telemetry is disabled by default (`enable_wifi_telemetry: false`) to safeguard location privacy.*

### Step 3: Secure File Permissions
Restrict file permissions so other apps or users cannot read the agent secret:
```bash
chmod 600 termux_agent/config.json
```

---

## 🚀 Running the Agent

### Start the Agent
```bash
python -m termux_agent.agent -c termux_agent/config.json
```

You will see clean operational console logs:
```text
F.R.I.D.A.Y. Network Agent started
Backend connection established
Agent authenticated
Waiting for authorized tasks
```

When an authorized task is assigned from the F.R.I.D.A.Y. backend:
```text
Discovery task received: fnlt_5ec4898825d7dd84
Local scope validated
Discovery completed: found 2 responsive devices
Results submitted for task: fnlt_5ec4898825d7dd84
Waiting for authorized tasks
```

### Stop the Agent
Press `Ctrl + C` in the Termux window. The agent catches the interrupt signal, halts any active discovery in flight, and exits gracefully:
```text
Stopping agent...
Agent stopped
```

### Running in the Background (Optional)
To keep the agent running when Termux is in the background or screen is off:
```bash
# Acquire Termux wake-lock to prevent Android from sleeping the CPU
termux-wake-lock

# Run with nohup in the background
nohup python -m termux_agent.agent -c termux_agent/config.json > agent.log 2>&1 &

# View live output
tail -f agent.log
```

---

## 🚫 How to Revoke an Agent

In F.R.I.D.A.Y. Stage B, agent revocation is an **administrative server-side operation** managed directly on the backend deployment. There is no unauthenticated or client-facing revocation endpoint.

To revoke an agent's access, execute the revocation administratively on the backend host:

```bash
# Using Python via Friday's Agent Registry:
python -c "from app.network_lab.agent_registry import AgentRegistry; revoked = AgentRegistry().revoke_agent('fnla_a1b2c3d4e5f67890'); print('✅ Revoked' if revoked else '❌ Agent not found')"
```

Or directly via SQLite database update:
```bash
sqlite3 config/network_lab.db "UPDATE network_lab_agents SET status = 'REVOKED' WHERE agent_id = 'fnla_a1b2c3d4e5f67890';"
```

### Revocation Impact on the Agent:
- The backend immediately marks the agent status as `REVOKED`.
- Any subsequent heartbeat, task poll, or result submission by that agent is rejected with `HTTP 401 Unauthorized` (`Invalid or revoked agent credentials`).
- The Termux agent detects the HTTP 401 response, logs `Agent credentials revoked by backend. Stopping agent.`, and terminates execution immediately.

---

## 🔍 Troubleshooting Guide

| Issue | Cause | Solution |
| :--- | :--- | :--- |
| `Insecure backend URL scheme` | `backend_url` is `http://` instead of `https://` | Set `backend_url` to `https://...`. In production, plain HTTP is strictly disallowed. |
| `Task rejected by local scope guard` | Cloud task requested an IP/CIDR outside `approved_cidrs` | The agent blocked an out-of-scope task. If intentional, add the CIDR to `approved_cidrs` in local `config.json`. |
| `Agent credentials revoked or invalid` | Agent secret does not match or was revoked | Re-register the agent from the backend and update `agent_id` and `agent_secret` in `config.json`. |
| `Network failure ... ConnectError` | No Internet connection, Wi-Fi changed, or DNS resolution failed | Verify phone has Wi-Fi or data enabled. Check if your backend URL resolves (`curl -I https://your-server.com/health`). The agent automatically retries with exponential backoff and jitter. |
| `Certificate verify failed` | TLS certificate is self-signed or invalid | Use a valid CA-signed certificate (e.g. Let's Encrypt). |
| `battery_pct` or `wifi_ssid` is null | `termux-api` package or Termux:API app not installed | Optional feature. Device telemetry operates normally even if battery or Wi-Fi info is unavailable. |

---

## 📊 Interpreting Discovery Results

The Termux agent performs non-destructive TCP probing against candidate hosts:
- **Responsive Device**: A device whose IP accepted a TCP connection on at least one probed port (e.g. 80, 443, 22).
- **Evidence**: `TCP connection to 192.168.1.50:80 succeeded (SYN-ACK received).`
- **Defensive Intelligence**: On the backend, F.R.I.D.A.Y. enriches open ports with educational remediation guidance (e.g., advising HTTPS for port 80 or SSH for port 23).
- **Safety**: Unresponsive hosts are never reported as "offline", avoiding false assumptions. No credentials or exploits are ever transmitted.

