"""Isolated recurring steps and bounded failure diagnostics. No retries of actions."""
import asyncio
import logging
import time
from dataclasses import dataclass

logger = logging.getLogger("friday.workers")


@dataclass
class Cycle:
    failures: int = 0
    last_success: float | None = None
    error: str | None = None

    async def run(self, name, step, **kwargs):
        try:
            value = await step(**kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failures += 1
            self.error = type(exc).__name__
            if self.failures & (self.failures - 1) == 0:
                logger.warning("worker=%s failures=%d exception=%s", name, self.failures, self.error)
            return None
        if self.failures:
            logger.info("worker=%s recovered after %d failures", name, self.failures)
        self.failures = 0
        self.error = None
        self.last_success = time.monotonic()
        return value


async def run_step(worker, name, step, **kwargs):
    checks = vars(worker).setdefault("_cycle_health", {})
    return await checks.setdefault(name, Cycle()).run(name, step, **kwargs)


async def supervise(worker, loop):
    """Restart only a failed scheduling loop, never replay a dispatched action."""
    delay = 2
    while worker._running:
        started = time.monotonic()
        try:
            await loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("loop=%s error=%s",type(worker).__name__,type(exc).__name__)
        if not worker._running or asyncio.current_task().cancelling():
            return
        if time.monotonic()-started > 300:
            delay = 2
        worker._recovering = True
        try:
            await asyncio.sleep(delay)
        finally:
            worker._recovering = False
        delay = min(60,delay*2)


def worker_state(worker, task):
    from app.service_status import task_state
    state = task_state(task)
    if state=="running" and getattr(worker,"_recovering",False):
        return "recovering"
    if state == "running" and any(x.failures for x in getattr(worker,"_cycle_health",{}).values()):
        return "degraded"
    return state
