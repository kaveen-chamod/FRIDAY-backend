from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import access_control
from app.self_improvement import (
    AdaptiveConfig,
    PerformanceMetrics,
    SelfImprovementEngine,
    MIN_INTERVENTION_THRESHOLD,
    MAX_INTERVENTION_THRESHOLD,
    MIN_OBSERVATION_INTERVAL,
    MAX_OBSERVATION_INTERVAL,
    MIN_THERMAL_WARNING,
    MAX_THERMAL_WARNING,
)
from memory.persistence import PersistenceStore


class SelfImprovementEngineUnitTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self.temp_dir.name) / "test_store.db"
        self.store = PersistenceStore(db_path=self.db_path)
        self.mock_exp = MagicMock()
        self.callback_events = []

        def callback(cfg, rationale):
            self.callback_events.append((cfg, rationale))

        self.engine = SelfImprovementEngine(
            persistence_store=self.store,
            experience_engine=self.mock_exp,
            on_adaptation_callback=callback,
        )

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def test_bounded_parameters_enforce_safety_invariants(self):
        # 1. Attempt out-of-bounds adaptation below minimums
        dangerously_low = AdaptiveConfig(
            proactive_intervention_threshold=0.20,
            observation_interval_seconds=0.5,
            thermal_warning_threshold_c=40.0,
            consecutive_dismissal_limit=1,
        )
        res = self.engine.apply_adaptation(dangerously_low, rationale="Test low clamping")
        cfg = self.engine.current_config
        self.assertEqual(cfg.proactive_intervention_threshold, MIN_INTERVENTION_THRESHOLD)
        self.assertEqual(cfg.observation_interval_seconds, MIN_OBSERVATION_INTERVAL)
        self.assertEqual(cfg.thermal_warning_threshold_c, MIN_THERMAL_WARNING)
        self.assertEqual(cfg.consecutive_dismissal_limit, 2)

        # 2. Attempt out-of-bounds adaptation above maximums
        dangerously_high = AdaptiveConfig(
            proactive_intervention_threshold=1.50,
            observation_interval_seconds=120.0,
            thermal_warning_threshold_c=110.0,
            consecutive_dismissal_limit=10,
        )
        res2 = self.engine.apply_adaptation(dangerously_high, rationale="Test high clamping")
        cfg2 = self.engine.current_config
        self.assertEqual(cfg2.proactive_intervention_threshold, MAX_INTERVENTION_THRESHOLD)
        self.assertEqual(cfg2.observation_interval_seconds, MAX_OBSERVATION_INTERVAL)
        self.assertEqual(cfg2.thermal_warning_threshold_c, MAX_THERMAL_WARNING)
        self.assertEqual(cfg2.consecutive_dismissal_limit, 5)

    def test_self_assessment_metrics_calculation(self):
        # Record 4 successful and 1 failed tool run
        for _ in range(4):
            self.engine.record_tool_run("search", success=True, duration_ms=50.0)
        self.engine.record_tool_run("probe", success=False, duration_ms=100.0)

        # Record 3 accepted and 1 dismissed proactive warnings
        self.engine.record_proactive_outcome("evt_1", accepted=True)
        self.engine.record_proactive_outcome("evt_2", accepted=True)
        self.engine.record_proactive_outcome("evt_3", accepted=True)
        self.engine.record_proactive_outcome("evt_4", accepted=False)

        # Record decision latencies
        self.engine.record_decision_latency(20.0)
        self.engine.record_decision_latency(40.0)

        metrics = self.engine.assess_performance()
        self.assertEqual(metrics.total_tool_runs, 5)
        self.assertEqual(metrics.successful_tool_runs, 4)
        self.assertAlmostEqual(metrics.tool_success_rate, 0.8)

        self.assertEqual(metrics.total_proactive_warnings, 4)
        self.assertEqual(metrics.accepted_proactive_warnings, 3)
        self.assertEqual(metrics.dismissed_proactive_warnings, 1)
        self.assertAlmostEqual(metrics.warning_acceptance_rate, 0.75)
        self.assertAlmostEqual(metrics.warning_dismissal_rate, 0.25)
        self.assertEqual(metrics.consecutive_dismissals, 1)

        self.assertEqual(metrics.total_decisions, 2)
        self.assertAlmostEqual(metrics.average_decision_latency_ms, 30.0)

    def test_guarded_parameter_adaptation_on_elevated_dismissal(self):
        # Simulate 1 accepted and 3 dismissed warnings (dismissal rate = 75%)
        self.engine.record_proactive_outcome("evt_1", accepted=True)
        self.engine.record_proactive_outcome("evt_2", accepted=False)
        self.engine.record_proactive_outcome("evt_3", accepted=True)
        self.engine.record_proactive_outcome("evt_4", accepted=False)

        initial_thresh = self.engine.current_config.proactive_intervention_threshold
        eval_res = self.engine.evaluate_adaptation()

        self.assertEqual(eval_res["action"], "adapted")
        self.assertGreater(
            self.engine.current_config.proactive_intervention_threshold,
            initial_thresh,
        )
        self.assertIn("user_notification", eval_res)
        self.assertEqual(len(self.callback_events), 1)

    def test_automatic_rollback_on_three_consecutive_dismissals(self):
        # 1. Apply a candidate adaptation
        new_cfg = AdaptiveConfig(proactive_intervention_threshold=0.85)
        self.engine.apply_adaptation(new_cfg, rationale="User requested higher sensitivity")
        self.assertEqual(self.engine.current_version, 2)

        # 2. User dismisses 3 consecutive warnings
        self.engine.record_proactive_outcome("evt_1", accepted=False)
        self.engine.record_proactive_outcome("evt_2", accepted=False)
        self.engine.record_proactive_outcome("evt_3", accepted=False)

        eval_res = self.engine.evaluate_adaptation()
        self.assertEqual(eval_res["action"], "automatic_rollback")
        self.assertIn("user dismissal rate increased", eval_res["user_notification"])
        self.assertEqual(self.engine.current_version, 3)  # Incremented on rollback
        self.assertEqual(
            self.engine.current_config.proactive_intervention_threshold,
            0.70,  # Reverted to previous default
        )
        self.mock_exp.record_experience.assert_called_once()

    def test_automatic_rollback_on_tool_success_drop_greater_than_10_percent(self):
        # 1. Start with 10 successful tool runs (success rate = 1.0)
        for _ in range(10):
            self.engine.record_tool_run("iot", success=True, duration_ms=25.0)

        # Apply an adaptation
        new_cfg = AdaptiveConfig(observation_interval_seconds=15.0)
        self.engine.apply_adaptation(new_cfg, rationale="Tuning observation interval")

        # 2. Induce 3 consecutive tool failures (success rate drops to 10/13 = 76.9% < 90%)
        for _ in range(3):
            self.engine.record_tool_run("iot", success=False, duration_ms=30.0)

        eval_res = self.engine.evaluate_adaptation()
        self.assertEqual(eval_res["action"], "automatic_rollback")
        self.assertIn("tool execution stability degraded", eval_res["user_notification"])
        self.assertEqual(self.engine.current_config.observation_interval_seconds, 10.0)


class AgentSelfImprovementIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tokens = access_control.enter_request_context("MASTER")

    async def asyncTearDown(self):
        access_control.leave_request_context(self.tokens)

    async def test_agent_dispatch_records_tool_metrics(self):
        from app.agent import FridayAgent
        from app.web_bridge import WebPlayerBridge

        bridge = WebPlayerBridge()
        agent = FridayAgent(bridge)

        # Dispatch an existing tool (weather_report)
        agent._dispatch("weather_report", {"city": "Colombo"})
        metrics = agent.self_improvement.assess_performance()
        self.assertGreaterEqual(metrics.total_tool_runs, 1)

    async def test_agent_feedback_triggers_adaptation_evaluation(self):
        from app.agent import FridayAgent
        from app.web_bridge import WebPlayerBridge

        bridge = WebPlayerBridge()
        agent = FridayAgent(bridge)

        # Record user dismissal
        res = agent.record_proactive_feedback("evt_test", accepted=False, feedback="Not right now")
        self.assertEqual(res["status"], "recorded")
        self.assertFalse(res["accepted"])
        self.assertIn("evaluation", res)


class SelfImprovementApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_metrics_config_and_rollback_endpoints(self):
        from httpx import ASGITransport, AsyncClient
        from app.main import app, _API_TOKEN

        headers = {"Authorization": f"Bearer {_API_TOKEN}"}
        signer = access_control.load_speaker_signing_secret()
        speaker_token = access_control.issue_speaker_token("test-master-id", "MASTER", signer)
        master_headers = {
            "Authorization": f"Bearer {_API_TOKEN}",
            "X-Friday-Speaker-Token": speaker_token,
        }

        mock_agent = MagicMock()
        mock_engine = MagicMock()
        mock_engine.current_version = 2
        mock_engine.current_config = AdaptiveConfig()
        mock_engine.config_history = []
        mock_engine.assess_performance.return_value = PerformanceMetrics(total_tool_runs=10)
        mock_engine.evaluate_adaptation.return_value = {"action": "none", "reason": "Nominal"}
        mock_engine.rollback_configuration.return_value = {"action": "rolled_back", "version": 3}

        mock_agent.self_improvement = mock_engine
        mock_agent.record_proactive_feedback.return_value = {"status": "recorded", "accepted": True}
        mock_agent._verified_speaker.return_value = {"profile_id": "test-master-id", "role": "MASTER"}

        app.state.agent = mock_agent
        app.state.self_improvement = mock_engine

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. GET metrics
            resp_m = await client.get("/api/self-improvement/metrics", headers=headers)
            self.assertEqual(resp_m.status_code, 200)
            self.assertEqual(resp_m.json()["total_tool_runs"], 10)

            # 2. GET config
            resp_c = await client.get("/api/self-improvement/config", headers=headers)
            self.assertEqual(resp_c.status_code, 200)
            self.assertEqual(resp_c.json()["version"], 2)

            # 3. POST evaluate
            resp_e = await client.post("/api/self-improvement/evaluate", headers=headers)
            self.assertEqual(resp_e.status_code, 200)
            self.assertEqual(resp_e.json()["action"], "none")

            # 4. POST feedback
            resp_f = await client.post(
                "/api/self-improvement/feedback",
                json={"event_id": "evt_101", "accepted": True, "feedback": "Good catch"},
                headers=headers,
            )
            self.assertEqual(resp_f.status_code, 200)
            self.assertTrue(resp_f.json()["accepted"])

            # 5. POST rollback (with Master auth)
            with patch.object(access_control, "require_master_passphrase", return_value=None), \
                 patch.object(access_control, "_speaker_secret_cache", signer):
                resp_r = await client.post(
                    "/api/self-improvement/rollback",
                    json={"reason": "User requested default profile", "master_passphrase": "pass"},
                    headers=master_headers,
                )
                self.assertEqual(resp_r.status_code, 200)
                self.assertEqual(resp_r.json()["action"], "rolled_back")


if __name__ == "__main__":
    unittest.main()

