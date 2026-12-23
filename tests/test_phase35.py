import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from app import personal_insights as insights, private_memory as private
from app.personal_assistant import PersonalAssistantService
from memory.private_context import Vault, LK
from memory.persistence import PersistenceStore


class PersonalInsights(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=PersistenceStore(Path(tmp.name)/"planning.db")
        self.addCleanup(self.db.close)
        self.vault=Vault(Path(tmp.name)/"private")
        self.svc=PersonalAssistantService(self.db,"owner")
        self.now=datetime(2026,12,21,11,5,10,tzinfo=LK)

    def task(self,name,**kw):
        return self.db.upsert_personal_task("owner",title=name,**kw)

    def record(self,kind,label,value):
        return self.vault.apply("add",kind=kind,label=label,value=value)

    def ask(self,text):
        return insights.report(insights.intent(text),self.svc,self.vault,self.now)

    def test_habits_require_distinct_days(self):
        done=[dict(completed_at=(self.now-timedelta(days=d)).isoformat()) for d in [0,1,1,31,-1]]
        self.assertFalse(insights.habits(done,self.now))
        done.append(dict(completed_at=(self.now-timedelta(days=2)).isoformat()))
        self.assertEqual(insights.habits(done,self.now),[("morning",3)])

    def test_goals(self):
        self.db.upsert_personal_goal("owner","English",target_value=10,current_progress=4,
                                     unit="units",deadline_at="2026-12-23")
        self.assertIn("2.00/day",self.ask("my goals"))
        self.db.update_personal_goal_progress("owner","English",10)
        self.assertNotIn("English",self.ask("my goals"))

    def test_deadlines_and_unfinished(self):
        self.task("high",priority=1)
        self.task("late",priority=3,due_at="2026-12-21T05:00:00+00:00")
        self.task("work",status="IN_PROGRESS")
        self.task("closed",status="DONE")
        self.task("cancel",status="CANCELLED")
        result=self.ask("my unfinished work")
        self.assertLess(result.index("late"),result.index("high"))
        self.assertIn("overdue",result)
        self.assertIn("started",result)
        self.assertNotIn("closed",result)
        self.assertNotIn("cancel",result)

    def test_plan_does_not_truncate_or_double_book(self):
        self.task("long",estimated_minutes=240)
        self.task("fit",estimated_minutes=25)
        self.record("preference","work hours","09:00-13:00")
        self.db.save_daily_plan("owner","2026-12-21",
               [dict(type="calendar_event",start="11:00",end="12:00")],"test")
        result=self.ask("my day")
        self.assertIn("12:10–12:35 · fit",result)
        self.assertIn("No available slot · 1 · long",result)
        self.assertIn("no live calendar",result)

    def test_plan_today_uses_current_time(self):
        self.task("Finish",status="IN_PROGRESS")
        with patch.object(self.svc,"_safe_calendar_events_for_date",return_value=("ok",[])):
            result=self.svc.plan_day(date_expr="today",now=self.now)
        self.assertEqual("11:06",result["schedule"][0]["start"])
        self.assertEqual("DRAFT",result["plan"]["status"])

    def test_approved_time_preserved(self):
        t=self.task("Do once")
        self.db.save_daily_plan("owner","2026-12-21",
            [dict(type="planned_task",start="12:00",end="12:30",task_id=t["task_id"])],"prior",status="APPROVED")
        result=self.ask("my day")
        self.assertIn("Reserved saved blocks · 1",result)
        self.assertNotIn("–11:36",result)
        self.assertEqual("APPROVED",self.db.get_daily_plan("owner","2026-12-21")["status"])

    def test_commitment_lifecycle(self):
        row=self.record("commitment","Return book","[urgent] [due 2026-12-19] library")
        self.assertIn("overdue",self.ask("my promises"))
        self.assertIn(row["ref"],self.ask("my promises"))
        self.vault.apply("complete",ref=row["ref"])
        self.assertNotIn("Return book",self.ask("my promises"))

    def test_knowledge_and_lessons(self):
        self.record("decision","Thesis structure","Two sections")
        self.record("failure","Thesis","Lost draft")
        self.record("project","Language","English")
        self.record("correction","Thesis","Keep copies")
        self.assertIn("Two sections",self.ask("my knowledge thesis"))
        self.assertNotIn("English",self.ask("my lessons thesis"))
        self.assertIn("Lost draft",self.ask("my lessons thesis"))
        self.task("Thesis chapter")
        self.assertIn("Keep copies",self.ask("my next step"))
        self.record("preference","suggestions","off")
        self.assertNotIn("Keep copies",self.ask("my morning"))

    def test_focus_and_isolation(self):
        self.task("Clean room")
        self.task("Science project")
        self.record("preference","focus","science")
        self.db.upsert_personal_task("guest","Secret task")
        self.assertIn("Science project",self.ask("my next step"))
        self.assertNotIn("Clean room",self.ask("my next step"))
        self.assertNotIn("Secret task",self.ask("my morning"))

    def test_morning_evening_midnight(self):
        self.task("Finished",status="DONE")
        self.now=datetime.now(LK)+timedelta(seconds=1)
        self.assertIn("Tasks finished today · 1",self.ask("my evening"))
        self.now+=timedelta(days=1)
        self.assertIn("Tasks finished today · 0",self.ask("my evening"))
        self.assertIn("Suggested times",self.ask("my morning"))
        self.assertIn((self.now.date()+timedelta(days=1)).isoformat(),self.ask("my day tomorrow"))

    def test_private_chat_routes(self):
        for text in ("Friday, my day", "හෙට මගේ වැඩ", "mage ithiri wada", "my lessons project"):
            self.assertTrue(private.command(text))
        self.assertIsNone(insights.intent("my day trade GOLD"))
        self.assertIsNone(insights.intent("task approve abcde12345"))
        self.assertIsNone(insights.intent("my goals and send a message"))
        with patch("app.access_control.get_configured_telegram_owner_id",return_value=77):
            self.assertIn("Private owner",asyncio.run(private.telegram(SimpleNamespace(),None,88,"my day")))
        with patch("app.personal_assistant.PersonalAssistantService",return_value=self.svc),patch.object(private,"vault",self.vault):
            result=asyncio.run(private.chat_answer("අද මගේ වැඩ",("web","test"),"web"))
        self.assertIn("ඉතිරි වැඩ",result)
