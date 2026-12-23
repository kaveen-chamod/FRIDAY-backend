from __future__ import annotations

import asyncio
import hmac
import httpx
import ipaddress
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.network_resilience import (
    classify_network_error,
    get_safe_proxy_url,
    log_network_event,
    redact_secrets,
    send_telegram_with_retry,
    NetworkFailureCategory,
)


_LOG = logging.getLogger("friday.telegram")
_LOG.setLevel(logging.INFO)
_ACTIVE_SERVICE: "TelegramBotService | None" = None
_SERVICE_LOCK = threading.Lock()
_MAX_WEBHOOK_BYTES = 1_048_576
_MAX_SEEN_UPDATES = 4096
_WEBHOOK_PATH = "/api/telegram-webhook"
_WEBHOOK_SECRET_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")


def _webhook_endpoint(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("FRIDAY_TELEGRAM_WEBHOOK_URL is not a valid URL.") from exc
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "FRIDAY_TELEGRAM_WEBHOOK_URL must be a public HTTPS URL without credentials, query, or fragment."
        )
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        if (
            "." not in hostname
            or not re.fullmatch(
                r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", hostname
            )
            or ".." in hostname
            or hostname.lower() == "localhost"
            or hostname.lower().endswith((".localhost", ".local", ".internal"))
        ):
            raise ValueError("Telegram webhook URL must use a public hostname.")
    else:
        if not address.is_global:
            raise ValueError("Telegram webhook URL must use a public hostname.")
    path = parsed.path.rstrip("/")
    if not path.endswith(_WEBHOOK_PATH):
        path += _WEBHOOK_PATH
    return urlunsplit(("https", parsed.netloc, path, "", ""))


def resolve_telegram_mode(
    mode: str | None = None, webhook_url: str | None = None
) -> tuple[str, str | None]:
    """Resolve and validate Telegram's polling or webhook startup mode."""
    selected = (mode or os.environ.get("FRIDAY_TELEGRAM_MODE", "auto")).strip().lower()
    if selected not in {"auto", "polling", "webhook"}:
        raise ValueError("FRIDAY_TELEGRAM_MODE must be auto, polling, or webhook.")
    configured_url = (
        os.environ.get("FRIDAY_TELEGRAM_WEBHOOK_URL", "")
        if webhook_url is None else webhook_url
    ).strip()
    endpoint = _webhook_endpoint(configured_url) if configured_url else None
    if selected == "webhook":
        if endpoint is None:
            raise ValueError(
                "FRIDAY_TELEGRAM_WEBHOOK_URL is required in webhook mode."
            )
        return "webhook", endpoint
    if selected == "polling":
        return "polling", None
    return ("webhook", endpoint) if endpoint else ("polling", None)


def _parse_allowed_user_ids(value: str) -> frozenset[int]:
    entries = [item.strip() for item in value.split(",") if item.strip()]
    if any(not re.fullmatch(r"[1-9]\d*", item) for item in entries):
        raise ValueError(
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS must contain comma-separated positive Telegram user IDs."
        )
    return frozenset(int(item) for item in entries)


class TelegramBotService:
    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.application = None
        self._running = False
        self._mode: str | None = None
        self._application_initialized = False
        self._application_started = False
        self._polling_started = False
        self._polling_task: asyncio.Task | None = None
        allowed = set(
            _parse_allowed_user_ids(
                os.environ.get("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "")
            )
        )
        from app import access_control
        owner_id = access_control.get_configured_telegram_owner_id()
        if owner_id is not None:
            allowed.add(owner_id)
        self._allowed_user_ids = frozenset(allowed)
        self._alert_chat_ids = [
            item.strip()
            for item in os.environ.get("TELEGRAM_ALERT_CHAT_IDS", "").split(",")
            if item.strip()
        ]
        self._webhook_secret = ""
        self._processed_updates: OrderedDict[int, None] = OrderedDict()
        self._in_flight_updates: set[int] = set()
        self._update_locks: dict[int, asyncio.Lock] = {}
        self._updates_lock = asyncio.Lock()
        self._chat_workspaces: dict[int, str] = {}

    @property
    def mode(self) -> str | None:
        return self._mode

    @property
    def running(self) -> bool:
        return self._running

    def _is_authorized(self, update: Any) -> bool:
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        if not user or not chat:
            _LOG.warning("Telegram update authorization rejected: missing user or chat context.")
            return False
        chat_type = getattr(chat, "type", None)
        if chat_type != "private":
            _LOG.warning(
                "Telegram update authorization rejected for user_id=%s: non-private chat (type='%s').",
                getattr(user, "id", "unknown"),
                chat_type,
            )
            return False
        try:
            env_allowed = _parse_allowed_user_ids(os.environ.get("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", ""))
        except ValueError:
            env_allowed = frozenset()
        allowed = self._allowed_user_ids | env_allowed
        if not allowed:
            _LOG.warning(
                "Telegram update authorization rejected for user_id=%s: allowed IDs list is empty.",
                getattr(user, "id", "unknown"),
            )
            return False
        if user.id not in allowed:
            _LOG.warning(
                "Telegram update authorization rejected: user_id=%s is not in allowed list.",
                user.id,
            )
            return False
        return True

    def _resolve_user_identity(self, user_id: int | None) -> dict[str, Any]:
        from app import access_control
        owner_id = access_control.get_configured_telegram_owner_id(allowed_ids=self._allowed_user_ids)
        return access_control.resolve_telegram_identity(user_id, owner_id=owner_id)

    async def _handle_start_update(self, update: Any) -> None:
        update_id = getattr(update, "update_id", None)
        if update_id is not None:
            async with self._updates_lock:
                if update_id in self._processed_updates or update_id in self._in_flight_updates:
                    _LOG.info("Ignoring duplicate Telegram /start update (update_id=%s)", update_id)
                    return
                self._in_flight_updates.add(update_id)
        try:
            message = getattr(update, "effective_message", None)
            if message is None:
                return
            user = getattr(update, "effective_user", None)
            chat = getattr(update, "effective_chat", None)
            user_id = getattr(user, "id", "unknown")
            chat_id = getattr(chat, "id", "unknown")

            if not self._is_authorized(update):
                _LOG.warning(
                    "Telegram /start rejected for unauthorized user (user_id=%s, chat_id=%s).",
                    user_id,
                    chat_id,
                )
                try:
                    await send_telegram_with_retry(
                        lambda: message.reply_text(
                            "This bot is not authorized to accept messages from this account."
                        ),
                        description=f"/start unauthorized reply to chat_id={chat_id}",
                        max_attempts=2,
                        logger=_LOG,
                    )
                except Exception as exc:
                    _LOG.warning(
                        "Could not deliver unauthorized notice for /start to chat_id=%s: %s",
                        chat_id,
                        redact_secrets(str(exc)),
                    )
                return

            _LOG.info(
                "Telegram /start command received from authorized user (user_id=%s, chat_id=%s).",
                user_id,
                chat_id,
            )
            raw_uid = getattr(user, "id", None)
            identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
            if identity.get("is_owner"):
                welcome_text = "Greetings, Sir. F.R.I.D.A.Y. is online and at your service."
            else:
                welcome_text = "F.R.I.D.A.Y. is online and ready to assist."
            try:
                await send_telegram_with_retry(
                    lambda: message.reply_text(welcome_text),
                    description=f"/start welcome to chat_id={chat_id}",
                    max_attempts=3,
                    logger=_LOG,
                )
                _LOG.info(
                    "Telegram /start response delivered successfully to chat_id=%s.",
                    chat_id,
                )
            except Exception as exc:
                _LOG.error(
                    "Telegram /start reply delivery failed to chat_id=%s (%s): %s",
                    chat_id,
                    type(exc).__name__,
                    redact_secrets(str(exc)),
                )
        finally:
            if update_id is not None:
                async with self._updates_lock:
                    self._remember_update(update_id)
                    self._in_flight_updates.discard(update_id)

    async def _handle_voice_update(self, update: Any) -> None:
        update_id = getattr(update, "update_id", None)
        if update_id is not None:
            async with self._updates_lock:
                if update_id in self._processed_updates or update_id in self._in_flight_updates:
                    _LOG.info("Ignoring duplicate Telegram voice update (update_id=%s)", update_id)
                    return
                self._in_flight_updates.add(update_id)
        message = None
        identity: dict[str, Any] = {}
        identity_token = None
        try:
            message = getattr(update, "effective_message", None)
            if message is None or message.voice is None:
                return
            chat_id = getattr(update.effective_chat, "id", "unknown")
            if not self._is_authorized(update):
                try:
                    await send_telegram_with_retry(
                        lambda: message.reply_text(
                            "This bot is not authorized to accept messages from this account."
                        ),
                        description=f"voice unauthorized reply to chat_id={chat_id}",
                        max_attempts=2,
                        logger=_LOG,
                    )
                except Exception as reply_exc:
                    _LOG.warning("Could not deliver unauthorized notice for voice note: %s", redact_secrets(str(reply_exc)))
                return
            if message.voice.file_size and message.voice.file_size > 20 * 1024 * 1024:
                await send_telegram_with_retry(
                    lambda: message.reply_text("That voice note is too large to process."),
                    description=f"voice too large notice to chat_id={chat_id}",
                    max_attempts=2,
                    logger=_LOG,
                )
                return

            session = f"telegram-{update.effective_chat.id}"
            from core import security
            security.mark_user_turn_started(voice_verified=False)
            telegram_file = await message.voice.get_file()
            audio = bytes(await telegram_file.download_as_bytearray())
            from app import access_control
            raw_uid = getattr(update.effective_user, "id", None)
            identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
            identity_token = access_control.enter_telegram_identity_context(identity)
            try:
                result = await self.agent.chat_audio(audio, "audio/ogg", session)
            finally:
                if identity_token is not None:
                    access_control.leave_telegram_identity_context(identity_token)
                    identity_token = None

            reply_text = self._append_pending_confirmation_notice(
                str(result.get("response") or ""),
                identity,
            )
            spoken_audio = result.get("audio")
            spoken_mime_type = str(result.get("audio_mime_type") or "")
            if not isinstance(spoken_audio, bytes) or not spoken_audio:
                if reply_text:
                    prefix = "Sir, here is the response:\n\n" if identity.get("is_owner") else ""
                    await send_telegram_with_retry(
                        lambda: message.reply_text(f"{prefix}{reply_text}"),
                        description=f"voice text reply to chat_id={chat_id}",
                        logger=_LOG,
                    )
                else:
                    await send_telegram_with_retry(
                        lambda: message.reply_text("F.R.I.D.A.Y. could not generate a voice or text response."),
                        description=f"empty voice response to chat_id={chat_id}",
                        logger=_LOG,
                    )
                return

            from telegram import InputFile
            from app.voice import decode_to_pcm_wav, encode_ogg_opus

            try:
                if spoken_mime_type.lower().startswith("audio/mpeg"):
                    spoken_audio = await asyncio.to_thread(
                        decode_to_pcm_wav,
                        spoken_audio,
                        mime_type=spoken_mime_type,
                    )
                    spoken_mime_type = "audio/wav"
                ogg = await asyncio.to_thread(
                    encode_ogg_opus,
                    spoken_audio,
                    spoken_mime_type,
                )
            except Exception:
                _LOG.exception("Could not encode Telegram voice response.")
                if reply_text:
                    prefix = "Sir, here is the response:\n\n" if identity.get("is_owner") else ""
                    await send_telegram_with_retry(
                        lambda: message.reply_text(f"{prefix}{reply_text}"),
                        description=f"voice fallback text to chat_id={chat_id}",
                        logger=_LOG,
                    )
                else:
                    await send_telegram_with_retry(
                        lambda: message.reply_text("F.R.I.D.A.Y. could not deliver a voice response."),
                        description=f"voice deliver fail notice to chat_id={chat_id}",
                        logger=_LOG,
                    )
                return
            if reply_text:
                await send_telegram_with_retry(
                    lambda: message.reply_text(reply_text),
                    description=f"voice transcript to chat_id={chat_id}",
                    logger=_LOG,
                )
            await send_telegram_with_retry(
                lambda: message.reply_voice(voice=InputFile(ogg, filename="friday.ogg")),
                description=f"voice ogg to chat_id={chat_id}",
                logger=_LOG,
            )
        except Exception as exc:
            cat, code, _ = classify_network_error(exc, service="Gemini")
            _LOG.error(
                "Telegram voice request failed for update_id=%s (%s): %s",
                update_id,
                cat.value if hasattr(cat, "value") else str(cat),
                redact_secrets(str(exc)),
            )
            if message is not None:
                is_owner = bool(identity.get("is_owner"))
                notice = (
                    "Sir, F.R.I.D.A.Y. could not process that voice note due to a neural network interruption. "
                    "Your message was received safely. Please try again shortly."
                    if is_owner else
                    "F.R.I.D.A.Y. could not process that voice note. Please try again."
                )
                try:
                    await send_telegram_with_retry(
                        lambda: message.reply_text(notice),
                        description="voice error notice",
                        max_attempts=2,
                        logger=_LOG,
                    )
                except Exception as notice_exc:
                    _LOG.error(
                        "Telegram could not deliver the voice error notice (%s): %s",
                        type(notice_exc).__name__,
                        redact_secrets(str(notice_exc)),
                    )
        finally:
            if identity_token is not None:
                from app import access_control
                access_control.leave_telegram_identity_context(identity_token)
            if update_id is not None:
                async with self._updates_lock:
                    self._remember_update(update_id)
                    self._in_flight_updates.discard(update_id)

    async def _handle_text_update(self, update: Any) -> None:
        message = getattr(update, "effective_message", None)
        if message is None or not message.text:
            return
        if message.text.strip().lower().startswith("/start"):
            await self._handle_start_update(update)
            return

        update_id = getattr(update, "update_id", None)
        if update_id is not None:
            async with self._updates_lock:
                if update_id in self._processed_updates or update_id in self._in_flight_updates:
                    _LOG.info("Ignoring duplicate Telegram text update (update_id=%s)", update_id)
                    return
                self._in_flight_updates.add(update_id)

        chat_id = getattr(update.effective_chat, "id", "unknown")
        identity: dict[str, Any] = {}
        identity_token = None
        try:
            if not self._is_authorized(update):
                try:
                    await send_telegram_with_retry(
                        lambda: message.reply_text(
                            "This bot is not authorized to accept messages from this account."
                        ),
                        description=f"text unauthorized reply to chat_id={chat_id}",
                        max_attempts=2,
                        logger=_LOG,
                    )
                except Exception as reply_exc:
                    _LOG.warning(
                        "Could not deliver unauthorized notice for text to chat_id=%s: %s",
                        chat_id,
                        redact_secrets(str(reply_exc)),
                    )
                return

            session = f"telegram-{update.effective_chat.id}"
            from core import security
            security.mark_user_turn_started(voice_verified=False)
            from app import access_control
            raw_uid = getattr(update.effective_user, "id", None)
            identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
            identity_token = access_control.enter_telegram_identity_context(identity)

            try:
                from app.private_memory import telegram as memory_reply
                response = await memory_reply(message,identity,chat_id,message.text)
                private_turn = response is not None
                if not private_turn:
                    from app import followups
                    track = (access_control.is_verified_telegram_owner(identity) and raw_uid == chat_id
                             and raw_uid == access_control.get_configured_telegram_owner_id()
                             and not getattr(message, "forward_origin", None)
                             and not getattr(message, "via_bot", None)
                             and not message.text.startswith("/"))
                    response = None
                    if track:
                        response = await asyncio.to_thread(
                            followups.prepare, raw_uid, chat_id, message.message_id, message.text)
                    if response is None:
                        response = await self.agent.chat_text(message.text, session)
                        if track and isinstance(response, str) and followups.PROMISE.search(response):
                            response = await asyncio.to_thread(
                                followups.prepare, raw_uid, chat_id, message.message_id, message.text, response)
            finally:
                if identity_token is not None:
                    access_control.leave_telegram_identity_context(identity_token)
                    identity_token = None

            reply_markup = None
            if not private_turn:
                response = self._append_pending_confirmation_notice(response, identity)
                reply_markup = self._build_confirm_markup(identity)

            reply_kwargs = {"reply_markup": reply_markup} if reply_markup is not None else {}

            await send_telegram_with_retry(
                lambda: message.reply_text(response, **reply_kwargs),
                description=f"text response delivery to chat_id={chat_id}",
                max_attempts=3,
                logger=_LOG,
            )
            _LOG.info(
                "Telegram text response delivered successfully to chat_id=%s.",
                chat_id,
            )
        except Exception as exc:
            cat, code, _ = classify_network_error(exc, service="Gemini")
            _LOG.error(
                "Telegram text request failed for update_id=%s (%s): %s",
                update_id,
                cat.value if hasattr(cat, "value") else str(cat),
                redact_secrets(str(exc)),
            )
            if message is not None:
                is_owner = bool(identity.get("is_owner"))
                notice = (
                    "Sir, F.R.I.D.A.Y. could not process that request due to a neural network interruption. "
                    "Your message was received safely. Please try again shortly."
                    if is_owner else
                    "F.R.I.D.A.Y. could not complete that request. Please try again."
                )
                try:
                    await send_telegram_with_retry(
                        lambda: message.reply_text(notice),
                        description="text error notice",
                        max_attempts=2,
                        logger=_LOG,
                    )
                except Exception as notice_exc:
                    _LOG.error(
                        "Telegram could not deliver the text error notice (%s): %s",
                        type(notice_exc).__name__,
                        redact_secrets(str(notice_exc)),
                    )
        finally:
            if identity_token is not None:
                from app import access_control
                access_control.leave_telegram_identity_context(identity_token)
            if update_id is not None:
                async with self._updates_lock:
                    self._remember_update(update_id)
                    self._in_flight_updates.discard(update_id)

    # -----------------------------------------------------------------------
    # Self-Coding & Maintenance Developer Commands (Stage 3)
    # -----------------------------------------------------------------------

    async def _handle_workspaces_command(self, update: Any, context: Any) -> None:
        """Handles /workspaces: lists all registered workspaces, cloud, and status."""
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            await send_telegram_with_retry(
                lambda: message.reply_text("This bot is not authorized to accept messages from this account."),
                description=f"/workspaces unauthorized reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner"):
            await send_telegram_with_retry(
                lambda: message.reply_text("Access denied: Self-coding commands require owner authorization."),
                description=f"/workspaces forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        try:
            from app.self_coding.router import get_workspace_bridge_manager
            bridge = get_workspace_bridge_manager()
            laptop_workspaces = bridge.list_workspaces()
        except Exception:
            laptop_workspaces = []

        active_ws = self._chat_workspaces.get(getattr(update.effective_chat, "id", None), "cloud")

        lines = ["Available Workspaces:"]
        cloud_marker = " [ACTIVE]" if active_ws == "cloud" else ""
        lines.append(f"• cloud (online) - Cloud Repository Server{cloud_marker}")

        for ws in laptop_workspaces:
            ws_id = ws.get("workspace_id", "unknown")
            is_online = ws.get("is_online", False)
            root = ws.get("root_path", "unknown")
            status_str = "online" if is_online else "offline"
            marker = " [ACTIVE]" if active_ws == ws_id else ""
            lines.append(f"• {ws_id} ({status_str}) - Root: {root}{marker}")

        lines.append("\nSwitch workspace: /workspace <workspace_id>")
        lines.append("Target in code command: /code @<workspace_id> <request>")

        await send_telegram_with_retry(
            lambda: message.reply_text("\n".join(lines)),
            description=f"/workspaces reply to chat_id={chat_id}",
            logger=_LOG,
        )

    async def _handle_workspace_command(self, update: Any, context: Any) -> None:
        """Handles /workspace [workspace_id]: views or selects active default workspace."""
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner"):
            await send_telegram_with_retry(
                lambda: message.reply_text("Access denied: Self-coding commands require owner authorization."),
                description=f"/workspace forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        args = getattr(context, "args", []) or []
        effective_chat_id = getattr(update.effective_chat, "id", None)

        if not args:
            current = self._chat_workspaces.get(effective_chat_id, "cloud")
            await send_telegram_with_retry(
                lambda: message.reply_text(
                    f"Current active workspace: '{current}'\n\n"
                    f"To switch: /workspace <workspace_id>\n"
                    f"To view all: /workspaces"
                ),
                description=f"/workspace view reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        target_ws = args[0].strip()
        if target_ws.lower() == "cloud":
            self._chat_workspaces[effective_chat_id] = "cloud"
            await send_telegram_with_retry(
                lambda: message.reply_text("Active workspace set to 'cloud'."),
                description=f"/workspace set cloud reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        try:
            from app.self_coding.router import get_workspace_bridge_manager
            bridge = get_workspace_bridge_manager()
            is_online = bridge.is_agent_online(target_ws)
        except Exception:
            is_online = False

        self._chat_workspaces[effective_chat_id] = target_ws
        status_suffix = " (online)" if is_online else " (currently offline)"
        await send_telegram_with_retry(
            lambda: message.reply_text(f"Active workspace set to '{target_ws}'{status_suffix}."),
            description=f"/workspace set reply to chat_id={chat_id}",
            logger=_LOG,
        )

    async def _handle_code_command(self, update: Any, context: Any) -> None:
        """Handles /code [@workspace] <request> to autonomously generate a patch proposal."""
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            await send_telegram_with_retry(
                lambda: message.reply_text("This bot is not authorized to accept messages from this account."),
                description=f"/code unauthorized reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner"):
            await send_telegram_with_retry(
                lambda: message.reply_text("Access denied: Self-coding commands require owner authorization."),
                description=f"/code forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        args = getattr(context, "args", []) or []
        if not args:
            await send_telegram_with_retry(
                lambda: message.reply_text(
                    "Usage: /code [@workspace] <request>\n"
                    "Examples:\n"
                    "  /code Create a device status endpoint in app/device.py\n"
                    "  /code @laptop_sandbox Add docstrings to hello.py\n"
                    "  /workspaces - view available targets"
                ),
                description=f"/code usage reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        effective_chat_id = getattr(update.effective_chat, "id", None)
        target_ws = self._chat_workspaces.get(effective_chat_id, "cloud")
        remaining_args = list(args)

        first_arg = remaining_args[0].strip()
        if first_arg.startswith("@"):
            target_ws = first_arg[1:]
            remaining_args = remaining_args[1:]
        elif first_arg.lower().startswith("workspace:"):
            target_ws = first_arg.split(":", 1)[1]
            remaining_args = remaining_args[1:]

        prompt = " ".join(remaining_args).strip()
        if not prompt:
            await send_telegram_with_retry(
                lambda: message.reply_text(
                    "Please provide an instruction after the workspace identifier.\n"
                    "Example: /code @laptop_sandbox Add docstrings to hello.py"
                ),
                description=f"/code prompt missing reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        from app.self_coding.router import get_development_engine, get_workspace_bridge_manager
        dev_engine = get_development_engine()
        bridge = get_workspace_bridge_manager()

        ws_type = "cloud" if target_ws == "cloud" else "laptop"
        ws_id = None if target_ws == "cloud" else target_ws

        if ws_type == "laptop":
            if not bridge.is_agent_online(ws_id):
                await send_telegram_with_retry(
                    lambda: message.reply_text(f"Target workspace '{ws_id}' is offline. Please ensure the workspace agent is connected."),
                    description=f"/code offline error reply to chat_id={chat_id}",
                    logger=_LOG,
                )
                return

        await send_telegram_with_retry(
            lambda: message.reply_text(f"Sir, analyzing workspace [{target_ws}] and generating patch proposal for:\n\"{prompt[:100]}\"..."),
            description=f"/code start notice to chat_id={chat_id}",
            logger=_LOG,
        )

        try:
            job = dev_engine.create_job(request_text=prompt, workspace_type=ws_type, workspace_id=ws_id)
            job = await dev_engine.run_job_pipeline(job.job_id)

            if job.status == "awaiting_approval":
                diff_summary_lines = []
                for d in job.diffs:
                    path = d.get("path", "unknown")
                    add = d.get("lines_added", 0)
                    rem = d.get("lines_removed", 0)
                    diff_summary_lines.append(f"  • {path} (+{add}/-{rem})")

                files_block = "\n".join(diff_summary_lines) if diff_summary_lines else "  • No file changes detected."
                reply_text = (
                    f"Patch Proposal Ready!\n\n"
                    f"Job ID: {job.job_id}\n"
                    f"Workspace: {job.workspace_id or 'cloud'}\n"
                    f"Title: {job.title or 'Untitled Patch'}\n"
                    f"Description: {job.description or 'No description'}\n\n"
                    f"Modified Files:\n{files_block}\n\n"
                    f"Inspect full diff: /diff {job.job_id}\n"
                    f"Approve & apply: /approve_patch {job.job_id} <master_passphrase>"
                )
            else:
                reply_text = f"Patch generation rejected: {redact_secrets(job.error or 'Validation failed.')}"

            await send_telegram_with_retry(
                lambda: message.reply_text(reply_text),
                description=f"/code result reply to chat_id={chat_id}",
                logger=_LOG,
            )
        except Exception as exc:
            _LOG.exception("Telegram /code handler failed: %s", exc)
            await send_telegram_with_retry(
                lambda: message.reply_text(f"Development pipeline failed: {redact_secrets(str(exc))}"),
                description=f"/code error reply to chat_id={chat_id}",
                logger=_LOG,
            )

    async def _handle_diff_command(self, update: Any, context: Any) -> None:
        """Handles /diff [job_id | patch_id] to inspect unified diffs."""
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner"):
            await send_telegram_with_retry(
                lambda: message.reply_text("Access denied: Self-coding commands require owner authorization."),
                description=f"/diff forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        from app.self_coding.router import get_development_engine
        dev_engine = get_development_engine()

        args = getattr(context, "args", []) or []
        job = None
        if args:
            target_id = args[0].strip()
            job = dev_engine.get_job(target_id)
            if not job:
                for j in dev_engine.list_jobs(limit=50):
                    if j.patch_id == target_id:
                        job = j
                        break
        else:
            recent_jobs = dev_engine.list_jobs(limit=1)
            if recent_jobs:
                job = recent_jobs[0]

        if job is not None:
            try:
                reconciled = await dev_engine.get_reconciled_job(job.job_id)
                if reconciled:
                    job = reconciled
            except Exception:
                pass

        if not job:
            await send_telegram_with_retry(
                lambda: message.reply_text("No recent development job found. Use /code <request> first."),
                description=f"/diff not found reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        if not job.diffs:
            await send_telegram_with_retry(
                lambda: message.reply_text(f"Job {job.job_id} has no generated diffs available (status={job.status})."),
                description=f"/diff empty reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        diff_snippets = []
        for d in job.diffs:
            p = d.get("path", "file")
            raw_diff = d.get("diff_unified", "")
            if len(raw_diff) > 1000:
                raw_diff = raw_diff[:1000] + "\n... [DIFF TRUNCATED] ..."
            diff_snippets.append(f"--- {p} ---\n{raw_diff}")

        combined_diff = "\n\n".join(diff_snippets)
        if len(combined_diff) > 3200:
            combined_diff = combined_diff[:3200] + "\n... [REMAINDER TRUNCATED] ..."

        reply_text = (
            f"Diff Summary for Job {job.job_id} ({job.status}):\n\n"
            f"```\n{redact_secrets(combined_diff)}\n```\n\n"
            f"To approve and apply: /approve_patch {job.job_id} <master_passphrase>"
        )
        await send_telegram_with_retry(
            lambda: message.reply_text(reply_text),
            description=f"/diff delivery to chat_id={chat_id}",
            logger=_LOG,
        )

    async def _handle_approve_patch_command(self, update: Any, context: Any) -> None:
        """Handles /approve_patch [job_id | patch_id] <passphrase> to atomically apply an approved patch."""
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner"):
            await send_telegram_with_retry(
                lambda: message.reply_text("Access denied: Approval requires owner authorization."),
                description=f"/approve_patch forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        args = getattr(context, "args", []) or []
        if not args:
            await send_telegram_with_retry(
                lambda: message.reply_text("Usage: /approve_patch [job_id] <master_passphrase>"),
                description=f"/approve_patch missing args reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        from app.self_coding.router import get_development_engine
        dev_engine = get_development_engine()

        pending_job = None
        passphrase = ""

        if len(args) == 1:
            passphrase = args[0].strip()
            for j in dev_engine.list_jobs(limit=20):
                if j.status == "awaiting_approval":
                    pending_job = j
                    break
        else:
            candidate_id = args[0].strip()
            job = dev_engine.get_job(candidate_id)
            if not job:
                for j in dev_engine.list_jobs(limit=50):
                    if j.patch_id == candidate_id:
                        job = j
                        break
            if job and job.status == "awaiting_approval":
                pending_job = job
                passphrase = " ".join(args[1:]).strip()
            else:
                for j in dev_engine.list_jobs(limit=20):
                    if j.status == "awaiting_approval":
                        pending_job = j
                        passphrase = " ".join(args).strip()
                        break

        if not pending_job:
            await send_telegram_with_retry(
                lambda: message.reply_text("No patch proposal is currently awaiting approval."),
                description=f"/approve_patch no pending reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        ws_desc = pending_job.workspace_id or pending_job.workspace_type
        await send_telegram_with_retry(
            lambda: message.reply_text(f"Verifying Master Passphrase and applying patch {pending_job.patch_id} ({ws_desc})..."),
            description=f"/approve_patch progress reply to chat_id={chat_id}",
            logger=_LOG,
        )

        try:
            job = await dev_engine.approve_and_apply_job(
                job_id=pending_job.job_id,
                master_passphrase=passphrase,
                approver_id=f"telegram_owner_{raw_uid}",
                run_tests=True,
            )
            test_info = job.tests_run or {}
            test_summary = "All automated tests PASSED" if test_info.get("success") else "Automated tests failed or not run"

            reply_text = (
                f"Patch Successfully Applied!\n\n"
                f"Job ID: {job.job_id}\n"
                f"Patch ID: {job.patch_id}\n"
                f"Workspace: {job.workspace_id or job.workspace_type}\n"
                f"Status: {job.status.upper()}\n"
                f"Test Verification: {test_summary}\n\n"
                f"To rollback: /rollback {job.job_id} <master_passphrase>"
            )
            await send_telegram_with_retry(
                lambda: message.reply_text(reply_text),
                description=f"/approve_patch success reply to chat_id={chat_id}",
                logger=_LOG,
            )
        except PermissionError:
            await send_telegram_with_retry(
                lambda: message.reply_text("Master Passphrase verification failed. Approval denied."),
                description=f"/approve_patch auth fail reply to chat_id={chat_id}",
                logger=_LOG,
            )
        except Exception as exc:
            _LOG.exception("Failed to apply patch via Telegram: %s", exc)
            await send_telegram_with_retry(
                lambda: message.reply_text(f"Patch application failed: {redact_secrets(str(exc))}"),
                description=f"/approve_patch error reply to chat_id={chat_id}",
                logger=_LOG,
            )

    async def _handle_rollback_command(self, update: Any, context: Any) -> None:
        """Handles /rollback <job_id | patch_id> <passphrase> to restore safety checkpoint."""
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner"):
            await send_telegram_with_retry(
                lambda: message.reply_text("Access denied: Rollback requires owner authorization."),
                description=f"/rollback forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        args = getattr(context, "args", []) or []
        if len(args) < 2:
            await send_telegram_with_retry(
                lambda: message.reply_text("Usage: /rollback <job_id_or_patch_id> <master_passphrase>"),
                description=f"/rollback usage reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        target_id = args[0].strip()
        passphrase = " ".join(args[1:]).strip()

        from app.self_coding.router import get_development_engine
        dev_engine = get_development_engine()

        target_job = dev_engine.get_job(target_id)
        if not target_job:
            for j in dev_engine.list_jobs(limit=50):
                if j.patch_id == target_id:
                    target_job = j
                    break

        job_id_to_rollback = target_job.job_id if target_job else target_id

        try:
            job = await dev_engine.rollback_job(
                job_id=job_id_to_rollback,
                master_passphrase=passphrase,
                reason="Owner rollback via Telegram",
            )
            await send_telegram_with_retry(
                lambda: message.reply_text(f"Job {job.job_id} successfully rolled back to safety checkpoint."),
                description=f"/rollback success reply to chat_id={chat_id}",
                logger=_LOG,
            )
        except PermissionError:
            await send_telegram_with_retry(
                lambda: message.reply_text("Master Passphrase verification failed. Rollback denied."),
                description=f"/rollback auth fail reply to chat_id={chat_id}",
                logger=_LOG,
            )
        except Exception as exc:
            _LOG.exception("Failed rollback via Telegram: %s", exc)
            await send_telegram_with_retry(
                lambda: message.reply_text(f"Rollback failed: {redact_secrets(str(exc))}"),
                description=f"/rollback error reply to chat_id={chat_id}",
                logger=_LOG,
            )

    @staticmethod
    def _build_confirm_markup(identity: dict[str, Any]) -> Any | None:
        """Build 1-tap Confirm / Cancel inline buttons for the verified owner when confirmation is pending."""
        if not identity or not identity.get("is_owner") or identity.get("enrolled_role") != "MASTER":
            return None
        try:
            from core import confirm as confirm_gate
            if not confirm_gate.pending_title():
                return None
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            return InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Confirm", callback_data="confirm:approve"),
                InlineKeyboardButton("❌ Cancel", callback_data="confirm:cancel"),
            ]])
        except Exception:
            return None

    async def _handle_confirm_callback(self, update: Any, context: Any) -> None:
        """Handle 1-tap inline Confirm / Cancel button clicks by the verified Master owner."""
        query = getattr(update, "callback_query", None)
        if query is None:
            return
        chat_id = getattr(getattr(update, "effective_chat", None), "id", "unknown")

        if not self._is_authorized(update):
            try:
                await query.answer("Unauthorized.", show_alert=True)
            except Exception:
                pass
            return

        raw_uid = getattr(getattr(update, "effective_user", None), "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner") or identity.get("enrolled_role") != "MASTER":
            try:
                await query.answer("Master owner authorization required.", show_alert=True)
            except Exception:
                pass
            return

        data = str(getattr(query, "data", "") or "").strip()
        accepted = data == "confirm:approve"

        from core import confirm as confirm_gate
        pending_title = confirm_gate.pending_title()
        if not pending_title:
            try:
                await query.answer("This confirmation has expired or was already handled.")
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception:
                pass
            return

        manual_only_titles = {
            "Developer tools",
            "Export local memory data",
            "Replace local memory data",
        }
        if accepted and pending_title in manual_only_titles:
            try:
                await query.answer("Manual HUD click required for this operation.", show_alert=True)
            except Exception:
                pass
            return

        confirm_gate.resolve(accepted, source=f"Telegram button owner {raw_uid}")
        status_line = (
            f"✅ Confirmed: {pending_title}"
            if accepted
            else f"❌ Cancelled: {pending_title}"
        )
        try:
            await query.answer(status_line[:180])
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        msg = getattr(query, "message", None)
        if msg is not None:
            await send_telegram_with_retry(
                lambda: msg.reply_text(status_line),
                description=f"confirm callback reply to chat_id={chat_id}",
                logger=_LOG,
            )

    @staticmethod
    def _append_pending_confirmation_notice(response: str, identity: dict[str, Any]) -> str:
        """Append Telegram /confirm and /cancel guidance when a confirmation awaits owner approval."""
        if not identity or not identity.get("is_owner"):
            return response
        try:
            from core import confirm as confirm_gate
            pending_title = confirm_gate.pending_title()
        except Exception:
            return response
        if not pending_title:
            return response
        if "/confirm" in response:
            return response
        suffix = (
            f"\n\nPending confirmation: {pending_title}\n"
            "Reply with /confirm to approve or /cancel to cancel (expires in 90s)."
        )
        return f"{response}{suffix}" if response else suffix.lstrip()

    async def _resolve_confirm_command(
        self, update: Any, *, accepted: bool, command_name: str
    ) -> None:
        message = getattr(update, "effective_message", None)
        if message is None:
            return
        chat_id = getattr(update.effective_chat, "id", "unknown")

        if not self._is_authorized(update):
            return

        raw_uid = getattr(update.effective_user, "id", None)
        identity = self._resolve_user_identity(raw_uid if isinstance(raw_uid, int) else None)
        if not identity.get("is_owner") or identity.get("enrolled_role") != "MASTER":
            await send_telegram_with_retry(
                lambda: message.reply_text(
                    "Access denied: Confirmation requires verified Master owner authorization."
                ),
                description=f"/{command_name} forbidden reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        from core import confirm as confirm_gate
        pending_title = confirm_gate.pending_title()
        if not pending_title:
            await send_telegram_with_retry(
                lambda: message.reply_text("No confirmation is currently pending."),
                description=f"/{command_name} no pending reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        manual_only_titles = {
            "Developer tools",
            "Export local memory data",
            "Replace local memory data",
        }
        if accepted and pending_title in manual_only_titles:
            await send_telegram_with_retry(
                lambda: message.reply_text(
                    f"Manual HUD click confirmation is required for '{pending_title}'; "
                    "Telegram approval is disabled for this operation."
                ),
                description=f"/{command_name} manual-only reply to chat_id={chat_id}",
                logger=_LOG,
            )
            return

        confirm_gate.resolve(accepted, source=f"Telegram owner {raw_uid}")
        reply_text = (
            f"Confirmed: {pending_title}. Initiating now..."
            if accepted
            else f"Cancelled: {pending_title}."
        )
        await send_telegram_with_retry(
            lambda: message.reply_text(reply_text),
            description=f"/{command_name} result reply to chat_id={chat_id}",
            logger=_LOG,
        )

    async def _handle_confirm_command(self, update: Any, context: Any) -> None:
        """Handles /confirm to approve a pending action (e.g. outbound Telegram call)."""
        await self._resolve_confirm_command(update, accepted=True, command_name="confirm")

    async def _handle_cancel_command(self, update: Any, context: Any) -> None:
        """Handles /cancel to reject a pending action."""
        await self._resolve_confirm_command(update, accepted=False, command_name="cancel")

    async def start(self) -> None:
        global _ACTIVE_SERVICE
        mode, webhook_url = resolve_telegram_mode()
        webhook_secret = os.environ.get(
            "FRIDAY_TELEGRAM_WEBHOOK_SECRET", ""
        ).strip()
        if webhook_secret and not _WEBHOOK_SECRET_PATTERN.fullmatch(webhook_secret):
            raise ValueError(
                "FRIDAY_TELEGRAM_WEBHOOK_SECRET must be 1-256 URL-safe characters."
            )
        if mode == "webhook" and not webhook_secret:
            raise ValueError(
                "FRIDAY_TELEGRAM_WEBHOOK_SECRET is required in webhook mode."
            )
        token = (
            os.environ.get("FRIDAY_TELEGRAM_BOT_TOKEN")
            or os.environ.get("TELEGRAM_BOT_TOKEN")
            or ""
        ).strip()
        if not token:
            _LOG.info("Telegram bot is disabled; no bot token is configured.")
            return

        # Refresh allowlist and alert chats from current environment
        allowed = set(
            _parse_allowed_user_ids(
                os.environ.get("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "")
            )
        )
        from app import access_control
        owner_id = access_control.get_configured_telegram_owner_id()
        if owner_id is not None:
            allowed.add(owner_id)
        self._allowed_user_ids = frozenset(allowed)
        self._alert_chat_ids = [
            item.strip()
            for item in os.environ.get("TELEGRAM_ALERT_CHAT_IDS", "").split(",")
            if item.strip()
        ]

        if not self._allowed_user_ids:
            _LOG.warning(
                "Telegram inbound messages are denied until "
                "FRIDAY_TELEGRAM_ALLOWED_USER_IDS is configured."
            )

        with _SERVICE_LOCK:
            if _ACTIVE_SERVICE is self and self._running:
                return
            if _ACTIVE_SERVICE is not None:
                raise RuntimeError("Another Telegram background service is already active.")
            _ACTIVE_SERVICE = self

        try:
            from telegram import Update
            from telegram.error import TelegramError
            from telegram.ext import (
                ApplicationBuilder,
                CallbackQueryHandler,
                CommandHandler,
                ContextTypes,
                MessageHandler,
                TypeHandler,
                filters,
            )
            from telegram.request import HTTPXRequest
        except ImportError as exc:
            with _SERVICE_LOCK:
                if _ACTIVE_SERVICE is self:
                    _ACTIVE_SERVICE = None
            raise RuntimeError(
                "Telegram bot token is configured, but python-telegram-bot is not installed."
            ) from exc

        def make_request() -> HTTPXRequest:
            limits = httpx.Limits(
                max_keepalive_connections=8,
                max_connections=20,
                keepalive_expiry=5.0,
            )
            return HTTPXRequest(
                connection_pool_size=16,
                connect_timeout=10,
                read_timeout=60,
                write_timeout=20,
                pool_timeout=10,
                http_version="1.1",
                proxy=get_safe_proxy_url(),
                httpx_kwargs={"limits": limits},
            )

        application = None

        async def log_incoming_update(
            update: Update, _context: ContextTypes.DEFAULT_TYPE
        ) -> None:
            update_id = getattr(update, "update_id", "unknown")
            msg_type = "unknown"
            msg = getattr(update, "effective_message", None)
            if msg is not None:
                if getattr(msg, "voice", None) is not None:
                    msg_type = "voice"
                elif getattr(msg, "text", None):
                    t = str(msg.text).strip()
                    msg_type = "command" if t.startswith("/") else "text"
                else:
                    msg_type = "other_message"
            elif getattr(update, "callback_query", None) is not None:
                msg_type = "callback_query"
            _LOG.info("Incoming Telegram update received (update_id=%s, type=%s)", update_id, msg_type)

        async def handle_start(
            update: Update, _context: ContextTypes.DEFAULT_TYPE
        ) -> None:
            await self._handle_start_update(update)

        async def handle_text(
            update: Update, _context: ContextTypes.DEFAULT_TYPE
        ) -> None:
            await self._handle_text_update(update)

        async def handle_voice(
            update: Update, _context: ContextTypes.DEFAULT_TYPE
        ) -> None:
            await self._handle_voice_update(update)

        try:
            builder = (
                ApplicationBuilder()
                .token(token)
                .request(make_request())
                .get_updates_request(make_request())
            )
            application = builder.build()
            self.application = application
            self._webhook_secret = webhook_secret

            # Group -1 logs incoming update IDs and types without logging sensitive text
            application.add_handler(TypeHandler(Update, log_incoming_update), group=-1)

            # Commands and message handlers in group 0
            application.add_handler(CommandHandler("start", handle_start))
            application.add_handler(CommandHandler("workspaces", lambda u, c: self._handle_workspaces_command(u, c)))
            application.add_handler(CommandHandler("workspace", lambda u, c: self._handle_workspace_command(u, c)))
            application.add_handler(CommandHandler("code", lambda u, c: self._handle_code_command(u, c)))
            application.add_handler(CommandHandler("diff", lambda u, c: self._handle_diff_command(u, c)))
            application.add_handler(CommandHandler("approve_patch", lambda u, c: self._handle_approve_patch_command(u, c)))
            application.add_handler(CommandHandler("rollback", lambda u, c: self._handle_rollback_command(u, c)))
            application.add_handler(CommandHandler("confirm", lambda u, c: self._handle_confirm_command(u, c)))
            application.add_handler(CommandHandler("cancel", lambda u, c: self._handle_cancel_command(u, c)))
            application.add_handler(
                CallbackQueryHandler(
                    lambda u, c: self._handle_confirm_callback(u, c),
                    pattern=r"^confirm:(approve|cancel)$",
                )
            )
            application.add_handler(MessageHandler(filters.VOICE, handle_voice))
            application.add_handler(
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
            )

            async def handle_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
                up_id = getattr(update, "update_id", "unknown") if update else "none"
                err = context.error
                cat, _, _ = classify_network_error(err) if err else (NetworkFailureCategory.OTHER, None, False)
                _LOG.error(
                    "Telegram update handler failed for update_id=%s (%s, %s): %s",
                    up_id,
                    type(err).__name__ if err else "UnknownError",
                    cat.value if hasattr(cat, "value") else str(cat),
                    redact_secrets(str(err)) if err else "",
                    exc_info=err,
                )

            application.add_error_handler(handle_telegram_error)
            await application.initialize()
            self._application_initialized = True

            if mode == "webhook":
                try:
                    webhook_set = await application.bot.set_webhook(
                        url=webhook_url,
                        secret_token=webhook_secret,
                        allowed_updates=["message"],
                        drop_pending_updates=False,
                    )
                    if webhook_set is False:
                        raise RuntimeError(
                            "Telegram rejected the webhook registration."
                        )
                except Exception as exc:
                    _LOG.warning(
                        "Telegram webhook registration failed; service startup "
                        "will be retried: %s",
                        exc,
                        exc_info=True,
                    )
                    raise
            else:
                if application.updater is None:
                    raise RuntimeError(
                        "Telegram polling is unavailable: the Application has no Updater."
                    )
                webhook_deleted = await send_telegram_with_retry(
                    lambda: application.bot.delete_webhook(drop_pending_updates=False),
                    description="delete_webhook",
                    max_attempts=3,
                    logger=_LOG,
                )
                if webhook_deleted is False:
                    raise RuntimeError(
                        "Telegram rejected removal of the webhook before polling."
                    )
                await application.updater.start_polling(
                    poll_interval=1.0,
                    timeout=30,
                    bootstrap_retries=2,
                    allowed_updates=["message", "callback_query"],
                    drop_pending_updates=False,
                    error_callback=lambda error: _LOG.warning(
                        "Telegram long-poll request failed (%s, %s): %s",
                        type(error).__name__,
                        classify_network_error(error)[0].value,
                        redact_secrets(str(error)),
                    ),
                )
                self._polling_started = True
                self._polling_task = getattr(
                    application.updater, "_Updater__polling_task", None
                )

            await application.start()
            self._application_started = True
            self._mode = mode
            self._running = True
            _LOG.info("Telegram service successfully started in %s mode.", mode)

            # Start durable alert queue worker
            try:
                from app.telegram_alert_queue import get_alert_queue_worker
                worker = get_alert_queue_worker()
                async def _send_bot_message(c_id: int, text: str, *, reply_to=None) -> None:
                    options = {}
                    if reply_to is not None:
                        options.update(reply_to_message_id=reply_to, allow_sending_without_reply=False)
                    await send_telegram_with_retry(
                        lambda: self.application.bot.send_message(chat_id=c_id, text=text, **options),
                        description=f"queue alert delivery to {c_id}",
                        max_attempts=3,
                        logger=_LOG,
                    )
                worker.set_bot_sender(_send_bot_message)
                await worker.start()
                if owner_id:
                    from app import followups
                    self._followup_task = asyncio.create_task(followups.run(owner_id, worker))
            except Exception as w_exc:
                _LOG.warning("Could not initialize alert queue worker: %s", w_exc)
        except Exception as exc:
            _LOG.exception("Telegram %s startup failed.", mode)
            try:
                await self._cleanup_application()
            except Exception:
                _LOG.exception("Telegram startup cleanup was incomplete.")
            finally:
                with _SERVICE_LOCK:
                    if _ACTIVE_SERVICE is self:
                        _ACTIVE_SERVICE = None
            if isinstance(exc, (TelegramError, TimeoutError, OSError)):
                raise RuntimeError(
                    f"Telegram {mode} startup failed because Telegram is unreachable or rejected the request."
                ) from exc
            raise

    async def stop(self) -> None:
        global _ACTIVE_SERVICE
        task = getattr(self, "_followup_task", None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._followup_task = None
        try:
            from app.telegram_alert_queue import get_alert_queue_worker
            await get_alert_queue_worker().stop()
        except Exception:
            pass
        if self.application is None:
            return
        try:
            await self._cleanup_application()
        finally:
            self._running = False
            self._mode = None
            with _SERVICE_LOCK:
                if _ACTIVE_SERVICE is self:
                    _ACTIVE_SERVICE = None

    async def _cleanup_application(self) -> None:
        application = self.application
        if application is None:
            return
        first_error: Exception | None = None
        if self._polling_started and application.updater is not None:
            try:
                await application.updater.stop()
            except Exception as exc:
                first_error = exc
                _LOG.exception("Could not stop Telegram long polling.")
            finally:
                self._polling_started = False
        if self._polling_task is not None and not self._polling_task.done():
            self._polling_task.cancel()
            try:
                await self._polling_task
            except (asyncio.CancelledError, Exception):
                pass
            self._polling_task = None

        if self._application_started:
            try:
                await application.stop()
            except Exception as exc:
                first_error = first_error or exc
                _LOG.exception("Could not stop Telegram application tasks.")
            finally:
                self._application_started = False
        if self._application_initialized:
            try:
                await application.shutdown()
            except Exception as exc:
                first_error = first_error or exc
                _LOG.exception("Could not shut down Telegram application.")
            finally:
                self._application_initialized = False
        self.application = None
        self._running = False
        if first_error is not None:
            raise RuntimeError("Telegram service shutdown was incomplete.") from first_error

    async def process_webhook(self, body: bytes, secret_token: str | None) -> bool:
        if not self._running or self.application is None:
            raise RuntimeError("Telegram webhook service is unavailable.")
        if self._mode != "webhook":
            raise RuntimeError("Telegram webhook updates are disabled in polling mode.")
        if not hmac.compare_digest(self._webhook_secret, secret_token or ""):
            raise PermissionError("Telegram webhook authentication failed.")
        if not body or len(body) > _MAX_WEBHOOK_BYTES:
            raise ValueError("Telegram webhook payload is empty or too large.")
        try:
            payload = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Telegram webhook payload must be valid JSON.") from exc
        if (
            not isinstance(payload, dict)
            or type(payload.get("update_id")) is not int
            or payload["update_id"] < 0
        ):
            raise ValueError("Telegram webhook payload has no valid update_id.")
        update_id = payload["update_id"]
        async with self._updates_lock:
            if update_id in self._processed_updates:
                return False
            update_lock = self._update_locks.setdefault(update_id, asyncio.Lock())

        async with update_lock:
            try:
                async with self._updates_lock:
                    if update_id in self._processed_updates:
                        return False
                from telegram import Update

                try:
                    update = Update.de_json(payload, self.application.bot)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(
                        "Telegram webhook payload contains an invalid update."
                    ) from exc
                if not self._is_authorized(update):
                    _LOG.warning(
                        "Discarding unauthorized Telegram webhook update %s.",
                        update_id,
                    )
                    async with self._updates_lock:
                        self._remember_update(update_id)
                    return False
                await self.application.process_update(update)
                async with self._updates_lock:
                    self._remember_update(update_id)
                return True
            except Exception:
                _LOG.exception("Telegram webhook update processing failed.")
                raise
            finally:
                async with self._updates_lock:
                    if self._update_locks.get(update_id) is update_lock:
                        self._update_locks.pop(update_id, None)

    def _remember_update(self, update_id: int) -> None:
        self._processed_updates[update_id] = None
        self._processed_updates.move_to_end(update_id)
        while len(self._processed_updates) > _MAX_SEEN_UPDATES:
            self._processed_updates.popitem(last=False)

    async def send_alert(self, message: str) -> None:
        if not self._running or self.application is None:
            raise RuntimeError("Telegram alerts are unavailable because the bot is not running.")
        if not self._alert_chat_ids:
            raise RuntimeError("Set TELEGRAM_ALERT_CHAT_IDS to receive Telegram alerts.")

        from app.telegram_alert_queue import get_alert_queue_worker
        worker = get_alert_queue_worker()

        for chat_id in self._alert_chat_ids:
            try:
                numeric_chat_id = int(chat_id)
            except (ValueError, TypeError):
                numeric_chat_id = 0

            try:
                await send_telegram_with_retry(
                    lambda: self.application.bot.send_message(chat_id=chat_id, text=message),
                    description=f"alert delivery to {chat_id}",
                    max_attempts=3,
                    logger=_LOG,
                )
                _LOG.info("Telegram alert sent successfully to chat_id=%s.", chat_id)
            except Exception as exc:
                # Queue to durable retry worker only if immediate delivery failed,
                # avoiding duplicate sends when the background worker wakes immediately.
                if numeric_chat_id:
                    try:
                        worker.enqueue(chat_id=numeric_chat_id, message=message)
                    except Exception:
                        pass
                _LOG.error(
                    "Telegram alert delivery failed for chat_id=%s (%s): %s",
                    chat_id,
                    type(exc).__name__,
                    redact_secrets(str(exc)),
                )
                raise


async def send_telegram_alert(message: str) -> None:
    if _ACTIVE_SERVICE is None:
        raise RuntimeError("Telegram alerts are unavailable because the bot is not running.")
    await _ACTIVE_SERVICE.send_alert(message)
