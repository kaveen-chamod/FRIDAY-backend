import sqlite3
import tempfile
import unittest
from datetime import datetime,timezone,timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
if __package__:
    from . import lot_settings as lots
else:
    import lot_settings as lots


class DashboardVolume(unittest.TestCase):
    def setUp(self):
        work=tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root=Path(work.name)
        self.spec={"GOLD":{"spec":dict(volume_min=.01,volume_max=50,volume_step=.001,trade_mode=4)}}
        self.at=datetime.now(timezone.utc)
        db=sqlite3.connect(self.root/"channel.sqlite3",isolation_level=None)
        self.addCleanup(db.close)
        db.execute("CREATE TABLE inbox(seq INTEGER PRIMARY KEY,at TEXT)")
        db.execute("CREATE TABLE replay_log(seq INTEGER,source_row INTEGER)")
        self.db=db
        self.stream=SimpleNamespace(folder=self.root,source=self.root/"channel.sqlite3",sim=SimpleNamespace(db=db))

    def test_exact(self):
        for v in ("0","1e-2","nan","0.02","0.101","51","-1"):
            with self.assertRaises(ValueError):
                lots.preview(v,self.spec)
        self.assertEqual(list(map(float,lots.preview("0.10",self.spec)["GOLD"])),[.025,.06,.015])
        self.assertEqual(list(map(float,lots.preview("0.01",self.spec)["GOLD"])),[.01])

    @patch.dict("os.environ",FOREX_DEMO_LOT="0.01")
    def test_recovered_and_pending(self):
        def insert(i,seconds):
            self.db.execute("INSERT INTO inbox VALUES(?,?)",(i,(self.at+timedelta(seconds=seconds)).isoformat()))
            self.db.execute("INSERT INTO replay_log VALUES(?,?)",(i+10,i))
        insert(1,1)
        lots.save(self.root,"a","0.10",0,self.spec,self.at)
        insert(2,-1)
        insert(3,2)
        self.assertEqual([lots.for_setup(self.stream,i,"a") for i in (11,12,13)],["0.01","0.01","0.10"])
        self.assertEqual(lots.current(self.root,"b"),(0,"0.01"))
        with self.assertRaises(ValueError):
            lots.save(self.root,"a","0.20",0,self.spec,self.at)
        with self.assertRaises(ValueError):
            lots.for_setup(self.stream,80,"a")

    def test_future_volume_through_simulated_worker(self):
        if __package__:
            from . import test_phase16 as phase
        else:
            import test_phase16 as phase
        fixture=phase.Watches()
        self.addCleanup(fixture.doCleanups)
        original=phase.live.VirtualTests.send
        def send_before_activation(source,n,*args):
            if n==1:
                lots.save(source.root,fixture.d.worker.identity,"0.10",0,self.spec,phase.BASE)
            return original(source,n,*args)
        with patch.object(phase.live.VirtualTests,"send",send_before_activation):
            fixture.setUp()
        self.assertEqual(fixture.step(2,100),"demo_open")
        self.assertEqual(fixture.a.api.order_send.call_args.args[0]["volume"],.10)
