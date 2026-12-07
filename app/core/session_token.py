"""Signed `auth_session` cookie value.

The cookie used to be plain JSON ({session_id, user_email, ...}) that the server
trusted after json.loads, so anyone could write one naming an admin and be that
admin. It is now `<payload>.<signature>`:

    payload   = base64url(JSON of the slim auth data + "exp")
    signature = base64url(HMAC-SHA256(key, payload))

The key never leaves the server, so a browser cannot produce a valid signature for
an email it did not sign in as. `exp` bounds a stolen cookie's life to the cookie's
own 7 days even if the browser keeps it longer.

Key: AUTH_COOKIE_SECRET (App Setting, preferred). Falls back to a key derived from
OIDC_CLIENT_SECRET, which every environment that can sign anyone in already has.
No secret at all -> nothing signs and nothing verifies (fails closed).
Rotating either secret signs everyone out once.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Optional

_KEY_LABEL = b"bip-auth-session-v1|"


def _signing_key() -> bytes:
    secret = (os.getenv("AUTH_COOKIE_SECRET") or os.getenv("OIDC_CLIENT_SECRET") or "").strip()
    if not secret:
        return b""
    return hashlib.sha256(_KEY_LABEL + secret.encode("utf-8")).digest()


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_session(payload: Dict[str, Any], max_age_seconds: int) -> str:
    """Return the cookie value for `payload`. Raises RuntimeError without a key."""
    key = _signing_key()
    if not key:
        raise RuntimeError("AUTH_COOKIE_SECRET / OIDC_CLIENT_SECRET not set: cannot sign the session cookie")
    body = dict(payload)
    body["exp"] = int(time.time()) + int(max_age_seconds)
    encoded = _b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64encode(hmac.new(key, encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{signature}"


def verify_session(value: str) -> Optional[Dict[str, Any]]:
    """Return the payload if `value` is a valid, unexpired signed cookie, else None."""
    key = _signing_key()
    if not key or not isinstance(value, str):
        return None
    value = value.strip()
    if value.count(".") != 1 or not value.isascii():
        return None
    encoded, signature = value.split(".")
    expected = _b64encode(hmac.new(key, encoded.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        body = json.loads(_b64decode(encoded))
    except ValueError:
        return None
    if not isinstance(body, dict) or not body.get("session_id") or not body.get("user_email"):
        return None
    if int(body.get("exp", 0)) < time.time():
        return None
    return body
