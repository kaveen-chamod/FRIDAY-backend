import unittest
from types import SimpleNamespace as Obj
from decimal import Decimal
from unittest.mock import Mock, AsyncMock, patch
from pathlib import Path
from datetime import datetime, timezone
import asyncio
if __package__:
    from . import closure_review as cr, forex_dialogue as fd, owner_notifications as alerts, reversal, risk_observer
else:
    import closure_review as cr, forex_dialogue as fd, owner_notifications as alerts, reversal, risk_observer


class Closure(unittest.TestCase):
    def setUp(self):
        self.a=Obj(health=Mock(),api=Obj(DEAL_ENTRY_IN=0,DEAL_ENTRY_OUT=1,DEAL_REASON_TP=5,
            DEAL_REASON_SL=4,DEAL_REASON_CLIENT=0,DEAL_REASON_WEB=2,DEAL_REASON_MOBILE=1))
        self.first=Obj(position_id=72,volume=.01,symbol="GOLD",time_msc=10,type=1,entry=0,
                       magic=3,comment="FRIDAY-abc",ticket=5)
        self.last=Obj(position_id=72,volume=.01,symbol="GOLD",time_msc=20,type=0,entry=1,reason=5,ticket=6)
        self.a.api.history_deals_get=Mock(return_value=[self.first,self.last])
        self.row=dict(side=1,signal="abc",symbol="GOLD",initial=None)

    def check(self):
        return cr.confirmed_exit(self.a,72,self.row,3)

    def test_reasons(self):
        for code,expected in [(5,"tp"),(4,"sl"),(0,"manual"),(1,"manual"),(2,"manual"),(23,"other")]:
            self.last.reason=code
            self.assertEqual(self.check(),expected)

    def test_incomplete_or_wrong(self):
        for k,v in [('position_id',9),('volume',.005),('time_msc',1),('ticket',5),('type',1),('symbol','OTHER')]:
            with patch.object(self.last,k,v):
                self.assertIsNone(self.check())
        self.a.api.history_deals_get.side_effect=ConnectionError()
        self.assertIsNone(self.check())

    def test_observer(self):
        self.first.magic=risk_observer.MAGIC
        def report():
            return risk_observer.portfolio(self.a,Obj(balance=100),[],{72:self.row})
        self.assertEqual(report()["issues"],[])
        self.last.volume=.005
        self.assertEqual(report()["issues"],["#72 missing position"])
        self.last.volume=.01
        self.last.reason=9
        self.assertIsNone(report()["agent_loss"])

    def test_unknown_ticket(self):
        with unittest.mock.patch.object(fd,"reader",side_effect=OSError):
            self.assertIn("No unique",fd.ticket_answer(Path("."),"72","session",None,False))

    def test_multi(self):
        self.last.volume=.006
        self.a.api.history_deals_get.return_value.append(Obj(**{**vars(self.last),"ticket":9,"volume":.004}))
        self.assertEqual(self.check(),"tp")

    def test_quote(self):
        w={}
        setup=["GOLD","SELL",3655,3658,3669,3650]
        d=Decimal
        self.assertEqual(reversal.observe(w,setup,[(1,d("3650.53"),d("3651.04")),
            (2,d("3649.42"),d("3649.87"))]),"tp1_hit")
        s=dict(side="SELL",key=None,watch=w,status="tp1_hit",levels=[d(3655),d(3658)])
        w["checked_utc"]="2025-01-01T00:00:00+00:00"
        note=fd.explain(Path("."),s,datetime(2026,1,1,tzinfo=timezone.utc),False)
        self.assertIn("4.47",note)
        self.assertIn("3649.87",note)
        self.assertNotIn("stale",note)

    def test_group_and_private(self):
        for chat in [Obj(type="group",id=-1),Obj(type="private",id=7)]:
            m=Obj(text="මොකද්ද වුණේ",sender_chat=None,reply_text=AsyncMock(),
                  reply_to_message=Obj(text="Friday • XM DEMO\n#72 missing position",from_user=Obj(username="bot",is_bot=True)))
            u=Obj(message=m,effective_user=Obj(id=7),effective_chat=chat)
            with patch.object(fd,"ticket_answer",return_value="verified") as answer:
                asyncio.run(alerts.reply(u,7,-1,Path("channel.sqlite3"),"bot"))
                self.assertEqual(answer.call_args.args[1],"72")
                m.reply_text.assert_awaited_once_with("verified")

    def test_ambiguous(self):
        self.assertIsNone(cr.ticket_reference("#72 missing position / #73 missing position"))
        self.assertEqual(alerts.alert_question(Obj(),"bot","මට ඒ තහවුරු කරගන්න බැරි signal eka danna"),"")
        self.assertEqual(cr.ticket_reference("Ticket #72"),"72")
