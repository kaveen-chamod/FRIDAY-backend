"""F.R.I.D.A.Y. Android Termux Network Discovery Agent daemon.

Main lifecycle loop:
- Authenticates outbound via HTTPS
- Sends periodic heartbeats with optional Android device telemetry
- Polls for authorized Network Lab DISCOVERY tasks
- Enforces strict authoritative local scope
- Performs bounded non-root TCP discovery
- Submits structured findings back to F.R.I.D.A.Y.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from termux_agent.api_client import (
    AgentAuthError,
    AgentRevokedError,
    BackendUnavailableError,
    TaskConflictError,
    TaskNotFoundError,
    TermuxApiClient,
)
from termux_agent.config import AgentConfig, load_config
from termux_agent.network_discovery import DiscoveryResult, NetworkDiscoveryEngine
from termux_agent.result_builder import ResultBuilder
from termux_agent.scope_guard import ScopeGuard, ScopeViolationError, TaskValidationError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_LOG = logging.getLogger("friday.termux_agent")


def get_android_battery() -> float | None:
    """Read device battery percentage if termux-battery-status is available."""
    try:
        proc = subprocess.run(
            ["termux-battery-status"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            pct = data.get("percentage")
            if pct is not None:
                return float(pct)
    except Exception:
        pass
    return None


def get_android_wifi_ssid() -> str | None:
    """Read Wi-Fi SSID if termux-wifi-connectioninfo is available."""
    try:
        proc = subprocess.run(
            ["termux-wifi-connectioninfo"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            data = json.loads(proc.stdout)
            ssid = data.get("ssid")
            if ssid and ssid != "<unknown ssid>":
                return str(ssid).strip('"')
    except Exception:
        pass
    return None


def get_local_ip() -> str | None:
    """Get device primary outbound LAN IP without external calls."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except Exception:
        return None


class TermuxDiscoveryAgent:
    """Autonomous Android discovery daemon enforcing local authoritative boundaries."""

    def __init__(
        self,
        config: AgentConfig,
        api_client: TermuxApiClient | None = None,
        discovery_engine: NetworkDiscoveryEngine | None = None,
    ) -> None:
        self.config = config
        self.api_client = api_client or TermuxApiClient(config)
        self.scope_guard = ScopeGuard(config)
        self.discovery_engine = discovery_engine or NetworkDiscoveryEngine()
        self.result_builder = ResultBuilder(self.scope_guard)

        self.stop_event = threading.Event()
        self.executed_task_ids: set[str] = set()
        self.last_heartbeat_time = 0.0

    def stop(self) -> None:
        """Signal agent to halt gracefully."""
        self.stop_event.set()

    def send_heartbeat_safe(self, status: str = "IDLE") -> bool:
        """Collect local telemetry and transmit heartbeat to backend."""
        battery = get_android_battery()
        # Privacy-first: Wi-Fi SSID collection is disabled by default unless explicitly opted in
        wifi = get_android_wifi_ssid() if self.config.enable_wifi_telemetry else None
        local_ip = get_local_ip()

        try:
            res = self.api_client.send_heartbeat(
                status=status,
                ip_address=local_ip,
                battery_pct=battery,
                wifi_ssid=wifi,
            )
            self.last_heartbeat_time = time.monotonic()
            return bool(res.get("acknowledged", True))
        except AgentRevokedError:
            print("❌ Agent credentials revoked or invalid. Halting agent.")
            self.stop()
            return False
        except Exception as exc:
            _LOG.warning("Heartbeat transmission error: %s", exc)
            return False

    def process_task(self, task_data: dict[str, Any]) -> None:
        """Validate, execute, and report on an authorized discovery task."""
        task_id = str(task_data.get("task_id") or "unknown")

        # Duplicate task tracking
        if task_id in self.executed_task_ids:
            _LOG.warning("Task %s already executed by this agent. Skipping duplicate.", task_id)
            return

        print(f"Discovery task received: {task_id}")

        # 1. Authoritative local scope validation
        try:
            plan = self.scope_guard.validate_backend_task(task_data)
            print("Local scope validated")
        except (ScopeViolationError, TaskValidationError) as exc:
            print(f"❌ Task rejected by local scope guard: {exc}")
            # Report failure back to backend so task state transitions properly
            try:
                fail_submission = {
                    "status": "FAILED",
                    "error_message": f"Rejected by agent local scope guard: {exc}",
                    "devices_discovered": [],
                    "findings": [],
                    "raw_metadata": {"agent_rejected": True},
                }
                self.api_client.submit_task_results(task_id, fail_submission)
                self.executed_task_ids.add(task_id)
            except Exception as sub_exc:
                _LOG.warning("Could not submit rejection to backend: %s", sub_exc)
            return

        # 2. Update telemetry to SCANNING
        self.send_heartbeat_safe(status="SCANNING")

        # 3. Execute bounded TCP discovery
        discovery_res: DiscoveryResult = self.discovery_engine.run_discovery(
            plan=plan,
            stop_event=self.stop_event,
        )

        if discovery_res.cancelled:
            print(f"Discovery cancelled for task {task_id}")
        else:
            print(f"Discovery completed: found {len(discovery_res.responsive_devices)} responsive devices")

        # 4. Build and sanitize results
        try:
            submission = self.result_builder.build_submission(
                discovery_result=discovery_res,
                task_plan=plan,
            )
        except ScopeViolationError as exc:
            print(f"❌ Scope violation during result assembly: {exc}")
            submission = {
                "status": "FAILED",
                "error_message": f"Result assembly scope violation: {exc}",
                "devices_discovered": [],
                "findings": [],
            }

        # 5. Submit results
        try:
            res = self.api_client.submit_task_results(task_id, submission)
            print(f"Results submitted for task: {task_id}")
            self.executed_task_ids.add(task_id)
        except TaskConflictError:
            _LOG.warning("Task %s was already finalized on the backend.", task_id)
            self.executed_task_ids.add(task_id)
        except Exception as exc:
            _LOG.error("Failed to submit results for task %s: %s", task_id, exc)

        # 6. Reset telemetry to IDLE
        self.send_heartbeat_safe(status="IDLE")

    def run(self) -> None:
        """Main agent loop."""
        print("F.R.I.D.A.Y. Network Agent started")

        # Initial connection & authentication verification
        try:
            if not self.send_heartbeat_safe(status="STARTING"):
                print("❌ Initial heartbeat failed. Check credentials or backend connectivity.")
                return
            print("Backend connection established")
            print("Agent authenticated")
            print("Waiting for authorized tasks")
        except AgentRevokedError:
            print("❌ Agent credentials revoked or invalid.")
            return
        except Exception as exc:
            _LOG.error("Failed to connect to backend: %s", exc)
            return

        while not self.stop_event.is_set():
            now = time.monotonic()

            # Heartbeat check
            if now - self.last_heartbeat_time >= self.config.heartbeat_interval_seconds:
                self.send_heartbeat_safe(status="IDLE")

            # Poll for tasks
            try:
                task = self.api_client.poll_next_task()
                if task:
                    self.process_task(task)
            except AgentRevokedError:
                print("❌ Agent credentials revoked by backend. Stopping agent.")
                break
            except BackendUnavailableError:
                _LOG.warning("Network Lab is currently disabled on the backend. Retrying later...")
            except Exception as exc:
                _LOG.debug("Error while polling tasks: %s", exc)

            # Wait for poll interval (interruptible by stop_event)
            self.stop_event.wait(timeout=self.config.poll_interval_seconds)

        print("Agent stopped")


def main() -> None:
    """CLI entrypoint for running the Termux agent."""
    parser = argparse.ArgumentParser(description="F.R.I.D.A.Y. Android Termux Network Discovery Agent")
    parser.add_argument(
        "-c",
        "--config",
        type=str,
        default=None,
        help="Path to agent configuration JSON file (default: termux_agent/config.json).",
    )
    args = parser.parse_args()

    try:
        config = load_config(args.config)
    except Exception as exc:
        print(f"Error loading configuration: {exc}", file=sys.stderr)
        sys.exit(1)

    agent = TermuxDiscoveryAgent(config)

    def _sig_handler(sig: int, frame: Any) -> None:
        print("\nStopping agent...")
        agent.stop()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    agent.run()


if __name__ == "__main__":
    main()

