"""Comprehensive test suite for F.R.I.D.A.Y. Encrypted Supabase Storage Backup & Recovery (22 scenarios)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import json
import sqlite3
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent_ecosystem.vault import EncryptedCredentialVault  # noqa: E402
from app.backup_manager import (  # noqa: E402
    BACKUP_LATEST_OBJECT,
    BACKUP_PREVIOUS_OBJECT,
    BackupIntegrityError,
    BackupKeyMissingError,
    BackupManager,
    BackupNotFoundError,
    BackupTransportError,
    bind_default_backup_manager,
    derive_backup_fernet,
    notify_persistent_write,
)
from memory.persistence import PersistenceStore  # noqa: E402


class InMemoryPrivateBucket:
    """Thread-safe mock Private Supabase Storage bucket enforcing fixed-name rolling semantics."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.upload_calls: list[str] = []
        self.fail_downloads: bool = False
        self.fail_uploads: int = 0

    def object_exists(self, object_name: str) -> bool:
        if self.fail_downloads:
            raise BackupTransportError("Simulated Supabase network failure")
        return object_name in self.objects

    def download_bytes(self, object_name: str) -> bytes:
        if self.fail_downloads:
            raise BackupTransportError("Simulated Supabase network failure")
        if object_name not in self.objects:
            raise BackupNotFoundError(f"Object {object_name} not found")
        return self.objects[object_name]

    def upload_bytes(self, object_name: str, data: bytes) -> None:
        self.upload_calls.append(object_name)
        if self.fail_uploads > 0:
            self.fail_uploads -= 1
            raise BackupTransportError("Simulated transient Supabase upload timeout")
        self.objects[object_name] = bytes(data)


def _seed_workspace(root: Path, audit_file: Path) -> dict[str, str]:
    """Populate realistic F.R.I.D.A.Y. stateful databases, FTS5 index, vault, configs, session, and secrets."""
    (root / "memory").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "core").mkdir(parents=True, exist_ok=True)
    audit_file.parent.mkdir(parents=True, exist_ok=True)

    # 1. persistence.db
    store = PersistenceStore(db_path=root / "memory" / "persistence.db")
    store.upsert_master_rule("rule_1", "Always greet respectfully", scope="global", created_by="MASTER")

    # 2. tasks.db
    c = sqlite3.connect(root / "config" / "tasks.db")
    try:
        c.execute("CREATE TABLE IF NOT EXISTS tasks_db (task_id TEXT PRIMARY KEY, task_description TEXT, is_completed INTEGER)")
        c.execute("INSERT INTO tasks_db VALUES ('t1', 'Check lecture notes', 0)")
        c.commit()
    finally:
        c.close()

    # 3. long_term.db in WAL mode with FTS5 virtual table + active uncommitted-checkpoint data
    lt_conn = sqlite3.connect(root / "memory" / "long_term.db", isolation_level=None)
    lt_conn.execute("PRAGMA journal_mode=WAL")
    lt_conn.execute("CREATE TABLE IF NOT EXISTS memories (id INTEGER PRIMARY KEY, body TEXT)")
    lt_conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts5 USING fts5(body)")
    lt_conn.execute("INSERT INTO memories VALUES (1, 'Kaveen studies computer science at university')")
    lt_conn.execute("INSERT INTO memory_fts5 VALUES ('Kaveen studies computer science at university')")

    # Keep WAL connection open during snapshot to test active WAL hot backup!
    # 4. Vault .vault.enc + excluded .agent_vault.key
    vault = EncryptedCredentialVault(
        store=store,
        vault_dir=root / "agent_storage" / "vault",
        key_file=root / "config" / ".agent_vault.key",
    )
    cred = vault.register_credential(
        agent_id="agt_123",
        tenant_id="master_default",
        provider="moodle",
        site_url="https://lms.example.edu",
        username="kaveen",
        secret_payload={"password": "VaultSecret!888"},
    )

    # 5. JSON configs, succession state, Telethon .session, security audit log
    (root / "config" / "api_keys.json").write_text(json.dumps({"gemini_api_key": "fake-key-value"}), encoding="utf-8")
    (root / "config" / "google_token.json").write_text(json.dumps({"refresh_token": "oauth-refresh"}), encoding="utf-8")
    (root / "config" / "master_auth.json").write_text(json.dumps({"version": 1, "hash": "pbkdf2"}), encoding="utf-8")
    (root / "memory" / "succession_state.json").write_text(json.dumps({"phase": "ACTIVE", "version": 1}), encoding="utf-8")
    s_conn = sqlite3.connect(root / "config" / "friday_user_voice.session")
    try:
        s_conn.execute("CREATE TABLE IF NOT EXISTS sessions (dc_id INTEGER PRIMARY KEY, auth_key BLOB)")
        s_conn.execute("INSERT INTO sessions VALUES (2, X'DEADBEEF')")
        s_conn.commit()
    finally:
        s_conn.close()
    audit_file.write_text('{"event":"startup","status":"ok"}\n', encoding="utf-8")

    # 6. Excluded files that MUST NEVER be backed up
    (root / ".env").write_text("MASTER_VAULT_KEY=top-secret\nSUPABASE_SERVICE_ROLE_KEY=srk-secret\n", encoding="utf-8")
    (root / ".env.production").write_text("SECRET=1\n", encoding="utf-8")
    (root / "config" / "speaker_token.key").write_text("speaker-key", encoding="utf-8")
    (root / "memory" / "tool_manifest.json").write_text("{}", encoding="utf-8")
    (root / "memory" / "long_term.rolling-1.sqlite3.bak").write_text("oldbak", encoding="utf-8")

    lt_conn.close()
    store.close()
    return {"cred_id": cred["cred_id"]}


def _make_mgr(root: Path, audit_file: Path, bucket: InMemoryPrivateBucket, key: str = "SuperStrongMasterVaultKey#2026") -> BackupManager:
    return BackupManager(
        project_root=root,
        config_root=root / "config",
        state_root=root / "memory",
        audit_log_path=audit_file,
        master_vault_key=key,
        storage_adapter=bucket,
        debounce_seconds=0.05,
    )


def test_sqlite_hot_backup_wal_fts5_integrity_and_exclusions(tmp_path: Path):
    """Covers scenarios 1, 2, 3, 4, 5, 6, 14, 15, 16."""
    ws = tmp_path / "ws"
    audit_file = tmp_path / "ext_audit" / "audit_log.jsonl"
    _seed_workspace(ws, audit_file)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit_file, bucket)

    # Hold active WAL writer open while running hot backup
    wal_conn = sqlite3.connect(ws / "memory" / "long_term.db", isolation_level=None)
    wal_conn.execute("INSERT INTO memory_fts5 VALUES ('Robotics telemetry calibration active')")
    try:
        enc_bytes, manifest = mgr.build_encrypted_archive()
    finally:
        wal_conn.close()

    assert manifest["sqlite_integrity"]["memory/persistence.db"] == "ok"
    assert manifest["sqlite_integrity"]["config/tasks.db"] == "ok"
    assert manifest["sqlite_integrity"]["memory/long_term.db"] == "ok"
    assert manifest["sqlite_integrity"]["config/friday_user_voice.session"] == "ok"

    archived_paths = {f["path"] for f in manifest["files"]}
    # Must include persistent state + vault + configs + session + audit ledger
    assert {
        "memory/persistence.db",
        "config/tasks.db",
        "memory/long_term.db",
        "config/api_keys.json",
        "config/google_token.json",
        "config/master_auth.json",
        "memory/succession_state.json",
        "config/friday_user_voice.session",
        "security_audit/audit_log.jsonl",
    }.issubset(archived_paths)
    assert any(p.endswith(".vault.enc") for p in archived_paths)

    # Mandatory exclusions: .env, vault keys, speaker keys, tool_manifest, .bak
    assert ".env" not in archived_paths
    assert ".env.production" not in archived_paths
    assert "config/.agent_vault.key" not in archived_paths
    assert "config/speaker_token.key" not in archived_paths
    assert "memory/tool_manifest.json" not in archived_paths
    assert "memory/long_term.rolling-1.sqlite3.bak" not in archived_paths

    # Encrypted wire bytes cannot be opened as raw ZIP & do not contain plaintext secrets
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(enc_bytes))
    assert b"top-secret" not in enc_bytes
    assert b"srk-secret" not in enc_bytes
    assert b"fake-key-value" not in enc_bytes

    # Diagnostics never expose secret keys
    diag_txt = json.dumps(mgr.get_diagnostics())
    assert "SuperStrongMasterVaultKey" not in diag_txt
    assert "srk-secret" not in diag_txt

    # Wrong MASTER_VAULT_KEY fails decryption
    bad_mgr = _make_mgr(ws, audit_file, bucket, key="WrongKey")
    with pytest.raises(BackupIntegrityError):
        bad_mgr.decrypt_and_validate_archive(enc_bytes)

    # Missing MASTER_VAULT_KEY fails closed before creating unencrypted archive
    nokey_mgr = _make_mgr(ws, audit_file, bucket, key="")
    with pytest.raises(BackupKeyMissingError):
        nokey_mgr.build_encrypted_archive()


def test_first_deployment_missing_backups_and_restore_latest(tmp_path: Path):
    """Covers scenarios 4 (FTS5 after restore), 7, 8, and 22 (Render restart recovery simulation)."""
    ws_a = tmp_path / "render_container_a"
    audit_a = tmp_path / "ext_audit_a" / "audit_log.jsonl"
    ids = _seed_workspace(ws_a, audit_a)
    bucket = InMemoryPrivateBucket()

    # Fresh container B checks empty bucket -> FIRST_DEPLOY_CLEAN
    ws_b = tmp_path / "render_container_b"
    audit_b = tmp_path / "ext_audit_b" / "audit_log.jsonl"
    mgr_b_empty = _make_mgr(ws_b, audit_b, bucket)
    st_first = mgr_b_empty.restore_from_supabase()
    assert st_first.restore_status == "FIRST_DEPLOY_CLEAN"
    assert st_first.restore_failed is False
    assert st_first.uploads_blocked is False

    # Container A backs up to bucket
    mgr_a = _make_mgr(ws_a, audit_a, bucket)
    assert mgr_a.restore_from_supabase().restore_status == "FIRST_DEPLOY_CLEAN"
    assert mgr_a.run_backup_now(reason="test_initial") is True
    assert BACKUP_LATEST_OBJECT in bucket.objects

    # Container B simulates cold start restore onto blank ephemeral filesystem
    mgr_b = _make_mgr(ws_b, audit_b, bucket)
    st_restored = mgr_b.restore_from_supabase()
    assert st_restored.restore_status == "RESTORED_LATEST"
    assert st_restored.restore_failed is False

    # Verify restored SQLite persistence.db rules, FTS5 search, Telethon session, Vault, JSON & audit log
    restored_store = PersistenceStore(db_path=ws_b / "memory" / "persistence.db")
    assert any(r["rule_text"] == "Always greet respectfully" for r in restored_store.list_master_rules())

    with sqlite3.connect(ws_b / "memory" / "long_term.db") as c:
        hits = c.execute("SELECT body FROM memory_fts5 WHERE memory_fts5 MATCH 'university'").fetchall()
        assert len(hits) == 1

    assert json.loads((ws_b / "config" / "api_keys.json").read_text())["gemini_api_key"] == "fake-key-value"
    assert json.loads((ws_b / "memory" / "succession_state.json").read_text())["phase"] == "ACTIVE"
    assert "startup" in audit_b.read_text()

    # Copy container A's local agent vault key env (same secret env on Render) to decrypt restored vault
    vault_b = EncryptedCredentialVault(
        store=restored_store,
        vault_dir=ws_b / "agent_storage" / "vault",
        key_file=ws_a / "config" / ".agent_vault.key",
    )
    leased = vault_b.lease_credential(agent_id="agt_123", tenant_id="master_default", cred_id=ids["cred_id"])
    assert leased["secret"]["password"] == "VaultSecret!888"


def test_corrupted_latest_fallback_both_corrupted_network_error_and_upload_guard(tmp_path: Path):
    """Covers scenarios 9, 10, 11, 12, 17, 18."""
    ws = tmp_path / "ws"
    audit = tmp_path / "ext" / "audit_log.jsonl"
    _seed_workspace(ws, audit)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit, bucket)

    # First backup -> backup_latest.zip
    assert mgr.restore_from_supabase().restore_status == "FIRST_DEPLOY_CLEAN"
    assert mgr.run_backup_now(reason="b1") is True
    # Modify data slightly -> second backup moves b1 into backup_previous.zip and b2 into backup_latest.zip
    (ws / "config" / "holo_ui.json").write_text('{"theme":"cyan"}', encoding="utf-8")
    assert mgr.run_backup_now(reason="b2") is True
    assert set(bucket.objects.keys()) == {BACKUP_LATEST_OBJECT, BACKUP_PREVIOUS_OBJECT}

    # Scenario 9: Corrupt backup_latest.zip -> restores cleanly from backup_previous.zip
    bucket.objects[BACKUP_LATEST_OBJECT] = b"CORRUPTED_BYTES"
    ws_rec = tmp_path / "ws_rec"
    audit_rec = tmp_path / "ext_rec" / "audit_log.jsonl"
    mgr_rec = _make_mgr(ws_rec, audit_rec, bucket)
    st = mgr_rec.restore_from_supabase()
    assert st.restore_status == "RESTORED_PREVIOUS_FALLBACK"
    assert st.restore_failed is False
    assert (ws_rec / "config" / "api_keys.json").exists()

    # Scenario 10 & 12: Corrupt BOTH backups -> restore_failed=True, uploads blocked!
    bucket.objects[BACKUP_PREVIOUS_OBJECT] = b"ALSO_CORRUPT"
    mgr_both_bad = _make_mgr(tmp_path / "ws_bad", tmp_path / "ext_bad" / "audit_log.jsonl", bucket)
    st2 = mgr_both_bad.restore_from_supabase()
    assert st2.restore_status == "FAILED_CORRUPTED"
    assert st2.restore_failed is True
    assert st2.uploads_blocked is True
    assert mgr_both_bad.run_backup_now(reason="blocked_attempt") is False
    assert asyncio.run(mgr_both_bad.shutdown()) is False

    # Scenario 11 & 12: Network failure -> restore_failed=True, uploads blocked!
    bucket.fail_downloads = True
    mgr_net = _make_mgr(tmp_path / "ws_net", tmp_path / "ext_net" / "audit_log.jsonl", bucket)
    st3 = mgr_net.restore_from_supabase()
    assert st3.restore_status == "FAILED_NETWORK_OR_AUTH"
    assert st3.restore_failed is True
    assert st3.uploads_blocked is True
    assert mgr_net.run_backup_now(reason="blocked_net") is False

    # Scenario 18: Upload failure preserves existing valid archive & retries cleanly
    bucket.fail_downloads = False
    _seed_workspace(tmp_path / "ws_retry", tmp_path / "ext_retry" / "audit_log.jsonl")
    bucket2 = InMemoryPrivateBucket()
    mgr_retry = _make_mgr(tmp_path / "ws_retry", tmp_path / "ext_retry" / "audit_log.jsonl", bucket2)
    assert mgr_retry.restore_from_supabase().restore_status == "FIRST_DEPLOY_CLEAN"
    assert mgr_retry.run_backup_now(reason="seed") is True
    seed_latest = bucket2.objects[BACKUP_LATEST_OBJECT]
    bucket2.fail_uploads = 5  # fail all retries on new upload (after promotion attempt)
    assert mgr_retry.run_backup_now(reason="fail_upload", max_retries=2) is False
    assert bucket2.objects[BACKUP_LATEST_OBJECT] == seed_latest


def test_zip_manifest_checksum_and_path_traversal_rejection(tmp_path: Path):
    """Covers scenarios 5, 13."""
    ws = tmp_path / "ws"
    audit = tmp_path / "ext" / "audit_log.jsonl"
    _seed_workspace(ws, audit)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit, bucket)
    fernet = derive_backup_fernet("SuperStrongMasterVaultKey#2026")

    # Helper to build crafted malicious encrypted ZIP
    def _pack_encrypted(files: dict[str, bytes], manifest: dict) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            for k, v in files.items():
                zf.writestr(k, v)
        return fernet.encrypt(buf.getvalue())

    # 1. Path traversal attempt MUST be rejected
    evil_bytes = _pack_encrypted(
        {"../../outside.txt": b"pwned"},
        {
            "backup_format_version": 1,
            "files": [{"path": "../../outside.txt", "size": 5, "sha256": "x", "category": "config_json"}],
        },
    )
    with pytest.raises(BackupIntegrityError, match="Forbidden path"):
        mgr.decrypt_and_validate_archive(evil_bytes)

    # 2. Protected core security file overwrite attempt MUST be rejected
    sec_bytes = _pack_encrypted(
        {"core/security.py": b"bad"},
        {
            "backup_format_version": 1,
            "files": [{"path": "core/security.py", "size": 3, "sha256": "x", "category": "config_json"}],
        },
    )
    with pytest.raises(BackupIntegrityError, match="Forbidden path"):
        mgr.decrypt_and_validate_archive(sec_bytes)

    # 3. Checksum tamper attempt MUST be rejected
    tampered = _pack_encrypted(
        {"config/api_keys.json": b"{}"},
        {
            "backup_format_version": 1,
            "files": [{"path": "config/api_keys.json", "size": 2, "sha256": "0" * 64, "category": "config_json"}],
        },
    )
    with pytest.raises(BackupIntegrityError, match="Checksum mismatch"):
        mgr.decrypt_and_validate_archive(tampered)


def test_concurrency_instant_triggers_and_graceful_shutdown(tmp_path: Path):
    """Covers scenarios 19, 20, 21 plus /health non-sensitive diagnostics."""
    ws = tmp_path / "ws"
    audit = tmp_path / "ext" / "audit_log.jsonl"
    _seed_workspace(ws, audit)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit, bucket)

    # Scenario 19: Concurrent backup invocations serialize cleanly under lock
    assert mgr.restore_from_supabase().restore_status == "FIRST_DEPLOY_CLEAN"
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: mgr.run_backup_now(reason=f"concurrent_{i}"), range(4)))
    assert all(results)
    assert BACKUP_LATEST_OBJECT in bucket.objects

    # Scenario 20 & 21: Debounced instant trigger from Vault + Graceful Shutdown backup
    async def _async_flow():
        loop = asyncio.get_running_loop()
        mgr.bind_loop(loop)
        bind_default_backup_manager(mgr)
        try:
            prev_uploads = len(bucket.upload_calls)
            store = PersistenceStore(db_path=ws / "memory" / "persistence.db")
            vault = EncryptedCredentialVault(
                store=store,
                vault_dir=ws / "agent_storage" / "vault",
                key_file=ws / "config" / ".agent_vault.key",
            )
            # Trigger multiple rapid writes -> debounced into 1 upload
            vault.register_credential(
                agent_id="agt_fast",
                tenant_id="master_default",
                provider="p1",
                username="u1",
                secret_payload={"password": "pw1"},
            )
            notify_persistent_write("rapid_cfg_1")
            notify_persistent_write("rapid_cfg_2")
            for _ in range(40):
                if len(bucket.upload_calls) > prev_uploads:
                    break
                await asyncio.sleep(0.05)
            assert len(bucket.upload_calls) > prev_uploads

            # Scenario 21: Final graceful shutdown backup completes cleanly
            assert await mgr.shutdown(timeout_seconds=5.0) is True
        finally:
            bind_default_backup_manager(None)

    asyncio.run(_async_flow())

    # /health endpoint diagnostics remain backward-compatible and expose no secrets
    from app import main as app_main

    async def _check_health():
        app_main.app.state.backup_manager = mgr
        transport = httpx.ASGITransport(app=app_main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.get("/health")
            assert res.status_code == 200
            data = res.json()
            assert data["status"] == "ok"
            assert data["backup"]["bucket"] == "jarvis-backups"
            assert "SuperStrongMasterVaultKey" not in json.dumps(data)

    asyncio.run(_check_health())


def test_local_newer_storage_preserved_and_corrupt_local_restored(tmp_path: Path):
    """Verify valid newer local DBs are preserved, while corrupt local DBs auto-restore from cloud."""
    import os
    import time

    ws = tmp_path / "ws_local"
    audit = tmp_path / "ext_local" / "audit_log.jsonl"
    _seed_workspace(ws, audit)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit, bucket)

    assert mgr.restore_from_supabase().restore_status == "FIRST_DEPLOY_CLEAN"
    assert mgr.run_backup_now(reason="initial_cloud") is True

    # Add newer rule locally and ensure mtime is clearly newer (+10s) than cloud manifest
    store = PersistenceStore(db_path=ws / "memory" / "persistence.db")
    store.upsert_master_rule("rule_local_new", "Newer offline local rule", scope="global", created_by="MASTER")
    future_ts = time.time() + 10.0
    for rel in ("memory/persistence.db", "config/tasks.db", "memory/long_term.db"):
        p = ws / rel
        os.utime(p, (future_ts, future_ts))

    st_preserved = mgr.restore_from_supabase()
    assert st_preserved.restore_status == "LOCAL_STATE_NEWER_PRESERVED"
    assert st_preserved.restore_failed is False
    assert any(r["rule_text"] == "Newer offline local rule" for r in store.list_master_rules())
    store.close()

    # If local persistence.db becomes corrupted before restart, cloud restore automatically heals it
    (ws / "memory" / "persistence.db").write_bytes(b"NOT_A_VALID_SQLITE_DB")
    st_healed = mgr.restore_from_supabase()
    assert st_healed.restore_status == "RESTORED_LATEST"
    healed_store = PersistenceStore(db_path=ws / "memory" / "persistence.db")
    try:
        assert any(r["rule_text"] == "Always greet respectfully" for r in healed_store.list_master_rules())
    finally:
        healed_store.close()


def test_audit_key_derivation_and_corrupt_ledger_auto_recovery(tmp_path: Path, monkeypatch):
    """
    Verify deterministic audit HMAC key derivation from MASTER_VAULT_KEY, fallback when unset,
    and automatic archival/reset instead of RuntimeError/503 when an old ledger mismatches.
    """
    from core import security

    audit_dir = tmp_path / "sec_state"
    monkeypatch.setattr(security, "_AUDIT_STATE_DIR", audit_dir)
    monkeypatch.setattr(security, "LOG_DIR", audit_dir)
    monkeypatch.setattr(security, "LOG_FILE", audit_dir / "audit_log.jsonl")
    monkeypatch.setattr(security, "_AUDIT_KEY_FILE", audit_dir / "audit_hmac.key")
    monkeypatch.setattr(security, "_AUDIT_CHECKPOINT_FILE", audit_dir / "audit_checkpoint.json")
    monkeypatch.setattr(security, "_storage_migration_done", True)
    security.reset_audit_cache()

    try:
        # 1. With MASTER_VAULT_KEY set, key is deterministic and independent of disk key file
        monkeypatch.setenv("MASTER_VAULT_KEY", "RenderPersistentMasterKey!")
        k1 = security._audit_key()
        security.reset_audit_cache()
        k2 = security._audit_key()
        assert k1 == k2
        assert len(k1) == 32
        assert not (audit_dir / "audit_hmac.key").exists()

        # 2. Seed an old audit log + checkpoint signed with a DIFFERENT random container key
        monkeypatch.delenv("MASTER_VAULT_KEY", raising=False)
        security.reset_audit_cache()
        old_key = security._audit_key()
        assert old_key != k1
        assert (audit_dir / "audit_hmac.key").is_file()
        security.audit("master_auth", "master_verify", "SAFE", "ran", "legacy entry")
        assert (audit_dir / "audit_log.jsonl").is_file()

        # Simulate container restart with MASTER_VAULT_KEY now active
        monkeypatch.setenv("MASTER_VAULT_KEY", "RenderPersistentMasterKey!")
        security.reset_audit_cache()
        intact_before, _ = security.verify_log()
        assert intact_before is False

        # Appending a new audit event must recover cleanly instead of raising RuntimeError
        security.audit("master_auth", "master_verify", "SAFE", "ran", "post-restart verify")
        corrupt_archives = list(audit_dir.glob("audit_log.corrupt.*.jsonl"))
        assert len(corrupt_archives) == 1
        assert "legacy entry" in corrupt_archives[0].read_text(encoding="utf-8")

        intact_after, _ = security.verify_log()
        assert intact_after is True
        fresh_lines = (audit_dir / "audit_log.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(fresh_lines) == 1
        assert "post-restart verify" in fresh_lines[0]
    finally:
        security.reset_audit_cache()


def test_backup_and_restore_includes_audit_key_and_checkpoint_safely(tmp_path: Path):
    """
    Verify audit_hmac.key and audit_checkpoint.json travel safely with audit_log.jsonl
    while other .key secrets remain strictly excluded.
    """
    from app.backup_manager import _is_forbidden_relpath

    ws = tmp_path / "ws_audit"
    audit_dir = tmp_path / "ext_audit_bundle"
    audit_file = audit_dir / "audit_log.jsonl"
    _seed_workspace(ws, audit_file)
    (audit_dir / "audit_hmac.key").write_text("00" * 32, encoding="ascii")
    (audit_dir / "audit_checkpoint.json").write_text('{"version":1}', encoding="utf-8")

    # Forbidden check blocks arbitrary .key files while permitting only the exact audit key/checkpoint
    assert _is_forbidden_relpath("security_audit/audit_hmac.key") is False
    assert _is_forbidden_relpath("security_audit/audit_checkpoint.json") is False
    assert _is_forbidden_relpath("config/.agent_vault.key") is True
    assert _is_forbidden_relpath("config/speaker_token.key") is True
    assert _is_forbidden_relpath("security_audit/other.key") is True

    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit_file, bucket)
    assert mgr.restore_from_supabase().restore_status == "FIRST_DEPLOY_CLEAN"
    enc_bytes, manifest = mgr.build_encrypted_archive()
    archived_paths = {f["path"] for f in manifest["files"]}
    assert {
        "security_audit/audit_log.jsonl",
        "security_audit/audit_hmac.key",
        "security_audit/audit_checkpoint.json",
    }.issubset(archived_paths)

    assert mgr.run_backup_now(reason="audit_bundle") is True

    # Restore into fresh directories
    ws_clean = tmp_path / "ws_clean"
    audit_clean_dir = tmp_path / "ext_clean_audit"
    audit_clean = audit_clean_dir / "audit_log.jsonl"
    mgr_clean = _make_mgr(ws_clean, audit_clean, bucket)
    st = mgr_clean.restore_from_supabase()
    assert st.restore_status == "RESTORED_LATEST"
    assert audit_clean.is_file()
    assert (audit_clean_dir / "audit_hmac.key").read_text(encoding="ascii") == "00" * 32
    assert (audit_clean_dir / "audit_checkpoint.json").read_text(encoding="utf-8") == '{"version":1}'


def test_periodic_backup_interval_default_env_override_and_startup_log(
    tmp_path: Path, monkeypatch, caplog
):
    """
    Verify periodic backup interval defaults to 14400s (4h), supports SUPABASE_BACKUP_INTERVAL_SECONDS
    override, falls back on invalid values, and logs the configured interval on startup.
    """
    import logging
    from app.backup_manager import (
        BACKUP_INTERVAL_SECONDS,
        format_interval_label,
        resolve_backup_interval_seconds,
    )

    assert BACKUP_INTERVAL_SECONDS == 14400
    monkeypatch.delenv("SUPABASE_BACKUP_INTERVAL_SECONDS", raising=False)
    assert resolve_backup_interval_seconds() == 14400.0
    assert format_interval_label(14400.0) == "4h / 14400s"

    monkeypatch.setenv("SUPABASE_BACKUP_INTERVAL_SECONDS", "3600")
    assert resolve_backup_interval_seconds() == 3600.0
    assert format_interval_label(3600.0) == "1h / 3600s"

    monkeypatch.setenv("SUPABASE_BACKUP_INTERVAL_SECONDS", "-5")
    assert resolve_backup_interval_seconds() == 14400.0

    monkeypatch.setenv("SUPABASE_BACKUP_INTERVAL_SECONDS", "not-a-number")
    assert resolve_backup_interval_seconds() == 14400.0

    monkeypatch.delenv("SUPABASE_BACKUP_INTERVAL_SECONDS", raising=False)
    ws = tmp_path / "ws_periodic"
    audit = tmp_path / "ext_periodic" / "audit_log.jsonl"
    _seed_workspace(ws, audit)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit, bucket)
    assert mgr.periodic_interval_seconds == 14400.0
    assert mgr.get_diagnostics()["periodic_interval_seconds"] == 14400.0

    async def _check_loop_startup_log():
        with caplog.at_level(logging.INFO, logger="friday.backup"):
            task = asyncio.create_task(mgr.periodic_loop())
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_check_loop_startup_log())
    assert any("every 4h / 14400s" in rec.message for rec in caplog.records)

    caplog.clear()
    monkeypatch.setenv("SUPABASE_BACKUP_INTERVAL_SECONDS", "1800")

    async def _check_env_override_log():
        with caplog.at_level(logging.INFO, logger="friday.backup"):
            task = asyncio.create_task(mgr.periodic_loop())
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_check_env_override_log())
    assert mgr.periodic_interval_seconds == 1800.0
    assert any("every 30m / 1800s" in rec.message for rec in caplog.records)


def test_unverified_restore_state_cannot_upload_or_schedule_periodic_backup(tmp_path: Path, caplog):
    import logging

    ws = tmp_path / "ws_unverified"
    audit = tmp_path / "ext_unverified" / "audit_log.jsonl"
    _seed_workspace(ws, audit)
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit, bucket)

    assert mgr.run_backup_now(reason="before_restore") is False
    assert bucket.upload_calls == []

    async def _check_blocked_loop():
        with caplog.at_level(logging.WARNING, logger="friday.backup"):
            task = asyncio.create_task(mgr.periodic_loop(interval_seconds=3600))
            await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(_check_blocked_loop())
    assert any("idle" in rec.message and "uploads remain blocked" in rec.message for rec in caplog.records)
    assert bucket.upload_calls == []


def test_memory_audit_key_backup_heal_and_succession_heartbeat_no_backup_spam(
    tmp_path: Path, monkeypatch
):
    """
    Verify:
    1. BackupManager safely includes config/memory_audit.key and config/memory_audit.anchor.
    2. heal_legacy_audit_mismatch_on_startup() repairs a key-mismatched memory audit chain.
    3. SuccessionManager.heartbeat() does not trigger backup uploads on every message turn.
    """
    from app.backup_manager import _is_forbidden_relpath
    from app.succession import SuccessionManager
    from memory import memory_audit, memory_manager as mm

    # 1. Forbidden path rules keep arbitrary .key blocked while allowing memory_audit key/anchor
    assert _is_forbidden_relpath("config/memory_audit.key") is False
    assert _is_forbidden_relpath("config/memory_audit.anchor") is False
    assert _is_forbidden_relpath("config/random_secret.key") is True

    # 2. Seed an isolated memory DB, sign an event with an OLD random key, then lose/replace the key
    base_dir = tmp_path / "mem_ws"
    (base_dir / "config").mkdir(parents=True, exist_ok=True)
    mem_path = base_dir / "memory" / "long_term.json"
    mem_path.parent.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(mm, "BASE_DIR", base_dir)
    monkeypatch.setattr(mm, "MEMORY_PATH", mem_path)
    monkeypatch.setenv("MASTER_VAULT_KEY", "PersistentRenderMasterKey!")

    old_key = b"Z" * 32
    key_path = base_dir / "config" / "memory_audit.key"
    key_path.write_bytes(old_key)
    mem = mm._empty_memory()
    mm._append_audit(mem, "mem-old", "create", "system", "legacy entry")
    mm.save_memory(mem)
    assert memory_audit.verify_chain()["valid"] is True

    # Simulate container restore where memory_audit.key was lost/rotated
    key_path.unlink()
    assert memory_audit.verify_chain()["valid"] is False

    # Startup healing must recover cleanly so subsequent save_memory() works
    assert memory_audit.heal_legacy_audit_mismatch_on_startup() is True
    assert memory_audit.verify_chain()["valid"] is True

    loaded = mm.load_memory()
    loaded["family_shared_history"] = [{"speaker": "Kaveen (MASTER)", "text": "Hello"}]
    mm.save_memory(loaded)
    assert memory_audit.verify_chain()["valid"] is True

    # Verify backup archive preserves config/memory_audit.key & config/memory_audit.anchor
    ws = tmp_path / "ws_mem_bk"
    audit_file = tmp_path / "ext_mem_bk" / "audit_log.jsonl"
    _seed_workspace(ws, audit_file)
    (ws / "config" / "memory_audit.key").write_bytes(key_path.read_bytes())
    (ws / "config" / "memory_audit.anchor").write_text(
        (base_dir / "config" / "memory_audit.anchor").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    bucket = InMemoryPrivateBucket()
    mgr = _make_mgr(ws, audit_file, bucket)
    _, manifest = mgr.build_encrypted_archive()
    archived_paths = {f["path"] for f in manifest["files"]}
    assert "config/memory_audit.key" in archived_paths
    assert "config/memory_audit.anchor" in archived_paths

    # 3. Succession heartbeat must NOT call notify_persistent_write
    succ = SuccessionManager(path=tmp_path / "succ" / "succession_state.json")
    calls: list[str] = []
    monkeypatch.setattr("app.backup_manager.notify_persistent_write", lambda reason="write": calls.append(reason))
    succ.heartbeat("MASTER", "master_owner")
    assert calls == []
    succ.enroll_emergency_credential("BROTHER", "brother_1", "StrongEmergencyPassphrase123!")
    assert calls == ["succession_state"]
