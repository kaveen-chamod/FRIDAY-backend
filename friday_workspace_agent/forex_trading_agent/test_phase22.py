from datetime import datetime,timezone,timedelta
from types import SimpleNamespace as Obj
from tempfile import TemporaryDirectory
from pathlib import Path
import sqlite3
import json
import unittest
from unittest.mock import Mock,patch,AsyncMock

if __package__:
    from . import risk_observer as r, risk_reports as reports, owner_notifications as alerts
    from . import test_demo_enabled as demo, friday_forex as fx
else:
    import risk_observer as r, risk_reports as reports, owner_notifications as alerts
    import test_demo_enabled as demo, friday_forex as fx

NOW=datetime(2026,12,13,18,29,tzinfo=timezone.utc)


class Risk(unittest.TestCase):
    def setUp(self):
        self.api=Mock()
        self.a=Obj(api=self.api,read=lambda fn,*args:fn(*args))
        self.api.symbol_info.return_value=Obj(name="GOLD",custom=False,visible=True,
            volume_min=.01,volume_step=.001,volume_max=50)
        self.api.order_calc_profit.side_effect=lambda side,name,v,x,y:(y-x)*v*100*(1 if side==0 else -1)
        self.api.order_calc_margin.return_value=3
        self.account=Obj(balance=100,margin_free=90)
        self.p=Obj(symbol="GOLD",ticket=17,type=0,magic=r.MAGIC,price_open=100,volume=.01,sl=95,tp=106)
        self.expected={17:dict(symbol="GOLD",side=0,entry=100,remaining=.01,sl=95,tp=106)}

    def tearDown(self):
        self.api.order_send.assert_not_called()
        self.api.order_check.assert_not_called()

    def test_estimate(self):
        row=r.estimate(self.a,self.account,"GOLD",0,.01,100,95,[106,110,120])
        self.assertEqual((row["loss"],row["reward"],row["risk_pct"],row["rr"],row["free_after"]),(5,6,5,1.2,87))

    def test_sell_multi(self):
        row=r.estimate(self.a,self.account,"GOLD",1,.1,100,105,[99,98,97,96])
        self.assertEqual(row["reward"],20.5)
        with self.assertRaises(ValueError):
            r.estimate(self.a,self.account,"GOLD",1,.011,100,105,[99,98,97])

    def test_two_same_and_manual(self):
        q=Obj(**(vars(self.p)|dict(ticket=18)))
        m=Obj(**(vars(self.p)|dict(ticket=19,magic=0)))
        self.expected[18]=self.expected[17]
        data=r.portfolio(self.a,self.account,[self.p,q,m],self.expected)
        self.assertEqual((data["agent_loss"],data["external_loss"],data["total_loss"],data["balance_after"]),(10,5,15,90))
        self.assertIn("GOLD same direction",data["links"])

    def test_links(self):
        rows=[dict(symbol=x,side="BUY") for x in ("GBPUSD","EURUSD")]
        rows.append(dict(symbol="EURUSD",side="SELL"))
        self.assertEqual(r.links(rows),["EURUSD opposite directions","USD short"])

    def test_protection(self):
        for change in (dict(sl=0),dict(tp=0),dict(volume=.1),dict(ticket=18),dict(magic=0)):
            data=r.portfolio(self.a,self.account,[Obj(**(vars(self.p)|change))],self.expected)
            self.assertTrue(data["issues"])
            self.assertIsNone(data["total_loss"])

    def test_partial_break_even(self):
        self.p.sl=100
        self.p.volume=.075
        self.p.tp=120
        self.expected[17].update(sl=100,remaining=.075,initial=".1",ladder="[105,110,115,120]",stage=2,tp=120)
        data=r.portfolio(self.a,self.account,[self.p],self.expected)
        self.assertEqual(data["positions"][0]["reward"],90)
        self.assertFalse(data["issues"])
        self.assertEqual(data["agent_loss"],0)
        self.p.sl=95
        self.assertIn("break-even",str(r.portfolio(self.a,self.account,[self.p],self.expected)["issues"]))

    def test_missing_stop_other(self):
        self.p.magic=0
        self.p.sl=0
        self.assertIsNone(r.portfolio(self.a,self.account,[self.p],{})["total_loss"])

    def test_drawdown_restart(self):
        path=Path(self.enterContext(TemporaryDirectory()))/"history.db"
        for eq in [120,90,105]:
            with r.closing(sqlite3.connect(path)) as db,db:
                d=r.drawdown(db,"acct",NOW,110,eq)
        self.assertEqual((d["all"]["max_pct"],d["all"]["recovered_pct"],d["floating_loss"]),(25,50,5))
        with r.closing(sqlite3.connect(path)) as db,db:
            d=r.drawdown(db,"acct",NOW+timedelta(minutes=1),110,100)
            self.assertEqual(d["day"]["max_usd"],0)
            self.assertEqual(d["week"]["max_usd"],0)
            self.assertEqual(d["month"]["max_usd"],30)
            self.assertEqual(r.drawdown(db,"different",NOW,80,80)["all"]["peak"],80)

    def test_costs(self):
        for side,expected in ((0,.2),(1,-.2)):
            x=dict(side=side,symbol="GOLD",lot=.01,requested=100,fill=100.2,bid=100,ask=100.5,
                   submitted=NOW.isoformat(),activated=(NOW-timedelta(seconds=4)).isoformat(),broker_raw_msc=None)
            q=r.quality(self.a,x)
            self.assertEqual((q["slippage_usd"],q["spread_usd"],q["activation_to_submit_s"]),(expected,.5,4))

    def test_published_telemetry(self):
        d=demo.DemoTests()
        self.addCleanup(d.doCleanups)
        d.setUp()
        d.a.entry_observations=[]
        self.assertEqual(d.multi(),"demo_open")
        self.assertEqual(len(d.a.entry_observations),1)
        self.assertEqual(d.a.entry_observations[0]["targets"],[105,110,115,120])
        d.api.order_send.assert_called_once()

    def test_broken_telemetry_does_not_retry(self):
        d=demo.DemoTests()
        self.addCleanup(d.doCleanups)
        d.setUp()
        d.a.entry_observations=None
        self.assertEqual(d.multi(),"demo_open")
        d.api.order_send.assert_called_once()

    def test_stale_market(self):
        m=dict(connected=True,demo=True,hedging=True,read_utc=(NOW-timedelta(seconds=16)).isoformat())
        with self.assertRaises(ValueError):
            r.sample(self.a,None,m,NOW)

    def test_windows_reader_release(self):
        temp=Mock()
        temp.replace.side_effect=[PermissionError(),PermissionError(),None]
        r.replace_snapshot(temp,"target")
        self.assertEqual(temp.replace.call_count,3)
        temp.replace.side_effect=PermissionError()
        with self.assertRaises(PermissionError):
            r.replace_snapshot(temp,"target")


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.row=dict(observed=NOW.isoformat(),verified_time=True,issues=[],links=[],positions=[],
                      candidates=[],free_margin=100,agent_loss=0,external_loss=0,total_loss=0,
                      execution=dict(count=0,recent=[]))
        self.market=dict(connected=True,demo=True,hedging=True,read_utc=NOW.isoformat(),calibration={"block":None})
        self.publish()

    def publish(self):
        for k,v in [("market",self.market),("risk",self.row)]:
            (self.root/(k+".live.json")).write_text(json.dumps(v))

    def test_private_only(self):
        self.row["issues"]=["SL missing"]
        self.publish()
        state={}
        emit=Mock()
        reports.alerts(self.root,state,emit,NOW,True)
        reports.alerts(self.root,state,emit,NOW,True)
        emit.assert_not_called()
        self.row["observed"]=(NOW+timedelta(seconds=5)).isoformat()
        self.publish()
        for private in (False,True,True):
            reports.alerts(self.root,state,emit,NOW+timedelta(seconds=5),private)
        emit.assert_called_once()
        self.assertTrue(emit.call_args.args[0].startswith("urgent/"))

    def test_group_once(self):
        self.row["candidates"]=[dict(ref="one",symbol="GOLD",side="SELL",loss=3,reward=4,rr=1.33,margin=4,
                                     entry=100,free_after=96,risk_pct=3)]
        with r.closing(sqlite3.connect(":memory:")) as db:
            self.row["drawdown"]=r.drawdown(db,"fixture",NOW,100,100)
        self.publish()
        emit=Mock()
        state={}
        for private in (True,False,False):
            reports.alerts(self.root,state,emit,NOW,private)
        self.assertEqual([c.args[0] for c in emit.call_args_list],["estimate/one","daily-risk/2026-12-13"])

    def test_questions(self):
        for q in ("Dan mage account eke risk eka kohomada?","Trades dekama SL unot balance eka kiyak weida?",
                  "Ada slippage walin kiyak loss welada?","Dan open trades wala SL TP hariyata tiyenawada?"):
            answer=fx.route(self.root,q,"session",7,group=True,now=NOW)
            self.assertIn("XM DEMO",answer)
        self.assertIn("unavailable",reports.answer(self.root,"risk",NOW+timedelta(minutes=1),False))

    async def test_commands(self):
        msg=Obj(sender_chat=None,reply_text=AsyncMock())
        u=Obj(effective_chat=Obj(type="group",id=-3),effective_user=Obj(id=7),message=msg)
        with patch.object(reports,"answer",return_value="read only") as answer:
            for cmd in reports.COMMANDS:
                msg.text=cmd
                await alerts.reply(u,7,-3,self.root/"channel.sqlite3")
            u.effective_user.id=8
            await alerts.reply(u,7,-3,self.root/"channel.sqlite3")
            self.assertEqual(answer.call_count,6)
