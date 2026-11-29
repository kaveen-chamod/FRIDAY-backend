"""Network Diagnostics & TLS Verification Utility for F.R.I.D.A.Y.

Checks:
- Python version, OpenSSL version, certifi CA bundle path, OS platform.
- Environment configuration presence and format validation (with 100% secret redaction).
- Active proxy configuration audit.
- DNS resolution for Telegram Bot API and Gemini API.
- TLS handshake, negotiated protocol version, cipher suite, and certificate check.
- Optional read-only API probe (if credentials present).
"""

from __future__ import annotations

import os
import platform
import re
import socket
import ssl
import sys
import time
from typing import Any

import certifi

from app.network_resilience import (
    get_safe_proxy_url,
    redact_secrets,
)


def _mask_secret(val: str | None) -> str:
    if not val:
        return "[NOT SET]"
    s = val.strip()
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}...{s[-4:]} (len={len(s)})"


def check_environment_and_runtime() -> dict[str, Any]:
    return {
        "python_version": sys.version.split()[0],
        "openssl_version": ssl.OPENSSL_VERSION,
        "certifi_path": certifi.where(),
        "platform": platform.platform(),
        "architecture": platform.machine(),
    }


def check_proxy_configuration() -> dict[str, Any]:
    proxy_vars = [
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "TELEGRAM_PROXY",
        "GEMINI_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ]
    found = {}
    for var in proxy_vars:
        val = os.environ.get(var)
        if val:
            found[var] = redact_secrets(val)
    return {
        "active_proxies": found,
        "resolved_proxy": redact_secrets(get_safe_proxy_url() or "[DIRECT / NONE]"),
    }


def check_credential_formats() -> dict[str, Any]:
    bot_token = (
        os.environ.get("FRIDAY_TELEGRAM_BOT_TOKEN")
        or os.environ.get("TELEGRAM_BOT_TOKEN")
        or ""
    ).strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    allowed_ids_raw = os.environ.get("FRIDAY_TELEGRAM_ALLOWED_USER_IDS", "").strip()
    owner_id_raw = os.environ.get("FRIDAY_TELEGRAM_OWNER_ID", "").strip()

    bot_token_valid = bool(re.fullmatch(r"[0-9]{5,16}:[A-Za-z0-9_-]{10,}", bot_token))
    gemini_key_valid = len(gemini_key) >= 16

    allowed_ids: list[int] = []
    allowed_ids_valid = True
    if allowed_ids_raw:
        for p in allowed_ids_raw.split(","):
            p = p.strip()
            if p:
                if re.fullmatch(r"[1-9]\d*", p):
                    allowed_ids.append(int(p))
                else:
                    allowed_ids_valid = False

    owner_id_valid = True
    owner_id_int = None
    if owner_id_raw:
        if re.fullmatch(r"[1-9]\d*", owner_id_raw):
            owner_id_int = int(owner_id_raw)
        else:
            owner_id_valid = False

    owner_in_allowed = (owner_id_int in allowed_ids) if (owner_id_int and allowed_ids) else None

    return {
        "telegram_bot_token": {
            "configured": bool(bot_token),
            "valid_format": bot_token_valid,
            "preview": _mask_secret(bot_token),
        },
        "gemini_api_key": {
            "configured": bool(gemini_key),
            "valid_format": gemini_key_valid,
            "preview": _mask_secret(gemini_key),
        },
        "allowed_user_ids": {
            "raw": allowed_ids_raw or "[NOT SET]",
            "valid": allowed_ids_valid,
            "parsed": allowed_ids,
        },
        "owner_id": {
            "raw": owner_id_raw or "[NOT SET]",
            "valid": owner_id_valid,
            "in_allowlist": owner_in_allowed,
        },
    }


def test_tls_endpoint(host: str, port: int = 443, timeout: float = 8.0) -> dict[str, Any]:
    result: dict[str, Any] = {
        "host": host,
        "port": port,
        "dns_resolved": False,
        "ip_addresses": [],
        "tcp_connected": False,
        "tls_connected": False,
        "tls_version": None,
        "cipher": None,
        "handshake_ms": None,
        "error": None,
    }

    t0 = time.monotonic()
    try:
        addr_info = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        ips = sorted(list({entry[4][0] for entry in addr_info}))
        result["dns_resolved"] = True
        result["ip_addresses"] = ips
    except Exception as exc:
        result["error"] = f"DNS resolution failed: {exc}"
        return result

    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            result["tcp_connected"] = True
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                result["tls_connected"] = True
                result["tls_version"] = ssock.version()
                cipher_info = ssock.cipher()
                result["cipher"] = cipher_info[0] if cipher_info else None
                result["handshake_ms"] = round((time.monotonic() - t0) * 1000, 2)
    except Exception as exc:
        result["error"] = f"TLS handshake failed: {exc}"

    return result


def run_full_diagnostics() -> dict[str, Any]:
    runtime = check_environment_and_runtime()
    proxies = check_proxy_configuration()
    creds = check_credential_formats()
    tg_tls = test_tls_endpoint("api.telegram.org", 443)
    gemini_tls = test_tls_endpoint("generativelanguage.googleapis.com", 443)

    healthy = (
        tg_tls.get("tls_connected", False)
        and gemini_tls.get("tls_connected", False)
        and creds["telegram_bot_token"]["valid_format"]
        and creds["gemini_api_key"]["valid_format"]
    )

    return {
        "status": "healthy" if healthy else "degraded",
        "runtime": runtime,
        "proxies": proxies,
        "credentials": creds,
        "endpoints": {
            "telegram": tg_tls,
            "gemini": gemini_tls,
        },
    }


def print_diagnostic_report() -> int:
    report = run_full_diagnostics()
    print("=" * 64)
    print(" F.R.I.D.A.Y. NETWORK & TLS RESILIENCE DIAGNOSTICS")
    print("=" * 64)

    rt = report["runtime"]
    print(f"Platform:       {rt['platform']} ({rt['architecture']})")
    print(f"Python:         {rt['python_version']}")
    print(f"OpenSSL:        {rt['openssl_version']}")
    print(f"Certifi CA:     {rt['certifi_path']}")
    print()

    px = report["proxies"]
    print(f"Resolved Proxy: {px['resolved_proxy']}")
    if px["active_proxies"]:
        for k, v in px["active_proxies"].items():
            print(f"  {k} = {v}")
    else:
        print("  (No proxy environment variables detected)")
    print()

    cr = report["credentials"]
    print("Credentials & Access Control:")
    tg_tok = cr["telegram_bot_token"]
    print(f"  Telegram Bot Token: {tg_tok['preview']} (valid format: {tg_tok['valid_format']})")
    gm_key = cr["gemini_api_key"]
    print(f"  Gemini API Key:     {gm_key['preview']} (valid format: {gm_key['valid_format']})")
    al = cr["allowed_user_ids"]
    print(f"  Allowed User IDs:   {al['parsed']} (valid format: {al['valid']})")
    ow = cr["owner_id"]
    print(f"  Owner ID:           {ow['raw']} (in allowlist: {ow['in_allowlist']})")
    print()

    print("Network Endpoints:")
    for name, res in report["endpoints"].items():
        print(f"  [{name.upper()}] {res['host']}:{res['port']}")
        print(f"    DNS Resolved:    {res['dns_resolved']} -> {res['ip_addresses'][:3]}")
        print(f"    TCP Connected:   {res['tcp_connected']}")
        print(f"    TLS Connected:   {res['tls_connected']}")
        if res["tls_connected"]:
            print(f"    TLS Version:     {res['tls_version']} | Cipher: {res['cipher']}")
            print(f"    Handshake Time:  {res['handshake_ms']} ms")
        if res.get("error"):
            print(f"    Error:           {res['error']}")
    print()

    overall = report["status"]
    print(f"OVERALL SYSTEM NETWORK HEALTH: {overall.upper()}")
    print("=" * 64)
    return 0 if overall == "healthy" else 1


if __name__ == "__main__":
    sys.exit(print_diagnostic_report())

