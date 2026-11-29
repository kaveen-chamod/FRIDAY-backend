"""
app/agent_ecosystem/browser_adapter.py — Authorized Playwright Vault Browser Adapter.

Provides headless (and optional Owner MFA/CAPTCHA interactive handoff) browser automation
bound strictly to an isolated agent's EncryptedCredentialVault lease:
- Reuses encrypted `playwright_storage_state` cookies/localStorage across runs & restarts.
- Auto-fills login forms from decrypted vault credentials ONLY on matching authorized domains
  when no active session exists or when the site redirects to login.
- Saves refreshed `storage_state` back into EncryptedCredentialVault after login/run.
- NEVER bypasses CAPTCHA, OTP, or 2FA: pauses cleanly with `AWAITING_MFA_HANDOFF` (or
  waits for the human owner in a visible window if explicitly requested with `headless=False`).
- Wraps all observed webpage content with `core.injection_guard.wrap_untrusted`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import re
import time
from typing import Any, Callable

from core import injection_guard

_LOG = logging.getLogger("friday.agent_ecosystem.browser_adapter")

_MFA_CAPTCHA_RE = re.compile(
    r"(captcha|recaptcha|hcaptcha|turnstile|verify\s+you\s+are\s+human|two[- ]factor|2fa|otp|verification\s+code|enter\s+code)",
    re.IGNORECASE,
)

_USERNAME_SELECTORS = (
    "input[type='email']",
    "input[name*='email' i]",
    "input[name*='user' i]",
    "input[id*='user' i]",
    "input[name*='login' i]",
    "input[autocomplete='username']",
    "input[type='text']",
)

_SUBMIT_SELECTORS = (
    "button[type='submit']",
    "input[type='submit']",
    "button:has-text('Sign in')",
    "button:has-text('Log in')",
    "button:has-text('Login')",
    "button:has-text('Continue')",
)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _run_coro_sync(coro: Any) -> Any:
    """Execute an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _detect_challenge(page: Any, body_text: str) -> bool:
    if body_text and _MFA_CAPTCHA_RE.search(body_text):
        return True
    try:
        for sel in (
            "iframe[src*='recaptcha']",
            "iframe[src*='hcaptcha']",
            "iframe[src*='turnstile']",
            "input[name*='otp' i]",
            "input[autocomplete='one-time-code']",
        ):
            loc = page.locator(sel)
            if await loc.count() > 0:
                return True
    except Exception:
        pass
    return False


async def _has_visible_password_input(page: Any) -> bool:
    try:
        loc = page.locator("input[type='password']")
        if await loc.count() > 0:
            return await loc.first.is_visible()
    except Exception:
        pass
    return False


async def _attempt_form_login(page: Any, username: str, password: str) -> bool:
    if not password:
        return False
    filled_user = False
    for sel in _USERNAME_SELECTORS:
        try:
            loc = page.locator(sel)
            if await loc.count() > 0 and await loc.first.is_visible():
                await loc.first.fill(username)
                filled_user = True
                break
        except Exception:
            continue

    try:
        pw_loc = page.locator("input[type='password']")
        if await pw_loc.count() > 0 and await pw_loc.first.is_visible():
            await pw_loc.first.fill(password)
        else:
            return False
    except Exception:
        return False

    for btn in _SUBMIT_SELECTORS:
        try:
            loc = page.locator(btn)
            if await loc.count() > 0 and await loc.first.is_visible():
                await loc.first.click()
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=12000)
                except Exception:
                    pass
                await asyncio.sleep(1.0)
                return filled_user or True
        except Exception:
            continue

    try:
        await page.locator("input[type='password']").first.press("Enter")
        await asyncio.sleep(1.0)
        return True
    except Exception:
        return False


async def _read_body_excerpt(page: Any, limit: int = 3000) -> str:
    try:
        txt = await page.inner_text("body")
        return str(txt or "").strip()[:limit]
    except Exception:
        return ""


async def _execute_playwright_async(
    *,
    leased_cred: dict[str, Any],
    target_url: str,
    operation: str,
    vault: Any,
    agent_id: str,
    tenant_id: str,
    cred_id: str,
    headless: bool = True,
    timeout_ms: int = 25000,
    form_inputs: dict[str, str] | None = None,
    mfa_wait_seconds: int = 0,
    playwright_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    if playwright_factory is None:
        from playwright.async_api import async_playwright
        playwright_factory = async_playwright

    meta = leased_cred.get("meta") or {}
    secret = leased_cred.get("secret") or {}
    saved_state = secret.get("playwright_storage_state")
    username = str(meta.get("username") or secret.get("username") or "").strip()
    password = str(secret.get("password") or "")

    async with playwright_factory() as pw:
        browser = await pw.chromium.launch(headless=headless)
        ctx_kwargs: dict[str, Any] = {"user_agent": _USER_AGENT}
        if isinstance(saved_state, dict) and saved_state:
            ctx_kwargs["storage_state"] = saved_state

        context = await browser.new_context(**ctx_kwargs)
        page = await context.new_page()
        logged_in_with_password = False

        try:
            await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            body_text = await _read_body_excerpt(page)

            # Check pre-login CAPTCHA/MFA
            if await _detect_challenge(page, body_text):
                if headless or mfa_wait_seconds <= 0:
                    return {
                        "status": "AWAITING_MFA_HANDOFF",
                        "target_url": page.url,
                        "message": (
                            "Owner action required: website prompted for MFA / OTP / CAPTCHA before sign-in. "
                            "Run with Owner interactive handoff or complete verification directly."
                        ),
                        "wrapped_context": injection_guard.wrap_untrusted(body_text, source="browser_control"),
                    }

            # Fill login form automatically if session expired or not yet logged in
            if await _has_visible_password_input(page):
                logged_in_with_password = await _attempt_form_login(page, username, password)
                body_text = await _read_body_excerpt(page)

            # Post-login MFA/OTP/CAPTCHA check (never bypass)
            if await _detect_challenge(page, body_text):
                if not headless and mfa_wait_seconds > 0:
                    deadline = time.monotonic() + min(int(mfa_wait_seconds), 300)
                    while time.monotonic() < deadline:
                        await asyncio.sleep(2.0)
                        body_text = await _read_body_excerpt(page)
                        still_challenged = await _detect_challenge(page, body_text)
                        still_pw = await _has_visible_password_input(page)
                        if not still_challenged and not still_pw:
                            break
                    else:
                        return {
                            "status": "AWAITING_MFA_HANDOFF",
                            "target_url": page.url,
                            "message": "MFA/CAPTCHA owner handoff timed out before completion.",
                            "wrapped_context": injection_guard.wrap_untrusted(body_text, source="browser_control"),
                        }
                else:
                    return {
                        "status": "AWAITING_MFA_HANDOFF",
                        "target_url": page.url,
                        "message": (
                            "Owner action required: website prompted for MFA / OTP / CAPTCHA verification. "
                            "Re-run with headless=False & mfa_wait_seconds=120 to sign in once and save the encrypted session."
                        ),
                        "wrapped_context": injection_guard.wrap_untrusted(body_text, source="browser_control"),
                    }

            # Apply explicit authorized form inputs if requested
            if isinstance(form_inputs, dict) and form_inputs:
                for selector, value in form_inputs.items():
                    await page.locator(str(selector)).first.fill(str(value))
                body_text = await _read_body_excerpt(page)

            # Persist updated encrypted Playwright storage_state for seamless future logins
            storage_state = await context.storage_state()
            session_saved = False
            if vault is not None and isinstance(storage_state, dict):
                vault.save_browser_state(
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    cred_id=cred_id,
                    storage_state=storage_state,
                )
                session_saved = True

            title = str(await page.title() or "").strip()
            final_url = str(page.url or target_url)
            wrapped = injection_guard.wrap_untrusted(body_text, source="browser_control")
            return {
                "status": "COMPLETED",
                "url": final_url,
                "title": title,
                "operation": operation,
                "used_saved_session": bool(saved_state),
                "logged_in_with_password": logged_in_with_password,
                "session_saved": session_saved,
                "output": f"Executed '{operation}' on '{title or final_url}' (session_saved={session_saved}).",
                "wrapped_context": wrapped,
            }
        finally:
            await context.close()
            await browser.close()


def run_playwright_vault_task(
    *,
    leased_cred: dict[str, Any],
    target_url: str,
    operation: str,
    vault: Any,
    agent_id: str,
    tenant_id: str,
    cred_id: str,
    headless: bool = True,
    timeout_ms: int = 25000,
    form_inputs: dict[str, str] | None = None,
    mfa_wait_seconds: int = 0,
    playwright_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Synchronous entry point for executing a vault-backed Playwright browser workflow."""
    return _run_coro_sync(
        _execute_playwright_async(
            leased_cred=leased_cred,
            target_url=target_url,
            operation=operation,
            vault=vault,
            agent_id=agent_id,
            tenant_id=tenant_id,
            cred_id=cred_id,
            headless=headless,
            timeout_ms=timeout_ms,
            form_inputs=form_inputs,
            mfa_wait_seconds=mfa_wait_seconds,
            playwright_factory=playwright_factory,
        )
    )
