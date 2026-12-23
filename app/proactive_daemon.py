from __future__ import annotations

import asyncio
import logging
from typing import Any

_LOG = logging.getLogger("friday.proactive_daemon")


class ProactiveDaemon:
    """
    Proactive Autonomous Daemon loop for F.R.I.D.A.Y.
    Continuously monitors:
      1. Failed background tasks (e.g. tool generation) and pro-actively prompts Sir for retry.
      2. Ambient/sensor telemetry for critical states (e.g. over-heating) and triggers immediate barge-in interruption.
    """

    def __init__(
        self,
        agent: Any,
        check_interval: float = 10.0,
    ) -> None:
        self.agent = agent
        self.check_interval = check_interval
        self._running = False
        self._task: asyncio.Task | None = None
        self._reported_failures: set[str] = set()
        self._reported_sensors: set[str] = set()
        self._last_personal_cycle_ts: float = 0.0

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        from app.runtime_support import supervise
        self._task = asyncio.create_task(supervise(self, self._run_loop), name="friday-proactive-daemon")
        _LOG.info("Proactive daemon started with check interval %.1fs.", self.check_interval)

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        _LOG.info("Proactive daemon stopped.")

    async def _run_loop(self) -> None:
        while self._running:
            try:
                from app.runtime_support import run_step
                await run_step(self, "failed_tasks", self.check_failed_tasks)
                await run_step(self, "sensors", self.check_critical_sensors)
                await run_step(self, "personal", self.check_personal_proactive_triggers)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                _LOG.warning("Proactive daemon iteration encountered an error: %s", exc)

            try:
                await asyncio.sleep(self.check_interval)
            except asyncio.CancelledError:
                break

    async def check_failed_tasks(self) -> None:
        """Inspect agent background task registry for failed jobs and alert Sir."""
        task_registry = getattr(self.agent, "task_registry", {})
        if not isinstance(task_registry, dict):
            return

        for task_id, info in list(task_registry.items()):
            if not isinstance(info, dict):
                continue
            status = info.get("status")
            reported = info.get("reported_by_daemon", False)
            if status == "FAILED" and not reported and task_id not in self._reported_failures:
                self._reported_failures.add(task_id)
                info["reported_by_daemon"] = True

                cap = info.get("capability") or "monitor"
                err = info.get("error") or "Unknown error"
                message = f"Sir, I attempted to build the {cap} tool but failed due to {err}. Shall I try again?"
                _LOG.info("Proactive announcement for failed task %s: %s", task_id, message)
                try:
                    await self.agent.announce_proactive(message, interrupt=False)
                except Exception as exc:
                    _LOG.warning("Failed to dispatch proactive announcement for task %s: %s", task_id, exc)

    async def check_critical_sensors(self) -> None:
        """Inspect sensor telemetry for critical conditions (e.g. over-heating) and interrupt Sir."""
        if not hasattr(self.agent, "get_critical_sensor_alerts"):
            return

        alerts = self.agent.get_critical_sensor_alerts()
        for alert in alerts:
            sensor_id = alert.get("sensor_id") or alert.get("component") or "system"
            if sensor_id in self._reported_sensors:
                continue

            self._reported_sensors.add(sensor_id)
            temp = alert.get("value")
            component = alert.get("component") or sensor_id
            msg = (
                alert.get("message")
                or f"Sir, warning: critical thermal state detected on {component} at {temp}°C! Over-heating protection triggered."
            )
            _LOG.warning("Proactive critical sensor alert: %s", msg)
            try:
                await self.agent.announce_proactive(msg, interrupt=True)
            except Exception as exc:
                _LOG.warning("Failed to dispatch critical sensor alert: %s", exc)

    async def check_personal_proactive_triggers(self) -> None:
        """Periodically run Asia/Colombo briefings, storage alerts, and overdue task checks via idempotent outbox."""
        import time
        now_m = time.monotonic()
        if (now_m - self._last_personal_cycle_ts) < 900.0:
            return
        self._last_personal_cycle_ts = now_m
        try:
            from app.personal_assistant import PersonalAssistantService
            svc = PersonalAssistantService()
            await asyncio.to_thread(svc.run_proactive_cycle)
        except Exception as exc:
            _LOG.debug("Personal proactive cycle skipped: %s", exc)

