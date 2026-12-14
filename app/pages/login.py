#!/usr/bin/env python3
"""
Login Page - Coresight Research Business Intelligence Platform
- Non-production (ENV / ENVIRONMENT / APP_ENV not ``production``) → OIDC
- Production (any of those set to ``production``) → JWT email/password (market-prod parity)
"""
import os
import json
import base64
import hashlib
import ipaddress
import requests
import traceback
import tempfile
import threading
from time import sleep, perf_counter
from datetime import datetime, timezone
from typing import Optional, Dict, Any, Union, Tuple
from urllib.parse import urlencode, urlsplit
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# ── Environment gate — must be read BEFORE any st.* call ──────────────────────
from core.auth_environment import IS_OIDC_ENV, is_production_deploy, idp_base_url

# ── OIDC Config — selected by ENVIRONMENT (env vars still override each value) ──
# If APP_ENV / ENVIRONMENT / ENV is 'staging' (or 'stg')       → stage3 IdP + stg client/secret + marketdata-stg
# If it is 'production' / 'prod' (or anything else = default)   → coresight.com + prod client/secret + marketdata
# Any single value can still be overridden by its own env var (IDP_BASE_URL,
# OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, OIDC_REDIRECT_URI, IDP_AUTHORIZE/TOKEN/USERINFO_URL).
_oidc_env_vals   = {os.getenv(_k, "").strip().lower() for _k in ("APP_ENV", "ENVIRONMENT", "ENV")}
_OIDC_IS_PROD    = bool(_oidc_env_vals & {"production", "prod"})
_OIDC_IS_STAGING = bool(_oidc_env_vals & {"staging", "stg"}) and not _OIDC_IS_PROD
if _OIDC_IS_STAGING:
    _DEF_CLIENT_ID     = "market-data"
    _DEF_CLIENT_SECRET = ""  # App Settings only, never in code
    _DEF_REDIRECT      = "https://marketdata-stg.coresight.com"
else:  # production (or default)
    _DEF_CLIENT_ID     = "market-data"
    _DEF_CLIENT_SECRET = ""  # App Settings only, never in code
    _DEF_REDIRECT      = "https://marketdata.coresight.com"
IDP_BASE_URL        = idp_base_url()   # shared with logout_bridge.py — must not diverge
IDP_AUTHORIZE_URL   = os.getenv("IDP_AUTHORIZE_URL")   or f"{IDP_BASE_URL}/csr-idp/authorize"
IDP_TOKEN_URL       = os.getenv("IDP_TOKEN_URL")       or f"{IDP_BASE_URL}/csr-idp/token"
IDP_USERINFO_URL    = os.getenv("IDP_USERINFO_URL")    or f"{IDP_BASE_URL}/wp-json/csr-idp/v1/userinfo"
OIDC_CLIENT_ID      = os.getenv("OIDC_CLIENT_ID")     or _DEF_CLIENT_ID
OIDC_CLIENT_SECRET  = os.getenv("OIDC_CLIENT_SECRET") or _DEF_CLIENT_SECRET  # empty: sign-in fails closed
OIDC_REDIRECT_URI   = os.getenv("OIDC_REDIRECT_URI")  or _DEF_REDIRECT
OIDC_SCOPE          = os.getenv("OIDC_SCOPE",          "openid profile email").strip()
OIDC_STATE_MAX_AGE_SECONDS = int(os.getenv("OIDC_STATE_MAX_AGE_SECONDS", "900"))
OIDC_RETURN_CONTEXT_MAX_AGE_SECONDS = int(
    os.getenv("OIDC_RETURN_CONTEXT_MAX_AGE_SECONDS", str(OIDC_STATE_MAX_AGE_SECONDS))
)
OIDC_HANDOFF_MAX_AGE_SECONDS = int(os.getenv("OIDC_HANDOFF_MAX_AGE_SECONDS", "180"))
OIDC_EXCHANGE_CACHE_RETRY_DELAYS = [
    float(value.strip())
    for value in os.getenv("OIDC_EXCHANGE_CACHE_RETRY_DELAYS", "0.15,0.25,0.35,0.5").split(",")
    if value.strip()
]
POST_LOGIN_REDIRECT_DELAY_MS = int(os.getenv("POST_LOGIN_REDIRECT_DELAY_MS", "300"))

# ── Portal access: email gate ─────────────────────────────────────────────────
# Sign-in is normally restricted to @coresight.com addresses. Named external
# guests (clients, partners, test accounts) are allowed through by exact email.
# They must already have an account on the IdP (coresight.com WordPress) —
# this list only stops the portal from bouncing them after a valid login.
#
# Add more without a redeploy via EXTERNAL_USER_ALLOWLIST (comma-separated).
ALLOWED_EMAIL_DOMAINS = ("@coresight.com",)

_EXTERNAL_USER_ALLOWLIST_DEFAULT = (
    "companytest1@test.com",      # test account — WP user 107601
    "jamesd.cook@jll.com",        # JLL — WP user 83556
    "keisha.virtue@jll.com",      # JLL — WP user 107626
)

EXTERNAL_USER_ALLOWLIST = frozenset(
    e.strip().lower()
    for e in (
        *_EXTERNAL_USER_ALLOWLIST_DEFAULT,
        *os.getenv("EXTERNAL_USER_ALLOWLIST", "").split(","),
    )
    if e.strip()
)


def is_email_allowed(user_email: str) -> bool:
    """True when this email may sign in to the portal."""
    if not user_email:
        return False
    email = user_email.strip().lower()
    if email.endswith(ALLOWED_EMAIL_DOMAINS):
        return True
    return email in EXTERNAL_USER_ALLOWLIST


# ── JWT Config (only used when IS_OIDC_ENV=False) ─────────────────────────────
AUTH_URL      = os.getenv("AUTH_URL", "").strip()
AUTH_URL_PAID = os.getenv("AUTH_URL_PAID", "https://stage.coresight.com/wp-json").strip()

APP_DIR = Path(__file__).parent.parent

# ── OIDC: module-level exchange lock + cache ───────────────────────────────────
if IS_OIDC_ENV:
    _oidc_exchange_lock: threading.Lock = threading.Lock()
    _oidc_exchange_cache: Dict[str, Dict[str, Any]] = {}
    # Durable background-exchange registry: the single-use token POST runs in a
    # daemon thread that OUTLIVES this UI run, so a rerun-storm / dropped WebSocket
    # cannot strand the code. Result lands in the file+process cache above; any
    # (reconnected) run polls it and completes. Exactly-once is enforced by an
    # atomic file claim (see _try_claim_exchange). Terminal failures recorded here.
    _oidc_bg_error: Dict[str, str] = {}

import streamlit as st
import streamlit.components.v1 as _st_components

from utils.server_logger import log_structured_error, log_error
try:
    from utils.server_logger import log_warning as slog_warning, log_error as slog_error, log_timing
except ImportError:
    def slog_warning(msg): pass
    def slog_error(msg): pass
    def log_timing(operation, elapsed_ms, details="", level="INFO"): pass

# One-time (per process) visibility into which IdP/client this deployment is wired
# to — invaluable for confirming STG→stage3 vs PROD→coresight.com. Never logs the
# secret value; only whether it is SET. os.environ sentinel survives Streamlit reruns.
if IS_OIDC_ENV and os.environ.get("_OIDC_CFG_LOGGED") != "1":
    try:
        slog_warning(
            f"[OIDC] active config | env_mode={'staging' if _OIDC_IS_STAGING else 'production'} "
            f"| idp_base={IDP_BASE_URL} | token_url={IDP_TOKEN_URL} "
            f"| client_id={OIDC_CLIENT_ID} | redirect_uri={OIDC_REDIRECT_URI} "
            f"| client_secret={'SET' if OIDC_CLIENT_SECRET else 'MISSING!!'}"
        )
        os.environ["_OIDC_CFG_LOGGED"] = "1"
    except Exception:
        pass

from core import auth_manager
from core.auth_manager import (
    login_user,
    is_authenticated,
    get_current_domain,
    get_or_create_auth_flow_id,
    get_auth_flow_id,
    render_auth_cookie_handoff_redirect,
    _auth_request_meta,
)
from components.styles import hide_sidebar


# =============================================================================
# OIDC UTILITIES  (staging / local only)
# =============================================================================

def _random_urlsafe(nbytes: int = 32) -> str:
    return base64.urlsafe_b64encode(os.urandom(nbytes)).decode().rstrip("=")

def _b64url_encode_bytes(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")

def _b64url_decode_to_bytes(data: str) -> bytes:
    data = (data or "").strip()
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))

def _encode_state_payload(payload: Dict[str, Any]) -> str:
    return _b64url_encode_bytes(json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode())

def _decode_state_payload(token: str) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(_b64url_decode_to_bytes(token).decode())
        if not isinstance(payload, dict):
            return None
        ts = int(payload.get("ts", 0))
        if not ts or (int(datetime.now(timezone.utc).timestamp()) - ts) > OIDC_STATE_MAX_AGE_SECONDS:
            slog_warning("[OIDC] state payload expired")
            return None
        return payload
    except Exception as e:
        slog_warning(f"[OIDC] failed to decode state: {e}")
        return None

def _decode_jwt_payload_unverified(jwt_token: str) -> Dict[str, Any]:
    if not jwt_token or jwt_token.count(".") < 2:
        return {}
    try:
        data = json.loads(_b64url_decode_to_bytes(jwt_token.split(".")[1]).decode())
        return data if isinstance(data, dict) else {}
    except Exception as e:
        slog_warning(f"[OIDC] failed to decode id_token: {e}")
        return {}

def _get_query_params() -> Dict[str, Any]:
    try:
        def _safe(v): return v[0] if isinstance(v, list) else v
        return {k: _safe(v) for k, v in dict(st.query_params).items()}
    except Exception:
        return {}


def _ephemeral_cache_path(prefix: str, key: str) -> str:
    digest = hashlib.sha256(f"{prefix}:{key}".encode()).hexdigest()[:24]
    return os.path.join(tempfile.gettempdir(), f"_oidc_{prefix}_{digest}.json")


def _write_ephemeral_cache(prefix: str, key: str, data: Dict[str, Any]) -> None:
    try:
        path = _ephemeral_cache_path(prefix, key)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle)
    except Exception as e:
        slog_warning(f"[OIDC] failed to write {prefix} cache: {e}")


def _read_ephemeral_cache(
    prefix: str,
    key: str,
    max_age_seconds: int,
    consume: bool = False,
) -> Optional[Dict[str, Any]]:
    path = _ephemeral_cache_path(prefix, key)
    try:
        if not os.path.exists(path):
            return None
        if (datetime.now().timestamp() - os.path.getmtime(path)) > max_age_seconds:
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        with open(path, "r") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception as e:
        slog_warning(f"[OIDC] failed to read {prefix} cache: {e}")
        return None
    finally:
        if consume:
            try:
                os.unlink(path)
            except OSError:
                pass


def _get_request_origin() -> str:
    try:
        headers = st.context.headers
        for header_name in ("origin", "referer"):
            raw = (headers.get(header_name) or "").split(",", 1)[0].strip()
            if not raw:
                continue
            parsed = urlsplit(raw)
            if parsed.scheme in ("http", "https") and parsed.netloc:
                return f"{parsed.scheme}://{parsed.netloc}"

        host = (
            headers.get("x-forwarded-host")
            or headers.get("host")
            or ""
        ).split(",", 1)[0].strip()
        if not host:
            return ""

        proto = (
            headers.get("x-forwarded-proto")
            or headers.get("x-scheme")
            or ""
        ).split(",", 1)[0].strip().lower()

        hostname = host.split(":", 1)[0].strip().lower()
        if proto not in ("http", "https"):
            proto = "http"
            try:
                ip = ipaddress.ip_address(hostname)
                if not (ip.is_private or ip.is_loopback):
                    proto = "https"
            except ValueError:
                if hostname not in ("localhost", "127.0.0.1", "0.0.0.0"):
                    proto = "https"

        return f"{proto}://{host}"
    except Exception:
        return ""


def _normalize_origin(origin: str) -> str:
    try:
        parsed = urlsplit(origin or "")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""
        hostname = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return f"{parsed.scheme}://{hostname}:{port}"
    except Exception:
        return ""


def _is_allowed_return_origin(origin: str) -> bool:
    try:
        parsed = urlsplit(origin or "")
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        if parsed.username or parsed.password or parsed.path not in ("", "/"):
            return False

        hostname = (parsed.hostname or "").lower()
        if hostname in ("localhost", "127.0.0.1", "0.0.0.0"):
            return True
        if hostname.endswith(".coresight.com"):
            return True

        try:
            ip = ipaddress.ip_address(hostname)
            return ip.is_private or ip.is_loopback
        except ValueError:
            return False
    except Exception:
        return False


def _stash_return_origin() -> Optional[str]:
    origin = _get_request_origin()
    if not origin or not _is_allowed_return_origin(origin):
        slog_warning(f"[OIDC] no valid return origin captured | origin={origin!r}")
        return None

    key = _random_urlsafe(18)
    slog_warning(f"[OIDC] captured return origin | origin={origin!r} | key={key[:8]}...")
    _write_ephemeral_cache(
        "return",
        key,
        {
            "origin": origin,
            "ts": int(datetime.now(timezone.utc).timestamp()),
        },
    )
    return key


def _consume_handoff_token_data(handoff_key: str) -> Optional[Dict[str, Any]]:
    payload = _read_ephemeral_cache(
        "handoff",
        handoff_key,
        OIDC_HANDOFF_MAX_AGE_SECONDS,
        consume=True,
    )
    if not isinstance(payload, dict):
        return None

    token_data = payload.get("token_data")
    return token_data if isinstance(token_data, dict) else None


def _maybe_redirect_oidc_handoff(token_data: Dict[str, Any], state_payload: Dict[str, Any]) -> bool:
    return_key = (state_payload or {}).get("rk")
    if not return_key:
        return False

    return_payload = _read_ephemeral_cache(
        "return",
        return_key,
        OIDC_RETURN_CONTEXT_MAX_AGE_SECONDS,
        consume=True,
    )
    return_origin = (return_payload or {}).get("origin", "")
    current_origin = _get_request_origin()
    slog_warning(
        f"[OIDC] handoff check | current={current_origin!r} | return={return_origin!r} | "
        f"return_key={str(return_key)[:8]}..."
    )
    if not return_origin or not current_origin:
        return False
    if not _is_allowed_return_origin(return_origin):
        slog_warning(f"[OIDC] ignoring unsafe return origin: {return_origin!r}")
        return False
    if _normalize_origin(return_origin) == _normalize_origin(current_origin):
        return False

    handoff_key = _random_urlsafe(18)
    _write_ephemeral_cache(
        "handoff",
        handoff_key,
        {
            "token_data": token_data,
            "ts": int(datetime.now(timezone.utc).timestamp()),
        },
    )
    handoff_url = f"{return_origin.rstrip('/')}/?{urlencode({'oidc_handoff': handoff_key})}"
    slog_warning(
        f"[OIDC] handing login back to original host | current={current_origin!r} | "
        f"return={return_origin!r}"
    )
    st.markdown(
        f'<meta http-equiv="refresh" content="0; url={handoff_url}">',
        unsafe_allow_html=True,
    )
    st.stop()
    return True


def _process_oidc_handoff() -> bool:
    handoff_key = (_get_query_params().get("oidc_handoff") or "").strip()
    if not handoff_key:
        return False

    if st.session_state.get("__completed_oidc_handoff_key") == handoff_key:
        cached = st.session_state.get("__completed_oidc_handoff_token_data")
        if isinstance(cached, dict):
            slog_warning("[OIDC] completing cached host handoff login")
            _complete_oidc_login(cached)
            return True

    if st.session_state.get("__failed_oidc_handoff_key") == handoff_key:
        return False

    token_data = _consume_handoff_token_data(handoff_key)
    if not token_data:
        st.session_state["__failed_oidc_handoff_key"] = handoff_key
        st.session_state["_oidc_login_error"] = "Login session expired. Please sign in again."
        slog_warning("[OIDC] host handoff missing or expired")
        return False

    st.session_state["__completed_oidc_handoff_key"] = handoff_key
    st.session_state["__completed_oidc_handoff_token_data"] = token_data
    slog_warning("[OIDC] completing host handoff login")
    _complete_oidc_login(token_data)
    return True


def _process_post_logout_return() -> bool:
    return_key = (_get_query_params().get("oidc_post_logout") or "").strip()
    if not return_key:
        return False
    if st.session_state.get("__completed_oidc_post_logout_key") == return_key:
        return False

    st.session_state["__completed_oidc_post_logout_key"] = return_key
    return_payload = _read_ephemeral_cache(
        "logout_return",
        return_key,
        OIDC_RETURN_CONTEXT_MAX_AGE_SECONDS,
        consume=True,
    )
    return_origin = (return_payload or {}).get("origin", "")
    current_origin = _get_request_origin()
    if not return_origin or not current_origin:
        return False
    if not _is_allowed_return_origin(return_origin):
        slog_warning(f"[OIDC] ignoring unsafe post-logout return origin: {return_origin!r}")
        return False
    if _normalize_origin(return_origin) == _normalize_origin(current_origin):
        return False

    logout_return_url = f"{return_origin.rstrip('/')}/"
    slog_warning(
        f"[OIDC] returning post-logout browser to original host | current={current_origin!r} | "
        f"return={return_origin!r}"
    )
    st.markdown(
        f'<meta http-equiv="refresh" content="0; url={logout_return_url}">',
        unsafe_allow_html=True,
    )
    st.stop()
    return True

def _exchange_cache_path(code: str) -> str:
    h = hashlib.sha256(code.encode()).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f"_oidc_xch_{h}.json")

def _write_exchange_file_cache(code: str, data: dict) -> None:
    try:
        path = _exchange_cache_path(code)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
    except Exception:
        pass

def _read_exchange_file_cache(code: str) -> Optional[Dict[str, Any]]:
    try:
        path = _exchange_cache_path(code)
        if os.path.exists(path):
            if (datetime.now().timestamp() - os.path.getmtime(path)) > 300:
                try: os.unlink(path)
                except OSError: pass
                return None
            with open(path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
    except Exception:
        pass
    return None

def _build_authorize_url(force_login: bool = False) -> str:
    start = perf_counter()
    nonce = _random_urlsafe(24)
    cv    = _random_urlsafe(32)
    state_payload = {
        "nonce": nonce,
        "cv": cv,
        "ru": OIDC_REDIRECT_URI,
        "ts": int(datetime.now(timezone.utc).timestamp()),
    }
    return_key = _stash_return_origin()
    if return_key:
        state_payload["rk"] = return_key
    params = {
        "client_id": OIDC_CLIENT_ID,
        "redirect_uri": OIDC_REDIRECT_URI,
        "response_type": "code",
        "scope": OIDC_SCOPE,
        "state": _encode_state_payload(state_payload),
        "nonce": nonce,
        "code_challenge": cv,
        "code_challenge_method": "plain",
    }
    if force_login:
        params["prompt"] = "login"
    slog_warning(f"[OIDC] authorize URL | client={OIDC_CLIENT_ID} redirect={OIDC_REDIRECT_URI}")
    url = f"{IDP_AUTHORIZE_URL}?{urlencode(params)}"
    log_timing("OIDC_BUILD_AUTHORIZE_URL", (perf_counter() - start) * 1000, f"force_login={force_login}")
    return url


def _wait_for_cookie_flush(flow: str) -> None:
    if POST_LOGIN_REDIRECT_DELAY_MS <= 0:
        return
    wait_start = perf_counter()
    sleep(POST_LOGIN_REDIRECT_DELAY_MS / 1000.0)
    log_timing(
        "AUTH_POST_LOGIN_REDIRECT_WAIT",
        (perf_counter() - wait_start) * 1000,
        f"flow={flow} configured_ms={POST_LOGIN_REDIRECT_DELAY_MS}",
    )

def _exchange_code_for_tokens(code: str, state_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    start = perf_counter()
    _cache_key = "__oidc_exchange_result"

    cached = st.session_state.get(_cache_key)
    if isinstance(cached, dict) and cached.get("_for_code") == code:
        log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "cache=session_state")
        return {k: v for k, v in cached.items() if k != "_for_code"}
    proc = _oidc_exchange_cache.get(code)
    if isinstance(proc, dict):
        log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "cache=process")
        return {k: v for k, v in proc.items() if k != "_for_code"}
    fc = _read_exchange_file_cache(code)
    if isinstance(fc, dict):
        log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "cache=file")
        return fc

    lock_wait_start = perf_counter()
    if not _oidc_exchange_lock.acquire(timeout=25):
        slog_error("[OIDC] exchange lock timeout")
        st.error("Login timed out. Please try again.")
        return None
    try:
        log_timing("OIDC_EXCHANGE_LOCK_WAIT", (perf_counter() - lock_wait_start) * 1000)
        # Double-check after lock
        cached = st.session_state.get(_cache_key)
        if isinstance(cached, dict) and cached.get("_for_code") == code:
            log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "cache=session_state_after_lock")
            return {k: v for k, v in cached.items() if k != "_for_code"}
        proc = _oidc_exchange_cache.get(code)
        if isinstance(proc, dict):
            log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "cache=process_after_lock")
            return {k: v for k, v in proc.items() if k != "_for_code"}
        fc = _read_exchange_file_cache(code)
        if isinstance(fc, dict):
            log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "cache=file_after_lock")
            return fc

        cv = state_payload.get("cv")
        redirect_uri = state_payload.get("ru") or OIDC_REDIRECT_URI
        if not cv:
            slog_error("[OIDC] missing code_verifier")
            st.error("Missing PKCE verifier. Please try again.")
            return None

        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": OIDC_CLIENT_ID,
            "code_verifier": cv,
        }
        if OIDC_CLIENT_SECRET:
            form["client_secret"] = OIDC_CLIENT_SECRET

        slog_warning(f"[OIDC] token exchange → {IDP_TOKEN_URL} | code={code[:12]}...")
        try:
            http_start = perf_counter()
            resp = requests.post(IDP_TOKEN_URL,
                                 headers={"Accept": "application/json",
                                          "Content-Type": "application/x-www-form-urlencoded"},
                                 data=form, timeout=20, allow_redirects=False)
            log_timing("OIDC_TOKEN_HTTP", (perf_counter() - http_start) * 1000, f"status={resp.status_code}")
            slog_warning(f"[OIDC] token exchange status={resp.status_code}")

            if resp.status_code != 200:
                try: payload = resp.json()
                except Exception: payload = {"raw": resp.text[:500]}
                if isinstance(payload, dict) and payload.get("error") == "invalid_grant":
                    for retry_delay in OIDC_EXCHANGE_CACHE_RETRY_DELAYS:
                        fc = _read_exchange_file_cache(code)
                        if isinstance(fc, dict): return fc
                        proc = _oidc_exchange_cache.get(code)
                        if isinstance(proc, dict): return {k: v for k, v in proc.items() if k != "_for_code"}
                        sleep(retry_delay)
                slog_error(f"[OIDC] token exchange FAILED | {payload}")
                st.error(f"Token exchange failed: {payload}")
                return None

            data = resp.json()
            if not isinstance(data, dict):
                slog_error("[OIDC] token payload not a dict")
                return None
            _write_exchange_file_cache(code, data)
            _oidc_exchange_cache[code] = {**data, "_for_code": code}
            st.session_state[_cache_key] = {**data, "_for_code": code}
            slog_warning(f"[OIDC] token exchange SUCCESS | keys={list(data.keys())}")
            log_timing("OIDC_TOKEN_EXCHANGE", (perf_counter() - start) * 1000, "result=success")
            return data
        except requests.RequestException as e:
            slog_error(f"[OIDC] request error: {e}")
            st.error(f"Token request error: {e}")
            return None
    finally:
        _oidc_exchange_lock.release()


# ── Durable exactly-once + background exchange ────────────────────────────────
# The single-use token exchange runs in a daemon thread that OUTLIVES the UI run.
# Exactly-once is enforced by an ATOMIC FILE CLAIM (O_CREAT|O_EXCL) keyed by the
# code — process-safe, so a rerun-storm / reconnect / second worker can never
# double-POST (which is what produced invalid_grant). The claimer POSTs once;
# everyone else just polls the durable cache and completes.
def _claim_path(code: str) -> str:
    h = hashlib.sha256(code.encode()).hexdigest()[:16]
    return os.path.join(tempfile.gettempdir(), f"_oidc_claim_{h}")


def _try_claim_exchange(code: str) -> bool:
    """Atomically claim the right to POST `code`. True → THIS caller runs the
    exchange; False → someone already owns it (poll the cache instead). A stale
    claim (>25s, the claimer died) is stolen so a broken attempt can still recover."""
    path = _claim_path(code)
    def _create() -> None:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, str(int(datetime.now(timezone.utc).timestamp())).encode())
        finally:
            os.close(fd)
    try:
        _create()
        return True
    except FileExistsError:
        try:
            if (datetime.now().timestamp() - os.path.getmtime(path)) > 25:
                os.unlink(path)
                _create()
                slog_warning(f"[OIDC] stole stale exchange claim (prior attempt died) | code={code[:12]}")
                return True
        except Exception:
            pass
        return False
    except Exception:
        return False


def _lookup_exchange_result(code: str) -> Optional[Dict[str, Any]]:
    """Raw token payload for `code` from any durable cache (session→process→file),
    or None. Cheap; polled on every callback rerun."""
    try:
        c = st.session_state.get("__oidc_exchange_result")
        if isinstance(c, dict) and c.get("_for_code") == code:
            return {k: v for k, v in c.items() if k != "_for_code"}
    except Exception:
        pass
    p = _oidc_exchange_cache.get(code)
    if isinstance(p, dict):
        return {k: v for k, v in p.items() if k != "_for_code"}
    f = _read_exchange_file_cache(code)
    if isinstance(f, dict):
        return f
    return None


def _background_exchange_worker(code: str, state_payload: Dict[str, Any]) -> None:
    """Perform the OIDC token exchange in a detached daemon thread. MUST NOT touch
    any Streamlit API (st.*) — it runs outside the ScriptRunner and must survive
    the UI run being torn down by a rerun-storm / dropped WebSocket. Writes the
    result to the durable file+process caches; records failures in _oidc_bg_error.
    The single-use code is POSTed exactly once (never re-POSTed → no invalid_grant)."""
    _w_start = perf_counter()
    try:
        cv = (state_payload or {}).get("cv")
        redirect_uri = (state_payload or {}).get("ru") or OIDC_REDIRECT_URI
        if not cv:
            _oidc_bg_error[code] = "missing_verifier"
            slog_error(f"[OIDC] bg exchange ABORT | code={code[:12]} | reason=missing_verifier")
            return
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": OIDC_CLIENT_ID,
            "code_verifier": cv,
        }
        if OIDC_CLIENT_SECRET:
            form["client_secret"] = OIDC_CLIENT_SECRET
        slog_warning(f"[OIDC] bg token exchange → {IDP_TOKEN_URL} | code={code[:12]}...")
        http_start = perf_counter()
        resp = requests.post(
            IDP_TOKEN_URL,
            headers={"Accept": "application/json",
                     "Content-Type": "application/x-www-form-urlencoded"},
            data=form, timeout=20, allow_redirects=False,
        )
        _http_ms = (perf_counter() - http_start) * 1000
        log_timing("OIDC_TOKEN_HTTP", _http_ms, f"status={resp.status_code} bg=1")
        slog_warning(f"[OIDC] bg token exchange status={resp.status_code} | code={code[:12]} | {_http_ms:.0f}ms")
        if resp.status_code != 200:
            try: _err_body = resp.json()
            except Exception: _err_body = {"raw": (resp.text or "")[:300]}
            _oidc_bg_error[code] = f"status_{resp.status_code}"
            slog_error(f"[OIDC] bg token exchange FAILED | code={code[:12]} | status={resp.status_code} | body={_err_body}")
            return
        data = resp.json()
        if not isinstance(data, dict):
            _oidc_bg_error[code] = "bad_payload"
            slog_error(f"[OIDC] bg token exchange bad_payload (non-dict) | code={code[:12]}")
            return
        _write_exchange_file_cache(code, data)          # durable — survives UI teardown
        _oidc_exchange_cache[code] = {**data, "_for_code": code}
        slog_warning(
            f"[OIDC] bg token exchange SUCCESS | code={code[:12]} | keys={list(data.keys())} "
            f"| total={(perf_counter() - _w_start) * 1000:.0f}ms"
        )
    except Exception as e:
        _oidc_bg_error[code] = f"exc_{type(e).__name__}"
        try:
            log_structured_error(e, page="login", component="_background_exchange_worker",
                                 operation="oidc_token_exchange", context=f"code={code[:12]}")
        except Exception:
            try: slog_error(f"[OIDC] bg token exchange EXCEPTION | code={code[:12]} | {type(e).__name__}: {e}")
            except Exception: pass


def _ensure_background_exchange(code: str, state_payload: Dict[str, Any]) -> str:
    """Idempotently ensure the durable background exchange for `code` is running.
    Returns 'done' (result cached), 'error' (terminal failure recorded), or
    'inflight' (running / just started — poll+rerun). The atomic file claim
    guarantees the single-use code is POSTed AT MOST ONCE across all
    sessions/reruns/processes — a reconnect resumes, it never re-POSTs."""
    # Bound the in-memory caches (the file cache, 300s TTL, is the durable store).
    # Only ever evicts the OLDEST entries — never the code being processed now, which
    # was just inserted — so an active login can never lose its result to eviction.
    for _d in (_oidc_exchange_cache, _oidc_bg_error):
        if len(_d) > 500:
            for _k in list(_d.keys())[:len(_d) - 500]:
                _d.pop(_k, None)
    if _lookup_exchange_result(code) is not None:
        return "done"
    if code in _oidc_bg_error:
        return "error"
    cv = (state_payload or {}).get("cv")
    if cv and _try_claim_exchange(code):
        slog_warning(f"[OIDC] claimed exchange → spawning bg worker | code={code[:12]}")
        threading.Thread(
            target=_background_exchange_worker, args=(code, state_payload), daemon=True
        ).start()
    return "inflight"


def _fetch_userinfo(access_token: str, id_token: str = "") -> Optional[Dict[str, Any]]:
    def _try(url, headers, label):
        try:
            t0 = perf_counter()
            resp = requests.get(url, headers=headers, timeout=20)
            ms = int((perf_counter() - t0) * 1000)
            slog_warning(f"[OIDC][USERINFO][{label}] HTTP {resp.status_code} ({ms}ms)")
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, dict):
                    return data
        except Exception as e:
            slog_warning(f"[OIDC][USERINFO][{label}] error: {e}")
        return None

    base = {"Accept": "application/json"}
    if access_token:
        r = _try(IDP_USERINFO_URL, {**base, "Authorization": f"Bearer {access_token}"}, "ACCESS_TOKEN")
        if r: return r
    if id_token:
        r = _try(IDP_USERINFO_URL, {**base, "Authorization": f"Bearer {id_token}"}, "ID_TOKEN")
        if r: return r
    return None

def _build_token_data(token_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    start = perf_counter()
    access_token = token_payload.get("access_token", "")
    id_token     = token_payload.get("id_token", "")
    if not access_token or not id_token:
        slog_error(f"[OIDC] missing tokens | keys={list(token_payload.keys())}")
        return None

    claims  = _decode_jwt_payload_unverified(id_token)
    wp_data = claims.get("data") or {}
    wp_user = (wp_data.get("wp_user") if isinstance(wp_data, dict) else {}) or {}
    wp_user_id = wp_data.get("user_id") if isinstance(wp_data, dict) else None

    userinfo: Dict[str, Any] = {}
    user_email = (
        claims.get("email")
        or claims.get("user_email")
        or wp_user.get("email")
        or wp_user.get("username")
        or ""
    )
    user_display_name = (wp_user.get("name") or wp_user.get("display") or "")
    user_nicename = (wp_user.get("username") or "")

    if not user_email or not user_display_name or not user_nicename:
        userinfo = _fetch_userinfo(access_token, id_token) or {}
        user_email = (userinfo.get("email") or userinfo.get("user_email") or user_email)
        if not user_email and isinstance(userinfo.get("wp_user"), dict):
            user_email = userinfo["wp_user"].get("email") or userinfo["wp_user"].get("username") or ""
        user_display_name = user_display_name or userinfo.get("name") or user_email
        user_nicename = user_nicename or userinfo.get("nickname") or user_email

    slog_warning(f"[OIDC] resolved email={user_email!r} wp_user_id={wp_user_id!r}")
    if not user_email:
        slog_error(f"[OIDC] could not resolve email | claims_keys={list(claims.keys())}")
        st.error("Could not determine your email from login. Please contact support.")
        return None

    if not user_display_name:
        user_display_name = user_email
    if not user_nicename:
        user_nicename = user_email

    log_timing(
        "OIDC_BUILD_TOKEN_DATA",
        (perf_counter() - start) * 1000,
        f"used_userinfo={bool(userinfo)}",
    )

    return {
        "user_email": user_email,
        "user_display_name": user_display_name,
        "user_nicename": user_nicename,
        "token": access_token,
        "id_token": id_token,
        "wp_user_id": wp_user_id,
    }


def _make_loading_overlay(message: str) -> str:
    return (
        "<style>"
        "#csr-loading-overlay {"
        "position:fixed;inset:0;z-index:999999;background:#ffffff;"
        "display:flex;flex-direction:column;align-items:center;justify-content:center;"
        "font-family:Inter,sans-serif;}"
        "#csr-loading-overlay img{width:180px;margin-bottom:32px;}"
        ".csr-spinner{width:40px;height:40px;border:3px solid #f0f0f0;"
        "border-top-color:#D62E2F;border-radius:50%;"
        "animation:csr-spin 0.8s linear infinite;}"
        "@keyframes csr-spin{to{transform:rotate(360deg);}}"
        ".csr-loading-text{margin-top:16px;color:#888;font-size:14px;letter-spacing:0.3px;}"
        "</style>"
        '<div id="csr-loading-overlay">'
        '<img src="https://production-wordpress-cdn-dpa0g9bzd7b3h7gy.z03.azurefd.net'
        '/wp-content/uploads/2023/12/coresight-logo-1.png"'
        ' onerror="this.style.display=\'none\'" />'
        '<div class="csr-spinner"></div>'
        f'<div class="csr-loading-text">{message}</div>'
        "</div>"
    )


def _complete_oidc_login(token_data: Dict[str, Any]) -> None:
    start = perf_counter()
    _flow_id = get_or_create_auth_flow_id()
    log_timing(
        "AUTH_LOGIN_COMPLETE_START",
        0,
        f"{_auth_request_meta()} user={token_data.get('user_email', '?')}",
        level="WARNING",
    )
    user_email        = token_data.get("user_email", "")
    token             = token_data.get("token", "")
    id_token          = token_data.get("id_token", "")
    wp_user_id        = token_data.get("wp_user_id")
    user_nicename     = token_data.get("user_nicename", "")
    user_display_name = token_data.get("user_display_name", "")

    if not is_email_allowed(user_email):
        slog_error(f"[OIDC] access denied — email={user_email!r}")

        # ======================================================================
        # CRITICAL: Mark this code as DENIED to prevent infinite reprocessing
        # ======================================================================
        _denied_code = st.session_state.get("__oidc_processing_code") or _cb_code
        if _denied_code:
            _denied_dict = st.session_state.get("__oidc_denied_codes_dict", {})
            _denied_dict[_denied_code] = True
            st.session_state["__oidc_denied_codes_dict"] = _denied_dict
            slog_warning(f"[OIDC_DENY] marked code as denied | code={_denied_code[:16]}... | denied_codes_count={len(_denied_dict)}")

        # Clear all OIDC processing state to prevent re-entry
        for _key in [
            "__oidc_processing_code",
            "__oidc_processing_started_at",
            "__completed_oidc_code",
            "__completed_oidc_token_data",
            "__oidc_exchange_result",
        ]:
            st.session_state.pop(_key, None)

        slog_warning(f"[OIDC_DENY] access denied | user={user_email} | logging_out_from_idp")
        # CRITICAL: Redirect to IdP logout to clear the user's session at coresight.com
        # Otherwise the IdP will keep returning codes for the same user on next login attempt

        # Build logout URL with id_token_hint for proper IdP logout
        id_token = token_data.get("id_token", "") if isinstance(token_data, dict) else ""
        logout_params = {"post_logout_redirect_uri": OIDC_REDIRECT_URI}
        if id_token:
            logout_params["id_token_hint"] = id_token
            slog_warning(f"[OIDC_DENY] id_token found for logout hint")
        else:
            slog_warning(f"[OIDC_DENY] WARNING: id_token NOT found - IdP logout may not work properly")

        query_string = urlencode(logout_params)
        idp_logout_url = f"{IDP_BASE_URL}/csr-idp/logout/?{query_string}"
        slog_warning(f"[OIDC_DENY] IdP logout URL built | url={idp_logout_url[:100]}...")

        # Use meta refresh (DOMPurify allows it, unlike scripts)
        st.markdown(
            f'<meta http-equiv="refresh" content="0; url={idp_logout_url}">',
            unsafe_allow_html=True
        )
        slog_warning(f"[OIDC_DENY] meta refresh logout redirect injected")
        st.stop()

    login_start = perf_counter()
    result = login_user(user_email=user_email, user_nicename=user_nicename,
                        user_display_name=user_display_name, token=token,
                        id_token=id_token, wp_user_id=wp_user_id)
    log_timing(
        "OIDC_LOGIN_USER",
        (perf_counter() - login_start) * 1000,
        f"{_auth_request_meta()} user={user_email} success={result.success} "
        f"session_id={(result.session_id or '')[:8]}",
    )
    if result.success:
        slog_warning(
            f"[OIDC] login complete | auth_flow_id={_flow_id} | user={user_email} → cookie handoff"
        )
        st.session_state.pop("__logout_guard", None)
        st.session_state.pop("__logout_oidc_redirect_started", None)
        st.session_state.pop("_auth_invalidated", None)
        for _key in [
            "__oidc_cb_code", "__oidc_cb_state", "__oidc_cb_error",
            "__oidc_cb_error_desc", "__oidc_cb_captured", "__oidc_processing_code",
            "__oidc_processing_started_at", "__completed_oidc_handoff_key",
            "__completed_oidc_handoff_token_data", "__failed_oidc_handoff_key",
            "__completed_oidc_post_logout_key"
        ]:
            st.session_state.pop(_key, None)
        log_timing("OIDC_COMPLETE_LOGIN", (perf_counter() - start) * 1000, f"user={user_email}")
        render_auth_cookie_handoff_redirect(
            target_path=auth_manager.HOME_PATH,
            message="Completing sign-in…",
        )
        st.stop()
    else:
        slog_error(f"[OIDC] login_user failed | {result.error_message}")
        st.error(result.error_message or "Login failed. Please try again.")


# =============================================================================
# JWT UTILITIES  (production only)
# =============================================================================

class _SimpleLogger:
    def error(self, msg, *a, **kw):
        try: log_error(msg)
        except Exception: pass

_log = _SimpleLogger()

def _exc() -> str:
    try: return "".join(traceback.format_exc(limit=2))
    except Exception: return ""

def _as_str(x) -> str:
    return "" if x is None else (x if isinstance(x, str) else str(x))

def sanitize_username(u) -> str:
    s = _as_str(u)
    return s.strip()

def sanitize_password(p) -> str:
    if p is None: return ""
    if isinstance(p, bytes): return p.decode("utf-8", errors="replace")
    return str(p)

def _has_quote(s: str) -> bool:
    return isinstance(s, str) and ("'" in s or '"' in s)

def _no_trailing_slash(url: str) -> str:
    return (url[:-1] if url.endswith("/") else url) if url else url

def _wpjson_base(api_url: str):
    if not api_url: return None
    url   = _no_trailing_slash(api_url)
    lower = url.lower()
    tok   = "/jwt-auth/v1/token"
    if lower.endswith(tok):
        base = url[:-len(tok)]
        return _no_trailing_slash(base + "/wp-json") if "/wp-json" not in base.lower() else _no_trailing_slash(base)
    if "/wp-json" in lower:
        return _no_trailing_slash(url.split("/wp-json")[0] + "/wp-json")
    return _no_trailing_slash(url + "/wp-json")

def _auth_endpoint():
    base = _wpjson_base(AUTH_URL_PAID) or _wpjson_base(AUTH_URL)
    return f"{base}/jwt-auth/v1/token" if base else None

def _build_wire_json(payload: dict) -> Tuple[str, str]:
    raw  = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    wire = raw.replace('\\"', '\\u0022').replace("'", "\\u0027")
    return raw, wire

def _escape_for_unslash(value: str) -> str:
    v = (value or "").replace("\\", "\\\\")
    return v.replace('"', '\\"').replace("'", "\\'")

def _send_json_wire(url, payload, timeout=12):
    try:
        _, wire = _build_wire_json(payload)
        resp = requests.post(url, data=wire,
                             headers={"Accept": "application/json",
                                      "Content-Type": "application/json; charset=utf-8"},
                             timeout=timeout, allow_redirects=False)
        return resp, "json-wire"
    except Exception as e:
        log_structured_error(e, page="login", component="_send_json_wire", operation="HTTP_POST")
        return None, "json-wire"

def _send_json_raw(url, payload, timeout=12):
    try:
        resp = requests.post(url, json=payload,
                             headers={"Accept": "application/json"},
                             timeout=timeout, allow_redirects=False)
        return resp, "json-raw"
    except Exception as e:
        log_structured_error(e, page="login", component="_send_json_raw", operation="HTTP_POST")
        return None, "json-raw"

def _send_form(url, payload, timeout=12):
    try:
        resp = requests.post(url, data=payload,
                             headers={"Accept": "application/json",
                                      "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
                             timeout=timeout, allow_redirects=False)
        return resp, "form"
    except Exception as e:
        log_structured_error(e, page="login", component="_send_form", operation="HTTP_POST")
        return None, "form"

def authenticate_user(username, password):
    token_url = _auth_endpoint()
    if not token_url:
        return None
    username = sanitize_username(_as_str(username))
    password = sanitize_password(_as_str(password))
    if not username or not password:
        st.error("Please enter both email and password.")
        return None

    payload = {"username": username, "password": password}

    def _ok(resp, mode):
        if resp is not None and resp.status_code == 200:
            try: return resp.json()
            except Exception: pass
        return None

    r = _ok(*_send_json_wire(token_url, payload))
    if r: return r
    r = _ok(*_send_json_raw(token_url, payload))
    if r: return r
    r = _ok(*_send_form(token_url, payload))
    if r: return r

    if _has_quote(password):
        p2 = {"username": username, "password": _escape_for_unslash(password)}
        for fn in (_send_json_wire, _send_json_raw, _send_form):
            r = _ok(*fn(token_url, p2))
            if r: return r
    return None


# =============================================================================
# MODULE-LEVEL: OIDC EARLY CALLBACK CAPTURE  (staging / local only)
# =============================================================================

if IS_OIDC_ENV:
    if not st.session_state.get("__oidc_cb_captured"):
        _cb_qp    = _get_query_params()
        _cb_code  = _cb_qp.get("code")
        _cb_error = _cb_qp.get("error")
        if _cb_code or _cb_error:
            _flow_id = get_or_create_auth_flow_id()
            st.session_state["__oidc_cb_code"]      = _cb_code
            st.session_state["__oidc_cb_state"]     = _cb_qp.get("state")
            st.session_state["__oidc_cb_error"]     = _cb_error
            st.session_state["__oidc_cb_error_desc"]= _cb_qp.get("error_description")
            st.session_state["__oidc_cb_captured"]  = True
            log_timing(
                "AUTH_LOGIN_CALLBACK_CAPTURED",
                0,
                f"{_auth_request_meta()} code={'YES' if _cb_code else 'NO'} error={_cb_error or 'NO'}",
                level="WARNING",
            )
            slog_warning(
                f"[OIDC] callback captured | auth_flow_id={_flow_id} | "
                f"code={'YES' if _cb_code else 'NO'} | error={_cb_error or 'NO'}"
            )

    slog_warning(f"[LOGIN] OIDC mode | IDP={IDP_AUTHORIZE_URL} | CLIENT={OIDC_CLIENT_ID} | REDIRECT={OIDC_REDIRECT_URI}")

# =============================================================================
# MODULE-LEVEL: HIDE SIDEBAR
# =============================================================================

try:
    hide_sidebar()
except Exception as e:
    log_structured_error(e, page="login", component="module_init", operation="HIDE_SIDEBAR")

# =============================================================================
# MODULE-LEVEL: OIDC HOST HANDOFF  (staging / local only)
# =============================================================================

if IS_OIDC_ENV:
    _process_post_logout_return()
    _process_oidc_handoff()

# Cookie handoff failure surfaced by main.py after login redirect
_auth_err_qp = (_get_query_params().get("auth_error") or "").strip()
if _auth_err_qp == "cookie_write_failed":
    st.session_state["_oidc_login_error"] = (
        "Sign-in cookie could not be saved. Please try again."
    )

# =============================================================================
# MODULE-LEVEL: AUTH CHECK (redirect to home if already logged in)
# =============================================================================

try:
    if IS_OIDC_ENV:
        st.session_state.pop("__logout_oidc_redirect_started", None)
        # OIDC flow: use logout guard to block auto-restore after logout
        _just_logged_out = st.session_state.pop("__just_logged_out", False)
        _logout_guard    = st.session_state.get("__logout_guard", False)
        if _just_logged_out:
            st.session_state["__logout_guard"] = True
            _logout_guard = True
            slog_warning("[LOGIN] __logout_guard set")
        if not _logout_guard and not st.session_state.get("_auth_invalidated"):
            # ── FAST RESTORE: st.context.cookies sync read with timing + overlay ──
            _t_restore_start = perf_counter()
            _fast_restore_data = None
            _fast_restore_skip_reason = ""
            try:
                _fast_raw = st.context.cookies.get("auth_session")
                _t_cookie_ms = (perf_counter() - _t_restore_start) * 1000
                log_timing("FAST_RESTORE_cookie_read", _t_cookie_ms,
                           f"present={'YES' if _fast_raw else 'NO'}", level="WARNING")
                slog_warning(
                    f"[FAST_RESTORE] Cookie read | present={'YES' if _fast_raw else 'NO'} | "
                    f"elapsed={_t_cookie_ms:.1f}ms"
                )
                if _fast_raw:
                    from core.auth_manager import read_session_cookie
                    _parsed = read_session_cookie(_fast_raw)
                    if _parsed:
                        _fast_restore_data = _parsed
                    else:
                        _fast_restore_skip_reason = "cookie present but unsigned, tampered, expired or logged out"
                else:
                    _fast_restore_skip_reason = "no auth_session cookie in request headers"
            except Exception as _fe:
                _t_cookie_ms = (perf_counter() - _t_restore_start) * 1000
                _preview = ""
                try:
                    if isinstance(_fast_raw, str) and _fast_raw:
                        _preview = (_fast_raw[:40] + ("…" if len(_fast_raw) > 40 else "")).replace("\n", "\\n")
                except Exception:
                    _preview = ""
                _fast_restore_skip_reason = f"exception: {type(_fe).__name__}:{_fe} raw_preview={_preview!r}"
                log_structured_error(_fe, page="login", component="FAST_RESTORE", operation="cookie_read")

            _t_restore_ms = (perf_counter() - _t_restore_start) * 1000

            if _fast_restore_data:
                # Cookie valid — show overlay THEN redirect (no login page flash)
                st.markdown(
                    _make_loading_overlay("Loading your workspace…"),
                    unsafe_allow_html=True
                )
                st.session_state.auth_data = _fast_restore_data
                st.session_state.authenticated = True
                slog_warning(
                    f"[FAST_RESTORE] ✅ REDIRECT → home.py | "
                    f"user={_fast_restore_data.get('user_email')!r} | "
                    f"total_elapsed={_t_restore_ms:.1f}ms"
                )
                log_timing("FAST_RESTORE_total", _t_restore_ms,
                           f"result=REDIRECT user={_fast_restore_data.get('user_email')!r}", level="WARNING")
                st.switch_page(auth_manager.HOME_PAGE)
                st.stop()
            else:
                slog_warning(
                    f"[FAST_RESTORE] ⛔ no valid cookie | reason={_fast_restore_skip_reason!r} | "
                    f"total_elapsed={_t_restore_ms:.1f}ms"
                )
                log_timing("FAST_RESTORE_total", _t_restore_ms,
                           f"result=NO_COOKIE reason={_fast_restore_skip_reason!r}", level="WARNING")
                # Session_state without HTTP cookie — must complete browser handoff
                if is_authenticated():
                    slog_warning(
                        "[LOGIN] session_state auth without HTTP cookie — running cookie handoff"
                    )
                    render_auth_cookie_handoff_redirect(
                        target_path=auth_manager.HOME_PATH,
                        message="Completing sign-in…",
                    )
                    st.stop()
    else:
        # Production flow: handle invalidation + cookie removal, then check auth
        if st.session_state.get("_auth_invalidated"):
            try:
                from streamlit_cookies_controller import CookieController as _CC
                from core.auth_manager import COOKIE_NAME
                _cc = _CC(key="_logout_cc")
                _domain = get_current_domain()
                _cc.remove(COOKIE_NAME, path="/", domain=_domain if _domain else None)
            except Exception:
                pass
        else:
            # Fast path: st.context.cookies (sync) with timing + overlay
            _t_restore_start = perf_counter()
            _auth_ok = False
            _fast_data = None
            try:
                _raw = st.context.cookies.get("auth_session")
                _t_cookie_ms = (perf_counter() - _t_restore_start) * 1000
                log_timing("FAST_RESTORE_cookie_read", _t_cookie_ms,
                           f"present={'YES' if _raw else 'NO'}", level="WARNING")
                if _raw:
                    from core.auth_manager import read_session_cookie
                    _data = read_session_cookie(_raw)
                    if _data:
                        st.session_state.auth_data    = _data
                        st.session_state.authenticated = True
                        _auth_ok = True
                        _fast_data = _data
            except Exception:
                pass
            _t_restore_ms = (perf_counter() - _t_restore_start) * 1000
            if _auth_ok:
                log_timing("FAST_RESTORE_total", _t_restore_ms,
                           f"result=REDIRECT user={_fast_data.get('user_email')!r}", level="WARNING")
                st.markdown(
                    _make_loading_overlay("Loading your workspace…"),
                    unsafe_allow_html=True
                )
                st.switch_page(auth_manager.HOME_PAGE)
                st.stop()
            elif is_authenticated():
                render_auth_cookie_handoff_redirect(
                    target_path=auth_manager.HOME_PATH,
                    message="Completing sign-in…",
                )
                st.stop()
except Exception as e:
    log_structured_error(e, page="login", component="module_init", operation="CHECK_EXISTING_AUTH")


# =============================================================================
# OIDC CALLBACK SPINNER
# When Stage3 redirects back with ?code=, show overlay immediately while
# token exchange + DB write happen (~2–5s). Without this, user sees blank page.
# =============================================================================
if IS_OIDC_ENV and st.session_state.get("__oidc_cb_captured"):
    st.markdown(
        _make_loading_overlay("Completing sign-in…"),
        unsafe_allow_html=True
    )
    slog_warning("[CALLBACK_SPINNER] Showing overlay — OIDC code exchange in progress")


# =============================================================================
# MODULE-LEVEL: OIDC CALLBACK PROCESSING  (staging / local only)
# =============================================================================

if IS_OIDC_ENV:
    _cb_code      = st.session_state.get("__oidc_cb_code")
    _cb_state     = st.session_state.get("__oidc_cb_state")
    _cb_error     = st.session_state.get("__oidc_cb_error")
    _cb_error_desc= st.session_state.get("__oidc_cb_error_desc")

    if _cb_error:
        slog_error(f"[OIDC] callback error={_cb_error}")
        st.error(f"Login failed: {_cb_error_desc or _cb_error}")
        for _k in ["__oidc_cb_code", "__oidc_cb_state", "__oidc_cb_error",
                   "__oidc_cb_error_desc", "__oidc_cb_captured"]:
            st.session_state.pop(_k, None)

    elif _cb_code:
        # ════════════════════════════════════════════════════════════════
        # CHECK: Has this code been previously denied? If so, redirect away.
        # ════════════════════════════════════════════════════════════════
        _denied_dict = st.session_state.get("__oidc_denied_codes_dict", {})
        if _cb_code in _denied_dict:
            slog_warning(f"[OIDC] SKIPPING previously denied code | code={_cb_code[:16]}... | reason=access_denied | redirecting_to_login")
            # Use HTML meta refresh to redirect back to login (removes code/state from URL)
            st.markdown(
                '<meta http-equiv="refresh" content="0; url=/">',
                unsafe_allow_html=True
            )
            st.stop()

        _completed = st.session_state.get("__completed_oidc_code")
        _cached_state_payload = _decode_state_payload(_cb_state or "") if _cb_state else None

        # ══════════════════════════════════════════════════════════════════════
        # DURABLE, RECONNECT-SAFE CALLBACK (see _ensure_background_exchange).
        # The single-use exchange runs in a daemon thread that OUTLIVES this UI run,
        # so a rerun-storm / dropped WebSocket cannot strand the code. Every run —
        # including a reconnected session — polls the cache and completes. The code
        # is POSTed AT MOST ONCE and is NEVER re-POSTed, so the old "clearing and
        # retrying" re-exchange (which produced invalid_grant) can no longer occur.
        # ══════════════════════════════════════════════════════════════════════
        if _completed == _cb_code:
            slog_warning("[OIDC] duplicate callback — code already processed")
            _cached_td = st.session_state.get("__completed_oidc_token_data")
            if _cached_td:
                if _cached_state_payload:
                    _maybe_redirect_oidc_handoff(_cached_td, _cached_state_payload)
                _complete_oidc_login(_cached_td)
        else:
            if st.session_state.get("__oidc_processing_code") != _cb_code:
                st.session_state["__oidc_processing_code"] = _cb_code
                st.session_state["__oidc_processing_started_at"] = datetime.now(timezone.utc).timestamp()
                get_or_create_auth_flow_id()
                slog_warning(
                    f"[OIDC] processing callback | auth_flow_id={get_auth_flow_id()} | "
                    f"code={_cb_code[:12]}..."
                )
                log_timing(
                    "AUTH_LOGIN_CALLBACK_PROCESSING", 0,
                    f"{_auth_request_meta()} code_prefix={_cb_code[:12]}", level="WARNING",
                )

            if not _cached_state_payload and _lookup_exchange_result(_cb_code) is None:
                slog_error("[OIDC] invalid/expired state")
                st.error("Invalid login state. Please try again.")
            else:
                _poll_n = int(st.session_state.get("__oidc_poll_n", 0))
                _proc_started = float(st.session_state.get("__oidc_processing_started_at", 0) or 0)
                _elapsed_ms = ((datetime.now(timezone.utc).timestamp() - _proc_started) * 1000) if _proc_started else 0.0
                # Start/continue the durable background exchange (idempotent, POST-once).
                _ensure_background_exchange(_cb_code, _cached_state_payload or {})
                # Poll for the result (from this OR a reconnected run's thread).
                _payload = _lookup_exchange_result(_cb_code)
                if isinstance(_payload, dict):
                    _token_data = _build_token_data(_payload)
                    if _token_data:
                        st.session_state["__completed_oidc_code"]       = _cb_code
                        st.session_state["__completed_oidc_token_data"] = _token_data
                        if _cached_state_payload:
                            _maybe_redirect_oidc_handoff(_token_data, _cached_state_payload)
                        slog_warning(
                            f"[OIDC] callback resolved from durable cache | code={_cb_code[:12]} "
                            f"| polls={_poll_n} | elapsed={_elapsed_ms:.0f}ms "
                            f"| user={_token_data.get('user_email', '?')}"
                        )
                        log_timing("OIDC_CALLBACK_TOTAL", _elapsed_ms, f"result=success polls={_poll_n}")
                        _complete_oidc_login(_token_data)
                    else:
                        slog_error(f"[OIDC] build_token_data failed | code={_cb_code[:12]} | polls={_poll_n}")
                        st.error("Login could not be completed. Please sign in again.")
                elif _cb_code in _oidc_bg_error:
                    slog_error(
                        f"[OIDC] token exchange failed — surfacing to user | code={_cb_code[:12]} "
                        f"| reason={_oidc_bg_error.get(_cb_code, 'unknown')} | polls={_poll_n} "
                        f"| elapsed={_elapsed_ms:.0f}ms"
                    )
                    st.error("Sign-in service is temporarily unavailable. Please try again.")
                else:
                    # Exchange still running → keep the spinner, poll again. Bounded
                    # so a genuinely dead exchange fails gracefully (never re-POSTs).
                    if _proc_started and (datetime.now(timezone.utc).timestamp() - _proc_started) > 30:
                        slog_error(f"[OIDC] exchange did not complete within 30s | code={_cb_code[:12]} | polls={_poll_n}")
                        st.error("Sign-in is taking too long. Please try again.")
                    else:
                        st.session_state["__oidc_poll_n"] = _poll_n + 1
                        if _poll_n and _poll_n % 15 == 0:   # ~every 4.5s: surface a slow login without per-poll spam
                            slog_warning(
                                f"[OIDC] awaiting exchange result | code={_cb_code[:12]} "
                                f"| polls={_poll_n} | elapsed={_elapsed_ms / 1000:.1f}s"
                            )
                        sleep(0.3)
                        st.rerun()


# =============================================================================
# HTML COMPONENT LOADER
# =============================================================================

def load_html_component(filename: str) -> str:
    try:
        with open(APP_DIR / "components" / filename, "r", encoding="utf-8") as f:
            html = f.read()
        # Serve the Coresight logo locally (inlined) instead of the external WordPress
        # CDN so login/logout headers don't pay a slow cross-origin fetch.
        try:
            from utils.brand_assets import (
                CDN_LOGO_URL, CDN_LOGO_FOOTER_URL,
                CORESIGHT_LOGO_URI, CORESIGHT_LOGO_FOOTER_URI,
            )
            html = html.replace(CDN_LOGO_FOOTER_URL, CORESIGHT_LOGO_FOOTER_URI)
            html = html.replace(CDN_LOGO_URL, CORESIGHT_LOGO_URI)
        except Exception:
            pass
        return html
    except Exception:
        return ""


# =============================================================================
# MAIN UI
# =============================================================================

def main():
    layout_css = load_html_component("login_layout.css")
    if layout_css:
        if not layout_css.strip().startswith("<style>"):
            layout_css = f"<style>{layout_css}</style>"
        st.markdown(layout_css, unsafe_allow_html=True)

    header_html = load_html_component("login_header.html")
    if header_html:
        st.markdown(header_html, unsafe_allow_html=True)

    st.markdown('<div class="content-wrapper login-content">', unsafe_allow_html=True)

    _, center_col, _ = st.columns([2, 5, 2])

    with center_col:
        st.markdown("<div style='height: 56px;'></div>", unsafe_allow_html=True)
        st.markdown(
            "<h4 style='margin-top:0;margin-bottom:8px;font-size:24px;'>Welcome to the Coresight Research</h4>",
            unsafe_allow_html=True)
        st.markdown(
            "<h1 style='font-size:40px;margin-top:0;'>Coresight Business Intelligence Platform</h1>",
            unsafe_allow_html=True)

        if IS_OIDC_ENV:
            # ── OIDC UI ───────────────────────────────────────────────────────
            st.markdown("""
                <style>
                [data-testid="stHeaderActionElements"] { display: none !important; }
                div.stButton { width: 100% !important; }
                div.stButton > button:first-child {
                    background-color: #d32f2f;
                    color: white;
                    width: 100% !important;
                    min-width: 100% !important;
                    max-width: 100% !important;
                    height: 3em;
                    font-size: 18px;
                    border-radius: 4px;
                    border: none;
                    display: block !important;
                }
                div.stButton > button:first-child:hover {
                    background-color: #b71c1c;
                    color: white;
                }
                .oidc-login-form {
                    margin: 0;
                    width: 100%;
                }
                .oidc-login-submit {
                    align-items: center;
                    background-color: #b71c1c;
                    border: none;
                    border-radius: 4px;
                    color: white !important;
                    cursor: pointer;
                    display: flex;
                    font-size: 18px;
                    height: 3em;
                    justify-content: center;
                    width: 100%;
                }
                .oidc-login-submit {
                    background-color: #d32f2f;
                }
                .oidc-login-submit:hover {
                    background-color: #b71c1c;
                }
                </style>""", unsafe_allow_html=True)

            st.markdown(
                """
                **Coresight Research Premium members** may use their existing login credentials
                to access a complimentary trial of the **Coresight Business Intelligence Platform**.

                <a href="https://coresight.com/research/"
                   target="_blank"
                   style="text-decoration: none; color: #d6262f; font-weight: 600;">
                   Learn more: Coresight Business Intelligence Platform Overview >
                </a>
                """,
                unsafe_allow_html=True)

            # Pre-build authorize URL — JS navigates directly to Stage3 (no server round trip).
            _md_force_prompt = bool(st.session_state.pop("__force_prompt_login", False)
                                    or st.context.cookies.get(auth_manager.SIGNED_OUT_COOKIE_NAME))   # just logged out
            _md_sso_url = _build_authorize_url(force_login=_md_force_prompt)

            st.markdown(
                "<style>"
                "#csr-sso-overlay{"
                "display:none;position:fixed;inset:0;z-index:999999;background:#fff;"
                "flex-direction:column;align-items:center;justify-content:center;"
                "font-family:Inter,sans-serif;}"
                "#csr-sso-overlay img{width:180px;margin-bottom:32px;}"
                ".csr-sso-spin{width:40px;height:40px;border:3px solid #f0f0f0;"
                "border-top-color:#D62E2F;border-radius:50%;"
                "animation:csr-sso-anim 0.8s linear infinite;}"
                "@keyframes csr-sso-anim{to{transform:rotate(360deg);}}"
                ".csr-sso-text{margin-top:16px;color:#888;font-size:14px;letter-spacing:0.3px;}"
                ".oidc-login-submit{"
                "align-items:center;background-color:#d32f2f;border:none;border-radius:4px;"
                "color:white!important;cursor:pointer;display:flex;font-size:18px;height:3em;"
                "justify-content:center;width:100%;}"
                ".oidc-login-submit:hover{background-color:#b71c1c;}"
                "div[data-testid='stCustomComponentV1']{display:none!important;}"
                "</style>"
                '<div id="csr-sso-overlay">'
                '<img src="https://production-wordpress-cdn-dpa0g9bzd7b3h7gy.z03.azurefd.net'
                '/wp-content/uploads/2023/12/coresight-logo-1.png"'
                ' onerror="this.style.display=\'none\'" />'
                '<div class="csr-sso-spin"></div>'
                '<div class="csr-sso-text">Redirecting to SSO…</div>'
                "</div>"
                '<button class="oidc-login-submit" type="button" id="csr-sso-btn">Sign in with Coresight</button>',
                unsafe_allow_html=True,
            )
            _st_components.html(
                f"""<script>
(function(){{
  var url = {json.dumps(_md_sso_url)};
  var doc = window.parent.document;
  function doNav() {{
    /* Inject nav script into parent context — bypasses iframe sandbox restriction */
    var s = doc.createElement('script');
    s.textContent = 'window.location.href=' + JSON.stringify(url) + ';';
    doc.head.appendChild(s);
    s.parentNode && s.parentNode.removeChild(s);
  }}
  function attach() {{
    var btn = doc.getElementById('csr-sso-btn');
    if (!btn) {{ setTimeout(attach, 50); return; }}
    btn.addEventListener('click', function() {{
      var ov = doc.getElementById('csr-sso-overlay');
      if (ov) {{ ov.style.display = 'flex'; }}
      setTimeout(doNav, 35);
    }});
  }}
  attach();
}})();
</script>""",
                height=0,
            )

            if st.session_state.get("_oidc_login_error"):
                st.error(st.session_state.pop("_oidc_login_error"))

            st.markdown(
                """
                <div style='margin-top:20px;margin-bottom:40px'>
                    Not a Premium member? Please
                    <a href="https://coresight.com/contact/" target="_blank"
                       style="text-decoration:none; color:#d6262f;">Contact Us</a>
                    to request trial access.
                </div>
                """,
                unsafe_allow_html=True)

        else:
            # ── JWT UI (production) ───────────────────────────────────────────
            st.markdown("""
                <style>
                [data-testid="stHeaderActionElements"]{display:none!important;visibility:hidden!important}
                div.stButton{width:100%!important}
                div[data-testid="stVerticalBlock"] div[data-testid="stButton"]>button,
                div[data-testid="stVerticalBlock"] button[kind="secondary"],
                div.stButton > button:first-child{
                    background-color:#d32f2f!important;color:white!important;
                    width:100%!important;min-width:100%!important;max-width:100%!important;
                    height:44px!important;font-size:16px!important;
                    border-radius:4px!important;border:none!important;
                    font-family:'Inter',sans-serif!important;font-weight:600!important;
                    margin-top:8px!important;}
                div[data-testid="stVerticalBlock"] div[data-testid="stButton"]>button:hover{
                    background-color:#b71c1c!important;}
                div[data-testid="stTextInput"]>div>div>input{
                    border-radius:4px!important;border:1px solid #ccc!important;
                    padding:10px 12px!important;font-size:16px!important;
                    height:48px!important;font-family:'Inter',sans-serif!important;}
                div[data-testid="stTextInput"] label{
                    font-size:14px!important;color:#323232!important;
                    margin-bottom:6px!important;font-family:'Inter',sans-serif!important;
                    font-weight:500!important;}
                </style>""", unsafe_allow_html=True)

            if "is_authenticating" not in st.session_state:
                st.session_state.is_authenticating = False
            if "auth_error" not in st.session_state:
                st.session_state.auth_error = None

            username = st.text_input("Email")
            password = st.text_input("Password", type="password")

            btn_label  = "Authenticating..." if st.session_state.is_authenticating else "Log in"
            login_btn  = st.button(btn_label, key="login_button",
                                   disabled=st.session_state.is_authenticating,
                                   use_container_width=True)

            if st.session_state.auth_error:
                st.error(st.session_state.auth_error)
                st.session_state.auth_error = None

            if st.session_state.is_authenticating:
                try:
                    token_data = authenticate_user(username, password)
                    if token_data:
                        user_email = token_data.get("user_email", "")
                        token      = token_data.get("token", "")
                        if not (user_email and token):
                            st.session_state.is_authenticating = False
                            st.session_state.auth_error = "Invalid response from server."
                            st.rerun()
                        if not is_email_allowed(user_email):
                            st.session_state.is_authenticating = False
                            st.session_state.auth_error = "Access restricted to Coresight employees only."
                            st.rerun()
                        result = login_user(
                            user_email=user_email,
                            user_nicename=token_data.get("user_nicename"),
                            user_display_name=token_data.get("user_display_name"),
                            token=token)
                        if result.success:
                            st.session_state.is_authenticating = False
                            render_auth_cookie_handoff_redirect(
                                target_path=auth_manager.HOME_PATH,
                                message="Completing sign-in…",
                            )
                            st.stop()
                        else:
                            st.session_state.is_authenticating = False
                            st.session_state.auth_error = result.error_message or "Login failed."
                            st.rerun()
                    else:
                        st.session_state.is_authenticating = False
                        st.session_state.auth_error = "Incorrect username or password."
                        st.rerun()
                except Exception as e:
                    log_structured_error(e, page="login", component="main", operation="JWT_AUTH")
                    st.session_state.is_authenticating = False
                    st.session_state.auth_error = "Something went wrong. Please try again."
                    st.rerun()

            if login_btn and not st.session_state.is_authenticating:
                st.session_state.is_authenticating = True
                st.rerun()

            st.markdown("<div style='height:12px;'></div>", unsafe_allow_html=True)
            st.markdown(
                """
                <div style='margin-top:20px;margin-bottom:40px'>
                    Not a Premium member? Please
                    <a href="https://coresight.com/contact/" target="_blank"
                       style="text-decoration:none; color:#d6262f;">Contact Us</a>
                    to request trial access.
                </div>
                """,
                unsafe_allow_html=True)

    st.markdown('</div>', unsafe_allow_html=True)
    st.markdown("<div style='height: 24px;'></div>", unsafe_allow_html=True)

    footer_html = load_html_component("login_footer.html")
    if footer_html:
        st.markdown(footer_html, unsafe_allow_html=True)


try:
    main()
except Exception as e:
    log_structured_error(e, page="login", component="main", operation="PAGE_RENDER")
    st.error("Something went wrong. Please try again.")
