from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence
from uuid import uuid4

_LOG = logging.getLogger("friday.proactive_engine")


class EventType(str, Enum):
    PHYSICAL_HAZARD = "PHYSICAL_HAZARD"
    ELECTRICAL_HAZARD = "ELECTRICAL_HAZARD"
    CIRCUIT_DAMAGE_RISK = "CIRCUIT_DAMAGE_RISK"
    THERMAL_HAZARD = "THERMAL_HAZARD"
    COLLISION_RISK = "COLLISION_RISK"
    COLLISION_HAZARD = "COLLISION_HAZARD"
    CIRCUIT_ANOMALY = "CIRCUIT_ANOMALY"
    PROGRAMMING_ERROR = "PROGRAMMING_ERROR"
    REPEATED_MISTAKE = "REPEATED_MISTAKE"
    MISSING_COMPONENT = "MISSING_COMPONENT"
    EFFICIENCY_SUGGESTION = "EFFICIENCY_SUGGESTION"
    LEARNING_OPPORTUNITY = "LEARNING_OPPORTUNITY"


class EvidenceProvenance(str, Enum):
    VISUALLY_OBSERVED = "VISUALLY_OBSERVED"
    AI_ESTIMATED = "AI_ESTIMATED"
    DATASHEET_VERIFIED = "DATASHEET_VERIFIED"
    USER_CONFIRMED = "USER_CONFIRMED"
    SENSOR_MEASURED = "SENSOR_MEASURED"
    SANDBOX_VERIFIED = "SANDBOX_VERIFIED"
    UNKNOWN = "UNKNOWN"


class InterventionLevel(str, Enum):
    CRITICAL = "CRITICAL"
    IMPORTANT = "IMPORTANT"
    NON_URGENT = "NON_URGENT"
    SUPPRESSED = "SUPPRESSED"


class SafetyClassification(str, Enum):
    HAZARD_CRITICAL = "HAZARD_CRITICAL"
    HAZARD_WARNING = "HAZARD_WARNING"
    ADVISORY = "ADVISORY"
    INFORMATIONAL = "INFORMATIONAL"


@dataclass(frozen=True)
class EvidenceItem:
    label: str
    provenance: EvidenceProvenance
    details: str = ""
    confidence: float = 1.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "provenance": self.provenance.value,
            "details": self.details,
            "confidence": self.confidence,
        }


@dataclass
class ProactiveEvent:
    event_type: EventType
    source: str
    severity: float  # 0.1 to 1.0
    confidence: float  # 0.0 to 1.0
    affected_component: str
    recommended_action: str
    safety_classification: SafetyClassification
    event_id: str = field(default_factory=lambda: f"evt_{uuid4().hex[:12]}")
    timestamp: float = field(default_factory=time.monotonic)
    evidence: list[EvidenceItem] = field(default_factory=list)
    expiration_seconds: float = 300.0
    user_consent_context: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, current_time: float | None = None) -> bool:
        now = time.monotonic() if current_time is None else current_time
        return (now - self.timestamp) > self.expiration_seconds

    def has_provenance(self, provenance: EvidenceProvenance) -> bool:
        return any(item.provenance == provenance for item in self.evidence)

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type.value,
            "source": self.source,
            "timestamp": self.timestamp,
            "severity": self.severity,
            "confidence": self.confidence,
            "affected_component": self.affected_component,
            "recommended_action": self.recommended_action,
            "safety_classification": self.safety_classification.value,
            "evidence": [e.as_dict() for e in self.evidence],
            "expiration_seconds": self.expiration_seconds,
            "user_consent_context": self.user_consent_context,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class UserActivityContext:
    is_speaking: bool = False
    is_typing: bool = False
    quiet_mode: bool = False
    guardian_mode: bool = False
    custom_suppression_penalty: float = 0.0


@dataclass(frozen=True)
class InterventionDecision:
    event_id: str
    should_intervene: bool
    level: InterventionLevel
    score: float
    severity: float
    confidence: float
    intrusiveness_penalty: float
    speak_immediately: bool
    wait_for_natural_pause: bool
    display_hud: bool
    record_learning: bool
    reason: str
    recommended_action: str
    evidence_summary: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "should_intervene": self.should_intervene,
            "level": self.level.value,
            "score": round(self.score, 4),
            "severity": round(self.severity, 4),
            "confidence": round(self.confidence, 4),
            "intrusiveness_penalty": round(self.intrusiveness_penalty, 4),
            "speak_immediately": self.speak_immediately,
            "wait_for_natural_pause": self.wait_for_natural_pause,
            "display_hud": self.display_hud,
            "record_learning": self.record_learning,
            "reason": self.reason,
            "recommended_action": self.recommended_action,
            "evidence_summary": self.evidence_summary,
        }


class ProactiveEngine:
    """
    Centralized Proactive Decision Engine for F.R.I.D.A.Y.
    Computes intervention scores, respects user focus, performs alert deduplication,
    and enforces critical safety overrides without bypassing confirmation or actuator gates.
    """

    CRITICAL_SCORE_THRESHOLD = 0.75
    IMPORTANT_SCORE_THRESHOLD = 0.50
    SUGGESTION_SCORE_THRESHOLD = 0.25

    DEFAULT_COOLDOWN_SECONDS = 60.0

    def __init__(self, cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS) -> None:
        self.cooldown_seconds = float(cooldown_seconds)
        self._history: dict[tuple[str, str], float] = {}  # (event_type, component) -> last_triggered_time
        self._dedup_cache: dict[str, float] = {}  # event_id -> time
        self._learning_records: list[dict[str, Any]] = []

    def compute_intrusiveness_penalty(self, context: UserActivityContext) -> float:
        """
        Calculates penalty P in [0.0, 1.0].
        Higher penalty suppresses non-urgent suggestions while user is busy.
        """
        if context.quiet_mode:
            return 0.90
        if context.is_speaking:
            return 0.85
        if context.is_typing:
            return 0.60
        if context.custom_suppression_penalty > 0.0:
            return min(1.0, max(0.0, float(context.custom_suppression_penalty)))
        return 0.0

    def is_critical_hazard(self, event: ProactiveEvent) -> bool:
        """
        Critical hazards must have sufficiently high severity and reliable evidence.
        Low-confidence AI guesses alone without verification cannot claim verified critical status.
        """
        if event.severity < 0.85:
            return False

        # If it's a physical, electrical, thermal, or collision hazard
        hazard_types = {
            EventType.PHYSICAL_HAZARD,
            EventType.ELECTRICAL_HAZARD,
            EventType.CIRCUIT_DAMAGE_RISK,
            EventType.THERMAL_HAZARD,
            EventType.COLLISION_RISK,
            EventType.COLLISION_HAZARD,
        }
        if event.event_type not in hazard_types:
            return False

        # High confidence check (>= 0.70 required for critical hazard override)
        if event.confidence < 0.70:
            return False

        # If evidence provenance is purely UNKNOWN, cannot claim verified critical hazard
        if event.evidence and all(e.provenance == EvidenceProvenance.UNKNOWN for e in event.evidence):
            return False

        return True

    def evaluate_event(
        self,
        event: ProactiveEvent,
        context: UserActivityContext | None = None,
        *,
        current_time: float | None = None,
    ) -> InterventionDecision:
        """
        Evaluates an observation event and returns a structured InterventionDecision.
        """
        now = time.monotonic() if current_time is None else current_time
        user_ctx = context or UserActivityContext()

        evidence_labels = [
            f"[{e.provenance.value}] {e.label}: {e.details}".strip(": ")
            for e in event.evidence
        ]

        # 1. Expiration check
        if event.is_expired(now):
            _LOG.debug("Event %s is expired; suppressing.", event.event_id)
            return InterventionDecision(
                event_id=event.event_id,
                should_intervene=False,
                level=InterventionLevel.SUPPRESSED,
                score=0.0,
                severity=event.severity,
                confidence=event.confidence,
                intrusiveness_penalty=1.0,
                speak_immediately=False,
                wait_for_natural_pause=False,
                display_hud=False,
                record_learning=True,
                reason=f"Event {event.event_id} expired before processing.",
                recommended_action=event.recommended_action,
                evidence_summary=evidence_labels,
            )

        # 2. Event deduplication & cooldown check
        key = (event.event_type.value, event.affected_component)
        last_time = self._history.get(key)
        is_critical = self.is_critical_hazard(event)

        if last_time is not None and (now - last_time) < self.cooldown_seconds:
            # Allow critical hazards to bypass normal cooldown if severity escalated
            if not (is_critical and event.severity > 0.9):
                _LOG.debug("Event %s is in cooldown period (%.1fs remaining).", event.event_id, self.cooldown_seconds - (now - last_time))
                return InterventionDecision(
                    event_id=event.event_id,
                    should_intervene=False,
                    level=InterventionLevel.SUPPRESSED,
                    score=0.0,
                    severity=event.severity,
                    confidence=event.confidence,
                    intrusiveness_penalty=1.0,
                    speak_immediately=False,
                    wait_for_natural_pause=False,
                    display_hud=False,
                    record_learning=True,
                    reason=f"Suppressed duplicate event for {event.affected_component} during {self.cooldown_seconds}s cooldown window.",
                    recommended_action=event.recommended_action,
                    evidence_summary=evidence_labels,
                )

        # 3. Intrusiveness penalty calculation
        penalty = self.compute_intrusiveness_penalty(user_ctx)

        # 4. Critical Safety Override:
        # A critical safety warning is NOT suppressed simply because the user is typing or talking.
        if is_critical or user_ctx.guardian_mode:
            effective_penalty = 0.0
        else:
            effective_penalty = penalty

        # 5. Intervention Scoring Formula:
        # Score = Severity * Confidence * (1 - Penalty)
        raw_score = float(event.severity) * float(event.confidence) * (1.0 - effective_penalty)
        score = max(0.0, min(1.0, raw_score))

        # 6. Classification by thresholds
        if score >= self.CRITICAL_SCORE_THRESHOLD or is_critical:
            level = InterventionLevel.CRITICAL
            should_intervene = True
            speak_immediately = True
            wait_for_pause = False
            display_hud = True
            record_learning = True
            reason = f"Critical safety risk identified on {event.affected_component} (Score={score:.2f}, Severity={event.severity:.2f}, Confidence={event.confidence:.2f}). Immediate attention required."
        elif score >= self.IMPORTANT_SCORE_THRESHOLD:
            level = InterventionLevel.IMPORTANT
            should_intervene = True
            speak_immediately = False
            wait_for_pause = True
            display_hud = True
            record_learning = True
            reason = f"Important context advisory on {event.affected_component} (Score={score:.2f}). Delivering at natural conversational pause."
        elif score >= self.SUGGESTION_SCORE_THRESHOLD:
            level = InterventionLevel.NON_URGENT
            should_intervene = True
            speak_immediately = False
            wait_for_pause = True
            display_hud = True
            record_learning = True
            reason = f"Non-urgent efficiency or workflow suggestion on {event.affected_component} (Score={score:.2f})."
        else:
            level = InterventionLevel.SUPPRESSED
            should_intervene = False
            speak_immediately = False
            wait_for_pause = False
            display_hud = False
            record_learning = True
            reason = f"Score {score:.2f} is below minimum intervention threshold {self.SUGGESTION_SCORE_THRESHOLD:.2f}. Retained for background learning."

        # Update last triggered cooldown tracker if an intervention was approved
        if should_intervene:
            self._history[key] = now

        decision = InterventionDecision(
            event_id=event.event_id,
            should_intervene=should_intervene,
            level=level,
            score=score,
            severity=event.severity,
            confidence=event.confidence,
            intrusiveness_penalty=effective_penalty,
            speak_immediately=speak_immediately,
            wait_for_natural_pause=wait_for_pause,
            display_hud=display_hud,
            record_learning=record_learning,
            reason=reason,
            recommended_action=event.recommended_action,
            evidence_summary=evidence_labels,
        )

        if record_learning:
            self._learning_records.append({
                "event_id": event.event_id,
                "event_type": event.event_type.value,
                "decision": decision.as_dict(),
                "timestamp": now,
            })
            if len(self._learning_records) > 1000:
                self._learning_records.pop(0)

        return decision

    def clear_cooldowns(self) -> None:
        self._history.clear()
        self._dedup_cache.clear()

    @property
    def learning_records(self) -> list[dict[str, Any]]:
        return list(self._learning_records)


ProactiveDecisionEngine = ProactiveEngine


