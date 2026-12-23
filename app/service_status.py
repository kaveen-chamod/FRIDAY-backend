"""On-demand status only. Never start, stop or reconnect a worker."""
from datetime import datetime, timezone
import json
from pathlib import Path


def task_state(task):
    if task is None:
        return "unknown"
    if task.cancelled():
        return "cancelled"
    if task.done():
        return "failed" if task.exception() is not None else "stopped"
    return "running"


def feed_state(path, now):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = (now - datetime.fromisoformat(data["read_utc"])).total_seconds()
        if age < -5:
            return "clock invalid"
        if age > 45:
            return "stale"
        if data.get("connected") is not True:
            return "disconnected"
        if data["calibration"]["block"] or data["reconciliation"]["block"]:
            return "blocked"
        return "fresh"
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        return "unknown"


def snapshot(state):
    from app.runtime_support import worker_state
    scheduler = getattr(state,"scheduler",None)
    proactive = getattr(state,"proactive_daemon",None)
    telegram = getattr(state,"telegram",None)
    path = (Path(__file__).resolve().parents[1] / "friday_workspace_agent" /
            "forex_trading_agent" / "replay-private" / "market.live.json")
    return {
        "Scheduler": worker_state(scheduler,getattr(scheduler,"_loop_task",None)),
        "Proactive": worker_state(proactive,getattr(proactive,"_task",None)),
        "Telegram": ("unknown" if telegram is None else
                     "running" if getattr(telegram,"running",False) else "stopped"),
        "Forex worker": task_state(getattr(state,"forex_monitor_task",None)),
        "MT5 snapshot": feed_state(path,datetime.now(timezone.utc)),
    }
