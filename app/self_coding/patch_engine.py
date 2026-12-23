"""Core Patch Management Engine for F.R.I.D.A.Y. Secure Self-Coding Architecture.

Provides AST syntax validation, unified diffing, secret leakage scanning,
file classification (Category A/B/C), concurrency protection, backup snapshots,
atomic file deployment, and transactional rollback.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app import access_control
from app.self_coding.git_manager import GitManager
from app.self_coding.schemas import (
    Checkpoint,
    FileCategory,
    PatchApprovalRequest,
    PatchDiff,
    PatchFile,
    PatchProposal,
    PatchStatus,
    PatchStatusResponse,
    PatchValidationResult,
    RollbackResult,
)
from core import path_guard

_LOG = logging.getLogger("friday.self_coding.engine")
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Category A: Immutable Core Security Files (READ-ONLY FOREVER)
_CATEGORY_A_RELATIVE_PATHS = frozenset({
    "core/security.py",
    "core/confirm.py",
    "core/path_guard.py",
    "core/sandbox.py",
})

# Secret detection regex patterns for diff and content scanning
_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    re.compile(r"(?:api[_-]?key|secret[_-]?key|auth[_-]?token|access[_-]?token)\s*[:=]\s*['\"][A-Za-z0-9_\-\.]{16,}['\"]", re.IGNORECASE),
    re.compile(r"(?:password|passwd|passphrase)\s*[:=]\s*['\"][^'\"]{8,}['\"]", re.IGNORECASE),
    re.compile(r"AIza[0-9A-Za-z-_]{35}"),  # Google API key pattern
    re.compile(r"(?:[0-9]{8,10}:[a-zA-Z0-9_-]{35})"),  # Telegram bot token pattern
    re.compile(r"eyJ[A-Za-z0-9-_=]{15,}\.[A-Za-z0-9-_=]{15,}\.[A-Za-z0-9-_.+/=]{15,}"),  # Typical JWT token
]


class PatchEngineError(Exception):
    """Base error for patch engine operations."""
    pass


class CategoryViolationError(PatchEngineError):
    """Raised when an operation targets an immutable or protected file category."""
    pass


class ConcurrencyConflictError(PatchEngineError):
    """Raised when a target file on disk changed after the patch was proposed."""
    pass


class InvalidPatchStateError(PatchEngineError):
    """Raised when a state transition is invalid."""
    pass


from . import review


def serialized(operation):
    from functools import wraps
    @wraps(operation)
    def locked(self, *args, **kwargs):
        with self._lock:
            return operation(self, *args, **kwargs)
    return locked


class PatchEngine:
    """Manages the full lifecycle of self-coding proposals, validations, backups, and deployments."""

    def __init__(
        self,
        workspace_root: Path | None = None,
        staging_root: Path | None = None,
        backup_root: Path | None = None,
        git_mgr: GitManager | None = None,
    ) -> None:
        self.workspace_root = (workspace_root or _PROJECT_ROOT).resolve()
        self.staging_root = (staging_root or self.workspace_root / "staging" / "self_coding").resolve()
        self.backup_root = (backup_root or self.workspace_root / "backups" / "self_coding").resolve()
        self.git_mgr = git_mgr or GitManager(self.workspace_root)

        self.staging_root.mkdir(parents=True, exist_ok=True)
        self.backup_root.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._patches: dict[str, dict[str, Any]] = {}
        self._load_persisted_patches()

    def _load_persisted_patches(self) -> None:
        """Loads existing staged patches from disk on startup."""
        if not self.staging_root.exists():
            return
        for child in self.staging_root.iterdir():
            if child.is_dir():
                meta_file = child / "patch_metadata.json"
                if meta_file.is_file():
                    try:
                        data = json.loads(meta_file.read_text(encoding="utf-8"))
                        patch_id = data.get("patch_id")
                        if patch_id:
                            self._patches[patch_id] = data
                    except Exception as exc:
                        _LOG.warning("Failed to load patch metadata from %s: %s", meta_file, exc)

    def _persist_patch(self, patch_data: dict[str, Any]) -> None:
        """Persists patch record and metadata to staging directory."""
        patch_id = patch_data["patch_id"]
        patch_dir = self.staging_root / patch_id
        patch_dir.mkdir(parents=True, exist_ok=True)
        meta_file = patch_dir / "patch_metadata.json"
        temp_file = patch_dir / f"meta.{secrets.token_hex(4)}.tmp"
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(patch_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, meta_file)
        finally:
            if temp_file.exists():
                temp_file.unlink(missing_ok=True)

    def _target(self, rel):
        target = path_guard.safe_join(self.workspace_root, rel)
        if target != self.workspace_root / rel:
            raise PatchEngineError("Workspace aliases are not patch targets.")
        return target

    def classify_file(self, relative_path: str) -> FileCategory:
        """Classifies a relative path into Category A (Immutable), Category C (Secrets), or Category B (Extensible)."""
        clean_rel = relative_path.replace("\\", "/").strip().lstrip("/")

        # Check Category A (Immutable Core Security)
        if clean_rel.casefold() in _CATEGORY_A_RELATIVE_PATHS:
            return FileCategory.CATEGORY_A

        # Check Category C (Config, Environment, Secrets, DBs)
        lower = clean_rel.lower()
        if (
            lower.startswith(".env")
            or lower.startswith("config/")
            or lower.startswith(".git/")
            or lower.endswith(".key")
            or lower.endswith(".pem")
            or lower.endswith(".p12")
            or lower.endswith(".db")
            or lower.endswith(".sqlite")
            or lower.endswith(".sqlite3")
            or lower in ("master_auth.json", "speaker_token.key", "api_keys.json")
        ):
            return FileCategory.CATEGORY_C

        if review.protected(clean_rel):
            return FileCategory.CATEGORY_A

        try:
            resolved = self._target(clean_rel)
            # Use path_guard's secret root checker
            reason = path_guard.protected_reason(resolved, write=False)
            if reason and "credential" in reason.lower():
                return FileCategory.CATEGORY_C
        except Exception:
            return FileCategory.CATEGORY_C

        return FileCategory.CATEGORY_B

    def scan_for_secrets(self, text: str) -> tuple[bool, list[str]]:
        """Scans code/diff text for secret patterns. Returns (is_clean, findings)."""
        if not text:
            return True, []
        findings = []
        for pattern in _SECRET_PATTERNS:
            matches = pattern.findall(text)
            if matches:
                findings.append(f"Secret pattern matched: {pattern.pattern[:30]}...")
        return len(findings) == 0, findings

    def validate_ast(self, content: str, filename: str) -> tuple[bool, Optional[str]]:
        """Validates Python syntax using ast.parse. Non-python files always pass."""
        if not filename.endswith(".py"):
            return True, None
        try:
            ast.parse(content, filename=filename)
            return True, None
        except SyntaxError as exc:
            return False, f"SyntaxError at line {exc.lineno}, col {exc.offset}: {exc.msg}"
        except Exception as exc:
            return False, f"AST parsing failure: {exc}"

    def calculate_file_hash(self, path: Path) -> Optional[str]:
        """Calculates SHA-256 of an existing file on disk, or None if not found."""
        if not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def calculate_content_hash(self, files: list[dict[str, Any]]) -> str:
        """Computes a deterministic SHA-256 digest over all proposed files in a patch."""
        sorted_files = sorted(files, key=lambda f: f["path"])
        hasher = hashlib.sha256()
        for f in sorted_files:
            hasher.update(f["path"].encode("utf-8"))
            hasher.update(b"\x00")
            hasher.update((f.get("original_hash") or "absent").encode("ascii"))
            hasher.update(b"\x00")
            hasher.update(f["proposed_content"].encode("utf-8"))
            hasher.update(b"\x00")
        return hasher.hexdigest()

    def propose_patch(self, proposal: PatchProposal, created_by: str = "master") -> PatchStatusResponse:
        """Stages a new multi-file patch proposal and executes initial validation."""
        patch_id = f"patch_{secrets.token_hex(8)}"
        now_iso = datetime.now(timezone.utc).isoformat()

        names = [f.path.casefold().replace("/", "__") for f in proposal.files]
        if len(names) != len(set(names)) or "manifest.json" in names:
            raise PatchEngineError("Ambiguous patch destinations.")
        patch_files_data = []
        for f in proposal.files:
            target_path = self._target(f.path)
            # Recheck symlinks
            if os.path.islink(target_path):
                raise ValueError(f"Symlinks are prohibited: {f.path}")

            # Capture current disk hash if not explicitly provided
            original_hash = f.original_hash or self.calculate_file_hash(target_path)

            patch_files_data.append({
                "path": f.path,
                "proposed_content": f.proposed_content,
                "original_hash": original_hash,
            })

        content_hash = self.calculate_content_hash(patch_files_data)

        # Stage files into staging directory
        patch_dir = self.staging_root / patch_id
        patch_dir.mkdir(parents=True, exist_ok=True)
        for pf in patch_files_data:
            staged_file = patch_dir / pf["path"].replace("/", "__")
            staged_file.write_text(pf["proposed_content"], encoding="utf-8")

        patch_record: dict[str, Any] = {
            "patch_id": patch_id,
            "title": proposal.title,
            "description": proposal.description,
            "status": PatchStatus.STAGED.value,
            "created_at": now_iso,
            "updated_at": now_iso,
            "created_by": created_by,
            "content_hash": content_hash,
            "files": patch_files_data,
            "approved_by": None,
            "approved_at": None,
            "applied_at": None,
            "backup_id": None,
            "checkpoint_id": None,
            "error_message": None,
        }

        with self._lock:
            self._patches[patch_id] = patch_record
            self._persist_patch(patch_record)

        # Run validation
        validation_res = self.validate_patch(patch_id)
        if validation_res.is_valid:
            patch_record["status"] = PatchStatus.AWAITING_APPROVAL.value
        else:
            patch_record["status"] = PatchStatus.FAILED.value
            patch_record["error_message"] = "; ".join(validation_res.errors)

        with self._lock:
            patch_record["validation"] = validation_res.model_dump()
            self._persist_patch(patch_record)

        return self._format_status_response(patch_record)

    def validate_patch(self, patch_id: str) -> PatchValidationResult:
        """Performs comprehensive multi-layer validation across all files in a patch."""
        with self._lock:
            record = self._patches.get(patch_id)
            if not record:
                raise PatchEngineError(f"Patch not found: {patch_id}")

        errors: list[str] = []
        warnings: list[str] = []
        file_diffs: list[PatchDiff] = []

        ast_syntax_clean = True
        secret_leakage_clean = True
        category_a_clean = True
        category_c_clean = True

        for pf in record["files"]:
            rel_path = pf["path"]
            proposed_content = pf["proposed_content"]

            # 1. Category Classification
            category = self.classify_file(rel_path)
            if category == FileCategory.CATEGORY_A:
                category_a_clean = False
                errors.append(f"REJECTED: File '{rel_path}' is an immutable Category A security file.")
            elif category == FileCategory.CATEGORY_C:
                category_c_clean = False
                errors.append(f"REJECTED: File '{rel_path}' is a protected Category C config/secret file.")

            # 2. Path Traversal & Symlink Check
            try:
                target_path = self._target(rel_path)
                if os.path.islink(target_path):
                    errors.append(f"REJECTED: Target path '{rel_path}' is a symlink.")
            except Exception as exc:
                errors.append(f"REJECTED: Invalid path '{rel_path}': {exc}")
                target_path = None

            # 3. AST Syntax Validation
            syntax_ok, syntax_err = self.validate_ast(proposed_content, rel_path)
            if not syntax_ok:
                ast_syntax_clean = False
                errors.append(f"Syntax validation failed in '{rel_path}': {syntax_err}")

            # 4. Secret Leakage Check
            secrets_clean, secret_findings = self.scan_for_secrets(proposed_content)
            if not secrets_clean:
                secret_leakage_clean = False
                errors.append(f"Secret leakage detected in proposed content for '{rel_path}': {'; '.join(secret_findings)}")

            # 5. Diff Calculation
            original_content = ""
            if target_path and target_path.is_file():
                try:
                    original_content = target_path.read_text(encoding="utf-8")
                except Exception as exc:
                    warnings.append(f"Could not read existing file '{rel_path}' for diff: {exc}")

            diff_lines = list(difflib.unified_diff(
                original_content.splitlines(keepends=True),
                proposed_content.splitlines(keepends=True),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
                lineterm="",
            ))
            diff_text = "".join(diff_lines)
            added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
            removed = sum(1 for line in diff_lines if line.startswith("-") and not line.startswith("---"))

            # Scan diff itself for secrets
            diff_secrets_clean, diff_secret_findings = self.scan_for_secrets(diff_text)
            if not diff_secrets_clean:
                secret_leakage_clean = False
                errors.append(f"Secret leakage detected in diff for '{rel_path}': {'; '.join(diff_secret_findings)}")

            file_diffs.append(PatchDiff(
                path=rel_path,
                diff_unified=diff_text,
                lines_added=added,
                lines_removed=removed,
                category=category,
                secret_scan_clean=secrets_clean and diff_secrets_clean,
                syntax_valid=syntax_ok,
                error_detail=syntax_err,
            ))

        if not errors:
            try:
                count = review.preview(record["files"])
                warnings.append(f"Isolated preview compiled {count} Python files. Review behavior separately.")
                for item in record["files"]:
                    _, issues = review.inspect_source(item["path"], item["proposed_content"])
                    warnings.extend(item["path"] + " · " + issue for issue in issues)
            except Exception:
                errors.append("Isolated candidate validation failed.")
        is_valid = len(errors) == 0 and ast_syntax_clean and secret_leakage_clean and category_a_clean and category_c_clean

        res = PatchValidationResult(
            patch_id=patch_id,
            is_valid=is_valid,
            errors=errors,
            warnings=warnings,
            ast_syntax_clean=ast_syntax_clean,
            secret_leakage_clean=secret_leakage_clean,
            category_a_clean=category_a_clean,
            category_c_clean=category_c_clean,
            file_diffs=file_diffs,
        )

        with self._lock:
            record["validation"] = res.model_dump()
            self._persist_patch(record)

        return res

    def get_patch_diff(self, patch_id: str) -> list[PatchDiff]:
        """Returns the calculated unified diffs for all files in a patch."""
        validation = self.validate_patch(patch_id)
        return validation.file_diffs

    @serialized
    def approve_patch(
        self,
        patch_id: str,
        master_passphrase: str,
        approver_id: str = "master",
        expected_content_hash: str | None = None,
    ) -> PatchStatusResponse:
        """Grants owner approval to a validated patch using Master Passphrase verification."""
        with self._lock:
            record = self._patches.get(patch_id)
            if not record:
                raise PatchEngineError(f"Patch not found: {patch_id}")

            current_status = record["status"]
            if current_status not in (PatchStatus.AWAITING_APPROVAL.value, PatchStatus.STAGED.value):
                raise InvalidPatchStateError(
                    f"Cannot approve patch in status '{current_status}'. Must be AWAITING_APPROVAL or STAGED."
                )

        # Re-validate
        validation = self.validate_patch(patch_id)
        if not validation.is_valid:
            raise PatchEngineError(f"Cannot approve invalid patch: {'; '.join(validation.errors)}")

        # Verify Content Hash
        current_content_hash = record["content_hash"]
        if current_content_hash != self.calculate_content_hash(record["files"]):
            raise PatchEngineError("Patch changed. Generate a new preview.")
        if expected_content_hash and expected_content_hash != current_content_hash:
            raise PatchEngineError("Content hash mismatch: patch content changed since approval request.")

        # Verify Master Passphrase via existing access_control
        if not access_control.verify_master_passphrase(master_passphrase):
            raise PermissionError("Master Passphrase verification failed. Approval denied.")

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            record["status"] = PatchStatus.APPROVED.value
            record["approved_by"] = approver_id
            record["approved_at"] = now_iso
            record["updated_at"] = now_iso
            self._persist_patch(record)

        _LOG.info("Patch %s successfully approved by %s.", patch_id, approver_id)
        return self._format_status_response(record)

    @serialized
    def apply_patch(self, patch_id: str, master_passphrase: str) -> PatchStatusResponse:
        """Atomically deploys an approved patch to the repository with backup snapshotting."""
        with self._lock:
            record = self._patches.get(patch_id)
            if not record:
                raise PatchEngineError(f"Patch not found: {patch_id}")

            if record["status"] != PatchStatus.APPROVED.value:
                raise InvalidPatchStateError(f"Cannot apply patch in status '{record['status']}'. Must be APPROVED.")

        # Verify Master Passphrase
        if not access_control.verify_master_passphrase(master_passphrase):
            raise PermissionError("Master Passphrase verification failed. Patch application denied.")

        if record["content_hash"] != self.calculate_content_hash(record["files"]):
            raise PatchEngineError("Approved content changed.")
        # Concurrency & Pre-Flight Check: Verify all target files on disk
        for pf in record["files"]:
            rel_path = pf["path"]
            # Category checks
            cat = self.classify_file(rel_path)
            if cat == FileCategory.CATEGORY_A:
                raise CategoryViolationError(f"Category A modification attempt blocked: {rel_path}")
            if cat == FileCategory.CATEGORY_C:
                raise CategoryViolationError(f"Category C modification attempt blocked: {rel_path}")

            target_path = self._target(rel_path)
            if os.path.islink(target_path):
                raise PatchEngineError(f"Target path is a symlink: {rel_path}")

            # Concurrency check against expected original hash
            current_hash = self.calculate_file_hash(target_path)
            expected_hash = pf.get("original_hash")
            if current_hash != expected_hash:
                raise ConcurrencyConflictError(
                    f"File '{rel_path}' was modified on disk after proposal was formed. Application aborted."
                )

        # 1. Create Git Checkpoint Tag if Git is available
        checkpoint_tag = self.git_mgr.create_checkpoint_tag(patch_id)

        # 2. Create Filesystem Backup Snapshot
        timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        backup_id = f"{timestamp_str}_{patch_id}"
        backup_dir = self.backup_root / backup_id
        backup_dir.mkdir(parents=True, exist_ok=True)

        backup_manifest: dict[str, Any] = {
            "patch_id": patch_id,
            "timestamp": timestamp_str,
            "git_tag": checkpoint_tag,
            "files": {},
            "new_files": [],
        }

        for pf in record["files"]:
            rel_path = pf["path"]
            target_path = self._target(rel_path)
            safe_bname = rel_path.replace("/", "__").replace("\\", "__")
            if target_path.is_file():
                dest_backup = backup_dir / safe_bname
                shutil.copy2(target_path, dest_backup)
                if self.calculate_file_hash(dest_backup) != pf["original_hash"]:
                    raise ConcurrencyConflictError("Backup differs from reviewed source.")
                backup_manifest["files"][rel_path] = {
                    "backup_file": safe_bname,
                    "sha256": self.calculate_file_hash(target_path),
                }
            else:
                backup_manifest["new_files"].append(rel_path)

        manifest_file = backup_dir / "manifest.json"
        manifest_file.write_text(json.dumps(backup_manifest, indent=2), encoding="utf-8")

        # 3. Atomic Replacement of all files
        written_paths: list[Path] = []
        try:
            for pf in record["files"]:
                rel_path = pf["path"]
                content = pf["proposed_content"]
                target_path = self._target(rel_path)
                target_path.parent.mkdir(parents=True, exist_ok=True)

                temp_file = target_path.with_name(f"{target_path.name}.{secrets.token_hex(6)}.tmp")
                try:
                    with open(temp_file, "w", encoding="utf-8", newline="") as f:
                        f.write(content)
                        f.flush()
                        os.fsync(f.fileno())

                    if target_path.exists():
                        try:
                            shutil.copymode(target_path, temp_file)
                        except Exception:
                            pass

                    if self.calculate_file_hash(target_path) != pf["original_hash"]:
                        raise ConcurrencyConflictError("Target changed during application.")
                    os.replace(temp_file, target_path)
                    written_paths.append(target_path)
                    if target_path.read_bytes() != content.encode("utf-8"):
                        raise PatchEngineError("Read-back verification failed.")
                finally:
                    if temp_file.exists():
                        temp_file.unlink(missing_ok=True)

        except Exception as apply_exc:
            _LOG.error("Failed mid-application of patch %s. Initiating emergency roll-forward recovery: %s", patch_id, apply_exc)
            # Revert any files written so far from backup
            for rel_path, meta in backup_manifest["files"].items():
                target_p = self._target(rel_path)
                backup_p = backup_dir / meta["backup_file"]
                if target_p in written_paths and backup_p.is_file():
                    shutil.copy2(backup_p, target_p)
            for new_rel in backup_manifest["new_files"]:
                target_p = self._target(new_rel)
                if target_p in written_paths and target_p.exists():
                    target_p.unlink(missing_ok=True)
            raise PatchEngineError(f"Patch application failed and was rolled back: {apply_exc}") from apply_exc

        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            record["exact_bytes"] = True
            record["status"] = PatchStatus.APPLIED.value
            record["applied_at"] = now_iso
            record["updated_at"] = now_iso
            record["backup_id"] = backup_id
            record["checkpoint_id"] = checkpoint_tag or backup_id
            self._persist_patch(record)

        _LOG.info("Patch %s successfully applied to repository.", patch_id)
        return self._format_status_response(record)

    @serialized
    def rollback_patch(
        self,
        patch_id: str,
        master_passphrase: str,
        reason: str = "Rollback requested",
        force: bool = False,
    ) -> RollbackResult:
        """Restores repository files from the backup snapshot created during apply.
        
        Aborts if any patched file was subsequently modified on disk by the user,
        unless force=True is explicitly set.
        """
        with self._lock:
            record = self._patches.get(patch_id)
            if not record:
                raise PatchEngineError(f"Patch not found: {patch_id}")

            if record["status"] != PatchStatus.APPLIED.value:
                raise InvalidPatchStateError(f"Cannot rollback patch in status '{record['status']}'. Must be APPLIED.")

            backup_id = record.get("backup_id")
            if not backup_id:
                raise PatchEngineError(f"No backup record found for patch: {patch_id}")

        # Verify Master Passphrase
        if not access_control.verify_master_passphrase(master_passphrase):
            raise PermissionError("Master Passphrase verification failed. Rollback denied.")

        # Safety Check: ensure user has not made subsequent modifications to the files
        if not force:
            for pf in record.get("files", []):
                rel_p = pf["path"]
                tgt_p = self._target(rel_p)
                if not tgt_p.is_file():
                    raise ConcurrencyConflictError("Applied file no longer exists.")
                if tgt_p.is_file():
                    try:
                        cur_text = tgt_p.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
                        applied_text = str(pf["proposed_content"]).replace("\r\n", "\n")
                        if (cur_text != applied_text or
                                (record.get("exact_bytes") and tgt_p.read_bytes() != pf["proposed_content"].encode("utf-8"))):
                            raise ConcurrencyConflictError(
                                f"File '{rel_p}' has been modified since patch application. Rollback aborted to prevent overwriting user changes."
                            )
                    except ConcurrencyConflictError:
                        raise
                    except Exception as read_exc:
                        raise ConcurrencyConflictError("Unable to verify rollback target.") from read_exc

        backup_dir = self.backup_root / backup_id
        manifest_file = backup_dir / "manifest.json"
        if not manifest_file.is_file():
            raise PatchEngineError(f"Corrupt or missing backup manifest at {manifest_file}")

        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        restored_files: list[str] = []

        expected = {f["path"]: f["original_hash"] for f in record["files"]}
        if (manifest.get("patch_id") != patch_id or
                set(manifest["new_files"]) != {p for p,h in expected.items() if h is None} or
                set(manifest["files"]) != {p for p,h in expected.items() if h is not None}):
            raise PatchEngineError("Backup manifest mismatch.")
        for rel_path, meta in manifest["files"].items():
            name = rel_path.replace("/", "__")
            if meta["backup_file"] != name or self.calculate_file_hash(backup_dir/name) != expected[rel_path]:
                raise PatchEngineError("Backup integrity check failed.")
        for rel in expected:
            self._target(rel)
            if review.protected(rel) or self.classify_file(rel) != FileCategory.CATEGORY_B:
                raise CategoryViolationError("Protected rollback target.")

        # Restore modified files from backup
        for rel_path, meta in manifest.get("files", {}).items():
            target_path = self._target(rel_path)
            src_backup = backup_dir / meta["backup_file"]
            if not src_backup.is_file():
                raise PatchEngineError(f"Missing backup file for '{rel_path}' in {backup_dir}")

            target_path.parent.mkdir(parents=True, exist_ok=True)
            temp_file = target_path.with_name(f"{target_path.name}.{secrets.token_hex(6)}.tmp")
            try:
                shutil.copy2(src_backup, temp_file)
                os.replace(temp_file, target_path)
                restored_files.append(rel_path)
            finally:
                if temp_file.exists():
                    temp_file.unlink(missing_ok=True)

        # Remove files that were newly created by the patch
        for new_rel in manifest.get("new_files", []):
            target_path = self._target(new_rel)
            if target_path.exists():
                target_path.unlink(missing_ok=True)
                restored_files.append(f"{new_rel} (deleted)")

        if any(self.calculate_file_hash(self._target(p)) != h for p,h in expected.items()):
            raise PatchEngineError("Rollback could not be verified.")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            record["status"] = PatchStatus.ROLLED_BACK.value
            record["updated_at"] = now_iso
            record["error_message"] = f"Rolled back: {reason}"
            self._persist_patch(record)

        _LOG.info("Patch %s successfully rolled back (%d files restored).", patch_id, len(restored_files))
        return RollbackResult(
            patch_id=patch_id,
            success=True,
            restored_files=restored_files,
            details=f"Restored {len(restored_files)} files from backup {backup_id}. Reason: {reason}",
        )

    def get_patch(self, patch_id: str) -> Optional[PatchStatusResponse]:
        """Retrieves patch status response by ID, or None if not found."""
        with self._lock:
            record = self._patches.get(patch_id)
            if not record:
                return None
            return self._format_status_response(record)

    def list_patches(self, status: Optional[str] = None) -> list[PatchStatusResponse]:
        """Lists tracked patches, optionally filtered by status, sorted newest first."""
        with self._lock:
            patches = [self._format_status_response(rec) for rec in self._patches.values()]
            if status:
                clean_st = status.upper().strip()
                patches = [
                    p for p in patches
                    if (p.status.value.upper() == clean_st if hasattr(p.status, "value") else str(p.status).upper() == clean_st)
                ]
            patches.sort(key=lambda p: p.created_at, reverse=True)
            return patches

    def list_checkpoints(self) -> list[Checkpoint]:
        """Lists all recorded safety checkpoints across backups."""
        checkpoints: list[Checkpoint] = []
        if not self.backup_root.exists():
            return []

        for bdir in sorted(self.backup_root.iterdir(), reverse=True):
            if bdir.is_dir():
                manifest_file = bdir / "manifest.json"
                if manifest_file.is_file():
                    try:
                        data = json.loads(manifest_file.read_text(encoding="utf-8"))
                        checkpoints.append(Checkpoint(
                            checkpoint_id=bdir.name,
                            patch_id=data.get("patch_id", "unknown"),
                            timestamp=data.get("timestamp", bdir.name),
                            backup_path=str(bdir),
                            git_tag=data.get("git_tag"),
                            files_affected=list(data.get("files", {}).keys()) + data.get("new_files", []),
                        ))
                    except Exception as exc:
                        _LOG.warning("Failed to parse checkpoint manifest in %s: %s", bdir, exc)

        return checkpoints

    def _format_status_response(self, record: dict[str, Any]) -> PatchStatusResponse:
        """Formats an internal record dictionary into a validated PatchStatusResponse."""
        validation_obj = None
        if record.get("validation"):
            validation_obj = PatchValidationResult(**record["validation"])

        return PatchStatusResponse(
            patch_id=record["patch_id"],
            title=record["title"],
            description=record["description"],
            status=PatchStatus(record["status"]),
            created_at=record["created_at"],
            updated_at=record["updated_at"],
            content_hash=record["content_hash"],
            approved_by=record.get("approved_by"),
            approved_at=record.get("approved_at"),
            applied_at=record.get("applied_at"),
            validation=validation_obj,
            backup_id=record.get("backup_id"),
            checkpoint_id=record.get("checkpoint_id"),
            error_message=record.get("error_message"),
            files=[f["path"] for f in record.get("files", [])],
        )
