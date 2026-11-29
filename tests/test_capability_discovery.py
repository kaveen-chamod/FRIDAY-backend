"""
tests/test_capability_discovery.py — Comprehensive unit & integration tests
for F.R.I.D.A.Y.'s Autonomous Capability Discovery, Knowledge, and Self-Audit Engine.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
import pytest

from app import access_control
from app.capability_engine import (
    CapabilityEngine,
    CapabilityRecord,
    CapabilityStatus,
    _compute_schema_fingerprint,
    _compute_source_hash,
)
from core import security


# ── Test 1: Capability Discovery from Existing Registries ──────────────────────
def test_capability_discovery_from_registries():
    """Verify discovery discovers core tools, actions, plugins, and dynamic tools."""
    engine = CapabilityEngine()
    caps = engine.discover_all()

    assert len(caps) >= 15, "Should discover core tools and system capabilities"

    # Core tools present
    assert "schedule_reminder" in caps
    assert "system_status" in caps
    assert "save_memory" in caps
    assert "list_capabilities" in caps

    core_tool = caps["schedule_reminder"]
    assert core_tool.category == "core_tool"
    assert "task_description" in core_tool.required_parameters
    assert "time_expression" in core_tool.required_parameters
    assert not core_tool.is_cloud
    assert "MASTER" in core_tool.permissions
    assert "GUEST" in core_tool.permissions  # Accessible to guests

    # Actions present
    assert "weather_report" in caps or "battery_status" in caps
    if "weather_report" in caps:
        weather_cap = caps["weather_report"]
        assert weather_cap.category == "action"
        assert weather_cap.is_cloud is True
        assert weather_cap.security_tier == security.TIER_SAFE


# ── Test 2: Detection of Changed or Updated Capabilities ──────────────────────
def test_detection_of_changed_capabilities():
    """Verify that updating a capability's schema or description triggers change detection."""
    engine = CapabilityEngine()
    caps = engine.discover_all()

    assert "schedule_reminder" in caps
    original_fp = engine._previous_fingerprints["schedule_reminder"]

    # Modify parameters and discover again
    changed_logs = []
    engine._logger = lambda msg: changed_logs.append(msg)

    with patch("app.agent._CORE_TOOLS", [
        {
            "name": "schedule_reminder",
            "description": "Updated description for scheduling reminders.",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "task_description": {"type": "STRING"},
                    "time_expression": {"type": "STRING"},
                    "new_field": {"type": "STRING"},
                },
                "required": ["task_description", "time_expression"],
            },
        }
    ]):
        updated_caps = engine.discover_all()
        new_fp = engine._previous_fingerprints["schedule_reminder"]

        assert new_fp != original_fp
        assert any("Detected changed capability: 'schedule_reminder'" in log for log in changed_logs)
        assert updated_caps["schedule_reminder"].description == "Updated description for scheduling reminders."


# ── Test 3: Memory Save and Recall Using Actual Memory Interfaces ─────────────
def test_memory_save_and_recall_interfaces():
    """Verify capability memory uses actual registered memory interfaces (remember_fact / search_memory)."""
    engine = CapabilityEngine()
    engine.discover_all()

    # Sync to memory
    synced = engine.sync_to_memory()
    assert synced >= 0

    # Query capability knowledge
    res = engine.query_capabilities("schedule_reminder", role="MASTER")
    assert "schedule_reminder" in res
    assert "Required Parameters" in res or "task_description" in res

    # Check search memory retrieval
    search_res = engine.query_capabilities("reminders", role="MASTER")
    assert search_res is not None
    assert len(search_res) > 0


# ── Test 4: Duplicate Prevention in Long-Term Memory ─────────────────────────
def test_duplicate_prevention_in_memory():
    """Verify syncing multiple times with identical capabilities does not duplicate entries."""
    engine = CapabilityEngine()
    engine.discover_all()

    # First sync writes entries
    first_sync = engine.sync_to_memory()

    # Second sync should detect matching stored content and skip redundant writes
    second_sync = engine.sync_to_memory()
    assert second_sync == 0, "Second sync with unchanged capabilities should not re-write facts"


# ── Test 5: Handling of Failed Memory Persistence ─────────────────────────────
def test_handling_of_failed_memory_persistence():
    """Verify that exceptions in persistence/memory storage are handled gracefully without crashing."""
    engine = CapabilityEngine()
    engine.discover_all()

    with patch("memory.semantic_memory.remember_fact", side_effect=OSError("Disk write error")):
        # Should not raise exception
        synced = engine.sync_to_memory()
        assert synced == 0


# ── Test 6: Permission and Role Reporting (MASTER vs. Other Roles) ───────────
def test_role_filtered_reporting():
    """Verify GUEST sees only guest tools while MASTER sees complete system capabilities."""
    engine = CapabilityEngine()
    engine.discover_all()

    guest_report = engine.format_report(role="GUEST", detail_level="summary")
    master_report = engine.format_report(role="MASTER", detail_level="detailed")

    # GUEST assertions
    assert "GUEST" in guest_report
    assert "`weather_report`" in guest_report or "`schedule_reminder`" in guest_report
    # GUEST must NOT see dangerous / admin tools
    assert "`open_app`" not in guest_report
    assert "`code_helper`" not in guest_report
    assert "`purge_memory`" not in guest_report
    assert "`memory_import`" not in guest_report

    # MASTER assertions
    assert "MASTER" in master_report
    assert "`code_helper`" in master_report
    assert "`purge_memory`" in master_report
    assert "`save_memory`" in master_report
    assert "Required Parameters" in master_report


# ── Test 7: Unavailable Dependencies Leading to UNAVAILABLE Status ────────────
def test_unavailable_dependency_status():
    """Verify a capability with missing module dependencies is marked UNAVAILABLE."""
    engine = CapabilityEngine()
    engine.discover_all()

    # Create a synthetic capability with a missing dependency
    rec = CapabilityRecord(
        name="test_missing_tool",
        purpose="Test missing dependency",
        description="A tool that requires non_existent_library_abc123",
        category="action",
        dependencies=["non_existent_library_abc123_xyz"],
        permissions=["MASTER"],
        security_tier="SAFE",
        registration_status="REGISTERED",
        verification_status=CapabilityStatus.REGISTERED,
    )
    engine._capabilities["test_missing_tool"] = rec

    audited = engine.audit_capability("test_missing_tool")
    assert audited.verification_status == CapabilityStatus.UNAVAILABLE
    assert audited.health_status == "UNAVAILABLE"
    assert "missing or not installed" in str(audited.last_error)


# ── Test 8: Failed Health Check Leading to FAILED Status ──────────────────────
def test_failed_health_check_status():
    """Verify an invalid or crashed capability is marked FAILED."""
    mock_agent = MagicMock()
    mock_action = MagicMock()
    mock_action.valid = False
    mock_action.error = "Module syntax error: invalid token on line 42"
    mock_agent.actions._actions = {"crashed_action": mock_action}
    mock_agent.actions.has.return_value = True

    engine = CapabilityEngine(agent=mock_agent)
    engine.discover_all()

    rec = CapabilityRecord(
        name="crashed_action",
        purpose="Crashed action test",
        description="Fails during execution",
        category="action",
        permissions=["MASTER"],
        security_tier="SAFE",
        registration_status="REGISTERED",
    )
    engine._capabilities["crashed_action"] = rec

    audited = engine.audit_capability("crashed_action")
    assert audited.verification_status == CapabilityStatus.FAILED
    assert audited.health_status == "FAILED"
    assert "invalid token" in str(audited.last_error)


# ── Test 9: Unverified Capability Reporting ──────────────────────────────────
def test_unverified_capability_reporting():
    """Verify capabilities are never claimed VERIFIED merely because code exists."""
    engine = CapabilityEngine()
    engine.discover_all()

    # Add newly discovered unverified action
    rec = CapabilityRecord(
        name="newly_discovered_script",
        purpose="Unverified script",
        description="Discovered in filesystem without test or registration",
        category="action",
        permissions=["MASTER"],
        security_tier="SENSITIVE",
        registration_status="UNREGISTERED",
        verification_status=CapabilityStatus.DISCOVERED,
    )
    engine._capabilities["newly_discovered_script"] = rec

    audited = engine.audit_capability("newly_discovered_script")
    assert audited.verification_status != CapabilityStatus.VERIFIED
    assert audited.verification_status == CapabilityStatus.DISCOVERED


# ── Test 10: Restricted Role Cannot Access Privileged Capabilities ─────────────
def test_restricted_role_cannot_access_privileged_capabilities():
    """Verify GUEST cannot query or execute privileged capabilities."""
    engine = CapabilityEngine()
    engine.discover_all()

    # GUEST tries to query privileged tool
    res = engine.query_capabilities("purge_memory", role="GUEST")
    assert "restricted and not accessible" in res.lower()

    # Verification via access_control
    tokens = access_control.enter_request_context("GUEST")
    try:
        assert not access_control.role_for_tool("purge_memory")
        assert not access_control.role_for_tool("code_helper")
        assert access_control.role_for_tool("weather_report")
    finally:
        access_control.leave_request_context(tokens)


# ── Test 11: Master Approval Workflow for Privileged Activation ───────────────
def test_master_approval_workflow_for_privileged_activation():
    """Verify activation of privileged tools requires valid Master Passphrase."""
    engine = CapabilityEngine()
    engine.discover_all()

    # Register a dynamic tool
    rec = CapabilityRecord(
        name="staged_dynamic_sensor",
        purpose="Dynamic sensor tool",
        description="Staged proposal",
        category="dynamic_tool",
        security_tier="DANGEROUS",
        registration_status="UNREGISTERED",
        verification_status=CapabilityStatus.CONFIGURED,
    )
    engine._capabilities["staged_dynamic_sensor"] = rec

    # Attempt activation as GUEST without passphrase -> Denied
    denied_res = engine.request_privileged_activation(
        name="staged_dynamic_sensor",
        passphrase="wrong_passphrase",
        role="GUEST",
    )
    assert denied_res["success"] is False
    assert denied_res["status"] == "AWAITING_MASTER_AUTH"

    # Mock Master Passphrase verification
    with patch("app.access_control.verify_master_passphrase", return_value=True):
        approved_res = engine.request_privileged_activation(
            name="staged_dynamic_sensor",
            passphrase="valid_master_secret_12345",
            role="MASTER",
        )
        assert approved_res["success"] is True
        assert approved_res["status"] == "ACTIVATED"


# ── Test 12: Agent Integration with Core Capability Tools ─────────────────────
def test_agent_core_tool_dispatch_integration():
    """Verify FridayAgent dispatches list_capabilities and audit_capabilities cleanly."""
    from app.agent import FridayAgent
    mock_bridge = MagicMock()
    with patch("app.agent._api_key", return_value="dummy_key_12345"), \
         patch("google.genai.Client"):
        agent = FridayAgent(bridge=mock_bridge)
        
        # Test list_capabilities
        list_res = agent._dispatch_core_tool("list_capabilities", {"category": "all", "detail_level": "summary"})
        assert "# F.R.I.D.A.Y. Capability Report" in list_res
        
        # Test audit_capabilities (all)
        audit_res = agent._dispatch_core_tool("audit_capabilities", {})
        assert "# F.R.I.D.A.Y. Capability Report" in audit_res
        
        # Test audit_capabilities (single tool)
        single_res = agent._dispatch_core_tool("audit_capabilities", {"capability_name": "schedule_reminder"})
        parsed = json.loads(single_res)
        assert parsed["name"] == "schedule_reminder"
        assert parsed["verification_status"] == CapabilityStatus.VERIFIED


# ── Test 13: Agent Dispatch Role Protection ──────────────────────────────────
def test_agent_dispatch_blocks_privileged_for_guest():
    """Verify FridayAgent._dispatch blocks GUEST from calling privileged tools."""
    from app.agent import FridayAgent
    mock_bridge = MagicMock()
    with patch("app.agent._api_key", return_value="dummy_key_12345"), \
         patch("google.genai.Client"):
        agent = FridayAgent(bridge=mock_bridge)
        
        tokens = access_control.enter_request_context("GUEST")
        try:
            # GUEST invoking dangerous or privileged tool is rejected
            res = agent._dispatch("purge_memory", {"entity": "test"})
            assert "not permitted" in res.lower() or "denied" in res.lower()
        finally:
            access_control.leave_request_context(tokens)


# ── Test 14: Source Code Fingerprinting and Safe Hash Calculation ─────────────
def test_source_code_fingerprinting_safety(tmp_path):
    """Verify safe calculation of SHA-256 source_hash without executing code."""
    # 1. Non-existent file returns empty string safely
    assert _compute_source_hash(tmp_path / "non_existent.py") == ""
    assert _compute_source_hash(None) == ""

    # 2. Valid local Python file returns 16-hex hash
    sample_file = tmp_path / "sample_action.py"
    sample_file.write_text("def run():\n    return 'safe'\n", encoding="utf-8")
    src_hash1 = _compute_source_hash(sample_file)
    assert len(src_hash1) == 16
    assert isinstance(src_hash1, str)

    # 3. Content modification changes source_hash
    sample_file.write_text("def run():\n    return 'modified'\n", encoding="utf-8")
    src_hash2 = _compute_source_hash(sample_file)
    assert src_hash2 != src_hash1

    # 4. Engine discovery populates source_hash for core tools and actions
    engine = CapabilityEngine()
    caps = engine.discover_all()
    core_rec = caps["schedule_reminder"]
    assert core_rec.source_hash != ""
    assert len(core_rec.source_hash) == 16
    assert core_rec.schema_fingerprint != ""
    # Ensure schema_fingerprint and source_hash are separate fields
    assert core_rec.source_hash != core_rec.schema_fingerprint


# ── Test 15: Detection of Implementation Changes with Unchanged Schema ────────
def test_detection_of_implementation_changes_with_unchanged_schema():
    """Verify that updating source implementation while keeping schema unchanged triggers change log."""
    engine = CapabilityEngine()
    engine.discover_all()

    logged_msgs = []
    engine._logger = lambda msg: logged_msgs.append(msg)

    # Simulate an implementation change for schedule_reminder where schema is identical
    original_fp = engine._previous_fingerprints["schedule_reminder"]
    original_src = engine._previous_source_hashes["schedule_reminder"]

    # Invalidate source hash artificially to simulate code edit in app/agent.py
    with patch("app.capability_engine._compute_source_hash", return_value="f" * 16):
        engine.discover_all()

    # Verify detection message specifically notes implementation update with unchanged schema
    assert any(
        "Detected changed capability: 'schedule_reminder' (implementation code updated; schema unchanged)." in msg
        for msg in logged_msgs
    )


# ── Test 16: Stale Capability Memory Tombstoning on Removal ───────────────────
def test_stale_capability_memory_tombstoning():
    """Verify persisted cap_* records not in discovered capabilities are marked DEPRECATED."""
    engine = CapabilityEngine()
    engine.discover_all()

    legacy_note = {
        "value": "Tool: legacy_tool [action] | Type: Local | Tier: SAFE | Status: REGISTERED | Roles: MASTER | ReqParams: None | Purpose: Old capability",
        "updated_at": "2026-01-01T10:00:00",
    }

    mock_notes = {
        "cap_legacy_tool": legacy_note,
    }

    recorded_facts = []

    def mock_remember(key, content, category, source, importance):
        recorded_facts.append({"key": key, "content": content, "source": source, "importance": importance})

    with patch("app.capability_engine.load_memory", return_value={"notes": mock_notes}), \
         patch("memory.semantic_memory.remember_fact", side_effect=mock_remember):
        synced = engine.sync_to_memory()

    assert synced >= 1
    # Check that cap_legacy_tool was tombstoned
    tombstoned = [f for f in recorded_facts if f["key"] == "cap_legacy_tool"]
    assert len(tombstoned) == 1
    assert "Status: DEPRECATED" in tombstoned[0]["content"]
    assert "Old capability" in tombstoned[0]["content"]  # Preserved original discovery info
    assert tombstoned[0]["source"] == "capability_tombstone"
    assert tombstoned[0]["importance"] <= 0.3  # Deprecated facts have lowered importance


# ── Test 17: Prevention of Repeated Writes for Tombstoned Capabilities ────────
def test_tombstone_repeated_writes_prevented():
    """Verify that already tombstoned capabilities do not trigger repeated writes."""
    engine = CapabilityEngine()
    engine.discover_all()

    already_tombstoned_note = {
        "value": "Tool: legacy_tool [action] | Type: Local | Tier: SAFE | Status: DEPRECATED | Roles: MASTER | ReqParams: None | Purpose: Old capability",
        "updated_at": "2026-01-01T10:00:00",
    }

    mock_notes = {
        "cap_legacy_tool": already_tombstoned_note,
    }

    recorded_facts = []

    def mock_remember(key, content, category, source, importance):
        recorded_facts.append({"key": key, "content": content})

    with patch("app.capability_engine.load_memory", return_value={"notes": mock_notes}), \
         patch("memory.semantic_memory.remember_fact", side_effect=mock_remember):
        # All active tools are already stored (let's simulate they match or active write only)
        engine.sync_to_memory()

    # cap_legacy_tool must NOT have been re-written since it is already DEPRECATED
    assert not any(f["key"] == "cap_legacy_tool" for f in recorded_facts)


# ── Test 18: Deprecated Capability Never Presented as Available or Executable ──
def test_deprecated_capability_never_active_or_executable():
    """Verify audit and activation reject tombstoned capabilities."""
    engine = CapabilityEngine()
    engine.discover_all()

    tombstoned_note = {
        "value": "Tool: obsolete_cmd [action] | Type: Local | Tier: SAFE | Status: DEPRECATED | Roles: MASTER | Purpose: Obsolete command",
    }

    with patch("app.capability_engine.load_memory", return_value={"notes": {"cap_obsolete_cmd": tombstoned_note}}):
        # 1. Audit capability returns DEPRECATED status and UNAVAILABLE health
        audit_res = engine.audit_capability("obsolete_cmd")
        assert audit_res.verification_status == CapabilityStatus.DEPRECATED
        assert audit_res.health_status == "UNAVAILABLE"
        assert "tombstoned" in audit_res.last_error or "deprecated" in audit_res.last_error

        # 2. Attempted activation is rejected
        rec = CapabilityRecord(
            name="obsolete_cmd",
            purpose="Obsolete",
            description="Obsolete",
            category="action",
            verification_status=CapabilityStatus.DEPRECATED,
        )
        engine._capabilities["obsolete_cmd"] = rec
        act_res = engine.request_privileged_activation("obsolete_cmd", role="MASTER")
        assert act_res["success"] is False
        assert act_res["status"] == "DEPRECATED"
        assert "cannot be activated" in act_res["message"]


# ── Test 19: Deprecated Capabilities Role Isolation (MASTER vs GUEST) ─────────
def test_deprecated_capability_role_isolation():
    """Verify MASTER can inspect deprecated historical capabilities while GUEST cannot."""
    engine = CapabilityEngine()
    engine.discover_all()

    tombstoned_note = {
        "value": "Tool: old_admin_tool [core_tool] | Type: Local | Tier: DANGEROUS | Status: DEPRECATED | Roles: MASTER | Purpose: Privileged admin tool",
    }

    with patch("app.capability_engine.load_memory", return_value={"notes": {"cap_old_admin_tool": tombstoned_note}}):
        # 1. MASTER report contains Tombstoned section
        master_report = engine.format_report(role="MASTER", detail_level="summary")
        assert "## 🪦 Deprecated / Tombstoned Capabilities (Historical)" in master_report
        assert "old_admin_tool" in master_report

        # 2. GUEST report NEVER contains Tombstoned section or mentions old_admin_tool
        guest_report = engine.format_report(role="GUEST", detail_level="summary")
        assert "Deprecated / Tombstoned" not in guest_report
        assert "old_admin_tool" not in guest_report

        # 3. Direct query by MASTER reveals tombstoned details
        master_query = engine.query_capabilities("old_admin_tool", role="MASTER")
        assert "DEPRECATED" in master_query
        assert "cannot be executed" in master_query

        # 4. Direct query by GUEST refuses to leak historical/privileged details
        guest_query = engine.query_capabilities("old_admin_tool", role="GUEST")
        assert "is not available" in guest_query
        assert "DANGEROUS" not in guest_query
        assert "Privileged admin tool" not in guest_query


