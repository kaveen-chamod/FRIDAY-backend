from __future__ import annotations

import asyncio
import hashlib
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from app import access_control
from app.agent import FridayAgent
from app.telegram_bot import TelegramBotService
from core import security


_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_EXPECTED_HASHES = {
    "core/security.py": "F7D1032C491EB127939F4D19FF312A17D9116D0832798D098CC544A320039FA6",
    "core/confirm.py": "2A6536E090F3E2B1954C4E2047F758B58E3FAA9A15F6DBFBEC15A68F49A7D97E",
    "core/path_guard.py": "8C2E095990460EE95D23B80A82981B9A4ED364F8CC0F76B043F7577EBE698FE1",
    "core/sandbox.py": "CB54863644E31C44C917164EAE9B577C0A03C6F4119CD656B52F3FAE3AF2E3EA",
}


def _create_mock_agent() -> FridayAgent:
    agent = FridayAgent.__new__(FridayAgent)
    agent._session_locks = {}
    agent._speaker_signing_secret = "test-secret"
    agent.succession = MagicMock()
    agent.bridge = MagicMock()
    agent.voice_profiles = MagicMock()
    agent.record_chat_turn = MagicMock()
    agent._has_tool_creation_intent = MagicMock(return_value=False)
    agent._transcribe_sync = MagicMock(return_value="Check perimeter")
    agent._synthesize_sync = MagicMock(return_value=(b"OGG_AUDIO", "audio/ogg"))
    agent._chat_sync = MagicMock(return_value="Perimeter secure.")
    agent._chat_sync_compat = lambda session_id, text, speaker_role="GUEST", speaker_name="Guest": agent._chat_sync(session_id, text, speaker_role=speaker_role, speaker_name=speaker_name)
    return agent


class TelegramIdentityAndSuccessionTests(unittest.IsolatedAsyncioTestCase):
    def test_immutable_core_files_sha256(self):
        """Verify that the 4 immutable security core files have not been modified."""
        for rel_path, expected_hash in _EXPECTED_HASHES.items():
            file_path = _PROJECT_ROOT / rel_path
            self.assertTrue(file_path.exists(), f"Missing file: {rel_path}")
            hasher = hashlib.sha256()
            hasher.update(file_path.read_bytes())
            actual_hash = hasher.hexdigest().upper()
            self.assertEqual(
                actual_hash,
                expected_hash,
                f"Immutable file {rel_path} SHA256 mismatch! Expected {expected_hash}, got {actual_hash}",
            )

    def test_telegram_owner_resolution_via_owner_env(self):
        """Owner ID from FRIDAY_TELEGRAM_OWNER_ID maps strictly to Master Owner (FATHER/Sir)."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "888888",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "888888,999999",
        }):
            identity = access_control.resolve_telegram_identity(888888)
            self.assertTrue(identity["is_owner"])
            self.assertEqual(identity["profile_id"], "master_owner")
            self.assertEqual(identity["name"], "Sir")
            self.assertEqual(identity["role"], "FATHER")
            self.assertEqual(identity["enrolled_role"], "MASTER")

    def test_production_requires_explicit_owner_id_and_rejects_silent_fallback(self):
        """In production, FRIDAY_TELEGRAM_OWNER_ID must be explicitly set; no silent assignment of first user."""
        with patch.dict(os.environ, {
            "FRIDAY_ENV": "production",
            "FRIDAY_TELEGRAM_OWNER_ID": "",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "777777,888888",
        }):
            owner_id = access_control.get_configured_telegram_owner_id()
            self.assertIsNone(owner_id, "In production, missing owner ID must return None and never fallback.")

            identity = access_control.resolve_telegram_identity(777777)
            self.assertFalse(identity["is_owner"])
            self.assertEqual(identity["role"], "GUEST")

    def test_owner_id_must_belong_to_allowed_list(self):
        """FRIDAY_TELEGRAM_OWNER_ID must be included in FRIDAY_TELEGRAM_ALLOWED_USER_IDS, else rejected."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "999999",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "111111,222222",
        }):
            owner_id = access_control.get_configured_telegram_owner_id()
            self.assertIsNone(owner_id, "Owner ID not present in allowed user list must be rejected.")

    def test_family_roles_mapping(self):
        """Allowed users can be assigned family roles via FRIDAY_TELEGRAM_FAMILY_ROLES; MASTER is forbidden."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002,3003,4004,5005",
            "FRIDAY_TELEGRAM_FAMILY_ROLES": json.dumps({
                "2002": "MOTHER",
                "3003": "BROTHER",
                "5005": "MASTER"  # Must be ignored/forbidden
            }),
        }):
            # Owner
            owner_ident = access_control.resolve_telegram_identity(1001)
            self.assertTrue(owner_ident["is_owner"])
            self.assertEqual(owner_ident["role"], "FATHER")

            # MOTHER
            mother_ident = access_control.resolve_telegram_identity(2002)
            self.assertFalse(mother_ident["is_owner"])
            self.assertEqual(mother_ident["role"], "MOTHER")
            self.assertEqual(mother_ident["name"], "Madam")

            # BROTHER
            brother_ident = access_control.resolve_telegram_identity(3003)
            self.assertFalse(brother_ident["is_owner"])
            self.assertEqual(brother_ident["role"], "BROTHER")
            self.assertEqual(brother_ident["name"], "Brother")

            # GUEST (no family role mapping)
            guest_ident = access_control.resolve_telegram_identity(4004)
            self.assertFalse(guest_ident["is_owner"])
            self.assertEqual(guest_ident["role"], "GUEST")

            # Unauthorized attempt to assign MASTER statically
            fake_master = access_control.resolve_telegram_identity(5005)
            self.assertNotEqual(fake_master["role"], "MASTER")
            self.assertEqual(fake_master["role"], "GUEST")

    def test_spoofed_username_or_display_name_never_grants_owner_identity(self):
        """Usernames, display names, or spoofed claims must NEVER grant owner identity."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "12345",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "12345,67890",
        }):
            # User 67890 claims to be "Father" or "Sir"
            identity = access_control.resolve_telegram_identity(67890)
            self.assertFalse(identity["is_owner"])
            self.assertEqual(identity["role"], "GUEST")
            self.assertEqual(identity["name"], "Guest")

            # Non-numeric or missing ID
            invalid_identity = access_control.resolve_telegram_identity(None)
            self.assertFalse(invalid_identity["is_owner"])
            self.assertEqual(invalid_identity["role"], "GUEST")

    async def test_telegram_start_command_differentiates_owner_vs_guest(self):
        """Owner receives 'Greetings, Sir.', non-owner receives standard assistant greeting."""
        mock_agent = MagicMock()
        service = TelegramBotService(mock_agent)
        service._allowed_user_ids = frozenset({1001, 2002})

        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
        }):
            # 1. Owner start
            owner_msg = MagicMock(reply_text=AsyncMock())
            owner_update = SimpleNamespace(
                update_id=1,
                effective_user=SimpleNamespace(id=1001),
                effective_chat=SimpleNamespace(id=1001, type="private"),
                effective_message=owner_msg,
            )
            await service._handle_start_update(owner_update)
            owner_msg.reply_text.assert_awaited_once_with(
                "Greetings, Sir. F.R.I.D.A.Y. is online and at your service."
            )

            # 2. Non-owner start
            guest_msg = MagicMock(reply_text=AsyncMock())
            guest_update = SimpleNamespace(
                update_id=2,
                effective_user=SimpleNamespace(id=2002),
                effective_chat=SimpleNamespace(id=2002, type="private"),
                effective_message=guest_msg,
            )
            await service._handle_start_update(guest_update)
            guest_msg.reply_text.assert_awaited_once_with(
                "F.R.I.D.A.Y. is online and ready to assist."
            )

    async def test_telegram_text_turn_never_sets_voice_verified(self):
        """Telegram text turn must strictly set voice_verified=False, even for Owner."""
        turn_calls = []
        original_mark = security.mark_user_turn_started
        def mock_mark(voice_verified=False, **kwargs):
            turn_calls.append(voice_verified)
            return original_mark(voice_verified=voice_verified, **kwargs)

        with patch("core.security.mark_user_turn_started", side_effect=mock_mark), \
             patch.dict(os.environ, {
                 "FRIDAY_TELEGRAM_OWNER_ID": "1001",
                 "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
             }):
            agent = _create_mock_agent()
            agent._chat_sync = MagicMock(return_value="Understood, Sir.")

            owner_identity = access_control.resolve_telegram_identity(1001)
            response = await agent.chat_text(
                "Check perimeter status",
                session_id="telegram-1001",
                speaker_identity=owner_identity,
            )
            self.assertEqual(response, "Understood, Sir.")
            self.assertIn(False, turn_calls)
            self.assertNotIn(True, turn_calls, "Text turn should NEVER set voice_verified=True!")

    async def test_telegram_voice_turn_never_sets_voice_verified(self):
        """Telegram voice note turn must strictly keep voice_verified=False (channel='telegram')."""
        turn_calls = []
        original_mark = security.mark_user_turn_started
        def mock_mark(voice_verified=False, **kwargs):
            turn_calls.append(voice_verified)
            return original_mark(voice_verified=voice_verified, **kwargs)

        with patch("core.security.mark_user_turn_started", side_effect=mock_mark), \
             patch("app.voice.decode_to_pcm_wav", return_value=b"RIFF" + b"\x00" * 100), \
             patch.dict(os.environ, {
                 "FRIDAY_TELEGRAM_OWNER_ID": "1001",
                 "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
             }):
            agent = _create_mock_agent()

            owner_identity = access_control.resolve_telegram_identity(1001)
            result = await agent.chat_audio(
                b"FAKE_AUDIO_BYTES",
                "audio/ogg",
                session_id="telegram-1001",
                speaker_identity=owner_identity,
            )
            self.assertEqual(result["response"], "Perimeter secure.")
            self.assertIn(False, turn_calls)
            self.assertNotIn(True, turn_calls, "Telegram voice note should NEVER set voice_verified=True!")

    def test_telegram_owner_alone_cannot_run_dangerous_tools(self):
        """Owner role 'FATHER' can access parent tools but CANNOT access dangerous tools without Master Passphrase."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
        }):
            identity = access_control.resolve_telegram_identity(1001)
            self.assertEqual(identity["role"], "FATHER")

            # Enter request context as FATHER without Master Passphrase
            tokens = access_control.enter_request_context(identity["role"], None)
            try:
                # Allowed for parent (FATHER)
                self.assertTrue(access_control.role_for_tool("save_memory"))
                self.assertTrue(access_control.role_for_tool("reminder"))
                self.assertTrue(access_control.role_for_tool("weather_report"))

                # Dangerous tools requiring MASTER role
                self.assertFalse(access_control.role_for_tool("execute_command"))
                self.assertFalse(access_control.role_for_tool("delete_file"))
                self.assertFalse(access_control.role_for_tool("robotics_override"))
            finally:
                access_control.leave_request_context(tokens)

    async def test_master_passphrase_elevates_owner_to_master_role(self):
        """Providing valid Master Passphrase elevates the Telegram owner turn to MASTER role."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
        }), patch("app.access_control.verify_master_passphrase", return_value=True):
            agent = _create_mock_agent()
            
            recorded_roles = []
            def capture_chat(session_id, text, speaker_role="GUEST", speaker_name="Guest"):
                recorded_roles.append(speaker_role)
                return "Command executed."
            agent._chat_sync = capture_chat

            owner_identity = access_control.resolve_telegram_identity(1001)
            response = await agent.chat_text(
                "Deploy security perimeter master passphrase=CorrectHorseBattery99!",
                session_id="telegram-1001",
                speaker_identity=owner_identity,
            )
            self.assertEqual(response, "Command executed.")
            self.assertIn("MASTER", recorded_roles, "Turn should elevate to MASTER when owner provides valid passphrase.")

    async def test_guest_cannot_elevate_to_master_with_passphrase(self):
        """Non-owner guest CANNOT elevate to MASTER even if they enter a passphrase."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
        }), patch("app.access_control.verify_master_passphrase", return_value=True):
            agent = _create_mock_agent()

            recorded_roles = []
            def capture_chat(session_id, text, speaker_role="GUEST", speaker_name="Guest"):
                recorded_roles.append(speaker_role)
                return "Access denied."
            agent._chat_sync = capture_chat

            guest_identity = access_control.resolve_telegram_identity(2002)
            await agent.chat_text(
                "Override controls master passphrase=CorrectHorseBattery99!",
                session_id="telegram-2002",
                speaker_identity=guest_identity,
            )
            self.assertNotIn("MASTER", recorded_roles, "Guest should never elevate to MASTER.")
            self.assertIn("GUEST", recorded_roles)

    def test_webhook_and_polling_share_identical_authorization_logic(self):
        """Webhook updates and Polling updates use the exact same _is_authorized and resolution rules."""
        mock_agent = MagicMock()
        service = TelegramBotService(mock_agent)
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
        }):
            # Both owner and guest allowed
            owner_up = SimpleNamespace(
                effective_user=SimpleNamespace(id=1001),
                effective_chat=SimpleNamespace(id=1001, type="private"),
            )
            guest_up = SimpleNamespace(
                effective_user=SimpleNamespace(id=2002),
                effective_chat=SimpleNamespace(id=2002, type="private"),
            )
            unauth_up = SimpleNamespace(
                effective_user=SimpleNamespace(id=3003),
                effective_chat=SimpleNamespace(id=3003, type="private"),
            )
            group_up = SimpleNamespace(
                effective_user=SimpleNamespace(id=1001),
                effective_chat=SimpleNamespace(id=1001, type="group"),
            )

            self.assertTrue(service._is_authorized(owner_up))
            self.assertTrue(service._is_authorized(guest_up))
            self.assertFalse(service._is_authorized(unauth_up))
            self.assertFalse(service._is_authorized(group_up))

    def test_succession_status_enforces_403_for_unauthenticated_requests(self):
        """GET /api/succession/status must reject unauthenticated requests with 403 Forbidden."""
        from fastapi.testclient import TestClient
        from app import main

        mock_agent = _create_mock_agent()
        mock_succession = MagicMock()
        mock_succession.is_locked_down = MagicMock(return_value=False)
        mock_succession.status = MagicMock(return_value={"status": "NORMAL", "successors": []})

        prev_agent = getattr(main.app.state, "agent", None)
        prev_token = getattr(main.app.state, "api_token", None)
        prev_succession = getattr(main.app.state, "succession", None)

        main.app.state.agent = mock_agent
        main.app.state.api_token = main._API_TOKEN
        main.app.state.succession = mock_succession

        try:
            client = TestClient(main.app)
            
            # 1. Missing API token (401)
            resp1 = client.get("/api/succession/status")
            self.assertEqual(resp1.status_code, 401)

            # 2. Valid API token, but missing Master speaker token and passphrase (403)
            headers = {"Authorization": f"Bearer {main._API_TOKEN}"}
            resp2 = client.get("/api/succession/status", headers=headers)
            self.assertEqual(resp2.status_code, 403)
            self.assertIn("detail", resp2.json())
        finally:
            if prev_agent is None:
                if hasattr(main.app.state, "agent"):
                    delattr(main.app.state, "agent")
            else:
                main.app.state.agent = prev_agent

            if prev_token is None:
                if hasattr(main.app.state, "api_token"):
                    delattr(main.app.state, "api_token")
            else:
                main.app.state.api_token = prev_token

            if prev_succession is None:
                if hasattr(main.app.state, "succession"):
                    delattr(main.app.state, "succession")
            else:
                main.app.state.succession = prev_succession


if __name__ == "__main__":
    unittest.main()
