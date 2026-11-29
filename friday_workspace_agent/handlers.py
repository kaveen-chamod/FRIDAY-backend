"""Restricted Workspace Handlers for F.R.I.D.A.Y. Windows Local Workspace Agent.

Enforces:
1. Strict directory containment to the approved workspace root.
2. Category C secret file denial (no read, no write, no listing).
3. Redaction of credentials from all inspected files and test outputs.
4. Strict allowlist execution for test suites (no arbitrary shell execution).
5. Passphrase-gated patch proposal, application, and rollback.
"""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from app import access_control
from app.self_coding.patch_engine import PatchEngine
from app.self_coding.schemas import PatchProposal
from friday_workspace_agent.config import WorkspaceConfig
from friday_workspace_agent.protocol import redact_secrets

_LOG = logging.getLogger("friday.workspace_agent.handlers")

# Category C: Sensitive files and directories strictly forbidden from inspection/modification
# Re-exported from neutral policy module for backward compatibility
from friday_workspace_agent.policy import (
    _CATEGORY_C_DIR_NAMES,
    _CATEGORY_C_FILE_PATTERNS,
)

# Sensitive environment variables to strip before executing subprocesses
_SENSITIVE_ENV_VARS = {
    "FRIDAY_MASTER_PASSPHRASE",
    "FRIDAY_API_TOKEN",
    "FRIDAY_WORKSPACE_AGENT_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_KEY",
    "DATABASE_URL",
}


class WorkspaceHandler:
    """Dispatches and executes authorized workspace commands with strict safety boundaries."""

    def __init__(self, config: WorkspaceConfig) -> None:
        self.config = config
        self.workspace_root = config.workspace_root.resolve()
        if not self.workspace_root.exists() or not self.workspace_root.is_dir():
            raise ValueError(f"Invalid workspace root: {self.workspace_root}")

        self.engine = PatchEngine(workspace_root=self.workspace_root)

    def _resolve_safe_path(self, rel_path: str, *, allow_category_c: bool = False) -> Path:
        """Resolves a relative path, verifying it stays within workspace root and obeys security boundaries."""
        clean = rel_path.strip().replace("\\", "/")
        if clean.startswith("/"):
            clean = clean.lstrip("/")

        target = (self.workspace_root / clean).resolve()

        # Boundary check: must be inside workspace root
        try:
            target.relative_to(self.workspace_root)
        except ValueError:
            raise PermissionError(f"Path traversal detected: '{rel_path}' escapes workspace root.")

        # Check Category C sensitive items
        if not allow_category_c:
            # Check directory ancestors
            rel_parts = target.relative_to(self.workspace_root).parts
            for part in rel_parts[:-1]:
                if part.lower() in _CATEGORY_C_DIR_NAMES:
                    raise PermissionError(f"Access to sensitive directory '{part}' is strictly prohibited.")

            # Check filename / target
            filename = target.name
            if filename.lower() in _CATEGORY_C_DIR_NAMES and target.is_dir():
                raise PermissionError(f"Access to sensitive directory '{filename}' is strictly prohibited.")

            for pattern in _CATEGORY_C_FILE_PATTERNS:
                if pattern.match(filename):
                    raise PermissionError(f"Access to sensitive file '{filename}' is strictly prohibited.")

        return target

    def handle_action(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        """Routes an authorized action to its specific handler method."""
        dispatch = {
            "status": self.handle_status,
            "list_files": self.handle_list_files,
            "read_file": self.handle_read_file,
            "file_info": self.handle_file_info,
            "run_tests": self.handle_run_tests,
            "patch_propose": self.handle_patch_propose,
            "patch_approve": self.handle_patch_approve,
            "patch_apply": self.handle_patch_apply,
            "patch_rollback": self.handle_patch_rollback,
            "list_patches": self.handle_list_patches,
            "get_patch": self.handle_get_patch,
        }

        handler = dispatch.get(action)
        if not handler:
            raise ValueError(f"Unsupported action: '{action}'. Allowed: {list(dispatch.keys())}")

        return handler(params)

    # -----------------------------------------------------------------------
    # Action Implementations
    # -----------------------------------------------------------------------

    def handle_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """Returns workspace agent and environment health status."""
        git_info = {"branch": None, "is_clean": True, "uncommitted_count": 0}
        try:
            # Check branch
            res_branch = subprocess.run(
                ["git", "branch", "--show-current"],
                cwd=str(self.workspace_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=5.0,
            )
            if res_branch.returncode == 0:
                git_info["branch"] = res_branch.stdout.strip()

            # Check status
            res_status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=str(self.workspace_root),
                capture_output=True,
                text=True,
                check=False,
                timeout=5.0,
            )
            if res_status.returncode == 0:
                lines = [ln for ln in res_status.stdout.splitlines() if ln.strip()]
                git_info["is_clean"] = len(lines) == 0
                git_info["uncommitted_count"] = len(lines)
        except Exception as exc:
            _LOG.warning("Failed to query git status: %s", exc)

        return {
            "workspace_id": self.config.workspace_id,
            "workspace_root": str(self.workspace_root),
            "os": f"{platform.system()} {platform.release()}",
            "architecture": platform.machine(),
            "python_version": platform.python_version(),
            "git": git_info,
            "active_patches": len(self.engine._patches),
        }

    def handle_list_files(self, params: dict[str, Any]) -> dict[str, Any]:
        """Lists directory entries while filtering out Category C secrets."""
        # Accept both "directory" and "relative_path", preferring "directory" when provided
        raw_dir = params.get("directory")
        if raw_dir is None:
            raw_dir = params.get("relative_path")
        rel_dir = str(raw_dir or "").strip()
        recursive = bool(params.get("recursive", True))
        max_depth = min(int(params.get("max_depth", 4)), 10)

        target_dir = self._resolve_safe_path(rel_dir)
        if not target_dir.exists() or not target_dir.is_dir():
            raise ValueError(f"Directory does not exist: '{rel_dir}'")

        entries: list[dict[str, Any]] = []

        def _scan(curr_dir: Path, current_depth: int) -> None:
            if current_depth > max_depth:
                return

            try:
                for item in sorted(curr_dir.iterdir()):
                    # Skip Category C directory names
                    if item.is_dir() and item.name.lower() in _CATEGORY_C_DIR_NAMES:
                        continue

                    # Check Category C file patterns
                    if item.is_file():
                        if any(p.match(item.name) for p in _CATEGORY_C_FILE_PATTERNS):
                            continue

                    rel_item_path = str(item.relative_to(self.workspace_root)).replace("\\", "/")
                    is_dir = item.is_dir()
                    size = item.stat().st_size if not is_dir else 0
                    mtime = item.stat().st_mtime

                    entries.append({
                        "path": rel_item_path,
                        "relative_path": rel_item_path,
                        "name": item.name,
                        "is_dir": is_dir,
                        "size": size,
                        "mtime": mtime,
                    })

                    if is_dir and recursive:
                        _scan(item, current_depth + 1)
            except PermissionError:
                pass

        _scan(target_dir, 1)
        return {
            "directory": rel_dir,
            "relative_path": rel_dir,
            "count": len(entries),
            "files": entries,
        }

    def handle_read_file(self, params: dict[str, Any]) -> dict[str, Any]:
        """Reads a permitted source text file, redacting credentials."""
        rel_path = str(params.get("path") or "").strip()
        if not rel_path:
            raise ValueError("Path is required")

        file_path = self._resolve_safe_path(rel_path)
        if not file_path.exists() or not file_path.is_file():
            raise FileNotFoundError(f"File not found: '{rel_path}'")

        file_size = file_path.stat().st_size
        if file_size > self.config.max_file_read_bytes:
            raise ValueError(
                f"File size ({file_size} bytes) exceeds maximum permitted limit ({self.config.max_file_read_bytes} bytes)"
            )

        # Detect binary files
        with open(file_path, "rb") as f:
            chunk = f.read(8192)
            if b"\x00" in chunk:
                raise ValueError("Binary files cannot be read as text")

        raw_text = file_path.read_text(encoding="utf-8", errors="replace")
        sanitized_text = redact_secrets(raw_text)
        file_hash = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()

        return {
            "path": rel_path.replace("\\", "/"),
            "content": sanitized_text,
            "size": len(sanitized_text),
            "sha256": file_hash,
            "is_redacted": sanitized_text != raw_text,
        }

    def handle_file_info(self, params: dict[str, Any]) -> dict[str, Any]:
        """Returns file metadata and hash."""
        rel_path = str(params.get("path") or "").strip()
        if not rel_path:
            raise ValueError("Path is required")

        file_path = self._resolve_safe_path(rel_path)
        if not file_path.exists():
            return {"path": rel_path.replace("\\", "/"), "exists": False}

        stat = file_path.stat()
        file_hash = None
        if file_path.is_file():
            h = hashlib.sha256()
            with open(file_path, "rb") as f:
                while chunk := f.read(65536):
                    h.update(chunk)
            file_hash = h.hexdigest()

        return {
            "path": rel_path.replace("\\", "/"),
            "exists": True,
            "is_file": file_path.is_file(),
            "is_dir": file_path.is_dir(),
            "size": stat.st_size if file_path.is_file() else 0,
            "mtime": stat.st_mtime,
            "sha256": file_hash,
        }

    def handle_run_tests(self, params: dict[str, Any]) -> dict[str, Any]:
        """Executes authorized tests inside a restricted, sanitized environment."""
        target_param = str(params.get("suite") or params.get("test_target") or "").strip()
        if not target_param or target_param in ("default", "sanity"):
            default_test = "tests/test_workspace_agent_security.py"
            if (self.workspace_root / default_test).exists():
                suite = default_test
            else:
                suite = "all"
        else:
            suite = target_param

        pattern = str(params.get("pattern") or "test_*.py").strip()
        raw_timeout = float(params.get("timeout") or self.config.test_timeout_seconds)
        timeout = min(max(1.0, raw_timeout), 105.0)

        # Validate pattern
        if not re.match(r"^[a-zA-Z0-9_.*-]+$", pattern):
            raise ValueError(f"Invalid test pattern: '{pattern}'")

        # Build command based on strict allowlist
        if suite == "all":
            cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", pattern]
        elif suite.startswith("tests/"):
            clean_suite = suite.replace("\\", "/")
            if not re.match(r"^tests/[a-zA-Z0-9_./-]+$", clean_suite):
                raise ValueError(f"Invalid test suite path: '{clean_suite}'")
            test_file = self._resolve_safe_path(clean_suite)
            if not test_file.exists():
                raise FileNotFoundError(f"Test file not found: {clean_suite}")
            cmd = [sys.executable, "-m", "unittest", clean_suite]
        else:
            raise ValueError(f"Unauthorized test suite: '{suite}'. Must be 'all' or start with 'tests/'")

        # Prepare sanitized environment
        env = os.environ.copy()
        for sensitive_var in _SENSITIVE_ENV_VARS:
            env.pop(sensitive_var, None)

        start_time = time.monotonic()
        try:
            res = subprocess.run(
                cmd,
                cwd=str(self.workspace_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            duration = time.monotonic() - start_time
            return {
                "exit_code": res.returncode,
                "stdout": redact_secrets(res.stdout),
                "stderr": redact_secrets(res.stderr),
                "duration_seconds": round(duration, 3),
            }
        except subprocess.TimeoutExpired as exc:
            duration = time.monotonic() - start_time
            out_stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            out_stderr = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            timeout_msg = f"Test run timed out after {timeout:.1f}s"
            if out_stderr:
                out_stderr = f"{timeout_msg}\n{out_stderr}"
            else:
                out_stderr = timeout_msg
            return {
                "exit_code": -1,
                "stdout": redact_secrets(out_stdout),
                "stderr": redact_secrets(out_stderr),
                "duration_seconds": round(duration, 3),
            }
        except Exception as exc:
            duration = time.monotonic() - start_time
            return {
                "exit_code": 1,
                "stdout": "",
                "stderr": f"Test runner execution failed: {exc}",
                "duration_seconds": round(duration, 3),
            }

    def handle_patch_propose(self, params: dict[str, Any]) -> dict[str, Any]:
        """Proposes a patch using the local PatchEngine."""
        proposal = PatchProposal(**params)
        res = self.engine.propose_patch(proposal, created_by="laptop_agent")
        return res.model_dump()

    def handle_patch_approve(self, params: dict[str, Any]) -> dict[str, Any]:
        """Approves a staged patch after verifying Master Passphrase."""
        patch_id = str(params.get("patch_id") or "").strip()
        passphrase = str(params.get("master_passphrase") or "").strip()
        approver_id = str(params.get("approver_id") or "master").strip()
        expected_content_hash = params.get("expected_content_hash")
        if expected_content_hash is not None:
            expected_content_hash = str(expected_content_hash).strip() or None

        if not access_control.verify_master_passphrase(passphrase):
            raise PermissionError("Invalid Master Passphrase")

        res = self.engine.approve_patch(
            patch_id=patch_id,
            master_passphrase=passphrase,
            approver_id=approver_id,
            expected_content_hash=expected_content_hash,
        )
        return res.model_dump()

    def handle_patch_apply(self, params: dict[str, Any]) -> dict[str, Any]:
        """Applies an approved patch after verifying Master Passphrase."""
        patch_id = str(params.get("patch_id") or "").strip()
        passphrase = str(params.get("master_passphrase") or "").strip()

        if not access_control.verify_master_passphrase(passphrase):
            raise PermissionError("Invalid Master Passphrase")

        res = self.engine.apply_patch(patch_id=patch_id, master_passphrase=passphrase)
        return res.model_dump()

    def handle_patch_rollback(self, params: dict[str, Any]) -> dict[str, Any]:
        """Rolls back an applied patch after verifying Master Passphrase."""
        patch_id = str(params.get("patch_id") or "").strip()
        passphrase = str(params.get("master_passphrase") or "").strip()
        reason = str(params.get("reason") or "Rolled back via laptop agent").strip()
        force = bool(params.get("force", False))

        if not access_control.verify_master_passphrase(passphrase):
            raise PermissionError("Invalid Master Passphrase")

        res = self.engine.rollback_patch(patch_id, passphrase, reason=reason, force=force)
        return res.model_dump()

    def handle_list_patches(self, params: dict[str, Any]) -> dict[str, Any]:
        """Lists all patches managed by this agent, optionally filtered by status."""
        status_filter = params.get("status")
        patches = self.engine.list_patches(status=status_filter)
        return {"patches": [p.model_dump() for p in patches]}

    def handle_get_patch(self, params: dict[str, Any]) -> dict[str, Any]:
        """Retrieves a specific patch managed by this agent."""
        patch_id = str(params.get("patch_id") or "").strip()
        patch = self.engine.get_patch(patch_id)
        if not patch:
            from app.self_coding.patch_engine import PatchEngineError
            raise PatchEngineError(f"Patch not found: {patch_id}")
        return patch.model_dump()
