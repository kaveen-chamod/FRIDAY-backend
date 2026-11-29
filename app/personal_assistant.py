"""
app/personal_assistant.py — Proactive Personal AI, Daily Planner, Briefings & Routine Discovery.

Reuses:
- memory/persistence.py (personal_profiles, personal_tasks, personal_goals, daily_plans,
  proactive_events, proactive_suggestions, integration_states, master_rules, telegram_alert_queue)
- app/telegram_alert_queue.py (idempotent durable outbox delivery)
- plugins/calendar_google.py & plugins/email_gmail.py (read-only first + confirmation on writes)
- actions/system_monitor.py & actions/weather_report.py
- core/confirm.py (explicit approval gates before calendar updates or routine promotion)
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import os
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from core import confirm as confirm_gate
from core import injection_guard
from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.personal_assistant")
_COLOMBO_TZ = ZoneInfo("Asia/Colombo")


def _colombo_now(now: _dt.datetime | None = None) -> _dt.datetime:
    if now is None:
        return _dt.datetime.now(_COLOMBO_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=_COLOMBO_TZ)
    return now.astimezone(_COLOMBO_TZ)


def resolve_plan_date(date_expr: str | None = None, now: _dt.datetime | None = None) -> _dt.date:
    """Resolve 'today'/'අද', 'tomorrow'/'හෙට', or 'YYYY-MM-DD' in Asia/Colombo."""
    current = _colombo_now(now)
    raw = str(date_expr or "tomorrow").strip().lower()
    if raw in {"", "tomorrow", "tmrw", "හෙට", "heta"}:
        return current.date() + _dt.timedelta(days=1)
    if raw in {"today", "අද", "ada"}:
        return current.date()
    try:
        return _dt.date.fromisoformat(raw)
    except ValueError:
        return current.date() + _dt.timedelta(days=1)


def _in_quiet_hours(hour: int, start_hour: int, end_hour: int) -> bool:
    if start_hour == end_hour:
        return False
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


class PersonalAssistantService:
    """Orchestrates Daily Planning, Briefings, Disk Alerts, and Approval-Gated Routines."""

    def __init__(
        self,
        store: PersistenceStore | None = None,
        owner_user_id: str | None = None,
    ) -> None:
        self._store_override = store
        self.owner_user_id = str(
            owner_user_id
            or os.environ.get("FRIDAY_TELEGRAM_OWNER_ID", "").strip()
            or "master"
        )

    @property
    def store(self) -> PersistenceStore:
        return self._store_override or get_persistence_store()

    def _safe_calendar_events_for_date(self, target_date: _dt.date) -> tuple[str, list[dict[str, Any]]]:
        """Fetch calendar events for target_date without failing when Google OAuth is disconnected."""
        try:
            from plugins._google_core import is_authorized
            if not is_authorized():
                self.store.upsert_integration_state("google_calendar", self.owner_user_id, mode="read_only", status="not_connected")
                return "not_connected", []
            from plugins.calendar_google import list_events_for_date
            events = list_events_for_date(target_date, timezone_name="Asia/Colombo")
            self.store.upsert_integration_state("google_calendar", self.owner_user_id, mode="read_only", status="ok")
            return "ok", events
        except Exception as exc:
            self.store.upsert_integration_state("google_calendar", self.owner_user_id, mode="read_only", status="error", last_error=str(exc))
            _LOG.debug("Calendar fetch skipped: %s", exc)
            return "error", []

    def _safe_gmail_summary(self, max_results: int = 5) -> tuple[str, dict[str, Any]]:
        """Fetch unread count and important/deadline email snippets safely via injection_guard."""
        try:
            from plugins._google_core import is_authorized
            if not is_authorized():
                self.store.upsert_integration_state("gmail", self.owner_user_id, mode="read_only", status="not_connected")
                return "not_connected", {"unread_count": 0, "important": []}
            from plugins.email_gmail import _list_recent, _unread_count
            unread = _unread_count()
            items = _list_recent("is:unread OR deadline OR assignment OR lecture OR meeting", max_results=max_results)
            safe_items = [
                {
                    "from": injection_guard.wrap_untrusted(str(it.get("from", "")), source="email_gmail"),
                    "subject": injection_guard.wrap_untrusted(str(it.get("subject", "")), source="email_gmail"),
                    "date": str(it.get("date", "")),
                }
                for it in items
            ]
            self.store.upsert_integration_state("gmail", self.owner_user_id, mode="read_only", status="ok")
            return "ok", {"unread_count": unread, "important": safe_items}
        except Exception as exc:
            self.store.upsert_integration_state("gmail", self.owner_user_id, mode="read_only", status="error", last_error=str(exc))
            _LOG.debug("Gmail fetch skipped: %s", exc)
            return "error", {"unread_count": 0, "important": []}

    @staticmethod
    def inspect_pc_health_and_storage(
        disk_percent_threshold: float = 88.0,
        disk_free_gb_threshold: float = 10.0,
    ) -> dict[str, Any]:
        """Inspect laptop CPU/RAM/disk and estimate temporary files size (read-only)."""
        from actions.system_monitor import get_system_status
        stats = get_system_status()
        disk_pct = stats.get("disk_percent")
        disk_free = stats.get("disk_free_gb")
        low_storage = bool(
            (isinstance(disk_pct, (int, float)) and disk_pct >= disk_percent_threshold)
            or (isinstance(disk_free, (int, float)) and disk_free <= disk_free_gb_threshold)
        )
        temp_mb = 0.0
        temp_dir = Path(tempfile.gettempdir())
        try:
            total_bytes = 0
            for idx, entry in enumerate(temp_dir.iterdir()):
                if idx > 400:
                    break
                try:
                    if entry.is_file():
                        total_bytes += entry.stat().st_size
                except OSError:
                    continue
            temp_mb = round(total_bytes / (1024 * 1024), 1)
        except Exception:
            temp_mb = 0.0
        return {
            "cpu_percent": stats.get("cpu_percent"),
            "ram_percent": stats.get("ram_percent"),
            "disk_percent": disk_pct,
            "disk_free_gb": disk_free,
            "temp_files_mb_sample": temp_mb,
            "low_storage": low_storage,
        }

    def build_morning_briefing(self, user_id: str | None = None, now: _dt.datetime | None = None) -> str:
        """Assemble Morning Briefing in Asia/Colombo from Calendar, Tasks, Goals, Gmail, Weather & PC Health."""
        uid = str(user_id or self.owner_user_id)
        current = _colombo_now(now)
        today = current.date()
        self.store.get_or_create_personal_profile(uid)

        cal_status, events = self._safe_calendar_events_for_date(today)
        tasks = self.store.list_personal_tasks(uid, status="PENDING", limit=20)
        goals = self.store.list_personal_goals(uid, status="ACTIVE")
        gmail_status, gmail_data = self._safe_gmail_summary(max_results=3)
        pc = self.inspect_pc_health_and_storage()

        lines = [f"☀️ Good morning! — Daily Briefing ({today.isoformat()} Asia/Colombo)"]

        # 1. Calendar events
        if cal_status == "ok":
            if events:
                ev_txt = "; ".join(f"{e.get('summary', '(event)')} ({e.get('start_local', '')})" for e in events[:5])
                lines.append(f"📅 Today's Calendar ({len(events)}): {ev_txt}")
            else:
                lines.append("📅 Today's Calendar: No scheduled events.")
        else:
            lines.append("📅 Today's Calendar: Google account not connected yet (connect in Plugin Settings).")

        # 2. Top 3 priorities & due/overdue assignments
        top_tasks = tasks[:3]
        if top_tasks:
            lines.append("🎯 Top Priorities:")
            for idx, t in enumerate(top_tasks, start=1):
                due_part = f" [due: {t['due_at']}]" if t.get("due_at") else ""
                lines.append(f"  {idx}. {t['title']} (P{t['priority']}){due_part}")
        else:
            lines.append("🎯 Pending Tasks: No pending tasks logged yet.")

        # 3. Gmail
        if gmail_status == "ok":
            lines.append(f"📧 Gmail: {gmail_data.get('unread_count', 0)} unread emails.")
            for m in gmail_data.get("important", [])[:2]:
                lines.append(f"  • {m['subject']} (from {m['from']})")

        # 4. Active Goals
        if goals:
            top_g = goals[0]
            pct = round((float(top_g["current_progress"]) / max(0.01, float(top_g["target_value"]))) * 100.0, 1)
            lines.append(f"🏆 Goal Progress: {top_g['title']} — {pct}%")

        # 5. Weather (graceful best-effort)
        try:
            from actions.weather_report import weather_report
            w = weather_report({"location": "Colombo"})
            if w and "couldn't" not in w.lower() and "error" not in w.lower():
                lines.append(f"🌦️ Weather: {str(w).strip()[:160]}")
        except Exception:
            pass

        # 6. PC Health Alert
        if pc["low_storage"]:
            lines.append(
                f"💻 Laptop Storage Alert: {pc['disk_percent']}% used ({pc['disk_free_gb']} GB free). "
                f"~{pc['temp_files_mb_sample']} MB temporary files detected (approval required before cleanup)."
            )

        return "\n".join(lines)

    def build_evening_review(self, user_id: str | None = None, now: _dt.datetime | None = None) -> str:
        """Assemble Evening Review with completed vs pending tasks, goals, and tomorrow's early reminder prompt."""
        uid = str(user_id or self.owner_user_id)
        current = _colombo_now(now)
        today_str = current.date().isoformat()
        tomorrow = current.date() + _dt.timedelta(days=1)

        all_tasks = self.store.list_personal_tasks(uid, status=None, limit=50)
        done_today = [t for t in all_tasks if t.get("status") == "DONE" and str(t.get("completed_at", "")).startswith(today_str)]
        pending = [t for t in all_tasks if t.get("status") == "PENDING"]
        goals = self.store.list_personal_goals(uid, status="ACTIVE")
        cal_status, tmr_events = self._safe_calendar_events_for_date(tomorrow)

        lines = [f"🌙 Evening Review ({today_str} Asia/Colombo)"]
        lines.append(f"✅ Tasks Summary: අද tasks {len(done_today)}ක් complete කරලා තියෙනවා; {len(pending)}ක් pending ඇත.")
        if pending:
            lines.append("📌 Remaining Pending:")
            for t in pending[:3]:
                lines.append(f"  • {t['title']}" + (f" (due {t['due_at']})" if t.get("due_at") else ""))

        if goals:
            lines.append("🏆 Active Goals:")
            for g in goals[:3]:
                pct = round((float(g["current_progress"]) / max(0.01, float(g["target_value"]))) * 100.0, 1)
                lines.append(f"  • {g['title']}: {pct}% ({g['current_progress']}/{g['target_value']} {g['unit']})")

        if cal_status == "ok" and tmr_events:
            first_ev = tmr_events[0]
            lines.append(f"📅 Tomorrow ({tomorrow.isoformat()}): {len(tmr_events)} events (First: {first_ev.get('summary')} at {first_ev.get('start_local')}).")
            lines.append(f"💡 හෙට '{first_ev.get('summary')}' සඳහා කලින් reminder එකක් දාන්නද?")
        elif pending:
            lines.append("💡 කියන්න: \"FRIDAY, හෙට දවස plan කරන්න\" — මම හෙටට timetable එකක් හදන්නම්.")

        return "\n".join(lines)

    def plan_day(
        self,
        user_id: str | None = None,
        date_expr: str = "tomorrow",
        now: _dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Generate an Asia/Colombo daily timetable avoiding Calendar appointments and prioritizing deadlines."""
        uid = str(user_id or self.owner_user_id)
        target_date = resolve_plan_date(date_expr, now=now)
        plan_date_str = target_date.isoformat()

        self.store.get_or_create_personal_profile(uid)
        cal_status, cal_events = self._safe_calendar_events_for_date(target_date)
        pending_tasks = self.store.list_personal_tasks(uid, status="PENDING", limit=20)

        # Build occupied blocks from calendar events
        occupied: list[tuple[int, int, str]] = []
        schedule_items: list[dict[str, Any]] = []
        for ev in cal_events:
            s_min = ev.get("start_minute")
            e_min = ev.get("end_minute")
            if isinstance(s_min, int) and isinstance(e_min, int) and e_min > s_min:
                occupied.append((s_min, e_min, str(ev.get("summary", "Calendar Event"))))
                schedule_items.append({
                    "type": "calendar_event",
                    "title": str(ev.get("summary", "Calendar Event")),
                    "start": f"{s_min // 60:02d}:{s_min % 60:02d}",
                    "end": f"{e_min // 60:02d}:{e_min % 60:02d}",
                })

        # Slot tasks into free intervals from 08:00 (480) to 21:00 (1260)
        cursor_min = 8 * 60
        end_of_day = 21 * 60
        occupied.sort(key=lambda x: x[0])

        for t in pending_tasks:
            dur = max(15, min(int(t.get("estimated_minutes") or 30), 180))
            while cursor_min + dur <= end_of_day:
                conflict = next(((os_, oe_) for os_, oe_, _ in occupied if not (cursor_min + dur <= os_ or cursor_min >= oe_)), None)
                if conflict is None:
                    slot_start = cursor_min
                    slot_end = cursor_min + dur
                    occupied.append((slot_start, slot_end, t["title"]))
                    occupied.sort(key=lambda x: x[0])
                    schedule_items.append({
                        "type": "planned_task",
                        "task_id": t["task_id"],
                        "title": t["title"],
                        "priority": t["priority"],
                        "due_at": t.get("due_at", ""),
                        "start": f"{slot_start // 60:02d}:{slot_start % 60:02d}",
                        "end": f"{slot_end // 60:02d}:{slot_end % 60:02d}",
                    })
                    cursor_min = slot_end + 10
                    break
                cursor_min = conflict[1] + 10

        schedule_items.sort(key=lambda x: x["start"])
        lines = [f"🗓️ Daily Plan for {plan_date_str} (Asia/Colombo) [Status: DRAFT]:"]
        if cal_status != "ok":
            lines.append("ℹ️ Google Calendar not connected — planned around your saved tasks.")
        if not schedule_items:
            lines.append("• No appointments or pending tasks found for this date.")
        else:
            for item in schedule_items:
                tag = "📅" if item["type"] == "calendar_event" else f"📌 P{item.get('priority', 2)}"
                due_txt = f" (due {item['due_at']})" if item.get("due_at") else ""
                lines.append(f"• {item['start']}–{item['end']} {tag}: {item['title']}{due_txt}")
        lines.append("\n💡 Calendar එක update කිරීමට අවශ්‍ය නම් confirm කරන්න (`approve_plan`).")
        summary_text = "\n".join(lines)

        saved = self.store.save_daily_plan(uid, plan_date_str, schedule_items, summary_text, status="DRAFT")
        return {"plan": saved, "schedule": schedule_items, "summary": summary_text}

    def approve_plan_with_confirm(self, user_id: str | None = None, date_expr: str = "tomorrow") -> str:
        """Approve a drafted daily plan and confirmation-gate any Google Calendar writes."""
        uid = str(user_id or self.owner_user_id)
        target_date = resolve_plan_date(date_expr)
        plan_date_str = target_date.isoformat()
        plan = self.store.get_daily_plan(uid, plan_date_str)
        if not plan:
            return f"No drafted plan found for {plan_date_str}. Ask me to plan the day first."

        items = json.loads(plan.get("schedule_json") or "[]")
        planned_tasks = [it for it in items if it.get("type") == "planned_task"]

        def _execute_sync() -> str:
            synced_count = 0
            try:
                from plugins._google_core import is_authorized
                if is_authorized() and planned_tasks:
                    from plugins.calendar_google import _create_event
                    for it in planned_tasks:
                        s_iso = f"{plan_date_str}T{it['start']}:00+05:30"
                        e_iso = f"{plan_date_str}T{it['end']}:00+05:30"
                        _create_event(it["title"], s_iso, e_iso, "Planned by F.R.I.D.A.Y.", timezone_name="Asia/Colombo")
                        synced_count += 1
            except Exception as exc:
                self.store.approve_daily_plan(uid, plan_date_str, calendar_synced=False)
                return f"Daily plan for {plan_date_str} approved locally, but Google Calendar sync failed: {exc}"
            self.store.approve_daily_plan(uid, plan_date_str, calendar_synced=(synced_count > 0))
            if synced_count:
                return f"Approved daily plan for {plan_date_str} and synced {synced_count} task block(s) to Google Calendar."
            return f"Approved daily plan for {plan_date_str} locally (Google Calendar not connected)."

        return confirm_gate.request(
            key=f"sec-daily_plan_sync_{plan_date_str}",
            title=f"Approve Daily Plan & Calendar Update ({plan_date_str})",
            detail=f"Approve {len(planned_tasks)} task block(s) for {plan_date_str} (Asia/Colombo)?",
            run=_execute_sync,
        )

    def detect_routine_candidates(self, user_id: str | None = None, min_repeats: int = 3) -> list[dict[str, Any]]:
        """
        Inspect completed/created tasks across multiple distinct days to propose routine candidates.
        NEVER auto-activates a routine; creates PENDING_APPROVAL suggestion requiring owner confirmation.
        """
        uid = str(user_id or self.owner_user_id)
        tasks = self.store.list_personal_tasks(uid, status=None, limit=100)
        grouped_days: dict[str, set[str]] = {}
        display_titles: dict[str, str] = {}
        counts: Counter[str] = Counter()

        for t in tasks:
            title = str(t.get("title", "")).strip()
            norm = " ".join(title.lower().split())
            if not norm:
                continue
            day_str = str(t.get("created_at", ""))[:10]
            counts[norm] += 1
            display_titles[norm] = title
            grouped_days.setdefault(norm, set()).add(day_str)

        created: list[dict[str, Any]] = []
        for norm, cnt in counts.items():
            distinct_days = len(grouped_days.get(norm, set()))
            if cnt >= min_repeats and distinct_days >= 2:
                title = display_titles[norm]
                sug = self.store.create_proactive_suggestion(
                    user_id=uid,
                    suggestion_type="ROUTINE_CANDIDATE",
                    title=f"Routine Detected: {title}",
                    body=(
                        f"ඔබ '{title}' කාර්යය දින {distinct_days}ක් තුළ {cnt} වතාවක් සිදු කර ඇත. "
                        "මෙය ස්ථිර daily routine එකක් ලෙස save කරන්නද?"
                    ),
                    proposed_action={"rule_key": f"routine_{norm[:32].replace(' ', '_')}", "title": title},
                    cooldown_key=f"routine_candidate:{norm[:40]}",
                )
                created.append(sug)
        return created

    def approve_routine_suggestion(self, user_id: str | None, suggestion_id: str, approved: bool = True) -> str:
        """Owner explicitly confirms or dismisses a detected routine candidate."""
        uid = str(user_id or self.owner_user_id)
        updated = self.store.respond_proactive_suggestion(uid, suggestion_id, approved=approved)
        if not updated:
            return f"Suggestion '{suggestion_id}' not found."
        if not approved:
            return f"Dismissed routine suggestion '{updated['title']}'."
        payload = json.loads(updated.get("proposed_action_json") or "{}")
        rule_key = str(payload.get("rule_key") or f"routine_{suggestion_id}")
        title = str(payload.get("title") or updated["title"])
        saved_rule = self.store.upsert_master_rule(
            rule_key=rule_key,
            rule_text=f"Confirmed routine: remind/support owner regularly with '{title}'.",
            scope="global",
            priority=15,
            created_by="MASTER",
        )
        return f"Confirmed and saved routine rule '{saved_rule['rule_key']}': {title}."

    def enqueue_outbox_notification(
        self,
        chat_id: int,
        message: str,
        event_type: str,
        dedup_key: str,
        priority: int = 10,
        worker: Any | None = None,
    ) -> bool:
        """
        Record proactive event + enqueue into durable outbox (telegram_alert_queue)
        guaranteeing at-most-once delivery even across retries and restarts.
        """
        created_new, _ = self.store.record_proactive_event(
            user_id=self.owner_user_id,
            event_type=event_type,
            source="personal_assistant",
            dedup_key=dedup_key,
            payload={"chat_id": chat_id, "preview": message[:120]},
        )
        if not created_new:
            return False

        if worker is None:
            from app.telegram_alert_queue import get_alert_queue_worker
            worker = get_alert_queue_worker(store=self.store)
        worker.enqueue(
            chat_id=chat_id,
            message=message,
            priority=priority,
            idempotency_key=dedup_key,
        )
        return True

    def run_proactive_cycle(
        self,
        chat_id: int | None = None,
        now: _dt.datetime | None = None,
        worker: Any | None = None,
    ) -> list[str]:
        """Run scheduled briefings, overdue-task & storage alerts respectfully within Asia/Colombo hours."""
        if not chat_id:
            raw_cid = os.environ.get("TELEGRAM_ALERT_CHAT_IDS", "").split(",")[0].strip() or os.environ.get("FRIDAY_TELEGRAM_OWNER_ID", "").strip()
            try:
                chat_id = int(raw_cid)
            except (TypeError, ValueError):
                return []
        if not chat_id:
            return []

        current = _colombo_now(now)
        today_str = current.date().isoformat()
        profile = self.store.get_or_create_personal_profile(self.owner_user_id)
        if _in_quiet_hours(current.hour, int(profile.get("quiet_hours_start", 22)), int(profile.get("quiet_hours_end", 7))):
            return []

        dispatched: list[str] = []

        def _parse_hhmm(val: str, default_h: int, default_m: int) -> int:
            try:
                hh, mm = str(val).split(":")[:2]
                return int(hh) * 60 + int(mm)
            except Exception:
                return default_h * 60 + default_m

        cur_min = current.hour * 60 + current.minute
        morning_min = _parse_hhmm(profile.get("morning_briefing_time", "07:30"), 7, 30)
        evening_min = _parse_hhmm(profile.get("evening_review_time", "20:30"), 20, 30)

        if morning_min <= cur_min < morning_min + 60:
            key = f"briefing:morning:{today_str}:{self.owner_user_id}"
            msg = self.build_morning_briefing(self.owner_user_id, now=current)
            if self.enqueue_outbox_notification(chat_id, msg, "MORNING_BRIEFING", key, priority=5, worker=worker):
                dispatched.append(key)

        if evening_min <= cur_min < evening_min + 60:
            key = f"briefing:evening:{today_str}:{self.owner_user_id}"
            msg = self.build_evening_review(self.owner_user_id, now=current)
            if self.enqueue_outbox_notification(chat_id, msg, "EVENING_REVIEW", key, priority=5, worker=worker):
                dispatched.append(key)

        # Low laptop storage alert (max once per day)
        pc = self.inspect_pc_health_and_storage()
        if pc["low_storage"]:
            disk_key = f"pc:disk_low:{today_str}:{self.owner_user_id}"
            disk_msg = (
                f"💻 [PC Storage Alert]\n"
                f"ඔයාගේ laptop එකේ storage එක {pc['disk_percent']}% ({pc['disk_free_gb']} GB free) දක්වා අඩු වී ඇත. "
                f"Temporary files ~{pc['temp_files_mb_sample']} MB පමණ හමුවුණා."
            )
            if self.enqueue_outbox_notification(chat_id, disk_msg, "PC_LOW_STORAGE", disk_key, priority=4, worker=worker):
                dispatched.append(disk_key)

        # Overdue tasks reminder (max once per task per day)
        for t in self.store.list_personal_tasks(self.owner_user_id, status="PENDING", limit=20):
            due_str = str(t.get("due_at") or "").strip()
            if due_str and due_str[:10] < today_str:
                t_key = f"task:overdue:{t['task_id']}:{today_str}"
                t_msg = (
                    f"⏰ [Overdue Task Suggestion]\n"
                    f"'{t['title']}' (due: {due_str}) තවමත් pending ඇත. එය හෙටට reschedule කරන්නද?"
                )
                if self.enqueue_outbox_notification(chat_id, t_msg, "TASK_OVERDUE", t_key, priority=6, worker=worker):
                    dispatched.append(t_key)

        return dispatched
