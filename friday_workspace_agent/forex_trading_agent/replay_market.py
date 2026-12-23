"""Local ordered bid/ask replay. Only the in-memory Ledger can hold positions."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal as D

if __package__:
    from .preview import plan
    from .portfolio import DemoFill
    from .risk import Snapshot, canonical
    from .time_manager import Evidence, TimeManager
    from .history_import import instant
else:
    from preview import plan
    from portfolio import DemoFill
    from risk import Snapshot, canonical
    from time_manager import Evidence, TimeManager
    from history_import import instant

DEFAULT_LOT = D("0.01")


@dataclass(frozen=True)
class Tick:
    at: datetime
    pair: str
    row: dict

    @classmethod
    def read(cls, row):
        return cls(instant(row["timestamp"]), canonical(row["symbol"]), row)


class Market:
    def __init__(self, book, clock, manifest, lot=DEFAULT_LOT):
        self.lot = D(str(lot))
        self.validate_only = False
        if not self.lot.is_finite() or self.lot < DEFAULT_LOT:
            raise ValueError("Replay lot must be finite and at least 0.01")
        self.fills = []
        self.book, self.clock = book, clock
        self.rules = manifest.get("symbols", {})
        self.source = manifest.get("evidence")
        self.trusted = (manifest.get("verified_utc") is True and bool(self.source)
                        and manifest.get("ordered_complete_ticks") is True)
        self.last, self.positions, self.uncertain = {}, {}, set()
        self.balance = self.peak = D(100)
        self.drawdown = self.max_exposure = D(0)
        self.results = []
        self.follow = {}

    def update(self, tick):
        pair, row = tick.pair, tick.row
        prev = self.last.pop(pair, None)
        rule = self.rules.get(pair)
        if (not self.trusted or not rule or row.get("ambiguous") or row.get("gap")
                or "bid" not in row or "ask" not in row or "high" in row or "low" in row):
            self.invalidate(pair)
            return "unverified_market"
        bid, ask = D(str(row["bid"])), D(str(row["ask"]))
        if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask):
            self.invalidate(pair)
            return "bad_quote"
        if prev and (tick.at <= prev.at or (tick.at-prev.at).total_seconds() > rule["max_gap_s"]):
            self.invalidate(pair)
            return "uncertain_sequence"
        name = rule["broker"]
        # Only externally attested, already UTC events enter this path.
        evidence = Evidence("offline", 0, tick.at, tick.at+timedelta(seconds=6), 0, self.source)
        ms = int(tick.at.timestamp())*1000 + tick.at.microsecond//1000
        q = TimeManager("offline", evidence, self.clock.elapsed).observe(
            name, ms//1000, ms, tick.at, session_open=row.get("session_open") is True)
        if q.flags:
            self.invalidate(pair)
            return "session_unavailable"
        self.last[pair] = Snapshot(tick.at, name, bid, ask, frozenset([name]), {pair:name},
                                   (), True, "hedging", quote=q)
        return self.mark(pair,bid,ask)

    def mark(self, pair, bid, ask):
        """Apply a validated market observation to the virtual book only."""
        for root, p in list(self.positions.items()):
            if p["pair"] != pair or root in self.uncertain:
                continue
            pos = self.book.portfolio.load(root, root)
            sign = p["sign"]
            price = bid if sign == 1 else ask
            if sign*(price-pos.stop) <= 0:
                self.close(root, price, "sl")
            elif pos.exit_at_entry and sign*(price-pos.entry) >= 0:
                self.close(root, price, "exit_at_entry")
            else:
                # A single tick can cross several ordered targets.
                for number, volume in pos.legs:
                    target = p["tp"][number-1]
                    if sign*(price-target) < 0:
                        break
                    if self.lot == DEFAULT_LOT:
                        self.follow[root] = dict(p, hits=set(), stop=pos.stop)
                    self.book.manage(root, root, tp=number)
                    self._realize(root, target, f"tp{number}", volume)
        for p in self.follow.values():
            if p["pair"] != pair or p.get("done"):
                continue
            price = bid if p["sign"] == 1 else ask
            if p["sign"]*(price-p["stop"]) <= 0:
                p["done"] = True
            else:
                for n, target in enumerate(p["tp"][1:3], 2):
                    if p["sign"]*(price-target) >= 0:
                        p["hits"].add(n)
        return "tick"

    def invalidate(self, pair):
        self.uncertain.update(k for k, p in self.positions.items() if p["pair"] == pair)
        for p in self.follow.values():
            if p["pair"] == pair:
                p["done"] = True

    def fresh(self, pair):
        snap = self.last.get(pair)
        return snap if snap and snap.quote.valid_at(self.clock.now) else None

    def entry(self, root, signature, activate):
        from dataclasses import replace
        pair, side, lo, hi, sl, *targets = signature
        snap = self.fresh(pair)
        if not snap or self.uncertain:
            return "unverifiable"
        rule = self.rules[pair]
        if (self.clock.now-snap.at).total_seconds() > rule["max_gap_s"]:
            return "unverifiable"
        if snap.ask-snap.bid > D(str(rule["max_spread"])):
            return "skip_spread"
        if rule.get("visible") is not True or rule.get("approved") is not True:
            return "skip_symbol"
        minimum, step, maximum, size, value, fees = (D(str(rule[k])) for k in
            ("minimum", "step", "maximum", "tick_size", "usd_per_tick_lot", "round_trip_usd"))
        loss_value = D(str(rule.get("usd_per_tick_loss", value)))
        if not all(v.is_finite() and v>0 for v in (value,loss_value)):
            return "skip_contract"
        if not (0 < minimum <= self.lot <= maximum and step > 0 and size > 0 and fees >= 0):
            return "skip_contract"
        try:
            legs = plan(self.lot, minimum, step, len(targets))
        except ValueError:
            return "skip_lot_plan"
        sign = 1 if side == "BUY" else -1
        if any(D(price) % size for price in (lo, hi, sl, *(targets[n-1] for n, _ in legs))):
            return "skip_contract"
        if sign*((snap.bid if sign == 1 else snap.ask)-D(sl)) <= 0:
            return "skip_stop"
        if self.validate_only:
            # Consume this activation without reserving a simulated ticket.
            return activate(root, replace(snap, at=self.clock.now), None)
        fill = DemoFill(root, self.lot, minimum, step, size, loss_value, "USD")
        result = activate(root, replace(snap, at=self.clock.now), fill)
        if result == "open":
            self.positions[root] = dict(pair=pair, sign=sign, tp=list(map(D, targets)),
                                        size=size, value=value, loss_value=loss_value, fees=fees, remaining=self.lot,
                                        entry=self.book.portfolio.load(root, root).entry, net=D(0))
            self.max_exposure = max(self.max_exposure, self.book.portfolio.combined())
        return result

    def close(self, root, price, reason):
        self._realize(root, price, reason, self.positions[root]["remaining"])

    @staticmethod
    def gross(p, price, volume):
        move = (price-p["entry"])*p["sign"]
        tick = p.get("loss_value",p["value"]) if move<0 else p["value"]
        return move*volume*tick/p["size"]

    def _realize(self, root, price, reason, volume):
        p = self.positions[root]
        at = self.clock.now
        fee = p["fees"] * volume / DEFAULT_LOT
        delta = self.gross(p,price,volume)-fee
        p["remaining"] -= volume
        p["net"] += delta
        self.balance += delta
        self.peak = max(self.peak, self.balance)
        self.drawdown = max(self.drawdown, self.peak-self.balance)
        self.fills.append(dict(root=root, utc=at.isoformat(), reason=reason, price=str(price),
                               volume=str(volume), remaining=str(p["remaining"]), net=str(delta)))
        if p["remaining"]:
            return
        # A partial exit never changes the consecutive-loss counter.
        del self.positions[root]
        net = p["net"]
        result = "win" if net > 0 else "loss" if net < 0 else "break_even"
        locked = self.book.daily(at)[1]
        new_lock = self.book.closed(root, result, at)[1] and not locked
        self.results.append(dict(root=root, utc=at.isoformat(), result=result, reason=reason,
                                 net=str(net), lock=new_lock))

    def manage(self, root, command):
        if root not in self.positions or root in self.uncertain:
            return "review"
        p = self.positions[root]
        snap = self.fresh(p["pair"])
        if not snap or (self.clock.now-snap.at).total_seconds() > self.rules[p["pair"]]["max_gap_s"]:
            self.uncertain.add(root)
            return "unverifiable"
        price = snap.bid if p["sign"] == 1 else snap.ask
        if command in ("cancel", "close"):
            self.close(root, price, command)
            return "closed"
        pos = self.book.portfolio.load(root, root)
        if command == "at_entry":
            return self.book.manage(root, root, command="close at entry", verified_admin=True)
        stop = pos.entry if command == "be" else D(command.split()[1])
        if (stop <= 0 or p["sign"]*(price-stop) <= 0 or stop % p["size"]
                or p["sign"]*(stop-pos.entry) > 0):
            return "review"
        pos.stop = stop
        with self.book.db:
            self.book.portfolio._save(root, pos, "stop_update")
        self.max_exposure = max(self.max_exposure, self.book.portfolio.combined())
        return "stop_update"

