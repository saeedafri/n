"""Signing in to BIP-next, and who is asking on every request.

  /auth/login      to Coresight's identity provider (OIDC authorization code + PKCE, state, nonce), as CIP does
  /auth/callback   the provider's answer: code exchanged for an ID token; issuer, audience, expiry and nonce checked
  /auth/logout     the session revoked, cookies dropped, the provider's own session ended (id_token_hint)
  /auth/check      nginx's auth_request for published files: 204 signed in (cookie or API key), else 401
  /auth/dev-login  local testing only: BIP_DEMO_LOGIN=1 and no provider configured

Differs from CIP in one place on purpose: CIP stores sessions in its own database; BIP-next may not write to the
Data Team's database, so a session is a signed cookie (HMAC-SHA256, BIP_SESSION_SECRET) and revoked sessions and
API keys live in small files under BIP_STATE_DIR (/home/bip-next on Azure).

Who may enter: anyone the identity provider signs in, the same rule the Streamlit Market Data page has (it has no
page permission rows). Admins (Logs, API keys pages): BIP_ADMIN_EMAILS, or role 'admin' in coreiq_user_roles (read).

Provider settings (App Settings): BIP_OIDC_ISSUER, BIP_OIDC_CLIENT_ID, BIP_OIDC_CLIENT_SECRET, BIP_OIDC_AUTHORIZE_URL,
BIP_OIDC_TOKEN_URL, BIP_OIDC_LOGOUT_URL, BIP_OIDC_PKCE=plain (Coresight's csr-idp), BIP_OIDC_REDIRECT_URI,
BIP_OIDC_TOKEN_ISSUER (only if the token's iss differs from BIP_OIDC_ISSUER), BIP_OIDC_USERINFO_URL (default: csr-idp's).

Inside CIP's container (BIP_SIGNIN_VIA_CIP=1, BIP at https://<CIP host>/bip behind CIP's nginx): CIP's own sign-in.
/auth/login and /auth/logout hand over to CIP's, and a request with no bip_session or API key is let in by CIP's
cookie `cip_session` (CIP's shared/core/session.py format and deploy/cip_auth.js rules: signed with
CIP_SESSION_SECRET, not expired, not revoked in CIP_REVOKED_FILE, issued after its "access-before" time), for Coresight
staff only: scope "*" or "staff:…" (never a client's "client:tier") and products "*" or "bip". BIP_SESSION_SECRET may then be left unset: it is derived
from CIP_SESSION_SECRET.

"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

COOKIE, LOGIN, ID_TOKEN = "bip_session", "bip_login", "bip_id_token"
# Where nginx mounts the app ("/bip" beside CIP on its server, "" on an address of its own). nginx strips it before
# the API, so routes stay unprefixed; redirects and cookie paths carry it (cookies never reach CIP's paths).
BASE = os.environ.get("BIP_BASE_PATH", "").rstrip("/")
AUTH_PATH = f"{BASE}/auth"
SESSION_HOURS = 12
STATE_DIR = Path(os.environ.get("BIP_STATE_DIR") or Path(__file__).resolve().parents[1] / ".local" / "state")
ADMINS = {e.strip().lower() for e in os.environ.get(
    "BIP_ADMIN_EMAILS", "mohdsaeedafri@coresight.com,philipmoore@coresight.com,shashankgupta@coresight.com").split(",") if e.strip()}
REVOKED: set[str] = set()
KEY_USE: dict[str, list[float]] = {}
ROLE_CACHE: dict[str, tuple[float, set]] = {}
ROLE_LOCK = threading.Lock()


def via_cip() -> bool:
    return os.environ.get("BIP_SIGNIN_VIA_CIP") == "1"


def secret() -> bytes:
    s = os.environ.get("BIP_SESSION_SECRET", "")
    if len(s) < 32 and via_cip() and len(os.environ.get("CIP_SESSION_SECRET", "")) >= 32:
        s = hmac.new(os.environ["CIP_SESSION_SECRET"].encode(), b"bip-session-v1", hashlib.sha256).hexdigest()
    if len(s) < 32:
        if os.environ.get("BIP_DEV") == "1":      # a laptop only; never set on Azure (start.sh refuses to start without a secret)
            s = "local-development-secret-not-for-azure-0000"
        else:
            raise RuntimeError("BIP_SESSION_SECRET (32+ characters) must be set")
    return s.encode()


def sign(value: str) -> str:
    return hmac.new(secret(), value.encode(), hashlib.sha256).hexdigest()


def digest(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def issue(email: str, name: str, sid: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"e": email, "n": name, "sid": sid,
                                                "exp": int(time.time()) + SESSION_HOURS * 3600}).encode()).decode()
    return f"{body}.{sign(body)}"


def read(cookie: str) -> dict | None:
    try:
        body, mac = cookie.rsplit(".", 1)
        if not hmac.compare_digest(mac, sign(body)):
            return None
        s = json.loads(base64.urlsafe_b64decode(body.encode()))
        if s["exp"] < time.time() or digest(s["sid"]) in REVOKED:
            return None
        return s
    except Exception:
        return None


# ── small files under BIP_STATE_DIR (atomic writes) ───────────────────────────
def state_file(name: str) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / name


def load_json(name: str, default):
    try:
        return json.loads(state_file(name).read_text())
    except Exception:
        return default


def save_json(name: str, obj) -> None:
    f = state_file(name)
    tmp = f.with_name(f"{f.name}.tmp-{socket.gethostname()}-{os.getpid()}")   # two containers overlap during a deploy
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, f)


def load_revoked() -> None:
    now = time.time()
    REVOKED.update(h for h, until in load_json("revoked.json", {}).items() if until > now)


def revoke(sid: str) -> None:
    revoked = {h: u for h, u in load_json("revoked.json", {}).items() if u > time.time()}
    revoked[digest(sid)] = time.time() + SESSION_HOURS * 3600
    save_json("revoked.json", revoked)
    REVOKED.add(digest(sid))


# ── API keys ──────────────────────────────────────────────────────────────────
def key_owner(key: str) -> str | None:
    h = digest(key)
    for k in load_json("api_keys.json", []):
        if hmac.compare_digest(k["hash"], h) and not k.get("revoked"):
            return k["owner"]
    return None


def create_key(owner: str, label: str) -> dict:
    key = "bip_" + secrets.token_urlsafe(32)
    keys = load_json("api_keys.json", [])
    entry = {"id": secrets.token_hex(6), "hash": digest(key), "owner": owner, "label": label[:80], "name": label[:80],
             "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "revoked": None}
    keys.append(entry)
    save_json("api_keys.json", keys)
    return {**{k: v for k, v in entry.items() if k != "hash"}, "key": key}


def list_keys() -> list[dict]:
    return [{k: v for k, v in e.items() if k != "hash"} for e in load_json("api_keys.json", [])]


def revoke_key(key_id: str) -> bool:
    keys = load_json("api_keys.json", [])
    hit = False
    for k in keys:
        if k["id"] == key_id and not k.get("revoked"):
            k["revoked"], hit = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), True
    save_json("api_keys.json", keys)
    return hit


KEY_RATE = int(os.environ.get("BIP_KEY_RATE", "120"))   # requests a minute per API key; a server-to-server key (MIP STG) needs more


def spend(key: str, per_minute: int = KEY_RATE) -> bool:
    now = time.time()
    used = [t for t in KEY_USE.get(key, []) if t > now - 60]
    if len(used) >= per_minute:
        KEY_USE[key] = used
        return False
    KEY_USE[key] = used + [now]
    return True


# ── CIP's session cookie (BIP_SIGNIN_VIA_CIP=1) ───────────────────────────────
CIP_COOKIE = "cip_session"
CIP_REVOKED: dict = {"key": None, "text": ""}


def cip_revoked_text() -> str:
    """CIP's revoked file (CIP_REVOKED_FILE): "access-before <time>", then revoked session hashes. Re-read when it
    changes; no file = nothing revoked (deploy/cip_auth.js)."""
    path = os.environ.get("CIP_REVOKED_FILE", "")
    try:
        st = os.stat(path)
        if CIP_REVOKED["key"] != (path, st.st_mtime_ns, st.st_size):
            CIP_REVOKED.update(key=(path, st.st_mtime_ns, st.st_size), text=Path(path).read_text())
        return CIP_REVOKED["text"]
    except OSError:
        return ""


def cip_user(raw: str) -> dict | None:
    """The person in a cip_session cookie, as CIP's nginx check (deploy/cip_auth.js) and shared/core/session.read
    decide it, or None. Any Coresight staff member (scope "*" or "staff:…") issued after "access-before", products "*"/"bip".
    Not scope "*" alone: that is only staff with every CIP menu, so trimming a menu on CIP's Access screen locked them out."""
    key = os.environ.get("CIP_SESSION_SECRET", "")
    try:
        encoded, mac = raw.strip('"').rsplit(".", 1)
        value = base64.urlsafe_b64decode(encoded.encode()).decode()
        email, products, expires, sid, scope = value.split("|")
        expires_at = int(expires)
    except (ValueError, UnicodeDecodeError):
        return None
    expected = base64.urlsafe_b64encode(hmac.new(key.encode(), value.encode(), hashlib.sha256).digest()).decode().rstrip("=")
    if not key or not hmac.compare_digest(mac.encode(), expected.encode()) or expires_at < time.time():
        return None
    text = cip_revoked_text()
    changed = int(m[1]) if (m := re.search(r"^access-before (\d+)", text, re.M)) else 0
    staff = scope == "*" or scope.startswith("staff:")   # CIP's access.scope: "*", or "staff:<tier>..." once menus are trimmed
    if hashlib.sha256(sid.encode()).hexdigest() in text or not staff or expires_at < changed \
            or not {"*", "bip"} & {p.strip() for p in products.split(",")} or "@" not in email:
        return None
    return {"email": email.lower(), "name": "", "via": "cip-session"}


# ── who is asking ─────────────────────────────────────────────────────────────
def is_admin(email: str) -> bool:
    """Admins: the page's hard-coded list, or role admin / super_user in coreiq_user_roles. The roles table (4 rows)
    is read whole at most once a minute, so many users arriving together cost one query, not one each (50 users
    waited up to 14 s on a query per user behind the one connection, measured 2026-11-21)."""
    email = email.lower()
    if email in ADMINS:
        return True
    roles = ROLE_CACHE.get("")
    if not roles or roles[0] < time.time():
        with ROLE_LOCK:
            roles = ROLE_CACHE.get("")
            if not roles or roles[0] < time.time():
                try:
                    from api.db import fetch_all
                    rows = fetch_all("SELECT LOWER(user_email), role FROM coreiq_user_roles")
                    roles = (time.time() + 60, {r[0] for r in rows if r[1] in ("admin", "super_user")})
                except Exception:
                    roles = (time.time() + 10, roles[1] if roles else set())   # keep the last list; retry in 10 s
                ROLE_CACHE[""] = roles
    return email in roles[1]


def user(request: Request) -> dict:
    """The signed-in person, or the owner of the API key; raises 401/429."""
    bearer = request.headers.get("authorization", "")
    if bearer.lower().startswith("bearer "):
        key = bearer[7:].strip()
        owner = key_owner(key)
        if not owner:
            raise HTTPException(401, "Unknown or revoked API key")
        if not spend(key):
            raise HTTPException(429, "Too many API requests: wait a minute")
        return {"email": owner, "name": "", "via": "api-key"}
    s = read(request.cookies.get(COOKIE, ""))
    if not s:
        found = cip_user(request.cookies.get(CIP_COOKIE, "")) if via_cip() else None
        if found:
            return found
        raise HTTPException(401, "Sign in required")
    return {"email": s["e"], "name": s.get("n", ""), "via": "session", "sid": s["sid"]}


# What an admin's API key may read (remote investigation: Claude over the API or MCP). GET only: never API keys, the
# console or anything that writes; those need a signed-in admin's browser.
KEY_ADMIN_READS = {"/api/v1/admin/metrics", "/api/v1/admin/metrics/download", "/api/v1/logs"}


def admin(request: Request) -> dict:
    who = user(request)
    if who["via"] == "api-key" and not (request.method == "GET" and request.url.path in KEY_ADMIN_READS):
        raise HTTPException(403, "Admin pages need a signed-in admin, not an API key")
    if not is_admin(who["email"]):
        raise HTTPException(403, "Admins only")
    return who


# ── OIDC ──────────────────────────────────────────────────────────────────────
def provider() -> dict | None:
    issuer, client = os.environ.get("BIP_OIDC_ISSUER", "").rstrip("/"), os.environ.get("BIP_OIDC_CLIENT_ID", "")
    return {"issuer": issuer, "client_id": client, "secret": os.environ.get("BIP_OIDC_CLIENT_SECRET", "")} if issuer and client else None


def endpoints(issuer: str) -> dict:
    authorize = os.environ.get("BIP_OIDC_AUTHORIZE_URL", "")
    if authorize:
        csr_logout = authorize.split("/csr-idp/")[0] + "/csr-idp/logout/" if "/csr-idp/" in authorize else ""
        return {"issuer": issuer, "authorization_endpoint": authorize, "token_endpoint": os.environ.get("BIP_OIDC_TOKEN_URL", ""),
                "end_session_endpoint": os.environ.get("BIP_OIDC_LOGOUT_URL") or csr_logout}
    import urllib.request
    with urllib.request.urlopen(f"{issuer}/.well-known/openid-configuration", timeout=10) as r:
        return json.loads(r.read())


def https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


def same_site(target: str) -> str:
    if not (target.startswith("/") and not target.startswith("//") and "\\" not in target):
        return f"{BASE}/"
    return target if not BASE or target == BASE or target.startswith(BASE + "/") else BASE + target


def callback_url(request: Request) -> str:
    return os.environ.get("BIP_OIDC_REDIRECT_URI") or f"{'https' if https(request) else 'http'}://{request.headers.get('host')}{AUTH_PATH}/callback"


def page(status: int, title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title><body style='font:16px system-ui;"
                        f"max-width:36rem;margin:4rem auto;padding:0 1rem;color:#2D2A29'><h1>{html.escape(title)}</h1><p>{body}</p>",
                        status_code=status)


def signed_in(request: Request, email: str, name: str, target: str, id_token: str = "") -> Response:
    sid = secrets.token_urlsafe(18)
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} sign-in: {email} via {'oidc' if id_token else 'dev'}", flush=True)
    resp = RedirectResponse(same_site(target), status_code=303)
    resp.set_cookie(COOKIE, issue(email.lower(), name, sid), httponly=True, samesite="lax", secure=https(request),
                    max_age=SESSION_HOURS * 3600, path=BASE or "/")
    if id_token:
        resp.set_cookie(ID_TOKEN, id_token, path=AUTH_PATH, httponly=True, samesite="lax", secure=https(request),
                        max_age=SESSION_HOURS * 3600)
    return resp


async def login(request: Request) -> Response:
    target = request.query_params.get("next") or request.headers.get("x-bip-next") or f"{BASE}/"   # header: nginx, signed-out page
    if via_cip():                                      # CIP's own sign-in; it comes back to the BIP page asked for
        return RedirectResponse("/auth/login?" + urlencode({"next": same_site(target)}), status_code=303)
    found = provider()
    if not found:
        if os.environ.get("BIP_DEMO_LOGIN") == "1":
            return RedirectResponse(f"{AUTH_PATH}/dev-login?{urlencode({'next': same_site(target)})}", status_code=303)
        return page(503, "Sign-in is not set up", "Set BIP_OIDC_ISSUER and BIP_OIDC_CLIENT_ID.")
    meta = await run_in_threadpool(endpoints, found["issuer"])
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    plain = os.environ.get("BIP_OIDC_PKCE") == "plain"
    challenge = verifier if plain else base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    value = "|".join([state, nonce, verifier, same_site(target), str(int(time.time()) + 600)])
    resp = RedirectResponse(meta["authorization_endpoint"] + "?" + urlencode({
        "response_type": "code", "client_id": found["client_id"], "redirect_uri": callback_url(request),
        "scope": "openid email profile", "state": state, "nonce": nonce, "code_challenge": challenge,
        "code_challenge_method": "plain" if plain else "S256"}), status_code=303)
    for old in [n for n in request.cookies if n.startswith(LOGIN + "_")][:-3]:
        resp.delete_cookie(old, path=AUTH_PATH)
    resp.set_cookie(f"{LOGIN}_{state}", f"{base64.urlsafe_b64encode(value.encode()).decode()}.{sign(value)}", path=AUTH_PATH,
                    httponly=True, samesite="lax", secure=https(request), max_age=600)
    return resp


def claims(token: str) -> dict:
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def userinfo(access_token: str) -> dict:
    authorize = os.environ.get("BIP_OIDC_AUTHORIZE_URL", "")
    url = os.environ.get("BIP_OIDC_USERINFO_URL") or (authorize.split("/csr-idp/")[0] + "/wp-json/csr-idp/v1/userinfo"
                                                       if "/csr-idp/" in authorize else "")
    if not url:
        return {}
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            found = json.loads(r.read())
        return found if isinstance(found, dict) else {}
    except Exception as e:
        print(f"OIDC userinfo failed: {type(e).__name__}", flush=True)
        return {}


async def callback(request: Request) -> Response:
    q = request.query_params
    code, state, error = q.get("code", ""), q.get("state", ""), q.get("error", "")
    found = provider()
    raw = request.cookies.get(f"{LOGIN}_{state}", "")
    try:
        encoded, mac = raw.rsplit(".", 1)
        value = base64.urlsafe_b64decode(encoded.encode()).decode()
        mine, nonce, verifier, target, expires = value.split("|")
    except ValueError:
        return page(400, "Sign-in expired", "Please <a href='/auth/login'>sign in again</a>.")
    if not found or error or not code or not hmac.compare_digest(mac, sign(value)) or not hmac.compare_digest(state, mine) \
            or int(expires) < time.time():
        return page(400, "Sign-in failed", f"{html.escape(error or 'The sign-in could not be checked.')} "
                    "Please <a href='/auth/login'>try again</a>.")
    meta = await run_in_threadpool(endpoints, found["issuer"])

    def exchange() -> dict:
        import urllib.request
        data = urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": callback_url(request),
                          "client_id": found["client_id"], "code_verifier": verifier,
                          **({"client_secret": found["secret"]} if found["secret"] else {})}).encode()
        with urllib.request.urlopen(urllib.request.Request(meta["token_endpoint"], data=data), timeout=15) as r:
            return json.loads(r.read())
    try:
        # ponytail: the ID token comes straight from the token endpoint over TLS, so its signature is not re-checked
        # (OIDC Core 3.1.3.7); check it against the provider's JWKS if tokens ever arrive another way
        answer = await run_in_threadpool(exchange)
        said = claims(answer["id_token"])
    except Exception as e:
        print(f"OIDC token exchange failed: {type(e).__name__}", flush=True)
        return page(502, "Sign-in failed", "The identity provider did not answer. Please <a href='/auth/login'>try again</a>.")
    audience = said.get("aud") if isinstance(said.get("aud"), list) else [said.get("aud")]
    issuer = os.environ.get("BIP_OIDC_TOKEN_ISSUER") or meta.get("issuer")
    if str(said.get("iss", "")).rstrip("/") != str(issuer).rstrip("/") or found["client_id"] not in audience or float(said.get("exp", 0)) < time.time() \
            or ("nonce" in said and not hmac.compare_digest(str(said["nonce"]), nonce)):
        print(f"OIDC token refused: iss {said.get('iss')}, aud {said.get('aud')}", flush=True)
        return page(400, "Sign-in failed", "The identity token did not check out. Please <a href='/auth/login'>try again</a>.")
    wp = (said.get("data") or {}).get("wp_user") if isinstance(said.get("data"), dict) else None
    wp = wp if isinstance(wp, dict) else {}
    email = str(said.get("email") or said.get("user_email") or wp.get("user_email") or wp.get("email")
                or said.get("preferred_username") or said.get("upn") or "").lower()
    if "@" not in email and answer.get("access_token"):       # as the Streamlit login: the userinfo endpoint next
        info = await run_in_threadpool(userinfo, answer["access_token"])
        wp_info = info.get("wp_user") if isinstance(info.get("wp_user"), dict) else {}
        email = str(info.get("email") or info.get("user_email") or wp_info.get("email") or wp_info.get("username") or "").lower()
        said.setdefault("name", info.get("name"))
    if "@" not in email or str(said.get("email_verified", "")).lower() == "false":
        return page(403, "No access", "This account has no verified email address.")
    resp = signed_in(request, email, said.get("name") or wp.get("name") or "", target, answer["id_token"])
    resp.delete_cookie(f"{LOGIN}_{state}", path=AUTH_PATH)
    return resp


async def dev_login(request: Request) -> Response:
    if os.environ.get("BIP_DEMO_LOGIN") != "1" or provider() is not None:
        raise HTTPException(404)
    return signed_in(request, request.query_params.get("email", "dev@coresight.com"), "Developer",
                     request.query_params.get("next", f"{BASE}/"))


async def logout(request: Request) -> Response:
    s = read(request.cookies.get(COOKIE, ""))
    if s:
        await run_in_threadpool(revoke, s["sid"])
    target = "/auth/logout" if via_cip() else f"{BASE}/"   # inside CIP: CIP ends its own session (and the IdP's)
    found = provider()
    id_token = request.cookies.get(ID_TOKEN, "")
    if found and id_token and not via_cip():
        try:
            meta = await run_in_threadpool(endpoints, found["issuer"])
            if meta.get("end_session_endpoint"):
                home = callback_url(request).rsplit("/auth/", 1)[0] + "/"
                target = meta["end_session_endpoint"] + "?" + urlencode({"id_token_hint": id_token, "post_logout_redirect_uri": home})
        except Exception:
            pass
    resp = RedirectResponse(target, status_code=303)
    resp.delete_cookie(COOKIE, path=BASE or "/")
    resp.delete_cookie(ID_TOKEN, path=AUTH_PATH)
    return resp


async def check(request: Request) -> Response:
    try:
        user(request)
        return Response(status_code=204)
    except HTTPException as e:
        return Response(status_code=e.status_code)

