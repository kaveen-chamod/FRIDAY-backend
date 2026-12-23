import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import autonomous_tasks as jobs, delegation, private_memory
from memory.private_context import Vault


class NaturalTasks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Vault(Path(tmp.name))
        self.queue = jobs.Queue(self.store)
        self.enterContext(patch.object(jobs,"queue",self.queue))

    def ask(self,text):
        self.assertTrue(private_memory.command(text))
        return private_memory.answer(text,("web","test"))

    def test_sinhala(self):
        for label, value in [("Study","read"),("Call","[urgent] phone"),("Book","[low] buy")]:
            self.store.apply("add",kind="commitment",label=label,value=value)
        text = "Friday, මම අද කරන්න පොරොන්දු වුණු වැඩ ටික බලලා වැදගත්කම අනුව පිළිවෙළකට හදලා මට කියන්න."
        key = self.ask(text).split()[0]
        self.queue.tick(None)
        result = self.ask("show result of task "+key)
        self.assertIn("පොරොන්දු",result)
        self.assertLess(result.index("Call"),result.index("Study"))
        self.assertLess(result.index("Study"),result.index("Book"))

    def test_timezone(self):
        rows = [dict(created="2026-12-17T18:29:59+00:00", label="Old",ref="a",value=""),
                dict(created="2026-12-17T18:30:00+00:00", label="New",ref="b",value="")]
        with patch.object(self.store,"apply",return_value=rows):
            result = delegation.agenda(self.store,"agenda|2026-12-18|en")
        self.assertIn("New",result)
        self.assertNotIn("Old",result)

    def test_singlish(self):
        text = "Friday mage porondu tika ikmanata balala denna"
        first = self.ask(text)
        self.assertIn("high",first)
        self.assertEqual(first,self.ask(text))
        self.queue.tick(None)
        self.assertIn("Ithiri porondu", self.ask("task status "+first.split()[0]))

    def test_multistep(self):
        key = self.ask("Please check system health and list my pending tasks, no rush").split()[0]
        self.queue.tick(None)
        self.assertIn("1/2",self.ask("show progress of task "+key))
        self.queue.tick(None)
        result = self.ask("show result of task "+key)
        self.assertIn("low",result)
        self.assertIn("MT5 snapshot",result)

    def test_no_unsafe_cancel(self):
        key = self.ask("check system health").split()[0]
        for prefix in ("do not cancel task ","explain how to cancel task ","retry and cancel task "):
            self.ask(prefix+key)
        self.assertIn("queued", self.ask("show my tasks"))
        self.assertIn("cancelled",self.ask("please cancel task "+key))

    def test_unsupported(self):
        for text in ("don't check system health","mage porondu balanna epa",
                     "email my commitments report","show commitments due today",
                     "show my commitments tomorrow","compare A and B by score"):
            self.assertTrue(self.ask(text))
        self.assertFalse(self.queue.path.exists())

    def test_preserve_routes(self):
        for text in ("show my forex signal status","check MT5 system health",
                     "remember commitment check system health = later",
                     "compare | speed=2 | A: 8 | B: 9","what did I promise","hello"):
            self.assertIsNone(delegation.parse(text))

    def test_comparison(self):
        key = self.ask("compare Alpha 8 and Beta 7 out of 10").split()[0]
        self.queue.tick(None)
        self.assertIn("alpha",self.ask("task status "+key).lower())

    def test_private_reply(self):
        async def run():
            with patch("app.access_control.get_configured_telegram_owner_id",return_value=5), \
                 patch("app.access_control.is_verified_telegram_owner",return_value=True):
                text = "please list my commitments"
                blocked = await private_memory.telegram(SimpleNamespace(),None,6,text)
                self.assertIn("Private owner",blocked)
                self.assertFalse(self.queue.path.exists())
                worker = asyncio.create_task(private_memory.telegram(SimpleNamespace(),None,5,text))
                for _ in range(50):
                    await asyncio.sleep(.02)
                    if self.queue.tick(None):
                        break
                self.assertIn("Pending commitments",await worker)
        asyncio.run(run())
