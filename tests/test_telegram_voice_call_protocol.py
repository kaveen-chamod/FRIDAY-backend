"""
Test suite validating Telegram Voice PhoneCallProtocol negotiation and layer compatibility.

Verifies:
1. build_call_protocol defaults to valid supported layers (65..92) and modern V3 library versions (13.0.0, 12.0.0, 9.0.0, 8.0.0).
2. Protocol negotiation selects mutual overlapping layers and common library versions.
3. Rejection of invalid peer layers (min_layer > 92, max_layer < 65, min_layer > max_layer) before MTProto wire requests.
4. Rejection of incompatible library versions before sending AcceptCallRequest.
5. Inbound call handling safely aborts and discards call without sending invalid AcceptCallRequest to Telegram server.
6. Outbound call handling uses valid supported protocol for RequestCallRequest and ConfirmCallRequest.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon.tl.functions.phone import (
    AcceptCallRequest,
    ConfirmCallRequest,
    DiscardCallRequest,
    RequestCallRequest,
)
from telethon.tl.types import (
    PhoneCallAccepted,
    PhoneCallDiscardReasonDisconnect,
    PhoneCallProtocol,
    PhoneCallRequested,
    UpdatePhoneCall,
)

from app.telegram_voice.call_manager import (
    DEFAULT_CALL_MAX_LAYER,
    DEFAULT_CALL_MIN_LAYER,
    DEFAULT_LIBRARY_VERSIONS,
    CallManager,
)
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
TARGET_ID = 777123456
CALL_ID = 999111222
ACCESS_HASH = 888222333444555


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_proto.db"
        store = PersistenceStore(db_path=db_path)
        yield store
        store.close()


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_secret_123")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_string_abc")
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
            "latency_ms": 10.0,
        }
        return mock

    return _create_gemini_session


@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=NTgCallsAdapter)
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.initialize.return_value = True
    adapter.create_p2p_call.return_value = True
    adapter.init_exchange.return_value = b"\x01" * 256
    adapter.exchange_keys.return_value = MagicMock(
        g_a_or_b=b"\x02" * 256,
        key_fingerprint=123456789,
    )
    adapter.connect_p2p.return_value = True
    adapter.send_signaling_data.return_value = True
    adapter.send_audio_frame.return_value = True
    adapter.stop_call.return_value = True
    # Return valid NTgCalls Protocol capabilities
    proto_mock = MagicMock()
    proto_mock.min_layer = 92
    proto_mock.max_layer = 92
    proto_mock.library_versions = ["8.0.0", "9.0.0", "12.0.0", "13.0.0"]
    proto_mock.udp_p2p = True
    proto_mock.udp_reflector = True
    adapter.get_protocol.return_value = proto_mock
    return adapter


def test_build_call_protocol_outbound_defaults(voice_settings, mock_telethon, mock_adapter, temp_db):
    """Verify outbound call protocol defaults to valid layers (65..92) and V3 versions."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    proto = manager.build_call_protocol(peer_protocol=None)
    assert proto.min_layer == DEFAULT_CALL_MIN_LAYER
    assert proto.max_layer == DEFAULT_CALL_MAX_LAYER
    assert proto.udp_p2p is True
    assert proto.udp_reflector is True
    assert "13.0.0" in proto.library_versions
    assert "12.0.0" in proto.library_versions
    # Crucial: 93 and 2.8.0 must NOT be present
    assert proto.min_layer <= 92
    assert proto.max_layer <= 92
    assert "2.8.0" not in proto.library_versions


def test_build_call_protocol_inbound_negotiation_success(voice_settings, mock_telethon, mock_adapter, temp_db):
    """Verify mutual protocol negotiation intersects valid overlapping layers and library versions."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    peer_proto = PhoneCallProtocol(
        min_layer=65,
        max_layer=92,
        library_versions=["12.0.0", "9.0.0", "other_version"],
        udp_p2p=True,
        udp_reflector=True,
    )

    negotiated = manager.build_call_protocol(peer_protocol=peer_proto)
    assert negotiated.min_layer == 65
    assert negotiated.max_layer == 92
    assert "12.0.0" in negotiated.library_versions
    assert "9.0.0" in negotiated.library_versions
    assert "other_version" not in negotiated.library_versions


def test_build_call_protocol_rejects_peer_min_layer_exceeding_max(voice_settings, mock_telethon, mock_adapter, temp_db):
    """
    Verify rejection when peer min_layer exceeds local maximum supported layer (e.g. min_layer=93 vs max_layer=92).
    This directly prevents CALL_PROTOCOL_COMPAT_LAYER_INVALID from reaching Telegram servers.
    """
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    invalid_peer = PhoneCallProtocol(
        min_layer=93,
        max_layer=93,
        library_versions=["13.0.0"],
        udp_p2p=True,
        udp_reflector=True,
    )

    with pytest.raises(ValueError, match=r"Incompatible call protocol layers"):
        manager.build_call_protocol(peer_protocol=invalid_peer)


def test_build_call_protocol_rejects_peer_max_layer_below_min(voice_settings, mock_telethon, mock_adapter, temp_db):
    """Verify rejection when peer max_layer is below local minimum supported layer (e.g. max_layer=50 vs min_layer=65)."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    ancient_peer = PhoneCallProtocol(
        min_layer=30,
        max_layer=50,
        library_versions=["13.0.0"],
        udp_p2p=True,
        udp_reflector=True,
    )

    with pytest.raises(ValueError, match=r"Incompatible call protocol layers"):
        manager.build_call_protocol(peer_protocol=ancient_peer)


def test_build_call_protocol_rejects_malformed_peer_min_greater_than_max(voice_settings, mock_telethon, mock_adapter, temp_db):
    """Verify rejection when peer sends malformed protocol with min_layer > max_layer."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    malformed_peer = PhoneCallProtocol(
        min_layer=90,
        max_layer=70,
        library_versions=["13.0.0"],
        udp_p2p=True,
        udp_reflector=True,
    )

    with pytest.raises(ValueError, match=r"Malformed peer call protocol"):
        manager.build_call_protocol(peer_protocol=malformed_peer)


def test_build_call_protocol_rejects_disjoint_library_versions(voice_settings, mock_telethon, mock_adapter, temp_db):
    """Verify rejection when peer offers no matching library versions."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
    )

    disjoint_peer = PhoneCallProtocol(
        min_layer=65,
        max_layer=92,
        library_versions=["1.0.0", "2.0.0"],  # None match 8.0.0..13.0.0
        udp_p2p=True,
        udp_reflector=True,
    )

    with pytest.raises(ValueError, match=r"Incompatible call library versions"):
        manager.build_call_protocol(peer_protocol=disjoint_peer)


def test_inbound_call_with_incompatible_layers_discards_call_safely(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """
    Verify end-to-end inbound call handling: when caller arrives with incompatible layers (e.g. min_layer=95),
    CallManager rejects the call locally, cleans up resources, discards on Telethon, and does NOT send AcceptCallRequest.
    """
    async def _run():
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
                min_layer=95,
                max_layer=95,
                library_versions=["13.0.0"],
                udp_p2p=True,
                udp_reflector=True,
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        # Call must not be active
        assert manager.active_call_count == 0
        assert manager.get_session(MASTER_ID) is None

        # AcceptCallRequest must NOT have been sent
        accept_requests = [
            c.args[0] for c in mock_telethon.call_args_list if isinstance(c.args[0], AcceptCallRequest)
        ]
        assert len(accept_requests) == 0

        # DiscardCallRequest must have been sent
        discard_requests = [
            c.args[0] for c in mock_telethon.call_args_list if isinstance(c.args[0], DiscardCallRequest)
        ]
        assert len(discard_requests) >= 1

    asyncio.run(_run())


def test_inbound_call_with_valid_layers_sends_compatible_protocol(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """
    Verify end-to-end inbound call handling: with valid peer protocol (65..92, 13.0.0),
    CallManager accepts the call and sends AcceptCallRequest with valid layer 65..92 and matching versions.
    """
    async def _run():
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
                library_versions=["13.0.0", "12.0.0", "8.0.0"],
                udp_p2p=True,
                udp_reflector=True,
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=incoming_call))

        assert manager.active_call_count == 1
        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.state == "RINGING"

        # Verify AcceptCallRequest protocol
        accept_req = next(
            c.args[0] for c in mock_telethon.call_args_list if isinstance(c.args[0], AcceptCallRequest)
        )
        assert accept_req.protocol.min_layer <= 92
        assert accept_req.protocol.max_layer == 92
        assert "13.0.0" in accept_req.protocol.library_versions
        assert "2.8.0" not in accept_req.protocol.library_versions

    asyncio.run(_run())


def test_outbound_call_sends_compatible_protocol(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """
    Verify outbound calling (RequestCallRequest and ConfirmCallRequest)
    sends valid PhoneCallProtocol with layers <= 92 and modern V3 versions.
    """
    async def _run():
        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=mock_gemini_factory,
        )

        prep = manager.prepare_outbound_call(caller_user_id=MASTER_ID, target_user_id=TARGET_ID)
        assert prep["status"] == "AWAITING_MASTER_CONFIRMATION"
        req_id = prep["req_id"]

        # Simulate RequestCall returning a valid call object
        mock_telethon.return_value = MagicMock(phone_call=MagicMock(id=CALL_ID, access_hash=ACCESS_HASH))

        await manager.initiate_confirmed_outbound_call(target_user_id=TARGET_ID, req_id=req_id)

        # 1. Verify RequestCallRequest protocol
        req_call = next(
            c.args[0] for c in mock_telethon.call_args_list if isinstance(c.args[0], RequestCallRequest)
        )
        assert req_call.protocol.min_layer <= 92
        assert req_call.protocol.max_layer == 92
        assert "13.0.0" in req_call.protocol.library_versions
        assert "2.8.0" not in req_call.protocol.library_versions

        # 2. Simulate PhoneCallAccepted from remote peer
        accepted_call = PhoneCallAccepted(
            id=CALL_ID,
            access_hash=ACCESS_HASH,
            date=1700000001,
            admin_id=MASTER_ID,
            participant_id=TARGET_ID,
            g_b=b"\x04" * 256,
            protocol=PhoneCallProtocol(
                min_layer=65,
                max_layer=92,
                library_versions=["13.0.0", "12.0.0"],
                udp_p2p=True,
                udp_reflector=True,
            ),
        )

        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted_call))

        # 3. Verify ConfirmCallRequest protocol
        confirm_call = next(
            c.args[0] for c in mock_telethon.call_args_list if isinstance(c.args[0], ConfirmCallRequest)
        )
        assert confirm_call.protocol.min_layer <= 92
        assert confirm_call.protocol.max_layer == 92
        assert "13.0.0" in confirm_call.protocol.library_versions
        assert "2.8.0" not in confirm_call.protocol.library_versions

    asyncio.run(_run())
