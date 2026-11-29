"""Unit and integration tests for Telegram Self-Coding and Maintenance commands."""

from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.self_coding.development_engine import DevelopmentJob
from app.telegram_bot import TelegramBotService


class TestTelegramDevCommands(unittest.IsolatedAsyncioTestCase):
    """Test suite for /code, /diff, /approve_patch, and /rollback Telegram handlers."""

    async def asyncSetUp(self) -> None:
        self.mock_agent = MagicMock()
        self.service = TelegramBotService(agent=self.mock_agent)
        self.service._allowed_user_ids = {12345}

        # Mock Update and Message
        self.mock_update = MagicMock()
        self.mock_message = MagicMock()
        self.mock_message.reply_text = AsyncMock()
        self.mock_update.effective_message = self.mock_message
        self.mock_update.effective_user.id = 12345
        self.mock_update.effective_chat.id = 12345
        self.mock_update.effective_chat.type = "private"

        self.mock_context = MagicMock()
        self.mock_context.args = []

        # Default: user 12345 is owner
        self.owner_patch = patch.object(
            self.service,
            "_resolve_user_identity",
            return_value={"is_owner": True, "role": "OWNER"},
        )
        self.owner_patch.start()

    async def asyncTearDown(self) -> None:
        self.owner_patch.stop()

    async def test_code_command_rejects_non_owner(self) -> None:
        """Non-owner users cannot invoke /code."""
        with patch.object(self.service, "_resolve_user_identity", return_value={"is_owner": False}):
            await self.service._handle_code_command(self.mock_update, self.mock_context)
            self.mock_message.reply_text.assert_called_once()
            args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Access denied", args[0])

    async def test_code_command_usage_on_empty_args(self) -> None:
        """Calling /code without arguments outputs usage information."""
        self.mock_context.args = []
        await self.service._handle_code_command(self.mock_update, self.mock_context)
        args, _ = self.mock_message.reply_text.call_args
        self.assertIn("Usage: /code", args[0])

    async def test_code_command_creates_and_runs_job(self) -> None:
        """Owner invoking /code runs the pipeline and outputs patch proposal summary."""
        self.mock_context.args = ["Create", "device", "endpoint"]

        mock_job = DevelopmentJob(
            job_id="job_test123",
            request_text="Create device endpoint",
            workspace_type="cloud",
            status="awaiting_approval",
            patch_id="patch_xyz",
            title="Add Device Endpoint",
            diffs=[{"path": "app/device.py", "lines_added": 10, "lines_removed": 2}],
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.create_job.return_value = mock_job
        mock_dev_engine.run_job_pipeline = AsyncMock(return_value=mock_job)

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_code_command(self.mock_update, self.mock_context)

            # Check that success summary was delivered
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Patch Proposal Ready!", last_call_args[0])
            self.assertIn("job_test123", last_call_args[0])
            self.assertIn("app/device.py (+10/-2)", last_call_args[0])

    async def test_diff_command_formats_diff_snippets(self) -> None:
        """Invoking /diff formats unified diffs with secret redaction."""
        self.mock_context.args = ["job_test123"]

        mock_job = DevelopmentJob(
            job_id="job_test123",
            request_text="Sample",
            workspace_type="cloud",
            status="awaiting_approval",
            diffs=[
                {
                    "path": "app/device.py",
                    "diff_unified": "--- a/app/device.py\n+++ b/app/device.py\n@@ -1 +1 @@\n-old\n+new",
                }
            ],
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.get_job.return_value = mock_job

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_diff_command(self.mock_update, self.mock_context)
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Diff Summary for Job job_test123", last_call_args[0])
            self.assertIn("+new", last_call_args[0])

    async def test_approve_patch_command_success(self) -> None:
        """Owner providing valid passphrase successfully applies patch."""
        self.mock_context.args = ["my_valid_master_passphrase"]

        mock_pending = DevelopmentJob(
            job_id="job_pending1",
            request_text="Sample",
            workspace_type="cloud",
            status="awaiting_approval",
            patch_id="patch_apply_01",
        )
        mock_applied = DevelopmentJob(
            job_id="job_pending1",
            request_text="Sample",
            workspace_type="cloud",
            status="applied",
            patch_id="patch_apply_01",
            tests_run={"success": True},
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.list_jobs.return_value = [mock_pending]
        mock_dev_engine.approve_and_apply_job = AsyncMock(return_value=mock_applied)

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_approve_patch_command(self.mock_update, self.mock_context)

            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Patch Successfully Applied!", last_call_args[0])
            self.assertIn("All automated tests PASSED", last_call_args[0])
            # Ensure passphrase is not echoed in response
            self.assertNotIn("my_valid_master_passphrase", last_call_args[0])

    async def test_approve_patch_command_auth_failure(self) -> None:
        """Owner providing incorrect passphrase receives clean error notice."""
        self.mock_context.args = ["wrong_passphrase"]

        mock_pending = DevelopmentJob(
            job_id="job_pending1",
            request_text="Sample",
            workspace_type="cloud",
            status="awaiting_approval",
            patch_id="patch_apply_01",
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.list_jobs.return_value = [mock_pending]
        mock_dev_engine.approve_and_apply_job = AsyncMock(side_effect=PermissionError("Auth failed"))

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_approve_patch_command(self.mock_update, self.mock_context)

            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Master Passphrase verification failed", last_call_args[0])
            self.assertNotIn("wrong_passphrase", last_call_args[0])

    async def test_rollback_command_success(self) -> None:
        """Owner rolling back a job restores files from safety checkpoint."""
        self.mock_context.args = ["job_applied1", "my_passphrase"]

        mock_job = DevelopmentJob(
            job_id="job_applied1",
            request_text="Sample",
            workspace_type="cloud",
            status="rolled_back",
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.rollback_job = AsyncMock(return_value=mock_job)

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_rollback_command(self.mock_update, self.mock_context)

            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("successfully rolled back", last_call_args[0])
            self.assertNotIn("my_passphrase", last_call_args[0])

    async def test_workspaces_command_lists_all_targets(self) -> None:
        """Owner calling /workspaces sees cloud and all registered laptop workspaces."""
        mock_bridge = MagicMock()
        mock_bridge.list_workspaces.return_value = [
            {"workspace_id": "laptop_sandbox", "is_online": True, "root_path": "C:\\temp\\friday_sandbox"},
            {"workspace_id": "laptop_primary", "is_online": False, "root_path": "C:\\repo"},
        ]

        with patch("app.self_coding.router.get_workspace_bridge_manager", return_value=mock_bridge):
            await self.service._handle_workspaces_command(self.mock_update, self.mock_context)
            last_call_args, _ = self.mock_message.reply_text.call_args
            text = last_call_args[0]
            self.assertIn("cloud (online)", text)
            self.assertIn("laptop_sandbox (online)", text)
            self.assertIn("laptop_primary (offline)", text)
            self.assertIn("[ACTIVE]", text)

    async def test_workspace_command_get_and_set(self) -> None:
        """Owner calling /workspace views or switches the active chat workspace."""
        mock_bridge = MagicMock()
        mock_bridge.is_agent_online.return_value = True

        with patch("app.self_coding.router.get_workspace_bridge_manager", return_value=mock_bridge):
            # View default
            self.mock_context.args = []
            await self.service._handle_workspace_command(self.mock_update, self.mock_context)
            args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Current active workspace: 'cloud'", args[0])

            # Set laptop_sandbox
            self.mock_context.args = ["laptop_sandbox"]
            await self.service._handle_workspace_command(self.mock_update, self.mock_context)
            args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Active workspace set to 'laptop_sandbox' (online)", args[0])

            # Set cloud
            self.mock_context.args = ["cloud"]
            await self.service._handle_workspace_command(self.mock_update, self.mock_context)
            args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Active workspace set to 'cloud'", args[0])

    async def test_code_command_targets_laptop_workspace_explicit(self) -> None:
        """Calling /code @laptop_sandbox targets that workspace directly."""
        self.mock_context.args = ["@laptop_sandbox", "Add", "docstring", "to", "hello.py"]

        mock_job = DevelopmentJob(
            job_id="job_laptop01",
            request_text="Add docstring to hello.py",
            workspace_type="laptop",
            workspace_id="laptop_sandbox",
            status="awaiting_approval",
            patch_id="patch_laptop01",
            title="Docstring addition",
            diffs=[{"path": "hello.py", "lines_added": 3, "lines_removed": 0}],
        )

        mock_bridge = MagicMock()
        mock_bridge.is_agent_online.return_value = True
        mock_dev_engine = MagicMock()
        mock_dev_engine.create_job.return_value = mock_job
        mock_dev_engine.run_job_pipeline = AsyncMock(return_value=mock_job)

        with patch("app.self_coding.router.get_workspace_bridge_manager", return_value=mock_bridge), \
             patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_code_command(self.mock_update, self.mock_context)

            mock_dev_engine.create_job.assert_called_once_with(
                request_text="Add docstring to hello.py",
                workspace_type="laptop",
                workspace_id="laptop_sandbox",
            )
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Patch Proposal Ready!", last_call_args[0])
            self.assertIn("Workspace: laptop_sandbox", last_call_args[0])

    async def test_code_command_rejects_offline_laptop_workspace(self) -> None:
        """Calling /code for an offline laptop workspace aborts with a clear message."""
        self.mock_context.args = ["@laptop_offline", "Fix", "bug"]

        mock_bridge = MagicMock()
        mock_bridge.is_agent_online.return_value = False

        with patch("app.self_coding.router.get_workspace_bridge_manager", return_value=mock_bridge):
            await self.service._handle_code_command(self.mock_update, self.mock_context)
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Target workspace 'laptop_offline' is offline", last_call_args[0])

    async def test_diff_command_by_patch_id_and_reconciliation(self) -> None:
        """Calling /diff with a patch_id finds the job and reconciles it."""
        self.mock_context.args = ["patch_f94ec28c"]

        mock_job = DevelopmentJob(
            job_id="job_0151f8c3302e",
            request_text="Sample",
            workspace_type="laptop",
            workspace_id="laptop_sandbox",
            status="awaiting_approval",
            patch_id="patch_f94ec28c",
            diffs=[{"path": "hello.py", "diff_unified": "@@ -1 +1,3 @@\n+docstring"}],
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.get_job.return_value = None  # Not found by job_id
        mock_dev_engine.list_jobs.return_value = [mock_job]  # Found by patch_id
        mock_dev_engine.get_reconciled_job = AsyncMock(return_value=mock_job)

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_diff_command(self.mock_update, self.mock_context)
            mock_dev_engine.get_reconciled_job.assert_called_once_with("job_0151f8c3302e")
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Diff Summary for Job job_0151f8c3302e", last_call_args[0])
            self.assertIn("+docstring", last_call_args[0])

    async def test_approve_patch_with_explicit_job_id(self) -> None:
        """Calling /approve_patch <job_id> <passphrase> approves that specific job."""
        self.mock_context.args = ["job_specific_01", "correct_passphrase"]

        mock_job = DevelopmentJob(
            job_id="job_specific_01",
            request_text="Sample",
            workspace_type="laptop",
            workspace_id="laptop_sandbox",
            status="awaiting_approval",
            patch_id="patch_specific_01",
        )
        mock_applied = DevelopmentJob(
            job_id="job_specific_01",
            request_text="Sample",
            workspace_type="laptop",
            workspace_id="laptop_sandbox",
            status="applied",
            patch_id="patch_specific_01",
            tests_run={"success": True},
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.get_job.return_value = mock_job
        mock_dev_engine.approve_and_apply_job = AsyncMock(return_value=mock_applied)

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_approve_patch_command(self.mock_update, self.mock_context)
            mock_dev_engine.approve_and_apply_job.assert_called_once_with(
                job_id="job_specific_01",
                master_passphrase="correct_passphrase",
                approver_id="telegram_owner_12345",
                run_tests=True,
            )
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("Patch Successfully Applied!", last_call_args[0])
            self.assertIn("Workspace: laptop_sandbox", last_call_args[0])

    async def test_rollback_by_patch_id(self) -> None:
        """Calling /rollback <patch_id> <passphrase> resolves patch_id and rolls back."""
        self.mock_context.args = ["patch_to_rollback", "my_passphrase"]

        mock_job = DevelopmentJob(
            job_id="job_resolved_01",
            request_text="Sample",
            workspace_type="laptop",
            workspace_id="laptop_sandbox",
            status="rolled_back",
            patch_id="patch_to_rollback",
        )

        mock_dev_engine = MagicMock()
        mock_dev_engine.get_job.return_value = None
        mock_dev_engine.list_jobs.return_value = [mock_job]
        mock_dev_engine.rollback_job = AsyncMock(return_value=mock_job)

        with patch("app.self_coding.router.get_development_engine", return_value=mock_dev_engine):
            await self.service._handle_rollback_command(self.mock_update, self.mock_context)
            mock_dev_engine.rollback_job.assert_called_once_with(
                job_id="job_resolved_01",
                master_passphrase="my_passphrase",
                reason="Owner rollback via Telegram",
            )
            last_call_args, _ = self.mock_message.reply_text.call_args
            self.assertIn("successfully rolled back", last_call_args[0])


if __name__ == "__main__":
    unittest.main()
