"""Pydantic schemas and data contracts for F.R.I.D.A.Y. Secure Self-Coding Architecture."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field, field_validator


class PatchStatus(str, Enum):
    CREATED = "CREATED"
    STAGED = "STAGED"
    VALIDATED = "VALIDATED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    APPLIED = "APPLIED"
    TESTING = "TESTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ROLLED_BACK = "ROLLED_BACK"
    REJECTED = "REJECTED"


class FileCategory(str, Enum):
    CATEGORY_A = "CATEGORY_A"  # Immutable core security (Read-only forever)
    CATEGORY_B = "CATEGORY_B"  # Extensible system modules (Patchable)
    CATEGORY_C = "CATEGORY_C"  # Config & secrets (Zero-leakage, unpatchable)


class PatchFile(BaseModel):
    """Represents a single file modification within a patch."""
    path: str = Field(..., min_length=1, max_length=255, description="Relative project path")
    proposed_content: str = Field(..., max_length=1_000_000, description="Full proposed file content")
    original_hash: Optional[str] = Field(default=None, max_length=64, description="SHA-256 of target file when proposal was formed")

    @field_validator("path")
    @classmethod
    def validate_relative_path(cls, v: str) -> str:
        clean = v.strip().replace("\\", "/")
        if not clean or "\x00" in clean:
            raise ValueError("Path cannot be empty or contain NUL bytes.")
        if clean.startswith("/") or clean.startswith("~") or (len(clean) > 1 and clean[1] == ":"):
            raise ValueError("Path must be a relative project path without drive letters or root slashes.")
        parts = [p for p in clean.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            raise ValueError("Path traversal ('..') is strictly prohibited.")
        return "/".join(parts)


# Type alias for backward compatibility
FilePatch = PatchFile


class PatchProposal(BaseModel):
    """Request payload to propose a new multi-file patch."""
    title: str = Field(..., min_length=3, max_length=120)
    description: str = Field(..., min_length=3, max_length=2000)
    files: list[PatchFile] = Field(..., min_length=1, max_length=30)


class PatchDiff(BaseModel):
    """Unified diff and metrics for a single modified file."""
    path: str
    diff_unified: str
    lines_added: int
    lines_removed: int
    category: FileCategory
    secret_scan_clean: bool
    syntax_valid: bool
    error_detail: Optional[str] = None


class PatchValidationResult(BaseModel):
    """Validation report for an entire patch proposal."""
    patch_id: str
    is_valid: bool
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    ast_syntax_clean: bool
    secret_leakage_clean: bool
    category_a_clean: bool
    category_c_clean: bool
    file_diffs: list[PatchDiff] = Field(default_factory=list)


class Checkpoint(BaseModel):
    """Safety checkpoint record created prior to repository modifications."""
    checkpoint_id: str
    patch_id: str
    timestamp: str
    backup_path: str
    git_tag: Optional[str] = None
    files_affected: list[str] = Field(default_factory=list)


class RollbackResult(BaseModel):
    """Outcome of a patch rollback operation."""
    patch_id: str
    success: bool
    restored_files: list[str] = Field(default_factory=list)
    details: str


class PatchStatusResponse(BaseModel):
    """Full lifecycle status and audit metadata of a patch."""
    patch_id: str
    title: str
    description: str
    status: PatchStatus
    created_at: str
    updated_at: str
    content_hash: str
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    applied_at: Optional[str] = None
    validation: Optional[PatchValidationResult] = None
    backup_id: Optional[str] = None
    checkpoint_id: Optional[str] = None
    error_message: Optional[str] = None
    files: list[str] = Field(default_factory=list)


class PatchApprovalRequest(BaseModel):
    """Privileged approval request secured by Master Passphrase."""
    master_passphrase: str = Field(..., min_length=16, max_length=1024)
    expected_content_hash: Optional[str] = Field(default=None, max_length=64)


class PatchApplyRequest(BaseModel):
    """Privileged execution request to apply an approved patch."""
    master_passphrase: str = Field(..., min_length=16, max_length=1024)


class PatchRollbackRequest(BaseModel):
    """Privileged request to revert an applied patch."""
    master_passphrase: str = Field(..., min_length=16, max_length=1024)
    reason: Optional[str] = Field(default="Manual owner rollback", max_length=500)


class EngineStatusResponse(BaseModel):
    """Status report of the self-coding engine and environment."""
    engine_enabled: bool
    git_available: bool
    is_git_repo: bool
    current_branch: Optional[str] = None
    has_uncommitted_changes: bool
    uncommitted_files_count: int
    active_patches_count: int
    checkpoints_count: int


class WorkspaceSummaryResponse(BaseModel):
    """Summary of a connected workspace agent session."""
    workspace_id: str
    is_online: bool
    connected_at: float
    last_heartbeat: float
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkspaceTreeRequest(BaseModel):
    """Request to inspect directory tree on a remote workspace."""
    relative_path: str = Field(default="", max_length=255)
    max_depth: int = Field(default=3, ge=1, le=8)


class WorkspaceReadFileRequest(BaseModel):
    """Request to read a text source file from a remote workspace."""
    path: str = Field(..., min_length=1, max_length=255)


class WorkspaceFileInfoRequest(BaseModel):
    """Request for file metadata and SHA-256 hash."""
    path: str = Field(..., min_length=1, max_length=255)


class WorkspaceRunTestsRequest(BaseModel):
    """Request to run an approved test suite on a remote workspace."""
    test_target: Optional[str] = Field(default=None, max_length=255)
    timeout: Optional[float] = Field(default=None, ge=1.0, le=180.0)


class WorkspacePatchApproveRequest(BaseModel):
    """Privileged request to approve a staged patch on a remote workspace."""
    patch_id: str = Field(..., min_length=1, max_length=64)
    master_passphrase: str = Field(..., min_length=16, max_length=1024)
    approver_id: Optional[str] = Field(default="master", max_length=128)
    expected_content_hash: Optional[str] = Field(default=None, max_length=128)


class WorkspacePatchApplyRequest(BaseModel):
    """Privileged request to apply an approved patch on a remote workspace."""
    patch_id: str = Field(..., min_length=1, max_length=64)
    master_passphrase: str = Field(..., min_length=16, max_length=1024)


class WorkspacePatchRollbackRequest(BaseModel):
    """Privileged request to revert a patch on a remote workspace."""
    patch_id: str = Field(..., min_length=1, max_length=64)
    master_passphrase: str = Field(..., min_length=16, max_length=1024)
    reason: Optional[str] = Field(default="Owner requested rollback", max_length=500)


# ---------------------------------------------------------------------------
# Development Engine Schemas (Stage 3)
# ---------------------------------------------------------------------------

class DevRequestPayload(BaseModel):
    """Natural-language development instruction payload."""
    request_text: str = Field(..., min_length=3, max_length=10_000)
    workspace_type: str = Field(default="cloud", pattern="^(cloud|laptop)$")
    workspace_id: Optional[str] = Field(default=None, max_length=128)


class DevJobResponse(BaseModel):
    """Full lifecycle status of an AI development job."""
    job_id: str
    request_text: str
    workspace_type: str
    workspace_id: Optional[str] = None
    status: str
    created_at: str
    updated_at: str
    patch_id: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    content_hash: Optional[str] = None
    diffs: list[dict[str, Any]] = Field(default_factory=list)
    validation: Optional[dict[str, Any]] = None
    tests_run: Optional[dict[str, Any]] = None
    history: list[dict[str, Any]] = Field(default_factory=list)
    error: Optional[str] = None


class DevApplyRequest(BaseModel):
    """Privileged request to apply an AI-generated patch."""
    master_passphrase: str = Field(..., min_length=16, max_length=1024)
    run_tests: bool = Field(default=True)


class DevRollbackRequest(BaseModel):
    """Privileged request to roll back an AI-generated patch."""
    master_passphrase: str = Field(..., min_length=16, max_length=1024)
    reason: Optional[str] = Field(default="Owner requested rollback", max_length=500)


class DevExplainRequest(BaseModel):
    """Request for architectural code explanation."""
    path: str = Field(..., min_length=1, max_length=255)
    workspace_type: str = Field(default="cloud", pattern="^(cloud|laptop)$")
    workspace_id: Optional[str] = Field(default=None, max_length=128)
    query: Optional[str] = Field(default=None, max_length=1000)


