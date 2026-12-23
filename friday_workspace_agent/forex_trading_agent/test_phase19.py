"""Offline owner plan, routing and broker regression tests."""
import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import Mock, AsyncMock, patch

if __package__:
    from . import owner_plans as plans, friday_forex as fx, test_demo_enabled as demo
    from . import owner_notifications as alerts, message_store
else:
    import owner_plans as plans, friday_forex as fx, test_demo_enabled as demo
    import owner_notifications as alerts, message_store

BASE=demo.BASE
REQUEST="friday gold eke trade ekak ganna one. price eka 3456 ta awiot sl eka 3450 ta tiyagena tp 1 eka 3460 ta dagena eka ganna."
BUY="GOLD BUY entry 101 SL 90 TP1 105"


class Owner(TestCase):
    def setUp(self):
        self.d=demo.DemoTests()
        self.d.setUp()
        self.addCleanup(self.d.doCleanups)
        self.root=self.d.path.parent/"private"
        self.root.mkdir()
        (self.root.parent/"mt5.local.json").write_text(json.dumps(self.d.a.config))
        self.enterContext(patch.dict(os.environ,FOREX_DEMO_LOT=".01"))
        self.d.a.executor=self.d.worker
        self.d.worker.report={"block":None}
        self.stream=Obj(folder=self.root,adapter=self.d.a,rechecking=set(),
                        clear_to_send=Mock(return_value=True),sim=Obj(book=Obj(global_hold=False,holds=set())),
                        market=Obj(last={"XAUUSD":self.d.snap},rules={"XAUUSD":demo.fixtures.SPEC}))

    def draft(self,text=BUY):
        msg=fx.route(self.root,text,"test",7,now=BASE)
        self.assertIn("/fx_confirm",msg)
        return msg.split()[-1]

    def run_plan(self,owner=7):
        plans.process(self.stream,BASE,owner)

    def test_original_singlish(self):
        self.assertEqual(plans.parse(REQUEST),["XAUUSD","BUY","3456","3456","3450","3460"])
        self.draft(REQUEST)
        self.run_plan()
        self.d.api.order_send.assert_not_called()

    def test_bad_prices(self):
        for text in ("GOLD BUY entry 100 SL 110 TP1 90","GOLD entry 100 SL 100 TP1 110",
                     BUY+" TP2 108",BUY+" EURUSD",BUY+" lot 1",BUY+" epa"):
            with self.assertRaises(ValueError):
                plans.parse(text)

    def test_private_approval_and_one_fill(self):
        code=self.draft()
        self.assertEqual(self.draft(),code)
        self.run_plan()
        plans.command(self.root,8,"/fx_confirm "+code,BASE)
        self.run_plan()
        self.d.api.order_send.assert_not_called()
        self.assertIn("Armed",plans.command(self.root,7,"/fx_confirm "+code,BASE))
        self.run_plan(8)
        self.d.api.order_send.assert_not_called()
        self.run_plan()
        self.run_plan()
        self.d.api.order_send.assert_called_once()
        req=self.d.api.order_send.call_args.args[0]
        self.assertEqual((req["price"],req["sl"],req["tp"],req["volume"]),(101,90,105,.01))
        self.assertIn("opened",plans.command(self.root,7,"/fx_plans",BASE))

    def test_sell_bid(self):
        code=self.draft("XAU/USD SELL entry 100 SL 110 TP1 95")
        plans.command(self.root,7,"/fx_confirm "+code,BASE)
        self.run_plan()
        self.assertEqual(self.d.api.order_send.call_args.args[0]["type"],1)

    def test_no_chasing_or_cancelled(self):
        code=self.draft("GOLD BUY entry 100 SL 90 TP1 105")
        plans.command(self.root,7,"/fx_confirm "+code,BASE)
        self.run_plan()
        code=self.draft()
        plans.command(self.root,7,"/fx_confirm "+code,BASE)
        plans.command(self.root,7,"/fx_cancel "+code,BASE)
        self.run_plan()
        self.d.api.order_send.assert_not_called()

    def test_expiry(self):
        code=self.draft()
        self.assertIn("expired",plans.command(self.root,7,"/fx_confirm "+code,BASE+timedelta(minutes=6)))
        self.run_plan()
        self.d.api.order_send.assert_not_called()

    def test_real_and_capacity_block(self):
        code=self.draft()
        plans.command(self.root,7,"/fx_confirm "+code,BASE)
        self.d.account.trade_mode=2
        self.run_plan()
        self.d.account.trade_mode=0
        self.d.positions.extend([Obj(magic=demo.demo.MAGIC,ticket=x) for x in (11,12)])
        plans.command(self.root,7,"/fx_confirm "+self.draft(),BASE)
        self.run_plan()
        self.d.api.order_send.assert_not_called()

    def test_timeout_never_resent(self):
        plans.command(self.root,7,"/fx_confirm "+self.draft(),BASE)
        self.d.api.order_send.side_effect=TimeoutError
        self.run_plan()
        self.run_plan()
        self.d.api.order_send.assert_called_once()
        self.assertIn("review",plans.command(self.root,7,"/fx_plans",BASE))


class Routes(TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.data=dict(generated_utc=BASE.isoformat(),day_colombo=fx.local_time(BASE).date().isoformat(),
                       activation_cohort={"activated":3,"open":1,"skip_capacity":1,"high_risk":1},
                       total=dict(net_usd=4,closed=1,wins=1,losses=0,break_even=0,win_rate_pct=100))
        (self.root/"demo-latest.json").write_text(json.dumps(self.data))

    def ask(self,text,session="one"):
        return fx.route(self.root,text,session,7,now=BASE)

    def test_actual_examples(self):
        self.assertIn("ලාභය USD 4.00",self.ask("ada trades kohomada"))
        self.assertIn("ලාභය USD 4.00",self.ask("Ada profit eka kohomada balanna"))
        message_store.initialize(self.root/"channel.sqlite3",-123)
        self.assertIn("Bronze Group",self.ask("signal chanal eham wada neda.signal hambawela ati nedda"))
        self.assertIn("එක channel",self.ask("oyata access tiyenne chanl kiyakatada e moonawa"))
        self.assertIn("1කට trades",self.ask("Ewagen kiyak gattada?"))
        self.assertIn("trades දෙකක්",self.ask("Anit deka gaththe natte ai?"))
        self.assertIsNone(self.ask("Ewagen kiyak gattada?","other"))
        self.assertIsNone(self.ask("How is the weather?"))

    def test_stale_no_fabrication(self):
        self.assertNotIn("4.00",fx.route(self.root,"ada profit","one",7,now=BASE+timedelta(hours=1)))

    def test_strategy_in_sinhala(self):
        text="mata Friday oyata connect karala tiyena forex trading agent eka gana mata wisthara kiyanna tikak pahadiliwa sinhalen"
        self.assertIn("උදාහරණයක්",self.ask(text))
        self.assertIn("Zone entry",self.ask("in english"))
        self.assertIn("උදාහරණයක්",self.ask("සිංහලෙන් කියන්න"))

    def test_check_again_reads_latest_report(self):
        self.assertIn("4.00",self.ask("ada trades kohomada"))
        self.data["total"].update(net_usd=-2,losses=1,wins=0)
        (self.root/"demo-latest.json").write_text(json.dumps(self.data))
        self.assertIn("පාඩුව USD 2.00",self.ask("Dn check karanna"))
        self.assertIsNone(self.ask("Dn check karanna","new-session"))

    def test_clock_is_not_a_closed_terminal(self):
        (self.root/"demo-latest.json").write_text("{}")
        market=dict(read_utc=BASE.isoformat(),connected=True,calibration={"block":"clock_unverified"})
        (self.root/"market.live.json").write_text(json.dumps(market))
        self.assertIn("MT5 සම්බන්ධයි",self.ask("ada trades kohomada"))

    def test_feed_site_without_error_content(self):
        if __package__:
            from .live_feed import failure_site
        else:
            from live_feed import failure_site
        try:
            raise ValueError("private-data")
        except ValueError as exc:
            site=failure_site(exc)
        self.assertEqual(site["module"],"test_phase19.py")
        self.assertNotIn("private-data",str(site))

    def test_account_and_quotes(self):
        market=dict(read_utc=BASE.isoformat(),demo=True,hedging=True,connected=True,calibration={"block":None},
                    account_summary=dict(balance=100,equity=99,margin=1,margin_free=98,leverage=100),
                    quotes={"GOLD":dict(pair="XAUUSD",eligible=True,bid=100,ask=101,spread=1,
                    timing={"normalized_utc":BASE.isoformat()})})
        (self.root/"market.live.json").write_text(json.dumps(market))
        self.assertIn("Equity 99.00",self.ask("xm balance"))
        self.assertIn("Ask 101",self.ask("gold price"))
        self.assertIn("unavailable",fx.route(self.root,"gold price","one",7,now=BASE+timedelta(seconds=10)))


class Approval(IsolatedAsyncioTestCase):
    async def test_private_owner_only(self):
        msg=Obj(text="/fx_confirm abc",date=fx.datetime.now(fx.timezone.utc),sender_chat=None,reply_text=AsyncMock())
        chat=Obj(type="group",id=-2)
        u=Obj(effective_user=Obj(id=7),message=msg,effective_chat=chat)
        with patch.object(plans,"command",return_value="fixture") as command:
            await alerts.reply(u,7,-2,Path("history"))
            chat.type,chat.id="private",7
            msg.forward_origin=Obj()
            await alerts.reply(u,7,-2,Path("history"))
            msg.forward_origin=None
            u.effective_user.id=8
            await alerts.reply(u,7,-2,Path("history"))
            command.assert_not_called()
            u.effective_user.id=7
            await alerts.reply(u,7,-2,Path("history"))
            command.assert_called_once()

