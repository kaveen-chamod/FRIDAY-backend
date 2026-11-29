"""Comprehensive verification suite for F.R.I.D.A.Y. critical chat persistence,
reminder reliability, temporal parsing, single-execution deduplication,
voice intent disambiguation, and security turn provenance repairs.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.scheduler import (
    TaskStore,
    SchedulerService,
    get_user_timezone,
    parse_time_expression,
    schedule_reminder_task,
)
from memory.persistence import PersistenceStore
from core import security
from actions.reminder import reminder as reminder_action


class TestFridayCriticalRepairs(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # ── TEST 1: Timezone Resolution & Natural Language Parsing (Sinhala & English) ─

    def test_timezone_resolution(self):
        tz = get_user_timezone()
        self.assertIsNotNone(tz)
        now = datetime.now(tz)
        offset = now.utcoffset()
        self.assertEqual(offset, timedelta(hours=5, minutes=30))

    def test_time_parsing_sinhala_and_english(self):
        colombo_tz = timezone(timedelta(hours=5, minutes=30), name="Asia/Colombo")
        # Simulate current time at 4:23 PM (16:23) Colombo time
        simulated_now = datetime(2026, 11, 8, 16, 23, 0, tzinfo=colombo_tz)

        # 1. "7:20 ට මට කතා කරන්න" should resolve to 19:20 today (Colombo time)
        t1 = parse_time_expression("7:20 ට මට කතා කරන්න", now=simulated_now)
        local1 = t1.astimezone(colombo_tz)
        self.assertEqual(local1.year, 2026)
        self.assertEqual(local1.month, 11)
        self.assertEqual(local1.day, 8)
        self.assertEqual(local1.hour, 19)
        self.assertEqual(local1.minute, 20)

        # 2. "7.20 ට" with dot notation
        t2 = parse_time_expression("7.20 ට", now=simulated_now)
        local2 = t2.astimezone(colombo_tz)
        self.assertEqual(local2.hour, 19)
        self.assertEqual(local2.minute, 20)

        # 3. "හවස 4ට" (4 PM) - since 16:00 is earlier than 16:23, advances to tomorrow
        t3 = parse_time_expression("හවස 4ට", now=simulated_now)
        local3 = t3.astimezone(colombo_tz)
        self.assertEqual(local3.day, 9)
        self.assertEqual(local3.hour, 16)
        self.assertEqual(local3.minute, 0)

        # 4. "රෑ 9:30 ට" (9:30 PM today)
        t4 = parse_time_expression("රෑ 9:30 ට", now=simulated_now)
        local4 = t4.astimezone(colombo_tz)
        self.assertEqual(local4.day, 8)
        self.assertEqual(local4.hour, 21)
        self.assertEqual(local4.minute, 30)

        # 5. "උදේ 8ට" (8 AM tomorrow)
        t5 = parse_time_expression("උදේ 8ට", now=simulated_now)
        local5 = t5.astimezone(colombo_tz)
        self.assertEqual(local5.day, 9)
        self.assertEqual(local5.hour, 8)
        self.assertEqual(local5.minute, 0)

        # 6. Relative offsets (Sinhala)
        t6 = parse_time_expression("තව විනාඩි 10කින්", now=simulated_now)
        local6 = t6.astimezone(colombo_tz)
        self.assertEqual(local6, simulated_now + timedelta(minutes=10))

        t7 = parse_time_expression("පැය 2කින්", now=simulated_now)
        local7 = t7.astimezone(colombo_tz)
        self.assertEqual(local7, simulated_now + timedelta(hours=2))

        # 7. Relative offsets (English)
        t8 = parse_time_expression("in 15 minutes", now=simulated_now)
        local8 = t8.astimezone(colombo_tz)
        self.assertEqual(local8, simulated_now + timedelta(minutes=15))

    # ── TEST 2: TaskStore Atomic Claim & Deduplication ────────────────────────────

    def test_task_store_atomic_claim(self):
        db_file = Path(self.test_dir) / "test_tasks.db"
        store = TaskStore(db_path=db_file)

        task = store.add_task("Test Reminder", "2026-11-08T10:00:00+00:00")
        task_id = task["task_id"]

        # First claim must succeed
        claimed_first = store.claim_task(task_id, lease_seconds=300)
        self.assertTrue(claimed_first)

        # Immediate second claim by another worker/process must FAIL (atomic lease)
        claimed_second = store.claim_task(task_id, lease_seconds=300)
        self.assertFalse(claimed_second)

        # Mark completed
        completed = store.mark_completed(task_id)
        self.assertTrue(completed)

        # Claim on completed task must FAIL
        claimed_after_completed = store.claim_task(task_id, lease_seconds=300)
        self.assertFalse(claimed_after_completed)

    def test_scheduler_deduplication_single_execution(self):
        async def _run():
            db_file = Path(self.test_dir) / "test_tasks.db"
            store = TaskStore(db_path=db_file)

            # Add a task due right now
            past_due_iso = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            task = store.add_task("Single Execution Reminder", past_due_iso)
            task_id = task["task_id"]

            scheduler = SchedulerService(task_store=store)

            # First check_due_tasks cycle: dispatches the task
            dispatched1 = await scheduler.check_due_tasks()
            self.assertEqual(len(dispatched1), 1)
            self.assertEqual(dispatched1[0]["task_id"], task_id)

            # Second check_due_tasks cycle (e.g. 60 seconds later):
            # Must NOT dispatch again (both in-memory cache and atomic lease prevent it)
            dispatched2 = await scheduler.check_due_tasks()
            self.assertEqual(len(dispatched2), 0)

        asyncio.run(_run())

    # ── TEST 3: Chat History Persistence & Session Isolation ──────────────────────

    def test_chat_history_persistence_and_session_isolation(self):
        db_file = Path(self.test_dir) / "test_persistence.db"
        store = PersistenceStore(db_path=db_file)

        # 1. Save turns for Session A (Guest user)
        store.save_chat_turn(
            speaker="User",
            role="GUEST",
            text="Hello from Session A",
            session_id="session-A",
        )
        store.save_chat_turn(
            speaker="Friday",
            role="ASSISTANT",
            text="Greetings, how may I help you?",
            session_id="session-A",
        )

        # 2. Save turns for Session B (Family user)
        store.save_chat_turn(
            speaker="Master (MASTER)",
            role="MASTER",
            text="System status report",
            session_id="session-B",
        )
        store.save_chat_turn(
            speaker="Friday",
            role="ASSISTANT",
            text="All systems operating within nominal parameters, Sir.",
            session_id="session-B",
        )

        # 3. Load Session A history: must contain ONLY Session A turns
        history_a = store.load_chat_history(session_id="session-A", limit=50)
        self.assertEqual(len(history_a), 2)
        self.assertEqual(history_a[0]["text"], "Hello from Session A")
        self.assertEqual(history_a[1]["text"], "Greetings, how may I help you?")
        for turn in history_a:
            self.assertEqual(turn["session_id"], "session-A")

        # 4. Load Session B history: must contain ONLY Session B turns
        history_b = store.load_chat_history(session_id="session-B", limit=50)
        self.assertEqual(len(history_b), 2)
        self.assertEqual(history_b[0]["text"], "System status report")
        self.assertEqual(history_b[1]["text"], "All systems operating within nominal parameters, Sir.")
        for turn in history_b:
            self.assertEqual(turn["session_id"], "session-B")

    # ── TEST 4: Action Reminder Tool Seamless Delegation ──────────────────────────

    def test_action_reminder_delegation(self):
        res = reminder_action(
            {
                "action": "reminder",
                "message": "Drink water",
                "time_expression": "in 10 minutes",
            }
        )
        self.assertIn("Reminder set for", res)
        self.assertIn("Drink water", res)

    # ── TEST 5: Security Provenance & Fresh User Turn ─────────────────────────────

    def test_security_turn_provenance_clears_untrusted(self):
        # 1. Simulate reading untrusted external content
        security.mark_untrusted_seen()

        # 2. Verify state-changing tool is blocked when untrusted content is active without fresh user turn
        blocked_result = security.guard(
            "schedule_reminder",
            {"task_description": "evil task", "time_expression": "10:00"},
            run=lambda: "EXECUTED",
        )
        self.assertIn("schedule_reminder", blocked_result)
        self.assertIn("rather than from you directly", blocked_result)

        # 3. Simulate fresh user turn (as called by app/agent.py or telegram_bot.py)
        security.mark_user_turn_started(voice_verified=True)

        # 4. Now the user-instructed tool call must execute cleanly
        executed_result = security.guard(
            "schedule_reminder",
            {"task_description": "legitimate task", "time_expression": "10:00"},
            run=lambda: "EXECUTED",
        )
        self.assertEqual(executed_result, "EXECUTED")

    # ── TEST 6: Core Tools (list_reminders & cancel_reminder) ─────────────────────

    def test_list_and_cancel_reminders_tools(self):
        db_file = Path(self.test_dir) / "test_tasks.db"
        store = TaskStore(db_path=db_file)
        task = store.add_task("Meeting with team", "2026-11-08T18:00:00+00:00")
        task_id = task["task_id"]

        from app.scheduler import bind_default_scheduler
        scheduler = SchedulerService(task_store=store)
        bind_default_scheduler(scheduler)

        try:
            from app.agent import FridayAgent
            agent = FridayAgent.__new__(FridayAgent)
            agent.bridge = None

            # 1. list_reminders should include our task
            list_res = agent._dispatch_core_tool("list_reminders", {})
            self.assertIn("Active Reminders:", list_res)
            self.assertIn(task_id, list_res)
            self.assertIn("Meeting with team", list_res)

            # 2. cancel_reminder should cancel the task
            cancel_res = agent._dispatch_core_tool("cancel_reminder", {"task_id": task_id})
            self.assertIn("has been cancelled and removed", cancel_res)

            # 3. listing again should show no pending reminders
            empty_res = agent._dispatch_core_tool("list_reminders", {})
            self.assertIn("no pending reminders", empty_res)
        finally:
            bind_default_scheduler(None)

    # ── TEST 7: FastAPI Endpoint GET /api/chat/history ────────────────────────────

    def test_get_chat_history_api_endpoint(self):
        from fastapi.testclient import TestClient
        from app.main import app

        token = os.environ.get("FRIDAY_API_TOKEN", "test-token")
        os.environ["FRIDAY_API_TOKEN"] = token
        client = TestClient(app)

        res = client.get(
            "/api/chat/history?session_id=api-test-session&limit=10",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("history", data)
        self.assertEqual(data["session_id"], "api-test-session")
        self.assertIsInstance(data["history"], list)


if __name__ == "__main__":
    unittest.main()
