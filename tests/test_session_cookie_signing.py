"""The auth_session cookie cannot be forged, tampered with, replayed after expiry
or after logout — and every page except login/logout sits behind one gate."""

import ast
import json
import sys
import time
import urllib.parse
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

from core import session_token  # noqa: E402

PAYLOAD = {"session_id": "abc123", "user_email": "someone@coresight.com",
           "user_display_name": "Someone", "login_at": "2026-12-06T00:00:00+00:00"}


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("AUTH_COOKIE_SECRET", "test-secret-one")
    monkeypatch.delenv("OIDC_CLIENT_SECRET", raising=False)


def test_signed_cookie_round_trips():
    body = session_token.verify_session(session_token.sign_session(PAYLOAD, 3600))
    assert body["user_email"] == PAYLOAD["user_email"]
    assert body["session_id"] == PAYLOAD["session_id"]
    assert body["exp"] > time.time()


def test_unsigned_json_cookie_is_rejected():
    forged = json.dumps({"session_id": "x", "user_email": "admin@coresight.com"})
    assert session_token.verify_session(forged) is None
    assert session_token.verify_session(urllib.parse.quote(forged)) is None


def test_changed_email_breaks_the_signature():
    value = session_token.sign_session(PAYLOAD, 3600)
    encoded, signature = value.split(".")
    body = json.loads(session_token._b64decode(encoded))
    body["user_email"] = "admin@coresight.com"
    tampered = session_token._b64encode(json.dumps(body).encode()) + "." + signature
    assert session_token.verify_session(tampered) is None


def test_signature_from_another_key_is_rejected(monkeypatch):
    value = session_token.sign_session(PAYLOAD, 3600)
    monkeypatch.setenv("AUTH_COOKIE_SECRET", "a-different-secret")
    assert session_token.verify_session(value) is None


def test_expired_cookie_is_rejected():
    assert session_token.verify_session(session_token.sign_session(PAYLOAD, -1)) is None


def test_no_secret_fails_closed(monkeypatch):
    value = session_token.sign_session(PAYLOAD, 3600)
    monkeypatch.delenv("AUTH_COOKIE_SECRET")
    assert session_token.verify_session(value) is None
    with pytest.raises(RuntimeError):
        session_token.sign_session(PAYLOAD, 3600)


def test_oidc_secret_is_the_fallback_key(monkeypatch):
    monkeypatch.delenv("AUTH_COOKIE_SECRET")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "oidc-secret")
    assert session_token.verify_session(session_token.sign_session(PAYLOAD, 3600))["session_id"] == "abc123"


@pytest.mark.parametrize("junk", ["", ".", "a.b.c", "é.é", None, 12, "%7B%7D"])
def test_junk_values_are_rejected(junk):
    assert session_token.verify_session(junk) is None


def test_logged_out_session_is_rejected(monkeypatch, tmp_path):
    from core import auth_manager
    monkeypatch.setattr(auth_manager, "_revoked_sessions_dir", lambda: str(tmp_path))
    value = urllib.parse.quote(session_token.sign_session(PAYLOAD, 3600))
    assert auth_manager.read_session_cookie(value)["user_email"] == PAYLOAD["user_email"]
    auth_manager.invalidate_session(PAYLOAD["session_id"], PAYLOAD["user_email"])
    assert auth_manager.read_session_cookie(value) is None


def test_quoted_cookie_value_is_accepted():
    from core import auth_manager
    value = '"' + session_token.sign_session(PAYLOAD, 3600) + '"'
    assert auth_manager._verified_cookie_payload(value)["session_id"] == "abc123"


def test_every_page_except_login_and_logout_is_gated():
    """main.py runs require_auth before pg.run() for every non-public page."""
    source = (APP / "main.py").read_text()
    tree = ast.parse(source)
    public = next(node for node in ast.walk(tree)
                  if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_PUBLIC_PAGES")
    assert ast.literal_eval(public.value) == {"", "login", "logout_bridge"}
    assert source.index("_require_auth(page=_gate_target)") < source.index("    pg.run()")


def test_logs_page_is_owner_only_and_fails_closed():
    source = (APP / "pages" / "logs.py").read_text()
    ast.parse(source)
    gate = source[source.index("_LOGS_OWNER_EMAIL ="):source.index("st.stop()", source.index("_LOGS_OWNER_EMAIL =")) + 9]
    assert 'require_auth(page="logs")' in gate
    assert "== _LOGS_OWNER_EMAIL" in gate
    assert "_logs_allowed = False" in gate
    assert "ENFORCE_PAGE_AUTH" not in source


@pytest.mark.parametrize("app_env,expected", [("staging", (False, False)), ("production", (False, False)),
                                              ("", (False, False)), ("LOCAL", (True, True))])
def test_auth_off_switches_only_work_locally(monkeypatch, app_env, expected):
    """AUTH_REQUIRE_AUTH_BYPASS / _LOG_ONLY used to disable sign-in in any environment."""
    from core import auth_manager
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("AUTH_REQUIRE_AUTH_BYPASS", "1")
    monkeypatch.setenv("AUTH_REQUIRE_AUTH_LOG_ONLY", "1")
    assert auth_manager._auth_off_switches() == expected
