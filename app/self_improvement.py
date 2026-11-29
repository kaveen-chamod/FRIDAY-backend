"""
Controlled Autonomous Self-Improvement & Rollback Subsystem for F.R.I.D.A.Y.
Maintains bounded parameter adaptation, performance self-assessment, and automatic rollback upon degradation.
"""
from __future__ import annotations

import logging
import math
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.self_improvement")

# Bounded parameter limits (Safety Invariants - cannot be breached)
MIN_INTERVENTION_THRESHOLD = 0.60
MAX_INTERVENTION_THRESHOLD = 0.90
DEFAULT_INTERVENTION_THRESHOLD = 0.70

MIN_OBSERVATION_INTERVAL = 5.0
MAX_OBSERVATION_INTERVAL = 60.0
DEFAULT_OBSERVATION_INTERVAL = 10.0

MIN_THERMAL_WARNING = 65.0
MAX_THERMAL_WARNING = 85.0
DEFAULT_THERMAL_WARNING = 80.0

DEFAULT_CONSECUTIVE_DISMISSAL_LIMIT = 3

# Max step size per adaptation step (safety guardrail)
MAX_THRESHOLD_STEP = 0.05
MAX_INTERVAL_STEP = 5.0
MAX_THERMAL_STEP = 2.0


@dataclass
class AdaptiveConfig:
    proactive_intervention_threshold: float = DEFAULT_INTERVENTION_THRESHOLD
    observation_interval_seconds: float = DEFAULT_OBSERVATION_INTERVAL
    thermal_warning_threshold_c: float = DEFAULT_THERMAL_WARNING
    consecutive_dismissal_limit: int = DEFAULT_CONSECUTIVE_DISMISSAL_LIMIT

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AdaptiveConfig:
        return cls(
            proactive_intervention_threshold=float(data.get("proactive_intervention_threshold", DEFAULT_INTERVENTION_THRESHOLD)),
            observation_interval_seconds=float(data.get("observation_interval_seconds", DEFAULT_OBSERVATION_INTERVAL)),
            thermal_warning_threshold_c=float(data.get("thermal_warning_threshold_c", DEFAULT_THERMAL_WARNING)),
            consecutive_dismissal_limit=int(data.get("consecutive_dismissal_limit", DEFAULT_CONSECUTIVE_DISMISSAL_LIMIT)),
        )


@dataclass
class PerformanceMetrics:
    total_tool_runs: int = 0
    successful_tool_runs: int = 0
    tool_success_rate: float = 1.0

    total_proactive_warnings: int = 0
    accepted_proactive_warnings: int = 0
    dismissed_proactive_warnings: int = 0
    warning_acceptance_rate: float = 1.0
    warning_dismissal_rate: float = 0.0
    consecutive_dismissals: int = 0

    total_decisions: int = 0
    total_latency_ms: float = 0.0
    average_decision_latency_ms: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class SelfImprovementEngine:
    """
    Guarded self-assessment and parameter adaptation with automatic rollback.
    Adheres strictly to core security and safety invariants.
    """

    def __init__(
        self,
        persistence_store: PersistenceStore | None = None,
        experience_engine: Any | None = None,
        on_adaptation_callback: Callable[[AdaptiveConfig, str], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.persistence = persistence_store or get_persistence_store()
        self.experience_engine = experience_engine
        self.on_adaptation = on_adaptation_callback

        self.current_version: int = 1
        self.current_config: AdaptiveConfig = AdaptiveConfig()
        self.config_history: list[dict[str, Any]] = []

        # Operational metrics tracking
        self.metrics = PerformanceMetrics()
        self._recent_tool_runs: list[bool] = []
        self._recent_warning_outcomes: list[bool] = []  # True = accepted, False = dismissed
        self._recent_latencies: list[float] = []

        self._load_state()

    def _load_state(self) -> None:
        with self._lock:
            try:
                latest = self.persistence.load_latest_adaptation()
                if latest and isinstance(latest, dict):
                    self.current_version = int(latest.get("version", 1))
                    cfg_data = latest.get("config", {})
                    self.current_config = AdaptiveConfig.from_dict(cfg_data)
                    _LOG.info(
                        "Loaded active adaptation version %d: threshold=%.2f",
                        self.current_version,
                        self.current_config.proactive_intervention_threshold,
                    )
            except Exception as exc:
                _LOG.warning("Could not load latest adaptation from store: %s", exc)

    def get_config(self) -> AdaptiveConfig:
        """Return a copy of the current active adaptive configuration."""
        with self._lock:
            return AdaptiveConfig(
                proactive_intervention_threshold=self.current_config.proactive_intervention_threshold,
                observation_interval_seconds=self.current_config.observation_interval_seconds,
                thermal_warning_threshold_c=self.current_config.thermal_warning_threshold_c,
                consecutive_dismissal_limit=self.current_config.consecutive_dismissal_limit,
            )

    def record_tool_run(self, tool_name: str, success: bool, duration_ms: float = 0.0) -> None:
        """Record outcome of a tool execution turn."""
        with self._lock:
            self.metrics.total_tool_runs += 1
            if success:
                self.metrics.successful_tool_runs += 1

            self._recent_tool_runs.append(success)
            if len(self._recent_tool_runs) > 50:
                self._recent_tool_runs.pop(0)

            self.metrics.tool_success_rate = (
                self.metrics.successful_tool_runs / max(1, self.metrics.total_tool_runs)
            )

    def record_proactive_outcome(self, event_id: str, accepted: bool, feedback: str = "") -> None:
        """Record user response to a proactive warning or suggestion."""
        with self._lock:
            self.metrics.total_proactive_warnings += 1
            if accepted:
                self.metrics.accepted_proactive_warnings += 1
                self.metrics.consecutive_dismissals = 0
            else:
                self.metrics.dismissed_proactive_warnings += 1
                self.metrics.consecutive_dismissals += 1

            self._recent_warning_outcomes.append(accepted)
            if len(self._recent_warning_outcomes) > 50:
                self._recent_warning_outcomes.pop(0)

            total_w = self.metrics.total_proactive_warnings
            self.metrics.warning_acceptance_rate = self.metrics.accepted_proactive_warnings / max(1, total_w)
            self.metrics.warning_dismissal_rate = self.metrics.dismissed_proactive_warnings / max(1, total_w)

    def record_decision_latency(self, latency_ms: float) -> None:
        """Record decision evaluation duration."""
        with self._lock:
            self.metrics.total_decisions += 1
            self.metrics.total_latency_ms += latency_ms
            self._recent_latencies.append(latency_ms)
            if len(self._recent_latencies) > 50:
                self._recent_latencies.pop(0)
            self.metrics.average_decision_latency_ms = (
                self.metrics.total_latency_ms / max(1, self.metrics.total_decisions)
            )

    def assess_performance(self) -> PerformanceMetrics:
        """Return current performance metrics snapshot."""
        with self._lock:
            return PerformanceMetrics(
                total_tool_runs=self.metrics.total_tool_runs,
                successful_tool_runs=self.metrics.successful_tool_runs,
                tool_success_rate=round(self.metrics.tool_success_rate, 4),
                total_proactive_warnings=self.metrics.total_proactive_warnings,
                accepted_proactive_warnings=self.metrics.accepted_proactive_warnings,
                dismissed_proactive_warnings=self.metrics.dismissed_proactive_warnings,
                warning_acceptance_rate=round(self.metrics.warning_acceptance_rate, 4),
                warning_dismissal_rate=round(self.metrics.warning_dismissal_rate, 4),
                consecutive_dismissals=self.metrics.consecutive_dismissals,
                total_decisions=self.metrics.total_decisions,
                total_latency_ms=round(self.metrics.total_latency_ms, 2),
                average_decision_latency_ms=round(self.metrics.average_decision_latency_ms, 2),
            )

    def evaluate_adaptation(self) -> dict[str, Any]:
        """
        Evaluate performance metrics and autonomously tune parameters or trigger rollback if degraded.
        Returns a structured outcome report.
        """
        with self._lock:
            metrics = self.assess_performance()

            # ── 1. REGRESSION CHECK: CONSECUTIVE DISMISSALS ────────────────
            if metrics.consecutive_dismissals >= self.current_config.consecutive_dismissal_limit:
                reason = (
                    f"User dismissed {metrics.consecutive_dismissals} consecutive warnings. "
                    "Rolling back recent parameter adjustments to reduce intrusiveness."
                )
                rollback_res = self.rollback_configuration(reason=reason)
                return {
                    "action": "automatic_rollback",
                    "reason": reason,
                    "rollback_result": rollback_res,
                    "user_notification": "I rolled back my recent configuration change because user dismissal rate increased.",
                    "metrics": metrics.as_dict(),
                }

            # ── 2. REGRESSION CHECK: TOOL SUCCESS DROP > 10% ───────────────
            if len(self.config_history) > 0:
                prev_metrics = self.config_history[-1].get("metrics", {})
                prev_success = float(prev_metrics.get("tool_success_rate", 1.0))
                # Only check if enough samples exist
                if metrics.total_tool_runs >= 5 and metrics.tool_success_rate < prev_success - 0.10:
                    reason = (
                        f"Tool success rate dropped by >10% ({prev_success:.1%} -> {metrics.tool_success_rate:.1%}). "
                        "Triggering automatic rollback to previous verified configuration."
                    )
                    rollback_res = self.rollback_configuration(reason=reason)
                    return {
                        "action": "automatic_rollback",
                        "reason": reason,
                        "rollback_result": rollback_res,
                        "user_notification": "I rolled back my recent configuration change because tool execution stability degraded.",
                        "metrics": metrics.as_dict(),
                    }

            # ── 3. GUARDED PARAMETER ADAPTATION ────────────────────────────
            adjustments = []
            new_thresh = self.current_config.proactive_intervention_threshold
            new_interval = self.current_config.observation_interval_seconds
            new_thermal = self.current_config.thermal_warning_threshold_c

            # If user dismissal rate is high (> 30%), increase threshold (be less intrusive)
            if metrics.total_proactive_warnings >= 3 and metrics.warning_dismissal_rate > 0.30:
                step = min(MAX_THRESHOLD_STEP, round(MAX_INTERVENTION_THRESHOLD - new_thresh, 4))
                if step > 0:
                    new_thresh = round(new_thresh + step, 4)
                    adjustments.append(f"Raised intervention threshold to {new_thresh:.2f} due to elevated dismissal rate")

            # If user acceptance rate is very high (> 85%) and threshold is above min, slightly lower threshold
            elif metrics.total_proactive_warnings >= 5 and metrics.warning_acceptance_rate > 0.85:
                step = min(MAX_THRESHOLD_STEP, round(new_thresh - MIN_INTERVENTION_THRESHOLD, 4))
                if step > 0:
                    new_thresh = round(new_thresh - step, 4)
                    adjustments.append(f"Lowered intervention threshold to {new_thresh:.2f} based on high user receptivity")

            # Latency adaptation: if decision latency is high (> 300ms), increase observation interval
            if metrics.total_decisions >= 5 and metrics.average_decision_latency_ms > 300.0:
                step = min(MAX_INTERVAL_STEP, MAX_OBSERVATION_INTERVAL - new_interval)
                if step > 0:
                    new_interval = round(new_interval + step, 1)
                    adjustments.append(f"Increased observation interval to {new_interval:.1f}s to manage compute latency")

            if not adjustments:
                return {
                    "action": "none",
                    "reason": "Performance metrics within optimal nominal bands.",
                    "current_config": self.current_config.as_dict(),
                    "metrics": metrics.as_dict(),
                }

            # Apply bounded adaptation
            rationale = "; ".join(adjustments)
            old_thresh = self.current_config.proactive_intervention_threshold
            new_config = AdaptiveConfig(
                proactive_intervention_threshold=new_thresh,
                observation_interval_seconds=new_interval,
                thermal_warning_threshold_c=new_thermal,
                consecutive_dismissal_limit=self.current_config.consecutive_dismissal_limit,
            )

            res = self.apply_adaptation(new_config, rationale=rationale)
            user_notif = (
                f"I adjusted my proactive intervention threshold from {old_thresh:.2f} to {new_thresh:.2f} "
                f"based on recent interactions."
            )
            res["user_notification"] = user_notif
            return res

    def apply_adaptation(self, new_config: AdaptiveConfig, rationale: str) -> dict[str, Any]:
        """Apply a new configuration, strictly enforcing boundaries and logging audit trail."""
        with self._lock:
            # Enforce hard safety bounds
            bounded_config = AdaptiveConfig(
                proactive_intervention_threshold=max(
                    MIN_INTERVENTION_THRESHOLD,
                    min(MAX_INTERVENTION_THRESHOLD, new_config.proactive_intervention_threshold),
                ),
                observation_interval_seconds=max(
                    MIN_OBSERVATION_INTERVAL,
                    min(MAX_OBSERVATION_INTERVAL, new_config.observation_interval_seconds),
                ),
                thermal_warning_threshold_c=max(
                    MIN_THERMAL_WARNING,
                    min(MAX_THERMAL_WARNING, new_config.thermal_warning_threshold_c),
                ),
                consecutive_dismissal_limit=max(
                    2, min(5, new_config.consecutive_dismissal_limit)
                ),
            )

            # Save previous configuration in memory history stack for quick rollback
            metrics_snapshot = self.assess_performance().as_dict()
            self.config_history.append({
                "version": self.current_version,
                "config": self.current_config.as_dict(),
                "metrics": metrics_snapshot,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            new_version = self.current_version + 1
            self.current_version = new_version
            self.current_config = bounded_config

            # Persist to database
            try:
                self.persistence.save_adaptation(
                    version=new_version,
                    config=bounded_config.as_dict(),
                    metrics=metrics_snapshot,
                    rationale=rationale,
                    status="active",
                )
            except Exception as exc:
                _LOG.warning("Could not persist adaptation to store: %s", exc)

            if self.on_adaptation is not None:
                try:
                    self.on_adaptation(bounded_config, rationale)
                except Exception as exc:
                    _LOG.error("on_adaptation callback failed: %s", exc)

            _LOG.info("Applied adaptation version %d: %s", new_version, rationale)
            return {
                "action": "adapted",
                "version": new_version,
                "config": bounded_config.as_dict(),
                "rationale": rationale,
            }

    def rollback_configuration(self, reason: str = "Rollback requested") -> dict[str, Any]:
        """Rollback to previous known-good configuration."""
        with self._lock:
            if not self.config_history:
                previous_config = AdaptiveConfig()
                target_version = 1
            else:
                last_good = self.config_history.pop()
                previous_config = AdaptiveConfig.from_dict(last_good["config"])
                target_version = last_good["version"]

            new_version = self.current_version + 1
            self.current_version = new_version
            self.current_config = previous_config
            self.metrics.consecutive_dismissals = 0  # Reset consecutive dismissals

            metrics_snapshot = self.assess_performance().as_dict()
            try:
                self.persistence.save_adaptation(
                    version=new_version,
                    config=previous_config.as_dict(),
                    metrics=metrics_snapshot,
                    rationale=f"ROLLBACK to v{target_version}: {reason}",
                    status="rolled_back",
                )
            except Exception as exc:
                _LOG.warning("Could not persist rollback to store: %s", exc)

            if self.experience_engine is not None:
                try:
                    self.experience_engine.record_experience(
                        domain="self_improvement",
                        problem_signature="configuration_degradation",
                        lesson_learned=f"Parameter adjustment resulted in degradation ({reason}). Reverted to nominal.",
                        action_taken="rollback_configuration",
                        outcome="RESOLVED",
                        metadata={"target_version": target_version, "reason": reason},
                    )
                except Exception as exc:
                    _LOG.debug("Experience engine recording error: %s", exc)

            if self.on_adaptation is not None:
                try:
                    self.on_adaptation(previous_config, f"ROLLBACK: {reason}")
                except Exception as exc:
                    _LOG.error("on_adaptation callback failed during rollback: %s", exc)

            _LOG.warning("Rolled back configuration to version %d (now v%d): %s", target_version, new_version, reason)
            return {
                "action": "rolled_back",
                "version": new_version,
                "restored_version": target_version,
                "config": previous_config.as_dict(),
                "reason": reason,
            }
