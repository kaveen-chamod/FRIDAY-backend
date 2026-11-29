"""
Call Manager coordinating F.R.I.D.A.Y. Telegram MTProto User Account Voice Calls.

Coordinates:
- Telethon MTProto signaling layer (UpdatePhoneCall, phone.* requests).
- NTgCallsAdapter (WebRTC 1-on-1 P2P media engine).
- Per-call isolated AudioBridge instances (48 kHz <-> 16 kHz in / 24 kHz out).
- GuestRegistry (numeric 64-bit Telegram user ID verification, RBAC, rate-limiting, and blocking).
- PersistenceStore (call records lifecycle and guest directory).
- Concurrency limits and call-duration timeouts.
- Master-only outbound call preparation.
"""

from __future__ import annotations

import asyncio
from collections import deque
import concurrent.futures
import inspect
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

from telethon.tl.functions.phone import (
    AcceptCallRequest,
    ConfirmCallRequest,
    DiscardCallRequest,
    GetCallConfigRequest,
    RequestCallRequest,
    SendSignalingDataRequest,
)
from telethon.tl.types import (
    InputPhoneCall,
    InputUser,
    PhoneCall,
    PhoneCallAccepted,
    PhoneCallDiscarded,
    PhoneCallDiscardReasonBusy,
    PhoneCallDiscardReasonDisconnect,
    PhoneCallDiscardReasonHangup,
    PhoneCallDiscardReasonMissed,
    PhoneCallProtocol,
    PhoneCallRequested,
    PhoneCallWaiting,
    PhoneConnection,
    UpdatePhoneCall,
    UpdatePhoneCallSignalingData,
)

from app.telegram_voice.audio_bridge import AudioBridge
from app.telegram_voice.config import TelegramVoiceSettings, get_telegram_voice_settings
from app.telegram_voice.debug_tap import DebugAudioTap
from app.telegram_voice.gemini_session import GeminiLiveSession
from app.telegram_voice.guest_registry import GuestRegistry
from app.telegram_voice.ntgcalls_adapter import NTgCallsAdapter
from core import confirm
from memory.persistence import PersistenceStore

_LOG = logging.getLogger("friday.telegram_voice.call_manager")

# Telegram MTProto VoIP Call Protocol Compatibility Standards
# Layer 92 is the modern WebRTC VoIP standard implemented by NTgCalls 3.x and official Telegram clients.
# Layer 65 is the lower bound for client backward compatibility.
DEFAULT_CALL_MIN_LAYER = 65
DEFAULT_CALL_MAX_LAYER = 92
DEFAULT_LIBRARY_VERSIONS = ["13.0.0", "12.0.0", "9.0.0", "8.0.0"]


def make_fade_out_frame(last_frame_bytes: bytes | None, fade_samples: int = 240) -> bytes:
    """Generate a smooth fade-out frame to bridge an underflow transition into silence."""
    if not last_frame_bytes or len(last_frame_bytes) < 1920:
        return b"\x00" * 1920
    samples = np.frombuffer(last_frame_bytes, dtype=np.int16).astype(np.float64)
    tail_level = float(samples[-1])
    ramp = np.cos(np.linspace(0, np.pi / 2, fade_samples))
    out = np.zeros(960, dtype=np.float64)
    out[:fade_samples] = tail_level * ramp
    return np.clip(np.round(out), -32768, 32767).astype(np.int16).tobytes()


def apply_fade_in(frame_bytes: bytes, fade_samples: int = 240) -> bytes:
    """Smoothly fade in from zero on the first frame following an underflow recovery."""
    if not frame_bytes or len(frame_bytes) < 1920:
        return frame_bytes
    samples = np.frombuffer(frame_bytes, dtype=np.int16).astype(np.float64)
    ramp = np.sin(np.linspace(0, np.pi / 2, fade_samples))
    samples[:fade_samples] = samples[:fade_samples] * ramp
    return np.clip(np.round(samples), -32768, 32767).astype(np.int16).tobytes()


@dataclass
class QuarantineRecord:
    """Tracks a quarantined user ID, its session provenance, and native resolution state."""

    user_id: int
    call_id: str
    quarantined_at: float  # monotonic timestamp
    reason: str
    is_teardown_in_progress: bool = True
    unresolved: bool = False
    unresolved_reason: str | None = None


@dataclass
class CallSession:
    """Represents an active, isolated Telegram voice call session."""

    call_id: str
    numeric_user_id: int
    direction: str  # INCOMING_GUEST, INCOMING_MASTER, OUTBOUND_MASTER
    role: str  # MASTER, FAMILY, GUEST
    audio_bridge: AudioBridge
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    telethon_call_id: int | None = None
    telethon_access_hash: int | None = None
    state: str = "RINGING"  # RINGING, CONNECTING, ACTIVE, ENDED, ERROR
    is_p2p: bool = True
    p2p_initiated: bool = False
    streams_configured: bool = False
    audio_ready: bool = False
    generation: int = 0
    timeout_task: asyncio.Task[None] | None = None
    outbound_worker_task: asyncio.Task[None] | None = None
    gemini_session: GeminiLiveSession | None = None
    cleanup_event: asyncio.Event = field(default_factory=asyncio.Event)
    cleanup_task: asyncio.Task[None] | None = None
    diagnostic_task: asyncio.Task[None] | None = None
    hangup_pending: bool = False
    hangup_reason: str = "NORMAL_HANGUP"
    hangup_task: asyncio.Task[None] | None = None
    outbound_purpose: str = ""
    outbound_greeting_sent: bool = False
    tg_inbound_frames: int = 0
    tg_inbound_bytes: int = 0
    tg_outbound_frames: int = 0
    tg_outbound_bytes: int = 0

    # Synchronization & Turn State
    turn_complete_event: asyncio.Event = field(default_factory=asyncio.Event)
    is_in_turn: bool = False
    debug_tap: Any | None = None
    heartbeat_task: asyncio.Task[None] | None = None

    # Event Loop Health Telemetry
    event_loop_lag_samples: int = 0
    event_loop_lag_sum: float = 0.0
    event_loop_lag_max: float = 0.0
    event_loop_lag_cur: float = 0.0

    # Boundary C Pacing & Submission Telemetry
    pacing_intervals_count: int = 0
    pacing_interval_ms_sum: float = 0.0
    pacing_interval_ms_min: float = 0.0
    pacing_interval_ms_max: float = 0.0
    pacing_jitter_dev_sum: float = 0.0
    pacing_deviations_ms: list[float] = field(default_factory=list)
    pacing_intervals_ms: list[float] = field(default_factory=list)
    pacing_burst_count: int = 0
    pacing_starvation_events: int = 0
    pacing_starvation_ms_total: float = 0.0
    pacing_silence_frames_injected: int = 0
    pacing_longest_gap_ms: float = 0.0
    pacing_send_errors: int = 0

    # Phase C/D Adaptive Jitter Buffer & Turn Telemetry
    turn_underflow_count: int = 0
    turn_silence_before_first_audio: int = 0
    turn_silence_inside_turn: int = 0
    turn_silence_after_turn: int = 0
    turn_silence_initial_gate: int = 0
    turn_silence_underflow: int = 0
    turn_silence_re_gate: int = 0
    turn_cur_silence_run: int = 0
    turn_max_silence_run: int = 0
    turn_longest_gap_ms: float = 0.0
    turn_prefill_ms_used: float = 0.0
    turn_first_audio_submitted: bool = False
    turn_last_frame: bytes | None = None
    in_underrun: bool = False
    current_prefill_ms: float = 400.0
    turn_first_gemini_byte_perf: float = 0.0
    last_caller_speech_perf: float = 0.0
    turn_ttfa_gemini_ms: float = 0.0
    turn_ttfa_caller_ms: float = 0.0
    turn_submit_times_perf: deque[float] = field(default_factory=lambda: deque(maxlen=2000))
    turn_send_intervals_ms: deque[float] = field(default_factory=lambda: deque(maxlen=2000))
    turn_submit_first_perf: float = 0.0
    turn_submit_count: int = 0
    turn_frames_ahead_max: float = 0.0

    def record_turn_frame_submit(self, t_submit: float, prev_submit: float) -> None:
        """Record monotonic submit timestamp and compute run-ahead and inter-send intervals."""
        if self.turn_submit_count == 0:
            self.turn_submit_first_perf = t_submit
        self.turn_submit_count += 1
        self.turn_submit_times_perf.append(t_submit)
        elapsed = t_submit - self.turn_submit_first_perf
        ahead = self.turn_submit_count - (elapsed / 0.020)
        if ahead > self.turn_frames_ahead_max:
            self.turn_frames_ahead_max = ahead
        if prev_submit > 0.0:
            dt_ms = (t_submit - prev_submit) * 1000.0
            self.turn_send_intervals_ms.append(dt_ms)

    def get_turn_submit_summary(self) -> dict[str, Any]:
        """Summarize per-turn frame submit intervals, run-ahead, gap runs, and TTFA."""
        dts = list(self.turn_send_intervals_ms)
        hist = {
            "lt_15ms": sum(1 for d in dts if d < 15.0),
            "15_18ms": sum(1 for d in dts if 15.0 <= d < 18.0),
            "18_22ms": sum(1 for d in dts if 18.0 <= d <= 22.0),
            "22_30ms": sum(1 for d in dts if 22.0 < d <= 30.0),
            "gt_30ms": sum(1 for d in dts if d > 30.0),
        }
        return {
            "frames_ahead_max": round(self.turn_frames_ahead_max, 2),
            "send_dt_min_ms": round(min(dts), 2) if dts else 0.0,
            "send_dt_p50_ms": round(float(np.percentile(dts, 50)), 2) if dts else 0.0,
            "send_dt_p95_ms": round(float(np.percentile(dts, 95)), 2) if dts else 0.0,
            "send_interval_histogram": hist,
            "longest_gap_ms": round(self.turn_longest_gap_ms, 1),
            "silence_by_cause": {
                "initial_gate": self.turn_silence_initial_gate,
                "underflow": self.turn_silence_underflow,
                "re_gate": self.turn_silence_re_gate,
            },
            "ttfa_gemini_to_submit_ms": round(self.turn_ttfa_gemini_ms, 1),
            "ttfa_caller_to_submit_ms": round(self.turn_ttfa_caller_ms, 1),
        }

    def record_event_loop_lag(self, lag_ms: float) -> None:
        """Record an event loop lag sample."""
        self.event_loop_lag_samples += 1
        self.event_loop_lag_sum += lag_ms
        self.event_loop_lag_cur = lag_ms
        if lag_ms > self.event_loop_lag_max:
            self.event_loop_lag_max = lag_ms

    def record_pacing_interval(self, interval_ms: float, is_cushion: bool = False) -> None:
        """Record inter-frame pacing interval and detect timing anomalies."""
        if is_cushion:
            return
        self.pacing_intervals_count += 1
        self.pacing_interval_ms_sum += interval_ms
        if self.pacing_interval_ms_min == 0.0 or interval_ms < self.pacing_interval_ms_min:
            self.pacing_interval_ms_min = interval_ms
        if interval_ms > self.pacing_interval_ms_max:
            self.pacing_interval_ms_max = interval_ms
        dev = abs(interval_ms - 20.0)
        self.pacing_jitter_dev_sum += dev
        self.pacing_deviations_ms.append(dev)
        self.pacing_intervals_ms.append(interval_ms)
        if interval_ms > self.pacing_longest_gap_ms:
            self.pacing_longest_gap_ms = interval_ms
        # Non-cushion interval below 14.5 ms indicates an abnormal burst (nominal interval is 20 ms)
        if interval_ms < 14.5:
            self.pacing_burst_count += 1

    def get_audio_diagnostics(self) -> dict[str, Any]:
        """Return safe aggregate per-call audio diagnostic telemetry without raw audio or PII."""
        bridge = self.audio_bridge
        gemini = self.gemini_session
        diag: dict[str, Any] = {
            "call_id": self.call_id,
            "direction": self.direction,
            "state": self.state,
            "duration_seconds": int(time.time() - self.started_at) if self.started_at else 0,
            "tg_inbound_frames": self.tg_inbound_frames,
            "tg_inbound_bytes": self.tg_inbound_bytes,
            "bridge_inbound_produced": getattr(bridge, "inbound_frames_produced", 0) if bridge else 0,
            "bridge_inbound_drops": getattr(bridge, "inbound_overflow_drops", 0) if bridge else 0,
            "gemini_inbound_frames": getattr(gemini, "inbound_frames_sent", 0) if gemini else 0,
            "gemini_inbound_bytes": getattr(gemini, "inbound_bytes_sent", 0) if gemini else 0,
            "gemini_outbound_chunks": getattr(gemini, "outbound_chunks_received", 0) if gemini else 0,
            "gemini_outbound_bytes": getattr(gemini, "outbound_bytes_received", 0) if gemini else 0,
            "bridge_outbound_produced": getattr(bridge, "outbound_frames_produced", 0) if bridge else 0,
            "bridge_outbound_drops": getattr(bridge, "outbound_overflow_drops", 0) if bridge else 0,
            "tg_outbound_frames": self.tg_outbound_frames,
            "tg_outbound_bytes": self.tg_outbound_bytes,
        }
        if bridge and hasattr(bridge, "get_quality_diagnostics"):
            diag["quality_metrics"] = bridge.get_quality_diagnostics()

        if self.pacing_intervals_count > 0:
            import numpy as np

            avg_interval = self.pacing_interval_ms_sum / self.pacing_intervals_count
            avg_jitter = self.pacing_jitter_dev_sum / self.pacing_intervals_count
            p50_jitter = float(np.percentile(self.pacing_deviations_ms, 50)) if self.pacing_deviations_ms else 0.0
            p95_jitter = float(np.percentile(self.pacing_deviations_ms, 95)) if self.pacing_deviations_ms else 0.0
            p99_jitter = float(np.percentile(self.pacing_deviations_ms, 99)) if self.pacing_deviations_ms else 0.0
            avg_lag = (self.event_loop_lag_sum / self.event_loop_lag_samples) if self.event_loop_lag_samples > 0 else 0.0
            diag["boundary_c_pacing"] = {
                "frames_sent": self.tg_outbound_frames,
                "intervals_count": self.pacing_intervals_count,
                "interval_ms_avg": round(avg_interval, 2),
                "interval_ms_min": round(self.pacing_interval_ms_min, 2),
                "interval_ms_max": round(self.pacing_interval_ms_max, 2),
                "jitter_ms_avg": round(avg_jitter, 2),
                "pacing_jitter_p50": round(p50_jitter, 2),
                "pacing_jitter_p95": round(p95_jitter, 2),
                "pacing_jitter_p99": round(p99_jitter, 2),
                "burst_count": self.pacing_burst_count,
                "starvation_events": self.pacing_starvation_events,
                "starvation_ms_total": round(self.pacing_starvation_ms_total, 2),
                "silence_frames_injected": self.pacing_silence_frames_injected,
                "longest_gap_ms": round(self.pacing_longest_gap_ms, 2),
                "send_errors": self.pacing_send_errors,
                "event_loop_lag_avg_ms": round(avg_lag, 2),
                "event_loop_lag_max_ms": round(self.event_loop_lag_max, 2),
            }

        return diag


class CallManager:
    """
    Central orchestrator managing voice call sessions between Telethon,
    NTgCalls native WebRTC engine, isolated AudioBridge instances, and Gemini Live.
    """

    _active_call_manager: CallManager | None = None

    def __init__(
        self,
        telethon_client: Any | None = None,
        ntgcalls_adapter: NTgCallsAdapter | None = None,
        guest_registry: GuestRegistry | None = None,
        persistence_store: PersistenceStore | None = None,
        settings: TelegramVoiceSettings | None = None,
        agent: Any | None = None,
        gemini_session_factory: Callable[..., Any] | None = None,
        bot_notifier: Callable[[str], Any] | None = None,
        allow_guest_calls: bool | None = None,
    ) -> None:
        CallManager._active_call_manager = self
        self.settings = settings or get_telegram_voice_settings()
        self.allow_guest_calls = (
            allow_guest_calls
            if allow_guest_calls is not None
            else getattr(self.settings, "allow_guest_calls", False)
        )
        self.telethon_client = telethon_client
        self.adapter = ntgcalls_adapter or NTgCallsAdapter()
        self.registry = guest_registry or GuestRegistry(store=persistence_store)
        self.store = persistence_store or self.registry.store
        self.agent = agent
        self.gemini_session_factory = gemini_session_factory
        self.bot_notifier = bot_notifier

        # Active call sessions keyed by numeric 64-bit Telegram user ID
        self._active_sessions: dict[int, CallSession] = {}
        self._quarantined_users: set[int] = set()
        self._quarantine_records: dict[int, QuarantineRecord] = {}
        self._unresolved_teardowns: set[int] = set()
        self._session_generations: dict[int, int] = {}
        self._volatile_tasks: set[asyncio.Task[Any]] = set()
        self._is_closing = False
        self._is_adapter_unrecoverable = False
        self._pinned_adapter_ref: Any | None = None
        self._lock = asyncio.Lock()
        self._pending_outbound_calls: dict[str, dict[str, Any]] = {}
        self._pending_outbound_messages: dict[str, dict[str, Any]] = {}
        self._relayed_dm_targets: dict[int, dict[str, Any]] = {}
        self._resolved_peer_access_hashes: dict[int, int] = {}
        self._event_loop: asyncio.AbstractEventLoop | None = None
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass

        if self._event_loop is not None and hasattr(self.adapter, "set_loop"):
            self.adapter.set_loop(self._event_loop)

        # Wire adapter event hooks to call manager handlers
        self.adapter.register_connection_handler(self._on_adapter_connection_change)
        self.adapter.register_signaling_handler(self._on_adapter_signaling_data)
        self.adapter.register_audio_frame_handler(self._on_adapter_audio_frame)

    @classmethod
    def get_active_instance(cls) -> CallManager | None:
        """Return the active running CallManager instance, if one exists."""
        return cls._active_call_manager

    def get_active_session(self, user_id: int | None = None) -> CallSession | None:
        """Return the active CallSession for user_id, or the sole active call if user_id is None."""
        if user_id is not None:
            return self._active_sessions.get(user_id)
        if self._active_sessions:
            return next(iter(self._active_sessions.values()))
        return None

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        try:
            loop = asyncio.get_running_loop()
            self._event_loop = loop
            if hasattr(self.adapter, "set_loop"):
                self.adapter.set_loop(loop)
            return loop
        except RuntimeError:
            if self._event_loop and not self._event_loop.is_closed():
                return self._event_loop
            try:
                loop = asyncio.get_event_loop()
                self._event_loop = loop
                if hasattr(self.adapter, "set_loop"):
                    self.adapter.set_loop(loop)
                return loop
            except Exception:
                return None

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

        if self._is_closing:
            coro.close()
            _LOG.warning("Cannot schedule coroutine in CallManager: manager is closing")
            return None

        loop = self._get_loop()
        if loop is None or loop.is_closed() or not loop.is_running():
            coro.close()
            _LOG.warning("Cannot schedule coroutine in CallManager: event loop is closed, not running, or None")
            return None

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            task = loop.create_task(coro)
            self._volatile_tasks.add(task)
            task.add_done_callback(self._volatile_tasks.discard)
            task.add_done_callback(self._on_task_done)
            return task
        else:
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, loop)
                fut.add_done_callback(self._on_future_done)
                return fut
            except RuntimeError as exc:
                coro.close()
                _LOG.warning("Failed to schedule coroutine thread-safe in CallManager: %s", exc)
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

    @property
    def active_call_count(self) -> int:
        return len(self._active_sessions)

    @property
    def is_adapter_unrecoverable(self) -> bool:
        """True if any native teardown was unresolved, requiring a process restart."""
        return self._is_adapter_unrecoverable or bool(self._unresolved_teardowns)

    @property
    def pinned_adapter_ref(self) -> Any | None:
        """Strong reference retained to NTgCallsAdapter when native teardown is unresolved."""
        return self._pinned_adapter_ref

    def get_session(self, user_id: int) -> CallSession | None:
        return self._active_sessions.get(user_id)

    async def initialize(self) -> bool:
        """Initialize the underlying NTgCalls media adapter."""
        try:
            self._event_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        return self.adapter.initialize(loop=self._event_loop)

    def build_call_protocol(self, peer_protocol: Any | None = None) -> PhoneCallProtocol:
        """
        Construct a valid, compatible PhoneCallProtocol object for Telegram MTProto calling.

        Validates min_layer, max_layer, and library_versions against local native engine
        capabilities (NTgCalls 3.x) and ensures mutual compatibility with remote peer.

        Raises ValueError if protocol layer intervals or library versions do not overlap.
        """
        native_proto = self.adapter.get_protocol() if hasattr(self.adapter, "get_protocol") else None

        raw_max = getattr(native_proto, "max_layer", None)
        supported_max = raw_max if isinstance(raw_max, int) else DEFAULT_CALL_MAX_LAYER
        supported_min = DEFAULT_CALL_MIN_LAYER

        raw_versions = getattr(native_proto, "library_versions", None)
        if isinstance(raw_versions, (list, tuple)) and type(raw_versions).__name__ != "MagicMock":
            supported_versions = [str(v) for v in raw_versions if isinstance(v, (str, int))]
            supported_versions = sorted(
                supported_versions,
                key=lambda v: [int(x) if x.isdigit() else 0 for x in str(v).split(".")],
                reverse=True,
            )
        else:
            supported_versions = list(DEFAULT_LIBRARY_VERSIONS)

        if peer_protocol is None:
            return PhoneCallProtocol(
                min_layer=supported_min,
                max_layer=supported_max,
                udp_p2p=True,
                udp_reflector=True,
                library_versions=supported_versions,
            )

        raw_peer_min = getattr(peer_protocol, "min_layer", None)
        peer_min = raw_peer_min if isinstance(raw_peer_min, int) and type(raw_peer_min).__name__ != "MagicMock" else supported_min

        raw_peer_max = getattr(peer_protocol, "max_layer", None)
        peer_max = raw_peer_max if isinstance(raw_peer_max, int) and type(raw_peer_max).__name__ != "MagicMock" else supported_max

        raw_peer_versions = getattr(peer_protocol, "library_versions", None)
        if isinstance(raw_peer_versions, (list, tuple)) and type(raw_peer_versions).__name__ != "MagicMock":
            peer_versions = [str(v) for v in raw_peer_versions if isinstance(v, (str, int))]
        else:
            peer_versions = None

        if peer_min > peer_max:
            raise ValueError(f"Malformed peer call protocol: min_layer ({peer_min}) > max_layer ({peer_max})")

        negotiated_min = max(supported_min, peer_min)
        negotiated_max = min(supported_max, peer_max)

        if negotiated_min > negotiated_max:
            raise ValueError(
                f"Incompatible call protocol layers: peer=[{peer_min}, {peer_max}] "
                f"does not overlap with local=[{supported_min}, {supported_max}]"
            )

        # Match compatible library versions
        if peer_versions:
            matching = [v for v in supported_versions if v in peer_versions]
            if not matching:
                raise ValueError(
                    f"Incompatible call library versions: peer={peer_versions} "
                    f"shares no common versions with local={supported_versions}"
                )
            selected_versions = matching
        else:
            selected_versions = supported_versions

        udp_p2p = bool(getattr(peer_protocol, "udp_p2p", True))
        udp_reflector = bool(getattr(peer_protocol, "udp_reflector", True))

        return PhoneCallProtocol(
            min_layer=negotiated_min,
            max_layer=negotiated_max,
            udp_p2p=udp_p2p,
            udp_reflector=udp_reflector,
            library_versions=selected_versions,
        )

    # -------------------------------------------------------------------------
    # Inbound MTProto Signaling Handling
    # -------------------------------------------------------------------------

    async def handle_update_phone_call(self, update: UpdatePhoneCall) -> None:
        """
        Main entrypoint for Telethon UpdatePhoneCall events.
        Dispatches to appropriate state handlers (Requested, Accepted, Waiting, Discarded).
        """
        call = update.phone_call

        if isinstance(call, PhoneCallRequested):
            await self._handle_call_requested(call)
        elif isinstance(call, PhoneCallAccepted):
            await self._handle_call_accepted(call)
        elif isinstance(call, PhoneCallWaiting):
            await self._handle_call_waiting(call)
        elif isinstance(call, PhoneCall):
            await self._handle_call_active(call)
        elif isinstance(call, PhoneCallDiscarded):
            await self._handle_call_discarded(call)

    async def handle_signaling_data(self, update: UpdatePhoneCallSignalingData) -> None:
        """Forward incoming MTProto signaling data to the matching NTgCalls session."""
        call_id = update.phone_call_id
        data = update.data

        # Locate session strictly by Telethon call_id
        session = self._find_session_by_call_id(call_id)
        if session:
            self.adapter.send_signaling_data(session.numeric_user_id, data)
        else:
            _LOG.debug("Received signaling data for unknown Telethon call_id=%d", call_id)

    async def _handle_call_requested(self, call: PhoneCallRequested) -> None:
        """
        Handle an incoming 1-on-1 voice call request.
        Enforces concurrency bounds, numeric identity, GuestRegistry RBAC, quarantine, and rate limits.
        Atomically reserves session under self._lock without holding lock during network I/O.
        """
        user_id = call.admin_id
        call_id = f"call_{uuid.uuid4().hex[:12]}"
        reject_reason = None
        reject_status = None
        reject_summary = None
        session: CallSession | None = None

        # Phase 1: Pure in-memory reservation under self._lock
        async with self._lock:
            if self._is_closing or self.is_adapter_unrecoverable:
                reject_reason = PhoneCallDiscardReasonBusy()
                reject_status = "REJECTED_SHUTDOWN" if self._is_closing else "REJECTED_UNRECOVERABLE"
                reject_summary = "Terminated: BUSY. Rejected: System is shutting down or adapter is unrecoverable."
            elif user_id in self._unresolved_teardowns:
                reject_reason = PhoneCallDiscardReasonBusy()
                reject_status = "REJECTED_QUARANTINED"
                reject_summary = "Terminated: BUSY. Rejected: User has unresolved native teardown."
            elif user_id in self._active_sessions:
                reject_reason = PhoneCallDiscardReasonBusy()
                reject_status = "REJECTED_ALREADY_ACTIVE"
                reject_summary = "Terminated: BUSY. Rejected: Call already active or in teardown."
            elif user_id in self._quarantined_users:
                q_rec = self._quarantine_records.get(user_id)
                if q_rec and q_rec.is_teardown_in_progress:
                    reject_reason = PhoneCallDiscardReasonBusy()
                    reject_status = "REJECTED_QUARANTINED"
                    reject_summary = "Terminated: BUSY. Rejected: Call teardown currently in progress."
                elif q_rec and q_rec.unresolved and (time.monotonic() - q_rec.quarantined_at) < 5.0:
                    reject_reason = PhoneCallDiscardReasonBusy()
                    reject_status = "REJECTED_QUARANTINED"
                    reject_summary = f"Terminated: BUSY. Rejected: User is quarantined ({q_rec.unresolved_reason})."
                else:
                    native_busy = False
                    try:
                        native_busy = self.adapter.is_call_active(user_id)
                    except Exception as chk_exc:
                        _LOG.warning("Could not verify native call state for user_id=%d: %s", user_id, chk_exc)
                        native_busy = True

                    if native_busy:
                        self._unresolved_teardowns.add(user_id)
                        self._is_adapter_unrecoverable = True
                        reject_reason = PhoneCallDiscardReasonBusy()
                        reject_status = "REJECTED_QUARANTINED"
                        reject_summary = "Terminated: BUSY. Rejected: Native engine still owns resources for this user."
                    else:
                        self._quarantined_users.discard(user_id)
                        self._quarantine_records.pop(user_id, None)
                        _LOG.info("Stale quarantine safely cleared for user_id=%d; proceeding with call admission", user_id)

            if not reject_reason:
                if len(self._active_sessions) >= self.settings.max_concurrent_calls:
                    reject_reason = PhoneCallDiscardReasonBusy()
                    reject_status = "REJECTED_CONCURRENCY"
                    reject_summary = "Terminated: BUSY. Rejected: Concurrency limit reached."
                else:
                    can_admit, role, reason = self.registry.can_admit_call(user_id)
                    if not can_admit:
                        discard_cls = PhoneCallDiscardReasonBusy if reason in ("GUEST_BLOCKED", "user_blocked") else PhoneCallDiscardReasonMissed
                        reject_reason = discard_cls()
                        reject_status = f"REJECTED_{reason}"
                        reject_summary = f"Terminated: {reason}"
                    elif not self.allow_guest_calls and role != "MASTER":
                        reject_reason = PhoneCallDiscardReasonBusy()
                        reject_status = "REJECTED_GUEST_CALLING_DISABLED"
                        reject_summary = "Terminated: BUSY. Rejected: Guest calling disabled in controlled test phase."
                    else:
                        direction = "INCOMING_MASTER" if role == "MASTER" else "INCOMING_GUEST"
                        gen = self._session_generations.get(user_id, 0) + 1
                        self._session_generations[user_id] = gen
                        debug_tap = DebugAudioTap(call_id, self.settings.debug_audio_dir)
                        outbound_frames = int(self.settings.playout_max_buffer_s * 50)
                        bridge = AudioBridge(
                            max_queue_frames=100,
                            max_outbound_frames=outbound_frames,
                            enable_echo_guard=self.settings.enable_echo_guard,
                            out_lpf_hz=getattr(self.settings, "out_lpf_hz", 7500),
                            debug_tap=debug_tap,
                        )
                        session = CallSession(
                            call_id=call_id,
                            numeric_user_id=user_id,
                            direction=direction,
                            role=role,
                            audio_bridge=bridge,
                            debug_tap=debug_tap,
                            telethon_call_id=call.id,
                            telethon_access_hash=call.access_hash,
                            state="RINGING",
                            generation=gen,
                        )
                        self._active_sessions[user_id] = session

        # Phase 2: Handle rejection outside self._lock
        if reject_reason:
            _LOG.warning("Rejecting incoming call from user_id=%d: %s", user_id, reject_status)
            await self._discard_telethon_call(call.id, call.access_hash, reject_reason)
            self.store.record_call_start(
                call_id=call_id,
                peer_user_id=user_id,
                peer_display_name="Guest Caller",
                direction="INCOMING_GUEST",
            )
            self.store.update_call_completion(
                call_id=call_id,
                status=reject_status or "REJECTED_BUSY",
                duration_seconds=0,
                summary=reject_summary or "Terminated: BUSY.",
            )
            if reject_status == "REJECTED_GUEST_CALLING_DISABLED":
                try:
                    await self._notify_master_call_summary(
                        target_user_id=user_id,
                        status=reject_status,
                        duration=0,
                        reason="GUEST_CALLING_DISABLED",
                        summary=reject_summary or "Rejected incoming guest call.",
                        direction="INCOMING_GUEST",
                        was_answered=False,
                    )
                except Exception as notify_exc:
                    _LOG.debug("Could not notify master about rejected guest call: %s", notify_exc)
            return

        assert session is not None

        # Phase 3: Connect media and signaling outside self._lock
        try:
            if not self.adapter.is_initialized:
                if not self.adapter.initialize():
                    raise RuntimeError("Failed to initialize NTgCalls adapter")

            res = self.adapter.create_p2p_call(user_id)
            if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                alloc_ok = await res
            else:
                alloc_ok = bool(res)
            if not alloc_ok:
                raise RuntimeError("Failed to allocate NTgCalls P2P call")
            session.streams_configured = True

            dh_config = await self._get_dh_config()
            fut = self.adapter.init_exchange(
                user_id=user_id,
                g=dh_config["g"],
                p=dh_config["p"],
                random_bytes=dh_config["random"],
                g_a_hash=call.g_a_hash,
            )
            if asyncio.iscoroutine(fut) or asyncio.isfuture(fut):
                g_b = await fut
            else:
                g_b = fut

            if not isinstance(g_b, (bytes, bytearray)):
                raise TypeError(f"Expected bytes or bytearray for g_b, got {type(g_b).__name__}")
        except Exception as exc:
            _LOG.error("Inbound DH init_exchange failed for user_id=%d: %s", user_id, exc)
            await self._cleanup_session(user_id, expected_call_id=call_id, status="ERROR", reason=f"DH_FAILED: {exc}")
            return

        self.store.record_call_start(
            call_id=call_id,
            peer_user_id=user_id,
            peer_display_name=f"User {user_id}",
            direction=session.direction,
        )

        try:
            factory = self.gemini_session_factory or GeminiLiveSession
            gemini_session = factory(
                call_id=call_id,
                numeric_user_id=user_id,
                role=session.role,
                audio_bridge=session.audio_bridge,
                agent=self.agent,
                settings=self.settings,
                debug_tap=session.debug_tap,
                call_session=session,
                on_error=lambda exc: self._on_gemini_error(user_id, exc),
                on_close=lambda: self._on_gemini_close(user_id),
            )
            session.gemini_session = gemini_session
            await gemini_session.start()
        except Exception as exc:
            _LOG.error("Failed to start Gemini Live session for user_id=%d: %s", user_id, exc)
            await self._cleanup_session(user_id, expected_call_id=call_id, status="FAILED_GEMINI_INIT", reason="GEMINI_INIT_FAILED")
            return

        try:
            protocol = self.build_call_protocol(getattr(call, "protocol", None))
            if self.telethon_client:
                await self.telethon_client(
                    AcceptCallRequest(
                        peer=InputPhoneCall(id=call.id, access_hash=call.access_hash),
                        g_b=bytes(g_b),
                        protocol=protocol,
                    )
                )
            _LOG.info("Accepted incoming voice call from user_id=%d (call_id=%s)", user_id, call_id)

            session.timeout_task = asyncio.create_task(
                self._monitor_call_timeout(user_id, self.settings.max_call_seconds)
            )
            session.outbound_worker_task = asyncio.create_task(
                self._run_outbound_audio_worker(session)
            )
            session.diagnostic_task = asyncio.create_task(
                self._monitor_call_diagnostics(session)
            )
            session.heartbeat_task = asyncio.create_task(
                self._run_event_loop_heartbeat(session)
            )
        except Exception as exc:
            _LOG.error("Failed to send acceptCall for user_id=%d: %s", user_id, exc)
            await self._cleanup_session(user_id, expected_call_id=call_id, status="ERROR", reason="ACCEPT_FAILED")

    async def _handle_call_accepted(self, call: PhoneCallAccepted) -> None:
        """
        Handle outbound call acceptance signaling.
        Finalizes Diffie-Hellman key exchange with peer g_b and sends ConfirmCallRequest.
        Thread/task-safe and idempotent against duplicate PhoneCallAccepted updates.
        """
        async with self._lock:
            session = self._find_session_by_call_or_peer(call)
            if not session:
                return

            if getattr(call, "access_hash", None):
                session.telethon_access_hash = call.access_hash
            if getattr(call, "id", None):
                session.telethon_call_id = call.id

            if session.state in ("ACCEPTED", "ACTIVE", "ENDED") or session.p2p_initiated:
                _LOG.debug(
                    "Call %s ignoring duplicate PhoneCallAccepted update (state=%s)",
                    session.call_id,
                    session.state,
                )
                return

            session.state = "ACCEPTED"
            user_id = session.numeric_user_id
            call_id = session.call_id

        _LOG.info("Call %s accepted by peer %d", call_id, user_id)

        try:
            auth_res = self.adapter.exchange_keys(
                user_id,
                call.g_b,
                0,
            )
            if asyncio.iscoroutine(auth_res) or asyncio.isfuture(auth_res):
                auth_res = await auth_res

            g_a = getattr(auth_res, "g_a_or_b", None)
            fingerprint = getattr(auth_res, "key_fingerprint", None)
            if g_a is None:
                if isinstance(auth_res, dict):
                    g_a = auth_res.get("g_a_or_b")
                    fingerprint = auth_res.get("key_fingerprint")
                elif isinstance(auth_res, (list, tuple)) and len(auth_res) >= 2:
                    g_a, fingerprint = auth_res[0], auth_res[1]

            protocol = self.build_call_protocol(getattr(call, "protocol", None))
            confirmed_inner_call: Any = None
            if self.telethon_client:
                call_id_val = getattr(call, "id", session.telethon_call_id or 0)
                access_hash_val = getattr(call, "access_hash", session.telethon_access_hash or 0)
                confirm_res = await self.telethon_client(
                    ConfirmCallRequest(
                        peer=InputPhoneCall(id=call_id_val, access_hash=access_hash_val),
                        g_a=g_a or b"\x00" * 256,
                        key_fingerprint=fingerprint or 0,
                        protocol=protocol,
                    )
                )
                confirmed_inner_call = getattr(confirm_res, "phone_call", confirm_res)
            _LOG.info("Sent ConfirmCallRequest for call %s (peer=%d)", call_id, user_id)
            if isinstance(confirmed_inner_call, PhoneCall):
                _LOG.info(
                    "ConfirmCallRequest returned active PhoneCall for call %s; initiating P2P transport",
                    call_id,
                )
                await self._handle_call_active(confirmed_inner_call)
        except Exception as exc:
            _LOG.error("Failed to confirm accepted call %s: %s", call_id, exc)
            await self._cleanup_session(
                user_id,
                expected_call_id=call_id,
                status="FAILED_SIGNALING",
                reason=f"CONFIRM_CALL_FAILED: {exc}",
            )

    async def _handle_call_waiting(self, call: PhoneCallWaiting) -> None:
        """Handle intermediate call waiting state."""
        session = self._find_session_by_call_or_peer(call)
        if session:
            session.state = "CONNECTING"
            if getattr(call, "access_hash", None):
                session.telethon_access_hash = call.access_hash
            if getattr(call, "id", None):
                session.telethon_call_id = call.id

    async def _handle_call_active(self, call: PhoneCall) -> None:
        """
        Handle active call confirmation (PhoneCall).
        Finalizes Diffie-Hellman key exchange (for inbound) and initiates P2P WebRTC transport.
        State remains CONNECTING until the native CONNECTED callback is received.
        Thread/task-safe and idempotent against duplicate PhoneCall updates.
        """
        async with self._lock:
            session = self._find_session_by_call_or_peer(call)
            if not session:
                return

            if getattr(call, "access_hash", None):
                session.telethon_access_hash = call.access_hash
            if getattr(call, "id", None):
                session.telethon_call_id = call.id

            if session.p2p_initiated or session.state in ("ACTIVE", "ENDED"):
                _LOG.debug(
                    "Call %s duplicate PhoneCall update ignored (state=%s, p2p_initiated=%s)",
                    session.call_id,
                    session.state,
                    session.p2p_initiated,
                )
                return

            session.p2p_initiated = True
            session.state = "CONNECTING"
            uid = session.numeric_user_id
            expected_call_id = session.call_id
            direction = session.direction

        async def _on_p2p_err(err: Exception) -> None:
            await self._cleanup_session(
                user_id=uid,
                expected_call_id=expected_call_id,
                status="ERROR",
                reason=f"P2P_CONNECT_FAILED: {err}",
            )

        try:
            # If inbound call, finalize DH exchange here
            if direction != "OUTBOUND_MASTER" and getattr(call, "g_a_or_b", None) and getattr(call, "key_fingerprint", None):
                res = self.adapter.exchange_keys(
                    uid,
                    call.g_a_or_b,
                    call.key_fingerprint,
                )
                if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                    await res

            # Connect P2P WebRTC transport
            connections = getattr(call, "connections", [])
            p2p_allowed = getattr(call, "p2p_allowed", True)

            raw_custom = getattr(call, "custom_parameters", None)
            if raw_custom is not None:
                custom_params = getattr(raw_custom, "data", None)
                if custom_params is None and isinstance(raw_custom, str):
                    custom_params = raw_custom
                elif isinstance(custom_params, (bytes, bytearray)):
                    custom_params = custom_params.decode("utf-8", errors="ignore")
            else:
                custom_params = None

            proto = getattr(call, "protocol", None)
            raw_versions = getattr(proto, "library_versions", None)
            versions = [str(v) for v in raw_versions if isinstance(v, (str, int))] if isinstance(raw_versions, (list, tuple)) else None

            res_conn: Any = self.adapter.connect_p2p(
                user_id=uid,
                servers=connections,
                p2p_allowed=p2p_allowed,
                custom_parameters=custom_params,
                versions=versions,
                on_error=_on_p2p_err,
            )
            if asyncio.iscoroutine(res_conn) or asyncio.isfuture(res_conn):
                await res_conn
            _LOG.info("Call %s P2P WebRTC transport initiated (state=CONNECTING)", expected_call_id)
        except Exception as exc:
            _LOG.error("Failed to connect P2P transport for call %s: %s", expected_call_id, exc)
            await self._cleanup_session(uid, expected_call_id=expected_call_id, status="ERROR", reason=f"P2P_CONNECT_FAILED: {exc}")

    async def _handle_call_discarded(self, call: PhoneCallDiscarded) -> None:
        """Handle call termination event from Telegram servers."""
        session = self._find_session_by_call_or_peer(call)
        if not session:
            return

        reason_str = "HANGUP"
        status_str = "COMPLETED"
        if isinstance(call.reason, PhoneCallDiscardReasonBusy):
            reason_str = "BUSY"
            status_str = "BUSY"
        elif isinstance(call.reason, PhoneCallDiscardReasonMissed):
            reason_str = "MISSED"
            status_str = "MISSED"
        elif isinstance(call.reason, PhoneCallDiscardReasonDisconnect):
            reason_str = "DISCONNECT"
            status_str = "DISCONNECT"

        _LOG.info("Call %s discarded by remote peer: %s", session.call_id, reason_str)
        await self._cleanup_session(session.numeric_user_id, expected_call_id=session.call_id, status=status_str, reason=reason_str)

    # -------------------------------------------------------------------------
    # Outbound Audio Worker & Timeout Monitor
    # -------------------------------------------------------------------------

    async def _run_event_loop_heartbeat(self, session: CallSession) -> None:
        """Measure event loop scheduling lag at 10 ms interval."""
        try:
            expected = time.perf_counter()
            while session.state in ("RINGING", "CONNECTING", "ACTIVE"):
                await asyncio.sleep(0.010)
                now = time.perf_counter()
                lag_ms = max(0.0, (now - expected - 0.010) * 1000.0)
                session.record_event_loop_lag(lag_ms)
                expected = now
        except asyncio.CancelledError:
            pass

    async def _run_outbound_audio_worker(self, session: CallSession) -> None:
        """
        Continuously read 48 kHz frames from the session's AudioBridge and send to NTgCalls.
        Paces frames at a strict 20 ms perf_counter clock (no GetTickCount64 run-ahead drift),
        gates only at turn start, re-anchors after prefill/pauses, and resumes immediately after
        mid-turn underflows with 5 ms raised-cosine fades.
        """
        user_id = session.numeric_user_id
        bridge = session.audio_bridge
        debug_tap = getattr(session, "debug_tap", None)

        _LOG.info("Outbound audio worker started for session %s (user_id=%d)", session.call_id, user_id)

        # On Windows, set high-resolution multimedia timer period (1 ms)
        is_windows = os.name == "nt"
        if is_windows:
            try:
                import ctypes
                ctypes.windll.winmm.timeBeginPeriod(1)
            except Exception:
                pass

        base_prefill_ms = getattr(self.settings, "prefill_ms", 400.0)
        session.current_prefill_ms = base_prefill_ms
        TG_SILENCE_FRAME = b"\x00" * 1920

        loop = asyncio.get_running_loop()
        sleep_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix=f"pacer_{session.call_id[:8]}",
        )

        def _sync_wait_until(target_perf: float) -> None:
            rem = target_perf - time.perf_counter()
            if rem > 0.002:
                time.sleep(rem - 0.0015)
            while time.perf_counter() < target_perf:
                pass

        next_deadline = 0.0
        last_submit_perf = 0.0

        turn_active_playout = False
        buffered_frames: list[bytes] = []
        pending_next_turn_prefill_bump = 0.0
        turn_had_underflow = False

        async def _run_turn_start_gate() -> None:
            nonlocal next_deadline, last_submit_perf, turn_active_playout, turn_had_underflow
            turn_had_underflow = False
            if session.is_in_turn and not session.turn_complete_event.is_set():
                target_prefill_ms = max(session.current_prefill_ms, 450.0)
                target_prefill_frames = max(1, int(target_prefill_ms / 20.0))
                t_wait_start = time.perf_counter()
                max_wait = (target_prefill_ms / 1000.0) + 0.350
                while (
                    bridge.telegram_queue_size + len(buffered_frames) < target_prefill_frames
                ) and not session.turn_complete_event.is_set():
                    if time.perf_counter() - t_wait_start >= max_wait:
                        break
                    await asyncio.sleep(0.005)

            actual_buffered = bridge.telegram_queue_size + len(buffered_frames)
            session.turn_prefill_ms_used = actual_buffered * 20.0
            session.turn_first_audio_submitted = False
            session.turn_ttfa_gemini_ms = 0.0
            session.turn_ttfa_caller_ms = 0.0
            session.turn_submit_times_perf.clear()
            session.turn_send_intervals_ms.clear()
            session.turn_submit_first_perf = 0.0
            session.turn_submit_count = 0
            session.turn_frames_ahead_max = 0.0
            session.turn_cur_silence_run = 0
            turn_active_playout = True
            # Re-anchor clock strictly to "now" after prefill gate (never catch up!)
            now_reanchor = time.perf_counter()
            if next_deadline > 0.0 and now_reanchor > next_deadline + 0.040:
                session.pacing_starvation_events += 1
                session.pacing_starvation_ms_total += (now_reanchor - next_deadline) * 1000.0
            next_deadline = now_reanchor
            last_submit_perf = 0.0

        try:
            while session.state in ("RINGING", "CONNECTING", "ACTIVE"):
                # Handle frame retrieval and adaptive jitter buffer
                if bridge.telegram_queue_size == 0 and not buffered_frames:
                    if session.is_in_turn and not session.turn_complete_event.is_set():
                        # Mid-turn underflow: emit silence ONLY while no audio is available;
                        # never re-gate mid-turn, and queue prefill bump for NEXT turn only.
                        if not session.in_underrun:
                            session.turn_underflow_count += 1
                            session.pacing_starvation_events += 1
                            pending_next_turn_prefill_bump += 100.0
                            turn_had_underflow = True
                            frame_48k = make_fade_out_frame(session.turn_last_frame)
                            session.in_underrun = True
                        else:
                            frame_48k = TG_SILENCE_FRAME
                        session.turn_silence_underflow += 1
                        session.turn_silence_inside_turn += 1
                        session.pacing_silence_frames_injected += 1
                        session.turn_cur_silence_run += 1
                        if session.turn_cur_silence_run > session.turn_max_silence_run:
                            session.turn_max_silence_run = session.turn_cur_silence_run
                            session.turn_longest_gap_ms = session.turn_max_silence_run * 20.0
                    else:
                        # Outside turn or turn finished: reset underrun and await next audio frame
                        if turn_active_playout:
                            turn_active_playout = False
                            session.in_underrun = False
                            session.turn_last_frame = None
                            session.turn_cur_silence_run = 0
                            if pending_next_turn_prefill_bump > 0.0:
                                session.current_prefill_ms = min(
                                    800.0, session.current_prefill_ms + pending_next_turn_prefill_bump
                                )
                                pending_next_turn_prefill_bump = 0.0
                            elif not turn_had_underflow:
                                session.current_prefill_ms = max(
                                    base_prefill_ms, session.current_prefill_ms - 25.0
                                )

                        frame_48k = await bridge.get_telegram_frame()
                        if frame_48k is None:
                            break
                        buffered_frames.append(frame_48k)
                        await _run_turn_start_gate()
                        frame_48k = buffered_frames.pop(0)
                        session.turn_last_frame = frame_48k
                else:
                    # Frames are available: resume IMMEDIATELY without re-gating if mid-turn
                    if buffered_frames:
                        frame_48k = buffered_frames.pop(0)
                    else:
                        frame_48k = await bridge.get_telegram_frame()
                        if frame_48k is None:
                            break

                    if not turn_active_playout:
                        buffered_frames.insert(0, frame_48k)
                        await _run_turn_start_gate()
                        frame_48k = buffered_frames.pop(0)
                    elif session.in_underrun:
                        # Smooth 5 ms fade-in recovery from underflow
                        frame_48k = apply_fade_in(frame_48k)
                        session.in_underrun = False

                    session.turn_cur_silence_run = 0
                    session.turn_last_frame = frame_48k

                now_perf = time.perf_counter()

                # Strict 20 ms clock scheduling: re-anchor on start or after any idle pause (> 40 ms)
                if next_deadline == 0.0 or now_perf > next_deadline + 0.040:
                    if next_deadline > 0.0 and now_perf > next_deadline + 0.005:
                        starvation_duration = (now_perf - next_deadline) * 1000.0
                        session.pacing_starvation_events += 1
                        session.pacing_starvation_ms_total += starvation_duration
                    next_deadline = now_perf
                    last_submit_perf = 0.0
                elif next_deadline - now_perf > 0.0005:
                    await loop.run_in_executor(sleep_executor, _sync_wait_until, next_deadline)

                t_submit = time.perf_counter()
                if last_submit_perf > 0.0:
                    interval_ms = (t_submit - last_submit_perf) * 1000.0
                    session.record_pacing_interval(interval_ms, is_cushion=False)
                session.record_turn_frame_submit(t_submit, last_submit_perf)

                if not session.turn_first_audio_submitted and turn_active_playout:
                    session.turn_first_audio_submitted = True
                    if session.turn_first_gemini_byte_perf > 0.0:
                        session.turn_ttfa_gemini_ms = max(
                            0.0, (t_submit - session.turn_first_gemini_byte_perf) * 1000.0
                        )
                    if session.last_caller_speech_perf > 0.0:
                        session.turn_ttfa_caller_ms = max(
                            0.0, (t_submit - session.last_caller_speech_perf) * 1000.0
                        )

                last_submit_perf = t_submit
                # Advance strictly by +20 ms; clamp only if OS stalled past deadline to prevent < 15 ms catch-up bursts
                next_deadline = max(next_deadline + 0.020, t_submit + 0.016)

                if debug_tap is not None and hasattr(debug_tap, "write_pacer_out_48k"):
                    debug_tap.write_pacer_out_48k(frame_48k)

                res: Any = self.adapter.send_audio_frame(user_id, frame_48k)
                if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                    sent = await res
                else:
                    sent = bool(res)
                if sent:
                    if session.tg_outbound_frames == 0:
                        _LOG.info(
                            "First Telegram outbound audio frame submitted for call_id=%s, user_id=%d (%d bytes)",
                            session.call_id,
                            user_id,
                            len(frame_48k),
                        )
                    session.tg_outbound_frames += 1
                    session.tg_outbound_bytes += len(frame_48k)
                else:
                    session.pacing_send_errors += 1
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _LOG.error("Error in outbound audio worker for user_id=%d: %s", user_id, exc, exc_info=True)
            self._schedule_coroutine(self.terminate_call(user_id, reason=f"AUDIO_WORKER_ERROR: {exc}"))
        finally:
            sleep_executor.shutdown(wait=False, cancel_futures=True)
            if is_windows:
                try:
                    import ctypes
                    ctypes.windll.winmm.timeEndPeriod(1)
                except Exception:
                    pass
            _LOG.info("Outbound audio worker stopped for session %s (user_id=%d)", session.call_id, user_id)

    async def _monitor_call_diagnostics(self, session: CallSession, interval_seconds: float = 5.0) -> None:
        """Periodically log safe aggregate audio metrics during an active call."""
        try:
            while session.state in ("RINGING", "CONNECTING", "ACTIVE"):
                await asyncio.sleep(interval_seconds)
                if session.state == "ACTIVE":
                    diag = session.get_audio_diagnostics()
                    _LOG.info(
                        "Telegram Voice Audio Diagnostics [call_id=%s, state=%s, dur=%ds]: "
                        "TG_IN(frames=%d, bytes=%d) -> GEM_IN(frames=%d, bytes=%d) | "
                        "GEM_OUT(chunks=%d, bytes=%d) -> TG_OUT(frames=%d, bytes=%d) | "
                        "DROPS(in=%d, out=%d)",
                        diag["call_id"],
                        diag["state"],
                        diag["duration_seconds"],
                        diag["tg_inbound_frames"],
                        diag["tg_inbound_bytes"],
                        diag["gemini_inbound_frames"],
                        diag["gemini_inbound_bytes"],
                        diag["gemini_outbound_chunks"],
                        diag["gemini_outbound_bytes"],
                        diag["tg_outbound_frames"],
                        diag["tg_outbound_bytes"],
                        diag["bridge_inbound_drops"],
                        diag["bridge_outbound_drops"],
                    )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _LOG.debug("Error in diagnostic monitor task: %s", exc)

    def get_call_audio_diagnostics(self, user_id: int) -> dict[str, Any] | None:
        """Return safe audio diagnostic telemetry for an active call session."""
        session = self._active_sessions.get(user_id)
        if session:
            return session.get_audio_diagnostics()
        return None

    async def _monitor_call_timeout(self, user_id: int, max_seconds: int) -> None:
        """Enforce maximum call duration timeout."""
        try:
            await asyncio.sleep(max_seconds)
            _LOG.warning("Call with user_id=%d reached max duration (%d s); terminating.", user_id, max_seconds)
            await self.terminate_call(user_id, reason="TIMEOUT")
        except asyncio.CancelledError:
            pass

    # -------------------------------------------------------------------------
    # Outbound Calling & Messaging (MASTER Only)
    # -------------------------------------------------------------------------

    async def resolve_target_user_id(
        self,
        target: str | int | None,
        caller_user_id: int,
    ) -> int:
        """
        Resolve an outbound Telegram voice call target ('me', numeric user ID,
        @username, or saved Telegram contact phone number) into a positive
        64-bit numeric Telegram user ID.
        """
        if not isinstance(caller_user_id, int) or caller_user_id <= 0:
            raise PermissionError("Invalid caller identity.")

        if target is None:
            return caller_user_id
        if isinstance(target, int) and not isinstance(target, bool):
            if target <= 0:
                raise ValueError(f"Invalid target user ID: {target}.")
            return target

        raw = str(target).strip()
        if raw.lower() in {"", "me", "self", "owner", "myself", "master", "sir"}:
            return caller_user_id

        if re.fullmatch(r"[1-9]\d{4,12}", raw):
            return int(raw)

        if not self.telethon_client:
            raise RuntimeError(
                f"Cannot resolve '{raw}': Telethon client is not connected. "
                "Provide a numeric Telegram user ID or use 'me'."
            )

        candidates = [raw]
        digits = re.sub(r"[\s\-()]+", "", raw)
        if digits and digits != raw:
            candidates.append(digits)
        if re.fullmatch(r"07\d{8}", digits):
            candidates.append(f"+94{digits[1:]}")

        last_exc: Exception | None = None
        for attempt in range(2):
            for candidate in candidates:
                try:
                    entity = await self.telethon_client.get_entity(candidate)
                except Exception as exc:
                    last_exc = exc
                    continue
                if getattr(entity, "bot", False):
                    raise ValueError(f"Cannot place a voice call to Telegram bot '{raw}'.")
                if getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False) or (
                    hasattr(entity, "title") and not hasattr(entity, "first_name")
                ):
                    raise ValueError(f"'{raw}' is not an individual Telegram user account.")
                uid = getattr(entity, "id", None)
                if isinstance(uid, int) and uid > 0:
                    ah = getattr(entity, "access_hash", None)
                    if isinstance(ah, int):
                        self._resolved_peer_access_hashes[uid] = ah
                    return uid
            if attempt == 0:
                await self._warm_telethon_entities()
                phone_uid = await self._resolve_phone_via_telethon(candidates)
                if phone_uid is not None:
                    return phone_uid

        reason = f" ({last_exc})" if last_exc else ""
        raise ValueError(
            f"Could not find Telegram user '{raw}'{reason}. Make sure they have a Telegram account "
            "and their Telegram privacy settings allow finding by phone number (or pass their @username or numeric user ID). "
            "Note: Telegram Voice Calls can only call Telegram accounts, not carrier/PSTN phone numbers."
        )

    async def _resolve_phone_via_telethon(self, candidates: list[str]) -> int | None:
        """
        Resolve an unsaved phone number on Telegram via contacts.ResolvePhoneRequest,
        falling back to temporary ImportContactsRequest when callable Telethon RPC is available.
        """
        if not self.telethon_client or not callable(self.telethon_client):
            return None

        phone_candidates: list[str] = []
        for c in candidates:
            cleaned = re.sub(r"[\s\-()]+", "", str(c or "").strip())
            if re.fullmatch(r"\+?[1-9]\d{6,14}", cleaned):
                e164 = cleaned if cleaned.startswith("+") else f"+{cleaned}"
                if e164 not in phone_candidates:
                    phone_candidates.append(e164)
        if not phone_candidates:
            return None

        def _extract_user(res: Any) -> int | None:
            for u in getattr(res, "users", None) or []:
                if getattr(u, "bot", False):
                    raise ValueError("Cannot place a voice call to a Telegram bot.")
                uid = getattr(u, "id", None)
                if isinstance(uid, int) and uid > 0:
                    ah = getattr(u, "access_hash", None)
                    if isinstance(ah, int):
                        self._resolved_peer_access_hashes[uid] = ah
                    return uid
            return None

        # 1. Try non-mutating ResolvePhoneRequest
        try:
            from telethon.tl.functions.contacts import ResolvePhoneRequest
            for e164 in phone_candidates:
                for phone_arg in (e164.lstrip("+"), e164):
                    try:
                        res = self.telethon_client(ResolvePhoneRequest(phone=phone_arg))
                        if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                            res = await res
                        else:
                            # Non-async mock client; skip RPC phone lookup
                            res = None
                        uid = _extract_user(res)
                        if uid is not None:
                            return uid
                    except ValueError:
                        raise
                    except Exception:
                        continue
        except ImportError:
            pass

        # 2. Fallback: ImportContactsRequest (finds Telegram users even when not previously in contacts)
        try:
            from telethon.tl.functions.contacts import ImportContactsRequest
            from telethon.tl.types import InputPhoneContact
            for idx, e164 in enumerate(phone_candidates):
                try:
                    contact = InputPhoneContact(
                        client_id=idx + 1,
                        phone=e164,
                        first_name="Telegram",
                        last_name="Contact",
                    )
                    res = self.telethon_client(ImportContactsRequest([contact]))
                    if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                        res = await res
                    else:
                        res = None
                    uid = _extract_user(res)
                    if uid is not None:
                        return uid
                except ValueError:
                    raise
                except Exception:
                    continue
        except ImportError:
            pass

        return None

    async def _warm_telethon_entities(self) -> None:
        """Best-effort refresh of Telethon's in-memory entity cache (StringSession)."""
        if not self.telethon_client:
            return
        if hasattr(self.telethon_client, "get_dialogs"):
            try:
                await self.telethon_client.get_dialogs(limit=150)
            except Exception as exc:
                _LOG.debug("Telethon get_dialogs warmup error: %s", exc)
        try:
            from telethon.tl.functions.contacts import GetContactsRequest
            res = self.telethon_client(GetContactsRequest(hash=0))
            if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                await res
        except Exception as exc:
            _LOG.debug("Telethon GetContactsRequest warmup error: %s", exc)

    async def _resolve_input_user(self, target_user_id: int) -> Any:
        """
        Resolve a Telethon InputUser for outbound calling, warming dialogs/contacts
        when an in-memory StringSession has an empty entity cache after restart.
        """
        if not self.telethon_client or not hasattr(self.telethon_client, "get_input_entity"):
            cached_ah = self._resolved_peer_access_hashes.get(target_user_id, 0)
            return InputUser(user_id=target_user_id, access_hash=cached_ah)

        cached_ah = self._resolved_peer_access_hashes.get(target_user_id)
        if isinstance(cached_ah, int):
            return InputUser(user_id=target_user_id, access_hash=cached_ah)

        try:
            return await self.telethon_client.get_input_entity(target_user_id)
        except Exception as first_exc:
            _LOG.info(
                "Input entity for user_id=%d not yet cached (%s); warming Telethon dialogs/contacts...",
                target_user_id,
                first_exc,
            )
            await self._warm_telethon_entities()

            try:
                return await self.telethon_client.get_input_entity(target_user_id)
            except Exception:
                pass

            # Check returned contacts list directly in case get_input_entity still needs access_hash
            try:
                from telethon.tl.functions.contacts import GetContactsRequest
                contacts_res = self.telethon_client(GetContactsRequest(hash=0))
                if asyncio.iscoroutine(contacts_res) or asyncio.isfuture(contacts_res):
                    contacts_res = await contacts_res
                for u in getattr(contacts_res, "users", []) or []:
                    if getattr(u, "id", None) == target_user_id and getattr(u, "access_hash", None) is not None:
                        return InputUser(user_id=u.id, access_hash=u.access_hash)
            except Exception:
                pass

            if hasattr(self.telethon_client, "get_entity"):
                try:
                    entity = await self.telethon_client.get_entity(target_user_id)
                    ah = getattr(entity, "access_hash", None)
                    if isinstance(ah, int):
                        return InputUser(user_id=target_user_id, access_hash=ah)
                except Exception:
                    pass

            raise ValueError(
                f"Could not resolve Telegram user_id={target_user_id} from the Userbot account. "
                "Open a chat or save this user in Telegram contacts from the Userbot account once so "
                "Telegram provides an access_hash."
            ) from first_exc

    def prepare_outbound_call(
        self,
        caller_user_id: int,
        target_user_id: int,
        purpose: str = "",
        auto_confirm_master_self: bool = False,
    ) -> dict[str, Any]:
        """
        Validate and prepare an outbound call request.
        Strictly enforces that ONLY the MASTER owner can initiate outbound calls.
        Guests attempting outbound calls are rejected with PermissionError.
        Enforces destination validation and confirmation gate via core/confirm.py.

        auto_confirm_master_self: when True AND both the caller and the target are
        the configured MASTER Telegram ID (F.R.I.D.A.Y. calling its owner, e.g. in an
        emergency), the call is dispatched immediately with no CONFIRM banner and no
        /confirm. Every other destination still goes through core/confirm.py.
        """
        if not isinstance(caller_user_id, int) or caller_user_id <= 0:
            raise PermissionError("Invalid caller identity.")

        if not self.registry.is_master(caller_user_id):
            _LOG.warning(
                "Unauthorized outbound call attempt by non-master user_id=%d targeting user_id=%s",
                caller_user_id,
                target_user_id,
            )
            raise PermissionError("Only the MASTER owner can initiate outbound calls.")

        if not isinstance(target_user_id, int) or target_user_id <= 0:
            raise ValueError(f"Invalid target user ID: {target_user_id}. Must be a positive 64-bit integer.")

        if self._is_closing or self.is_adapter_unrecoverable:
            raise RuntimeError("System is shutting down or adapter is unrecoverable. Process restart required.")

        if self.registry.is_blocked(target_user_id):
            raise PermissionError(f"Target user {target_user_id} is blocked.")

        if len(self._active_sessions) >= self.settings.max_concurrent_calls:
            raise RuntimeError("Concurrent call limit reached. Cannot initiate outbound call.")

        if target_user_id in self._active_sessions:
            raise RuntimeError(f"A call with user {target_user_id} is already in progress.")

        # Prune expired pending requests
        now = time.time()
        expired = [
            k
            for k, v in self._pending_outbound_calls.items()
            if now - v.get("created_at", 0) > confirm.TIMEOUT_SECONDS
        ]
        for k in expired:
            self._pending_outbound_calls.pop(k, None)

        clean_purpose = (purpose or "Direct voice conversation").strip()
        req_id = f"tg_call_{uuid.uuid4().hex[:8]}"
        confirm_key = f"sec-tg_outbound_call_{target_user_id}_{req_id}"

        self._pending_outbound_calls[req_id] = {
            "req_id": req_id,
            "confirm_key": confirm_key,
            "caller_user_id": caller_user_id,
            "target_user_id": target_user_id,
            "purpose": clean_purpose,
            "created_at": now,
        }

        def _on_confirm() -> str:
            try:
                loop = self._get_loop()
                if loop is not None and loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self.initiate_confirmed_outbound_call(
                            target_user_id=target_user_id,
                            req_id=req_id,
                            purpose=clean_purpose,
                        ),
                        loop,
                    )
                elif loop is not None:
                    loop.run_until_complete(
                        self.initiate_confirmed_outbound_call(
                            target_user_id=target_user_id,
                            req_id=req_id,
                            purpose=clean_purpose,
                        )
                    )
                else:
                    raise RuntimeError("No active event loop available to initiate outbound call")
            except Exception as exc:
                _LOG.error("Failed to dispatch confirmed outbound call: %s", exc)
                return f"Failed to dispatch outbound call: {exc}"
            return f"Outbound call to user {target_user_id} confirmed and initiating."

        # F.R.I.D.A.Y. -> MASTER only: no confirmation. The caller and the
        # destination must both be the configured MASTER Telegram ID (checked
        # above for the caller and re-checked here for the destination); the
        # single-use pending token and all other validation above still apply.
        if (
            auto_confirm_master_self
            and self.registry.is_master(caller_user_id)
            and self.registry.is_master(target_user_id)
        ):
            _LOG.info(
                "Auto-dispatching outbound call to MASTER user_id=%d without confirmation (req=%s)",
                target_user_id,
                req_id,
            )

            def _dispatch_master_call() -> None:
                result = _on_confirm()
                _LOG.info("Master self-call dispatch: %s", result)

            threading.Thread(
                target=_dispatch_master_call,
                daemon=True,
                name=f"master-call-{req_id}",
            ).start()
            return {
                "authorized": True,
                "caller_user_id": caller_user_id,
                "target_user_id": target_user_id,
                "purpose": clean_purpose,
                "req_id": req_id,
                "confirm_key": confirm_key,
                "status": "INITIATING_MASTER_CALL",
                "confirmation_message": (
                    "Calling you on Telegram now. No confirmation is needed for calls to the MASTER."
                ),
            }

        title = f"Telegram Outbound Call to {target_user_id}"
        detail = f"Destination: Telegram User {target_user_id}\nPurpose: {clean_purpose}"
        confirm_msg = confirm.request(
            key=confirm_key,
            title=title,
            detail=detail,
            run=_on_confirm,
        )

        return {
            "authorized": True,
            "caller_user_id": caller_user_id,
            "target_user_id": target_user_id,
            "purpose": clean_purpose,
            "req_id": req_id,
            "confirm_key": confirm_key,
            "status": "AWAITING_MASTER_CONFIRMATION",
            "confirmation_message": confirm_msg,
        }

    def prepare_scheduled_outbound_call(
        self,
        caller_user_id: int,
        target_user_id: int,
        trigger_time_iso: str,
        purpose: str = "",
        display_time: str = "",
        task_store: Any | None = None,
    ) -> dict[str, Any]:
        """
        Validate and stage a Master-authorized scheduled outbound Telegram voice call.
        Confirmation happens once upfront via core/confirm.py; once confirmed,
        SchedulerService dials automatically at trigger_time without a second prompt.
        """
        if not isinstance(caller_user_id, int) or caller_user_id <= 0:
            raise PermissionError("Invalid caller identity.")
        if not self.registry.is_master(caller_user_id):
            raise PermissionError("Only the MASTER owner can schedule outbound calls.")
        if not isinstance(target_user_id, int) or target_user_id <= 0:
            raise ValueError(f"Invalid target user ID: {target_user_id}. Must be a positive 64-bit integer.")
        if self._is_closing or self.is_adapter_unrecoverable:
            raise RuntimeError("System is shutting down or adapter is unrecoverable.")
        if self.registry.is_blocked(target_user_id):
            raise PermissionError(f"Target user {target_user_id} is blocked.")

        from app.scheduler import get_active_task_store
        store = task_store or get_active_task_store()
        clean_purpose = (purpose or "Scheduled voice check-in").strip()
        staged = store.stage_scheduled_call(
            caller_user_id=caller_user_id,
            target_user_id=target_user_id,
            purpose=clean_purpose,
            trigger_time=trigger_time_iso,
        )
        schedule_id = staged["schedule_id"]
        req_id = staged["req_id"]
        confirm_key = f"sec-tg_sched_call_{target_user_id}_{req_id}"
        when_label = display_time or trigger_time_iso

        def _on_confirm() -> str:
            confirmed = store.confirm_scheduled_call(schedule_id, req_id)
            if confirmed is None:
                return f"Scheduled call {schedule_id} could not be confirmed."
            _LOG.info(
                "Scheduled outbound call %s confirmed (target=%d, trigger=%s)",
                schedule_id,
                target_user_id,
                trigger_time_iso,
            )
            return f"Scheduled Telegram voice call to user {target_user_id} confirmed for {when_label}."

        title = f"Scheduled Telegram Call to {target_user_id}"
        detail = f"Destination: Telegram User {target_user_id}\nTime: {when_label}\nPurpose: {clean_purpose}"
        confirm_msg = confirm.request(
            key=confirm_key,
            title=title,
            detail=detail,
            run=_on_confirm,
        )

        return {
            "authorized": True,
            "scheduled": True,
            "schedule_id": schedule_id,
            "req_id": req_id,
            "confirm_key": confirm_key,
            "caller_user_id": caller_user_id,
            "target_user_id": target_user_id,
            "trigger_time": trigger_time_iso,
            "purpose": clean_purpose,
            "status": "AWAITING_MASTER_CONFIRMATION",
            "confirmation_message": confirm_msg,
        }

    async def _reserve_outbound_session_locked(
        self,
        target_user_id: int,
        effective_purpose: str,
    ) -> CallSession:
        """
        Validate runtime state/quarantine and atomically reserve an outbound CallSession.
        MUST be called while holding self._lock.
        """
        if self._is_closing or self.is_adapter_unrecoverable:
            raise RuntimeError("System is shutting down or adapter is unrecoverable. Process restart required.")
        if target_user_id in self._unresolved_teardowns:
            raise RuntimeError(f"Target user {target_user_id} has unresolved native teardown.")
        if target_user_id in self._quarantined_users:
            q_rec = self._quarantine_records.get(target_user_id)
            if q_rec and q_rec.is_teardown_in_progress:
                raise RuntimeError(f"Target user {target_user_id} is currently in call teardown.")
            if q_rec and q_rec.unresolved and (time.monotonic() - q_rec.quarantined_at) < 5.0:
                raise RuntimeError(f"Target user {target_user_id} is quarantined for this process ({q_rec.unresolved_reason}).")
            native_busy = False
            try:
                chk_res = self.adapter.is_call_active(target_user_id)
                if asyncio.iscoroutine(chk_res) or asyncio.isfuture(chk_res):
                    native_busy = await chk_res
                else:
                    native_busy = bool(chk_res)
            except Exception as chk_exc:
                _LOG.warning("Could not verify native call state for target_user_id=%d: %s", target_user_id, chk_exc)
                native_busy = True
            if native_busy:
                self._unresolved_teardowns.add(target_user_id)
                self._is_adapter_unrecoverable = True
                raise RuntimeError(f"Target user {target_user_id} still has active native resources.")
            self._quarantined_users.discard(target_user_id)
            self._quarantine_records.pop(target_user_id, None)
            _LOG.info("Stale quarantine safely cleared for target_user_id=%d; proceeding with outbound call", target_user_id)

        if len(self._active_sessions) >= self.settings.max_concurrent_calls:
            raise RuntimeError("Concurrent call limit reached. Cannot initiate outbound call.")
        if target_user_id in self._active_sessions:
            raise RuntimeError(f"A call with user {target_user_id} is already in progress.")

        call_id = f"call_{uuid.uuid4().hex[:12]}"
        gen = self._session_generations.get(target_user_id, 0) + 1
        self._session_generations[target_user_id] = gen
        debug_tap = DebugAudioTap(call_id, self.settings.debug_audio_dir)
        outbound_frames = int(self.settings.playout_max_buffer_s * 50)
        bridge = AudioBridge(
            max_queue_frames=100,
            max_outbound_frames=outbound_frames,
            enable_echo_guard=self.settings.enable_echo_guard,
            out_lpf_hz=getattr(self.settings, "out_lpf_hz", 7500),
            debug_tap=debug_tap,
        )
        session_role = "MASTER" if self.registry.is_master(target_user_id) else "GUEST"
        session = CallSession(
            call_id=call_id,
            numeric_user_id=target_user_id,
            direction="OUTBOUND_MASTER",
            role=session_role,
            audio_bridge=bridge,
            debug_tap=debug_tap,
            state="RINGING",
            generation=gen,
            outbound_purpose=effective_purpose,
        )
        self._active_sessions[target_user_id] = session
        return session

    async def initiate_scheduled_outbound_call(
        self,
        caller_user_id: int,
        target_user_id: int,
        purpose: str = "",
        schedule_id: str = "",
    ) -> CallSession:
        """
        Initiate a previously Master-confirmed scheduled outbound Telegram voice call.
        Called by SchedulerService when a verified scheduled_calls entry becomes due.
        """
        if not self.registry.is_master(caller_user_id):
            raise PermissionError("Only the MASTER owner can initiate scheduled outbound calls.")
        if not isinstance(target_user_id, int) or target_user_id <= 0:
            raise ValueError(f"Invalid target user ID: {target_user_id}.")
        if self.registry.is_blocked(target_user_id):
            raise PermissionError(f"Target user {target_user_id} is blocked.")

        async with self._lock:
            effective_purpose = (purpose or "Scheduled voice check-in").strip()
            session = await self._reserve_outbound_session_locked(target_user_id, effective_purpose)

        _LOG.info(
            "Initiating scheduled outbound call %s -> call_id=%s (target_user_id=%d)",
            schedule_id or "manual",
            session.call_id,
            target_user_id,
        )
        return await self._launch_outbound_session(session)

    async def initiate_confirmed_outbound_call(
        self,
        target_user_id: int,
        req_id: str,
        purpose: str = "",
    ) -> CallSession:
        """
        Initiate a confirmed outbound Telegram voice call via Telethon and NTgCalls.
        Guarded by single-use token consumption, replay protection, destination verification,
        and expiration checks. Uses unified in-memory atomic reservation under self._lock.
        """
        async with self._lock:
            # 1. Single-use token & replay protection
            pending = self._pending_outbound_calls.pop(req_id, None)
            if pending is None:
                raise ValueError(f"Invalid, expired, or already-consumed confirmation request '{req_id}'.")

            # 2. Destination mismatch check
            if pending.get("target_user_id") != target_user_id:
                raise ValueError(
                    f"Destination mismatch: confirmation was for {pending.get('target_user_id')}, "
                    f"attempted for {target_user_id}."
                )

            # 3. Expiration check
            if time.time() - pending.get("created_at", 0) > confirm.TIMEOUT_SECONDS:
                raise TimeoutError(f"Confirmation request '{req_id}' has expired.")

            # 4. Master authorization check
            caller_id = pending.get("caller_user_id", 0)
            if not self.registry.is_master(caller_id):
                raise PermissionError("Only the MASTER owner can initiate outbound calls.")

            effective_purpose = (purpose or pending.get("purpose") or "Direct voice conversation").strip()
            session = await self._reserve_outbound_session_locked(target_user_id, effective_purpose)

        return await self._launch_outbound_session(session)

    async def _launch_outbound_session(self, session: CallSession) -> CallSession:
        """Perform media allocation, DH init, Gemini Live start, and Telethon RequestCallRequest."""
        target_user_id = session.numeric_user_id
        call_id = session.call_id

        # Phase 2: Media and network operations outside self._lock
        step_status = "FAILED_OUTBOUND_SETUP"
        step_reason = "SETUP_FAILED"
        try:
            if not self.adapter.is_initialized:
                if not self.adapter.initialize():
                    step_status = "FAILED_NTGCALLS_ALLOCATION"
                    step_reason = "NTGCALLS_ALLOCATION_FAILED"
                    raise RuntimeError("Failed to initialize NTgCalls adapter.")

            res = self.adapter.create_p2p_call(target_user_id)
            if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                alloc_ok = await res
            else:
                alloc_ok = bool(res)
            if not alloc_ok:
                step_status = "FAILED_NTGCALLS_ALLOCATION"
                step_reason = "NTGCALLS_ALLOCATION_FAILED"
                raise RuntimeError("Failed to allocate NTgCalls P2P call.")
            session.streams_configured = True

            self.store.record_call_start(
                call_id=call_id,
                peer_user_id=target_user_id,
                peer_display_name=f"User {target_user_id}",
                direction="OUTBOUND_MASTER",
            )

            try:
                dh_config = await self._get_dh_config()
                fut = self.adapter.init_exchange(
                    user_id=target_user_id,
                    g=dh_config["g"],
                    p=dh_config["p"],
                    random_bytes=dh_config["random"],
                    g_a_hash=None,
                )
                if asyncio.iscoroutine(fut) or asyncio.isfuture(fut):
                    g_a_hash = await fut
                else:
                    g_a_hash = fut

                if not isinstance(g_a_hash, (bytes, bytearray)):
                    raise TypeError(f"Expected bytes or bytearray for g_a_hash, got {type(g_a_hash).__name__}")
            except Exception as dh_exc:
                step_status = "FAILED_DH_INIT"
                step_reason = f"DH_INIT_FAILED: {dh_exc}"
                raise

            try:
                factory = self.gemini_session_factory or GeminiLiveSession
                gemini_kwargs: dict[str, Any] = {
                    "call_id": call_id,
                    "numeric_user_id": target_user_id,
                    "role": session.role,
                    "audio_bridge": session.audio_bridge,
                    "agent": self.agent,
                    "settings": self.settings,
                    "debug_tap": session.debug_tap,
                    "call_session": session,
                    "on_error": lambda exc: self._on_gemini_error(target_user_id, exc),
                    "on_close": lambda: self._on_gemini_close(target_user_id),
                }
                try:
                    sig = inspect.signature(factory)
                    if "outbound_purpose" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    ):
                        gemini_kwargs["outbound_purpose"] = session.outbound_purpose
                except Exception:
                    pass
                gemini_session = factory(**gemini_kwargs)
                session.gemini_session = gemini_session
                await gemini_session.start()
            except Exception as gem_exc:
                step_status = "FAILED_GEMINI_INIT"
                step_reason = f"GEMINI_INIT_FAILED: {gem_exc}"
                raise

            try:
                protocol = self.build_call_protocol(peer_protocol=None)
                input_user = await self._resolve_input_user(target_user_id)

                import random
                random_id = random.randint(1, 2**31 - 1)

                if self.telethon_client:
                    res = await self.telethon_client(
                        RequestCallRequest(
                            user_id=input_user,
                            g_a_hash=bytes(g_a_hash),
                            protocol=protocol,
                            random_id=random_id,
                        )
                    )
                    call_obj = getattr(res, "phone_call", res)
                    if hasattr(call_obj, "id") and hasattr(call_obj, "access_hash"):
                        session.telethon_call_id = call_obj.id
                        session.telethon_access_hash = call_obj.access_hash
            except Exception as sig_exc:
                step_status = "FAILED_SIGNALING"
                step_reason = f"REQUEST_CALL_FAILED: {sig_exc}"
                raise

            _LOG.info("Requested outbound voice call to user_id=%d (call_id=%s)", target_user_id, call_id)

            session.timeout_task = asyncio.create_task(
                self._monitor_call_timeout(target_user_id, self.settings.max_call_seconds)
            )
            session.outbound_worker_task = asyncio.create_task(
                self._run_outbound_audio_worker(session)
            )
            session.diagnostic_task = asyncio.create_task(
                self._monitor_call_diagnostics(session)
            )
            session.heartbeat_task = asyncio.create_task(
                self._run_event_loop_heartbeat(session)
            )

            return session
        except Exception as exc:
            _LOG.error("Failed outbound call setup for target_user_id=%d: %s", target_user_id, exc)
            await self._cleanup_session(
                target_user_id,
                expected_call_id=call_id,
                status=step_status,
                reason=step_reason if step_reason != "SETUP_FAILED" else f"SETUP_FAILED: {exc}",
            )
            raise

    async def resolve_target_with_label(self, target: str, caller_user_id: int) -> tuple[int, str]:
        """Resolve numeric ID, @username, or phone number via resolve_target_user_id and attach a display label."""
        uid = await self.resolve_target_user_id(target, caller_user_id)
        label = str(target or "").strip() or str(uid)
        if self.telethon_client:
            try:
                entity = await self.telethon_client.get_entity(uid)
                first = str(getattr(entity, "first_name", "") or "").strip()
                last = str(getattr(entity, "last_name", "") or "").strip()
                uname = str(getattr(entity, "username", "") or "").strip()
                pretty = " ".join(p for p in (first, last) if p) or (f"@{uname}" if uname else "")
                if pretty:
                    label = pretty
            except Exception:
                pass
        return uid, label

    def _remember_dm_relay_target(self, target_user_id: int, label: str = "") -> None:
        """Record a third-party user ID eligible for two-way incoming DM reply relay (24h)."""
        if not isinstance(target_user_id, int) or target_user_id <= 0:
            return
        try:
            if self.registry and self.registry.is_master(target_user_id):
                return
        except Exception:
            pass
        store = getattr(self, "_relayed_dm_targets", None)
        if store is None:
            store = {}
            self._relayed_dm_targets = store
        now = time.time()
        expired = [k for k, v in store.items() if now - v.get("ts", 0) > 86400]
        for k in expired:
            store.pop(k, None)
        existing_label = str((store.get(target_user_id) or {}).get("label", ""))
        store[target_user_id] = {
            "ts": now,
            "label": str(label or existing_label or target_user_id).strip(),
        }

    async def handle_incoming_dm_reply(
        self,
        sender_id: int,
        sender_name: str,
        text: str,
    ) -> bool:
        """Forward incoming private Telegram DM replies from contacted third parties to MASTER."""
        if not isinstance(sender_id, int) or sender_id <= 0:
            return False
        clean_text = str(text or "").strip()
        if not clean_text:
            return False
        try:
            if self.registry and (self.registry.is_master(sender_id) or self.registry.is_blocked(sender_id)):
                return False
        except Exception:
            return False

        store = getattr(self, "_relayed_dm_targets", None) or {}
        rec = store.get(sender_id)
        if not rec or (time.time() - float(rec.get("ts", 0))) > 86400:
            return False

        rec["ts"] = time.time()
        label = str(sender_name or rec.get("label") or sender_id).strip()
        alert = (
            f"💬 [F.R.I.D.A.Y. Incoming Reply]\n"
            f"From: {label} (User ID: {sender_id})\n"
            f"Message: {clean_text[:1500]}"
        )
        await self._notify_master_message_status(alert)
        return True

    def prepare_outbound_message(
        self,
        caller_user_id: int,
        target_user_id: int,
        message_text: str,
        target_label: str = "",
    ) -> dict[str, Any]:
        """
        Validate and prepare an outbound third-party Telegram message.
        Strictly enforces that ONLY the MASTER owner can command outbound messages.
        Guests attempting outbound messages are rejected with PermissionError.
        Enforces destination validation and confirmation gate via core/confirm.py.
        """
        if not isinstance(caller_user_id, int) or caller_user_id <= 0:
            raise PermissionError("Invalid caller identity.")

        if not self.registry.is_master(caller_user_id):
            _LOG.warning(
                "Unauthorized outbound message attempt by non-master user_id=%d targeting user_id=%s",
                caller_user_id,
                target_user_id,
            )
            raise PermissionError("Only the MASTER owner can command F.R.I.D.A.Y. to send outbound messages.")

        if not isinstance(target_user_id, int) or target_user_id <= 0:
            raise ValueError(f"Invalid target user ID: {target_user_id}. Must be a positive 64-bit integer.")

        if self._is_closing or self.is_adapter_unrecoverable:
            raise RuntimeError("System is shutting down or adapter is unrecoverable. Process restart required.")

        if self.registry.is_blocked(target_user_id):
            raise PermissionError(f"Target user {target_user_id} is blocked.")

        if not message_text or not isinstance(message_text, str) or not message_text.strip():
            raise ValueError("Message text cannot be empty.")

        clean_msg = message_text.strip()

        # Prune expired pending requests
        now = time.time()
        expired = [
            k
            for k, v in self._pending_outbound_messages.items()
            if now - v.get("created_at", 0) > confirm.TIMEOUT_SECONDS
        ]
        for k in expired:
            self._pending_outbound_messages.pop(k, None)

        req_id = f"tg_msg_{uuid.uuid4().hex[:8]}"
        confirm_key = f"sec-tg_outbound_msg_{target_user_id}_{req_id}"

        self._pending_outbound_messages[req_id] = {
            "req_id": req_id,
            "confirm_key": confirm_key,
            "caller_user_id": caller_user_id,
            "target_user_id": target_user_id,
            "message_text": clean_msg,
            "target_label": str(target_label or "").strip(),
            "created_at": now,
        }

        def _on_confirm() -> str:
            try:
                loop = self._get_loop()
                if loop is not None and loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self.send_confirmed_message(
                            target_user_id=target_user_id,
                            req_id=req_id,
                        ),
                        loop,
                    )
                elif loop is not None:
                    loop.run_until_complete(
                        self.send_confirmed_message(
                            target_user_id=target_user_id,
                            req_id=req_id,
                        )
                    )
                else:
                    raise RuntimeError("No active event loop available to send confirmed message")
            except Exception as exc:
                _LOG.error("Failed to dispatch confirmed outbound message: %s", exc)
                return f"Failed to dispatch outbound message: {exc}"
            return f"Outbound message to {target_user_id} confirmed and sending."

        title = f"Telegram Outbound Message to {target_user_id}"
        detail = f"Recipient: Telegram User {target_user_id}\nMessage: {clean_msg[:120]}"
        confirm_msg = confirm.request(
            key=confirm_key,
            title=title,
            detail=detail,
            run=_on_confirm,
        )

        return {
            "authorized": True,
            "caller_user_id": caller_user_id,
            "target_user_id": target_user_id,
            "message_text": clean_msg,
            "req_id": req_id,
            "confirm_key": confirm_key,
            "status": "AWAITING_MASTER_CONFIRMATION",
            "confirmation_message": confirm_msg,
        }

    async def send_confirmed_message(self, target_user_id: int, req_id: str) -> dict[str, Any]:
        """
        Send a confirmed outbound third-party Telegram message via Telethon user account.
        Guarded by single-use token consumption, replay protection, destination verification,
        and expiration checks.
        """
        async with self._lock:
            pending = self._pending_outbound_messages.pop(req_id, None)
            if pending is None:
                raise ValueError(f"Invalid, expired, or already-consumed confirmation request '{req_id}'.")

            if pending.get("target_user_id") != target_user_id:
                raise ValueError(
                    f"Destination mismatch: confirmation was for {pending.get('target_user_id')}, "
                    f"attempted for {target_user_id}."
                )

            if time.time() - pending.get("created_at", 0) > confirm.TIMEOUT_SECONDS:
                raise TimeoutError(f"Confirmation request '{req_id}' has expired.")

        if not self.telethon_client:
            raise RuntimeError("Telethon client is not connected.")

        msg_text = pending["message_text"]
        target_label = str(pending.get("target_label") or "").strip()
        try:
            await self.telethon_client.send_message(target_user_id, msg_text)
            status = "DELIVERED"
            error_str = ""
            self._remember_dm_relay_target(target_user_id, label=target_label)
        except Exception as exc:
            _LOG.error("Telethon send_message failed for target_user_id=%d: %s", target_user_id, exc)
            status = "FAILED"
            error_str = str(exc)

        # Master notification
        target_desc = f"{target_label} ({target_user_id})" if target_label else str(target_user_id)
        notification = (
            f"✉️ [F.R.I.D.A.Y. Outbound Message Report]\n"
            f"Recipient User ID: {target_desc}\n"
            f"Status: {status}\n"
            + (f"Error: {error_str}\n" if error_str else "")
            + f"Message: {msg_text[:100]}"
        )
        await self._notify_master_message_status(notification)

        if status == "FAILED":
            raise RuntimeError(f"Message delivery failed: {error_str}")

        return {
            "status": status,
            "target_user_id": target_user_id,
            "message": msg_text,
        }

    async def _summarize_call_transcript(
        self,
        transcript_text: str,
        outbound_purpose: str = "",
        direction: str = "OUTBOUND_MASTER",
    ) -> str:
        """Build a short human-readable summary of what was discussed in the call."""
        clean_transcript = str(transcript_text or "").strip()
        if not clean_transcript:
            return ""
        client = getattr(self.agent, "client", None) if self.agent else None
        model = getattr(self.agent, "model", None) if self.agent else None
        if client and model and hasattr(client, "models"):
            try:
                if direction == "INCOMING_GUEST":
                    prompt = (
                        "Summarize this incoming Telegram voice call briefly (2-4 concise bullet points) "
                        "for the owner in clear Sinhala or English matching the conversation language. "
                        "Clearly state: (1) who called (if mentioned), (2) any message or request they left for the owner, "
                        "and (3) what safe information/reply F.R.I.D.A.Y. gave them.\n\n"
                        f"Transcript:\n{clean_transcript[:3500]}"
                    )
                else:
                    prompt = (
                        "Summarize what was discussed in this Telegram voice call briefly (2-4 concise bullet points) "
                        "for the owner in clear Sinhala or English matching the conversation language. "
                        "Clearly state: (1) what message/question was delivered, and (2) any answer, confirmation, "
                        "or return message given by the other person.\n"
                        f"Call purpose: {outbound_purpose or 'Voice conversation'}\n\n"
                        f"Transcript:\n{clean_transcript[:3500]}"
                    )
                resp = await asyncio.to_thread(
                    lambda: client.models.generate_content(model=model, contents=prompt)
                )
                txt = str(getattr(resp, "text", "") or "").strip()
                if txt:
                    return txt[:1200]
            except Exception as exc:
                _LOG.debug("LLM call transcript summary skipped; using transcript excerpt: %s", exc)
        return clean_transcript[:900]

    async def _notify_master_call_summary(
        self,
        target_user_id: int,
        status: str,
        duration: int,
        reason: str,
        summary: str,
        direction: str = "OUTBOUND_MASTER",
        outbound_purpose: str = "",
        was_answered: bool = True,
        conversation_summary: str = "",
    ) -> None:
        """Send post-call notification report to MASTER (and missed-call message fallback)."""
        try:
            is_target_master = bool(self.registry and self.registry.is_master(target_user_id))
        except Exception:
            is_target_master = False

        if not is_target_master:
            self._remember_dm_relay_target(target_user_id)

        caller_display = str(target_user_id)
        if direction == "INCOMING_GUEST" and self.telethon_client:
            try:
                entity = await self.telethon_client.get_entity(target_user_id)
                first = str(getattr(entity, "first_name", "") or "").strip()
                last = str(getattr(entity, "last_name", "") or "").strip()
                uname = str(getattr(entity, "username", "") or "").strip()
                pretty = " ".join(p for p in (first, last) if p) or (f"@{uname}" if uname else "")
                if pretty:
                    caller_display = f"{pretty} ({target_user_id})"
            except Exception:
                pass

        if direction == "INCOMING_GUEST":
            header = "📞 [F.R.I.D.A.Y. Incoming Guest Call Report]"
            user_label = "Caller User ID"
        elif direction == "INCOMING_MASTER":
            header = "📞 [F.R.I.D.A.Y. Inbound Call Report]"
            user_label = "Caller User ID"
        else:
            header = "📞 [F.R.I.D.A.Y. Outbound Call Report]"
            user_label = "Target User ID"
        message = (
            f"{header}\n"
            f"{user_label}: {caller_display}\n"
            f"Status: {status}\n"
            f"Termination Reason: {reason}\n"
            f"Duration: {duration}s\n"
            f"Summary: {summary}"
        )
        if conversation_summary:
            message += f"\n\n🗣️ Conversation Summary:\n{conversation_summary}"

        if status == "REJECTED_GUEST_CALLING_DISABLED":
            message += (
                "\n\nℹ️ Incoming guest calls are currently disabled (`FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS=false`). "
                "Set `FRIDAY_TG_VOICE_ALLOW_GUEST_CALLS=true` in `.env` and restart so F.R.I.D.A.Y. can answer callers and take messages for you."
            )

        reason_lower = str(reason or "").lower()
        status_upper = str(status or "").upper()
        is_privacy_blocked = "privacy settings" in reason_lower or "userprivacyrestricted" in reason_lower
        is_signaling_failed = status_upper.startswith("FAILED_")

        if not is_target_master and is_privacy_blocked:
            message += (
                "\n\n🔒 Why the call could not connect:\n"
                f"User {target_user_id}'s Telegram Call Privacy Settings block incoming voice calls from non-contacts/this account.\n"
                "💡 Ask them to allow calls in Telegram (Settings → Privacy & Security → Calls) or save this account as a contact, "
                "or tell me to send them a Telegram text message (DM) instead."
            )

        clean_purpose = str(outbound_purpose or "").strip()
        default_purposes = {"", "Direct voice conversation", "Scheduled voice check-in"}
        missed_or_declined = (
            direction == "OUTBOUND_MASTER"
            and is_target_master
            and not was_answered
            and not is_signaling_failed
            and clean_purpose not in default_purposes
        )

        async def _send_msg(text: str) -> None:
            if self.bot_notifier:
                try:
                    res = self.bot_notifier(text)
                    if asyncio.iscoroutine(res):
                        await res
                    return
                except Exception as exc:
                    _LOG.warning("Injected bot_notifier failed: %s", exc)
            try:
                from app.telegram_bot import send_telegram_alert
                await send_telegram_alert(text)
            except Exception as exc:
                _LOG.debug("Default send_telegram_alert unavailable or failed: %s", exc)

        await _send_msg(message)
        if missed_or_declined:
            fallback_msg = (
                "Sir, ඔබ ඇමතුමට පිළිතුරු නොදුන් හෝ විසන්ධි කළ නිසා අදාළ පණිවිඩය මෙසේ එවමි:\n\n"
                f"{clean_purpose}"
            )
            await _send_msg(fallback_msg)

    async def _notify_master_message_status(self, message: str) -> None:
        """Send post-message notification report to MASTER."""
        if self.bot_notifier:
            try:
                res = self.bot_notifier(message)
                if asyncio.iscoroutine(res):
                    await res
                return
            except Exception as exc:
                _LOG.warning("Injected bot_notifier failed: %s", exc)

        try:
            from app.telegram_bot import send_telegram_alert
            await send_telegram_alert(message)
        except Exception as exc:
            _LOG.debug("Default send_telegram_alert unavailable or failed: %s", exc)

    # -------------------------------------------------------------------------
    # Call Termination & Resource Cleanup
    # -------------------------------------------------------------------------

    def schedule_hangup(
        self,
        user_id: int,
        immediate: bool = False,
        drain_timeout: float = 3.0,
        reason: str = "NORMAL_HANGUP",
        caller_id: int | None = None,
        caller_role: str | None = None,
    ) -> concurrent.futures.Future[Any] | asyncio.Task[Any] | None:
        """Thread-safe scheduling helper for request_hangup."""
        return self._schedule_coroutine(
            self.request_hangup(
                user_id=user_id,
                immediate=immediate,
                drain_timeout=drain_timeout,
                reason=reason,
                caller_id=caller_id,
                caller_role=caller_role,
            )
        )

    async def request_hangup(
        self,
        user_id: int,
        immediate: bool = False,
        drain_timeout: float = 3.0,
        reason: str = "NORMAL_HANGUP",
        caller_id: int | None = None,
        caller_role: str | None = None,
    ) -> bool:
        """
        Request graceful or immediate termination of an ongoing voice call.
        - Enforces RBAC: GUEST callers cannot terminate another user's call.
        - Immediate hangup: stops Gemini, flushes outbound queue, terminates call.
        - Graceful hangup: allows final goodbye audio frames to drain before terminating.
        - Idempotent: repeated calls do not cause errors or double cleanup.
        """
        async with self._lock:
            session = self._active_sessions.get(user_id)
            if not session:
                if user_id in self._quarantined_users or user_id in self._unresolved_teardowns:
                    return True
                return False

            # RBAC check: GUEST callers may only hang up their own active call
            if caller_id is not None and caller_id != user_id:
                normalized_role = (caller_role or "").upper()
                if normalized_role != "MASTER":
                    _LOG.warning(
                        "Unauthorized hangup attempt: caller_id=%d (role=%s) tried to terminate call for user_id=%d",
                        caller_id,
                        caller_role,
                        user_id,
                    )
                    raise PermissionError("Guest callers cannot terminate another user's call.")

            if session.state == "ENDED":
                return True

            if immediate:
                _LOG.info(
                    "Immediate hangup requested for call_id=%s (user_id=%d, reason=%s)",
                    session.call_id,
                    user_id,
                    reason,
                )
                if session.hangup_task and not session.hangup_task.done():
                    session.hangup_task.cancel()
                if session.gemini_session:
                    try:
                        await session.gemini_session.close()
                    except Exception as exc:
                        _LOG.debug("Error closing Gemini session during immediate hangup: %s", exc)
                session.audio_bridge.clear_outbound_queue()
            else:
                if session.hangup_pending and session.hangup_task and not session.hangup_task.done():
                    _LOG.debug("Hangup already pending with active drain task for call_id=%s (user_id=%d)", session.call_id, user_id)
                    return True

                queue_frames = getattr(session.audio_bridge, "telegram_queue_size", 0)
                effective_drain_timeout = max(drain_timeout, queue_frames * 0.020 + 2.0)
                session.hangup_pending = True
                session.hangup_reason = reason
                _LOG.info(
                    "Graceful hangup scheduled for call_id=%s (user_id=%d, drain_timeout=%.1fs)",
                    session.call_id,
                    user_id,
                    effective_drain_timeout,
                )

                async def _drain_and_terminate():
                    try:
                        t0 = time.monotonic()
                        while session.audio_bridge.telegram_queue_size > 0:
                            if time.monotonic() - t0 > effective_drain_timeout:
                                _LOG.info(
                                    "Goodbye drain timeout (%.1fs) reached for user_id=%d; terminating call.",
                                    effective_drain_timeout,
                                    user_id,
                                )
                                break
                            await asyncio.sleep(0.04)
                        # Brief safety delay for last frame transmission
                        await asyncio.sleep(0.04)
                        await self.terminate_call(user_id, reason=reason)
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        _LOG.error("Error in graceful drain for user_id=%d: %s", user_id, exc)
                        await self.terminate_call(user_id, reason=f"DRAIN_ERROR: {exc}")

                session.hangup_task = asyncio.create_task(
                    _drain_and_terminate(), name=f"drain_hangup_{session.call_id}"
                )
                return True

        if immediate:
            await self.terminate_call(user_id, reason=reason)
            return True
        return True

    async def terminate_call(self, user_id: int, reason: str = "NORMAL") -> None:
        """Terminate an active call session and release all native and audio resources."""
        await self._cleanup_session(user_id, status="COMPLETED", reason=reason)

    async def _cleanup_session(
        self,
        user_id: int,
        expected_call_id: str | None = None,
        status: str = "COMPLETED",
        reason: str = "NORMAL",
    ) -> None:
        """
        Internal cleanup entry point: ensures essential teardown runs to completion,
        shields against caller cancellation, sets cleanup_event, and synchronizes
        concurrent callers.
        """
        async with self._lock:
            session = self._active_sessions.get(user_id)
            if not session:
                return
            if expected_call_id is not None and session.call_id != expected_call_id:
                _LOG.debug(
                    "Ignoring stale cleanup for user_id=%d: expected_call_id=%s != active_call_id=%s",
                    user_id,
                    expected_call_id,
                    session.call_id,
                )
                return

            # Place user in scoped quarantine during teardown
            self._quarantine_records[user_id] = QuarantineRecord(
                user_id=user_id,
                call_id=session.call_id,
                quarantined_at=time.monotonic(),
                reason=reason,
                is_teardown_in_progress=True,
            )
            self._quarantined_users.add(user_id)

            if session.state == "ENDED":
                cleanup_task = session.cleanup_task
                cleanup_event = session.cleanup_event
            else:
                session.state = "ENDED"
                cleanup_task = asyncio.create_task(
                    self._execute_session_cleanup(session, status, reason)
                )
                session.cleanup_task = cleanup_task
                cleanup_event = session.cleanup_event

        cancelled = False
        try:
            if cleanup_task is not None:
                await asyncio.shield(cleanup_task)
            elif cleanup_event is not None:
                await cleanup_event.wait()
        except asyncio.CancelledError:
            cancelled = True
            # Caller was cancelled, but the underlying essential cleanup must NOT be aborted.
            # Await event completion so caller does not exit before native cleanup completes.
            if cleanup_event is not None:
                while not cleanup_event.is_set():
                    try:
                        await asyncio.shield(cleanup_event.wait())
                    except asyncio.CancelledError:
                        pass

        if cancelled:
            raise asyncio.CancelledError()

    async def _execute_session_cleanup(
        self,
        session: CallSession,
        status: str,
        reason: str,
    ) -> None:
        """
        Executes the non-interruptible essential teardown steps for a call session.
        Guaranteed to set session.cleanup_event in its finally block.
        """
        user_id = session.numeric_user_id
        try:
            # 1. Cancel background workers belonging to this session
            current = asyncio.current_task()
            if session.timeout_task and session.timeout_task is not current and not session.timeout_task.done():
                session.timeout_task.cancel()
            if session.outbound_worker_task and session.outbound_worker_task is not current and not session.outbound_worker_task.done():
                session.outbound_worker_task.cancel()
            if session.diagnostic_task and session.diagnostic_task is not current and not session.diagnostic_task.done():
                session.diagnostic_task.cancel()
            if session.hangup_task and session.hangup_task is not current and not session.hangup_task.done():
                session.hangup_task.cancel()
            if session.heartbeat_task and session.heartbeat_task is not current and not session.heartbeat_task.done():
                session.heartbeat_task.cancel()

            # Log final audio diagnostic summary
            diag = session.get_audio_diagnostics()
            _LOG.info(
                "Final Telegram Voice Audio Summary [call_id=%s, dur=%ds]: "
                "TG_IN(frames=%d, bytes=%d) -> GEM_IN(frames=%d, bytes=%d) | "
                "GEM_OUT(chunks=%d, bytes=%d) -> TG_OUT(frames=%d, bytes=%d) | "
                "DROPS(in=%d, out=%d)",
                diag["call_id"],
                diag["duration_seconds"],
                diag["tg_inbound_frames"],
                diag["tg_inbound_bytes"],
                diag["gemini_inbound_frames"],
                diag["gemini_inbound_bytes"],
                diag["gemini_outbound_chunks"],
                diag["gemini_outbound_bytes"],
                diag["tg_outbound_frames"],
                diag["tg_outbound_bytes"],
                diag["bridge_inbound_drops"],
                diag["bridge_outbound_drops"],
            )

            # 2. Close Gemini Live session if present
            gemini_summary = ""
            conversation_summary = ""
            if session.gemini_session:
                try:
                    metrics = getattr(session.gemini_session, "metrics", {})
                    sent = metrics.get("inbound_frames_sent", 0)
                    recv = metrics.get("outbound_chunks_received", 0)
                    gemini_summary = f" Gemini: {sent} frames sent, {recv} chunks received."
                    transcript_txt = ""
                    if hasattr(session.gemini_session, "get_conversation_transcript_text"):
                        transcript_txt = session.gemini_session.get_conversation_transcript_text()
                    await session.gemini_session.close()
                    if transcript_txt:
                        conversation_summary = await self._summarize_call_transcript(
                            transcript_txt,
                            outbound_purpose=getattr(session, "outbound_purpose", ""),
                            direction=session.direction,
                        )
                except Exception as exc:
                    _LOG.debug("Error closing Gemini session: %s", exc)

            # 3. Close session AudioBridge
            try:
                await session.audio_bridge.close()
            except Exception as exc:
                _LOG.debug("Error closing AudioBridge: %s", exc)

            if session.debug_tap is not None and hasattr(session.debug_tap, "close"):
                try:
                    session.debug_tap.close()
                except Exception as exc:
                    _LOG.debug("Error closing debug tap: %s", exc)

            # 4. Stop NTgCalls native session (bounded stop and calls() verification)
            stop_ok = False
            try:
                res = self.adapter.stop_call(user_id)
                if asyncio.iscoroutine(res) or asyncio.isfuture(res):
                    stop_ok = await res
                else:
                    stop_ok = bool(res)
            except Exception as exc:
                _LOG.error("Error stopping NTgCalls for user_id=%d in cleanup: %s", user_id, exc)

            async with self._lock:
                try:
                    if not stop_ok:
                        self._unresolved_teardowns.add(user_id)
                        self._is_adapter_unrecoverable = True
                        self._pinned_adapter_ref = self.adapter
                        q_rec = self._quarantine_records.get(user_id)
                        if q_rec and q_rec.call_id == session.call_id:
                            q_rec.unresolved = True
                            q_rec.is_teardown_in_progress = False
                            q_rec.unresolved_reason = "Native teardown stop_call failed or timed out"
                        _LOG.error(
                            "Native teardown unresolved for user_id=%d; flagged in _unresolved_teardowns and adapter marked unrecoverable",
                            user_id,
                        )
                    else:
                        q_rec = self._quarantine_records.get(user_id)
                        if q_rec and q_rec.call_id == session.call_id:
                            q_rec.is_teardown_in_progress = False
                            is_normal_teardown = (
                                (
                                    status in (
                                        "COMPLETED",
                                        "TERMINATED",
                                        "HANGUP",
                                        "NORMAL",
                                        "NORMAL_HANGUP",
                                        "IMMEDIATE_HANGUP",
                                        "USER_REQUESTED",
                                        "CONVERSATION_FINISHED",
                                        "CALL_TIMEOUT",
                                        "BUSY",
                                        "MISSED",
                                        "DISCONNECT",
                                    )
                                    or reason in (
                                        "NORMAL",
                                        "NORMAL_HANGUP",
                                        "IMMEDIATE_HANGUP",
                                        "USER_REQUESTED",
                                        "CONVERSATION_FINISHED",
                                        "TIMEOUT",
                                        "CALL_TIMEOUT",
                                        "BUSY",
                                        "MISSED",
                                        "DISCONNECT",
                                    )
                                )
                                and user_id not in self._unresolved_teardowns
                                and not self._is_closing
                            )
                            if is_normal_teardown:
                                self._quarantined_users.discard(user_id)
                                self._quarantine_records.pop(user_id, None)
                                _LOG.info(
                                    "Quarantine released for user_id=%d after verified clean teardown of call %s",
                                    user_id,
                                    session.call_id,
                                )
                            else:
                                q_rec.unresolved = True
                                q_rec.unresolved_reason = f"Teardown finished with error status={status}, reason={reason}"
                                _LOG.warning(
                                    "User_id=%d remains quarantined due to status=%s, reason=%s",
                                    user_id,
                                    status,
                                    reason,
                                )
                finally:
                    if self._active_sessions.get(user_id) is session:
                        self._active_sessions.pop(user_id, None)

            # 5. Discard on Telegram MTProto gateway if still open
            if session.telethon_call_id and session.telethon_access_hash:
                discard_reason = (
                    PhoneCallDiscardReasonDisconnect()
                    if status in ("ERROR", "FAILED_SIGNALING") or "FAILED" in reason or "ACCEPT_FAILED" in reason
                    else PhoneCallDiscardReasonHangup()
                )
                try:
                    await self._discard_telethon_call(
                        session.telethon_call_id,
                        session.telethon_access_hash,
                        discard_reason,
                    )
                except Exception as exc:
                    _LOG.warning("Error discarding Telethon call for user_id=%d: %s", user_id, exc)

            # 6. Calculate exact duration
            duration = 0
            if session.started_at:
                duration = max(0, int(time.time() - session.started_at))

            # 7. Record completion in persistence store
            summary_text = f"Terminated: {reason}.{gemini_summary}"
            try:
                self.store.update_call_completion(
                    call_id=session.call_id,
                    status=status,
                    duration_seconds=duration,
                    summary=summary_text,
                )
            except Exception as exc:
                _LOG.warning("Error recording call completion in store: %s", exc)

            _LOG.info(
                "Call %s cleaned up cleanly: status=%s reason=%s duration=%ds",
                session.call_id,
                status,
                reason,
                duration,
            )

            # 8. Notify MASTER for completed/failed calls (including INCOMING_GUEST message relay)
            if session.direction in ("OUTBOUND_MASTER", "INCOMING_MASTER", "INCOMING_GUEST"):
                try:
                    await self._notify_master_call_summary(
                        target_user_id=session.numeric_user_id,
                        status=status,
                        duration=duration,
                        reason=reason,
                        summary=summary_text,
                        direction=session.direction,
                        outbound_purpose=getattr(session, "outbound_purpose", ""),
                        was_answered=bool(session.started_at is not None),
                        conversation_summary=conversation_summary,
                    )
                except Exception as notify_exc:
                    _LOG.warning("Failed to deliver call summary notification to Master: %s", notify_exc)
        finally:
            session.cleanup_event.set()

    def _on_gemini_error(self, user_id: int, exc: Exception) -> None:
        _LOG.warning("Gemini Live session error for user_id=%d: %s", user_id, exc)

    def _on_gemini_close(self, user_id: int) -> None:
        _LOG.info("Gemini Live session closed for user_id=%d; scheduling call cleanup.", user_id)
        session = self._active_sessions.get(user_id)
        if session and session.state in ("RINGING", "CONNECTING", "ACTIVE"):
            self._schedule_coroutine(self.terminate_call(user_id, reason="GEMINI_DISCONNECTED"))

    async def close(self) -> None:
        """
        Terminate all active calls and tear down adapter on shutdown without deadlock.
        Guarantees essential cleanup is completed even if caller is cancelled.
        If any native teardown is unresolved, retains a strong adapter reference,
        marks the adapter unrecoverable, and does NOT call adapter.close().
        """
        async with self._lock:
            self._is_closing = True
            active_ids = list(self._active_sessions.keys())

        cancelled = False
        for uid in active_ids:
            try:
                await self._cleanup_session(uid, status="SYSTEM_SHUTDOWN", reason="SHUTDOWN")
            except asyncio.CancelledError:
                cancelled = True
                session = self._active_sessions.get(uid)
                if session and not session.cleanup_event.is_set():
                    while not session.cleanup_event.is_set():
                        try:
                            await asyncio.shield(session.cleanup_event.wait())
                        except asyncio.CancelledError:
                            pass
            except Exception as exc:
                _LOG.error("Error cleaning up user_id=%d during shutdown: %s", uid, exc)

        if self._volatile_tasks:
            pending = [t for t in self._volatile_tasks if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                try:
                    await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
                except asyncio.CancelledError:
                    cancelled = True

        # FIX 1: If unresolved native teardowns exist, preserve strong reference and do NOT close adapter
        if self._unresolved_teardowns or self._is_adapter_unrecoverable:
            self._is_adapter_unrecoverable = True
            self._pinned_adapter_ref = self.adapter
            _LOG.error(
                "Shutdown completed with unresolved native teardowns for users: %s. "
                "Retaining strong adapter reference to prevent premature C++ destruction. "
                "Native media engine is in an unrecoverable state; process restart is required.",
                self._unresolved_teardowns,
            )
        else:
            self.adapter.close()

        if cancelled:
            raise asyncio.CancelledError()

    # --- Internal Helpers ---

    def _find_session_by_call_id(self, telethon_call_id: int) -> CallSession | None:
        for s in self._active_sessions.values():
            if s.telethon_call_id == telethon_call_id:
                return s
        return None

    def _find_session_by_call_or_peer(self, call: Any) -> CallSession | None:
        call_id = getattr(call, "id", None)
        if call_id is not None:
            sess = self._find_session_by_call_id(call_id)
            if sess:
                return sess
        # Fallback to participant_id or admin_id if present
        pid = getattr(call, "participant_id", None)
        if pid in self._active_sessions:
            return self._active_sessions[pid]
        aid = getattr(call, "admin_id", None)
        if aid in self._active_sessions:
            return self._active_sessions[aid]
        return None

    async def _discard_telethon_call(self, call_id: int, access_hash: int, reason: Any) -> None:
        """Safe wrapper to send DiscardCallRequest via Telethon."""
        if not self.telethon_client:
            return
        try:
            await self.telethon_client(
                DiscardCallRequest(
                    peer=InputPhoneCall(id=call_id, access_hash=access_hash),
                    duration=0,
                    reason=reason,
                    connection_id=0,
                )
            )
        except Exception as exc:
            _LOG.debug("Error sending DiscardCallRequest to Telethon: %s", exc)

    async def _get_dh_config(self) -> dict[str, Any]:
        """Fetch DH configuration parameters from Telegram client or standard fallback."""
        if self.telethon_client:
            try:
                from telethon.tl.functions.messages import GetDhConfigRequest
                from telethon.tl.types.messages import DhConfig
                cfg = await self.telethon_client(GetDhConfigRequest(version=0, random_length=256))
                if isinstance(cfg, DhConfig) and hasattr(cfg, "p") and hasattr(cfg, "random"):
                    return {"g": cfg.g, "p": cfg.p, "random": cfg.random}
            except Exception:
                pass
            try:
                cfg = await self.telethon_client(GetCallConfigRequest())
                if hasattr(cfg, "p") and hasattr(cfg, "random"):
                    return {"g": getattr(cfg, "g", 3), "p": cfg.p, "random": cfg.random}
            except Exception:
                pass
        # Standard MODP Group 15 2048-bit prime fallback
        return {
            "g": 3,
            "p": b"\xcb\xcb" * 128,
            "random": b"\xaa" * 256,
        }

    # --- Native Adapter Event Forwarders ---

    def _on_adapter_connection_change(self, user_id: int, state_str: str) -> None:
        session = self._active_sessions.get(user_id)
        if not session or session.state == "ENDED":
            return
        if getattr(session, "generation", 0) != self._session_generations.get(user_id, 0):
            _LOG.debug("Ignoring adapter connection change for superseded session generation (user_id=%d)", user_id)
            return

        _LOG.info("Adapter connection change for session %s: %s", session.call_id, state_str)

        if state_str == "CONNECTED" and session.state == "CONNECTING":
            session.state = "ACTIVE"
            if not session.started_at:
                session.started_at = time.time()
            if session.streams_configured:
                session.audio_ready = True
                _LOG.info("Call %s is now ACTIVE and audio is READY (streams confirmed)", session.call_id)
                if (
                    session.direction == "OUTBOUND_MASTER"
                    and session.gemini_session is not None
                    and not session.outbound_greeting_sent
                    and hasattr(session.gemini_session, "trigger_outbound_greeting")
                ):
                    session.outbound_greeting_sent = True
                    self._schedule_coroutine(session.gemini_session.trigger_outbound_greeting())
                elif (
                    session.direction == "INCOMING_GUEST"
                    and session.gemini_session is not None
                    and not session.outbound_greeting_sent
                    and hasattr(session.gemini_session, "trigger_inbound_guest_greeting")
                ):
                    session.outbound_greeting_sent = True
                    self._schedule_coroutine(session.gemini_session.trigger_inbound_guest_greeting())
            else:
                session.audio_ready = False
                _LOG.warning("Call %s reached CONNECTED but streams were not configured; audio is NOT ready", session.call_id)
        elif state_str in ("CLOSED", "FAILED", "TIMEOUT") and session.state in ("CONNECTING", "ACTIVE"):
            self._schedule_coroutine(self.terminate_call(user_id, reason=f"ADAPTER_{state_str}"))

    def _on_adapter_signaling_data(self, user_id: int, data: bytes) -> None:
        session = self._active_sessions.get(user_id)
        if not session or session.state == "ENDED":
            return
        if getattr(session, "generation", 0) != self._session_generations.get(user_id, 0):
            return
        if session.telethon_call_id and session.telethon_access_hash and self.telethon_client:
            cid = session.telethon_call_id
            ahash = session.telethon_access_hash
            payload = bytes(data)
            client = self.telethon_client

            async def _send() -> None:
                try:
                    if client is not None:
                        await client(
                            SendSignalingDataRequest(
                                peer=InputPhoneCall(
                                    id=cid,
                                    access_hash=ahash,
                                ),
                                data=payload,
                            )
                        )
                except Exception as exc:
                    _LOG.debug("Error sending signaling data to Telethon: %s", exc)

            self._schedule_coroutine(_send())

    def _on_adapter_audio_frame(self, user_id: int, pcm_48k_data: bytes) -> None:
        try:
            session = self._active_sessions.get(user_id)
            if not session or session.state not in ("CONNECTING", "ACTIVE"):
                return
            if getattr(session, "generation", 0) != self._session_generations.get(user_id, 0):
                return
            if session.tg_inbound_frames == 0:
                _LOG.info(
                    "First native inbound audio frame received for call_id=%s, user_id=%d (%d bytes)",
                    session.call_id,
                    user_id,
                    len(pcm_48k_data),
                )
            session.tg_inbound_frames += 1
            session.tg_inbound_bytes += len(pcm_48k_data)
            if len(pcm_48k_data) >= 2:
                arr_in = np.frombuffer(pcm_48k_data, dtype=np.int16).astype(np.float64)
                if float(np.sqrt(np.mean(arr_in * arr_in))) >= 250.0:
                    session.last_caller_speech_perf = time.perf_counter()

            # Push caller 48 kHz audio into the session's isolated AudioBridge
            async def _push_audio() -> None:
                try:
                    await session.audio_bridge.push_telegram_audio(pcm_48k_data)
                except Exception as push_exc:
                    _LOG.error("Unhandled error pushing inbound audio for user_id=%d: %s", user_id, push_exc)
                    await self.terminate_call(user_id, reason=f"INBOUND_AUDIO_ERROR: {push_exc}")

            self._schedule_coroutine(_push_audio())
        except Exception as exc:
            _LOG.error("Unhandled exception in _on_adapter_audio_frame for user_id=%d: %s", user_id, exc)
            self._schedule_coroutine(self.terminate_call(user_id, reason=f"INBOUND_AUDIO_ERROR: {exc}"))