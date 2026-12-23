import asyncio
from contextlib import asynccontextmanager
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from app.runtime_lifecycle import single_backend, finish, stop_tasks, DRAIN_SECONDS


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    def test_lock(self):
        with TemporaryDirectory() as d:
            path = Path(d)/"instance.lock"
            cmd = [sys.executable,"-B","-c",
                   "from app.runtime_lifecycle import single_backend; from pathlib import Path; import sys\n"
                   "try:\n with single_backend(Path(sys.argv[1])): pass\n"
                   "except RuntimeError: sys.exit(23)", str(path)]
            with single_backend(path):
                self.assertEqual(subprocess.run(cmd,timeout=10).returncode,23)
            self.assertEqual(subprocess.run(cmd,timeout=10).returncode,0)

    async def test_cancel_together(self):
        release = asyncio.Event()
        async def worker(first):
            try:
                await asyncio.sleep(90)
            finally:
                if first:
                    await release.wait()
                else:
                    release.set()
        jobs=[asyncio.create_task(worker(x)) for x in (True,False)]
        await asyncio.sleep(0)
        result=await stop_tasks([("first",jobs[0],1),("other",jobs[1],1),("unused",None,1)])
        self.assertEqual(result,[True,True])
        self.assertTrue(release.is_set())

    async def test_timeout_and_failure_are_isolated(self):
        async def broken():
            raise RuntimeError("test")
        with self.assertLogs("uvicorn.error",level="ERROR"):
            self.assertFalse(await finish("broken",broken()))
            self.assertFalse(await finish("timeout",asyncio.sleep(10),.05))
        self.assertTrue(await finish("remaining",asyncio.sleep(0)))

    async def test_websocket_shutdown_and_port_reuse(self):
        import uvicorn
        import websockets
        from fastapi import FastAPI,WebSocket
        closed=asyncio.Event()
        @asynccontextmanager
        async def cycle(app):
            yield
            closed.set()
        app=FastAPI(lifespan=cycle)
        @app.websocket("/ws")
        async def ws(conn:WebSocket):
            await conn.accept()
            await conn.send_text("ok")
            await conn.receive()
        config=uvicorn.Config(app,host="127.0.0.1",port=0,timeout_graceful_shutdown=DRAIN_SECONDS,
                              log_config=None,access_log=False)
        for _ in range(2):
            closed.clear()
            server=uvicorn.Server(config)
            run=asyncio.create_task(server.serve())
            try:
                async with asyncio.timeout(8):
                    while not server.started:
                        if run.done():
                            await run
                            self.fail("server stopped before startup")
                        await asyncio.sleep(.02)
                    port=server.servers[0].sockets[0].getsockname()[1]
                    config.port=port
                    async with websockets.connect(f"ws://127.0.0.1:{port}/ws") as client:
                        self.assertEqual(await client.recv(),"ok")
                        server.should_exit=True
                        await client.wait_closed()
                        self.assertEqual(client.close_code,1012)
                    await run
                    self.assertTrue(closed.is_set())
            finally:
                server.should_exit=True
                await asyncio.wait_for(run,5)
