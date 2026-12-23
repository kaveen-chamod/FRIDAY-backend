"""Local, read-only report for Friday chat and voice."""
from datetime import date, datetime, timezone
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]/"friday_workspace_agent"/"forex_trading_agent"/"replay-private"
PLUGIN={
    "name":"forex_report",
    "description":("Read Friday XM demo agent performance. Use for today's Forex P/L, win rate, "
                   "closed trade drawdown, entry comparison, symbols, open positions or skipped signals. "
                   "Topics: status, diagnostics, account, signals, channel, watches, positions, "
                   "today, week, month, history, cohort, skipped, price, strategy, risk. "
                   "Use topic conversation and the original question for signal details, timelines, "
                   "follow-ups, activation rules, estimated SL/TP and archived reports. "
                   "For an explicit conditional entry request use draft with exact owner question. "
                   "Never confirm orders. Respect freshness and reconciliation warnings."),
    "parameters":{"type":"OBJECT","properties":{
        "period":{"type":"STRING","description":"today, all_time or Colombo date YYYY-MM-DD"},
        "topic":{"type":"STRING","description":"Forex lookup or unconfirmed draft"},
        "question":{"type":"STRING","description":"Original question with symbol and exact prices"}},
        "required":[]}}


def run(parameters,player=None,session_memory=None):
    try:
        if parameters.get("topic"):
            from app import access_control
            from friday_workspace_agent.forex_trading_agent import friday_forex as fx
            if access_control.current_role()!="MASTER" and not access_control.is_verified_telegram_owner():
                return "Verified owner required."
            question=str(parameters.get("question",""))[:600]
            if parameters["topic"] in ("conversation","signals","watches") and question:
                return fx.route(ROOT,question,"voice-reports",access_control.get_configured_telegram_owner_id(),
                                read_only=True) or "Please specify the signal or report."
            if parameters["topic"]=="draft":
                if fx.intent(question.casefold(),None)!="draft":
                    return "No draft. Provide explicit entry, SL and TP."
                return fx.route(ROOT,question,"voice-tool",access_control.get_configured_telegram_owner_id())
            return fx.query(ROOT,parameters["topic"],question,datetime.now(timezone.utc))
        period=parameters.get("period") or "today"
        latest=period in ("today","all_time")
        name="latest" if latest else date.fromisoformat(period).isoformat()
        data=json.loads((ROOT/f"demo-{name}.json").read_text(encoding="utf8"))
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(data["generated_utc"])).total_seconds()
        if latest and not -5<=age<=45:
            return "XM demo report is stale. No current figures verified."
        if latest:
            from zoneinfo import ZoneInfo
            if data["day_colombo"]!=datetime.now(ZoneInfo("Asia/Colombo")).date().isoformat():
                return "Waiting for the new Colombo day report."
        if period=="all_time":
            result=dict(data["all_time"],generated_utc=data["generated_utc"],
                        reconciliation_block=data.get("reconciliation_block"))
        else:
            result={k:v for k,v in data.items() if k not in ("trades","all_time")}
        return ("XM demo agent only, USD. Net assigned to final close day. Drawdown uses closed "
                "trades only. Unknown results are not zero. "+json.dumps(result,allow_nan=False))
    except (ValueError,AttributeError,TypeError,OSError,KeyError):
        return "Requested XM demo report unavailable. No result inferred."
