from dataclasses import replace
from datetime import datetime, timedelta
import unittest
import csv
from pathlib import Path

if __package__:
    from . import time_manager as tm
    from .test_risk import MARKET, Ledger, WAIT, BODY
else:
    import time_manager as tm
    from test_risk import MARKET, Ledger, WAIT, BODY

T = datetime.fromisoformat("2026-12-15T03:13:16.640+00:00")
MS = 1797304396640
EV = tm.Evidence("fixture", 0, T-timedelta(days=1), T+timedelta(days=1), .02, "fixture")


def sample(clock, ms=MS, at=T, opened=True):
    return clock.observe("GOLD", ms//1000, ms, at, session_open=opened)


class TimeTests(unittest.TestCase):
    def test_recorded_ticks_fail_closed(self):
        clock = tm.TimeManager("demo")
        count = 0
        with Path(__file__).with_name("timing_evidence.csv").open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if not row["time"]:
                    continue
                at = datetime.fromisoformat(row["received_utc"])
                sec, ms = int(row["time"]), int(row["time_msc"])
                self.assertEqual(sec, int(row["terminal_quote_sec"]))
                self.assertEqual(ms//1000, sec)
                quote = clock.observe(row["symbol"], sec, ms, at)
                self.assertEqual(quote.raw, datetime.fromisoformat(row["raw_as_utc"]))
                self.assertIsNone(quote.normalized)
                self.assertFalse(quote.valid_at(at))
                count += 1
        self.assertEqual(count, 24)

    def test_local_friday_boundary(self):
        friday = datetime.fromisoformat("2026-12-18T18:29:59+00:00")
        self.assertEqual(tm.local_time(friday).weekday(), 4)
        self.assertEqual(replace(MARKET, at=friday+timedelta(seconds=1)).check(
            ["XAUUSD", "BUY", "100", "102"], False), "skip_weekend")

    def test_utc_precision(self):
        q = sample(tm.TimeManager("fixture", EV))
        self.assertEqual(q.normalized, T)
        self.assertEqual(q.milliseconds, MS)
        self.assertTrue(q.valid_at(T))
        self.assertFalse(q.valid_at(T+timedelta(seconds=6)))

    def test_offsets(self):
        for offset in (7200, -18000, 19800):
            clock = tm.TimeManager("fixture", replace(EV, offset_seconds=offset))
            q = sample(clock, MS+1000*offset)
            self.assertEqual(q.normalized, T)
            self.assertEqual(q.raw-T, timedelta(seconds=offset))

    def test_telegram_no_double_offset(self):
        local = tm.local_time(T)
        self.assertEqual((local.hour, local.minute), (8, 43))
        self.assertEqual(tm.telegram_utc(tm.telegram_utc(local)), T)
        with self.assertRaises(ValueError):
            tm.telegram_utc(T.replace(tzinfo=None))

    def test_stale_closed(self):
        q = sample(tm.TimeManager("fixture", EV), MS-6000, opened=False)
        self.assertIn("stale", q.flags)
        self.assertIn("session_closed", q.flags)
        self.assertFalse(q.valid_at(T))

    def test_future(self):
        self.assertIn("future", sample(tm.TimeManager("fixture", EV), MS+251).flags)

    def test_drift(self):
        ticks = iter([0, 1])
        clock = tm.TimeManager("fixture", EV, lambda: next(ticks))
        sample(clock)
        self.assertIn("clock_drift", sample(clock, MS+3000, T+timedelta(seconds=3)).flags)

    def test_bad_sync(self):
        clock = tm.TimeManager("fixture", replace(EV, clock_error_seconds=2))
        self.assertIn("clock_unsynchronized", sample(clock).flags)

    def test_offset_jump_latches(self):
        clock = tm.TimeManager("fixture", EV)
        sample(clock)
        self.assertIn("possible_offset_change", sample(clock, MS+3600000).flags)
        self.assertFalse(sample(clock).valid_at(T))

    def test_dst(self):
        # Illustrative zone only, no assumption about XM.
        before = datetime.fromisoformat("2026-03-29T00:59:59+00:00")
        after = before + timedelta(seconds=1)
        self.assertEqual(tm.broker_time(before, "Europe/Berlin").hour, 1)
        self.assertEqual(tm.broker_time(after, "Europe/Berlin").hour, 3)
        self.assertEqual(tm.local_time(after).hour, 6)

    def test_schedule(self):
        due = tm.next_report(T)
        self.assertEqual(due.isoformat(), "2026-12-15T17:30:00+00:00")
        self.assertEqual(tm.next_report(due+timedelta(seconds=1)), due+timedelta(days=1))

    def test_restart(self):
        self.assertTrue(sample(tm.TimeManager("fixture", EV)).valid_at(T))
        fresh_process = tm.TimeManager("fixture")
        for _ in range(5):
            self.assertIsNone(sample(fresh_process).normalized)

    def test_unverified_even_when_current(self):
        for clock in (tm.TimeManager("other", EV), tm.TimeManager("fixture"),
                      tm.TimeManager("fixture", replace(EV, expires=T))):
            self.assertIn("unverified_time", sample(clock).flags)

    def test_invalid_pair(self):
        clock = tm.TimeManager("fixture", EV)
        q = clock.observe("GOLD", 1, MS, T, session_open=True)
        self.assertIn("inconsistent_tick", q.flags)

    def test_signal_storage(self):
        book = Ledger()
        self.addCleanup(book.db.close)
        self.assertEqual(book.receive(1, WAIT, sent_at=tm.local_time(T)), "waiting")
        market = replace(MARKET, quote=None)
        self.assertEqual(book.receive(2, BODY, snapshot=market), "skip_unverified_quote")
        self.assertEqual(book.db.execute("SELECT telegram_utc FROM time_audit WHERE mid=1").fetchone()[0],
                         T.isoformat())
        self.assertEqual(book.portfolio.symbols(), ())

