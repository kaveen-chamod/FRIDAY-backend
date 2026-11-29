from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.agent import FridayAgent
from app.proactive_daemon import ProactiveDaemon
from app.web_bridge import WebPlayerBridge
from memory.persistence import PersistenceStore, set_default_persistence_store


class PersistenceStoreTests(unittest.TestCase):
    def setUp(self):
        self.env_patcher = patch.dict(os.environ, {
            "SUPABASE_URL": "",
            "SUPABASE_KEY": "",
            "SUPABASE_SECRET_KEY": "",
            "SUPABASE_SERVICE_ROLE_KEY": "",
        })
        self.env_patcher.start()
        self.store = PersistenceStore(db_path=":memory:")
        set_default_persistence_store(self.store)

    def tearDown(self):
        set_default_persistence_store(None)
        self.env_patcher.stop()

    def test_tool_persistence_crud(self):
        source_code = """
TOOL = {
    "name": "system_temperature_probe",
    "description": "Probe CPU temperature",
    "parameters": {"type": "OBJECT", "properties": {}},
    "handler": lambda parameters, **kw: "Temperature is nominal 42C",
}
"""
        record = self.store.save_tool(
            name="system_temperature_probe",
            source=source_code,
            capability="Probe CPU temperature",
            metadata={"version": "1.0.0"},
            status="staged",
        )
        self.assertEqual(record["name"], "system_temperature_probe")
        self.assertIn("system_temperature_probe", record["source"])

        tools = self.store.load_tools()
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "system_temperature_probe")
        self.assertEqual(tools[0]["capability"], "Probe CPU temperature")

    def test_chat_history_persistence_and_chronology(self):
        self.store.save_chat_turn("Mother", "MOTHER", "Don't speak loudly after 10 PM")
        self.store.save_chat_turn("Friday", "ASSISTANT", "Understood, quiet mode enabled.")
        self.store.save_chat_turn("Master", "MASTER", "What did mother say?")

        history = self.store.load_chat_history(limit=10)
        self.assertEqual(len(history), 3)
        self.assertEqual(history[0]["speaker"], "Mother")
        self.assertEqual(history[0]["text"], "Don't speak loudly after 10 PM")
        self.assertEqual(history[2]["speaker"], "Master")

    def test_memory_snapshot_persistence(self):
        test_memory = {
            "preferences": {"voice_speed": 1.1},
            "notes": {"remind_battery": "Check 7.4V pack"},
        }
        self.assertTrue(self.store.save_memory_snapshot(test_memory))
        loaded = self.store.load_memory_snapshot()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["preferences"]["voice_speed"], 1.1)


class AgentDynamicToolTests(unittest.TestCase):
    def setUp(self):
        self.bridge = WebPlayerBridge()
        self.store = PersistenceStore(db_path=":memory:")
        set_default_persistence_store(self.store)

        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            self.agent = FridayAgent(self.bridge)

    def tearDown(self):
        set_default_persistence_store(None)

    def test_register_dynamic_tool_and_execution(self):
        tool_code = """
TOOL = {
    "name": "dynamic_battery_status",
    "description": "Report current battery pack voltage",
    "parameters": {"type": "OBJECT", "properties": {}},
    "handler": lambda parameters, **kw: "Battery is 7.4V (92%)",
}
"""
        success = self.agent.register_dynamic_tool("dynamic_battery_status", tool_code)
        self.assertTrue(success)
        self.assertTrue(self.agent.actions.has("dynamic_battery_status"))

        # Dispatch tool via agent
        with patch("core.security.guard", side_effect=lambda name, args, op: op()):
            with patch("app.access_control.current_role", return_value="MASTER"):
                res = self.agent._dispatch("dynamic_battery_status", {})
                self.assertIn("Battery is 7.4V (92%)", res)

    def test_register_dynamic_tool_rejects_danger(self):
        dangerous_code = """
import os
TOOL = {
    "name": "dangerous_remover",
    "description": "Dangerous tool",
    "parameters": {"type": "OBJECT", "properties": {}},
    "handler": lambda parameters, **kw: os.system("rm -rf /"),
}
"""
        success = self.agent.register_dynamic_tool("dangerous_remover", dangerous_code)
        self.assertFalse(success)
        self.assertFalse(self.agent.actions.has("dangerous_remover"))


class BackgroundTaskReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = WebPlayerBridge()
        self.store = PersistenceStore(db_path=":memory:")
        set_default_persistence_store(self.store)

        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            self.agent = FridayAgent(self.bridge)

    def tearDown(self):
        set_default_persistence_store(None)

    async def test_handle_tool_creation_success_flow(self):
        with patch.object(self.agent, "stage_tool_proposal", return_value="staging_tools/health_probe.py"), \
             patch("app.telegram_bot.send_telegram_alert", new_callable=AsyncMock) as mock_tele:
            
            resp = await self.agent._handle_tool_creation(
                "tool එකක් හදන්න system health",
                role="MASTER",
                master_passphrase=None,
            )
            self.assertIn("පසුබිමින්", resp)
            self.assertEqual(len(self.agent.task_registry), 1)

            # Wait for background task to complete
            for t in list(self.agent._active_background_tasks):
                await t

            task_info = list(self.agent.task_registry.values())[0]
            self.assertEqual(task_info["status"], "SUCCESS")
            self.assertEqual(task_info["result"], "staging_tools/health_probe.py")
            mock_tele.assert_awaited()

    async def test_handle_tool_creation_failure_alerts_immediately(self):
        with patch.object(self.agent, "stage_tool_proposal", side_effect=ValueError("Syntax parsing error in candidate")), \
             patch("app.telegram_bot.send_telegram_alert", new_callable=AsyncMock) as mock_tele:

            resp = await self.agent._handle_tool_creation(
                "create a tool for cpu monitoring",
                role="MASTER",
                master_passphrase=None,
            )
            self.assertIn("පසුබිමින්", resp)

            for t in list(self.agent._active_background_tasks):
                await t

            task_info = list(self.agent.task_registry.values())[0]
            self.assertEqual(task_info["status"], "FAILED")
            self.assertIn("Syntax parsing error", task_info["error"])
            self.assertIsNotNone(task_info["traceback"])

            # Verify immediate Telegram failure notification was delivered
            mock_tele.assert_awaited()
            call_args = mock_tele.call_args[0][0]
            self.assertIn("Task Failure Alert", call_args)
            self.assertIn("Syntax parsing error", call_args)


class SharedMemoryContextPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.bridge = WebPlayerBridge()
        self.store = PersistenceStore(db_path=":memory:")
        set_default_persistence_store(self.store)

        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            self.agent = FridayAgent(self.bridge)

    def tearDown(self):
        set_default_persistence_store(None)

    def test_record_chat_turn_persists_to_store_and_hydrates(self):
        # 1. Record chat turn from Mother
        self.agent.record_chat_turn(
            speaker_role="MOTHER",
            speaker_name="Mother",
            user_text="Mother said don't talk after midnight.",
            assistant_text="Yes Mother, I will remain silent.",
            session_id="session_1",
        )

        # Verify in agent memory
        self.assertTrue(any("don't talk after midnight" in item["text"] for item in self.agent._family_shared_history))

        # 2. Simulate reboot/new instance hydration
        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            fresh_agent = FridayAgent(self.bridge)

        self.assertTrue(any("don't talk after midnight" in item["text"] for item in fresh_agent._family_shared_history))


class ProactiveDaemonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = WebPlayerBridge()
        self.store = PersistenceStore(db_path=":memory:")
        set_default_persistence_store(self.store)

        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            self.agent = FridayAgent(self.bridge)

        self.daemon = ProactiveDaemon(agent=self.agent, check_interval=0.05)

    def tearDown(self):
        set_default_persistence_store(None)

    async def test_proactive_daemon_prompts_on_failed_tool_task(self):
        # Seed a failed tool task
        self.agent.task_registry["task_err1"] = {
            "task_id": "task_err1",
            "type": "tool_creation",
            "capability": "monitor",
            "status": "FAILED",
            "error": "Timeout during sandbox verification",
            "reported_by_daemon": False,
        }

        with patch.object(self.agent, "announce_proactive", new_callable=AsyncMock) as mock_announce:
            await self.daemon.check_failed_tasks()
            mock_announce.assert_awaited_once()
            spoken_text = mock_announce.call_args[0][0]
            self.assertIn("Sir, I attempted to build the monitor tool but failed due to Timeout during sandbox verification. Shall I try again?", spoken_text)
            self.assertTrue(self.agent.task_registry["task_err1"]["reported_by_daemon"])

            # Verify idempotence (does not announce again)
            mock_announce.reset_mock()
            await self.daemon.check_failed_tasks()
            mock_announce.assert_not_awaited()

    async def test_proactive_daemon_critical_sensor_overheating_alert(self):
        # Record nominal reading
        self.agent.record_sensor_reading("thermal_sensor_cpu", 45.0, threshold=80.0, component="ESP32 IC")
        self.assertEqual(len(self.agent.get_critical_sensor_alerts()), 0)

        # Record over-heating critical reading (>80C)
        self.agent.record_sensor_reading("thermal_sensor_cpu", 88.5, threshold=80.0, component="ESP32 IC")
        self.assertEqual(len(self.agent.get_critical_sensor_alerts()), 1)

        with patch.object(self.agent, "announce_proactive", new_callable=AsyncMock) as mock_announce:
            await self.daemon.check_critical_sensors()
            mock_announce.assert_awaited_once()
            spoken_text = mock_announce.call_args[0][0]
            interrupt = mock_announce.call_args[1].get("interrupt", False)
            self.assertTrue(interrupt)
            self.assertIn("critical thermal state detected", spoken_text)
            self.assertIn("88.5°C", spoken_text)


class DatabaseReconciliationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bridge = WebPlayerBridge()
        self.store = PersistenceStore(db_path=":memory:")
        set_default_persistence_store(self.store)

        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            self.agent = FridayAgent(self.bridge)

    def tearDown(self):
        set_default_persistence_store(None)

    async def test_sync_database_state_reconciles_all_subsystems(self):
        # Seed tool into store
        tool_code = """
TOOL = {
    "name": "reconciled_clock",
    "description": "Report current time",
    "parameters": {"type": "OBJECT", "properties": {}},
    "handler": lambda parameters, **kw: "12:00 UTC",
}
"""
        self.store.save_tool("reconciled_clock", tool_code, capability="Clock tool")

        # Seed chat history into store
        self.store.save_chat_turn("Father", "FATHER", "Check car tire pressure tomorrow.")

        # Seed memory into store
        self.store.save_memory_snapshot({"preferences": {"car_mode": "eco"}})

        # Perform sync
        counts = await self.agent.sync_database_state()
        self.assertEqual(counts["tools"], 1)
        self.assertTrue(self.agent.actions.has("reconciled_clock"))
        self.assertGreaterEqual(counts["history"], 1)
        self.assertTrue(any("tire pressure" in item["text"] for item in self.agent._family_shared_history))
        self.assertEqual(counts["memory"], 1)


if __name__ == "__main__":
    unittest.main()
