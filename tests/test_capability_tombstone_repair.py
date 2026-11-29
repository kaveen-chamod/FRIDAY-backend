"""
tests/test_capability_tombstone_repair.py

Regression tests for F.R.I.D.A.Y. capability tombstone lifecycle transitions,
idempotent disputed-record upsert, and SQLite persistence uniqueness.
"""
from __future__ import annotations

from pathlib import Path
import pytest

from memory import memory_manager as mm
from memory.memory_safety import can_supersede
from memory.memory_store import database_path, save_snapshot, load_snapshot
from memory.semantic_memory import remember_fact
from app.capability_engine import CapabilityEngine


@pytest.fixture(autouse=True)
def isolated_memory_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate memory files, SQLite database, and audit anchors per test."""
    test_base = tmp_path / "jarvis_base"
    test_base.mkdir(parents=True, exist_ok=True)
    (test_base / "config").mkdir(parents=True, exist_ok=True)
    test_db = test_base / "memory" / "long_term.json"
    test_db.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mm, "BASE_DIR", test_base)
    monkeypatch.setattr(mm, "MEMORY_PATH", test_db)
    yield


# ── Test 1: First Tombstone Lifecycle Transition ──────────────────────────────
def test_first_tombstone_lifecycle_transition():
    """
    Ensure remember_fact(..., source="capability_tombstone") performs an authoritative
    lifecycle transition on existing capability records:
    - Status updated to 'deprecated'
    - Original provenance ('user_stated') remains intact
    - Original verification status ('user_confirmed') remains intact
    - Legacy note updated to Status: DEPRECATED with pinned=False
    """
    # 1. Store active capability fact as user_stated
    init_content = "Tool: staged_sensor [tool] | Status: CONFIGURED"
    record = remember_fact(
        key="cap_staged_sensor",
        content=init_content,
        category="notes",
        source="user_stated",
        importance=0.8,
    )
    assert record["status"] == "active"
    assert record["source"] == "user_stated"
    assert record["verification_status"] == "user_confirmed"
    assert record["pinned"] is True
    assert record["retention_class"] == "system_capability"

    mem_before = mm.load_memory()
    assert mem_before["notes"]["cap_staged_sensor"]["pinned"] is True
    assert "Status: CONFIGURED" in mem_before["notes"]["cap_staged_sensor"]["value"]

    # 2. Tombstone the capability
    tombstone_content = "Tool: staged_sensor [tool] | Status: DEPRECATED"
    updated_record = remember_fact(
        key="cap_staged_sensor",
        content=tombstone_content,
        category="notes",
        source="capability_tombstone",
        importance=0.2,
    )

    # 3. Verify semantic memory record properties
    assert updated_record["status"] == "deprecated"
    assert updated_record["content"] == "cap_staged_sensor: Tool: staged_sensor [tool] | Status: DEPRECATED"
    assert updated_record["source"] == "user_stated"  # Original provenance intact!
    assert updated_record["verification_status"] == "user_confirmed"  # Not falsely downgraded/upgraded!
    assert updated_record["pinned"] is False
    assert updated_record["retention_class"] == "system_capability"
    assert any(h.get("source") == "capability_tombstone" for h in updated_record.get("source_history", []))

    # 4. Verify legacy note in memory store
    mem_after = mm.load_memory()
    note = mem_after["notes"]["cap_staged_sensor"]
    assert note["pinned"] is False
    assert note["retention_class"] == "system_capability"
    assert "Status: DEPRECATED" in note["value"]


# ── Test 2: Repeated Tombstone Transition is Idempotent ───────────────────────
def test_repeated_tombstone_transition_idempotent():
    """
    Ensure subsequent tombstone calls do not corrupt memory or create duplicate records.
    """
    # Initial capability
    remember_fact("cap_repeat_tool", "Tool: repeat [tool] | Status: CONFIGURED", source="user_stated")

    # First tombstone
    tombstone_val = "Tool: repeat [tool] | Status: DEPRECATED"
    r1 = remember_fact("cap_repeat_tool", tombstone_val, source="capability_tombstone")
    assert r1["status"] == "deprecated"

    # Second tombstone
    r2 = remember_fact("cap_repeat_tool", tombstone_val, source="capability_tombstone")
    assert r2["status"] == "deprecated"
    assert r2["id"] == r1["id"]

    mem = mm.load_memory()
    matching_memories = [m for m in mem["memories"] if m.get("id") == "semantic:notes:cap_repeat_tool"]
    assert len(matching_memories) == 1, "Duplicate semantic memory records created!"


# ── Test 3: Idempotent Disputed Record Upsert in add_memory_record ────────────
def test_idempotent_disputed_record_upsert():
    """
    Ensure that when lower-trust claim fails can_supersede() and generates a deterministic
    disputed ID, repeating the call updates the existing disputed row rather than appending
    a duplicate ID to records, preventing UNIQUE constraint violations in SQLite.
    """
    # 1. Create a user_stated record
    high_trust_item = {
        "id": "semantic:preferences:theme",
        "type": "semantic",
        "content": "theme: dark",
        "source": "user_stated",
        "verification_status": "user_confirmed",
    }
    mm.add_memory_record(high_trust_item, actor="user", reason="initial user theme")

    # 2. Add conflicting lower-trust claim (observed)
    conflicting_item_1 = {
        "id": "semantic:preferences:theme",
        "type": "semantic",
        "content": "theme: light",
        "source": "observed",
        "verification_status": "unverified",
    }
    r1 = mm.add_memory_record(conflicting_item_1, actor="system", reason="observed light theme")
    assert ":disputed:" in r1["id"]
    disputed_id = r1["id"]

    # 3. Add the exact same conflicting lower-trust claim a second time
    conflicting_item_2 = {
        "id": "semantic:preferences:theme",
        "type": "semantic",
        "content": "theme: light",
        "source": "observed",
        "verification_status": "unverified",
    }
    r2 = mm.add_memory_record(conflicting_item_2, actor="system", reason="observed light theme second time")
    assert r2["id"] == disputed_id

    # 4. Check memory store records list: must not have duplicate IDs
    mem = mm.load_memory()
    disputed_records = [m for m in mem["memories"] if m.get("id") == disputed_id]
    assert len(disputed_records) == 1, f"Expected exactly 1 disputed record, found {len(disputed_records)}!"

    # 5. Verify SQLite save_snapshot succeeds with 0 errors
    save_snapshot(mm.MEMORY_PATH, mem)
    loaded = load_snapshot(mm.MEMORY_PATH)
    assert loaded is not None
    loaded_disputed = [m for m in loaded["memories"] if m.get("id") == disputed_id]
    assert len(loaded_disputed) == 1


# ── Test 4: Capability Engine Stale Sync Updates Note from CONFIGURED to DEPRECATED
def test_capability_engine_sync_tombstone_flow():
    """
    Verify full end-to-end CapabilityEngine.sync_to_memory() stale capability handling:
    - Note transitions from CONFIGURED to DEPRECATED.
    - No UNIQUE constraint errors are raised.
    - Second sync run performs 0 writes.
    """
    # Initial state with a stale capability in notes and semantic memory
    stale_note_val = "Tool: staged_sensor [tool] | Status: CONFIGURED"
    remember_fact("cap_staged_sensor", stale_note_val, source="user_stated")

    mem_init = mm.load_memory()
    assert "Status: CONFIGURED" in mem_init["notes"]["cap_staged_sensor"]["value"]

    engine = CapabilityEngine()
    engine.discover_all()

    # Verify cap_staged_sensor is not active
    assert "staged_sensor" not in engine._capabilities

    # Run sync: should tombstone cap_staged_sensor without UNIQUE constraint error
    synced_count = engine.sync_to_memory()
    assert synced_count > 0

    mem_after = mm.load_memory()
    note_after = mem_after["notes"]["cap_staged_sensor"]
    assert "Status: DEPRECATED" in note_after["value"]
    assert note_after["pinned"] is False

    # Second sync: should detect Status: DEPRECATED and execute 0 writes
    second_sync = engine.sync_to_memory()
    assert second_sync == 0


# ── Test 5: Global Trust Rules and can_supersede Remain Uncompromised ─────────
def test_global_trust_rules_uncompromised():
    """
    Ensure can_supersede() and trust levels for normal operations remain strict.
    """
    high = {"source": "user_stated", "verification_status": "user_confirmed"}
    low = {"source": "model_inferred", "verification_status": "unverified"}
    observed = {"source": "observed", "verification_status": "unverified"}
    tombstone = {"source": "capability_tombstone", "verification_status": "unverified"}

    assert can_supersede(low, high) is False
    assert can_supersede(observed, high) is False
    assert can_supersede(tombstone, high) is False
    assert can_supersede(high, low) is True


# ── Test 6: Snapshot Deduplication Discards Identical Duplicates ──────────────
def test_save_snapshot_identical_duplicate_discarded(tmp_path: Path):
    """
    Ensure save_snapshot discards redundant identical copies sharing the same ID,
    preventing SQLite UNIQUE constraint errors without corrupting data.
    """
    test_db = tmp_path / "dedup.db"
    snapshot_data = {
        "memories": [
            {
                "id": "semantic:notes:cap_test_tool",
                "content": "cap_test_tool: Tool content",
                "source": "user_stated",
                "verification_status": "user_confirmed",
                "privacy_class": "personal",
            },
            {
                "id": "semantic:notes:cap_test_tool",
                "content": "cap_test_tool: Tool content",
                "source": "user_stated",
                "verification_status": "user_confirmed",
                "privacy_class": "personal",
            },
        ]
    }
    save_snapshot(test_db, snapshot_data)
    loaded = load_snapshot(test_db)
    assert len(loaded["memories"]) == 1
    assert loaded["memories"][0]["id"] == "semantic:notes:cap_test_tool"


# ── Test 7: Snapshot Deduplication Preserves Conflicting Duplicates ───────────
def test_save_snapshot_conflicting_duplicate_preserved(tmp_path: Path):
    """
    Ensure save_snapshot does not silently drop conflicting rows sharing the same ID;
    instead it assigns a :conflict: suffix, marks status='disputed', and registers an
    unresolved conflict record.
    """
    test_db = tmp_path / "conflict.db"
    snapshot_data = {
        "memories": [
            {
                "id": "semantic:notes:cap_conflict_tool",
                "content": "cap_conflict_tool: Version A",
                "source": "user_stated",
                "verification_status": "user_confirmed",
                "privacy_class": "personal",
            },
            {
                "id": "semantic:notes:cap_conflict_tool",
                "content": "cap_conflict_tool: Version B (conflicting)",
                "source": "observed",
                "verification_status": "unverified",
                "privacy_class": "personal",
            },
        ]
    }
    save_snapshot(test_db, snapshot_data)
    loaded = load_snapshot(test_db)
    assert len(loaded["memories"]) == 2
    ids = {m["id"] for m in loaded["memories"]}
    assert "semantic:notes:cap_conflict_tool" in ids
    conflict_id = [mid for mid in ids if ":conflict:" in mid][0]
    assert conflict_id.startswith("semantic:notes:cap_conflict_tool:conflict:")

    # Verify conflict record was created
    assert len(loaded["conflicts"]) == 1
    conf = loaded["conflicts"][0]
    assert conf["memory_a"] == "semantic:notes:cap_conflict_tool"
    assert conf["memory_b"] == conflict_id
    assert conf["status"] == "unresolved"


# ── Test 8: Orphan Links and Foreign Keys Handled Safely ──────────────────────
def test_save_snapshot_orphan_links_and_conflicts_safe(tmp_path: Path):
    """
    Ensure save_snapshot safely skips orphan links or invalid conflict references
    rather than failing on SQLite foreign key constraints.
    """
    test_db = tmp_path / "orphan.db"
    snapshot_data = {
        "memories": [
            {
                "id": "semantic:notes:cap_valid_1",
                "content": "valid memory 1",
                "source": "user_stated",
                "verification_status": "user_confirmed",
                "privacy_class": "personal",
            }
        ],
        "memory_links": [
            {
                "source_id": "semantic:notes:cap_valid_1",
                "target_id": "semantic:notes:cap_nonexistent",
                "relation": "references",
            }
        ],
        "conflicts": [
            {
                "id": "conflict:dummy",
                "memory_a": "semantic:notes:cap_valid_1",
                "memory_b": "semantic:notes:cap_nonexistent",
                "status": "unresolved",
            }
        ],
    }
    save_snapshot(test_db, snapshot_data)
    loaded = load_snapshot(test_db)
    assert len(loaded["memories"]) == 1
    assert len(loaded["memory_links"]) == 0
    assert len(loaded["conflicts"]) == 0


# ── Test 9: Privileged Activation Rejection for Deprecated Capability ─────────
def test_request_privileged_activation_deprecated_capability():
    """
    Ensure request_privileged_activation returns status='DEPRECATED' when invoked
    for a capability that is tombstoned/deprecated in memory notes.
    """
    tombstone_content = "Tool: old_sensor [tool] | Status: DEPRECATED"
    remember_fact("cap_old_sensor", tombstone_content, source="capability_tombstone")

    engine = CapabilityEngine()
    engine.discover_all()

    res = engine.request_privileged_activation("old_sensor", role="MASTER")
    assert res["success"] is False
    assert res["status"] == "DEPRECATED"
    assert "deprecated and tombstoned" in res["message"]

