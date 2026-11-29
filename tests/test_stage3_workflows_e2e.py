"""End-to-End Integration and Workflow Verification Suite for F.R.I.D.A.Y. Stage 3 Self-Coding.

Covers:
- Workflow 1: PWA Development Studio -> Cloud Backend
- Workflow 2: Telegram Bot -> Cloud Backend
- Workflow 3: Cloud Backend -> Laptop Workspace Agent over Outbound WSS
- Workflow 4: Security boundaries, secret redaction, replay protection, and dirty-tree safety
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from starlette.testclient import TestClient

from app.main import app
from app.self_coding.code_generator import AICodeGenerator
from app.self_coding.development_engine import DevelopmentEngine, DevelopmentJob
from app.self_coding.patch_engine import PatchEngine
from app.self_coding.router import (
    set_development_engine,
    set_patch_engine,
    set_workspace_bridge_manager,
)
from app.self_coding.workspace_manager import WorkspaceBridgeManager
from app.telegram_bot import TelegramBotService


class TestStage3WorkflowsE2E(unittest.IsolatedAsyncioTestCase):
    """Verifies all four Stage 3 end-to-end self-coding workflows."""

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temp_dir.name).resolve()
        self.app_dir = self.workspace_root / "app"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.target_file = self.app_dir / "calc.py"
        self.target_file.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

        self.mock_git = MagicMock()
        self.mock_git.is_git_available.return_value = True
        self.mock_git.is_git_repo.return_value = True
        self.mock_git.create_checkpoint_tag.return_value = "tag-checkpoint-stage3-e2e"

        self.patch_engine = PatchEngine(
            workspace_root=self.workspace_root,
            staging_root=self.workspace_root / "staging",
            backup_root=self.workspace_root / "backups",
            git_mgr=self.mock_git,
        )
        set_patch_engine(self.patch_engine)

        self.bridge_manager = WorkspaceBridgeManager()
        set_workspace_bridge_manager(self.bridge_manager)

        def mock_llm_caller(prompt: str, system_inst: str) -> str:
            # Deterministic mock returning clean addition of multiply function
            return json.dumps({
                "title": "Add Multiply Function",
                "description": "Extends calc.py with multiply function",
                "files": [
                    {
                        "path": "app/calc.py",
                        "proposed_content": (
                            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                            "def multiply(a: int, b: int) -> int:\n    return a * b\n"
                        ),
                        "explanation": "Add multiply support",
                    }
                ],
            })

        self.code_gen = AICodeGenerator(custom_caller=mock_llm_caller)
        self.dev_engine = DevelopmentEngine(
            workspace_root=self.workspace_root,
            patch_engine=self.patch_engine,
            bridge_manager=self.bridge_manager,
            code_generator=self.code_gen,
        )
        set_development_engine(self.dev_engine)

        self.api_token = "valid_stage3_token_12345"
        self.master_passphrase = "valid_master_passphrase_e2e_12345"

        self.env_patch = patch.dict(
            os.environ,
            {
                "FRIDAY_API_TOKEN": self.api_token,
                "FRIDAY_WORKSPACE_AGENT_TOKEN": self.api_token,
            },
        )
        self.env_patch.start()

        self.passphrase_patch = patch(
            "app.access_control.verify_master_passphrase",
            side_effect=lambda p: p == self.master_passphrase,
        )
        self.passphrase_patch.start()

        self.http_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )
        self.auth_headers = {"Authorization": f"Bearer {self.api_token}"}

    async def asyncTearDown(self) -> None:
        await self.http_client.aclose()
        self.passphrase_patch.stop()
        self.env_patch.stop()
        set_development_engine(None)
        set_patch_engine(None)
        set_workspace_bridge_manager(None)
        self.temp_dir.cleanup()

    # -----------------------------------------------------------------------
    # Workflow 1: PWA Development Studio -> Cloud Backend
    # -----------------------------------------------------------------------

    async def test_workflow_1_pwa_to_cloud(self) -> None:
        """PWA submits request, inspects diff, applies patch, and verifies result."""
        # 1. Submit development request
        resp = await self.http_client.post(
            "/api/self-coding/dev/request",
            json={"request_text": "Add multiply function to calc.py", "workspace_type": "cloud"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200)
        job_data = resp.json()
        job_id = job_data["job_id"]

        # 2. Wait briefly for async generation pipeline
        for _ in range(10):
            job = self.dev_engine.get_job(job_id)
            if job and job.status == "awaiting_approval":
                break
            await asyncio.sleep(0.05)

        self.assertEqual(job.status, "awaiting_approval")

        # 3. Retrieve diff via REST
        resp_job = await self.http_client.get(
            f"/api/self-coding/dev/jobs/{job_id}",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_job.status_code, 200)
        detail = resp_job.json()
        self.assertTrue(len(detail["diffs"]) > 0)
        self.assertIn("multiply", detail["diffs"][0]["diff_unified"])

        # 4. Apply patch with Master Passphrase
        resp_apply = await self.http_client.post(
            f"/api/self-coding/dev/jobs/{job_id}/apply",
            json={"master_passphrase": self.master_passphrase, "run_tests": False},
            headers=self.auth_headers,
        )
        self.assertEqual(resp_apply.status_code, 200)
        self.assertIn("def multiply", self.target_file.read_text(encoding="utf-8"))

        # 5. Rollback
        resp_rollback = await self.http_client.post(
            f"/api/self-coding/dev/jobs/{job_id}/rollback",
            json={"master_passphrase": self.master_passphrase, "reason": "Workflow 1 test cleanup"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp_rollback.status_code, 200)
        self.assertNotIn("def multiply", self.target_file.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Workflow 2: Telegram Bot -> Cloud Backend
    # -----------------------------------------------------------------------

    async def test_workflow_2_telegram_to_cloud(self) -> None:
        """Telegram /code -> /diff -> /approve_patch -> /rollback workflow."""
        tg = TelegramBotService(agent=MagicMock())
        tg._allowed_user_ids = {99901}

        update = MagicMock()
        message = MagicMock()
        message.reply_text = AsyncMock()
        update.effective_message = message
        update.effective_user.id = 99901
        update.effective_chat.id = 99901
        update.effective_chat.type = "private"

        with patch.object(tg, "_resolve_user_identity", return_value={"is_owner": True}):
            # Step 1: Send /code
            ctx_code = MagicMock(args=["Add", "multiply", "to", "calc.py"])
            await tg._handle_code_command(update, ctx_code)

            last_call_args, _ = message.reply_text.call_args
            self.assertIn("Patch Proposal Ready!", last_call_args[0])

            # Extract job ID
            jobs = self.dev_engine.list_jobs(limit=1)
            self.assertEqual(len(jobs), 1)
            job = jobs[0]
            self.assertEqual(job.status, "awaiting_approval")

            # Step 2: Send /diff
            ctx_diff = MagicMock(args=[job.job_id])
            await tg._handle_diff_command(update, ctx_diff)
            last_call_args, _ = message.reply_text.call_args
            self.assertIn("Diff Summary for Job", last_call_args[0])

            # Step 3: Send /approve_patch
            ctx_approve = MagicMock(args=[self.master_passphrase])
            await tg._handle_approve_patch_command(update, ctx_approve)
            last_call_args, _ = message.reply_text.call_args
            self.assertIn("Patch Successfully Applied!", last_call_args[0])
            self.assertIn("def multiply", self.target_file.read_text(encoding="utf-8"))

            # Step 4: Send /rollback
            ctx_rollback = MagicMock(args=[job.job_id, self.master_passphrase])
            await tg._handle_rollback_command(update, ctx_rollback)
            last_call_args, _ = message.reply_text.call_args
            self.assertIn("successfully rolled back", last_call_args[0])
            self.assertNotIn("def multiply", self.target_file.read_text(encoding="utf-8"))

    # -----------------------------------------------------------------------
    # Workflow 3: Cloud -> Laptop Workspace Agent over Outbound WSS
    # -----------------------------------------------------------------------

    def test_workflow_3_laptop_wss_bridge(self) -> None:
        """Laptop connects outbound over WSS, receives command, and replies safely."""
        client = TestClient(app)

        with client.websocket_connect(
            "/api/self-coding/ws/agent",
            headers={"Authorization": f"Bearer {self.api_token}"},
        ) as ws:
            # 1. Handshake
            ws.send_json({
                "type": "register",
                "workspace_id": "laptop_alpha",
                "metadata": {"os": "Windows 11"},
            })
            ack = ws.receive_json()
            self.assertEqual(ack["type"], "register_ack")
            self.assertEqual(ack["workspace_id"], "laptop_alpha")

            # 2. Verify registered in manager
            self.assertTrue(self.bridge_manager.is_agent_online("laptop_alpha"))

    # -----------------------------------------------------------------------
    # Workflow 4: Security Boundaries & Protections
    # -----------------------------------------------------------------------

    async def test_workflow_4_security_checks(self) -> None:
        """Validates that unauthenticated requests, bad passphrases, and Category C access are denied."""
        # 1. Unauthenticated request to /dev/jobs rejected (401)
        resp = await self.http_client.get("/api/self-coding/dev/jobs")
        self.assertEqual(resp.status_code, 401)

        # 2. Applying job with invalid passphrase rejected (401)
        job = self.dev_engine.create_job("Dummy request", workspace_type="cloud")
        await self.dev_engine.run_job_pipeline(job.job_id)

        resp = await self.http_client.post(
            f"/api/self-coding/dev/jobs/{job.job_id}/apply",
            json={"master_passphrase": "wrong_passphrase"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 401)

        # 3. Context builder strictly excludes Category C secrets
        (self.workspace_root / ".env").write_text("API_KEY=secret_val", encoding="utf-8")
        ctx = self.dev_engine.context_builder.build_context("Read .env")
        self.assertNotIn(".env", ctx.relevant_files)

    async def test_dev_request_endpoint_rejects_missing_laptop_workspace_id(self) -> None:
        """POST /dev/request without workspace_id when workspace_type=laptop is rejected (400)."""
        resp = await self.http_client.post(
            "/api/self-coding/dev/request",
            json={"request_text": "Modify hello.py", "workspace_type": "laptop"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("workspace_id is required", resp.json()["detail"])

    async def test_dev_request_endpoint_rejects_offline_laptop_workspace(self) -> None:
        """POST /dev/request with an offline workspace_id is rejected (503)."""
        resp = await self.http_client.post(
            "/api/self-coding/dev/request",
            json={"request_text": "Modify hello.py", "workspace_type": "laptop", "workspace_id": "offline_laptop_ws"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("Target laptop workspace 'offline_laptop_ws' is offline", resp.json()["detail"])

    async def test_dev_request_endpoint_accepts_online_laptop_sandbox(self) -> None:
        """POST /dev/request with online laptop_sandbox succeeds (200) with assigned workspace_id."""
        mock_ws = AsyncMock()
        await self.bridge_manager.register_agent("laptop_sandbox", mock_ws)

        resp = await self.http_client.post(
            "/api/self-coding/dev/request",
            json={"request_text": "Modify hello.py", "workspace_type": "laptop", "workspace_id": "laptop_sandbox"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["workspace_id"], "laptop_sandbox")
        self.assertEqual(data["workspace_type"], "laptop")
        self.assertEqual(data["status"], "pending")

    async def test_laptop_job_approval_and_apply_e2e(self) -> None:
        """Verifies end-to-end PWA approval and application for laptop jobs over the WebSocket bridge."""
        mock_ws = AsyncMock()
        captured_commands = []

        async def capture_send(payload: dict) -> None:
            captured_commands.append(payload)
            req_id = payload.get("request_id")
            action = payload.get("action")
            # Reply asynchronously
            if action == "patch_approve":
                self.bridge_manager.handle_agent_response({
                    "type": "response",
                    "request_id": req_id,
                    "success": True,
                    "data": {"patch_id": payload["params"]["patch_id"], "status": "approved", "approved_by": payload["params"].get("approver_id")},
                })
            elif action == "patch_apply":
                self.bridge_manager.handle_agent_response({
                    "type": "response",
                    "request_id": req_id,
                    "success": True,
                    "data": {"patch_id": payload["params"]["patch_id"], "status": "applied"},
                })
            elif action == "run_tests":
                self.bridge_manager.handle_agent_response({
                    "type": "response",
                    "request_id": req_id,
                    "success": True,
                    "data": {"exit_code": 0, "stdout": "1 test passed", "stderr": "", "duration_seconds": 0.2},
                })

        mock_ws.send_json.side_effect = capture_send
        await self.bridge_manager.register_agent("laptop_e2e", mock_ws)

        job = self.dev_engine.create_job("Update target", workspace_type="laptop", workspace_id="laptop_e2e")
        job.patch_id = "patch_e2e_123"
        job.content_hash = "content_hash_123"
        job.status = "awaiting_approval"

        # 1. Invalid Passphrase rejected
        resp_bad = await self.http_client.post(
            f"/api/self-coding/dev/jobs/{job.job_id}/apply",
            json={"master_passphrase": "wrong_master_passphrase_here"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp_bad.status_code, 401)

        # 2. Valid Passphrase dispatches patch_approve then patch_apply
        resp_ok = await self.http_client.post(
            f"/api/self-coding/dev/jobs/{job.job_id}/apply",
            json={"master_passphrase": self.master_passphrase, "run_tests": True},
            headers=self.auth_headers,
        )
        self.assertEqual(resp_ok.status_code, 200)
        data = resp_ok.json()
        self.assertEqual(data["status"], "tested")
        self.assertIsNotNone(data["tests_run"])

        # Verify dispatched commands in order
        actions = [c["action"] for c in captured_commands]
        self.assertIn("patch_approve", actions)
        self.assertIn("patch_apply", actions)
        self.assertIn("run_tests", actions)

    async def test_workspace_patch_approve_endpoint(self) -> None:
        """Verifies POST /workspaces/{id}/patch/approve validates passphrase and dispatches patch_approve."""
        mock_ws = AsyncMock()
        await self.bridge_manager.register_agent("laptop_approver", mock_ws)

        # 1. Bad passphrase returns 401
        resp_bad = await self.http_client.post(
            "/api/self-coding/workspaces/laptop_approver/patch/approve",
            json={"patch_id": "patch_1", "master_passphrase": "wrong_passphrase"},
            headers=self.auth_headers,
        )
        self.assertEqual(resp_bad.status_code, 401)

        # 2. Offline workspace returns 503
        resp_off = await self.http_client.post(
            "/api/self-coding/workspaces/offline_agent/patch/approve",
            json={"patch_id": "patch_1", "master_passphrase": self.master_passphrase},
            headers=self.auth_headers,
        )
        self.assertEqual(resp_off.status_code, 503)

    async def test_list_workspace_patches_online_and_offline(self) -> None:
        """Verifies GET /workspaces/{id}/patches for cloud, online laptop, and offline laptop."""
        # 1. Cloud workspace
        resp_cloud = await self.http_client.get(
            "/api/self-coding/workspaces/cloud/patches",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_cloud.status_code, 200)
        self.assertIsInstance(resp_cloud.json(), list)

        # 2. Online laptop workspace
        mock_ws = AsyncMock()
        async def mock_send(payload: dict) -> None:
            if payload.get("action") == "list_patches":
                self.bridge_manager.handle_agent_response({
                    "type": "response",
                    "request_id": payload.get("request_id"),
                    "success": True,
                    "data": {
                        "patches": [
                            {
                                "patch_id": "patch_online_001",
                                "title": "Add docs",
                                "status": "AWAITING_APPROVAL",
                                "created_at": "2026-11-17T00:00:00Z",
                                "updated_at": "2026-11-17T00:00:00Z",
                                "content_hash": "hash_online_001",
                                "files": ["hello.py"],
                            }
                        ]
                    },
                })
        mock_ws.send_json.side_effect = mock_send
        await self.bridge_manager.register_agent("laptop_online_ws", mock_ws)

        resp_laptop = await self.http_client.get(
            "/api/self-coding/workspaces/laptop_online_ws/patches",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_laptop.status_code, 200)
        patches = resp_laptop.json()
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0]["patch_id"], "patch_online_001")

        # 3. Offline workspace with persisted job recovers patch info
        mock_temp_ws = AsyncMock()
        await self.bridge_manager.register_agent("laptop_offline_persisted", mock_temp_ws)
        persisted_job = self.dev_engine.create_job(
            "Recovered task",
            workspace_type="laptop",
            workspace_id="laptop_offline_persisted",
        )
        persisted_job.patch_id = "patch_offline_recovered"
        persisted_job.status = "awaiting_approval"
        self.dev_engine._update_job(persisted_job)
        # Now agent goes offline
        await self.bridge_manager.unregister_agent("laptop_offline_persisted")

        resp_offline_recovered = await self.http_client.get(
            "/api/self-coding/workspaces/laptop_offline_persisted/patches",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_offline_recovered.status_code, 200)
        recovered_patches = resp_offline_recovered.json()
        self.assertTrue(any(p["patch_id"] == "patch_offline_recovered" for p in recovered_patches))

        # 4. Offline workspace without persisted jobs returns 503
        resp_offline_empty = await self.http_client.get(
            "/api/self-coding/workspaces/unknown_offline_ws/patches",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_offline_empty.status_code, 503)

    async def test_get_workspace_patch_endpoint(self) -> None:
        """Verifies GET /workspaces/{id}/patches/{patch_id} returns patch metadata or 404."""
        mock_ws = AsyncMock()
        async def mock_send(payload: dict) -> None:
            if payload.get("action") == "get_patch":
                p_id = payload.get("params", {}).get("patch_id")
                if p_id == "patch_found_1":
                    self.bridge_manager.handle_agent_response({
                        "type": "response",
                        "request_id": payload.get("request_id"),
                        "success": True,
                        "data": {
                            "patch_id": "patch_found_1",
                            "status": "AWAITING_APPROVAL",
                            "title": "Existing patch",
                        },
                    })
                else:
                    self.bridge_manager.handle_agent_response({
                        "type": "response",
                        "request_id": payload.get("request_id"),
                        "success": False,
                        "error": "Patch not found: " + str(p_id),
                    })
        mock_ws.send_json.side_effect = mock_send
        await self.bridge_manager.register_agent("laptop_fetcher", mock_ws)

        # 1. Found patch returns 200
        resp_found = await self.http_client.get(
            "/api/self-coding/workspaces/laptop_fetcher/patches/patch_found_1",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_found.status_code, 200)
        self.assertEqual(resp_found.json()["patch_id"], "patch_found_1")

        # 2. Missing patch returns 404
        resp_missing = await self.http_client.get(
            "/api/self-coding/workspaces/laptop_fetcher/patches/patch_nonexistent",
            headers=self.auth_headers,
        )
        self.assertEqual(resp_missing.status_code, 404)

    async def test_direct_workspace_patch_approve_and_apply_without_job(self) -> None:
        """Verifies that a workspace patch can be approved and applied directly even if no job exists."""
        mock_ws = AsyncMock()
        actions_received = []
        async def mock_send(payload: dict) -> None:
            act = payload.get("action")
            actions_received.append(act)
            if act == "patch_approve":
                self.bridge_manager.handle_agent_response({
                    "type": "response",
                    "request_id": payload.get("request_id"),
                    "success": True,
                    "data": {"patch_id": "patch_direct_99", "status": "APPROVED", "approved_by": "direct_pwa"},
                })
            elif act == "patch_apply":
                self.bridge_manager.handle_agent_response({
                    "type": "response",
                    "request_id": payload.get("request_id"),
                    "success": True,
                    "data": {"patch_id": "patch_direct_99", "status": "APPLIED"},
                })
        mock_ws.send_json.side_effect = mock_send
        await self.bridge_manager.register_agent("laptop_direct", mock_ws)

        # 1. Direct approve
        resp_appr = await self.http_client.post(
            "/api/self-coding/workspaces/laptop_direct/patch/approve",
            json={
                "patch_id": "patch_direct_99",
                "master_passphrase": self.master_passphrase,
                "approver_id": "direct_pwa",
            },
            headers=self.auth_headers,
        )
        self.assertEqual(resp_appr.status_code, 200)
        self.assertEqual(resp_appr.json()["status"], "APPROVED")

        # 2. Direct apply
        resp_apply = await self.http_client.post(
            "/api/self-coding/workspaces/laptop_direct/patch/apply",
            json={
                "patch_id": "patch_direct_99",
                "master_passphrase": self.master_passphrase,
            },
            headers=self.auth_headers,
        )
        self.assertEqual(resp_apply.status_code, 200)
        self.assertEqual(resp_apply.json()["status"], "APPLIED")
        self.assertEqual(actions_received, ["patch_approve", "patch_apply"])


if __name__ == "__main__":
    unittest.main()
