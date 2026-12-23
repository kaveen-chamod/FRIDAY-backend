import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app import autonomous_tasks as jobs, private_memory
from memory.private_context import Vault


class Tasks(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = 100
        self.store = Vault(Path(folder.name))
        self.q = jobs.Queue(self.store, lambda: self.now)

    def test_priority_and_restart(self):
        low = self.q.submit("health","low")
        key = self.q.submit("brief","high")
        self.assertEqual(key,self.q.submit("brief","high"))
        self.q.tick(None)
        self.assertIn("1/2", self.q.answer("task status "+key))
        self.assertIn("0/1", self.q.control("status",low))
        q = jobs.Queue(self.store, lambda: self.now)
        with patch.object(self.store,"apply",side_effect=AssertionError):
            q.tick(None)
        self.assertIn("MT5 snapshot",q.control("status",key))
        self.assertIn("Pending 0",q.control("status",key))

    def test_expired_claim(self):
        key = self.q.submit("health","normal")
        with patch.object(self.q,"execute",side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.q.tick(None)
        self.assertFalse(self.q.tick(None))
        self.now += 61
        jobs.Queue(self.store,lambda:self.now).tick(None)
        self.assertIn("done",self.q.control("status",key))

    def test_retry_limit(self):
        key = self.q.submit("health","normal")
        with patch.object(self.q,"execute",side_effect=OSError("private detail")):
            for delay in (5,10,20):
                self.assertTrue(self.q.tick(None))
                self.assertFalse(self.q.tick(None))
                self.now += delay
        self.assertIn("failed",self.q.control("status",key))
        self.assertNotIn("private detail",self.q.control("status",key))
        self.q.answer("task retry "+key)
        self.q.tick(None)
        self.assertIn("done",self.q.control("status",key))

    def test_cancel_during_work(self):
        key = self.q.submit("brief","normal")
        with patch.object(self.q,"execute",side_effect=lambda *a:self.q.control("cancel",key)):
            self.q.tick(None)
        self.assertIn("cancelled",self.q.control("retry",key))
        self.assertFalse(self.q.tick(None))

    def test_verified_result(self):
        key = self.q.submit("pending","normal")
        with patch.object(self.q,"execute",return_value=" "):
            self.q.tick(None)
        self.assertIn("failed",self.q.control("status",key))

    def test_private_route(self):
        text = "Friday task high compare | speed=2 | SecretName: 8 | B: 7"
        self.assertTrue(private_memory.command(text))
        with patch.object(jobs,"queue",self.q):
            key = private_memory.answer(text,("web","test")).split()[0]
        self.q.tick(None)
        self.assertIn("SecretName",self.q.control("status",key))
        self.assertNotIn(b"SecretName", self.q.path.read_bytes())

    def test_reject(self):
        for spec in ("buy GOLD","health | delete","send mail","shell"):
            self.assertEqual(jobs.HELP,self.q.answer("task "+spec))
        self.assertFalse(self.q.path.exists())

    def test_owner_only(self):
        with patch("app.access_control.get_configured_telegram_owner_id",return_value=42):
            self.assertIn("Private owner",asyncio.run(private_memory.telegram(None,None,43,"task list")))

    def test_worker(self):
        async def scenario():
            self.q.submit("brief","normal")
            with patch.object(jobs,"queue",self.q), patch.object(jobs.asyncio,"sleep",side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await jobs.run(None)
            self.assertIn("done",self.q.answer("task list"))
        asyncio.run(scenario())
