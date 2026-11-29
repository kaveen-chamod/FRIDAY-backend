from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.scheduler import TaskStore
from memory.persistence import (
    PersistenceStore,
    get_supabase_headers,
    is_supabase_secret_key,
    resolve_supabase_credentials,
)


def _make_mock_jwt(role: str, ref: str = "") -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    payload = {"role": role}
    if ref:
        payload["ref"] = ref
    p = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode().rstrip("=")
    return f"{h}.{p}.mock_signature"


class TestEnvironmentAndConfig(unittest.TestCase):
    def setUp(self):
        self.project_root = Path(__file__).resolve().parents[1]
        self.env_example_path = self.project_root / ".env.example"
        self.docker_compose_path = self.project_root / "docker-compose.yml"
        self.main_py_path = self.project_root / "main.py"

    def test_env_example_exists_and_contains_no_secrets(self):
        self.assertTrue(self.env_example_path.is_file(), ".env.example must exist in project root.")
        content = self.env_example_path.read_text(encoding="utf-8")
        
        # Verify essential variables are documented
        essential_vars = [
            "FRIDAY_GEMINI_API_KEY",
            "FRIDAY_API_TOKEN",
            "FRIDAY_MASTER_PASSPHRASE",
            "SUPABASE_URL",
            "SUPABASE_SECRET_KEY",
            "SUPABASE_SERVICE_ROLE_KEY",
            "FRIDAY_TELEGRAM_BOT_TOKEN",
            "FRIDAY_MQTT_HOST",
        ]
        for var in essential_vars:
            self.assertIn(var, content, f"{var} must be documented in .env.example")

        # Verify no actual secrets or API key hashes leaked
        self.assertNotIn("AIzaSy", content, "Actual Google API key prefix must not be in .env.example")
        self.assertNotIn("eyJhbGci", content, "Actual JWT prefix must not be in .env.example")

    def test_docker_compose_interpolation(self):
        self.assertTrue(self.docker_compose_path.is_file())
        content = self.docker_compose_path.read_text(encoding="utf-8")
        
        # Check required variables passed via environment interpolation
        self.assertIn("SUPABASE_URL: ${SUPABASE_URL:-}", content)
        self.assertIn("SUPABASE_SECRET_KEY: ${SUPABASE_SECRET_KEY:-}", content)
        self.assertIn("SUPABASE_SERVICE_ROLE_KEY: ${SUPABASE_SERVICE_ROLE_KEY:-}", content)
        self.assertIn("FRIDAY_MASTER_PASSPHRASE: ${FRIDAY_MASTER_PASSPHRASE:-}", content)

        # Check no hardcoded passwords or API keys
        self.assertNotIn("AIzaSy", content)
        self.assertNotIn("eyJhbGci", content)

    def test_desktop_main_loads_dotenv_without_overwriting(self):
        content = self.main_py_path.read_text(encoding="utf-8")
        self.assertIn("load_dotenv", content, "main.py must import and call load_dotenv")
        self.assertIn("override=False", content, "main.py must not overwrite existing exported env vars")

    def test_persistence_sqlite_schema_all_tables_functional(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            db_path = tf.name

        store = None
        try:
            with patch.dict(os.environ, {"SUPABASE_URL": ""}, clear=False):
                store = PersistenceStore(db_path=db_path)
                
                # 1. Tools table
                tool_rec = store.save_tool(
                    name="test_tool",
                    source="def run(): return 42",
                    capability="calculator",
                    metadata={"version": "1.0"},
                    status="staged",
                )
                self.assertEqual(tool_rec["name"], "test_tool")
                loaded_tools = store.load_tools()
                self.assertTrue(any(t["name"] == "test_tool" for t in loaded_tools))
                store.update_tool_status("test_tool", "deployed")

                # 2. Chat history
                turn = store.save_chat_turn(
                    speaker="User (MASTER)",
                    role="MASTER",
                    text="Hello Friday",
                    session_id="s1",
                )
                self.assertEqual(turn["text"], "Hello Friday")
                history = store.load_chat_history(limit=5)
                self.assertEqual(len(history), 1)

                # 3. Long-term memory
                store.save_memory_snapshot({"preferences": {"theme": "dark"}})
                snap = store.load_memory_snapshot()
                self.assertEqual(snap, {"preferences": {"theme": "dark"}})

                # 4. Experiences
                store.save_experience({
                    "experience_id": "exp_001",
                    "domain": "circuit",
                    "problem_signature": "resistor_omitted",
                    "lesson_learned": "Always add current-limiting resistor.",
                    "confidence": 0.95,
                })
                experiences = store.load_experiences(domain="circuit")
                self.assertEqual(len(experiences), 1)
                self.assertEqual(experiences[0]["experience_id"], "exp_001")

                # 5. System Adaptations
                store.save_adaptation(
                    version=1,
                    config={"threshold": 0.70},
                    metrics={"acceptance": 1.0},
                    rationale="Initial baseline",
                )
                adaptations = store.load_adaptations(limit=5)
                self.assertEqual(len(adaptations), 1)
                self.assertEqual(adaptations[0]["version"], 1)
        finally:
            if store is not None:
                store.close()
            if os.path.exists(db_path):
                os.remove(db_path)

    def test_scheduler_sqlite_tasks_schema_functional(self):
        tstore = TaskStore(db_path=":memory:")
        
        # Insert scheduled task
        task = tstore.add_task(
            trigger_time="2026-11-06T23:00:00Z",
            task_description="System health check",
            repeat_interval="1h",
        )
        self.assertIn("task_id", task)
        self.assertFalse(task["is_completed"])

        # Query due tasks
        due = tstore.get_due_tasks(now_iso="2026-11-06T23:30:00Z")
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["task_description"], "System health check")

        # Mark completed
        tstore.mark_completed(task["task_id"])
        due_after = tstore.get_due_tasks(now_iso="2026-11-06T23:30:00Z")
        self.assertEqual(len(due_after), 0)

    def test_supabase_credential_fail_closed_in_production_missing_service_key(self):
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_KEY": "anon_key_only",
        }, clear=False):
            os.environ.pop("SUPABASE_SECRET_KEY", None)
            os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(url, "https://test-prod.supabase.co")
            self.assertEqual(key, "", "Key must be empty in production when service key is missing.")
            self.assertEqual(reason, "production_missing_service_role_key")

            # Verify both stores fail closed
            pstore = PersistenceStore(db_path=":memory:")
            tstore = TaskStore(db_path=":memory:")
            self.assertFalse(pstore.has_supabase)
            self.assertFalse(tstore.has_supabase)

    def test_supabase_credential_fail_closed_in_production_anon_token_rejected(self):
        anon_jwt = _make_mock_jwt(role="anon")
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SERVICE_ROLE_KEY": anon_jwt,
        }, clear=False):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "", "Anon JWT in SUPABASE_SERVICE_ROLE_KEY must be rejected.")
            self.assertEqual(reason, "invalid_service_role_token_role")

    def test_supabase_credential_service_role_selection_valid(self):
        service_jwt = _make_mock_jwt(role="service_role", ref="test-prod")
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SERVICE_ROLE_KEY": service_jwt,
            "SUPABASE_KEY": "fallback_anon",
        }, clear=False):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, service_jwt)
            self.assertEqual(reason, "service_role")

    def test_supabase_credential_malformed_rejected(self):
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SERVICE_ROLE_KEY": "not-a-valid-jwt",
        }, clear=False):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "")
            self.assertEqual(reason, "malformed_service_role_token")

    def test_supabase_credential_project_ref_mismatch_rejected(self):
        mismatched_jwt = _make_mock_jwt(role="service_role", ref="wrong-ref")
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://correct-ref.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SERVICE_ROLE_KEY": mismatched_jwt,
        }, clear=False):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "")
            self.assertEqual(reason, "project_ref_mismatch")

    def test_local_mode_explicit_sqlite_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(url, "")
            self.assertEqual(key, "")
            self.assertEqual(reason, "unconfigured_local_sqlite")
            
            pstore = PersistenceStore(db_path=":memory:")
            tstore = TaskStore(db_path=":memory:")
            self.assertFalse(pstore.has_supabase)
            self.assertFalse(tstore.has_supabase)

    def test_persistence_and_scheduler_credential_consistency(self):
        service_jwt = _make_mock_jwt(role="service_role")
        configs = [
            {"SUPABASE_URL": "", "FRIDAY_ENV": "development"},
            {"SUPABASE_URL": "https://p.supabase.co", "FRIDAY_ENV": "production", "SUPABASE_KEY": "k"},
            {"SUPABASE_URL": "https://p.supabase.co", "FRIDAY_ENV": "production", "SUPABASE_SERVICE_ROLE_KEY": service_jwt},
            {"SUPABASE_URL": "https://p.supabase.co", "FRIDAY_ENV": "production", "SUPABASE_SECRET_KEY": "sb_secret_test123"},
            {"SUPABASE_URL": "https://p.supabase.co", "FRIDAY_ENV": "development", "SUPABASE_KEY": "dev_key"},
        ]
        for cfg in configs:
            with patch.dict(os.environ, cfg, clear=True):
                pstore = PersistenceStore(db_path=":memory:")
                tstore = TaskStore(db_path=":memory:")
                self.assertEqual(pstore.supabase_url, tstore.supabase_url)
                self.assertEqual(pstore.supabase_key, tstore.supabase_key)
                self.assertEqual(pstore.credential_status, tstore.credential_status)

    def test_supabase_credential_secret_key_format_accepted(self):
        # 1. Via SUPABASE_SECRET_KEY
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SECRET_KEY": "sb_secret_v1_live_abc123456789",
        }, clear=True):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "sb_secret_v1_live_abc123456789")
            self.assertEqual(reason, "secret_key")

        # 2. Via SUPABASE_SERVICE_ROLE_KEY (backward compatibility for new keys in old env var)
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SERVICE_ROLE_KEY": "sb_secret_v1_live_compat987654",
        }, clear=True):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "sb_secret_v1_live_compat987654")
            self.assertEqual(reason, "secret_key")

    def test_supabase_credential_secret_key_precedence_over_service_role_key(self):
        service_jwt = _make_mock_jwt(role="service_role", ref="test-prod")
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SECRET_KEY": "sb_secret_preferred_key",
            "SUPABASE_SERVICE_ROLE_KEY": service_jwt,
        }, clear=True):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "sb_secret_preferred_key")
            self.assertEqual(reason, "secret_key")

    def test_supabase_credential_malformed_secret_key_rejected(self):
        # Empty suffix after prefix
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://test-prod.supabase.co",
            "FRIDAY_ENV": "production",
            "SUPABASE_SECRET_KEY": "sb_secret_",
        }, clear=True):
            url, key, reason = resolve_supabase_credentials()
            self.assertEqual(key, "")
            self.assertEqual(reason, "malformed_service_role_token")

    def test_get_supabase_headers_new_secret_key_omits_bearer(self):
        secret_key = "sb_secret_test_key_001"
        self.assertTrue(is_supabase_secret_key(secret_key))

        # GET headers (no body)
        get_headers = get_supabase_headers(secret_key)
        self.assertEqual(get_headers.get("apikey"), secret_key)
        self.assertNotIn("Authorization", get_headers, "Secret key must NEVER include Authorization Bearer")
        self.assertNotIn("Content-Type", get_headers)

        # POST / PATCH headers (with Content-Type and Prefer)
        post_headers = get_supabase_headers(
            secret_key,
            include_content_type=True,
            prefer="resolution=merge-duplicates",
        )
        self.assertEqual(post_headers.get("apikey"), secret_key)
        self.assertNotIn("Authorization", post_headers, "Secret key must NEVER include Authorization Bearer")
        self.assertEqual(post_headers.get("Content-Type"), "application/json")
        self.assertEqual(post_headers.get("Prefer"), "resolution=merge-duplicates")

    def test_get_supabase_headers_legacy_jwt_includes_bearer(self):
        jwt_key = _make_mock_jwt(role="service_role")
        self.assertFalse(is_supabase_secret_key(jwt_key))

        headers = get_supabase_headers(jwt_key, include_content_type=True)
        self.assertEqual(headers.get("apikey"), jwt_key)
        self.assertEqual(headers.get("Authorization"), f"Bearer {jwt_key}")
        self.assertEqual(headers.get("Content-Type"), "application/json")

    def test_store_headers_consistency_with_both_key_formats(self):
        secret_key = "sb_secret_unified_001"
        jwt_key = _make_mock_jwt(role="service_role")

        # Test with secret key
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://p.supabase.co",
            "SUPABASE_SECRET_KEY": secret_key,
        }, clear=True):
            pstore = PersistenceStore(db_path=":memory:")
            tstore = TaskStore(db_path=":memory:")
            self.assertEqual(pstore.get_headers(), tstore.get_headers())
            self.assertNotIn("Authorization", pstore.get_headers())
            self.assertNotIn("Authorization", tstore.get_headers())
            self.assertEqual(pstore.get_headers()["apikey"], secret_key)
            self.assertEqual(tstore.get_headers()["apikey"], secret_key)

        # Test with legacy JWT
        with patch.dict(os.environ, {
            "SUPABASE_URL": "https://p.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": jwt_key,
        }, clear=True):
            pstore = PersistenceStore(db_path=":memory:")
            tstore = TaskStore(db_path=":memory:")
            self.assertEqual(pstore.get_headers(), tstore.get_headers())
            self.assertIn("Authorization", pstore.get_headers())
            self.assertIn("Authorization", tstore.get_headers())
            self.assertEqual(pstore.get_headers()["Authorization"], f"Bearer {jwt_key}")
            self.assertEqual(tstore.get_headers()["Authorization"], f"Bearer {jwt_key}")


if __name__ == "__main__":
    unittest.main()
