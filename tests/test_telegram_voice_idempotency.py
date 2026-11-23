"""
Unit and Integration Tests for Telegram Voice P2P & Signaling Idempotency.
Verifies that:
1. Duplicate and concurrent PhoneCall updates invoke connect_p2p exactly once.
2. Duplicate PhoneCall does not reset p2p_initiated.
3. The first connection's CONNECTED callback activates the session.
4. Duplicate and concurrent PhoneCallAccepted updates do not repeat DH exchange.
5. Genuine initial connection failures still trigger cleanup and quarantine.
6. Quarantine and expected_call_id protection remain intact.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.types import (
    InputPhoneCall,
    PhoneCall,
    PhoneCallAccepted,
    PhoneCallDiscardReasonBusy,
    PhoneCallDiscardReasonDisconnect,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscarded,
    PhoneCallProtocol,
    PhoneCallRequested,
    PhoneCallWaiting,
    PhoneConnection,
    UpdatePhoneCall,
)
from telethon.tl.functions.phone import ConfirmCallRequest, DiscardCallRequest

from app.telegram_voice.audio_bridge import AudioBridge
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
TARGET_ID = 987654321
DEDICATED_USERBOT_ID = 1122334455


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_persistence.db"
        store = PersistenceStore(db_path=db_path)
        try:
            yield store
        finally:
            store.close()


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_123")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_string")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "2")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    return get_telegram_voice_settings()


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    client.is_connected = MagicMock(return_value=True)
    client.get_me = AsyncMock(return_value=MagicMock(id=DEDICATED_USERBOT_ID))
    client.return_value = MagicMock()
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock()
    adapter.is_initialized = True
    adapter.initialize = MagicMock(return_value=True)
    adapter.create_p2p_call = MagicMock(return_value=True)
    adapter.init_exchange = MagicMock(return_value=b"\x01" * 256)
    adapter.exchange_keys = MagicMock(return_value=MagicMock(g_a_or_b=b"\x02" * 256, key_fingerprint=123456789))
    adapter.connect_p2p = MagicMock(return_value=True)
    adapter.stop_call = AsyncMock(return_value=True)
    return adapter


@pytest.fixture
def mock_gemini_factory():
    def _factory(**kwargs):
        session = AsyncMock()
        session.start = AsyncMock()
        session.close = AsyncMock()
        session.metrics = {"inbound_frames_sent": 0, "outbound_chunks_received": 0}
        return session
    return _factory


class TestTelegramVoiceIdempotency:
    """Test suite verifying idempotency of MTProto signaling and connection handlers."""

    def test_duplicate_phone_call_updates_invoke_connect_p2p_exactly_once(
        self, temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
    ):
        """Duplicate sequential PhoneCall updates must only invoke connect_p2p and DH once."""
        async def _run():
            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                persistence_store=temp_db,
                settings=voice_settings,
                gemini_session_factory=mock_gemini_factory,
            )

            # 1. Incoming call requested
            call_req = PhoneCallRequested(
                id=101,
                access_hash=201,
                date=1000,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_hash=b"\x00" * 32,
                protocol=MagicMock(),
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
            session = manager.get_session(MASTER_ID)
            assert session is not None
            assert session.state == "RINGING"
            assert session.p2p_initiated is False

            # 2. First PhoneCall update arrives (initial active confirmation)
            conn1 = PhoneConnection(id=1, ip="198.51.100.1", ipv6="", port=443, peer_tag=b"\x01" * 16)
            active_call_1 = PhoneCall(
                id=101,
                access_hash=201,
                date=1001,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_or_b=b"\x02" * 256,
                key_fingerprint=123456789,
                protocol=MagicMock(),
                connections=[conn1],
                p2p_allowed=True,
                start_date=None,
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call_1))

            assert session.p2p_initiated is True
            assert session.state == "CONNECTING"
            assert mock_adapter.exchange_keys.call_count == 1
            assert mock_adapter.connect_p2p.call_count == 1

            # 3. Second PhoneCall update arrives (e.g. server updates start_date and reflector endpoints)
            conn2 = PhoneConnection(id=2, ip="198.51.100.2", ipv6="", port=443, peer_tag=b"\x02" * 16)
            active_call_2 = PhoneCall(
                id=101,
                access_hash=201,
                date=1002,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_or_b=b"\x02" * 256,
                key_fingerprint=123456789,
                protocol=MagicMock(),
                connections=[conn1, conn2],
                p2p_allowed=True,
                start_date=1002,
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call_2))

            # Idempotency check: MUST NOT call connect_p2p or exchange_keys again
            assert mock_adapter.exchange_keys.call_count == 1
            assert mock_adapter.connect_p2p.call_count == 1
            assert session.p2p_initiated is True
            assert session.state == "CONNECTING"

            # 4. Third PhoneCall update arrives (with empty/missing g_a_or_b)
            active_call_3 = PhoneCall(
                id=101,
                access_hash=201,
                date=1003,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_or_b=b"",
                key_fingerprint=0,
                protocol=MagicMock(),
                connections=[conn1, conn2],
                p2p_allowed=True,
                start_date=1002,
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call_3))

            assert mock_adapter.exchange_keys.call_count == 1
            assert mock_adapter.connect_p2p.call_count == 1
            assert session.p2p_initiated is True

            # 5. Native NTgCalls CONNECTED callback arrives -> call transitions to ACTIVE
            manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")
            assert session.state == "ACTIVE"
            assert session.started_at is not None
            assert MASTER_ID not in manager._quarantined_users

        asyncio.run(_run())

    def test_concurrent_duplicate_phone_calls_invoke_connect_p2p_once(
        self, temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
    ):
        """Concurrent PhoneCall updates under asyncio.gather must be serialized by _lock."""
        async def _run():
            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                persistence_store=temp_db,
                settings=voice_settings,
                gemini_session_factory=mock_gemini_factory,
            )

            call_req = PhoneCallRequested(
                id=201,
                access_hash=301,
                date=2000,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_hash=b"\x00" * 32,
                protocol=MagicMock(),
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
            session = manager.get_session(MASTER_ID)
            assert session is not None

            active_call = PhoneCall(
                id=201,
                access_hash=301,
                date=2001,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_or_b=b"\x02" * 256,
                key_fingerprint=123456789,
                protocol=MagicMock(),
                connections=[],
                p2p_allowed=True,
                start_date=None,
            )

            # Dispatch 3 duplicate updates concurrently
            await asyncio.gather(
                manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call)),
                manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call)),
                manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call)),
            )

            assert mock_adapter.connect_p2p.call_count == 1
            assert mock_adapter.exchange_keys.call_count == 1
            assert session.p2p_initiated is True
            assert session.state == "CONNECTING"

        asyncio.run(_run())

    def test_duplicate_phone_call_accepted_does_not_repeat_dh(
        self, temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
    ):
        """Duplicate PhoneCallAccepted updates on outbound calls must not repeat DH key exchange."""
        async def _run():
            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                persistence_store=temp_db,
                settings=voice_settings,
                gemini_session_factory=mock_gemini_factory,
            )

            # 1. Initiate outbound call
            prep = manager.prepare_outbound_call(MASTER_ID, TARGET_ID, purpose="Test")
            await manager.initiate_confirmed_outbound_call(TARGET_ID, prep["req_id"], "Test")
            session = manager.get_session(TARGET_ID)
            assert session is not None

            # 2. First PhoneCallAccepted
            accepted_call = PhoneCallAccepted(
                id=301,
                access_hash=401,
                date=3000,
                admin_id=DEDICATED_USERBOT_ID,
                participant_id=TARGET_ID,
                g_b=b"\x03" * 256,
                protocol=MagicMock(),
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted_call))

            assert session.state == "ACCEPTED"
            assert mock_adapter.exchange_keys.call_count == 1

            # 3. Duplicate PhoneCallAccepted arrives
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted_call))

            # Must not re-invoke exchange_keys
            assert mock_adapter.exchange_keys.call_count == 1
            assert session.state == "ACCEPTED"

        asyncio.run(_run())

    def test_concurrent_duplicate_phone_call_accepted(
        self, temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
    ):
        """Concurrent duplicate PhoneCallAccepted updates must be serialized by _lock."""
        async def _run():
            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                persistence_store=temp_db,
                settings=voice_settings,
                gemini_session_factory=mock_gemini_factory,
            )

            prep = manager.prepare_outbound_call(MASTER_ID, TARGET_ID, purpose="Test")
            await manager.initiate_confirmed_outbound_call(TARGET_ID, prep["req_id"], "Test")
            session = manager.get_session(TARGET_ID)
            assert session is not None

            accepted_call = PhoneCallAccepted(
                id=401,
                access_hash=501,
                date=4000,
                admin_id=DEDICATED_USERBOT_ID,
                participant_id=TARGET_ID,
                g_b=b"\x03" * 256,
                protocol=MagicMock(),
            )

            await asyncio.gather(
                manager.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted_call)),
                manager.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted_call)),
            )

            assert mock_adapter.exchange_keys.call_count == 1
            assert session.state == "ACCEPTED"

        asyncio.run(_run())

    def test_genuine_first_connection_failure_still_triggers_cleanup(
        self, temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
    ):
        """A genuine first connection failure from on_error must clean up and quarantine."""
        async def _run():
            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                persistence_store=temp_db,
                settings=voice_settings,
                gemini_session_factory=mock_gemini_factory,
            )

            # Capture on_error callback passed into connect_p2p
            captured_on_error = None
            def _mock_connect_p2p(*args, **kwargs):
                nonlocal captured_on_error
                captured_on_error = kwargs.get("on_error")
                return True
            mock_adapter.connect_p2p.side_effect = _mock_connect_p2p

            call_req = PhoneCallRequested(
                id=501,
                access_hash=601,
                date=5000,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_hash=b"\x00" * 32,
                protocol=MagicMock(),
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
            session = manager.get_session(MASTER_ID)
            assert session is not None

            active_call = PhoneCall(
                id=501,
                access_hash=601,
                date=5001,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_or_b=b"\x02" * 256,
                key_fingerprint=123456789,
                protocol=MagicMock(),
                connections=[],
                p2p_allowed=True,
                start_date=None,
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
            assert captured_on_error is not None

            # Simulate genuine native error (e.g. ICE negotiation failure)
            await captured_on_error(RuntimeError("ICE_CONNECTION_FAILED"))

            assert session.state == "ENDED"
            assert MASTER_ID in manager._quarantined_users
            assert manager.get_session(MASTER_ID) is None

        asyncio.run(_run())

    def test_duplicate_phone_call_does_not_reset_p2p_initiated(
        self, temp_db, voice_settings, mock_telethon, mock_adapter, mock_gemini_factory
    ):
        """Arriving duplicate PhoneCall updates must leave p2p_initiated set to True."""
        async def _run():
            manager = CallManager(
                telethon_client=mock_telethon,
                ntgcalls_adapter=mock_adapter,
                persistence_store=temp_db,
                settings=voice_settings,
                gemini_session_factory=mock_gemini_factory,
            )

            call_req = PhoneCallRequested(
                id=601,
                access_hash=701,
                date=6000,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_hash=b"\x00" * 32,
                protocol=MagicMock(),
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
            session = manager.get_session(MASTER_ID)

            active_call = PhoneCall(
                id=601,
                access_hash=701,
                date=6001,
                admin_id=MASTER_ID,
                participant_id=DEDICATED_USERBOT_ID,
                g_a_or_b=b"\x02" * 256,
                key_fingerprint=123456789,
                protocol=MagicMock(),
                connections=[],
                p2p_allowed=True,
                start_date=None,
            )
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
            assert session.p2p_initiated is True

            # Send duplicate
            await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
            assert session.p2p_initiated is True

        asyncio.run(_run())
