from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .portfolio import DemoFill
    from .test_risk import AT, MARKET, WAIT, BODY, Ledger
else:
    from portfolio import DemoFill
    from test_risk import AT, MARKET, WAIT, BODY, Ledger


FILL = DemoFill(101, D(".20"), D(".01"), D(".01"), D(".1"), D("1"), "USD")


class OptionB(unittest.TestCase):
    def setUp(self):
        self.book = Ledger()
        self.addCleanup(self.book.db.close)
        self.p = self.book.portfolio
        self.send = self.book.receive

    def open_signal(self, root, market=MARKET, body=WAIT, ticket=None):
        self.assertEqual(self.send(root, body), "waiting")
        return self.send(root+1, "ACTIVATED", root, snapshot=market,
                         fill=replace(FILL, ticket=ticket or root+100))

    def test_independent_same_pair(self):
        self.assertEqual(self.open_signal(1), "open")
        self.assertEqual(self.open_signal(3, body=WAIT.replace("90", "95")), "open")
        self.assertEqual(self.p.combined(), D("38"))
        self.book.manage(1, 101, tp=1)
        self.assertEqual(self.p.load(1, 101).stop, D(102))
        other = self.p.load(3, 103)
        self.assertEqual(other.stop, D(95))
        self.assertEqual(len(other.legs), 3)
        self.assertEqual(self.p.combined(), D("14"))
        self.assertEqual(self.book.manage(1, 101, tp=1), "ignored")
        self.book.closed(103, "loss", AT)
        self.assertEqual(self.book.state(1), "open")
        self.assertEqual(self.p.combined(), 0)
        self.assertEqual([D(r[0]) for r in self.book.db.execute(
            "SELECT combined FROM exposure_log ORDER BY seq")], [24, 38, 14, 0])

    def test_identical_requires_link(self):
        self.send(1, WAIT)
        self.send(2, WAIT)
        self.assertEqual(self.send(3, BODY, snapshot=MARKET, fill=FILL), "review")
        self.assertEqual(self.send(4, BODY, 1, snapshot=MARKET, fill=FILL), "open")
        self.assertEqual(self.send(5, BODY, 1, snapshot=MARKET, fill=replace(FILL, ticket=200)),
                         "blocked_or_duplicate")
        self.assertEqual(self.send(6, BODY, 2, snapshot=MARKET, fill=replace(FILL, ticket=200)), "open")

    def test_manual_excluded_and_capacity_permanent(self):
        market = replace(MARKET, manual_symbols=("GOLD", "EURUSD"))
        self.assertEqual(self.open_signal(1, market), "open")
        self.assertEqual(self.open_signal(3, market), "open")
        self.assertEqual(self.open_signal(5, market), "skip_capacity")
        self.book.closed(101, "win", AT)
        self.assertEqual(self.send(7, "ACTIVATED", 5, snapshot=market, fill=FILL), "blocked_or_duplicate")

    def test_netting(self):
        net = replace(MARKET, margin_mode="netting")
        self.assertEqual(self.open_signal(1, net), "open")
        self.assertEqual(self.open_signal(3, net), "skip_netting_conflict")
        self.assertEqual(self.open_signal(5, replace(MARKET, margin_mode="unknown")), "skip_unknown_mode")

    def test_manual_netting(self):
        net = replace(MARKET, margin_mode="netting", manual_symbols=("XAUUSD",))
        self.assertEqual(self.open_signal(1, net), "skip_netting_conflict")

    def test_ticket_guard(self):
        self.open_signal(1)
        self.assertEqual(self.open_signal(3, ticket=101), "skip_ticket_reuse")
        with self.assertRaises(ValueError):
            self.book.manage(3, 101, tp=1)

    def test_edits(self):
        self.send(1, WAIT)
        updated = WAIT.replace("90", "95")
        self.assertEqual(self.send(1, updated, revision=2), "updated")
        self.assertEqual(self.send(1, WAIT, revision=1), "duplicate")
        self.assertEqual(self.send(2, BODY, 1, snapshot=MARKET, fill=FILL), "review")
        self.assertEqual(self.send(3, "ACTIVATED", 1, snapshot=MARKET, fill=FILL), "open")
        self.assertEqual(self.send(1, WAIT, revision=3), "updated")
        self.assertEqual(self.p.load(1, 101).stop, 95)
        self.assertEqual(self.send(4, BODY, 1, snapshot=MARKET, fill=FILL), "blocked_or_duplicate")

    def test_restart(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "offline.db"
            book = Ledger(path)
            try:
                book.receive(1, WAIT)
                book.receive(2, BODY, 1, snapshot=MARKET, fill=FILL)
            finally:
                book.db.close()
            book = Ledger(path)
            try:
                self.assertEqual(book.portfolio.combined(), 24)
                self.assertEqual(book.receive(3, BODY, 1, snapshot=MARKET, fill=FILL), "blocked_or_duplicate")
            finally:
                book.db.close()

    def test_mixed_currency_rolls_back(self):
        self.open_signal(1)
        self.send(3, WAIT)
        with self.assertRaises(ValueError):
            self.send(4, "ACTIVATED", 3, snapshot=MARKET,
                      fill=replace(FILL, ticket=103, currency="EUR"))
        self.assertEqual(self.p.combined(), 24)
        self.assertEqual(self.book.state(3), "waiting")

    def test_sell_does_not_offset_buy(self):
        self.open_signal(1)
        sell = (WAIT.replace("BUY", "SELL").replace("90", "110")
                .replace("105", "99").replace("TP 2: 110", "TP 2: 95").replace("115", "91"))
        self.assertEqual(self.open_signal(3, body=sell), "open")
        self.assertEqual(self.p.combined(), 42)
        self.book.manage(3, 103, command="MOVE SL TO ENTRY", verified_admin=True)
        self.assertEqual(self.p.combined(), 24)
        self.assertEqual(self.p.load(1, 101).stop, 90)

