"""Comprehensive tests for Proactive Personal AI, Daily Planner, Briefings, Outbox Deduplication & Google Plugin Safety."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from actions.personal_planner import personal_planner
from app import access_control
from app.personal_assistant import PersonalAssistantService, resolve_plan_date
from app.telegram_alert_queue import TelegramAlertQueueWorker
from core import confirm as confirm_gate
from core.action_loader import discover_actions
from memory.persistence import PersistenceStore, get_persistence_store, set_default_persistence_store

_COLOMBO = ZoneInfo("Asia/Colombo")


@pytest.fixture(autouse=True)
def _clean_confirm():
    confirm_gate.resolve(False, source="test_reset")
    prev_show, prev_hide, prev_log = confirm_gate._show_cb, confirm_gate._hide_cb, confirm_gate._log_cb
    confirm_gate.bind(show=lambda t, d: None, hide=lambda: None, log=lambda m: None)
    yield
    confirm_gate.resolve(False, source="test_cleanup")
    confirm_gate.bind(show=prev_show, hide=prev_hide, log=prev_log)


def test_action_discovery_includes_personal_planner_and_rbac():
    actions_dir = Path(__file__).resolve().parents[1] / "actions"
    reg = discover_actions(actions_dir, reserved_names=set(), logger=lambda m: None)
    assert reg.has("personal_planner")

    t_guest = access_control.enter_request_context("GUEST")
    try:
        assert access_control.role_for_tool("personal_planner") is False
        assert "[SECURITY ERROR]" in personal_planner({"action": "morning_briefing"})
    finally:
        access_control.leave_request_context(t_guest)

    t_master = access_control.enter_request_context("MASTER")
    try:
        assert access_control.role_for_tool("personal_planner") is True
        assert access_control.role_for_tool("email_gmail") is True
        assert access_control.role_for_tool("calendar_google") is True
    finally:
        access_control.leave_request_context(t_master)

    # Verified Telegram owner arrives with role='FATHER' + tg_identity(is_owner=True, enrolled_role='MASTER')
    t_father = access_control.enter_request_context("FATHER")
    t_tg_owner = access_control.enter_telegram_identity_context({"user_id": 6347385692, "is_owner": True, "enrolled_role": "MASTER"})
    try:
        assert access_control.role_for_tool("email_gmail") is True
        assert access_control.role_for_tool("calendar_google") is True
        assert access_control.role_for_tool("personal_planner") is True
    finally:
        access_control.leave_telegram_identity_context(t_tg_owner)
        access_control.leave_request_context(t_father)

    # Non-owner FATHER without owner TG identity must NOT access owner Gmail/Calendar/Planner
    t_father_other = access_control.enter_request_context("FATHER")
    t_tg_other = access_control.enter_telegram_identity_context({"user_id": 999999, "is_owner": False, "enrolled_role": "FATHER"})
    try:
        assert access_control.role_for_tool("email_gmail") is False
        assert access_control.role_for_tool("calendar_google") is False
        assert access_control.role_for_tool("personal_planner") is False
    finally:
        access_control.leave_telegram_identity_context(t_tg_other)
        access_control.leave_request_context(t_father_other)


def test_daily_planner_slots_around_calendar_and_gates_sync_with_confirm(tmp_path):
    store = PersistenceStore(db_path=tmp_path / "pa_plan.db")
    svc = PersonalAssistantService(store=store, owner_user_id="6347385692")

    now_colombo = dt.datetime(2026, 11, 27, 21, 0, tzinfo=_COLOMBO)
    assert resolve_plan_date("හෙට", now=now_colombo) == dt.date(2026, 11, 28)

    # Seed tasks
    t1 = store.upsert_personal_task(
        "6347385692",
        title="Submit ICT Assignment",
        due_at="2026-11-28T17:00",
        priority=1,
        estimated_minutes=60,
    )
    store.upsert_personal_task(
        "6347385692",
        title="Revise Algorithms",
        due_at="2026-11-29T10:00",
        priority=2,
        estimated_minutes=45,
    )

    fake_events = [
        {"summary": "Morning Lecture", "start_local": "08:00", "start_minute": 480, "end_minute": 570}
    ]
    with patch.object(svc, "_safe_calendar_events_for_date", return_value=("ok", fake_events)):
        res = svc.plan_day("6347385692", date_expr="tomorrow", now=now_colombo)

    sched = res["schedule"]
    assert res["plan"]["status"] == "DRAFT"
    assert sched[0]["type"] == "calendar_event"
    assert sched[0]["title"] == "Morning Lecture"
    # Task slotted AFTER 09:30 (570 + 10 = 09:40) without overlapping lecture
    planned_t1 = next(item for item in sched if item.get("task_id") == t1["task_id"])
    assert planned_t1["start"] >= "09:40"

    # Approve plan triggers core/confirm.py and syncs to Google Calendar ONLY after confirmation
    created_calls = []
    with patch("plugins._google_core.is_authorized", return_value=True), \
         patch("plugins.calendar_google._create_event", side_effect=lambda s, st, en, d, timezone_name="Asia/Colombo": created_calls.append((s, st, en, timezone_name))):
        prompt_txt = svc.approve_plan_with_confirm("6347385692", date_expr="2026-11-28")
        assert confirm_gate.pending_title()
        assert len(created_calls) == 0  # Not synced before approval!

        confirm_gate.resolve(True, source="test_owner")
        assert len(created_calls) == 2
        assert created_calls[0][3] == "Asia/Colombo"

    approved_plan = store.get_daily_plan("6347385692", "2026-11-28")
    assert approved_plan["status"] == "APPROVED"
    assert approved_plan["calendar_synced"] == 1
    store.close()


def test_morning_evening_briefings_outbox_idempotency_and_quiet_hours(tmp_path):
    store = PersistenceStore(db_path=tmp_path / "pa_outbox.db")
    svc = PersonalAssistantService(store=store, owner_user_id="6347385692")
    worker = TelegramAlertQueueWorker(store=store, bot_sender=AsyncMock())

    store.upsert_personal_task("6347385692", title="Overdue Lab Report", due_at="2026-11-26T12:00", priority=1)
    store.upsert_personal_goal("6347385692", title="Finish Semester Project", target_value=10, current_progress=6, unit="modules")

    # Quiet hours (23:00 Asia/Colombo) -> dispatches NOTHING
    quiet_now = dt.datetime(2026, 11, 27, 23, 15, tzinfo=_COLOMBO)
    assert svc.run_proactive_cycle(chat_id=6347385692, now=quiet_now, worker=worker) == []

    # Morning briefing at 07:45 Asia/Colombo + low storage + overdue task
    morning_now = dt.datetime(2026, 11, 27, 7, 45, tzinfo=_COLOMBO)
    low_pc = {"cpu_percent": 15.0, "ram_percent": 50.0, "disk_percent": 92.5, "disk_free_gb": 6.2, "temp_files_mb_sample": 420.0, "low_storage": True}
    with patch.object(svc, "inspect_pc_health_and_storage", return_value=low_pc), \
         patch.object(svc, "_safe_calendar_events_for_date", return_value=("not_connected", [])), \
         patch.object(svc, "_safe_gmail_summary", return_value=("not_connected", {"unread_count": 0, "important": []})):
        keys1 = svc.run_proactive_cycle(chat_id=6347385692, now=morning_now, worker=worker)
        # Re-running 5 minutes later MUST NOT duplicate outbox alerts
        keys2 = svc.run_proactive_cycle(chat_id=6347385692, now=morning_now + dt.timedelta(minutes=5), worker=worker)

    assert "briefing:morning:2026-11-27:6347385692" in keys1
    assert "pc:disk_low:2026-11-27:6347385692" in keys1
    assert any(k.startswith("task:overdue:") for k in keys1)
    assert keys2 == []

    alerts = store.list_alerts(status="PENDING", limit=20)
    assert len(alerts) == len(keys1)

    # Evening review at 20:45 Asia/Colombo
    evening_now = dt.datetime(2026, 11, 27, 20, 45, tzinfo=_COLOMBO)
    with patch.object(svc, "inspect_pc_health_and_storage", return_value={"low_storage": False}), \
         patch.object(svc, "_safe_calendar_events_for_date", return_value=("ok", [{"summary": "8AM Lecture", "start_local": "08:00"}])):
        ev_keys = svc.run_proactive_cycle(chat_id=6347385692, now=evening_now, worker=worker)
    assert ev_keys == ["briefing:evening:2026-11-27:6347385692"]
    store.close()


def test_routine_detection_requires_owner_approval_before_rule_promotion(tmp_path):
    store = PersistenceStore(db_path=tmp_path / "pa_routine.db")
    svc = PersonalAssistantService(store=store, owner_user_id="6347385692")

    # Seed 3 occurrences of the same task across 3 distinct days
    for idx, day in enumerate(("2026-11-24", "2026-11-25", "2026-11-26"), start=1):
        t = store.upsert_personal_task("6347385692", title="Drink Morning Water", task_id=f"rt_{idx}")
        with store._lock:
            conn = store._get_connection()
            with conn:
                conn.execute("UPDATE personal_tasks SET created_at = ? WHERE task_id = ?", (f"{day}T07:05:00+00:00", t["task_id"]))

    candidates = svc.detect_routine_candidates("6347385692", min_repeats=3)
    assert len(candidates) == 1
    sug = candidates[0]
    assert sug["status"] == "PENDING_APPROVAL"
    # Routine MUST NOT be auto-activated in master_rules yet!
    assert store.list_master_rules() == []

    # After explicit owner confirmation, promotes cleanly into master_rules
    reply = svc.approve_routine_suggestion("6347385692", sug["suggestion_id"], approved=True)
    assert "Confirmed and saved routine rule" in reply
    rules = store.list_master_rules()
    assert len(rules) == 1
    assert "Drink Morning Water" in rules[0]["rule_text"]
    store.close()


def test_google_calendar_colombo_and_gmail_draft_and_confirm_gates():
    from plugins import calendar_google, email_gmail

    # Calendar list_events_for_date converts UTC to Asia/Colombo cleanly
    fake_cal_svc = MagicMock()
    fake_cal_svc.events.return_value.list.return_value.execute.return_value = {
        "items": [
            {
                "summary": "ICT Lecture",
                "start": {"dateTime": "2026-11-28T02:30:00Z"},  # 08:00 Asia/Colombo
                "end": {"dateTime": "2026-11-28T04:30:00Z"},    # 10:00 Asia/Colombo
            }
        ]
    }
    with patch("plugins.calendar_google.is_authorized", return_value=True), \
         patch("plugins.calendar_google._svc", return_value=fake_cal_svc):
        events = calendar_google.list_events_for_date(dt.date(2026, 11, 28))
        assert len(events) == 1
        assert events[0]["start_local"] == "08:00"
        assert events[0]["start_minute"] == 480

        # Calendar create must gate behind confirm.request
        calendar_google.run({
            "action": "create",
            "summary": "Study Session",
            "start": "2026-11-28T15:00:00",
            "end": "2026-11-28T16:00:00",
        })
        assert confirm_gate.pending_title()
        fake_cal_svc.events.return_value.insert.assert_not_called()
        confirm_gate.resolve(True, source="test_owner")
        fake_cal_svc.events.return_value.insert.assert_called_once()

    # Gmail unread_count includes latest unread subjects; draft works without sending; send requires confirm.request
    fake_gmail_svc = MagicMock()
    fake_gmail_svc.users.return_value.messages.return_value.list.return_value.execute.return_value = {
        "messages": [{"id": "m1"}]
    }
    fake_gmail_svc.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "payload": {"headers": [{"name": "From", "value": "lecturer@uni.lk"}, {"name": "Subject", "value": "ICT Deadline"}]},
        "snippet": "Submit by tomorrow",
    }
    fake_gmail_svc.users.return_value.drafts.return_value.create.return_value.execute.return_value = {"id": "draft_1"}
    with patch("plugins.email_gmail.is_authorized", return_value=True), \
         patch("plugins.email_gmail._svc", return_value=fake_gmail_svc):
        unread_res = email_gmail.run({"action": "unread_count"})
        assert "1 unread email" in unread_res
        assert "ICT Deadline" in unread_res
        draft_res = email_gmail.run({"action": "draft", "to": "prof@example.com", "subject": "Question", "body": "Hello"})
        assert "draft_1" in draft_res
        fake_gmail_svc.users.return_value.messages.return_value.send.assert_not_called()

        email_gmail.run({"action": "send", "to": "prof@example.com", "subject": "Question", "body": "Hello"})
        assert confirm_gate.pending_title()
        fake_gmail_svc.users.return_value.messages.return_value.send.assert_not_called()
        confirm_gate.resolve(True, source="test_owner")
        fake_gmail_svc.users.return_value.messages.return_value.send.assert_called_once()


def test_google_core_disables_file_cache_and_proactive_daemon_polls_every_15_min():
    import asyncio
    from plugins import _google_core
    from app.proactive_daemon import ProactiveDaemon

    fake_creds = MagicMock()
    with patch.object(_google_core, "get_credentials", return_value=fake_creds), \
         patch("googleapiclient.discovery.build", return_value="MOCK_SVC") as mock_build:
        assert _google_core.get_service("gmail", "v1") == "MOCK_SVC"
        mock_build.assert_called_with("gmail", "v1", credentials=fake_creds, cache_discovery=False)
        assert _google_core.get_service("calendar", "v3") == "MOCK_SVC"
        mock_build.assert_called_with("calendar", "v3", credentials=fake_creds, cache_discovery=False)

    daemon = ProactiveDaemon(agent=MagicMock(), check_interval=10.0)
    calls = []

    class _FakePA:
        def run_proactive_cycle(self):
            calls.append(1)
            return []

    async def _check():
        with patch("app.personal_assistant.PersonalAssistantService", return_value=_FakePA()):
            await daemon.check_personal_proactive_triggers()
            # Inside 15-minute (900s) cooldown window -> must skip
            await daemon.check_personal_proactive_triggers()
            # Simulate 901s elapsed -> must trigger again
            daemon._last_personal_cycle_ts -= 901.0
            await daemon.check_personal_proactive_triggers()

    asyncio.run(_check())
    assert len(calls) == 2
