"""CLI Entry Point for F.R.I.D.A.Y. Windows Local Workspace Agent.

Parses arguments, manages startup installation/uninstallation, and starts the
outbound WebSocket bridge client.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

from friday_workspace_agent.client import WorkspaceAgentClient
from friday_workspace_agent.config import WorkspaceConfig
from friday_workspace_agent.handlers import WorkspaceHandler
from friday_workspace_agent.startup import install_startup, is_startup_installed, uninstall_startup

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

_LOG = logging.getLogger("friday.workspace_agent")


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="F.R.I.D.A.Y. Windows Local Workspace Agent - Outbound Cloud Bridge"
    )
    parser.add_argument(
        "--cloud-url",
        type=str,
        default=None,
        help="Cloud WebSocket URL (default: ws://127.0.0.1:8000/api/self-coding/ws/agent or FRIDAY_CLOUD_WS_URL)",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        default=None,
        help="Path to JarvisAI repository root (default: current repository root)",
    )
    parser.add_argument(
        "--workspace-id",
        type=str,
        default=None,
        help="Unique workspace identifier (default: laptop_primary)",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Workspace agent pre-shared authentication token",
    )
    parser.add_argument(
        "--install-startup",
        action="store_true",
        help="Install agent into Windows User Startup folder and exit",
    )
    parser.add_argument(
        "--uninstall-startup",
        action="store_true",
        help="Remove agent from Windows User Startup folder and exit",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print local workspace status and exit",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO)",
    )
    return parser


def main() -> int:
    parser = parse_args()
    args = parser.parse_args()

    setup_logging(args.log_level)

    # 1. Startup installation / uninstallation flags
    if args.install_startup:
        success, msg = install_startup()
        print(msg)
        return 0 if success else 1

    if args.uninstall_startup:
        success, msg = uninstall_startup()
        print(msg)
        return 0 if success else 1

    # 2. Build configuration
    cfg = WorkspaceConfig()
    if args.cloud_url:
        cfg.cloud_ws_url = args.cloud_url
    if args.workspace_root:
        cfg.workspace_root = args.workspace_root.resolve()
    if args.workspace_id:
        cfg.workspace_id = args.workspace_id
    if args.token:
        cfg.agent_token = args.token

    cfg.validate()

    # 3. Handle local status check
    if args.status:
        handler = WorkspaceHandler(cfg)
        status_info = handler.handle_status({})
        print("--- F.R.I.D.A.Y. Local Workspace Status ---")
        for k, v in status_info.items():
            print(f"  {k}: {v}")
        print(f"  startup_installed: {is_startup_installed()}")
        return 0

    # 4. Run agent client
    client = WorkspaceAgentClient(cfg)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _shutdown(sig_num: int, _frame: Any) -> None:
        _LOG.info("Received termination signal %s. Shutting down...", sig_num)
        loop.create_task(client.stop())

    if sys.platform != "win32":
        loop.add_signal_handler(signal.SIGINT, lambda: asyncio.create_task(client.stop()))
        loop.add_signal_handler(signal.SIGTERM, lambda: asyncio.create_task(client.stop()))
    else:
        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)

    try:
        loop.run_until_complete(client.run())
        return 0
    except KeyboardInterrupt:
        _LOG.info("Stopped by user interrupt.")
        return 0
    except Exception as exc:
        _LOG.exception("Fatal error in workspace agent: %s", exc)
        return 1
    finally:
        loop.close()


if __name__ == "__main__":
    sys.exit(main())
