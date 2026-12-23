from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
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
        self.store.supabase_url = "https://test-project.supabase.co"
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

    def test_missing_local_memory_does_not_read_supabase(self):
        from memory import memory_manager
        from pathlib import Path

        with tempfile.TemporaryDirectory() as temp_dir, \
             patch.object(memory_manager, "MEMORY_PATH", Path(temp_dir) / "missing.json"), \
             patch("memory.persistence.get_persistence_store") as get_store:
            memory = memory_manager.load_memory()

        self.assertIn("schema_version", memory)
        get_store.assert_not_called()

    def test_chat_write_returns_while_supabase_is_slow(self):
        started = threading.Event()
        release = threading.Event()

        def slow_request(*args, **kwargs):
            started.set()
            release.wait(1.0)
            return 201, b""

        with patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", side_effect=slow_request):
            begin = time.perf_counter()
            self.store.save_chat_turn("User", "GUEST", "hello", session_id="s1")
            elapsed = time.perf_counter() - begin
            self.assertLess(elapsed, 0.2)
            self.assertTrue(started.wait(0.5))
            release.set()
            self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))
        self.assertEqual(len(self.store.load_chat_history(session_id="s1")), 1)

    def test_chat_write_returns_and_remains_local_when_supabase_is_unavailable(self):
        failed = threading.Event()

        def unavailable(*args, **kwargs):
            failed.set()
            raise TimeoutError("simulated Supabase outage")

        with patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", side_effect=unavailable):
            self.store.save_chat_turn("User", "GUEST", "keep this locally")
            self.assertTrue(failed.wait(0.5))
            pending = self.store.get_sync_diagnostics()["pending_writes"]
            self.assertEqual(pending, 1)
            self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))
            self.assertEqual(self.store.get_sync_diagnostics()["pending_writes"], 1)
            attempts = self.store._get_connection().execute(
                "SELECT attempts, next_attempt_at FROM supabase_write_queue"
            ).fetchone()
            self.assertGreaterEqual(attempts[0], 1)
            self.assertGreater(attempts[1], time.time())
        self.assertEqual(self.store.load_chat_history(limit=1)[0]["text"], "keep this locally")

    def test_rapid_chat_records_are_batched_into_one_remote_request(self):
        started = threading.Event()
        request_payloads = []

        def capture_request(request, **kwargs):
            request_payloads.append(json.loads(request.data.decode("utf-8")))
            started.set()
            return 201, b""

        with patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", side_effect=capture_request):
            self.store.save_chat_turn("User", "GUEST", "hello", session_id="batch")
            self.store.save_chat_turn("Friday", "ASSISTANT", "hi", session_id="batch")
            self.assertTrue(started.wait(1.0))
            self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))

        self.assertEqual(len(request_payloads), 1)
        self.assertEqual(len(request_payloads[0]), 2)

    def test_memory_snapshot_cloud_write_is_deduplicated_and_keeps_latest(self):
        with patch.dict(os.environ, {"FRIDAY_MEMORY_SYNC_DEBOUNCE_SECONDS": "10"}), \
             patch.object(self.store, "can_use_table", return_value=True):
            self.store.save_memory_snapshot({"notes": {"item": "first"}})
            self.store.save_memory_snapshot({"notes": {"item": "latest"}})
            rows = self.store._get_connection().execute(
                "SELECT payload FROM supabase_write_queue WHERE table_name = 'long_term_memory'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            queued_record = json.loads(rows[0][0])
            self.assertEqual(json.loads(queued_record["data"])["notes"]["item"], "latest")
            self.assertEqual(
                self.store.load_memory_snapshot()["notes"]["item"], "latest"
            )
            with patch("memory.persistence.execute_supabase_request", return_value=(201, b"")):
                self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))

    def test_concurrent_memory_snapshots_do_not_leave_an_older_cloud_value_pending(self):
        with patch.dict(os.environ, {"FRIDAY_MEMORY_SYNC_DEBOUNCE_SECONDS": "10"}), \
             patch.object(self.store, "can_use_table", return_value=True):
            writers = [
                threading.Thread(
                    target=self.store.save_memory_snapshot,
                    args=({"version": index},),
                )
                for index in range(8)
            ]
            for writer in writers:
                writer.start()
            for writer in writers:
                writer.join()

            local = self.store.load_memory_snapshot()
            queued = self.store._get_connection().execute(
                "SELECT payload FROM supabase_write_queue WHERE dedupe_key = 'long_term_memory:default'"
            ).fetchone()
            self.assertIsNotNone(queued)
            cloud_candidate = json.loads(json.loads(queued[0])["data"])
            self.assertEqual(cloud_candidate, local)
            with patch("memory.persistence.execute_supabase_request", return_value=(201, b"")):
                self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))

    def test_inflight_memory_snapshot_update_remains_queued(self):
        first_request_started = threading.Event()
        release_first_request = threading.Event()
        latest_request_sent = threading.Event()
        requests = []

        def capture_request(request, **kwargs):
            payload = json.loads(request.data.decode("utf-8"))
            requests.append(payload)
            if len(requests) == 1:
                first_request_started.set()
                release_first_request.wait(2.0)
            else:
                latest_request_sent.set()
            return 201, b""

        with patch.dict(os.environ, {"FRIDAY_MEMORY_SYNC_DEBOUNCE_SECONDS": "0.1"}), \
             patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", side_effect=capture_request):
            self.store.save_memory_snapshot({"version": "in-flight"})
            self.assertTrue(first_request_started.wait(1.0))
            self.store.save_memory_snapshot({"version": "latest"})
            release_first_request.set()
            self.assertTrue(latest_request_sent.wait(1.0))
            self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))

        self.assertEqual(len(requests), 2)
        self.assertEqual(json.loads(requests[0][0]["data"]), {"version": "in-flight"})
        self.assertEqual(json.loads(requests[1][0]["data"]), {"version": "latest"})

    def test_pending_outbox_write_resumes_after_store_restart(self):
        class RestartableStore(PersistenceStore):
            @property
            def has_supabase(self):
                return bool(
                    self.supabase_url and self.supabase_key and self.db_path != ":memory:"
                )

        with tempfile.TemporaryDirectory() as temp_dir, patch.dict(os.environ, {
            "FRIDAY_ENV": "development",
            "ENVIRONMENT": "",
            "SUPABASE_URL": "https://test-project.supabase.co",
            "SUPABASE_KEY": "test-key",
            "SUPABASE_SECRET_KEY": "",
            "SUPABASE_SERVICE_ROLE_KEY": "",
        }):
            db_path = os.path.join(temp_dir, "persistence.db")
            first_store = RestartableStore(db_path=db_path)
            with first_store._lock:
                conn = first_store._get_connection()
                with conn:
                    conn.execute(
                        """
                        INSERT INTO supabase_write_queue
                            (table_name, endpoint, method, payload, next_attempt_at, created_at)
                        VALUES ('chat_history', 'chat_history', 'POST', ?, 0, ?)
                        """,
                        (
                            json.dumps({"id": "durable-turn", "text": "survives restart"}),
                            "2026-01-01T00:00:00+00:00",
                        ),
                    )
            first_store.close()

            request_sent = threading.Event()

            def capture_request(request, **kwargs):
                request_sent.set()
                return 201, b""

            with patch(
                "memory.persistence.execute_supabase_request",
                side_effect=capture_request,
            ):
                restarted_store = RestartableStore(db_path=db_path)
                try:
                    self.assertTrue(request_sent.wait(1.0))
                    self.assertTrue(
                        restarted_store.shutdown_supabase_writer(timeout_seconds=1.0)
                    )
                    self.assertEqual(
                        restarted_store.get_sync_diagnostics()["pending_writes"], 0
                    )
                finally:
                    restarted_store.close()

    def test_transient_outbox_failure_retries_then_completes(self):
        succeeded = threading.Event()
        requests = []

        def fail_once_then_succeed(request, **kwargs):
            requests.append(request)
            if len(requests) == 1:
                raise TimeoutError("simulated transient failure")
            succeeded.set()
            return 201, b""

        with patch.object(self.store, "can_use_table", return_value=True), \
             patch(
                 "memory.persistence.execute_supabase_request",
                 side_effect=fail_once_then_succeed,
             ):
            self.store.save_chat_turn("User", "GUEST", "retry me")
            self.assertTrue(succeeded.wait(3.0))
            self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))

        self.assertEqual(len(requests), 2)
        self.assertEqual(self.store.get_sync_diagnostics()["pending_writes"], 0)
        self.assertEqual(self.store.load_chat_history(limit=1)[0]["text"], "retry me")

    def test_unchanged_memory_does_not_repeat_snapshot_persistence(self):
        from memory import memory_manager

        payload = {"notes": {"topic": {"value": "same"}}}
        with patch.dict(memory_manager._last_saved_memory_digest, {}, clear=True), \
             patch("memory.memory_store.save_snapshot") as save_snapshot, \
             patch("memory.persistence.get_persistence_store") as get_store:
            memory_manager.save_memory(payload)
            memory_manager.save_memory(payload)
            self.assertEqual(save_snapshot.call_count, 1)
            self.assertEqual(get_store.return_value.save_memory_snapshot.call_count, 1)
            memory_manager.save_memory({"notes": {"topic": {"value": "changed"}}})
            self.assertEqual(save_snapshot.call_count, 2)

    def test_queue_limit_preserves_local_chat_and_reports_overflow(self):
        self.store._supabase_queue_limit = 1
        with patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", return_value=(201, b"")):
            self.store._enqueue_supabase_write(
                "other_table", {"id": "held"}, delay_seconds=30
            )
            self.store.save_chat_turn("User", "GUEST", "local copy")
            self.assertEqual(self.store.get_sync_diagnostics()["pending_writes"], 1)
            self.assertTrue(self.store.shutdown_supabase_writer(timeout_seconds=1.0))
        self.assertEqual(self.store.load_chat_history(limit=1)[0]["text"], "local copy")

    def test_outbox_insert_error_does_not_rollback_local_records(self):
        with patch.object(self.store, "can_use_table", return_value=True), \
             patch.object(
                 self.store,
                 "_enqueue_supabase_write",
                 side_effect=sqlite3.OperationalError("simulated outbox failure"),
             ):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.save_chat_turn("User", "GUEST", "local chat")
            self.assertEqual(self.store.load_chat_history(limit=1)[0]["text"], "local chat")

            with self.assertRaises(sqlite3.OperationalError):
                self.store.save_memory_snapshot({"version": "local memory"})
            self.assertEqual(
                self.store.load_memory_snapshot()["version"], "local memory"
            )


class AgentDynamicToolTests(unittest.TestCase):
    def setUp(self):
        self.bridge = WebPlayerBridge()
        self.store = PersistenceStore(db_path=":memory:")
        self.store.supabase_url = "https://test-project.supabase.co"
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
        self.store.supabase_url = "https://test-project.supabase.co"
        set_default_persistence_store(self.store)

        with patch("app.agent.genai.Client"), \
             patch("app.agent._api_key", return_value="test-key-12345"):
            self.agent = FridayAgent(self.bridge)

    def tearDown(self):
        set_default_persistence_store(None)

    async def test_chat_response_is_returned_before_slow_supabase_writes(self):
        started = threading.Event()
        release = threading.Event()

        def slow_request(*args, **kwargs):
            started.set()
            release.wait(1.0)
            return 201, b""

        with patch("app.agent.access_control.current_telegram_identity", return_value=None), \
             patch.object(self.agent, "_system_instruction", return_value="system"), \
             patch(
                 "app.network_resilience.call_gemini_with_retry",
                 side_effect=lambda operation, **kwargs: operation(),
             ), \
             patch.object(self.agent.client.models, "generate_content",
                          return_value=SimpleNamespace(text="Reply delivered", candidates=[])), \
             patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", side_effect=slow_request):
            begin = time.perf_counter()
            response = await asyncio.wait_for(
                self.agent.chat_text("hello", session_id="latency-test"),
                timeout=0.5,
            )
            elapsed = time.perf_counter() - begin
            self.assertEqual(response, "Reply delivered")
            self.assertLess(elapsed, 0.4)
            self.assertTrue(started.wait(0.5))
            release.set()
            self.assertTrue(
                await asyncio.to_thread(
                    self.store.shutdown_supabase_writer, timeout_seconds=1.0
                )
            )

    async def test_chat_response_is_returned_when_supabase_is_unavailable(self):
        failed = threading.Event()

        def unavailable(*args, **kwargs):
            failed.set()
            raise TimeoutError("simulated Supabase outage")

        with patch("app.agent.access_control.current_telegram_identity", return_value=None), \
             patch.object(self.agent, "_system_instruction", return_value="system"), \
             patch(
                 "app.network_resilience.call_gemini_with_retry",
                 side_effect=lambda operation, **kwargs: operation(),
             ), \
             patch.object(self.agent.client.models, "generate_content",
                          return_value=SimpleNamespace(text="Still responding", candidates=[])), \
             patch.object(self.store, "can_use_table", return_value=True), \
             patch("memory.persistence.execute_supabase_request", side_effect=unavailable):
            response = await asyncio.wait_for(
                self.agent.chat_text("hello", session_id="offline-test"),
                timeout=0.5,
            )
            self.assertEqual(response, "Still responding")
            self.assertTrue(failed.wait(0.5))
            await asyncio.to_thread(
                self.store.shutdown_supabase_writer, timeout_seconds=1.0
            )
        self.assertEqual(
            self.store.load_chat_history(session_id="offline-test")[-1]["text"],
            "Still responding",
        )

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
        # Startup may restore deployed tools only. Keep a staged control in the same store.
        self.store.save_tool("reconciled_clock", tool_code, capability="Clock tool", status="deployed")
        self.store.save_tool("pending_clock", tool_code.replace("reconciled_clock", "pending_clock"),
                             capability="Clock tool", status="staged")

        # Seed chat history into store
        self.store.save_chat_turn("Father", "FATHER", "Check car tire pressure tomorrow.")

        # Seed memory into store
        self.store.save_memory_snapshot({"preferences": {"car_mode": "eco"}})

        # Perform sync
        counts = await self.agent.sync_database_state()
        self.assertEqual(counts["tools"], 1)
        self.assertTrue(self.agent.actions.has("reconciled_clock"))
        self.assertFalse(self.agent.actions.has("pending_clock"))
        self.assertGreaterEqual(counts["history"], 1)
        self.assertTrue(any("tire pressure" in item["text"] for item in self.agent._family_shared_history))
        self.assertEqual(counts["memory"], 1)


if __name__ == "__main__":
    unittest.main()
