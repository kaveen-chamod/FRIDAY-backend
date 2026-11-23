"""
Regression test suite for F.R.I.D.A.Y. Telegram Voice Inbound acceptCall Async Future Bug.

Verifies:
1. Exact reproduction: unawaited Future passed to AcceptCallRequest raises TypeError: bytes or str expected, not <class '_asyncio.Future'>.
2. Successful inbound call acceptance when adapter.init_exchange returns an asyncio.Future (NTgCalls native behavior).
3. Backward compatibility when adapter.init_exchange returns raw bytes (synchronous behavior).
4. Failure handling and complete session cleanup when init_exchange returns an invalid type or Future resolving to non-bytes.
5. Inbound call active flow awaiting async exchange_keys and connect_p2p Futures.
6. Graceful cleanup and state recovery when acceptCall wire transmission fails.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import AcceptCallRequest, DiscardCallRequest
from telethon.tl.types import (
    PhoneCallDiscardReasonDisconnect,
    PhoneCallDiscardReasonHangup,
    PhoneCallProtocol,
    PhoneCallRequested,
    UpdatePhoneCall,
)

from app.telegram_voice.call_manager import CallManager
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
CALL_ID = 888777666
ACCESS_HASH = 123456789012345


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_voice.db"
        store = PersistenceStore(db_path=db_path)
        yield store
        store.close()


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_secret_123")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_string_abc")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    client.send_message = AsyncMock(return_value=MagicMock(id=101))
    client.get_input_entity = AsyncMock(return_value=MagicMock(user_id=MASTER_ID))
    client.return_value = MagicMock()
    return client


@pytest.fixture
def mock_gemini_factory():
    def _create_gemini_session(**kwargs):
        mock = MagicMock(spec=GeminiLiveSession)
        mock.start = AsyncMock(return_value=True)
        mock.close = AsyncMock(return_value=None)
        mock.is_active = True
        mock.metrics = {
            "inbound_frames_sent": 0,
            "outbound_chunks_received": 0,
            "latency_ms": 12.5,
        }
        return mock

    return _create_gemini_session


def test_telethon_accept_call_request_rejects_future_exact_reproduction():
    """
    Demonstrates and reproduces the exact Telethon wire serialization failure:
    Passing an unawaited _asyncio.Future to AcceptCallRequest raises:
    TypeError: bytes or str expected, not <class '_asyncio.Future'>
    """
    loop = asyncio.new_event_loop()
    try:
        fut = loop.create_future()
        req = AcceptCallRequest(
            peer=MagicMock(),
            g_b=fut,  # Passing unawaited Future
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
        )
        # Calling Telethon's serializer reproduces the exact observed TypeError
        with pytest.raises(TypeError, match=r"bytes or str expected, not <class '_asyncio\.Future'>"):
            req._bytes()
    finally:
        loop.close()


def test_inbound_call_accepts_when_init_exchange_returns_future(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that when adapter.init_exchange returns an asyncio.Future (native NTgCalls behavior),
    CallManager correctly awaits it, extracts the 256-byte g_b, and sends AcceptCallRequest with bytes.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True

        expected_g_b = b"\x05" * 256

        # Simulate native NTgCalls returning an asyncio.Future that resolves to bytes
        def _future_init_exchange(*args, **kwargs):
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(expected_g_b)
            return fut

        mock_adapter.init_exchange.side_effect = _future_init_exchange

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        # Verify call was accepted and session created
        assert manager.active_call_count == 1
        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.state == "RINGING"
        assert session.role == "MASTER"

        # Verify AcceptCallRequest was sent with bytes, not a Future
        assert mock_telethon.call_count >= 1
        accept_req = None
        for call_item in mock_telethon.call_args_list:
            arg = call_item.args[0]
            if isinstance(arg, AcceptCallRequest):
                accept_req = arg
                break

        assert accept_req is not None
        assert isinstance(accept_req.g_b, bytes)
        assert accept_req.g_b == expected_g_b
        # Ensure serialization passes cleanly without TypeError
        raw_bytes = accept_req._bytes()
        assert isinstance(raw_bytes, bytes)

    asyncio.run(_run())


def test_inbound_call_accepts_when_init_exchange_returns_sync_bytes(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify backward compatibility: when adapter.init_exchange returns synchronous bytes
    (mocked or sync adapter), CallManager handles it seamlessly without error.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        expected_g_b = b"\x07" * 256
        mock_adapter.init_exchange.return_value = expected_g_b

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.state == "RINGING"

        accept_req = next(
            call_item.args[0] for call_item in mock_telethon.call_args_list
            if isinstance(call_item.args[0], AcceptCallRequest)
        )
        assert isinstance(accept_req.g_b, bytes)
        assert accept_req.g_b == expected_g_b

    asyncio.run(_run())


def test_inbound_call_rejects_and_cleans_up_on_invalid_g_b_type(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that if adapter.init_exchange returns a Future resolving to non-bytes
    (or directly returns a non-bytes object), CallManager catches the TypeError,
    cleans up the call cleanly, and discards the call on Telethon.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True

        # Future resolves to an invalid integer instead of bytes
        def _bad_future(*args, **kwargs):
            fut = asyncio.get_running_loop().create_future()
            fut.set_result(123456)
            return fut

        mock_adapter.init_exchange.side_effect = _bad_future

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        # Call should not be active
        assert manager.active_call_count == 0
        assert manager.get_session(MASTER_ID) is None

        # NTgCalls stop_call must be called
        mock_adapter.stop_call.assert_called_once_with(MASTER_ID)

        # Telethon DiscardCallRequest must be sent
        discard_req = next(
            (c.args[0] for c in mock_telethon.call_args_list if isinstance(c.args[0], DiscardCallRequest)),
            None,
        )
        assert discard_req is not None
        assert isinstance(discard_req.reason, PhoneCallDiscardReasonDisconnect)

    asyncio.run(_run())


def test_inbound_call_active_awaits_async_exchange_keys_and_connect_p2p(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that when an inbound call transitions to active, if exchange_keys and connect_p2p
    return asyncio.Futures, they are properly awaited.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256

        exchange_keys_awaited = False
        connect_p2p_awaited = False

        def _async_exchange_keys(*args, **kwargs):
            nonlocal exchange_keys_awaited
            fut = asyncio.get_running_loop().create_future()
            def _resolve():
                nonlocal exchange_keys_awaited
                exchange_keys_awaited = True
                fut.set_result(MagicMock(g_a_or_b=b"\x02" * 256, key_fingerprint=123456789))
            asyncio.get_running_loop().call_soon(_resolve)
            return fut

        def _async_connect_p2p(*args, **kwargs):
            nonlocal connect_p2p_awaited
            fut = asyncio.get_running_loop().create_future()
            def _resolve():
                nonlocal connect_p2p_awaited
                connect_p2p_awaited = True
                fut.set_result(True)
            asyncio.get_running_loop().call_soon(_resolve)
            return fut

        mock_adapter.exchange_keys.side_effect = _async_exchange_keys
        mock_adapter.connect_p2p.side_effect = _async_connect_p2p

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        # 1. Start inbound call
        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        # 2. Simulate active transition from remote peer
        from telethon.tl.types import PhoneCall, PhoneConnection
        active_call = PhoneCall(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000001,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_or_b=b"\x04" * 256,
            key_fingerprint=987654321,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
            connections=[PhoneConnection(id=1, ip="127.0.0.1", ipv6="", port=1234, peer_tag=b"\x00" * 16)],
            start_date=1700000001,
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))

        # Both async operations must have completed
        assert exchange_keys_awaited is True
        assert connect_p2p_awaited is True

        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.state == "CONNECTING"

        # State transitions to ACTIVE only upon verified native CONNECTED callback
        manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")
        assert session.state == "ACTIVE"

    asyncio.run(_run())


def test_failed_accept_call_performs_complete_resource_cleanup(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that if sending AcceptCallRequest fails over the network, CallManager
    cleans up the Gemini session, closes the AudioBridge, stops NTgCalls,
    discards the call on Telethon, and sets call status to ERROR/ACCEPT_FAILED.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256

        # Telethon accept call raises network error
        async def _telethon_caller(req):
            if isinstance(req, AcceptCallRequest):
                raise ConnectionError("Network connection reset during acceptCall")
            return MagicMock()

        mock_telethon.side_effect = _telethon_caller

        gemini_mock = None

        def _factory(**kwargs):
            nonlocal gemini_mock
            gemini_mock = mock_gemini_factory(**kwargs)
            return gemini_mock

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0", "12.0.0", "9.0.0", "8.0.0"],
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        # Active call map should be empty
        assert manager.active_call_count == 0
        assert manager.get_session(MASTER_ID) is None

        # Gemini session must be closed
        assert gemini_mock is not None
        gemini_mock.close.assert_called_once()

        # NTgCalls stop_call must be called
        mock_adapter.stop_call.assert_called_with(MASTER_ID)

        # Database record must reflect ERROR and ACCEPT_FAILED
        history = temp_db.list_recent_calls(peer_user_id=MASTER_ID)
        assert len(history) == 1
        assert history[0]["status"] == "ERROR"
        assert "ACCEPT_FAILED" in history[0]["summary"]

    asyncio.run(_run())


# =============================================================================
# Lifecycle Hardening & Permanent Quarantine (Design A) Tests
# =============================================================================

def test_quarantine_released_after_normal_teardown(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verified Clean Teardown Requirement: After a call completes normally and
    native resources are confirmed released, the user is NOT permanently quarantined.
    Subsequent inbound calls must be admitted, not falsely rejected with BUSY.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.stop_call = AsyncMock(return_value=True)
        mock_adapter.is_call_active = MagicMock(return_value=False)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )

        # 1. First call admitted and setup succeeds
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        assert manager.active_call_count == 1
        assert MASTER_ID in manager._active_sessions

        # 2. Terminate call normally
        await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
        assert manager.active_call_count == 0
        assert MASTER_ID not in manager._quarantined_users

        # 3. Subsequent inbound call is ADMITTED successfully (not rejected with BUSY!)
        mock_telethon.reset_mock()
        incoming_call_2 = PhoneCallRequested(
            id=CALL_ID + 1,
            access_hash=ACCESS_HASH + 1,
            date=1700000001,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call_2))
        assert manager.active_call_count == 1
        assert MASTER_ID in manager._active_sessions

        # Verify no BUSY discard was sent for Call 2
        sent_discards = [
            c.args[0] for c in mock_telethon.call_args_list
            if len(c.args) > 0 and isinstance(c.args[0], DiscardCallRequest)
        ]
        assert len(sent_discards) == 0

        # Terminate Call 2
        await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
        assert manager.active_call_count == 0
        assert MASTER_ID not in manager._quarantined_users

        # 4. Outbound call to cleared user is permitted
        prep = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=MASTER_ID)
        session = await manager.initiate_confirmed_outbound_call(target_user_id=MASTER_ID, req_id=prep["req_id"])
        assert session is not None
        assert manager.active_call_count == 1

        await manager.close()

    asyncio.run(_run())


def test_permanent_quarantine_after_stop_timeout_or_failure(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Design A Requirement: If stop_call fails or times out, the user is still
    quarantined, tracked as unresolved teardown, and never re-admitted.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        # stop_call returns False (e.g. timeout / unresolved)
        mock_adapter.stop_call = AsyncMock(return_value=False)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        assert manager.active_call_count == 1

        # Terminate
        await manager.terminate_call(MASTER_ID, reason="PEER_DISCONNECT")
        assert manager.active_call_count == 0
        assert MASTER_ID in manager._quarantined_users
        assert MASTER_ID in manager._unresolved_teardowns

        # Inbound is rejected with BUSY
        mock_telethon.reset_mock()
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        assert manager.active_call_count == 0

    asyncio.run(_run())


def test_concurrent_cleanup_callers_await_same_event(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that concurrent callers to _cleanup_session wait on the same session.cleanup_event
    and execute native stop/teardown exactly once.
    """
    async def _run():
        stop_call_count = 0

        async def _mock_stop(uid):
            nonlocal stop_call_count
            stop_call_count += 1
            await asyncio.sleep(0.05)
            return True

        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.stop_call = _mock_stop

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        session = manager.get_session(MASTER_ID)
        assert session is not None
        call_id = session.call_id

        # Fire two concurrent cleanup invocations
        results = await asyncio.gather(
            manager._cleanup_session(MASTER_ID, expected_call_id=call_id),
            manager._cleanup_session(MASTER_ID, expected_call_id=call_id),
            return_exceptions=True,
        )
        assert not any(isinstance(r, Exception) for r in results)
        assert stop_call_count == 1
        assert manager.active_call_count == 0

    asyncio.run(_run())


def test_stale_expected_call_id_cleanup_ignored(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that an asynchronous cleanup task carrying an outdated expected_call_id
    does not terminate or disturb a newer active session.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.stop_call = AsyncMock(return_value=True)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        session = manager.get_session(MASTER_ID)
        assert session is not None

        # Call cleanup with mismatched expected_call_id
        await manager._cleanup_session(MASTER_ID, expected_call_id="call_stale_uuid_123")

        # Session remains active
        assert manager.get_session(MASTER_ID) is not None
        assert mock_adapter.stop_call.call_count == 0

        # Now clean up with correct id
        await manager._cleanup_session(MASTER_ID, expected_call_id=session.call_id)
        assert manager.get_session(MASTER_ID) is None
        assert mock_adapter.stop_call.call_count == 1

    asyncio.run(_run())


def test_connect_p2p_on_error_dispatched_once_with_call_id_guard(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that connect_p2p's on_error callback properly schedules cleanup with
    the expected_call_id and handles errors safely without crashing or double-cleanup.
    """
    async def _run():
        captured_on_error = None

        def _connect_p2p(**kwargs):
            nonlocal captured_on_error
            captured_on_error = kwargs.get("on_error")
            return None

        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.exchange_keys.return_value = 123456789
        mock_adapter.connect_p2p = _connect_p2p
        mock_adapter.stop_call = AsyncMock(return_value=True)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        from telethon.tl.types import PhoneCall, PhoneConnection
        active_call = PhoneCall(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000001,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_or_b=b"\x04" * 256,
            key_fingerprint=987654321,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
            connections=[PhoneConnection(id=1, ip="127.0.0.1", ipv6="", port=1234, peer_tag=b"\x00" * 16)],
            start_date=1700000001,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))

        assert captured_on_error is not None
        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.state == "CONNECTING"

        # Trigger on_error callback
        err = RuntimeError("Native WebRTC transport error")
        ret = captured_on_error(err)
        if asyncio.iscoroutine(ret):
            await ret

        # Give scheduled task a moment to finish
        await asyncio.sleep(0.05)

        assert manager.get_session(MASTER_ID) is None
        assert MASTER_ID in manager._quarantined_users

    asyncio.run(_run())


def test_deadlock_free_shutdown_with_unresolved_native_teardown(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify close() does not deadlock, halts volatile tasks, awaits active cleanups.
    Under FIX 1: when native teardown is unresolved, adapter.close() is NOT called,
    a strong adapter reference is retained, and the manager is flagged unrecoverable.
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.stop_call = AsyncMock(return_value=False)  # Unresolved stop
        mock_adapter.close = MagicMock()

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        assert manager.active_call_count == 1

        # Call close with timeout guard to verify zero deadlock
        await asyncio.wait_for(manager.close(), timeout=2.0)

        assert manager.active_call_count == 0
        assert manager._is_closing is True
        assert MASTER_ID in manager._unresolved_teardowns
        # FIX 1: adapter.close() must NOT be called on unresolved teardowns
        mock_adapter.close.assert_not_called()
        assert manager.is_adapter_unrecoverable is True
        assert manager.pinned_adapter_ref is mock_adapter

        # Subsequent outbound call preparation rejected as unrecoverable
        with pytest.raises(RuntimeError, match="adapter is unrecoverable"):
            manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=MASTER_ID)

    asyncio.run(_run())


def test_shutdown_closes_adapter_when_all_teardowns_verified(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    Verify that when all active call teardowns are verified successful, close()
    safely calls adapter.close().
    """
    async def _run():
        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.stop_call = AsyncMock(return_value=True)  # Verified stop
        mock_adapter.close = MagicMock()

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        assert manager.active_call_count == 1

        await asyncio.wait_for(manager.close(), timeout=2.0)

        assert manager.active_call_count == 0
        assert manager.is_adapter_unrecoverable is False
        mock_adapter.close.assert_called_once()

    asyncio.run(_run())


def test_cancellation_of_close_does_not_cancel_essential_cleanup(
    voice_settings, mock_telethon, mock_gemini_factory, temp_db
):
    """
    FIX 2 Requirement: External cancellation of manager.close() while awaiting
    _cleanup_session() does not interrupt essential cleanup or native teardown.
    cleanup_event is set, quarantine is enforced, and close() propagates CancelledError.
    """
    async def _run():
        stop_call_completed = False

        async def _delayed_stop(uid):
            nonlocal stop_call_completed
            await asyncio.sleep(0.08)
            stop_call_completed = True
            return True

        mock_adapter = MagicMock(spec=NTgCallsAdapter)
        mock_adapter.is_available = True
        mock_adapter.is_initialized = True
        mock_adapter.initialize.return_value = True
        mock_adapter.create_p2p_call.return_value = True
        mock_adapter.init_exchange.return_value = b"\x01" * 256
        mock_adapter.stop_call = _delayed_stop
        mock_adapter.close = MagicMock()

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        incoming_call = PhoneCallRequested(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000000,
            admin_id=MASTER_ID,
            participant_id=MASTER_ID,
            g_a_hash=b"\x03" * 32,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=["13.0.0"],
            ),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))
        session = manager.get_session(MASTER_ID)
        assert session is not None

        # Start close() in a task and cancel it immediately while stop_call is in flight
        close_task = asyncio.create_task(manager.close())
        await asyncio.sleep(0.02)
        close_task.cancel()

        # close() must raise CancelledError (not silently swallow cancellation)
        with pytest.raises(asyncio.CancelledError):
            await close_task

        # Essential cleanup must still have completed fully
        assert stop_call_completed is True
        assert session.cleanup_event.is_set() is True
        assert manager.active_call_count == 0
        assert MASTER_ID in manager._quarantined_users
        mock_adapter.close.assert_called_once()

    asyncio.run(_run())
