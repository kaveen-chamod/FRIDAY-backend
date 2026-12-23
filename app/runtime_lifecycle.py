"""One backend per workspace and bounded, observable async cleanup."""
import asyncio
import logging
import os
import time
from contextlib import contextmanager
from pathlib import Path

LOG = logging.getLogger("uvicorn.error")
DRAIN_SECONDS = 12
LOCK = Path(__file__).resolve().parents[1] / "config" / "friday.runtime.lock"


@contextmanager
def single_backend(path=LOCK):
    # Do not unlink the file. Kernel locks are released on process death,
    # including crashes, and unlinking can give another process a new inode.
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("Friday workspace lock unavailable. Check for a running backend.") from exc
        yield


def _consume(task):
    if not task.cancelled():
        task.exception()


async def finish(name, work, seconds=10):
    """A stalled cleanup must not prevent unrelated services being closed."""
    started = time.monotonic()
    LOG.info("Shutdown stage %s starting", name)
    task = asyncio.ensure_future(work)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if not done:
        task.cancel()
        task.add_done_callback(_consume)
        LOG.error("Shutdown stage %s timed out after %ss", name, seconds)
        return False
    if not task.cancelled() and task.exception() is not None:
        LOG.error("Shutdown stage %s failed (%s)", name, type(task.exception()).__name__)
        return False
    if not task.cancelled() and task.result() is False:
        LOG.warning("Shutdown stage %s returned false (skipped or incomplete)", name)
        return False
    LOG.info("Shutdown stage %s finished in %.2fs", name, time.monotonic() - started)
    return True


async def stop_tasks(entries):
    # Signal every task before waiting for any individual cleanup.
    active = [(name,task,seconds) for name,task,seconds in entries if task is not None]
    for _,task,_ in active:
        if not task.done():
            task.cancel()
    return await asyncio.gather(*(finish(name,task,seconds) for name,task,seconds in active))
