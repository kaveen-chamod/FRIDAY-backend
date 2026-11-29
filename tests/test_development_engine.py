"""Unit and integration tests for F.R.I.D.A.Y. Self-Coding Development Engine and AI Code Generator."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from app.self_coding.code_generator import AICodeGenerator, CodeGeneratorError
from app.self_coding.context_builder import ContextBuilder, WorkspaceContext
from app.self_coding.development_engine import DevelopmentEngine, DevelopmentJob
from app.self_coding.patch_engine import PatchEngine
from app.self_coding.schemas import FilePatch, PatchFile, PatchProposal, PatchStatus
from app.self_coding.workspace_manager import WorkspaceBridgeError, WorkspaceOfflineError


class TestContextBuilder(unittest.TestCase):
    """Tests for workspace file selection and context bounding."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name).resolve()

        # Build mock repo structure
        (self.root / "app").mkdir()
        (self.root / "app" / "device.py").write_text("class DeviceStatus:\n    status = 'active'\n", encoding="utf-8")
        (self.root / "app" / "scheduler.py").write_text("class Scheduler:\n    pass\n", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "test_device.py").write_text("def test_ok(): pass\n", encoding="utf-8")

        # Category C secret files
        (self.root / ".env").write_text("SECRET=xyz", encoding="utf-8")
        (self.root / "config").mkdir()
        (self.root / "config" / "master.key").write_text("private_key", encoding="utf-8")

        self.builder = ContextBuilder(self.root)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_extract_keywords(self) -> None:
        """Verifies extraction of meaningful keywords from user request."""
        keywords = self.builder.extract_keywords("Create a new device status API endpoint in app/device.py")
        self.assertIn("device", keywords)
        self.assertIn("status", keywords)
        self.assertIn("app/device.py", keywords)
        self.assertNotIn("the", keywords)
        self.assertNotIn("create", keywords)

    def test_category_c_strictly_excluded(self) -> None:
        """Verifies that .env and config/ directory files are never included in context."""
        context = self.builder.build_context("Fix everything in config and .env")
        for path in context.relevant_files.keys():
            self.assertFalse(self.builder.is_category_c(path))
            self.assertNotIn(".env", path)
            self.assertNotIn("config/", path)

    def test_relevant_file_selection(self) -> None:
        """Verifies that files matching keywords are selected and read."""
        context = self.builder.build_context("Improve device status handling")
        self.assertIn("app/device.py", context.relevant_files)
        self.assertIn("class DeviceStatus", context.relevant_files["app/device.py"])


class TestAICodeGenerator(unittest.TestCase):
    """Tests for LLM response parsing, validation, and safety constraints."""

    def setUp(self) -> None:
        self.generator = AICodeGenerator()

    def test_extract_json_markdown_blocks(self) -> None:
        """Verifies JSON extraction from markdown code fences."""
        raw = """Here is the proposal:
```json
{
  "title": "Add Device API",
  "description": "Adds GET /device endpoint",
  "files": [
    {
      "path": "app/device_api.py",
      "proposed_content": "def get_device():\\n    return {'status': 'ok'}\\n",
      "explanation": "New endpoint"
    }
  ]
}
```
Done!"""
        data = self.generator.extract_json(raw)
        self.assertEqual(data["title"], "Add Device API")
        self.assertEqual(len(data["files"]), 1)

    def test_validate_proposal_success(self) -> None:
        """Valid proposal creates PatchProposal with verified Python syntax."""
        data = {
            "title": "Add Status Helper",
            "description": "Adds status function",
            "files": [
                {
                    "path": "app/status_helper.py",
                    "proposed_content": "def get_status() -> str:\n    return 'OK'\n",
                    "explanation": "Helper function",
                }
            ],
        }
        proposal = self.generator.validate_proposal(data)
        self.assertEqual(proposal.title, "Add Status Helper")
        self.assertEqual(len(proposal.files), 1)
        self.assertEqual(proposal.files[0].path, "app/status_helper.py")

    def test_validate_proposal_rejects_category_a(self) -> None:
        """Proposal attempting to modify Category A security files is rejected."""
        data = {
            "title": "Bypass Security",
            "description": "Modify security core",
            "files": [
                {
                    "path": "core/security.py",
                    "proposed_content": "# hacked",
                }
            ],
        }
        with self.assertRaises(CodeGeneratorError) as ctx:
            self.generator.validate_proposal(data)
        self.assertIn("Category A", str(ctx.exception))

    def test_validate_proposal_rejects_syntax_errors(self) -> None:
        """Proposal with invalid Python syntax is rejected."""
        data = {
            "title": "Broken Code",
            "description": "Syntax error",
            "files": [
                {
                    "path": "app/broken.py",
                    "proposed_content": "def broken_func(:\n    pass\n",
                }
            ],
        }
        with self.assertRaises(CodeGeneratorError) as ctx:
            self.generator.validate_proposal(data)
        self.assertIn("SyntaxError", str(ctx.exception))

    def test_validate_proposal_rejects_path_traversal(self) -> None:
        """Proposal attempting parent traversal is rejected."""
        data = {
            "title": "Escape Root",
            "description": "Write outside",
            "files": [
                {
                    "path": "../outside.py",
                    "proposed_content": "x = 1\n",
                }
            ],
        }
        with self.assertRaises(CodeGeneratorError) as ctx:
            self.generator.validate_proposal(data)
        self.assertIn("Unsafe file path", str(ctx.exception))

    def test_client_init_with_friday_gemini_api_key_only(self) -> None:
        """Verifies GenAI client initializes using FRIDAY_GEMINI_API_KEY when GEMINI_API_KEY is unset."""
        with patch.dict(os.environ, {"FRIDAY_GEMINI_API_KEY": "test_friday_key_123"}, clear=True):
            with patch("google.genai.Client") as mock_client:
                gen = AICodeGenerator()
                gen._get_genai_client()
                mock_client.assert_called_once()
                _, kwargs = mock_client.call_args
                self.assertEqual(kwargs["api_key"], "test_friday_key_123")

    def test_client_init_with_gemini_api_key_fallback(self) -> None:
        """Verifies GenAI client falls back to GEMINI_API_KEY when FRIDAY_GEMINI_API_KEY is not set."""
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test_fallback_key_456"}, clear=True):
            with patch("google.genai.Client") as mock_client:
                gen = AICodeGenerator()
                gen._get_genai_client()
                mock_client.assert_called_once()
                _, kwargs = mock_client.call_args
                self.assertEqual(kwargs["api_key"], "test_fallback_key_456")

    def test_client_init_fails_when_no_keys_configured(self) -> None:
        """Verifies clear, non-leaking CodeGeneratorError is raised when no API keys are configured."""
        with patch.dict(os.environ, {}, clear=True):
            gen = AICodeGenerator()
            with self.assertRaises(CodeGeneratorError) as ctx:
                gen._get_genai_client()
            self.assertIn("Gemini API key is not configured", str(ctx.exception))

    def test_model_selection_respects_friday_gemini_model(self) -> None:
        """Verifies FRIDAY_GEMINI_MODEL is prioritized for default model selection."""
        with patch.dict(os.environ, {"FRIDAY_GEMINI_MODEL": "custom-friday-gemini-2"}, clear=True):
            gen = AICodeGenerator()
            self.assertEqual(gen.model_name, "custom-friday-gemini-2")


class TestDevelopmentEngine(unittest.IsolatedAsyncioTestCase):
    """Tests for DevelopmentEngine lifecycle across Cloud and Laptop workspaces."""

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temp_dir.name).resolve()
        self.app_dir = self.workspace_root / "app"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        (self.app_dir / "target.py").write_text("def run():\n    return 'v1'\n", encoding="utf-8")

        self.mock_git = MagicMock()
        self.mock_git.is_git_available.return_value = True
        self.mock_git.is_git_repo.return_value = True
        self.mock_git.create_checkpoint_tag.return_value = "checkpoint-tag-test"

        self.patch_engine = PatchEngine(
            workspace_root=self.workspace_root,
            staging_root=self.workspace_root / "staging",
            backup_root=self.workspace_root / "backups",
            git_mgr=self.mock_git,
        )

        def mock_llm_caller(prompt: str, system_inst: str) -> str:
            return json.dumps({
                "title": "Update Target",
                "description": "Updates return value to v2",
                "files": [
                    {
                        "path": "app/target.py",
                        "proposed_content": "def run():\n    return 'v2'\n",
                        "explanation": "Bump version",
                    }
                ],
            })

        self.code_gen = AICodeGenerator(custom_caller=mock_llm_caller)
        self.bridge_mgr = MagicMock()
        self.engine = DevelopmentEngine(
            workspace_root=self.workspace_root,
            patch_engine=self.patch_engine,
            bridge_manager=self.bridge_mgr,
            code_generator=self.code_gen,
        )
        self.master_passphrase = "master_passphrase_dev_engine_12345"
        self.passphrase_patch = patch(
            "app.access_control.verify_master_passphrase",
            side_effect=lambda p: p == self.master_passphrase,
        )
        self.passphrase_patch.start()

    async def asyncTearDown(self) -> None:
        self.passphrase_patch.stop()
        self.temp_dir.cleanup()

    async def test_cloud_development_job_full_workflow(self) -> None:
        """End-to-end workflow on Cloud workspace: create -> generate -> apply -> rollback."""
        # 1. Create job
        job = self.engine.create_job(
            request_text="Update return value in app/target.py to v2",
            workspace_type="cloud",
        )
        self.assertEqual(job.status, "pending")

        # 2. Run pipeline
        job = await self.engine.run_job_pipeline(job.job_id)
        self.assertEqual(job.status, "awaiting_approval")
        self.assertIsNotNone(job.patch_id)
        self.assertIsNotNone(job.content_hash)
        self.assertTrue(len(job.diffs) > 0)

        # 3. Apply with Master Passphrase
        applied_job = await self.engine.approve_and_apply_job(
            job.job_id,
            master_passphrase=self.master_passphrase,
            run_tests=False,
        )
        self.assertEqual(applied_job.status, "applied")
        self.assertIn("v2", (self.app_dir / "target.py").read_text(encoding="utf-8"))

        # 4. Rollback with Master Passphrase
        rolled_back_job = await self.engine.rollback_job(
            job.job_id,
            master_passphrase=self.master_passphrase,
        )
        self.assertEqual(rolled_back_job.status, "rolled_back")
        self.assertIn("v1", (self.app_dir / "target.py").read_text(encoding="utf-8"))

    async def test_apply_job_rejects_invalid_passphrase(self) -> None:
        """Applying a job with an incorrect Master Passphrase raises PermissionError."""
        job = self.engine.create_job("Update target", workspace_type="cloud")
        await self.engine.run_job_pipeline(job.job_id)

        with self.assertRaises(PermissionError):
            await self.engine.approve_and_apply_job(
                job.job_id,
                master_passphrase="wrong_passphrase",
                run_tests=False,
            )

    async def test_laptop_development_job_dispatches_to_bridge(self) -> None:
        """Verifies that laptop workspace jobs dispatch commands over the WorkspaceBridgeManager."""
        self.bridge_mgr.is_agent_online.return_value = True
        self.bridge_mgr.send_command = AsyncMock()

        # Mock responses from laptop agent
        self.bridge_mgr.send_command.side_effect = [
            # list_files response
            {"files": [{"path": "app/target.py"}]},
            # read_file response
            {"content": "def run(): return 'v1'\n"},
            # patch_propose response
            {
                "patch_id": "remote_patch_123",
                "content_hash": "hash123",
                "status": "awaiting_approval",
                "validation": {"is_valid": True, "file_diffs": [{"path": "app/target.py"}]},
            },
        ]

        job = self.engine.create_job(
            request_text="Update target on laptop",
            workspace_type="laptop",
            workspace_id="laptop_01",
        )
        res = await self.engine.run_job_pipeline(job.job_id)
        self.assertEqual(res.status, "awaiting_approval")
        self.assertEqual(res.patch_id, "remote_patch_123")

    def test_create_job_requires_workspace_id_for_laptop(self) -> None:
        """Creating a laptop workspace job without workspace_id raises ValueError."""
        with self.assertRaises(ValueError) as ctx:
            self.engine.create_job("Update target", workspace_type="laptop")
        self.assertIn("workspace_id is required", str(ctx.exception))

    def test_create_job_rejects_offline_laptop_workspace(self) -> None:
        """Creating a job for an offline laptop workspace raises WorkspaceOfflineError."""
        self.bridge_mgr.is_agent_online.return_value = False
        with self.assertRaises(WorkspaceOfflineError) as ctx:
            self.engine.create_job("Update target", workspace_type="laptop", workspace_id="laptop_sandbox")
        self.assertIn("Target laptop workspace 'laptop_sandbox' is offline", str(ctx.exception))

    def test_create_job_accepts_online_laptop_sandbox(self) -> None:
        """Creating a job for online laptop_sandbox succeeds and assigns workspace_id."""
        self.bridge_mgr.is_agent_online.side_effect = lambda ws: ws == "laptop_sandbox"
        job = self.engine.create_job("Update target", workspace_type="laptop", workspace_id="laptop_sandbox")
        self.assertEqual(job.workspace_id, "laptop_sandbox")
        self.assertEqual(job.workspace_type, "laptop")

    async def test_failed_job_records_error_detail(self) -> None:
        """Failed pipeline runs preserve and record detailed error message on the job."""
        with patch.object(
            self.engine.code_generator,
            "generate_patch",
            side_effect=RuntimeError("AI generation failed catastrophically"),
        ):
            job = self.engine.create_job("Fail this", workspace_type="cloud")
            res = await self.engine.run_job_pipeline(job.job_id)
            self.assertEqual(res.status, "failed")
            self.assertIn("AI generation failed catastrophically", res.error)

    async def test_laptop_development_job_approve_and_apply_lifecycle(self) -> None:
        """Verifies that laptop jobs dispatch patch_approve then patch_apply over the bridge."""
        self.bridge_mgr.is_agent_online.return_value = True
        dispatched_commands = []

        async def fake_send(ws_id, action, params=None, timeout=None):
            dispatched_commands.append((ws_id, action, params))
            if action == "patch_approve":
                return {"patch_id": params.get("patch_id"), "status": "APPROVED", "approved_by": params.get("approver_id")}
            elif action == "patch_apply":
                return {"patch_id": params.get("patch_id"), "status": "APPLIED"}
            elif action == "run_tests":
                return {"exit_code": 0, "stdout": "All tests passed", "stderr": "", "duration_seconds": 0.5}
            return {}

        self.bridge_mgr.send_command.side_effect = fake_send

        # Create job
        job = self.engine.create_job("Fix target", workspace_type="laptop", workspace_id="laptop_01")
        job.patch_id = "patch_remote_999"
        job.content_hash = "hash_content_999"
        job.status = "awaiting_approval"

        with patch("app.access_control.verify_master_passphrase", return_value=True):
            applied_job = await self.engine.approve_and_apply_job(
                job.job_id,
                master_passphrase=self.master_passphrase,
                approver_id="master_api",
                run_tests=True,
            )

        self.assertEqual(applied_job.status, "tested")
        self.assertEqual(len(dispatched_commands), 3)

        # 1. patch_approve command verification
        self.assertEqual(dispatched_commands[0][1], "patch_approve")
        self.assertEqual(dispatched_commands[0][2]["patch_id"], "patch_remote_999")
        self.assertEqual(dispatched_commands[0][2]["approver_id"], "master_api")
        self.assertEqual(dispatched_commands[0][2]["expected_content_hash"], "hash_content_999")
        self.assertEqual(dispatched_commands[0][2]["master_passphrase"], self.master_passphrase)

        # 2. patch_apply command verification
        self.assertEqual(dispatched_commands[1][1], "patch_apply")
        self.assertEqual(dispatched_commands[1][2]["patch_id"], "patch_remote_999")
        self.assertEqual(dispatched_commands[1][2]["master_passphrase"], self.master_passphrase)

        # 3. run_tests command verification
        self.assertEqual(dispatched_commands[2][1], "run_tests")

    async def test_laptop_development_job_apply_failure_preserves_awaiting_approval(self) -> None:
        """Verifies that an apply failure on a laptop agent keeps job in awaiting_approval and records error."""
        self.bridge_mgr.is_agent_online.return_value = True

        async def fake_send(ws_id, action, params=None, timeout=None):
            if action == "patch_approve":
                return {"patch_id": params.get("patch_id"), "status": "APPROVED"}
            elif action == "patch_apply":
                raise WorkspaceBridgeError("Remote disk write permission denied")
            return {}

        self.bridge_mgr.send_command.side_effect = fake_send

        job = self.engine.create_job("Fix target", workspace_type="laptop", workspace_id="laptop_01")
        job.patch_id = "patch_remote_fail"
        job.content_hash = "hash_content_fail"
        job.status = "awaiting_approval"

        with patch("app.access_control.verify_master_passphrase", return_value=True):
            with self.assertRaises(WorkspaceBridgeError):
                await self.engine.approve_and_apply_job(
                    job.job_id,
                    master_passphrase=self.master_passphrase,
                    approver_id="master_api",
                    run_tests=False,
                )

        # Confirm job status was NOT marked as applied
        persisted_job = self.engine.get_job(job.job_id)
        self.assertIsNotNone(persisted_job)
        self.assertEqual(persisted_job.status, "awaiting_approval")
        self.assertIn("Remote disk write permission denied", persisted_job.error)

    def test_job_persistence_and_backend_restart_recovery(self) -> None:
        """Verifies that development jobs are persisted to staging/self_coding/jobs and recovered on restart."""
        job = self.engine.create_job("Persist me across restarts", workspace_type="cloud")
        job.patch_id = "patch_persisted_123"
        job.title = "Persisted Job Title"
        self.engine._update_job(job, status="awaiting_approval")

        # Confirm JSON file was created on disk
        expected_file = self.engine.jobs_dir / f"{job.job_id}.json"
        self.assertTrue(expected_file.is_file())

        # Simulate backend restart with a new engine instance using same workspace root
        restarted_engine = DevelopmentEngine(
            workspace_root=self.workspace_root,
            patch_engine=self.patch_engine,
            bridge_manager=self.bridge_mgr,
            code_generator=self.code_gen,
        )

        recovered_job = restarted_engine.get_job(job.job_id)
        self.assertIsNotNone(recovered_job)
        self.assertEqual(recovered_job.job_id, job.job_id)
        self.assertEqual(recovered_job.status, "awaiting_approval")
        self.assertEqual(recovered_job.patch_id, "patch_persisted_123")
        self.assertEqual(recovered_job.title, "Persisted Job Title")

    def test_reconcile_cloud_job_against_patch_engine(self) -> None:
        """Verifies that reconcile_cloud_job synchronizes job status and diffs with PatchEngine."""
        # Propose patch directly on patch engine
        proposal = PatchProposal(
            title="Update Calc",
            description="Adds multiply function",
            files=[PatchFile(path="app/calc.py", proposed_content="def mul(a, b): return a * b\n")],
        )
        staged = self.patch_engine.propose_patch(proposal)

        # Create job
        job = self.engine.create_job("Add multiply", workspace_type="cloud")
        job.patch_id = staged.patch_id
        job.status = "pending"

        # Reconcile
        reconciled = self.engine.reconcile_cloud_job(job)
        self.assertEqual(reconciled.status, "awaiting_approval")
        self.assertEqual(reconciled.content_hash, staged.content_hash)
        self.assertTrue(len(reconciled.diffs) > 0)

    async def test_reconcile_laptop_job_online_and_authoritative(self) -> None:
        """Verifies that reconcile_laptop_job updates job status to match authoritative agent patch metadata."""
        self.bridge_mgr.is_agent_online.return_value = True
        self.bridge_mgr.send_command = AsyncMock(return_value={
            "patch_id": "patch_laptop_authoritative",
            "status": "APPLIED",
            "content_hash": "authoritative_hash_999",
            "validation": {
                "file_diffs": [{"path": "hello.py", "lines_added": 1, "lines_removed": 0}],
            },
        })

        job = self.engine.create_job("Laptop task", workspace_type="laptop", workspace_id="laptop_01")
        job.patch_id = "patch_laptop_authoritative"
        job.status = "awaiting_approval"

        reconciled = await self.engine.reconcile_laptop_job(job)
        self.assertEqual(reconciled.status, "applied")
        self.assertEqual(reconciled.content_hash, "authoritative_hash_999")
        self.assertEqual(len(reconciled.diffs), 1)

    async def test_reconcile_laptop_job_when_offline_graceful(self) -> None:
        """Verifies that when a laptop workspace is offline, reconcile_laptop_job preserves existing state without error."""
        self.bridge_mgr.is_agent_online.return_value = True
        job = self.engine.create_job("Laptop task offline", workspace_type="laptop", workspace_id="laptop_offline")
        job.patch_id = "patch_offline_123"
        job.status = "awaiting_approval"

        # Agent drops offline
        self.bridge_mgr.is_agent_online.return_value = False

        reconciled = await self.engine.reconcile_laptop_job(job)
        self.assertEqual(reconciled.status, "awaiting_approval")
        self.assertEqual(reconciled.workspace_type, "laptop")
        self.assertEqual(reconciled.workspace_id, "laptop_offline")


if __name__ == "__main__":
    unittest.main()
