"""Read-only Telegram service for the Friday backend. No interactive login."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import subprocess
from pathlib import Path
import time

if __package__:
    from . import telegram_sync as sync
else:
    import telegram_sync as sync

LOG = logging.getLogger("friday.forex")


class _BotTokenRedactor(logging.Filter):
    """Keep Telegram Bot API credentials out of HTTP request logs."""
    _TOKEN = re.compile(r"(?i)(bot)\d+:[A-Za-z0-9_-]{20,}")

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = self._TOKEN.sub(r"\1[REDACTED]", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _protect_http_logs():
    logger = logging.getLogger("httpx")
    if not any(isinstance(item, _BotTokenRedactor) for item in logger.filters):
        logger.addFilter(_BotTokenRedactor())


class ResourceWatch:
    """Sample the shared Friday process once per minute and warn on transitions."""
    def __init__(self):
        self.next_check = 0
        self.process = None
        self.streak = 0

    def check(self):
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + 60
        try:
            if self.process is None:
                import psutil
                self.process = psutil.Process()
            cpu = self.process.cpu_percent(None) / (os.cpu_count() or 1)
            ram = self.process.memory_percent()
            self.streak = self.streak + 1 if cpu >= 75 or ram >= 25 else 0
            if self.streak == 3:
                LOG.warning("Friday backend elevated usage for three samples: CPU %.1f%% RAM %.1f%%", cpu, ram)
        except Exception as exc:
            self.next_check = now + 3600
            LOG.info("Process metrics unavailable (%s)", type(exc).__name__)


def analyze(path, previous=None):
    """Rebuild message-only diagnostics from a single local archive snapshot."""
    if not path.is_file():
        return None
    stat = path.stat()
    version = (stat.st_mtime_ns, stat.st_size)
    output = path.with_name("monitor.replay.json")
    if version == previous and output.exists():
        return previous
    if __package__:
        from .replay import Replay, load
    else:
        from replay import Replay, load
    sim = Replay(load(path), mode="message")
    try:
        report = sim.run()
        report["archive_mtime_ns"] = version[0]
        report["archive_bytes"] = version[1]
        temp = output.with_suffix(".tmp")
        temp.write_text(json.dumps(report, indent=2), encoding="utf-8")
        temp.replace(output)
    finally:
        sim.close()
    return version


async def advice_loop():
    if __package__:
        from .forex_ai import Advisor
    else:
        from forex_ai import Advisor
    try:
        advisor = Advisor(sync.HISTORY)
    except ValueError:
        LOG.warning("Forex AI settings invalid. Local analysis continues.")
        return
    try:
        refresh = 0
        while True:
            await asyncio.sleep(.5)
            if sync.HISTORY.exists():
                try:
                    status = await asyncio.to_thread(advisor.process)
                    if status or time.monotonic() >= refresh:
                        await asyncio.to_thread(advisor.report)
                        refresh = time.monotonic() + 60
                except Exception as exc:
                    LOG.warning("Forex AI paused (%s)", type(exc).__name__)
                    await asyncio.sleep(60)
    finally:
        advisor.stopped = True


async def market_loop(script="live_feed.py"):
    """Use the isolated MT5 interpreter and close its input when Friday stops."""
    root = Path(__file__).resolve().parent
    python = root / ".venv" / "Scripts" / "python.exe"
    if not python.exists():
        LOG.warning("Forex MT5 environment unavailable")
        return
    env = {k:v for k,v in os.environ.items() if k.upper() in {
        "SYSTEMROOT","WINDIR","PATH","TEMP","TMP","USERPROFILE","APPDATA","LOCALAPPDATA",
        "PROGRAMDATA","PROGRAMFILES","COMSPEC","FOREX_PAPER_LOT","FOREX_DEMO_LOT","FOREX_DEMO_EXECUTION_ENABLED",
        "FOREX_AI_ENABLED","FRIDAY_TELEGRAM_OWNER_ID","FOREX_MT5_AUTOSTART_ENABLED"}}
    env["FOREX_SYNC_PID"]=str(os.getpid())
    while True:
        proc = None
        try:
            proc = subprocess.Popen([str(python),"-B",script,"--worker"],
                stdin=subprocess.PIPE,cwd=root,env=env,creationflags=subprocess.CREATE_NO_WINDOW)
            while proc.poll() is None:
                await asyncio.sleep(2)
        except OSError as exc:
            LOG.warning("Forex price feed unavailable (%s)",type(exc).__name__)
        finally:
            if proc:
                proc.stdin.close()
                try:
                    await asyncio.to_thread(proc.wait,timeout=12)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    await asyncio.to_thread(proc.wait,timeout=5)
        await asyncio.sleep(60)


async def analysis_loop():
    if __package__:
        from .incremental import Analyzer
        from .paper_service import PaperMonitor
    else:
        from incremental import Analyzer
        from paper_service import PaperMonitor
    worker = Analyzer(sync.HISTORY)
    paper = PaperMonitor(sync.HISTORY)
    resources = ResourceWatch()
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="forex-analysis")
    advice = None
    prices = None
    observer = None
    alerts = None
    if os.getenv("FOREX_OWNER_NOTIFICATIONS_ENABLED", "true").lower() == "true":
        if __package__:
            from .owner_notifications import notification_loop
        else:
            from owner_notifications import notification_loop
        alerts = asyncio.create_task(notification_loop(sync.HISTORY), name="forex-owner-alerts")
    if os.name == "nt" and os.getenv("FOREX_MT5_MONITOR_ENABLED","true").lower()=="true":
        prices = asyncio.create_task(market_loop(),name="forex-demo-quotes")
        observer = asyncio.create_task(market_loop("risk_observer.py"),name="forex-risk-observer")
    if os.getenv("FOREX_AI_ENABLED", "false").lower() == "true":
        advice = asyncio.create_task(advice_loop(), name="forex-ai-review")
    try:
        while True:
            try:
                resources.check()
                await loop.run_in_executor(pool, worker.update)
                if worker.sim is not None:
                    try:
                        await loop.run_in_executor(pool, paper.update, worker.high,
                                                   os.getenv("FOREX_PAPER_LOT", "0.01"))
                    except Exception as exc:
                        LOG.warning("Paper report unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(.75)
            except Exception as exc:
                LOG.warning("Forex offline analysis paused (%s).", type(exc).__name__)
                await asyncio.sleep(60)
    finally:
        children = [task for task in (prices, observer, alerts, advice) if task is not None]
        for task in children:
            task.cancel()
        try:
            await asyncio.gather(*children, return_exceptions=True)
            await loop.run_in_executor(pool, worker.close)
        finally:
            pool.shutdown(wait=False)


async def monitor():
    if os.name!="nt" or os.getenv("FOREX_CLOUD_ENABLED","").lower()!="true" or not __package__:
        return await _monitor()
    from . import cloud_sync
    task=asyncio.create_task(cloud_sync.run(),name="forex-cloud-mirror")
    try:
        return await _monitor()
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)


async def _monitor():
    if os.name != "nt" or os.getenv("FOREX_MONITOR_ENABLED", "true").strip().lower() not in ("true", "1", "yes"):
        return
    _protect_http_logs()
    waiting = False
    while True:
        try:
            if sync.PREFIX not in sync.settings():
                LOG.warning("Forex monitor inactive. Enroll with TelegramMonitor.cmd first.")
                return
            with sync.single_writer():
                LOG.info("Starting Forex Telegram monitoring (read-only)")
                analysis = asyncio.create_task(analysis_loop(), name="forex-message-analysis")
                capture = asyncio.create_task(sync.run(True), name="forex-telegram-capture")
                try:
                    # Do not wait on a network disconnect before closing worker pipes.
                    await asyncio.shield(capture)
                finally:
                    for task in (analysis, capture):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(analysis, capture, return_exceptions=True)
                return
        except sync.ArchiveBusy:
            if not waiting:
                LOG.info("Forex monitor already running. Waiting for archive lock.")
                waiting = True
            await asyncio.sleep(15)
        except (ConnectionError, TimeoutError):
            LOG.warning("Forex monitor disconnected. Retrying in 60 seconds.")
            await asyncio.sleep(60)
        except (Exception, SystemExit) as exc:
            LOG.warning("Forex monitor stopped (%s). Check Telegram session and private channel.", type(exc).__name__)
            return
