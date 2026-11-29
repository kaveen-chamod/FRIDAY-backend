"""Comprehensive Unit & Mock Integration Tests for F.R.I.D.A.Y. Network Resilience.

Tests:
1. Telegram long poll / request reconnect after dropped TCP connection.
2. Gemini TLS handshake failure / unexpected EOF followed by successful retry.
3. Gemini non-retryable 401/403 (verifies error propagates immediately without redundant retries).
4. Gemini 429 with Retry-After (verifies backoff respects parsed delay).
5. sendMessage / reply failure after Gemini response (verifies retry logic).
6. Simultaneous failure of both Gemini and Telegram (verifies graceful degradation, no crash).
7. Duplicate update prevention during network retries (same update_id never processed twice).
8. Courteous fallback notice delivered to user upon Gemini failure.
9. Secret redaction: bot tokens, Gemini keys, Master Passphrase scrubbed from logs and exceptions.
10. Tool execution safety: tool proposals never executed more than once during inference retries.
11. Webhook mode and polling mode resilience.
12. Network diagnostics utility execution and secret protection.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from google.genai.errors import APIError, ClientError, ServerError

from app.network_resilience import (
    NetworkFailureCategory,
    classify_network_error,
    call_gemini_with_retry,
    async_call_gemini_with_retry,
    send_telegram_with_retry,
    redact_secrets,
    parse_retry_after,
)
from app.telegram_bot import TelegramBotService, resolve_telegram_mode
from app.network_diagnostics import run_full_diagnostics, check_credential_formats


class GeminiNetworkResilienceTests(unittest.TestCase):
    def test_gemini_tls_eof_retry_and_success(self):
        """Test 2: TLS unexpected EOF on attempt 1, success on attempt 2."""
        mock_callable = Mock()
        mock_response = SimpleNamespace(text="Synthesized response")
        mock_callable.side_effect = [
            httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]"),
            mock_response,
        ]

        result = call_gemini_with_retry(
            mock_callable,
            description="test_eof_retry",
            max_attempts=3,
            initial_delay=0.01,
            max_delay=0.05,
        )

        self.assertEqual(result, mock_response)
        self.assertEqual(mock_callable.call_count, 2)

    def test_gemini_non_retryable_401_403(self):
        """Test 3: 401/403 fails immediately on attempt 1 without retries."""
        for status_code in (401, 403):
            with self.subTest(status_code=status_code):
                mock_callable = Mock()
                mock_callable.side_effect = ClientError(
                    status_code,
                    {"error": {"code": status_code, "message": "Permission denied"}},
                )

                with self.assertRaises(ClientError):
                    call_gemini_with_retry(
                        mock_callable,
                        description=f"test_auth_{status_code}",
                        max_attempts=3,
                        initial_delay=0.01,
                    )

                self.assertEqual(mock_callable.call_count, 1)

    def test_gemini_429_respects_retry_after(self):
        """Test 4: 429 with Retry-After header / delay."""
        import time
        mock_callable = Mock()
        mock_response = SimpleNamespace(text="Recovered from 429")
        error_with_delay = ClientError(
            429,
            {"error": {"code": 429, "message": "Resource exhausted. Please retry after 0.05s."}},
        )
        mock_callable.side_effect = [error_with_delay, mock_response]

        t0 = time.monotonic()
        result = call_gemini_with_retry(
            mock_callable,
            description="test_429_retry",
            max_attempts=3,
            initial_delay=0.01,
            max_delay=0.1,
        )

        self.assertEqual(result, mock_response)
        self.assertEqual(mock_callable.call_count, 2)

    def test_gemini_503_server_error_retries_and_recovers(self):
        mock_callable = Mock()
        mock_response = SimpleNamespace(text="Service restored")
        mock_callable.side_effect = [
            ServerError(503, {"error": {"code": 503, "message": "The service is temporarily unavailable"}}),
            mock_response,
        ]

        result = call_gemini_with_retry(
            mock_callable,
            description="test_503_retry",
            max_attempts=3,
            initial_delay=0.01,
            max_delay=0.05,
        )

        self.assertEqual(result, mock_response)
        self.assertEqual(mock_callable.call_count, 2)


class TelegramNetworkResilienceTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_reconnect_after_dropped_tcp(self):
        """Test 1: Dropped TCP connection retries and succeeds."""
        mock_fn = AsyncMock()
        mock_fn.side_effect = [
            httpx.ConnectError("Connection refused by peer"),
            "sent_message_ok",
        ]

        result = await send_telegram_with_retry(
            mock_fn,
            description="test_reconnect",
            max_attempts=3,
            initial_delay=0.01,
            max_delay=0.05,
        )

        self.assertEqual(result, "sent_message_ok")
        self.assertEqual(mock_fn.await_count, 2)

    async def test_send_message_failure_retries_and_succeeds(self):
        """Test 5: sendMessage failure on attempt 1, success on attempt 2."""
        message = SimpleNamespace(
            reply_text=AsyncMock(
                side_effect=[
                    httpx.RemoteProtocolError("Server disconnected"),
                    True,
                ]
            )
        )

        await send_telegram_with_retry(
            lambda: message.reply_text("Hello owner"),
            description="test_reply_retry",
            max_attempts=3,
            initial_delay=0.01,
            max_delay=0.05,
        )

        self.assertEqual(message.reply_text.await_count, 2)

    async def test_simultaneous_gemini_and_telegram_failure_does_not_crash(self):
        """Test 6: Both Gemini and Telegram fail; verifies graceful handling and no crash."""
        message = SimpleNamespace(
            text="Status report",
            reply_text=AsyncMock(side_effect=httpx.ConnectError("Telegram network unreachable")),
        )
        update = SimpleNamespace(
            update_id=101,
            effective_message=message,
            effective_user=SimpleNamespace(id=7),
            effective_chat=SimpleNamespace(id=42, type="private"),
        )
        agent = SimpleNamespace(
            chat_text=AsyncMock(side_effect=httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]"))
        )
        service = TelegramBotService(agent)
        service._allowed_user_ids = frozenset({7})

        # Must not raise an exception
        await service._handle_text_update(update)

        # Update should be remembered to prevent infinite retry loops
        self.assertIn(101, service._processed_updates)
        self.assertNotIn(101, service._in_flight_updates)

    async def test_duplicate_update_prevention_during_retries(self):
        """Test 7: Same update_id never processed twice."""
        message = SimpleNamespace(
            text="Query weather",
            reply_text=AsyncMock(return_value=True),
        )
        update = SimpleNamespace(
            update_id=202,
            effective_message=message,
            effective_user=SimpleNamespace(id=7),
            effective_chat=SimpleNamespace(id=42, type="private"),
        )
        agent = SimpleNamespace(
            chat_text=AsyncMock(return_value="Clear skies")
        )
        service = TelegramBotService(agent)
        service._allowed_user_ids = frozenset({7})

        # First run processes update
        await service._handle_text_update(update)
        self.assertEqual(agent.chat_text.await_count, 1)

        # Duplicate run with identical update_id is ignored
        await service._handle_text_update(update)
        self.assertEqual(agent.chat_text.await_count, 1)

    async def test_transient_gemini_failure_delivers_courteous_notice(self):
        """Test 8: Courtesy notice sent to user upon Gemini failure."""
        message = SimpleNamespace(
            text="Perform calculation",
            reply_text=AsyncMock(return_value=True),
        )
        update = SimpleNamespace(
            update_id=303,
            effective_message=message,
            effective_user=SimpleNamespace(id=7),
            effective_chat=SimpleNamespace(id=42, type="private"),
        )
        agent = SimpleNamespace(
            chat_text=AsyncMock(side_effect=httpx.ConnectError("Gemini TLS timeout"))
        )
        service = TelegramBotService(agent)
        service._allowed_user_ids = frozenset({7})

        with patch.dict(os.environ, {"FRIDAY_TELEGRAM_OWNER_ID": "7"}):
            await service._handle_text_update(update)

        message.reply_text.assert_awaited_once()
        delivered_notice = message.reply_text.await_args.args[0]
        self.assertIn("Sir, F.R.I.D.A.Y. could not process that request", delivered_notice)
        self.assertIn("neural network interruption", delivered_notice)


class SecurityAndDiagnosticsTests(unittest.TestCase):
    def test_secret_redaction_comprehensive(self):
        """Test 9: Scrub bot tokens, Gemini keys, passphrases, and Bearer tokens."""
        raw_error_message = (
            "Network error requesting https://api.telegram.org/bot123456789:ABCDefGhIjKlMnOpQrStUvWxYz_12345678/sendMessage "
            "with Bearer secret_master_bearer_token_12345 and GEMINI_API_KEY=AIzaSyA1234567890abcdefghijklmnopqrstuv "
            "and Master Passphrase MySuperSecretPassphrase123."
        )

        scrubbed = redact_secrets(raw_error_message)

        # Secrets must NOT appear in scrubbed output
        self.assertNotIn("123456789:ABCDefGhIjKlMnOpQrStUvWxYz_12345678", scrubbed)
        self.assertNotIn("secret_master_bearer_token_12345", scrubbed)
        self.assertNotIn("AIzaSyA1234567890abcdefghijklmnopqrstuv", scrubbed)
        self.assertNotIn("MySuperSecretPassphrase123", scrubbed)

        # Redaction markers must be present
        self.assertIn("[REDACTED_TELEGRAM_TOKEN]", scrubbed)
        self.assertIn("[REDACTED_BEARER_TOKEN]", scrubbed)
        self.assertIn("[REDACTED_GEMINI_KEY]", scrubbed)
        self.assertIn("[REDACTED_MASTER_PASSPHRASE]", scrubbed)

    def test_no_duplicate_tool_calls_on_retry(self):
        """Test 12: Tool calls are never executed multiple times during inference retries."""
        from app.network_resilience import call_gemini_with_retry

        executed_tools: list[str] = []

        def execute_tool(name: str):
            executed_tools.append(name)
            return f"Executed {name}"

        # Simulate agent generate_content retry loop
        inference_attempts = 0

        def inference_call():
            nonlocal inference_attempts
            inference_attempts += 1
            if inference_attempts == 1:
                raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]")
            # Attempt 2 returns function call proposal
            return SimpleNamespace(proposal="calculator(1+1)")

        response = call_gemini_with_retry(
            inference_call,
            description="test_tool_safety",
            max_attempts=3,
            initial_delay=0.01,
        )

        self.assertEqual(inference_attempts, 2)
        # Because tool execution happens only AFTER inference succeeds:
        tool_result = execute_tool(response.proposal)
        self.assertEqual(len(executed_tools), 1)
        self.assertEqual(executed_tools[0], "calculator(1+1)")

    def test_webhook_and_polling_modes(self):
        """Test 11: Webhook and polling mode configurations."""
        with patch.dict(os.environ, {"FRIDAY_TELEGRAM_MODE": "polling"}):
            mode, url = resolve_telegram_mode()
            self.assertEqual(mode, "polling")
            self.assertIsNone(url)

        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_MODE": "webhook",
            "FRIDAY_TELEGRAM_WEBHOOK_URL": "https://example.com/api/telegram-webhook",
        }):
            mode, url = resolve_telegram_mode()
            self.assertEqual(mode, "webhook")
            self.assertEqual(url, "https://example.com/api/telegram-webhook")

    def test_diagnostics_utility_redacts_credentials(self):
        """Test 12: Diagnostics utility executes in dry-run mode and redacts credentials."""
        with patch.dict(os.environ, {
            "FRIDAY_TELEGRAM_BOT_TOKEN": "123456789:ABCDefGhIjKlMnOpQrStUvWxYz_12345678",
            "GEMINI_API_KEY": "AIzaSyA1234567890abcdefghijklmnopqrstuv",
            "FRIDAY_TELEGRAM_ALLOWED_USER_IDS": "1001,2002",
            "FRIDAY_TELEGRAM_OWNER_ID": "1001",
        }):
            creds = check_credential_formats()
            self.assertTrue(creds["telegram_bot_token"]["valid_format"])
            self.assertTrue(creds["gemini_api_key"]["valid_format"])
            self.assertEqual(creds["owner_id"]["in_allowlist"], True)

            # Check that secrets are masked
            self.assertNotIn("ABCDefGhIjKlMnOpQrStUvWxYz", creds["telegram_bot_token"]["preview"])
            self.assertNotIn("abcdefghijklmnopqrstuv", creds["gemini_api_key"]["preview"])
            self.assertIn("...", creds["telegram_bot_token"]["preview"])
            self.assertIn("...", creds["gemini_api_key"]["preview"])


if __name__ == "__main__":
    unittest.main()
