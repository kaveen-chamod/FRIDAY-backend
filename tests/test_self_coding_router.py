"""Unit and integration tests for F.R.I.D.A.Y. Self-Coding FastAPI Router."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

from app import access_control
from app.main import app
from app.self_coding.development_engine import DevelopmentEngine
from app.self_coding.patch_engine import PatchEngine
from app.self_coding.router import set_development_engine, set_patch_engine


class SelfCodingRouterTests(unittest.IsolatedAsyncioTestCase):
    """Test suite for /api/self-coding endpoints, authorization, and lifecycle."""

    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temp_dir.name).resolve()
        self.staging_root = self.workspace_root / "staging"
        self.backup_root = self.workspace_root / "backups"

        # Create dummy file to patch
        self.app_dir = self.workspace_root / "app"
        self.app_dir.mkdir(parents=True, exist_ok=True)
        self.sample_file = self.app_dir / "target.py"
        self.sample_file.write_text("def run():\n    return 'v1'\n", encoding="utf-8")

        # Mock GitManager
        self.mock_git = MagicMock()
        self.mock_git.is_git_available.return_value = True
        self.mock_git.is_git_repo.return_value = True
        self.mock_git.get_current_branch.return_value = "main"
        self.mock_git.has_uncommitted_changes.return_value = False
        self.mock_git.get_uncommitted_files.return_value = []
        self.mock_git.create_checkpoint_tag.return_value = "self-coding-checkpoint-api-test"

        self.engine = PatchEngine(
            workspace_root=self.workspace_root,
            staging_root=self.staging_root,
            backup_root=self.backup_root,
            git_mgr=self.mock_git,
        )
        set_patch_engine(self.engine)

        self.api_token = "test-self-coding-token-12345"
        self.master_passphrase = "master_passphrase_secret_12345"

        self.env_patch = patch.dict(os.environ, {"FRIDAY_API_TOKEN": self.api_token})
        self.env_patch.start()

        self.passphrase_patch = patch(
            "app.access_control.verify_master_passphrase",
            side_effect=lambda p: p == self.master_passphrase,
        )
        self.passphrase_patch.start()

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )
        self.auth_headers = {"Authorization": f"Bearer {self.api_token}"}

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        self.passphrase_patch.stop()
        self.env_patch.stop()
        set_patch_engine(None)
        self.temp_dir.cleanup()

    def test_routes_registered_in_app(self) -> None:
        """Verify that all self-coding endpoints are registered on the FastAPI app."""
        routes = set()
        for r in app.routes:
            if hasattr(r, "path"):
                routes.add(r.path)
            elif hasattr(r, "original_router"):
                for sub in getattr(r.original_router, "routes", []):
                    if hasattr(sub, "path"):
                        routes.add(sub.path)

        expected = {
            "/api/self-coding/status",
            "/api/self-coding/patch/propose",
            "/api/self-coding/patch/{patch_id}",
            "/api/self-coding/patch/{patch_id}/diff",
            "/api/self-coding/patch/{patch_id}/validate",
            "/api/self-coding/patch/{patch_id}/approve",
            "/api/self-coding/patch/{patch_id}/apply",
            "/api/self-coding/patch/{patch_id}/rollback",
            "/api/self-coding/checkpoints",
        }
        for exp in expected:
            self.assertIn(exp, routes)

    async def test_unauthenticated_requests_rejected(self) -> None:
        """Requests without or with invalid Bearer token return 401."""
        # Missing token
        resp = await self.client.get("/api/self-coding/status")
        self.assertEqual(resp.status_code, 401)

        # Invalid token
        resp = await self.client.get(
            "/api/self-coding/status",
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(resp.status_code, 401)

    async def test_get_engine_status_success(self) -> None:
        """Authenticated caller receives engine and git status."""
        resp = await self.client.get("/api/self-coding/status", headers=self.auth_headers)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["engine_enabled"])
        self.assertTrue(data["git_available"])
        self.assertTrue(data["is_git_repo"])
        self.assertEqual(data["current_branch"], "main")
        self.assertFalse(data["has_uncommitted_changes"])

    async def test_patch_proposal_lifecycle_via_api(self) -> None:
        """Complete REST API lifecycle: propose -> diff -> approve -> apply -> rollback."""
        payload = {
            "title": "API Test Patch",
            "description": "Upgrades run function via API",
            "files": [
                {
                    "path": "app/target.py",
                    "proposed_content": "def run():\n    return 'v2_api'\n",
                }
            ],
        }

        # 1. Propose Patch
        propose_resp = await self.client.post(
            "/api/self-coding/patch/propose",
            headers=self.auth_headers,
            json=payload,
        )
        self.assertEqual(propose_resp.status_code, 200)
        patch_data = propose_resp.json()
        patch_id = patch_data["patch_id"]
        self.assertEqual(patch_data["status"], "AWAITING_APPROVAL")

        # 2. Get Diff
        diff_resp = await self.client.get(
            f"/api/self-coding/patch/{patch_id}/diff",
            headers=self.auth_headers,
        )
        self.assertEqual(diff_resp.status_code, 200)
        diff_data = diff_resp.json()
        self.assertEqual(len(diff_data), 1)
        self.assertIn("+    return 'v2_api'", diff_data[0]["diff_unified"])

        # 3. Approve with wrong passphrase -> must fail
        bad_approve = await self.client.post(
            f"/api/self-coding/patch/{patch_id}/approve",
            headers=self.auth_headers,
            json={"master_passphrase": "wrong_passphrase_attempt"},
        )
        self.assertEqual(bad_approve.status_code, 401)

        # 4. Approve with correct passphrase -> succeeds
        good_approve = await self.client.post(
            f"/api/self-coding/patch/{patch_id}/approve",
            headers=self.auth_headers,
            json={"master_passphrase": self.master_passphrase},
        )
        self.assertEqual(good_approve.status_code, 200)
        self.assertEqual(good_approve.json()["status"], "APPROVED")

        # 5. Apply patch
        apply_resp = await self.client.post(
            f"/api/self-coding/patch/{patch_id}/apply",
            headers=self.auth_headers,
            json={"master_passphrase": self.master_passphrase},
        )
        self.assertEqual(apply_resp.status_code, 200)
        self.assertEqual(apply_resp.json()["status"], "APPLIED")
        self.assertIn("v2_api", self.sample_file.read_text(encoding="utf-8"))

        # 6. Checkpoints list
        cp_resp = await self.client.get(
            "/api/self-coding/checkpoints",
            headers=self.auth_headers,
        )
        self.assertEqual(cp_resp.status_code, 200)
        checkpoints = cp_resp.json()
        self.assertTrue(len(checkpoints) >= 1)

        # 7. Rollback patch
        rollback_resp = await self.client.post(
            f"/api/self-coding/patch/{patch_id}/rollback",
            headers=self.auth_headers,
            json={"master_passphrase": self.master_passphrase, "reason": "API rollback test"},
        )
        self.assertEqual(rollback_resp.status_code, 200)
        self.assertTrue(rollback_resp.json()["success"])
        self.assertIn("v1", self.sample_file.read_text(encoding="utf-8"))

    async def test_apply_unapproved_patch_returns_409(self) -> None:
        """Attempting to apply a patch without prior approval returns 409 Conflict."""
        payload = {
            "title": "Unapproved Patch",
            "description": "Should fail apply",
            "files": [
                {
                    "path": "app/target.py",
                    "proposed_content": "def run(): return 'unapproved'\n",
                }
            ],
        }
        propose_resp = await self.client.post(
            "/api/self-coding/patch/propose",
            headers=self.auth_headers,
            json=payload,
        )
        patch_id = propose_resp.json()["patch_id"]

        apply_resp = await self.client.post(
            f"/api/self-coding/patch/{patch_id}/apply",
            headers=self.auth_headers,
            json={"master_passphrase": self.master_passphrase},
        )
        self.assertEqual(apply_resp.status_code, 409)

    async def test_sanctuary_lockdown_blocks_all_self_coding(self) -> None:
        """When system is in SANCTUARY_LOCKDOWN, self-coding returns 423 Locked."""
        mock_succession = MagicMock()
        mock_succession.is_locked_down.return_value = True

        with patch.object(app.state, "succession", mock_succession, create=True):
            resp = await self.client.get("/api/self-coding/status", headers=self.auth_headers)
            self.assertEqual(resp.status_code, 423)
            self.assertIn("SANCTUARY_LOCKDOWN", resp.json()["detail"])

    async def test_cloud_read_tree_and_explain_enforce_category_c_and_traversal(self) -> None:
        """
        /read, /tree, and /dev/explain must all reject Category C secrets and path traversal,
        while /read exposes safe source files with accurate byte size and secret redaction.
        """
        (self.workspace_root / ".env").write_text("MASTER_VAULT_KEY=topsecret\n", encoding="utf-8")
        vault_dir = self.workspace_root / "agent_storage" / "vault"
        vault_dir.mkdir(parents=True, exist_ok=True)
        (vault_dir / "cred.vault.enc").write_text("encdata", encoding="utf-8")
        (self.workspace_root / "google_token.json").write_text('{"token":"abc"}', encoding="utf-8")
        (self.workspace_root / "app" / "has_secret.py").write_text(
            'API_KEY = "sk-1234567890abcdef1234567890"\nprint("ok")\n',
            encoding="utf-8",
        )

        dev_eng = DevelopmentEngine(workspace_root=self.workspace_root, patch_engine=self.engine)
        set_development_engine(dev_eng)
        try:
            # Safe read succeeds with redaction & exact raw byte size
            read_ok = await self.client.post(
                "/api/self-coding/workspaces/cloud/read",
                headers=self.auth_headers,
                json={"path": "app/has_secret.py"},
            )
            self.assertEqual(read_ok.status_code, 200)
            body = read_ok.json()
            self.assertTrue(body["is_redacted"])
            self.assertNotIn("sk-1234567890", body["content"])
            self.assertEqual(body["size"], (self.workspace_root / "app" / "has_secret.py").stat().st_size)

            # Sensitive files and traversal blocked on /read, /tree, and /dev/explain
            for forbidden in (".env", "agent_storage/vault/cred.vault.enc", "google_token.json", "../outside.txt"):
                r_read = await self.client.post(
                    "/api/self-coding/workspaces/cloud/read",
                    headers=self.auth_headers,
                    json={"path": forbidden},
                )
                self.assertEqual(r_read.status_code, 403, f"/read allowed {forbidden}")

                r_explain = await self.client.post(
                    "/api/self-coding/dev/explain",
                    headers=self.auth_headers,
                    json={"path": forbidden, "workspace_type": "cloud"},
                )
                self.assertEqual(r_explain.status_code, 403, f"/dev/explain allowed {forbidden}")

            r_tree_forbidden = await self.client.post(
                "/api/self-coding/workspaces/cloud/tree",
                headers=self.auth_headers,
                json={"relative_path": "../"},
            )
            self.assertEqual(r_tree_forbidden.status_code, 403)
        finally:
            set_development_engine(None)


if __name__ == "__main__":
    unittest.main()
