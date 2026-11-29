"""Unit tests for F.R.I.D.A.Y. Self-Coding Patch Management Engine."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.self_coding.patch_engine import (
    CategoryViolationError,
    ConcurrencyConflictError,
    InvalidPatchStateError,
    PatchEngine,
    PatchEngineError,
)
from app.self_coding.schemas import (
    FileCategory,
    PatchFile,
    PatchProposal,
    PatchStatus,
)


class SelfCodingPatchEngineTests(unittest.TestCase):
    """Test suite for PatchEngine lifecycle, AST validation, categories, and rollbacks."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temp_dir.name).resolve()
        self.staging_root = self.workspace_root / "staging"
        self.backup_root = self.workspace_root / "backups"

        # Mock GitManager so engine tests run without relying on git CLI
        self.mock_git = MagicMock()
        self.mock_git.is_git_available.return_value = True
        self.mock_git.is_git_repo.return_value = True
        self.mock_git.create_checkpoint_tag.return_value = "self-coding-checkpoint-test"

        self.engine = PatchEngine(
            workspace_root=self.workspace_root,
            staging_root=self.staging_root,
            backup_root=self.backup_root,
            git_mgr=self.mock_git,
        )

        # Create dummy app folder and existing file
        self.app_dir = self.workspace_root / "app"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.sample_file = self.app_dir / "sample.py"
        self.sample_file.write_text("def hello():\n    return 'initial'\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_classify_file_categories(self) -> None:
        """Category A, B, and C classifications are strictly assigned."""
        # Category A: Immutable core security
        self.assertEqual(self.engine.classify_file("core/security.py"), FileCategory.CATEGORY_A)
        self.assertEqual(self.engine.classify_file("core/confirm.py"), FileCategory.CATEGORY_A)
        self.assertEqual(self.engine.classify_file("core/path_guard.py"), FileCategory.CATEGORY_A)
        self.assertEqual(self.engine.classify_file("core/sandbox.py"), FileCategory.CATEGORY_A)

        # Category C: Configuration and secrets
        self.assertEqual(self.engine.classify_file(".env"), FileCategory.CATEGORY_C)
        self.assertEqual(self.engine.classify_file(".env.local"), FileCategory.CATEGORY_C)
        self.assertEqual(self.engine.classify_file("config/master_auth.json"), FileCategory.CATEGORY_C)
        self.assertEqual(self.engine.classify_file("config/api_keys.json"), FileCategory.CATEGORY_C)
        self.assertEqual(self.engine.classify_file("private.key"), FileCategory.CATEGORY_C)
        self.assertEqual(self.engine.classify_file("memory/store.db"), FileCategory.CATEGORY_C)

        # Category B: Extensible modules
        self.assertEqual(self.engine.classify_file("app/sample.py"), FileCategory.CATEGORY_B)
        self.assertEqual(self.engine.classify_file("actions/custom.py"), FileCategory.CATEGORY_B)
        self.assertEqual(self.engine.classify_file("plugins/tool.py"), FileCategory.CATEGORY_B)

    def test_propose_valid_python_patch(self) -> None:
        """Valid Python code passes AST syntax check, creates unified diff, and enters AWAITING_APPROVAL."""
        proposed_code = "def hello():\n    return 'upgraded'\n"
        proposal = PatchProposal(
            title="Upgrade Hello",
            description="Upgrades hello function return value",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content=proposed_code,
                )
            ],
        )

        resp = self.engine.propose_patch(proposal)
        self.assertEqual(resp.status, PatchStatus.AWAITING_APPROVAL)
        self.assertIsNotNone(resp.validation)
        self.assertTrue(resp.validation.is_valid)
        self.assertTrue(resp.validation.ast_syntax_clean)
        self.assertTrue(resp.validation.secret_leakage_clean)
        self.assertEqual(len(resp.validation.file_diffs), 1)

        diff = resp.validation.file_diffs[0]
        self.assertEqual(diff.path, "app/sample.py")
        self.assertIn("-    return 'initial'", diff.diff_unified)
        self.assertIn("+    return 'upgraded'", diff.diff_unified)

    def test_propose_invalid_python_syntax_fails_validation(self) -> None:
        """Invalid Python syntax is caught by AST parser and fails validation."""
        broken_code = "def broken_syntax(\n    return missing_parenthesis\n"
        proposal = PatchProposal(
            title="Broken Code",
            description="Introduces syntax error",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content=broken_code,
                )
            ],
        )

        resp = self.engine.propose_patch(proposal)
        self.assertEqual(resp.status, PatchStatus.FAILED)
        self.assertFalse(resp.validation.is_valid)
        self.assertFalse(resp.validation.ast_syntax_clean)
        self.assertTrue(any("SyntaxError" in err for err in resp.validation.errors))

    def test_reject_category_a_modification(self) -> None:
        """Proposing modifications to Category A files fails validation immediately."""
        proposal = PatchProposal(
            title="Modify Security",
            description="Attempts modifying immutable security core",
            files=[
                PatchFile(
                    path="core/security.py",
                    proposed_content="# hacked security\n",
                )
            ],
        )

        resp = self.engine.propose_patch(proposal)
        self.assertEqual(resp.status, PatchStatus.FAILED)
        self.assertFalse(resp.validation.category_a_clean)
        self.assertTrue(any("Category A" in err for err in resp.validation.errors))

    def test_reject_category_c_modification(self) -> None:
        """Proposing modifications to Category C secret files fails validation."""
        proposal = PatchProposal(
            title="Modify Env",
            description="Attempts writing to .env",
            files=[
                PatchFile(
                    path=".env",
                    proposed_content="MALICIOUS_KEY=12345\n",
                )
            ],
        )

        resp = self.engine.propose_patch(proposal)
        self.assertEqual(resp.status, PatchStatus.FAILED)
        self.assertFalse(resp.validation.category_c_clean)
        self.assertTrue(any("Category C" in err for err in resp.validation.errors))

    def test_secret_leakage_detection(self) -> None:
        """Detects embedded API keys or private keys in proposed content."""
        code_with_secret = (
            "import os\n"
            "# Embedded secret\n"
            "TELEGRAM_BOT_TOKEN = '123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ123456789'\n"
            "def run(): pass\n"
        )
        proposal = PatchProposal(
            title="Leak Secret",
            description="Contains leaked telegram token",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content=code_with_secret,
                )
            ],
        )

        resp = self.engine.propose_patch(proposal)
        self.assertEqual(resp.status, PatchStatus.FAILED)
        self.assertFalse(resp.validation.secret_leakage_clean)
        self.assertTrue(any("Secret leakage" in err for err in resp.validation.errors))

    def test_path_traversal_rejection(self) -> None:
        """Path traversal characters ('..') are rejected by schema and path guard."""
        with self.assertRaises(ValueError):
            PatchFile(
                path="../../etc/passwd",
                proposed_content="malicious",
            )

    def test_concurrency_conflict_file_changed_after_proposal(self) -> None:
        """Applying a patch aborts if the target file was modified on disk after proposal formed."""
        proposal = PatchProposal(
            title="Concurrent Change",
            description="Tests concurrency guard",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content="def hello(): return 'new'\n",
                )
            ],
        )
        resp = self.engine.propose_patch(proposal)
        patch_id = resp.patch_id

        # External change on disk to simulate concurrent edit
        self.sample_file.write_text("def hello():\n    return 'externally_modified'\n", encoding="utf-8")

        # Approve with mocked passphrase
        with patch("app.access_control.verify_master_passphrase", return_value=True):
            self.engine.approve_patch(patch_id, master_passphrase="valid_master_passphrase_1234")

            with self.assertRaises(ConcurrencyConflictError):
                self.engine.apply_patch(patch_id, master_passphrase="valid_master_passphrase_1234")

    def test_approval_and_application_lifecycle(self) -> None:
        """Full successful lifecycle: propose -> approve -> apply -> verify files & backup."""
        proposal = PatchProposal(
            title="Safe Upgrade",
            description="Updates sample function",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content="def hello():\n    return 'production_v2'\n",
                )
            ],
        )
        resp = self.engine.propose_patch(proposal)
        patch_id = resp.patch_id
        self.assertEqual(resp.status, PatchStatus.AWAITING_APPROVAL)

        # Invalid passphrase fails approval
        with patch("app.access_control.verify_master_passphrase", return_value=False):
            with self.assertRaises(PermissionError):
                self.engine.approve_patch(patch_id, master_passphrase="wrong_passphrase")

        # Valid passphrase approves patch
        with patch("app.access_control.verify_master_passphrase", return_value=True):
            approved = self.engine.approve_patch(patch_id, master_passphrase="valid_master_passphrase_1234")
            self.assertEqual(approved.status, PatchStatus.APPROVED)

            # Apply patch atomically
            applied = self.engine.apply_patch(patch_id, master_passphrase="valid_master_passphrase_1234")
            self.assertEqual(applied.status, PatchStatus.APPLIED)

            # Verify target file updated
            self.assertIn("production_v2", self.sample_file.read_text(encoding="utf-8"))

            # Verify backup directory created
            self.assertIsNotNone(applied.backup_id)
            backup_manifest = self.backup_root / applied.backup_id / "manifest.json"
            self.assertTrue(backup_manifest.is_file())

    def test_rollback_restores_original_file(self) -> None:
        """Rollback restores the file to its exact pre-patch state from the backup."""
        original_content = self.sample_file.read_text(encoding="utf-8")

        proposal = PatchProposal(
            title="Rollback Test",
            description="Tests rollback restoration",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content="def hello(): return 'to_be_reverted'\n",
                )
            ],
        )
        resp = self.engine.propose_patch(proposal)
        patch_id = resp.patch_id

        with patch("app.access_control.verify_master_passphrase", return_value=True):
            self.engine.approve_patch(patch_id, master_passphrase="valid_master_passphrase_1234")
            self.engine.apply_patch(patch_id, master_passphrase="valid_master_passphrase_1234")

            self.assertIn("to_be_reverted", self.sample_file.read_text(encoding="utf-8"))

            # Execute rollback
            res = self.engine.rollback_patch(patch_id, master_passphrase="valid_master_passphrase_1234")
            self.assertTrue(res.success)
            self.assertEqual(self.sample_file.read_text(encoding="utf-8"), original_content)

            # Patch status updated
            status_resp = self.engine.get_patch(patch_id)
            self.assertEqual(status_resp.status, PatchStatus.ROLLED_BACK)

    def test_rollback_prevents_overwriting_subsequent_user_changes(self) -> None:
        """Rollback rejects when a file has been modified on disk after patch application."""
        proposal = PatchProposal(
            title="Conflict Rollback Test",
            description="Tests rollback concurrency prevention",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content="def hello(): return 'applied_v2'\n",
                )
            ],
        )
        resp = self.engine.propose_patch(proposal)
        patch_id = resp.patch_id

        with patch("app.access_control.verify_master_passphrase", return_value=True):
            self.engine.approve_patch(patch_id, master_passphrase="valid_master_passphrase_1234")
            self.engine.apply_patch(patch_id, master_passphrase="valid_master_passphrase_1234")

            # Simulate user editing the file after patch application
            self.sample_file.write_text("def hello(): return 'user_subsequent_edit'\n", encoding="utf-8")

            # Rollback without force must raise ConcurrencyConflictError
            from app.self_coding.patch_engine import ConcurrencyConflictError
            with self.assertRaises(ConcurrencyConflictError):
                self.engine.rollback_patch(patch_id, master_passphrase="valid_master_passphrase_1234", force=False)

            # Rollback with force=True succeeds
            res = self.engine.rollback_patch(patch_id, master_passphrase="valid_master_passphrase_1234", force=True)
            self.assertTrue(res.success)

    def test_invalid_state_transitions(self) -> None:
        """Invalid state transitions raise InvalidPatchStateError."""
        proposal = PatchProposal(
            title="State Transition Test",
            description="Tests invalid state transitions",
            files=[
                PatchFile(
                    path="app/sample.py",
                    proposed_content="def hello(): return 'test'\n",
                )
            ],
        )
        resp = self.engine.propose_patch(proposal)
        patch_id = resp.patch_id

        with patch("app.access_control.verify_master_passphrase", return_value=True):
            # Attempt to apply before approval -> must fail
            with self.assertRaises(InvalidPatchStateError):
                self.engine.apply_patch(patch_id, master_passphrase="valid_master_passphrase_1234")

            # Attempt to rollback before apply -> must fail
            with self.assertRaises(InvalidPatchStateError):
                self.engine.rollback_patch(patch_id, master_passphrase="valid_master_passphrase_1234")


if __name__ == "__main__":
    unittest.main()
