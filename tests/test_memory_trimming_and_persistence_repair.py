"""
tests/test_memory_trimming_and_persistence_repair.py

Automated unit and integration tests verifying the memory trimming,
capability persistence, deduplication, and batch persistence repairs.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch
import pytest

from memory.memory_manager import (
    MEMORY_MAX_CHARS,
    NON_EVICTABLE_PERSISTENCE_KEYS,
    PROTECTED_RETENTION_CLASSES,
    _all_entries,
    _evictable_dict_payload,
    _trim_to_limit,
    _recursive_update,
    batch_memory_sync,
    load_memory,
    save_memory,
    update_memory,
)
from memory.semantic_memory import remember_fact
from app.capability_engine import CapabilityEngine, CapabilityRecord, CapabilityStatus


# ── Test 1: Trimming Budget Ignores Normalized SQLite Tables ──────────────────
def test_trimming_budget_ignores_non_evictable_tables():
    """
    Ensure _trim_to_limit() calculates its budget using only evictable dictionary
    state, ignoring large normalized tables (memories, audit_log, links).
    """
    large_audit = [{"id": f"evt_{i}", "at": "2026-11-22", "why": "x" * 500} for i in range(400)]
    large_memories = [{"id": f"mem_{i}", "type": "semantic", "content": "fact " * 50} for i in range(200)]
    
    notes = {
        f"user_pref_{i}": {"value": f"preference details {i}", "updated": "2026-11-20"}
        for i in range(10)
    }

    test_memory = {
        "notes": notes,
        "memories": large_memories,
        "memory_audit": large_audit,
        "memory_links": [],
    }

    total_size = len(json.dumps(test_memory, ensure_ascii=False))
    assert total_size > 250_000, f"Expected total > 250KB, got {total_size}"

    evictable_size = len(json.dumps(_evictable_dict_payload(test_memory), ensure_ascii=False))
    assert evictable_size < 50_000

    trimmed = _trim_to_limit(test_memory)

    assert len(trimmed["notes"]) == 10
    for i in range(10):
        assert f"user_pref_{i}" in trimmed["notes"]


# ── Test 2: Pinned and System Capability Notes are Protected from Eviction ───
def test_trimming_protects_pinned_and_system_capability_notes():
    """
    Ensure _trim_to_limit() protects entries with pinned=True or
    retention_class in PROTECTED_RETENTION_CLASSES, evicting only unpinned notes.
    """
    test_memory = {"notes": {}}
    
    for i in range(5):
        test_memory["notes"][f"cap_tool_{i}"] = {
            "value": f"Critical capability info {i}: " + ("x" * 4000),
            "updated": "2026-11-01",
            "pinned": True,
            "retention_class": "system_capability",
        }

    chunk = "y" * 10_000
    for i in range(25):
        test_memory["notes"][f"temp_note_{i:02d}"] = {
            "value": f"Transient note {i}: {chunk}",
            "updated": f"2026-11-{10 + (i % 10):02d}",
        }

    evictable_size = len(json.dumps(_evictable_dict_payload(test_memory), ensure_ascii=False))
    assert evictable_size > MEMORY_MAX_CHARS

    trimmed = _trim_to_limit(test_memory)

    for i in range(5):
        key = f"cap_tool_{i}"
        assert key in trimmed["notes"], f"Protected capability {key} was erroneously evicted!"
        assert trimmed["notes"][key]["pinned"] is True
        assert trimmed["notes"][key]["retention_class"] == "system_capability"

    trimmed_size = len(json.dumps(_evictable_dict_payload(trimmed), ensure_ascii=False))
    assert trimmed_size <= MEMORY_MAX_CHARS


# ── Test 3: Safe Termination when Protected State Alone Exceeds Budget ────────
def test_trimming_terminates_safely_when_protected_exceeds_budget():
    """
    Ensure _trim_to_limit() terminates cleanly without an infinite loop
    when protected entries alone exceed MEMORY_MAX_CHARS.
    """
    test_memory = {"notes": {}}
    chunk = "z" * 25_000
    for i in range(10):
        test_memory["notes"][f"cap_large_{i}"] = {
            "value": f"Capability {i}: {chunk}",
            "updated": "2026-11-01",
            "pinned": True,
            "retention_class": "system_capability",
        }

    test_memory["notes"]["evictable_one"] = {
        "value": "temporary content",
        "updated": "2026-11-01",
    }

    trimmed = _trim_to_limit(test_memory)

    assert "evictable_one" not in trimmed["notes"]
    for i in range(10):
        assert f"cap_large_{i}" in trimmed["notes"]


# ── Test 4: Recursive Update Preserves Pinned and Retention Class ─────────────
def test_recursive_update_preserves_metadata():
    """Verify _recursive_update preserves pinned and retention_class fields."""
    target = {}
    updates = {
        "notes": {
            "cap_test": {
                "value": "Verified description",
                "pinned": True,
                "retention_class": "system_capability",
            }
        }
    }
    changed = _recursive_update(target, updates)
    assert changed is True
    assert target["notes"]["cap_test"]["pinned"] is True
    assert target["notes"]["cap_test"]["retention_class"] == "system_capability"
    assert target["notes"]["cap_test"]["value"] == "Verified description"

    updates_subsequent = {
        "notes": {
            "cap_test": {
                "value": "Updated description",
            }
        }
    }
    changed2 = _recursive_update(target, updates_subsequent)
    assert changed2 is True
    assert target["notes"]["cap_test"]["value"] == "Updated description"
    assert target["notes"]["cap_test"]["pinned"] is True
    assert target["notes"]["cap_test"]["retention_class"] == "system_capability"


# ── Test 5: Batch Memory Sync Suppresses Intermediate Remote Snapshots ────────
def test_batch_memory_sync_consolidates_remote_snapshots():
    """
    Verify that batch_memory_sync() defers remote Supabase snapshots during multiple
    save_memory() operations and triggers exactly one snapshot at exit.
    """
    remote_saves = []

    def mock_save_snapshot(path, data):
        return True

    def mock_remote_push(self, data):
        remote_saves.append(len(data.get("memories", [])))
        return True

    with patch("memory.memory_store.save_snapshot", side_effect=mock_save_snapshot), \
         patch("memory.persistence.PersistenceStore.save_memory_snapshot", mock_remote_push):

        mem = {"memories": [{"id": "m1"}], "notes": {}}
        save_memory(mem)
        save_memory(mem)
        save_memory(mem)
        assert len(remote_saves) == 1, "Unchanged memory must not trigger another snapshot"
        remote_saves.clear()

        with batch_memory_sync():
            for index in range(5):
                mem["notes"][str(index)] = {"value": index}
                save_memory(mem)
            assert len(remote_saves) == 0, "Intermediate saves must not trigger remote push"

        assert len(remote_saves) == 1, "Exactly one remote snapshot should be pushed at context exit"


# ── Test 6: Capability Synchronization Deduplication ─────────────────────────
def test_capability_sync_deduplication():
    """
    Verify that CapabilityEngine.sync_to_memory() does not re-write or duplicate
    capabilities when they already match stored semantic memory.
    """
    engine = CapabilityEngine()
    engine.discover_all()

    simulated_store = {"notes": {}, "memories": []}

    def mock_load():
        return dict(simulated_store)

    def mock_save(mem, force_remote_snapshot=False):
        simulated_store.clear()
        simulated_store.update(mem)

    with patch("app.capability_engine.load_memory", side_effect=mock_load), \
         patch("memory.memory_manager.load_memory", side_effect=mock_load), \
         patch("memory.memory_manager.save_memory", side_effect=mock_save), \
         patch("memory.semantic_memory.load_memory", side_effect=mock_load), \
         patch("memory.memory_store.save_snapshot", return_value=True), \
         patch("memory.persistence.PersistenceStore.save_memory_snapshot", return_value=True):

        first_count = engine.sync_to_memory()
        assert first_count >= 15, f"Expected >= 15 capabilities synced, got {first_count}"

        second_count = engine.sync_to_memory()
        assert second_count == 0, f"Expected 0 duplicate writes on second sync, got {second_count}"

        for k, v in simulated_store.get("notes", {}).items():
            if k.startswith("cap_") and isinstance(v, dict):
                assert v.get("pinned") is True
                assert v.get("retention_class") == "system_capability"


# ── Test 7: Capability Tombstoning for Stale Capabilities ─────────────────────
def test_stale_capability_tombstoning():
    """
    Verify that obsolete cap_* records are safely tombstoned as DEPRECATED
    and not repeatedly re-tombstoned on subsequent sync runs.
    """
    engine = CapabilityEngine()
    engine.discover_all()

    simulated_store = {
        "notes": {
            "cap_obsolete_legacy_tool": {
                "value": "Module: actions.old_tool | Permissions: ['MASTER'] | Status: active",
                "pinned": True,
                "retention_class": "system_capability",
            }
        },
        "memories": [
            {
                "id": "semantic:notes:cap_obsolete_legacy_tool",
                "type": "semantic",
                "content": "cap_obsolete_legacy_tool: Module: actions.old_tool | Permissions: ['MASTER'] | Status: active",
                "status": "active",
            }
        ],
    }

    def mock_load():
        return dict(simulated_store)

    def mock_save(mem, force_remote_snapshot=False):
        simulated_store.clear()
        simulated_store.update(mem)

    with patch("app.capability_engine.load_memory", side_effect=mock_load), \
         patch("memory.memory_manager.load_memory", side_effect=mock_load), \
         patch("memory.memory_manager.save_memory", side_effect=mock_save), \
         patch("memory.semantic_memory.load_memory", side_effect=mock_load), \
         patch("memory.memory_store.save_snapshot", return_value=True), \
         patch("memory.persistence.PersistenceStore.save_memory_snapshot", return_value=True):

        count = engine.sync_to_memory()
        assert count > 0

        note = simulated_store["notes"]["cap_obsolete_legacy_tool"]
        note_val = note.get("value", "") if isinstance(note, dict) else str(note)
        assert "Status: DEPRECATED" in note_val

        repeat_count = engine.sync_to_memory()
        assert repeat_count == 0


# ── Test 8: Graceful Local Fallback when Supabase is Offline ──────────────────
def test_local_fallback_when_supabase_offline():
    """Verify that save_memory() succeeds locally even if Supabase throws network errors."""
    def mock_failing_supabase(self, data):
        raise ConnectionError("Supabase endpoint unreachable: 503 Service Unavailable")

    with patch("memory.memory_store.save_snapshot", return_value=True), \
         patch("memory.persistence.PersistenceStore.save_memory_snapshot", mock_failing_supabase):
        test_mem = {"notes": {"k": {"value": "v"}}, "memories": []}
        try:
            save_memory(test_mem, force_remote_snapshot=True)
        except ConnectionError:
            pytest.fail("save_memory raised unhandled ConnectionError during Supabase failure")
