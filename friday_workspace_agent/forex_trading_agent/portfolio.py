"""Ticket-scoped offline positions. All writes run in the ledger transaction."""
from dataclasses import dataclass
from decimal import Decimal as D
import json

if __package__:
    from .position import Position
    from .preview import plan
else:
    from position import Position
    from preview import plan


@dataclass(frozen=True)
class DemoFill:
    ticket: int
    lot: D
    minimum: D
    step: D
    tick_size: D
    tick_loss: D  # account currency per tick per full lot
    currency: str


SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    ticket TEXT PRIMARY KEY, root INTEGER UNIQUE NOT NULL, symbol TEXT,
    entry TEXT, stop TEXT, legs TEXT, targets TEXT, tick_size TEXT,
    tick_loss TEXT, currency TEXT, exposure TEXT, active INTEGER,
    at_entry INTEGER DEFAULT 0, exit_now INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS exposure_log (
    seq INTEGER PRIMARY KEY, ticket TEXT, reason TEXT, currency TEXT,
    individual TEXT, combined TEXT);
"""


class Portfolio:
    def __init__(self, db):
        self.db = db
        db.executescript(SCHEMA)

    def symbols(self):
        return tuple(r[0] for r in self.db.execute("SELECT symbol FROM positions WHERE active=1"))

    def combined(self):
        return sum((D(r[0]) for r in self.db.execute(
            "SELECT exposure FROM positions WHERE active=1")), D(0))

    def load(self, root, ticket):
        row = self.db.execute(
            "SELECT entry,stop,legs,at_entry,exit_now FROM positions WHERE root=? AND ticket=? AND active=1",
            (root, str(ticket))).fetchone()
        if not row:
            raise ValueError("Unknown, closed or mismatched agent position")
        entry, stop, legs, at_entry, exit_now = row
        return Position(D(entry), D(stop), tuple((n, D(lot)) for n, lot in json.loads(legs)),
                        bool(at_entry), bool(exit_now))

    def _save(self, ticket, pos, reason):
        ticket = str(ticket)
        size, loss, currency = self.db.execute(
            "SELECT tick_size,tick_loss,currency FROM positions WHERE ticket=?", (ticket,)).fetchone()
        remaining = sum((lot for _, lot in pos.legs), D(0))
        exposure = abs(pos.entry - pos.stop) * remaining * D(loss) / D(size)
        self.db.execute("""UPDATE positions SET stop=?, legs=?, exposure=?, active=?,
                         at_entry=?, exit_now=? WHERE ticket=?""",
                        (str(pos.stop), json.dumps(pos.legs, default=str), str(exposure),
                         bool(pos.legs), pos.exit_at_entry, pos.exit_requested, ticket))
        self.db.execute("""INSERT INTO exposure_log(ticket,reason,currency,individual,combined)
                         VALUES (?,?,?,?,?)""", (ticket, reason, currency, str(exposure), str(self.combined())))

    def _open(self, root, signature, market, fill):
        if type(fill.ticket) is not int or fill.ticket <= 0:
            raise ValueError("Invalid simulated ticket")
        if not fill.currency or any(not x.is_finite() or x <= 0 for x in (fill.tick_size, fill.tick_loss)):
            raise ValueError("Missing exposure inputs")
        if self.db.execute("SELECT 1 FROM positions WHERE currency<>?", (fill.currency,)).fetchone():
            raise ValueError("Mixed account currencies")
        if self.db.execute("SELECT 1 FROM positions WHERE ticket=? UNION ALL SELECT 1 FROM results WHERE ticket=?",
                           (str(fill.ticket), str(fill.ticket))).fetchone():
            return "skip_ticket_reuse"
        _, side, _, _, stop, *targets = signature
        entry = market.ask if side == "BUY" else market.bid
        legs = plan(fill.lot, fill.minimum, fill.step, len(targets))
        pos = Position(entry, D(stop), legs)
        self.db.execute("""INSERT INTO positions(ticket,root,symbol,entry,targets,tick_size,tick_loss,currency)
                         VALUES (?,?,?,?,?,?,?,?)""",
                        (str(fill.ticket), root, market.symbol, str(entry), json.dumps(targets),
                         str(fill.tick_size), str(fill.tick_loss), fill.currency))
        self._save(fill.ticket, pos, "open")
        return "open"

