import unittest
from decimal import Decimal as D

if __package__:
    from .preview import SOURCE, allocate, messages, parse
else:
    from preview import SOURCE, allocate, messages, parse

STEP = D("0.01")
BODY = """📣 GOLD BUY LIMIT ACTIVATED
Entry Zone: 100 - 102
SL: 90
TP 1: 105
TP 2: 110
TP 3: 115
Status: ✅ ACTIVATED"""


class PreviewTests(unittest.TestCase):
    def test_single(self):
        self.assertEqual(allocate(STEP, STEP, STEP, 1), (STEP,))

    def test_exact(self):
        for k in range(1, 11):
            self.assertEqual(allocate(D("0.20") * k, STEP, STEP, 3),
                             tuple(STEP * k * n for n in (5, 12, 3)))

    def test_unavailable(self):
        for lot in ("0.02", "0.03", "0.10", "0.201", "0", "-1", "NaN"):
            with self.subTest(lot=lot), self.assertRaises(ValueError):
                allocate(D(lot), STEP, STEP, 3)

    def test_minimum_and_targets(self):
        with self.assertRaises(ValueError):
            allocate(D("0.20"), D("0.04"), STEP, 3)
        with self.assertRaises(ValueError):
            allocate(D("0.20"), STEP, STEP, 2)

    def test_activation(self):
        kind, setup = parse(SOURCE, BODY)
        self.assertEqual((kind, setup.symbol), ("activation", "XAUUSD"))

    def test_safety(self):
        for suffix in ("high risk", "cancle", "එපා", "don't enter", "SL: 91"):
            self.assertIsNone(parse(SOURCE, BODY + "\n" + suffix)[1])
        self.assertIsNone(parse("unknown", BODY)[1])
        self.assertIsNone(parse(SOURCE, BODY.replace("115", "103"))[1])

    def test_reply_export(self):
        h = f"[12/4/2026 1:20 PM] {SOURCE}"
        records = list(messages(f"{h}: {BODY}\n{h} in reply to {SOURCE}:\n> ACTIVATED\nHold"))
        self.assertEqual([parse(*r)[0] for r in records], ["activation", "reply_review"])

