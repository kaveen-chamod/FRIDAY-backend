"""
Regression and Integration Test Suite for F.R.I.D.A.Y. Telegram Voice Consecutive Calls Lifecycle.

Covers all 22 required test scenarios:
 1. Incoming Call A -> Normal Hangup -> Incoming Call B connects successfully.
 2. Incoming Call A -> Normal Hangup -> Incoming Call B -> Normal Hangup -> Incoming Call C connects successfully.
 3. Incoming Call A -> Caller Hangup -> Incoming Call B connects successfully.
 4. Incoming Call A -> Friday Hangup -> Incoming Call B connects successfully.
 5. Outgoing Call A -> Normal Hangup -> Incoming Call B connects successfully.
 6. Incoming Call A -> Normal Hangup -> Outgoing Call B initiates and connects successfully.
 7. Outgoing Call A -> Normal Hangup -> Outgoing Call B initiates and connects successfully.
 8. Call with Gemini TTS Quota exhaustion fallback to Edge-TTS -> call ends -> Call 2 connects successfully.
 9. Call with audio frame bridge active -> clean teardown -> Call 2 audio bridge connects and processes frames.
10. Incoming Call with caller discard during P2P exchange -> clean teardown -> Call 2 connects.
11. Call experiencing unhandled exception in outbound audio worker -> safe termination -> Call 2 connects.
12. Call experiencing unhandled exception in inbound audio processor -> safe termination -> Call 2 connects.
13. Call experiencing NTgCalls native stop failure/timeout -> remains in unresolved teardowns -> adapter marked unrecoverable.
14. Rapid successive call attempts from same user (debounced/idempotency preserved without deadlocks).
15. Simultaneous call requests from different users (concurrency limit enforced cleanly without cross-talk).
16. Delayed discard event from Call 1 arriving after Call 2 has already connected -> Call 2 is NOT dropped.
17. Stale audio frame or native connection state callback from Call 1 arriving during Call 2 -> ignored safely.
18. Teardown with slow background task cleanup -> Call 2 waits for clean lock or handles in-flight teardown gracefully.
19. Duplicate Telegram PhoneCall updates for same call_id -> idempotent handling, no duplicate session creation.
20. Call from MASTER user permitted; Call from GUEST user rejected with authorization error; Call from unauthorized user rejected.
21. Voice call watchdog during repeated calls -> correctly monitors health across calls without stale references.
22. Diagnostics inspects call state before, during, and after repeated calls -> accurately reflects active sessions and zero leaked quarantine.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import ConfirmCallRequest, DiscardCallRequest
from telethon.tl.types import (
    InputPhoneCall,
    PhoneCall,
    PhoneCallAccepted,
    PhoneCallDiscardReasonBusy,
    PhoneCallDiscardReasonDisconnect,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscardReasonMissed,
    PhoneCallDiscarded,
    PhoneCallProtocol,
    PhoneCallRequested,
    PhoneConnection,
    UpdatePhoneCall,
)

from app.telegram_voice.audio_bridge import AudioBridge, TG_FRAME_BYTES
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.client import TelegramVoiceClient
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
TARGET_ID = 987654321
GUEST_ID = 555666777
UNAUTHORIZED_ID = 999888777
DEDICATED_USERBOT_ID = 1122334455


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_consecutive_voice.db"
        store = PersistenceStore(db_path=db_path)
        try:
            yield store
        finally:
            store.close()


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_consecutive")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_consecutive")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "30")
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


@pytest.fixture
def mock_telethon():
    client = AsyncMock()
    client.is_connected = MagicMock(return_value=True)
    client.get_me = AsyncMock(return_value=MagicMock(id=DEDICATED_USERBOT_ID))
    client.send_message = AsyncMock(return_value=MagicMock(id=101))
    client.get_input_entity = AsyncMock(return_value=MagicMock(user_id=MASTER_ID))
    client.return_value = MagicMock()
    return client


@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=NTgCallsAdapter)
    adapter.is_available = True
    adapter.is_initialized = True
    adapter.initialize = MagicMock(return_value=True)
    adapter.create_p2p_call = MagicMock(return_value=True)
    adapter.init_exchange = MagicMock(return_value=b"\x01" * 256)
    adapter.exchange_keys = MagicMock(return_value=MagicMock(g_a_or_b=b"\x02" * 256, key_fingerprint=123456789))
    adapter.connect_p2p = MagicMock(return_value=True)
    adapter.stop_call = AsyncMock(return_value=True)
    adapter.is_call_active = MagicMock(return_value=False)
    adapter.close = MagicMock()
    return adapter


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


async def _simulate_incoming_call(
    manager: CallManager,
    user_id: int,
    call_id: int,
    access_hash: int = 1000,
) -> CallSession:
    """Helper to simulate full inbound call negotiation up to ACTIVE state."""
    call_req = PhoneCallRequested(
        id=call_id,
        access_hash=access_hash,
        date=1700000000,
        admin_id=user_id,
        participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32,
        protocol=PhoneCallProtocol(
            min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]
        ),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    session = manager.get_session(user_id)
    assert session is not None

    conn = PhoneConnection(id=1, ip="198.51.100.1", ipv6="", port=443, peer_tag=b"\x01" * 16)
    active_call = PhoneCall(
        id=call_id,
        access_hash=access_hash,
        date=1700000001,
        admin_id=user_id,
        participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256,
        key_fingerprint=123456789,
        protocol=PhoneCallProtocol(
            min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]
        ),
        connections=[conn],
        p2p_allowed=True,
        start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(user_id, "CONNECTED")
    assert session.state == "ACTIVE"
    return session


async def _simulate_outbound_call(
    manager: CallManager,
    caller_id: int,
    target_id: int,
    call_id: int = 2000,
    access_hash: int = 2001,
) -> CallSession:
    """Helper to simulate full outbound call negotiation up to ACTIVE state."""
    prep = manager.prepare_outbound_call(caller_id, target_id, purpose="Test Outbound")
    session = await manager.initiate_confirmed_outbound_call(target_id, prep["req_id"], "Test Outbound")
    assert session is not None

    accepted_call = PhoneCallAccepted(
        id=call_id,
        access_hash=access_hash,
        date=1700000000,
        admin_id=DEDICATED_USERBOT_ID,
        participant_id=target_id,
        g_b=b"\x03" * 256,
        protocol=PhoneCallProtocol(
            min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]
        ),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=accepted_call))

    conn = PhoneConnection(id=1, ip="198.51.100.1", ipv6="", port=443, peer_tag=b"\x01" * 16)
    active_call = PhoneCall(
        id=call_id,
        access_hash=access_hash,
        date=1700000001,
        admin_id=DEDICATED_USERBOT_ID,
        participant_id=target_id,
        g_a_or_b=b"\x02" * 256,
        key_fingerprint=123456789,
        protocol=PhoneCallProtocol(
            min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]
        ),
        connections=[conn],
        p2p_allowed=True,
        start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(target_id, "CONNECTED")
    assert session.state == "ACTIVE"
    return session


# =============================================================================
# SCENARIO 1 & 2: CONSECUTIVE INCOMING CALLS (2 and 3 CALL SEQUENCES)
# =============================================================================

@pytest.mark.anyio
async def test_scenario_01_two_consecutive_incoming_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 1: Incoming Call A -> Normal Hangup -> Incoming Call B connects successfully."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # 1. Incoming Call A connects
    session_a = await _simulate_incoming_call(manager, MASTER_ID, call_id=101)
    assert manager.active_call_count == 1
    assert MASTER_ID not in manager._quarantined_users

    # 2. Terminate Call A
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    # 3. Incoming Call B connects
    session_b = await _simulate_incoming_call(manager, MASTER_ID, call_id=102)
    assert manager.active_call_count == 1
    assert session_b.call_id != session_a.call_id
    assert session_b.state == "ACTIVE"

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users


@pytest.mark.anyio
async def test_scenario_02_three_consecutive_incoming_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 2: Incoming Call A -> Hangup -> Call B -> Hangup -> Call C connects successfully."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    for call_id in (201, 202, 203):
        session = await _simulate_incoming_call(manager, MASTER_ID, call_id=call_id)
        assert manager.active_call_count == 1
        assert session.state == "ACTIVE"
        await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
        assert manager.active_call_count == 0
        assert MASTER_ID not in manager._quarantined_users


# =============================================================================
# SCENARIO 3 & 4: CALLER HANGUP vs FRIDAY HANGUP
# =============================================================================

@pytest.mark.anyio
async def test_scenario_03_caller_hangup_then_consecutive_incoming(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 3: Incoming Call A -> Remote Caller Hangup (PhoneCallDiscarded) -> Call B connects."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Call A connects
    await _simulate_incoming_call(manager, MASTER_ID, call_id=301, access_hash=3001)

    # Remote caller hangs up
    discard = PhoneCallDiscarded(
        id=301,
        reason=PhoneCallDiscardReasonHangup(),
        need_rating=False,
        need_debug=False,
        video=False,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=discard))
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    # Call B connects immediately
    session_b = await _simulate_incoming_call(manager, MASTER_ID, call_id=302, access_hash=3002)
    assert manager.active_call_count == 1
    assert session_b.state == "ACTIVE"

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


@pytest.mark.anyio
async def test_scenario_04_friday_hangup_then_consecutive_incoming(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 4: Incoming Call A -> Friday initiates terminate_call -> Call B connects."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    await _simulate_incoming_call(manager, MASTER_ID, call_id=401)
    await manager.terminate_call(MASTER_ID, reason="FRIDAY_COMMAND_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    session_b = await _simulate_incoming_call(manager, MASTER_ID, call_id=402)
    assert manager.active_call_count == 1
    assert session_b.state == "ACTIVE"

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 5, 6, 7: OUTBOUND & INBOUND INTEROPERABILITY
# =============================================================================

@pytest.mark.anyio
async def test_scenario_05_outgoing_then_incoming_call(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 5: Outgoing Call A -> Hangup -> Incoming Call B connects successfully."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Outgoing Call to MASTER_ID
    await _simulate_outbound_call(manager, MASTER_ID, MASTER_ID, call_id=501)
    assert manager.active_call_count == 1

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    # Incoming Call from MASTER_ID
    session_b = await _simulate_incoming_call(manager, MASTER_ID, call_id=502)
    assert manager.active_call_count == 1
    assert session_b.direction == "INCOMING_MASTER"

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


@pytest.mark.anyio
async def test_scenario_06_incoming_then_outgoing_call(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 6: Incoming Call A -> Hangup -> Outgoing Call B initiates and connects."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    await _simulate_incoming_call(manager, MASTER_ID, call_id=601)
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    session_b = await _simulate_outbound_call(manager, MASTER_ID, MASTER_ID, call_id=602)
    assert manager.active_call_count == 1
    assert session_b.direction == "OUTBOUND_MASTER"

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


@pytest.mark.anyio
async def test_scenario_07_two_consecutive_outgoing_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 7: Outgoing Call A -> Hangup -> Outgoing Call B connects successfully."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    await _simulate_outbound_call(manager, MASTER_ID, MASTER_ID, call_id=701)
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    session_b = await _simulate_outbound_call(manager, MASTER_ID, MASTER_ID, call_id=702)
    assert manager.active_call_count == 1

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 8: GEMINI TTS QUOTA EXHAUSTION FALLBACK
# =============================================================================

@pytest.mark.anyio
async def test_scenario_08_gemini_tts_quota_fallback_across_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 8: Gemini 429 quota exhaustion activates Edge-TTS fallback; consecutive calls connect cleanly."""
    from app.agent import FridayAgent
    from google.genai.errors import ClientError

    agent = object.__new__(FridayAgent)
    agent.tts_model = "test-gemini-tts"
    agent.client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=MagicMock(
                side_effect=ClientError(
                    429,
                    {"error": {"status": "RESOURCE_EXHAUSTED", "message": "daily quota exceeded"}},
                )
            )
        )
    )
    agent._response_content = MagicMock(return_value=SimpleNamespace(parts=[]))

    # Verify agent._synthesize_sync falls back to Edge-TTS without throwing
    with patch.object(agent, "_synthesize_edge_sync", return_value=(b"edge-audio-frame", "audio/mpeg")) as edge_mock:
        audio, mime = agent._synthesize_sync("Quota test text")
        assert audio == b"edge-audio-frame"
        assert mime == "audio/mpeg"
        edge_mock.assert_called_once()

    # Now verify CallManager handles Call 1 and Call 2 cleanly while using this agent
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
        agent=agent,
    )

    session_a = await _simulate_incoming_call(manager, MASTER_ID, call_id=801)
    assert session_a.state == "ACTIVE"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0

    session_b = await _simulate_incoming_call(manager, MASTER_ID, call_id=802)
    assert session_b.state == "ACTIVE"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 9: AUDIO FRAME BRIDGE ACTIVE ACROSS CONSECUTIVE CALLS
# =============================================================================

@pytest.mark.anyio
async def test_scenario_09_audio_bridge_processing_across_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 9: Audio bridge active in Call 1, cleanly torn down, Call 2 processes frames seamlessly."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Call 1
    session_1 = await _simulate_incoming_call(manager, MASTER_ID, call_id=901)
    pcm_48k = b"\x00\x01" * 960  # 1920 bytes (20 ms at 48 kHz mono 16-bit)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    assert session_1.tg_inbound_frames == 1
    assert session_1.tg_inbound_bytes == len(pcm_48k)

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert session_1.audio_bridge.is_active is False

    # Call 2
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=902)
    assert session_2.audio_bridge.is_active is True
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    assert session_2.tg_inbound_frames == 2
    assert session_2.tg_inbound_bytes == len(pcm_48k) * 2

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert session_2.audio_bridge.is_active is False


# =============================================================================
# SCENARIO 10: DISCARD DURING P2P EXCHANGE
# =============================================================================

@pytest.mark.anyio
async def test_scenario_10_discard_during_p2p_exchange(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 10: Remote caller discards while session is in CONNECTING (P2P exchange in flight)."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # 1. Incoming call requested
    call_req = PhoneCallRequested(
        id=1001,
        access_hash=10001,
        date=1700000000,
        admin_id=MASTER_ID,
        participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    session = manager.get_session(MASTER_ID)
    assert session.state == "RINGING"

    # 2. First PhoneCall update -> triggers CONNECTING state
    conn = PhoneConnection(id=1, ip="198.51.100.1", ipv6="", port=443, peer_tag=b"\x01" * 16)
    active_call = PhoneCall(
        id=1001,
        access_hash=10001,
        date=1700000001,
        admin_id=MASTER_ID,
        participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256,
        key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[conn],
        p2p_allowed=True,
        start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    assert session.state == "CONNECTING"

    # 3. Remote peer immediately discards before CONNECTED callback arrives
    discard = PhoneCallDiscarded(
        id=1001,
        reason=PhoneCallDiscardReasonDisconnect(),
        need_rating=False,
        need_debug=False,
        video=False,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=discard))
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    # 4. Call 2 connects successfully
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1002)
    assert session_2.state == "ACTIVE"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 11 & 12: UNHANDLED WORKER EXCEPTIONS
# =============================================================================

@pytest.mark.anyio
async def test_scenario_11_unhandled_outbound_audio_worker_exception(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 11: Unhandled exception in outbound audio worker safely terminates call; Call 2 connects."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    session_1 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1101)

    # Force error in audio bridge get_telegram_frame
    with patch.object(session_1.audio_bridge, "get_telegram_frame", side_effect=RuntimeError("Corrupt audio frame")):
        # Let outbound worker encounter error and schedule termination
        await asyncio.sleep(0.05)

    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    # Call 2 connects cleanly
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1102)
    assert session_2.state == "ACTIVE"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


@pytest.mark.anyio
async def test_scenario_12_unhandled_inbound_audio_processor_exception(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 12: Unhandled exception in _on_adapter_audio_frame safely terminates call; Call 2 connects."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    session_1 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1201)

    # Inject exception into push_telegram_audio
    with patch.object(session_1.audio_bridge, "push_telegram_audio", side_effect=ValueError("Fatal inbound DSP failure")):
        pcm_48k = b"\x00\x01" * 960
        manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
        await asyncio.sleep(0.05)

    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    # Call 2 connects cleanly
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1202)
    assert session_2.state == "ACTIVE"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 13: NTGCALLS NATIVE STOP FAILURE / UNRESOLVED TEARDOWN
# =============================================================================

@pytest.mark.anyio
async def test_scenario_13_native_stop_failure_leaves_quarantined_and_unrecoverable(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 13: Native stop failure keeps user quarantined; subsequent calls rejected with clear error."""
    mock_adapter.stop_call = AsyncMock(return_value=False)  # Native engine fails to stop

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    await _simulate_incoming_call(manager, MASTER_ID, call_id=1301)
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    assert manager.active_call_count == 0
    assert MASTER_ID in manager._quarantined_users
    assert MASTER_ID in manager._unresolved_teardowns
    assert manager.is_adapter_unrecoverable is True

    # Subsequent call attempt from quarantined user is rejected with BUSY
    call_req = PhoneCallRequested(
        id=1302,
        access_hash=13002,
        date=1700000002,
        admin_id=MASTER_ID,
        participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    mock_telethon.reset_mock()
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    assert manager.active_call_count == 0

    # Verify DiscardCallRequest with PhoneCallDiscardReasonBusy was sent
    sent_discards = [
        c.args[0] for c in mock_telethon.call_args_list
        if len(c.args) > 0 and isinstance(c.args[0], DiscardCallRequest)
    ]
    assert len(sent_discards) == 1
    assert isinstance(sent_discards[0].reason, PhoneCallDiscardReasonBusy)


# =============================================================================
# SCENARIO 14 & 15: RAPID SUCCESSIVE ATTEMPTS & CONCURRENCY
# =============================================================================

@pytest.mark.anyio
async def test_scenario_14_rapid_successive_incoming_attempts_debounced(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 14: Rapid successive call requests from same user serialized without deadlock."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    call_req_1 = PhoneCallRequested(
        id=1401, access_hash=14001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    call_req_2 = PhoneCallRequested(
        id=1402, access_hash=14002, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )

    # Dispatch both requests concurrently
    await asyncio.gather(
        manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_1)),
        manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_2)),
    )

    # Exactly one session exists, second is rejected or queued
    assert manager.active_call_count == 1
    active_session = manager.get_session(MASTER_ID)
    assert active_session is not None
    assert active_session.telethon_call_id in (1401, 1402)

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0


@pytest.mark.anyio
async def test_scenario_15_simultaneous_calls_from_different_users(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 15: Simultaneous calls from two users; max_concurrent=1 rejects the second with BUSY."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # First user (MASTER)
    await _simulate_incoming_call(manager, MASTER_ID, call_id=1501)
    assert manager.active_call_count == 1

    # Second user attempts to call while MASTER call is active
    other_user_id = TARGET_ID
    call_req_other = PhoneCallRequested(
        id=1502, access_hash=15002, date=1700000001, admin_id=other_user_id, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    mock_telethon.reset_mock()
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_other))

    # Concurrency limit preserved
    assert manager.active_call_count == 1
    assert manager.get_session(other_user_id) is None

    # Verify second user received BUSY discard
    sent_discards = [
        c.args[0] for c in mock_telethon.call_args_list
        if len(c.args) > 0 and isinstance(c.args[0], DiscardCallRequest)
    ]
    assert len(sent_discards) == 1
    assert sent_discards[0].peer.id == 1502
    assert isinstance(sent_discards[0].reason, PhoneCallDiscardReasonBusy)

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 16 & 17: DELAYED / STALE OUT-OF-ORDER EVENTS & GENERATION ISOLATION
# =============================================================================

@pytest.mark.anyio
async def test_scenario_16_delayed_discard_from_call_1_does_not_drop_call_2(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 16: Delayed discard from Call 1 arriving after Call 2 connects is safely ignored."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Call 1 connects and ends
    await _simulate_incoming_call(manager, MASTER_ID, call_id=1601, access_hash=16001)
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0

    # Call 2 connects
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1602, access_hash=16002)
    assert manager.active_call_count == 1
    assert session_2.state == "ACTIVE"

    # Now a delayed PhoneCallDiscarded arrives for Call 1 (id=1601)
    delayed_discard_1 = PhoneCallDiscarded(
        id=1601,
        reason=PhoneCallDiscardReasonDisconnect(),
        need_rating=False,
        need_debug=False,
        video=False,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=delayed_discard_1))

    # Call 2 MUST NOT be dropped!
    assert manager.active_call_count == 1
    assert session_2.state == "ACTIVE"
    assert manager.get_session(MASTER_ID) is session_2

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


@pytest.mark.anyio
async def test_scenario_17_stale_callback_from_prior_call_generation_ignored(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 17: Stale CLOSED connection callback from Call 1 arriving during Call 2 is ignored."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Call 1 (generation 1)
    await _simulate_incoming_call(manager, MASTER_ID, call_id=1701)
    assert manager._session_generations[MASTER_ID] == 1
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    # Call 2 (generation 2)
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1702)
    assert manager._session_generations[MASTER_ID] == 2
    assert session_2.generation == 2
    assert session_2.state == "ACTIVE"

    # Simulate stale callback delivering generation 1
    with patch.object(session_2, "generation", 1):
        manager._on_adapter_connection_change(MASTER_ID, "CLOSED")

    # Because session generation (1) != manager._session_generations (2), callback was dropped
    assert session_2.state == "ACTIVE"
    assert manager.active_call_count == 1

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 18: SLOW BACKGROUND TASK CLEANUP HANDLED GRACEFULLY
# =============================================================================

@pytest.mark.anyio
async def test_scenario_18_slow_background_cleanup_allows_clean_consecutive_call(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 18: Stop call with slight delay completes essential cleanup and allows Call 2 cleanly."""
    async def _slow_stop(uid):
        await asyncio.sleep(0.04)
        return True

    mock_adapter.stop_call = _slow_stop

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    await _simulate_incoming_call(manager, MASTER_ID, call_id=1801)
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert MASTER_ID not in manager._quarantined_users

    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=1802)
    assert session_2.state == "ACTIVE"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 19: DUPLICATE PHONE_CALL UPDATES
# =============================================================================

@pytest.mark.anyio
async def test_scenario_19_duplicate_phone_call_updates_idempotent(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 19: Repeated duplicate PhoneCall updates do not recreate session or repeat P2P."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    call_req = PhoneCallRequested(
        id=1901, access_hash=19001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    session = manager.get_session(MASTER_ID)

    active_call = PhoneCall(
        id=1901, access_hash=19001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[], p2p_allowed=True, start_date=None,
    )

    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))

    assert mock_adapter.connect_p2p.call_count == 1
    assert mock_adapter.exchange_keys.call_count == 1
    assert manager.active_call_count == 1
    assert manager.get_session(MASTER_ID) is session

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 20: AUTHORIZATION (MASTER vs GUEST vs UNAUTHORIZED)
# =============================================================================

@pytest.mark.anyio
async def test_scenario_20_authorization_policy_enforcement(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 20: MASTER permitted; GUEST rejected with disabled error; UNAUTHORIZED rejected."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
        allow_guest_calls=False,
    )

    # 1. MASTER call permitted
    session_master = await _simulate_incoming_call(manager, MASTER_ID, call_id=2001)
    assert session_master.role == "MASTER"
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    # 2. GUEST call rejected (guest calling disabled)
    mock_telethon.reset_mock()
    call_req_guest = PhoneCallRequested(
        id=2002, access_hash=20002, date=1700000000, admin_id=GUEST_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    with patch.object(manager.registry, "can_admit_call", return_value=(True, "GUEST", "OK")):
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_guest))

    assert manager.get_session(GUEST_ID) is None
    sent_discards = [
        c.args[0] for c in mock_telethon.call_args_list
        if len(c.args) > 0 and isinstance(c.args[0], DiscardCallRequest)
    ]
    assert len(sent_discards) == 1
    assert isinstance(sent_discards[0].reason, PhoneCallDiscardReasonBusy)

    # 3. UNAUTHORIZED call rejected
    mock_telethon.reset_mock()
    call_req_unauth = PhoneCallRequested(
        id=2003, access_hash=20003, date=1700000000, admin_id=UNAUTHORIZED_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    with patch.object(manager.registry, "can_admit_call", return_value=(False, "UNKNOWN", "UNAUTHORIZED")):
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_unauth))

    assert manager.get_session(UNAUTHORIZED_ID) is None


# =============================================================================
# SCENARIO 21: WATCHDOG HEALTH MONITORING ACROSS CONSECUTIVE CALLS
# =============================================================================

@pytest.mark.anyio
async def test_scenario_21_watchdog_health_monitoring_across_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 21: Watchdog correctly monitors MTProto connection across multiple calls without leaking."""
    client = TelegramVoiceClient(settings=voice_settings)
    client._running = True
    client._client = mock_telethon
    mock_telethon.is_connected = MagicMock(return_value=True)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )
    client.call_manager = manager

    # Start watchdog
    client.start_watchdog()
    assert client._watchdog_task is not None

    # Call 1 occurs while watchdog runs
    await _simulate_incoming_call(manager, MASTER_ID, call_id=2101)
    assert manager.active_call_count == 1
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0

    # Call 2 occurs while watchdog runs
    await _simulate_incoming_call(manager, MASTER_ID, call_id=2102)
    assert manager.active_call_count == 1
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0

    await client.stop_watchdog()
    assert client._watchdog_task is None


# =============================================================================
# SCENARIO 22: DIAGNOSTICS TELEMETRY AND QUARANTINE ZERO-LEAK VERIFICATION
# =============================================================================

@pytest.mark.anyio
async def test_scenario_22_diagnostics_telemetry_and_quarantine_zero_leak(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 22: Diagnostics accurately reflects active calls and verifies zero leaked quarantine records."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Before calls
    assert manager.active_call_count == 0
    assert len(manager._quarantined_users) == 0
    assert len(manager._quarantine_records) == 0
    assert manager.get_call_audio_diagnostics(MASTER_ID) is None

    # During Call 1
    session_1 = await _simulate_incoming_call(manager, MASTER_ID, call_id=2201)
    pcm_48k = b"\x00\x01" * 960
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    diag_1 = manager.get_call_audio_diagnostics(MASTER_ID)
    assert diag_1 is not None
    assert diag_1["tg_inbound_frames"] == 1
    assert diag_1["tg_inbound_bytes"] == len(pcm_48k)

    # After Call 1
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert len(manager._quarantined_users) == 0
    assert len(manager._quarantine_records) == 0
    assert manager.get_call_audio_diagnostics(MASTER_ID) is None

    # During Call 2
    session_2 = await _simulate_incoming_call(manager, MASTER_ID, call_id=2202)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    diag_2 = manager.get_call_audio_diagnostics(MASTER_ID)
    assert diag_2 is not None
    assert diag_2["tg_inbound_frames"] == 2
    assert diag_2["tg_inbound_bytes"] == len(pcm_48k) * 2

    # After Call 2
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert len(manager._quarantined_users) == 0
    assert len(manager._quarantine_records) == 0
    assert manager.get_call_audio_diagnostics(MASTER_ID) is None

    await manager.close()
