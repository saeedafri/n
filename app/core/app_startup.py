"""Per-process startup work shared by both entries: main.py (the old app) and bip_app.py (the BIP design, which
replaces main.py on MIP STG via startup.sh). Moved verbatim from main.py (same env-flag guards, same order). Both
entries call these on every script run; the APP_* env flags inside keep each piece to once per process.
"""

import os
import sys
import threading
from pathlib import Path
from time import perf_counter


def prepare_process(app_dir: Path) -> None:
    """main.py's first lines: malloc arenas, tracemalloc, no bytecode, __pycache__ cleanup, boot overlay patch."""
    # glibc malloc arenas — must be set before first heap allocation
    os.environ.setdefault("MALLOC_ARENA_MAX", "2")

    # Optional Python allocation tracing for the memory forensics report. Started
    # as early as possible (before heavy imports) so [MEM_REPORT] can name the exact
    # file:line holding RAM. Off unless MEM_TRACEMALLOC=1 (has ~memory+CPU overhead).
    if os.environ.get("MEM_TRACEMALLOC", "0").strip().lower() in ("1", "true", "yes", "on"):
        try:
            import tracemalloc as _tm
            if not _tm.is_tracing():
                _tm.start(int(os.environ.get("MEM_TRACEMALLOC_FRAMES", "1") or "1"))
        except Exception:
            pass

    # =============================================================================
    # CRITICAL: Disable Python bytecode cache — set BOTH the runtime flag AND
    # the environment variable so every subprocess/worker inherits it too.
    # =============================================================================
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'

    # =============================================================================
    # CRITICAL: Delete ALL __pycache__ on every startup.
    # Runs each time Streamlit re-executes this script (page load / file change).
    # Fast no-op once dont_write_bytecode is in effect (nothing to find).
    # =============================================================================
    try:
        if os.environ.get("APP_PYCACHE_CLEANED") != "1":
            import time as _time
            _pycache_start = _time.perf_counter()
            import shutil as _shutil
            for _pycache_dir in list(app_dir.rglob('__pycache__')):
                _shutil.rmtree(_pycache_dir, ignore_errors=True)
            os.environ["APP_PYCACHE_CLEANED"] = "1"
            os.environ["APP_PYCACHE_CLEANUP_MS"] = f"{(_time.perf_counter() - _pycache_start) * 1000:.2f}"
            del _shutil
            del _time
    except Exception:
        pass

    # =============================================================================
    # Patch Streamlit's static index.html so the grey boot skeleton never shows and
    # a branded Coresight loader covers the full-reload window on every page change.
    # Must run at process start (before the server hands index.html to the browser).
    # Best-effort, idempotent — see core/boot_overlay.py.
    # =============================================================================
    try:
        from core.boot_overlay import patch_streamlit_index_html
        patch_streamlit_index_html()
    except Exception:
        pass

    if os.environ.get("APP_PYCACHE_CLEANUP_MS"):
        try:
            from utils.server_logger import log_timing
            log_timing("MAIN_PYCACHE_CLEANUP", float(os.environ.pop("APP_PYCACHE_CLEANUP_MS")))
        except Exception:
            pass


def setup_ssl() -> None:
    """main.py's SSL setup (after set_page_config, before page registration)."""
    from utils.server_logger import log_exception, log_timing
    try:
        _ssl_start = perf_counter()
        from core.ssl_setup import ensure_ca_cert
        ensure_ca_cert()
        log_timing("MAIN_SSL_SETUP", (perf_counter() - _ssl_start) * 1000)
    except Exception as e:
        log_exception("ERROR in SSL setup")


def start_background_work(auth_ready_for_bg: bool) -> None:
    """main.py's background warmups and refreshers, in its order. Call once auth is known (session_state hydrated
    from the cookie) and before the sign-in gate: some parts run only signed in, some only signed out, most always."""
    from utils.server_logger import log_exception, log_timing

    # =============================================================================
    # BACKGROUND DB WARMUP (unauthenticated-only, one-shot per process)
    # Keeps the login page fast while pre-connecting before the OIDC callback lands.
    # =============================================================================
    if not auth_ready_for_bg and os.environ.get("APP_DB_WARMUP_STARTED") != "1":
        try:
            import threading as _db_threading

            def _warm_db_for_login():
                _warm_start = perf_counter()
                try:
                    from core.database import init_database as _init_database
                    _init_database()
                    log_timing("MAIN_DB_WARMUP_BG", (perf_counter() - _warm_start) * 1000, "status=ok")
                except Exception:
                    log_exception("ERROR in background DB warmup")

            os.environ["APP_DB_WARMUP_STARTED"] = "1"
            _db_thread_start = perf_counter()
            _db_threading.Thread(target=_warm_db_for_login, daemon=True).start()
            log_timing("MAIN_DB_WARMUP_THREAD", (perf_counter() - _db_thread_start) * 1000)
            del _db_threading
        except Exception:
            pass

    # =============================================================================
    # BACKGROUND SERVICES (once per process, signed in or not)
    # Not behind the sign-in gate: the boot warm (startup.sh) runs this script with no
    # user, so behind it the table checks, the local news copy and the freshness
    # watcher waited for the first person to sign in after every deploy — who then
    # got MySQL-speed news and waited on the table checks.
    # =============================================================================
    try:
        if os.environ.get("APP_SCREENING_PREWARM_STARTED") == "1":
            raise RuntimeError("screening prewarm already started")
        import threading as _threading

        def _prewarm_screening_tables():
            try:
                from core.database import init_database as _init_db
                _init_db()
                from data.watchlist_service import ensure_tables as _wl_ensure
                from data.saved_criteria_service import ensure_tables as _sc_ensure
                from data.portal_users_service import ensure_tables as _pu_ensure
                from data.earnings_alert_service import ensure_tables as _ea_ensure
                from data.screening_service import (
                    ensure_segment_member_cache_table,
                    ensure_segment_values_cache_table,
                )
                _wl_ensure()
                _sc_ensure()
                _pu_ensure()
                _ea_ensure()
                # Screening's first visit checked these two on the request path.
                ensure_segment_member_cache_table()
                ensure_segment_values_cache_table()
            except Exception:
                log_exception("ERROR in background screening-tables prewarm")

        os.environ["APP_SCREENING_PREWARM_STARTED"] = "1"
        _prewarm_start = perf_counter()
        _threading.Thread(target=_prewarm_screening_tables, daemon=True).start()
        try:
            from utils.freshness import start as _start_freshness, listen as _fresh_listen
            from data import news_mirror as _news_mirror
            _fresh_listen({t["source"] for t in _news_mirror.TABLES.values()}
                          | {_news_mirror.COMPANIES["source"]}, _news_mirror.sync)
            _news_mirror.start_background_copy()
            _start_freshness()   # persisted caches follow DB writes within ~15 s
            from data import segment_store as _segment_store
            _segment_store.start()   # Segments tab prebuilt per company, changed ones only
        except Exception:
            log_exception("ERROR starting freshness watcher")
        log_timing("MAIN_SCREENING_PREWARM_THREAD", (perf_counter() - _prewarm_start) * 1000)
        del _threading
    except RuntimeError:
        pass
    except Exception:
        pass

    # FULLTEXT + earnings-call warmups: in the background, once per process. They ran
    # on the first signed-in page request after every deploy (1.4-9 s for that user).
    if os.environ.get("APP_AV_FT_WARMED") != "1":
        os.environ["APP_AV_FT_WARMED"] = "1"
        os.environ["APP_EC_WARMED"] = "1"

        def _warm_fulltext_and_ec():
            try:
                _ft_start = perf_counter()
                from core.database import init_database as _init_db, warmup_av_fulltext
                _init_db()
                warmup_av_fulltext()
                log_timing("MAIN_AV_FT_WARMUP", (perf_counter() - _ft_start) * 1000)
            except Exception:
                pass
            if os.getenv("ENABLE_EC_WARMUP", "1").strip() != "0":
                try:
                    _ec_warm_start = perf_counter()
                    from data.repository import warmup_ec_caches
                    warmup_ec_caches()
                    log_timing("MAIN_EC_WARMUP", (perf_counter() - _ec_warm_start) * 1000)
                except Exception:
                    pass
        import threading as _warm_threading
        _warm_threading.Thread(target=_warm_fulltext_and_ec, name="fulltext-ec-warmup", daemon=True).start()


    # =============================================================================
    # DATABASE INITIALIZATION + WARMUPS (authenticated-only)
    # Avoids paying Azure DB setup on unauthenticated login and logout requests.
    # Login callback still works because auth_manager/login_user lazily opens DB.
    # =============================================================================
    if auth_ready_for_bg:
        try:
            _db_init_start = perf_counter()
            from core.database import init_database
            init_database()
            log_timing("MAIN_DB_INIT", (perf_counter() - _db_init_start) * 1000)
        except Exception as e:
            log_exception("ERROR in database initialization")


        # =========================================================================
        # COMPANY-FILINGS PREFETCH WARMUP (authenticated-only, BACKGROUND)
        # The /company_filings filter prefetch runs a DISTINCT+filesort over every
        # metric row of a ticker on coreiq_filing_metrics_v5 (~75k rows for a big
        # filer like AMZN). On a COLD buffer pool (right after a process restart)
        # that first query is ~11s → a 12s "CRITICAL" page load; once the pages are
        # in MySQL's buffer pool it drops to ~0.5s. Warm the shared ticker index +
        # the common heavy filers' pages in the BACKGROUND (never blocks the first
        # render — unlike the FT/EC warmups above) so the first real filings load is
        # already warm. Same query as company_filings._prefetch_ticker_filter_data.
        # =========================================================================
        if (os.getenv("ENABLE_FILINGS_WARMUP", "1").strip() != "0"
                and os.environ.get("APP_FILINGS_PREFETCH_WARMED") != "1"):
            try:
                import threading as _fm_threading

                def _warm_filings_prefetch():
                    _w_start = perf_counter()
                    _ok = 0
                    try:
                        from core.database import db_manager as _fm_db
                        # Warm only the single largest filer by default. Its DISTINCT
                        # scan pulls the shared coreiq_filing_metrics_v5 index into
                        # MySQL's buffer pool, which is what makes EVERY ticker's
                        # later prefetch fast — so warming 8 filers serially (~183s)
                        # just saturated the 5-conn read pool while real users waited.
                        # IT can override via the FILINGS_WARMUP_TICKERS App Setting.
                        _tickers = [t.strip().upper() for t in os.getenv(
                            "FILINGS_WARMUP_TICKERS",
                            "AMZN",
                        ).split(",") if t.strip()]
                        _q = (
                            "SELECT DISTINCT doc_type, "
                            "COALESCE(storage_year, report_fiscal_year, fiscal_year) AS bucket_year, "
                            "COALESCE(fiscal_year, storage_year, report_fiscal_year) AS display_year "
                            "FROM coreiq_filing_metrics_v5 WHERE ticker = :ticker "
                            "ORDER BY doc_type, bucket_year DESC"
                        )
                        for _tk in _tickers:
                            try:
                                _fm_db.execute_query_readonly(_q, {"ticker": _tk})
                                _ok += 1
                            except Exception:
                                pass
                        log_timing(
                            "MAIN_FILINGS_PREFETCH_WARMUP",
                            (perf_counter() - _w_start) * 1000,
                            f"warmed={_ok}/{len(_tickers)}",
                        )
                    except Exception:
                        pass

                os.environ["APP_FILINGS_PREFETCH_WARMED"] = "1"
                _fm_thr_start = perf_counter()
                _fm_threading.Thread(target=_warm_filings_prefetch, daemon=True).start()
                log_timing("MAIN_FILINGS_PREFETCH_WARMUP_THREAD", (perf_counter() - _fm_thr_start) * 1000)
                del _fm_threading
            except Exception:
                pass

    # =============================================================================
    # BACKGROUND CACHE WARMUP (authenticated-only)
    # =============================================================================
    _ENABLE_BG_WARMUP = os.getenv("ENABLE_BG_WARMUP", "1").strip() != "0"
    # Not gated on auth any more. This thread warms the OTHER pages — calendar,
    # earnings calls, news, sectors, companies — and startup.sh now boots the app by
    # calling /_stcore/script-health-check, which runs this script with no session.
    # While it required a signed-in user, that boot run always landed in the
    # unauthenticated branch and every page except Screening stayed cold until a
    # human opened it. The thread is daemon, idempotent per process
    # (builtins._mdp_warmup_started) and honours WARM_ON_BOOT=0.
    if _ENABLE_BG_WARMUP and os.environ.get("APP_BG_WARMUP_STARTED") != "1":
        try:
            _warmup_start = perf_counter()
            from utils.cache_manager import start_background_warmup
            start_background_warmup()
            os.environ["APP_BG_WARMUP_STARTED"] = "1"
            log_timing("MAIN_BG_WARMUP_INIT", (perf_counter() - _warmup_start) * 1000)
        except Exception:
            pass

    # =============================================================================
    # SCREENING UNIVERSE WARM — runs on EVERY script run, signed in or not
    # =============================================================================
    # The two warmups above are mutually exclusive by auth state: the DB one is
    # unauthenticated-only, the cache one authenticated-only. A boot triggered by
    # startup.sh hits /_stcore/script-health-check, which runs the script with NO
    # session — so it lands in the unauthenticated branch and the screening caches
    # were never built. The first real visitor then paid the build: measured on
    # staging at ~5s for screening_universe and ~9.6s for the 4,662-row
    # all-companies universe, with a blank page throughout.
    #
    # Both are materialized, so this is a one-off per deploy; on a warm cache each
    # call returns in ~0ms and this block is a no-op. Sequential on purpose — the
    # two builds hit the same tables, and market-data's sibling app segfaulted its
    # worker running such warms concurrently (mysql C-extension under concurrency).
    if os.getenv("WARM_ON_BOOT", "1").strip().lower() in ("1", "true", "yes", "on") \
            and os.environ.get("APP_SCREENING_WARM_STARTED") != "1":
        os.environ["APP_SCREENING_WARM_STARTED"] = "1"
        try:
            import threading as _sw_threading

            def _warm_screening_universes() -> None:
                import data.screening_service as _svc
                for _name, _fn in (
                    ("screening_universe_v2", "get_base_company_universe"),
                    ("screening_all_companies_universe_v2", "get_all_companies_universe"),
                ):
                    try:
                        _t = perf_counter()
                        _rows = len(getattr(_svc, _fn)())
                        log_timing(f"MAIN_SCREENING_WARM_{_name.upper()}",
                                   (perf_counter() - _t) * 1000, f"rows={_rows}")
                    except Exception:
                        log_exception(f"ERROR warming {_name}")

                # The segment member dropdowns are read on every Screening open —
                # ~280ms each against the member cache, paid twice by whoever opens
                # the page first. Same materialized-cache story as above.
                for _segment_type in ("geographical", "business"):
                    try:
                        _t = perf_counter()
                        _opts = _svc.read_segment_member_options_cache(_segment_type) or []
                        log_timing(f"MAIN_SCREENING_WARM_MEMBERS_{_segment_type.upper()}",
                                   (perf_counter() - _t) * 1000, f"members={len(_opts)}")
                    except Exception:
                        log_exception(f"ERROR warming {_segment_type} member options")

            _sw_thread = _sw_threading.Thread(target=_warm_screening_universes, daemon=True,
                                              name="screening_universe_warm")
            # Without a script-run context a background thread's @st.cache_data calls
            # land outside Streamlit's per-process cache — the materialized files get
            # written, but the in-memory entries stay empty, so the first visitor
            # still rebuilds them. Attaching this boot run's context is what makes the
            # warm count for real sessions too.
            try:
                from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
                _ctx = get_script_run_ctx()
                if _ctx is not None:
                    add_script_run_ctx(_sw_thread, _ctx)
            except Exception:
                pass
            _sw_thread.start()
            del _sw_threading
        except Exception:
            log_exception("ERROR starting screening universe warm")

    # =============================================================================
    # STORE COUNT CACHE — restore once, then keep itself current
    # =============================================================================
    # Both steps are deliberately off the request path. The restore is a single
    # blob download that only fires when /home holds nothing yet (a fresh container
    # that would otherwise re-extract 4,816 filings); the refresh thread then picks
    # up any new company or newly filed 10-K on its own schedule. A page render
    # never waits for either — readers fall back to the existing DB behaviour until
    # the cache has an answer.
    if auth_ready_for_bg and os.environ.get("APP_STORE_COUNT_STARTED") != "1":
        try:
            os.environ["APP_STORE_COUNT_STARTED"] = "1"

            def _start_store_counts() -> None:
                try:
                    from data.store_count_cache import restore_from_blob
                    restored = restore_from_blob()
                    if restored:
                        log_timing("STORE_COUNT_CACHE_RESTORED", 0,
                                   details=f"entries={restored}")
                except Exception:
                    pass
                try:
                    from data.store_count_refresh import start_store_count_refresh
                    start_store_count_refresh()
                except Exception:
                    pass

            threading.Thread(target=_start_store_counts, name="store_count_boot",
                             daemon=True).start()
        except Exception:
            pass

    # =============================================================================
    # FILING CACHE PURGE + BACKGROUND SCANNER (authenticated-only)
    # =============================================================================
    _ENABLE_BG_SCANNER = os.getenv("ENABLE_BG_SCANNER", "1").strip() != "0"
    if _ENABLE_BG_SCANNER and auth_ready_for_bg and os.environ.get("APP_BG_SCANNER_STARTED") != "1":
        try:
            import threading as _scanner_threading

            # Run OFF the render thread. ensure_cache_purge()/init_background_scanner()
            # call _audit_file_cache() → an os.walk() of the filings blob cache, which
            # on STG lives on the /home Azure SMB share and PERSISTS across restarts
            # (~44k files). That walk took 52s SYNCHRONOUSLY here (STG log 17-Jul:
            # MAIN_BG_SCANNER_INIT=52393ms) → the first authenticated page load after
            # every restart was blank for ~52s. Every other warmup in this file is
            # already threaded; this one wasn't. The env flag is set BEFORE the thread
            # so a second concurrent request never spawns a duplicate.
            def _init_bg_scanner():
                _scanner_start = perf_counter()
                try:
                    from utils.background_scanner import ensure_cache_purge, init_background_scanner
                    ensure_cache_purge()
                    init_background_scanner(auto_start=True)
                    log_timing("MAIN_BG_SCANNER_INIT", (perf_counter() - _scanner_start) * 1000)
                except Exception:
                    log_exception("ERROR in background scanner init")

            os.environ["APP_BG_SCANNER_STARTED"] = "1"
            _scanner_threading.Thread(target=_init_bg_scanner, daemon=True, name="bg-scanner-init").start()
            del _scanner_threading
        except Exception:
            pass

    # =============================================================================
    # NON-SEC FILING CACHE WARM-UP (authenticated-only)
    # =============================================================================
    if auth_ready_for_bg and os.environ.get("APP_NON_SEC_WARMUP_STARTED") != "1":
        try:
            import threading as _nonsec_threading

            def _warm_non_sec_cache():
                try:
                    from utils.non_sec_blob_fallback import (
                        get_non_sec_tickers_from_db,
                        warm_non_sec_cache_at_startup,
                    )
                    tickers_with_names = get_non_sec_tickers_from_db()
                    if tickers_with_names:
                        tickers = [t for t, _ in tickers_with_names]
                        warm_non_sec_cache_at_startup(tickers, max_workers=32)
                except Exception:
                    log_exception("ERROR in background non-SEC cache warmup")

            _nonsec_start = perf_counter()
            os.environ["APP_NON_SEC_WARMUP_STARTED"] = "1"
            _nonsec_threading.Thread(target=_warm_non_sec_cache, daemon=True).start()
            log_timing("MAIN_NON_SEC_WARMUP_THREAD", (perf_counter() - _nonsec_start) * 1000)
            del _nonsec_threading
        except Exception:
            pass

    # =============================================================================
    # EARNINGS ALERT DISPATCH: moved out of the app (2026-12-12). The daily "Earnings calendar — reminder"
    # emails are sent by a scheduled job on the Mac mini pipeline host (08:05 UTC, one email per user,
    # claim-before-send dedupe). The Calendar page's alert preferences and the "preferences saved" email are unchanged.
    # =============================================================================

    # =============================================================================
    # FORECAST AUTO-REFRESH: moved out of the app (2026-12-11). The twice-daily forecast refresh
    # runs as a scheduled job on the Mac mini pipeline host (staging DB). The Forecasting Admin
    # page's manual refresh is unchanged.
    # =============================================================================

    # =============================================================================
    # M&A OVERLAY AUTO-ENRICH (6-hourly; ON by default). Fixes acquirer/target for
    # M&A rows the nightly ETL inserts with regex garbage, via edgartools in a
    # daemon thread — no DB writes, never blocks page render. Disable with
    # ENABLE_MA_OVERRIDES_AUTO=0.
    # Spec: docs/superpowers/specs/2026-07-15-calendar-ma-acquirer-target-repair-design.md
    # =============================================================================
    if (auth_ready_for_bg
            and os.getenv("ENABLE_MA_OVERRIDES_AUTO", "1").strip() not in ("0", "", "false", "False")
            and os.environ.get("APP_MA_OVERRIDES_AUTO_STARTED") != "1"):
        try:
            from utils.ma_overrides_auto import start_ma_overrides_auto

            os.environ["APP_MA_OVERRIDES_AUTO_STARTED"] = "1"
            start_ma_overrides_auto()
        except Exception:
            pass

    # =============================================================================
    # SEGMENT-CACHE AUTO-REFRESH (staleness-driven; ON by default). One daemon
    # thread rebuilds the screening segment values/member caches only when the
    # source coreiq_filing_metrics_v5 grew (cheap MAX(id) gate — the lazy trigger
    # only fired on an empty table, so on a persistent DB table it never refreshed
    # and drifted 24 days stale). Exactly-once across instances via an atomic DB
    # claim; RAM-safe (~10MB build). Disable with ENABLE_SEGMENT_CACHE_AUTO_REFRESH=0.
    # Spec: docs/superpowers/specs/2026-07-18-log-investigation-and-segment-cache-automation-design.md
    # =============================================================================
    if (auth_ready_for_bg
            and os.getenv("ENABLE_SEGMENT_CACHE_AUTO_REFRESH", "1").strip() not in ("0", "", "false", "False")
            and os.environ.get("APP_SEG_CACHE_REFRESH_STARTED") != "1"):
        try:
            from utils.segment_cache_auto_refresh import start_segment_cache_auto_refresh

            os.environ["APP_SEG_CACHE_REFRESH_STARTED"] = "1"
            start_segment_cache_auto_refresh()
        except Exception:
            pass

    # BIP COMPANY BUILDER (bip/bulk): one low-priority process per container builds every company's BIP views
    # (the web process only reads them). BIP_BUILD=0: off.
    if os.environ.get("APP_BIP_BULK_STARTED") != "1":
        os.environ["APP_BIP_BULK_STARTED"] = "1"
        try:
            from bip import bulk as _bip_bulk
            _bip_bulk.start_process()
        except Exception:
            log_exception("ERROR starting the BIP company builder")
