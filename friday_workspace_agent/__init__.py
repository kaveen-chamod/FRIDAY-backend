"""F.R.I.D.A.Y. Secure Local Workspace Agent.

Runs locally on Windows, connecting OUTBOUND via authenticated WSS to the cloud backend.
Enforces strict workspace containment, path safety, Category A/C protections, and
sandboxed test execution.
"""

from friday_workspace_agent.config import WorkspaceConfig
from friday_workspace_agent.client import WorkspaceAgentClient
from friday_workspace_agent.handlers import WorkspaceHandler
from friday_workspace_agent.protocol import redact_secrets, redact_dict, ReplayGuard
from friday_workspace_agent.startup import install_startup, uninstall_startup, is_startup_installed

# Alias for backward compatibility
WorkspaceAgentConfig = WorkspaceConfig

__all__ = [
    "WorkspaceConfig",
    "WorkspaceAgentConfig",
    "WorkspaceAgentClient",
    "WorkspaceHandler",
    "ReplayGuard",
    "redact_secrets",
    "redact_dict",
    "install_startup",
    "uninstall_startup",
    "is_startup_installed",
]
