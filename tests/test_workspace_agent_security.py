"""Security containment and boundary verification tests for F.R.I.D.A.Y. Local Workspace Agent.

Validates:
1. Strict workspace root containment (rejection of parent path traversal and outside drives).
2. Category C secret file denial (no read, no list, no info).
3. Secret redaction (API keys, JWTs, passwords, private keys).
4. Replay attack rejection and expiration enforcement.
5. Strict test command allowlist and environment sanitization.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from friday_workspace_agent.config import WorkspaceConfig
from friday_workspace_agent.handlers import WorkspaceHandler
from friday_workspace_agent.protocol import (
    ReplayGuard,
    redact_dict,
    redact_secrets,
)


class TestWorkspaceAgentSecurity(unittest.TestCase):
    """Test suite covering isolation, containment, and sanitization rules."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.temp_dir.name).resolve()

        # Create mock file structure
        (self.workspace_root / "app").mkdir()
        (self.workspace_root / "app" / "main.py").write_text("print('hello')", encoding="utf-8")
        (self.workspace_root / "tests").mkdir()
        (self.workspace_root / "tests" / "test_sample.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
            encoding="utf-8",
        )

        # Create Category C items
        (self.workspace_root / ".env").write_text("OPENAI_API_KEY=sk-1234567890abcdef1234567890", encoding="utf-8")
        (self.workspace_root / ".env.production").write_text("SECRET=my_prod_secret", encoding="utf-8")
        (self.workspace_root / "config").mkdir()
        (self.workspace_root / "config" / "secrets.json").write_text('{"token": "xyz"}', encoding="utf-8")
        (self.workspace_root / "server.key").write_text("-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----", encoding="utf-8")
        (self.workspace_root / "database.db").write_text("sqlite format 3", encoding="utf-8")

        self.config = WorkspaceConfig(
            workspace_root=self.workspace_root,
            cloud_ws_url="ws://127.0.0.1:8000/api/self-coding/ws/agent",
            workspace_id="test_laptop",
        )
        self.handler = WorkspaceHandler(self.config)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    # -----------------------------------------------------------------------
    # 1. Workspace Root Containment & Path Traversal
    # -----------------------------------------------------------------------

    def test_path_traversal_rejection_dotdot(self) -> None:
        """Verifies that paths attempting to escape workspace root via '..' are rejected."""
        with self.assertRaises(PermissionError):
            self.handler._resolve_safe_path("../outside.py")

        with self.assertRaises(PermissionError):
            self.handler._resolve_safe_path("app/../../outside.py")

    def test_path_traversal_rejection_absolute_outside(self) -> None:
        """Verifies that absolute paths outside workspace root are rejected."""
        outside_path = Path(tempfile.gettempdir()) / "outside_file.txt"
        with self.assertRaises(PermissionError):
            self.handler._resolve_safe_path(str(outside_path))

    def test_valid_path_resolution_inside_root(self) -> None:
        """Verifies that legitimate paths inside workspace root resolve correctly."""
        safe = self.handler._resolve_safe_path("app/main.py")
        self.assertEqual(safe, (self.workspace_root / "app" / "main.py").resolve())

    # -----------------------------------------------------------------------
    # 2. Category C Secret Protection
    # -----------------------------------------------------------------------

    def test_category_c_env_file_blocked_from_read(self) -> None:
        """Verifies that .env files cannot be read."""
        with self.assertRaises(PermissionError):
            self.handler.handle_read_file({"path": ".env"})

        with self.assertRaises(PermissionError):
            self.handler.handle_read_file({"path": ".env.production"})

    def test_category_c_config_dir_blocked_from_read(self) -> None:
        """Verifies that files in config/ directory cannot be read."""
        with self.assertRaises(PermissionError):
            self.handler.handle_read_file({"path": "config/secrets.json"})

    def test_category_c_keys_and_databases_blocked(self) -> None:
        """Verifies that .key and .db files cannot be accessed."""
        with self.assertRaises(PermissionError):
            self.handler.handle_read_file({"path": "server.key"})

        with self.assertRaises(PermissionError):
            self.handler.handle_read_file({"path": "database.db"})

    def test_category_c_excluded_from_file_listing(self) -> None:
        """Verifies that Category C files and directories are excluded from list_files."""
        result = self.handler.handle_list_files({"directory": "", "recursive": True})
        paths = [f["path"] for f in result["files"]]

        for p in paths:
            self.assertFalse(p.startswith(".env"), f"Found .env in listing: {p}")
            self.assertFalse(p.startswith("config"), f"Found config in listing: {p}")
            self.assertFalse(p.endswith(".key"), f"Found .key in listing: {p}")
            self.assertFalse(p.endswith(".db"), f"Found .db in listing: {p}")

        # Legitimate files must be present
        self.assertIn("app/main.py", paths)
        self.assertIn("tests/test_sample.py", paths)

    def test_list_files_accepts_directory_and_relative_path(self) -> None:
        """Verifies that handle_list_files accepts both 'directory' and 'relative_path' parameters."""
        # Test 1: using 'directory'
        res_dir = self.handler.handle_list_files({"directory": "app"})
        self.assertEqual(res_dir["directory"], "app")
        self.assertEqual(res_dir["relative_path"], "app")
        paths_dir = [f["path"] for f in res_dir["files"]]
        self.assertIn("app/main.py", paths_dir)

        # Test 2: using 'relative_path'
        res_rel = self.handler.handle_list_files({"relative_path": "app"})
        self.assertEqual(res_rel["directory"], "app")
        self.assertEqual(res_rel["relative_path"], "app")
        paths_rel = [f["path"] for f in res_rel["files"]]
        self.assertIn("app/main.py", paths_rel)

        # Test 3: both provided ('directory' takes precedence)
        res_both = self.handler.handle_list_files({"directory": "app", "relative_path": "tests"})
        self.assertEqual(res_both["directory"], "app")

        # Test 4: neither provided (defaults to root)
        res_default = self.handler.handle_list_files({})
        self.assertEqual(res_default["directory"], "")

    # -----------------------------------------------------------------------
    # 3. Secret Redaction
    # -----------------------------------------------------------------------

    def test_redact_secrets_patterns(self) -> None:
        """Verifies regex scrubbing of common credentials and tokens."""
        raw = (
            "export OPENAI_API_KEY=sk-1234567890abcdef1234567890\n"
            "ANTHROPIC_KEY: sk-ant-abcdef1234567890abcdef12\n"
            "GOOGLE_KEY=AIzaSyA1234567890abcdef1234567890abcd\n"
            "GH_TOKEN=ghp_abcdef1234567890abcdef123456789012\n"
            "JWT=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgN_p_mock_sig_1234567890\n"
            "header: Bearer my_super_secret_bearer_token\n"
        )
        redacted = redact_secrets(raw)
        self.assertNotIn("sk-1234567890abcdef", redacted)
        self.assertNotIn("sk-ant-abcdef", redacted)
        self.assertNotIn("AIzaSyA", redacted)
        self.assertNotIn("ghp_abcdef", redacted)
        self.assertNotIn("dozjgN_p_mock", redacted)
        self.assertIn("[REDACTED", redacted)

    def test_redact_dict_recursive(self) -> None:
        """Verifies recursive dictionary scrubbing."""
        data = {
            "normal_field": "hello world",
            "api_key": "secret_value_123456",
            "nested": {
                "password": "secret_passphrase",
                "notes": "Token is sk-1234567890abcdef1234567890",
            },
            "array": ["safe", "token=abcdef1234567890"],
        }
        cleaned = redact_dict(data)
        self.assertEqual(cleaned["api_key"], "[REDACTED]")
        self.assertEqual(cleaned["nested"]["password"], "[REDACTED]")
        self.assertNotIn("sk-1234567890", cleaned["nested"]["notes"])
        self.assertIn("[REDACTED", cleaned["array"][1])

    # -----------------------------------------------------------------------
    # 4. Replay Protection & Expiration
    # -----------------------------------------------------------------------

    def test_replay_guard_duplicate_rejection(self) -> None:
        """Verifies that replaying the same request_id is rejected."""
        guard = ReplayGuard()
        now = time.time()

        valid, _ = guard.is_valid_and_record("req_1001", timestamp=now)
        self.assertTrue(valid)

        # Duplicate replay attempt
        valid, reason = guard.is_valid_and_record("req_1001", timestamp=now)
        self.assertFalse(valid)
        self.assertIn("replay attack prevention", reason)

    def test_replay_guard_expired_rejection(self) -> None:
        """Verifies that expired requests are rejected."""
        guard = ReplayGuard()
        now = time.time()

        # Request expired 5 seconds ago
        valid, reason = guard.is_valid_and_record("req_1002", timestamp=now - 10, expires_at=now - 5)
        self.assertFalse(valid)
        self.assertIn("Request expired", reason)

    # -----------------------------------------------------------------------
    # 5. Strict Test Command Allowlist & Sanitization
    # -----------------------------------------------------------------------

    def test_test_command_rejects_arbitrary_shell(self) -> None:
        """Verifies that arbitrary commands or non-test suites are rejected."""
        with self.assertRaises(ValueError) as ctx:
            self.handler.handle_run_tests({"suite": "rm -rf /"})
        self.assertIn("Unauthorized test suite", str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            self.handler.handle_run_tests({"suite": "tests/test_sample.py; echo hacked"})
        self.assertIn("Invalid test", str(ctx.exception))

    def test_test_command_rejects_malicious_pattern(self) -> None:
        """Verifies that patterns with shell metacharacters are rejected."""
        with self.assertRaises(ValueError) as ctx:
            self.handler.handle_run_tests({"suite": "all", "pattern": "test_*.py && whoami"})
        self.assertIn("Invalid test pattern", str(ctx.exception))

    def test_test_command_sanitizes_environment(self) -> None:
        """Verifies that sensitive credentials are not leaked into the child process environment."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "OK"
            mock_run.return_value.stderr = ""

            with patch.dict(os.environ, {"OPENAI_API_KEY": "secret_key", "FRIDAY_MASTER_PASSPHRASE": "master"}):
                self.handler.handle_run_tests({"suite": "all", "pattern": "test_sample.py"})

                call_kwargs = mock_run.call_args[1]
                passed_env = call_kwargs["env"]
                self.assertNotIn("OPENAI_API_KEY", passed_env)
                self.assertNotIn("FRIDAY_MASTER_PASSPHRASE", passed_env)

    def test_test_command_default_suite_resolution(self) -> None:
        """Verifies that an empty target defaults to security smoke test if present, else 'all'."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = "OK"
            mock_run.return_value.stderr = ""

            # 1. When security smoke test is not present, falls back to 'all' discovery
            res = self.handler.handle_run_tests({})
            self.assertEqual(res["exit_code"], 0)
            cmd = mock_run.call_args[0][0]
            self.assertIn("discover", cmd)

            # 2. When security smoke test is present, targets it directly
            sec_test = self.workspace_root / "tests" / "test_workspace_agent_security.py"
            sec_test.write_text("# dummy smoke test", encoding="utf-8")
            res2 = self.handler.handle_run_tests({})
            self.assertEqual(res2["exit_code"], 0)
            cmd2 = mock_run.call_args[0][0]
            self.assertIn("tests/test_workspace_agent_security.py", cmd2)

    def test_test_command_subprocess_timeout_returns_structured_dict(self) -> None:
        """Verifies that subprocess.TimeoutExpired returns structured exit_code -1 and message."""
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["test"], timeout=10.0)):
            res = self.handler.handle_run_tests({"timeout": 10.0})
            self.assertEqual(res["exit_code"], -1)
            self.assertIn("timed out after 10.0s", res["stderr"])
            self.assertGreaterEqual(res["duration_seconds"], 0)

    def test_test_command_bounded_timeout_ceiling(self) -> None:
        """Verifies that excessively high timeout requests are capped at 105.0s."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stdout = ""
            mock_run.return_value.stderr = ""

            self.handler.handle_run_tests({"timeout": 999.0})
            call_kwargs = mock_run.call_args[1]
            self.assertEqual(call_kwargs["timeout"], 105.0)

    def test_test_command_failure_captures_stderr(self) -> None:
        """Verifies that failed test runs capture exit_code and stderr without raising."""
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 1
            mock_run.return_value.stdout = "FAIL: test_something"
            mock_run.return_value.stderr = "AssertionError: 1 != 2"

            res = self.handler.handle_run_tests({"suite": "tests/test_sample.py"})
            self.assertEqual(res["exit_code"], 1)
            self.assertIn("FAIL", res["stdout"])
            self.assertIn("AssertionError", res["stderr"])

    def test_test_command_unexpected_exception_returns_structured_error(self) -> None:
        """Verifies that unexpected execution errors return structured error dict."""
        with patch("subprocess.run", side_effect=OSError("Exec format error")):
            res = self.handler.handle_run_tests({"suite": "tests/test_sample.py"})
            self.assertEqual(res["exit_code"], 1)
            self.assertIn("Test runner execution failed", res["stderr"])

    # -----------------------------------------------------------------------
    # 6. Import Integrity & Circular Dependency Regression Tests
    # -----------------------------------------------------------------------

    def test_cli_help_subprocess_starts_cleanly(self) -> None:
        """Verifies that 'python friday_workspace_agent.py --help' starts cleanly in a fresh process."""
        repo_root = Path(__file__).resolve().parents[1]
        script_path = repo_root / "friday_workspace_agent.py"

        proc = subprocess.run(
            [sys.executable, str(script_path), "--help"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"CLI exited with non-zero code. Stderr: {proc.stderr}")
        self.assertIn("F.R.I.D.A.Y. Windows Local Workspace Agent", proc.stdout)
        self.assertNotIn("ImportError", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_handlers_standalone_import_in_clean_process(self) -> None:
        """Verifies friday_workspace_agent.handlers can be imported in a clean process without prior imports."""
        code = "import friday_workspace_agent.handlers; print('HANDLERS_IMPORT_OK')"
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Import failed. Stderr: {proc.stderr}")
        self.assertIn("HANDLERS_IMPORT_OK", proc.stdout)
        self.assertNotIn("ImportError", proc.stderr)

    def test_context_builder_standalone_import_and_category_c_detection(self) -> None:
        """Verifies app.self_coding.context_builder imports cleanly and enforces Category C patterns."""
        from app.self_coding.context_builder import ContextBuilder
        cb = ContextBuilder(self.workspace_root)
        self.assertTrue(cb.is_category_c(".env"))
        self.assertTrue(cb.is_category_c(".env.production"))
        self.assertTrue(cb.is_category_c("config/secrets.json"))
        self.assertTrue(cb.is_category_c("my_cert.key"))
        self.assertTrue(cb.is_category_c("db.sqlite3"))
        self.assertFalse(cb.is_category_c("app/main.py"))
        self.assertFalse(cb.is_category_c("tests/test_sample.py"))

    def test_category_c_constants_integrity_and_reexport(self) -> None:
        """Verifies Category C constants in policy.py and handlers.py are identical and immutable."""
        from friday_workspace_agent.policy import (
            _CATEGORY_C_DIR_NAMES as POLICY_DIRS,
            _CATEGORY_C_FILE_PATTERNS as POLICY_PATTERNS,
        )
        from friday_workspace_agent.handlers import (
            _CATEGORY_C_DIR_NAMES as HANDLER_DIRS,
            _CATEGORY_C_FILE_PATTERNS as HANDLER_PATTERNS,
        )
        self.assertEqual(POLICY_DIRS, HANDLER_DIRS)
        self.assertEqual(len(POLICY_PATTERNS), len(HANDLER_PATTERNS))
        self.assertIn(".git", POLICY_DIRS)
        self.assertIn("config", POLICY_DIRS)
        self.assertIn(".venv", POLICY_DIRS)
        self.assertIn("node_modules", POLICY_DIRS)

    def test_handle_patch_approval_and_apply_lifecycle(self) -> None:
        """Verifies full patch propose -> approve -> apply -> rollback lifecycle on workspace handler."""
        from app.self_coding.patch_engine import InvalidPatchStateError

        # 1. Setup hello.py
        hello_file = self.workspace_root / "hello.py"
        orig_content = "def greet():\n    return 'Hello from F.R.I.D.A.Y.!'\n"
        hello_file.write_text(orig_content, encoding="utf-8")

        # 2. Propose patch (adds docstring to greet)
        proposed_content = (
            "def greet():\n"
            "    \"\"\"Return a standard greeting message from F.R.I.D.A.Y.\"\"\"\n"
            "    return 'Hello from F.R.I.D.A.Y.!'\n"
        )
        prop_res = self.handler.handle_patch_propose({
            "title": "Add docstring to greet in hello.py",
            "description": "Adding standard docstring",
            "files": [{"path": "hello.py", "proposed_content": proposed_content}],
        })
        patch_id = prop_res["patch_id"]
        self.assertEqual(prop_res["status"], "AWAITING_APPROVAL")

        # 3. Unapproved patch cannot be applied
        with patch("app.access_control.verify_master_passphrase", return_value=True):
            with self.assertRaises(InvalidPatchStateError) as ctx:
                self.handler.handle_patch_apply({"patch_id": patch_id, "master_passphrase": "valid_passphrase_123456"})
            self.assertIn("Must be APPROVED", str(ctx.exception))
        # Ensure file content was not modified
        self.assertEqual(hello_file.read_text(encoding="utf-8"), orig_content)

        # 4. Invalid passphrase on approval is rejected
        with patch("app.access_control.verify_master_passphrase", return_value=False):
            with self.assertRaises(PermissionError):
                self.handler.handle_patch_approve({
                    "patch_id": patch_id,
                    "master_passphrase": "wrong_passphrase",
                    "approver_id": "master_api",
                })

        # 5. Explicit approval succeeds and records approver identity
        with patch("app.access_control.verify_master_passphrase", return_value=True):
            appr_res = self.handler.handle_patch_approve({
                "patch_id": patch_id,
                "master_passphrase": "valid_passphrase_123456",
                "approver_id": "master_api",
            })
            self.assertEqual(appr_res["status"], "APPROVED")
            self.assertEqual(appr_res["approved_by"], "master_api")

            # 6. Invalid passphrase on apply is rejected
            with patch("app.access_control.verify_master_passphrase", return_value=False):
                with self.assertRaises(PermissionError):
                    self.handler.handle_patch_apply({
                        "patch_id": patch_id,
                        "master_passphrase": "wrong_passphrase",
                    })
            # Ensure file is still untouched
            self.assertEqual(hello_file.read_text(encoding="utf-8"), orig_content)

            # 7. Valid apply deploys changes
            apply_res = self.handler.handle_patch_apply({
                "patch_id": patch_id,
                "master_passphrase": "valid_passphrase_123456",
            })
            self.assertEqual(apply_res["status"], "APPLIED")
            self.assertEqual(hello_file.read_text(encoding="utf-8"), proposed_content)

            # 8. Rollback restores original hello.py
            rb_res = self.handler.handle_patch_rollback({
                "patch_id": patch_id,
                "master_passphrase": "valid_passphrase_123456",
            })
            self.assertTrue(rb_res["success"])
            self.assertEqual(hello_file.read_text(encoding="utf-8"), orig_content)

    def test_handle_list_patches_and_get_patch(self) -> None:
        """Verifies handle_list_patches and handle_get_patch allow querying agent-managed patches."""
        from app.self_coding.patch_engine import PatchEngineError

        # Initially empty list
        res_empty = self.handler.handle_list_patches({})
        self.assertIn("patches", res_empty)

        # Propose a patch
        prop_res = self.handler.handle_patch_propose({
            "title": "Add helper function",
            "description": "Adds helper to app/main.py",
            "files": [{"path": "app/main.py", "proposed_content": "print('hello')\ndef helper(): return 42\n"}],
        })
        patch_id = prop_res["patch_id"]

        # List patches
        res_list = self.handler.handle_list_patches({})
        self.assertTrue(any(p["patch_id"] == patch_id for p in res_list["patches"]))

        # Filter by status
        res_filtered = self.handler.handle_list_patches({"status": "AWAITING_APPROVAL"})
        self.assertTrue(any(p["patch_id"] == patch_id for p in res_filtered["patches"]))

        # Filter by different status
        res_applied_only = self.handler.handle_list_patches({"status": "APPLIED"})
        self.assertFalse(any(p["patch_id"] == patch_id for p in res_applied_only["patches"]))

        # Get specific patch
        get_res = self.handler.handle_get_patch({"patch_id": patch_id})
        self.assertEqual(get_res["patch_id"], patch_id)
        self.assertEqual(get_res["status"], "AWAITING_APPROVAL")
        self.assertEqual(get_res["title"], "Add helper function")

        # Get non-existent patch raises PatchEngineError
        with self.assertRaises(PatchEngineError):
            self.handler.handle_get_patch({"patch_id": "non_existent_patch_xyz"})


if __name__ == "__main__":
    unittest.main()
