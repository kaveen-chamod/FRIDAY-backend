"""Offline time correlation, demo request and tick continuity tests."""
import unittest
from datetime import timedelta
from types import SimpleNamespace as Obj
from unittest.mock import Mock
from decimal import Decimal as D
from tempfile import TemporaryDirectory
from pathlib import Path
import sqlite3

if __package__:
    from .clock_probe import Calibration
    from .live_feed import TickHistory
    from .demo_execution import prepare,dispatch,EXECUTION_ENABLED,MAGIC
    from .test_live import BASE,clock,SPEC
    from .risk import Snapshot
else:
    from clock_probe import Calibration
    from live_feed import TickHistory
    from demo_execution import prepare,dispatch,EXECUTION_ENABLED,MAGIC
    from test_live import BASE,clock,SPEC
    from risk import Snapshot


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.t=0
        self.c=Calibration("demo",lambda:self.t)
        self.c.checked=(0,[[.05]*3,[.06]*3])

    def observe(self,offset=7200,n=4,symbols="ABC"):
        self.c.align()
        for i in range(n):
            self.t=i
            at=BASE+timedelta(seconds=i)
            sec=int(at.timestamp())+offset
            for name in symbols:
                self.c.observe(name,Obj(time=sec,time_msc=sec*1000),sec,at,.1)
        return self.c.check(at)

    def test_no_one_tick(self):
        self.assertEqual(self.observe(n=1)[1],{})

    def test_one_symbol(self):
        self.assertEqual(self.observe(symbols="A")[1],{})

    def test_seasons_and_native_utc(self):
        for offset in (0,7200,10800):
            self.setUp()
            self.assertEqual(self.observe(offset)[1]["A"][0].offset_seconds,offset)

    def test_bad_clock(self):
        self.c.checked=(0,[[5.01]*3,[5.01]*3])
        status,ready=self.observe()
        self.assertFalse(ready)
        self.assertEqual(status["block"],"clock_unsynchronized")

    def test_inclusive_limit(self):
        for correction in (-5., .68, 5.):
            self.setUp()
            self.c.checked=(0,[[correction]*3]*2)
            status,ready=self.observe()
            self.assertEqual(status["utc_correction_seconds"],correction)
            self.assertTrue(ready)

    def test_disagreement(self):
        self.c.checked=(0,[[.1]*3,[.6]*3])
        self.assertFalse(self.observe()[1])

    def test_reference_fallback(self):
        from unittest.mock import patch
        stop=Mock()
        stop.is_set.side_effect=[False,False,False,False,True]
        with patch(Calibration.__module__+".stripchart",side_effect=[OSError(),[.66]*3,[.64]*3]):
            self.c.poll(stop)
        self.assertEqual(self.c.reference(),(None,.66,.65))

    def test_offset_changed(self):
        self.observe()
        self.t=4
        sec=int(BASE.timestamp())+10804
        self.c.observe("A",Obj(time=sec,time_msc=sec*1000),sec,BASE+timedelta(seconds=4),1)
        self.assertEqual(self.c.check(BASE)[0]["block"],"offset_changed")

    def test_expired(self):
        self.c.checked=(-200,[[0]*3,[0]*3])
        self.assertFalse(self.observe()[1])

    def test_clock_jump(self):
        self.observe()
        self.t=8
        sec=int(BASE.timestamp())+7204
        self.c.observe("A",Obj(time=sec,time_msc=sec*1000),sec,BASE+timedelta(seconds=4),1)
        self.assertFalse(self.c.check(BASE)[1])


class Requests(unittest.TestCase):
    def setUp(self):
        self.a=Mock()
        self.a.health.return_value=(Obj(margin_free=100),Obj(trade_allowed=False))
        self.a.api.SYMBOL_TRADE_MODE_FULL=4
        self.a.read.side_effect=lambda fn,*args:fn(*args)
        self.a.api.positions_get.return_value=[Obj(magic=0,ticket=90)]
        self.a.api.symbol_info.return_value=Obj(name="GOLD",visible=True,custom=False,
            filling_mode=2,trade_mode=4,volume_min=.01,volume_max=50,volume_step=.001,
            trade_tick_size=.01,point=.01,trade_stops_level=0)
        self.a.estimate.return_value={"margin":3}
        sec=int(BASE.timestamp())
        q=clock().observe("GOLD",sec,sec*1000,BASE,session_open=True)
        self.snap=Snapshot(BASE,"GOLD",D(100),D(101),frozenset(["GOLD"]),
                           {"XAUUSD":"GOLD"},(),True,"hedging",quote=q)

    def request(self,**kwargs):
        state=dict(locked=False,active=[],seen=set())
        state.update(kwargs)
        return prepare(self.a,"abc",["XAUUSD","BUY","100","102","90","105"],
                       ".01",self.snap,SPEC,BASE,**state)

    def test_disabled(self):
        self.assertFalse(EXECUTION_ENABLED)
        request=self.request()
        self.assertEqual((request["tp"],request["sl"],request["volume"]),(105,90,.01))
        with self.assertRaises(PermissionError):
            dispatch(request)

    def test_lock_capacity_duplicate(self):
        for state in (dict(locked=True),dict(active=[1,2]),dict(seen={"abc"})):
            with self.assertRaises(ValueError):
                self.request(**state)

    def test_unmatched_ticket(self):
        self.a.api.positions_get.return_value=[Obj(magic=MAGIC,ticket=9)]
        with self.assertRaises(ValueError):
            self.request()
        self.request(active=[9])

    def test_margin(self):
        self.a.estimate.return_value={"margin":120}
        with self.assertRaises(ValueError):
            self.request()


class TickTests(unittest.TestCase):
    def test_range(self):
        with TemporaryDirectory() as tmp:
            db=Path(tmp)/"ticks.sqlite3"
            stream=TickHistory(db)
            f=Mock(ready={},intermediate={})
            def snap(ms):
                return {"quotes":{"GOLD":dict(pair="XAUUSD",bid=100,ask=101,
                      timing={"time_msc":ms},spec={"digits":2})}}
            stream.collect(f,snap(1000))
            f.read.return_value=[dict(time_msc=t,bid=100,ask=101) for t in (1000,1200,1500)]
            data=snap(1500)
            stream.collect(f,data)
            self.assertEqual(data["quotes"]["GOLD"]["history"],"anchored")
            con=sqlite3.connect(db)
            try:
                self.assertEqual(con.execute("SELECT count(*),count(normalized_msc) FROM quotes").fetchone(),(3,0))
            finally:
                con.close()
