"""
tests/test_telegram_voice_watchdog.py — Tests for MTProto Connection Watchdog.

Covers:
- Idle disconnect detection and successful reconnection
- Repeated failure capping at max attempts with exponential backoff
- Active-call protection (never reconnect during an ongoing call)
- Quarantine / pinned-adapter preservation
- Idempotent watchdog start (preventing duplicate tasks)
- Clean shutdown and task cancellation
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from app.telegram_voice.client import TelegramVoiceClient
from app.telegram_voice.config import TelegramVoiceSettings


@pytest.fixture
def test_settings(tmp_path):
    return TelegramVoiceSettings(
        api_id=123456,
        api_hash="testhash123456",
        phone_number="+15551234567",
        session_string="1BVtsOHQ...",
        session_file_path=tmp_path / "voice.session",
        max_call_seconds=300,
        max_concurrent_calls=1,
        max_calls_per_user_hour=3,
        max_calls_per_day=30,
        is_configured=True,
        allow_guest_calls=False,
        watchdog_enabled=True,
        watchdog_interval_sec=0.05,
        watchdog_max_reconnect_attempts=3,
        watchdog_backoff_base_sec=0.01,
        watchdog_backoff_max_sec=0.05,
    )


@pytest.mark.anyio
async def test_watchdog_idempotent_start(test_settings):
    """Verify calling start_watchdog multiple times creates only one task."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True

    client.start_watchdog()
    task1 = client._watchdog_task
    assert task1 is not None

    # Call again
    client.start_watchdog()
    task2 = client._watchdog_task
    assert task1 is task2

    await client.stop_watchdog()
    assert client._watchdog_task is None
    assert client._watchdog_running is False


@pytest.mark.anyio
async def test_watchdog_detects_disconnect_and_reconnects(test_settings):
    """Verify watchdog detects disconnected client and restores connection."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.side_effect = [False, False, True, True, True]
    mock_raw_client.is_user_authorized = AsyncMock(return_value=True)
    mock_raw_client.connect = AsyncMock()
    mock_raw_client.disconnect = AsyncMock()
    client._client = mock_raw_client

    reconnect_event = asyncio.Event()

    async def patched_attempt_reconnect():
        res = await TelegramVoiceClient._attempt_reconnect(client)
        reconnect_event.set()
        return res

    with patch.object(client, "_attempt_reconnect", side_effect=patched_attempt_reconnect):
        client.start_watchdog()
        await asyncio.wait_for(reconnect_event.wait(), timeout=2.0)
        assert reconnect_event.is_set()

    await client.stop_watchdog()
    assert mock_raw_client.connect.await_count >= 1
    assert client._consecutive_reconnect_failures == 0


@pytest.mark.anyio
async def test_watchdog_active_call_protection(test_settings):
    """Verify watchdog NEVER disconnects or reconnects while an active call is ongoing."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True

    mock_mgr = MagicMock()
    mock_mgr.active_call_count.return_value = 1
    mock_mgr.is_adapter_unrecoverable = False
    client.call_manager = mock_mgr

    mock_raw_client = MagicMock()
    # Client is disconnected!
    mock_raw_client.is_connected.return_value = False
    mock_raw_client.connect = AsyncMock()
    mock_raw_client.disconnect = AsyncMock()
    client._client = mock_raw_client

    client.start_watchdog()
    # Sleep 3 interval cycles
    await asyncio.sleep(0.15)
    await client.stop_watchdog()

    # Reconnect MUST NOT have been called because a call was active!
    mock_raw_client.connect.assert_not_called()
    mock_raw_client.disconnect.assert_not_called()


@pytest.mark.anyio
async def test_watchdog_quarantine_protection(test_settings):
    """Verify watchdog skips reconnection if native media adapter is unrecoverable (quarantined)."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True

    mock_mgr = MagicMock()
    mock_mgr.active_call_count.return_value = 0
    mock_mgr.is_adapter_unrecoverable = True
    client.call_manager = mock_mgr

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.return_value = False
    mock_raw_client.connect = AsyncMock()
    client._client = mock_raw_client

    client.start_watchdog()
    await asyncio.sleep(0.15)
    await client.stop_watchdog()

    mock_raw_client.connect.assert_not_called()


@pytest.mark.anyio
async def test_watchdog_repeated_failure_capping_and_alert(test_settings):
    """Verify repeated connection failures are bounded by max_reconnect_attempts and trigger alert."""
    bot_notifier = AsyncMock()
    client = TelegramVoiceClient(settings=test_settings, bot_notifier=bot_notifier)
    client._running = True

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.return_value = False
    mock_raw_client.connect = AsyncMock(side_effect=OSError("Network unreachable"))
    mock_raw_client.disconnect = AsyncMock()
    mock_raw_client.is_user_authorized = AsyncMock(return_value=False)
    client._client = mock_raw_client

    client.start_watchdog()
    # Wait until max failures reached
    for _ in range(30):
        if client._consecutive_reconnect_failures >= test_settings.watchdog_max_reconnect_attempts:
            break
        await asyncio.sleep(0.05)

    await client.stop_watchdog()

    assert client._consecutive_reconnect_failures >= test_settings.watchdog_max_reconnect_attempts
    # Emergency alert should have been dispatched via bot_notifier
    assert bot_notifier.await_count >= 1
    alert_text = bot_notifier.call_args[0][0]
    assert "[EMERGENCY]" in alert_text
    assert "disconnected" in alert_text.lower()


@pytest.mark.anyio
async def test_watchdog_clean_disconnect_and_shutdown(test_settings):
    """Verify disconnect() cancels the watchdog and awaits cleanup cleanly."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.return_value = True
    mock_raw_client.is_user_authorized = AsyncMock(return_value=True)
    mock_raw_client.disconnect = AsyncMock()
    client._client = mock_raw_client

    client.start_watchdog()
    assert client.is_running is True
    assert client._watchdog_task is not None

    await client.disconnect()

    assert client._running is False
    assert client._disconnected is True
    assert client._watchdog_task is None
    mock_raw_client.disconnect.assert_awaited_once()


# ── Regression Tests: active_call_count Property & Interface Robustness ───────

class _PropertyCallManager:
    """Mock call manager exposing active_call_count as a real @property, exactly like CallManager."""
    def __init__(self, count: int = 0, quarantined: bool = False):
        self._count = count
        self._quarantined = quarantined

    @property
    def active_call_count(self) -> int:
        return self._count

    @property
    def is_adapter_unrecoverable(self) -> bool:
        return self._quarantined


@pytest.mark.anyio
@pytest.mark.parametrize("call_count", [0, 1, 3])
async def test_watchdog_active_call_count_property_no_typeerror(test_settings, call_count):
    """
    REGRESSION TEST:
    Verify watchdog correctly inspects active_call_count when it is an integer property
    (as implemented in CallManager) without raising 'TypeError: int object is not callable'.
    """
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True
    client.call_manager = _PropertyCallManager(count=call_count)

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.return_value = True
    mock_raw_client.is_user_authorized = AsyncMock(return_value=True)
    client._client = mock_raw_client

    # Verify accessor directly
    assert client._active_call_count() == call_count

    # Run watchdog loop for 2 cycles; must execute cleanly with zero TypeErrors
    client.start_watchdog()
    await asyncio.sleep(0.12)
    await client.stop_watchdog()


@pytest.mark.anyio
async def test_watchdog_missing_call_manager_safe(test_settings):
    """Verify watchdog handles client.call_manager = None safely without AttributeError or TypeError."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True
    client.call_manager = None

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.return_value = True
    mock_raw_client.is_user_authorized = AsyncMock(return_value=True)
    client._client = mock_raw_client

    assert client._active_call_count() == 0

    client.start_watchdog()
    await asyncio.sleep(0.12)
    await client.stop_watchdog()


@pytest.mark.anyio
async def test_watchdog_active_call_property_blocks_reconnect(test_settings):
    """Verify watchdog skips reconnect and does NOT call connect() when property active_call_count > 0."""
    client = TelegramVoiceClient(settings=test_settings)
    client._running = True
    # 2 active calls
    client.call_manager = _PropertyCallManager(count=2)

    mock_raw_client = MagicMock()
    mock_raw_client.is_connected.return_value = False
    mock_raw_client.connect = AsyncMock()
    mock_raw_client.disconnect = AsyncMock()
    client._client = mock_raw_client

    client.start_watchdog()
    await asyncio.sleep(0.15)
    await client.stop_watchdog()

    # Must never attempt reconnect when calls are active
    mock_raw_client.connect.assert_not_called()
    mock_raw_client.disconnect.assert_not_called()

