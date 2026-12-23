"""
app/telegram_alert_queue.py — Durable SQLite-backed Telegram Alert Retry Queue.

Guarantees:
- Persistent delivery tracking in SQLite across application restarts.
- Priority scheduling (emergency alerts priority=0 dispatched first).
- Idempotency key deduplication to prevent duplicate message deliveries.
- Exponential backoff retry with maximum attempt limits.
- Zero credential / bot token exposure in logs or persistence.
- Clean start, notify, and stop lifecycle within FastAPI lifespan.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Awaitable, Callable

from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.telegram_alert_queue")

_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}", re.IGNORECASE)
_GLOBAL_QUEUE_WORKER: TelegramAlertQueueWorker | None = None


def sanitize_alert_error(error_msg: str) -> str:
    """Sanitize any Telegram bot token from error messages before storing or logging."""
    if not error_msg:
        return ""
    return _TOKEN_RE.sub("bot[REDACTED_TOKEN]", str(error_msg))[:400]


class TelegramAlertQueueWorker:
    """
    Background worker that continuously delivers queued Telegram alerts.
    """

    def __init__(
        self,
        store: PersistenceStore | None = None,
        bot_sender: Callable[[int, str], Awaitable[None]] | None = None,
        poll_interval_sec: float = 2.0,
        base_delay_sec: float = 5.0,
        max_delay_sec: float = 300.0,
    ) -> None:
        self.store = store or get_persistence_store()
        self.bot_sender = bot_sender
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.base_delay_sec = float(base_delay_sec)
        self.max_delay_sec = float(max_delay_sec)

        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def set_bot_sender(self, sender: Callable[[int, str], Awaitable[None]] | None) -> None:
        """Update the active bot delivery callback."""
        self.bot_sender = sender
        if sender is not None:
            self.notify()

    def notify(self) -> None:
        """Wake up the worker immediately for an urgent alert."""
        self._wake_event.set()

    def enqueue(
        self,
        chat_id: int,
        message: str,
        priority: int = 10,
        idempotency_key: str | None = None,
        max_retries: int = 5,
    ) -> dict[str, Any]:
        """
        Enqueue an alert into durable SQLite storage.
        Wakes the worker to process immediately.
        """
        record = self.store.enqueue_alert(
            chat_id=chat_id,
            message=message,
            priority=priority,
            idempotency_key=idempotency_key,
            max_retries=max_retries,
        )
        self.notify()
        return record

    async def start(self) -> None:
        """Start the background worker loop if not already running."""
        async with self._lock:
            if self.is_running:
                return
            self._running = True
            self._wake_event.clear()
            self._task = asyncio.create_task(self._worker_loop(), name="friday_alert_queue_worker")
            _LOG.info("TelegramAlertQueueWorker started.")

    async def stop(self) -> None:
        """Cleanly cancel and await the worker task during application shutdown."""
        async with self._lock:
            if not self._running:
                return
            self._running = False
            self._wake_event.set()
            task = self._task
            self._task = None

        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                _LOG.debug("Error while awaiting alert worker shutdown: %s", exc)
        _LOG.info("TelegramAlertQueueWorker stopped cleanly.")

    async def process_once(self, batch_size: int = 5) -> int:
        """
        Claim and process one batch of due alerts.
        Returns the number of processed alerts.
        """
        if self.bot_sender is None:
            return 0

        # Claim batch ordered by priority (0=emergency first) and next_retry_at
        alerts = self.store.claim_next_alerts(batch_size=batch_size, lock_duration_sec=60.0)
        if not alerts:
            return 0

        processed = 0
        for alert in alerts:
            alert_id = alert["id"]
            chat_id = alert["chat_id"]
            message = alert["message"]
            retry_count = alert.get("retry_count", 0)

            try:
                key = alert.get("idempotency_key") or ""
                if key.startswith("followup/"):
                    from app.access_control import get_configured_telegram_owner_id
                    _, owner, destination, mid = key.split("/")
                    if int(owner) != get_configured_telegram_owner_id() or int(destination) != chat_id:
                        raise ValueError("Follow-up recipient changed")
                    await self.bot_sender(chat_id, message, reply_to=int(mid))
                else:
                    await self.bot_sender(chat_id, message)
                self.store.mark_alert_delivered(alert_id)
                _LOG.info(
                    "Durable alert %s successfully delivered to chat_id=%s (priority=%d, retry=%d).",
                    alert_id[:8],
                    chat_id,
                    alert.get("priority", 10),
                    retry_count,
                )
                processed += 1
            except Exception as exc:
                sanitized_err = sanitize_alert_error(str(exc))
                updated = self.store.mark_alert_failed(
                    alert_id,
                    sanitized_err,
                    base_delay=self.base_delay_sec,
                    max_delay=self.max_delay_sec,
                )
                status = updated.get("status") if updated else "UNKNOWN"
                next_ret = updated.get("next_retry_at") if updated else 0
                _LOG.warning(
                    "Alert delivery failed for %s (chat_id=%s, retry=%d, status=%s): %s",
                    alert_id[:8],
                    chat_id,
                    retry_count + 1,
                    status,
                    sanitized_err,
                )
        return processed

    async def _worker_loop(self) -> None:
        """Internal daemon loop."""
        while self._running:
            try:
                # Process due alerts until queue is drained for now
                while self._running and self.bot_sender is not None:
                    count = await self.process_once(batch_size=5)
                    if count == 0:
                        break

                # Sleep until next poll or until notified of a new alert
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=self.poll_interval_sec)
                    self._wake_event.clear()
                except asyncio.TimeoutError:
                    pass

            except asyncio.CancelledError:
                break
            except Exception as exc:
                _LOG.error("Unexpected error in alert worker loop: %s", exc, exc_info=True)
                await asyncio.sleep(self.poll_interval_sec)


def get_alert_queue_worker(store: PersistenceStore | None = None) -> TelegramAlertQueueWorker:
    """Get or create singleton alert queue worker."""
    global _GLOBAL_QUEUE_WORKER
    if _GLOBAL_QUEUE_WORKER is None:
        _GLOBAL_QUEUE_WORKER = TelegramAlertQueueWorker(store=store)
    elif store is not None and _GLOBAL_QUEUE_WORKER.store is not store:
        _GLOBAL_QUEUE_WORKER.store = store
    return _GLOBAL_QUEUE_WORKER


def set_alert_queue_worker(worker: TelegramAlertQueueWorker | None) -> None:
    """Set or clear the global alert queue worker (used in testing)."""
    global _GLOBAL_QUEUE_WORKER
    _GLOBAL_QUEUE_WORKER = worker
