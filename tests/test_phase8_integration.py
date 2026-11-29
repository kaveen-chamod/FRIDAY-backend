from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from app.ambient_observer import AmbientObserver, ObserverMode
from app.experience_engine import ExperienceEngine
from app.main import app
from app.proactive_engine import (
    InterventionDecision,
    InterventionLevel,
    ProactiveDecisionEngine,
)
from app.proactive_routing import ProactiveModalityRouter
from app.self_improvement import AdaptiveConfig, SelfImprovementEngine
from memory.persistence import PersistenceStore


def make_decision(
    event_id: str,
    level: InterventionLevel,
    reason: str,
    recommended_action: str = "",
    should_intervene: bool = True,
    score: float = 0.85,
    speak_immediately: bool = True,
) -> InterventionDecision:
    return InterventionDecision(
        event_id=event_id,
        should_intervene=should_intervene,
        level=level,
        score=score,
        severity=0.8,
        confidence=0.9,
        intrusiveness_penalty=0.1,
        speak_immediately=speak_immediately,
        wait_for_natural_pause=False,
        display_hud=True,
        record_learning=True,
        reason=reason,
        recommended_action=recommended_action,
        evidence_summary=["sensor_telemetry"],
    )


class Phase8ApiAndLifecyclesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous_state = app.state._state.copy()
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "phase8_test.db"
        self.store = PersistenceStore(db_path=self.db_path)

        self.mock_agent = MagicMock()
        self.mock_agent._verified_speaker.return_value = {
            "profile_id": "master_user",
            "role": "MASTER",
            "name": "Sir",
        }

        self.observer = AmbientObserver()
        self.proactive_engine = ProactiveDecisionEngine()
        self.experience_engine = ExperienceEngine(store=self.store)
        self.self_improvement = SelfImprovementEngine(
            persistence_store=self.store,
            experience_engine=self.experience_engine,
        )

        app.state.agent = self.mock_agent
        app.state.ambient_observer = self.observer
        app.state.proactive_engine = self.proactive_engine
        app.state.experience_engine = self.experience_engine
        app.state.self_improvement = self.self_improvement

        self.api_token = "phase8-test-token-" + "x" * 32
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
        self.store.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    async def test_proactive_consent_api(self):
        # Initial status should be disabled
        res1 = await self.client.get("/api/proactive/consent", headers=self.headers)
        self.assertEqual(res1.status_code, 200)
        self.assertFalse(res1.json()["enabled"])

        # Enable consent
        res2 = await self.client.post(
            "/api/proactive/consent",
            headers=self.headers,
            json={"enabled": True},
        )
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()["enabled"])
        self.assertEqual(res2.json()["status"], "updated")

        # Verify updated status
        res3 = await self.client.get("/api/proactive/consent", headers=self.headers)
        self.assertEqual(res3.status_code, 200)
        self.assertTrue(res3.json()["enabled"])

        # Revoke consent
        res4 = await self.client.post(
            "/api/proactive/consent",
            headers=self.headers,
            json={"enabled": False},
        )
        self.assertEqual(res4.status_code, 200)
        self.assertFalse(res4.json()["enabled"])

    async def test_proactive_mode_api(self):
        # Initial mode should be guardian
        res1 = await self.client.get("/api/proactive/mode", headers=self.headers)
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.json()["mode"], "guardian")

        # Switch mode to proactive_assistant
        res2 = await self.client.post(
            "/api/proactive/mode",
            headers=self.headers,
            json={"mode": "proactive_assistant"},
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["mode"], "proactive_assistant")
        self.assertEqual(res2.json()["status"], "updated")

        # Verify updated mode
        res3 = await self.client.get("/api/proactive/mode", headers=self.headers)
        self.assertEqual(res3.status_code, 200)
        self.assertEqual(res3.json()["mode"], "proactive_assistant")

        # Invalid mode rejected
        res4 = await self.client.post(
            "/api/proactive/mode",
            headers=self.headers,
            json={"mode": "invalid_super_mode"},
        )
        self.assertEqual(res4.status_code, 422)

    async def test_proactive_status_api(self):
        res = await self.client.get("/api/proactive/status", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "operational")
        self.assertIn("observer_mode", data)
        self.assertIn("consent", data)
        self.assertIn("daemon_running", data)
        self.assertIn("self_improvement_metrics", data)
        self.assertIn("adaptive_config", data)

    async def test_proactive_experiences_api(self):
        # Record a test experience
        self.experience_engine.record_experience(
            domain="robotics_safety",
            problem_signature="joint_velocity_overflow",
            lesson_learned="Clamp velocity limit to 1.5 rad/s",
            confidence=0.95,
        )

        res = await self.client.get(
            "/api/proactive/experiences",
            headers=self.headers,
            params={"domain": "robotics_safety", "limit": 5},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["lessons"][0]["domain"], "robotics_safety")
        self.assertEqual(
            body["lessons"][0]["lesson_learned"],
            "Clamp velocity limit to 1.5 rad/s",
        )


class Phase8ModalityAndBroadcastTests(unittest.TestCase):
    def setUp(self):
        self.mock_bridge = MagicMock()
        self.emitted_events: list[tuple[str, dict]] = []

        def record_emit(event_type, payload):
            self.emitted_events.append((event_type, payload))

        self.mock_bridge._emit.side_effect = record_emit

        self.mock_agent = MagicMock()
        self.mock_agent.bridge = self.mock_bridge
        self.mock_agent.send_telegram_alert = AsyncMock()
        self.router = ProactiveModalityRouter(agent=self.mock_agent)

    def test_broadcast_proactive_alert(self):
        decision = make_decision(
            event_id="alert_001",
            level=InterventionLevel.CRITICAL,
            score=0.95,
            reason="Thermal overload imminent on Drive Motor A",
            recommended_action="Reduce torque by 50%",
        )
        asyncio.run(self.router.broadcast_intervention(decision))

        event_names = [e[0] for e in self.emitted_events]
        self.assertIn("proactive_intervention", event_names)
        self.assertIn("proactive_alert", event_names)

        # Verify structured web payload
        alert_payload = next(e[1] for e in self.emitted_events if e[0] == "proactive_alert")
        self.assertEqual(alert_payload["level"], "critical")
        self.assertEqual(alert_payload["event_id"], "alert_001")
        self.assertIn("[SHOW_VISUAL: alert=proactive_intervention | level=critical]", alert_payload["visual_tag"])

    def test_broadcast_proactive_suggestion(self):
        decision = make_decision(
            event_id="sugg_001",
            level=InterventionLevel.NON_URGENT,
            score=0.72,
            reason="Frequent repeated test execution detected",
            recommended_action="Enable automated test runner watch mode",
        )
        asyncio.run(self.router.broadcast_intervention(decision))

        event_names = [e[0] for e in self.emitted_events]
        self.assertIn("proactive_intervention", event_names)
        self.assertIn("proactive_suggestion", event_names)

        sugg_payload = next(e[1] for e in self.emitted_events if e[0] == "proactive_suggestion")
        self.assertEqual(sugg_payload["level"], "non_urgent")
        self.assertEqual(sugg_payload["event_id"], "sugg_001")

    def test_satellite_formatting_suppresses_visual_tags_and_localizes(self):
        decision_en = make_decision(
            event_id="sat_en_01",
            level=InterventionLevel.CRITICAL,
            score=0.92,
            reason="High temperature detected [SHOW_VISUAL: heat_map]",
            recommended_action="Engage auxiliary cooling fan",
        )
        payload_en = self.router.format_payload_for_satellite(decision_en)
        self.assertEqual(payload_en["modality"], "esp32_satellite")
        self.assertNotIn("[SHOW_VISUAL", payload_en["spoken_text"])
        self.assertTrue(payload_en["spoken_text"].startswith("Sir, emergency safety alert:"))

        # Sinhala alert
        decision_si = make_decision(
            event_id="sat_si_01",
            level=InterventionLevel.CRITICAL,
            score=0.95,
            reason="බැටරි උෂ්ණත්වය ඉහළ ගොස් ඇත",
            recommended_action="කරුණාකර සිසිලනය ක්‍රියාත්මක කරන්න",
        )
        payload_si = self.router.format_payload_for_satellite(decision_si)
        self.assertTrue(payload_si["spoken_text"].startswith("Sir, හදිසි අනතුරු ඇඟවීමක්:"))
        self.assertNotIn("[SHOW_VISUAL", payload_si["spoken_text"])

    def test_tool_proposal_and_adaptation_applied_events(self):
        # 1. Test adaptation event emission
        from app.agent import FridayAgent
        agent = object.__new__(FridayAgent)
        agent.bridge = self.mock_bridge
        cfg = AdaptiveConfig(proactive_intervention_threshold=0.75)
        agent._on_adaptation_applied(cfg, "Optimizing threshold")

        event_names = [e[0] for e in self.emitted_events]
        self.assertIn("adaptation_applied", event_names)
        self.assertIn("system_adaptation_applied", event_names)


if __name__ == "__main__":
    unittest.main()
