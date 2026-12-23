"""Counterfactual paper decisions. No provider calls, external tools or order APIs."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import re
import sqlite3

if __package__:
    from .forex_ai import SYSTEM, clean, context, validate
    from .time_manager import utc
    from .replay import Replay, Tick
else:
    from forex_ai import SYSTEM, clean, context, validate
    from time_manager import utc
    from replay import Replay, Tick


# Full-message corroboration only. Conditional language must not become a command.
PATTERNS = {
    "CLOSE": r"(?:close (?:this |the )?(?:trade|position)(?: immediately| now)?|exit this trade now|"
             r"(?:me )?trade eka (?:dan )?close (?:karanna|karaganna)|මේ ට්‍රේඩ් එක වහන්න|"
             r"gold eka (?:dan )?close (?:karanna|karaganna)(?: guys)?)",
    "BREAK_EVEN": r"(?:sl eka entry ekata (?:daganna|danna)|move (?:the )?sl to break even|"
                  r"move (?:the )?stop loss to break even|sl එක entry එකට දාන්න)",
    "CLOSE_AT_ENTRY": r"(?:close (?:the )?position at entry|entry ekedi close karanna)",
    "CANCEL": r"(?:cancel this setup|me signal eka cancel karanna|me trade eka ganna epa)",
    "HIGH_RISK": r"(?:this trade is very risky|me trade eka risk wadi)",
}
COMMANDS = {"CLOSE":"close","BREAK_EVEN":"be","CLOSE_AT_ENTRY":"at_entry"}


@dataclass(frozen=True)
class Proposal:
    seq: int
    root: int
    completed: datetime
    intent: str


def evidence(db, row):
    seq, at, body, raw, digest, root, completed, reply_root, limit, parent, linked = row
    if not completed or not limit or not 1 <= limit <= 25:
        return "no_timing"
    msg = json.loads(body)
    if (not parent or not root or root != linked or root != reply_root
            or msg.get("capture") != "live_post" or msg.get("authorized") is not True
            or msg.get("forwarded") or msg.get("edited_at") or not msg.get("received_utc")):
        return "unverified_link"
    text = clean(msg["text"])
    history, labels, reply = context(db,seq,at,parent,limit)
    payload = json.dumps(dict(message=text,history=history,reply=reply),ensure_ascii=False)
    if not text or hashlib.sha256((SYSTEM+payload).encode()).hexdigest() != digest:
        return "context_changed"
    data = validate(raw,labels)
    if data["target"] != reply or labels.get(reply) != root:
        return "target_conflict"
    if data["confidence"] < .90:
        return "low_confidence"
    intent = data["intent"]
    if intent not in PATTERNS:
        return "advisory_only"
    normalized = text.casefold().strip(" .!⚠️✅❗")
    if "gold eka" in normalized and not any(
            item["setup"]==reply and item.get("symbol")=="XAUUSD" for item in history):
        return "symbol_conflict"
    if not re.fullmatch(r"(?:guys[, ]+)?(?:please )?" + PATTERNS[intent], normalized):
        return "uncorroborated"
    sent, received, ready = [utc(datetime.fromisoformat(s)) for s in
                             (at,msg["received_utc"],completed)]
    if not sent <= received <= ready or (ready-sent).total_seconds() > 30:
        return "late_or_inconsistent"
    return Proposal(seq,root,ready,intent)


def inspect(path):
    counts, accepted = Counter(), []
    if path.suffix != ".sqlite3" or not path.is_file():
        return counts, accepted
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    try:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_timing'").fetchone():
            return counts, accepted
        rows = db.execute("""SELECT i.seq,i.at,i.payload,a.result,a.digest,a.root_seq,
            t.completed,t.reply_root,t.context_limit,i.parent,c.root_seq
            FROM ai_advice a JOIN inbox i USING(seq) LEFT JOIN ai_timing t USING(seq)
            JOIN decisions d USING(seq) JOIN signal_context c USING(seq)
            WHERE a.status IN ('suggested','cached') AND d.outcome='review'
            AND d.kind IN ('other','review') AND d.resolved IS NULL
            AND NOT EXISTS(SELECT 1 FROM inbox x WHERE x.mid=i.mid AND x.seq>i.seq)
            ORDER BY t.completed,i.seq""")
        for row in rows:
            try:
                verdict = evidence(db,row)
            except (ValueError,TypeError,KeyError,OverflowError):
                verdict = "invalid_evidence"
            if isinstance(verdict,Proposal):
                accepted.append(verdict)
                counts["eligible"] += 1
            else:
                counts[verdict] += 1
        return counts,accepted
    finally:
        db.close()


def version(path):
    if path.suffix != ".sqlite3" or not path.exists():
        return None
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_timing'").fetchone():
            return db.execute("SELECT count(*),max(completed) FROM ai_timing").fetchone()
    finally:
        db.close()


def apply(sim, proposal, tick):
    # The paper ledger uses event sequence IDs, which change when ticks are merged.
    row = sim.db.execute("""SELECT e.root,r.source_row FROM replay_log l
        JOIN events e ON e.id=l.seq JOIN replay_log r ON r.seq=e.root
        WHERE l.source_row=? AND l.outcome='review'""",(proposal.seq,)).fetchone()
    if not row or row[1] != proposal.root:
        return "unverified_link"
    root = row[0]
    if root in sim.book.holds or sim.book.global_hold or root in sim.market.uncertain:
        return "held"
    if proposal.intent in ("CANCEL","HIGH_RISK"):
        if sim.book.state(root) != "waiting":
            return "wrong_state"
        state = "cancelled" if proposal.intent == "CANCEL" else "high_risk"
        with sim.db:
            sim.db.execute("UPDATE setups SET state=? WHERE root=? AND state='waiting'",(state,root))
        return state
    position = sim.market.positions.get(root)
    if not position or sim.book.state(root) != "open":
        return "wrong_state"
    if tick is None or tick.pair != position["pair"]:
        return None
    if proposal.intent == "BREAK_EVEN":
        pos = sim.book.portfolio.load(root, root)
        if position["sign"]*(pos.stop-pos.entry) >= 0:
            return "already_protected"
    snap = sim.market.fresh(tick.pair)
    rule = sim.market.rules[tick.pair]
    if (not snap or snap.at != tick.at or snap.ask-snap.bid > Decimal(str(rule["max_spread"]))
            or (tick.at-proposal.completed).total_seconds() > rule["max_gap_s"]):
        return "invalid_quote"
    return sim.market.manage(root, COMMANDS[proposal.intent])


def compare(path, messages, ticks, manifest, lot):
    counts, proposals = inspect(path)
    if not proposals:
        return dict(checks=dict(counts), applied=0)
    if any(p.completed < ticks[0].at for p in proposals):
        counts["before_market_window"] = sum(p.completed < ticks[0].at for p in proposals)
        proposals = [p for p in proposals if p.completed >= ticks[0].at]
    sim = Replay(messages,mode="full",ticks=ticks,manifest=manifest,lot=lot)
    audit = []
    try:
        pending = []
        index = 0
        for event in sim.stream:
            tick = event if isinstance(event,Tick) else None
            if tick:
                sim.step()  # Broker-side stops and TP have priority.
            while index < len(proposals) and proposals[index].completed < event.at:
                pending.append(proposals[index])
                index += 1
            keep = []
            for proposal in pending:
                if (event.at-proposal.completed).total_seconds() > 5:
                    outcome = "expired"
                else:
                    outcome = apply(sim,proposal,tick)
                if outcome is None:
                    keep.append(proposal)
                else:
                    counts[outcome] += 1
                    audit.append(dict(row=proposal.seq,target_row=proposal.root,
                                      intent=proposal.intent,outcome=outcome,utc=event.at.isoformat()))
            pending = keep
            if not tick:
                sim.step()
        counts["pending"] = len(pending)+len(proposals)-index
        report = sim.report(queue_limit=0)
        applied = sum(counts[k] for k in ("closed","stop_update","exit_at_entry_requested","cancelled","high_risk"))
        return dict(checks=dict(counts),applied=applied,audit=audit[-100:],
                    comparison={k:report[k] for k in ("simulated_trades","wins","losses",
                        "break_even","uncertain_open","results","outcomes_supported")})
    finally:
        sim.close()
