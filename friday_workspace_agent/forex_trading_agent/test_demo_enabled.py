"""No MT5 import, terminal access or external orders."""
import hashlib
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

if __package__:
    from . import demo_execution as demo, test_phase131 as fixtures
else:
    import demo_execution as demo, test_phase131 as fixtures

BASE=fixtures.BASE


class DemoTests(TestCase):
    def setUp(self):
        f=fixtures.Requests()
        f.setUp()
        self.a=f.a
        self.api=self.a.api
        self.snap=f.snap
        self.api.ACCOUNT_TRADE_MODE_DEMO=0
        self.api.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING=2
        self.api.TRADE_RETCODE_DONE=10009
        self.api.ORDER_TYPE_BUY=0
        self.api.ORDER_TYPE_SELL=1
        self.a.config=dict(login_sha256=hashlib.sha256(b"12").hexdigest(),server="XMGlobal-MT5 10")
        self.account=Obj(login=12,trade_mode=0,margin_mode=2,company="XM Global Limited",
            server=self.a.config["server"],currency="USD",trade_expert=True,trade_allowed=True,margin_free=100)
        self.term=Obj(connected=True,trade_allowed=True,tradeapi_disabled=False)
        self.a.health.return_value=(self.account,self.term)
        self.a.utc_now.return_value=BASE
        self.a.calibration.check.return_value=({"block":None}, {})
        self.api.orders_get.return_value=[]
        self.api.history_deals_get.return_value=()
        self.api.symbol_info_tick.return_value=Obj(time_msc=self.snap.quote.milliseconds,bid=100.,ask=101.)
        self.api.order_check.return_value=Obj(retcode=0)
        self.api.order_calc_profit.return_value=-11
        self.positions=[Obj(magic=0,ticket=42)]
        self.api.positions_get.return_value=self.positions
        self.api.order_send.side_effect=self.fake
        self.enterContext(patch.object(demo,"EXECUTION_ENABLED",True))
        self.path=Path(self.enterContext(TemporaryDirectory()))/"orders.sqlite3"
        self.worker=demo.DemoExecutor(self.a,self.path)
        self.worker.started=BASE-timedelta(seconds=1)
        self.event=Obj(at=BASE,mid="1",chat="a",edit=False,authorized=True,
                       metadata=dict(capture="live_post",received_utc=BASE.isoformat()))

    def fake(self,req):
        ticket=len(self.positions)+100
        self.positions.append(Obj(ticket=ticket,price_open=req["price"],**req))
        return Obj(order=ticket,volume=req["volume"],retcode=10009)

    def multi(self,size=".10",side="BUY"):
        self.enterContext(patch.dict(demo.os.environ,FOREX_DEMO_LOT=size))
        self.api.symbol_info.return_value.trade_freeze_level=0
        self.a.calibration.check.return_value=({"block":None,"candidate_seconds":0},{})
        levels=["90","105","110","115","120"] if side=="BUY" else ["110","95","90","85"]
        return self.worker.submit("abc",["XAUUSD",side,"99","102",*levels],size,
                                  self.snap,fixtures.SPEC,self.event,BASE,False)

    def manage(self,bid):
        tick=self.api.symbol_info_tick.return_value
        tick.bid,tick.ask=bid,bid+1
        ready={"XAUUSD":(self.snap.quote,demo.Decimal(bid),demo.Decimal(bid+1),fixtures.SPEC)}
        return self.worker.manage_targets(self.a.calibration.check.return_value[0],ready)

    def test_multi_full_cycle(self):
        self.assertEqual(self.multi(),"demo_open")
        p=self.positions[-1]
        self.assertEqual(p.tp,120)
        deals=self.history()[:1]
        deals[0].volume=.1
        self.api.history_deals_get.return_value=deals
        def fill(req):
            self.assertEqual(req["position"],101)
            if "volume" in req:
                p.volume=round(p.volume-req["volume"],3)
                deals.append(Obj(**{**vars(deals[0]),"ticket":len(deals)+1,"entry":1,
                    "volume":req["volume"],"type":1,"comment":req["comment"],"price":req["price"]}))
            else:
                p.sl=req["sl"]
            return Obj(retcode=10009)
        self.api.order_send.side_effect=fill
        self.assertEqual(self.manage(105)["101"],"awaiting_tp1")
        self.assertEqual(self.poll()["positions"][0]["remaining"],.075)
        self.worker=demo.DemoExecutor(self.a,self.path)
        self.assertEqual(self.manage(106)["101"],"awaiting_be")
        self.assertEqual(self.poll()["exposure_usd"],0)
        self.assertEqual(p.sl,101)
        self.assertEqual(self.manage(110)["101"],"awaiting_tp2")
        self.assertEqual(self.poll()["positions"][0]["remaining"],.015)
        self.assertEqual(self.manage(115),{})
        self.assertEqual(self.api.order_send.call_count,4)
        self.positions.pop()
        deals.append(Obj(**{**vars(deals[-1]),"ticket":4,"volume":.015,"reason":5,"price":120}))
        self.assertEqual(self.poll()["recent_closed"][0]["reason"],"tp")

    def test_sell_timeout_no_retry(self):
        self.multi(side="SELL")
        self.api.order_send.side_effect=TimeoutError()
        self.manage(95)
        self.api.order_send.assert_called_once()
        self.manage(94)
        self.assertEqual(self.api.order_send.call_args.args[0]["type"],0)
        self.assertEqual(self.poll()["block"],"awaiting_tp1")
        self.manage(93)
        self.assertEqual(self.api.order_send.call_count,2)

    def test_invalid_split(self):
        with self.assertRaises(ValueError):
            self.multi(".06")
        self.api.order_send.assert_not_called()

    def admin_setup(self,bid=103):
        self.submit()
        self.event.parent="waiting"
        self.api.symbol_info.return_value.trade_freeze_level=0
        self.a.calibration.check.return_value=({"block":None,"candidate_seconds":0},{})
        self.api.order_send.reset_mock()
        self.api.order_send.side_effect=None
        self.api.order_send.return_value=Obj(retcode=10009)
        self.set_price(bid)

    def set_price(self,bid):
        self.a.ready={"XAUUSD":(self.snap.quote,demo.Decimal(bid),demo.Decimal(bid+1),fixtures.SPEC)}
        self.api.symbol_info_tick.return_value=Obj(time_msc=self.snap.quote.milliseconds,bid=bid,ask=bid+1)

    def command(self,cmd):
        return self.worker.admin_instruction(self.event,BASE,"abc",101,cmd)

    def test_admin_close_confirmed(self):
        self.admin_setup()
        self.assertEqual(self.command("close"),"pending")
        req=self.api.order_send.call_args.args[0]
        self.assertEqual((req["position"],req["volume"],req["type"]),(101,.01,1))
        self.assertEqual(self.command("close"),"duplicate")
        self.positions.pop()
        deals=self.history()
        deals[-1].comment=req["comment"]
        self.api.history_deals_get.return_value=deals
        self.assertEqual(self.poll()["admin_actions"][0]["status"],"confirmed")

    def test_admin_be_and_tighter_stop(self):
        self.admin_setup()
        for n,(cmd,sl) in enumerate([("be",101),("sl 102",102)]):
            self.event.mid=str(n+5)
            self.assertEqual(self.command(cmd),"pending")
            req=self.api.order_send.call_args.args[0]
            self.assertEqual((req["sl"],req["tp"]),(sl,105))
            self.positions[-1].sl=sl
            self.assertEqual(self.poll()["positions"][0]["sl"],sl)
        self.event.mid="8"
        self.assertEqual(self.command("sl 99"),"owner_review")
        self.assertEqual(self.api.order_send.call_count,2)

    def test_admin_armed_restart(self):
        self.admin_setup(99)
        self.assertEqual(self.command("at_entry"),"armed")
        self.api.order_send.assert_not_called()
        self.worker=demo.DemoExecutor(self.a,self.path)
        self.set_price(101)
        self.manage(101)
        self.manage(101)
        self.api.order_send.assert_called_once()

    def test_admin_timeout_no_retry(self):
        self.admin_setup()
        self.api.order_send.side_effect=TimeoutError()
        self.assertEqual(self.command("close"),"owner_review")
        self.assertEqual(self.poll()["block"],"admin_confirmation")
        self.command("close")
        self.api.order_send.assert_called_once()

    def test_admin_wrong_ticket_or_account(self):
        self.admin_setup()
        self.positions[-1].magic=0
        self.command("close")
        self.event.mid="2"
        self.positions[-1].magic=demo.MAGIC
        self.account.trade_mode=2
        self.command("be")
        self.api.order_send.assert_not_called()

    def test_independent_closure(self):
        self.submit()
        self.submit("other")
        self.positions.pop(1)
        self.positions[-1].sl=80
        self.api.history_deals_get.return_value=self.history()
        self.assertEqual(self.poll()["block"],"position_mismatch")
        self.positions[-1].sl=90
        self.assertEqual(self.poll()["positions"][0]["ticket"],102)
        self.api.history_deals_get.assert_called_once()

    def submit(self,key="abc"):
        return self.worker.submit(key,["XAUUSD","BUY","100","102","90","105"],".01",
                                  self.snap,fixtures.SPEC,self.event,BASE,False)

    def test_two_and_duplicate(self):
        self.assertEqual(self.submit(),"demo_open")
        self.assertEqual(self.submit(),"duplicate")
        self.assertEqual(self.submit("other"),"demo_open")
        with self.assertRaises(ValueError):
            self.submit("third")
        self.assertEqual(self.api.order_send.call_count,2)

    def history(self):
        self.api.DEAL_ENTRY_IN=0
        self.api.DEAL_ENTRY_OUT=1
        self.api.DEAL_REASON_SL=4
        self.api.DEAL_REASON_TP=5
        return [Obj(entry=i,ticket=i+1,position_id=101,order=101,magic=demo.MAGIC,
                    type=self.api.ORDER_TYPE_BUY,comment="FRIDAY-abc",symbol="GOLD",
                    volume=.01,time_msc=int(BASE.timestamp()*1000),profit=-2*i,
                    price=101 if i==0 else 90,reason=4 if i else 3,
                    commission=-.1,swap=0,fee=0) for i in range(2)]

    def poll(self):
        self.worker.next_poll=0
        return self.worker.poll(dict(block=None,candidate_seconds=0))

    def test_close_once_without_new_signal(self):
        self.submit()
        self.positions.pop()
        self.api.history_deals_get.return_value=self.history()
        self.assertEqual(self.poll()["losses"],1)
        self.assertEqual(self.poll()["losses"],1)
        db=sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT state,net FROM orders").fetchall(),[("closed",-2.2)])

    def test_pending_restart(self):
        def lost(req):
            self.fake(req)
            raise TimeoutError()
        self.api.order_send.side_effect=lost
        with self.assertRaises(TimeoutError):
            self.submit()
        self.worker=demo.DemoExecutor(self.a,self.path)
        self.api.history_deals_get.return_value=[]
        self.assertEqual(self.poll()["block"],"pending_review")
        self.api.history_deals_get.return_value=self.history()[:1]
        self.assertEqual(self.poll()["open_count"],1)
        self.api.order_send.assert_called_once()

    def test_protection_change_and_partial_history(self):
        self.submit()
        self.positions[-1].sl=80
        self.assertEqual(self.poll()["block"],"position_mismatch")
        self.positions.pop()
        self.api.history_deals_get.return_value=self.history()[:1]
        self.assertEqual(self.poll()["block"],"incomplete_history")

    def test_uncertain_never_retry(self):
        self.api.order_send.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            self.submit()
        self.assertEqual(self.submit(),"duplicate")
        with self.assertRaises(ValueError):
            self.submit("other")
        self.api.order_send.assert_called_once()

    def test_wrong_account(self):
        for attr,value in (("login",88),("trade_mode",2),("margin_mode",0),
                           ("server","other"),("trade_expert",False)):
            with patch.object(self.account,attr,value):
                self.assertEqual(self.submit(),"terminal_or_account_blocked")
        self.api.order_send.assert_not_called()

    def test_algo_disabled(self):
        self.term.trade_allowed=False
        self.assertEqual(self.submit(),"terminal_or_account_blocked")
        self.api.order_send.assert_not_called()

    def test_check_rejection(self):
        self.api.order_check.return_value=Obj(retcode=10019)
        self.assertEqual(self.submit(),"check_failed")
        self.api.order_send.assert_not_called()

    def test_quote_changed(self):
        self.api.symbol_info_tick.return_value.ask=104
        self.assertEqual(self.submit(),"changed_before_send")
        self.api.order_send.assert_not_called()

    def test_clock_block(self):
        self.a.calibration.check.return_value=({"block":"clock_unsynchronized"}, {})
        self.assertEqual(self.submit(),"changed_before_send")
        self.api.order_send.assert_not_called()

    def test_edit_or_replay(self):
        self.event.edit=True
        self.assertEqual(self.submit(),"ineligible_signal")
        self.event.edit=False
        self.event.metadata["capture"]="historical"
        self.assertEqual(self.submit(),"ineligible_signal")
        self.api.order_send.assert_not_called()

    def test_three_loss_lock(self):
        db=sqlite3.connect(self.path)
        try:
            with db:
                for i in range(3):
                    db.execute("INSERT INTO orders(signal,account,state,closed,net) VALUES(?,?,'closed',?,-1)",
                        (str(i),self.worker.identity,BASE.isoformat()))
        finally:
            db.close()
        with self.assertRaises(ValueError):
            self.submit()
        self.api.order_send.assert_not_called()
