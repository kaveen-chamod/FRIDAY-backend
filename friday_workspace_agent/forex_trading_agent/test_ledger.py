import unittest
from decimal import Decimal as D

if __package__:
    from .position import Position
    from .preview import plan
    from .ledger import Ledger
    from .test_preview import BODY
else:
    from position import Position
    from preview import plan
    from ledger import Ledger
    from test_preview import BODY

WAIT = BODY.replace("LIMIT ACTIVATED", "LIMIT SETUP").replace("✅ ACTIVATED", "WAITING FOR ENTRY")


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.log = Ledger()
        self.addCleanup(self.log.db.close)

    def test_nested_cancel(self):
        send = self.log.receive
        self.assertEqual(send(1, WAIT), "waiting")
        send(2, WAIT.replace("115", "116"))
        send(3, "hold", 1)
        self.assertEqual(send(4, "cancle this guys", 3), "cancelled")
        self.assertEqual(send(5, BODY), "blocked_or_duplicate")
        self.assertEqual(self.log.state(2), "waiting")

    def test_latest_only(self):
        send = self.log.receive
        send(1, WAIT)
        send(2, WAIT.replace("115", "116"))
        send(3, "high risk")
        self.assertEqual(self.log.state(2), "high_risk")
        self.assertEqual(send(4, BODY), "activation_seen")

    def test_tp4(self):
        step = D("0.01")
        pos = Position(D(102), D(90), plan(D("0.20"), step, step, 4))
        self.assertEqual(pos.confirmed_fill(1), D("0.05"))
        self.assertEqual(pos.stop, pos.entry)
        self.assertEqual(pos.confirmed_fill(2), D("0.12"))
        self.assertEqual(pos.confirmed_fill(3), 0)
        self.assertEqual(pos.confirmed_fill(4), D("0.03"))
        self.assertFalse(pos.legs)

    def test_single_and_admin(self):
        step = D("0.01")
        pos = Position(D(102), D(90), plan(step, step, step, 4))
        self.assertEqual(pos.instruction("EXIT FAST"), "review")
        self.assertFalse(pos.exit_requested)
        trusted = dict(verified_admin=True, matched=True)
        pos.instruction("close at entry ⚠️", **trusted)
        self.assertTrue(pos.exit_at_entry)
        pos.instruction("BE ALL ENTRIES", **trusted)
        self.assertEqual(pos.stop, pos.entry)
        pos.instruction("EXIT FAST", **trusted)
        self.assertTrue(pos.exit_requested)
        self.assertEqual(pos.confirmed_fill(1), step)
        self.assertFalse(pos.legs)

    def test_alias_and_duplicates(self):
        send = self.log.receive
        self.assertEqual(send(1, BODY), "review")
        send(2, WAIT.replace("GOLD", "XAUUSD"))
        self.assertEqual(send(3, BODY), "activation_seen")
        self.assertEqual(send(3, BODY), "duplicate")
        self.assertEqual(send(4, BODY), "blocked_or_duplicate")

    def test_pair_and_warning(self):
        send = self.log.receive
        text = WAIT.replace("GOLD", "USD/CHF").replace("Status:", "Manage risk carefully.\nStatus:")
        self.assertEqual(send(1, text), "waiting")
        self.assertEqual(send(2, BODY.replace("GOLD", "USDCHF")), "activation_seen")

    def test_high_risk(self):
        send = self.log.receive
        send(1, WAIT)
        self.assertEqual(send(2, "high risk", 1), "high_risk")
        self.assertEqual(send(3, "ACTIVATED", 1), "blocked_or_duplicate")

    def test_mismatched_reply(self):
        send = self.log.receive
        send(1, WAIT)
        send(2, WAIT.replace("115", "116"))
        self.assertEqual(send(3, BODY, 2), "review")
        self.assertEqual(self.log.state(1), "waiting")

