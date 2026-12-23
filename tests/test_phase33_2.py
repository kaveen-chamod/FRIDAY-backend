import asyncio
import logging
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import RetryAfter
from app import autonomous_tasks as jobs, task_planner as planner
from app.startup_checks import TelethonDiagnostic, loadable_tool
from memory.private_context import Vault


class Startup(unittest.TestCase):
    def test_tool_metadata_before_execution(self):
        record = dict(name="test_tool",status="deployed",source="def run(): return 42")
        self.assertFalse(loadable_tool(record))
        for code in ("raise RuntimeError()", "def f():\n    TOOL = {}", "bad syntax!"):
            self.assertFalse(loadable_tool(dict(record,source=code)))
        for code in ("TOOL = {}", "class Module:\n    TOOL: dict = {}"):
            for status in ("staged","quarantined","deployed"):
                self.assertEqual(loadable_tool(dict(record,source=code,status=status)),status=="deployed")

    def test_ssl_diagnostic(self):
        f=TelethonDiagnostic()
        log=logging.getLogger("telethon.crypto.libssl")
        for message in ('no library called "ssl" found','certificate failure'):
            r=log.makeRecord(log.name,logging.INFO,"test",1,"Failed to load SSL library: %s (%s)",
                             (OSError,message),None)
            self.assertTrue(f.filter(r))
            self.assertIn("Optional" if "library" in message else "certificate failure",r.getMessage())
        self.assertTrue(ssl.create_default_context().check_hostname)
        from telethon.crypto import aes
        self.assertTrue(aes)


class Stability(unittest.IsolatedAsyncioTestCase):
    async def test_fast_path(self):
        with patch.object(planner,"generate") as model:
            t=time.perf_counter()
            for _ in range(20):
                spec,_,mode=await planner.plan_async("Friday, delegate: check system health and list available skills")
                self.assertEqual(mode,"local")
                self.assertEqual(planner.steps_for(spec),["health","capabilities"])
            print("20 local plans ms",round(1000*(time.perf_counter()-t),2))
            model.assert_not_called()

    async def test_timeout_and_saturation(self):
        release=threading.Event()
        def provider(*a,**kw):
            release.wait(3)
            return '{"steps":["project","health"]}'
        with patch.object(planner,"generate",side_effect=provider) as model,patch.object(planner,"PLAN_TIMEOUT",.04):
            try:
                text="delegate: list projects and check system health"
                for _ in range(2):
                    self.assertEqual((await planner.plan_async(text))[2],"local fallback")
                with self.assertRaises(TimeoutError):
                    await planner.plan_async("delegate: figure out what is running")
                self.assertEqual(1,model.call_count)
            finally:
                release.set()
                await asyncio.wrap_future(planner._PROVIDER.submit(lambda:None))

    async def test_guard(self):
        with patch.object(planner,"generate") as model:
            for text in ("delegate: show projects and delete files","delegate: check MT5 system health"):
                with self.assertRaises(ValueError):
                    await planner.plan_async(text)
            model.assert_not_called()

    def setup_job(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now=100
        self.q=jobs.Queue(Vault(Path(tmp.name)),lambda:self.now)
        self.key=self.q.submit("bundle|all|en|health","normal",7)
        self.send=AsyncMock()
        self.state=NS(telegram=NS(running=True,application=NS(bot=NS(send_message=self.send))))
        self.enterContext(patch("app.access_control.get_configured_telegram_owner_id",return_value=7))
        self.q.tick(self.state)

    async def test_rate_limit_restart(self):
        self.setup_job()
        self.send.side_effect=[RetryAfter(10),True]
        await jobs.notify(self.state,self.q)
        q=jobs.Queue(self.q.store,lambda:self.now)
        self.now+=9
        await jobs.notify(self.state,q)
        self.assertEqual(1,self.send.await_count)
        self.now+=1
        await jobs.notify(self.state,q)
        self.assertIn("sent",q.control("status",self.key))
        self.assertEqual(2,self.send.await_count)

    async def test_retry_budget(self):
        self.setup_job()
        self.send.side_effect=RetryAfter(1)
        for _ in range(6):
            await jobs.notify(self.state,self.q)
            self.now+=2
        self.assertEqual(3,self.send.await_count)
        self.assertIn("rate_limited",self.q.control("status",self.key))

    async def test_notification_not_blocking_dispatch(self):
        self.setup_job()
        active=asyncio.Event()
        async def slow(**kwargs):
            active.set()
            await asyncio.sleep(20)
        self.send.side_effect=slow
        work=self.q.submit("brief","high")
        with patch.object(jobs,"queue",self.q),patch.object(jobs,"capacity",return_value=1):
            worker=asyncio.create_task(jobs.run(self.state))
            try:
                await asyncio.wait_for(active.wait(),2)
                for _ in range(100):
                    if "done" in self.q.control("status",work):
                        break
                    await asyncio.sleep(.01)
                self.assertIn("done",self.q.control("status",work))
            finally:
                worker.cancel()
                await asyncio.gather(worker,return_exceptions=True)
