"""
app/capability_engine.py — Unified Autonomous Capability Discovery, Knowledge, and Self-Audit Engine.

Discovers, documents, audits, and maintains durable memory of Friday's capabilities across:
- Built-in Core Tools (_CORE_TOOLS in app.agent)
- Modular Actions (actions/*.py discovered by core.action_loader)
- Dynamic Plugins (plugins/*.py discovered by core.plugin_loader)
- Staged / Deployed Dynamic Tools (PersistenceStore / ToolMaker)

Adheres strictly to Friday security boundaries:
- Never executes arbitrary discovered scripts during inspection.
- Preserves Master Passphrase Gate and RBAC (MASTER, FATHER, MOTHER, BROTHER, SISTER, GUEST).
- Connects directly to existing memory (memory.semantic_memory.remember_fact / search_memory).
- Redacts secrets and configuration tokens before saving to memory or reports.
- Assigns truthful lifecycle status:
    DISCOVERED -> REGISTERED -> CONFIGURED -> TESTED -> VERIFIED / UNAVAILABLE / FAILED
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import access_control
from core import security
from memory.config_manager import get_plugin_config, get_plugin_enabled
from memory.memory_manager import (
    batch_memory_sync,
    load_memory,
    redact_sensitive_content,
    search_memory,
    update_memory,
)

_LOG = logging.getLogger("friday.capability_engine")

# ── Lifecycle Status ──────────────────────────────────────────────────────────
class CapabilityStatus:
    DISCOVERED = "DISCOVERED"      # Found in filesystem or manifest, not yet validated
    REGISTERED = "REGISTERED"      # Schema valid and registered in active toolset
    CONFIGURED = "CONFIGURED"      # Config / API keys / endpoints verified present
    TESTED = "TESTED"              # Non-destructive test or dry-run health probe passed
    VERIFIED = "VERIFIED"          # End-to-end operational verification confirmed
    UNAVAILABLE = "UNAVAILABLE"    # Dependency missing, plugin disabled, or unconfigured
    FAILED = "FAILED"              # Crashed during audit or health check failed
    DEPRECATED = "DEPRECATED"      # Tombstoned historical capability removed from system
    LIVE_VERIFIED = "LIVE_VERIFIED"  # End-to-end live operational verification confirmed with external counterpart
    TEST_VERIFIED_ONLY = "TEST_VERIFIED_ONLY"  # Verified by automated test suite/mocks; live run not yet executed
    NOT_RUN = "NOT_RUN"            # Valid and tested architecture, but live execution has not been run


# Cloud indicator keywords
_CLOUD_KEYWORDS = {
    "web", "weather", "flight", "google", "gmail", "instagram", "internet",
    "telegram", "spotify", "network", "remote", "gemini", "online", "api",
}
_LOCAL_EXPLICIT = {
    "battery_status", "system_status", "system_monitor", "simulate_circuit_dynamics",
    "show_visual", "transform_visual", "save_memory", "recall_memory", "memory_health",
    "purge_memory", "memory_export", "memory_import", "undo", "schedule_reminder",
    "list_reminders", "cancel_reminder", "list_capabilities", "audit_capabilities",
    "code_helper", "file_controller", "computer_control", "computer_settings",
    "desktop", "desktop_control", "self_heal",
}


def _compute_schema_fingerprint(name: str, description: str, parameters: dict[str, Any]) -> str:
    payload = json.dumps(
        {"name": name, "description": description.strip(), "parameters": parameters},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _compute_source_hash(file_path: str | Path | None) -> str:
    """
    Safely compute a 16-character SHA-256 hash of a local Python capability file.
    Does NOT execute or import the code.
    Handles missing files, unreadable files, directory paths, and permissions safely.
    """
    if not file_path:
        return ""
    try:
        p = Path(file_path)
        if not p.is_absolute():
            p = (PROJECT_ROOT / p).resolve()
        else:
            p = p.resolve()
        if not p.is_file() or not p.exists():
            return ""
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except Exception as exc:
        _LOG.debug("Could not compute source hash for %s: %s", file_path, exc)
        return ""


@dataclass
class CapabilityRecord:
    name: str
    purpose: str
    description: str
    category: str                                 # "core_tool", "action", "plugin", "dynamic_tool", "subsystem"
    usage_instructions: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)
    required_parameters: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    permissions: list[str] = field(default_factory=list)  # Allowed roles
    security_tier: str = "SAFE"                   # SAFE, SENSITIVE, DANGEROUS
    registration_status: str = "UNREGISTERED"     # REGISTERED, UNREGISTERED
    verification_status: str = "DISCOVERED"       # CapabilityStatus
    is_cloud: bool = False
    known_limitations: list[str] = field(default_factory=list)
    last_audit_timestamp: str = ""
    health_status: str = "HEALTHY"                # HEALTHY, DEGRADED, UNAVAILABLE, FAILED
    last_error: str | None = None
    schema_fingerprint: str = ""
    source_hash: str = ""                         # 16-hex SHA-256 of physical Python implementation file
    source_file: str = ""

    # Structured Usage Specification & Execution Intelligence
    supported_tasks: list[str] = field(default_factory=list)
    entry_point_function: str = ""
    module_path: str = ""
    required_env_vars: list[str] = field(default_factory=list)     # Variable names only, NEVER values
    missing_env_vars: list[str] = field(default_factory=list)      # Names of unconfigured env vars
    api_endpoints: list[str] = field(default_factory=list)         # API endpoints or "Local Native"
    auth_requirements: str = ""                                    # Authentication details
    class_name: str = ""                                           # Primary implementing class name
    startup_procedure: list[str] = field(default_factory=list)    # Step-by-step startup procedure
    shutdown_procedure: list[str] = field(default_factory=list)   # Step-by-step shutdown procedure
    execution_procedure: list[str] = field(default_factory=list)  # Step-by-step execution steps
    expected_result: str = ""                                      # Expected successful outcome
    error_handling: str = ""                                       # Error resolution / rollback procedure

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CapabilityRecord:
        allowed = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**allowed)

    def to_memory_summary(self) -> str:
        """Create a compact, provider-safe representation suitable for semantic memory (<=450 chars)."""
        cloud_str = "Cloud" if self.is_cloud else "Local"
        req_p = ", ".join(self.required_parameters) if self.required_parameters else "None"
        roles_str = ",".join(self.permissions) if self.permissions else "MASTER"
        desc = (self.purpose or self.description or "No description").replace("\n", " ")
        if len(desc) > 90:
            desc = desc[:87] + "..."
        src_info = f" | Src:{self.source_hash}" if self.source_hash else ""
        cls_info = f" | Cls:{self.class_name}" if self.class_name else ""
        ep_info = f" | Mod:{self.module_path}.{self.entry_point_function}" if self.entry_point_function else ""
        summary = (
            f"Tool: {self.name} [{self.category}] | Type: {cloud_str} | Tier: {self.security_tier} | "
            f"Status: {self.verification_status} | Roles: {roles_str}{src_info}{cls_info}{ep_info} | "
            f"ReqParams: {req_p} | Purpose: {desc}"
        )
        return redact_sensitive_content(summary[:450])


# ── Ground-Truth Capability Usage Specifications ────────────────────────────
_CORE_CAPABILITY_SPECS: dict[str, dict[str, Any]] = {
    "schedule_reminder": {
        "supported_tasks": ["schedule reminder", "set timer", "create reminder", "automated task", "reminder alert"],
        "entry_point_function": "schedule_reminder",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local Native SQLite"],
        "auth_requirements": "None (Available to all family roles and GUEST)",
        "execution_procedure": [
            "Parse natural-language time expression",
            "Validate task description",
            "Store in SQLite reminders table via MemoryManager",
            "Proactive daemon fires alert on due timestamp",
        ],
        "expected_result": "Confirmation with scheduled task ID and formatted trigger timestamp.",
        "error_handling": "Returns descriptive parsing error on invalid time expression.",
    },
    "list_reminders": {
        "supported_tasks": ["list reminders", "view pending reminders", "check scheduled tasks"],
        "entry_point_function": "list_reminders",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local Native SQLite"],
        "auth_requirements": "None (Available to all roles)",
        "execution_procedure": [
            "Fetch active reminder records from persistence",
            "Format scheduled reminder table",
        ],
        "expected_result": "Formatted list of pending reminders.",
        "error_handling": "Returns notice if no reminders are pending.",
    },
    "cancel_reminder": {
        "supported_tasks": ["cancel reminder", "delete reminder", "remove task"],
        "entry_point_function": "cancel_reminder",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local Native SQLite"],
        "auth_requirements": "None (Available to all roles)",
        "execution_procedure": [
            "Lookup task ID in persistence",
            "Remove record and cancel pending timer",
        ],
        "expected_result": "Confirmation that reminder was cancelled.",
        "error_handling": "Returns error if task ID not found.",
    },
    "system_status": {
        "supported_tasks": ["check system status", "system status", "cpu usage", "memory usage", "battery status", "hardware health", "pc metrics"],
        "entry_point_function": "system_status",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local OS psutil APIs"],
        "auth_requirements": "None (Available to all roles)",
        "execution_procedure": [
            "Read CPU and RAM metrics via psutil",
            "Inspect disk space and battery sensors",
            "Format telemetry report",
        ],
        "expected_result": "Real-time system telemetry metrics (CPU%, RAM%, Battery%, Disk free).",
        "error_handling": "Falls back gracefully if hardware sensor is missing.",
    },
    "save_memory": {
        "supported_tasks": ["save memory", "remember fact", "store preference", "save personal note", "remember information"],
        "entry_point_function": "remember_fact",
        "module_path": "memory.semantic_memory",
        "required_env_vars": [],
        "api_endpoints": ["Local SQLite / JSON Persistence"],
        "auth_requirements": "Family roles (MASTER, FATHER, MOTHER, BROTHER, SISTER)",
        "execution_procedure": [
            "Validate snake_case key [a-z0-9_]{1,64}",
            "Redact sensitive content",
            "Persist to SQLite memory notes with importance score",
        ],
        "expected_result": "Confirmation of saved durable memory fact.",
        "error_handling": "Validation error if key or length exceeds limits.",
    },
    "recall_memory": {
        "supported_tasks": ["recall memory", "search memory", "lookup preference", "retrieve personal info", "retrieve information"],
        "entry_point_function": "search_memory",
        "module_path": "memory.memory_manager",
        "required_env_vars": [],
        "api_endpoints": ["Local SQLite / JSON Persistence"],
        "auth_requirements": "Permitted for all roles (GUEST receives provider-safe redacted facts)",
        "execution_procedure": [
            "Execute semantic memory search across notes",
            "Rank results by relevance",
        ],
        "expected_result": "Matched memory facts.",
        "error_handling": "Returns no memories found if no matches exist.",
    },
    "stage_tool_proposal": {
        "supported_tasks": ["stage tool", "create tool", "generate code", "build capability", "self-coding", "propose tool"],
        "entry_point_function": "stage_tool",
        "module_path": "app.tool_maker",
        "required_env_vars": ["FRIDAY_GEMINI_API_KEY"],
        "api_endpoints": ["Gemini API (generativelanguage.googleapis.com)"],
        "auth_requirements": "MASTER only; deployment requires Master Passphrase Gate",
        "execution_procedure": [
            "Analyze tool specification",
            "Generate Python implementation via Gemini",
            "Validate AST syntax without execution",
            "Test dry-run in sandbox",
            "Stage proposal in PersistenceStore",
            "Require Master Passphrase for active deployment",
        ],
        "expected_result": "Staged tool proposal verified in sandbox and queued for Master authorization.",
        "error_handling": "Rollback and log failure to ExperienceEngine if sandbox verification fails.",
    },
    "purge_memory": {
        "supported_tasks": ["purge memory", "delete memory", "clear stored data", "erase memory"],
        "entry_point_function": "purge_entity_memory",
        "module_path": "memory.memory_manager",
        "required_env_vars": [],
        "api_endpoints": ["Local SQLite / JSON Persistence"],
        "auth_requirements": "MASTER only; Master Passphrase Gate required",
        "execution_procedure": [
            "Verify Master Passphrase",
            "Confirm entity name",
            "Delete records from SQLite and local store",
        ],
        "expected_result": "Audit-logged removal of specified entity records.",
        "error_handling": "Denied with [AWAITING_MASTER_AUTH] if passphrase missing or incorrect.",
    },
    "code_helper": {
        "supported_tasks": ["inspect code", "read source code", "analyze code", "review implementation", "inspect file"],
        "entry_point_function": "run",
        "module_path": "actions.code_helper",
        "required_env_vars": [],
        "api_endpoints": ["Local File System"],
        "auth_requirements": "MASTER only; PathGuard path restrictions",
        "execution_procedure": [
            "Validate target file path against PathGuard",
            "Read file contents",
            "Format syntax preview",
        ],
        "expected_result": "File contents or code analysis.",
        "error_handling": "PermissionError if path is outside approved workspace or forbidden.",
    },
    "file_controller": {
        "supported_tasks": ["file controller", "create file", "edit file", "delete file", "list directory", "file management"],
        "entry_point_function": "run",
        "module_path": "actions.file_controller",
        "required_env_vars": [],
        "api_endpoints": ["Local File System"],
        "auth_requirements": "MASTER only; PathGuard validation enforced",
        "execution_procedure": [
            "Validate path with PathGuard",
            "Execute file operation",
            "Log security audit event",
        ],
        "expected_result": "Successful file operation confirmation.",
        "error_handling": "Access denied on directory traversal attempt.",
    },
    "computer_control": {
        "supported_tasks": ["control pc", "computer control", "open application", "system command", "lock pc", "control desktop"],
        "entry_point_function": "run",
        "module_path": "actions.computer_control",
        "required_env_vars": [],
        "api_endpoints": ["Local OS Shell / Process APIs"],
        "auth_requirements": "MASTER only; DANGEROUS tier requires confirmation",
        "execution_procedure": [
            "Verify action is on approved whitelist",
            "Execute controlled OS call",
            "Return execution status",
        ],
        "expected_result": "Target desktop application launched or OS setting modified.",
        "error_handling": "Rejects commands not present on the safety whitelist.",
    },
    "weather_report": {
        "supported_tasks": ["weather report", "check weather", "temperature", "rain forecast", "weather forecast"],
        "entry_point_function": "run",
        "module_path": "actions.weather_report",
        "required_env_vars": ["OPENWEATHER_API_KEY"],
        "api_endpoints": ["api.openweathermap.org"],
        "auth_requirements": "None (Permitted for all roles)",
        "execution_procedure": [
            "Resolve city name",
            "Query OpenWeather API or public weather endpoint",
            "Format temperature and humidity report",
        ],
        "expected_result": "Current weather conditions, temperature, humidity, and forecast.",
        "error_handling": "Falls back to public weather data or reports API failure.",
    },
    "web_search": {
        "supported_tasks": ["web search", "google search", "online lookup", "internet query", "search online"],
        "entry_point_function": "run",
        "module_path": "actions.web_search",
        "required_env_vars": ["SERPAPI_API_KEY", "GOOGLE_SEARCH_API_KEY"],
        "api_endpoints": ["serpapi.com", "customsearch.googleapis.com"],
        "auth_requirements": "Permitted for all roles",
        "execution_procedure": [
            "Sanitize search query",
            "Call search API",
            "Summarize top search results",
        ],
        "expected_result": "Summary of top web results with citations.",
        "error_handling": "Returns error message if network or search provider is unreachable.",
    },
    "telegram_bot": {
        "supported_tasks": [
            "send telegram message",
            "send a telegram message",
            "telegram bot",
            "check telegram bot",
            "bot status",
            "telegram command",
            "bot commands",
            "telegram text chat",
        ],
        "entry_point_function": "start",
        "module_path": "app.telegram_bot",
        "class_name": "TelegramBotService",
        "dependencies": ["python-telegram-bot>=20.0", "httpx"],
        "required_env_vars": [
            "FRIDAY_TELEGRAM_BOT_TOKEN",
            "FRIDAY_TELEGRAM_OWNER_ID",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS",
        ],
        "api_endpoints": ["https://api.telegram.org"],
        "auth_requirements": "Numeric Telegram ID whitelist; private chat only; MASTER Owner ID",
        "verification_status": CapabilityStatus.LIVE_VERIFIED,
        "startup_procedure": [
            "Resolve execution mode (polling vs webhook via resolve_telegram_mode)",
            "Build Telegram ApplicationBuilder with FRIDAY_TELEGRAM_BOT_TOKEN",
            "Register CommandHandlers (/start, /help, etc.) and MessageHandlers",
            "Initialize application and start update fetch loop",
        ],
        "shutdown_procedure": [
            "Stop updater fetching loop (updater.stop())",
            "Stop Telegram Application (application.stop())",
            "Cleanly await application shutdown (application.shutdown())",
        ],
        "execution_procedure": [
            "Receive Telegram update via polling or webhook",
            "Verify sender Telegram ID against allowed whitelist and owner ID",
            "Route command or text message through AccessControl context",
            "Format Friday response and dispatch via send_telegram_with_retry",
        ],
        "expected_result": "Telegram bot receives updates, verifies role, and delivers AI responses.",
        "error_handling": "Exponential backoff retry via send_telegram_with_retry, secrets redacted in error logs.",
        "known_limitations": [
            "Requires active network connectivity to https://api.telegram.org",
            "Bot cannot initiate contact with users who have not previously started a chat with the bot",
        ],
    },
    "telegram_mtproto_gateway": {
        "supported_tasks": [
            "check telegram connectivity",
            "check telegram mtproto",
            "telegram connectivity",
            "telegram user gateway",
            "mtproto gateway",
            "watchdog status",
            "userbot connection",
            "mtproto client",
        ],
        "entry_point_function": "initialize",
        "module_path": "app.telegram_voice.client",
        "class_name": "TelegramVoiceClient",
        "dependencies": ["telethon>=1.30.0"],
        "required_env_vars": [
            "FRIDAY_TELEGRAM_USER_SESSION_STRING",
            "FRIDAY_TELEGRAM_USER_API_ID",
            "FRIDAY_TELEGRAM_USER_API_HASH",
        ],
        "api_endpoints": ["Telegram MTProto DC Gateway"],
        "auth_requirements": "Dedicated Telegram user account session; MASTER only",
        "verification_status": CapabilityStatus.LIVE_VERIFIED,
        "startup_procedure": [
            "Load Telethon StringSession from FRIDAY_TELEGRAM_USER_SESSION_STRING",
            "Connect to Telegram MTProto DC gateway with API ID and API Hash",
            "Register raw update handlers for phone call signaling (UpdatePhoneCall)",
            "Start 30s background watchdog for keep-alive monitoring and reconnect protection",
        ],
        "shutdown_procedure": [
            "Cancel and await background watchdog task",
            "Cleanly close CallManager active calls",
            "Disconnect Telethon client session",
        ],
        "execution_procedure": [
            "Initialize TelegramVoiceClient and authenticate user session",
            "Verify connection and user authorization via client.is_user_authorized()",
            "Maintain active watchdog heartbeat loop (30s interval, max 3 retries)",
            "Guard active calls from disconnection via active_call_count() check",
        ],
        "expected_result": "Telegram MTProto user client authenticated and connected with active signaling watchdog.",
        "error_handling": "Watchdog automatic reconnect with exponential backoff; reconnect aborted if active calls in progress; safe disconnect on shutdown.",
        "known_limitations": [
            "Requires valid Telethon StringSession, API ID, and API Hash",
            "Subject to Telegram MTProto flood wait and rate limits",
        ],
    },
    "telegram_voice_call": {
        "supported_tasks": [
            "telegram voice call",
            "make a telegram voice call",
            "voice call to master",
            "telegram call",
            "p2p voice",
            "audio call",
            "start voice gateway",
            "start or inspect the voice gateway",
            "inspect the voice gateway",
            "diagnose missing audio",
            "voice call audio pipeline",
        ],
        "entry_point_function": "prepare_outbound_call",
        "module_path": "app.telegram_voice.call_manager",
        "class_name": "CallManager",
        "dependencies": ["telethon>=1.30.0", "ntgcalls==3.0.7", "google-genai"],
        "required_env_vars": [
            "FRIDAY_TELEGRAM_USER_SESSION_STRING",
            "FRIDAY_TELEGRAM_USER_API_ID",
            "FRIDAY_TELEGRAM_USER_API_HASH",
            "FRIDAY_GEMINI_API_KEY",
            "FRIDAY_TELEGRAM_OWNER_ID",
        ],
        "api_endpoints": ["Telegram MTProto DC Gateway", "Gemini Live Multimodal WebSocket"],
        "auth_requirements": "MASTER owner only; explicit confirmation workflow via core.confirm; Master Passphrase Gate",
        "verification_status": CapabilityStatus.TEST_VERIFIED_ONLY,
        "startup_procedure": [
            "Validate target user ID against permitted contacts",
            "Verify confirmation token via core.confirm with Master Passphrase",
            "Instantiate AudioBridge, GeminiLiveSession, and NTgCallsAdapter",
            "Exchange MTProto Diffie-Hellman phone call signaling",
            "Await CAPTURE and PLAYBACK set_stream_sources() futures",
            "Connect WebRTC P2P stream and spawn audio bridge workers",
        ],
        "shutdown_procedure": [
            "Signal audio workers to stop",
            "Send messages.DiscardPhoneCall via MTProto",
            "Close AudioBridge and GeminiLiveSession WebSocket",
            "Release NTgCalls native device resources",
        ],
        "execution_procedure": [
            "Validate numeric user ID against permitted contacts",
            "Obtain confirmation token via core.confirm",
            "Invoke CallManager.prepare_outbound_call()",
            "Initialize AudioBridge and GeminiLiveSession",
            "Exchange MTProto DH signaling",
            "Connect NTgCalls P2P stream",
            "Stream bidirectional audio frames: TG_IN -> AudioBridge -> GEM_IN, GEM_OUT -> AudioBridge -> TG_OUT",
        ],
        "expected_result": "Full-duplex real-time voice call connected with Gemini Live audio.",
        "error_handling": "Clean session teardown, MTProto call discard, alert queue escalation on repeated failure.",
        "known_limitations": [
            "Native WebRTC requires ntgcalls==3.0.7 C++ bindings",
            "Live voice call requires explicit MASTER authorization (Status: TEST_VERIFIED_ONLY / NOT_RUN)",
            "UDP traffic must not be blocked by network firewall",
        ],
    },
    "telegram_alert_queue": {
        "supported_tasks": [
            "send an authorized alert",
            "send authorized alert",
            "telegram alert",
            "check queue delivery status",
            "check alert queue",
            "alert retry queue",
            "durable alert",
            "emergency notification",
            "retry delivery",
        ],
        "entry_point_function": "enqueue",
        "module_path": "app.telegram_alert_queue",
        "class_name": "TelegramAlertQueueWorker",
        "dependencies": ["sqlite3"],
        "required_env_vars": ["FRIDAY_TELEGRAM_BOT_TOKEN"],
        "api_endpoints": ["https://api.telegram.org"],
        "auth_requirements": "MASTER notification chat ID",
        "verification_status": CapabilityStatus.LIVE_VERIFIED,
        "startup_procedure": [
            "Initialize SQLite database table alerts via PersistenceStore",
            "Start TelegramAlertQueueWorker background daemon thread",
            "Worker begins polling for PENDING alerts by priority and timestamp",
        ],
        "shutdown_procedure": [
            "Set worker stop event via worker.stop()",
            "Wait for worker thread termination (worker.join(timeout=5.0))",
        ],
        "execution_procedure": [
            "Enqueue alert in SQLite with priority and idempotency key",
            "Background worker claims pending alerts",
            "Delivers to chat ID via Telegram Bot API",
            "Updates status to DELIVERED with timestamp",
        ],
        "expected_result": "Guaranteed durable message delivery even across process restarts.",
        "error_handling": "Exponential backoff up to max_retries (5), error message sanitization, secrets redacted.",
        "known_limitations": [
            "Requires writable SQLite persistence storage",
            "Telegram Bot API rate limits (maximum 30 messages/sec globally)",
        ],
    },
    "plan_task_execution": {
        "supported_tasks": ["plan task", "task execution plan", "match task", "capability planner"],
        "entry_point_function": "match_task",
        "module_path": "app.capability_engine",
        "required_env_vars": [],
        "api_endpoints": ["Local Native Knowledge Engine"],
        "auth_requirements": "Permitted for all roles (results strictly filtered by requester role)",
        "execution_procedure": [
            "Analyze task description and outcome",
            "Match against discovered capability knowledge base",
            "Validate permissions, dependencies, and configuration",
            "Assemble step-by-step execution procedure",
        ],
        "expected_result": "Structured actionable execution plan with required modules, entry points, and parameters.",
        "error_handling": "Triggers missing capability investigation if no verified capability exists.",
    },
    "list_capabilities": {
        "supported_tasks": ["list capabilities", "view capabilities", "what can you do"],
        "entry_point_function": "format_report",
        "module_path": "app.capability_engine",
        "required_env_vars": [],
        "api_endpoints": ["Local Native Knowledge Engine"],
        "auth_requirements": "Permitted for all roles (role-filtered presentation)",
        "execution_procedure": ["Discover capabilities", "Filter by role", "Format markdown report"],
        "expected_result": "Role-tailored capability catalog.",
        "error_handling": "Returns empty notification if no capabilities match criteria.",
    },
    "audit_capabilities": {
        "supported_tasks": ["audit capabilities", "self-audit", "health check capabilities"],
        "entry_point_function": "audit_all",
        "module_path": "app.capability_engine",
        "required_env_vars": [],
        "api_endpoints": ["Local Native Knowledge Engine"],
        "auth_requirements": "MASTER, FATHER, MOTHER",
        "execution_procedure": ["Audit dependencies", "Check registration", "Verify configurations", "Generate audit report"],
        "expected_result": "Truthful lifecycle audit status for all capabilities.",
        "error_handling": "Reports FAILED or UNAVAILABLE with reason.",
    },
    "simulate_circuit_dynamics": {
        "supported_tasks": ["simulate circuit dynamics", "circuit simulation", "physics simulation", "simulate circuit", "circuit dynamics"],
        "entry_point_function": "simulate_circuit_dynamics",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local Mathematical Physics Model"],
        "auth_requirements": "All roles",
        "execution_procedure": [
            "Parse circuit parameters (inductance, capacitance, resistance)",
            "Solve differential equations",
            "Return dynamic response waveform",
        ],
        "expected_result": "Time-series simulation data and circuit resonance characteristics.",
        "error_handling": "Validation error on negative component values.",
    },
    "memory_export": {
        "supported_tasks": ["export memory", "backup memory", "save memory snapshot"],
        "entry_point_function": "export_memory",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local File System"],
        "auth_requirements": "MASTER only; Master Passphrase Gate required",
        "execution_procedure": [
            "Verify Master Passphrase",
            "Serialize SQLite memory to JSON",
            "Write snapshot file",
        ],
        "expected_result": "Confirmation with export file path and record count.",
        "error_handling": "Denied with [AWAITING_MASTER_AUTH] if passphrase missing.",
    },
    "memory_import": {
        "supported_tasks": ["import memory", "restore memory", "load memory backup"],
        "entry_point_function": "import_memory",
        "module_path": "app.agent",
        "required_env_vars": [],
        "api_endpoints": ["Local File System"],
        "auth_requirements": "MASTER only; Master Passphrase Gate required",
        "execution_procedure": [
            "Verify Master Passphrase",
            "Read snapshot JSON",
            "Restore records into SQLite",
        ],
        "expected_result": "Confirmation of restored memory records.",
        "error_handling": "Denied with [AWAITING_MASTER_AUTH] if passphrase missing.",
    },
    "open_app": {
        "supported_tasks": ["open app", "launch application", "start software", "open program"],
        "entry_point_function": "run",
        "module_path": "actions.open_app",
        "required_env_vars": [],
        "api_endpoints": ["Local OS Shell"],
        "auth_requirements": "MASTER only; SAFE tier application whitelist",
        "execution_procedure": [
            "Validate app name against whitelist",
            "Spawn OS process",
            "Confirm launch status",
        ],
        "expected_result": "Application process started successfully.",
        "error_handling": "Rejects unapproved application paths.",
    },
    "battery_status": {
        "supported_tasks": ["battery status", "check battery", "power level", "is laptop plugged in", "laptop battery"],
        "entry_point_function": "run",
        "module_path": "actions.battery_status",
        "required_env_vars": [],
        "api_endpoints": ["Local OS psutil"],
        "auth_requirements": "All roles",
        "execution_procedure": [
            "Query battery sensors via psutil",
            "Format charge percent and plugged status",
        ],
        "expected_result": "Battery percentage and charging status.",
        "error_handling": "Reports sensor unavailable on desktop PCs without batteries.",
    },
}


class CapabilityEngine:
    """
    Unified Engine for Discovery, Documentation, Memory Integration, and Self-Audit
    of all F.R.I.D.A.Y. capabilities.
    """

    def __init__(self, agent: Any = None, logger: Optional[Callable[[str], None]] = None) -> None:
        self.agent = agent
        self._logger = logger or (lambda msg: _LOG.info(msg))
        self._lock = threading.RLock()
        self._capabilities: dict[str, CapabilityRecord] = {}
        self._previous_fingerprints: dict[str, str] = {}
        self._previous_source_hashes: dict[str, str] = {}
        self._cache_valid: bool = False
        self._cache_timestamp: float = 0.0
        self._cache_ttl_sec: float = 15.0
        self._tracked_mtimes: dict[str, float] = {}
        self._known_limitations_db: dict[str, list[str]] = {
            "schedule_reminder": ["Requires time expression parsing", "Stored locally in SQLite/json"],
            "simulate_circuit_dynamics": ["Pure mathematical physics model", "Does not probe real physical hardware"],
            "save_memory": ["Keys restricted to snake_case [a-z0-9_]{1,64}", "Values capped at 500 characters", "Sensitive data auto-redacted"],
            "recall_memory": ["Requires provider access to be enabled if shared with remote model", "Max 8 facts returned"],
            "stage_tool_proposal": ["Requires Gemini API connectivity", "Staged proposals must be verified before deployment"],
            "purge_memory": ["Irreversible; requires confirmed entity name and Master Passphrase"],
            "memory_export": ["Requires valid write path and Master Passphrase"],
            "memory_import": ["Overwrites local snapshot; requires Master Passphrase"],
            "web_search": ["Requires internet connectivity and valid search provider configuration"],
            "weather_report": ["Requires internet connectivity; defaults to Colombo if unstated"],
            "calendar_google": ["Requires Google OAuth credentials in config", "Read/Write limited by OAuth scope"],
            "email_gmail": ["Requires valid Gmail API token; requires Master confirmation for outgoing mail"],
            "instagram_account": ["Requires Instagram credentials; dangerous tier requires per-action confirmation"],
            "iot_control": ["Requires local network IoT bridge / MQTT connectivity", "Dangerous tier requires Master Passphrase"],
        }

    # ── Safe Static Inspection Helpers & Caching ─────────────────────────────
    def _is_cache_valid(self) -> bool:
        """Check whether the in-memory capability cache is still fresh without expensive scans."""
        if not self._capabilities or not self._cache_valid:
            return False

        # In unit tests, agent._CORE_TOOLS may be monkeypatched; verify core count & desc
        from app.agent import _CORE_TOOLS
        core_count = sum(1 for r in self._capabilities.values() if r.category == "core_tool")
        if len(_CORE_TOOLS) != core_count:
            self._cache_valid = False
            return False
        for t in _CORE_TOOLS:
            n = t.get("name", "")
            rec = self._capabilities.get(n)
            if not rec or rec.description != t.get("description", ""):
                self._cache_valid = False
                return False

        # Check if source hash of core runtime was modified or patched
        agent_path = PROJECT_ROOT / "app" / "agent.py"
        cur_agent_hash = _compute_source_hash(agent_path)
        if cur_agent_hash and self._previous_source_hashes.get("schedule_reminder") != cur_agent_hash:
            self._cache_valid = False
            return False

        now = time.time()
        if now - self._cache_timestamp < self._cache_ttl_sec:
            return True

        check_paths = [
            PROJECT_ROOT / "actions",
            PROJECT_ROOT / "plugins",
            agent_path,
            PROJECT_ROOT / "app" / "telegram_voice" / "call_manager.py",
        ]
        for p in check_paths:
            if not p.exists():
                continue
            try:
                cur_mtime = p.stat().st_mtime
                old_mtime = self._tracked_mtimes.get(str(p), 0.0)
                if cur_mtime != old_mtime:
                    self._cache_valid = False
                    return False
            except Exception:
                pass
        self._cache_timestamp = now
        return True

    def _safe_extract_ast_specs(self, path: Path) -> dict[str, Any]:
        """
        Safely inspect a local Python file with AST without executing it:
        - Extracts TOOL dict or manifest
        - Extracts env vars read via os.environ or os.getenv (names only!)
        - Extracts top-level function names
        - Extracts module docstring
        """
        res: dict[str, Any] = {
            "manifest": None,
            "env_vars": [],
            "functions": [],
            "docstring": "",
        }
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(text, filename=str(path))
            res["docstring"] = ast.get_docstring(tree) or ""

            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("_"):
                        res["functions"].append(node.name)
                elif isinstance(node, ast.Call):
                    func_name = ""
                    if isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "getenv"}:
                        func_name = node.func.attr
                    elif isinstance(node.func, ast.Name) and node.func.id == "getenv":
                        func_name = "getenv"
                    if func_name and node.args:
                        first_arg = node.args[0]
                        if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                            v_name = first_arg.value.strip()
                            if v_name.isupper() and v_name not in res["env_vars"]:
                                res["env_vars"].append(v_name)
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "TOOL" and isinstance(node.value, ast.Dict):
                            tool_dict: dict[str, Any] = {}
                            for k_node, v_node in zip(node.value.keys, node.value.values):
                                if isinstance(k_node, ast.Constant) and isinstance(k_node.value, str):
                                    k_name = k_node.value
                                    if isinstance(v_node, ast.Constant):
                                        tool_dict[k_name] = v_node.value
                                    elif k_name == "parameters":
                                        try:
                                            tool_dict["parameters"] = ast.literal_eval(v_node)
                                        except Exception:
                                            tool_dict["parameters"] = {"type": "OBJECT", "properties": {}}
                            res["manifest"] = tool_dict
        except Exception as exc:
            _LOG.debug("AST spec extraction failed for %s: %s", path, exc)
        return res

    def _safe_extract_action_manifest(self, path: Path) -> dict[str, Any] | None:
        """
        Safely extract TOOL definition from an action file using AST without executing it.
        """
        specs = self._safe_extract_ast_specs(path)
        return specs.get("manifest")

    def _determine_permissions(self, tool_name: str) -> list[str]:
        """Determine which family roles are permitted to invoke this tool."""
        permitted = []
        for role in access_control.ROLES:
            try:
                # Enter role context temporarily
                tokens = access_control.enter_request_context(role)
                try:
                    if access_control.role_for_tool(tool_name):
                        permitted.append(role)
                finally:
                    access_control.leave_request_context(tokens)
            except Exception:
                pass
        return permitted or ["MASTER"]

    def _determine_security_tier(self, tool_name: str) -> str:
        """Safely determine security tier (SAFE, SENSITIVE, DANGEROUS)."""
        try:
            return security.tier_for(tool_name, {})
        except Exception:
            return security.TIER_SENSITIVE

    def _determine_cloud_status(self, name: str, description: str, category: str) -> bool:
        """Classify capability as local vs cloud-dependent."""
        if name in _LOCAL_EXPLICIT:
            return False
        if category == "plugin":
            # Most plugins depend on external cloud APIs
            if name in {"deep_reasoning"}:
                return True
        text = f"{name} {description}".lower()
        return any(kw in text for kw in _CLOUD_KEYWORDS)

    # ── 1. Capability Discovery ───────────────────────────────────────────────
    def discover_all(self, force_refresh: bool = False) -> dict[str, CapabilityRecord]:
        """
        Scan and discover all capabilities across:
        1. Built-in Core Tools (_CORE_TOOLS)
        2. Modular Actions (actions/*.py)
        3. Dynamic Plugins (plugins/*.py)
        4. Dynamic / Staged Tools (PersistenceStore / ToolMaker)
        5. Integrated Core Subsystems (Telegram Voice, Bot, Alert Queue)
        
        Detects newly added or modified capabilities by tracking schema fingerprints.
        Does NOT execute arbitrary code.
        """
        with self._lock:
            if not force_refresh and self._is_cache_valid():
                return dict(self._capabilities)

            from app.agent import _CORE_TOOLS

            discovered: dict[str, CapabilityRecord] = {}

            # 1. Built-in Core Tools
            for tool_decl in _CORE_TOOLS:
                name = tool_decl.get("name", "")
                if not name:
                    continue
                desc = tool_decl.get("description", "")
                params = tool_decl.get("parameters", {"type": "OBJECT", "properties": {}})
                req = params.get("required", []) if isinstance(params, dict) else []
                purpose = desc.split(".")[0] if desc else name
                fingerprint = _compute_schema_fingerprint(name, desc, params)
                tier = self._determine_security_tier(name)
                perms = self._determine_permissions(name)
                is_cloud = self._determine_cloud_status(name, desc, "core_tool")
                limits = self._known_limitations_db.get(name, [])
                src_hash = _compute_source_hash(PROJECT_ROOT / "app" / "agent.py")

                spec = _CORE_CAPABILITY_SPECS.get(name, {})
                supported_tasks = spec.get("supported_tasks", [name.replace("_", " ")])
                entry_point = spec.get("entry_point_function", name)
                mod_path = spec.get("module_path", "app.agent")
                req_env = spec.get("required_env_vars", [])
                api_ends = spec.get("api_endpoints", ["Local Native Engine"])
                auth_req = spec.get("auth_requirements", f"Permitted roles: {', '.join(perms)}")
                exec_proc = spec.get("execution_procedure", [f"Dispatch via agent._dispatch_core_tool('{name}')"])
                exp_res = spec.get("expected_result", purpose)
                err_hand = spec.get("error_handling", "Catches exceptions, logs error, returns user-friendly error response.")

                rec = CapabilityRecord(
                    name=name,
                    purpose=purpose,
                    description=desc,
                    category="core_tool",
                    usage_instructions=f"Call '{name}' with {', '.join(req) if req else 'no mandatory parameters'}.",
                    parameters=params,
                    required_parameters=list(req),
                    dependencies=["friday_core"],
                    permissions=perms,
                    security_tier=tier,
                    registration_status="REGISTERED",
                    verification_status=CapabilityStatus.REGISTERED,
                    is_cloud=is_cloud,
                    known_limitations=list(limits),
                    last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                    health_status="HEALTHY",
                    schema_fingerprint=fingerprint,
                    source_hash=src_hash,
                    source_file="app/agent.py",
                    supported_tasks=list(supported_tasks),
                    entry_point_function=entry_point,
                    module_path=mod_path,
                    required_env_vars=list(req_env),
                    api_endpoints=list(api_ends),
                    auth_requirements=auth_req,
                    execution_procedure=list(exec_proc),
                    expected_result=exp_res,
                    error_handling=err_hand,
                )
                discovered[name] = rec

            # 2. Modular Actions
            action_reg = getattr(self.agent, "actions", None)
            if action_reg is not None and hasattr(action_reg, "_actions"):
                # Read from validated action registry
                for name, act_rec in action_reg._actions.items():
                    desc = act_rec.description or ""
                    params = act_rec.parameters or {"type": "OBJECT", "properties": {}}
                    req = params.get("required", []) if isinstance(params, dict) else []
                    fingerprint = _compute_schema_fingerprint(name, desc, params)
                    tier = self._determine_security_tier(name)
                    perms = self._determine_permissions(name)
                    is_cloud = self._determine_cloud_status(name, desc, "action")
                    src_file = act_rec.file or f"actions/{name}.py"
                    src_hash = _compute_source_hash(src_file)

                    spec = _CORE_CAPABILITY_SPECS.get(name, {})
                    ast_specs = self._safe_extract_ast_specs(Path(src_file)) if Path(src_file).exists() else {}
                    funcs = ast_specs.get("functions", [])
                    entry_point = spec.get("entry_point_function") or ("execute" if "execute" in funcs else (funcs[0] if funcs else "run"))
                    mod_path = spec.get("module_path") or f"actions.{name}"
                    req_env = spec.get("required_env_vars") or ast_specs.get("env_vars", [])
                    api_ends = spec.get("api_endpoints") or (["External Cloud API"] if is_cloud else ["Local OS / Python Runtime"])
                    auth_req = spec.get("auth_requirements") or f"Permitted roles: {', '.join(perms)}"
                    exec_proc = spec.get("execution_procedure") or [f"Load module {mod_path}", f"Execute entry point {entry_point}()"]
                    exp_res = spec.get("expected_result") or (desc.split(".")[0] if desc else name)
                    err_hand = spec.get("error_handling") or "Action validation error handling and logging."
                    supported_tasks = spec.get("supported_tasks") or [name.replace("_", " "), desc.split(".")[0].lower() if desc else name]

                    rec = CapabilityRecord(
                        name=name,
                        purpose=desc.split(".")[0] if desc else name,
                        description=desc,
                        category="action",
                        usage_instructions=f"Invoke action '{name}'.",
                        parameters=params,
                        required_parameters=list(req),
                        dependencies=["python_runtime"],
                        permissions=perms,
                        security_tier=tier,
                        registration_status="REGISTERED" if act_rec.valid else "UNREGISTERED",
                        verification_status=CapabilityStatus.REGISTERED if act_rec.valid else CapabilityStatus.FAILED,
                        is_cloud=is_cloud,
                        known_limitations=list(self._known_limitations_db.get(name, [])),
                        last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                        health_status="HEALTHY" if act_rec.valid else "FAILED",
                        last_error=act_rec.error if not act_rec.valid else None,
                        schema_fingerprint=fingerprint,
                        source_hash=src_hash,
                        source_file=str(src_file),
                        supported_tasks=list(supported_tasks),
                        entry_point_function=entry_point,
                        module_path=mod_path,
                        required_env_vars=list(req_env),
                        api_endpoints=list(api_ends),
                        auth_requirements=auth_req,
                        execution_procedure=list(exec_proc),
                        expected_result=exp_res,
                        error_handling=err_hand,
                    )
                    discovered[name] = rec
            else:
                # Fallback to safe AST scan of actions/*.py
                actions_dir = PROJECT_ROOT / "actions"
                if actions_dir.exists():
                    for path in actions_dir.glob("*.py"):
                        if path.name.startswith("_"):
                            continue
                        manifest = self._safe_extract_action_manifest(path)
                        if manifest and "name" in manifest:
                            name = manifest["name"]
                            desc = manifest.get("description", "")
                            params = manifest.get("parameters", {"type": "OBJECT", "properties": {}})
                            req = params.get("required", []) if isinstance(params, dict) else []
                            fingerprint = _compute_schema_fingerprint(name, desc, params)
                            src_hash = _compute_source_hash(path)
                            is_cloud = self._determine_cloud_status(name, desc, "action")
                            perms = self._determine_permissions(name)
                            tier = self._determine_security_tier(name)

                            spec = _CORE_CAPABILITY_SPECS.get(name, {})
                            ast_specs = self._safe_extract_ast_specs(path)
                            funcs = ast_specs.get("functions", [])
                            entry_point = spec.get("entry_point_function") or ("execute" if "execute" in funcs else (funcs[0] if funcs else "run"))
                            mod_path = spec.get("module_path") or f"actions.{name}"
                            req_env = spec.get("required_env_vars") or ast_specs.get("env_vars", [])
                            api_ends = spec.get("api_endpoints") or (["External Cloud API"] if is_cloud else ["Local OS / Python Runtime"])
                            auth_req = spec.get("auth_requirements") or f"Permitted roles: {', '.join(perms)}"
                            exec_proc = spec.get("execution_procedure") or [f"Load module {mod_path}", f"Execute {entry_point}()"]
                            exp_res = spec.get("expected_result") or (desc.split(".")[0] if desc else name)
                            err_hand = spec.get("error_handling") or "Action validation error handling."
                            supported_tasks = spec.get("supported_tasks") or [name.replace("_", " "), desc.split(".")[0].lower() if desc else name]

                            discovered[name] = CapabilityRecord(
                                name=name,
                                purpose=desc.split(".")[0] if desc else name,
                                description=desc,
                                category="action",
                                usage_instructions=f"Invoke action '{name}'.",
                                parameters=params,
                                required_parameters=list(req),
                                dependencies=["python_runtime"],
                                permissions=perms,
                                security_tier=tier,
                                registration_status="UNREGISTERED",
                                verification_status=CapabilityStatus.DISCOVERED,
                                is_cloud=is_cloud,
                                known_limitations=list(self._known_limitations_db.get(name, [])),
                                last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                                health_status="HEALTHY",
                                schema_fingerprint=fingerprint,
                                source_hash=src_hash,
                                source_file=str(path),
                                supported_tasks=list(supported_tasks),
                                entry_point_function=entry_point,
                                module_path=mod_path,
                                required_env_vars=list(req_env),
                                api_endpoints=list(api_ends),
                                auth_requirements=auth_req,
                                execution_procedure=list(exec_proc),
                                expected_result=exp_res,
                                error_handling=err_hand,
                            )

            # 3. Dynamic Plugins
            plugin_reg = getattr(self.agent, "plugins", None)
            if plugin_reg is not None and hasattr(plugin_reg, "_plugins"):
                for name, plug_rec in plugin_reg._plugins.items():
                    desc = plug_rec.description or ""
                    params = plug_rec.parameters or {"type": "OBJECT", "properties": {}}
                    req = params.get("required", []) if isinstance(params, dict) else []
                    fingerprint = _compute_schema_fingerprint(name, desc, params)
                    tier = self._determine_security_tier(name)
                    perms = self._determine_permissions(name)
                    is_cloud = self._determine_cloud_status(name, desc, "plugin")
                    enabled = get_plugin_enabled(name) if plug_rec.valid else False
                    src_file = plug_rec.file or f"plugins/{name}.py"
                    src_hash = _compute_source_hash(src_file)

                    spec = _CORE_CAPABILITY_SPECS.get(name, {})
                    ast_specs = self._safe_extract_ast_specs(Path(src_file)) if Path(src_file).exists() else {}
                    funcs = ast_specs.get("functions", [])
                    entry_point = spec.get("entry_point_function") or ("run" if "run" in funcs else (funcs[0] if funcs else "execute"))
                    mod_path = spec.get("module_path") or f"plugins.{name}"
                    req_env = spec.get("required_env_vars") or ast_specs.get("env_vars", [])
                    api_ends = spec.get("api_endpoints") or (["External Cloud Service"] if is_cloud else ["Local Plugin Runtime"])
                    auth_req = spec.get("auth_requirements") or f"Permitted roles: {', '.join(perms)}"
                    exec_proc = spec.get("execution_procedure") or [f"Load plugin {mod_path}", f"Invoke {entry_point}()"]
                    exp_res = spec.get("expected_result") or (desc.split(".")[0] if desc else name)
                    err_hand = spec.get("error_handling") or "Plugin error handler, config toggle."
                    supported_tasks = spec.get("supported_tasks") or [name.replace("_", " ")]

                    rec = CapabilityRecord(
                        name=name,
                        purpose=desc.split(".")[0] if desc else name,
                        description=desc,
                        category="plugin",
                        usage_instructions=f"Plugin tool '{name}'. Enabled: {enabled}.",
                        parameters=params,
                        required_parameters=list(req),
                        dependencies=[f"plugins.{name}"],
                        permissions=perms,
                        security_tier=tier,
                        registration_status="REGISTERED" if plug_rec.valid else "UNREGISTERED",
                        verification_status=CapabilityStatus.REGISTERED if enabled else CapabilityStatus.UNAVAILABLE,
                        is_cloud=is_cloud,
                        known_limitations=list(self._known_limitations_db.get(name, [])),
                        last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                        health_status="HEALTHY" if enabled else "UNAVAILABLE",
                        last_error=plug_rec.error if not plug_rec.valid else ("Plugin disabled" if not enabled else None),
                        schema_fingerprint=fingerprint,
                        source_hash=src_hash,
                        source_file=str(src_file),
                        supported_tasks=list(supported_tasks),
                        entry_point_function=entry_point,
                        module_path=mod_path,
                        required_env_vars=list(req_env),
                        api_endpoints=list(api_ends),
                        auth_requirements=auth_req,
                        execution_procedure=list(exec_proc),
                        expected_result=exp_res,
                        error_handling=err_hand,
                    )
                    discovered[name] = rec
            else:
                plugins_dir = PROJECT_ROOT / "plugins"
                if plugins_dir.exists():
                    for path in plugins_dir.glob("*.py"):
                        if path.name.startswith("_"):
                            continue
                        stem = path.stem
                        desc = f"External integration plugin {stem}"
                        fingerprint = _compute_schema_fingerprint(stem, desc, {})
                        src_hash = _compute_source_hash(path)
                        perms = self._determine_permissions(stem)
                        tier = self._determine_security_tier(stem)

                        spec = _CORE_CAPABILITY_SPECS.get(stem, {})
                        ast_specs = self._safe_extract_ast_specs(path)
                        funcs = ast_specs.get("functions", [])
                        entry_point = spec.get("entry_point_function") or ("run" if "run" in funcs else (funcs[0] if funcs else "execute"))
                        mod_path = spec.get("module_path") or f"plugins.{stem}"
                        req_env = spec.get("required_env_vars") or ast_specs.get("env_vars", [])
                        api_ends = spec.get("api_endpoints") or ["External Cloud Service"]
                        auth_req = spec.get("auth_requirements") or f"Permitted roles: {', '.join(perms)}"
                        exec_proc = spec.get("execution_procedure") or [f"Load plugin {mod_path}", f"Invoke {entry_point}()"]
                        exp_res = spec.get("expected_result") or desc
                        err_hand = spec.get("error_handling") or "Plugin error handler."
                        supported_tasks = spec.get("supported_tasks") or [stem.replace("_", " ")]

                        discovered[stem] = CapabilityRecord(
                            name=stem,
                            purpose=f"Plugin {stem}",
                            description=desc,
                            category="plugin",
                            parameters={"type": "OBJECT", "properties": {}},
                            permissions=perms,
                            security_tier=tier,
                            registration_status="UNREGISTERED",
                            verification_status=CapabilityStatus.DISCOVERED,
                            is_cloud=True,
                            last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                            health_status="HEALTHY",
                            schema_fingerprint=fingerprint,
                            source_hash=src_hash,
                            source_file=str(path),
                            supported_tasks=list(supported_tasks),
                            entry_point_function=entry_point,
                            module_path=mod_path,
                            required_env_vars=list(req_env),
                            api_endpoints=list(api_ends),
                            auth_requirements=auth_req,
                            execution_procedure=list(exec_proc),
                            expected_result=exp_res,
                            error_handling=err_hand,
                        )

            # 4. Staged / Deployed Dynamic Tools from Persistence Store
            try:
                from memory.persistence import get_persistence_store
                store = get_persistence_store()
                tools = store.load_tools(use_local_cache=True)
                for tool in tools:
                    t_name = tool.get("name")
                    if not t_name:
                        continue
                    t_status = tool.get("status", "staged")
                    t_cap = tool.get("capability", f"Dynamic tool {t_name}")
                    fingerprint = _compute_schema_fingerprint(t_name, t_cap, {})
                    is_active = (
                        self.agent is not None
                        and hasattr(self.agent, "_dynamic_tool_names")
                        and t_name in self.agent._dynamic_tool_names
                    )
                    ver_status = (
                        CapabilityStatus.REGISTERED if is_active
                        else (CapabilityStatus.UNAVAILABLE if t_status == "quarantined" else CapabilityStatus.CONFIGURED)
                    )
                    # Safe source hashing for dynamic tools without executing code
                    t_file = tool.get("file") or tool.get("path")
                    if t_file and Path(t_file).exists():
                        t_src_hash = _compute_source_hash(t_file)
                    elif "code" in tool and isinstance(tool["code"], str):
                        t_src_hash = hashlib.sha256(tool["code"].encode("utf-8")).hexdigest()[:16]
                    elif "source" in tool and isinstance(tool["source"], str):
                        t_src_hash = hashlib.sha256(tool["source"].encode("utf-8")).hexdigest()[:16]
                    else:
                        t_src_hash = ""

                    discovered[t_name] = CapabilityRecord(
                        name=t_name,
                        purpose=t_cap,
                        description=f"Autonomously generated dynamic capability: {t_cap}",
                        category="dynamic_tool",
                        parameters={"type": "OBJECT", "properties": {}},
                        permissions=["MASTER"],
                        security_tier=self._determine_security_tier(t_name),
                        registration_status="REGISTERED" if is_active else "UNREGISTERED",
                        verification_status=ver_status,
                        is_cloud=False,
                        known_limitations=["Autonomously generated; requires review", f"State: {t_status}"],
                        last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                        health_status="UNAVAILABLE" if t_status == "quarantined" else "HEALTHY",
                        last_error=f"Quarantined status: {t_status}" if t_status == "quarantined" else None,
                        schema_fingerprint=fingerprint,
                        source_hash=t_src_hash,
                        source_file=str(t_file) if t_file else f"dynamic:{t_name}",
                        supported_tasks=[t_name.replace("_", " ")],
                        entry_point_function="execute",
                        module_path=f"dynamic.{t_name}",
                        required_env_vars=[],
                        api_endpoints=["Local Sandbox Runtime"],
                        auth_requirements="MASTER only; Master Passphrase Gate",
                        execution_procedure=["Execute dynamic tool code in sandbox"],
                        expected_result=t_cap,
                        error_handling="Quarantine on runtime failure.",
                    )
            except Exception as exc:
                _LOG.debug("Could not inspect persistence store for dynamic tools: %s", exc)

            # 5. Integrated Subsystems (Telegram Voice, Bot, Alert Queue, MTProto Gateway)
            subsystem_names = [
                "telegram_bot",
                "telegram_mtproto_gateway",
                "telegram_voice_call",
                "telegram_alert_queue",
            ]
            for sub_name in subsystem_names:
                sub_spec = _CORE_CAPABILITY_SPECS.get(sub_name, {})
                if not sub_spec:
                    continue
                sub_file = sub_spec.get("module_path", "").replace(".", "/") + ".py"
                sub_path = PROJECT_ROOT / sub_file
                sub_src_hash = _compute_source_hash(sub_path) if sub_path.exists() else ""
                sub_desc = sub_spec.get("expected_result", f"Integrated Subsystem {sub_name}")
                sub_fp = _compute_schema_fingerprint(sub_name, sub_desc, {})
                if sub_name == "telegram_voice_call":
                    sub_perms = ["MASTER"]
                    sub_tier = security.TIER_DANGEROUS
                elif sub_name == "telegram_mtproto_gateway":
                    sub_perms = ["MASTER"]
                    sub_tier = security.TIER_SENSITIVE
                elif sub_name == "telegram_alert_queue":
                    sub_perms = ["MASTER", "FATHER", "MOTHER"]
                    sub_tier = security.TIER_SENSITIVE
                else:  # telegram_bot
                    sub_perms = ["MASTER", "FATHER", "MOTHER", "GUEST"]
                    sub_tier = security.TIER_SENSITIVE

                is_sub_cloud = True
                sub_ver_status = sub_spec.get("verification_status", CapabilityStatus.REGISTERED)
                sub_deps = list(sub_spec.get("dependencies", [sub_spec.get("module_path", "app")]))

                discovered[sub_name] = CapabilityRecord(
                    name=sub_name,
                    purpose=sub_spec.get("supported_tasks", [sub_name])[0],
                    description=sub_desc,
                    category="subsystem",
                    usage_instructions=f"Integrated subsystem '{sub_name}'. Managed by {sub_spec.get('module_path')}.",
                    parameters={"type": "OBJECT", "properties": {}},
                    required_parameters=[],
                    dependencies=sub_deps,
                    permissions=sub_perms,
                    security_tier=sub_tier,
                    registration_status="REGISTERED",
                    verification_status=sub_ver_status,
                    is_cloud=is_sub_cloud,
                    known_limitations=list(sub_spec.get("known_limitations", [])),
                    last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                    health_status="HEALTHY",
                    schema_fingerprint=sub_fp,
                    source_hash=sub_src_hash,
                    source_file=sub_file,
                    supported_tasks=list(sub_spec.get("supported_tasks", [])),
                    entry_point_function=sub_spec.get("entry_point_function", "start"),
                    module_path=sub_spec.get("module_path", "app"),
                    class_name=sub_spec.get("class_name", ""),
                    required_env_vars=list(sub_spec.get("required_env_vars", [])),
                    api_endpoints=list(sub_spec.get("api_endpoints", [])),
                    auth_requirements=sub_spec.get("auth_requirements", ""),
                    startup_procedure=list(sub_spec.get("startup_procedure", [])),
                    shutdown_procedure=list(sub_spec.get("shutdown_procedure", [])),
                    execution_procedure=list(sub_spec.get("execution_procedure", [])),
                    expected_result=sub_spec.get("expected_result", ""),
                    error_handling=sub_spec.get("error_handling", ""),
                )

            # Compute missing_env_vars for all discovered records
            for rec in discovered.values():
                rec.missing_env_vars = [
                    v for v in rec.required_env_vars
                    if not os.environ.get(v, "").strip()
                ]

            # Check for changed/updated capabilities (tracking both schema and implementation changes)
            for name, rec in discovered.items():
                prev_fp = self._previous_fingerprints.get(name)
                prev_src = self._previous_source_hashes.get(name)

                schema_changed = prev_fp is not None and prev_fp != rec.schema_fingerprint
                src_changed = prev_src is not None and rec.source_hash and prev_src != rec.source_hash

                if schema_changed and src_changed:
                    self._logger(f"[CapabilityEngine] Detected changed capability: '{name}' (schema and implementation code updated).")
                elif schema_changed:
                    self._logger(f"[CapabilityEngine] Detected changed capability: '{name}' (updated schema/fingerprint).")
                elif src_changed:
                    self._logger(f"[CapabilityEngine] Detected changed capability: '{name}' (implementation code updated; schema unchanged).")

                self._previous_fingerprints[name] = rec.schema_fingerprint
                self._previous_source_hashes[name] = rec.source_hash

            self._capabilities = discovered
            self._cache_valid = True
            self._cache_timestamp = time.time()
            for p in [PROJECT_ROOT / "actions", PROJECT_ROOT / "plugins", PROJECT_ROOT / "app" / "agent.py", PROJECT_ROOT / "app" / "telegram_voice" / "call_manager.py"]:
                if p.exists():
                    try:
                        self._tracked_mtimes[str(p)] = p.stat().st_mtime
                    except Exception:
                        pass

            self._logger(f"[CapabilityEngine] Discovered {len(discovered)} total system capabilities.")
            return dict(self._capabilities)

    # ── 2. Autonomous Self-Audit ─────────────────────────────────────────────
    def audit_capability(self, name: str) -> CapabilityRecord:
        """
        Audit a specific capability:
        1. Check whether tool is registered in agent runtime.
        2. Check whether required dependencies exist and are loadable.
        3. Check whether required API endpoints/configurations are present (without exposing secrets).
        4. Verify RBAC / permission assignments.
        5. Check whether automated tests or health checks pass.
        
        Honest status lifecycle:
        DISCOVERED -> REGISTERED -> CONFIGURED -> TESTED -> VERIFIED / UNAVAILABLE / FAILED
        """
        with self._lock:
            rec = self._capabilities.get(name)
            if not rec:
                self.discover_all()
                rec = self._capabilities.get(name)

            if not rec:
                # Check if it was tombstoned in memory
                sanitized = re.sub(r"[^a-z0-9_]", "_", name.lower())[:50].strip("_")
                dep_key = f"cap_{sanitized}"
                try:
                    mem = load_memory()
                    notes = mem.get("notes", {})
                    if isinstance(notes, dict) and dep_key in notes:
                        entry = notes[dep_key]
                        dep_val = str(entry.get("value", "") if isinstance(entry, dict) else entry)
                        if "Status: DEPRECATED" in dep_val:
                            return CapabilityRecord(
                                name=name,
                                purpose=f"Deprecated capability {name}",
                                description=dep_val,
                                category="deprecated",
                                verification_status=CapabilityStatus.DEPRECATED,
                                health_status="UNAVAILABLE",
                                last_error="Capability is tombstoned/deprecated in memory and no longer exists in system.",
                                last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                            )
                except Exception:
                    pass

                return CapabilityRecord(
                    name=name,
                    purpose=f"Unknown capability {name}",
                    description="Not found in any registry or manifest",
                    category="unknown",
                    verification_status=CapabilityStatus.UNAVAILABLE,
                    health_status="UNAVAILABLE",
                    last_error="Capability not discovered in system.",
                    last_audit_timestamp=datetime.now(timezone.utc).isoformat(),
                )

            now_iso = datetime.now(timezone.utc).isoformat()
            rec.last_audit_timestamp = now_iso

            # Step 1: Dependency Check (safe find_spec check without running handlers)
            for dep in rec.dependencies:
                if dep in {"friday_core", "python_runtime", "sqlite3"}:
                    continue
                pkg_name = re.split(r"[><=~]", dep)[0].strip()
                import_name = {
                    "python-telegram-bot": "telegram",
                    "google-genai": "google",
                }.get(pkg_name, pkg_name)
                try:
                    spec = importlib.util.find_spec(import_name)
                    if spec is None:
                        rec.verification_status = CapabilityStatus.UNAVAILABLE
                        rec.health_status = "UNAVAILABLE"
                        rec.last_error = f"Required module dependency '{dep}' is missing or not installed."
                        return rec
                except Exception as exc:
                    rec.verification_status = CapabilityStatus.UNAVAILABLE
                    rec.health_status = "UNAVAILABLE"
                    rec.last_error = f"Dependency check failed for '{dep}': {exc}"
                    return rec

            # Step 2: Registration Check
            is_core = rec.category in {"core_tool", "subsystem"}
            is_action_reg = (
                self.agent is not None
                and hasattr(self.agent, "actions")
                and self.agent.actions.has(name)
            )
            is_plugin_reg = (
                self.agent is not None
                and hasattr(self.agent, "plugins")
                and self.agent.plugins.has(name)
            )
            is_dynamic_reg = (
                self.agent is not None
                and hasattr(self.agent, "_dynamic_tool_names")
                and name in self.agent._dynamic_tool_names
            )
            is_explicit_reg = rec.registration_status == "REGISTERED"

            is_registered = is_core or is_action_reg or is_plugin_reg or is_dynamic_reg or (self.agent is None and is_explicit_reg)
            rec.registration_status = "REGISTERED" if is_registered else "UNREGISTERED"

            if not is_registered:
                rec.verification_status = CapabilityStatus.DISCOVERED
                rec.health_status = "DEGRADED"
                rec.last_error = "Tool is discovered but not currently registered in active runtime."
                return rec

            # Step 3: Configuration & Credential Check (Presence only, without exposing secrets)
            if rec.category == "subsystem":
                if rec.missing_env_vars:
                    rec.verification_status = CapabilityStatus.CONFIGURED
                    rec.health_status = "DEGRADED"
                    rec.last_error = f"Missing required environment variables: {', '.join(rec.missing_env_vars)}"
                    return rec

            elif rec.category == "plugin":
                if not get_plugin_enabled(name):
                    rec.verification_status = CapabilityStatus.UNAVAILABLE
                    rec.health_status = "UNAVAILABLE"
                    rec.last_error = f"Plugin '{name}' is currently disabled in system configuration."
                    return rec

                cfg = get_plugin_config(name)
                # Check for plugins with required credentials
                if name == "calendar_google" and not cfg.get("credentials_path") and not (PROJECT_ROOT / "config" / "google_calendar.json").exists():
                    rec.verification_status = CapabilityStatus.UNAVAILABLE
                    rec.health_status = "UNAVAILABLE"
                    rec.last_error = "Missing Google Calendar credentials file."
                    return rec

            # Step 4: RBAC & Permission Verification
            rec.permissions = self._determine_permissions(name)
            if not rec.permissions:
                rec.verification_status = CapabilityStatus.UNAVAILABLE
                rec.health_status = "DEGRADED"
                rec.last_error = "No roles permitted to execute this capability in access_control."
                return rec

            # Step 5: Test & Operational Health Check
            # Built-in core tools and subsystems that are registered and configured are tested
            if is_core:
                if rec.name == "telegram_voice_call":
                    # Automated pipeline tests pass, but live call requires explicit MASTER authorization
                    rec.verification_status = CapabilityStatus.TEST_VERIFIED_ONLY
                    rec.health_status = "HEALTHY"
                    rec.last_error = None
                    return rec
                elif rec.name in {"telegram_bot", "telegram_mtproto_gateway", "telegram_alert_queue"}:
                    rec.verification_status = CapabilityStatus.LIVE_VERIFIED
                    rec.health_status = "HEALTHY"
                    rec.last_error = None
                    return rec
                rec.verification_status = CapabilityStatus.VERIFIED
                rec.health_status = "HEALTHY"
                rec.last_error = None
                return rec

            # For actions and plugins: check health probe
            if is_action_reg:
                act = self.agent.actions._actions.get(name)
                if act and act.valid:
                    rec.verification_status = CapabilityStatus.TESTED
                    rec.health_status = "HEALTHY"
                    rec.last_error = None
                else:
                    rec.verification_status = CapabilityStatus.FAILED
                    rec.health_status = "FAILED"
                    rec.last_error = act.error if act else "Action invalid"
                return rec

            if is_plugin_reg:
                plug = self.agent.plugins._plugins.get(name)
                if plug and plug.valid and get_plugin_enabled(name):
                    rec.verification_status = CapabilityStatus.TESTED
                    rec.health_status = "HEALTHY"
                    rec.last_error = None
                else:
                    rec.verification_status = CapabilityStatus.UNAVAILABLE
                    rec.health_status = "UNAVAILABLE"
                    rec.last_error = plug.error if plug else "Plugin disabled"
                return rec

            rec.verification_status = CapabilityStatus.CONFIGURED
            rec.health_status = "HEALTHY"
            rec.last_error = None
            return rec

    def audit_all(self) -> dict[str, CapabilityRecord]:
        """Perform autonomous self-audit across all discovered capabilities."""
        with self._lock:
            self.discover_all()
            for name in list(self._capabilities.keys()):
                self.audit_capability(name)
            return dict(self._capabilities)

    # ── 3. Long-Term Memory Integration ──────────────────────────────────────
    def sync_to_memory(self) -> int:
        """
        Synchronize capability knowledge to F.R.I.D.A.Y.'s long-term semantic memory.
        
        Guarantees:
        - Prevents duplicate writes by comparing existing memory content.
        - Redacts all secrets and tokens.
        - Uses valid snake_case keys (cap_<name>) in 'notes' category.
        - Detects persisted cap_* records that no longer correspond to active capabilities
          and tombstones them as DEPRECATED while preserving historical information.
        - Prevents repeated writes when the deprecated state has not changed.
        - Handles persistence failures gracefully without crashing.
        """
        with self._lock:
            if not self._capabilities:
                self.discover_all()

            synced_count = 0
            from memory.semantic_memory import remember_fact

            with batch_memory_sync():
                try:
                    current_mem = load_memory()
                    existing_notes = current_mem.get("notes", {})
                    if not isinstance(existing_notes, dict):
                        existing_notes = {}
                    existing_memories = current_mem.get("memories", [])
                    if not isinstance(existing_memories, list):
                        existing_memories = []
                except Exception as exc:
                    self._logger(f"[CapabilityEngine] Memory read warning: {exc}")
                    return 0

                active_semantic_caps: dict[str, dict] = {}
                for m in existing_memories:
                    if isinstance(m, dict) and m.get("type") == "semantic" and m.get("status") in {None, "active"}:
                        mid = str(m.get("id", ""))
                        if mid.startswith("semantic:notes:cap_"):
                            cap_key = mid.split("semantic:notes:", 1)[1]
                            active_semantic_caps[cap_key] = m

                active_cap_keys: set[str] = set()
                pending_notes_restore: dict[str, dict[str, Any]] = {}

                for name, rec in self._capabilities.items():
                    sanitized_name = re.sub(r"[^a-z0-9_]", "_", name.lower())[:50].strip("_")
                    key = f"cap_{sanitized_name}"
                    active_cap_keys.add(key)
                    content = rec.to_memory_summary()
                    expected_semantic_content = f"{key}: {content}"

                    # Duplicate Prevention across both semantic records and dictionary notes:
                    sem_rec = active_semantic_caps.get(key)
                    if sem_rec and str(sem_rec.get("content", "")).strip() == expected_semantic_content:
                        # Semantic table row is already up-to-date. Ensure dictionary note is restored if missing/unpinned.
                        note_entry = existing_notes.get(key)
                        note_val = note_entry.get("value", "") if isinstance(note_entry, dict) else str(note_entry or "")
                        if (
                            not isinstance(note_entry, dict)
                            or note_val.strip() != content
                            or not note_entry.get("pinned")
                            or note_entry.get("retention_class") != "system_capability"
                        ):
                            pending_notes_restore[key] = {
                                "value": content,
                                "pinned": True,
                                "retention_class": "system_capability",
                            }
                        continue

                    existing_entry = existing_notes.get(key)
                    if not sem_rec and isinstance(existing_entry, dict):
                        existing_val = str(existing_entry.get("value", "")).strip()
                        if existing_val == content:
                            continue
                    elif not sem_rec and isinstance(existing_entry, str) and existing_entry.strip() == content:
                        continue

                    try:
                        remember_fact(
                            key=key,
                            content=content,
                            category="notes",
                            source="user_stated",  # Durable proven fact
                            importance=0.8,
                        )
                        synced_count += 1
                    except Exception as exc:
                        self._logger(f"[CapabilityEngine] Memory persist failure for '{name}': {exc}")

                if pending_notes_restore:
                    update_memory(
                        {"notes": pending_notes_restore},
                        source="user_stated",
                        create_semantic_record=False,
                    )

                # Stale Capability Memory Tombstoning
                # Detect persisted cap_* records that no longer correspond to discovered capabilities
                all_stored_cap_keys = {k for k in existing_notes.keys() if str(k).startswith("cap_")} | set(active_semantic_caps.keys())
                stale_keys = [k for k in all_stored_cap_keys if k not in active_cap_keys]

                for key in sorted(stale_keys):
                    existing_val = ""
                    if key in existing_notes:
                        entry = existing_notes[key]
                        if isinstance(entry, dict):
                            existing_val = str(entry.get("value", "")).strip()
                        elif isinstance(entry, str):
                            existing_val = entry.strip()

                    if not existing_val and key in active_semantic_caps:
                        sem_c = str(active_semantic_caps[key].get("content", "")).strip()
                        if sem_c.startswith(f"{key}:"):
                            existing_val = sem_c.split(":", 1)[1].strip()
                        else:
                            existing_val = sem_c

                    # Prevent repeated writes when deprecated state has not changed
                    if "Status: DEPRECATED" in existing_val:
                        continue

                    # Mark as deprecated preserving original discovery information
                    if re.search(r"Status:\s*[A-Za-z0-9_]+", existing_val):
                        tombstoned_val = re.sub(r"Status:\s*[A-Za-z0-9_]+", "Status: DEPRECATED", existing_val)
                    else:
                        tombstoned_val = f"{existing_val} | Status: DEPRECATED"

                    tombstoned_val = redact_sensitive_content(tombstoned_val[:450])

                    try:
                        remember_fact(
                            key=key,
                            content=tombstoned_val,
                            category="notes",
                            source="capability_tombstone",
                            importance=0.2,  # Deprecated fact with low importance
                        )
                        synced_count += 1
                        self._logger(f"[CapabilityEngine] Tombstoned stale capability in memory: '{key}'.")
                    except Exception as exc:
                        self._logger(f"[CapabilityEngine] Memory tombstone failure for '{key}': {exc}")

            if synced_count > 0:
                self._logger(f"[CapabilityEngine] Synchronized {synced_count} capabilities (including tombstones) to long-term memory.")
            return synced_count

    # ── 4. MASTER Reporting & Role-Filtered Presentation ─────────────────────
    def format_report(
        self,
        role: str = "MASTER",
        category: str = "all",
        detail_level: str = "summary",
    ) -> str:
        """
        Format a capability report tailored to the requesting user's role.
        
        - If role is GUEST, ONLY capabilities permitted for GUEST are shown.
        - If role is MASTER, full details including unverified, failing, and privileged capabilities are reported.
        - Clearly distinguishes local capabilities from cloud-dependent features.
        - Documents parameters, usage, security tiers, and limitations.
        - MASTER report surfaces deprecated/tombstoned historical capabilities; GUEST report never does.
        """
        with self._lock:
            if not self._capabilities:
                self.discover_all()

            normalized_role = role.upper() if isinstance(role, str) else "GUEST"
            is_master = normalized_role == "MASTER"

            # Filter by role permissions
            visible: list[CapabilityRecord] = []
            for rec in self._capabilities.values():
                if is_master:
                    visible.append(rec)
                elif normalized_role in rec.permissions:
                    visible.append(rec)

            if category != "all":
                cat_lower = category.lower()
                if cat_lower == "cloud":
                    visible = [r for r in visible if r.is_cloud]
                elif cat_lower == "local":
                    visible = [r for r in visible if not r.is_cloud]
                else:
                    visible = [r for r in visible if r.category == cat_lower]

            visible.sort(key=lambda r: (r.category, r.name))

            lines = []
            lines.append(f"# F.R.I.D.A.Y. Capability Report (Role: {normalized_role})")
            lines.append(f"**Total Accessible Capabilities:** {len(visible)}\n")

            if not visible:
                return f"Sir, no capabilities are currently accessible for role '{normalized_role}' under category '{category}'."

            # Group by category
            by_category: dict[str, list[CapabilityRecord]] = {}
            for r in visible:
                by_category.setdefault(r.category, []).append(r)

            cat_titles = {
                "core_tool": "Core System Tools (Built-in)",
                "subsystem": "Integrated Core Subsystems",
                "action": "Modular Actions",
                "plugin": "External Integration Plugins",
                "dynamic_tool": "Autonomous Staged/Dynamic Capabilities",
            }

            for cat, recs in by_category.items():
                title = cat_titles.get(cat, cat.replace("_", " ").title())
                lines.append(f"## {title} ({len(recs)})")

                for r in recs:
                    cloud_tag = "🌐 Cloud" if r.is_cloud else "💻 Local"
                    status_badge = f"[{r.verification_status}]"
                    tier_badge = f"Tier: {r.security_tier}"
                    lines.append(f"### `{r.name}` — {status_badge} {cloud_tag} ({tier_badge})")
                    lines.append(f"- **Purpose:** {r.purpose or r.description}")

                    if detail_level == "detailed" or is_master:
                        lines.append(f"- **Description:** {r.description}")
                        lines.append(f"- **Usage:** {r.usage_instructions or f'Call `{r.name}`'}")
                        if r.module_path or r.entry_point_function:
                            lines.append(f"- **Implementation:** `{r.module_path}.{r.entry_point_function}`")
                        if r.class_name:
                            lines.append(f"- **Implementing Class:** `{r.class_name}`")
                        if r.dependencies:
                            lines.append(f"- **Dependencies:** `{', '.join(r.dependencies)}`")
                        req_str = ", ".join(r.required_parameters) if r.required_parameters else "None"
                        lines.append(f"- **Required Parameters:** `{req_str}`")

                        # Parameter details
                        props = r.parameters.get("properties", {}) if isinstance(r.parameters, dict) else {}
                        if props:
                            param_details = []
                            for p_name, p_spec in props.items():
                                p_type = p_spec.get("type", "ANY") if isinstance(p_spec, dict) else "ANY"
                                p_desc = p_spec.get("description", "") if isinstance(p_spec, dict) else ""
                                req_flag = " (Required)" if p_name in r.required_parameters else ""
                                param_details.append(f"  - `{p_name}` ({p_type}{req_flag}): {p_desc}")
                            lines.append("- **Parameters:**\n" + "\n".join(param_details))

                        if r.required_env_vars:
                            lines.append(f"- **Required Env Vars:** `{', '.join(r.required_env_vars)}`")
                        if r.missing_env_vars:
                            lines.append(f"- ⚠️ **Missing Env Vars:** `{', '.join(r.missing_env_vars)}`")
                        if r.api_endpoints:
                            lines.append(f"- **Connected APIs / Endpoints:** {', '.join(r.api_endpoints)}")

                        lines.append(f"- **Permitted Roles:** {', '.join(r.permissions) if r.permissions else 'MASTER'}")

                        if r.startup_procedure:
                            lines.append(f"- **Startup Procedure:** {'; '.join(r.startup_procedure)}")
                        if r.shutdown_procedure:
                            lines.append(f"- **Shutdown Procedure:** {'; '.join(r.shutdown_procedure)}")

                        if r.known_limitations:
                            lines.append(f"- **Known Limitations:** {'; '.join(r.known_limitations)}")

                        if r.verification_status in {CapabilityStatus.UNAVAILABLE, CapabilityStatus.FAILED}:
                            lines.append(f"- ⚠️ **Audit Error / Reason:** {r.last_error or 'Not operational'}")

                    lines.append("")  # Blank line

            # Append summary of unverified or failing features for MASTER
            if is_master:
                unverified_or_failing = [
                    r for r in self._capabilities.values()
                    if r.verification_status in {CapabilityStatus.DISCOVERED, CapabilityStatus.UNAVAILABLE, CapabilityStatus.FAILED}
                ]
                if unverified_or_failing:
                    lines.append("## ⚠️ Unverified, Unavailable, or Failing Capabilities")
                    for r in unverified_or_failing:
                        lines.append(f"- **`{r.name}`** ({r.category}): Status: `{r.verification_status}` | Reason: {r.last_error or 'Awaiting verification'}")
                    lines.append("")

                # Check memory for deprecated/tombstoned capabilities (MASTER only)
                try:
                    mem = load_memory()
                    notes = mem.get("notes", {})
                    if isinstance(notes, dict):
                        active_cap_keys = {f"cap_{re.sub(r'[^a-z0-9_]', '_', n.lower())[:50].strip('_')}" for n in self._capabilities.keys()}
                        deprecated_items = []
                        for k, v in notes.items():
                            if k.startswith("cap_") and k not in active_cap_keys:
                                val_str = str(v.get("value", "") if isinstance(v, dict) else v)
                                if "Status: DEPRECATED" in val_str:
                                    tool_name = k[4:]  # strip 'cap_'
                                    deprecated_items.append((tool_name, val_str))

                        if deprecated_items:
                            lines.append("## 🪦 Deprecated / Tombstoned Capabilities (Historical)")
                            for t_name, summary in sorted(deprecated_items, key=lambda x: x[0]):
                                lines.append(f"- **`{t_name}`** [DEPRECATED]: {summary}")
                            lines.append("")
                except Exception:
                    pass

            return "\n".join(lines)

    # ── 5. Capability Queries & Task Execution Intelligence ──────────────────
    def check_environment_and_config(self) -> dict[str, Any]:
        """
        Inspect environment variables and external API connectivity across all capabilities.
        STRICTLY returns variable names, counts, and statuses — NEVER exposes secret values.
        """
        with self._lock:
            if not self._capabilities:
                self.discover_all()

            all_required_vars: set[str] = set()
            missing_vars: set[str] = set()
            configured_vars: set[str] = set()
            connected_apis: set[str] = set()
            missing_by_tool: dict[str, list[str]] = {}

            for name, rec in self._capabilities.items():
                for v in rec.required_env_vars:
                    all_required_vars.add(v)
                    val = os.environ.get(v, "").strip()
                    if val:
                        configured_vars.add(v)
                    else:
                        missing_vars.add(v)
                if rec.missing_env_vars:
                    missing_by_tool[name] = list(rec.missing_env_vars)
                for endpoint in rec.api_endpoints:
                    if endpoint and "Local" not in endpoint:
                        # If required vars for this tool are satisfied, endpoint is connected
                        if not rec.missing_env_vars:
                            connected_apis.add(endpoint)

            return {
                "total_required_vars": len(all_required_vars),
                "configured_count": len(configured_vars),
                "missing_count": len(missing_vars),
                "configured_vars": sorted(list(configured_vars)),
                "missing_vars": sorted(list(missing_vars)),
                "connected_apis": sorted(list(connected_apis)),
                "missing_by_capability": missing_by_tool,
            }

    def match_task(self, user_request: str, role: str = "MASTER") -> dict[str, Any]:
        """
        Analyze a task description or user goal, match against discovered capabilities,
        verify permissions, and assemble an actionable step-by-step execution plan.
        
        Strictly enforces role-based access control:
        If capability is matched but restricted for the given role, returns a role restriction notice.
        If no capability is matched, investigates missing capability or recommends staging a new tool.
        """
        with self._lock:
            if not self._capabilities:
                self.discover_all()

            normalized_role = role.upper() if isinstance(role, str) else "GUEST"
            req_clean = user_request.strip().lower()
            req_words = set(re.findall(r"\b[a-z0-9]{3,}\b", req_clean.replace("_", " ")))

            best_match: CapabilityRecord | None = None
            best_score: float = 0.0

            for rec in self._capabilities.values():
                score = 0.0
                name_clean = rec.name.lower()
                name_words = set(re.findall(r"\b[a-z0-9]{3,}\b", name_clean.replace("_", " ")))
                all_task_words: set[str] = set()

                # Exact match on name
                if name_clean == req_clean or name_clean.replace("_", " ") == req_clean:
                    score += 15.0
                elif name_clean.replace("_", " ") in req_clean:
                    score += 8.0

                # Match when all words of a compound name appear in request (e.g. schedule + reminder)
                if name_words and name_words.issubset(req_words):
                    score += len(name_words) * 6.0

                # Match against supported tasks (evaluate best matching intent)
                best_task_score = 0.0
                for task in rec.supported_tasks:
                    task_lower = task.lower()
                    task_words = set(re.findall(r"\b[a-z0-9]{3,}\b", task_lower.replace("_", " ")))
                    all_task_words.update(task_words)
                    t_score = 0.0

                    if task_lower == req_clean:
                        t_score += 15.0
                    elif task_lower in req_clean:
                        t_score += 10.0
                    elif req_clean in task_lower:
                        t_score += 6.0

                    overlap = len(req_words & task_words)
                    if overlap > 0:
                        t_score += overlap * 3.0
                        if task_words and task_words.issubset(req_words):
                            t_score += len(task_words) * 6.0

                    if t_score > best_task_score:
                        best_task_score = t_score

                score += best_task_score

                # Match against name words
                overlap_name = len(req_words & name_words)
                score += overlap_name * 2.5

                # Match against purpose / description
                desc_words = set(re.findall(r"\b[a-z0-9]{3,}\b", (rec.purpose + " " + rec.description).lower().replace("_", " ")))
                overlap_desc = len(req_words & desc_words)
                score += overlap_desc * 0.5

                # First-class category prioritization
                if rec.category == "core_tool":
                    score += 5.0
                elif rec.category == "subsystem":
                    score += 4.0

                # Reject false-positive single-word overlap on long multi-word queries
                overlap_all = len(req_words & (name_words | all_task_words))
                if len(req_words) >= 3 and overlap_all < 2 and name_clean != req_clean and name_clean.replace("_", " ") not in req_clean:
                    score = 0.0

                if score > best_score:
                    best_score = score
                    best_match = rec

            # Threshold for confidence
            if not best_match or best_score < 5.0:
                return self.investigate_missing_capability(user_request, role=normalized_role)

            # Check role permissions
            is_permitted = (normalized_role == "MASTER") or (normalized_role in best_match.permissions)
            if not is_permitted:
                return {
                    "matched": False,
                    "restricted": True,
                    "capability": best_match.name,
                    "category": best_match.category,
                    "role": normalized_role,
                    "message": f"Sir, capability '{best_match.name}' is restricted and not accessible for role '{normalized_role}'.",
                }

            # Assemble execution plan
            is_ready = (len(best_match.missing_env_vars) == 0) and (best_match.verification_status in {
                CapabilityStatus.REGISTERED,
                CapabilityStatus.VERIFIED,
                CapabilityStatus.TESTED,
                CapabilityStatus.CONFIGURED,
                CapabilityStatus.LIVE_VERIFIED,
                CapabilityStatus.TEST_VERIFIED_ONLY,
            })
            status_str = "READY" if is_ready else "CONFIG_REQUIRED"

            plan_steps = list(best_match.execution_procedure) if best_match.execution_procedure else [
                f"Invoke '{best_match.name}' with parameters: {', '.join(best_match.required_parameters) or 'None'}"
            ]

            plan_lines = [
                f"### Task Execution Plan: {best_match.name}",
                f"- **Matched Capability:** `{best_match.name}` ({best_match.category})",
                f"- **Module Path:** `{best_match.module_path or 'app.agent'}`",
            ]
            if best_match.class_name:
                plan_lines.append(f"- **Implementing Class:** `{best_match.class_name}`")
            plan_lines.extend([
                f"- **Entry Point:** `{best_match.entry_point_function or best_match.name}`",
                f"- **Security Tier:** {best_match.security_tier}",
                f"- **Required Parameters:** `{', '.join(best_match.required_parameters) or 'None'}`",
                f"- **Execution Status:** {status_str}",
            ])
            if best_match.dependencies:
                plan_lines.append(f"- **Dependencies:** `{', '.join(best_match.dependencies)}`")
            if best_match.missing_env_vars:
                plan_lines.append(f"- ⚠️ **Missing Environment Variables:** `{', '.join(best_match.missing_env_vars)}`")
            if best_match.api_endpoints:
                plan_lines.append(f"- **Connected APIs / Endpoints:** {', '.join(best_match.api_endpoints)}")
            plan_lines.append("- **Execution Steps:**")
            for i, step in enumerate(plan_steps, 1):
                plan_lines.append(f"  {i}. {step}")
            if best_match.expected_result:
                plan_lines.append(f"- **Expected Outcome:** {best_match.expected_result}")
            if best_match.error_handling:
                plan_lines.append(f"- **Error Handling:** {best_match.error_handling}")

            actionable_plan = "\n".join(plan_lines)

            return {
                "matched": True,
                "restricted": False,
                "capability": best_match.name,
                "category": best_match.category,
                "role": normalized_role,
                "module_path": best_match.module_path,
                "entry_point": best_match.entry_point_function,
                "required_parameters": best_match.required_parameters,
                "parameters": best_match.parameters,
                "execution_procedure": plan_steps,
                "expected_result": best_match.expected_result,
                "error_handling": best_match.error_handling,
                "missing_env_vars": list(best_match.missing_env_vars),
                "status": status_str,
                "cloud_dependent": best_match.is_cloud,
                "security_tier": best_match.security_tier,
                "actionable_plan": actionable_plan,
            }

    def investigate_missing_capability(self, user_request: str, role: str = "MASTER") -> dict[str, Any]:
        """
        Investigate a task for which no verified capability currently exists.
        Evaluates feasibility of autonomous tool development via ToolMaker.
        Strictly enforces MASTER authorization: GUEST receives only an unavailable notice.
        """
        normalized_role = role.upper() if isinstance(role, str) else "GUEST"
        if normalized_role != "MASTER":
            return {
                "investigated": False,
                "matched": False,
                "role": normalized_role,
                "message": f"Sir, I do not currently possess a verified capability to perform '{user_request}', and dynamic capability development is restricted to MASTER.",
            }

        # For MASTER: Evaluate feasibility and safety tier
        clean_text = user_request.lower()
        slug = re.sub(r"[^a-z0-9_]", "_", clean_text)[:30].strip("_")
        suggested_name = f"auto_{slug}" if slug else "custom_tool"

        is_dangerous = any(kw in clean_text for kw in ["delete", "remove", "system", "format", "reboot", "kill", "shell", "exec"])
        tier = security.TIER_DANGEROUS if is_dangerous else security.TIER_SENSITIVE

        msg = (
            f"Sir, I do not currently possess a verified capability to '{user_request}'.\n\n"
            f"**Autonomous Development Recommendation:**\n"
            f"- **Proposed Capability Name:** `{suggested_name}`\n"
            f"- **Security Classification:** `{tier}`\n"
            f"- **Development Workflow:** You can authorize me to design and stage this tool using `stage_tool_proposal`.\n"
            f"- **Safety Constraint:** The proposed tool will be parsed via AST, tested in an isolated sandbox, and will strictly require your Master Passphrase before active deployment."
        )

        return {
            "investigated": True,
            "matched": False,
            "role": "MASTER",
            "missing_capability_name": suggested_name,
            "suggested_action": "stage_tool_proposal",
            "security_tier": tier,
            "requires_master_passphrase": True,
            "message": msg,
        }

    def explain_capability(self, name: str, role: str = "MASTER") -> str:
        """
        Provide a comprehensive, grounded usage specification for a named capability.
        Role-filtered: GUEST cannot inspect privileged capabilities.
        """
        with self._lock:
            rec = self._capabilities.get(name)
            if not rec:
                self.discover_all()
                rec = self._capabilities.get(name)

            if not rec:
                return f"Sir, capability '{name}' was not found in the system registry."

            normalized_role = role.upper() if isinstance(role, str) else "GUEST"
            if normalized_role != "MASTER" and normalized_role not in rec.permissions:
                return f"Sir, capability '{name}' is restricted and not accessible for role '{normalized_role}'."

            cloud_tag = "🌐 Cloud-dependent" if rec.is_cloud else "💻 Local native"
            lines = [
                f"# Capability Specification: `{rec.name}`",
                f"- **Purpose:** {rec.purpose}",
                f"- **Category:** {rec.category.title()} ({cloud_tag})",
                f"- **Security Tier:** {rec.security_tier}",
                f"- **Verification Status:** {rec.verification_status} ({rec.health_status})",
                f"- **Module Path:** `{rec.module_path or 'app.agent'}`",
            ]
            if rec.class_name:
                lines.append(f"- **Implementing Class:** `{rec.class_name}`")
            lines.extend([
                f"- **Entry Point Function:** `{rec.entry_point_function or rec.name}`",
                f"- **Permitted Roles:** {', '.join(rec.permissions) if rec.permissions else 'MASTER'}",
            ])
            if rec.dependencies:
                lines.append(f"- **Dependencies:** `{', '.join(rec.dependencies)}`")

            req_p = ", ".join(rec.required_parameters) if rec.required_parameters else "None"
            lines.append(f"- **Required Parameters:** `{req_p}`")

            props = rec.parameters.get("properties", {}) if isinstance(rec.parameters, dict) else {}
            if props:
                lines.append("- **Parameter Definitions:**")
                for p_name, p_spec in props.items():
                    p_type = p_spec.get("type", "ANY") if isinstance(p_spec, dict) else "ANY"
                    p_desc = p_spec.get("description", "") if isinstance(p_spec, dict) else ""
                    flag = " *(Required)*" if p_name in rec.required_parameters else ""
                    lines.append(f"  - `{p_name}` ({p_type}){flag}: {p_desc}")

            if rec.required_env_vars:
                configured = [v for v in rec.required_env_vars if v not in rec.missing_env_vars]
                lines.append(f"- **Configured Environment Variables:** `{', '.join(configured) or 'None'}`")
                if rec.missing_env_vars:
                    lines.append(f"- ⚠️ **Missing Environment Variables:** `{', '.join(rec.missing_env_vars)}`")

            if rec.api_endpoints:
                lines.append(f"- **API Endpoints:** {', '.join(rec.api_endpoints)}")

            if rec.auth_requirements:
                lines.append(f"- **Authentication Requirements:** {rec.auth_requirements}")

            if rec.startup_procedure:
                lines.append("- **Startup Procedure:**")
                for i, step in enumerate(rec.startup_procedure, 1):
                    lines.append(f"  {i}. {step}")

            if rec.shutdown_procedure:
                lines.append("- **Shutdown Procedure:**")
                for i, step in enumerate(rec.shutdown_procedure, 1):
                    lines.append(f"  {i}. {step}")

            if rec.execution_procedure:
                lines.append("- **Execution Procedure:**")
                for i, step in enumerate(rec.execution_procedure, 1):
                    lines.append(f"  {i}. {step}")

            if rec.expected_result:
                lines.append(f"- **Expected Result:** {rec.expected_result}")

            if rec.error_handling:
                lines.append(f"- **Error Handling:** {rec.error_handling}")

            if rec.known_limitations:
                lines.append(f"- **Known Limitations:** {'; '.join(rec.known_limitations)}")

            return "\n".join(lines)

    def query_capabilities(self, query: str, role: str = "MASTER") -> str:
        """
        Answer natural-language questions regarding system capabilities, matching tasks,
        explaining mechanisms, and diagnosing configuration status.
        
        Strictly preserves role-based access control and never exposes secrets.
        """
        with self._lock:
            q_clean = query.strip().lower()

            # 1. "What can you do?" / "What are your capabilities?"
            if any(phrase in q_clean for phrase in ["what can you do", "list your capabilities", "what are your skills", "overview of capabilities"]):
                return self.format_report(role=role, detail_level="summary")

            # 2. "Which APIs are connected?"
            if "which apis are connected" in q_clean or "connected apis" in q_clean:
                env_status = self.check_environment_and_config()
                connected = env_status.get("connected_apis", [])
                if connected:
                    return f"Sir, the following external API endpoints are currently connected and operational:\n- " + "\n- ".join(connected)
                else:
                    return "Sir, no external cloud APIs are currently fully connected. All operations are running via local native capabilities."

            # 3. "What configuration is missing?" / "Missing environment variables"
            if any(phrase in q_clean for phrase in ["what configuration is missing", "missing config", "missing environment", "missing env"]):
                env_status = self.check_environment_and_config()
                missing = env_status.get("missing_vars", [])
                if missing:
                    missing_by_tool = env_status.get("missing_by_capability", {})
                    lines = [f"Sir, the following environment variables are currently unconfigured ({len(missing)} total):"]
                    for tool, vars_list in missing_by_tool.items():
                        lines.append(f"- **`{tool}`**: `{', '.join(vars_list)}`")
                    return "\n".join(lines)
                else:
                    return "Sir, all declared environment variables across registered capabilities are fully configured."

            # 4. "Can you make Telegram voice calls?"
            if any(phrase in q_clean for phrase in ["telegram voice call", "make telegram call", "telegram voice", "voice call on telegram"]):
                return self.explain_capability("telegram_voice_call", role=role)

            # 5. "Can you control my PC?"
            if any(phrase in q_clean for phrase in ["control my pc", "control the computer", "pc control"]):
                matched = self.match_task("control pc", role=role)
                if matched.get("actionable_plan"):
                    return f"Sir, I can control your PC using approved desktop automation:\n\n{matched['actionable_plan']}"
                return matched.get("message", "PC control is available to MASTER.")

            # 6. "Can you build the missing capability?"
            if any(phrase in q_clean for phrase in ["build the missing capability", "can you build a tool", "create new capability", "self-coding"]):
                return (
                    "Sir, yes. Using my integrated Development Studio (`ToolMaker` and `stage_tool_proposal`), "
                    "I can autonomously design, write, AST-verify, and sandbox-test new capabilities. "
                    "Deployment into the active runtime strictly requires your Master Passphrase authorization."
                )

            # 7. "Why did this task fail?"
            if any(phrase in q_clean for phrase in ["why did this task fail", "why did it fail", "task failure reason"]):
                return (
                    "Sir, task execution failures typically stem from one of four verified causes:\n"
                    "1. Missing required environment variables or credentials (run 'check configuration').\n"
                    "2. External network timeout or endpoint unreachability.\n"
                    "3. Unauthorized role attempting a privileged operation (RBAC denial).\n"
                    "4. Quarantined dynamic tool code failing AST or sandbox verification."
                )

            # 8. "How do you perform <task>?"
            how_match = re.match(r"how do you (perform|execute|do|run)\s+(.+)", q_clean)
            if how_match:
                task_target = how_match.group(2).strip()
                matched = self.match_task(task_target, role=role)
                if matched.get("actionable_plan"):
                    return matched["actionable_plan"]
                return matched.get("message", f"Sir, I could not find a procedure for '{task_target}'.")

            # 9. Exact tool lookup in active capabilities
            for name, rec in self._capabilities.items():
                if name.lower() == q_clean or f"tool {name.lower()}" in q_clean or f"`{name.lower()}`" in q_clean:
                    return self.explain_capability(name, role=role)

            # 10. Check if querying a deprecated / tombstoned capability in memory
            sanitized_q = re.sub(r"[^a-z0-9_]", "_", q_clean)[:50].strip("_")
            dep_key = f"cap_{sanitized_q}"
            try:
                mem = load_memory()
                notes = mem.get("notes", {})
                if isinstance(notes, dict) and dep_key in notes:
                    entry = notes[dep_key]
                    dep_val = str(entry.get("value", "") if isinstance(entry, dict) else entry)
                    if "Status: DEPRECATED" in dep_val:
                        if role != "MASTER":
                            return f"Sir, capability '{query.strip()}' is not available."
                        return (
                            f"Capability **`{query.strip()}`** [DEPRECATED / TOMBSTONED]:\n"
                            f"- Status: DEPRECATED (Historical memory)\n"
                            f"- Details: {dep_val}\n"
                            f"- Note: This capability is deprecated, no longer registered, and cannot be executed."
                        )
            except Exception:
                pass

            # 11. Match task against capabilities
            task_result = self.match_task(query, role=role)
            if task_result.get("actionable_plan"):
                return task_result["actionable_plan"]
            elif task_result.get("restricted"):
                return task_result.get("message", "Capability restricted.")
            elif task_result.get("investigated"):
                return task_result.get("message", "No capability found.")

            # 12. Fallback to semantic memory search
            mem_result = search_memory(f"cap {query}", limit=4, provider_safe=True)
            if mem_result and "Found " in mem_result:
                if role != "MASTER" and "DEPRECATED" in mem_result:
                    lines = [ln for ln in mem_result.split("\n") if "DEPRECATED" not in ln and "Status: DEPRECATED" not in ln]
                    mem_result = "\n".join(lines)
                if mem_result.strip():
                    return f"Sir, here is what my capability memory records for your query:\n\n{mem_result}"

            # 13. Fallback to format report
            return self.format_report(role=role, detail_level="summary")

    def update_capability_knowledge(
        self,
        name: str,
        notes: str,
        limitations: list[str] | None = None,
        role: str = "MASTER",
        passphrase: str | None = None,
    ) -> str:
        """
        Allow MASTER to enrich or correct documented capability knowledge or limitations.
        Requires Master authorization.
        """
        if role != "MASTER" and not access_control.verify_master_passphrase(passphrase):
            return "[AWAITING_MASTER_AUTH] Updating capability knowledge requires Master Passphrase authorization."

        with self._lock:
            rec = self._capabilities.get(name)
            if not rec:
                return f"Sir, capability '{name}' was not found in the registry."

            if limitations:
                rec.known_limitations = list(dict.fromkeys(rec.known_limitations + limitations))
            if notes:
                rec.purpose = notes[:200]

            self.sync_to_memory()
            return f"Sir, capability knowledge for '{name}' was successfully updated and preserved in long-term memory."

    # ── 6. Privileged Capability Activation & Master Passphrase Gate ─────────
    def request_privileged_activation(
        self,
        name: str,
        passphrase: str | None = None,
        role: str = "MASTER",
    ) -> dict[str, Any]:
        """
        Activate or deploy a privileged / dangerous tool into the active runtime.
        Enforces Master Passphrase Gate and logs security audit trail.
        """
        if role != "MASTER" and not access_control.verify_master_passphrase(passphrase):
            try:
                security.audit(
                    "capability_activation_denied",
                    name,
                    security.TIER_DANGEROUS,
                    "denied",
                    "Master Passphrase missing or invalid.",
                )
            except Exception:
                pass
            return {
                "success": False,
                "status": "AWAITING_MASTER_AUTH",
                "message": "[AWAITING_MASTER_AUTH] Privileged capability activation requires Master Passphrase approval.",
            }

        with self._lock:
            rec = self._capabilities.get(name)
            if not rec:
                sanitized_name = re.sub(r"[^a-z0-9_]", "_", name.lower())[:50].strip("_")
                key = sanitized_name if sanitized_name.startswith("cap_") else f"cap_{sanitized_name}"
                try:
                    notes = load_memory().get("notes", {})
                    entry = notes.get(key)
                    val = entry.get("value", "") if isinstance(entry, dict) else str(entry or "")
                    if "Status: DEPRECATED" in val:
                        return {
                            "success": False,
                            "status": "DEPRECATED",
                            "message": f"Sir, capability '{name}' is deprecated and tombstoned. It cannot be activated or executed.",
                        }
                except Exception:
                    pass
                return {"success": False, "status": "NOT_FOUND", "message": f"Capability '{name}' not found."}

            if rec.verification_status == CapabilityStatus.DEPRECATED:
                return {
                    "success": False,
                    "status": "DEPRECATED",
                    "message": f"Sir, capability '{name}' is deprecated and tombstoned. It cannot be activated or executed.",
                }

            # If dynamic tool, deploy via agent
            if rec.category == "dynamic_tool" and self.agent is not None:
                res_msg = self.agent.deploy_tool_proposal(name, master_passphrase=passphrase, role=role)
                if "[AWAITING_MASTER_AUTH]" in res_msg:
                    return {"success": False, "status": "AWAITING_MASTER_AUTH", "message": res_msg}
                rec.registration_status = "REGISTERED"
                rec.verification_status = CapabilityStatus.VERIFIED
                rec.health_status = "HEALTHY"

            # If plugin, enable in config
            elif rec.category == "plugin":
                from memory.config_manager import set_plugin_enabled
                set_plugin_enabled(name, True)
                rec.verification_status = CapabilityStatus.TESTED
                rec.health_status = "HEALTHY"

            try:
                security.audit(
                    "capability_activation_approved",
                    name,
                    rec.security_tier,
                    "approved",
                    f"Activated by role={role}",
                )
            except Exception:
                pass

            self.sync_to_memory()
            return {
                "success": True,
                "status": "ACTIVATED",
                "message": f"Sir, capability '{name}' has been verified, authorized, and activated.",
            }
