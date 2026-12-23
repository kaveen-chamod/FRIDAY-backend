from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
import unittest

if __package__:
    from .time_manager import Evidence, TimeManager
    from .risk import Snapshot
    from .test_ledger import Ledger, WAIT, BODY
else:
    from time_manager import Evidence, TimeManager
    from risk import Snapshot
    from test_ledger import Ledger, WAIT, BODY

AT = datetime.fromisoformat("2026-12-15T18:29:59+00:00")
CLOCK = TimeManager("fixture", Evidence("fixture", 0, AT, AT + timedelta(minutes=1), 0, "simulated UTC"))
QUOTE = CLOCK.observe("GOLD#", int(AT.timestamp()), int(AT.timestamp())*1000, AT, session_open=True)
MARKET = Snapshot(AT, "GOLD#", D("101"), D("102"), frozenset({"GOLD#", "GOLD"}),
                  {"XAUUSD": "GOLD#"}, (), True, "hedging", quote=QUOTE)


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.book = Ledger()
        self.addCleanup(self.book.db.close)
        self.book.receive(1, WAIT)

    def test_results(self):
        close = self.book.closed
        close("a", "loss", AT)
        close("b", "loss", AT)
        self.assertEqual(close("b", "loss", AT), (2, False))
        self.assertEqual(close("c", "break_even", AT), (2, False))
        self.assertEqual(close("d", "win", AT), (0, False))

    def test_lock(self):
        for ticket in "abc":
            self.book.closed(ticket, "loss", AT)
        self.assertEqual(self.book.daily(AT), (3, True))
        self.assertEqual(self.book.closed("d", "win", AT), (0, True))
        self.assertEqual(self.book.receive(2, BODY, snapshot=MARKET), "skip_daily_lock")
        self.assertEqual(self.book.daily(AT + timedelta(seconds=1)), (0, False))

    def test_missed(self):
        market = replace(MARKET, ask=D("102.01"))
        self.assertEqual(self.book.receive(2, BODY, snapshot=market), "skip_missed")
        self.assertEqual(self.book.receive(3, BODY, snapshot=MARKET), "blocked_or_duplicate")

    def test_capacity(self):
        market = replace(MARKET, open_symbols=("EURUSD", "EURJPY"))
        self.assertEqual(self.book.receive(2, "ACTIVATED", 1, snapshot=market), "skip_capacity")
        self.assertEqual(self.book.receive(3, BODY, snapshot=MARKET), "blocked_or_duplicate")

    def test_symbols(self):
        sig = ["XAUUSD", "BUY", "100", "102"]
        self.assertEqual(MARKET.check(sig, False), "activation_seen")
        for name in ("GOLD", "XAUUSD", "GOLD#"):
            same = replace(MARKET, open_symbols=(name,))
            self.assertEqual(same.check(sig, False), "activation_seen")
            self.assertEqual(replace(same, margin_mode="netting").check(sig, False), "skip_netting_conflict")
        self.assertEqual(replace(MARKET, visible=set()).check(sig, False), "skip_symbol")
        self.assertEqual(replace(MARKET, symbol="GOLD").check(sig, False), "skip_symbol")
        self.assertEqual(replace(MARKET, demo=False).check(sig, False), "skip_account")
        self.assertEqual(replace(MARKET, at=AT + timedelta(days=4)).check(sig, False), "skip_weekend")

