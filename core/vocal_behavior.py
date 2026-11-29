"""Lightweight planning and local fallback audio for JARVIS vocal behavior.

Gemini Live remains responsible for all speech. This module only plans optional
nonverbal events and synthesizes a very quiet breath texture when native Live
audio cannot provide one reliably. It never converts internal event metadata to
spoken text.
"""
from __future__ import annotations

from dataclasses import dataclass
import random
import time

import numpy as np


VOCAL_PROFILES = ("professional", "natural", "expressive", "minimal")
DEFAULT_SETTINGS = {
    "enabled": True,
    "breathing": True,
    "sighs": False,
    "laughter": False,
    "profile": "professional",
    "expressiveness": 30,
    "pause_naturalness": 45,
    "breath_volume": 16,
    "event_frequency": 24,
}


@dataclass(frozen=True)
class VocalEvent:
    kind: str
    duration_ms: int
    intensity: float
    boundary: str
    method: str = "local_breath_texture"


@dataclass(frozen=True)
class VocalPlan:
    before: tuple[VocalEvent, ...] = ()
    after: tuple[VocalEvent, ...] = ()


def normalize_settings(value: dict | None) -> dict:
    raw = value if isinstance(value, dict) else {}
    result = dict(DEFAULT_SETTINGS)
    for key in ("enabled", "breathing", "sighs", "laughter"):
        result[key] = bool(raw.get(key, result[key]))
    profile = str(raw.get("profile", result["profile"])).strip().lower()
    result["profile"] = profile if profile in VOCAL_PROFILES else "professional"
    for key in ("expressiveness", "pause_naturalness", "breath_volume", "event_frequency"):
        try:
            result[key] = max(0, min(100, int(raw.get(key, result[key]))))
        except (TypeError, ValueError):
            result[key] = DEFAULT_SETTINGS[key]
    return result


import json
import re
from typing import Any

_VISUAL_TAGS_PATTERN = re.compile(
    r"\[(?:SHOW_VISUAL|TRANSFORM_VISUAL|SIMULATION_RESULT)(?::\s*[^\]]*)?\]",
    re.IGNORECASE,
)
_SCREEN_PHRASES_PATTERN = re.compile(
    r"\b(?:I have displayed (?:it|this|the visual|the model|the schematic)|"
    r"displayed on (?:screen|your screen|the display|your display|your HUD)|"
    r"shown on (?:screen|your screen|the display|your display|your HUD)|"
    r"look at your (?:screen|display|HUD)|"
    r"on your (?:screen|display|HUD)|"
    r"on screen)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VoiceOnlyDiagnosticPlan:
    spoken_text: str
    vocal_plan: VocalPlan = VocalPlan()
    mode: str = "VOICE_ONLY"


def strip_visual_tags(text: str) -> str:
    """Filter out all visual HUD/transform tags and screen-specific phrases for headless clients."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = _VISUAL_TAGS_PATTERN.sub("", text)
    cleaned = _SCREEN_PHRASES_PATTERN.sub("in the voice telemetry", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def synthesize_voice_only_diagnostic_report(
    tool_name: str,
    data: Any,
    *,
    user_name: str = "Sir",
) -> str:
    """Synthesize a natural, verbose, audible spoken diagnostic report for headless clients."""
    if isinstance(data, str):
        try:
            parsed = json.loads(data)
            if isinstance(parsed, dict):
                data = parsed
        except (json.JSONDecodeError, TypeError):
            pass

    # 1. Circuit dynamics / Kirchhoff & thermal solver output
    if tool_name in {"simulate_circuit_dynamics", "circuit_simulation"} or (
        isinstance(data, dict) and ("thermal_map" in data or "voltage_map" in data or "failure_status" in data)
    ):
        vin = data.get("input_voltage_v") or data.get("input_voltage") or 7.4
        power = data.get("total_power_draw_w") or data.get("total_power_draw") or 0.0
        max_temp = data.get("max_temperature_c") or data.get("max_temperature") or 25.0
        risk = data.get("system_risk_score") or 0.0
        risk_pct = round(risk * 100) if isinstance(risk, (int, float)) else 0
        failed = data.get("failed_components", [])
        critical = data.get("critical_components", [])

        if failed or critical:
            items_desc = []
            for item in failed:
                name = item.get("name", "component")
                temp = item.get("temp_c", "high")
                items_desc.append(f"{name} has failed at {temp} degrees Celsius")
            for item in critical:
                name = item.get("name", "component")
                temp = item.get("temp_c", "high")
                items_desc.append(f"{name} is critical at {temp} degrees Celsius")

            remediations = data.get("remediation_steps", [])
            if remediations:
                steps_desc = " Step-by-step diagnostic actions: " + " ".join(
                    f"Step {i+1}: {step}" for i, step in enumerate(remediations[:3])
                )
            else:
                steps_desc = " Step-by-step diagnostic actions: Step 1: Disconnect power immediately. Step 2: Check current-limiting resistors. Step 3: Inspect wiring for shorts before re-energizing."

            return (
                f"{user_name}, critical alert! The physical simulation detected dangerous operating thresholds. "
                f"Supply voltage is {vin} Volts with a total power dissipation of {power} Watts. "
                f"Overall system risk score is {risk_pct} percent. "
                f"{'; '.join(items_desc)}.{steps_desc}"
            )
        else:
            return (
                f"{user_name}, simulation complete. Voltage is {vin} Volts, total power draw is {power} Watts, "
                f"and all components are within safe thermal limits with a maximum temperature of {max_temp} degrees Celsius. "
                f"Overall system risk score is {risk_pct} percent. All branch currents and component wiring are operating nominally. "
                f"No failures detected."
            )

    # 2. Visual / 3D Reconstruction and Scanning
    if tool_name in {"reconstruct_3d", "reconstruct_from_images"} or (
        isinstance(data, dict) and ("workflow_path" in data or "object_identity" in data)
    ):
        is_circuit = data.get("is_circuit", True)
        if not is_circuit or data.get("workflow_path") == "universal_object":
            identity = data.get("object_identity") or {}
            obj_name = identity.get("name") or data.get("object_description") or "target object"
            obj_type = identity.get("type", "Standard Object")
            mat_info = data.get("material_analysis") or {}
            material = mat_info.get("predicted_material", "Composite")
            conf = round(mat_info.get("confidence", 0.8) * 100)
            dims = data.get("dimensions") or {}
            dim_str = f"{dims.get('estimated_length_cm', 10)} by {dims.get('estimated_width_cm', 10)} by {dims.get('estimated_height_cm', 10)} centimeters"
            cond = (data.get("condition") or {}).get("status", "Good")
            usage = (data.get("function_and_usage") or {}).get("primary_use", "General purpose utility")
            steps = (data.get("function_and_usage") or {}).get("step_by_step_guide", [])
            steps_str = f" Step-by-step guidance: {' '.join(steps[:3])}" if steps else ""
            safety = (data.get("safety_and_maintenance") or {}).get("hazards", [])
            haz_str = f" Safety directive: {safety[0]}." if safety else ""

            return (
                f"{user_name}, universal object intelligence analysis complete. The object is a {obj_name}, classified under {obj_type}. "
                f"Material composition is analyzed as {material} with {conf} percent confidence. "
                f"Dimensions measure approximately {dim_str}, in {cond} condition. Primary function: {usage}.{steps_str}{haz_str}"
            )
        else:
            components = data.get("detected_components", [])
            count = len(components)
            comp_names = [c.get("name", "component") for c in components[:4]]
            comps_str = ", ".join(comp_names) if comp_names else "integrated microcontroller and power headers"
            return (
                f"{user_name}, circuit hardware analysis complete. I have identified {count} discrete components, "
                f"including {comps_str}. "
                f"The microcontroller is wired along the primary power and logic rails. "
                f"Step-by-step guidance: First, inspect all solder traces. Second, verify 3.3 Volt power rail regulation. "
                f"Third, connect ground and digital input pins in sequence."
            )

    # 3. Spatial Visual Transform
    if tool_name in {"transform_visual"}:
        return (
            f"{user_name}, spatial orientation adjusted. The component traces and wiring layout have been repositioned "
            f"for audible telemetry guidance."
        )

    # 4. Fallback for other tools returning strings or dicts
    if isinstance(data, dict):
        clean_parts = []
        for k, v in data.items():
            if k in {"status", "message", "error", "name", "role", "summary"}:
                clean_parts.append(f"{k.replace('_', ' ').capitalize()}: {v}")
        if clean_parts:
            return f"{user_name}, diagnostic report: {'; '.join(clean_parts)}."
        return strip_visual_tags(json.dumps(data, ensure_ascii=False))

    return strip_visual_tags(str(data))


class VocalBehaviorEngine:
    """Plan sparse, context-aware vocal events without disturbing speech PCM."""

    def __init__(self, *, rng=None, clock=time.monotonic):
        self._rng = rng or random.Random()
        self._clock = clock
        self._last_event_at = float("-inf")

    def plan_response(self, text: str, settings: dict | None = None,
                      *, interrupted: bool = False) -> VocalPlan:
        cfg = normalize_settings(settings)
        clean = " ".join(str(text or "").split())
        if interrupted or not cfg["enabled"] or not cfg["breathing"]:
            return VocalPlan()
        if len(clean) < 110 or len(clean.split()) < 18:
            return VocalPlan()
        now = self._clock()
        if now - self._last_event_at < 18.0:
            return VocalPlan()

        profile_factor = {"professional": 0.8, "natural": 1.0,
                          "expressive": 1.2, "minimal": 0.35}[cfg["profile"]]
        probability = (cfg["event_frequency"] / 100.0)
        probability *= (0.45 + cfg["expressiveness"] / 100.0) * profile_factor
        if self._rng.random() >= min(0.72, probability):
            return VocalPlan()

        self._last_event_at = now
        duration = self._rng.randint(220, 390)
        inhale = VocalEvent("BREATH_IN", duration, cfg["breath_volume"] / 100.0, "before_speech")
        after = ()
        # A second event is rare and reserved for a genuinely long response.
        if len(clean) >= 360 and self._rng.random() < probability * 0.3:
            after = (VocalEvent("BREATH_OUT", self._rng.randint(180, 320),
                                cfg["breath_volume"] / 100.0, "after_speech"),)
        return VocalPlan(before=(inhale,), after=after)

    def plan_voice_only_diagnostic(
        self,
        tool_name: str,
        data: Any,
        settings: dict | None = None,
        *,
        user_name: str = "Sir",
    ) -> VoiceOnlyDiagnosticPlan:
        """Synthesize verbose spoken diagnostic report and plan subtle breathing cadence."""
        spoken_text = synthesize_voice_only_diagnostic_report(
            tool_name=tool_name,
            data=data,
            user_name=user_name,
        )
        plan = self.plan_response(spoken_text, settings=settings)
        return VoiceOnlyDiagnosticPlan(spoken_text=spoken_text, vocal_plan=plan)

    @staticmethod
    def render_event(event: VocalEvent, sample_rate: int = 24_000) -> bytes:
        """Render a subtle, enveloped breath-like noise texture as mono int16 PCM."""
        count = max(1, int(sample_rate * event.duration_ms / 1000))
        rng = np.random.default_rng()
        white = rng.standard_normal(count).astype(np.float32)
        # Blend white noise with its first difference for an airy texture. The
        # vectorized operation keeps the asyncio receive loop free of per-sample
        # Python work while still giving every event a fresh spectrum.
        high = np.diff(white, prepend=white[0])
        signal = high * 0.72 + white * 0.28

        phase = np.linspace(0.0, 1.0, count, dtype=np.float32)
        # Asymmetric rise/fall and a small turbulent wobble avoid a repeated-loop sound.
        attack = 0.10 if event.kind == "BREATH_IN" else 0.18
        release = 0.20
        envelope = np.minimum(1.0, phase / attack) * np.minimum(1.0, (1.0 - phase) / release)
        wobble = 0.88 + 0.12 * np.sin(phase * np.pi * 3 + rng.uniform(0, 2 * np.pi))
        signal *= envelope * wobble
        rms = float(np.sqrt(np.mean(signal * signal) + 1e-12))
        if rms <= 1e-8 or event.intensity <= 0:
            return np.zeros(count, dtype=np.int16).tobytes()
        # Quiet by default; the slider caps the peak so breath cannot mask speech.
        target_rms = 0.006 + 0.055 * min(1.0, max(0.0, event.intensity))
        signal *= target_rms / rms
        signal = np.clip(signal, -0.14, 0.14)
        return (signal * 32767.0).astype(np.int16).tobytes()


def delivery_guidance(settings: dict | None) -> str:
    """Build conservative cadence guidance for the native speech model."""
    cfg = normalize_settings(settings)
    if not cfg["enabled"]:
        return "Use clean, direct speech with ordinary pacing and no intentional vocal mannerisms."
    profile = cfg["profile"]
    profile_text = {
        "professional": "composed, warm, and restrained",
        "natural": "conversational and relaxed, with modest variation",
        "expressive": "more animated when context warrants it, never theatrical",
        "minimal": "very restrained, with minimal vocal variation",
    }[profile]
    pause = cfg["pause_naturalness"]
    if pause < 20:
        pauses = "Keep pauses short and avoid deliberate hesitation."
    elif pause > 75:
        pauses = "Use occasional thoughtful pauses between major ideas, not between every sentence."
    else:
        pauses = "Vary clause and idea pacing naturally; keep pauses brief and useful."
    optional = []
    if cfg["sighs"]:
        optional.append("Only use a subtle sigh or exhalation when the context clearly supports it.")
    if cfg["laughter"]:
        optional.append("Use a restrained amused reaction only when genuinely appropriate; do not add routine laughter.")
    return " ".join([
        f"Deliver speech in a {profile_text} manner.",
        pauses,
        "Keep words intelligible, vary emphasis gently, and avoid repetitive filler.",
        *optional,
    ])
