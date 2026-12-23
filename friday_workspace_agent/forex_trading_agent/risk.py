"""Offline activation checks using a supplied demo market snapshot."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
if __package__:
    from .time_manager import QuoteTime, local_time
else:
    from time_manager import QuoteTime, local_time


@dataclass(frozen=True)
class Snapshot:
    at: datetime
    symbol: str
    bid: Decimal
    ask: Decimal
    visible: frozenset[str]
    approved: dict[str, str]  # canonical pair -> exact broker name
    open_symbols: tuple[str, ...]  # agent-only, one per position
    demo: bool = False
    margin_mode: str = "unknown"
    manual_symbols: tuple[str, ...] = ()
    quote: QuoteTime | None = None

    def check(self, signature, locked):
        pair, side, low, high, *_ = signature
        if self.demo is not True:
            return "skip_account"
        if local_time(self.at).weekday() >= 5:
            return "skip_weekend"
        if locked:
            return "skip_daily_lock"
        if len(self.open_symbols) >= 2:
            return "skip_capacity"
        if not self.symbol or self.approved.get(pair) != self.symbol or self.symbol not in self.visible:
            return "skip_symbol"
        if len(set(self.approved.values())) != len(self.approved):
            return "skip_ambiguous_mapping"
        if self.margin_mode not in ("hedging", "netting"):
            return "skip_unknown_mode"
        if self.margin_mode == "netting":
            for name in self.open_symbols + self.manual_symbols:
                if name == self.symbol or canonical(name) == pair:
                    return "skip_netting_conflict"
        if not self.quote or self.quote.symbol != self.symbol or not self.quote.valid_at(self.at):
            return "skip_unverified_quote"
        if not all(p.is_finite() and p > 0 for p in (self.bid, self.ask)) or self.ask < self.bid:
            return "skip_bad_quote"
        price = self.ask if side == "BUY" else self.bid
        return "activation_seen" if Decimal(low) <= price <= Decimal(high) else "skip_missed"


def canonical(name):
    name = name.upper().replace("/", "")
    return "XAUUSD" if name == "GOLD" else name

