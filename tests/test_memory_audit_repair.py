"""
tests/test_memory_audit_repair.py

Isolated unit and regression tests for memory audit HMAC chaining,
unsigned legacy migration event coexistence, fail-closed validation,
and repeated migration idempotency.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
from pathlib import Path
import pytest
import sqlite3

from memory import memory_manager as mm
from memory.memory_audit import (
    _anchor_paths,
    _verify_signed_events,
    validate_anchor_update,
    write_anchor,
    verify_chain,
    _signed,
    _canonical,
)
from memory.memory_store import save_snapshot, load_snapshot


@pytest.fixture
def audit_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate memory audit keys, anchors, JSON and SQLite databases."""
    base_dir = tmp_path / "jarvis_audit_test"
    base_dir.mkdir(parents=True, exist_ok=True)
    (base_dir / "config").mkdir(parents=True, exist_ok=True)
    db_file = base_dir / "memory" / "long_term.json"
    db_file.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mm, "BASE_DIR", base_dir)
    monkeypatch.setattr(mm, "MEMORY_PATH", db_file)
    return base_dir, db_file


# ── Test 1: Empty Audit History Verification ──────────────────────────────────
def test_empty_audit_history(audit_env):
    """Verify that empty audit history passes initial verification without errors."""
    res = verify_chain()
    assert res["valid"] is True
    assert res["checked"] == 0


# ── Test 2: Valid Signed Chain Followed by Unsigned Legacy Event ──────────────
def test_valid_signed_chain_with_unsigned_legacy_event(audit_env):
    """
    Ensure an audit history containing signed events followed by an unsigned legacy event
    passes anchor validation and correctly reports legacy unsigned counts.
    """
    base_dir, db_file = audit_env
    mem = mm._empty_memory()

    # Append two signed events
    mm._append_audit(mem, "mem-1", "create", "system", "reason 1")
    mm._append_audit(mem, "mem-2", "update", "system", "reason 2")

    # Manually append an unsigned legacy event (as done by legacy imports)
    unsigned_event = {
        "id": "legacy-evt-001",
        "memory_id": "legacy-mem-001",
        "action": "migration_import",
        "actor": "system",
        "at": "2026-11-20T10:00:00",
        "why": "legacy data imported as unverified memory",
    }
    mem["memory_audit"].append(unsigned_event)

    mm.save_memory(mem)
    key_path, anchor_path, key = _anchor_paths()
    checked, reason = _verify_signed_events(mem["memory_audit"], key)
    assert checked == 2
    assert reason == ""

    # validate_anchor_update must pass cleanly
    validate_anchor_update(mem["memory_audit"])


# ── Test 3: Appending a New Signed Event After Unsigned Event ──────────────────
def test_append_signed_event_after_unsigned_event(audit_env):
    """
    CRITICAL REGRESSION TEST:
    Ensure that when a new signed event is appended after an unsigned legacy event,
    its previous_hash links to the last SIGNED event's HMAC, maintaining chain continuity
    and passing validate_anchor_update without 'broken link' errors.
    """
    base_dir, db_file = audit_env
    mem = mm._empty_memory()

    # 1. Append first signed event
    mm._append_audit(mem, "mem-1", "create", "system", "initial create")
    first_signed_hmac = mem["memory_audit"][-1]["hmac"]
    mm.save_memory(mem)

    # 2. Append unsigned legacy event
    unsigned_event = {
        "id": "unsigned-legacy-001",
        "memory_id": "legacy-mem-100",
        "action": "migration_import",
        "actor": "system",
        "at": "2026-11-21T12:00:00",
        "why": "legacy import without hmac",
    }
    mem["memory_audit"].append(unsigned_event)

    # 3. Append another signed event via _append_audit
    mm._append_audit(mem, "mem-2", "update", "system", "subsequent update")
    new_signed_event = mem["memory_audit"][-1]

    # Verification: new signed event's previous_hash must match the last signed event (first_signed_hmac)
    assert new_signed_event["previous_hash"] == first_signed_hmac
    assert new_signed_event.get("hmac") is not None

    # Entire chain must validate cleanly
    mm.save_memory(mem)
    key_path, anchor_path, key = _anchor_paths()
    checked, reason = _verify_signed_events(mem["memory_audit"], key)
    assert checked == 2
    assert reason == ""
    validate_anchor_update(mem["memory_audit"])


# ── Test 4: Genuinely Broken Signed Chain Fails Closed ────────────────────────
def test_genuinely_broken_signed_chain_fails_closed(audit_env):
    """
    Ensure that tampering with previous_hash or hmac of an existing signed event
    causes validate_anchor_update to fail closed with a RuntimeError.
    """
    base_dir, db_file = audit_env
    mem = mm._empty_memory()

    mm._append_audit(mem, "mem-1", "create", "system", "event 1")
    mm._append_audit(mem, "mem-2", "update", "system", "event 2")
    mm._append_audit(mem, "mem-3", "update", "system", "event 3")
    mm.save_memory(mem)

    # Tamper with event 2's previous_hash
    mem["memory_audit"][1]["previous_hash"] = "tampered_fake_hash_12345"

    with pytest.raises(RuntimeError, match="broken link at event"):
        validate_anchor_update(mem["memory_audit"])


# ── Test 5: Multiple Unsigned Migration Events Coexistence ───────────────────
def test_multiple_unsigned_migration_events(audit_env):
    """
    Ensure multiple unsigned legacy events interspersed or clustered
    do not break the signed chain or anchor verification.
    """
    base_dir, db_file = audit_env
    mem = mm._empty_memory()

    # Signed event 1
    mm._append_audit(mem, "mem-1", "create", "system", "event 1")
    h1 = mem["memory_audit"][-1]["hmac"]

    # Multiple unsigned legacy events
    for i in range(5):
        mem["memory_audit"].append({
            "id": f"unsigned-{i}",
            "memory_id": f"legacy-{i}",
            "action": "migration_import",
            "actor": "system",
            "at": "2026-11-20T00:00:00",
            "why": f"legacy data {i}",
        })

    # Signed event 2
    mm._append_audit(mem, "mem-2", "update", "system", "event 2")
    h2 = mem["memory_audit"][-1]["hmac"]
    assert mem["memory_audit"][-1]["previous_hash"] == h1

    # Signed event 3
    mm._append_audit(mem, "mem-3", "update", "system", "event 3")
    assert mem["memory_audit"][-1]["previous_hash"] == h2

    mm.save_memory(mem)
    validate_anchor_update(mem["memory_audit"])


# ── Test 6: Repeated Migration Runs Idempotency ───────────────────────────────
def test_repeated_migration_runs_idempotent(audit_env):
    """
    Ensure running _migrate_memory_data() multiple times on the same memory
    does not create duplicate migration_import audit records.
    """
    base_dir, db_file = audit_env
    raw_data = {
        "memories": [
            {"id": "legacy-1", "content": "note 1", "type": "semantic"},
            {"id": "legacy-2", "content": "note 2", "type": "semantic"},
        ],
        "memory_audit": [],
    }

    # First migration
    m1 = mm._migrate_memory_data(copy.deepcopy(raw_data))
    audits_1 = [e for e in m1["memory_audit"] if e.get("action") == "migration_import"]
    assert len(audits_1) == 2

    # Second migration with same data
    m2 = mm._migrate_memory_data(copy.deepcopy(m1))
    audits_2 = [e for e in m2["memory_audit"] if e.get("action") == "migration_import"]
    assert len(audits_2) == 2, "Duplicate migration_import events were created!"


# ── Test 7: SQLite Rollback on Invalid Audit History ──────────────────────────
def test_sqlite_rollback_on_invalid_audit_history(audit_env):
    """
    Ensure that when validate_anchor_update raises an error during save_snapshot,
    the SQLite transaction rolls back completely and leaves previous database records intact.
    """
    base_dir, db_file = audit_env
    mem = mm._empty_memory()

    # Valid initial save
    mm._append_audit(mem, "mem-safe", "create", "system", "valid event")
    mm.save_memory(mem)

    loaded_before = load_snapshot(db_file)
    assert len(loaded_before["memories"]) == 0
    assert len(loaded_before["memory_audit"]) == 1

    # Corrupt memory audit and attempt save
    corrupted_mem = copy.deepcopy(mem)
    corrupted_mem["memories"].append({
        "id": "should_not_persist",
        "content": "test: rollback content",
        "type": "semantic",
        "source": "user_stated",
        "verification_status": "user_confirmed",
    })
    corrupted_mem["memory_audit"].append({
        "id": "corrupted-evt",
        "memory_id": "should_not_persist",
        "action": "create",
        "previous_hash": "wrong_hash",
        "hmac": "fake_hmac",
    })

    with pytest.raises(RuntimeError):
        save_snapshot(db_file, corrupted_mem)

    # Verify database was rolled back and untouched
    loaded_after = load_snapshot(db_file)
    assert len(loaded_after["memories"]) == 0
    assert len(loaded_after["memory_audit"]) == 1
    assert loaded_after["memory_audit"][0]["id"] == mem["memory_audit"][0]["id"]


# ── Test 8: Preservation of Existing Audit Records ────────────────────────────
def test_preservation_of_all_existing_audit_records(audit_env):
    """
    Ensure all existing signed and unsigned records are preserved exactly as written
    without silent rewriting or HMAC recalculation of historical entries.
    """
    base_dir, db_file = audit_env
    mem = mm._empty_memory()

    mm._append_audit(mem, "m1", "action1", "user", "reason1")
    orig_signed = dict(mem["memory_audit"][0])

    unsigned_evt = {
        "id": "hist-unsigned-01",
        "memory_id": "m-old",
        "action": "migration_import",
        "actor": "system",
        "at": "2026-11-10T08:00:00",
        "why": "old historical migration",
    }
    mem["memory_audit"].append(unsigned_evt)
    orig_unsigned = dict(unsigned_evt)

    mm.save_memory(mem)

    loaded = load_snapshot(db_file)
    assert len(loaded["memory_audit"]) == 2
    # Verify first signed event was not modified
    assert loaded["memory_audit"][0]["id"] == orig_signed["id"]
    assert loaded["memory_audit"][0]["hmac"] == orig_signed["hmac"]
    assert loaded["memory_audit"][0]["previous_hash"] == orig_signed["previous_hash"]

    # Verify unsigned event was not rewritten or signed
    assert loaded["memory_audit"][1]["id"] == orig_unsigned["id"]
    assert "hmac" not in loaded["memory_audit"][1] or loaded["memory_audit"][1]["hmac"] is None


# ── Helper for large chain tests ──────────────────────────────────────────────
def _build_test_chain(n: int, key: bytes, base_id: str = "evt") -> list[dict]:
    events = []
    prev = ""
    for i in range(n):
        evt = {
            "id": f"{base_id}-{i:05d}",
            "memory_id": f"mem-{base_id}-{i:05d}",
            "action": "create",
            "actor": "system",
            "at": "2026-11-23T10:00:00",
            "why": f"event {i}",
            "previous_hash": prev,
        }
        payload = {k: v for k, v in evt.items() if k != "hmac"}
        evt["hmac"] = hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()
        prev = evt["hmac"]
        events.append(evt)
    return events


# ── Test A: 4,998 -> 4,999 events: no premature retention shift ───────────────
def test_case_a_no_premature_retention_shift(audit_env):
    """
    Ensure that before reaching the 5,000-event retention limit (e.g. 4,998 -> 4,999),
    eviction of the first event is NOT permitted even if its previous_hash links to anchor.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"0" * 32
    key_path.write_bytes(key)

    chain = _build_test_chain(4998, key, base_id="a")
    write_anchor(chain)

    # Valid append 4998 -> 4999
    new_evt = {
        "id": "a-04998", "memory_id": "mem-a-04998", "action": "create", "actor": "system",
        "at": "2026-11-23T10:00:01", "why": "append 4999", "previous_hash": chain[-1]["hmac"],
    }
    new_evt["hmac"] = hmac.new(key, _canonical({k: v for k, v in new_evt.items() if k != "hmac"}), hashlib.sha256).hexdigest()
    chain_4999 = chain + [new_evt]
    validate_anchor_update(chain_4999)

    # Tampered: prematurely evict the first event in a 4,999-event list
    premature_eviction = chain_4999[1:]
    with pytest.raises(RuntimeError, match="no longer contains its anchored beginning"):
        validate_anchor_update(premature_eviction)


# ── Test B: 4,999 -> 5,000 events: correct boundary handling ──────────────────
def test_case_b_4999_to_5000_events_boundary(audit_env):
    """
    Ensure transition from 4,999 to exactly 5,000 retained events validates cleanly
    and retains the anchored beginning without eviction.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"1" * 32
    key_path.write_bytes(key)

    chain_4999 = _build_test_chain(4999, key, base_id="b")
    write_anchor(chain_4999)

    # Add 5000th event
    evt_5000 = {
        "id": "b-04999", "memory_id": "mem-b-04999", "action": "create", "actor": "system",
        "at": "2026-11-23T10:00:02", "why": "event 5000", "previous_hash": chain_4999[-1]["hmac"],
    }
    evt_5000["hmac"] = hmac.new(key, _canonical({k: v for k, v in evt_5000.items() if k != "hmac"}), hashlib.sha256).hexdigest()
    chain_5000 = chain_4999 + [evt_5000]

    validate_anchor_update(chain_5000)
    write_anchor(chain_5000)


# ── Test C: 5,000 -> 5,001 total events: legitimate eviction accepted ─────────
def test_case_c_5000_to_5001_eviction_accepted(audit_env):
    """
    Ensure that when 5,000 events are retained and the 5,001st event is added,
    the oldest event is evicted and the new head's previous_hash correctly links
    to anchor['first_hmac'].
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"2" * 32
    key_path.write_bytes(key)

    chain_5000 = _build_test_chain(5000, key, base_id="c")
    write_anchor(chain_5000)

    # Add 5001st event and trim to 5000
    evt_5001 = {
        "id": "c-05000", "memory_id": "mem-c-05000", "action": "create", "actor": "system",
        "at": "2026-11-23T10:00:03", "why": "event 5001", "previous_hash": chain_5000[-1]["hmac"],
    }
    evt_5001["hmac"] = hmac.new(key, _canonical({k: v for k, v in evt_5001.items() if k != "hmac"}), hashlib.sha256).hexdigest()
    chain_5001_trimmed = (chain_5000 + [evt_5001])[-5000:]

    validate_anchor_update(chain_5001_trimmed)
    write_anchor(chain_5001_trimmed)


# ── Test C2: Production Case (4,999 signed + 1 unsigned = 5,000 total) ────────
def test_case_c2_production_case_with_unsigned_event(audit_env):
    """
    CRITICAL PRODUCTION SCENARIO:
    Anchor has count=4999 because history has 4999 signed events + 1 unsigned migration event (total 5,000).
    The next append of a signed event trims the list to 5,000, evicting the first signed event.
    validate_anchor_update must succeed because len(events) >= 5000 and the new first event
    links to anchor['first_hmac'].
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"3" * 32
    key_path.write_bytes(key)

    signed_4999 = _build_test_chain(4999, key, base_id="prod")
    unsigned_migration = {
        "id": "legacy-mig-prod",
        "memory_id": "legacy-mem-prod",
        "action": "migration_import",
        "actor": "system",
        "at": "2026-11-20T00:00:00",
        "why": "legacy migration import",
    }
    history_5000 = signed_4999 + [unsigned_migration]
    write_anchor(history_5000)

    # Next append trims oldest signed event
    next_signed = {
        "id": "prod-new-001",
        "memory_id": "mem-prod-new",
        "action": "update",
        "actor": "system",
        "at": "2026-11-23T10:10:00",
        "why": "startup sync update",
        "previous_hash": signed_4999[-1]["hmac"],
    }
    next_signed["hmac"] = hmac.new(key, _canonical({k: v for k, v in next_signed.items() if k != "hmac"}), hashlib.sha256).hexdigest()
    trimmed_5000 = (history_5000 + [next_signed])[-5000:]

    validate_anchor_update(trimmed_5000)
    write_anchor(trimmed_5000)


# ── Test D: First retained event wrong previous_hash rejected ─────────────────
def test_case_d_first_retained_event_wrong_prev_hash_rejected(audit_env):
    """
    When retention shift occurs at 5,000 events, if the new first event's previous_hash
    does not match anchor['first_hmac'] (e.g. a gap where two events were dropped instead
    of one), validate_anchor_update must fail closed with retention boundary mismatch.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"4" * 32
    key_path.write_bytes(key)

    chain_5000 = _build_test_chain(5000, key, base_id="d")
    write_anchor(chain_5000)

    # Add two new events at end
    evt_5001 = {
        "id": "d-05000", "memory_id": "mem-d-05000", "action": "create", "actor": "system",
        "at": "2026-11-23T10:00:04", "why": "event 5001", "previous_hash": chain_5000[-1]["hmac"],
    }
    evt_5001["hmac"] = hmac.new(key, _canonical({k: v for k, v in evt_5001.items() if k != "hmac"}), hashlib.sha256).hexdigest()

    evt_5002 = {
        "id": "d-05001", "memory_id": "mem-d-05001", "action": "create", "actor": "system",
        "at": "2026-11-23T10:00:05", "why": "event 5002", "previous_hash": evt_5001["hmac"],
    }
    evt_5002["hmac"] = hmac.new(key, _canonical({k: v for k, v in evt_5002.items() if k != "hmac"}), hashlib.sha256).hexdigest()

    # Drop 2 events from the beginning instead of 1 (gap at boundary)
    # The chain from d-00002 onward has valid internal signatures and contains last_id=d-04999,
    # but its first event's previous_hash is d-00001's HMAC, which does not match anchor's first_hmac (d-00000).
    chain_with_gap = chain_5000[2:] + [evt_5001, evt_5002]
    assert len(chain_with_gap) == 5000

    with pytest.raises(RuntimeError, match="retention boundary differs from its anchor"):
        validate_anchor_update(chain_with_gap)


# ── Test E: Unexpected ID and unrelated previous hash rejected ────────────────
def test_case_e_unexpected_id_and_unrelated_hash_rejected(audit_env):
    """
    When retention shift occurs, replacing the first retained event with an alien event
    must fail closed.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"5" * 32
    key_path.write_bytes(key)

    chain_5000 = _build_test_chain(5000, key, base_id="e")
    write_anchor(chain_5000)

    alien_event = {
        "id": "alien-event-999", "memory_id": "mem-alien", "action": "create", "actor": "alien",
        "at": "2026-11-23T10:00:00", "why": "alien injection", "previous_hash": "unrelated_hash_999",
    }
    alien_event["hmac"] = hmac.new(key, _canonical({k: v for k, v in alien_event.items() if k != "hmac"}), hashlib.sha256).hexdigest()

    chain_alien = [alien_event] + chain_5000[2:] + [chain_5000[1]]
    with pytest.raises(RuntimeError):
        validate_anchor_update(chain_alien)


# ── Test F: Signed event HMAC tampering rejected ──────────────────────────────
def test_case_f_signed_event_hmac_tampering_rejected(audit_env):
    """
    Any alteration of an event's HMAC signature must be caught by _verify_signed_events
    and fail validate_anchor_update.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"6" * 32
    key_path.write_bytes(key)

    chain = _build_test_chain(10, key, base_id="f")
    write_anchor(chain)

    # Tamper HMAC of event 5
    chain[5]["hmac"] = "corrupted_hmac_deadbeef"
    with pytest.raises(RuntimeError, match="Memory audit history is invalid: signature mismatch"):
        validate_anchor_update(chain)


# ── Test G: Internal event reordering or missing middle event rejected ────────
def test_case_g_internal_event_reordering_rejected(audit_env):
    """
    Swapping or omitting internal events breaks previous_hash chaining and must fail.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"7" * 32
    key_path.write_bytes(key)

    chain = _build_test_chain(10, key, base_id="g")
    write_anchor(chain)

    # Swap event 3 and event 4
    swapped = copy.deepcopy(chain)
    swapped[3], swapped[4] = swapped[4], swapped[3]
    with pytest.raises(RuntimeError, match="broken link at event"):
        validate_anchor_update(swapped)

    # Drop middle event 3
    dropped = chain[:3] + chain[4:]
    with pytest.raises(RuntimeError, match="broken link at event"):
        validate_anchor_update(dropped)


# ── Test H: Unsigned legacy migration event preserved and excluded from trust ──
def test_case_h_unsigned_migration_event_preserved_and_isolated(audit_env):
    """
    Unsigned events coexist with signed chains without being treated as signed
    and without disrupting the cryptographic verification of signed links.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"8" * 32
    key_path.write_bytes(key)

    chain = _build_test_chain(5, key, base_id="h")
    unsigned_1 = {"id": "u-1", "action": "migration_import", "at": "2026-11-20T00:00:00"}
    unsigned_2 = {"id": "u-2", "action": "migration_import", "at": "2026-11-20T00:00:00"}

    # Interleave unsigned events
    mixed = chain[:2] + [unsigned_1] + chain[2:4] + [unsigned_2] + chain[4:]
    write_anchor(mixed)

    checked, reason = _verify_signed_events(mixed, key)
    assert checked == 5
    assert reason == ""
    validate_anchor_update(mixed)


# ── Test I: Repeated validation and anchor updates idempotent ──────────────────
def test_case_i_repeated_validation_and_anchor_updates_idempotent(audit_env):
    """
    Repeated validation calls on identical data succeed idempotently
    and do not change anchor state or fail.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"9" * 32
    key_path.write_bytes(key)

    chain = _build_test_chain(20, key, base_id="i")
    write_anchor(chain)
    a1 = anchor_path.read_text(encoding="utf-8")

    # Repeat validate and write
    for _ in range(5):
        validate_anchor_update(chain)
        write_anchor(chain)

    a2 = anchor_path.read_text(encoding="utf-8")
    assert a1 == a2


# ── Test J: Failed validation does not mutate anchor or database ──────────────
def test_case_j_failed_validation_no_anchor_replacement(audit_env):
    """
    When validation fails, write_anchor is never called and the existing anchor
    file on disk remains completely unchanged.
    """
    base_dir, db_file = audit_env
    key_path, anchor_path, _ = _anchor_paths()
    key = b"A" * 32
    key_path.write_bytes(key)

    chain = _build_test_chain(10, key, base_id="j")
    write_anchor(chain)
    anchor_before = anchor_path.read_text(encoding="utf-8")

    # Attempt saving corrupted snapshot
    corrupt_chain = copy.deepcopy(chain)
    corrupt_chain[2]["hmac"] = "corrupted_signature"
    corrupt_mem = {
        "memories": [],
        "memory_audit": corrupt_chain,
    }

    with pytest.raises(RuntimeError):
        save_snapshot(db_file, corrupt_mem)

    anchor_after = anchor_path.read_text(encoding="utf-8")
    assert anchor_before == anchor_after

