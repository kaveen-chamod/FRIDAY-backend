"""Tests for Proactive Scheduler & Contextual Reminder System (Phase 7)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import AsyncMock, Mock, patch

import io
import json
import os
import urllib.error
from typing import Any

import httpx

from app.scheduler import (
    SchedulerService,
    TaskStore,
    compute_next_trigger,
    parse_time_expression,
    schedule_reminder_task,
)
from app.agent import FridayAgent
from app import access_control
from app.main import app


class TimeExpressionParsingTests(unittest.TestCase):
    def test_parse_iso_string(self):
        iso_str = "2026-11-05T16:00:00+00:00"
        dt = parse_time_expression(iso_str)
        self.assertEqual(dt.isoformat(), iso_str)

    def test_parse_relative_english(self):
        fixed_now = datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)
        dt = parse_time_expression("in 10 minutes", now=fixed_now)
        self.assertEqual(dt, fixed_now + timedelta(minutes=10))

        dt_hr = parse_time_expression("after 2 hours", now=fixed_now)
        self.assertEqual(dt_hr, fixed_now + timedelta(hours=2))

        dt_sec = parse_time_expression("30 seconds", now=fixed_now)
        self.assertEqual(dt_sec, fixed_now + timedelta(seconds=30))

    def test_parse_relative_sinhala(self):
        fixed_now = datetime(2026, 11, 5, 12, 0, 0, tzinfo=timezone.utc)
        dt = parse_time_expression("තව විනාඩි 10කින්", now=fixed_now)
        self.assertEqual(dt, fixed_now + timedelta(minutes=10))

        dt_hr = parse_time_expression("පැය 1කින්", now=fixed_now)
        self.assertEqual(dt_hr, fixed_now + timedelta(hours=1))

    def test_parse_absolute_english(self):
        fixed_now = datetime(2026, 11, 5, 10, 0, 0, tzinfo=timezone.utc)
        dt = parse_time_expression("4 PM", now=fixed_now)
        self.assertEqual(dt.hour, 16)
        self.assertEqual(dt.minute, 0)
        self.assertEqual(dt.day, 5)

        fixed_late = datetime(2026, 11, 5, 18, 0, 0, tzinfo=timezone.utc)
        dt_tomorrow = parse_time_expression("4 PM", now=fixed_late)
        self.assertEqual(dt_tomorrow.day, 6)

    def test_parse_absolute_sinhala(self):
        fixed_now = datetime(2026, 11, 5, 10, 0, 0, tzinfo=timezone.utc)
        dt = parse_time_expression("හවස 4ට", now=fixed_now)
        self.assertEqual(dt.hour, 16)
        self.assertEqual(dt.minute, 0)

        dt_morning = parse_time_expression("උදේ 8ට", now=fixed_now)
        self.assertEqual(dt_morning.hour, 8)
        self.assertEqual(dt_morning.day, 6)

    def test_parse_invalid_raises_value_error(self):
        with self.assertRaises(ValueError):
            parse_time_expression("someday later maybe")


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = TaskStore(db_path=":memory:")

    def test_add_and_get_due_tasks(self):
        now_dt = datetime.now(timezone.utc)
        past_iso = (now_dt - timedelta(minutes=5)).isoformat()
        future_iso = (now_dt + timedelta(minutes=20)).isoformat()

        t1 = self.store.add_task("Past reminder", past_iso)
        t2 = self.store.add_task("Future task", future_iso)

        due = self.store.get_due_tasks(now_dt.isoformat())
        due_ids = [d["task_id"] for d in due]

        self.assertIn(t1["task_id"], due_ids)
        self.assertNotIn(t2["task_id"], due_ids)

    def test_mark_completed_removes_from_due(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        t = self.store.add_task("Test item", now_iso)

        due_before = self.store.get_due_tasks(now_iso)
        self.assertEqual(len(due_before), 1)

        self.store.mark_completed(t["task_id"])
        due_after = self.store.get_due_tasks(now_iso)
        self.assertEqual(len(due_after), 0)

    def test_reschedule_recurring_task(self):
        now_dt = datetime.now(timezone.utc)
        t = self.store.add_task("Daily backup", now_dt.isoformat(), repeat_interval="daily")

        next_iso = compute_next_trigger(t["trigger_time"], "daily")
        self.store.reschedule_task(t["task_id"], next_iso)

        tasks = self.store.list_tasks(include_completed=True)
        rescheduled = next(row for row in tasks if row["task_id"] == t["task_id"])
        self.assertEqual(rescheduled["trigger_time"], next_iso)
        self.assertFalse(rescheduled["is_completed"])

    def test_delete_task(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        t = self.store.add_task("To delete", now_iso)
        self.assertTrue(self.store.delete_task(t["task_id"]))
        self.assertEqual(len(self.store.list_tasks()), 0)


class SchedulerServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_loop_dispatches_proactive_voice_reminder(self):
        store = TaskStore(db_path=":memory:")
        now_iso = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        store.add_task("Take health vitamins", now_iso)

        mock_agent = Mock()
        mock_agent._synthesize_sync = Mock(return_value=(b"pcm_audio_data", "audio/pcm;rate=24000"))
        mock_agent.send_telegram_alert = AsyncMock()

        mock_ws = AsyncMock()

        service = SchedulerService(agent=mock_agent, bridge=Mock(), poll_interval=0.1, task_store=store)
        service.register_socket(mock_ws)

        dispatched = await service.check_due_tasks()
        self.assertEqual(len(dispatched), 1)

        sent_calls = [call.args[0] for call in mock_ws.send_json.call_args_list if call.args]
        reminder_event = next((ev for ev in sent_calls if ev.get("type") == "proactive_reminder"), None)
        self.assertIsNotNone(reminder_event)
        self.assertIn("Take health vitamins", reminder_event["text"])
        self.assertIn("Sir, a reminder:", reminder_event["text"])

        mock_ws.send_bytes.assert_awaited_once_with(b"pcm_audio_data")
        self.assertEqual(len(store.get_due_tasks()), 0)

    async def test_scheduler_dispatches_telegram_when_offline(self):
        store = TaskStore(db_path=":memory:")
        now_iso = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        store.add_task("Check security perimeter", now_iso)

        mock_agent = Mock()
        mock_agent._synthesize_sync = Mock(return_value=(b"audio", "audio/pcm;rate=24000"))
        mock_agent.send_telegram_alert = AsyncMock()

        service = SchedulerService(agent=mock_agent, bridge=Mock(), poll_interval=0.1, task_store=store)
        dispatched = await service.check_due_tasks()
        self.assertEqual(len(dispatched), 1)

        mock_agent.send_telegram_alert.assert_awaited_once()
        sent_msg = mock_agent.send_telegram_alert.call_args[0][0]
        self.assertIn("Sir, a reminder: Check security perimeter", sent_msg)


class AgentReminderToolTests(unittest.TestCase):
    def setUp(self):
        from app.scheduler import bind_default_scheduler
        self._store = TaskStore(db_path=":memory:")
        self._scheduler = SchedulerService(poll_interval=60.0, task_store=self._store)
        bind_default_scheduler(self._scheduler)
        self.agent = object.__new__(FridayAgent)
        self.agent.bridge = Mock()
        self.agent.vocal_behavior = Mock()

    def tearDown(self):
        from app.scheduler import bind_default_scheduler
        bind_default_scheduler(None)

    def test_agent_dispatches_schedule_reminder_tool(self):
        res = self.agent._dispatch_core_tool(
            "schedule_reminder",
            {
                "task_description": "Join evening match",
                "time_expression": "in 15 minutes",
            },
        )
        self.assertIn("reminder successfully scheduled", res)
        self.assertIn("Join evening match", res)
        self.assertIn("Task ID:", res)

    def test_agent_dispatches_sinhala_reminder(self):
        res = self.agent._dispatch_core_tool(
            "schedule_reminder",
            {
                "task_description": "ගේම් යන්න",
                "time_expression": "හවස 4ට",
            },
        )
        self.assertIn("මතක් කිරීම සාර්ථකව සටහන් කරගත්තා", res)
        self.assertIn("ගේම් යන්න", res)

    def test_guest_role_permission_allows_reminder(self):
        self.assertTrue(access_control.role_for_tool("schedule_reminder"))


class SchedulerApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.scheduler import bind_default_scheduler
        self.store = TaskStore(db_path=":memory:")
        self.scheduler = SchedulerService(poll_interval=0.1, task_store=self.store)
        bind_default_scheduler(self.scheduler)
        app.state.scheduler = self.scheduler
        self.token = "test-token-" + "x" * 40
        self.token_patch = patch("app.main._API_TOKEN", self.token)
        self.token_patch.start()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {self.token}"},
        )

    async def asyncTearDown(self):
        from app.scheduler import bind_default_scheduler
        bind_default_scheduler(None)
        self.token_patch.stop()
        await self.client.aclose()

    async def test_scheduler_api_crud_flow(self):
        # 1. Create a task via API
        resp = await self.client.post(
            "/api/scheduler/tasks",
            json={
                "task_description": "Water greenhouse plants",
                "time_expression": "in 30 minutes",
                "repeat_interval": "daily",
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["task_description"], "Water greenhouse plants")
        task_id = data["task_id"]

        # 2. List tasks
        list_resp = await self.client.get("/api/scheduler/tasks")
        self.assertEqual(list_resp.status_code, 200)
        tasks = list_resp.json()
        self.assertTrue(any(t["task_id"] == task_id for t in tasks))

        # 3. Delete task
        del_resp = await self.client.delete(f"/api/scheduler/tasks/{task_id}")
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()["status"], "deleted")

    async def test_scheduler_calls_and_automated_tasks_api_endpoints(self):
        # 1. List scheduled calls & automated tasks (initially empty or existing)
        calls_resp = await self.client.get("/api/scheduler/scheduled-calls")
        self.assertEqual(calls_resp.status_code, 200)
        self.assertIsInstance(calls_resp.json(), list)

        auto_resp = await self.client.get("/api/scheduler/automated-tasks")
        self.assertEqual(auto_resp.status_code, 200)
        self.assertIsInstance(auto_resp.json(), list)

        # 2. Missing IDs return 404 on cancel
        del_call = await self.client.delete("/api/scheduler/scheduled-calls/nonexistent-id")
        self.assertEqual(del_call.status_code, 404)

        del_auto = await self.client.delete("/api/scheduler/automated-tasks/nonexistent-id")
        self.assertEqual(del_auto.status_code, 404)


class TaskStoreSupabaseDiagnosticsAndReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.mock_env = {
            "SUPABASE_URL": "https://test-project.supabase.co",
            "SUPABASE_SECRET_KEY": "sb_secret_test_suite_key_12345",
        }

    def _make_http_error(self, code: int, body_dict: dict[str, Any]) -> urllib.error.HTTPError:
        body_bytes = json.dumps(body_dict).encode("utf-8")
        return urllib.error.HTTPError(
            url="https://test-project.supabase.co/rest/v1/tasks_db",
            code=code,
            msg=f"HTTP {code}",
            hdrs={},
            fp=io.BytesIO(body_bytes),
        )

    def test_startup_hydration_is_paged_and_runtime_due_checks_are_local(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            store.supabase_url = "https://test-project.supabase.co"
            store.supabase_key = "sb_secret_test_suite_key_12345"
            with patch.object(TaskStore, "has_supabase", True):
                test_now_iso = "2026-11-07T12:00:00+00:00"
                expected_response = [
                    {
                        "task_id": "task_due_01",
                        "trigger_time": "2026-11-07T11:55:00+00:00",
                        "task_description": "Clean hydroponic filters",
                        "is_completed": False,
                        "repeat_interval": None,
                        "created_at": "2026-11-07T11:00:00+00:00",
                    }
                ]
                with patch("urllib.request.urlopen") as mock_urlopen:
                    mock_resp = Mock()
                    mock_resp.status = 200
                    mock_resp.read.return_value = json.dumps(expected_response).encode("utf-8")
                    mock_resp.__enter__ = Mock(return_value=mock_resp)
                    mock_resp.__exit__ = Mock(return_value=False)
                    mock_urlopen.return_value = mock_resp

                    synced = store.sync_tasks_from_supabase(page_size=10, max_pages=1)

                    self.assertEqual(synced, 1)
                    tasks = store.get_due_tasks(test_now_iso)
                    self.assertEqual(len(tasks), 1)
                    self.assertEqual(tasks[0]["task_id"], "task_due_01")
                    self.assertIsNone(store.last_error)

                    # The bounded startup request replaces per-poll remote reads.
                    call_req = mock_urlopen.call_args[0][0]
                    self.assertIn("order=trigger_time.asc", call_req.full_url)
                    self.assertEqual(call_req.get_header("Range"), "0-9")
                    self.assertEqual(mock_urlopen.call_count, 1)

    def test_due_task_polling_uses_sqlite_without_supabase_requests(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            due_time = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            conn = store._get_connection()
            with conn:
                conn.execute(
                    """
                    INSERT INTO tasks_db
                        (task_id, trigger_time, task_description, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    ("local_due", due_time, "local task", due_time),
                )
            with patch.object(TaskStore, "has_supabase", True), \
                 patch("urllib.request.urlopen") as mock_urlopen:
                tasks = store.get_due_tasks()
                self.assertEqual([task["task_id"] for task in tasks], ["local_due"])
                mock_urlopen.assert_not_called()

    def test_http_400_with_pgrst100_error_parsed_and_logged(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            store.supabase_url = "https://test-project.supabase.co"
            store.supabase_key = "sb_secret_test_suite_key_12345"
            with patch.object(TaskStore, "has_supabase", True):
                http_err = self._make_http_error(400, {
                    "code": "PGRST100",
                    "message": "failed to parse filter (invalid syntax)",
                    "details": "unexpected symbol in filter query",
                    "hint": "Check filter syntax",
                })
                with patch("urllib.request.urlopen", side_effect=http_err):
                    with self.assertLogs("friday.scheduler", level="WARNING") as cm:
                        synced = store.sync_tasks_from_supabase()
                        self.assertEqual(synced, 0)

                    self.assertIsNotNone(store.last_error)
                    self.assertEqual(store.last_error_details["code"], "PGRST100")
                    self.assertEqual(store.last_error_details["status"], 400)
                    self.assertIn("failed to parse filter", store.last_error_details["message"])

                    log_text = "\n".join(cm.output)
                    self.assertIn("PGRST100", log_text)
                    self.assertIn("HTTP 400", log_text)
                    self.assertIn("failed to parse filter", log_text)
                    self.assertIn("continuing with SQLite", log_text)

    def test_http_400_with_postgres_undefined_column_error(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            store.supabase_url = "https://test-project.supabase.co"
            store.supabase_key = "sb_secret_test_suite_key_12345"
            with patch.object(TaskStore, "has_supabase", True):
                http_err = self._make_http_error(400, {
                    "code": "42703",
                    "message": 'column tasks_db.missing_col does not exist',
                    "details": None,
                    "hint": "Perhaps you meant to reference column tasks_db.task_id",
                })
                with patch("urllib.request.urlopen", side_effect=http_err):
                    store.sync_tasks_from_supabase()

                self.assertEqual(store.last_error_details["code"], "42703")
                self.assertIn("tasks_db.missing_col does not exist", store.last_error_details["message"])
                self.assertIn("Perhaps you meant", store.last_error_details["hint"])

    def test_http_401_and_403_never_retried(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            store.supabase_url = "https://test-project.supabase.co"
            store.supabase_key = "sb_secret_test_suite_key_12345"
            with patch.object(TaskStore, "has_supabase", True):
                http_err_401 = self._make_http_error(401, {
                    "code": "PGRST301",
                    "message": "JWT expired or secret key invalid",
                })
                with patch("urllib.request.urlopen", side_effect=http_err_401) as mock_urlopen:
                    store.sync_tasks_from_supabase()
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertEqual(store.last_error_details["status"], 401)

    def test_network_timeout_bounded_retry_and_fallback(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            store.supabase_url = "https://test-project.supabase.co"
            store.supabase_key = "sb_secret_test_suite_key_12345"
            with patch.object(TaskStore, "has_supabase", True):
                with patch("urllib.request.urlopen", side_effect=TimeoutError("Connection timed out")) as mock_urlopen:
                    store.sync_tasks_from_supabase()
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertIsInstance(store.last_error, TimeoutError)

    def test_http_500_transient_error_bounded_retry_and_fallback(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            store.supabase_url = "https://test-project.supabase.co"
            store.supabase_key = "sb_secret_test_suite_key_12345"
            with patch.object(TaskStore, "has_supabase", True):
                http_err_500 = self._make_http_error(500, {
                    "code": "XX000",
                    "message": "Internal server error",
                })
                with patch("urllib.request.urlopen", side_effect=http_err_500) as mock_urlopen:
                    store.sync_tasks_from_supabase()
                    self.assertEqual(mock_urlopen.call_count, 1)
                    self.assertEqual(store.last_error_details["status"], 500)

    def test_sqlite_fallback_and_no_duplicate_task_execution(self):
        with patch.dict(os.environ, self.mock_env, clear=True):
            store = TaskStore(db_path=":memory:")
            now_iso = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            t = store.add_task("Offline task", now_iso)

            with patch.object(TaskStore, "has_supabase", True):
                http_err = self._make_http_error(503, {"message": "Service unavailable"})
                with patch("urllib.request.urlopen", side_effect=http_err):
                    with patch("time.sleep"):
                        due = store.get_due_tasks(datetime.now(timezone.utc).isoformat())
                        self.assertEqual(len(due), 1)
                        self.assertEqual(due[0]["task_id"], t["task_id"])

                        with patch.object(store, "_queue_remote_write"):
                            store.mark_completed(t["task_id"])

                        due_again = store.get_due_tasks(datetime.now(timezone.utc).isoformat())
                        self.assertEqual(len(due_again), 0)

    def test_secret_redaction_in_diagnostics(self):
        import logging
        from memory.persistence import (
            format_supabase_error_log,
            log_supabase_fallback_warning,
        )
        secret = "sb_secret_super_secret_value_xyz"
        http_err = urllib.error.HTTPError(
            url=f"https://test.supabase.co/rest/v1/tasks_db?apikey={secret}",
            code=400,
            msg="Bad Request",
            hdrs={"Authorization": f"Bearer {secret}", "apikey": secret},
            fp=io.BytesIO(b'{"code":"22007","message":"invalid date format"}'),
        )
        log_msg = format_supabase_error_log("test_op", "tasks_db", http_err)
        self.assertNotIn(secret, log_msg)
        self.assertNotIn("Bearer", log_msg)
        self.assertIn("22007", log_msg)
        self.assertIn("invalid date format", log_msg)

        network_err = RuntimeError(
            f"GET https://test.supabase.co/rest/v1/tools?apikey={secret} "
            f"Authorization: Bearer {secret}"
        )
        network_log = format_supabase_error_log("load_tools", "tools", network_err)
        self.assertNotIn(secret, network_log)
        with self.assertLogs("friday.test.persistence", level="WARNING") as captured:
            log_supabase_fallback_warning(
                logging.getLogger("friday.test.persistence"),
                "load_tools",
                "tools",
                network_err,
            )
        self.assertNotIn(secret, "\n".join(captured.output))


if __name__ == "__main__":
    unittest.main()
