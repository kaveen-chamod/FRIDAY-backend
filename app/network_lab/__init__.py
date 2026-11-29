"""F.R.I.D.A.Y. Network Security Lab module.

Defensive local network monitoring, vulnerability assessment, and remediation planning.
"""

from app.network_lab.agent_registry import AgentRecord, AgentRegistry
from app.network_lab.report_generator import ReportGenerator
from app.network_lab.result_analyzer import ResultAnalyzer, ResultValidationError
from app.network_lab.router import (
    get_agent_registry,
    get_result_analyzer,
    get_task_manager,
    router as network_lab_router,
    set_network_lab_components,
)
from app.network_lab.schemas import (
    AgentHeartbeatRequest,
    AgentHeartbeatResponse,
    AgentRegistrationRequest,
    AgentRegistrationResponse,
    AgentStatusResponse,
    DeviceProfileResponse,
    FindingSchema,
    FindingSeverity,
    ScopeConfig,
    TaskCreateRequest,
    TaskResponse,
    TaskResultSubmissionRequest,
    TaskStatus,
    TaskType,
)
from app.network_lab.scope_validator import (
    ScopeValidationError,
    validate_cidr_block,
    validate_ip_address,
    validate_scope_targets,
)
from app.network_lab.task_manager import (
    TaskManager,
    TaskNotFoundError,
    TaskStateError,
)
from app.network_lab.vulnerability_intelligence import VulnerabilityIntelligence

__all__ = [
    "network_lab_router",
    "set_network_lab_components",
    "get_agent_registry",
    "get_task_manager",
    "get_result_analyzer",
    "AgentRegistry",
    "AgentRecord",
    "TaskManager",
    "TaskNotFoundError",
    "TaskStateError",
    "ResultAnalyzer",
    "ResultValidationError",
    "VulnerabilityIntelligence",
    "ReportGenerator",
    "ScopeValidationError",
    "validate_ip_address",
    "validate_cidr_block",
    "validate_scope_targets",
    "TaskType",
    "TaskStatus",
    "FindingSeverity",
    "ScopeConfig",
    "AgentRegistrationRequest",
    "AgentRegistrationResponse",
    "AgentHeartbeatRequest",
    "AgentHeartbeatResponse",
    "AgentStatusResponse",
    "TaskCreateRequest",
    "TaskResponse",
    "FindingSchema",
    "TaskResultSubmissionRequest",
    "DeviceProfileResponse",
]

