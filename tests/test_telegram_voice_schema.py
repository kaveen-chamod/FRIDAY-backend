"""
Automated unit tests for F.R.I.D.A.Y. Telegram MTProto Voice Calling Stage 2.
Tests database schema migrations, guest registry, call records persistence, and client configuration.
"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.guest_registry import GuestRegistry
from app.telegram_voice.client import TelegramVoiceClient
from memory.persistence import PersistenceStore


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_persistence.db"
        store = PersistenceStore(db_path=db_path)
        try:
            yield store
        finally:
            store.close()


def test_telegram_guests_schema_and_crud(temp_db):
    store = temp_db

    # 1. Register new guest
    guest = store.register_or_update_guest(
        user_id=12345678,
        username="john_doe",
        first_name="John",
        last_name="Doe",
        phone_number="+15551234567",
        role="GUEST",
        metadata={"source": "telegram_call"},
    )
    assert guest["user_id"] == 12345678
    assert guest["username"] == "john_doe"
    assert guest["first_name"] == "John"
    assert guest["role"] == "GUEST"
    assert guest["total_calls"] == 0
    assert guest["is_blocked"] is False

    # 2. Fetch guest
    fetched = store.get_guest(12345678)
    assert fetched is not None
    assert fetched["user_id"] == 12345678
    assert fetched["first_name"] == "John"
    assert fetched["metadata"]["source"] == "telegram_call"

    # 3. Update existing guest with new display info
    updated = store.register_or_update_guest(
        user_id=12345678,
        username="john_updated",
        first_name="Johnny",
    )
    assert updated["username"] == "john_updated"
    assert updated["first_name"] == "Johnny"
    # phone_number was not overwritten
    assert updated["phone_number"] == "+15551234567"

    # 4. Block and unblock guest
    assert store.set_guest_blocked(12345678, True) is True
    blocked_guest = store.get_guest(12345678)
    assert blocked_guest["is_blocked"] is True

    assert store.set_guest_blocked(12345678, False) is True
    unblocked_guest = store.get_guest(12345678)
    assert unblocked_guest["is_blocked"] is False

    # 5. Non-numeric or invalid user_id must raise ValueError
    with pytest.raises(ValueError):
        store.register_or_update_guest(user_id=0)
    with pytest.raises(ValueError):
        store.register_or_update_guest(user_id=-10)
    with pytest.raises(ValueError):
        store.register_or_update_guest(user_id="invalid")


def test_telegram_call_records_lifecycle(temp_db):
    store = temp_db

    # Register guest first
    store.register_or_update_guest(user_id=98765432, username="caller_alice")

    call_id = "call_uuid_test_123"
    # 1. Record call start
    call_rec = store.record_call_start(
        call_id=call_id,
        peer_user_id=98765432,
        peer_display_name="Alice",
        direction="INCOMING_GUEST",
    )
    assert call_rec["call_id"] == call_id
    assert call_rec["status"] == "IN_PROGRESS"
    assert call_rec["direction"] == "INCOMING_GUEST"

    # Check that guest total_calls incremented
    guest = store.get_guest(98765432)
    assert guest["total_calls"] == 1

    # 2. Update call completion with rich metadata & emergency signal
    completed = store.update_call_completion(
        call_id=call_id,
        status="COMPLETED",
        duration_seconds=145,
        summary="Caller discussed package delivery arrival.",
        intent="Delivery notification",
        action_items=["Notify Master of package at front door"],
        emergency_detected=False,
        emergency_details="",
        master_notified=True,
    )
    assert completed is not None
    assert completed["status"] == "COMPLETED"
    assert completed["duration_seconds"] == 145
    assert completed["action_items"] == ["Notify Master of package at front door"]
    assert completed["master_notified"] is True

    # Check guest total_duration_sec incremented
    guest_after = store.get_guest(98765432)
    assert guest_after["total_duration_sec"] == 145

    # 3. List recent calls
    calls = store.list_recent_calls(limit=10, peer_user_id=98765432)
    assert len(calls) == 1
    assert calls[0]["call_id"] == call_id


def test_guest_registry_admission_and_identity(temp_db, monkeypatch):
    store = temp_db
    registry = GuestRegistry(store=store)

    # Configure Master Owner ID
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", "999999")
    monkeypatch.setenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "999999,111111")

    # 1. Test Master Caller Resolution
    master_caller = registry.resolve_caller(
        user_id=999999,
        username="boss",
        first_name="Sir",
    )
    assert master_caller["role"] == "MASTER"
    assert master_caller["is_owner"] is True

    # 2. Test Guest Caller Resolution
    guest_caller = registry.resolve_caller(
        user_id=111111,
        username="guest_user",
        first_name="Bob",
    )
    assert guest_caller["role"] == "GUEST"
    assert guest_caller["is_owner"] is False

    # 3. Test Admission Check for Master (always admitted unless lines full)
    admitted, reason = registry.check_admission(user_id=999999, active_calls_count=0)
    assert admitted is True
    assert reason == "admitted_master"

    # Master rejected if concurrent lines full
    admitted, reason = registry.check_admission(user_id=999999, active_calls_count=1, max_concurrent=1)
    assert admitted is False
    assert reason == "all_lines_busy"

    # 4. Test Guest Hourly Rate Limit
    # Max 2 calls per hour
    for i in range(2):
        admitted, reason = registry.check_admission(
            user_id=111111, active_calls_count=0, max_user_hour=2
        )
        assert admitted is True

    # 3rd call exceeds limit
    admitted, reason = registry.check_admission(
        user_id=111111, active_calls_count=0, max_user_hour=2
    )
    assert admitted is False
    assert reason == "hourly_user_limit_reached"

    # 5. Test Blocked Guest
    store.set_guest_blocked(111111, True)
    admitted, reason = registry.check_admission(user_id=111111, active_calls_count=0)
    assert admitted is False
    assert reason == "user_blocked"


def test_telegram_voice_settings(monkeypatch):
    # Test unconfigured state
    monkeypatch.delenv("FRIDAY_TELEGRAM_USER_API_ID", raising=False)
    monkeypatch.delenv("FRIDAY_TELEGRAM_USER_API_HASH", raising=False)
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)
    s = get_telegram_voice_settings()
    assert s.is_configured is False

    # Test configured state
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "test_hash_abc")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_string")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "500")

    s2 = get_telegram_voice_settings()
    assert s2.is_configured is True
    assert s2.api_id == 12345
    assert s2.api_hash == "test_hash_abc"
    assert s2.session_string == "mock_session_string"
    assert s2.max_call_seconds == 500
    assert s2.allow_guest_calls is False

    monkeypatch.setenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", "true")
    assert get_telegram_voice_settings().allow_guest_calls is True


def test_telegram_voice_client_unconfigured(monkeypatch):
    async def _run():
        monkeypatch.delenv("FRIDAY_TELEGRAM_USER_API_ID", raising=False)
        client = TelegramVoiceClient()
        initialized = await client.initialize()
        assert initialized is False
        assert client.is_running is False
        await client.disconnect()

    asyncio.run(_run())


def test_telegram_voice_client_mock_session(monkeypatch):
    async def _run():
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "54321")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash")
        monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_str")

        client = TelegramVoiceClient()

        with patch("app.telegram_voice.client.StringSession") as mock_session, \
             patch("app.telegram_voice.client.TelegramClient") as mock_tg:
            mock_session.return_value = MagicMock()
            instance = MagicMock()
            instance.connect = AsyncMock()
            instance.is_user_authorized = AsyncMock(return_value=True)
            instance.is_connected = MagicMock(return_value=True)
            me_mock = MagicMock()
            me_mock.id = 88888
            me_mock.first_name = "FridayVoice"
            instance.get_me = AsyncMock(return_value=me_mock)
            instance.disconnect = AsyncMock()
            mock_tg.return_value = instance

            res = await client.initialize()
            assert res is True
            assert client.is_running is True

            await client.disconnect()
            assert client.is_running is False
            instance.disconnect.assert_awaited_once()

    asyncio.run(_run())
