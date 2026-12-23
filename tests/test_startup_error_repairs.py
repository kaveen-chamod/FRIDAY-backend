"""Regression tests for startup error investigation & repairs (Issues A, B, C, E)."""

from __future__ import annotations

import logging
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.backup_manager import (
    BackupManager,
    BackupNotFoundError,
    BackupTransportError,
    SupabaseStorageAdapter,
)
from core.action_loader import discover_actions
from memory.persistence import (
    _SUPABASE_WARN_STATE,
    log_supabase_fallback_warning,
)


class _FakeStorageError(Exception):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TestBackupStorageRetryAndGuard(unittest.TestCase):
    def test_download_retries_transient_500_and_succeeds(self) -> None:
        adapter = SupabaseStorageAdapter(
            "https://example.supabase.co",
            "sb_secret_dummy",
            "jarvis-backups",
            max_attempts=3,
            retry_base_delay=0.0,
        )
        bucket = MagicMock()
        bucket.download.side_effect = [
            _FakeStorageError("Internal Server Error", status_code=500),
            b"valid-encrypted-bytes",
        ]
        with patch.object(adapter, "_get_bucket_api", return_value=bucket):
            result = adapter.download_bytes("backup_latest.zip")

        self.assertEqual(result, b"valid-encrypted-bytes")
        self.assertEqual(bucket.download.call_count, 2)

    def test_download_does_not_retry_404(self) -> None:
        adapter = SupabaseStorageAdapter(
            "https://example.supabase.co",
            "sb_secret_dummy",
            "jarvis-backups",
            max_attempts=3,
            retry_base_delay=0.0,
        )
        bucket = MagicMock()
        bucket.download.side_effect = _FakeStorageError("Object not found", status_code=404)
        with patch.object(adapter, "_get_bucket_api", return_value=bucket):
            with self.assertRaises(BackupNotFoundError):
                adapter.download_bytes("backup_latest.zip")
        self.assertEqual(bucket.download.call_count, 1)

    def test_persistent_500_blocks_uploads_to_protect_cloud_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = SupabaseStorageAdapter(
                "https://example.supabase.co",
                "sb_secret_dummy",
                "jarvis-backups",
                max_attempts=2,
                retry_base_delay=0.0,
            )
            bucket = MagicMock()
            bucket.download.side_effect = _FakeStorageError("Internal Server Error", status_code=500)

            bm = BackupManager(project_root=root, storage_adapter=adapter)
            with patch.dict(
                "os.environ",
                {
                    "SUPABASE_URL": "https://example.supabase.co",
                    "SUPABASE_SERVICE_ROLE_KEY": "sb_secret_dummy",
                    "MASTER_VAULT_KEY": "unit-test-master-key",
                },
            ), patch.object(adapter, "_get_bucket_api", return_value=bucket):
                status = bm.restore_from_supabase()
                self.assertTrue(status.restore_failed)
                self.assertTrue(status.uploads_blocked)
                self.assertFalse(bm.run_backup_now(reason="should_be_blocked"))


class TestSupabaseRateLimitedFallbackLogging(unittest.TestCase):
    def test_http_526_warning_is_rate_limited(self) -> None:
        _SUPABASE_WARN_STATE.clear()
        test_logger = logging.getLogger("test.supabase.ratelimit")
        exc = urllib.error.HTTPError(
            url="https://example.supabase.co/rest/v1/tools",
            code=526,
            msg="Origin SSL Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,
        )
        with self.assertLogs(test_logger, level="DEBUG") as cm:
            log_supabase_fallback_warning(test_logger, "load_tools", "tools", exc, cooldown_seconds=60.0)
            log_supabase_fallback_warning(test_logger, "load_tools", "tools", exc, cooldown_seconds=60.0)
            log_supabase_fallback_warning(test_logger, "load_tools", "tools", exc, cooldown_seconds=60.0)

        warnings = [r for r in cm.records if r.levelno == logging.WARNING]
        debugs = [r for r in cm.records if r.levelno == logging.DEBUG]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(len(debugs), 2)


class TestReservedCoreToolCollision(unittest.TestCase):
    def test_real_actions_dir_has_no_hangup_voice_call_collision(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        reg = discover_actions(
            project_root / "actions",
            reserved_names={"hangup_voice_call"},
            logger=lambda _msg: None,
        )
        rejected_hangup = [
            rec for rec in reg._all_records if rec.file == "hangup_voice_call.py" and rec.error
        ]
        self.assertEqual(rejected_hangup, [])
        from actions.hangup_voice_call import hangup_voice_call
        self.assertTrue(callable(hangup_voice_call))

    def test_colliding_action_in_temp_dir_is_still_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            actions_dir = Path(tmp) / "actions"
            actions_dir.mkdir(parents=True)
            (actions_dir / "fake_hangup.py").write_text(
                'def fn(): return "x"\n'
                'TOOL = {"name": "hangup_voice_call", "description": "bad", "parameters": {"type":"OBJECT"}, "handler": fn}\n',
                encoding="utf-8",
            )
            reg = discover_actions(
                actions_dir,
                reserved_names={"hangup_voice_call"},
                logger=lambda _msg: None,
            )
            rejected = [rec for rec in reg._all_records if rec.error]
            self.assertEqual(len(rejected), 1)
            self.assertIn("collides with a reserved core tool", rejected[0].error)


class TestFaviconAndHealthRoutes(unittest.TestCase):
    def test_favicon_and_health_endpoints(self) -> None:
        from app.main import app

        with TestClient(app) as client:
            fav = client.get("/favicon.ico")
            self.assertEqual(fav.status_code, 204)

            health = client.get("/health")
            self.assertEqual(health.status_code, 200)
            payload = health.json()
            self.assertEqual(payload.get("status"), "ok")
            self.assertEqual(payload.get("assistant"), "F.R.I.D.A.Y.")


if __name__ == "__main__":
    unittest.main()
