import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

from app import autonomous_tasks as jobs, private_memory, task_planner as ai
from memory.private_context import Vault


class Planner(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Vault(Path(tmp.name))
        self.q = jobs.Queue(self.store)
        self.enterContext(patch.object(jobs,"queue",self.q))
        self.model = self.enterContext(patch.object(ai,"generate",return_value='{"steps":["health","project"]}'))
        self.owner = self.enterContext(patch("app.access_control.get_configured_telegram_owner_id",return_value=7))
        self.send = AsyncMock()
        self.state = SimpleNamespace(telegram=SimpleNamespace(running=True,
            application=SimpleNamespace(bot=SimpleNamespace(send_message=self.send))),
            agent=SimpleNamespace(_tool_declarations=lambda:[SimpleNamespace(name="calendar_google")]))
        self.text = "Friday, delegate: list projects and check system health"

    async def submit(self,text=None):
        text = text or self.text
        self.assertTrue(private_memory.command(text))
        return await private_memory.chat_answer(text,("web","test"),"web")

    async def test_end_to_end(self):
        self.store.apply("add",kind="project",label="SecretAlpha",value="private notes")
        result = await self.submit()
        self.assertIn("health → project",result)
        key = result.split()[-1]
        self.assertNotIn("SecretAlpha",str(self.model.call_args))
        self.assertTrue(self.q.tick(self.state))
        self.assertIn("1/2",self.q.control("status",key))
        await jobs.notify(self.state,self.q)
        self.send.assert_not_called()
        restored = jobs.Queue(self.store)
        self.assertTrue(restored.tick(self.state))
        self.assertIn("SecretAlpha",restored.control("status",key))
        await asyncio.gather(jobs.notify(self.state,restored),jobs.notify(self.state,restored))
        self.send.assert_awaited_once()
        self.assertEqual(self.send.call_args.kwargs["chat_id"],7)
        self.assertNotIn("SecretAlpha",str(self.send.call_args))
        self.assertIn(key,str(self.send.call_args))
        self.assertNotIn(b"SecretAlpha",self.q.path.read_bytes())

    async def test_invalid_plan(self):
        for doc in ({"steps":["shell"]},{"steps":["health"]},{"steps":["health","project","project"]},
                    {"steps":["project","health"],"chat_id":21},{"steps":[{}]}, {"steps":[]}):
            self.model.return_value=json.dumps(doc)
            self.assertEqual(ai.GUIDE,await self.submit())
        self.assertFalse(self.q.path.exists())

    async def test_no_quota_or_orders(self):
        for text in ("delegate: buy GOLD","delegate: check projects and email them",
                     "delegate: show projects password=abc","delegate: restart MT5",
                     "delegate: check projects and delete everything","delegate: monitor system health"):
            self.assertEqual(ai.GUIDE,await self.submit(text))
        self.model.assert_not_called()
        self.assertFalse(self.q.path.exists())

    async def test_no_access(self):
        self.assertIn("Private owner",await private_memory.telegram(SimpleNamespace(),None,11,self.text))
        self.model.assert_not_called()

    async def test_fallback(self):
        self.model.side_effect = TimeoutError()
        self.assertIn("local fallback",await self.submit())
        self.assertIn("project → health",await self.submit())
        self.assertEqual(1,len(self.q.answer("task list").splitlines()))

    async def test_cancel(self):
        key=(await self.submit()).split()[-1]
        self.q.tick(self.state)
        self.q.control("cancel",key)
        self.assertFalse(self.q.tick(self.state))
        await jobs.notify(self.state,self.q)
        self.send.assert_not_called()

    async def test_invalid_result(self):
        key=(await self.submit()).split()[-1]
        with patch.object(self.q,"execute",return_value="unrelated"):
            self.q.tick(self.state)
            self.q.tick(self.state)
        self.assertIn("failed",self.q.control("status",key))

    async def test_changed_recipient(self):
        await self.submit()
        self.q.tick(self.state)
        self.q.tick(self.state)
        self.owner.return_value=8
        await jobs.notify(self.state,self.q)
        self.send.assert_not_called()

    async def test_uncertain_delivery(self):
        key=(await self.submit()).split()[-1]
        self.q.tick(self.state)
        self.q.tick(self.state)
        self.send.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            await jobs.notify(self.state,self.q)
        await jobs.notify(self.state,self.q)
        self.send.assert_awaited_once()
        self.assertIn("unknown",self.q.control("status",key))

    async def test_multilingual(self):
        self.model.return_value='{"steps":["agenda","decision","capabilities"]}'
        for text in ("මේ වැඩ ටික කරන්න මගේ පොරොන්දු තීරණ සහ හැකියා බලන්න",
                     "me wada tika karanna mage porondu theerana saha skills balanna"):
            key=(await self.submit(text)).split()[-1]
            for _ in range(3):
                self.assertTrue(self.q.tick(self.state))
            self.assertIn("Calendar",self.q.control("status",key))

    async def test_semantic(self):
        text = "Delegate: find out whether everything is running normally"
        self.model.return_value=json.dumps({"steps":["health"],"evidence":{"health":"running normally"}})
        self.assertIn("health",await self.submit(text))
        self.model.return_value=json.dumps({"steps":["project"],"evidence":{"project":"invented"}})
        self.assertEqual(ai.GUIDE,await self.submit(text))

    async def test_reordered_duplicate(self):
        key=(await self.submit()).split()[-1]
        self.model.return_value='{"steps":["project","health"]}'
        self.assertEqual(key,(await self.submit()).split()[-1])

    async def test_regular_routes(self):
        for text in ("check system health","task list","show my commitments",
                     "remember project health = decision","show forex projects and decisions"):
            self.assertFalse(ai.matches(text))
        self.assertTrue(ai.matches("show my projects and decisions"))
        self.model.assert_not_called()
