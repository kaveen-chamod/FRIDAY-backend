import csv
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .xm_time import XMClock, review_dates
    from .time_manager import Evidence
else:
    from xm_time import XMClock, review_dates
    from time_manager import Evidence

H = timedelta(hours=1)
SERVER = "XMGlobal-MT5 10"


class Seasonal(unittest.TestCase):
    def test_dates(self):
        self.assertEqual(tuple(map(str, review_dates(2026))), ("2026-03-29", "2026-10-25"))
        self.assertEqual(tuple(map(str, review_dates(2027))), ("2027-03-28", "2027-10-31"))

    def quote(self, month, hours, raw_hours, age=0):
        # Synthetic boundary for testing only.
        cut = datetime(2026, month, 25, 1, tzinfo=timezone.utc)
        a, b = (2, 3) if month == 3 else (3, 2)
        windows = [Evidence(SERVER, k*3600, start, end, 0, "fixture")
                   for k, start, end in [(a, cut-4*H, cut), (b, cut, cut+4*H)]]
        now = cut + hours*H
        raw = now + raw_hours*H - timedelta(seconds=age)
        ms = round(raw.timestamp()*1000)
        return XMClock(SERVER, windows).observe("GOLD", ms//1000, ms, now, session_open=True)

    def test_spring(self):
        self.assertFalse(self.quote(3, -1, 2).flags)
        self.assertFalse(self.quote(3, 0, 3).flags)
        self.assertIsNone(self.quote(3, 0, 3, 0.1).normalized)

    def test_fall(self):
        for t in (-0.5, 0.5):
            self.assertIsNone(self.quote(10, t, 3 if t < 0 else 2).normalized)
        self.assertFalse(self.quote(10, 1, 2).flags)

    def test_wrong_offset_and_expiry(self):
        self.assertIn("possible_offset_change", self.quote(3, 1, 2).flags)
        self.assertIn("unverified_time", self.quote(3, 4, 3).flags)

    def test_age(self):
        self.assertIn("future", self.quote(3, 1, 3, -1).flags)
        self.assertIn("stale", self.quote(10, 2, 2, 6).flags)

    def test_december_capture_diagnostic_only(self):
        start = datetime(2026, 12, 15, 4, 1, tzinfo=timezone.utc)
        ev = Evidence(SERVER, 7200, start, start+timedelta(seconds=20),
                      .130, "December capture and Windows stripchart")
        with Path(__file__).with_name("xm_dec15.csv").open() as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 16)
        for r in rows:
            now = datetime.fromisoformat(r["received_utc"])
            self.assertEqual(r["time"], r["terminal_sec"])
            args = r["symbol"], int(r["time"]), int(r["time_msc"]), now
            self.assertIsNone(XMClock(SERVER).observe(*args).normalized)
            q = XMClock(SERVER, [ev]).observe(*args)
            self.assertEqual(q.flags, ("session_unknown",))
            self.assertFalse(q.valid_at(now))
            self.assertEqual(q.normalized, datetime.fromisoformat(r["window_utc"].replace("Z","+00:00")))
