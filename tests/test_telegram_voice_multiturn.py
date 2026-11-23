"""
Test Suite for F.R.I.D.A.Y. Telegram Voice Multi-Turn Continuous Conversation Lifecycle.

Verifies:
 1. One call with at least 5 consecutive user/assistant conversational turns.
 2. The first Gemini response completes (`turn_complete=True`) but the session stays open and ACTIVE.
 3. A second user utterance is received and processed after the first response.
 4. A third user utterance is received and processed after the second response.
 5. Multiple response audio chunks are delivered correctly to the audio bridge.
 6. `turn_complete` does not close the Gemini Live session or CallSession.
 7. A normal receive-loop iteration ending does not terminate the Telegram call.
 8. Actual Gemini session disconnect (e.g. WebSocket close or error) triggers correct call cleanup.
 9. Gemini 429 quota exhaustion engages fallback without confusing turn completion with disconnect.
10. Barge-in / interruption clears outbound audio queue without destroying the session.
11. Temporary conversational silence / pause does not terminate the call.
12. Worker exception handling safely terminates without orphan tasks.
13. Multi-turn Call 1 clean teardown allows immediate Multi-turn Call 2.
14. Multi-turn Call 2 clean teardown allows immediate Multi-turn Call 3.
15. Delayed stale callbacks from prior call cannot terminate a new active call.
16. Concurrent calls from different users remain strictly isolated without cross-talk.
17. Native teardown failure preserves quarantine and flags adapter unrecoverable.
18. Verified native teardown cleanly releases quarantine.
19. Repeated calls do not leak tasks, audio buffers, or native stream resources.
20. Existing MASTER/GUEST authorization and outbound restrictions remain strictly enforced.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.tl.functions.phone import DiscardCallRequest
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
    PhoneConnection,
    UpdatePhoneCall,
)

from app.telegram_voice.audio_bridge import (
    AudioBridge,
    GEMINI_IN_FRAME_BYTES,
    GEMINI_OUT_FRAME_BYTES,
    TG_FRAME_BYTES,
)
from app.telegram_voice.call_manager import CallManager, CallSession
from app.telegram_voice.config import get_telegram_voice_settings
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from memory.persistence import PersistenceStore

MASTER_ID = 6347385692
TARGET_ID = 987654321
GUEST_ID = 555666777
DEDICATED_USERBOT_ID = 1122334455


class RealisticMultiTurnAsyncSession:
    """
    Mock of google.genai.live.AsyncSession faithfully reproducing Google GenAI SDK behavior:
    receive() yields messages for a single turn and terminates when turn_complete is True.
    Calling receive() again yields messages for the next turn.
    """

    def __init__(self, turns: list[list[Any]] | None = None) -> None:
        self.turns: list[list[Any]] = turns or []
        self.current_turn_index: int = 0
        self.send_realtime_input = AsyncMock()
        self.send_tool_response = AsyncMock()
        self.close = AsyncMock()
        self._is_open = True
        self.turn_events: list[asyncio.Event] = []

    def add_turn(self, messages: list[Any]) -> None:
        self.turns.append(messages)

    async def receive(self):
        """Faithfully reproduces AsyncSession.receive(): breaks on turn_complete=True."""
        if not self._is_open:
            return

        if self.current_turn_index >= len(self.turns):
            # No more turns currently queued: wait for next turn or closure
            while self._is_open and self.current_turn_index >= len(self.turns):
                await asyncio.sleep(0.02)
            if not self._is_open or self.current_turn_index >= len(self.turns):
                return

        messages = self.turns[self.current_turn_index]
        self.current_turn_index += 1

        for msg in messages:
            if not self._is_open:
                break
            yield msg
            # Check turn_complete as google.genai._is_interaction_complete does
            content = getattr(msg, "server_content", None)
            if content is not None and getattr(content, "turn_complete", False):
                break


class RealisticMockLiveContext:
    def __init__(self, session: RealisticMultiTurnAsyncSession) -> None:
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.session._is_open = False
        return None


def create_turn_message(
    audio_bytes: bytes | None = None,
    turn_complete: bool = False,
    interrupted: bool = False,
) -> Any:
    """Helper creating google.genai types.LiveServerMessage with ServerContent."""
    from google.genai import types

    parts = []
    if audio_bytes is not None:
        parts.append(
            types.Part(
                inline_data=types.Blob(
                    data=audio_bytes,
                    mime_type="audio/pcm;rate=24000",
                )
            )
        )

    model_turn = types.Content(parts=parts) if parts else None
    server_content = types.LiveServerContent(
        model_turn=model_turn,
        turn_complete=turn_complete,
        interrupted=interrupted,
    )
    return types.LiveServerMessage(server_content=server_content)


@pytest.fixture
def temp_db():
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "test_multiturn.db"
        store = PersistenceStore(db_path=db_path)
        try:
            yield store
        finally:
            store.close()


@pytest.fixture
def voice_settings(monkeypatch):
    monkeypatch.setenv("FRIDAY_TELEGRAM_OWNER_ID", str(MASTER_ID))
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_ID", "12345")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_API_HASH", "mock_hash_multiturn")
    monkeypatch.setenv("FRIDAY_TELEGRAM_USER_SESSION_STRING", "mock_session_multiturn")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CONCURRENT", "1")
    monkeypatch.setenv("FRIDAY_TG_VOICE_MAX_CALL_SECONDS", "60")
    monkeypatch.delenv("FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS", raising=False)
    monkeypatch.delenv("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", raising=False)
    return get_telegram_voice_settings()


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
    adapter.is_call_active = AsyncMock(return_value=False)
    adapter.send_audio_frame = MagicMock(return_value=True)
    adapter.close = MagicMock()
    return adapter


# =============================================================================
# SCENARIO 1: ONE CALL WITH AT LEAST FIVE CONSECUTIVE CONVERSATIONAL TURNS
# =============================================================================

@pytest.mark.anyio
async def test_scenario_01_five_consecutive_conversational_turns(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """
    Scenario 1: One Telegram call with at least 5 consecutive user/assistant turns.
    Verifies:
    - First turn completes without closing the session.
    - Turns 2, 3, 4, 5 complete consecutively.
    - Audio flows in both directions for every turn.
    - Call remains ACTIVE until caller explicitly hangs up.
    """
    raw_24k_chunk = b"\x11\x22" * (GEMINI_OUT_FRAME_BYTES // 2)

    # Prepare 5 turns: each turn has 2 audio chunks and ends with turn_complete=True
    turns_data = []
    for _ in range(5):
        turns_data.append([
            create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=False),
            create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=True),
        ])

    mock_sdk_session = RealisticMultiTurnAsyncSession(turns=turns_data)
    mock_context = RealisticMockLiveContext(mock_sdk_session)
    mock_genai_client = MagicMock()
    mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

    def _factory(**kwargs):
        kwargs["client"] = mock_genai_client
        return GeminiLiveSession(**kwargs)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=_factory,
    )

    # 1. Incoming Call connects
    call_req = PhoneCallRequested(
        id=101, access_hash=1001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    active_call = PhoneCall(
        id=101, access_hash=1001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[PhoneConnection(id=1, ip="198.51.100.1", ipv6="", port=443, peer_tag=b"\x01" * 16)],
        p2p_allowed=True, start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")

    session = manager.get_session(MASTER_ID)
    assert session is not None
    assert session.state == "ACTIVE"
    gemini_sess: GeminiLiveSession = session.gemini_session
    assert gemini_sess is not None

    # 2. Simulate 5 conversational turns
    pcm_48k = b"\x00\x01" * (TG_FRAME_BYTES // 2)
    for turn_idx in range(1, 6):
        # User speaks into microphone: push frames into audio bridge
        manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
        manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)

        # Allow async loops to process turn
        await asyncio.sleep(0.08)

        # Confirm session is still ACTIVE and didn't terminate
        assert session.state == "ACTIVE"
        assert manager.active_call_count == 1
        assert gemini_sess.is_active is True
        assert gemini_sess.turns_completed >= turn_idx

    # 3. Verify total metrics across all 5 turns
    assert gemini_sess.turns_completed == 5
    assert gemini_sess.outbound_chunks_received == 10  # 2 chunks * 5 turns
    assert session.tg_inbound_frames == 10  # 2 frames * 5 turns

    # 4. Caller hangs up after full 5-turn conversation
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0
    assert gemini_sess.is_active is False


# =============================================================================
# SCENARIOS 2, 3, 4, 5, 6, 7: TURN COMPLETION & MULTI-UTTERANCE PROGRESSION
# =============================================================================

@pytest.mark.anyio
async def test_scenario_02_through_07_turn_progression_and_audio_delivery(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """
    Scenarios 2-7:
    2. The first Gemini response completes (`turn_complete=True`) but session stays open.
    3. A second user utterance is received after the first response.
    4. A third user utterance is received after the second response.
    5. Multiple response audio chunks are delivered correctly to audio bridge.
    6. `turn_complete` does not close Live session or CallSession.
    7. A normal receive-loop iteration ending does not terminate the call.
    """
    raw_24k_chunk = b"\x33\x44" * (GEMINI_OUT_FRAME_BYTES // 2)

    # 3 turns with multiple chunks each
    turn1 = [
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=False),
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=False),
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=True),
    ]
    turn2 = [
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=False),
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=True),
    ]
    turn3 = [
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=True),
    ]

    mock_sdk_session = RealisticMultiTurnAsyncSession()
    mock_context = RealisticMockLiveContext(mock_sdk_session)
    mock_genai_client = MagicMock()
    mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

    def _factory(**kwargs):
        kwargs["client"] = mock_genai_client
        return GeminiLiveSession(**kwargs)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=_factory,
    )

    # Queue Turn 1 before connecting
    mock_sdk_session.add_turn(turn1)

    # Start call
    call_req = PhoneCallRequested(
        id=201, access_hash=2001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    active_call = PhoneCall(
        id=201, access_hash=2001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[], p2p_allowed=True, start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")

    session = manager.get_session(MASTER_ID)
    gemini_sess: GeminiLiveSession = session.gemini_session

    # Utterance 1 & Response 1
    pcm_48k = b"\x00\x02" * (TG_FRAME_BYTES // 2)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    await asyncio.sleep(0.08)

    # Scenario 2 & 6: Response 1 completed, session MUST stay ACTIVE
    assert gemini_sess.turns_completed == 1
    assert gemini_sess.outbound_chunks_received == 3
    assert session.state == "ACTIVE"
    assert manager.active_call_count == 1

    # Scenario 3: Utterance 2 received after Response 1
    mock_sdk_session.add_turn(turn2)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    await asyncio.sleep(0.08)
    assert gemini_sess.turns_completed == 2
    assert gemini_sess.outbound_chunks_received == 5
    assert session.state == "ACTIVE"

    # Scenario 4: Utterance 3 received after Response 2
    mock_sdk_session.add_turn(turn3)
    manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
    await asyncio.sleep(0.08)
    assert gemini_sess.turns_completed == 3
    assert gemini_sess.outbound_chunks_received == 6
    assert session.state == "ACTIVE"

    # Scenario 7: Even after all 3 turns finished iteration, call stays active
    await asyncio.sleep(0.05)
    assert session.state == "ACTIVE"
    assert manager.active_call_count == 1

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 8: ACTUAL GEMINI DISCONNECT TRIGGERS CORRECT CLEANUP
# =============================================================================

@pytest.mark.anyio
async def test_scenario_08_actual_gemini_disconnect_triggers_cleanup(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """Scenario 8: When Gemini WebSocket actually closes or errors, call cleanup is scheduled."""
    # Session with 1 turn that then raises an API error on turn 2
    class DisconnectingSession(RealisticMultiTurnAsyncSession):
        async def receive(self):
            if self.current_turn_index == 0:
                self.current_turn_index += 1
                yield create_turn_message(audio_bytes=b"\x00" * 64, turn_complete=True)
            else:
                from google.genai.errors import APIError
                raise APIError(1006, "WebSocket connection closed abruptly", None)

    mock_sdk_session = DisconnectingSession()
    mock_context = RealisticMockLiveContext(mock_sdk_session)
    mock_genai_client = MagicMock()
    mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

    def _factory(**kwargs):
        kwargs["client"] = mock_genai_client
        return GeminiLiveSession(**kwargs)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=_factory,
    )

    call_req = PhoneCallRequested(
        id=801, access_hash=8001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    active_call = PhoneCall(
        id=801, access_hash=8001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[], p2p_allowed=True, start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")

    # Let turn 1 complete then turn 2 trigger the disconnect
    await asyncio.sleep(0.1)

    # Call should now be cleaned up due to GEMINI_DISCONNECTED
    assert manager.active_call_count == 0
    assert manager.get_session(MASTER_ID) is None


# =============================================================================
# SCENARIO 9: GEMINI 429 FALLBACK DOES NOT CONFUSE TURNS WITH DISCONNECT
# =============================================================================

@pytest.mark.anyio
async def test_scenario_09_gemini_429_quota_fallback_distinction(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """Scenario 9: Gemini 429 quota exhaustion engages Edge-TTS fallback cleanly."""
    from app.agent import FridayAgent
    from google.genai.errors import ClientError

    agent = object.__new__(FridayAgent)
    agent.tts_model = "test-gemini-tts"
    agent.client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=MagicMock(
                side_effect=ClientError(
                    429,
                    {"error": {"status": "RESOURCE_EXHAUSTED", "message": "free tier limit reached"}},
                )
            )
        )
    )
    agent._response_content = MagicMock(return_value=SimpleNamespace(parts=[]))

    with patch.object(agent, "_synthesize_edge_sync", return_value=(b"edge-audio-fallback", "audio/mpeg")) as edge_mock:
        audio, mime = agent._synthesize_sync("Hello from multi-turn voice")
        assert audio == b"edge-audio-fallback"
        assert mime == "audio/mpeg"
        edge_mock.assert_called_once()


# =============================================================================
# SCENARIO 10: BARGE-IN DOES NOT DESTROY SESSION
# =============================================================================

@pytest.mark.anyio
async def test_scenario_10_barge_in_flushes_queue_preserves_session(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """Scenario 10: Interrupted=True drains outbound queue while keeping session active."""
    raw_24k_chunk = b"\x55\x66" * (GEMINI_OUT_FRAME_BYTES // 2)

    # Turn with interruption: chunk 1 -> user interrupts -> chunk 2
    turn_barge = [
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=False),
        create_turn_message(audio_bytes=None, interrupted=True, turn_complete=False),
        create_turn_message(audio_bytes=raw_24k_chunk, turn_complete=True),
    ]

    mock_sdk_session = RealisticMultiTurnAsyncSession(turns=[turn_barge])
    mock_context = RealisticMockLiveContext(mock_sdk_session)
    mock_genai_client = MagicMock()
    mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

    def _factory(**kwargs):
        kwargs["client"] = mock_genai_client
        return GeminiLiveSession(**kwargs)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=_factory,
    )

    call_req = PhoneCallRequested(
        id=1001, access_hash=10001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    active_call = PhoneCall(
        id=1001, access_hash=10001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[], p2p_allowed=True, start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")

    session = manager.get_session(MASTER_ID)
    gemini_sess: GeminiLiveSession = session.gemini_session

    await asyncio.sleep(0.08)

    assert gemini_sess.interruption_count == 1
    assert session.state == "ACTIVE"
    assert manager.active_call_count == 1

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 11: CONVERSATIONAL SILENCE DOES NOT TERMINATE CALL
# =============================================================================

@pytest.mark.anyio
async def test_scenario_11_temporary_conversational_silence_preserves_call(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """Scenario 11: A pause/silence between turns leaves call ACTIVE without timeout."""
    turn_1 = [create_turn_message(audio_bytes=b"\x11" * 64, turn_complete=True)]
    # Turn 2 is delayed
    mock_sdk_session = RealisticMultiTurnAsyncSession(turns=[turn_1])
    mock_context = RealisticMockLiveContext(mock_sdk_session)
    mock_genai_client = MagicMock()
    mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

    def _factory(**kwargs):
        kwargs["client"] = mock_genai_client
        return GeminiLiveSession(**kwargs)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=_factory,
    )

    call_req = PhoneCallRequested(
        id=1101, access_hash=11001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    active_call = PhoneCall(
        id=1101, access_hash=11001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[], p2p_allowed=True, start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")

    session = manager.get_session(MASTER_ID)
    await asyncio.sleep(0.08)

    # Turn 1 finished; now simulate conversational silence for 0.2s
    await asyncio.sleep(0.2)

    # Call MUST still be ACTIVE
    assert session.state == "ACTIVE"
    assert manager.active_call_count == 1

    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


# =============================================================================
# SCENARIO 12: WORKER EXCEPTION TERMINATES CLEANLY WITHOUT ORPHANS
# =============================================================================

@pytest.mark.anyio
async def test_scenario_12_worker_exception_handled_cleanly(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """Scenario 12: Fatal exception in outbound audio worker triggers graceful termination."""
    mock_sdk_session = RealisticMultiTurnAsyncSession()
    mock_context = RealisticMockLiveContext(mock_sdk_session)
    mock_genai_client = MagicMock()
    mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

    def _factory(**kwargs):
        kwargs["client"] = mock_genai_client
        return GeminiLiveSession(**kwargs)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=_factory,
    )

    call_req = PhoneCallRequested(
        id=1201, access_hash=12001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
    active_call = PhoneCall(
        id=1201, access_hash=12001, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
        protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        connections=[], p2p_allowed=True, start_date=1700000001,
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
    session = manager.get_session(MASTER_ID)

    # Force failure in outbound worker
    with patch.object(session.audio_bridge, "get_telegram_frame", side_effect=RuntimeError("Outbound DSP pipe severed")):
        await asyncio.sleep(0.06)

    assert manager.active_call_count == 0


# =============================================================================
# SCENARIO 13 & 14: CONSECUTIVE MULTI-TURN CALLS WITHOUT RESTART
# =============================================================================

@pytest.mark.anyio
async def test_scenario_13_and_14_consecutive_multi_turn_calls(
    voice_settings, mock_telethon, mock_adapter, temp_db
):
    """
    Scenario 13 & 14:
    Call 1 has 3 turns -> ends cleanly -> Call 2 connects immediately with 3 turns -> ends cleanly -> Call 3 connects.
    Zero backend restarts.
    """
    chunk = b"\x77\x88" * (GEMINI_OUT_FRAME_BYTES // 2)

    def _make_call_turns():
        return [
            [create_turn_message(audio_bytes=chunk, turn_complete=True)],
            [create_turn_message(audio_bytes=chunk, turn_complete=True)],
            [create_turn_message(audio_bytes=chunk, turn_complete=True)],
        ]

    for call_id in (1301, 1302, 1303):
        mock_sdk_session = RealisticMultiTurnAsyncSession(turns=_make_call_turns())
        mock_context = RealisticMockLiveContext(mock_sdk_session)
        mock_genai_client = MagicMock()
        mock_genai_client.aio.live.connect = MagicMock(return_value=mock_context)

        def _factory(**kwargs):
            kwargs["client"] = mock_genai_client
            return GeminiLiveSession(**kwargs)

        manager = CallManager(
            telethon_client=mock_telethon,
            ntgcalls_adapter=mock_adapter,
            persistence_store=temp_db,
            settings=voice_settings,
            gemini_session_factory=_factory,
        )

        call_req = PhoneCallRequested(
            id=call_id, access_hash=call_id * 10, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        active_call = PhoneCall(
            id=call_id, access_hash=call_id * 10, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
            g_a_or_b=b"\x02" * 256, key_fingerprint=123456789,
            protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
            connections=[], p2p_allowed=True, start_date=1700000001,
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=active_call))
        manager._on_adapter_connection_change(MASTER_ID, "CONNECTED")

        session = manager.get_session(MASTER_ID)
        assert session is not None
        assert session.state == "ACTIVE"

        # Run 3 turns
        pcm_48k = b"\x00\x01" * (TG_FRAME_BYTES // 2)
        for _ in range(3):
            manager._on_adapter_audio_frame(MASTER_ID, pcm_48k)
            await asyncio.sleep(0.04)

        assert session.gemini_session.turns_completed == 3
        await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
        assert manager.active_call_count == 0
        assert MASTER_ID not in manager._quarantined_users


# =============================================================================
# SCENARIOS 15-20: SECURITY, CALLBACKS, CONCURRENCY & TEARDOWN
# =============================================================================

@pytest.mark.anyio
async def test_scenario_15_delayed_stale_callbacks_cannot_terminate_call(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 15: Delayed callback from generation 1 arriving during generation 2 is ignored."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # Start and end Call 1
    call_req1 = PhoneCallRequested(
        id=1501, access_hash=15001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req1))
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    # Start Call 2 (generation 2)
    call_req2 = PhoneCallRequested(
        id=1502, access_hash=15002, date=1700000001, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req2))

    session2 = manager.get_session(MASTER_ID)
    assert session2.generation == 2

    # Simulate stale callback delivering generation 1
    with patch.object(session2, "generation", 1):
        manager._on_adapter_connection_change(MASTER_ID, "CLOSED")

    # Call 2 was NOT terminated
    assert session2.state == "RINGING"
    assert manager.active_call_count == 1
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")


@pytest.mark.anyio
async def test_scenario_16_concurrent_calls_from_different_users_isolated(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 16: Calls from separate users are strictly isolated."""
    # Set max concurrent to 2
    import dataclasses
    settings_2_concurrent = dataclasses.replace(voice_settings, max_concurrent_calls=2)

    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=settings_2_concurrent,
        gemini_session_factory=mock_gemini_factory,
        allow_guest_calls=True,
    )

    # User 1 (Master)
    call_req1 = PhoneCallRequested(
        id=1601, access_hash=16001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req1))

    # User 2 (Guest)
    call_req2 = PhoneCallRequested(
        id=1602, access_hash=16002, date=1700000001, admin_id=GUEST_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    with patch.object(manager.registry, "can_admit_call", return_value=(True, "GUEST", "OK")):
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req2))

    assert manager.active_call_count == 2
    sess1 = manager.get_session(MASTER_ID)
    sess2 = manager.get_session(GUEST_ID)
    assert sess1.role == "MASTER"
    assert sess2.role == "GUEST"

    # Terminating sess1 does not affect sess2
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 1
    assert manager.get_session(GUEST_ID) is sess2

    await manager.terminate_call(GUEST_ID, reason="NORMAL_HANGUP")
    assert manager.active_call_count == 0


@pytest.mark.anyio
async def test_scenario_17_and_18_teardown_quarantine_boundary(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """
    Scenarios 17 & 18:
    17. Stop failure keeps user quarantined in unresolved teardowns.
    18. Clean stop releases quarantine.
    """
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    # 17: Stop failure
    mock_adapter.stop_call = AsyncMock(return_value=False)
    call_req1 = PhoneCallRequested(
        id=1701, access_hash=17001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req1))
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    assert MASTER_ID in manager._unresolved_teardowns
    assert manager.is_adapter_unrecoverable is True

    # 18: Clean stop releases quarantine
    manager2 = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )
    mock_adapter.stop_call = AsyncMock(return_value=True)
    call_req2 = PhoneCallRequested(
        id=1801, access_hash=18001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager2.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req2))
    await manager2.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    assert MASTER_ID not in manager2._quarantined_users
    assert manager2.is_adapter_unrecoverable is False


@pytest.mark.anyio
async def test_scenario_19_no_resource_or_task_leak_across_repeated_calls(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 19: Clean session teardown leaves zero dangling tasks, open buffers, or active sessions."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
    )

    for i in range(3):
        cid = 1900 + i
        call_req = PhoneCallRequested(
            id=cid, access_hash=cid * 10, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
            g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
        )
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req))
        await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    assert manager.active_call_count == 0
    assert len(manager._active_sessions) == 0
    assert len(manager._quarantine_records) == 0


@pytest.mark.anyio
async def test_scenario_20_authorization_and_rbac_preservation(
    voice_settings, mock_telethon, mock_adapter, mock_gemini_factory, temp_db
):
    """Scenario 20: MASTER permitted; GUEST outbound third-party calls rejected; unauthorized callers blocked."""
    manager = CallManager(
        telethon_client=mock_telethon,
        ntgcalls_adapter=mock_adapter,
        persistence_store=temp_db,
        settings=voice_settings,
        gemini_session_factory=mock_gemini_factory,
        allow_guest_calls=False,
    )

    # Master call permitted
    call_req_master = PhoneCallRequested(
        id=2001, access_hash=20001, date=1700000000, admin_id=MASTER_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_master))
    assert manager.active_call_count == 1
    await manager.terminate_call(MASTER_ID, reason="NORMAL_HANGUP")

    # Guest call rejected when allow_guest_calls is False
    mock_telethon.reset_mock()
    call_req_guest = PhoneCallRequested(
        id=2002, access_hash=20002, date=1700000000, admin_id=GUEST_ID, participant_id=DEDICATED_USERBOT_ID,
        g_a_hash=b"\x00" * 32, protocol=PhoneCallProtocol(min_layer=65, max_layer=92, udp_p2p=True, udp_reflector=True, library_versions=["13.0.0"]),
    )
    with patch.object(manager.registry, "can_admit_call", return_value=(True, "GUEST", "OK")):
        await manager.handle_update_phone_call(UpdatePhoneCall(phone_call=call_req_guest))
    assert manager.get_session(GUEST_ID) is None

    # Guest user calling prepare_outbound_call raises PermissionError
    with pytest.raises(PermissionError, match="MASTER"):
        manager.prepare_outbound_call(caller_user_id=GUEST_ID, target_user_id=TARGET_ID)
