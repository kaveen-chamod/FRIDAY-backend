"""Context-Aware Modality Router for Proactive Cognitive Interventions.

Routes proactive intervention decisions dynamically between:
1. Web HUD clients: visual tags, HUD toast/overlay JSON payloads, and HUD animations.
2. Headless Satellite clients (e.g. ESP32): strictly suppresses all [SHOW_VISUAL] tags,
   generates natural spoken dialogue (with English and Sinhala support), and synthesizes audio.
3. Offline / Telegram fallback: dispatches emergency safety warnings when user is offline.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import Any

from app.proactive_engine import (
    InterventionDecision,
    InterventionLevel,
)
from core.vocal_behavior import strip_visual_tags

_LOG = logging.getLogger("friday.proactive_routing")


class ProactiveModalityRouter:
    """Manages active live sessions and routes proactive interventions based on client modality."""

    def __init__(self, agent: Any = None) -> None:
        self.agent = agent
        self._lock = threading.Lock()
        self._clients: dict[Any, str] = {}  # websocket -> client_type ("web" | "esp32_satellite")

    def register_client(self, websocket: Any, client_type: str = "web") -> None:
        """Register an active client connection with its modality."""
        with self._lock:
            self._clients[websocket] = str(client_type).strip().lower()
            _LOG.info("Registered proactive client %s (type=%s). Total active: %d", websocket, client_type, len(self._clients))

    def unregister_client(self, websocket: Any) -> None:
        """Unregister a disconnected client connection."""
        with self._lock:
            self._clients.pop(websocket, None)
            _LOG.info("Unregistered proactive client %s. Total active: %d", websocket, len(self._clients))

    def active_clients(self) -> dict[Any, str]:
        """Return a copy of currently registered active clients."""
        with self._lock:
            return dict(self._clients)

    @staticmethod
    def format_payload_for_web(decision: InterventionDecision) -> dict[str, Any]:
        """Format proactive intervention for Web HUD with visual tags and structured metadata."""
        tag = f"[SHOW_VISUAL: alert=proactive_intervention | level={decision.level.value.lower()}]"
        return {
            "status": "dispatched",
            "modality": "web",
            "type": "proactive_intervention",
            "event_id": decision.event_id,
            "level": decision.level.value.lower(),
            "score": round(decision.score, 4),
            "reason": decision.reason,
            "recommended_action": decision.recommended_action,
            "evidence_summary": decision.evidence_summary,
            "display_hud": decision.display_hud,
            "visual_tag": tag,
            "timestamp": time.time(),
        }

    def format_payload_for_satellite(
        self, decision: InterventionDecision
    ) -> dict[str, Any]:
        """Format proactive intervention for headless satellite: visual tags strictly suppressed."""
        text_source = f"{decision.reason} {decision.recommended_action}"
        is_sinhala = any("\u0d80" <= c <= "\u0dff" for c in text_source)

        if is_sinhala:
            if decision.level == InterventionLevel.CRITICAL:
                prefix = "Sir, හදිසි අනතුරු ඇඟවීමක්"
            elif decision.level == InterventionLevel.IMPORTANT:
                prefix = "Sir, ආරක්ෂක අවවාදයක්"
            else:
                prefix = "Sir, සටහනක්"
        else:
            if decision.level == InterventionLevel.CRITICAL:
                prefix = "Sir, emergency safety alert"
            elif decision.level == InterventionLevel.IMPORTANT:
                prefix = "Sir, safety advisory"
            else:
                prefix = "Sir, proactive recommendation"

        reason_clean = decision.reason.strip().rstrip(".")
        action_clean = decision.recommended_action.strip().rstrip(".")
        if reason_clean and action_clean:
            body = f"{reason_clean}. {action_clean}."
        elif reason_clean:
            body = f"{reason_clean}."
        elif action_clean:
            body = f"{action_clean}."
        else:
            body = ""

        raw_spoken = f"{prefix}: {body}".strip()
        cleaned_spoken = strip_visual_tags(raw_spoken)
        cleaned_spoken = re.sub(r"\s+\.", ".", cleaned_spoken)
        cleaned_spoken = re.sub(r"\.{2,}", ".", cleaned_spoken)

        return {
            "status": "dispatched",
            "modality": "esp32_satellite",
            "type": "proactive_voice_intervention",
            "event_id": decision.event_id,
            "level": decision.level.value.lower(),
            "score": round(decision.score, 4),
            "spoken_text": cleaned_spoken,
            "speak_immediately": decision.speak_immediately,
            "timestamp": time.time(),
        }

    async def route_decision(
        self,
        decision: InterventionDecision,
        client_type: str | None = None,
        websocket: Any = None,
    ) -> dict[str, Any]:
        """Route an intervention decision to a specified client modality and/or websocket."""
        if not decision.should_intervene or decision.level == InterventionLevel.SUPPRESSED:
            return {
                "status": "suppressed",
                "reason": decision.reason,
                "score": decision.score,
            }

        target_client = (client_type or "web").strip().lower()

        if target_client == "web":
            payload = self.format_payload_for_web(decision)
            if self.agent and getattr(self.agent, "bridge", None):
                try:
                    self.agent.bridge._emit("proactive_intervention", payload)
                    if decision.level in (InterventionLevel.CRITICAL, InterventionLevel.IMPORTANT):
                        self.agent.bridge._emit("proactive_alert", payload)
                    elif decision.level == InterventionLevel.NON_URGENT:
                        self.agent.bridge._emit("proactive_suggestion", payload)
                except Exception as exc:
                    _LOG.debug("Could not emit proactive intervention to bridge: %s", exc)

            if websocket is not None:
                try:
                    await websocket.send_json(payload)
                except Exception as exc:
                    _LOG.warning("Failed to send proactive HUD payload to web socket: %s", exc)

            return payload

        # Headless Satellite (esp32_satellite)
        payload = self.format_payload_for_satellite(decision)
        spoken_text = payload["spoken_text"]

        # Synthesize audio if agent has TTS capability
        audio_bytes: bytes | None = None
        audio_mime: str = "audio/pcm;rate=24000"
        if self.agent and hasattr(self.agent, "_synthesize_sync"):
            try:
                audio_bytes, audio_mime = await asyncio.to_thread(
                    self.agent._synthesize_sync, spoken_text
                )
            except Exception as exc:
                _LOG.warning("Could not synthesize TTS for proactive satellite alert: %s", exc)

        payload["audio_available"] = audio_bytes is not None

        if websocket is not None:
            try:
                await websocket.send_json(payload)
                if audio_bytes:
                    await websocket.send_json({
                        "type": "audio_chunk",
                        "mime_type": audio_mime or "audio/pcm;rate=24000",
                    })
                    await websocket.send_bytes(audio_bytes)
            except Exception as exc:
                _LOG.warning("Failed to send proactive voice payload to satellite socket: %s", exc)

        return payload

    async def broadcast_intervention(
        self, decision: InterventionDecision
    ) -> list[dict[str, Any]]:
        """Broadcast an intervention across all registered active clients with their specific modality."""
        if not decision.should_intervene or decision.level == InterventionLevel.SUPPRESSED:
            return [{
                "status": "suppressed",
                "reason": decision.reason,
                "score": decision.score,
            }]

        clients = self.active_clients()
        results: list[dict[str, Any]] = []

        if not clients:
            # Broadcast to Web HUD via bridge regardless of active live audio sockets
            if self.agent and getattr(self.agent, "bridge", None):
                try:
                    web_payload = self.format_payload_for_web(decision)
                    self.agent.bridge._emit("proactive_intervention", web_payload)
                    if decision.level in (InterventionLevel.CRITICAL, InterventionLevel.IMPORTANT):
                        self.agent.bridge._emit("proactive_alert", web_payload)
                    elif decision.level == InterventionLevel.NON_URGENT:
                        self.agent.bridge._emit("proactive_suggestion", web_payload)
                except Exception as exc:
                    _LOG.debug("Could not emit broadcast to bridge: %s", exc)

            # Offline fallback for critical or important alerts
            if decision.level in (InterventionLevel.CRITICAL, InterventionLevel.IMPORTANT):
                alert_msg = f"⚠️ [F.R.I.D.A.Y. Proactive {decision.level.value}]\n{decision.reason}\nAction: {decision.recommended_action}"
                delivered = False
                if self.agent and hasattr(self.agent, "send_telegram_alert"):
                    try:
                        await self.agent.send_telegram_alert(alert_msg)
                        delivered = True
                    except Exception as exc:
                        _LOG.warning("Offline proactive telegram alert delivery failed: %s", exc)
                results.append({
                    "status": "offline_telegram_fallback",
                    "delivered": delivered,
                    "level": decision.level.value.lower(),
                    "reason": decision.reason,
                })
            else:
                results.append({
                    "status": "no_active_clients",
                    "level": decision.level.value.lower(),
                })
            return results

        dead_sockets: list[Any] = []
        for ws, c_type in clients.items():
            try:
                res = await self.route_decision(decision, client_type=c_type, websocket=ws)
                results.append(res)
            except Exception as exc:
                _LOG.exception("Error broadcasting proactive intervention to socket: %s", exc)
                dead_sockets.append(ws)

        for ws in dead_sockets:
            self.unregister_client(ws)

        return results
