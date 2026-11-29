# F.R.I.D.A.Y. — DEPLOYMENT READINESS CHECKLIST
## Production Cloud & Laptop Bridge Readiness Guide

- **System**: F.R.I.D.A.Y. (JarvisAI)
- **Target Environments**: Cloud Backend (Oracle Cloud, Render, VPS) + Laptop Workspace Agent (Windows 11 / Linux / macOS)
- **Status**: Production Ready

---

## 1. Environment Variables & Secret Configuration

To deploy F.R.I.D.A.Y. safely in production, create a secure `.env` on your deployment host (never check this into version control). The following environment variables must be configured:

### 1.1 Core Backend & Security
| Variable | Required? | Example / Format | Purpose |
|---|---|---|---|
| `FRIDAY_ENV` | Yes | `production` | Sets server environment profile |
| `API_BEARER_TOKEN` | Yes | `sk_live_...` (high-entropy string) | Required for REST API authentication |
| `FRIDAY_MASTER_PASSPHRASE` | Yes | `CorrectHorseBatteryStaple!987` | Required for Master Passphrase Gate approvals and rollbacks |
| `WORKSPACE_AGENT_TOKEN` | Yes | `ws_sec_...` (high-entropy string) | Shared token for authenticating Outbound WSS Laptop Agents |

### 1.2 AI & Intelligence Integrations
| Variable | Required? | Purpose |
|---|---|---|
| `GEMINI_API_KEY` | Yes | Powers conversational intelligence and `AICodeGenerator` |
| `OPENAI_API_KEY` | Optional | Fallback model provider if enabled |

### 1.3 Telegram Remote Gateway
| Variable | Required? | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Yes | Bot token obtained from `@BotFather` |
| `TELEGRAM_OWNER_ID` | Yes | Your numeric Telegram User ID (e.g., `123456789`) |

### 1.4 Database & Persistence
| Variable | Required? | Purpose |
|---|---|---|
| `SUPABASE_URL` | Optional | Supabase project endpoint for cloud state persistence |
| `SUPABASE_KEY` | Optional | Supabase service key |

---

## 2. Infrastructure & Reverse Proxy Configuration (WSS Support)

When deploying behind Nginx or Caddy, WebSockets (`/ws/*`) must be configured with proper connection upgrade headers:

### Nginx Example (`/etc/nginx/sites-available/friday`):
```nginx
server {
    server_name friday.yourdomain.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Crucial for Outbound Laptop WSS Agent connection
    location /ws/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }

    listen 443 ssl http2;
    ssl_certificate /etc/letsencrypt/live/friday.yourdomain.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/friday.yourdomain.com/privkey.pem;
}
```

---

## 3. Production Process Management (Systemd)

### Cloud Backend Service (`/etc/systemd/system/friday.service`):
```ini
[Unit]
Description=F.R.I.D.A.Y. AI Cloud Backend
After=network.target

[Service]
Type=simple
User=friday
WorkingDirectory=/home/friday/JarvisAI
EnvironmentFile=/home/friday/JarvisAI/.env
ExecStart=/home/friday/JarvisAI/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

---

## 4. Pre-Flight Healthcheck Matrix

Before opening traffic, verify these endpoints:

| Endpoint | Method | Expected Status | Purpose |
|---|---|---|---|
| `/health` | GET | `200 OK` | Confirms FastAPI app is running |
| `/api/self-coding/status` | GET | `200 OK` (with Bearer) | Confirms self-coding patch engine & git manager are online |
| `/api/self-coding/workspaces` | GET | `200 OK` (with Bearer) | Returns list of connected laptop agents |
| `/api/self-coding/ws/agent` | WSS | Handshake OK | Confirms WebSocket upgrade and agent connectivity |

---

## 5. Security Pre-Flight Audit Checklist
- [x] No Category A files (`core/security.py`, `core/confirm.py`, `core/path_guard.py`, `core/sandbox.py`) modified or exposed.
- [x] All `.env` and credential files excluded from Git (`.gitignore`).
- [x] Query-string token authentication completely eliminated; only headers allowed.
- [x] Master Passphrase configured with strong entropy (minimum 16 characters recommended).
- [x] Telegram bot locked exclusively to `TELEGRAM_OWNER_ID`.
- [x] PWA service worker caches only static assets, bypassing all dynamic endpoints.
- [x] Laptop workspace agent configured for outbound-only WSS.
