"""Offline MT5 and Telegram fixtures. No external connections."""
from datetime import timedelta
from decimal import Decimal as D
from unittest import TestCase
import json
from types import SimpleNamespace

if __package__:
    from .performance import Reporter
    from . import reversal, test_live as live, test_demo_enabled as demo
    from .demo_signals import DemoSignals
else:
    from performance import Reporter
    import reversal, test_live as live, test_demo_enabled as demo
    from demo_signals import DemoSignals

BASE=live.BASE


class Watches(TestCase):
    def setUp(self):
        self.f=live.VirtualTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.d=demo.DemoTests()
        self.addCleanup(self.d.doCleanups)
        self.d.setUp()
        self.a=self.d.a
        self.a.calibration.correction=0
        self.a.executor=self.d.worker
        self.stream=DemoSignals(self.f.root,self.a)
        self.addCleanup(self.stream.sim.close)
        self.stream.update({},BASE)
        self.f.send(1,live.WAIT)
        self.f.send(2,"ACTIVATED",1)
        self.rows=[]

    def step(self,n,bid):
        at=BASE+timedelta(seconds=n)
        self.a.utc_now.return_value=at
        self.rows.append(dict(time_msc=int(at.timestamp()*1000),bid=bid,ask=bid+1))
        self.a.api.copy_ticks_range.return_value=self.rows
        self.a.api.symbol_info_tick.return_value=SimpleNamespace(**self.rows[-1])
        self.a.api.copy_rates_from_pos.return_value=[
            dict(time=int(at.timestamp())//60*60-60*i,open=93,low=92,high=99,close=95)
            for i in range(15,-1,-1)]
        self.stream.update(self.f.quote(n,bid),at)
        return self.stream.watch_report[0]["status"]

    def missed(self, capture="channel_recovery", price=97):
        with live.store.connection(self.f.source) as db:
            for seq,raw in db.execute("SELECT seq,payload FROM inbox").fetchall():
                row=json.loads(raw)
                row["capture"]=capture
                db.execute("UPDATE inbox SET payload=? WHERE seq=?",(json.dumps(row),seq))
        self.rows=[dict(time_msc=int(BASE.timestamp()*1000)+n*1000,bid=p,ask=p+1)
                   for n,p in [(2,97),(5,price),(8,97)]]

    def test_missed_zone_once(self):
        self.missed()
        self.assertEqual(self.step(10,100),"demo_open")
        self.assertTrue(self.stream.watch_report[0]["recovered"])
        self.restart()
        self.step(11,100)
        self.a.api.order_send.assert_called_once()

    def revision(self,n,text="ACTIVATED",**changes):
        with live.store.connection(self.f.source) as db:
            original=json.loads(db.execute("SELECT payload FROM inbox WHERE mid=2 ORDER BY seq LIMIT 1").fetchone()[0])
        original.update(capture="live_edit",text=text,edited_at=live.stamp(n),received_utc=live.stamp(n))
        original.update(changes)
        live.store.append(self.f.source,-123,[original])

    def test_catchup_identical_edit_does_not_block_rescan(self):
        self.missed()
        self.revision(3)
        self.revision(4)
        self.assertEqual(self.step(10,103),"profit_side")
        self.assertFalse(self.stream.sim.book.holds)
        self.restart()
        self.assertEqual(self.step(11,100),"demo_open")
        self.a.api.order_send.assert_called_once()

    def test_identical_live_edit_after_restart(self):
        self.step(2,103)
        self.restart()
        self.revision(3)
        self.assertEqual(self.step(3,103),"profit_side")
        self.assertFalse(self.stream.sim.book.holds)
        self.assertEqual(self.step(4,100),"demo_open")
        self.a.api.order_send.assert_called_once()

    def test_material_change_then_revert_remains_held(self):
        self.step(2,103)
        self.revision(3,"ACTIVATED SL 91")
        self.revision(4)
        self.assertEqual(self.step(4,100),"owner_review")
        self.restart()
        self.assertEqual(self.step(5,100),"owner_review")
        self.a.api.order_send.assert_not_called()

    def test_reply_changed_not_a_noop(self):
        self.step(2,103)
        self.revision(3,reply_to_message_id=None)
        self.assertEqual(self.step(3,100),"owner_review")
        self.a.api.order_send.assert_not_called()

    def test_educational_warning_keeps_actual_blocks(self):
        if __package__:
            from .replay import classify
        else:
            from replay import classify
        notice="ඊයේ SL Hit වුණා. Overtrading හෝ Revenge Trading කරන්න එපා."
        self.assertEqual(classify(notice)[0],"chatter")
        self.assertEqual(classify("entry ගන්න එපා")[0],"blocked")
        for extra in (" CANCEL"," HIGH RISK"," entry ගන්න එපා"," අවලංගු කරන්න"):
            self.assertIn(classify(notice+extra)[0],("conflict","blocked","risk_conflict","high_risk"))

    def test_missed_profit_side_returns(self):
        self.missed()
        self.assertEqual(self.step(10,103),"profit_side")
        self.a.api.order_send.assert_not_called()
        self.restart()
        self.assertEqual(self.step(11,100),"demo_open")
        self.a.api.order_send.assert_called_once()

    def test_missed_waits_for_sync_after_capture(self):
        import os,time
        from unittest.mock import patch
        self.missed()
        marker=self.f.root/"telegram.ready"
        marker.write_text(f"123 {time.monotonic()}")
        os.utime(marker,(BASE.timestamp(),BASE.timestamp()))
        with patch.dict(os.environ,FOREX_SYNC_PID="123"):
            self.assertEqual(self.step(10,100),"waiting_sync")
            self.a.api.order_send.assert_not_called()
            os.utime(marker,(BASE.timestamp()+3,BASE.timestamp()+3))
            self.assertEqual(self.step(11,100),"demo_open")

    def test_missed_high_risk(self):
        self.missed()
        self.f.send(3,"HIGH RISK")
        self.assertEqual(self.step(10,100),"high_risk")
        self.a.api.order_send.assert_not_called()

    def test_missed_reversal(self):
        self.missed()
        for n,bid in enumerate([94,93,92,93,94],10):
            self.assertEqual(self.step(n,bid),"stop_side")
        self.a.api.order_send.assert_not_called()
        self.assertEqual(self.step(15,95),"demo_open")
        self.assertEqual(self.report()["open_positions"][0]["method"],"reversal")

    def test_missed_capacity_at_activation(self):
        self.missed()
        with live.store.connection(self.d.worker.path) as db:
            for i in range(2):
                db.execute("INSERT INTO orders(signal,account,state,created,closed) VALUES(?,?,'closed',?,?)",
                           (str(i),self.d.worker.identity,BASE.isoformat(),(BASE+timedelta(seconds=5)).isoformat()))
        self.assertEqual(self.step(10,100),"skip_capacity")
        self.a.api.order_send.assert_not_called()

    def test_missed_stop_before_return(self):
        self.missed(price=90)
        self.assertEqual(self.step(10,100),"sl_hit")
        self.a.api.order_send.assert_not_called()

    def test_delayed_live_tp_before_return(self):
        self.missed("live_post",105)
        self.assertEqual(self.step(10,100),"tp1_hit")
        self.a.api.order_send.assert_not_called()

    def test_missed_cancel_in_same_batch(self):
        self.missed()
        self.f.send(3,"CANCEL",2)
        self.assertEqual(self.step(10,100),"cancelled")
        self.a.api.order_send.assert_not_called()

    def test_missed_incomplete_history(self):
        self.missed()
        self.rows.clear()
        self.assertEqual(self.step(10,100),"history_review")
        self.a.api.order_send.assert_not_called()

    def test_buy_reversal_after_five_seconds(self):
        for n,bid in enumerate([96,95,94,93,92,93,94],2):
            self.assertEqual(self.step(n,bid),"stop_side")
        self.assertEqual(self.step(9,95),"demo_open")
        self.assertEqual(self.a.api.order_send.call_args.args[0]["price"],96)
        self.step(10,96)
        self.a.api.order_send.assert_called_once()
        self.assertEqual(self.report()["open_positions"][0]["method"],"reversal")

    def report(self):
        reporter=Reporter(self.f.root)
        result=reporter.refresh(self.stream,self.a.executor,self.a.utc_now(),{"calibration":{"block":None}})
        self.assertEqual(result,"updated")
        return json.loads((self.f.root/"demo-latest.json").read_text())

    def test_demo_report_actual_close_only(self):
        self.assertEqual(self.step(2,100),"demo_open")
        self.assertIsNone(self.report()["total"]["win_rate_pct"])
        self.d.positions.pop()
        deals=self.d.history()
        for d in deals:
            d.time_msc+=2000
        deals[0].comment=self.a.api.order_send.call_args.args[0]["comment"]
        self.a.api.history_deals_get.return_value=deals
        self.assertEqual(self.d.poll()["losses"],1)
        data=self.report()
        self.assertEqual(data["by_method"]["direct"]["net_usd"],-2.2)
        self.assertEqual(data["by_symbol"]["GOLD"]["closed_drawdown_usd"],2.2)
        self.assertEqual(data["all_time"]["total"]["closed"],1)
        self.assertEqual(self.report()["total"]["closed"],1)
        self.a.utc_now.return_value=BASE+timedelta(days=1)
        tomorrow=self.report()
        self.assertEqual(tomorrow["total"]["closed"],0)
        self.assertEqual(tomorrow["all_time"]["total"]["closed"],1)

    def restart(self):
        self.stream.checkpoint(self.a.utc_now())
        self.stream=DemoSignals(self.f.root,self.a)
        self.addCleanup(self.stream.sim.close)

    def test_profit_return_restart(self):
        self.assertEqual(self.step(2,103),"profit_side")
        self.restart()
        self.assertEqual(self.step(3,100),"demo_open")

    def test_restart_prior_stop_before_saved_cursor(self):
        self.step(2,96)
        self.step(4,95)
        self.restart()
        self.rows.insert(1,dict(time_msc=int(BASE.timestamp()*1000)+3000,bid=89,ask=90))
        self.assertEqual(self.step(5,100),"sl_hit")
        self.a.api.order_send.assert_not_called()

    def test_restart_prior_tp_before_saved_cursor(self):
        self.step(2,103)
        self.step(4,103)
        self.restart()
        self.rows.insert(1,dict(time_msc=int(BASE.timestamp()*1000)+3000,bid=105,ask=106))
        self.assertEqual(self.step(5,100),"tp1_hit")
        self.a.api.order_send.assert_not_called()

    def test_restart_missing_activation(self):
        self.step(2,95)
        self.restart()
        with live.store.connection(self.f.source) as db:
            db.execute("UPDATE inbox SET payload=NULL WHERE mid=2")
        self.assertEqual(self.step(3,100),"history_review")
        self.a.api.order_send.assert_not_called()

    def test_restart_wait_for_entry(self):
        self.step(2,103)
        self.restart()
        self.assertEqual(self.step(3,103),"profit_side")
        self.assertEqual(self.step(4,95),"stop_side")
        self.assertFalse(self.stream.watch_report[0]["rescan"])
        self.a.api.order_send.assert_not_called()

    def test_tp_before_return(self):
        self.step(2,103)
        self.rows.append(dict(time_msc=int(BASE.timestamp()*1000)+2500,bid=105,ask=106))
        self.assertEqual(self.step(3,100),"tp1_hit")
        self.a.api.order_send.assert_not_called()

    def test_stop(self):
        self.assertEqual(self.step(2,90),"sl_hit")
        self.step(3,100)
        self.a.api.order_send.assert_not_called()

    def test_cancel(self):
        self.step(2,94)
        self.f.send(3,"CANCEL",2)
        self.assertEqual(self.step(3,100),"cancelled")
        self.assertEqual(self.report()["activation_cohort"]["cancelled"],1)
        self.a.api.order_send.assert_not_called()

    def test_high_risk(self):
        self.step(2,94)
        self.f.send(3,"HIGH RISK")
        self.assertEqual(self.step(3,100),"high_risk")
        self.a.api.order_send.assert_not_called()

    def test_capacity(self):
        self.d.positions.extend([SimpleNamespace(magic=demo.demo.MAGIC)]*2)
        self.assertEqual(self.step(2,95),"skip_capacity")
        self.d.positions.clear()
        self.step(3,100)
        self.a.api.order_send.assert_not_called()

    def test_gap(self):
        self.step(2,95)
        self.assertEqual(self.step(10,100),"history_review")
        self.a.api.order_send.assert_not_called()

    def test_gap_never_releases_entry_but_later_target_expires(self):
        self.step(2,95)
        self.assertEqual(self.step(10,100),"history_review")
        self.assertEqual(self.stream.watch_report[0]["gap_ms"],8000)
        self.assertEqual(self.step(11,105),"expired_history_gap")
        self.assertEqual(self.stream.watch_report[0]["boundary_observed"],"tp1_hit")
        self.restart()
        self.assertEqual(self.step(12,100),"expired_history_gap")
        self.a.api.order_send.assert_not_called()

    def test_gap_stop_veto(self):
        self.step(2,95)
        self.assertEqual(self.step(10,89),"expired_history_gap")
        self.assertEqual(self.stream.watch_report[0]["boundary_observed"],"sl_hit")
        self.a.api.order_send.assert_not_called()

    def test_gap_can_heal_only_with_actual_missing_ticks(self):
        self.step(2,95)
        self.assertEqual(self.step(10,100),"history_review")
        self.rows.insert(1,dict(time_msc=int(BASE.timestamp()*1000)+6000,bid=95,ask=96))
        self.assertEqual(self.step(11,100),"demo_open")

    def test_conditional_exit_without_link_is_review_only(self):
        self.step(2,100)
        self.f.send(3,"close buy trade at tp 01")
        self.step(3,100)
        self.assertEqual(self.stream.admin_status["command"],"close_buy_at_tp1")
        self.assertEqual(self.stream.admin_status["status"],"owner_review")
        self.a.api.order_send.assert_called_once()

    def test_owner_cancel(self):
        if __package__:
            from .cancel_watch import cancel
        else:
            from cancel_watch import cancel
        self.step(2,95)
        (self.f.root/"market.live.json").write_text(json.dumps(dict(signal_watches=self.stream.watch_report)))
        cancel(self.f.root,self.stream.watch_report[0]["signal"])
        self.assertEqual(self.step(3,100),"owner_cancelled")
        self.a.api.order_send.assert_not_called()

    def test_loss_lock_and_recheck(self):
        self.a.executor.report={"block":"daily_loss_lock"}
        self.assertEqual(self.step(2,100),"reconciliation_blocked")
        self.a.api.order_send.assert_not_called()
        self.a.executor.report={"block":None}
        self.assertEqual(self.step(3,100),"demo_open")

    def test_recovered_cancel(self):
        self.step(2,95)
        live.store.append(self.f.source,-123,[live.row(3,"CANCEL",reply_to_message_id=2)])
        self.assertEqual(self.step(3,100),"cancelled")
        self.a.api.order_send.assert_not_called()

    def test_atr_and_spread_floor(self):
        bars=[dict(time=i*60,open=100,low=98,high=102,close=100) for i in range(16)]
        bars[-1]["high"]=150
        self.a.api.copy_rates_from_pos.return_value=bars
        atr,opening=reversal.candle(self.a,"GOLD",900000)
        self.assertEqual(atr,D(4))
        bars[-1]["time"]=0
        with self.assertRaises(ValueError):
            reversal.candle(self.a,"GOLD",900000)
        state={}
        setup=["GOLD","BUY","110","111","90","115"]
        reversal.observe(state,setup,[(k*500,D(101+k),D(103+k)) for k in range(4)])
        self.assertFalse(reversal.confirmed(state,setup,atr,opening))
        self.assertEqual(D(state["distance"]),4)

    def test_sell_momentum(self):
        setup=["EURJPY","SELL","100","102","115","90"]
        state={}
        ticks=[(i*1000,D(110-i),D(111-i)) for i in range(4)]
        self.assertEqual(reversal.observe(state,setup,ticks),"stop_side")
        self.assertTrue(reversal.confirmed(state,setup,D(5),D(110)))
        self.assertFalse(reversal.confirmed(state,setup,D(20),D(110)))
        self.assertFalse(reversal.confirmed(state,setup,D(5),D(105)))
        reversal.observe(state,setup,[(9000,D(106),D(107))])
        self.assertFalse(reversal.confirmed(state,setup,D(5),D(110)))
