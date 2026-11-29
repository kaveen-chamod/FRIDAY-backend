"""
Telethon MTProto client manager for F.R.I.D.A.Y. Telegram User Account voice calling.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.tl.functions.contacts import GetContactsRequest
from telethon.tl.types import UpdatePhoneCall, UpdatePhoneCallSignalingData

from app.telegram_voice.call_manager import CallManager
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings

_LOG = logging.getLogger("friday.telegram_voice.client")


class TelegramVoiceClient:
    def __init__(
        self,
        settings: TelegramVoiceSettings | None = None,
        call_manager: CallManager | None = None,
        agent: Any | None = None,
        bot_notifier: Callable[[str], Any] | None = None,
    ) -> None:
        self.settings = settings or get_telegram_voice_settings()
        self.agent = agent
        self.bot_notifier = bot_notifier
        self._client: TelegramClient | None = None
        self._running = False
        self._lock = asyncio.Lock()
        self._on_call_handlers: list[Callable[[Any], Any]] = []
        self.call_manager = call_manager
        self._disconnected = False
        self._watchdog_task: asyncio.Task[None] | None = None
        self._watchdog_running = False
        self._watchdog_lock = asyncio.Lock()
        self._consecutive_reconnect_failures = 0

    @property
    def is_running(self) -> bool:
        return self._running and self._client is not None and self._client.is_connected()

    @property
    def raw_client(self) -> TelegramClient | None:
        return self._client

    def register_call_handler(self, handler: Callable[[Any], Any]) -> None:
        """Register a callback for incoming MTProto phone call events."""
        self._on_call_handlers.append(handler)

    async def initialize(self) -> bool:
        """
        Initialize the MTProto client with StringSession or local file session.
        Enforces strict file permissions (0600) on local session files.
        """
        if not self.settings.is_configured:
            _LOG.info("Telegram voice user account is not configured. MTProto calling disabled.")
            return False

        if not self.settings.api_id or not self.settings.api_hash:
            _LOG.warning("Missing FRIDAY_TELEGRAM_USER_API_ID or FRIDAY_TELEGRAM_USER_API_HASH.")
            return False

        async with self._lock:
            if self._client is not None:
                return True

            try:
                # 1. Preferred: In-Memory StringSession (Cloud/Container Safe)
                if self.settings.session_string:
                    session = StringSession(self.settings.session_string)
                    _LOG.info("Initializing TelegramVoiceClient using in-memory StringSession.")
                else:
                    # 2. Local File Session with 0600 permissions
                    session_path = self.settings.session_file_path
                    session_path.parent.mkdir(parents=True, exist_ok=True)
                    session = str(session_path.with_suffix(""))
                    _LOG.info("Initializing TelegramVoiceClient using local session: %s", session_path.name)

                self._client = TelegramClient(
                    session,
                    api_id=self.settings.api_id,
                    api_hash=self.settings.api_hash,
                )

                # Connect to Telegram MTProto gateway
                await self._client.connect()

                # Secure session file permissions if created on disk
                if not self.settings.session_string and self.settings.session_file_path.exists():
                    try:
                        os.chmod(self.settings.session_file_path, 0o600)
                    except OSError:
                        pass

                self._disconnected = False
                is_authorized = await self._client.is_user_authorized()
                if not is_authorized:
                    _LOG.warning(
                        "Telegram Voice Userbot connected but session is NOT authorized. "
                        "Authorize via setup script or provide FRIDAY_TELEGRAM_USER_SESSION_STRING."
                    )
                    try:
                        await self._client.disconnect()
                    except Exception:
                        pass
                    self._client = None
                    return False

                me = await self._client.get_me()
                user_id = getattr(me, "id", None)
                first_name = getattr(me, "first_name", "")
                _LOG.info(
                    "Telegram Voice Userbot successfully authenticated: %s (id=%s).",
                    first_name,
                    user_id,
                )
                self._running = True

                # Populate in-memory StringSession entity cache (dialogs + contacts)
                # so outbound calls after restart immediately find peer access_hashes.
                try:
                    await self._client.get_dialogs(limit=100)
                except Exception as warm_exc:
                    _LOG.debug("Initial get_dialogs entity warmup skipped: %s", warm_exc)
                try:
                    await self._client(GetContactsRequest(hash=0))
                except Exception as contacts_exc:
                    _LOG.debug("Initial GetContacts entity warmup skipped: %s", contacts_exc)

                # Wire CallManager if not provided, or attach raw_client
                if self.call_manager is None:
                    notifier = self.bot_notifier
                    if notifier is None and self.agent is not None and hasattr(self.agent, "send_telegram_alert"):
                        notifier = self.agent.send_telegram_alert
                    self.call_manager = CallManager(
                        telethon_client=self._client,
                        settings=self.settings,
                        agent=self.agent,
                        bot_notifier=notifier,
                    )
                elif self.call_manager.telethon_client is None:
                    self.call_manager.telethon_client = self._client

                await self.call_manager.initialize()

                # Register raw event handler for phone calls and signaling data
                self._client.add_event_handler(
                    self._handle_raw_update,
                    events.Raw(types=(UpdatePhoneCall, UpdatePhoneCallSignalingData)),
                )
                # Listen for private incoming Telegram DMs so contacted third-party replies reach MASTER
                self._client.add_event_handler(
                    self._handle_incoming_dm,
                    events.NewMessage(incoming=True),
                )

                # Start connection watchdog monitor
                self.start_watchdog()

                return True

            except Exception as exc:
                _LOG.error("Failed to initialize TelegramVoiceClient: %s", exc, exc_info=True)
                if self._client:
                    try:
                        await self._client.disconnect()
                    except Exception:
                        pass
                    self._client = None
                return False

    async def _handle_raw_update(self, update: Any) -> None:
        """Internal dispatcher for raw Telethon phone call and signaling updates."""
        if isinstance(update, UpdatePhoneCall):
            for h in list(self._on_call_handlers):
                try:
                    res = h(update)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as exc:
                    _LOG.error("Error in on_call_handler: %s", exc)
            if self.call_manager:
                try:
                    await self.call_manager.handle_update_phone_call(update)
                except Exception as exc:
                    _LOG.error("Error dispatching UpdatePhoneCall to CallManager: %s", exc)
        elif isinstance(update, UpdatePhoneCallSignalingData):
            if self.call_manager:
                try:
                    await self.call_manager.handle_signaling_data(update)
                except Exception as exc:
                    _LOG.error("Error dispatching UpdatePhoneCallSignalingData to CallManager: %s", exc)

    async def _handle_incoming_dm(self, event: Any) -> None:
        """Forward private Telegram DM replies from contacted third parties to CallManager."""
        if not self.call_manager or not getattr(event, "is_private", False):
            return
        try:
            sender_id = getattr(event, "sender_id", None)
            if not isinstance(sender_id, int) or sender_id <= 0:
                return
            text = (
                getattr(event, "raw_text", None)
                or getattr(getattr(event, "message", None), "message", "")
                or ""
            )
            if not str(text).strip():
                return
            sender_name = ""
            if hasattr(event, "get_sender"):
                try:
                    sender = await event.get_sender()
                    if sender is not None:
                        first = str(getattr(sender, "first_name", "") or "").strip()
                        last = str(getattr(sender, "last_name", "") or "").strip()
                        uname = str(getattr(sender, "username", "") or "").strip()
                        sender_name = " ".join(p for p in (first, last) if p) or (f"@{uname}" if uname else "")
                except Exception:
                    sender_name = ""
            await self.call_manager.handle_incoming_dm_reply(sender_id, sender_name, str(text))
        except Exception as exc:
            _LOG.debug("Error handling incoming Userbot DM: %s", exc)

    def prepare_outbound_call(
        self,
        caller_user_id: int,
        target_user_id: int,
        purpose: str = "",
    ) -> dict[str, Any]:
        """Validate and prepare a MASTER outbound call via CallManager."""
        if not self.call_manager:
            raise RuntimeError("CallManager is not initialized.")
        return self.call_manager.prepare_outbound_call(caller_user_id, target_user_id, purpose)

    async def initiate_confirmed_outbound_call(
        self,
        target_user_id: int,
        req_id: str,
        purpose: str = "",
    ) -> Any:
        """Initiate confirmed outbound call via CallManager."""
        if not self.call_manager:
            raise RuntimeError("CallManager is not initialized.")
        return await self.call_manager.initiate_confirmed_outbound_call(target_user_id, req_id, purpose)

    def prepare_outbound_message(
        self,
        caller_user_id: int,
        target_user_id: int,
        message_text: str,
    ) -> dict[str, Any]:
        """Validate and prepare a MASTER outbound message via CallManager."""
        if not self.call_manager:
            raise RuntimeError("CallManager is not initialized.")
        return self.call_manager.prepare_outbound_message(caller_user_id, target_user_id, message_text)

    async def send_confirmed_message(
        self,
        target_user_id: int,
        req_id: str,
    ) -> dict[str, Any]:
        """Send confirmed outbound message via CallManager."""
        if not self.call_manager:
            raise RuntimeError("CallManager is not initialized.")
        return await self.call_manager.send_confirmed_message(target_user_id, req_id)

    # ── MTPROTO CONNECTION WATCHDOG ──────────────────────────────────────────
    def start_watchdog(self) -> None:
        """Start the MTProto connection watchdog task if enabled."""
        if not self.settings.watchdog_enabled:
            _LOG.info("Telegram Voice watchdog is disabled by configuration.")
            return
        if self._watchdog_running or (self._watchdog_task is not None and not self._watchdog_task.done()):
            return
        self._watchdog_running = True
        self._watchdog_task = asyncio.create_task(
            self._run_watchdog(), name="friday_voice_mtproto_watchdog"
        )
        _LOG.info(
            "Telegram Voice MTProto watchdog started (interval=%.1fs, max_attempts=%d).",
            self.settings.watchdog_interval_sec,
            self.settings.watchdog_max_reconnect_attempts,
        )

    async def stop_watchdog(self) -> None:
        """Cancel and await the MTProto watchdog task cleanly."""
        self._watchdog_running = False
        task = self._watchdog_task
        self._watchdog_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _LOG.debug("Error while stopping voice watchdog: %s", exc)
        _LOG.info("Telegram Voice MTProto watchdog stopped.")

    def _active_call_count(self) -> int:
        """Safe accessor for call manager active call count supporting both property and callable."""
        if self.call_manager is None:
            return 0
        cnt = getattr(self.call_manager, "active_call_count", 0)
        if callable(cnt):
            try:
                return int(cnt())
            except Exception:
                return 0
        try:
            return int(cnt)
        except (TypeError, ValueError):
            return 0

    async def _run_watchdog(self) -> None:
        """Heartbeat monitor detecting MTProto disconnects and executing bounded reconnection."""
        while self._watchdog_running and self._running and not self._disconnected:
            try:
                await asyncio.sleep(self.settings.watchdog_interval_sec)
                if not self._watchdog_running or not self._running or self._disconnected:
                    break

                # 1. Active Call Protection: NEVER disconnect or reconnect during an active call!
                active_calls = self._active_call_count()
                if active_calls > 0:
                    _LOG.debug(
                        "Watchdog: Call in progress (%d active), skipping heartbeat check.",
                        active_calls,
                    )
                    continue

                # 2. Pinned Adapter / Quarantine Protection: Never reset if adapter is unrecoverable
                if self.call_manager is not None and self.call_manager.is_adapter_unrecoverable:
                    _LOG.warning(
                        "Watchdog: Native media adapter is quarantined/unrecoverable; restart required. Skipping reconnect."
                    )
                    continue

                # 3. Health & Authorization Check
                is_connected = self._client is not None and self._client.is_connected()
                is_auth = False
                if is_connected:
                    try:
                        is_auth = await self._client.is_user_authorized()
                    except Exception as auth_err:
                        _LOG.debug("Watchdog: Authorization check failed: %s", auth_err)
                        is_auth = False

                if is_connected and is_auth:
                    self._consecutive_reconnect_failures = 0
                    continue

                # 4. Connection Disconnected or Unhealthy -> Bounded Backoff Reconnect
                _LOG.warning(
                    "Watchdog: Unhealthy MTProto connection detected (connected=%s, auth=%s). Reconnect attempt %d/%d...",
                    is_connected,
                    is_auth,
                    self._consecutive_reconnect_failures + 1,
                    self.settings.watchdog_max_reconnect_attempts,
                )

                if self._consecutive_reconnect_failures >= self.settings.watchdog_max_reconnect_attempts:
                    _LOG.error(
                        "Watchdog: Reached maximum reconnect attempts (%d). Marking MTProto voice client DEGRADED.",
                        self.settings.watchdog_max_reconnect_attempts,
                    )
                    if self.bot_notifier:
                        try:
                            res = self.bot_notifier(
                                f"[EMERGENCY] F.R.I.D.A.Y. MTProto voice gateway is disconnected after "
                                f"{self.settings.watchdog_max_reconnect_attempts} failed reconnect attempts."
                            )
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:
                            pass
                    await asyncio.sleep(self.settings.watchdog_backoff_max_sec)
                    continue

                backoff = min(
                    self.settings.watchdog_backoff_max_sec,
                    self.settings.watchdog_backoff_base_sec * (2 ** self._consecutive_reconnect_failures),
                )
                await asyncio.sleep(backoff)
                await self._attempt_reconnect()

            except asyncio.CancelledError:
                break
            except Exception as exc:
                _LOG.error("Unexpected error in MTProto watchdog: %s", exc, exc_info=True)
                await asyncio.sleep(self.settings.watchdog_interval_sec)

    async def _attempt_reconnect(self) -> bool:
        """Execute a safe, bounded MTProto reconnect outside active calls."""
        async with self._watchdog_lock:
            # Re-verify active call before touching connection
            if self._active_call_count() > 0:
                _LOG.warning("Watchdog: Aborting reconnect because a call became active.")
                return False

            if self._client is None:
                return False

            try:
                try:
                    await self._client.disconnect()
                except Exception:
                    pass

                await self._client.connect()
                is_auth = await self._client.is_user_authorized()
                if is_auth:
                    self._consecutive_reconnect_failures = 0
                    self._disconnected = False
                    _LOG.info("Watchdog: MTProto connection successfully restored and re-authorized.")
                    return True
                else:
                    self._consecutive_reconnect_failures += 1
                    _LOG.warning("Watchdog: Reconnected to MTProto gateway, but session is not authorized.")
                    if self._consecutive_reconnect_failures >= self.settings.watchdog_max_reconnect_attempts and self.bot_notifier:
                        try:
                            res = self.bot_notifier(
                                f"[EMERGENCY] F.R.I.D.A.Y. MTProto voice gateway is disconnected after "
                                f"{self.settings.watchdog_max_reconnect_attempts} failed reconnect attempts."
                            )
                            if asyncio.iscoroutine(res):
                                await res
                        except Exception:
                            pass
                    return False
            except Exception as exc:
                self._consecutive_reconnect_failures += 1
                _LOG.warning("Watchdog: MTProto reconnection failed (%s): %s", type(exc).__name__, exc)
                if self._consecutive_reconnect_failures >= self.settings.watchdog_max_reconnect_attempts and self.bot_notifier:
                    try:
                        res = self.bot_notifier(
                            f"[EMERGENCY] F.R.I.D.A.Y. MTProto voice gateway is disconnected after "
                            f"{self.settings.watchdog_max_reconnect_attempts} failed reconnect attempts."
                        )
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:
                        pass
                return False

    async def disconnect(self) -> None:
        """Gracefully disconnect the MTProto client, watchdog, and CallManager."""
        await self.stop_watchdog()
        async with self._lock:
            if self._disconnected:
                return
            self._running = False
            if self.call_manager is not None:
                try:
                    await self.call_manager.close()
                except Exception as exc:
                    _LOG.debug("Error during CallManager close: %s", exc)

            if self._client is not None:
                try:
                    await self._client.disconnect()
                    _LOG.info("TelegramVoiceClient disconnected.")
                except Exception as exc:
                    _LOG.debug("Error during TelegramVoiceClient disconnect: %s", exc)
                finally:
                    self._client = None
            self._disconnected = True
