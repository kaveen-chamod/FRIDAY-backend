"""
tests/test_database_retention.py — Tests for F.R.I.D.A.Y. Database Retention policies,
safe defaults, emergency & audit preservation, dry-run previews, and failure isolation.
"""

from __future__ import annotations

import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import pytest

from memory.persistence import PersistenceStore
from memory.retention import RetentionPolicy, RetentionPreview, RetentionResult


@pytest.fixture
def temp_db():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    store = PersistenceStore(db_path=db_path)
    yield store
    try:
        Path(db_path).unlink(missing_ok=True)
    except Exception:
        pass


def test_retention_defaults_disabled(temp_db):
    """Verify retention policy defaults to disabled and does not delete records."""
    policy = RetentionPolicy()
    assert policy.enabled is False

    # Seed an old chat turn
    old_time = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    conn = temp_db._get_connection()
    with conn:
        conn.execute(
            "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("turn-1", "session-1", "user", "GUEST", "Hello old message", old_time),
        )

    # Apply cleanup with default policy
    res = temp_db.apply_retention_cleanup(policy)
    assert res.enabled is False
    assert res.status == "DISABLED"
    assert res.deleted_counts["chat_history"] == 0

    # Verify record still exists
    cur = conn.execute("SELECT COUNT(*) FROM chat_history WHERE id = 'turn-1'")
    assert cur.fetchone()[0] == 1


def test_dry_run_preview_mode(temp_db):
    """Verify preview_retention_cleanup reports accurate counts and sample IDs without deleting data."""
    now = datetime.now(timezone.utc)
    old_time = (now - timedelta(days=100)).isoformat()
    recent_time = (now - timedelta(days=10)).isoformat()

    conn = temp_db._get_connection()
    with conn:
        # Seed 3 old chat turns and 1 recent turn
        for i in range(3):
            conn.execute(
                "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (f"old-turn-{i}", f"sess-{i}", "user", "GUEST", f"Old text {i}", old_time),
            )
        conn.execute(
            "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("recent-turn", "sess-recent", "user", "GUEST", "Recent text", recent_time),
        )

        # Seed 2 old calls
        for i in range(2):
            conn.execute(
                """
                INSERT INTO telegram_call_records (
                    call_id, peer_user_id, peer_display_name, direction, status,
                    started_at, ended_at, duration_seconds, session_id, summary,
                    intent, action_items, emergency_detected, emergency_details, master_notified, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (f"call-{i}", 1000 + i, "User", "INBOUND", "COMPLETED", old_time, old_time, 30, f"call-sess-{i}", "Done", "", "[]", 0, "", 0, old_time),
            )

    policy = RetentionPolicy(enabled=True, chat_history_days=90, call_records_days=90)
    preview = temp_db.preview_retention_cleanup(policy)

    assert isinstance(preview, RetentionPreview)
    assert preview.enabled is True
    assert preview.eligible_counts["chat_history"] == 3
    assert preview.eligible_counts["telegram_call_records"] == 2
    assert len(preview.sample_ids["chat_history"]) == 3
    assert len(preview.sample_ids["telegram_call_records"]) == 2

    # Verify no records deleted yet
    cur = conn.execute("SELECT COUNT(*) FROM chat_history")
    assert cur.fetchone()[0] == 4

    # Run apply with dry_run=True
    dry_res = temp_db.apply_retention_cleanup(policy, dry_run=True)
    assert dry_res.status == "DRY_RUN"
    assert dry_res.dry_run is True
    assert dry_res.deleted_counts["chat_history"] == 0
    cur = conn.execute("SELECT COUNT(*) FROM chat_history")
    assert cur.fetchone()[0] == 4


def test_preservation_of_emergencies_and_audits(temp_db):
    """Verify emergency calls, emergency chat turns, and system audits are preserved."""
    now = datetime.now(timezone.utc)
    old_time = (now - timedelta(days=120)).isoformat()

    conn = temp_db._get_connection()
    with conn:
        # 1. Old normal call (eligible)
        conn.execute(
            """
            INSERT INTO telegram_call_records (
                call_id, peer_user_id, peer_display_name, direction, status,
                started_at, ended_at, duration_seconds, session_id, summary,
                intent, action_items, emergency_detected, emergency_details, master_notified, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("normal-call", 101, "Normal", "INBOUND", "COMPLETED", old_time, old_time, 20, "sess-norm", "Normal call", "", "[]", 0, "", 0, old_time),
        )

        # 2. Old emergency call (must be PRESERVED)
        conn.execute(
            """
            INSERT INTO telegram_call_records (
                call_id, peer_user_id, peer_display_name, direction, status,
                started_at, ended_at, duration_seconds, session_id, summary,
                intent, action_items, emergency_detected, emergency_details, master_notified, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("emg-call", 102, "Caller", "INBOUND", "COMPLETED", old_time, old_time, 45, "sess-emg", "Medical emergency", "medical", "[]", 1, "Hospital alert", 1, old_time),
        )

        # 3. Old normal chat turn (eligible)
        conn.execute(
            "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("turn-norm", "sess-norm", "user", "GUEST", "Regular question", old_time),
        )

        # 4. Old emergency chat turn (must be PRESERVED)
        conn.execute(
            "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("turn-emg", "sess-other", "user", "GUEST", "[EMERGENCY] Intruder detected at perimeter", old_time),
        )

        # 5. Old chat turn linked to emergency session (must be PRESERVED)
        conn.execute(
            "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("turn-linked-emg", "sess-emg", "user", "GUEST", "Where is the first aid kit?", old_time),
        )

        # 6. Old system audit chat turn (must be PRESERVED)
        conn.execute(
            "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("turn-audit", "sess-audit", "system", "SYSTEM_AUDIT", "Security key rotated", old_time),
        )

        # 7. Old blocked guest (must be PRESERVED)
        conn.execute(
            """
            INSERT INTO telegram_guests (user_id, username, first_name, last_name, phone_number, role, first_seen_at, last_seen_at, total_calls, total_duration_sec, is_blocked, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (999, "bad_actor", "Spammer", "", "", "GUEST", old_time, old_time, 5, 10, 1, "{}"),
        )

        # 8. Old family member guest (must be PRESERVED)
        conn.execute(
            """
            INSERT INTO telegram_guests (user_id, username, first_name, last_name, phone_number, role, first_seen_at, last_seen_at, total_calls, total_duration_sec, is_blocked, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (888, "mom_user", "Mother", "", "", "MOTHER", old_time, old_time, 2, 60, 0, "{}"),
        )

        # 9. Old inactive normal guest (eligible)
        conn.execute(
            """
            INSERT INTO telegram_guests (user_id, username, first_name, last_name, phone_number, role, first_seen_at, last_seen_at, total_calls, total_duration_sec, is_blocked, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (777, "old_guest", "Visitor", "", "", "GUEST", old_time, old_time, 1, 15, 0, "{}"),
        )

    policy = RetentionPolicy(
        enabled=True,
        chat_history_days=90,
        call_records_days=90,
        guest_inactive_days=90,
        preserve_emergencies=True,
        preserve_security_audits=True,
        preserve_blocked_guests=True,
        preserve_family_and_master_guests=True,
    )

    res = temp_db.apply_retention_cleanup(policy)
    assert res.status == "SUCCESS"
    assert res.deleted_counts["telegram_call_records"] == 1
    assert res.deleted_counts["chat_history"] == 1
    assert res.deleted_counts["telegram_guests"] == 1

    # Verify preserved records remain
    cur = conn.execute("SELECT call_id FROM telegram_call_records")
    remaining_calls = [r[0] for r in cur.fetchall()]
    assert remaining_calls == ["emg-call"]

    cur = conn.execute("SELECT id FROM chat_history ORDER BY id")
    remaining_turns = [r[0] for r in cur.fetchall()]
    assert "turn-norm" not in remaining_turns
    assert "turn-emg" in remaining_turns
    assert "turn-linked-emg" in remaining_turns
    assert "turn-audit" in remaining_turns

    cur = conn.execute("SELECT user_id FROM telegram_guests ORDER BY user_id")
    remaining_guests = [r[0] for r in cur.fetchall()]
    assert remaining_guests == [888, 999]


def test_bounded_batch_deletion(temp_db):
    """Verify cleanup respects max_batch_size to prevent transaction timeouts."""
    now = datetime.now(timezone.utc)
    old_time = (now - timedelta(days=120)).isoformat()

    conn = temp_db._get_connection()
    with conn:
        for i in range(25):
            conn.execute(
                "INSERT INTO chat_history (id, session_id, speaker, role, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (f"turn-bulk-{i}", "sess-bulk", "user", "GUEST", f"Msg {i}", old_time),
            )

    # Set batch size to 10
    policy = RetentionPolicy(enabled=True, chat_history_days=90, max_batch_size=10)
    res = temp_db.apply_retention_cleanup(policy)

    assert res.status == "SUCCESS"
    assert res.deleted_counts["chat_history"] == 10

    cur = conn.execute("SELECT COUNT(*) FROM chat_history")
    assert cur.fetchone()[0] == 15


def test_retention_database_failure_handling(temp_db):
    """Verify database exceptions during cleanup return FAILED status without crashing."""
    policy = RetentionPolicy(enabled=True, chat_history_days=90)
    with patch.object(temp_db, "_get_connection", side_effect=sqlite3.OperationalError("database is locked")):
        res = temp_db.apply_retention_cleanup(policy)
        assert res.status == "FAILED"
        assert len(res.errors) > 0
        assert "database is locked" in res.errors[0]
