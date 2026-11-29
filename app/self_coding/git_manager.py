"""Controlled Git interface for F.R.I.D.A.Y. Self-Coding Architecture.

Operates via safe subprocess argument lists (no shell=True).
Provides branch inspection, uncommitted change detection, checkpoint tagging,
and safety boundaries against accidental loss of user modifications.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any

_LOG = logging.getLogger("friday.self_coding.git")
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class GitManager:
    """Safely executes controlled Git CLI operations."""

    def __init__(self, workspace_root: Path | None = None) -> None:
        self.workspace_root = (workspace_root or _PROJECT_ROOT).resolve()

    def _run_git(
        self,
        args: list[str],
        *,
        timeout: float = 15.0,
        max_output_chars: int = 65536,
    ) -> tuple[int, str, str]:
        """Executes a git command with strict argument list isolation and timeout."""
        if not isinstance(args, list) or not all(isinstance(a, str) and "\x00" not in a for a in args):
            raise ValueError("Git arguments must be a clean list of strings without NUL bytes.")

        cmd = ["git", *args]
        try:
            result = subprocess.run(
                cmd,
                cwd=str(self.workspace_root),
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,  # Enforce NO shell execution
            )
            stdout = (result.stdout or "")[:max_output_chars].strip()
            stderr = (result.stderr or "")[:max_output_chars].strip()
            return result.returncode, stdout, stderr
        except FileNotFoundError:
            _LOG.info("Git binary not found on system PATH.")
            return -1, "", "git executable not found"
        except subprocess.TimeoutExpired:
            _LOG.warning("Git command timed out: %s", " ".join(cmd))
            return -2, "", "command timed out"
        except Exception as exc:
            _LOG.warning("Git execution failed: %s", exc)
            return -3, "", str(exc)

    def is_git_available(self) -> bool:
        """Returns True if the git CLI is installed and responsive."""
        code, stdout, _ = self._run_git(["--version"], timeout=5.0)
        return code == 0 and "git version" in stdout.lower()

    def is_git_repo(self) -> bool:
        """Returns True if the workspace root is inside an initialized git repo."""
        code, stdout, _ = self._run_git(["rev-parse", "--is-inside-work-tree"], timeout=5.0)
        return code == 0 and stdout.lower() == "true"

    def get_current_branch(self) -> str | None:
        """Returns the current branch name or HEAD identifier, or None."""
        if not self.is_git_available() or not self.is_git_repo():
            return None
        code, stdout, _ = self._run_git(["branch", "--show-current"], timeout=5.0)
        if code == 0 and stdout:
            return stdout
        # Fallback for detached HEAD
        code, stdout, _ = self._run_git(["rev-parse", "--short", "HEAD"], timeout=5.0)
        return f"HEAD ({stdout})" if code == 0 and stdout else None

    def get_head_commit(self) -> str | None:
        """Returns the current full 40-character HEAD commit hash."""
        if not self.is_git_available() or not self.is_git_repo():
            return None
        code, stdout, _ = self._run_git(["rev-parse", "HEAD"], timeout=5.0)
        return stdout if code == 0 and len(stdout) == 40 else None

    def has_uncommitted_changes(self) -> bool:
        """Returns True if there are any staged, unstaged, or untracked changes."""
        if not self.is_git_available() or not self.is_git_repo():
            return False
        code, stdout, _ = self._run_git(["status", "--porcelain"], timeout=8.0)
        return code == 0 and bool(stdout.strip())

    def get_uncommitted_files(self) -> list[str]:
        """Returns list of relative file paths with uncommitted changes."""
        if not self.is_git_available() or not self.is_git_repo():
            return []
        code, stdout, _ = self._run_git(["status", "--porcelain"], timeout=8.0)
        if code != 0 or not stdout:
            return []
        files = []
        for line in stdout.splitlines():
            line = line.strip()
            if len(line) > 3:
                # Format: XY PATH or XY "PATH"
                path_part = line[2:].strip().strip('"')
                if " -> " in path_part:
                    path_part = path_part.split(" -> ")[1].strip().strip('"')
                files.append(path_part)
        return files

    def create_checkpoint_tag(self, patch_id: str) -> str | None:
        """Creates a lightweight annotated Git checkpoint tag prior to patch application."""
        if not self.is_git_available() or not self.is_git_repo():
            return None

        clean_patch_id = "".join(c for c in patch_id if c.isalnum() or c in ("-", "_"))[:32]
        timestamp = int(time.time())
        tag_name = f"self-coding-checkpoint-{clean_patch_id}-{timestamp}"
        msg = f"F.R.I.D.A.Y. safety checkpoint before patch {clean_patch_id}"

        code, _, stderr = self._run_git(["tag", "-a", tag_name, "-m", msg], timeout=8.0)
        if code == 0:
            _LOG.info("Created safety checkpoint tag: %s", tag_name)
            return tag_name
        _LOG.warning("Failed to create checkpoint tag %s: %s", tag_name, stderr)
        return None

    def create_patch_branch(self, patch_id: str, branch_name: str | None = None) -> tuple[bool, str]:
        """Creates an isolated branch for a patch. Refuses if working tree is dirty."""
        if not self.is_git_available() or not self.is_git_repo():
            return False, "Git repository is not available in current workspace."

        if self.has_uncommitted_changes():
            return False, "Working tree has uncommitted user changes. Branch creation refused to prevent state loss."

        clean_patch_id = "".join(c for c in patch_id if c.isalnum() or c in ("-", "_"))[:32]
        target_branch = branch_name or f"patch/{clean_patch_id}"

        code, _, stderr = self._run_git(["checkout", "-b", target_branch], timeout=10.0)
        if code == 0:
            _LOG.info("Switched to patch branch: %s", target_branch)
            return True, f"Successfully created and checked out branch '{target_branch}'"
        return False, f"Failed to create branch: {stderr}"

    def rollback_patch_files(self, files: list[str]) -> tuple[bool, str]:
        """Restores specific tracked files to their HEAD state."""
        if not self.is_git_available() or not self.is_git_repo():
            return False, "Git is not available for repository rollback."

        clean_files = [f for f in files if isinstance(f, str) and f.strip() and ".." not in f]
        if not clean_files:
            return False, "No valid files specified for Git rollback."

        # Use git checkout HEAD -- files
        code, _, stderr = self._run_git(["checkout", "HEAD", "--", *clean_files], timeout=15.0)
        if code == 0:
            return True, f"Successfully restored {len(clean_files)} files to HEAD state via Git."
        return False, f"Git file rollback failed: {stderr}"
