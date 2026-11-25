"""
NTgCalls Adapter for F.R.I.D.A.Y. Telegram MTProto User Account Private 1-on-1 Voice Calling.

Encapsulates the native NTgCalls 3.x C++ WebRTC media engine:
- Private 1-on-1 P2P call allocation: create_p2p_call, connect_p2p.
- Diffie-Hellman cryptographic exchange: init_exchange, exchange_keys.
- WebRTC external 48 kHz mono PCM frame transmission & reception.
- WebRTC signaling data exchange with Telegram MTProto layer.
- Thread-safe callback dispatching and error handling.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any, Callable

_LOG = logging.getLogger("friday.telegram_voice.ntgcalls_adapter")

try:
    import ntgcalls

    _NTGCALLS_AVAILABLE = True
except ImportError:
    ntgcalls = None  # type: ignore[assignment]
    _NTGCALLS_AVAILABLE = False


class NTgCallsAdapter:
    """
    Adapter bridging F.R.I.D.A.Y. call manager to the native ntgcalls C++ engine.
    Safe against missing native dependencies (graceful degradation with is_available=False).
    """

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._client: Any | None = None
        self._is_initialized = False
        self._frame_data: Any | None = None
        self._loop: asyncio.AbstractEventLoop | None = loop
        self._configured_stream_users: set[int] = set()

        # Registered external callbacks
        self._on_connection_change_handlers: list[Callable[[int, str], Any]] = []
        self._on_signaling_handlers: list[Callable[[int, bytes], Any]] = []
        self._on_audio_frame_handlers: list[Callable[[int, bytes], Any]] = []

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """The captured asyncio event loop for thread-safe callback dispatching."""
        return self._loop

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Update or assign the asyncio event loop."""
        self._loop = loop

    @property
    def is_available(self) -> bool:
        """True if the native ntgcalls binary module is imported successfully."""
        return _NTGCALLS_AVAILABLE

    @property
    def is_initialized(self) -> bool:
        """True if the NTgCalls client instance is active."""
        return self._is_initialized and self._client is not None

    def register_connection_handler(self, handler: Callable[[int, str], Any]) -> None:
        self._on_connection_change_handlers.append(handler)

    def register_signaling_handler(self, handler: Callable[[int, bytes], Any]) -> None:
        self._on_signaling_handlers.append(handler)

    def register_audio_frame_handler(self, handler: Callable[[int, bytes], Any]) -> None:
        self._on_audio_frame_handlers.append(handler)

    def initialize(self, loop: asyncio.AbstractEventLoop | None = None) -> bool:
        """
        Initialize the underlying NTgCalls instance and wire native event listeners.
        Captures and retains the running asyncio event loop for cross-thread callbacks.
        Returns False if native dependency is missing or initialization fails.
        """
        if loop is not None:
            self._loop = loop
        elif self._loop is None or self._loop.is_closed():
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

        if not _NTGCALLS_AVAILABLE:
            _LOG.warning("Native ntgcalls is not available. VoIP calls cannot be started.")
            return False

        if self._is_initialized and self._client is not None:
            return True

        try:
            self._client = ntgcalls.NTgCalls()
            self._frame_data = ntgcalls.FrameData()

            # Wire native C++ callbacks to internal dispatchers
            self._client.on_connection_change(self._handle_native_connection_change)
            self._client.on_signaling_data(self._handle_native_signaling_data)
            self._client.on_frames(self._handle_native_frames)

            self._is_initialized = True
            _LOG.info("NTgCallsAdapter successfully initialized with native engine.")
            return True
        except Exception as exc:
            _LOG.error("Failed to initialize NTgCalls client: %s", exc, exc_info=True)
            self._client = None
            self._is_initialized = False
            return False

    async def create_p2p_call(self, user_id: int) -> bool:
        """
        Allocate a P2P call session and asynchronously configure 48 kHz mono external capture & playback streams.
        Both CAPTURE and PLAYBACK set_stream_sources() Futures are properly awaited and errors handled.
        """
        if not self.is_initialized or self._client is None:
            return False

        try:
            self._client.create_p2p_call(user_id)
            _LOG.info("Created NTgCalls P2P call context for user_id=%d", user_id)
        except Exception as exc:
            _LOG.error("Failed to create NTgCalls P2P call for user_id=%d: %s", user_id, exc, exc_info=True)
            return False

        return await self.setup_audio_streams(user_id)

    async def setup_audio_streams(self, user_id: int) -> bool:
        """
        Configure and await both CAPTURE and PLAYBACK external 48 kHz mono PCM stream sources.
        Guarantees that each stream is configured exactly once per call and all Futures are awaited.
        If stream setup fails, reports the exact error and prevents the call from being audio-ready.
        """
        if not self.is_initialized or self._client is None:
            return False

        if user_id in self._configured_stream_users:
            _LOG.debug("Stream sources already configured for user_id=%d; skipping duplicate setup.", user_id)
            return True

        try:
            # 1. Configure external capture stream (48 kHz, mono) for external PCM frame injection
            _LOG.info("Configuring CAPTURE stream sources for user_id=%d (EXTERNAL 48kHz mono)", user_id)
            ad_capture = ntgcalls.AudioDescription(
                media_source=ntgcalls.MediaSource.EXTERNAL,
                sample_rate=48000,
                channel_count=1,
                input="",
                keep_open=True,
            )
            md_capture = ntgcalls.MediaDescription(
                microphone=ad_capture,
                speaker=None,
                camera=None,
                screen=None,
            )
            fut_cap = self._client.set_stream_sources(user_id, ntgcalls.StreamMode.CAPTURE, md_capture)
            if asyncio.isfuture(fut_cap) or asyncio.iscoroutine(fut_cap):
                await fut_cap
            _LOG.info("CAPTURE stream sources successfully configured for user_id=%d", user_id)

            # 2. Configure external playback stream (48 kHz, mono) for receiving decoded caller PCM frames.
            # In NTgCalls 3.0.7, incoming WebRTC peer audio is delivered to the playback microphone input device.
            # Configuring microphone=ad_playback initializes the native incoming audio sink; speaker= is not used.
            _LOG.info("Configuring PLAYBACK stream sources for user_id=%d (EXTERNAL 48kHz mono on microphone device)", user_id)
            ad_playback = ntgcalls.AudioDescription(
                media_source=ntgcalls.MediaSource.EXTERNAL,
                sample_rate=48000,
                channel_count=1,
                input="",
                keep_open=True,
            )
            md_playback = ntgcalls.MediaDescription(
                microphone=ad_playback,
                speaker=None,
                camera=None,
                screen=None,
            )
            fut_play = self._client.set_stream_sources(user_id, ntgcalls.StreamMode.PLAYBACK, md_playback)
            if asyncio.isfuture(fut_play) or asyncio.iscoroutine(fut_play):
                await fut_play
            _LOG.info("PLAYBACK stream sources successfully configured for user_id=%d", user_id)

            self._configured_stream_users.add(user_id)
            return True
        except Exception as exc:
            _LOG.error("Failed to configure stream sources for user_id=%d: %s", user_id, exc, exc_info=True)
            return False

    def init_exchange(
        self,
        user_id: int,
        g: int,
        p: bytes,
        random_bytes: bytes,
        g_a_hash: bytes | None = None,
    ) -> Any:
        """
        Execute Diffie-Hellman initialization in NTgCalls.
        For inbound call (g_a_hash provided): returns public key g_b.
        For outbound call (g_a_hash is None): returns g_a_hash (32 bytes).
        """
        if not self.is_initialized:
            raise RuntimeError("NTgCallsAdapter is not initialized.")

        dh_config = ntgcalls.DhConfig(g=g, p=p, random=random_bytes)
        return self._client.init_exchange(user_id, dh_config, g_a_hash)

    def exchange_keys(self, user_id: int, g_a_or_b: bytes, fingerprint: int) -> Any:
        """
        Finalize Diffie-Hellman key exchange with peer public key and key fingerprint.
        """
        if not self.is_initialized:
            raise RuntimeError("NTgCallsAdapter is not initialized.")

        return self._client.exchange_keys(user_id, g_a_or_b, fingerprint)

    def connect_p2p(
        self,
        user_id: int,
        servers: list[Any],
        p2p_allowed: bool = True,
        custom_parameters: str | None = None,
        versions: list[str] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
    ) -> bool:
        """
        Connect the WebRTC P2P media transport using reflector/STUN/TURN endpoints.
        """
        if not self.is_initialized:
            return False

        try:
            rtc_servers = []
            for s in servers:
                if isinstance(s, ntgcalls.RTCServer):
                    rtc_servers.append(s)
                else:
                    # Map from Telethon PhoneConnection or dictionary
                    rtc_servers.append(
                        ntgcalls.RTCServer(
                            id=getattr(s, "id", 0),
                            ipv4=getattr(s, "ip", getattr(s, "ipv4", "0.0.0.0")),
                            ipv6=getattr(s, "ipv6", ""),
                            port=getattr(s, "port", 0),
                            username=getattr(s, "username", None),
                            password=getattr(s, "password", None),
                            turn=getattr(s, "turn", False),
                            stun=getattr(s, "stun", False),
                            tcp=getattr(s, "tcp", False),
                            peer_tag=getattr(s, "peer_tag", None),
                        )
                    )

            if versions:
                proto_versions = list(versions)
            elif hasattr(self._client, "get_protocol"):
                try:
                    proto_versions = list(self._client.get_protocol().library_versions)
                except Exception:
                    proto_versions = ["13.0.0", "12.0.0", "9.0.0", "8.0.0"]
            else:
                proto_versions = ["13.0.0", "12.0.0", "9.0.0", "8.0.0"]

            fut = self._client.connect_p2p(
                user_id,
                rtc_servers,
                proto_versions,
                p2p_allowed,
                custom_parameters,
            )
            if asyncio.iscoroutine(fut):
                self._schedule_coroutine(fut)
            elif hasattr(fut, "add_done_callback"):
                def _on_conn_done(f: Any) -> None:
                    try:
                        if hasattr(f, "cancelled") and f.cancelled():
                            return
                        f.result()
                    except Exception as err:
                        is_not_found = (
                            (_NTGCALLS_AVAILABLE and isinstance(err, ntgcalls.ConnectionNotFound))
                            or err.__class__.__name__ == "ConnectionNotFound"
                        )
                        if is_not_found:
                            _LOG.debug("NTgCalls connect_p2p connection not found / closed for user_id=%d", user_id)
                        else:
                            _LOG.error("NTgCalls connect_p2p async error for user_id=%d: %s", user_id, err)
                            if on_error:
                                try:
                                    res = on_error(err)
                                    if asyncio.iscoroutine(res):
                                        self._schedule_coroutine(res)
                                except Exception as cb_exc:
                                    _LOG.error("Error invoking connect_p2p on_error: %s", cb_exc)
                fut.add_done_callback(_on_conn_done)

            _LOG.info("NTgCalls connect_p2p triggered for user_id=%d", user_id)
            return True
        except Exception as exc:
            _LOG.error("Failed to connect NTgCalls P2P for user_id=%d: %s", user_id, exc)
            return False

    def send_signaling_data(self, user_id: int, data: bytes) -> bool:
        """Pass incoming MTProto signaling data into the native NTgCalls engine."""
        if not self.is_initialized:
            return False
        try:
            self._client.send_signaling_data(user_id, data)
            return True
        except Exception as exc:
            is_not_found = (
                (_NTGCALLS_AVAILABLE and isinstance(exc, ntgcalls.ConnectionNotFound))
                or exc.__class__.__name__ == "ConnectionNotFound"
            )
            if is_not_found:
                _LOG.debug("NTgCalls send_signaling_data: connection not found for user_id=%d", user_id)
            else:
                _LOG.error("Error sending signaling data to NTgCalls for user_id=%d: %s", user_id, exc)
            return False

    def send_audio_frame(self, user_id: int, pcm_48k_frame: bytes) -> bool:
        """
        Push 20 ms of 48 kHz mono 16-bit PCM (1,920 bytes) to the Telegram caller.
        Splits each 20 ms (1,920-byte) frame into two 10 ms (960-byte) WebRTC native sub-frames
        because NTgCalls 3.0.7's ExternalAudio capture expects 10 ms frames per send_external_frame call.
        """
        if not self.is_initialized or len(pcm_48k_frame) != 1920 or self._client is None:
            return False
        try:
            # Split 1920-byte 20ms frame into two 960-byte 10ms sub-frames (480 samples each @ 48 kHz)
            for offset in (0, 960):
                sub_frame = pcm_48k_frame[offset : offset + 960]
                fut = self._client.send_external_frame(
                    user_id,
                    ntgcalls.StreamDevice.MICROPHONE,
                    sub_frame,
                    self._frame_data,
                )
                if asyncio.iscoroutine(fut):
                    self._schedule_coroutine(fut)
                elif hasattr(fut, "add_done_callback"):
                    def _on_frame_done(f: Any) -> None:
                        try:
                            if not (hasattr(f, "cancelled") and f.cancelled()):
                                f.result()
                        except Exception as exc:
                            _LOG.debug("Error in async send_external_frame result for user_id=%d: %s", user_id, exc)
                    fut.add_done_callback(_on_frame_done)
            return True
        except Exception as exc:
            is_not_found = (
                (_NTGCALLS_AVAILABLE and isinstance(exc, ntgcalls.ConnectionNotFound))
                or exc.__class__.__name__ == "ConnectionNotFound"
            )
            if is_not_found:
                _LOG.debug("NTgCalls send_audio_frame: connection not found for user_id=%d", user_id)
            else:
                _LOG.debug("Error sending audio frame to user_id=%d: %s", user_id, exc)
            return False

    async def stop_call(
        self,
        user_id: int,
        stop_timeout: float = 2.0,
        calls_timeout: float = 1.0,
    ) -> bool:
        """
        Terminate call session in NTgCalls and release media tracks.
        Awaits client.stop(user_id) and verifies absence in await client.calls().
        Uses independent bounded timeouts for stop and calls verification.
        Returns False on timeout, error, or if user remains in client.calls().
        """
        if not self.is_initialized or self._client is None:
            return True

        self._configured_stream_users.discard(user_id)

        # Phase 1: Bounded wait for native stop Future
        try:
            stop_res = self._client.stop(user_id)
            if asyncio.iscoroutine(stop_res) or asyncio.isfuture(stop_res):
                await asyncio.wait_for(asyncio.shield(stop_res), timeout=stop_timeout)
        except asyncio.TimeoutError:
            _LOG.error("NTgCalls stop timed out after %.1fs for user_id=%d", stop_timeout, user_id)
            return False
        except Exception as exc:
            if "ConnectionNotFound" not in type(exc).__name__:
                _LOG.error("NTgCalls stop error for user_id=%d: %s", user_id, exc)
            else:
                _LOG.debug("NTgCalls call for user_id=%d already stopped or not found.", user_id)
            return False

        # Phase 2: Bounded wait for native client.calls() verification
        try:
            if hasattr(self._client, "calls"):
                calls_res = self._client.calls()
                if asyncio.iscoroutine(calls_res) or asyncio.isfuture(calls_res):
                    calls_map = await asyncio.wait_for(asyncio.shield(calls_res), timeout=calls_timeout)
                else:
                    calls_map = calls_res

                if isinstance(calls_map, dict) and user_id in calls_map:
                    _LOG.error("NTgCalls user_id=%d still registered in client.calls() after stop", user_id)
                    return False
        except asyncio.TimeoutError:
            _LOG.error("NTgCalls client.calls() verification timed out after %.1fs for user_id=%d", calls_timeout, user_id)
            return False
        except Exception as exc:
            _LOG.warning("Failed to verify client.calls() for user_id=%d: %s", user_id, exc)
            return False

        _LOG.info("Stopped NTgCalls call for user_id=%d", user_id)
        return True

    def get_call_state(self, user_id: int) -> str:
        """
        Return the current connection state of the call.
        Returns 'CLOSED' gracefully if connection is not found.
        """
        if not self.is_initialized:
            return "UNINITIALIZED"
        try:
            st = self._client.get_state(user_id)
            return getattr(st, "name", str(st))
        except Exception as exc:
            is_not_found = (
                (_NTGCALLS_AVAILABLE and isinstance(exc, ntgcalls.ConnectionNotFound))
                or exc.__class__.__name__ == "ConnectionNotFound"
            )
            if is_not_found:
                _LOG.debug("NTgCalls get_state: call for user_id=%d not found or closed.", user_id)
            return "CLOSED"

    async def is_call_active(self, user_id: int) -> bool:
        """
        Check if native NTgCalls engine currently has an active call or configured streams for user_id.
        Safe against uninitialized adapter.
        """
        if not self.is_initialized or self._client is None:
            return False
        if user_id in self._configured_stream_users:
            return True
        if hasattr(self._client, "calls"):
            try:
                calls_res = self._client.calls()
                if asyncio.iscoroutine(calls_res) or asyncio.isfuture(calls_res):
                    calls_map = await calls_res
                else:
                    calls_map = calls_res
                if isinstance(calls_map, dict) and user_id in calls_map:
                    return True
            except Exception:
                pass
        try:
            st_res = self._client.get_state(user_id)
            if asyncio.iscoroutine(st_res) or asyncio.isfuture(st_res):
                st = await st_res
            else:
                st = st_res
            state_name = getattr(st, "name", str(st)).upper()
            if state_name not in ("CLOSED", "UNINITIALIZED", "NONE", "UNKNOWN"):
                return True
        except Exception:
            pass
        return False

    def get_protocol(self) -> Any:
        """
        Return the native PhoneCallProtocol parameters supported by NTgCalls.
        Returns None if not initialized or get_protocol is unsupported.
        """
        if self._client is not None and hasattr(self._client, "get_protocol"):
            try:
                return self._client.get_protocol()
            except Exception as exc:
                _LOG.debug("Error getting protocol from NTgCalls: %s", exc)
        return None

    def close(self) -> None:
        """Tear down all native call resources."""
        self._is_initialized = False
        self._client = None
        self._frame_data = None
        self._loop = None
        self._configured_stream_users.clear()
        self._on_connection_change_handlers.clear()
        self._on_signaling_handlers.clear()
        self._on_audio_frame_handlers.clear()

    # --- Cross-Thread Coroutine Dispatcher ---

    def _schedule_coroutine(
        self, coro: Any
    ) -> concurrent.futures.Future[Any] | asyncio.Task[Any] | None:
        """
        Schedule a coroutine onto the captured asyncio event loop in a thread-safe manner.
        Handles calls originating from the event loop thread, background worker threads, or C++ native threads.
        If loop is closed, not running, or None, closes the coroutine and logs a warning.
        """
        if not asyncio.iscoroutine(coro):
            return None

        loop = self._loop
        if loop is None or loop.is_closed() or not loop.is_running():
            coro.close()
            _LOG.warning("Cannot schedule coroutine in NTgCallsAdapter: event loop is closed, not running, or None")
            return None

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            task = loop.create_task(coro)
            task.add_done_callback(self._on_task_done)
            return task
        else:
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                fut.add_done_callback(self._on_future_done)
                return fut
            except RuntimeError as exc:
                coro.close()
                _LOG.warning("Failed to schedule coroutine thread-safe in NTgCallsAdapter: %s", exc)
                return None

    @staticmethod
    def _on_future_done(f: concurrent.futures.Future[Any]) -> None:
        try:
            if not f.cancelled():
                f.result()
        except Exception as exc:
            _LOG.error("Async callback execution error (thread-safe future): %s", exc)

    @staticmethod
    def _on_task_done(t: asyncio.Task[Any]) -> None:
        try:
            if not t.cancelled():
                t.result()
        except Exception as exc:
            _LOG.error("Async callback execution error (asyncio task): %s", exc)

    # --- Native Callback Dispatchers ---

    def _handle_native_connection_change(self, user_id: int, info: Any) -> None:
        state_str = getattr(getattr(info, "state", info), "name", str(info))
        _LOG.info("NTgCalls connection change: user_id=%d state=%s", user_id, state_str)
        for h in list(self._on_connection_change_handlers):
            try:
                res = h(user_id, state_str)
                if asyncio.iscoroutine(res):
                    self._schedule_coroutine(res)
            except Exception as exc:
                _LOG.error("Error in connection change handler: %s", exc)

    def _handle_native_signaling_data(self, user_id: int, data: bytes) -> None:
        for h in list(self._on_signaling_handlers):
            try:
                res = h(user_id, data)
                if asyncio.iscoroutine(res):
                    self._schedule_coroutine(res)
            except Exception as exc:
                _LOG.error("Error in signaling data handler: %s", exc)

    def _handle_native_frames(self, user_id: int, mode: Any, device: Any, frames: list[Any]) -> None:
        mode_str = getattr(mode, "name", str(mode))
        device_str = getattr(device, "name", str(device))
        total_bytes = sum(len(getattr(f, "data", b"")) for f in frames)
        _LOG.debug(
            "NTgCalls native on_frames: user_id=%d, mode=%s, device=%s, count=%d, bytes=%d",
            user_id,
            mode_str,
            device_str,
            len(frames),
            total_bytes,
        )
        for f in frames:
            data = getattr(f, "data", None)
            if data and isinstance(data, (bytes, bytearray)):
                frame_bytes = bytes(data)
                for h in list(self._on_audio_frame_handlers):
                    try:
                        res = h(user_id, frame_bytes)
                        if asyncio.iscoroutine(res):
                            self._schedule_coroutine(res)
                    except Exception as exc:
                        _LOG.error("Error in audio frame handler for user_id=%d: %s", user_id, exc, exc_info=True)
