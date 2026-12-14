"""The Company pages' data, built by MIP from the market-data database (read-only): per company
`v1/md/<T>/header`, `<tab>.<period>` (the views BIP's publisher wrote) and `<tab>.<period>.base` (what a Range other
than 5 years is cut from).

No page runs: each tab's own branch of MIP's market_data page (render_page's `elif selected_tab == ...` body) is
compiled into a function and run alone with the page's default filters, its st calls captured; the captured HTML is
turned into the view's cell text by BIP's own TableText. Bases come from BIP's publisher/base.py (vendored), fed the
same captured renders. Excel files are built on click by the page's own builder. Additional Data is built from the
database rows only (one bulk query); a visitor of a company with no rows starts the page's live SEC lookup.

Everything lives in ONE SQLite file (`part`: name → zlib(JSON)). Wave 8: the builder is a separate process
(bip/bulk: every company from tables read once, the group modules reuse this file's render/base code); the web
process only reads here. A company not built yet answers None (the page shows "—") and asks the builder to put it
first; the page fills when it lands (store.wait_for). Additional Data with the live SEC lookup on a user's first open
runs in the builder too (bulk.want(t, "sec")).
"""
from __future__ import annotations

import ast
import inspect
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zlib
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import streamlit

from bip import company, data, legacy, store

log = logging.getLogger("bip.build_company")

VERSION = "1"                                        # bump to rebuild every company (a change in what is stored)
PERIODS = ("annual", "quarterly")
BASE_TABS = ("income_statement", "balance_sheet", "cash_flow", "ratios", "key_stats", "segment_data")
TITLES = {"company_profile": "Company_Profile", "key_stats": "Key_Stats", "income_statement": "Income_Statement",
          "balance_sheet": "Balance_Sheet", "cash_flow": "Cash_Flow", "ratios": "Ratios", "segment_data": "Segment_Data",
          "ratings": "Ratings"}
# per-ticker inputs of the page's tab branches (render_page's own locals); filled per render
FREE = ("selected_ticker", "start_date", "end_date", "conversion_rate", "reported_currency", "sort_ascending",
        "historical_rate_map", "units_scale", "units_label", "company", "_period_type_eff_title", "_period_type_db",
        "_render_period_fallback_notice", "_time", "_timings", "period_type_key", "ThreadPoolExecutor", "_pf_executor",
        "_pf_history_future", "_pf_quote_future", "_pf_submit_t", "_set_md_thread_ctx")
SHARED_CACHES = {"get_companies_map", "get_companies", "get_to_currencies", "get_all_sources"}   # not per company: kept

legacy.refuse_writes()                               # the builder only reads the database

# ── the page's st calls, captured per thread ────────────────────────────────────────────────────────────────────────
LOCAL = threading.local()


class Session(dict):
    __getattr__ = dict.get

    def __setattr__(self, key, value):
        self[key] = value


class Render:
    """What one tab branch draws: blocks as BIP's view docs hold them, and its Excel builder."""
    def __init__(self, session: dict):
        self.blocks, self.excel, self.session_state = [], None, Session(session)

    def html(self, body, **_):
        self.blocks.append({"t": "html", "h": str(body)})

    def markdown(self, body, unsafe_allow_html=False, **_):
        self.blocks.append({"t": "html", "h": str(body)} if unsafe_allow_html else {"t": "markdown", "h": str(body)})

    def note(self, level):
        return lambda body, **_: self.blocks.append({"t": "note", "level": level, "text": str(body)})

    def __getattr__(self, name):
        if name in ("info", "warning", "error", "success"):
            return self.note(name)
        if name in ("plotly_chart", "altair_chart", "line_chart", "bar_chart", "caption", "write", "divider", "toast"):
            return lambda *a, **k: None
        if name in ("expander", "container", "empty", "spinner", "popover", "form"):
            return lambda *a, **k: self
        raise AttributeError(name)

    def columns(self, spec, **_):
        return [self] * (spec if isinstance(spec, int) else len(spec))

    def tabs(self, labels, **_):
        return [self] * len(labels)

    def fragment(self, func=None, **_):
        return func if callable(func) else (lambda f: f)

    def rerun(self, **_):
        return None

    def selectbox(self, label, options, index=0, **_):
        options = list(options)
        return options[index] if options and index is not None else None

    def segmented_control(self, label, options, default=None, **_):
        return default

    def button(self, *a, **k):
        return False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Capture:
    """`st` inside the compiled page: the current thread's Render, else streamlit itself."""
    def __getattr__(self, name):
        render = getattr(LOCAL, "render", None)
        if render is not None:
            try:
                return getattr(render, name)
            except AttributeError:
                pass
        return getattr(streamlit, name)


def keep_download(label="", filename="", build_fn=None, **_):
    LOCAL.render.excel = (filename, build_fn)


PAGE: dict = {}
PAGE_LOCK = threading.Lock()


def page() -> dict:
    """market_data.py's names (functions, constants; bare calls skipped) plus each tab branch of render_page as a
    function `tab_<name>(**FREE)`, in a namespace of its own whose `st` is Capture."""
    with PAGE_LOCK:
        if PAGE:
            return PAGE
        path, tree = str(company.page_path("market_data")), company.page_tree("market_data")
        space = {"__name__": "bip_market_data_build", "__file__": path}
        for node in tree.body:
            if not isinstance(node, ast.Expr):
                try:
                    exec(compile(ast.Module([node], []), path, "exec"), space)
                except Exception:
                    pass
        render_page = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "render_page")
        node = next(n for n in ast.walk(render_page) if isinstance(n, ast.If) and isinstance(n.test, ast.Compare)   # the tab
                    and ast.unparse(n.test) == "selected_tab == 'company_profile'" and "'ratings'" in ast.unparse(n.orelse or [ast.Pass()]))
        while isinstance(node, ast.If):
            if isinstance(node.test, ast.Compare) and isinstance(node.test.comparators[0], ast.Constant):
                tab = node.test.comparators[0].value
                fn = ast.FunctionDef(name=f"tab_{tab}", args=ast.arguments(posonlyargs=[], args=[ast.arg(a) for a in FREE],
                                     kwonlyargs=[], kw_defaults=[], defaults=[]), body=node.body, decorator_list=[],
                                     returns=None, type_params=[])
                exec(compile(ast.fix_missing_locations(ast.Module([fn], [])), path, "exec"), space)
            node = node.orelse[0] if len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If) else None
        space["st"], space["lazy_download_button"] = Capture(), keep_download
        PAGE.update(space)
        return PAGE


def load_base() -> dict:
    """BIP's publisher/base.py (vendored): the same base builders BIP's publisher runs, minus the key stats
    capitalization box no page reads (653 forex round trips for TGT)."""
    path = Path(__file__).parent / "vendor" / "publisher" / "base.py"
    space = {"__name__": "bip_base"}
    exec(compile(path.read_text(), str(path), "exec"), space)
    space["ks_cap"] = lambda *a, **k: None
    return space


BASE = load_base()


# ── one tab's view, as the page shows it by default ─────────────────────────────────────────────────────────────────
def months(d: date) -> str:
    return d.strftime("%B %Y")


def tab_dates(t: str, tab: str, period: str):
    """(min, max, available dates) of a tab, as render_page reads them."""
    from data import repository as r
    if tab == "ratings":
        dates = r.RatingsDataRepository.get_available_dates(t)
        return (dates[0], dates[-1], dates) if dates else (*r.RatingsDataRepository.get_date_range(t), dates)
    if tab == "estimates":
        lo, hi = r.AnalystEstimatesRepository.get_date_range(t, period)
        if lo is None:
            today = date.today()
            return today, today, [today]
        return lo, hi, r.AnalystEstimatesRepository.get_available_dates(t, period)
    if tab == "forecasting":
        m = r.ModelForecastsRepository
        if period == "quarterly":
            return (*m.get_quarterly_date_range(t), m.get_quarterly_available_dates(t))
        return (*m.get_date_range(t), m.get_available_dates(t))
    repo = {"balance_sheet": r.BalanceSheetRepository, "cash_flow": r.CashFlowRepository, "key_stats": r.KeyStatsRepository,
            "ratios": r.RatiosRepository, "segment_data": r.SegmentDataRepository}.get(tab, r.IncomeStatementRepository)
    return (*repo.get_date_range(t, period), repo.get_available_dates(t, period))


PERIOD_TYPES: dict = {}                              # (ticker, tab) → the page's answer, until the next clear_caches


def period_types(t: str, tab: str) -> list:
    from data.repository import SegmentDataRepository
    if tab == "company_profile":
        return ["Annual"]
    if tab == "segment_data":
        return ["Annual", "Quarterly"] if SegmentDataRepository.has_quarterly_segment_data(t) else ["Annual"]
    # the page's own function without its caches: its disk copy never expires for forecasting (it reads no table while
    # quarterly forecasting was paused, so laptop and STG caches still answer ["Annual"] for every company). Asked
    # once per company and tab here: every render (both periods, each base's full-range render) asked again, 18
    # identical queries per company (measured, w7-perf).
    if (t, tab) not in PERIOD_TYPES:
        PERIOD_TYPES[t, tab] = inspect.unwrap(page()["get_available_period_types"])(t, tab)
    return list(PERIOD_TYPES[t, tab])


def nearest(dates: list, labels: list, when: date) -> str:
    return months(when) if months(when) in labels else months(min(dates, key=lambda d: abs((d - when).days)))


def render(t: str, tab: str, period: str, who: dict, start: date | None = None, end: date | None = None) -> dict:
    """The tab's view doc (BIP's v1/md/<T>/<tab>.<period> shape: controls, blocks, tables, excel) with the page's
    default filters, or Start/End given (for a base's full history). `who`: the company's overview and currency."""
    p = page()
    types = period_types(t, tab)
    title = period.title() if period.title() in types else (types[0] if types else "Annual")
    pdb = title.lower()
    lo, hi, dates = (None, None, None) if tab == "company_profile" else tab_dates(t, tab, pdb)
    reported, controls = who["currency"], {}
    session = {"target_currency": reported, "from_currency": reported, "conversion_mode": "Today's Spot Rate",
               "units": "Millions (mm)", "period_type_market_data_shared": title, f"_ratings_settled_{t}": True}
    if lo and hi:
        try:
            default = hi.replace(year=hi.year - 5)
        except ValueError:
            default = hi.replace(year=hi.year - 5, day=28)
        given, start, end = bool(start), start or max(default, lo), end or hi
        if dates:
            labels = [months(d) for d in dates]
            first, last = nearest(dates, labels, start), nearest(dates, labels, end)
            if not given:                             # the settled page: its second run reads the widgets' dates back
                by_label = {months(d): d for d in dates}
                start, end = by_label[first], by_label[last]
            controls = {} if tab == "ratings" else {"period_type_select_shared": {"value": title, "options": types}}
            controls |= {"start_dt_shared": {"value": first, "options": labels},
                         "end_dt_shared": {"value": last, "options": labels},
                         "sort_order_select_shared": {"value": "Earliest", "options": ["Earliest", "Latest"]}}
            if tab not in ("ratios", "ratings"):
                controls |= {"conversion_mode_select": {"value": "Today's Spot Rate", "options": ["Today's Spot Rate", "Historical"]},
                             "currency_from_unified": {"value": reported, "options": [reported]},
                             "currency_to_unified": {"value": reported, "options": who["to"]},
                             "units_select": {"value": "Millions (mm)", "options": ["Millions (mm)", "Billions (bn)", "Thousands (k)"]}}
    blocks, excel = [], None
    if tab == "company_profile" or (lo and hi):
        LOCAL.render = out = Render(session)
        fell_back = title != period.title() and tab in ("income_statement", "balance_sheet", "cash_flow", "key_stats", "ratios", "segment_data")
        label = {"income_statement": "income statement", "balance_sheet": "balance sheet", "cash_flow": "cash flow",
                 "key_stats": "key stats", "ratios": "ratios", "segment_data": "segment data"}.get(tab, "")
        notice = lambda: out.info(f"{period.title()} {label} data is not reported for this company — showing {title} instead.") if fell_back else None
        try:
            p[f"tab_{tab}"](
                selected_ticker=t, start_date=start, end_date=end, conversion_rate=1.0, reported_currency=reported,
                sort_ascending=True, historical_rate_map=None, units_scale=1.0, units_label="Millions", company=who["company"],
                _period_type_eff_title=title, _period_type_db=pdb, _render_period_fallback_notice=notice, _time=time,
                _timings={}, period_type_key="period_type_market_data_shared", ThreadPoolExecutor=ThreadPoolExecutor,
                _pf_executor=None, _pf_history_future=None, _pf_quote_future=None, _pf_submit_t=None,
                _set_md_thread_ctx=lambda: None)
        finally:
            LOCAL.render = None
        blocks, excel = out.blocks, out.excel
    elif tab != "company_profile":
        blocks = [{"t": "note", "level": "info", "text": "No extracted data available. Check official filings."}]
    view = {"v": 1, "ticker": t, "tab": tab, "period": None if tab in ("company_profile", "ratings") or not controls else title,
            "code": VERSION, "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "controls": controls, "blocks": blocks, "tables": data.tables_of(blocks)}
    if excel and view["tables"]:                      # the page draws its button over an empty view too; BIP said "empty"
        view["excel"] = {"name": excel[0]}
    view["_excel"] = excel                            # dropped before saving: the builder of a click
    view["_dates"] = (start, end, dates)
    return view


def rows_of(blocks: list) -> list:
    return [r for t in data.tables_of(blocks) for r in t["rows"]]


def widest_rows(blocks: list) -> list:
    return max(data.tables_of(blocks) or [{"rows": []}], key=lambda t: len(t["rows"]))["rows"]


def base_of(t: str, tab: str, view: dict, who: dict):
    """The tab's base (BIP's publisher/base.py for this view), None when the base builder refuses it."""
    b = BASE
    opts = (view["controls"].get("start_dt_shared") or {}).get("options") or []
    if not opts or (tab != "ratings" and not view["period"]):
        return None
    _, _, dates = view["_dates"]
    by_label = {months(d): d for d in dates}          # the page's date_values: a later date wins a shared label
    full = lambda: render(t, tab, view["period"], who, by_label[opts[0]], by_label[opts[-1]])
    if tab == "ratings":
        doc, why = ratings_base(t, view)
    elif tab == "ratios":
        doc, why = b["column_base"](tab, full(), view, widest_rows)
    elif tab == "key_stats":
        doc, why = b["keystats_base"](t, view["period"], view)
    elif tab == "segment_data":
        doc, why = b["segments_base"](t, view["period"], full(), view, 1.0, rows_of)
    else:
        doc, why = b["statement_base"](t, tab, view["period"], full(), 1.0)
    if not doc:
        log.info("base %s %s %s refused: %s", t, tab, view["period"], why)
        return None
    doc.pop("cap", None)
    if tab != "ratios" and tab != "ratings":
        c = view["controls"]
        doc |= {"from": c["currency_from_unified"]["value"], "to_options": c["currency_to_unified"]["options"]}
    return doc


def ratings_base(t: str, view: dict):
    """render_ratings_data's own output for every Start <= End and both sorts (BIP base.ratings_base, on Capture)."""
    from data.repository import RatingsDataRepository as R
    opts = R.get_available_dates(t)
    c = view["controls"]
    if [months(d) for d in opts] != (c.get("start_dt_shared") or {}).get("options"):
        return None, "date options differ from the view's"
    outs, at, seen = [], {}, {}
    for i, s in enumerate(opts):
        for e in opts[i:]:
            for asc in (True, False):
                LOCAL.render = out = Render({f"_ratings_settled_{t}": True})
                try:
                    page()["render_ratings_data"](t, s, e, asc)
                finally:
                    LOCAL.render = None
                key = json.dumps(out.blocks)
                if key not in seen:
                    seen[key] = len(outs)
                    outs.append(out.blocks)
                at[f"{s.isoformat()}|{e.isoformat()}|{int(asc)}"] = seen[key]
    return {"v": 1, "kind": "ranges", "tab": "ratings", "dates": [d.isoformat() for d in opts], "outs": outs, "at": at}, ""


def header(t: str, who: dict) -> dict:
    """The page's company header (components/navigation.py render_company_header): the name line pages read."""
    from html import escape
    co = who["company"]
    # escaped as BIP's sanitised header text is (& < > only): data.company_title reads the text as is, so MIP's
    # _escape_html_for_display ("Kohl&#39;s") showed "Kohl&#39;s" on every Kohl's page
    return {"ticker": t, "badges": {},                # toolbar.py flags no tab "Testing in Progress" any more
            "h": f'<div class="company-header-section"><div class="company-header-left"><div class="company-name-dropdown">'
                 f'<span>{escape(co.name, quote=False)} ({co.exchange or "NYSE"}:{co.ticker})</span></div></div></div>'}


def who_is(t: str) -> dict | None:
    from data.repository import CompanyOverviewRepository, ForexRepository
    co = CompanyOverviewRepository.get_company_overview_or_master(t)
    if co is None:
        return None
    reported = page()["_get_company_reported_currency"](t) or "USD"
    to = [reported] + [c for c in ForexRepository.get_to_currencies(reported) if c != reported]
    return {"company": co, "currency": reported, "to": list(dict.fromkeys(to))}


SEG = threading.local()                              # .quiet in a build: MIP's segment store is read, never queued or
                                                     # filled with what only SEC would give (.skipped: SEC was needed)


def segments(t: str) -> bool:
    """MIP's shared segment store for the company, checked against its filing rows and rebuilt when they changed, saved
    only when the build did not need SEC (what the old page would write itself). False: the company has filing rows
    but no segment tables (the old page asks SEC): nothing is written, and the company's first visitor starts MIP's
    own build (`view`). A company with no rows is left to its first visitor too."""
    from data import segment_store
    from data.repository import SegmentDataRepository
    try:
        version = SegmentDataRepository.current_data_version(t)
        if version.endswith(":0"):
            return True
        bundle = segment_store.read(t)
        if bundle and bundle.get("rules") == segment_store.rules() and bundle.get("version") == version:
            return True
        SEG.skipped = False
        fresh = segment_store.build(t)
        if SEG.skipped:
            return False
        segment_store._save(t, fresh)
    except Exception:
        log.exception("bip segment store %s", t)
    return True


def build_parts(t: str, tabs=None) -> dict:
    """{name: doc or None} for one company: header, every view and base (only `tabs` when given)."""
    gate_sec()
    SEC_OFF[t] += 1
    SEG.quiet = True
    try:
        return parts_of(t, tabs)
    finally:
        SEG.quiet = False
        SEC_OFF[t] -= 1
        if not SEC_OFF[t]:
            del SEC_OFF[t]


def parts_of(t: str, tabs) -> dict:
    who = who_is(t)
    if who is None:
        return {}
    docs = {}
    stored = segments(t) if tabs is None or {"segment_data", "ratings"} & set(tabs) else True
    if tabs is None or "header" in tabs:
        docs["header"] = header(t, who)
    for tab in ("company_profile", *company.PERIOD_TABS, "ratings"):
        if tabs is not None and tab not in tabs:
            continue
        for period in (PERIODS if tab in company.PERIOD_TABS else ("na",)):
            try:
                view = render(t, tab, "annual" if period == "na" else period, who)
            except Exception as e:
                log.exception("bip build %s %s %s", t, tab, period)
                docs[f"{tab}.{period}"] = None
                continue
            slug = (view["period"] or "na").lower()
            if (tab in BASE_TABS or tab == "ratings") and f"{tab}.{slug}.base" not in docs:
                try:
                    docs[f"{tab}.{slug}.base"] = base_of(t, tab, view, who)
                except Exception:
                    log.exception("bip base %s %s %s", t, tab, slug)
                    docs[f"{tab}.{slug}.base"] = None
            view.pop("_excel"), view.pop("_dates")
            if tab not in ("company_profile", "ratings"):
                view["blocks"] = [b for b in view["blocks"] if b["t"] == "note"]
            if tab == "segment_data" and not stored:
                view["segments_on_visit"] = True       # the first visitor starts MIP's own segment build
            if tab == "ratings":
                view["sec"] = t not in SEC_OFF         # built with the live SEC lookups (a visitor's late run)
            docs[f"{tab}.{period}"] = view
    return docs


# ── storage: one SQLite file ────────────────────────────────────────────────────────────────────────────────────────
LIVE_DIR = Path(os.environ.get("BIP_LIVE_DIR") or (Path(tempfile.gettempdir()) / "bip-live"
                                                   if str(store.DATA_DIR).startswith("/home/") else store.DATA_DIR))
LIVE = LIVE_DIR / "company.sqlite"                    # on local disk; /home (Azure network share) keeps a snapshot
SNAPSHOT = store.DATA_DIR / "company.sqlite"
WRITE_LOCK = threading.Lock()
CONN = threading.local()


def db() -> sqlite3.Connection:
    conn = getattr(CONN, "db", None)
    if conn is None:
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        if LIVE != SNAPSHOT and not LIVE.exists() and SNAPSHOT.exists():
            tmp = LIVE.with_name(f"{LIVE.name}.{os.getpid()}.tmp")   # builder and web may both restore: atomic
            shutil.copyfile(SNAPSHOT, tmp)
            os.replace(tmp, LIVE)
        conn = CONN.db = sqlite3.connect(LIVE, timeout=30, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS part (name TEXT PRIMARY KEY, ticker TEXT, built REAL, doc BLOB)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def save(t: str, docs: dict) -> None:
    rows = [(f"v1/md/{t}/{n}", t, time.time(), zlib.compress(json.dumps(d, separators=(",", ":"), default=str).encode(), 6))
            for n, d in docs.items()]
    with WRITE_LOCK, db() as conn:
        conn.executemany("INSERT OR REPLACE INTO part VALUES (?, ?, ?, ?)", rows)
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"built:{t}", VERSION))
    for name, *_ in rows:
        CACHE.pop(name, None)


def meta(key: str, default: str = "") -> str:
    row = db().execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(key: str, value: str) -> None:
    with WRITE_LOCK, db() as conn:
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))


def snapshot() -> None:
    """Copy the live file to the persistent dir (Azure /home), so the next deploy starts with every company built."""
    if LIVE == SNAPSHOT:
        return
    tmp = SNAPSHOT.with_suffix(".tmp")
    with sqlite3.connect(tmp) as out:
        db().backup(out)
    os.replace(tmp, SNAPSHOT)


# ── reading ─────────────────────────────────────────────────────────────────────────────────────────────────────────
CACHE: OrderedDict = OrderedDict()                    # name → doc, the last 256 read
MISSING = object()
TICKER_LOCKS: dict = {}
TICKER_LOCKS_LOCK = threading.Lock()


def read(name: str):
    conn = db()
    version = conn.execute("PRAGMA data_version").fetchone()[0]   # moves when the builder process commits
    if version != getattr(CONN, "version", version):
        CACHE.clear()
    CONN.version = version
    if name in CACHE:
        CACHE.move_to_end(name)
        return CACHE[name]
    row = conn.execute("SELECT doc FROM part WHERE name = ?", (name,)).fetchone()
    doc = MISSING if row is None else json.loads(zlib.decompress(row[0]))
    if doc is not MISSING:
        CACHE[name] = doc
        while len(CACHE) > 256:
            CACHE.popitem(last=False)
    return doc


def companies() -> list[dict]:
    from data.repository import CompanyRepository
    return [{"t": c["ticker"], "n": c["name"]} for c in CompanyRepository.get_companies()]


def known(t: str) -> bool:
    return any(c["t"] == t for c in companies())


def view(name: str):
    """A Company view, base or header by name ("v1/md/TGT/key_stats.annual"), from the store only. A company not built
    yet: None now, the builder is asked to do it first, and the page reruns when it lands."""
    from bip import bulk
    m = re.match(r"v1/md/([^/]+)/(.+)$", name)
    if not m:
        return None
    t = m[1]
    doc = read(name)
    if doc is MISSING and meta(f"built:{t}") != VERSION and known(t) and not store.building():
        bulk.want(t)
        store.wait_for(name, lambda: meta(f"built:{t}") == VERSION)
    if doc is MISSING or doc is None:
        return None
    if doc.get("segments_on_visit") and not store.building():
        from data import segment_store
        segment_store.get(t)                          # queues MIP's own build (with SEC), as the old page; its store
                                                      # file changing makes the builder recompute the company
    return doc


def sec_on_open(t: str) -> None:
    """Additional Data's first open of a company (only that page): the old page's live SEC (+ sqft) lookup, run by the
    builder process; the page reruns when it is done. Company Profile and Forecasting read the ratings view as stored."""
    doc = read(f"v1/md/{t}/ratings.na")
    if doc is MISSING or not doc or doc.get("sec") or t in SEC_TRIED:
        return
    from bip import bulk
    SEC_TRIED.add(t)
    bulk.want(t, "sec")
    store.wait_for(f"v1/md/{t}/ratings.na", lambda: bool(meta(f"sec_done:{t}")))   # set by the builder, also when it failed


def excel_file(name: str):
    """A view's Excel ("v1/md/TGT/income_statement.annual.xlsx") as a function building it on click with the page's
    own builder (its tab branch is run again with the default filters for the builder it hands to its button)."""
    m = re.match(r"v1/md/([^/]+)/([a-z_]+)\.([a-z]+)\.xlsx$", name)
    if not m:
        return None

    def build() -> bytes:
        who = who_is(m[1])
        view = render(m[1], m[2], "annual" if m[3] == "na" else m[3], who) if who else {}
        return (view.get("_excel") or (None, lambda: None))[1]() or b""
    return build


# ── Additional Data: the database rows; a visitor starts the page's live SEC lookup for a company without rows ──────
SEC_TRIED: set = set()


SEC_ONE = threading.Lock()                           # one live SEC lookup at a time (its memory, SEC's rate limit)


def live_ratings(t: str) -> None:
    """Additional Data with the page's own live SEC (EDGAR) lookups, which the background build leaves out: run on a
    visitor's first open of the company, in the visitor's thread, one company at a time across the process; the
    completed ratings view and base are saved (later visits read them) and refreshed with SEC on the normal schedule."""
    SEC_TRIED.add(t)
    with SEC_ONE:
        try:
            look_up(t)
        except Exception:
            log.exception("bip live SEC lookup %s", t)


def look_up(t: str) -> None:
    from data.repository import RatingsDataRepository as R
    from utils.server_logger import log_timing
    started = time.perf_counter()
    dates = R.get_available_dates(t)
    if dates:
        for _ in range(60):
            pending = set(R.get_ratings_data(t, dates[0], dates[-1]).get("_pending_fetches") or [])
            if not pending & {"db_rows", "credit_ratings", "store_totals", "stores_by_country"}:
                break
            time.sleep(2)
    gate_sec()
    docs = parts_of(t, ("ratings",))                  # not build_parts: this one runs the live lookups
    if docs.get("ratings.na"):
        save(t, docs)
        set_meta(f"sec:{t}", "1")
    log_timing("BIP_COMPANY_SEC", (time.perf_counter() - started) * 1000, f"ticker={t}")


SEC_OFF: Counter = Counter()                         # companies being built: their live SEC lookups answer "nothing"


def gate_sec() -> None:
    """While a company is built, the page's live SEC (EDGAR) lookups for it answer "nothing" (MIP runs them in its own
    thread pools, so the company is the switch, not the thread), and ratings rows come from one bulk query."""
    from data import repository as r
    R, S = r.RatingsDataRepository, r.SegmentDataRepository
    if getattr(R, "bip_gated", False):
        return

    def gated(fn, empty):
        def call(ticker, *a, **k):
            return empty() if ticker in SEC_OFF else fn(ticker, *a, **k)
        call.clear = getattr(fn, "clear", lambda *a, **k: None)
        return call
    for name in ("_edgartools_credit_ratings", "_edgartools_store_totals", "_edgartools_stores_by_country"):
        setattr(R, name, staticmethod(gated(getattr(R, name), dict)))
    R._fetch_sqft_from_edgartools = staticmethod(gated(R._fetch_sqft_from_edgartools, list))
    edgar_segments = S._fetch_from_edgartools

    def no_sec_segments(ticker, *a, **k):              # per thread: MIP's own segment worker keeps SEC
        if getattr(SEG, "quiet", False):
            SEG.skipped = True
            return None
        return edgar_segments(ticker, *a, **k)
    S._fetch_from_edgartools = staticmethod(no_sec_segments)
    from data import segment_store
    store_get = segment_store.get

    def quiet_get(ticker, *a, **k):                    # a build reads the store; only a visitor queues MIP's build
        return segment_store.read(ticker) if getattr(SEG, "quiet", False) else store_get(ticker, *a, **k)
    segment_store.get = quiet_get
    for name in ("preload_edgartools_ratings", "preload_store_totals"):
        setattr(r, name, gated(getattr(r, name), lambda: None))
    R.bip_gated = True


def clear_caches() -> None:
    """Drop the in-memory cache entries MIP's repository and the compiled page made (no size limit, hours of TTL):
    without this a full build would keep every company's data in memory."""
    from streamlit.runtime.caching.cache_utils import CachedFunc
    from data import repository
    PERIOD_TYPES.clear()
    holders = [v for v in vars(repository).values() if isinstance(v, type)] + [vars(repository), PAGE]
    for holder in holders:
        items = holder.items() if isinstance(holder, dict) else vars(holder).items()
        for name, fn in list(items):
            fn = getattr(fn, "__func__", fn)
            if isinstance(fn, CachedFunc) and name not in SHARED_CACHES:
                fn.clear()


store.provider(r"v1/md/", view, None, excel_file)
