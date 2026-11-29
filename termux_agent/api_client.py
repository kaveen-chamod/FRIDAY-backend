"""Secure outbound HTTPS API client for F.R.I.D.A.Y. Android Termux Agent.

Communicates with F.R.I.D.A.Y. FastAPI backend over outbound HTTPS only.
Enforces strict TLS verification, bounded retry with exponential backoff and jitter,
and redacts sensitive credentials from all error messages and logs.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Any

import httpx

from termux_agent.config import AgentConfig

_LOG = logging.getLogger("friday.termux_agent.api")

DEFAULT_CONNECT_TIMEOUT = 5.0
DEFAULT_READ_TIMEOUT = 15.0
MAX_RETRIES = 3
INITIAL_BACKOFF = 1.0
MAX_BACKOFF = 16.0


class AgentApiError(Exception):
    """Base exception for Termux Agent API client communication failures."""


class AgentAuthError(AgentApiError):
    """Raised when the backend rejects agent authentication (401 or 403)."""


class AgentRevokedError(AgentAuthError):
    """Raised specifically when agent credentials are revoked or invalid."""


class TaskNotFoundError(AgentApiError):
    """Raised when a task is not found on the backend (404)."""


class TaskConflictError(AgentApiError):
    """Raised when a task is already finalized or in conflict (409)."""


class BackendUnavailableError(AgentApiError):
    """Raised when the backend is unreachable or disabled (503)."""


class TermuxApiClient:
    """Outbound HTTPS client managing agent authentication and API operations."""

    def __init__(self, config: AgentConfig, client: httpx.Client | None = None) -> None:
        self.config = config
        self.base_url = config.backend_url.rstrip("/")
        self._custom_client = client
        self._headers = {
            "X-Agent-Secret": config.agent_secret,
            "User-Agent": "Friday-Termux-Agent/1.0",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _get_client(self) -> httpx.Client:
        if self._custom_client is not None:
            return self._custom_client

        # Strict mandatory TLS certificate verification
        return httpx.Client(
            base_url=self.base_url,
            headers=self._headers,
            verify=True,
            timeout=httpx.Timeout(
                connect=DEFAULT_CONNECT_TIMEOUT,
                read=DEFAULT_READ_TIMEOUT,
                write=DEFAULT_READ_TIMEOUT,
                pool=DEFAULT_CONNECT_TIMEOUT,
            ),
        )

    def _request_with_retry(
        self,
        method: str,
        path: str,
        json_data: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Perform HTTP request with bounded exponential backoff and jitter for transient errors."""
        url = f"{self.base_url}{path}"
        attempt = 0
        backoff = INITIAL_BACKOFF

        while attempt < MAX_RETRIES:
            attempt += 1
            client = self._get_client()
            try:
                response = client.request(
                    method=method,
                    url=url,
                    json=json_data,
                    headers=self._headers,
                )

                # Check HTTP status codes
                if response.status_code == 200:
                    return response

                # Terminal client errors: do NOT retry
                if response.status_code in (401, 403):
                    detail = self._safe_error_detail(response)
                    _LOG.error("Agent authentication failed (HTTP %d): %s", response.status_code, detail)
                    raise AgentRevokedError(f"Agent credentials rejected ({response.status_code}): {detail}")

                if response.status_code == 404:
                    raise TaskNotFoundError(f"Requested resource not found: {path}")

                if response.status_code == 409:
                    detail = self._safe_error_detail(response)
                    raise TaskConflictError(f"Resource state conflict: {detail}")

                if response.status_code == 503:
                    detail = self._safe_error_detail(response)
                    raise BackendUnavailableError(f"Network Lab service unavailable on backend: {detail}")

                # Server errors (5xx) or 429: candidate for retry
                if response.status_code >= 500 or response.status_code == 429:
                    if attempt >= MAX_RETRIES:
                        raise AgentApiError(
                            f"Backend error HTTP {response.status_code} after {attempt} attempts: {self._safe_error_detail(response)}"
                        )

                # Other 4xx client errors: raise without retry
                if 400 <= response.status_code < 500:
                    detail = self._safe_error_detail(response)
                    raise AgentApiError(f"Client request error HTTP {response.status_code}: {detail}")

            except (AgentAuthError, TaskNotFoundError, TaskConflictError, BackendUnavailableError):
                raise
            except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError, OSError) as exc:
                if attempt >= MAX_RETRIES:
                    raise AgentApiError(
                        f"Network connection failed after {attempt} attempts ({type(exc).__name__})."
                    ) from exc
                _LOG.warning(
                    "Network failure on %s %s (attempt %d/%d): %s. Retrying...",
                    method,
                    path,
                    attempt,
                    MAX_RETRIES,
                    type(exc).__name__,
                )

            # Sleep with exponential backoff and jitter
            jitter = random.uniform(0.1, 0.5)
            sleep_duration = min(backoff + jitter, MAX_BACKOFF)
            time.sleep(sleep_duration)
            backoff *= 2.0

        raise AgentApiError(f"Request to {path} exhausted all {MAX_RETRIES} retries.")

    @staticmethod
    def _safe_error_detail(response: httpx.Response) -> str:
        """Extract error detail message safely without leaking internal headers or tokens."""
        try:
            data = response.json()
            if isinstance(data, dict):
                return str(data.get("detail") or data.get("error") or response.text[:200])
        except Exception:
            pass
        return response.text[:200]

    def send_heartbeat(
        self,
        status: str = "IDLE",
        ip_address: str | None = None,
        battery_pct: float | None = None,
        wifi_ssid: str | None = None,
    ) -> dict[str, Any]:
        """Submit heartbeat telemetry to the backend."""
        payload = {
            "status": status,
            "ip_address": ip_address,
            "battery_pct": battery_pct,
            "wifi_ssid": wifi_ssid,
        }
        res = self._request_with_retry("POST", "/api/network-lab/agents/heartbeat", json_data=payload)
        return res.json()

    def poll_next_task(self) -> dict[str, Any] | None:
        """Poll the next assigned task from the backend queue."""
        res = self._request_with_retry("GET", "/api/network-lab/agents/tasks")
        if not res.content or res.text.strip() == "null":
            return None
        try:
            data = res.json()
            if not data or not isinstance(data, dict) or not data.get("task_id"):
                return None
            return data
        except Exception as exc:
            raise AgentApiError(f"Malformed JSON response during task poll: {exc}") from exc

    def submit_task_results(self, task_id: str, results: dict[str, Any]) -> dict[str, Any]:
        """Submit completed discovery findings for a specific task."""
        path = f"/api/network-lab/agents/tasks/{task_id}/results"
        res = self._request_with_retry("POST", path, json_data=results)
        return res.json()

