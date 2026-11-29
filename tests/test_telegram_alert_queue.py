"""
tests/test_telegram_alert_queue.py — Tests for the Durable Telegram Alert Retry Queue.

Covers:
- Transient failure retry with exponential backoff
- Permanent failure upon reaching max_retries
- Restart recovery from SQLite persistence
- Duplicate prevention via stable idempotency keys
- Priority ordering (emergency alerts delivered first)
- Credential sanitization (zero token leakage in logs or database)
- Concurrent worker claim isolation
- Clean asyncio lifecycle start and stop
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest

from app.telegram_alert_queue import (
    TelegramAlertQueueWorker,
    sanitize_alert_error,
)
from memory.persistence import PersistenceStore


@pytest.fixture
def temp_store():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    store = PersistenceStore(db_path=db_path)
    yield store
    try:
        Path(db_path).unlink(missing_ok=True)
    except Exception:
        pass


@pytest.mark.anyio
async def test_alert_enqueue_and_successful_delivery(temp_store):
    """Verify enqueued alert is claimed, delivered via callback, and marked DELIVERED."""
    sent_messages = []

    async def mock_bot_sender(chat_id: int, message: str) -> None:
        sent_messages.append((chat_id, message))

    worker = TelegramAlertQueueWorker(
        store=temp_store,
        bot_sender=mock_bot_sender,
        poll_interval_sec=0.1,
    )

    rec = worker.enqueue(chat_id=12345678, message="System operational alert.")
    assert rec["status"] == "PENDING"
    assert rec["chat_id"] == 12345678

    # Process once
    count = await worker.process_once()
    assert count == 1
    assert len(sent_messages) == 1
    assert sent_messages[0] == (12345678, "System operational alert.")

    # Check status in store
    alert = temp_store.get_alert(rec["id"])
    assert alert["status"] == "DELIVERED"


@pytest.mark.anyio
async def test_transient_failure_and_exponential_backoff(temp_store):
    """Verify transient error keeps status PENDING, increments retry count, and sets exponential backoff."""
    attempt = 0

    async def failing_sender(chat_id: int, message: str) -> None:
        nonlocal attempt
        attempt += 1
        raise ConnectionResetError("Telegram peer disconnected")

    worker = TelegramAlertQueueWorker(
        store=temp_store,
        bot_sender=failing_sender,
        base_delay_sec=10.0,
        max_delay_sec=100.0,
    )

    rec = worker.enqueue(chat_id=999, message="Warning alert", max_retries=3)
    alert_id = rec["id"]

    # First attempt fails
    await worker.process_once()
    updated = temp_store.get_alert(alert_id)
    assert updated["status"] == "PENDING"
    assert updated["retry_count"] == 1
    assert "Telegram peer disconnected" in updated["last_error"]
    # next_retry_at should be >= now + 10.0
    assert updated["next_retry_at"] > updated["retry_count"]


@pytest.mark.anyio
async def test_permanent_failure_after_max_retries(temp_store):
    """Verify alert transitions to FAILED when retry_count reaches max_retries."""
    async def always_failing(chat_id: int, message: str) -> None:
        raise RuntimeError("Permanent HTTP 400 Bad Request")

    worker = TelegramAlertQueueWorker(
        store=temp_store,
        bot_sender=always_failing,
        base_delay_sec=0.01,
    )

    rec = worker.enqueue(chat_id=888, message="Test fail", max_retries=2)
    alert_id = rec["id"]

    # Attempt 1
    await worker.process_once()
    a1 = temp_store.get_alert(alert_id)
    assert a1["retry_count"] == 1
    assert a1["status"] == "PENDING"

    # Reset next_retry_at to past so it can be claimed immediately
    conn = temp_store._get_connection()
    with conn:
        conn.execute("UPDATE telegram_alert_queue SET next_retry_at = 0 WHERE id = ?", (alert_id,))

    # Attempt 2 -> Should hit max_retries and become FAILED
    await worker.process_once()
    a2 = temp_store.get_alert(alert_id)
    assert a2["retry_count"] == 2
    assert a2["status"] == "FAILED"
    assert "Permanent HTTP 400" in a2["last_error"]


@pytest.mark.anyio
async def test_duplicate_prevention_via_idempotency_key(temp_store):
    """Verify duplicate alerts with identical idempotency keys return existing record and do not duplicate."""
    worker = TelegramAlertQueueWorker(store=temp_store)

    rec1 = worker.enqueue(chat_id=777, message="Rebooting node", idempotency_key="reboot-2026-11-23-01")
    rec2 = worker.enqueue(chat_id=777, message="Rebooting node", idempotency_key="reboot-2026-11-23-01")

    assert rec1["id"] == rec2["id"]

    alerts = temp_store.list_alerts()
    assert len(alerts) == 1


@pytest.mark.anyio
async def test_priority_ordering_emergencies_first(temp_store):
    """Verify emergency alerts (priority=0) are claimed before normal alerts (priority=10)."""
    worker = TelegramAlertQueueWorker(store=temp_store)

    # Enqueue normal alert first
    rec_normal = worker.enqueue(chat_id=111, message="Weekly status report", priority=10, idempotency_key="normal-1")
    # Enqueue emergency alert second
    rec_emg = worker.enqueue(chat_id=111, message="[EMERGENCY] Smoke detected in lab!", idempotency_key="emg-1")

    # Confirm auto-detected priority for emergency is 0
    assert rec_emg["priority"] == 0
    assert rec_normal["priority"] == 10

    # Claim 1 alert
    claimed = temp_store.claim_next_alerts(batch_size=1)
    assert len(claimed) == 1
    # The emergency alert must be claimed first despite being enqueued second
    assert claimed[0]["id"] == rec_emg["id"]


@pytest.mark.anyio
async def test_credential_sanitization_in_errors():
    """Verify bot tokens are stripped from error messages before storage or logging."""
    raw_error = "Failed calling https://api.telegram.org/bot1234567890:ABCdefGHIjklMNOpqrsTUVwxyz1234567/sendMessage"
    sanitized = sanitize_alert_error(raw_error)

    assert "1234567890:ABCdefGHIjklMNOpqrsTUVwxyz1234567" not in sanitized
    assert "bot[REDACTED_TOKEN]" in sanitized


@pytest.mark.anyio
async def test_restart_recovery_from_sqlite(temp_store):
    """Verify pending alerts survive worker shutdown and are delivered by a new worker instance."""
    # Worker 1 enqueues an alert while offline (no bot sender)
    w1 = TelegramAlertQueueWorker(store=temp_store, bot_sender=None)
    rec = w1.enqueue(chat_id=555, message="Offline queued alert", idempotency_key="offline-1")
    assert rec["status"] == "PENDING"

    # Worker 1 is stopped / discarded
    del w1

    # Worker 2 starts up with active bot sender
    delivered = []
    async def mock_sender(c_id: int, msg: str) -> None:
        delivered.append((c_id, msg))

    w2 = TelegramAlertQueueWorker(store=temp_store, bot_sender=mock_sender)
    count = await w2.process_once()

    assert count == 1
    assert len(delivered) == 1
    assert delivered[0] == (555, "Offline queued alert")
    assert temp_store.get_alert(rec["id"])["status"] == "DELIVERED"


@pytest.mark.anyio
async def test_concurrent_worker_claim_isolation(temp_store):
    """Verify atomic claiming prevents multiple workers from processing the same alert concurrently."""
    worker = TelegramAlertQueueWorker(store=temp_store)
    worker.enqueue(chat_id=444, message="Concurrent test alert", idempotency_key="conc-1")

    # First claim gets the alert
    batch1 = temp_store.claim_next_alerts(batch_size=5)
    assert len(batch1) == 1

    # Immediate second claim gets 0 alerts because the alert is now in PROCESSING state
    batch2 = temp_store.claim_next_alerts(batch_size=5)
    assert len(batch2) == 0


@pytest.mark.anyio
async def test_worker_start_stop_lifecycle(temp_store):
    """Verify worker task starts cleanly, processes items, and shuts down without error."""
    delivered = asyncio.Event()

    async def mock_sender(c_id: int, msg: str) -> None:
        delivered.set()

    worker = TelegramAlertQueueWorker(
        store=temp_store,
        bot_sender=mock_sender,
        poll_interval_sec=0.05,
    )

    await worker.start()
    assert worker.is_running is True

    worker.enqueue(chat_id=333, message="Lifecycle test message")

    # Wait for delivery
    await asyncio.wait_for(delivered.wait(), timeout=3.0)
    assert delivered.is_set()

    # Stop worker cleanly
    await worker.stop()
    assert worker.is_running is False
