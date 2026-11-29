"""F.R.I.D.A.Y. Android Termux Network Discovery Agent package."""

from termux_agent.config import AgentConfig, load_config
from termux_agent.scope_guard import ScopeGuard, ScopeViolationError, TaskValidationError
from termux_agent.network_discovery import DiscoveryResult, DiscoveryFinding, NetworkDiscoveryEngine
from termux_agent.result_builder import ResultBuilder
from termux_agent.api_client import (
    TermuxApiClient,
    AgentApiError,
    AgentAuthError,
    AgentRevokedError,
    TaskNotFoundError,
    TaskConflictError,
    BackendUnavailableError,
)
from termux_agent.agent import TermuxDiscoveryAgent
from termux_agent.enroll import enroll_agent_interactive

__all__ = [
    "AgentConfig",
    "load_config",
    "ScopeGuard",
    "ScopeViolationError",
    "TaskValidationError",
    "DiscoveryResult",
    "DiscoveryFinding",
    "NetworkDiscoveryEngine",
    "ResultBuilder",
    "TermuxApiClient",
    "AgentApiError",
    "AgentAuthError",
    "AgentRevokedError",
    "TaskNotFoundError",
    "TaskConflictError",
    "BackendUnavailableError",
    "TermuxDiscoveryAgent",
    "enroll_agent_interactive",
]

