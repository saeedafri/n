"""Segments tab, prebuilt: one small file per company holding exactly what the tab
shows — the finished Business/Geographic tables for Annual and Quarterly, the
dates its range pickers offer and whether Quarterly exists (2-4 KB gzipped).
No raw filing rows are kept anywhere.

Read (every page view): memory, else one small file. No database.
  * nothing stored yet  -> None; the company jumps the build queue and the page
    shows a short placeholder until it lands (seconds);
  * stored under older rules (a deploy changed the Segments code) -> served, and
    queued to rebuild.

Build (one background thread, throttled so viewers keep the core):
  * a company is rebuilt only when its rows in coreiq_filing_metrics_v5 changed
    (version = newest id + row count, index-only ~0.3 s) or the rules did;
  * new rows: the freshness watcher reports a write to the table within ~10 s and
    the companies with ids above the last one seen are queued, SETTLE_S later so
    a load still in progress is built once, from its finished rows;
  * at boot and every VERIFY_S each company's version is compared with its file
    (rows deleted with no insert, anything changed while the app was down).

    SEGMENT_PREBUILD=0   no boot/periodic sweep (views and new rows still build)
"""
import gzip
import hashlib
import inspect
import os
import pickle
import re
import threading
import time
from collections import OrderedDict
from datetime import date

from utils.server_logger import log_structured_error, log_timing, log_warning

SETTLE_S = float(os.getenv("SEGMENT_SETTLE_S", "30"))
VERIFY_S = float(os.getenv("SEGMENT_VERIFY_S", "1800"))
THROTTLE = float(os.getenv("SEGMENT_BUILD_THROTTLE", "1.0"))   # idle time per second of build
QUARTER_WINDOW = (date(2010, 1, 1), date(2030, 12, 31))        # the tab's quarterly range pickers
SOURCE_TABLE = "coreiq_filing_metrics_v5"
NO_ANNUAL = {"years": [], "period_dates": {}, "business_segments": {}, "geo_segments": {}, "source": "none"}
NO_QUARTERLY = {**NO_ANNUAL, "revenue_totals": {}}
VIEWER, CHANGED, SWEEP = 0, 1, 2                                # queue priorities

_TICKER = re.compile(r"[A-Za-z0-9.^-]{1,20}")
_COND = threading.Condition()
_MEM = OrderedDict()          # ticker -> bundle, most recent last
_MEM_MAX = 256
_WANT = {}                    # ticker -> (priority, due monotonic)
_FAILED = {}                  # ticker -> monotonic time its last build failed
_STATE = {"started": False, "watermark": None}


def _repo():
    from data.repository import SegmentDataRepository
    return SegmentDataRepository


def rules():
    """What decides a stored result: the Segments rules (the whole repository class
    and its mapping files) plus build() here. Queue/plumbing edits do not count."""
    own = _STATE.get("own")
    if own is None:
        own = _STATE["own"] = hashlib.sha1(inspect.getsource(build).encode()).hexdigest()[:6]
    return f"{_repo().rules_version()}.{own}"


# ── storage ─────────────────────────────────────────────────────────────────
def _path(ticker):
    from utils.materialize import _cache_dir
    root = _cache_dir()
    if not root:
        return None
    folder = os.path.join(root, "segment_store")
    if _STATE.get("folder") != folder:
        os.makedirs(folder, exist_ok=True)
        _STATE["folder"] = folder
    return os.path.join(folder, f"{ticker}.pkl.gz")


def _remember(ticker, bundle):
    with _COND:
        _MEM[ticker] = bundle
        _MEM.move_to_end(ticker)
        while len(_MEM) > _MEM_MAX:
            _MEM.popitem(last=False)


def read(ticker):
    """The stored bundle, or None. Memory or one small file — never the database."""
    if not _TICKER.fullmatch(ticker or ""):
        return None
    with _COND:
        bundle = _MEM.get(ticker)
        if bundle is not None:
            _MEM.move_to_end(ticker)
            return bundle
    path = _path(ticker)
    if not path or not os.path.exists(path):
        return None
    try:
        with gzip.open(path, "rb") as f:
            bundle = pickle.load(f)
    except Exception as exc:
        log_structured_error(exc, page="segment_store", component="segment_store.read",
                             operation="read_bundle", context=ticker)
        return None
    _remember(ticker, bundle)
    return bundle


def _save(ticker, bundle):
    path = _path(ticker)
    if not path:
        return 0
    tmp = f"{path}.tmp{threading.get_ident()}"
    try:
        with gzip.open(tmp, "wb", compresslevel=9) as f:
            pickle.dump(bundle, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):          # a failed write (disk full) leaves no debris
            os.remove(tmp)
    _remember(ticker, bundle)
    return os.path.getsize(path)


# ── build ───────────────────────────────────────────────────────────────────
def _day(value):
    return value.date() if hasattr(value, "date") else value


def build(ticker):
    """Everything the tab shows for one company, from the database. Raises on a
    database error, so a failure never replaces a stored copy."""
    repo = _repo()
    version = repo.current_data_version(ticker)          # before the rows: a load landing
    rows = repo._query_all_db_rows(ticker, raising=True)  # mid-build is seen next check
    q_rows = repo._fetch_all_db_rows_quarterly(ticker, repo.FULL_START, repo.FULL_END, raising=True)
    # Dates first: the builders below may edit the rows they are given.
    fye = repo._fye_month(ticker)
    annual_dates = [repo._fye_display_date(y, fye) for y in sorted(repo._fiscal_year_ends(rows))]
    lo, hi = QUARTER_WINDOW
    q_dates = sorted({_day(r["period_end"]) for r in q_rows
                      if r.get("period_end") and lo <= _day(r["period_end"]) <= hi})
    has_quarterly = bool(q_rows)

    annual = repo._build_segment_tables_from_rows(ticker, rows, repo.FULL_START, repo.FULL_END)
    if annual is None:
        edgar = repo._fetch_from_edgartools(ticker)     # companies not loaded yet
        annual = repo._within_dates(edgar, repo.FULL_START, repo.FULL_END) if edgar else dict(NO_ANNUAL)
    quarterly = (repo._build_segment_tables_quarterly(ticker, repo.FULL_START, repo.FULL_END, rows=q_rows)
                 or dict(NO_QUARTERLY))
    return {"rules": rules(), "version": version, "built": time.time(),
            "has_quarterly": has_quarterly,
            "annual": {"tables": annual, "dates": annual_dates},
            "quarterly": {"tables": quarterly, "dates": q_dates}}


def _build_and_save(ticker, why):
    started = time.perf_counter()
    bundle = build(ticker)
    size = _save(ticker, bundle)
    with _COND:
        _FAILED.pop(ticker, None)
    log_timing("SEGMENT_STORE_BUILD", (time.perf_counter() - started) * 1000,
               details=f"ticker={ticker} why={why} version={bundle['version']} bytes={size}")
    return bundle


# ── public ──────────────────────────────────────────────────────────────────
def get(ticker, priority=VIEWER):
    """The stored bundle (None if none yet). A missing or out-of-date one is
    queued — first in line for a page; the caller never waits on the database."""
    start()
    bundle = read(ticker)
    if (_TICKER.fullmatch(ticker or "") and _STATE.get("busy") != ticker
            and (bundle is None or bundle.get("rules") != rules())):
        request(ticker, priority)
    return bundle


def current(ticker):
    """For background jobs (screening index): the bundle, checked against the
    database now and rebuilt here if it is out of date."""
    bundle = read(ticker)
    if (bundle is not None and bundle.get("rules") == rules()
            and bundle.get("version") == _repo().current_data_version(ticker)):
        return bundle
    if not _TICKER.fullmatch(ticker or ""):
        return build(ticker)
    return _build_and_save(ticker, "checked")


def status(ticker):
    """'ready', 'failed' (last build raised, nothing stored) or 'building'."""
    if read(ticker) is not None:
        return "ready"
    with _COND:
        return "failed" if ticker in _FAILED and ticker not in _WANT else "building"


def request(ticker, priority, delay=0.0):
    """Queue a rebuild. A higher priority wins; a delayed (settling) request
    asked again waits for the newer rows."""
    due = time.monotonic() + delay
    with _COND:
        old = _WANT.get(ticker)
        if old is None or priority < old[0]:
            _WANT[ticker] = (priority, due if old is None or delay else min(old[1], due))
        elif delay:
            _WANT[ticker] = (old[0], max(old[1], due))
        _COND.notify_all()


# ── background ──────────────────────────────────────────────────────────────
def _next():
    with _COND:
        while True:
            now = time.monotonic()
            ready = [(p, d, t) for t, (p, d) in _WANT.items() if d <= now]
            if ready:
                priority, _due, ticker = min(ready)
                del _WANT[ticker]
                return ticker, priority
            soonest = min((d for _p, d in _WANT.values()), default=None)
            _COND.wait(None if soonest is None else max(0.05, soonest - now))


def _rest(seconds):
    """Leave the core to viewers, but wake at once if a viewer is waiting."""
    until = time.monotonic() + seconds
    with _COND:
        while time.monotonic() < until and not any(p == VIEWER for p, _d in _WANT.values()):
            _COND.wait(until - time.monotonic())


def _max_id():
    from core.database import db_manager
    rows = db_manager.execute_query_readonly_raising(f"SELECT MAX(id) AS m FROM {SOURCE_TABLE}", {})
    return (rows[0]["m"] if rows else None) or 0


def _work_loop():
    try:
        _STATE["watermark"] = _max_id()
    except Exception as exc:
        log_warning(f"[SEGMENT_STORE] watermark unavailable: {exc}")
    while True:
        ticker, priority = _next()
        started = time.perf_counter()
        _STATE["busy"] = ticker
        try:
            _build_and_save(ticker, ("viewer", "new rows", "sweep")[priority])
        except Exception as exc:
            with _COND:
                _FAILED[ticker] = time.monotonic()
            log_structured_error(exc, page="segment_store", component="segment_store._work_loop",
                                 operation="build_bundle", context=ticker)
        finally:
            _STATE["busy"] = None
        _rest(THROTTLE * (time.perf_counter() - started))


def _on_rows_written(_tables=None):
    """Freshness watcher: queue the companies that got new rows since the last look."""
    from core.database import db_manager
    try:
        with _COND:
            low = _STATE["watermark"]
        high = _max_id()
        if low is None or high <= low:
            with _COND:
                _STATE["watermark"] = max(high, low or 0)
            return
        rows = db_manager.execute_query_readonly_raising(
            f"SELECT DISTINCT ticker FROM {SOURCE_TABLE} WHERE id > :low AND id <= :high",
            {"low": low, "high": high})
        with _COND:
            _STATE["watermark"] = max(high, _STATE["watermark"] or 0)
        for r in rows:
            if _TICKER.fullmatch(r.get("ticker") or ""):
                request(r["ticker"], CHANGED, delay=SETTLE_S)
    except Exception as exc:
        log_warning(f"[SEGMENT_STORE] new-rows check failed: {type(exc).__name__}: {str(exc)[:150]}")


def stale_tickers(tickers):
    """Those with no file, older rules, or a different data version (one indexed
    query each)."""
    repo, want = _repo(), rules()
    for ticker in tickers:
        bundle = read(ticker)
        try:
            if bundle is None or bundle.get("rules") != want or \
                    bundle.get("version") != repo.current_data_version(ticker):
                yield ticker
        except Exception as exc:
            log_warning(f"[SEGMENT_STORE] version check {ticker}: {type(exc).__name__}")
        time.sleep(0.02)


def universe():
    """The companies the Market Data page lists, default landing ticker first."""
    from data.repository import CompanyRepository
    tickers = sorted({str(r.get("ticker") or "").strip() for r in CompanyRepository.get_companies_rows() or []}
                     - {""})
    return sorted((t for t in tickers if _TICKER.fullmatch(t)), key=lambda t: t != "AMZN")


def _sweep_loop():
    while True:
        started, queued = time.perf_counter(), 0
        try:
            for ticker in stale_tickers(universe()):
                request(ticker, SWEEP)
                queued += 1
        except Exception as exc:
            log_structured_error(exc, page="segment_store", component="segment_store._sweep_loop",
                                 operation="sweep")
        log_timing("SEGMENT_STORE_SWEEP", (time.perf_counter() - started) * 1000,
                   details=f"queued={queued}", level="WARNING")
        if VERIFY_S <= 0:
            return
        time.sleep(VERIFY_S)


def start():
    """Start the build thread, the new-rows listener and the sweep, once."""
    with _COND:
        if _STATE["started"]:
            return
        _STATE["started"] = True
    threading.Thread(target=_work_loop, name="segment-build", daemon=True).start()
    try:
        from utils.freshness import listen, start as start_watcher
        listen({SOURCE_TABLE}, _on_rows_written)
        start_watcher()
    except Exception as exc:
        log_warning(f"[SEGMENT_STORE] new-rows listener not started: {exc}")
    if os.getenv("SEGMENT_PREBUILD", "1").strip() != "0":
        threading.Thread(target=_sweep_loop, name="segment-sweep", daemon=True).start()
