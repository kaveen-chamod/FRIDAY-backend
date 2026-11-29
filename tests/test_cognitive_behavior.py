from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from app.cognitive_behavior import (
    CognitiveBehaviorCoordinator,
    InterruptionStyle,
    UserInterruptionPreferences,
)
from app.main import app
from app.proactive_engine import (
    EventType,
    InterventionLevel,
    ProactiveDecisionEngine,
    ProactiveEvent,
    SafetyClassification,
)
from memory.persistence import PersistenceStore


class CognitiveBehaviorUnitTests(unittest.TestCase):
    def setUp(self):
        self.engine = ProactiveDecisionEngine(cooldown_seconds=30.0)
        self.mock_agent = MagicMock()
        self.coordinator = CognitiveBehaviorCoordinator(
            agent=self.mock_agent,
            proactive_engine=self.engine,
        )

    def test_default_preferences_and_updates(self):
        prefs = self.coordinator.get_preferences("tony_stark")
        self.assertEqual(prefs.user_id, "tony_stark")
        self.assertFalse(prefs.quiet_mode)
        self.assertFalse(prefs.guardian_mode)
        self.assertEqual(prefs.interruption_style, InterruptionStyle.BALANCED)

        updated = self.coordinator.update_preferences(
            user_id="tony_stark",
            quiet_mode=True,
            interruption_style="urgent_only",
            custom_cooldown_seconds=120.0,
        )
        self.assertTrue(updated.quiet_mode)
        self.assertEqual(updated.interruption_style, InterruptionStyle.URGENT_ONLY)
        self.assertEqual(updated.custom_cooldown_seconds, 120.0)

    def test_scenario_a_battery_to_bare_led(self):
        # Hazardous connection: 9V battery directly to bare LED without resistor
        decision_hazard = self.coordinator.evaluate_scenario_a_battery_led(
            has_9v_battery=True,
            has_led=True,
            has_resistor=False,
            series_resistance_ohms=0.0,
        )
        self.assertTrue(decision_hazard.should_intervene)
        self.assertEqual(decision_hazard.level, InterventionLevel.CRITICAL)
        self.assertTrue(decision_hazard.speak_immediately)
        self.assertIn("bare LED connected directly to a 9V battery", decision_hazard.recommended_action)

        # Safe connection: with 470 ohm resistor
        self.coordinator.proactive_engine.clear_cooldowns()
        decision_safe = self.coordinator.evaluate_scenario_a_battery_led(
            has_9v_battery=True,
            has_led=True,
            has_resistor=True,
            series_resistance_ohms=470.0,
        )
        self.assertFalse(decision_safe.should_intervene)
        self.assertEqual(decision_safe.level, InterventionLevel.SUPPRESSED)

    def test_scenario_b_repeated_code_error(self):
        # Repeated error (count >= 2)
        decision_repeated = self.coordinator.evaluate_scenario_b_repeated_error(
            error_name="SyntaxError",
            occurrence_count=3,
            error_detail="missing closing bracket",
        )
        self.assertTrue(decision_repeated.should_intervene)
        self.assertIn(decision_repeated.level, {InterventionLevel.IMPORTANT, InterventionLevel.NON_URGENT})
        self.assertIn("same error you've encountered several times", decision_repeated.recommended_action)
        self.assertIn("missing closing bracket", decision_repeated.recommended_action)

        # Single non-repeated occurrence (count = 1)
        self.coordinator.proactive_engine.clear_cooldowns()
        decision_single = self.coordinator.evaluate_scenario_b_repeated_error(
            error_name="SyntaxError",
            occurrence_count=1,
            error_detail="missing closing bracket",
        )
        self.assertFalse(decision_single.should_intervene)

    def test_scenario_c_temperature_risk(self):
        # Temperature exceeds safe limit (85C >= 80C)
        decision_temp = self.coordinator.evaluate_scenario_c_temperature_risk(
            measured_temp_c=86.5,
            safe_limit_c=80.0,
            component_name="Drive Motor Inverter",
        )
        self.assertTrue(decision_temp.should_intervene)
        self.assertEqual(decision_temp.level, InterventionLevel.CRITICAL)
        self.assertTrue(decision_temp.speak_immediately)
        self.assertEqual(decision_temp.recommended_action, CognitiveBehaviorCoordinator.PHRASE_SCENARIO_C)

        # Nominal temperature (45C < 80C)
        self.coordinator.proactive_engine.clear_cooldowns()
        decision_nominal = self.coordinator.evaluate_scenario_c_temperature_risk(
            measured_temp_c=45.0,
            safe_limit_c=80.0,
            component_name="Drive Motor Inverter",
        )
        self.assertFalse(decision_nominal.should_intervene)

    def test_scenario_d_non_urgent_improvement(self):
        decision_flow = self.coordinator.evaluate_scenario_d_workflow_improvement(
            suggestion="Enable automated test runner watch mode"
        )
        self.assertTrue(decision_flow.should_intervene)
        self.assertEqual(decision_flow.level, InterventionLevel.NON_URGENT)
        self.assertFalse(decision_flow.speak_immediately)
        self.assertTrue(decision_flow.display_hud)
        self.assertIn("I'll keep it available until you're ready", decision_flow.recommended_action)

    def test_scenario_e_intensive_work_never_suppresses_critical_hazard(self):
        # 1. Critical safety hazard when user is intensively typing & speaking
        critical_event = ProactiveEvent(
            event_id="crit_hazard_01",
            event_type=EventType.COLLISION_HAZARD,
            source="collision_guard",
            severity=0.98,
            confidence=0.98,
            affected_component="Robot Arm Joint 3",
            recommended_action="Emergency brake engaged",
            safety_classification=SafetyClassification.HAZARD_CRITICAL,
        )
        decision_crit = self.coordinator.evaluate_scenario_e_intensive_work(
            event=critical_event,
            user_is_speaking=True,
            user_is_typing=True,
        )
        # MUST NEVER BE SUPPRESSED!
        self.assertTrue(decision_crit.should_intervene)
        self.assertEqual(decision_crit.level, InterventionLevel.CRITICAL)
        self.assertTrue(decision_crit.speak_immediately)

        # 2. Minor suggestion when user is intensively typing & speaking
        self.coordinator.proactive_engine.clear_cooldowns()
        minor_event = ProactiveEvent(
            event_id="minor_sugg_01",
            event_type=EventType.EFFICIENCY_SUGGESTION,
            source="workflow",
            severity=0.35,
            confidence=0.60,
            affected_component="Terminal",
            recommended_action="Consider running tests with -q",
            safety_classification=SafetyClassification.INFORMATIONAL,
        )
        decision_minor = self.coordinator.evaluate_scenario_e_intensive_work(
            event=minor_event,
            user_is_speaking=True,
            user_is_typing=True,
        )
        # MUST BE SUPPRESSED to avoid annoying the user
        self.assertFalse(decision_minor.should_intervene)
        self.assertEqual(decision_minor.level, InterventionLevel.SUPPRESSED)

    def test_natural_pause_queue_and_flush(self):
        decision = self.coordinator.evaluate_scenario_d_workflow_improvement("Test suggestion")
        self.coordinator.queue_for_natural_pause(
            decision=decision,
            client_type="web",
            spoken_text="Workflow tip queued",
        )
        pending = self.coordinator.get_pending_notifications()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["spoken_text"], "Workflow tip queued")

        flushed = self.coordinator.flush_on_natural_pause()
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0].spoken_text, "Workflow tip queued")

        # After flush, queue is empty
        self.assertEqual(len(self.coordinator.get_pending_notifications()), 0)


class CognitiveBehaviorApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.previous_state = app.state._state.copy()
        self.mock_agent = MagicMock()
        self.mock_agent._verified_speaker.return_value = {
            "profile_id": "operator_42",
            "role": "MASTER",
            "name": "Operator",
        }

        self.coordinator = CognitiveBehaviorCoordinator(agent=self.mock_agent)
        app.state.agent = self.mock_agent
        app.state.cognitive_behavior = self.coordinator

        self.api_token = "cognitive-test-token-" + "x" * 32
        self.token_patch = patch("app.main._API_TOKEN", self.api_token)
        self.token_patch.start()

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )
        self.headers = {"Authorization": f"Bearer {self.api_token}"}

    async def asyncTearDown(self):
        await self.client.aclose()
        self.token_patch.stop()
        app.state._state.clear()
        app.state._state.update(self.previous_state)

    async def test_preferences_api_get_and_post(self):
        # 1. GET default preferences
        res1 = await self.client.get("/api/cognitive/preferences", headers=self.headers)
        self.assertEqual(res1.status_code, 200)
        self.assertFalse(res1.json()["quiet_mode"])

        # 2. POST updated preferences
        res2 = await self.client.post(
            "/api/cognitive/preferences",
            headers=self.headers,
            json={
                "quiet_mode": True,
                "guardian_mode": True,
                "interruption_style": "urgent_only",
                "custom_cooldown_seconds": 90.0,
            },
        )
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()["quiet_mode"])
        self.assertTrue(res2.json()["guardian_mode"])
        self.assertEqual(res2.json()["interruption_style"], "urgent_only")
        self.assertEqual(res2.json()["custom_cooldown_seconds"], 90.0)

    async def test_scenarios_evaluation_api(self):
        # Scenario A
        res_a = await self.client.post(
            "/api/cognitive/evaluate-scenario",
            headers=self.headers,
            json={
                "scenario": "A",
                "parameters": {"has_9v_battery": True, "has_led": True, "has_resistor": False},
            },
        )
        self.assertEqual(res_a.status_code, 200)
        self.assertTrue(res_a.json()["should_intervene"])
        self.assertEqual(res_a.json()["level"], "CRITICAL")

        # Scenario C
        res_c = await self.client.post(
            "/api/cognitive/evaluate-scenario",
            headers=self.headers,
            json={
                "scenario": "C",
                "parameters": {"measured_temp_c": 88.0, "safe_limit_c": 80.0},
            },
        )
        self.assertEqual(res_c.status_code, 200)
        self.assertTrue(res_c.json()["should_intervene"])
        self.assertEqual(res_c.json()["level"], "CRITICAL")

    async def test_pending_pause_queue_api(self):
        # Queue item via coordinator
        sc_d = self.coordinator.evaluate_scenario_d_workflow_improvement()
        self.coordinator.queue_for_natural_pause(sc_d, spoken_text="Watch mode ready")

        res_pend = await self.client.get("/api/cognitive/pending", headers=self.headers)
        self.assertEqual(res_pend.status_code, 200)
        self.assertEqual(res_pend.json()["count"], 1)

        res_flush = await self.client.post("/api/cognitive/flush-pause", headers=self.headers)
        self.assertEqual(res_flush.status_code, 200)
        self.assertEqual(res_flush.json()["count"], 1)
        self.assertEqual(res_flush.json()["delivered"][0], "Watch mode ready")


if __name__ == "__main__":
    unittest.main()
