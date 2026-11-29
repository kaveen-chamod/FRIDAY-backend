"""Tests for Phase 3: Proactive Modality Routing & Gemini Live Voice Integration."""
from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from app.agent import FridayAgent
from app.main import app
from app.proactive_engine import (
    EventType,
    EvidenceItem,
    EvidenceProvenance,
    InterventionDecision,
    InterventionLevel,
    ProactiveDecisionEngine,
    ProactiveEngine,
    ProactiveEvent,
    SafetyClassification,
    UserActivityContext,
)
from app.proactive_routing import ProactiveModalityRouter


class ProactiveModalityRouterUnitTests(unittest.TestCase):
    def setUp(self):
        self.agent = Mock(spec=FridayAgent)
        self.agent.bridge = Mock()
        self.agent._synthesize_sync = Mock(return_value=(b"\x00\x01\x02\x03", "audio/pcm;rate=24000"))
        self.router = ProactiveModalityRouter(agent=self.agent)

    def test_web_payload_formatting_includes_visual_tag_and_evidence(self):
        decision = InterventionDecision(
            event_id="evt-web-1",
            should_intervene=True,
            level=InterventionLevel.IMPORTANT,
            score=0.82,
            severity=0.9,
            confidence=0.95,
            intrusiveness_penalty=0.05,
            speak_immediately=False,
            wait_for_natural_pause=True,
            display_hud=True,
            record_learning=True,
            reason="Potential overvoltage on 5V rail.",
            recommended_action="Disconnect battery immediately.",
            evidence_summary=["[SENSOR_MEASURED] V_in=9.2V"],
        )

        payload = self.router.format_payload_for_web(decision)
        self.assertEqual(payload["modality"], "web")
        self.assertEqual(payload["type"], "proactive_intervention")
        self.assertEqual(payload["level"], "important")
        self.assertIn("[SHOW_VISUAL: alert=proactive_intervention | level=important]", payload["visual_tag"])
        self.assertEqual(payload["reason"], "Potential overvoltage on 5V rail.")
        self.assertEqual(len(payload["evidence_summary"]), 1)
        self.assertEqual(payload["evidence_summary"][0], "[SENSOR_MEASURED] V_in=9.2V")

    def test_satellite_payload_formatting_suppresses_visual_tags_and_generates_voice(self):
        decision = InterventionDecision(
            event_id="evt-sat-1",
            should_intervene=True,
            level=InterventionLevel.CRITICAL,
            score=0.95,
            severity=1.0,
            confidence=0.95,
            intrusiveness_penalty=0.0,
            speak_immediately=True,
            wait_for_natural_pause=False,
            display_hud=True,
            record_learning=True,
            reason="Component temperature at 125°C [SHOW_VISUAL: temp_gauge].",
            recommended_action="Cut main power supply [SHOW_VISUAL: e_stop].",
            evidence_summary=["[SENSOR_MEASURED] Temp sensor: 125C"],
        )

        payload = self.router.format_payload_for_satellite(decision)
        self.assertEqual(payload["modality"], "esp32_satellite")
        self.assertEqual(payload["type"], "proactive_voice_intervention")
        self.assertEqual(payload["level"], "critical")
        self.assertNotIn("[SHOW_VISUAL", payload["spoken_text"])
        self.assertIn("Sir, emergency safety alert: Component temperature at 125°C. Cut main power supply", payload["spoken_text"])

    def test_satellite_sinhala_spoken_text_formatting(self):
        decision = InterventionDecision(
            event_id="evt-sin-1",
            should_intervene=True,
            level=InterventionLevel.IMPORTANT,
            score=0.88,
            severity=0.9,
            confidence=0.98,
            intrusiveness_penalty=0.0,
            speak_immediately=False,
            wait_for_natural_pause=True,
            display_hud=True,
            record_learning=True,
            reason="මෝටරයේ උෂ්ණත්වය අධික ලෙස ඉහළ ගොස් ඇත [SHOW_VISUAL: motor].",
            recommended_action="කරුණාකර බල සැපයුම විසන්ධි කරන්න.",
            evidence_summary=[],
        )

        payload = self.router.format_payload_for_satellite(decision)
        self.assertIn("Sir, ආරක්ෂක අවවාදයක්:", payload["spoken_text"])
        self.assertIn("මෝටරයේ උෂ්ණත්වය අධික ලෙස ඉහළ ගොස් ඇත", payload["spoken_text"])
        self.assertNotIn("[SHOW_VISUAL", payload["spoken_text"])

    def test_suppressed_decision_returns_suppressed_status(self):
        silent_decision = InterventionDecision(
            event_id="evt-silent",
            should_intervene=False,
            level=InterventionLevel.SUPPRESSED,
            score=0.35,
            severity=0.4,
            confidence=0.5,
            intrusiveness_penalty=0.5,
            speak_immediately=False,
            wait_for_natural_pause=False,
            display_hud=False,
            record_learning=True,
            reason="Score below intervention threshold.",
            recommended_action="",
            evidence_summary=[],
        )

        loop = asyncio.new_event_loop()
        try:
            res = loop.run_until_complete(self.router.route_decision(silent_decision, client_type="web"))
            self.assertEqual(res["status"], "suppressed")
            self.assertIn("threshold", res["reason"])
        finally:
            loop.close()

    def test_broadcast_routes_to_web_and_satellite_simultaneously(self):
        web_ws = AsyncMock()
        sat_ws = AsyncMock()

        self.router.register_client(web_ws, client_type="web")
        self.router.register_client(sat_ws, client_type="esp32_satellite")

        decision = InterventionDecision(
            event_id="evt-broadcast",
            should_intervene=True,
            level=InterventionLevel.IMPORTANT,
            score=0.80,
            severity=0.85,
            confidence=0.94,
            intrusiveness_penalty=0.0,
            speak_immediately=False,
            wait_for_natural_pause=True,
            display_hud=True,
            record_learning=True,
            reason="Capacitor degradation detected.",
            recommended_action="Inspect filter capacitor C3.",
            evidence_summary=[],
        )

        loop = asyncio.new_event_loop()
        try:
            results = loop.run_until_complete(self.router.broadcast_intervention(decision))
            self.assertEqual(len(results), 2)

            modalities = {r["modality"] for r in results}
            self.assertEqual(modalities, {"web", "esp32_satellite"})

            web_call_arg = web_ws.send_json.call_args[0][0]
            self.assertEqual(web_call_arg["modality"], "web")
            self.assertIn("[SHOW_VISUAL:", web_call_arg["visual_tag"])

            sat_call_arg = sat_ws.send_json.call_args_list[0][0][0]
            self.assertEqual(sat_call_arg["modality"], "esp32_satellite")
            self.assertNotIn("[SHOW_VISUAL", sat_call_arg["spoken_text"])
            self.assertTrue(sat_ws.send_bytes.called)
        finally:
            loop.close()

    def test_offline_fallback_triggers_telegram_alert(self):
        self.agent.send_telegram_alert = AsyncMock()
        decision = InterventionDecision(
            event_id="evt-crit",
            should_intervene=True,
            level=InterventionLevel.CRITICAL,
            score=0.98,
            severity=1.0,
            confidence=0.98,
            intrusiveness_penalty=0.0,
            speak_immediately=True,
            wait_for_natural_pause=False,
            display_hud=True,
            record_learning=True,
            reason="Thermal runaway emergency.",
            recommended_action="Evacuate and cutoff power.",
            evidence_summary=[],
        )

        loop = asyncio.new_event_loop()
        try:
            results = loop.run_until_complete(self.router.broadcast_intervention(decision))
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "offline_telegram_fallback")
            self.assertTrue(results[0]["delivered"])
            self.agent.send_telegram_alert.assert_called_once()
        finally:
            loop.close()


class ProactiveModalityRoutingApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous_state = app.state._state.copy()
        self.engine = ProactiveEngine()
        self.agent = Mock(spec=FridayAgent)
        self.agent.bridge = Mock()
        self.agent._synthesize_sync = Mock(return_value=(b"\x00\x01\x02\x03", "audio/pcm;rate=24000"))
        self.router = ProactiveModalityRouter(agent=self.agent)
        self.agent.proactive_router = self.router
        self.agent.route_proactive_decision = self.router.route_decision
        self.agent.broadcast_proactive_intervention = self.router.broadcast_intervention

        app.state.proactive_engine = self.engine
        app.state.agent = self.agent
        app.state.proactive_router = self.router

        self.api_token = "proactive-test-token-" + "x" * 32
        self.token_patch = patch("app.main._API_TOKEN", self.api_token)
        self.token_patch.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )
        self.headers = {
            "Authorization": f"Bearer {self.api_token}",
        }

    async def asyncTearDown(self):
        await self.client.aclose()
        self.token_patch.stop()
        app.state._state.clear()
        app.state._state.update(self.previous_state)

    async def test_evaluate_endpoint_web_modality(self):
        response = await self.client.post(
            "/api/proactive/evaluate",
            headers=self.headers,
            json={
                "event_id": "eval-1",
                "event_type": "THERMAL_HAZARD",
                "severity": 0.95,
                "confidence": 0.95,
                "affected_component": "Power Regulator",
                "recommended_action": "Power off immediately.",
                "evidence": [
                    {
                        "label": "Thermal sensor",
                        "content": "Arc detected",
                        "confidence": 0.95,
                        "provenance": "SENSOR_MEASURED",
                    }
                ],
                "safety_classification": "HAZARD_CRITICAL",
                "client_type": "web",
            },
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["decision"]["should_intervene"])
        self.assertEqual(data["decision"]["level"], "CRITICAL")
        self.assertIsNotNone(data["dispatched"])
        self.assertEqual(data["dispatched"]["modality"], "web")
        self.assertIn("[SHOW_VISUAL: alert=proactive_intervention", data["dispatched"]["visual_tag"])

    async def test_evaluate_endpoint_satellite_modality(self):
        response = await self.client.post(
            "/api/proactive/evaluate",
            headers=self.headers,
            json={
                "event_id": "eval-2",
                "event_type": "CIRCUIT_ANOMALY",
                "severity": 0.85,
                "confidence": 0.85,
                "affected_component": "Bearing friction approaching limit [SHOW_VISUAL: rpm_gauge]",
                "recommended_action": "Apply lubrication to gear 2.",
                "safety_classification": "HAZARD_WARNING",
                "client_type": "esp32_satellite",
            },
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["decision"]["should_intervene"])
        self.assertEqual(data["dispatched"]["modality"], "esp32_satellite")
        self.assertNotIn("[SHOW_VISUAL", data["dispatched"]["spoken_text"])
        self.assertIn("Sir, safety advisory", data["dispatched"]["spoken_text"])

    async def test_evaluate_endpoint_invalid_event_type_returns_422(self):
        response = await self.client.post(
            "/api/proactive/evaluate",
            headers=self.headers,
            json={
                "event_id": "eval-bad",
                "event_type": "invalid_event_kind",
                "severity": 0.5,
                "confidence": 0.5,
                "recommended_action": "test",
            },
        )
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
