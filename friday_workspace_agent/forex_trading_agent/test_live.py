"""Synthetic offline tests for Phase 13."""
import unittest
import json
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if __package__:
    from . import live_feed as feed, test_mt5_adapter as fixture
    from .live_paper import LivePaper
    from .test_message_store import row, store, WAIT
    from .test_replay import BASE, SPEC, stamp
    from .time_manager import Evidence
else:
    import live_feed as feed, test_mt5_adapter as fixture
    from live_paper import LivePaper
    from test_message_store import row, store, WAIT
    from test_replay import BASE, SPEC, stamp
    from time_manager import Evidence


def clock():
    return feed.XMClock("demo",[Evidence("demo",0,BASE-timedelta(minutes=1),
                                          BASE+timedelta(minutes=1),0,"fixture")])


class FeedTests(unittest.TestCase):
    def setUp(self):
        f = fixture.ReadOnlyTests()
        f.setUp()
        self.f = f
        f.api.SYMBOL_TRADE_MODE_FULL = 1
        self.worker = feed.Feed(f.api,f.adapter.config,f.guard)
        self.worker.setup({})
        self.enterContext(patch.object(feed,"now",return_value=BASE))
        tick = f.api.symbol_info_tick.return_value
        tick.time=int(BASE.timestamp())
        tick.time_msc=tick.time*1000

    def test_raw_only(self):
        data = self.worker.probe()
        self.assertFalse(data["eligible"])
        self.assertEqual(data["quotes"]["GOLD"]["spread"],.5)
        self.assertIn("unverified_time",data["quotes"]["GOLD"]["timing"]["diagnostics"])
        self.assertTrue({c[0] for c in self.f.api.method_calls} <= {
            "initialize","shutdown","account_info","terminal_info","symbols_get","symbol_info","symbol_info_tick"})

    def test_verified(self):
        self.worker.setup({"GOLD":(clock(),SPEC)})
        self.assertEqual(self.worker.probe()["eligible"],["XAUUSD"])

    def test_eurjpy_distinct_values(self):
        info=self.f.gold
        info.name,info.currency_base,info.currency_profit="EURJPY","EUR","JPY"
        info.trade_calc_mode=0
        info.trade_tick_value_profit=.6168
        info.trade_tick_value_loss=.6169
        self.worker.setup({"EURJPY":(clock(),dict(SPEC,broker="EURJPY"))})
        self.assertEqual(self.worker.probe()["eligible"],["EURJPY"])
        self.assertEqual(self.worker.ready["EURJPY"][3]["usd_per_tick_loss"],.6169)
        self.f.api.order_send.assert_not_called()

    def test_invalid_directional_values(self):
        self.worker.setup({"GOLD":(clock(),SPEC)})
        for field in ("trade_tick_value_profit","trade_tick_value_loss"):
            for v in (0,-1,float("nan"),float("inf"),None):
                with patch.object(self.f.gold,field,v):
                    self.assertFalse(self.worker.probe()["eligible"])

    def test_wrong_account(self):
        self.f.account.trade_mode=2
        with self.assertRaises(feed.Blocked):
            self.worker.probe()
        self.f.api.symbols_get.assert_not_called()

    def test_algo_block(self):
        self.f.api.terminal_info.return_value.trade_allowed=True
        with self.assertRaises(feed.Blocked):
            self.worker.probe()

    def test_stale(self):
        self.worker.setup({"GOLD":(clock(),SPEC)})
        with patch.object(feed,"now",return_value=BASE+timedelta(seconds=6)):
            self.assertFalse(self.worker.probe()["eligible"])

    def test_no_terminal(self):
        self.f.guard.side_effect=feed.Blocked("no running terminal")
        with self.assertRaises(feed.Blocked):
            self.worker.probe()
        self.f.api.initialize.assert_not_called()

    def test_unverified_start_does_not_commit_pc_time(self):
        self.worker.continuous=True
        root=Path(self.enterContext(TemporaryDirectory()))
        store.initialize(root/"channel.sqlite3",-123)
        book=LivePaper(root)
        self.addCleanup(book.sim.close)
        snap,at=self.worker.verified_frame(book,None)
        self.assertIsNone(at)
        self.assertIsNone(book.last_sample)
        self.assertEqual(book.high,0)
        self.assertFalse(snap["execution_enabled"])
        store.append(book.source,-123,[row(1,WAIT)])
        self.worker.calibration.checked=(self.worker.calibration.mono(),[[-1.1]*3]*2)
        snap,at=self.worker.verified_frame(book,None)
        self.assertEqual(snap["calibration"]["block"],"insufficient_consensus")
        self.assertIsNone(at)
        with patch.object(self.worker.calibration,"check",return_value=({"block":None,"candidate_seconds":7200},{})):
            snap,at=self.worker.verified_frame(book,None)
        self.assertEqual(at,BASE-timedelta(seconds=1.1))
        book.update({},at)
        self.assertEqual(book.high,1)
        self.f.api.order_send.assert_not_called()

    def test_realign_below_restored_cursor_waits_for_catchup(self):
        from unittest.mock import Mock
        self.worker.continuous=True
        self.worker.executor=Mock()
        self.worker.executor.report={"block":None}
        self.worker.executor.poll.side_effect=lambda status:dict(block=status["block"])
        root=Path(self.enterContext(TemporaryDirectory()))
        book=LivePaper(root)
        self.addCleanup(book.sim.close)
        book.update({},BASE)
        self.worker.calibration.checked=(self.worker.calibration.mono(),[[-1.1]*3]*2)
        with patch.object(self.worker.calibration,"check",side_effect=lambda at:({"block":None,"candidate_seconds":7200},{})):
            snap,at=self.worker.verified_frame(book,None)
            self.assertIsNone(at)
            self.assertEqual(snap["calibration"]["block"],"clock_catching_up")
            self.assertEqual(book.last_sample,BASE)
            self.worker.executor.manage_targets.assert_not_called()
            with patch.object(feed,"now",return_value=BASE+timedelta(seconds=2)):
                snap,at=self.worker.verified_frame(book,None)
            book.update({},at)
        self.assertEqual(book.last_sample,BASE+timedelta(seconds=.9))
        with self.assertRaisesRegex(ValueError,"Clock went backwards"):
            book.update({},BASE)

    def test_clock_expires_while_sampling(self):
        self.worker.continuous=True
        with patch.object(self.worker.calibration,"check",side_effect=[
            ({"block":None,"candidate_seconds":7200},{}),
            ({"block":"clock_unverified","candidate_seconds":7200},{})]):
            snap,at=self.worker.verified_frame(None,None)
        self.assertIsNone(at)
        self.assertFalse(snap["execution_enabled"])
        self.assertFalse(snap["eligible"])
        self.assertFalse(self.worker.ready)


class VirtualTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/"channel.sqlite3"
        store.initialize(self.source,-123)
        self.paper=LivePaper(self.root)
        self.addCleanup(self.paper.sim.close)
        self.paper.update({},BASE)

    def quote(self,n,bid=100):
        at=BASE+timedelta(seconds=n)
        sec=int(at.timestamp())
        q=clock().observe("GOLD",sec,sec*1000,at,session_open=True)
        return {"XAUUSD":(q,D(bid),D(bid+1),SPEC)}

    def send(self,n,text,parent=None):
        msg=row(n,text,capture="live_post",timestamp=stamp(n),received_utc=stamp(n),
                reply_to_message_id=parent)
        store.append(self.source,-123,[msg])

    def open_position(self,bid=100):
        self.send(1,WAIT)
        self.send(2,"ACTIVATED",1)
        self.paper.update(self.quote(2,bid),BASE+timedelta(seconds=2))

    def test_virtual_tp(self):
        self.open_position()
        status,payload=self.paper.sim.db.execute("SELECT status,payload FROM demo_candidates").fetchone()
        self.assertEqual(status,"disabled")
        self.assertTrue(json.loads(payload)["telegram_local"].endswith("+05:30"))
        self.assertEqual(len(self.paper.market.positions),1)
        self.paper.update(self.quote(3,105),BASE+timedelta(seconds=3))
        self.assertEqual(self.paper.market.results[0]["reason"],"tp1")
        self.assertEqual(self.paper.market.balance,D("104"))
        self.paper.report(BASE+timedelta(seconds=3))
        data=json.loads(next(self.root.glob("virtual-*.json")).read_text())
        self.assertEqual(data["wins_today"],1)
        self.assertFalse(data["verified_performance"])

    def test_asymmetric_stop_and_exposure(self):
        with patch.dict(SPEC,usd_per_tick_loss=2):
            self.open_position()
            pos=next(iter(self.paper.market.positions.values()))
            self.assertEqual(self.paper.market.gross(pos,D(105),D(".01")),D(4))
            self.assertEqual(self.paper.sim.book.portfolio.combined(),D(22))
            self.paper.update(self.quote(3,90),BASE+timedelta(seconds=3))
            self.assertEqual(self.paper.market.balance,D(78))

    def test_sell_directional_value(self):
        p=dict(entry=D(100),sign=-1,value=D(1),loss_value=D(2),size=D(".01"))
        self.assertEqual(self.paper.market.gross(p,D(99),D(".01")),D(1))
        self.assertEqual(self.paper.market.gross(p,D(101),D(".01")),D(-2))

    def test_demo_rejection_independent_of_paper(self):
        from unittest.mock import Mock
        if __package__:
            from .demo_signals import DemoSignals
        else:
            from demo_signals import DemoSignals
        adapter=Mock()
        adapter.calibration.correction=0
        adapter.executor.identity="fixture"
        adapter.executor.activation_gate.return_value="watching"
        adapter.executor.submit.return_value="check_failed"
        stream=DemoSignals(self.root,adapter)
        self.addCleanup(stream.sim.close)
        stream.update({},BASE)
        self.open_position()
        stream.update(self.quote(2),BASE+timedelta(seconds=2))
        self.assertEqual(adapter.executor.status,"check_failed")
        self.assertEqual(len(self.paper.market.positions),1)
        self.assertFalse(stream.market.positions)
        self.assertFalse(stream.market.fills)
        restart=DemoSignals(self.root,adapter)
        self.addCleanup(restart.sim.close)
        restart.update(self.quote(3),BASE+timedelta(seconds=3))
        adapter.executor.submit.assert_called_once()

    def admin_stream(self):
        import hashlib,sqlite3
        from types import SimpleNamespace
        if __package__:
            from .demo_signals import DemoSignals
            from .demo_execution import DemoExecutor
        else:
            from demo_signals import DemoSignals
            from demo_execution import DemoExecutor
        from unittest.mock import Mock
        adapter=SimpleNamespace(config={"login_sha256":"fixture"},calibration=SimpleNamespace(correction=0))
        adapter.executor=DemoExecutor(adapter,self.root/"orders.db")
        adapter.executor.activation_gate=Mock(return_value="watching")
        adapter.executor.submit=Mock(return_value="demo_open")
        signals=DemoSignals(self.root,adapter)
        self.addCleanup(signals.sim.close)
        signals.update({},BASE)
        self.send(1,WAIT)
        self.send(2,"ACTIVATED",1)
        signals.update(self.quote(2),BASE+timedelta(seconds=2))
        db=sqlite3.connect(adapter.executor.path)
        self.addCleanup(db.close)
        with db:
            for ticket in (9,1):
                key=hashlib.sha256(f"-123/{ticket}".encode()).hexdigest()
                db.execute("INSERT INTO orders(signal,account,symbol,state,ticket,created) VALUES(?,'fixture','GOLD','open',?,?)",(key,ticket,stamp(2)))
                db.execute("INSERT INTO lifecycle VALUES(?,?,101,.01,NULL,NULL,?,?)",(ticket,key,stamp(2),stamp(2)))
        return signals,adapter

    def test_ai_demo_verified_reply(self):
        import os
        self.enterContext(patch.dict(os.environ,FOREX_AI_ENABLED="true"))
        from unittest.mock import Mock
        if __package__:
            from .forex_ai import Advisor
            from .incremental import Analyzer
        else:
            from forex_ai import Advisor
            from incremental import Analyzer
        signals,adapter=self.admin_stream()
        adapter.executor.admin_instruction=Mock(return_value="pending")
        ai_model=Mock()
        ai_model.models.return_value=["offline"]
        ai_model.generate.return_value=json.dumps(dict(intent="CLOSE",target="S1",confidence=.97))
        now=BASE
        advisor=Advisor(self.source,provider=lambda:ai_model,clock=lambda:now)
        analyzer=Analyzer(self.source)
        self.addCleanup(analyzer.close)
        for n,text in [(3,"Gold eka dan close karaganna guys"),(5,"small accounts close this trade now")]:
            self.send(n,text,2)
            signals.update(self.quote(n),BASE+timedelta(seconds=n))
            now=BASE+timedelta(seconds=n+1)
            analyzer.update(now)
            self.assertEqual(advisor.process(),"suggested")
            signals.update(self.quote(n+1),now)
            adapter.executor.admin_instruction.assert_called_once()
            self.assertEqual(adapter.executor.admin_instruction.call_args.args[-2:],(1,"close"))
        self.assertEqual(signals.ai_status,"uncorroborated")

    def test_admin_reply_matches_only_its_ticket(self):
        signals,adapter=self.admin_stream()
        self.send(3,"move sl to entry",2)
        signals.update(self.quote(3),BASE+timedelta(seconds=3))
        self.assertEqual(signals.admin_status["ticket"],1)
        self.send(4,"close now")
        signals.update(self.quote(4),BASE+timedelta(seconds=4))
        self.assertEqual(signals.admin_status["status"],"owner_review")
        adapter.executor.submit.assert_called_once()

    def test_missed(self):
        self.open_position(104)
        self.assertFalse(self.paper.market.positions)
        self.assertEqual(self.paper.sim.counts["out_skip_missed"],1)

    def test_no_retroactive_fill(self):
        self.send(1,WAIT)
        self.send(2,"ACTIVATED",1)
        self.paper.update({},BASE+timedelta(seconds=2))
        self.paper.update(self.quote(3),BASE+timedelta(seconds=3))
        self.assertFalse(self.paper.market.positions)

    def test_sl(self):
        self.open_position()
        self.paper.update(self.quote(3,90),BASE+timedelta(seconds=3))
        self.assertEqual(self.paper.sim.book.daily(BASE),(1,False))

    def test_quote_gap(self):
        self.open_position()
        self.paper.update(self.quote(9,105),BASE+timedelta(seconds=9))
        self.assertTrue(self.paper.market.uncertain)
        self.assertFalse(self.paper.market.results)

    def test_restart(self):
        self.open_position()
        other=LivePaper(self.root)
        self.addCleanup(other.sim.close)
        other.update(self.quote(4,105),BASE+timedelta(seconds=4))
        self.assertEqual(len(other.market.positions),1)
        self.assertTrue(other.market.uncertain)
        self.assertFalse(other.market.results)

    def test_restart_after_close(self):
        self.open_position()
        self.paper.update(self.quote(3,90),BASE+timedelta(seconds=3))
        other=LivePaper(self.root)
        self.addCleanup(other.sim.close)
        self.assertEqual(other.sim.book.daily(BASE),(1,False))
        self.assertFalse(other.market.positions)

    def test_old_quote(self):
        self.send(1,WAIT)
        self.send(2,"ACTIVATED",1)
        self.paper.update(self.quote(1),BASE+timedelta(seconds=2))
        self.assertFalse(self.paper.market.positions)
