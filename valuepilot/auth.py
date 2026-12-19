"""Access control for protected ValuePilot API routes.

Auth is cookie-based with an HMAC-signed, expiring session. The shared access
token lives in ``VALUEPILOT_ACCESS_TOKEN``; local runs without a token stay
open for development, while Vercel deployments fail closed until it is set.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any

COOKIE_NAME = "vp_session"
SESSION_TTL_SECONDS = 12 * 3600


def access_token() -> str:
    return os.getenv("VALUEPILOT_ACCESS_TOKEN", "").strip()


def auth_required() -> bool:
    return bool(access_token()) or bool(os.getenv("VERCEL"))


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _secret() -> bytes:
    material = os.getenv("VALUEPILOT_SESSION_SECRET", "").strip() or ("valuepilot-session-v1:" + access_token())
    return hashlib.sha256(material.encode("utf-8")).digest()


def make_session(ttl: int = SESSION_TTL_SECONDS) -> str:
    now = int(time.time())
    payload = {"sub": "operator", "iat": now, "exp": now + ttl}
    body = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64e(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{sig}"


def verify_session(value: str) -> dict[str, Any] | None:
    if not value or "." not in value:
        return None
    body, sig = value.split(".", 1)
    expected = _b64e(hmac.new(_secret(), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(_b64d(body))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or int(payload.get("exp", 0)) < int(time.time()):
        return None
    return payload


def parse_cookies(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in (header or "").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            cookies[key.strip()] = value.strip()
    return cookies


def check_token(candidate: Any) -> bool:
    token = access_token()
    if not token:
        return False
    return hmac.compare_digest(str(candidate or ""), token)


def is_authenticated(environ: dict[str, Any]) -> bool:
    if not auth_required():
        return True
    if not access_token():
        return False
    cookie = parse_cookies(environ.get("HTTP_COOKIE", "")).get(COOKIE_NAME, "")
    return verify_session(cookie) is not None


def status(environ: dict[str, Any]) -> dict[str, Any]:
    return {
        "required": auth_required(),
        "configured": bool(access_token()),
        "authenticated": is_authenticated(environ),
        "ttl_seconds": SESSION_TTL_SECONDS,
    }


def session_cookie(value: str, environ: dict[str, Any], max_age: int = SESSION_TTL_SECONDS) -> str:
    secure = (
        bool(os.getenv("VERCEL"))
        or environ.get("HTTP_X_FORWARDED_PROTO", "").lower() == "https"
        or environ.get("wsgi.url_scheme") == "https"
    )
    parts = [f"{COOKIE_NAME}={value}", "Path=/", "HttpOnly", "SameSite=Strict", f"Max-Age={max_age}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie(environ: dict[str, Any]) -> str:
    return session_cookie("", environ, max_age=0)
