from __future__ import annotations

import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app import access_control
from app.agent import FridayAgent
from core import security


class TestVoiceMasterAuth(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.config_root = Path(self.tmp_dir.name)
        self.patch_config = patch.object(access_control, "_CONFIG_ROOT", self.config_root)
        self.patch_auth_file = patch.object(
            access_control, "MASTER_AUTH_FILE", self.config_root / "master_auth.json"
        )
        self.patch_key_file = patch.object(
            access_control, "SPEAKER_KEY_FILE", self.config_root / "speaker_token.key"
        )
        self.patch_config_roots = patch.object(
            access_control, "_CONFIG_ROOTS", {self.config_root}
        )
        self.patch_config.start()
        self.patch_auth_file.start()
        self.patch_key_file.start()
        self.patch_config_roots.start()

        # Reset rate limiting state
        with access_control._ATTEMPT_LOCK:
            access_control._FAILED_ATTEMPTS.clear()
            access_control._LOCKED_UNTIL = 0.0

        # Configure standard test master passphrase
        self.valid_passphrase = "FRIDAY@ACCESSAPPROVED"
        access_control.configure_master_passphrase(self.valid_passphrase)

    def tearDown(self):
        self.patch_config_roots.stop()
        self.patch_key_file.stop()
        self.patch_auth_file.stop()
        self.patch_config.stop()
        self.tmp_dir.cleanup()

    def test_extract_spoken_passphrase_canonical_phrases(self):
        # Canonical scenario phrase
        phrase1 = "Friday, my password is FRIDAY@ACCESSAPPROVED"
        cand1, red1 = access_control.extract_spoken_passphrase(phrase1)
        self.assertEqual(cand1, "FRIDAY@ACCESSAPPROVED")
        self.assertEqual(red1, "Friday, my password is [REDACTED_MASTER_PASSPHRASE]")

        # With command and punctuation
        phrase2 = "Friday, my master passphrase is FRIDAY@ACCESSAPPROVED, please deploy tool"
        cand2, red2 = access_control.extract_spoken_passphrase(phrase2)
        self.assertEqual(cand2, "FRIDAY@ACCESSAPPROVED")
        self.assertIn("[REDACTED_MASTER_PASSPHRASE]", red2)
        self.assertNotIn("FRIDAY@ACCESSAPPROVED", red2)

        # Standalone passphrase spoken directly
        phrase3 = "FRIDAY@ACCESSAPPROVED"
        cand3, red3 = access_control.extract_spoken_passphrase(phrase3)
        self.assertEqual(cand3, "FRIDAY@ACCESSAPPROVED")
        self.assertEqual(red3, "[REDACTED_MASTER_PASSPHRASE]")

        # Text without passphrase
        phrase4 = "What is the weather in Colombo today?"
        cand4, red4 = access_control.extract_spoken_passphrase(phrase4)
        self.assertIsNone(cand4)
        self.assertEqual(red4, phrase4)

    def test_redact_passphrase_from_text(self):
        text = "Executing command with password FRIDAY@ACCESSAPPROVED now."
        sanitized = access_control.redact_passphrase_from_text(text, self.valid_passphrase)
        self.assertNotIn(self.valid_passphrase, sanitized)
        self.assertIn("[REDACTED_MASTER_PASSPHRASE]", sanitized)

    def test_verify_voice_master_authorization_both_factors(self):
        master_speaker = {
            "profile_id": "prof_master_001",
            "name": "Sir",
            "role": "MASTER",
            "enrolled_role": "MASTER",
        }
        guest_speaker = {
            "profile_id": None,
            "name": "Guest",
            "role": "GUEST",
            "enrolled_role": "GUEST",
        }

        # 1. Both valid: Identity (MASTER) + Knowledge (Valid Passphrase)
        ok, reason = access_control.verify_voice_master_authorization(master_speaker, self.valid_passphrase)
        self.assertTrue(ok)
        self.assertEqual(reason, "AUTHORIZED")

        # 2. Invalid Knowledge: Wrong passphrase
        ok, reason = access_control.verify_voice_master_authorization(master_speaker, "WRONG_SECRET_PASSPHRASE_123")
        self.assertFalse(ok)
        self.assertEqual(reason, "PASSPHRASE_INVALID")

        # 3. Invalid Identity: Guest speaking valid passphrase
        ok, reason = access_control.verify_voice_master_authorization(guest_speaker, self.valid_passphrase)
        self.assertFalse(ok)
        self.assertEqual(reason, "VOICE_ID_UNAUTHORIZED")

        # 4. Missing Identity: None speaker
        ok, reason = access_control.verify_voice_master_authorization(None, self.valid_passphrase)
        self.assertFalse(ok)
        self.assertEqual(reason, "VOICE_ID_UNAVAILABLE")

    def test_voice_rate_limiting_enforcement(self):
        master_speaker = {
            "profile_id": "prof_master_001",
            "name": "Sir",
            "role": "MASTER",
            "enrolled_role": "MASTER",
        }
        wrong = "WRONG_SECRET_PASSPHRASE_123"

        # 4 failed attempts should fail normally
        for _ in range(4):
            ok, reason = access_control.verify_voice_master_authorization(master_speaker, wrong)
            self.assertFalse(ok)
            self.assertEqual(reason, "PASSPHRASE_INVALID")

        # 5th failed attempt locks out the gate
        ok5, _ = access_control.verify_voice_master_authorization(master_speaker, wrong)
        self.assertFalse(ok5)

        # 6th attempt even with correct passphrase is now locked
        ok_locked, reason = access_control.verify_voice_master_authorization(master_speaker, self.valid_passphrase)
        self.assertFalse(ok_locked)
        self.assertEqual(reason, "PASSPHRASE_INVALID")

    def test_chat_audio_voice_master_auth_success(self):
        agent = object.__new__(FridayAgent)
        agent.bridge = SimpleNamespace(write_log=MagicMock(), _emit=MagicMock())
        agent._registry_lock = threading.RLock()
        agent._session_locks = {}
        agent._history = {}
        agent._family_shared_history = []
        agent.succession = SimpleNamespace(heartbeat=MagicMock(), effective_role=lambda p, r: r)
        agent.voice_profiles = SimpleNamespace(
            identify=lambda audio: {
                "profile_id": "prof_master_1",
                "name": "Sir",
                "role": "MASTER",
                "enrolled_role": "MASTER",
            },
            get_metadata=lambda p: {"profile_id": p, "role": "MASTER"},
        )
        agent._speaker_signing_secret = "test_signing_secret_32_characters_long!!"
        agent._transcribe_sync = MagicMock(return_value="Friday, my password is FRIDAY@ACCESSAPPROVED")
        agent._synthesize_sync = MagicMock(return_value=(b"RIFFdummywav", "audio/wav"))
        agent.client = MagicMock()

        # Run chat_audio
        loop = asyncio.new_event_loop()
        try:
            with patch("app.voice.decode_to_pcm_wav", return_value=b"normalized_pcm"):
                res = loop.run_until_complete(
                    agent.chat_audio(
                        audio=b"RIFFtestpcmdata",
                        mime_type="audio/wav",
                        session_id="test_session",
                    )
                )
        finally:
            loop.close()

        # Assert clearance response
        self.assertIn("Master authorization confirmed", res["response"])
        self.assertEqual(res["speaker_role"], "MASTER")
        self.assertNotIn(self.valid_passphrase, res["transcript"])
        self.assertIn("[REDACTED_MASTER_PASSPHRASE]", res["transcript"])

    def test_chat_audio_voice_master_auth_guest_rejected(self):
        agent = object.__new__(FridayAgent)
        agent.bridge = SimpleNamespace(write_log=MagicMock(), _emit=MagicMock())
        agent._registry_lock = threading.RLock()
        agent._session_locks = {}
        agent._history = {}
        agent._family_shared_history = []
        agent.succession = SimpleNamespace(heartbeat=MagicMock(), effective_role=lambda p, r: r)
        # Voice identification returns Guest
        agent.voice_profiles = SimpleNamespace(
            identify=lambda audio: {
                "profile_id": None,
                "name": "Guest",
                "role": "GUEST",
                "similarity": 0.20,
            },
            get_metadata=lambda p: None,
        )
        agent._speaker_signing_secret = "test_signing_secret_32_characters_long!!"
        agent._transcribe_sync = MagicMock(return_value="Friday, my password is FRIDAY@ACCESSAPPROVED")
        agent._synthesize_sync = MagicMock(return_value=(b"RIFFdummywav", "audio/wav"))
        agent.client = MagicMock()

        loop = asyncio.new_event_loop()
        try:
            with patch("app.voice.decode_to_pcm_wav", return_value=b"normalized_pcm"):
                res = loop.run_until_complete(
                    agent.chat_audio(
                        audio=b"RIFFtestpcmdata",
                        mime_type="audio/wav",
                        session_id="test_session",
                    )
                )
        finally:
            loop.close()

        # Must reject with instruction to use Master Authentication modal fallback
        self.assertIn("Voice identity could not be verified", res["response"])
        self.assertIn("Master Authentication modal", res["response"])
        self.assertEqual(res["speaker_role"], "GUEST")
        self.assertNotIn(self.valid_passphrase, res["transcript"])

    def test_dangerous_tool_dispatch_with_spoken_passphrase(self):
        agent = object.__new__(FridayAgent)
        agent.bridge = SimpleNamespace(write_log=MagicMock())
        agent._registry_lock = threading.RLock()
        agent.actions = SimpleNamespace(has=lambda n: True, run=lambda n, a, ctx: "Dangerous action executed.")
        agent.plugins = SimpleNamespace(has=lambda n: False)

        # Context has MASTER role, and current transcript holds spoken passphrase
        agent._current_user_transcript = "Friday, my password is FRIDAY@ACCESSAPPROVED, execute dangerous action"

        tokens = access_control.enter_request_context("MASTER", None)
        try:
            with (
                patch.object(security, "tier_for", return_value=security.TIER_DANGEROUS),
                patch.object(security, "guard", side_effect=lambda name, args, op: op()),
                patch.object(security, "audit"),
            ):
                result = agent._dispatch("critical_system_op", {})
                self.assertEqual(result, "Dangerous action executed.")
        finally:
            access_control.leave_request_context(tokens)

    def test_record_chat_turn_redacts_passphrase_from_memory(self):
        agent = object.__new__(FridayAgent)
        agent.bridge = SimpleNamespace(write_log=MagicMock())
        agent._family_shared_history = []

        with patch("app.agent.load_memory", return_value={}), patch("app.agent.save_memory") as mock_save:
            agent.record_chat_turn(
                speaker_role="MASTER",
                speaker_name="Sir",
                user_text="My password is FRIDAY@ACCESSAPPROVED, configure system.",
                assistant_text="Password FRIDAY@ACCESSAPPROVED received.",
                session_id="s1",
            )
            # Memory should only contain redacted string
            saved_data = mock_save.call_args[0][0]
            for turn in saved_data["family_shared_history"]:
                self.assertNotIn(self.valid_passphrase, turn["text"])
                self.assertIn("[REDACTED_MASTER_PASSPHRASE]", turn["text"])

    def test_chat_audio_voice_master_auth_with_subsequent_command(self):
        agent = object.__new__(FridayAgent)
        agent.bridge = SimpleNamespace(write_log=MagicMock(), _emit=MagicMock())
        agent._registry_lock = threading.RLock()
        agent._session_locks = {}
        agent._history = {}
        agent._family_shared_history = []
        agent.succession = SimpleNamespace(heartbeat=MagicMock(), effective_role=lambda p, r: r)
        agent.voice_profiles = SimpleNamespace(
            identify=lambda audio: {
                "profile_id": "prof_master_1",
                "name": "Sir",
                "role": "MASTER",
                "enrolled_role": "MASTER",
            },
            get_metadata=lambda p: {"profile_id": p, "role": "MASTER"},
        )
        agent._speaker_signing_secret = "test_signing_secret_32_characters_long!!"
        agent._transcribe_sync = MagicMock(return_value="Friday, my password is FRIDAY@ACCESSAPPROVED, please report status")
        agent._synthesize_sync = MagicMock(return_value=(b"RIFFdummywav", "audio/wav"))
        agent._chat_sync = MagicMock(return_value="All systems nominal, Sir.")
        agent._explicit_simulation_response = AsyncMock()
        agent._handle_tool_creation = AsyncMock()
        agent.client = MagicMock()

        loop = asyncio.new_event_loop()
        try:
            with patch("app.voice.decode_to_pcm_wav", return_value=b"normalized_pcm"):
                res = loop.run_until_complete(
                    agent.chat_audio(
                        audio=b"RIFFtestpcmdata",
                        mime_type="audio/wav",
                        session_id="test_session",
                    )
                )
        finally:
            loop.close()

        self.assertEqual(res["response"], "All systems nominal, Sir.")
        self.assertEqual(res["speaker_role"], "MASTER")
        self.assertNotIn(self.valid_passphrase, res["transcript"])
        self.assertIn("[REDACTED_MASTER_PASSPHRASE]", res["transcript"])

    def test_chat_text_dual_input_auth_and_redaction(self):
        agent = object.__new__(FridayAgent)
        agent.bridge = SimpleNamespace(write_log=MagicMock(), _emit=MagicMock())
        agent._session_locks = {}
        agent._history = {}
        agent._family_shared_history = []
        agent.succession = SimpleNamespace(heartbeat=MagicMock(), effective_role=lambda p, r: r)
        agent._verified_speaker = MagicMock(return_value={
            "profile_id": "prof_master_1",
            "name": "Sir",
            "role": "MASTER",
            "enrolled_role": "MASTER",
        })
        agent._chat_sync_compat = MagicMock(return_value="Master access granted.")
        agent._explicit_simulation_response = AsyncMock()
        agent._handle_tool_creation = AsyncMock()

        loop = asyncio.new_event_loop()
        try:
            # User types password directly in chat_text
            res = loop.run_until_complete(
                agent.chat_text(
                    text="Friday, my password is FRIDAY@ACCESSAPPROVED, status check",
                    session_id="text_session",
                    speaker_token="valid_master_token",
                )
            )
        finally:
            loop.close()

        self.assertEqual(res, "Master access granted.")
        # Ensure text passed to sync compat was sanitized
        passed_text = agent._chat_sync_compat.call_args[0][1]
        self.assertNotIn(self.valid_passphrase, passed_text)
        self.assertIn("[REDACTED_MASTER_PASSPHRASE]", passed_text)


if __name__ == "__main__":
    unittest.main()
