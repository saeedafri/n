# app/main.py
"""
Coresight Research Portal - Main Entry Point (STG VERSION)
Uses ONLY server_logger - no standard library logging
"""

import sys
import os
from pathlib import Path

# Per-process startup (malloc arenas, tracemalloc, no bytecode, __pycache__ cleanup, boot overlay patch) lives in
# core/app_startup.py, shared with bip_app.py (the BIP design, which replaces this entry on MIP STG).
from core.app_startup import prepare_process, setup_ssl, start_background_work

prepare_process(Path(__file__).parent)

import threading
import traceback
from datetime import datetime
from time import perf_counter

# =============================================================================
# CRITICAL: Add app to path FIRST
# =============================================================================
_APP_DIR = Path(__file__).parent
sys.path.insert(0, str(_APP_DIR))

# =============================================================================
# ONLY USE SERVER_LOGGER - NO STANDARD LIBRARY LOGGING
# =============================================================================
try:
    from utils.server_logger import (
        log_error, log_exception, log_timing, new_rerun_id
    )
except Exception as e:
    # Last resort - print to stderr
    print(f"FATAL: Cannot import server_logger: {e}", file=sys.stderr, flush=True)
    raise

# =============================================================================
# STREAMLIT IMPORT & CONFIG
# =============================================================================
try:
    import streamlit as st
except Exception as e:
    print(f"FATAL: Cannot import Streamlit: {e}", file=sys.stderr, flush=True)
    raise

def _maybe_clear_auth_cookies_once() -> None:
    """Optional one-time cookie reset (per-browser) to recover from stale/garbled cookies.

    Enabled via env: AUTH_CLEAR_COOKIES_ONCE=1
    Uses localStorage marker so it runs once per browser profile, not per rerun.
    """
    try:
        if os.getenv("AUTH_CLEAR_COOKIES_ONCE", "0").strip() != "1":
            return

        import streamlit.components.v1 as _components_v1
        from core.auth_manager import COOKIE_NAME, LOGOUT_BRIDGE_COOKIE_NAME, get_current_domain

        domain = get_current_domain()
        cookie_domain = "" if domain == "localhost" else domain

        # JS: if marker absent, clear cookies + set marker, then reload.
        js = f"""
<script>
(function() {{
  try {{
    var k = "__csr_cookie_reset_v1";
    if (window.localStorage && window.localStorage.getItem(k) === "1") {{
      return;
    }}
    function expire(name) {{
      var base = name + "=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/; SameSite=Lax";
      document.cookie = base;
      {"document.cookie = base + '; domain=" + json.dumps(cookie_domain) + "';" if cookie_domain else ""}
    }}
    expire({json.dumps(COOKIE_NAME)});
    expire({json.dumps(LOGOUT_BRIDGE_COOKIE_NAME)});
    if (window.localStorage) window.localStorage.setItem(k, "1");
    window.location.reload();
  }} catch (e) {{}}
}})();
</script>
"""
        _components_v1.html(js, height=0)
        log_timing("MAIN_COOKIE_RESET_ONCE", 0, f"enabled=True domain={cookie_domain!r}")
    except Exception:
        pass

_maybe_clear_auth_cookies_once()


try:
    st.set_page_config(
        page_title="Business Intelligence Platform",
        page_icon="https://coresight.com/wp-content/uploads/2019/03/cropped-CoreSightTransparent_Logo_favico-32x32.png",
        layout="wide",
        initial_sidebar_state="collapsed",
    )
except Exception as e:
    print(f"FATAL: Cannot set page config: {e}", file=sys.stderr, flush=True)
    raise

# =============================================================================
# EARLY: suppress Streamlit's grey skeleton placeholders.
# Injected here (top of every page's run, into the PARENT document) so it is in
# effect before page content streams in — unlike navigation.py's CSS, which
# rides in on a late components.html iframe and so misses the early flash. The
# branded nav overlay + fade-in cover the load; the grey bars only add jank.
# =============================================================================
try:
    st.markdown(
        "<style>"
        "[data-testid='stSkeleton'],[data-testid='stAppSkeleton']{display:none!important;}"
        "</style>",
        unsafe_allow_html=True,
    )
except Exception:
    pass

# =============================================================================
# SSL SETUP (core/app_startup.py)
# =============================================================================
setup_ssl()

# =============================================================================
# PAGE REGISTRATION - CRITICAL SECTION
# =============================================================================

_PAGES_CONFIG = [
    ("pages/login.py", "Login", "login", True),
    ("pages/logout_bridge.py", "Logout", "logout_bridge", False),
    ("pages/home.py", "Home", "home", False),
    ("pages/market_data.py", "Market Data", "market_data", False),
    ("pages/macros.py", "Macros", "macros", False),
    ("pages/newsroom.py", "Newsroom", "newsroom", False),
    ("pages/earnings_calls.py", "Earnings Calls", "earnings_calls", False),
    # Live Transcript is an internal tool, not part of the product. It was never
    # linked from the nav, but staying registered here kept /live_earnings_transcript
    # reachable by URL to anyone signed in. Unregistered so the route 404s, the same
    # way forecasting_admin does. Re-add this line to turn it back on.
    # ("pages/live_earnings_transcript.py", "Live Transcript", "live_earnings_transcript", False),
    ("pages/calendar.py", "Calendar", "calendar", False),
    ("pages/screening.py", "Screening", "screening", False),
    ("pages/company_filings.py", "Company Filings", "company_filings", False),
    ("pages/company_filings_add_files.py", "Add Files", "company_filings_add_files", False),
    ("pages/logs.py", "Logs", "logs", False),
    ("pages/retailer_adding.py", "Retailers", "retailer_adding", False),
    ("pages/forecasting.py", "Forecasting", "forecasting", False),
    ("pages/market_size_forecasting.py", "Market Size Forecasting", "market_size_forecasting", False),
    ("pages/access_management.py", "Access Management", "access_management", False),
]

# Macros is staging-only until released. Unregistered here; pages/macros.py itself
# also sends a typed /macros URL to Home (an unregistered page file still runs by URL).
from core.auth_environment import macros_enabled
if not macros_enabled():
    _PAGES_CONFIG = [entry for entry in _PAGES_CONFIG if entry[2] != "macros"]

_pages_dir = _APP_DIR / "pages"
_missing_pages = []
for page_file, page_title, url_path, is_default in _PAGES_CONFIG:
    full_path = _APP_DIR / page_file
    exists = full_path.exists()
    if not exists:
        _missing_pages.append((page_title, full_path))
        log_error(f"MISSING page file: {page_file}")

if _missing_pages:
    log_error("FATAL: Missing page files detected!")
    for title, path in _missing_pages:
        log_error(f"  - {title}: {path}")
    raise FileNotFoundError(f"Missing {len(_missing_pages)} page files. Check logs.")

try:
    _page_reg_start = perf_counter()
    _st_pages = []
    for page_file, page_title, url_path, is_default in _PAGES_CONFIG:
        try:
            page = st.Page(
                page_file,
                title=page_title,
                url_path=url_path,
                default=is_default
            )
            _st_pages.append(page)
        except Exception as e:
            log_exception(f"Failed to register page: {page_title}")
            raise

    pg = st.navigation(_st_pages, position="hidden")
    log_timing("MAIN_PAGE_REGISTRATION", (perf_counter() - _page_reg_start) * 1000, f"page_count={len(_st_pages)}")
except Exception as e:
    log_exception("FATAL: Cannot register navigation")
    raise

# =============================================================================
# CENTRAL AUTH BOOTSTRAP
# Hydrate session_state from cookie BEFORE any backend startup work or logout
# routing. This keeps the login page light and makes OIDC logout handoff
# deterministic.
# =============================================================================
try:
    new_rerun_id("main")
    from components.base_page import _patch_st_rerun_once
    _patch_st_rerun_once()
except Exception:
    pass

params = st.query_params

try:
    from core.auth_manager import (
        get_auth_manager as _get_auth_mgr,
        get_auth_flow_id as _get_auth_flow_id,
        log_auth_cookie_server_presence as _log_auth_cookie_server,
        _auth_request_meta as _auth_request_meta,
        COOKIE_NAME as _AUTH_COOKIE_NAME,
    )

    _qp = dict(params)
    _qp_keys = ",".join(sorted(_qp.keys()))
    _login_handoff = _qp.get("login_handoff") == "1"
    _handoff_flow_param = (_qp.get("auth_flow_id") or "").strip()
    if _handoff_flow_param and not _get_auth_flow_id():
        try:
            st.session_state["auth_flow_id"] = _handoff_flow_param
        except Exception:
            pass

    _host_hdr = ""
    _referer_hdr = ""
    _origin_hdr = ""
    try:
        _h = st.context.headers
        _host_hdr = (_h.get("host") or "").split(",", 1)[0].strip()
        _referer_hdr = (_h.get("referer") or "").split(",", 1)[0].strip()
        _origin_hdr = (_h.get("origin") or "").split(",", 1)[0].strip()
    except Exception:
        pass

    _cookie_present_http = False
    _cookie_bytes = 0
    try:
        _raw_cookie = st.context.cookies.get(_AUTH_COOKIE_NAME)
        if _raw_cookie:
            _cookie_present_http = True
            _cookie_bytes = len(_raw_cookie.encode("utf-8")) if isinstance(_raw_cookie, str) else 0
    except Exception:
        pass

    _has_session_state = bool(
        st.session_state.get("authenticated") and st.session_state.get("auth_data")
    )
    _routing_target = ""
    try:
        _routing_target = getattr(pg, "url_path", "") or ""
    except Exception:
        pass

    log_timing(
        "MAIN_AUTH_BOOTSTRAP_ENTRY",
        0,
        f"{_auth_request_meta()} host={_host_hdr!r} referer={_referer_hdr!r} origin={_origin_hdr!r} "
        f"qp_keys=[{_qp_keys}] login_handoff={_login_handoff} "
        f"cookie_http_present={_cookie_present_http} cookie_bytes={_cookie_bytes} "
        f"session_state_auth={_has_session_state} routing_target={_routing_target or '?'}",
        level="WARNING",
    )

    if _login_handoff:
        _browser_ok_param = (_qp.get("browser_cookie_ok") or "").strip()
        if _cookie_present_http:
            _log_auth_cookie_server(page="main", context="login_handoff_success")
            log_timing(
                "AUTH_LOGIN_HANDOFF_SUCCESS",
                0,
                f"{_auth_request_meta()} browser_cookie_ok={_browser_ok_param or '1'}",
                level="WARNING",
            )
            # Clean the handoff params from the URL CLIENT-SIDE (history.replaceState)
            # instead of mutating st.query_params. Mutating st.query_params schedules
            # a full app RERUN, which re-rendered the landing page a second time during
            # sign-in ("Loading Home" twice). replaceState strips the params with no
            # rerun; the next natural rerun reads the already-clean URL, so the handoff
            # is not re-processed. Same end state, one fewer home render.
            try:
                import streamlit.components.v1 as _handoff_comp
                _handoff_comp.html(
                    "<script>try{var w=window.parent,u=new URL(w.location.href);"
                    "['login_handoff','auth_flow_id','browser_cookie_ok']"
                    ".forEach(function(k){u.searchParams.delete(k);});"
                    "w.history.replaceState({},'',u.pathname+(u.search||'')+(u.hash||''));"
                    "}catch(e){}</script>",
                    height=0,
                )
            except Exception:
                pass
        else:
            _log_auth_cookie_server(page="main", context="login_handoff_failed")
            log_timing(
                "AUTH_LOGIN_HANDOFF_FAILED",
                0,
                f"{_auth_request_meta()} browser_cookie_ok={_browser_ok_param or '0'}",
                level="WARNING",
            )
            for _sk in ("auth_data", "authenticated"):
                if _sk in st.session_state:
                    del st.session_state[_sk]
            st.session_state["_auth_login_error"] = (
                "Sign-in cookie could not be saved. Please try again."
            )
            st.switch_page("pages/login.py")
            st.stop()

    _auth_boot_start = perf_counter()
    _get_auth_mgr().is_authenticated()  # side-effect: populates session_state if cookie present
    log_timing(
        "MAIN_AUTH_BOOTSTRAP",
        (perf_counter() - _auth_boot_start) * 1000,
        f"{_auth_request_meta()} authenticated={bool(st.session_state.get('authenticated'))} "
        f"routing_target={_routing_target or '?'}",
        level="WARNING",
    )
except Exception as _e:
    pass

# =============================================================================
# AUTHENTICATION & LOGOUT HANDLING
# =============================================================================
if params.get("action") == "logout":
    try:
        _logout_route_start = perf_counter()
        from core.auth_environment import is_oidc_enabled

        if is_oidc_enabled():
            from core.auth_manager import stash_logout_context as _stash_logout_context

            _bridge_ready = _stash_logout_context(st.session_state.get("auth_data"))
            log_timing(
                "MAIN_LOGOUT_ROUTE",
                (perf_counter() - _logout_route_start) * 1000,
                f"oidc=True bridge_ready={_bridge_ready} authenticated={bool(st.session_state.get('authenticated'))}",
            )
            st.switch_page("pages/logout_bridge.py")
            st.stop()
        else:
            for _k in ["auth_data", "authenticated"]:
                if _k in st.session_state:
                    del st.session_state[_k]
            st.session_state["_auth_invalidated"] = True
            log_timing(
                "MAIN_LOGOUT_ROUTE",
                (perf_counter() - _logout_route_start) * 1000,
                "oidc=False bridge_ready=False",
            )
            st.switch_page("pages/login.py")
            st.stop()
    except Exception as e:
        log_exception("ERROR during logout routing")
        raise

_auth_ready_for_bg = bool(st.session_state.get("authenticated") and st.session_state.get("auth_data"))

# =============================================================================
# BACKGROUND WARMUPS + REFRESHERS (core/app_startup.py, shared with bip_app.py):
# DB warmup (signed out), table checks + news mirror + freshness watcher + segment store,
# FULLTEXT/EC warmups, DB init + filings prefetch (signed in), cache warmup, screening
# universe warm, store counts, filing scanner, non-SEC warm, M&A overlay, segment-cache refresh.
# =============================================================================
start_background_work(_auth_ready_for_bg)

# =============================================================================
# SIGN-IN GATE — every page except login/logout needs a signed-in user.
# One check here, before any page code runs, instead of a require_auth() line per
# page: 14 page files had theirs commented out, which left their data open to
# anyone. require_auth() redirects to login and st.stop()s; the APP_ENV=LOCAL +
# DEBUG bypass inside it keeps local testing working without a cookie.
# The default page (login) has url_path "".
# =============================================================================
_PUBLIC_PAGES = {"", "login", "logout_bridge"}
_gate_target = getattr(pg, "url_path", "") or ""
if _gate_target not in _PUBLIC_PAGES:
    from core.auth_manager import require_auth as _require_auth
    _require_auth(page=_gate_target)

# =============================================================================
# STARTUP COMPLETE - RUN APP
# =============================================================================
_page_obs_start = None
_page_obs_key = ""
try:
    from components.base_page import bootstrap_page_observability, finish_page_observability
    try:
        _page_obs_key = getattr(pg, "url_path", "") or "main"
    except Exception:
        _page_obs_key = "main"
    _page_obs_start = bootstrap_page_observability(_page_obs_key)
except Exception:
    pass

try:
    # Per-run queue instrumentation for EVERY page (market_data has its own
    # MD_RUN_START). Streamlit runs a session's scripts sequentially: a click
    # during a run waits for it to finish, then starts a fresh run. A gap
    # <100ms since the previous run ended means this run served an interaction
    # that sat QUEUED — the "app is frozen" the user feels, invisible in
    # per-phase timings. Also stamps process uptime so cold-start runs (the
    # first ~30s after a deploy) are identifiable in the log.
    _run_now = perf_counter()
    _prev_end = st.session_state.get("_app_prev_run_end")
    _gap_ms = (_run_now - _prev_end) * 1000 if _prev_end else -1.0
    log_timing(
        "APP_RUN_START", 0,
        f"page={_page_obs_key or '?'} gap_since_prev_run_end_ms={_gap_ms:.0f}"
        f"{' interaction_QUEUED_behind_previous_run' if 0 <= _gap_ms < 100 else ''}",
        level="WARNING",
    )
    pg.run()
    st.session_state["_app_prev_run_end"] = perf_counter()
    try:
        from core.perf_panel import render_perf_panel_if_requested
        render_perf_panel_if_requested()  # ?perf=1 → browser-side breakdown
    except Exception:
        pass
except Exception as e:
    log_exception("FATAL: Error running page")
    raise
finally:
    try:
        if _page_obs_start is not None and _page_obs_key:
            finish_page_observability(_page_obs_key, _page_obs_start)
    except Exception:
        pass
