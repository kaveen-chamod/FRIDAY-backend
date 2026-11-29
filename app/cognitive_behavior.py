from __future__ import annotations

import enum
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from app.proactive_engine import (
    EventType,
    EvidenceItem,
    EvidenceProvenance,
    InterventionDecision,
    InterventionLevel,
    ProactiveDecisionEngine,
    ProactiveEvent,
    SafetyClassification,
    UserActivityContext,
)
from core.vocal_behavior import strip_visual_tags

_LOG = logging.getLogger("friday.cognitive_behavior")


class InterruptionStyle(str, enum.Enum):
    CONSERVATIVE = "conservative"  # Only critical and high-confidence alerts
    BALANCED = "balanced"          # Normal proactive balance
    URGENT_ONLY = "urgent_only"    # Strictly critical physical/electrical/thermal hazards


@dataclass
class UserInterruptionPreferences:
    """User-specific interruption and communication preferences."""
    user_id: str = "default_user"
    quiet_mode: bool = False
    guardian_mode: bool = False
    voice_notifications_enabled: bool = True
    min_voice_priority: str = "IMPORTANT"  # "CRITICAL", "IMPORTANT", "ALL"
    custom_cooldown_seconds: float = 60.0
    interruption_style: InterruptionStyle = InterruptionStyle.BALANCED

    def as_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "quiet_mode": self.quiet_mode,
            "guardian_mode": self.guardian_mode,
            "voice_notifications_enabled": self.voice_notifications_enabled,
            "min_voice_priority": self.min_voice_priority,
            "custom_cooldown_seconds": self.custom_cooldown_seconds,
            "interruption_style": self.interruption_style.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> UserInterruptionPreferences:
        style_raw = str(data.get("interruption_style", "balanced")).lower()
        try:
            style = InterruptionStyle(style_raw)
        except ValueError:
            style = InterruptionStyle.BALANCED

        return cls(
            user_id=str(data.get("user_id", "default_user")),
            quiet_mode=bool(data.get("quiet_mode", False)),
            guardian_mode=bool(data.get("guardian_mode", False)),
            voice_notifications_enabled=bool(data.get("voice_notifications_enabled", True)),
            min_voice_priority=str(data.get("min_voice_priority", "IMPORTANT")).upper(),
            custom_cooldown_seconds=float(data.get("custom_cooldown_seconds", 60.0)),
            interruption_style=style,
        )


@dataclass
class QueuedNotification:
    decision: InterventionDecision
    client_type: str
    queued_at: float
    spoken_text: str
    expiration_seconds: float = 180.0

    def is_expired(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return (current - self.queued_at) > self.expiration_seconds


class CognitiveBehaviorCoordinator:
    """
    Coordinates context-aware UX and cognitive behavior for F.R.I.D.A.Y.
    Enforces intelligent interruption policies, natural pause detection,
    alert deduplication, user-specific preferences, and canonical scenario responses.
    """

    # Canonical Spoken Phrases for Scenarios
    PHRASE_SCENARIO_A = (
        "Wait a moment. This appears to be a bare LED connected directly to a 9V battery. "
        "Without suitable current limiting, the LED may be damaged. "
        "Please verify the resistor and circuit connections before powering it."
    )
    PHRASE_SCENARIO_B_DEFAULT = (
        "I noticed this is the same error you've encountered several times. "
        "The issue appears to be a missing closing bracket. I can show you the exact correction."
    )
    PHRASE_SCENARIO_C = (
        "The temperature is above the configured safe operating limit. "
        "Please stop the operation and inspect the hardware."
    )
    PHRASE_SCENARIO_D = (
        "I noticed a possible improvement to your current workflow. "
        "I'll keep it available until you're ready."
    )

    def __init__(
        self,
        agent: Any = None,
        proactive_engine: ProactiveDecisionEngine | None = None,
    ) -> None:
        self.agent = agent
        self.proactive_engine = proactive_engine or ProactiveDecisionEngine()
        self._lock = threading.Lock()
        self._user_preferences: dict[str, UserInterruptionPreferences] = {}
        self._pending_pause_queue: list[QueuedNotification] = []
        self._last_user_speech_time: float = 0.0
        self._last_user_typing_time: float = 0.0

    # -------------------------------------------------------------------------
    # Preferences Management
    # -------------------------------------------------------------------------
    def get_preferences(self, user_id: str = "default_user") -> UserInterruptionPreferences:
        with self._lock:
            if user_id not in self._user_preferences:
                self._user_preferences[user_id] = UserInterruptionPreferences(user_id=user_id)
            return self._user_preferences[user_id]

    def update_preferences(
        self,
        user_id: str,
        quiet_mode: bool | None = None,
        guardian_mode: bool | None = None,
        voice_notifications_enabled: bool | None = None,
        min_voice_priority: str | None = None,
        custom_cooldown_seconds: float | None = None,
        interruption_style: str | None = None,
    ) -> UserInterruptionPreferences:
        with self._lock:
            pref = self._user_preferences.get(user_id)
            if pref is None:
                pref = UserInterruptionPreferences(user_id=user_id)
                self._user_preferences[user_id] = pref

            if quiet_mode is not None:
                pref.quiet_mode = bool(quiet_mode)
            if guardian_mode is not None:
                pref.guardian_mode = bool(guardian_mode)
            if voice_notifications_enabled is not None:
                pref.voice_notifications_enabled = bool(voice_notifications_enabled)
            if min_voice_priority is not None:
                pref.min_voice_priority = str(min_voice_priority).upper()
            if custom_cooldown_seconds is not None:
                pref.custom_cooldown_seconds = max(5.0, min(600.0, float(custom_cooldown_seconds)))
            if interruption_style is not None:
                try:
                    pref.interruption_style = InterruptionStyle(str(interruption_style).lower())
                except ValueError:
                    pass

            return pref

    # -------------------------------------------------------------------------
    # User Context Detection
    # -------------------------------------------------------------------------
    def notify_user_activity(self, is_speaking: bool = False, is_typing: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if is_speaking:
                self._last_user_speech_time = now
            if is_typing:
                self._last_user_typing_time = now

    def get_activity_context(self, user_id: str = "default_user") -> UserActivityContext:
        pref = self.get_preferences(user_id)
        now = time.monotonic()
        with self._lock:
            speaking = (now - self._last_user_speech_time) < 1.8
            typing = (now - self._last_user_typing_time) < 3.0

        penalty = 0.0
        if pref.interruption_style == InterruptionStyle.CONSERVATIVE:
            penalty = 0.25
        elif pref.interruption_style == InterruptionStyle.URGENT_ONLY:
            penalty = 0.50

        return UserActivityContext(
            is_speaking=speaking,
            is_typing=typing,
            quiet_mode=pref.quiet_mode,
            guardian_mode=pref.guardian_mode,
            custom_suppression_penalty=penalty,
        )

    # -------------------------------------------------------------------------
    # Scenario Evaluation & Canonical Cognitive Response
    # -------------------------------------------------------------------------
    def evaluate_scenario_a_battery_led(
        self,
        has_9v_battery: bool,
        has_led: bool,
        has_resistor: bool,
        series_resistance_ohms: float = 0.0,
        user_id: str = "default_user",
    ) -> InterventionDecision:
        """
        SCENARIO A — USER CONNECTING A BATTERY TO AN LED
        F.R.I.D.A.Y. observes a possible direct 9V battery-to-bare-LED connection.
        If verified without suitable current limiting (R < 350 ohms):
        Intervenes immediately with canonical phrase.
        """
        is_hazard = has_9v_battery and has_led and (not has_resistor or series_resistance_ohms < 350.0)
        confidence = 0.98 if is_hazard else 0.20
        severity = 0.98 if is_hazard else 0.10

        event = ProactiveEvent(
            event_id="scenario_a_led_hazard",
            event_type=EventType.CIRCUIT_DAMAGE_RISK,
            source="circuit_simulation",
            severity=severity,
            confidence=confidence,
            affected_component="Bare LED Circuit",
            recommended_action=self.PHRASE_SCENARIO_A,
            safety_classification=(
                SafetyClassification.HAZARD_CRITICAL if is_hazard else SafetyClassification.INFORMATIONAL
            ),
            evidence=[
                EvidenceItem(
                    label="Electrical Rule Check",
                    provenance=EvidenceProvenance.DATASHEET_VERIFIED,
                    details="9V source with insufficient series resistance (<350 ohms)",
                    confidence=confidence,
                )
            ],
        )

        ctx = self.get_activity_context(user_id)
        decision = self.proactive_engine.evaluate_event(event, context=ctx)
        return decision

    def evaluate_scenario_b_repeated_error(
        self,
        error_name: str,
        occurrence_count: int,
        error_detail: str = "missing closing bracket",
        user_id: str = "default_user",
    ) -> InterventionDecision:
        """
        SCENARIO B — USER REPEATING A CODE ERROR
        When repeated occurrences are detected (>= 2):
        Delivers non-intrusive contextual correction.
        """
        is_repeated = occurrence_count >= 2
        severity = 0.55 if is_repeated else 0.10
        confidence = 0.95 if is_repeated else 0.50

        phrase = (
            f"I noticed this is the same error you've encountered several times. "
            f"The issue appears to be a {error_detail}. I can show you the exact correction."
        )

        event = ProactiveEvent(
            event_id=f"scenario_b_repeated_error_{error_name}",
            event_type=EventType.REPEATED_MISTAKE if is_repeated else EventType.PROGRAMMING_ERROR,
            source="python_code_buffer",
            severity=severity,
            confidence=confidence,
            affected_component=f"Code Editor ({error_name})",
            recommended_action=phrase,
            safety_classification=SafetyClassification.ADVISORY if is_repeated else SafetyClassification.INFORMATIONAL,
            evidence=[
                EvidenceItem(
                    label="AST Error History",
                    provenance=EvidenceProvenance.SANDBOX_VERIFIED,
                    details=f"Error '{error_name}' repeated {occurrence_count} times.",
                    confidence=confidence,
                )
            ],
        )

        ctx = self.get_activity_context(user_id)
        decision = self.proactive_engine.evaluate_event(event, context=ctx)
        return decision

    def evaluate_scenario_c_temperature_risk(
        self,
        measured_temp_c: float,
        safe_limit_c: float = 80.0,
        component_name: str = "Drive Motor Junction",
        user_id: str = "default_user",
    ) -> InterventionDecision:
        """
        SCENARIO C — TEMPERATURE RISK
        Operating temperature exceeds configured limit.
        Intervenes urgently with canonical hardware warning.
        """
        is_exceeded = measured_temp_c >= safe_limit_c
        severity = 0.95 if is_exceeded else 0.15
        confidence = 0.98 if is_exceeded else 0.50

        event = ProactiveEvent(
            event_id=f"scenario_c_thermal_{component_name}",
            event_type=EventType.THERMAL_HAZARD,
            source="thermal_sensor",
            severity=severity,
            confidence=confidence,
            affected_component=component_name,
            recommended_action=self.PHRASE_SCENARIO_C,
            safety_classification=(
                SafetyClassification.HAZARD_CRITICAL if is_exceeded else SafetyClassification.INFORMATIONAL
            ),
            evidence=[
                EvidenceItem(
                    label="Thermal Telemetry Sensor",
                    provenance=EvidenceProvenance.AI_ESTIMATED,
                    details=f"{measured_temp_c:.1f}°C exceeds safe operating limit of {safe_limit_c:.1f}°C"
                    if is_exceeded else f"{measured_temp_c:.1f}°C operating within safe limit of {safe_limit_c:.1f}°C",
                    confidence=confidence,
                )
            ],
        )

        ctx = self.get_activity_context(user_id)
        decision = self.proactive_engine.evaluate_event(event, context=ctx)
        return decision

    def evaluate_scenario_d_workflow_improvement(
        self,
        suggestion: str = "Enable automated test runner watch mode",
        user_id: str = "default_user",
    ) -> InterventionDecision:
        """
        SCENARIO D — NON-URGENT IMPROVEMENT
        Workflow optimization kept available on HUD without interrupting user.
        """
        event = ProactiveEvent(
            event_id="scenario_d_workflow",
            event_type=EventType.EFFICIENCY_SUGGESTION,
            source="workflow_monitor",
            severity=0.40,
            confidence=0.85,
            affected_component="Workflow Optimizer",
            recommended_action=f"{self.PHRASE_SCENARIO_D} Detail: {suggestion}",
            safety_classification=SafetyClassification.INFORMATIONAL,
            evidence=[
                EvidenceItem(
                    label="Workflow Heuristics",
                    provenance=EvidenceProvenance.SANDBOX_VERIFIED,
                    details=suggestion,
                    confidence=0.85,
                )
            ],
        )

        ctx = self.get_activity_context(user_id)
        decision = self.proactive_engine.evaluate_event(event, context=ctx)
        return decision

    def evaluate_scenario_e_intensive_work(
        self,
        event: ProactiveEvent,
        user_is_speaking: bool = False,
        user_is_typing: bool = False,
        user_id: str = "default_user",
    ) -> InterventionDecision:
        """
        SCENARIO E — USER IS WORKING INTENSIVELY
        Avoid interrupting for minor suggestions; queue them until suitable opportunity.
        Never suppress a sufficiently verified critical safety alert solely because user is busy.
        """
        self.notify_user_activity(is_speaking=user_is_speaking, is_typing=user_is_typing)
        ctx = self.get_activity_context(user_id)
        decision = self.proactive_engine.evaluate_event(event, context=ctx)
        return decision

    # -------------------------------------------------------------------------
    # Natural Pause Queue Management
    # -------------------------------------------------------------------------
    def queue_for_natural_pause(
        self,
        decision: InterventionDecision,
        client_type: str = "web",
        spoken_text: str = "",
    ) -> QueuedNotification:
        """Store an important or non-urgent notification until user pauses speech."""
        with self._lock:
            queued = QueuedNotification(
                decision=decision,
                client_type=client_type,
                queued_at=time.monotonic(),
                spoken_text=spoken_text or decision.recommended_action,
            )
            self._pending_pause_queue.append(queued)
            if len(self._pending_pause_queue) > 50:
                self._pending_pause_queue.pop(0)
            return queued

    def get_pending_notifications(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            # Prune expired
            self._pending_pause_queue = [q for q in self._pending_pause_queue if not q.is_expired(now)]
            return [
                {
                    "event_id": q.decision.event_id,
                    "level": q.decision.level.value,
                    "reason": q.decision.reason,
                    "spoken_text": q.spoken_text,
                    "client_type": q.client_type,
                    "queued_at": q.queued_at,
                }
                for q in self._pending_pause_queue
            ]

    def flush_on_natural_pause(self) -> list[QueuedNotification]:
        """Called when user stops speaking or a natural conversational pause occurs."""
        now = time.monotonic()
        with self._lock:
            valid = [q for q in self._pending_pause_queue if not q.is_expired(now)]
            self._pending_pause_queue.clear()
            return valid
