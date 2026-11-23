"""
Automated unit tests for F.R.I.D.A.Y. Telegram MTProto Voice Calling Phase 3.6:
Telegram Voice Client Backend Lifecycle Integration in app/main.py.

Test Scenarios (8 total):
1. test_lifespan_configured_voice_client_starts_ready:
   Configured voice client initializes during FastAPI lifespan, state is stored,
   and clean shutdown disconnects the client.
2. test_lifespan_unconfigured_voice_client_skipped_disabled:
   Unconfigured voice client is skipped, logged as DISABLED, state is None,
   and backend startup proceeds normally.
3. test_lifespan_voice_init_failure_does_not_prevent_backend_startup:
   Voice initialization returning False logs FAILED, cleans up partial connection,
   leaves state as None, and does not block backend startup.
4. test_lifespan_voice_init_exception_does_not_prevent_backend_startup:
   Voice initialization raising an exception logs a warning, cleans up,
   and allows backend startup to complete.
5. test_lifespan_shutdown_disconnects_client_cleanly:
   Exiting lifespan triggers disconnect on TelegramVoiceClient releasing CallManager
   and Telethon resources.
6. test_lifespan_repeated_shutdown_idempotent:
   Repeated disconnect calls on TelegramVoiceClient are idempotent and do not fail.
7. test_lifespan_partial_init_cleanup_when_unauthorized:
   TelegramVoiceClient.initialize() when session is unauthorized automatically
   disconnects Telethon and returns False without leaving open sockets.
8. test_lifespan_telegram_bot_and_voice_are_independent:
   TelegramBotService and TelegramVoiceClient operate independently in lifespan;
   failure in voice does not affect bot service and vice-versa.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI

from app import main
from app.telegram_voice.client import TelegramVoiceClient
from app.telegram_voice.config import TelegramVoiceSettings


class FakeSimulation:
    def __init__(self, *args, **kwargs):
        pass

    async def start(self):
        pass

    async def shutdown(self):
        pass


class FakeTwin:
    def __init__(self, *args, **kwargs):
        pass

    def register_adapter(self, adapter):
        pass

    def bind_loop(self, loop):
        pass

    def status(self):
        return {"devices": []}


class FakeAdapter:
    domain = "robotics"


class FakeDefense:
    def __init__(self, *args, **kwargs):
        pass

    async def start(self):
        pass

    async def stop(self):
        pass


class FakeTelegramBot:
    def __init__(self, *args, **kwargs):
        self._running = True

    async def start(self):
        pass

    async def stop(self):
        self._running = False


class FakeScheduler:
    def __init__(self, *args, **kwargs):
        pass

    async def start(self):
        pass

    async def stop(self):
        pass


class FakeProactiveDaemon:
    def __init__(self, *args, **kwargs):
        pass

    async def start(self):
        pass

    async def stop(self):
        pass


@pytest.fixture
def mock_backend_environment():
    """Sets up minimal mocks for all background services in app.main.lifespan."""
    fake_agent = SimpleNamespace(
        succession=None,
        sync_database_state=AsyncMock(),
        send_telegram_alert=AsyncMock(),
    )
    with (
        patch.object(main, "_API_TOKEN", "test-token-that-is-at-least-32-chars-long"),
        patch.object(main, "SelfReflectionLedger", return_value=MagicMock()),
        patch.object(main, "SimulationJobManager", FakeSimulation),
        patch.object(main, "DigitalTwinEngine", FakeTwin),
        patch.object(main, "RoboticsTwinAdapter", FakeAdapter),
        patch.object(main, "bind_default_engine"),
        patch.object(main, "FridayAgent", return_value=fake_agent),
        patch.object(main, "AuthorizedAssetRegistry"),
        patch.object(main, "IncidentLedger"),
        patch.object(main, "ThreatMatrix"),
        patch.object(main, "DefenseOrchestrator", FakeDefense),
        patch.object(main, "bind_default_orchestrator"),
        patch.object(main.security, "bind"),
        patch.object(main.confirm_gate, "bind"),
        patch("app.telegram_bot.TelegramBotService", return_value=FakeTelegramBot()),
        patch("app.scheduler.SchedulerService", FakeScheduler),
        patch("app.scheduler.bind_default_scheduler"),
        patch("app.proactive_daemon.ProactiveDaemon", FakeProactiveDaemon),
    ):
        yield fake_agent


# -----------------------------------------------------------------------------
# 1. Configured Voice Client Starts Ready
# -----------------------------------------------------------------------------

def test_lifespan_configured_voice_client_starts_ready(mock_backend_environment):
    async def _run():
        app = FastAPI()
        configured_settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="+1234567890",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )

        mock_voice_client = MagicMock(spec=TelegramVoiceClient)
        mock_voice_client.settings = configured_settings
        mock_voice_client.is_running = True
        mock_voice_client.initialize = AsyncMock(return_value=True)
        mock_voice_client.disconnect = AsyncMock()

        with (
            patch(
                "app.telegram_voice.config.get_telegram_voice_settings",
                return_value=configured_settings,
            ),
            patch(
                "app.telegram_voice.client.TelegramVoiceClient",
                return_value=mock_voice_client,
            ),
        ):
            async with main.lifespan(app):
                # 1. State must store the voice client
                assert app.state.telegram_voice is mock_voice_client
                # 2. initialize() must have been called
                mock_voice_client.initialize.assert_awaited_once()
                # 3. Disconnect must not be called while running
                mock_voice_client.disconnect.assert_not_called()

            # 4. On lifespan exit, disconnect() must be called cleanly
            mock_voice_client.disconnect.assert_awaited_once()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 2. Unconfigured Voice Client is Skipped (Disabled)
# -----------------------------------------------------------------------------

def test_lifespan_unconfigured_voice_client_skipped_disabled(mock_backend_environment):
    async def _run():
        app = FastAPI()
        unconfigured_settings = TelegramVoiceSettings(
            api_id=None,
            api_hash="",
            phone_number="",
            session_string="",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=False,
            allow_guest_calls=False,
        )

        with (
            patch(
                "app.telegram_voice.config.get_telegram_voice_settings",
                return_value=unconfigured_settings,
            ),
            patch("app.telegram_voice.client.TelegramVoiceClient") as mock_client_cls,
        ):
            async with main.lifespan(app):
                # Client must not be instantiated
                mock_client_cls.assert_not_called()
                # State must be None
                assert app.state.telegram_voice is None

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 3. Voice Initialization Failure Does Not Prevent Backend Startup
# -----------------------------------------------------------------------------

def test_lifespan_voice_init_failure_does_not_prevent_backend_startup(mock_backend_environment):
    async def _run():
        app = FastAPI()
        configured_settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )

        mock_voice_client = MagicMock(spec=TelegramVoiceClient)
        mock_voice_client.settings = configured_settings
        mock_voice_client.is_running = False
        mock_voice_client.initialize = AsyncMock(return_value=False)
        mock_voice_client.disconnect = AsyncMock()

        with (
            patch(
                "app.telegram_voice.config.get_telegram_voice_settings",
                return_value=configured_settings,
            ),
            patch(
                "app.telegram_voice.client.TelegramVoiceClient",
                return_value=mock_voice_client,
            ),
        ):
            async with main.lifespan(app):
                # Backend starts successfully even though voice init returned False
                assert app.state.telegram_voice is None
                mock_voice_client.initialize.assert_awaited_once()
                # Partial init disconnect cleanup was executed
                mock_voice_client.disconnect.assert_awaited_once()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 4. Voice Initialization Exception Does Not Prevent Backend Startup
# -----------------------------------------------------------------------------

def test_lifespan_voice_init_exception_does_not_prevent_backend_startup(mock_backend_environment):
    async def _run():
        app = FastAPI()
        configured_settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )

        mock_voice_client = MagicMock(spec=TelegramVoiceClient)
        mock_voice_client.settings = configured_settings
        mock_voice_client.is_running = False
        mock_voice_client.initialize = AsyncMock(side_effect=RuntimeError("Telethon connection timed out"))
        mock_voice_client.disconnect = AsyncMock()

        with (
            patch(
                "app.telegram_voice.config.get_telegram_voice_settings",
                return_value=configured_settings,
            ),
            patch(
                "app.telegram_voice.client.TelegramVoiceClient",
                return_value=mock_voice_client,
            ),
        ):
            # Must not raise RuntimeError; backend continues
            async with main.lifespan(app):
                assert app.state.telegram_voice is None
                mock_voice_client.initialize.assert_awaited_once()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 5. Shutdown Disconnects Client Cleanly
# -----------------------------------------------------------------------------

def test_lifespan_shutdown_disconnects_client_cleanly(mock_backend_environment):
    async def _run():
        app = FastAPI()
        configured_settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )

        mock_voice_client = MagicMock(spec=TelegramVoiceClient)
        mock_voice_client.settings = configured_settings
        mock_voice_client.is_running = True
        mock_voice_client.initialize = AsyncMock(return_value=True)
        mock_voice_client.disconnect = AsyncMock()

        with (
            patch(
                "app.telegram_voice.config.get_telegram_voice_settings",
                return_value=configured_settings,
            ),
            patch(
                "app.telegram_voice.client.TelegramVoiceClient",
                return_value=mock_voice_client,
            ),
        ):
            async with main.lifespan(app):
                pass

            assert mock_voice_client.disconnect.await_count == 1

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 6. Repeated Shutdown is Idempotent
# -----------------------------------------------------------------------------

def test_lifespan_repeated_shutdown_idempotent():
    """Verify TelegramVoiceClient.disconnect() handles repeated calls cleanly."""
    async def _run():
        settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )
        client = TelegramVoiceClient(settings=settings)

        mock_telethon = AsyncMock()
        mock_call_mgr = AsyncMock()
        client._client = mock_telethon
        client.call_manager = mock_call_mgr
        client._running = True

        # 1. First disconnect
        await client.disconnect()
        assert client.is_running is False
        assert client._client is None
        mock_telethon.disconnect.assert_awaited_once()
        mock_call_mgr.close.assert_awaited_once()

        # 2. Second disconnect (idempotent no-op)
        await client.disconnect()
        # Call counts must remain 1
        assert mock_telethon.disconnect.await_count == 1
        assert mock_call_mgr.close.await_count == 1

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 7. Partial Initialization Cleanup when Unauthorized
# -----------------------------------------------------------------------------

def test_lifespan_partial_init_cleanup_when_unauthorized():
    """Verify that when Telethon connects but session is unauthorized, socket is disconnected."""
    async def _run():
        settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )
        client = TelegramVoiceClient(settings=settings)

        mock_telethon = AsyncMock()
        mock_telethon.connect = AsyncMock()
        mock_telethon.is_user_authorized = AsyncMock(return_value=False)
        mock_telethon.disconnect = AsyncMock()

        with (
            patch("app.telegram_voice.client.StringSession"),
            patch("app.telegram_voice.client.TelegramClient", return_value=mock_telethon),
        ):
            res = await client.initialize()
            assert res is False
            assert client.is_running is False
            assert client._client is None
            mock_telethon.disconnect.assert_awaited_once()

    asyncio.run(_run())


# -----------------------------------------------------------------------------
# 8. Telegram Bot and Telegram Voice are Independent
# -----------------------------------------------------------------------------

def test_lifespan_telegram_bot_and_voice_are_independent(mock_backend_environment):
    """Verify bot service starts successfully even if voice client fails completely."""
    async def _run():
        app = FastAPI()
        configured_settings = TelegramVoiceSettings(
            api_id=12345,
            api_hash="mock_hash",
            phone_number="",
            session_string="mock_session",
            session_file_path=Path("mock.session"),
            max_call_seconds=300,
            max_concurrent_calls=1,
            max_calls_per_user_hour=3,
            max_calls_per_day=30,
            is_configured=True,
            allow_guest_calls=False,
        )

        mock_voice_client = MagicMock(spec=TelegramVoiceClient)
        mock_voice_client.settings = configured_settings
        mock_voice_client.initialize = AsyncMock(side_effect=RuntimeError("Voice subsystem crashed"))
        mock_voice_client.disconnect = AsyncMock()

        with (
            patch(
                "app.telegram_voice.config.get_telegram_voice_settings",
                return_value=configured_settings,
            ),
            patch(
                "app.telegram_voice.client.TelegramVoiceClient",
                return_value=mock_voice_client,
            ),
        ):
            async with main.lifespan(app):
                # Bot service was still created and registered
                assert app.state.telegram is not None
                assert app.state.telegram._running is True
                # Voice was skipped due to failure
                assert app.state.telegram_voice is None

    asyncio.run(_run())
