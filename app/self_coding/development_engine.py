"""Unified AI Development Engine for F.R.I.D.A.Y. Self-Coding Architecture.

Central backend engine shared identically by Telegram and the PWA Development Studio.
Coordinates context gathering, AI code generation, Stage 1 patch staging,
approval enforcement, test execution, and rollback across both Cloud and Laptop workspaces.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app import access_control
from app.self_coding.code_generator import AICodeGenerator, CodeGeneratorError
from app.self_coding.context_builder import ContextBuilder, WorkspaceContext
from app.self_coding import review
from app.self_coding.patch_engine import PatchEngine
from app.self_coding.schemas import PatchProposal, PatchStatus
from app.self_coding.workspace_manager import (
    WorkspaceBridgeError,
    WorkspaceBridgeManager,
    WorkspaceOfflineError,
)
from friday_workspace_agent.protocol import redact_secrets

_LOG = logging.getLogger("friday.self_coding.development_engine")


@dataclass
class DevelopmentJob:
    """Represents a tracked self-coding development task and its lifecycle state."""
    job_id: str
    request_text: str
    workspace_type: str  # "cloud" or "laptop"
    workspace_id: Optional[str] = None
    status: str = "pending"  # pending, analyzing, generating, awaiting_approval, applied, tested, failed, rolled_back
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    patch_id: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    content_hash: Optional[str] = None
    diffs: list[dict[str, Any]] = field(default_factory=list)
    validation: Optional[dict[str, Any]] = None
    tests_run: Optional[dict[str, Any]] = None
    error: Optional[str] = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DevelopmentJob:
        return cls(
            job_id=data["job_id"],
            request_text=data.get("request_text", ""),
            workspace_type=data.get("workspace_type", "cloud"),
            workspace_id=data.get("workspace_id"),
            status=data.get("status", "pending"),
            created_at=data.get("created_at") or datetime.now(timezone.utc).isoformat(),
            updated_at=data.get("updated_at") or datetime.now(timezone.utc).isoformat(),
            patch_id=data.get("patch_id"),
            title=data.get("title"),
            description=data.get("description"),
            content_hash=data.get("content_hash"),
            diffs=data.get("diffs") or [],
            validation=data.get("validation"),
            tests_run=data.get("tests_run"),
            history=data.get("history", []),
            error=data.get("error"),
        )


class DevelopmentEngine:
    """Shared orchestrator for autonomous code generation, patch lifecycle, and test verification."""

    def __init__(
        self,
        workspace_root: Path,
        patch_engine: Optional[PatchEngine] = None,
        bridge_manager: Optional[WorkspaceBridgeManager] = None,
        code_generator: Optional[AICodeGenerator] = None,
        jobs_dir: Optional[Path] = None,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.patch_engine = patch_engine or PatchEngine(workspace_root=self.workspace_root)
        self.bridge_manager = bridge_manager or WorkspaceBridgeManager()
        self.code_generator = code_generator or AICodeGenerator()
        self.context_builder = ContextBuilder(workspace_root=self.workspace_root)
        self.jobs_dir = (jobs_dir or (self.workspace_root / "staging" / "self_coding" / "jobs")).resolve()
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

        self._jobs: dict[str, DevelopmentJob] = {}
        self._lock = threading.RLock()
        self._load_persisted_jobs()

    def list_jobs(self, limit: int = 50) -> list[DevelopmentJob]:
        """Lists tracked development jobs sorted from newest to oldest."""
        with self._lock:
            all_jobs = list(self._jobs.values())
            all_jobs.sort(key=lambda j: j.created_at, reverse=True)
            return all_jobs[:limit]

    def get_job(self, job_id: str) -> Optional[DevelopmentJob]:
        """Retrieves a specific job by its ID."""
        with self._lock:
            return self._jobs.get(job_id)

    def create_job(
        self,
        request_text: str,
        workspace_type: str = "cloud",
        workspace_id: Optional[str] = None,
    ) -> DevelopmentJob:
        """Initializes a new development job record."""
        clean_req = request_text.strip()
        if not clean_req:
            raise ValueError("Development request text cannot be empty.")

        ws_type = workspace_type.lower().strip()
        if ws_type not in ("cloud", "laptop"):
            raise ValueError(f"Invalid workspace_type '{workspace_type}'. Must be 'cloud' or 'laptop'.")

        if ws_type == "laptop":
            if not workspace_id or not str(workspace_id).strip():
                raise ValueError("workspace_id is required when workspace_type is 'laptop'.")
            clean_ws_id = str(workspace_id).strip()
            if not self.bridge_manager.is_agent_online(clean_ws_id):
                raise WorkspaceOfflineError(f"Target laptop workspace '{clean_ws_id}' is offline or disconnected.")
            workspace_id = clean_ws_id
        else:
            workspace_id = None

        job_id = f"job_{secrets.token_hex(6)}"
        job = DevelopmentJob(
            job_id=job_id,
            request_text=clean_req,
            workspace_type=ws_type,
            workspace_id=workspace_id,
            status="pending",
        )

        with self._lock:
            job.history.append({"at":job.created_at, "event":"pending"})
            self._jobs[job_id] = job
            self._persist_job(job)

        _LOG.info("Created development job %s (workspace=%s/%s)", job_id, ws_type, workspace_id)
        return job

    async def run_job_pipeline(self, job_id: str) -> DevelopmentJob:
        """Executes the analysis and code-generation pipeline for a pending job."""
        job = self.get_job(job_id)
        if not job:
            raise ValueError(f"Job not found: {job_id}")

        with self._lock:
            if job.status != "pending":
                raise ValueError("Create a new job to regenerate a proposal.")
            self._update_job(job, status="analyzing")

        try:
            # 1. Gather Context
            context = await self._gather_context(job)
            context.relevant_files = {p:s for p,s in context.relevant_files.items() if not review.protected(p)}
            outline = review.plan(context)
            context.request_text += "\nReview these static observations against the request. Explain the fix and test plan in the description.\n" + outline
            self._update_job(job, status="generating")

            # 2. Invoke AI Code Generator
            proposal = await asyncio.to_thread(self.code_generator.generate_patch, context)
            job.title = proposal.title
            if any(review.protected(f.path) for f in proposal.files):
                raise ValueError("Protected target excluded from development jobs.")
            job.description = proposal.description + ("\nStatic review\n" + outline if outline else "")

            # 3. Stage Patch Proposal
            if job.workspace_type == "cloud":
                staged = self.patch_engine.propose_patch(proposal, created_by=f"dev_{job_id}")
                job.patch_id = staged.patch_id
                job.content_hash = staged.content_hash
                job.validation = staged.validation.model_dump() if staged.validation else None
                job.diffs = [d.model_dump() for d in self.patch_engine.get_patch_diff(staged.patch_id)]

                if staged.status == PatchStatus.AWAITING_APPROVAL:
                    self._update_job(job, status="awaiting_approval")
                else:
                    self._update_job(
                        job,
                        status="failed",
                        error=staged.error_message or "Patch validation rejected proposed changes.",
                    )

            elif job.workspace_type == "laptop":
                if not self.bridge_manager.is_agent_online(job.workspace_id or ""):
                    raise WorkspaceOfflineError(f"Target laptop workspace '{job.workspace_id}' is offline.")

                # Dispatch patch_propose over WSS
                res = await self.bridge_manager.send_command(
                    job.workspace_id or "",
                    "patch_propose",
                    proposal.model_dump(),
                    timeout=45.0,
                )
                job.patch_id = res.get("patch_id")
                job.content_hash = res.get("content_hash")
                job.validation = res.get("validation")
                job.diffs = res.get("validation", {}).get("file_diffs", [])

                if res.get("status") in (PatchStatus.AWAITING_APPROVAL.value, "awaiting_approval"):
                    self._update_job(job, status="awaiting_approval")
                else:
                    self._update_job(
                        job,
                        status="failed",
                        error=res.get("error_message") or "Remote patch validation rejected proposal.",
                    )

            return job

        except Exception as exc:
            _LOG.exception("Pipeline failed for job %s: %s", job_id, exc)
            self._update_job(job, status="failed", error=str(exc))
            return job

    async def _gather_context(self, job: DevelopmentJob) -> WorkspaceContext:
        """Gathers context from either local cloud filesystem or remote laptop agent."""
        if job.workspace_type == "cloud":
            return await asyncio.to_thread(
                self.context_builder.build_context, job.request_text
            )

        # Laptop workspace context gathering over WebSocket bridge
        ws_id = job.workspace_id
        if not ws_id or not self.bridge_manager.is_agent_online(ws_id):
            raise WorkspaceOfflineError(f"Laptop workspace '{ws_id}' is offline or disconnected.")

        async def _remote_lister(directory: str) -> list[str]:
            res = await self.bridge_manager.send_command(ws_id, "list_files", {"directory": directory, "recursive": True})
            return [f["path"] for f in res.get("files", [])]

        async def _remote_reader(path: str) -> str:
            res = await self.bridge_manager.send_command(ws_id, "read_file", {"path": path})
            return res.get("content", "")

        # Fetch directory tree
        file_list = await _remote_lister("")

        def sync_lister(_: str) -> list[str]:
            return file_list

        def sync_reader(path: str) -> str:
            # We fetch bounded files synchronously via event loop run or batch
            # For simplicity, async runner pre-fetches top candidate files
            return ""

        context = self.context_builder.build_context(
            request_text=job.request_text,
            file_lister=sync_lister,
            max_files=6,
        )

        # Hydrate top scored files remotely
        keywords = self.context_builder.extract_keywords(job.request_text)
        scored = [
            (self.context_builder.score_file_relevance(p, keywords, job.request_text), p)
            for p in file_list
            if not self.context_builder.is_category_c(p)
        ]
        scored.sort(key=lambda x: x[0], reverse=True)
        top_paths = [p for s, p in scored[:5] if s > 0]

        for p in top_paths:
            try:
                c = await _remote_reader(p)
                if c:
                    context.relevant_files[p] = c
            except Exception as exc:
                _LOG.warning("Could not read remote file %s: %s", p, exc)

        return context

    async def approve_and_apply_job(
        self,
        job_id: str,
        master_passphrase: str,
        approver_id: str = "master",
        run_tests: bool = True,
    ) -> DevelopmentJob:
        """Applies an approved patch to the target workspace after verifying Master Passphrase."""
        job = self.get_job(job_id)
        if not job:
            raise ValueError(f"Job not found: {job_id}")

        if job.status != "awaiting_approval" or not job.patch_id:
            raise ValueError(f"Job {job_id} is not awaiting approval (status={job.status})")

        if not run_tests or not job.content_hash:
            raise ValueError("Development jobs require a reviewed patch and verification.")
        # Constant-time verification of Master Passphrase
        if not access_control.verify_master_passphrase(master_passphrase):
            raise PermissionError("Master Passphrase verification failed. Application denied.")

        try:
            if job.workspace_type == "cloud":
                # 1. Approve & Apply on Cloud Workspace
                self.patch_engine.approve_patch(
                    job.patch_id,
                    master_passphrase=master_passphrase,
                    approver_id=approver_id,
                    expected_content_hash=job.content_hash,
                )
                self.patch_engine.apply_patch(job.patch_id, master_passphrase=master_passphrase)
                self._update_job(job, status="applied")

            elif job.workspace_type == "laptop":
                ws_id = job.workspace_id
                if not ws_id or not self.bridge_manager.is_agent_online(ws_id):
                    raise WorkspaceOfflineError(f"Laptop workspace '{ws_id}' is offline.")

                # 1. Approve via laptop agent
                await self.bridge_manager.send_command(
                    ws_id,
                    "patch_approve",
                    {
                        "patch_id": job.patch_id,
                        "master_passphrase": master_passphrase,
                        "approver_id": approver_id,
                        "expected_content_hash": job.content_hash,
                    },
                    timeout=30.0,
                )

                # 2. Apply via laptop agent
                apply_res = await self.bridge_manager.send_command(
                    ws_id,
                    "patch_apply",
                    {
                        "patch_id": job.patch_id,
                        "master_passphrase": master_passphrase,
                    },
                    timeout=60.0,
                )
                self._update_job(job, status="applied")

            try:
                if job.workspace_type == "cloud":
                    test_res = await asyncio.to_thread(self._run_local_tests)
                else:
                    test_res = await self.bridge_manager.send_command(
                        ws_id, "run_tests", {"test_target":"default", "timeout":60.0}, timeout=75.0)
                ok = review.passed(test_res)
            except Exception:
                test_res, ok = {"exit_code":-1, "success":False, "error":"Verification unavailable"}, False
            if ok:
                self._update_job(job, tests_run=test_res, status="tested", error=None)
            else:
                self._update_job(job, tests_run=test_res if isinstance(test_res, dict) else {"success":False},
                                 error="Tests failed. Attempting rollback.")
                await self.rollback_job(job_id, master_passphrase, reason="Automatic verification failed")

        except Exception as exc:
            self._update_job(job, error=str(exc))
            raise

        return job

    async def rollback_job(
        self,
        job_id: str,
        master_passphrase: str,
        reason: str = "Rollback requested",
    ) -> DevelopmentJob:
        """Rolls back an applied patch associated with a development job."""
        job = self.get_job(job_id)
        if not job:
            raise ValueError(f"Job not found: {job_id}")

        if not job.patch_id:
            raise ValueError(f"Job {job_id} does not have an associated patch.")

        if not access_control.verify_master_passphrase(master_passphrase):
            raise PermissionError("Master Passphrase verification failed. Rollback denied.")

        if job.workspace_type == "cloud":
            self.patch_engine.rollback_patch(job.patch_id, master_passphrase=master_passphrase, reason=reason)
            self._update_job(job, status="rolled_back", error=reason if reason == "Automatic verification failed" else None)

        elif job.workspace_type == "laptop":
            ws_id = job.workspace_id
            if not ws_id or not self.bridge_manager.is_agent_online(ws_id):
                raise WorkspaceOfflineError(f"Laptop workspace '{ws_id}' is offline.")

            await self.bridge_manager.send_command(
                ws_id,
                "patch_rollback",
                {
                    "patch_id": job.patch_id,
                    "master_passphrase": master_passphrase,
                    "reason": reason,
                },
                timeout=60.0,
            )
            self._update_job(job, status="rolled_back", error=reason if reason == "Automatic verification failed" else None)

        return job

    def _run_local_tests(self) -> dict[str, Any]:
        """Run project checks away from the active workspace."""
        start_t = time.monotonic()
        try:
            res = review.regression(self.workspace_root)
            duration = round(time.monotonic() - start_t, 3)
            return {
                "exit_code": res.returncode,
                "stdout": redact_secrets(res.stdout),
                "stderr": redact_secrets(res.stderr),
                "duration_seconds": duration,
                "success": res.returncode == 0,
            }
        except Exception as exc:
            return {
                "exit_code": -1,
                "stdout": "",
                "stderr": redact_secrets(str(exc)),
                "duration_seconds": round(time.monotonic() - start_t, 3),
                "success": False,
            }

    def _update_job(self, job: DevelopmentJob, **kwargs: Any) -> None:
        """Updates job attributes atomically, updates timestamp, and persists to disk."""
        with self._lock:
            for k, v in kwargs.items():
                setattr(job, k, v)
            job.updated_at = datetime.now(timezone.utc).isoformat()
            if "status" in kwargs or "tests_run" in kwargs or kwargs.get("error"):
                event = kwargs.get("status", "verification_failed" if "tests_run" in kwargs else "error")
                job.history.append({"at":job.updated_at, "event":event, "patch_id":job.patch_id,
                                    "content_hash":job.content_hash})
            self._persist_job(job)

    def _persist_job(self, job: DevelopmentJob) -> None:
        """Persists job metadata atomically to disk as JSON."""
        try:
            self.jobs_dir.mkdir(parents=True, exist_ok=True)
            job_file = self.jobs_dir / f"{job.job_id}.json"
            tmp_file = self.jobs_dir / f".{job.job_id}.tmp.{secrets.token_hex(4)}"
            import json
            data = json.dumps(job.to_dict(), indent=2)
            tmp_file.write_text(data, encoding="utf-8")
            tmp_file.replace(job_file)
        except Exception as exc:
            _LOG.warning("Failed to persist development job %s: %s", job.job_id, exc)

    def _load_persisted_jobs(self) -> None:
        """Loads persisted jobs from disk into memory."""
        if not self.jobs_dir.exists():
            return
        import json
        with self._lock:
            for job_file in sorted(self.jobs_dir.glob("job_*.json")):
                try:
                    data = json.loads(job_file.read_text(encoding="utf-8"))
                    job = DevelopmentJob.from_dict(data)
                    self._jobs[job.job_id] = job
                    _LOG.debug("Loaded persisted job %s from %s", job.job_id, job_file.name)
                except Exception as exc:
                    _LOG.warning("Failed to load persisted job file %s: %s", job_file, exc)

    def reconcile_cloud_job(self, job: DevelopmentJob) -> DevelopmentJob:
        """Reconciles a cloud development job's status and diffs against the local PatchEngine."""
        if not job.patch_id:
            return job
        patch = self.patch_engine.get_patch(job.patch_id)
        if not patch:
            return job

        status_map = {
            PatchStatus.AWAITING_APPROVAL.value: "awaiting_approval",
            PatchStatus.APPROVED.value: "awaiting_approval",
            PatchStatus.APPLIED.value: "tested" if review.passed(job.tests_run) else "applied",
            PatchStatus.ROLLED_BACK.value: "rolled_back",
        }
        new_status = status_map.get(patch.status.value)
        updates: dict[str, Any] = {}
        if new_status and new_status != job.status:
            updates["status"] = new_status
        if not job.content_hash and patch.content_hash:
            updates["content_hash"] = patch.content_hash
        if not job.diffs and patch.validation and patch.validation.file_diffs:
            updates["diffs"] = [d.model_dump() for d in patch.validation.file_diffs]
        if not job.validation and patch.validation:
            updates["validation"] = patch.validation.model_dump()

        if updates:
            self._update_job(job, **updates)
        return job

    async def reconcile_laptop_job(self, job: DevelopmentJob) -> DevelopmentJob:
        """Reconciles a laptop development job against the authoritative laptop agent patch metadata."""
        if not job.patch_id or not job.workspace_id:
            return job
        if not self.bridge_manager.is_agent_online(job.workspace_id):
            # Agent is offline; retain persisted state without failing or falling back to cloud
            return job

        try:
            patch_data = await self.bridge_manager.send_command(
                job.workspace_id,
                "get_patch",
                {"patch_id": job.patch_id},
                timeout=10.0,
            )
            if not isinstance(patch_data, dict):
                return job

            status_val = patch_data.get("status")
            status_map = {
                "AWAITING_APPROVAL": "awaiting_approval",
                "APPROVED": "awaiting_approval",
                "APPLIED": "tested" if review.passed(job.tests_run) else "applied",
                "ROLLED_BACK": "rolled_back",
            }
            new_status = status_map.get(str(status_val).upper())
            updates: dict[str, Any] = {}
            if new_status and new_status != job.status:
                updates["status"] = new_status
            if patch_data.get("content_hash") and patch_data["content_hash"] != job.content_hash:
                updates["content_hash"] = patch_data["content_hash"]
            if patch_data.get("validation"):
                val = patch_data["validation"]
                if isinstance(val, dict):
                    updates["validation"] = val
                    if val.get("file_diffs") and not job.diffs:
                        updates["diffs"] = val["file_diffs"]
            if updates:
                self._update_job(job, **updates)
        except Exception as exc:
            _LOG.warning("Could not reconcile laptop job %s with agent %s: %s", job.job_id, job.workspace_id, exc)
        return job

    async def reconcile_job(self, job: DevelopmentJob) -> DevelopmentJob:
        """Reconciles a job against its target workspace (cloud or laptop)."""
        if job.workspace_type == "cloud":
            return self.reconcile_cloud_job(job)
        elif job.workspace_type == "laptop":
            return await self.reconcile_laptop_job(job)
        return job

    async def get_reconciled_job(self, job_id: str) -> Optional[DevelopmentJob]:
        """Retrieves and reconciles a job by its ID."""
        job = self.get_job(job_id)
        if not job:
            return None
        return await self.reconcile_job(job)
