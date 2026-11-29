"""Tests for Phase 4: Proactive Safety Intelligence across Circuits, Robotics, and Code."""
from __future__ import annotations

import unittest

from app.ambient_observer import AmbientObserver
from app.predictive_engine import (
    evaluate_circuit_safety,
    simulate_circuit_physics,
)
from app.proactive_engine import (
    EventType,
    InterventionLevel,
    ProactiveEngine,
    SafetyClassification,
    UserActivityContext,
)
from app.robotics.collision_guard import CollisionGuard, EMERGENCY_DISTANCE_CM


class ProactiveCircuitSafetyTests(unittest.TestCase):
    def test_bare_led_directly_on_9v_battery_triggers_critical_hazard(self):
        bare_led_circuit = [
            {
                "id": "led_bare",
                "name": "Status Indicator LED",
                "type": "led",
                "resistance_ohms": 30.0,
                "max_voltage_v": 2.6,
                "max_temp_c": 75.0,
                "thermal_resistance_c_per_w": 65.0,
                "branch": "branch_led",
            }
        ]

        # 1. Physical Kirchhoff solver check
        sim = simulate_circuit_physics(input_voltage_v=9.0, components=bare_led_circuit)
        self.assertEqual(sim["status"], "critical_failure")
        self.assertTrue(sim["bare_led_hazard"])
        self.assertEqual(len(sim["failed_components"]), 1)
        self.assertEqual(sim["failed_components"][0]["status"], "FAILED")
        self.assertIn("without current-limiting series resistor", sim["failed_components"][0]["reason"])

        # Check explicit remediation advice recommending 220Ω - 330Ω resistor
        self.assertTrue(any("220Ω - 330Ω" in r for r in sim["remediation_steps"]))

        # 2. Proactive safety event generator
        event = evaluate_circuit_safety(input_voltage_v=9.0, components=bare_led_circuit)
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, EventType.CIRCUIT_DAMAGE_RISK)
        self.assertEqual(event.safety_classification, SafetyClassification.HAZARD_CRITICAL)
        self.assertGreaterEqual(event.severity, 0.95)
        self.assertIn("220Ω - 330Ω", event.recommended_action)

        # 3. Proactive Decision Engine override
        engine = ProactiveEngine()
        context = UserActivityContext(is_speaking=True, is_typing=True, quiet_mode=True)
        decision = engine.evaluate_event(event, context=context)
        self.assertTrue(decision.should_intervene)
        self.assertEqual(decision.level, InterventionLevel.CRITICAL)
        self.assertTrue(decision.speak_immediately)

    def test_nominal_circuit_with_proper_resistor_is_safe(self):
        nominal_circuit = [
            {
                "id": "r_limiter",
                "name": "220Ω Limiting Resistor",
                "type": "resistor",
                "resistance_ohms": 220.0,
                "max_voltage_v": 12.0,
                "branch": "branch_led",
            },
            {
                "id": "led_safe",
                "name": "Protected LED",
                "type": "led",
                "resistance_ohms": 30.0,
                "max_voltage_v": 2.6,
                "max_temp_c": 75.0,
                "branch": "branch_led",
            },
        ]

        sim = simulate_circuit_physics(input_voltage_v=5.0, components=nominal_circuit)
        self.assertEqual(sim["status"], "ok")
        self.assertFalse(sim["bare_led_hazard"])
        self.assertEqual(len(sim["failed_components"]), 0)

        event = evaluate_circuit_safety(input_voltage_v=5.0, components=nominal_circuit)
        self.assertIsNone(event)


class ProactiveRoboticsSafetyTests(unittest.TestCase):
    def setUp(self):
        self.guard = CollisionGuard()

    def test_proximity_hazard_below_emergency_distance_triggers_critical_event(self):
        event = self.guard.evaluate_proximity_safety("car-01", distance_cm=8.5)
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, EventType.COLLISION_HAZARD)
        self.assertEqual(event.safety_classification, SafetyClassification.HAZARD_CRITICAL)
        self.assertGreaterEqual(event.severity, 0.95)
        self.assertIn("Halt vehicle immediately", event.recommended_action)

    def test_proximity_warning_approaching_boundary(self):
        event = self.guard.evaluate_proximity_safety("car-01", distance_cm=20.0)
        self.assertIsNotNone(event)
        self.assertEqual(event.event_type, EventType.COLLISION_HAZARD)
        self.assertEqual(event.safety_classification, SafetyClassification.HAZARD_WARNING)
        self.assertIn("steer away", event.recommended_action.lower())

    def test_safe_distance_returns_none(self):
        event = self.guard.evaluate_proximity_safety("car-01", distance_cm=55.0)
        self.assertIsNone(event)


class ProactiveCodingMistakeTests(unittest.TestCase):
    def setUp(self):
        self.observer = AmbientObserver()
        self.observer.set_consent("developer-1", True)

    def test_repeated_syntax_error_triggers_repeated_mistake_alert(self):
        # First syntax error on line 1
        res1 = self.observer.observe_code("developer-1", "evt-1", "python_code_buffer", "def broken_fn(:", now=10.0)
        self.assertEqual(res1.status, "alert")
        self.assertEqual(res1.alert["category"], "python_syntax")
        self.assertEqual(res1.alert["repeat_count"], 1)

        # Second syntax error on the exact same line within 120s
        res2 = self.observer.observe_code("developer-1", "evt-2", "python_code_buffer", "def broken_fn(;", now=80.0)
        self.assertEqual(res2.status, "alert")
        self.assertEqual(res2.alert["category"], "repeated_syntax_error")
        self.assertEqual(res2.alert["repeat_count"], 2)
        self.assertIn("Repeated syntax issue", res2.alert["message"])
        self.assertGreaterEqual(res2.alert["intervention_score"], 0.70)


if __name__ == "__main__":
    unittest.main()

