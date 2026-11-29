"""Tests for Phase 5: Autonomous Self-Learning & Experience Engine."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from app.agent import FridayAgent
from app.experience_engine import ExperienceEngine, ExperienceRecord
from app.main import app
from memory.persistence import PersistenceStore


class ExperienceEngineUnitTests(unittest.TestCase):
    def setUp(self):
        self.creds_patch = patch(
            "memory.persistence.resolve_supabase_credentials",
            return_value=("", "", "unconfigured_local_sqlite"),
        )
        self.creds_patch.start()
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "test_experiences.db"
        self.store = PersistenceStore(db_path=self.db_path)
        self.engine = ExperienceEngine(store=self.store)

    def tearDown(self):
        self.store.close()
        self.creds_patch.stop()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    def test_record_new_experience_creates_record_and_persists(self):
        rec = self.engine.record_experience(
            domain="circuit",
            problem_signature="led_direct_9v",
            lesson_learned="Always insert a 220Ω-330Ω series resistor before connecting an LED to 9V.",
            context_summary="Status LED connected directly across 9V battery rail.",
            action_taken="Halted power and calculated overcurrent burnout risk.",
            outcome="HAZARD_PREVENTED",
            confidence=0.98,
        )

        self.assertIsNotNone(rec.experience_id)
        self.assertEqual(rec.domain, "circuit")
        self.assertEqual(rec.repeat_count, 1)
        self.assertAlmostEqual(rec.confidence, 0.98, places=2)
        self.assertIn("220Ω-330Ω", rec.lesson_learned)

    def test_repeated_observation_reinforces_and_increments_count(self):
        self.engine.record_experience(
            domain="circuit",
            problem_signature="led_direct_9v",
            lesson_learned="Always insert a 220Ω-330Ω resistor for LED on 9V.",
            confidence=0.90,
        )
        reinforced = self.engine.record_experience(
            domain="circuit",
            problem_signature="led_direct_9v",
            lesson_learned="Always insert a 220Ω-330Ω resistor for LED on 9V.",
            confidence=0.98,
        )

        self.assertEqual(reinforced.repeat_count, 2)
        self.assertGreater(reinforced.confidence, 0.90)

    def test_domain_specific_helpers(self):
        circ_rec = self.engine.record_circuit_lesson(
            component_name="Motor Driver L298N",
            hazard_description="Surface temp 112°C exceeding rating",
            safe_remediation="Attach aluminium heatsink and lower PWM duty cycle.",
        )
        self.assertEqual(circ_rec.domain, "circuit")
        self.assertIn("circuit_hazard_motor_driver_l298n", circ_rec.problem_signature)

        rob_rec = self.engine.record_robotics_lesson(
            vehicle_id="car-01",
            incident_type="PROXIMITY_BREACH",
            preventive_rule="Maintain minimum 15cm safety buffer to avoid hard-stop braking.",
        )
        self.assertEqual(rob_rec.domain, "robotics")

        code_rec = self.engine.record_coding_lesson(
            error_pattern="SyntaxError: invalid syntax line 12",
            corrective_advice="Verify closing parentheses before line break.",
        )
        self.assertEqual(code_rec.domain, "coding")

        tool_rec = self.engine.record_tool_outcome(
            tool_name="weather_report",
            success=False,
            error_detail="API timeout",
            remediation="Retry with fallback cached location.",
        )
        self.assertEqual(tool_rec.domain, "tool_execution")
        self.assertEqual(tool_rec.outcome, "FAILURE")

    def test_query_lessons_keyword_and_domain_filtering(self):
        self.engine.record_experience(
            domain="circuit",
            problem_signature="led_unresisted",
            lesson_learned="Use 220Ω resistor on LED",
            confidence=0.95,
        )
        self.engine.record_experience(
            domain="robotics",
            problem_signature="robot_obstacle_corner",
            lesson_learned="Corner detection distance threshold is 20cm",
            confidence=0.90,
        )

        circuit_lessons = self.engine.query_lessons(domain="circuit")
        self.assertEqual(len(circuit_lessons), 1)
        self.assertEqual(circuit_lessons[0].domain, "circuit")

        search_results = self.engine.query_lessons(query="obstacle threshold")
        self.assertEqual(len(search_results), 1)
        self.assertEqual(search_results[0].domain, "robotics")

    def test_format_lessons_for_context_generates_markdown(self):
        self.engine.record_experience(
            domain="circuit",
            problem_signature="led_resistor",
            lesson_learned="Always limit LED current with series resistor.",
        )
        self.engine.record_experience(
            domain="circuit",
            problem_signature="led_resistor",
            lesson_learned="Always limit LED current with series resistor.",
        )

        md = self.engine.format_lessons_for_context()
        self.assertIn("Verified Past Lessons", md)
        self.assertIn("[CIRCUIT]: Always limit LED current", md)
        self.assertIn("verified 2x", md)

    def test_persistence_rehydration_restores_experiences(self):
        self.engine.record_experience(
            domain="robotics",
            problem_signature="brake_latency",
            lesson_learned="Braking requires 0.2s deceleration window.",
            confidence=0.92,
        )

        # Create new engine pointing to same database
        store2 = PersistenceStore(db_path=self.db_path)
        try:
            restarted_engine = ExperienceEngine(store=store2)
            lessons = restarted_engine.query_lessons(domain="robotics")
            self.assertEqual(len(lessons), 1)
            self.assertEqual(lessons[0].problem_signature, "brake_latency")
            self.assertIn("deceleration window", lessons[0].lesson_learned)
        finally:
            store2.close()


class ExperienceEngineApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.creds_patch = patch(
            "memory.persistence.resolve_supabase_credentials",
            return_value=("", "", "unconfigured_local_sqlite"),
        )
        self.creds_patch.start()
        self.previous_state = app.state._state.copy()
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "api_experiences.db"
        self.store = PersistenceStore(db_path=self.db_path)
        self.engine = ExperienceEngine(store=self.store)
        app.state.experience_engine = self.engine

        self.api_token = "experience-test-token-" + "x" * 32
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
        self.creds_patch.stop()
        app.state._state.clear()
        app.state._state.update(self.previous_state)
        self.store.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    async def test_record_and_get_lessons_api(self):
        # 1. Post new experience
        post_res = await self.client.post(
            "/api/experience/record",
            headers=self.headers,
            json={
                "domain": "circuit",
                "problem_signature": "led_9v_burnout",
                "lesson_learned": "Never connect bare LED to 9V battery.",
                "context_summary": "9V battery test circuit",
                "confidence": 0.99,
            },
        )
        self.assertEqual(post_res.status_code, 200)
        data = post_res.json()
        self.assertEqual(data["domain"], "circuit")
        self.assertEqual(data["repeat_count"], 1)

        # 2. Query lessons via GET
        get_res = await self.client.get(
            "/api/experience/lessons",
            headers=self.headers,
            params={"domain": "circuit"},
        )
        self.assertEqual(get_res.status_code, 200)
        lessons_data = get_res.json()
        self.assertEqual(lessons_data["count"], 1)
        self.assertEqual(lessons_data["lessons"][0]["problem_signature"], "led_9v_burnout")

    async def test_unauthorized_request_rejected(self):
        res = await self.client.get("/api/experience/lessons")
        self.assertEqual(res.status_code, 401)


class ExperienceAgentIntegrationTests(unittest.TestCase):
    def test_agent_system_instruction_includes_lessons(self):
        agent = object.__new__(FridayAgent)
        agent._family_shared_history = []
        temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        db_path = Path(temp_dir.name) / "agent_exp.db"
        store = PersistenceStore(db_path=db_path)
        try:
            engine = ExperienceEngine(store=store)
            engine.record_experience(
                domain="circuit",
                problem_signature="led_series_resistor",
                lesson_learned="Always include 220Ω series resistor on LED.",
            )
            agent.experience_engine = engine

            with patch("app.access_control.current_role", return_value="MASTER"):
                instruction = agent._system_instruction()
                self.assertIn("Verified Past Lessons & Experience Memory", instruction)
                self.assertIn("[CIRCUIT]: Always include 220Ω series resistor", instruction)
        finally:
            store.close()
            try:
                temp_dir.cleanup()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
