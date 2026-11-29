"""
actions/personal_planner.py — Owner-only Personal AI Planner, Tasks, Goals, Briefings & Routine Approval.
"""

from __future__ import annotations

import json
from typing import Any

from app import access_control
from app.personal_assistant import PersonalAssistantService


def _is_master() -> bool:
    if access_control.current_role() == "MASTER":
        return True
    tg = access_control.current_telegram_identity()
    return bool(tg and tg.get("is_owner") and tg.get("enrolled_role") == "MASTER")


def personal_planner(
    parameters: dict[str, Any] | None = None,
    response: Any = None,
    player: Any = None,
    session_memory: Any = None,
    **kwargs: Any,
) -> str:
    """Unified MASTER-only action for Daily Planning, Tasks, Goals, Briefings, Storage Health & Routines."""
    if not _is_master():
        return "[SECURITY ERROR] Only the verified MASTER owner can access personal planning and briefings."

    p = parameters or {}
    action = str(p.get("action") or "plan_day").strip().lower()
    svc = PersonalAssistantService()
    uid = svc.owner_user_id

    if action == "plan_day":
        date_expr = str(p.get("date") or "tomorrow").strip()
        res = svc.plan_day(uid, date_expr=date_expr)
        return str(res.get("summary") or "Plan prepared.")

    if action == "approve_plan":
        date_expr = str(p.get("date") or "tomorrow").strip()
        return svc.approve_plan_with_confirm(uid, date_expr=date_expr)

    if action == "add_task":
        title = str(p.get("title") or "").strip()
        if not title:
            return "Please provide a task title."
        saved = svc.store.upsert_personal_task(
            uid,
            title=title,
            due_at=str(p.get("due_at") or "").strip(),
            priority=int(p.get("priority") or 2),
            category=str(p.get("category") or "general").strip(),
            estimated_minutes=int(p.get("estimated_minutes") or 30),
        )
        return f"Saved task '{saved['title']}' (ID: {saved['task_id']}, P{saved['priority']}, due: {saved['due_at'] or 'none'})."

    if action == "complete_task":
        target = str(p.get("task_id") or p.get("title") or "").strip()
        done = svc.store.complete_personal_task(uid, target)
        if not done:
            return f"No pending task matching '{target}' found."
        return f"Completed task '{done['title']}' ({done['task_id']})."

    if action == "list_tasks":
        tasks = svc.store.list_personal_tasks(uid, status=p.get("status") or "PENDING")
        if not tasks:
            return "No matching personal tasks found."
        return "Personal Tasks:\n" + "\n".join(
            f"- [{t['status']}] P{t['priority']} {t['title']} (id={t['task_id']}, due={t['due_at'] or 'none'})"
            for t in tasks
        )

    if action == "add_goal":
        title = str(p.get("title") or "").strip()
        if not title:
            return "Please provide a goal title."
        saved = svc.store.upsert_personal_goal(
            uid,
            title=title,
            target_value=float(p.get("target_value") or 100.0),
            current_progress=float(p.get("current_progress") or 0.0),
            unit=str(p.get("unit") or "%").strip(),
            deadline_at=str(p.get("due_at") or "").strip(),
        )
        return f"Saved goal '{saved['title']}' ({saved['current_progress']}/{saved['target_value']} {saved['unit']}, id={saved['goal_id']})."

    if action == "update_goal":
        target = str(p.get("goal_id") or p.get("title") or "").strip()
        val = float(p.get("current_progress") or 0.0)
        updated = svc.store.update_personal_goal_progress(uid, target, val)
        if not updated:
            return f"No goal matching '{target}' found."
        return f"Updated goal '{updated['title']}' -> {updated['current_progress']}/{updated['target_value']} {updated['unit']} ({updated['status']})."

    if action == "list_goals":
        goals = svc.store.list_personal_goals(uid, status=None)
        if not goals:
            return "No personal goals recorded yet."
        return "Personal Goals:\n" + "\n".join(
            f"- [{g['status']}] {g['title']}: {g['current_progress']}/{g['target_value']} {g['unit']} (id={g['goal_id']})"
            for g in goals
        )

    if action == "set_profile":
        updated = svc.store.update_personal_profile(
            uid,
            display_name=p.get("display_name"),
            timezone=p.get("timezone") or "Asia/Colombo",
            occupation_or_study=p.get("occupation_or_study"),
            morning_briefing_time=p.get("morning_briefing_time"),
            evening_review_time=p.get("evening_review_time"),
        )
        return f"Profile updated (timezone={updated['timezone']}, morning={updated['morning_briefing_time']}, evening={updated['evening_review_time']})."

    if action == "morning_briefing":
        return svc.build_morning_briefing(uid)

    if action == "evening_review":
        return svc.build_evening_review(uid)

    if action == "check_storage":
        pc = svc.inspect_pc_health_and_storage()
        return json.dumps(pc, ensure_ascii=False, indent=2)

    if action == "detect_routines":
        found = svc.detect_routine_candidates(uid)
        if not found:
            return "No repeated multi-day routine candidates detected yet."
        return "Detected Routine Candidates (awaiting approval):\n" + "\n".join(
            f"- {s['suggestion_id']}: {s['body']}" for s in found
        )

    if action in {"approve_routine", "dismiss_suggestion"}:
        sid = str(p.get("suggestion_id") or "").strip()
        if not sid:
            return "Please provide suggestion_id."
        return svc.approve_routine_suggestion(uid, sid, approved=(action == "approve_routine"))

    if action == "integration_status":
        from plugins._google_core import is_authorized, is_configured
        states = svc.store.list_integration_states()
        return json.dumps(
            {
                "google_credentials_present": is_configured(),
                "google_token_authorized": is_authorized(),
                "recorded_states": states,
            },
            ensure_ascii=False,
            indent=2,
        )

    return f"Unknown personal_planner action '{action}'."


TOOL = {
    "name": "personal_planner",
    "description": (
        "Personal AI assistant & planner (Asia/Colombo): plan today/tomorrow ('හෙට දවස plan කරන්න'), "
        "manage tasks/deadlines and personal goals, generate Morning Briefing & Evening Review, inspect laptop storage, "
        "approve Google Calendar schedule sync, and approve detected routines."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "plan_day | approve_plan | add_task | complete_task | list_tasks | "
                    "add_goal | update_goal | list_goals | set_profile | morning_briefing | "
                    "evening_review | check_storage | detect_routines | approve_routine | "
                    "dismiss_suggestion | integration_status"
                ),
            },
            "date": {"type": "STRING", "description": "'today', 'tomorrow', 'හෙට', or 'YYYY-MM-DD'."},
            "title": {"type": "STRING", "description": "Task or goal title."},
            "task_id": {"type": "STRING", "description": "Task ID for complete_task."},
            "goal_id": {"type": "STRING", "description": "Goal ID for update_goal."},
            "due_at": {"type": "STRING", "description": "Due date/time string (e.g. '2026-11-28T17:00')."},
            "priority": {"type": "INTEGER", "description": "Priority 1 (highest) to 3 (lowest)."},
            "estimated_minutes": {"type": "INTEGER", "description": "Estimated task duration in minutes."},
            "target_value": {"type": "NUMBER", "description": "Goal target value (default 100)."},
            "current_progress": {"type": "NUMBER", "description": "Goal current progress value."},
            "unit": {"type": "STRING", "description": "Goal unit (e.g. '%', 'hours', 'chapters')."},
            "suggestion_id": {"type": "STRING", "description": "Suggestion ID for approve_routine or dismiss_suggestion."},
            "morning_briefing_time": {"type": "STRING", "description": "HH:MM in Asia/Colombo (e.g. '07:30')."},
            "evening_review_time": {"type": "STRING", "description": "HH:MM in Asia/Colombo (e.g. '20:30')."},
            "occupation_or_study": {"type": "STRING", "description": "User's work or study context."},
        },
        "required": ["action"],
    },
    "handler": personal_planner,
}
