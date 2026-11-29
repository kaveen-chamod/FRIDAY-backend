from __future__ import annotations

import time
import unittest

from app.proactive_engine import (
    EventType,
    EvidenceItem,
    EvidenceProvenance,
    InterventionDecision,
    InterventionLevel,
    ProactiveEngine,
    ProactiveEvent,
    SafetyClassification,
    UserActivityContext,
)


class ProactiveEngineTests(unittest.TestCase):
    def setUp(self):
        self.engine = ProactiveEngine(cooldown_seconds=60.0)

    def test_scoring_formula_calculation(self):
        # Severity = 0.8, Confidence = 0.9, Penalty = 0.0 -> Score = 0.72
        event = ProactiveEvent(
            event_type=EventType.CIRCUIT_ANOMALY,
            source="vision_analysis",
            severity=0.8,
            confidence=0.9,
            affected_component="ESP32 GPIO 18",
            recommended_action="Check pull-up resistor connection",
            safety_classification=SafetyClassification.HAZARD_WARNING,
        )
        context = UserActivityContext(is_speaking=False, is_typing=False)
        decision = self.engine.evaluate_event(event, context)
        self.assertAlmostEqual(decision.score, 0.72, places=2)
        self.assertEqual(decision.level, InterventionLevel.IMPORTANT)
        self.assertFalse(decision.speak_immediately)
        self.assertTrue(decision.wait_for_natural_pause)
        self.assertTrue(decision.display_hud)

    def test_critical_verified_safety_event_bypasses_penalty(self):
        # User is actively typing and in quiet mode, but high-severity thermal hazard is sensor-verified
        event = ProactiveEvent(
            event_type=EventType.THERMAL_HAZARD,
            source="hardware_telemetry",
            severity=1.0,
            confidence=0.95,
            affected_component="Motor Driver L298N",
            recommended_action="Halt vehicle and disconnect 7.4V battery pack",
            safety_classification=SafetyClassification.HAZARD_CRITICAL,
            evidence=[
                EvidenceItem(
                    label="Thermal junction sensor",
                    provenance=EvidenceProvenance.SENSOR_MEASURED,
                    details="Surface temperature at 88.5°C exceeds 80°C threshold",
                )
            ],
        )
        # Even with quiet_mode and active typing, critical hazards must not be suppressed
        busy_context = UserActivityContext(is_typing=True, quiet_mode=True)
        decision = self.engine.evaluate_event(event, busy_context)

        self.assertEqual(decision.level, InterventionLevel.CRITICAL)
        self.assertTrue(decision.should_intervene)
        self.assertTrue(decision.speak_immediately)
        self.assertFalse(decision.wait_for_natural_pause)
        self.assertTrue(decision.display_hud)
        self.assertEqual(decision.intrusiveness_penalty, 0.0)  # Critical override
        self.assertIn("Immediate attention required", decision.reason)

    def test_low_confidence_observations_do_not_create_false_critical_alerts(self):
        # AI guess with low confidence and unknown evidence
        event = ProactiveEvent(
            event_type=EventType.ELECTRICAL_HAZARD,
            source="camera_glance",
            severity=0.9,
            confidence=0.35,  # Low confidence AI hallucination risk
            affected_component="Battery wire",
            recommended_action="Visually inspect battery leads",
            safety_classification=SafetyClassification.ADVISORY,
            evidence=[
                EvidenceItem(
                    label="Visual occlusion",
                    provenance=EvidenceProvenance.UNKNOWN,
                    details="Connection obscured by shadow",
                )
            ],
        )
        context = UserActivityContext(is_typing=True)
        decision = self.engine.evaluate_event(event, context)

        # Raw score: 0.9 * 0.35 * (1 - 0.60) = 0.315 * 0.40 = 0.126 -> SUPPRESSED
        self.assertNotEqual(decision.level, InterventionLevel.CRITICAL)
        self.assertFalse(decision.speak_immediately)
        self.assertFalse(decision.should_intervene)
        self.assertEqual(decision.level, InterventionLevel.SUPPRESSED)

    def test_intrusiveness_penalty_suppresses_non_urgent_suggestions_when_busy(self):
        # Minor suggestion: severity = 0.3, confidence = 0.8
        event = ProactiveEvent(
            event_type=EventType.EFFICIENCY_SUGGESTION,
            source="code_analysis",
            severity=0.3,
            confidence=0.8,
            affected_component="loop_optimization",
            recommended_action="Use list comprehension instead of append loop",
            safety_classification=SafetyClassification.INFORMATIONAL,
        )

        # When idle: score = 0.3 * 0.8 * 1.0 = 0.24 -> Suppressed or near-suggestion
        # When typing (penalty = 0.60): score = 0.24 * 0.40 = 0.096 -> SUPPRESSED
        busy_context = UserActivityContext(is_typing=True)
        decision = self.engine.evaluate_event(event, busy_context)
        self.assertFalse(decision.should_intervene)
        self.assertEqual(decision.level, InterventionLevel.SUPPRESSED)
        self.assertTrue(decision.record_learning)

    def test_event_deduplication_and_cooldown(self):
        event1 = ProactiveEvent(
            event_type=EventType.CIRCUIT_ANOMALY,
            source="logic_probe",
            severity=0.7,
            confidence=0.9,
            affected_component="I2C Bus SDA",
            recommended_action="Verify pull-up resistor value",
            safety_classification=SafetyClassification.HAZARD_WARNING,
        )
        dec1 = self.engine.evaluate_event(event1, current_time=1000.0)
        self.assertTrue(dec1.should_intervene)

        # Immediate repeat of same event within cooldown window
        event2 = ProactiveEvent(
            event_type=EventType.CIRCUIT_ANOMALY,
            source="logic_probe",
            severity=0.7,
            confidence=0.9,
            affected_component="I2C Bus SDA",
            recommended_action="Verify pull-up resistor value",
            safety_classification=SafetyClassification.HAZARD_WARNING,
        )
        dec2 = self.engine.evaluate_event(event2, current_time=1010.0)  # Only 10s later (< 60s cooldown)
        self.assertFalse(dec2.should_intervene)
        self.assertEqual(dec2.level, InterventionLevel.SUPPRESSED)
        self.assertIn("cooldown window", dec2.reason)

        # Event after cooldown expires (> 60s)
        event3 = ProactiveEvent(
            event_type=EventType.CIRCUIT_ANOMALY,
            source="logic_probe",
            severity=0.7,
            confidence=0.9,
            affected_component="I2C Bus SDA",
            recommended_action="Verify pull-up resistor value",
            safety_classification=SafetyClassification.HAZARD_WARNING,
        )
        dec3 = self.engine.evaluate_event(event3, current_time=1070.0)  # 70s later (> 60s)
        self.assertTrue(dec3.should_intervene)

    def test_expired_events_are_suppressed(self):
        event = ProactiveEvent(
            event_type=EventType.COLLISION_RISK,
            source="lidar",
            severity=0.8,
            confidence=0.9,
            affected_component="Chassis Front",
            recommended_action="Slow down approaching obstacle",
            safety_classification=SafetyClassification.HAZARD_WARNING,
            expiration_seconds=10.0,
            timestamp=500.0,
        )
        decision = self.engine.evaluate_event(event, current_time=515.0)  # 15s after timestamp (> 10s expiration)
        self.assertFalse(decision.should_intervene)
        self.assertEqual(decision.level, InterventionLevel.SUPPRESSED)
        self.assertIn("expired", decision.reason)

    def test_evidence_provenance_labels_and_serialization(self):
        event = ProactiveEvent(
            event_type=EventType.ELECTRICAL_HAZARD,
            source="circuit_analyzer",
            severity=0.9,
            confidence=0.88,
            affected_component="Red LED",
            recommended_action="Insert 470 ohm resistor in series with 9V battery",
            safety_classification=SafetyClassification.HAZARD_CRITICAL,
            evidence=[
                EvidenceItem(
                    label="9V Battery Terminal",
                    provenance=EvidenceProvenance.VISUALLY_OBSERVED,
                    details="Direct positive terminal lead",
                ),
                EvidenceItem(
                    label="Forward Voltage Rating",
                    provenance=EvidenceProvenance.DATASHEET_VERIFIED,
                    details="V_f = 2.1V, I_max = 20mA",
                ),
                EvidenceItem(
                    label="Current limiter absent",
                    provenance=EvidenceProvenance.AI_ESTIMATED,
                    details="No series resistance detected along conductor path",
                ),
            ],
        )
        self.assertTrue(event.has_provenance(EvidenceProvenance.VISUALLY_OBSERVED))
        self.assertTrue(event.has_provenance(EvidenceProvenance.DATASHEET_VERIFIED))
        self.assertTrue(event.has_provenance(EvidenceProvenance.AI_ESTIMATED))
        self.assertFalse(event.has_provenance(EvidenceProvenance.SENSOR_MEASURED))

        event_dict = event.as_dict()
        self.assertEqual(len(event_dict["evidence"]), 3)
        self.assertEqual(event_dict["evidence"][0]["provenance"], "VISUALLY_OBSERVED")

        decision = self.engine.evaluate_event(event)
        self.assertEqual(decision.level, InterventionLevel.CRITICAL)
        self.assertEqual(len(decision.evidence_summary), 3)

    def test_learning_records_retained(self):
        event = ProactiveEvent(
            event_type=EventType.PROGRAMMING_ERROR,
            source="ast_observer",
            severity=0.2,
            confidence=0.5,
            affected_component="syntax_parser",
            recommended_action="Unmatched parenthesis",
            safety_classification=SafetyClassification.ADVISORY,
        )
        self.engine.evaluate_event(event)
        records = self.engine.learning_records
        self.assertGreaterEqual(len(records), 1)
        self.assertEqual(records[0]["event_type"], "PROGRAMMING_ERROR")


if __name__ == "__main__":
    unittest.main()

