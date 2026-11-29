"""Interactive, secure agent enrollment CLI for F.R.I.D.A.Y. Android Termux Agent.

Prompts for API credentials and Master Passphrase interactively without echoing
to the console or exposing secrets in shell history or process arguments.
"""

from __future__ import annotations

import getpass
import json
import os
import stat
import sys
from pathlib import Path

import httpx


def enroll_agent_interactive(
    backend_url: str | None = None,
    agent_name: str | None = None,
    config_out: Path | str | None = None,
) -> dict[str, str]:
    """Interactively enroll a new agent using secure prompts."""
    print("==================================================")
    print("🛡️  F.R.I.D.A.Y. Network Lab — Agent Enrollment CLI")
    print("==================================================")

    if not backend_url:
        backend_url = input("F.R.I.D.A.Y. Backend URL (e.g. https://your-server.com): ").strip()
    backend_url = backend_url.rstrip("/")

    if not backend_url.lower().startswith("https://"):
        print("❌ Error: Backend URL must use HTTPS.", file=sys.stderr)
        sys.exit(1)

    if not agent_name:
        agent_name = input("Agent Name (alphanumeric, e.g. termux-pixel-01): ").strip()

    # Read sensitive credentials securely using getpass (hidden input, no shell history)
    api_token = getpass.getpass("F.R.I.D.A.Y. API Token: ").strip()
    if not api_token:
        print("❌ Error: API Token cannot be empty.", file=sys.stderr)
        sys.exit(1)

    master_passphrase = getpass.getpass("Master Passphrase: ")
    if not master_passphrase:
        print("❌ Error: Master Passphrase cannot be empty.", file=sys.stderr)
        sys.exit(1)

    print("\nConnecting to backend over HTTPS...")
    url = f"{backend_url}/api/network-lab/agents/register"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
        "User-Agent": "Friday-Agent-Enrollment/1.0",
    }
    payload = {
        "name": agent_name,
        "master_passphrase": master_passphrase,
    }

    try:
        with httpx.Client(verify=True, timeout=15.0) as client:
            resp = client.post(url, headers=headers, json=payload)
    except httpx.ConnectError as exc:
        print(f"❌ Connection error: Could not reach {backend_url} ({exc}).", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f"❌ Network error: {exc}", file=sys.stderr)
        sys.exit(1)

    if resp.status_code == 200:
        data = resp.json()
        agent_id = data["agent_id"]
        agent_secret = data["agent_secret"]
        print("✅ Agent enrolled successfully!")
        print(f"   Agent ID: {agent_id}")
        print(f"   Name:     {data.get('name', agent_name)}")

        # Save to config.json
        if config_out is None:
            config_out = Path("termux_agent/config.json")
        else:
            config_out = Path(config_out)

        config_data = {
            "backend_url": backend_url,
            "agent_id": agent_id,
            "agent_secret": agent_secret,
            "approved_cidrs": ["192.168.1.0/24"],
            "explicit_approved_ips": [],
            "allowed_ports": [80, 443, 22, 8080],
            "max_targets": 16,
            "max_concurrency": 5,
            "connect_timeout_seconds": 1.5,
            "poll_interval_seconds": 10.0,
            "heartbeat_interval_seconds": 30.0,
            "max_task_duration_seconds": 180.0,
            "enable_wifi_telemetry": False,
        }

        config_out.parent.mkdir(parents=True, exist_ok=True)
        with open(config_out, "w", encoding="utf-8") as f:
            json.dump(config_data, f, indent=2)

        # Set strict permissions on POSIX systems (chmod 600)
        if os.name == "posix":
            try:
                os.chmod(config_out, stat.S_IRUSR | stat.S_IWUSR)
                print(f"🔒 Set secure permissions on {config_out} (chmod 600).")
            except Exception as perm_exc:
                print(f"⚠️  Could not set file permissions: {perm_exc}")

        print(f"📁 Configuration written to {config_out}.")
        return {"agent_id": agent_id, "agent_secret": agent_secret}

    elif resp.status_code == 403:
        print("❌ Enrollment failed: Invalid Master Passphrase or authorization denied (HTTP 403).", file=sys.stderr)
        sys.exit(1)
    elif resp.status_code == 401:
        print("❌ Enrollment failed: Invalid API Token (HTTP 401).", file=sys.stderr)
        sys.exit(1)
    else:
        detail = resp.text[:200]
        print(f"❌ Enrollment failed (HTTP {resp.status_code}): {detail}", file=sys.stderr)
        sys.exit(1)


def main() -> None:
    enroll_agent_interactive()


if __name__ == "__main__":
    main()

