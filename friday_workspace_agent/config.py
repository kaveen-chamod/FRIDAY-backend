"""Configuration management for the F.R.I.D.A.Y. Windows Local Workspace Agent.

Reads workspace paths, cloud bridge URLs, authentication tokens, and limits
from environment variables or CLI arguments.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class WorkspaceConfig:
    """Runtime configuration for the workspace agent."""

    # Absolute path to the local JarvisAI repository root
    workspace_root: Path = field(
        default_factory=lambda: Path(
            os.getenv("FRIDAY_WORKSPACE_ROOT", str(Path(__file__).resolve().parent.parent))
        ).resolve()
    )

    # Cloud WebSocket bridge URL
    cloud_ws_url: str = field(
        default_factory=lambda: os.getenv(
            "FRIDAY_CLOUD_WS_URL", "ws://127.0.0.1:8000/api/self-coding/ws/agent"
        )
    )

    # Pre-shared agent authentication token
    agent_token: str = field(
        default_factory=lambda: os.getenv(
            "FRIDAY_WORKSPACE_AGENT_TOKEN", os.getenv("FRIDAY_API_TOKEN", "")
        )
    )

    # Workspace identifier (e.g. laptop_primary)
    workspace_id: str = field(
        default_factory=lambda: os.getenv("FRIDAY_WORKSPACE_ID", "laptop_primary")
    )

    # Operational timing
    heartbeat_interval: float = 15.0
    heartbeat_timeout: float = 45.0
    reconnect_delay: float = 3.0
    max_reconnect_delay: float = 30.0

    # Resource constraints
    max_file_read_bytes: int = 1_000_000  # 1 MB
    test_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("FRIDAY_WORKSPACE_TEST_TIMEOUT", "60.0"))
    )

    def validate(self) -> None:
        """Validates configuration parameters."""
        if not self.workspace_root.exists() or not self.workspace_root.is_dir():
            raise ValueError(f"Workspace root does not exist or is not a directory: {self.workspace_root}")

        if not self.cloud_ws_url.startswith(("ws://", "wss://")):
            raise ValueError(f"Invalid cloud WebSocket URL (must start with ws:// or wss://): {self.cloud_ws_url}")

        if not self.workspace_id.strip():
            raise ValueError("workspace_id cannot be empty")
