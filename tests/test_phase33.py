import asyncio
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from app import autonomous_tasks as jobs
from memory.private_context import Vault


class ParallelTasks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.q = jobs.Queue(Vault(Path(tmp.name)))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=2))

    def approved(self,text):
        key = self.q.stage("Delegate: "+text,None).split()[-1]
        self.assertIn("queued",self.q.control("approve",key))
        return key

    def status(self,key):
        return self.q.control("status",key)

    def test_two_slots_priority_and_competing_dispatch(self):
        low = self.q.submit("pending","low")
        keys = [self.q.submit(s,"high") for s in ("health","compare | a=1 | x: 9 | y: 8")]
        both = threading.Barrier(2,timeout=5)
        def read(step,*args):
            both.wait()
            if jobs.Queue(self.q.store).tick(None,self.pool):
                raise AssertionError("overlapping claim")
            both.wait()
            return step
        with patch.object(self.q,"execute",side_effect=read):
            self.q.tick(None,self.pool)
        for key in keys:
            self.assertIn("done",self.status(key))
        self.assertIn("queued",self.status(low))

    def test_parallel_google_then_exclusive_export(self):
        key = self.approved("check gmail and calendar and save report")
        gate = threading.Barrier(2,timeout=5)
        def gmail(*a,**k):
            gate.wait()
            return [{"subject":"Mail A"}]
        def calendar(*a,**k):
            gate.wait()
            return [{"summary":"Event B","start_local":"10:00"}]
        with patch("plugins.email_gmail._list_recent",gmail), patch("plugins.calendar_google.list_events_for_date",calendar):
            self.q.tick(None,self.pool)
        self.assertIn("2/3",self.status(key))
        self.assertFalse((self.q.store.root/"reports").exists())
        other = self.q.submit("pending","low")
        jobs.Queue(self.q.store).tick(None,self.pool)
        self.assertIn("queued",self.status(other))
        report = (self.q.store.root/"reports"/f"Friday-{key}.txt").read_text(encoding="utf8")
        self.assertLess(report.index("Mail A"),report.index("Event B"))

    def test_read_failure_blocks_export(self):
        key = self.approved("check gmail and calendar and save report")
        with patch("plugins.email_gmail._list_recent",side_effect=OSError), patch("plugins.calendar_google.list_events_for_date",return_value=[]):
            self.q.tick(None,self.pool)
        self.assertIn("failed",self.status(key))
        self.assertFalse(self.q.tick(None,self.pool))
        self.assertFalse((self.q.store.root/"reports").exists())

    def test_failure_isolated(self):
        first = self.q.submit("health","normal")
        other = self.q.submit("pending","normal")
        with patch("app.autonomous_tasks.snapshot",side_effect=OSError()):
            self.q.tick(None,self.pool)
        self.assertIn("retry",self.status(first))
        self.assertIn("done",self.status(other))

    def test_cancel_drops_both_outputs(self):
        key = self.q.submit("brief","normal")
        def work(*args):
            self.q.control("cancel",key)
            return "obsolete"
        with patch.object(self.q,"execute",side_effect=work):
            self.q.tick(None,self.pool)
        self.assertIn("cancelled",self.status(key))
        self.assertIn("0/2",self.status(key))

    def test_exclusive_ai_and_utilities(self):
        for label in ("dev plan: small text editor","open notepad","remind me 2099-01-01 12:00: Read"):
            key = self.approved(label)
            other = self.q.submit("health","low")
            with patch("app.skill_actions.run",return_value="ok") as action:
                self.q.tick(None,self.pool)
                action.assert_called_once()
            self.assertIn("done",self.status(key))
            self.assertIn("queued",self.status(other))
            self.q.control("cancel",other)

    def test_resource_limits(self):
        with patch("psutil.cpu_count",return_value=4),patch("psutil.cpu_percent",return_value=20) as cpu, \
                patch("psutil.virtual_memory",return_value=NS(percent=45,available=2**31)) as memory:
            self.assertEqual(2,jobs.capacity())
            cpu.return_value=80
            self.assertEqual(1,jobs.capacity())
            cpu.return_value=10
            memory.return_value.percent=85
            self.assertEqual(1,jobs.capacity())
            memory.return_value.percent=10
            memory.return_value.available=512
            self.assertEqual(1,jobs.capacity())
            memory.side_effect=OSError()
            self.assertEqual(1,jobs.capacity())

    def test_serial_fallback_and_idle(self):
        key = self.q.submit("brief","normal")
        with patch.object(jobs,"capacity",return_value=1) as check:
            self.q.dispatch(None,self.pool)
            self.assertIn("1/2",self.status(key))
            self.q.dispatch(None,self.pool)
            self.assertIn("done",self.status(key))
            self.assertFalse(self.q.dispatch(None,self.pool))
            self.assertEqual(2,check.call_count)

    def test_async_worker_keeps_default_pool_free(self):
        key = self.q.submit("brief","normal")
        names = set()
        gate = threading.Barrier(2,timeout=5)
        release = threading.Event()
        def work(step,*args):
            names.add(threading.current_thread().name)
            gate.wait()
            if not release.wait(5):
                raise TimeoutError()
            return step
        async def scenario():
            loop=asyncio.get_running_loop()
            loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
            task=asyncio.create_task(jobs.run(NS()))
            try:
                for _ in range(300):
                    if len(names)==2:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(len(names),2)
                self.assertTrue(all(n.startswith("private-read") for n in names))
                self.assertEqual(42,await asyncio.wait_for(asyncio.to_thread(lambda:42),1))
                release.set()
                for _ in range(300):
                    if "done" in self.status(key):
                        break
                    await asyncio.sleep(.01)
                self.assertIn("done",self.status(key))
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        with patch.object(jobs,"queue",self.q),patch.object(jobs,"capacity",return_value=2),patch.object(self.q,"execute",side_effect=work):
            asyncio.run(scenario())
