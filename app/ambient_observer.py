"""Explicit, privacy-bounded observation of submitted telemetry and code buffer events."""
from __future__ import annotations

import ast
import enum
import hashlib
import logging
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Any

from memory.memory_manager import redact_sensitive_content


_LOG = logging.getLogger("friday.ambient")
MAX_CODE_CHARS = 16_384
MAX_EVENT_ID_CHARS = 128
MAX_TRACKED_EVENTS = 2_048
MAX_REQUESTS_PER_MINUTE = 30
ALERT_INTERVAL_SECONDS = 60.0
_INTERVENTION_THRESHOLD = 0.50

SUPPORTED_TELEMETRY_SOURCES = frozenset({
    "python_code_buffer",
    "collision_guard_telemetry",
    "robotics_sensor",
    "digital_twin_simulation",
    "user_camera_observation",
    "presence_telemetry",
    "user_confirmed_action",
})


class ObserverMode(str, enum.Enum):
    """Operational mode governing proactive ambient observation boundaries."""
    GUARDIAN = "guardian"
    PROACTIVE_ASSISTANT = "proactive_assistant"
    LEARNING = "learning"
    AUTONOMOUS_DEVELOPMENT = "autonomous_development"


class ObservationConsentRequired(PermissionError):
    """Raised when an observation is submitted without current opt-in."""


class ObservationRateLimited(RuntimeError):
    """Raised when a profile exceeds the bounded observation request rate."""


@dataclass(frozen=True)
class ObservationResult:
    status: str
    alert: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "intervention": self.alert}


class AmbientObserver:
    """Analyze only explicitly submitted events; never starts capture or polling."""

    def __init__(self, initial_mode: ObserverMode = ObserverMode.GUARDIAN) -> None:
        self._lock = threading.Lock()
        self._mode: ObserverMode = initial_mode
        self._consented_profiles: set[str] = set()
        self._consented_sources: dict[str, set[str]] = {}
        self._requests: dict[str, deque[float]] = {}
        self._last_alert: dict[str, float] = {}
        self._seen_events: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._syntax_error_history: dict[str, deque[tuple[int, str, float]]] = {}

    # -------------------------------------------------------------------------
    # Mode Management
    # -------------------------------------------------------------------------
    def get_mode(self) -> ObserverMode:
        with self._lock:
            return self._mode

    def set_mode(self, mode: ObserverMode | str) -> ObserverMode:
        if isinstance(mode, str):
            try:
                mode = ObserverMode(mode.lower())
            except ValueError:
                raise ValueError(f"Invalid observer mode: {mode}. Must be one of {[m.value for m in ObserverMode]}")
        elif not isinstance(mode, ObserverMode):
            raise ValueError(f"Invalid observer mode type: {type(mode)}")
        with self._lock:
            self._mode = mode
            _LOG.info("AmbientObserver mode set to %s", self._mode.value)
            return self._mode

    # -------------------------------------------------------------------------
    # Consent Management
    # -------------------------------------------------------------------------
    def set_consent(self, profile_id: str, enabled: bool) -> bool:
        profile_id = self._validate_profile(profile_id)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")
        with self._lock:
            if enabled:
                self._consented_profiles.add(profile_id)
                sources = self._consented_sources.setdefault(profile_id, set())
                sources.add("python_code_buffer")
            else:
                self._consented_profiles.discard(profile_id)
                self._consented_sources.pop(profile_id, None)
                self._requests.pop(profile_id, None)
                self._last_alert.pop(profile_id, None)
                self._syntax_error_history.pop(profile_id, None)
                for key in [k for k in self._seen_events if k[0] == profile_id]:
                    del self._seen_events[key]
        return enabled

    def consent_status(self, profile_id: str) -> bool:
        profile_id = self._validate_profile(profile_id)
        with self._lock:
            return profile_id in self._consented_profiles

    def set_source_consent(self, profile_id: str, source: str, enabled: bool) -> bool:
        """Granular consent control per observation telemetry source."""
        profile_id = self._validate_profile(profile_id)
        if not isinstance(source, str) or not source.strip():
            raise ValueError("source must be a non-empty string.")
        if source not in SUPPORTED_TELEMETRY_SOURCES:
            raise ValueError(f"source '{source}' is not a valid observation source.")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")

        with self._lock:
            if profile_id not in self._consented_profiles and enabled:
                # Enabling a source also enables base profile consent
                self._consented_profiles.add(profile_id)
            sources = self._consented_sources.setdefault(profile_id, set())
            if enabled:
                sources.add(source)
            else:
                sources.discard(source)
        return enabled

    def source_consent_status(self, profile_id: str, source: str) -> bool:
        profile_id = self._validate_profile(profile_id)
        with self._lock:
            if profile_id not in self._consented_profiles:
                return False
            sources = self._consented_sources.get(profile_id, set())
            return source in sources

    # -------------------------------------------------------------------------
    # Observation: Explicit Python Code Buffer
    # -------------------------------------------------------------------------
    def observe_code(
        self,
        profile_id: str,
        event_id: str,
        source: str,
        content: str,
        *,
        now: float | None = None,
    ) -> ObservationResult:
        profile_id = self._validate_profile(profile_id)
        with self._lock:
            if profile_id not in self._consented_profiles:
                raise ObservationConsentRequired("Explicit observer consent is required.")
        if source != "python_code_buffer":
            raise ValueError("Only explicitly submitted Python code-buffer events are supported.")
        if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > MAX_EVENT_ID_CHARS:
            raise ValueError("event_id must contain 1 to 128 characters.")
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_CODE_CHARS:
            raise ValueError(f"content must contain 1 to {MAX_CODE_CHARS} characters.")

        current = time.monotonic() if now is None else now
        fingerprint = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self._lock:
            if profile_id not in self._consented_profiles:
                raise ObservationConsentRequired("Explicit observer consent is required.")
            requests = self._requests.setdefault(profile_id, deque())
            while requests and current - requests[0] >= 60.0:
                requests.popleft()
            if len(requests) >= MAX_REQUESTS_PER_MINUTE:
                raise ObservationRateLimited("Observation request rate limit exceeded.")
            requests.append(current)

            key = (profile_id, event_id)
            prior_fingerprint = self._seen_events.get(key)
            if prior_fingerprint is not None:
                if prior_fingerprint != fingerprint:
                    raise ValueError("event_id has already been used for different content.")
                self._seen_events.move_to_end(key)
                return ObservationResult("duplicate")
            self._seen_events[key] = fingerprint
            while len(self._seen_events) > MAX_TRACKED_EVENTS:
                self._seen_events.popitem(last=False)

        try:
            ast.parse(content, filename="<submitted-buffer>", mode="exec")
        except SyntaxError as exc:
            line = max(1, int(exc.lineno or 1))
            safe_message = redact_sensitive_content(str(exc.msg or "Invalid syntax"))[:160]
            confidence = 0.99
            severity = 0.9
            intrusiveness_penalty = 0.25

            with self._lock:
                err_history = self._syntax_error_history.setdefault(profile_id, deque())
                while err_history and current - err_history[0][2] >= 120.0:
                    err_history.popleft()
                err_history.append((line, safe_message, current))
                repeat_count = sum(1 for (l, _, _) in err_history if l == line)

            is_repeated = repeat_count >= 2
            if is_repeated:
                severity = 0.95
                intrusiveness_penalty = 0.10
                category = "repeated_syntax_error"
                alert_msg = f"Repeated syntax issue detected at line {line} ({repeat_count} occurrences): {safe_message}."
                evidence_text = f"Line {line} triggered {repeat_count} successive syntax errors within 120 seconds."
            else:
                category = "python_syntax"
                alert_msg = f"Potential Python syntax issue on line {line}: {safe_message}."
                evidence_text = "Python AST parser diagnostic; source text was not retained."

            score = severity * confidence * (1.0 - intrusiveness_penalty)
            if confidence < 0.85 or score < _INTERVENTION_THRESHOLD:
                with self._lock:
                    if profile_id not in self._consented_profiles:
                        raise ObservationConsentRequired("Explicit observer consent is required.")
                return ObservationResult("no_alert")
            with self._lock:
                if profile_id not in self._consented_profiles:
                    raise ObservationConsentRequired("Explicit observer consent is required.")
                previous = self._last_alert.get(profile_id)
                if previous is not None and current - previous < ALERT_INTERVAL_SECONDS:
                    return ObservationResult("rate_limited")
                self._last_alert[profile_id] = current
            _LOG.info("Explicit Python buffer observation found %s at line %d.", category, line)
            return ObservationResult(
                "alert",
                {
                    "category": category,
                    "message": alert_msg,
                    "confidence": confidence,
                    "severity": severity,
                    "intervention_score": score,
                    "evidence": evidence_text,
                    "advisory_only": True,
                    "repeat_count": repeat_count,
                },
            )
        except RecursionError:
            _LOG.warning("Explicit Python buffer exceeded parser nesting limits.")
            with self._lock:
                if profile_id not in self._consented_profiles:
                    raise ObservationConsentRequired("Explicit observer consent is required.")
            return ObservationResult("analysis_unavailable")
        with self._lock:
            if profile_id not in self._consented_profiles:
                raise ObservationConsentRequired("Explicit observer consent is required.")
        return ObservationResult("no_alert")

    # -------------------------------------------------------------------------
    # Observation: Multi-Source Telemetry (Robotics, Collision, Thermal, Digital Twin)
    # -------------------------------------------------------------------------
    def observe_telemetry(
        self,
        profile_id: str,
        event_id: str,
        source: str,
        data: dict[str, Any],
        *,
        now: float | None = None,
    ) -> ObservationResult:
        """Process structured telemetry events strictly without persisting raw media."""
        profile_id = self._validate_profile(profile_id)
        if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > MAX_EVENT_ID_CHARS:
            raise ValueError("event_id must contain 1 to 128 characters.")
        if not isinstance(data, dict):
            raise ValueError("data must be a dictionary.")

        if source not in SUPPORTED_TELEMETRY_SOURCES:
            return ObservationResult("NOT_SUPPORTED")

        with self._lock:
            if profile_id not in self._consented_profiles:
                raise ObservationConsentRequired(f"Explicit observer consent is required for profile '{profile_id}'.")
            sources = self._consented_sources.get(profile_id, set())
            if source not in sources:
                raise ObservationConsentRequired(f"Consent is not granted for source '{source}'.")

        current = time.monotonic() if now is None else now

        # Rate limiting check
        with self._lock:
            requests = self._requests.setdefault(profile_id, deque())
            while requests and current - requests[0] >= 60.0:
                requests.popleft()
            if len(requests) >= MAX_REQUESTS_PER_MINUTE:
                raise ObservationRateLimited("Observation request rate limit exceeded.")
            requests.append(current)

        # Domain-specific rule evaluations
        alert_info: dict[str, Any] | None = None

        if source == "collision_guard_telemetry" or source == "robotics_sensor":
            distance_cm = data.get("distance_cm")
            emergency_stop = data.get("emergency_stop", False)
            if emergency_stop or (distance_cm is not None and distance_cm < 10.0):
                severity = 0.95 if emergency_stop else 0.85
                confidence = 0.98
                alert_info = {
                    "category": "collision_hazard",
                    "message": f"Collision hazard detected: distance={distance_cm}cm, e_stop={emergency_stop}.",
                    "confidence": confidence,
                    "severity": severity,
                    "intervention_score": severity * confidence,
                    "evidence": f"Telemetry distance sensor reading: {distance_cm} cm.",
                    "advisory_only": False,
                }

        elif source == "digital_twin_simulation":
            max_temp = data.get("max_temperature_c") or data.get("temperature_c", 0.0)
            failed_components = data.get("failed_components", [])
            if failed_components or max_temp > 80.0:
                severity = 0.90 if max_temp > 100.0 or failed_components else 0.75
                confidence = 0.95
                alert_info = {
                    "category": "thermal_or_electrical_overload",
                    "message": f"Digital twin anomaly: max_temp={max_temp}°C, failed={failed_components}.",
                    "confidence": confidence,
                    "severity": severity,
                    "intervention_score": severity * confidence,
                    "evidence": f"Simulation output max_temp={max_temp}°C, failures={len(failed_components)}.",
                    "advisory_only": True,
                }

        elif source == "user_camera_observation":
            # Safety checks on detected labels; NEVER store raw frames
            detected_hazards = data.get("detected_hazards", [])
            if detected_hazards:
                severity = 0.85
                confidence = 0.90
                alert_info = {
                    "category": "visual_hazard",
                    "message": f"Visual observation flagged potential hazard: {', '.join(str(h) for h in detected_hazards)}.",
                    "confidence": confidence,
                    "severity": severity,
                    "intervention_score": severity * confidence,
                    "evidence": "Vision metadata analysis; no raw images retained.",
                    "advisory_only": True,
                }

        elif source == "presence_telemetry":
            user_distracted = data.get("distracted", False)
            user_fatigued = data.get("fatigue_detected", False)
            if user_fatigued:
                alert_info = {
                    "category": "user_fatigue",
                    "message": "User fatigue signals detected during high-precision operation.",
                    "confidence": 0.85,
                    "severity": 0.65,
                    "intervention_score": 0.85 * 0.65 * 0.8,
                    "evidence": "Presence telemetry aggregated indicators.",
                    "advisory_only": True,
                }

        if alert_info:
            with self._lock:
                previous = self._last_alert.get(profile_id)
                if previous is not None and current - previous < ALERT_INTERVAL_SECONDS:
                    return ObservationResult("rate_limited")
                self._last_alert[profile_id] = current
            _LOG.info("AmbientObserver telemetry alert generated for source %s", source)
            return ObservationResult("alert", alert_info)

        return ObservationResult("no_alert")

    @staticmethod
    def _validate_profile(profile_id: str) -> str:
        if not isinstance(profile_id, str) or not profile_id.strip() or len(profile_id) > 128:
            raise ValueError("A valid enrolled speaker profile is required.")
        return profile_id
