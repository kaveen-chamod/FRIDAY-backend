"""In-memory simulation for one already matched demo position."""
from dataclasses import dataclass
from decimal import Decimal
import re


@dataclass
class Position:
    entry: Decimal
    stop: Decimal
    legs: tuple[tuple[int, Decimal], ...]
    exit_at_entry: bool = False
    exit_requested: bool = False

    def confirmed_fill(self, tp):
        """Only consume a verified full leg fill, never a channel's TP claim."""
        if not self.legs or self.legs[0][0] != tp:
            return Decimal(0)
        (_, volume), *remaining = self.legs
        self.legs = tuple(remaining)
        if tp == 1 and remaining:
            self.stop = self.entry
        return volume

    def instruction(self, text, *, verified_admin=False, matched=False):
        if not self.legs or not verified_admin or not matched:
            return "review"
        command = re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip()
        if command in {"BE ALL ENTRIES", "PLEASE MOVE SL TO ENTRY", "MOVE SL TO ENTRY"}:
            self.stop = self.entry
            return "break_even"
        if command in {"CLOSE AT ENTRY", "CLOSE THIS TRADE AT ENTRY"}:
            self.exit_at_entry = True
            return "exit_at_entry_requested"
        if command in {"EXIT FAST", "CLOSE NOW", "SCALP ENTRY TAKE PRFOIT AND EXIT FAST",
                       "SCALP ENTRY TAKE PROFIT AND EXIT FAST"}:
            self.exit_requested = True
            return "exit_requested"
        return "review"

