"""
Google Calendar — check upcoming events, check what's on today, and create
new events, all by voice.

Shares Google OAuth with email_gmail.py via plugins/_google_core.py — see
that file's docstring for the one-time setup. No new dependency:
google-api-python-client + google-auth-oauthlib are already in
requirements.txt.
"""
from __future__ import annotations

import datetime as _dt
from zoneinfo import ZoneInfo

from core import confirm as confirm_gate
from plugins._google_core import get_service, is_authorized, test_connection

_DEFAULT_TZ_NAME = "Asia/Colombo"


def _svc():
    return get_service("calendar", "v3")


def _now_local(timezone_name: str = _DEFAULT_TZ_NAME) -> _dt.datetime:
    return _dt.datetime.now(ZoneInfo(timezone_name))


def _now_iso(timezone_name: str = _DEFAULT_TZ_NAME) -> str:
    return _now_local(timezone_name).isoformat()


def _parse_event_minutes(ev: dict, tz: ZoneInfo) -> tuple[str, int | None, int | None]:
    raw_start = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
    raw_end = ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date", "")
    try:
        if "T" in raw_start:
            sdt = _dt.datetime.fromisoformat(raw_start.replace("Z", "+00:00")).astimezone(tz)
            edt = _dt.datetime.fromisoformat(raw_end.replace("Z", "+00:00")).astimezone(tz) if "T" in raw_end else sdt + _dt.timedelta(minutes=60)
            s_min = sdt.hour * 60 + sdt.minute
            e_min = max(s_min + 15, edt.hour * 60 + edt.minute)
            return sdt.strftime("%H:%M"), s_min, e_min
        return "All day", None, None
    except Exception:
        return str(raw_start), None, None


def list_events_for_date(
    target_date: _dt.date,
    max_results: int = 20,
    timezone_name: str = _DEFAULT_TZ_NAME,
    *, interactive=True,
) -> list[dict]:
    """List Google Calendar events covering a specific local date in timezone_name."""
    tz = ZoneInfo(timezone_name)
    start_dt = _dt.datetime.combine(target_date, _dt.time.min, tzinfo=tz)
    end_dt = start_dt + _dt.timedelta(days=1)
    svc = _svc() if interactive else get_service("calendar","v3",interactive=False)
    resp = svc.events().list(
        calendarId="primary",
        timeMin=start_dt.isoformat(),
        timeMax=end_dt.isoformat(),
        maxResults=max(1, min(int(max_results), 50)),
        singleEvents=True,
        orderBy="startTime",
    ).execute()
    items = resp.get("items", []) or []
    enriched = []
    for ev in items:
        s_local, s_min, e_min = _parse_event_minutes(ev, tz)
        copy_ev = dict(ev)
        copy_ev["start_local"] = s_local
        copy_ev["start_minute"] = s_min
        copy_ev["end_minute"] = e_min
        enriched.append(copy_ev)
    return enriched


def _list_upcoming(max_results: int, within_hours: int | None, timezone_name: str = _DEFAULT_TZ_NAME) -> list[dict]:
    svc = _svc()
    now_local = _now_local(timezone_name)
    kwargs = dict(
        calendarId="primary", timeMin=now_local.isoformat(), maxResults=max_results,
        singleEvents=True, orderBy="startTime",
    )
    if within_hours:
        kwargs["timeMax"] = (now_local + _dt.timedelta(hours=within_hours)).isoformat()
    resp = svc.events().list(**kwargs).execute()
    return resp.get("items", []) or []


def _create_event(
    summary: str,
    start_iso: str,
    end_iso: str,
    description: str,
    timezone_name: str = _DEFAULT_TZ_NAME,
) -> str:
    svc = _svc()
    body = {
        "summary": summary,
        "description": description or "",
        "start": {"dateTime": start_iso, "timeZone": timezone_name},
        "end": {"dateTime": end_iso, "timeZone": timezone_name},
    }
    ev = svc.events().insert(calendarId="primary", body=body).execute()
    return ev.get("htmlLink", "")


def _fmt_event(ev: dict) -> str:
    start = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
    return f"{ev.get('summary', '(untitled)')} at {start}"


def run(parameters: dict, player=None, session_memory=None) -> str:
    if not is_authorized():
        return ("Sir, your Google account isn't connected yet. Open Plugin "
                 "Settings and click CONNECT GOOGLE ACCOUNT to sign in.")

    action = str(parameters.get("action", "")).strip().lower()

    try:
        if action in ("list", "upcoming", "today", "tomorrow"):
            try:
                n = int(parameters.get("max_results") or 10)
            except Exception:
                n = 10
            raw_date = str(parameters.get("date") or "").strip()
            if action == "tomorrow" or raw_date:
                tz = ZoneInfo(_DEFAULT_TZ_NAME)
                if raw_date:
                    try:
                        tgt_date = _dt.date.fromisoformat(raw_date)
                    except ValueError:
                        tgt_date = _now_local().date() + _dt.timedelta(days=1)
                else:
                    tgt_date = _now_local().date() + _dt.timedelta(days=1)
                events = list_events_for_date(tgt_date, max_results=max(1, min(n, 20)))
            else:
                hours = 24 if action == "today" else None
                events = _list_upcoming(max(1, min(n, 10)), hours)
            if not events:
                return ("Nothing on the calendar today, sir." if action == "today"
                         else ("Nothing on the calendar tomorrow, sir." if action == "tomorrow" else "Nothing on the calendar, sir."))
            lines = [_fmt_event(e) for e in events]
            if player:
                try:
                    if hasattr(player, "show_calendar_cards"):
                        player.show_calendar_cards(events, "TODAY / UPCOMING AGENDA")
                    else:
                        player.show_content("CALENDAR — upcoming", "\n".join(lines))
                except Exception:
                    pass
            return (f"You have {len(events)} upcoming event"
                     f"{'s' if len(events) != 1 else ''}: " + "; ".join(lines) + ".")

        if action == "create":
            summary = parameters.get("summary", "").strip()
            start_iso = parameters.get("start", "").strip()
            end_iso = parameters.get("end", "").strip()
            desc = parameters.get("description", "")
            if not summary or not start_iso or not end_iso:
                return ("I need a title, a start time, and an end time — in "
                         "ISO format, e.g. 2026-09-26T14:00:00 — to create "
                         "an event, sir.")

            def _do_create() -> str:
                _create_event(summary, start_iso, end_iso, desc, timezone_name=_DEFAULT_TZ_NAME)
                return f"Added '{summary}' to the calendar, sir."

            return confirm_gate.request(
                key=f"sec-calendar_create_{summary[:24]}",
                title=f"Add Google Calendar Event: {summary}",
                detail=f"Start: {start_iso}\nEnd: {end_iso} ({_DEFAULT_TZ_NAME})",
                run=_do_create,
            )

        return f"I don't know how to '{action}' on the calendar, sir."

    except Exception as e:
        return f"Sir, the calendar request failed: {e}"


PLUGIN = {
    "name": "calendar_google",
    "description": (
        "Checks and manages the user's Google Calendar: lists upcoming "
        "events ('what's on my calendar', 'am I free today'), or creates a "
        "new event ('schedule a meeting at 3pm tomorrow'). Requires the "
        "Google account to be connected first in Plugin Settings."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING", "description": "list | today | tomorrow | create"},
            "date": {"type": "STRING", "description": "Optional YYYY-MM-DD local date (Asia/Colombo) to inspect."},
            "max_results": {"type": "STRING", "description": "How many events to list (default 5, max 10)."},
            "summary": {"type": "STRING", "description": "Event title, for action='create'."},
            "start": {"type": "STRING", "description": (
                "Start time in ISO 8601 with no timezone offset, e.g. "
                "'2026-09-26T14:00:00', for action='create'. Resolve relative "
                "phrases like 'tomorrow at 3pm' against the current date/time "
                "you were given."
            )},
            "end": {"type": "STRING", "description": "End time in ISO 8601, same format as start, for action='create'."},
            "description": {"type": "STRING", "description": "Optional event notes, for action='create'."},
        },
        "required": ["action"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": "google_account",
    "title": "📧 GOOGLE ACCOUNT — Gmail & Calendar",
    "fields": [],
    "action": {"label": "CONNECT GOOGLE ACCOUNT", "run": test_connection},
}
