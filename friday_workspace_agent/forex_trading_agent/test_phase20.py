import json
from datetime import datetime,timedelta,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,Mock,patch

if __package__:
    from . import friday_forex as fx, owner_notifications as alerts, message_store
else:
    import friday_forex as fx, owner_notifications as alerts, message_store


class Assistant(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        self.history=self.root/"channel.sqlite3"
        self.now=datetime(2026,1,1,17,40,tzinfo=timezone.utc)
        self.queue=Mock()
        self.w=dict(symbol="XAUUSD",side="SELL",signal="abc12345",status="stop_side",
                    activation_utc=(self.now-timedelta(minutes=3)).isoformat())
        self.m=dict(demo=True,hedging=True,connected=True,read_utc=self.now.isoformat(),
                    signal_watches=[self.w],calibration=dict(block=None),account_summary=dict(profit=-3,balance=100))
        fx._recent.clear()

    def publish(self):
        (self.root/"market.live.json").write_text(json.dumps(self.m))

    def ask(self,text,who=7,group=False):
        self.publish()
        return fx.route(self.root,text,"test",who,now=self.now,group=group)

    def poll(self,group=-55):
        self.publish()
        alerts.poll(self.history,7,self.queue,self.now,group=group)
        return [c.kwargs for c in self.queue.enqueue_alert.call_args_list]

    def test_memory(self):
        self.assertIn("SELL",self.ask("Gold signal ekak awada?"))
        self.w.update(status="tp1_hit",done=True)
        self.m["signal_watches"].append(dict(self.w,signal="other",side="BUY",activation_utc=self.now.isoformat()))
        answer=self.ask("Ai eka gatte natte?")
        self.assertIn("TP1",answer)
        self.assertIn("SELL",answer)
        self.assertIn("before entry",self.ask("Why didn't you take it?"))
        self.assertIn("BUY",self.ask("GOLD සිග්නල් එක ආවද?"))

    def test_isolation(self):
        with patch.object(fx.time,"monotonic",return_value=100):
            self.ask("GOLD signal?",group=True)
            self.assertIsNone(self.ask("ai eka gatte natte"))
            self.ask("GOLD signal?")
            self.assertIsNone(self.ask("ai eka gatte natte",8))
        with patch.object(fx.time,"monotonic",return_value=701):
            self.assertIsNone(self.ask("ai eka gatte natte"))

    def test_floating_and_stale(self):
        self.assertIn("-3.00",self.ask("floating profit eka kiyada"))
        self.m["read_utc"]=(self.now-timedelta(seconds=46)).isoformat()
        self.assertNotIn("SELL",self.ask("GOLD signal?"))
        self.assertNotIn("3.00",self.ask("floating profit"))

    def test_critical_only(self):
        self.m["reconciliation"]={"block":"target_management_review"}
        self.poll(None)
        self.poll()
        self.w["status"]="profit_side"
        self.poll()
        self.assertEqual([r["chat_id"] for r in self.poll()],[7,-55])

    def test_signal_received(self):
        message_store.initialize(self.history,-1)
        self.poll()
        with message_store.connection(self.history) as db:
            for n,kind,outcome in [(1,"waiting","waiting"),(2,"activation","activation_seen"),
                                   (3,"activation","unchanged_edit")]:
                db.execute("INSERT INTO inbox(seq,mid,payload) VALUES(?,?,'SECRET')",(n,min(n,2)))
                db.execute("INSERT INTO decisions(seq,kind,outcome) VALUES(?,?,?)",(n,kind,outcome))
        self.poll()
        rows=self.poll()
        self.assertEqual([r["chat_id"] for r in rows],[-55,-55])
        self.assertNotIn("SECRET",str(rows))

    def test_reset(self):
        self.m["reconciliation"]={"block":"daily_loss_lock"}
        self.poll()
        self.now+=timedelta(hours=1)
        self.m.update(read_utc=self.now.isoformat(),reconciliation=dict(block=None,losses=0))
        self.poll()
        self.assertEqual([r["chat_id"] for r in self.poll()],[-55,-55])

    def test_summary(self):
        self.poll()
        self.m["account_summary"]["balance"]=103
        data=dict(day_colombo="2026-01-01",generated_utc=self.now.isoformat(),
                  activation_cohort=dict(activated=2,closed=1,tp1_hit=1),open_positions=[],
                  total=dict(wins=1,losses=1,closed=2,break_even=0,net_usd=3,winning_net_usd=5,
                             losing_net_usd=-2,win_rate_pct=50,closed_drawdown_usd=2))
        path=self.root/"demo-latest.json"
        path.write_text(json.dumps(dict(data,pending=1)))
        self.assertFalse(self.poll())
        path.write_text(json.dumps(data))
        self.poll()
        row,=self.poll()
        self.assertEqual(row["chat_id"],-55)
        for value in ("+3.00%","TP1","50.0%","+5.00","-2.00"):
            self.assertIn(value,row["message"])

    async def test_private_confirmation(self):
        bot=Obj(send_message=AsyncMock())
        msg=Obj(text="draft",sender_chat=None,reply_text=AsyncMock())
        update=Obj(message=msg,effective_chat=Obj(type="group",id=-55),effective_user=Obj(id=7),get_bot=lambda:bot)
        with patch.object(fx,"route",return_value="Draft /fx_confirm private-code"):
            await alerts.reply(update,7,-55,self.history)
        self.assertEqual(bot.send_message.await_args.kwargs["chat_id"],7)
        self.assertNotIn("private-code",str(msg.reply_text.await_args))
