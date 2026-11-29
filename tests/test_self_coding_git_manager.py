"""Unit tests for F.R.I.D.A.Y. Self-Coding Git Manager."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.self_coding.git_manager import GitManager


class SelfCodingGitManagerTests(unittest.TestCase):
    """Test suite for GitManager safe CLI operations and boundaries."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temp_dir.name).resolve()
        self.git_mgr = GitManager(self.workspace_root)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_run_git_uses_subprocess_list_and_shell_false(self) -> None:
        """Git execution must use argument list and strictly shell=False."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["git", "--version"],
                returncode=0,
                stdout="git version 2.45.0\n",
                stderr="",
            )
            code, out, _ = self.git_mgr._run_git(["--version"])
            self.assertEqual(code, 0)
            self.assertIn("git version", out)

            # Assert subprocess.run call properties
            mock_run.assert_called_once()
            _, kwargs = mock_run.call_args
            self.assertFalse(kwargs.get("shell"))
            self.assertEqual(kwargs.get("cwd"), str(self.workspace_root))

    def test_run_git_rejects_nul_bytes(self) -> None:
        """Git arguments containing NUL bytes must be rejected immediately."""
        with self.assertRaises(ValueError):
            self.git_mgr._run_git(["status\x00"])

    def test_git_availability_detection(self) -> None:
        """Returns True when git executable responds with version string."""
        with patch.object(self.git_mgr, "_run_git", return_value=(0, "git version 2.43.0", "")):
            self.assertTrue(self.git_mgr.is_git_available())

        with patch.object(self.git_mgr, "_run_git", return_value=(-1, "", "git executable not found")):
            self.assertFalse(self.git_mgr.is_git_available())

    def test_git_repo_detection(self) -> None:
        """Checks rev-parse --is-inside-work-tree."""
        with patch.object(self.git_mgr, "_run_git", return_value=(0, "true", "")):
            self.assertTrue(self.git_mgr.is_git_repo())

        with patch.object(self.git_mgr, "_run_git", return_value=(128, "", "fatal: not a git repo")):
            self.assertFalse(self.git_mgr.is_git_repo())

    def test_current_branch_detection(self) -> None:
        """Detects branch name or detached HEAD."""
        with patch.object(self.git_mgr, "is_git_available", return_value=True):
            with patch.object(self.git_mgr, "is_git_repo", return_value=True):
                with patch.object(self.git_mgr, "_run_git", return_value=(0, "feature/self-coding", "")):
                    self.assertEqual(self.git_mgr.get_current_branch(), "feature/self-coding")

    def test_dirty_working_tree_detection(self) -> None:
        """Detects uncommitted modifications or untracked files."""
        porcelain_output = " M app/main.py\n?? new_script.py\n"
        with patch.object(self.git_mgr, "is_git_available", return_value=True):
            with patch.object(self.git_mgr, "is_git_repo", return_value=True):
                with patch.object(self.git_mgr, "_run_git", return_value=(0, porcelain_output, "")):
                    self.assertTrue(self.git_mgr.has_uncommitted_changes())
                    uncommitted = self.git_mgr.get_uncommitted_files()
                    self.assertEqual(len(uncommitted), 2)
                    self.assertIn("app/main.py", uncommitted)
                    self.assertIn("new_script.py", uncommitted)

    def test_dirty_working_tree_blocks_branch_creation(self) -> None:
        """Branch creation is refused if uncommitted changes exist to protect user state."""
        with patch.object(self.git_mgr, "is_git_available", return_value=True):
            with patch.object(self.git_mgr, "is_git_repo", return_value=True):
                with patch.object(self.git_mgr, "has_uncommitted_changes", return_value=True):
                    success, msg = self.git_mgr.create_patch_branch("patch_1234")
                    self.assertFalse(success)
                    self.assertIn("uncommitted user changes", msg)

    def test_create_checkpoint_tag(self) -> None:
        """Creates annotated git tag on HEAD."""
        with patch.object(self.git_mgr, "is_git_available", return_value=True):
            with patch.object(self.git_mgr, "is_git_repo", return_value=True):
                with patch.object(self.git_mgr, "_run_git", return_value=(0, "", "")) as mock_run:
                    tag = self.git_mgr.create_checkpoint_tag("patch_abcd1234")
                    self.assertIsNotNone(tag)
                    self.assertTrue(tag.startswith("self-coding-checkpoint-patch_abcd1234-"))
                    mock_run.assert_called_once()
                    args = mock_run.call_args[0][0]
                    self.assertIn("tag", args)
                    self.assertIn("-a", args)

    def test_git_unavailable_fallback(self) -> None:
        """Gracefully handles missing Git binary without exceptions."""
        with patch.object(self.git_mgr, "is_git_available", return_value=False):
            self.assertFalse(self.git_mgr.is_git_repo())
            self.assertIsNone(self.git_mgr.get_current_branch())
            self.assertFalse(self.git_mgr.has_uncommitted_changes())
            self.assertEqual(self.git_mgr.get_uncommitted_files(), [])
            self.assertIsNone(self.git_mgr.create_checkpoint_tag("patch_1"))
            success, msg = self.git_mgr.create_patch_branch("patch_1")
            self.assertFalse(success)


if __name__ == "__main__":
    unittest.main()
