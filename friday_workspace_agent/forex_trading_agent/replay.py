"""Phase 08. No network, plugin loading, executable input or external database."""
import argparse
from collections import Counter
import hashlib
import math
import json
from pathlib import Path
import re
import time

if __package__:
    from .intent import scope, informational, matching_roots, suggest
    from .history_import import load, instant, records, Event
    from .ledger import Ledger
    from .preview import SOURCE, parse
    from .replay_market import Market, Tick
    from .time_manager import utc
else:
    from intent import scope, informational, matching_roots, suggest
    from history_import import load, instant, records, Event
    from ledger import Ledger
    from preview import SOURCE, parse
    from replay_market import Market, Tick
    from time_manager import utc


class VirtualClock:
    def __init__(self):
        self.now = self.origin = None

    def advance(self, at):
        at = utc(at)
        if self.now and at < self.now:
            raise ValueError("Replay cannot move backwards")
        self.origin = self.origin or at
        self.now = at

    def elapsed(self):
        return (self.now-self.origin).total_seconds()


class ReplayLedger(Ledger):
    def _activate(self, root, snapshot, fill):
        if self.state(root) != "waiting" or self.db.execute(
                "SELECT 1 FROM events WHERE outcome='unresolved_block'").fetchone():
            return super()._activate(root, None, None)
        if root in self.holds or self.global_hold:
            return "review"
        if self.market is None:
            return super()._activate(root, None, None)
        signature = json.loads(self.db.execute("SELECT signature FROM setups WHERE root=?", (root,)).fetchone()[0])
        outcome = self.market.entry(root, signature, super()._activate)
        if outcome != "open":
            self.db.execute("UPDATE setups SET state=? WHERE root=?", (outcome, root))
        return outcome


def classify(text):
    clean = "\n".join(s for s in text.splitlines() if not s.lstrip().startswith(">")).strip()
    kind, _ = parse(SOURCE, clean)
    cmd = " ".join(clean.casefold().strip(" .!⚠️✅❗").split())
    if kind == "other":
        notice = informational(clean)
        if notice:
            return notice, clean
    if kind == "result":
        return kind, clean
    if cmd in ("reactivate", "reactivate this signal", "නැවත සක්‍රිය කරන්න"):
        return "reactivate", clean
    if cmd in ("activate karanna", "සක්‍රිය කරන්න"):
        return "activation", "ACTIVATED"
    if re.fullmatch(r"activated[!. ]*", cmd):
        return "activation", "ACTIVATED"
    if cmd in ("cancel karanna", "අවලංගු කරන්න", "entry ganna epa"):
        return "blocked", "cancel"
    # A retrospective discipline reminder is not an instruction to cancel
    # every setup. Keep all other prohibitions and mixed instructions blocked.
    if kind == "blocked" and "ඊයේ" in clean and re.search(r"(?i)\bSL\s+HIT\b",clean):
        rest,n=re.subn(r"(?i)\bovertrading\s+හෝ\s+revenge\s+trading\s+කරන්න\s+එපා", "", clean)
        if (n==1 and parse(SOURCE,rest)[0]=="result" and not re.search(
                r"(?i)\b(?:buy|sell|entry|enter|cancel|exit|close|activated|waiting|stop|tp\s*\d+)\b|"
                r"අවලංගු|වහන්න|(?<!කර)ගන්න|නවත|කරන්න එපා|\d",rest)):
            return "chatter",clean
    if kind == "blocked" and not re.fullmatch(
            r"(cancel(?:led)?|cancle)( this)?( signal)?( guys)?( tp hit before entry)?|"
            r"don'?t enter now|entry ගන්න එපා( කවුරුත්)?", cmd):
        return "conflict", clean
    if kind == "high_risk" and re.search(r"\b(?:exit|close|cancel|activated)\b", cmd):
        return "risk_conflict", clean
    if kind != "other":
        return kind, clean
    for command, variants in {
        "close": ("exit fast", "close now", "close this trade", "close karanna", "වහන්න"),
        "at_entry": ("close at entry", "close this trade at entry"),
        "be": ("be", "be all entries", "move sl to entry", "please move sl to entry", "be karanna",
               "be all entries now", "move stop loss to entry", "break even", "move sl to be"),
    }.items():
        if cmd in variants:
            return "manage", command
    stop = re.fullmatch(r"(?:(?:move|change) )?(?:sl|stop loss)(?: to)?\s*:?\s*(\d+(?:\.\d+)?)", cmd)
    if stop:
        return "manage", "sl " + stop[1]
    return "other", clean


class Replay:
    def __init__(self, messages, *, mode="message", ticks=(), manifest=None, clock=None,
                 start=None, provenance="historical", lot="0.01"):
        if mode not in ("message", "market", "full"):
            raise ValueError("Unknown replay mode")
        self.mode, self.provenance = mode, provenance
        self.clock = clock or VirtualClock()
        self.book = ReplayLedger(clock=self.clock)
        self.book.holds = set()
        self.book.global_hold = False
        self.db = self.book.db
        self.db.executescript("""
            CREATE TABLE replay_log(seq INTEGER PRIMARY KEY, utc TEXT, source_row INTEGER,
                                    kind TEXT, outcome TEXT, payload TEXT);
            CREATE TABLE owner_review(seq INTEGER PRIMARY KEY, reason TEXT, suggestion TEXT);
        """)
        ticks = list(ticks) if mode != "message" else []
        self.market = Market(self.book, self.clock, manifest or {}, lot)
        self.market.trusted &= bool(ticks)
        if provenance != "synthetic":
            self.market.trusted &= (manifest or {}).get("ticks_sha256") == tick_digest(ticks)
        self.book.market = None if mode == "message" else self.market
        self.counts = Counter()
        self.ids = {}
        self.last_content = {}
        self.chat = None
        self.cursor = 0
        stream = list(messages)
        if mode != "message":
            stream.extend(ticks)
        self.stream = sorted((e for e in stream if start is None or e.at >= utc(start)),
                             key=lambda e: (e.at, isinstance(e, Event)))
        # A bucket with multiple quotes at identical precision has no known order.
        self.buckets = Counter((e.at, e.pair) for e in self.stream if isinstance(e, Tick))
        self.edit_times = Counter((e.chat, e.mid, e.at) for e in self.stream
                                  if isinstance(e, Event) and e.edit)
        self.digest = hashlib.sha256(repr((mode, provenance, manifest, self.market.lot, self.stream)).encode()).hexdigest()

    def close(self):
        self.db.close()

    def checkpoint(self):
        return {"sha256": self.digest, "processed": self.cursor}

    def restore(self, checkpoint):
        if (self.cursor or not isinstance(checkpoint, dict)
                or checkpoint.get("sha256") != self.digest
                or type(checkpoint.get("processed")) is not int
                or not 0 <= checkpoint["processed"] <= len(self.stream)):
            raise ValueError("Checkpoint does not match inputs")
        for _ in range(checkpoint["processed"]):
            self.step()

    def message(self, e, kind, body, ref_id=None, pair=None):
        c = self.counts
        c["edits" if e.edit else "messages"] += 1
        c[kind] += 1
        if e.metadata.get("reply_hint") and not e.parent:
            c["unknown_reply"] += 1
        if e.authorized is False:
            return "unauthorized"
        if e.authorized is not True or not e.sender or not e.mid or not e.chat:
            return "unknown_identity"
        if self.chat is None:
            self.chat = e.chat
        if e.chat != self.chat or any(e.metadata.get(k) for k in
                ("forwarded_from", "forwarded_from_id", "forwarded", "forward_origin")):
            return "untrusted_source"
        if e.edit and e.mid not in self.ids:
            return "missing_original"
        if not e.edit and e.mid in self.ids:
            return "duplicate"
        if ref_id and e.parent and ref_id != e.parent:
            return "reference_conflict"
        if ref_id and ref_id not in self.ids:
            return "missing_parent"
        if e.parent and e.parent not in self.ids:
            return "missing_parent"
        if e.metadata.get("reply_hint") and not e.parent:
            return "missing_parent"
        mid = self.ids.setdefault(e.mid, self.cursor)
        parent = self.ids.get(ref_id or e.parent)
        ref = self.db.execute("SELECT root FROM events WHERE id=?", (parent,)).fetchone()
        root = ref[0] if ref else None
        if e.edit:
            original = self.db.execute("SELECT root FROM events WHERE id=?", (mid,)).fetchone()
            if self.edit_times[e.chat, e.mid, e.at] > 1:
                self.last_content.pop(mid, None)
                if original and original[0]:
                    self.book.holds.add(original[0])
                    if original[0] in self.market.positions:
                        self.market.uncertain.add(original[0])
                else:
                    self.book.global_hold = True
                return "edit_review"
            if self.last_content.get(mid) == (e.sender, e.parent, hashlib.sha256(e.text.encode()).digest()):
                return "unchanged_edit"
            self.last_content[mid] = (e.sender, e.parent, hashlib.sha256(e.text.encode()).digest())
            if original and original[0] in self.market.positions:
                self.market.uncertain.add(original[0])
            if kind in ("conflict", "risk_conflict"):
                body = "REVIEW"
            changed = self.book.receive(mid, body, revision=int(e.at.timestamp()*1000000), sent_at=e.at)
            if original and original[0] in self.market.uncertain:
                return "edit_review"
            return changed
        self.last_content[mid] = (e.sender, e.parent, hashlib.sha256(e.text.encode()).digest())
        if pair:
            if kind == "high_risk":
                latest = self.db.execute("SELECT root,signature FROM setups ORDER BY root DESC LIMIT 1").fetchone()
                if parent is None and (not latest or json.loads(latest[1])[0] != pair):
                    self.book.global_hold = True
                    return "reference_conflict"
                if parent is None:
                    parent = root = latest[0]
                matches = matching_roots(self.db, pair, "blocked")
            else:
                matches = matching_roots(self.db, pair, kind)
            if parent is not None:
                if root not in matches:
                    return "reference_conflict"
            elif len(matches) == 1:
                parent = root = matches[0]
                c["symbol_links"] += 1
            else:
                if kind == "blocked":
                    self.book.holds.update(matches)
                self.market.uncertain.update(r for r in matches if r in self.market.positions)
                return "ambiguous_target"
        if ref_id and not root:
            return "reference_conflict"
        if kind == "manage" and not root:
            if not parent:
                self.market.uncertain.update(self.market.positions)
            return "ambiguous_target"
        if (kind == "manage" and (self.mode == "message" or self.market.validate_only)
                and self.book.state(root) == "activation_seen"):
            self.book.receive(mid, "", parent, sent_at=e.at)
            return "instruction_linked"
        if kind == "conflict":
            if root:
                self.book.holds.add(root)
                if root in self.market.positions:
                    self.market.uncertain.add(root)
            else:
                self.book.global_hold = True
        if kind == "risk_conflict":
            self.book.receive(mid, "HIGH RISK", parent, sent_at=e.at)
            return "review"
        if kind == "reactivate" and root and self.book.state(root) == "cancelled":
            with self.db:
                self.db.execute("UPDATE setups SET state='waiting' WHERE root=?", (root,))
            outcome = "reactivated"
        elif kind in ("manage", "reactivate", "conflict", "other", "result", "price_review", "review","chatter"):
            outcome = {"result": "announcement", "chatter": "informational", "price_review": "invalid"}.get(kind, "review")
            if kind == "manage" and root and self.mode != "message":
                outcome = self.market.manage(root, body)
        elif kind == "blocked" and root in self.market.positions:
            outcome = self.market.manage(root, "cancel")
        else:
            outcome = self.book.receive(mid, body, parent, sent_at=e.at)
            if kind == "activation" and outcome == "review":
                c["unmatched"] += 1
            return outcome
        # Retain the reply chain without passing an uncertain command to the parser.
        self.book.receive(mid, "", parent, sent_at=e.at)
        return outcome

    def step(self):
        if self.cursor == len(self.stream):
            return None
        event = self.stream[self.cursor]
        return self.process_event(event)

    def process_event(self, event, *, keep_payload=True):
        self.clock.advance(event.at)
        self.cursor += 1
        if isinstance(event, Tick):
            kind, row, payload = "tick", None, event.row
            if self.buckets[event.at, event.pair] > 1:
                self.market.last.pop(event.pair, None)
                self.market.invalidate(event.pair)
                outcome = "uncertain_sequence"
            else:
                outcome = self.market.update(event)
        else:
            kind, body = classify(event.text)
            ref_id = pair = None
            if not event.edit:
                reference, symbol, instruction = scope(event.text.strip())
                if reference or symbol:
                    candidate, normalized = classify(instruction)
                    if candidate in ("manage", "blocked") or (
                            candidate == "activation" and normalized == "ACTIVATED" and reference):
                        ref_id, pair, kind, body = reference, symbol, candidate, normalized
                    elif candidate == "high_risk" and (reference or symbol):
                        ref_id, pair, kind, body = reference, symbol, candidate, normalized
                    elif reference and not symbol and candidate == "reactivate":
                        ref_id, kind, body = reference, candidate, normalized
            row, payload = event.row, event.metadata
            outcome = self.message(event, kind, body, ref_id, pair)
        self.counts["out_"+outcome] += 1
        with self.db:
            self.db.execute("INSERT INTO replay_log VALUES (?,?,?,?,?,?)",
                            (self.cursor, event.at.isoformat(), row, kind, outcome,
                             json.dumps(payload) if keep_payload else None))
            if outcome in {"unknown_identity", "untrusted_source", "review", "edit_review", "missing_parent",
                           "ambiguous_target", "reference_conflict",
                           "missing_original", "unresolved_block", "invalid", "uncertain_sequence",
                           "unverifiable", "unverified_market"} or kind in ("review", "price_review", "conflict"):
                tip = (suggest(event.text) if outcome in ("review", "missing_original")
                       and kind in ("other", "review") else None)
                self.db.execute("INSERT INTO owner_review VALUES (?,?,?)", (self.cursor, outcome, tip))
                if tip:
                    self.counts["advisory_suggestions"] += 1
        return outcome

    def run(self, speed=0):
        if not math.isfinite(speed) or speed < 0:
            raise ValueError("Negative speed")
        while self.cursor < len(self.stream):
            if speed and self.clock.now:
                time.sleep((self.stream[self.cursor].at-self.clock.now).total_seconds()/speed)
            self.step()
        return self.report()

    def report(self, queue_limit=None):
        c, m = self.counts, self.market
        outcomes = Counter(r["result"] for r in m.results)
        review = [dict(row=r, utc=t, reason=s, category=k, suggestion=tip) for r,t,s,k,tip in self.db.execute(
            "SELECT source_row,utc,reason,kind,suggestion FROM owner_review JOIN replay_log USING(seq) ORDER BY owner_review.seq DESC LIMIT ?",
            (queue_limit if queue_limit is not None else -1,))]
        review.reverse()
        reasons = dict(self.db.execute("SELECT reason,count(*) FROM owner_review GROUP BY reason"))
        return dict(mode=self.mode, provenance=self.provenance, messages=c["messages"], edits=c["edits"],
                    review_reasons=dict(reasons), advisory_suggestions=c["advisory_suggestions"],
                    instructions_linked=c["out_instruction_linked"], symbol_links=c["symbol_links"],
                    informational=c["out_informational"],
                    processed_events=self.cursor, unique_waiting_roots=len(list(self.db.execute("SELECT root FROM setups"))),
                    market_verified_by_manifest=self.market.trusted,
                    signals_detected=c["waiting"]+c["activation"], waiting=c["waiting"], activation_messages=c["activation"],
                    matched_activations=c["out_activation_seen"]+c["out_open"], cancellations=c["blocked"],
                    high_risk=c["high_risk"]+c["risk_conflict"], missed_entries=c["out_skip_missed"], invalid=c["price_review"],
                    duplicates=c["out_duplicate"], blocked_or_duplicate=c["out_blocked_or_duplicate"],
                    unauthorized=c["out_unauthorized"], unknown_identity=c["out_unknown_identity"],
                    ambiguous=c["conflict"]+c["risk_conflict"]+c["review"]+c["other"], owner_review=sum(reasons.values()), queue=review,
                    reply_without_id=c["unknown_reply"],
                    parser_errors=c["review"]+c["price_review"], context_errors=c["out_missing_parent"]+c["out_missing_original"]+c["unmatched"],
                    announcements=c["result"], simulated_trades=c["out_open"], wins=outcomes["win"], losses=outcomes["loss"],
                    break_even=outcomes["break_even"], daily_locks=sum(r["lock"] for r in m.results),
                    starting_usd="100", peak_exposure_usd=str(m.max_exposure) if c["out_open"] else None,
                    closed_balance_drawdown_usd=str(m.drawdown) if m.results and not m.uncertain else None,
                    lot=str(m.lot), fills=m.fills.copy(),
                    **{f"tp{n}":sum(f["reason"]==f"tp{n}" for f in m.fills) for n in range(1,5)},
                    hypothetical_hits={str(n):sum(n in p["hits"] for p in m.follow.values())
                                       if m.follow else None for n in (2,3)},
                    unverifiable=self.db.execute("""SELECT count(*) FROM replay_log
                        WHERE kind='activation' AND outcome IN ('activation_seen','unverifiable','unknown_identity',
                        'missing_parent','review','missing_original','untrusted_source')""").fetchone()[0]+len(m.positions),
                    uncertain_open=len(m.uncertain), outcomes_supported=bool(m.results),
                    results=m.results, counters=dict(c))


def tick_digest(ticks):
    data = json.dumps([t.row for t in ticks], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("messages")
    cli.add_argument("--zone")
    cli.add_argument("--mode", choices=("message", "market", "full"), default="message")
    cli.add_argument("--ticks")
    cli.add_argument("--manifest")
    cli.add_argument("--start")
    cli.add_argument("--resume")
    cli.add_argument("--checkpoint-out")
    cli.add_argument("--speed", type=float, default=0)
    cli.add_argument("--lot", default="0.01", help="Volume per simulated position (default 0.01)")
    cli.add_argument("--step", action="store_true")
    cli.add_argument("--synthetic", action="store_true")
    cli.add_argument("--report")
    args = cli.parse_args()
    market = args.mode != "message"
    ticks = [Tick.read(r) for r in records(args.ticks)] if market and args.ticks else []
    if ticks:
        print("Canonical tick SHA256", tick_digest(ticks))
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8")) if market and args.manifest else {}
    sim = Replay(load(args.messages, args.zone), mode=args.mode, ticks=ticks, manifest=manifest,
                 provenance="synthetic" if args.synthetic else "historical", lot=args.lot,
                 start=instant(args.start) if args.start else None)
    try:
        if args.resume:
            sim.restore(json.loads(Path(args.resume).read_text(encoding="utf-8")))
        if args.step:
            while sim.cursor < len(sim.stream) and input("Enter: next, q: stop > ") != "q":
                print(sim.step(), sim.clock.now.isoformat())
            report = sim.report()
        else:
            report = sim.run(args.speed)
        if args.checkpoint_out:
            with Path(args.checkpoint_out).open("x", encoding="utf-8") as f:
                json.dump(sim.checkpoint(), f)
        if args.report:
            with Path(args.report).open("x", encoding="utf-8") as f:
                json.dump(report, f, indent=2)
        print(json.dumps({k:v for k,v in report.items() if k not in ("queue","results","fills")}, indent=2))
    finally:
        sim.close()


if __name__ == "__main__":
    main()
