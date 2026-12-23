import asyncio
from contextlib import nullcontext
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, AsyncMock

if __package__:
    from . import backend_monitor as service
else:
    import backend_monitor as service


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(service, "analysis_loop", new_callable=AsyncMock))
        self.enterContext(patch.object(service.os, "name", "nt"))
        self.env = self.enterContext(patch.dict(service.os.environ, FOREX_MONITOR_ENABLED="true"))
        self.settings = self.enterContext(patch.object(service.sync, "settings", return_value={service.sync.PREFIX:"fixture"}))
        self.lock = self.enterContext(patch.object(service.sync, "single_writer", return_value=nullcontext()))
        self.watch = self.enterContext(patch.object(service.sync, "run", new_callable=AsyncMock))

    async def test_disabled(self):
        self.env["FOREX_MONITOR_ENABLED"] = "false"
        await service.monitor()
        self.settings.assert_not_called()

    async def test_http_log_filter_redacts_bot_api_credentials(self):
        record = service.logging.LogRecord(
            "httpx", service.logging.INFO, "test", 1,
            "request to https://api.telegram.org/bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456/getUpdates",
            (), None,
        )
        self.assertTrue(service._BotTokenRedactor().filter(record))
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", record.getMessage())
        self.assertIn("[REDACTED]", record.getMessage())

    async def test_resource_warning_only_after_sustained_load(self):
        watch = service.ResourceWatch()
        watch.process = unittest.mock.Mock()
        watch.process.cpu_percent.return_value = 0
        watch.process.memory_percent.side_effect = [30,30,30,30,5]
        with patch.object(service.LOG, "warning") as warning:
            for expected in (0,0,1,1,1):
                watch.next_check = 0
                watch.check()
                watch.check()
                self.assertEqual(warning.call_count,expected)
        self.assertEqual(watch.streak,0)

    async def test_local_report_updates(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "channel.json"
            path.write_text("[]")
            version = service.analyze(path)
            report = path.with_name("monitor.replay.json")
            self.assertEqual(service.analyze(path, version), version)
            path.write_text('[{"timestamp":"2026-01-01T00:00:00Z","text":"fixture"}]')
            self.assertNotEqual(service.analyze(path, version), version)
            data = service.json.loads(report.read_text())
            self.assertEqual(data["processed_events"], 1)
            self.assertEqual(data["simulated_trades"], 0)

    async def test_no_login_prompt(self):
        self.settings.return_value = {}
        await service.monitor()
        self.watch.assert_not_awaited()

    async def test_busy_then_takeover(self):
        self.lock.side_effect = [service.sync.ArchiveBusy(), nullcontext()]
        with patch.object(service.asyncio, "sleep", new_callable=AsyncMock) as pause:
            await service.monitor()
            pause.assert_awaited_once_with(15)
        self.watch.assert_awaited_once_with(True)

    async def test_session_error_isolated(self):
        self.watch.side_effect = PermissionError("fixture")
        await service.monitor()
        self.watch.assert_awaited_once_with(True)

    async def test_shutdown(self):
        started, stopped = asyncio.Event(), asyncio.Event()
        async def watch(enabled):
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()
        self.watch.side_effect = watch
        task = asyncio.create_task(service.monitor())
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(stopped.is_set())
