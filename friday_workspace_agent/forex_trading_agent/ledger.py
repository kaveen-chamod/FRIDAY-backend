"""Offline replay only. Inputs must already be scoped to one trusted channel."""
from dataclasses import replace
import json
from datetime import datetime, timezone
if __package__:
    from .time_manager import utc, telegram_utc
else:
    from time_manager import utc, telegram_utc
import re
import sqlite3

if __package__:
    from .portfolio import Portfolio
    from .preview import SOURCE, parse
    from .risk import local_time
else:
    from portfolio import Portfolio
    from preview import SOURCE, parse
    from risk import local_time


def identity(setup):
    return json.dumps([setup.symbol, setup.side, *[str(v.normalize()) for v in
                       (*setup.zone, setup.stop, *setup.targets)]])


class Ledger:
    """One database per replay/channel. IDs must be stable, never line numbers in production."""

    def __init__(self, path=":memory:", *, clock=None):
        self.clock = clock
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS setups (
                root INTEGER PRIMARY KEY, signature TEXT, state TEXT);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, parent INTEGER, root INTEGER, kind TEXT, outcome TEXT);
            CREATE TABLE IF NOT EXISTS results (
                ticket TEXT PRIMARY KEY NOT NULL, day TEXT, losses INTEGER, locked INTEGER);
            CREATE TABLE IF NOT EXISTS revisions (
                mid INTEGER, version INTEGER, root INTEGER, signature TEXT, outcome TEXT,
                PRIMARY KEY(mid,version));
            CREATE TABLE IF NOT EXISTS time_audit (
                mid INTEGER, revision INTEGER, received_utc TEXT, telegram_utc TEXT,
                original_telegram TEXT, quote_json TEXT, PRIMARY KEY(mid,revision));
            CREATE TABLE IF NOT EXISTS close_times (ticket TEXT PRIMARY KEY, closed_utc TEXT);
        """)
        self.portfolio = Portfolio(self.db)
        # Original offline ledgers keyed identical prices as a single signal.
        if self.db.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                              AND name='setups' AND sql LIKE '%signature TEXT UNIQUE%'""").fetchone():
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("ALTER TABLE setups RENAME TO old_setups")
                self.db.execute("CREATE TABLE setups(root INTEGER PRIMARY KEY, signature TEXT, state TEXT)")
                self.db.execute("INSERT INTO setups SELECT root,signature,state FROM old_setups")
                self.db.execute("DROP TABLE old_setups")

    def daily(self, at):
        day = local_time(at).date().isoformat()
        row = self.db.execute(
            "SELECT losses, locked FROM results WHERE day=? ORDER BY rowid DESC LIMIT 1",
            (day,)).fetchone()
        return (row[0], bool(row[1])) if row else (0, False)

    def closed(self, ticket, result, at):
        """One chronological final result per position, never a partial fill."""
        if result not in ("win", "loss", "break_even") or not ticket:
            raise ValueError("Expected unique ticket and final result")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT root,active FROM positions WHERE ticket=?", (str(ticket),)).fetchone()
            if row and row[1]:
                pos = self.portfolio.load(row[0], ticket)
                pos.legs = ()
                self.portfolio._save(ticket, pos, result)
                self.db.execute("UPDATE setups SET state='closed' WHERE root=?", (row[0],))
            count, locked = self.daily(at)
            self.db.execute("INSERT OR IGNORE INTO close_times VALUES (?,?)", (str(ticket), utc(at).isoformat()))
            count = 0 if result == "win" else count + int(result == "loss")
            self.db.execute("INSERT OR IGNORE INTO results VALUES (?,?,?,?)",
                            (ticket, local_time(at).date().isoformat(), count, locked or count >= 3))
            return self.daily(at)

    def state(self, root):
        row = self.db.execute("SELECT state FROM setups WHERE root=?", (root,)).fetchone()
        return row[0] if row else None

    def receive(self, mid, body, parent=None, *, snapshot=None, fill=None, revision=0, sent_at=None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            received = utc(snapshot.at) if snapshot else (
                utc(self.clock.now) if self.clock else datetime.now(timezone.utc))
            timing = None
            if snapshot:
                timing = snapshot.quote.audit() if snapshot.quote else {"diagnostics": ["missing_quote"]}
            self.db.execute("INSERT OR IGNORE INTO time_audit VALUES (?,?,?,?,?,?)",
                            (mid, revision, received.isoformat(),
                             telegram_utc(sent_at).isoformat() if sent_at else None,
                             sent_at.isoformat() if sent_at else None, json.dumps(timing)))
            if revision:
                return self._edit(mid, body, revision)
            if fill is not None and snapshot is None:
                raise ValueError("A simulated fill requires a demo snapshot")
            if self.db.execute("SELECT 1 FROM events WHERE id=?", (mid,)).fetchone():
                return "duplicate"
            link = self.db.execute("SELECT root FROM events WHERE id=?", (parent,)).fetchone()
            root = link[0] if link else None
            kind, setup = parse(SOURCE, body)
            outcome = "review"
            if setup:
                key = identity(setup)
                if kind == "waiting" and parent is None:
                    root = mid
                    self.db.execute("INSERT INTO setups VALUES (?, ?, 'waiting')", (mid, key))
                    outcome = "waiting"
                elif kind == "activation":
                    if parent is None:
                        matches = self.db.execute("SELECT root FROM setups WHERE signature=?", (key,)).fetchall()
                        root = matches[0][0] if len(matches) == 1 else None
                    if self.db.execute("SELECT 1 FROM setups WHERE root=? AND signature=?", (root, key)).fetchone():
                        outcome = self._activate(root, snapshot, fill)
                    else:
                        root = None
            elif kind in ("blocked", "high_risk"):
                if kind == "high_risk" and parent is None:
                    latest = self.db.execute(
                        "SELECT root FROM events WHERE kind='waiting' AND id < ? ORDER BY id DESC LIMIT 1",
                        (mid,),
                    ).fetchone()
                    root = latest[0] if latest else None
                if root is not None:
                    outcome = "cancelled" if kind == "blocked" else "high_risk"
                    self.db.execute("UPDATE setups SET state=? WHERE root=? AND state='waiting'", (outcome, root))
                else:
                    outcome = "review" if kind == "high_risk" else "unresolved_block"
            elif root is not None and re.fullmatch(r"ACTIVATED[!. ]*", body.strip(), re.I):
                outcome = self._activate(root, snapshot, fill)
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,?)", (mid, parent, root, kind, outcome))
            return outcome

    def _edit(self, mid, body, version):
        event = self.db.execute("SELECT root,kind FROM events WHERE id=?", (mid,)).fetchone()
        if not event or event[0] is None or version <= 0:
            return "review"
        root, original = event
        if self.db.execute("SELECT 1 FROM revisions WHERE mid=? AND version>=?", (mid, version)).fetchone():
            return "duplicate"
        kind, setup = parse(SOURCE, body)
        key = identity(setup) if setup else None
        outcome = "edit_review"
        state = self.state(root)
        if setup and original in ("waiting", "activation"):
            self.db.execute("UPDATE setups SET signature=? WHERE root=?", (key, root))
            outcome = "updated"
        if state == "waiting" and not (kind == "waiting" and original == "waiting"):
            # An edit cannot serve as an independent activation.
            new = kind if kind in ("blocked", "high_risk") else "edit_review"
            self.db.execute("UPDATE setups SET state=? WHERE root=?", (new, root))
            outcome = new
        self.db.execute("INSERT INTO revisions VALUES (?,?,?,?,?)", (mid, version, root, key, outcome))
        return outcome

    def manage(self, root, ticket, *, tp=None, command=None, verified_admin=False):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            pos = self.portfolio.load(root, ticket)
            if tp is not None:
                if not pos.confirmed_fill(tp):
                    return "ignored"
                reason = f"tp{tp}"
            else:
                reason = pos.instruction(command or "", verified_admin=verified_admin, matched=True)
                if reason == "review":
                    return reason
            self.portfolio._save(ticket, pos, reason)
            if not pos.legs:
                self.db.execute("UPDATE setups SET state='closed' WHERE root=?", (root,))
            return reason

    def _activate(self, root, snapshot, fill):
        if self.state(root) != "waiting":
            return "blocked_or_duplicate"
        if self.db.execute("SELECT 1 FROM events WHERE outcome='unresolved_block'").fetchone():
            return "paused"
        outcome = "activation_seen"
        if snapshot is not None:
            signature = self.db.execute("SELECT signature FROM setups WHERE root=?", (root,)).fetchone()[0]
            if fill is not None or self.portfolio.symbols():
                # Local agent tickets are authoritative for this offline account.
                if snapshot.open_symbols:
                    raise ValueError("Supply manual symbols only during portfolio replay")
                snapshot = replace(snapshot, open_symbols=self.portfolio.symbols())
            outcome = snapshot.check(json.loads(signature), self.daily(snapshot.at)[1])
            if outcome == "activation_seen" and fill is not None:
                outcome = self.portfolio._open(root, json.loads(signature), snapshot, fill)
        self.db.execute("UPDATE setups SET state=? WHERE root=?", (outcome, root))
        return outcome

