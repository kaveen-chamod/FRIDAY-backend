import json
import sqlite3
from contextlib import closing
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import TestCase,IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,patch

if __package__:
    from . import strategy_analytics as s, friday_forex as fx, owner_notifications as alerts
else:
    import strategy_analytics as s, friday_forex as fx, owner_notifications as alerts

NOW=datetime(2026,12,13,19,tzinfo=timezone.utc)  # Monday 00:30 Colombo


def trade(ticket,net,method="direct",symbol="GOLD",minutes=5):
    return dict(ticket=ticket,net_usd=net,method=method,side="SELL",symbol=s.canonical(symbol),
                exit="tp" if net>0 else "sl",at=NOW-timedelta(minutes=minutes))


class Evaluation(TestCase):
    def test_curve_and_separation(self):
        rows=[trade(5,4,"reversal","EURJPY"),trade(4,-3),trade(3,0),trade(2,-2),
              trade(1,6),trade(6,99,"owner"),trade(7,-99,"unknown")]
        d=s.evaluate(rows,[],NOW)
        t=d["strategy"]
        self.assertEqual((t["closed"],t["net_usd"],t["expectancy_usd"]),(5,5,1))
        self.assertEqual((t["closed_drawdown_usd"],t["longest_loss_run"]),(5,2))
        self.assertEqual((t["profit_factor"],t["win_rate_pct"],t["average_loss_usd"]),(2,40,2.5))
        self.assertEqual(d["by_method"]["direct"]["net_usd"],1)
        self.assertEqual(d["by_symbol"]["EURJPY"]["closed"],1)
        self.assertEqual(d["by_side"]["SELL"]["closed"],5)
        self.assertEqual(d["by_exit"]["tp"]["wins"],2)
        self.assertIn("reversal − direct) USD +3.75",s.render(d))

    def test_empty_and_no_loss(self):
        for rows in ([],[trade(1,2)],[trade(2,0)]):
            self.assertIsNone(s.evaluate(rows,[],NOW)["strategy"]["profit_factor"])
        d=s.evaluate([],[],NOW)
        self.assertIsNone(d["strategy"]["expectancy_usd"])
        self.assertIsNone(d["entry_pct"])
        self.assertNotIn("Win",s.render(d))

    def test_periods_and_alias(self):
        rows=[trade(1,1,minutes=30),trade(2,2,minutes=31),trade(3,3,minutes=25000),trade(4,1,symbol="EURJPY")]
        for p,n in (("today",1),("week",1),("month",2),("all",3)):
            self.assertEqual(s.evaluate(rows,[],NOW,p,"XAU/USD")["strategy"]["closed"],n)

    def test_signal_outcomes_not_wins(self):
        ws=[dict(symbol="GOLD",at=NOW,status=x) for x in ("tp1_hit","owner_review","open","skip_capacity")]
        d=s.evaluate([],ws,NOW)
        self.assertEqual((d["entry_pct"],d["strategy"]["wins"]),(25,0))
        self.assertIn("TP1",s.render(d))

    def test_future_and_nonfinite(self):
        for r in (trade(1,1,minutes=-1),trade(2,float("nan"))):
            with self.assertRaises(ValueError):
                s.evaluate([r],[],NOW)


class Ledger(TestCase):
    def setUp(self):
        parent=Path(self.enterContext(TemporaryDirectory()))
        self.root=parent/"private"
        self.root.mkdir()
        account="a"*64
        (parent/"mt5.local.json").write_text(json.dumps(dict(login_sha256=account,server="XMGlobal-MT5 10")))
        self.m=dict(read_utc=NOW.isoformat(),demo=True,hedging=True,connected=True,
                    calibration={"block":None},reconciliation={"block":None})
        self.r=dict(checked_utc=NOW.isoformat(),generated_utc=NOW.isoformat(),day_colombo="2026-12-14",
                    pending=0,reconciliation_block=None,scope="XM demo agent",currency="USD",
                    all_time=dict(total=s.stats([trade(1,3)])),open_positions=[])
        self.publish()
        with closing(sqlite3.connect(self.root/"demo_orders.sqlite3")) as db, db:
            db.executescript("""CREATE TABLE orders(signal,account,state,ticket,symbol,closed,net);
                CREATE TABLE entry_methods(signal,method);
                CREATE TABLE protections(signal,side);
                CREATE TABLE lifecycle(signal,ticket,exit_reason,remaining);
                INSERT INTO entry_methods VALUES('s','zone');
                INSERT INTO protections VALUES('s',1);
                INSERT INTO lifecycle VALUES('s',1,'tp',0);""")
            db.executemany("INSERT INTO orders VALUES(?,?,'closed',?,'GOLD',?,?)",
                           [('s',account,1,NOW.isoformat(),3),('other','unrelated',2,NOW.isoformat(),100)])
        with closing(sqlite3.connect(self.root/"demo_signals.sqlite3")) as db, db:
            db.executescript("""CREATE TABLE watches(root,signal,data,status);
                CREATE TABLE setups(root,signature);
                INSERT INTO setups VALUES(1,'["XAUUSD"]');""")
            db.execute("INSERT INTO watches VALUES(1,'s',?,'demo_open')",
                       (json.dumps(dict(activation_utc=(NOW-timedelta(hours=1)).isoformat(),account=account)),))

    def publish(self):
        for name,data in (("market.live",self.m),("demo-latest",self.r)):
            (self.root/(name+".json")).write_text(json.dumps(data))

    def test_pinned_readonly_and_cross_midnight(self):
        before={p:p.read_bytes() for p in self.root.iterdir()}
        d=s.load(self.root,NOW,"today")
        self.assertEqual((d["strategy"]["net_usd"],d["activated"]),(3,0))
        self.assertEqual(s.load(self.root,NOW,"all")["entered"],1)
        self.assertEqual(before,{p:p.read_bytes() for p in self.root.iterdir()})

    def test_fail_closed(self):
        for field,value in (("pending",1),("reconciliation_block","unverified_clock"),
                            ("checked_utc",(NOW-timedelta(seconds=91)).isoformat()),("currency","EUR")):
            old=self.r[field]
            self.r[field]=value
            self.publish()
            self.assertIn("unavailable",s.answer(self.root,NOW,"all",si=False))
            self.r[field]=old
        self.r["all_time"]["total"]["closed"]=8
        self.publish()
        with self.assertRaises(ValueError):
            s.load(self.root,NOW)

    def test_questions(self):
        for text in ("GOLD performance eka kohomada","direct vs reversal this week",
                     "ගනුදෙනු විශ්ලේෂණය අද","forex profit factor"):
            self.assertIn("+3.00",fx.route(self.root,text,"test",1,group=True,now=NOW))
        self.assertIn("2026-12-14",fx.analytics_request(self.root,"/fx_analytics week GOLD",NOW,command=True))
        self.assertIn("/fx_analytics",fx.analytics_request(self.root,"/fx_analytics bogus",NOW,command=True))


class Telegram(IsolatedAsyncioTestCase):
    async def test_verified_destination(self):
        msg=Obj(sender_chat=None,text="/fx_analytics@FridayBot week GOLD",reply_text=AsyncMock())
        u=Obj(effective_user=Obj(id=7),effective_chat=Obj(id=-55,type="group"),message=msg)
        with patch.object(fx,"analytics_request",return_value="summary") as ask:
            await alerts.reply(u,7,-55,Path("history"),"FridayBot")
            u.effective_user.id=8
            await alerts.reply(u,7,-55,Path("history"),"FridayBot")
            self.assertEqual(ask.call_count,1)
            self.assertEqual(ask.call_args.args[1],"/fx_analytics week gold")
            u.effective_user.id=7
            u.effective_chat=Obj(id=7,type="private")
            await alerts.reply(u,7,-55,Path("history"),"FridayBot")
            self.assertEqual(msg.reply_text.await_count,2)
