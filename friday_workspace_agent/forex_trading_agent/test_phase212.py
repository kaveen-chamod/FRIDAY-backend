import json
import sqlite3
import threading
import unittest
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch,Mock

if __package__:
    from . import clock_probe as clock,connection_health as health,owner_notifications as alerts
else:
    import clock_probe as clock,connection_health as health,owner_notifications as alerts


class ClockRecovery(unittest.TestCase):
    def setUp(self):
        self.t=0
        self.c=clock.Calibration("demo",lambda:self.t)
        self.stop=threading.Event()

    def refresh(self,*groups):
        batches={h:iter(g) for h,g in zip(clock.HOSTS,groups)}
        with patch.object(clock,"stripchart",side_effect=lambda host:next(batches[host],[])):
            self.c.refresh(self.stop)
        return self.c.check(datetime.now(timezone.utc))[0]

    def test_partial_then_recovery(self):
        result=self.refresh([[2,2.01],[2.1]],[[2.12],[2.12,2]],[])
        self.assertEqual(result["probe"]["rounds"],2)
        self.assertIsNone(self.c.reference()[0])
        self.assertEqual(result["block"],"alignment_pending")
        self.c.align()
        self.assertEqual(self.c.check(datetime.now(timezone.utc))[0]["block"],"insufficient_consensus")

    def test_no_reuse_across_checks(self):
        self.refresh([[1]*3],[[1]*3],[])
        result=self.refresh([[1]*2],[[1]*2],[[1]*2])
        self.assertEqual(result["probe"]["detail"],"reference_incomplete")
        self.assertEqual(result["block"],"clock_unverified")
        self.assertFalse(self.c.check(datetime.now(timezone.utc))[1])
        self.refresh([[1]],[[1]],[[1]])
        self.assertEqual(self.c.reference()[0],"clock_unverified")

    def test_unsafe_partial(self):
        for sample,label in [(5.01,"clock_limit_exceeded"),(4.72,"reference_disagreement")]:
            result=self.refresh([[5]*3],[[5]*3],[[sample]])
            self.assertEqual(health.reason(dict(calibration=result)),label)
            self.assertEqual(result["block"],"clock_unsynchronized")

    def test_limit_and_age(self):
        self.refresh([[-5]*3],[[-5]*3],[])
        self.t=180
        self.assertEqual(self.c.reference(),(None,5,-5))
        self.t=180.01
        self.assertEqual(self.c.reference()[0],"clock_unverified")

    def test_late_results(self):
        def slow(host):
            self.t=46
            return [1]*3
        with patch.object(clock,"stripchart",side_effect=slow):
            self.c.refresh(self.stop)
        self.assertEqual(self.c.checked[2]["detail"],"probe_expired")
        self.assertEqual(self.c.reference()[0],"clock_unverified")

    def test_windows_partial(self):
        output=b"12:02:04, -02.123s\r\n12:02:06, error 0x800705B4\r\n12:02:08, -02,124s\r\n"
        with patch.object(clock.subprocess,"run",return_value=Mock(returncode=0,stdout=output)):
            self.assertEqual(clock.stripchart("fixture"),[-2.123,-2.124])


class RecoveryAlerts(unittest.TestCase):
    def setUp(self):
        self.state={}
        self.emit=Mock()
        self.at=datetime.now(timezone.utc)

    def sample(self,sec,reason):
        data=dict(read_utc=(self.at+timedelta(seconds=sec)).isoformat(),
                  calibration=dict(candidate_seconds=7200,block=reason))
        alerts.clock_alert(data,self.state,self.emit)

    def test_flap(self):
        self.sample(0,"insufficient_consensus")
        self.sample(5,None)
        self.emit.assert_not_called()
        for i in (10,20,30,40,50):
            self.sample(i,"clock_unverified")
        self.sample(55,None)
        self.sample(60,"clock_unverified")
        self.emit.assert_called_once()
        for i in range(65,126,10):
            self.sample(i,None)
        self.assertEqual(self.emit.call_count,2)

    def test_immediate_jump(self):
        self.sample(0,"clock_jump")
        self.emit.assert_called_once()

    def test_journal(self):
        root=Path(self.enterContext(TemporaryDirectory()))
        j=health.Journal(root/"health.sqlite3")
        row=dict(connected=True,execution_enabled=False,calibration={"block":"clock_unverified",
              "probe":{"detail":"reference_incomplete"}})
        j.record(row)
        j.record(row)
        j.record(dict(connected=False,error="ConnectionError"))
        with closing(sqlite3.connect(j.path)) as db:
            rows=db.execute("SELECT reason FROM health_events ORDER BY rowid").fetchall()
        self.assertEqual(rows,[("reference_incomplete",),("mt5_unavailable",)])
