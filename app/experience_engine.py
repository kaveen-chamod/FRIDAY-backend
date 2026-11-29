"""Autonomous Self-Learning & Experience Engine for F.R.I.D.A.Y.

Captures, persists, retrieves, and distills verified lessons across domains:
- Circuit simulation & hardware diagnostics
- Robotics collision & proximity limits
- Python coding errors and repeated syntax failures
- Tool execution outcomes (successes and failure modes)
- Proactive intervention results (accepted vs dismissed advice)

Provides automatic prompt context injection to prevent repeating past mistakes.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from memory.persistence import PersistenceStore, get_persistence_store

_LOG = logging.getLogger("friday.experience_engine")


@dataclass
class ExperienceRecord:
    experience_id: str
    domain: str
    problem_signature: str
    context_summary: str
    action_taken: str
    outcome: str
    lesson_learned: str
    confidence: float = 1.0
    repeat_count: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def as_dict(self) -> dict[str, Any]:
        return {
            "experience_id": self.experience_id,
            "domain": self.domain,
            "problem_signature": self.problem_signature,
            "context_summary": self.context_summary,
            "action_taken": self.action_taken,
            "outcome": self.outcome,
            "lesson_learned": self.lesson_learned,
            "confidence": round(self.confidence, 4),
            "repeat_count": self.repeat_count,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ExperienceEngine:
    """Manages long-term self-learning memory, lesson distillation, and context retrieval."""

    def __init__(
        self,
        store: PersistenceStore | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        self.store = store or get_persistence_store(db_path=db_path)
        self._lock = threading.RLock()
        self._records: dict[str, ExperienceRecord] = {}  # experience_id -> ExperienceRecord
        self._by_signature: dict[str, str] = {}  # problem_signature -> experience_id
        self._by_domain: dict[str, list[str]] = {}  # domain -> [experience_id]
        self._rehydrate()

    def _rehydrate(self) -> None:
        """Load persisted experience records from database storage into memory."""
        with self._lock:
            try:
                persisted = self.store.load_experiences(limit=250)
                for item in persisted:
                    rec = ExperienceRecord(
                        experience_id=item["experience_id"],
                        domain=item["domain"],
                        problem_signature=item["problem_signature"],
                        context_summary=item["context_summary"],
                        action_taken=item["action_taken"],
                        outcome=item["outcome"],
                        lesson_learned=item["lesson_learned"],
                        confidence=float(item.get("confidence", 1.0)),
                        repeat_count=int(item.get("repeat_count", 1)),
                        metadata=item.get("metadata", {}),
                        created_at=item["created_at"],
                        updated_at=item["updated_at"],
                    )
                    self._records[rec.experience_id] = rec
                    self._by_signature[rec.problem_signature] = rec.experience_id
                    self._by_domain.setdefault(rec.domain, []).append(rec.experience_id)
                _LOG.info("ExperienceEngine rehydrated %d experience records.", len(self._records))
            except Exception as exc:
                _LOG.warning("Could not rehydrate experiences from store: %s", exc)

    def record_experience(
        self,
        domain: str,
        problem_signature: str,
        lesson_learned: str,
        *,
        context_summary: str = "",
        action_taken: str = "",
        outcome: str = "SUCCESS",
        confidence: float = 1.0,
        metadata: dict[str, Any] | None = None,
    ) -> ExperienceRecord:
        """Record or reinforce an experience. If already observed, increments repeat count."""
        domain_clean = str(domain).strip().lower()
        sig_clean = str(problem_signature).strip().lower()
        now_iso = datetime.now(timezone.utc).isoformat()

        with self._lock:
            existing_id = self._by_signature.get(sig_clean)
            if existing_id and existing_id in self._records:
                rec = self._records[existing_id]
                rec.repeat_count += 1
                rec.confidence = min(1.0, max(0.1, (rec.confidence * 0.8) + (confidence * 0.2)))
                rec.updated_at = now_iso
                if lesson_learned.strip():
                    rec.lesson_learned = lesson_learned.strip()
                if outcome.strip():
                    rec.outcome = outcome.strip()
                if metadata:
                    rec.metadata.update(metadata)
                _LOG.info("Reinforced experience %s ('%s', count=%d).", rec.experience_id, sig_clean, rec.repeat_count)
            else:
                exp_id = f"exp_{uuid4().hex[:12]}"
                rec = ExperienceRecord(
                    experience_id=exp_id,
                    domain=domain_clean,
                    problem_signature=sig_clean,
                    context_summary=context_summary.strip(),
                    action_taken=action_taken.strip(),
                    outcome=outcome.strip(),
                    lesson_learned=lesson_learned.strip(),
                    confidence=min(1.0, max(0.1, float(confidence))),
                    repeat_count=1,
                    metadata=metadata or {},
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                self._records[exp_id] = rec
                self._by_signature[sig_clean] = exp_id
                self._by_domain.setdefault(domain_clean, []).append(exp_id)
                _LOG.info("Created new experience %s ('%s', domain='%s').", exp_id, sig_clean, domain_clean)

            # Persist to database store
            try:
                self.store.save_experience(rec.as_dict())
            except Exception as exc:
                _LOG.warning("Failed to persist experience %s to store: %s", rec.experience_id, exc)

            return rec

    def query_lessons(
        self,
        domain: str | None = None,
        query: str | None = None,
        *,
        min_confidence: float = 0.5,
        limit: int = 5,
    ) -> list[ExperienceRecord]:
        """Query distilled lessons ranked by observation count and keyword relevance."""
        with self._lock:
            if domain:
                candidate_ids = self._by_domain.get(domain.strip().lower(), [])
                candidates = [self._records[cid] for cid in candidate_ids if cid in self._records]
            else:
                candidates = list(self._records.values())

            # Filter by minimum confidence
            filtered = [r for r in candidates if r.confidence >= min_confidence]

            # If query provided, compute match score
            if query and query.strip():
                keywords = [k.lower() for k in re.split(r"\s+", query.strip()) if len(k) >= 2]
                scored: list[tuple[float, ExperienceRecord]] = []
                for r in filtered:
                    text_corpus = f"{r.problem_signature} {r.context_summary} {r.lesson_learned} {r.domain}".lower()
                    match_count = sum(1 for kw in keywords if kw in text_corpus)
                    if match_count > 0:
                        # Priority score: match relevance + repeat weight
                        rank_score = (match_count * 10.0) + (r.repeat_count * 2.0) + (r.confidence * 5.0)
                        scored.append((rank_score, r))
                scored.sort(key=lambda x: x[0], reverse=True)
                return [item[1] for item in scored[:limit]]

            # Default: sort by repeat count descending, then confidence
            filtered.sort(key=lambda r: (r.repeat_count, r.confidence), reverse=True)
            return filtered[:limit]

    def format_lessons_for_context(
        self,
        domain: str | None = None,
        query: str | None = None,
        *,
        limit: int = 4,
    ) -> str:
        """Format matching verified lessons into a structured markdown section for prompt injection."""
        lessons = self.query_lessons(domain=domain, query=query, limit=limit)
        if not lessons:
            return ""

        lines = ["\n### Verified Past Lessons & Experience Memory:"]
        for r in lessons:
            domain_tag = r.domain.upper()
            count_str = f"verified {r.repeat_count}x" if r.repeat_count > 1 else "verified"
            lines.append(f"- [{domain_tag}]: {r.lesson_learned} ({count_str})")

        return "\n".join(lines) + "\n"

    # -------------------------------------------------------------------------
    # Domain-Specific Convenience Recorders
    # -------------------------------------------------------------------------
    def record_circuit_lesson(
        self,
        component_name: str,
        hazard_description: str,
        safe_remediation: str,
    ) -> ExperienceRecord:
        """Record an electrical/circuit lesson (e.g. unresisted LED or thermal overload)."""
        sig = f"circuit_hazard_{re.sub(r'[^a-z0-9_]', '_', component_name.lower())}"
        return self.record_experience(
            domain="circuit",
            problem_signature=sig,
            context_summary=f"Circuit hazard detected on component {component_name}: {hazard_description}",
            action_taken="Calculated Joule dissipation and Kirchhoff boundary breach",
            outcome="HAZARD_PREVENTED",
            lesson_learned=safe_remediation,
            confidence=0.98,
        )

    def record_robotics_lesson(
        self,
        vehicle_id: str,
        incident_type: str,
        preventive_rule: str,
    ) -> ExperienceRecord:
        """Record a robotics collision or trajectory boundary lesson."""
        sig = f"robotics_{incident_type.lower()}_{vehicle_id.lower()}"
        return self.record_experience(
            domain="robotics",
            problem_signature=sig,
            context_summary=f"Vehicle {vehicle_id} encountered {incident_type} condition",
            action_taken="Emergency brake or proximity buffer enforced",
            outcome="HAZARD_PREVENTED",
            lesson_learned=preventive_rule,
            confidence=0.95,
        )

    def record_coding_lesson(
        self,
        error_pattern: str,
        corrective_advice: str,
    ) -> ExperienceRecord:
        """Record a coding/syntax error pattern lesson."""
        sig = f"code_mistake_{re.sub(r'[^a-z0-9_]', '_', error_pattern.lower())[:40]}"
        return self.record_experience(
            domain="coding",
            problem_signature=sig,
            context_summary=f"Repeated syntax or logical issue matching: {error_pattern}",
            action_taken="Syntax analyzer advisory dispatched",
            outcome="LESSON_RECORDED",
            lesson_learned=corrective_advice,
            confidence=0.90,
        )

    def record_tool_outcome(
        self,
        tool_name: str,
        success: bool,
        error_detail: str = "",
        remediation: str = "",
    ) -> ExperienceRecord:
        """Record an outcome of autonomous or user-requested tool execution."""
        status = "SUCCESS" if success else "FAILURE"
        sig = f"tool_run_{tool_name.lower()}_{status.lower()}"
        lesson = remediation if not success and remediation else (
            f"Tool '{tool_name}' executes reliably under nominal parameters."
            if success
            else f"Tool '{tool_name}' encountered error: {error_detail}. Ensure parameters and credentials are valid."
        )
        return self.record_experience(
            domain="tool_execution",
            problem_signature=sig,
            context_summary=f"Tool '{tool_name}' completed with status {status}",
            action_taken=f"Executed {tool_name}",
            outcome=status,
            lesson_learned=lesson,
            confidence=0.92 if success else 0.85,
            metadata={"error_detail": error_detail},
        )

