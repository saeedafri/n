"""BIP-next engine: publishes every Market Data view as a file, keeps the files fresh, renders variants on demand.

Started by deploy/start.sh as ONE low-priority process (`python engine.py serve`). It never serves users
directly: nginx serves the files it writes, and the API asks it (127.0.0.1:8001) only for a view that has no
file yet (a non-default unit, sort or date range).

  serve    on-demand renderer (HTTP on 127.0.0.1) + the freshness loop in a thread
  publish  build files for some or all tickers now (each batch of tickers in its own short-lived process)
  batch    child process: render the given tickers and write their files, then exit (RAM back to baseline)
  stale    list files older than their source tables (exit 1 if any)

Files (BIP_PUBLISH_DIR, default bip-next/.local/pub), paths mirror the API's URLs so nginx serves them as-is:
  v1/companies.json.gz                 ticker list for the search box
  v1/md.css                            the Market Data page's own CSS (same for every view)
  v1/md/<TICKER>/header.json.gz        the company title block
  v1/md/<TICKER>/<tab>.<period>.json.gz            default view (the page's default units, sort, date range)
  v1/var/<TICKER>/<tab>/<key>.json.gz              a variant rendered on demand
  manifest.json                        build state: tickers, deps (tab -> tables), source times, errors

Freshness: every file records the UPDATE_TIME of each table its tab reads, taken BEFORE rendering, and every
batch runs in a fresh process with BIP's disk caches off (PERSIST=0, PAGE_MATERIALIZE=0), so a file can never
hold data older than its stamp. The loop compares stamps with information_schema every BIP_WATCH_S seconds and
rebuilds only what changed (per ticker where the table is small enough to checksum, else the whole tab).
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import html as htmlmod
import json
import importlib
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zlib
from datetime import datetime, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Page processes and dataset builders run with one fixed string-hash seed: the app's People titles depend on set
# order (people_service.tidy_titles: max(set(fuller), key=fuller.count) picks among ties by hash order), so with
# Python's per-process random seed the same person's title changed from one process (or restart) to the next.
os.environ.setdefault("PYTHONHASHSEED", "0")
PUB = Path(os.environ.get("BIP_PUBLISH_DIR") or HERE.parent / ".local" / "pub")
APP_DIR = Path(os.environ.get("BIP_APP_DIR") or HERE.parents[1] / "app")
BATCH = int(os.environ.get("BIP_BATCH", "1"))                  # tickers per child process: 1, a 3rd ticker in one process peaked at 1,023 MB (2026-11-20)
RSS_CAP_MB = int(os.environ.get("BIP_RSS_CAP_MB", "700"))       # child exits early above this; next batch continues
KEEP_FREE_MB = int(os.environ.get("BIP_KEEP_FREE_MB", "500"))   # always left free for Streamlit + OS, even at our ceiling
EMERGENCY_MB = int(os.environ.get("BIP_EMERGENCY_FREE_MB", "300"))  # box below this: our page process is killed at once
WATCH_S = int(os.environ.get("BIP_WATCH_S", "30"))
SMALL_TABLE_ROWS = 500_000                                       # per-ticker checksum below this, whole tab above
# the checksum's time cap, enforced by MySQL itself (no query left running). STG 2026-11-20: 34-161 s per YF table,
# past the 120 s read timeout, so every freshness pass failed and no stale file was removed. Over the cap: whole tab
CHECKSUM_MS = int(os.environ.get("BIP_CHECKSUM_MS", "5000"))
# A whole-table change (no per-company signal: filings, prices) is rebuilt once the table has been quiet this long.
# STG 2026-11-20: filing_metrics_v5 moved 435 times in 6 h during one load; rebuilding all companies on every move
# never caught up, so those tabs were rendered while users waited all morning. Meanwhile the last version is served,
# marked "updating" (freshness.json "updating"), and replaced in place when the rebuild lands.
QUIET_S = int(os.environ.get("BIP_QUIET_S", "300"))
PRIORITY = ("M,WMT,TGT,COST,AMZN,HD,LOW,BBY,KSS,JWN,GAP,TJX,ROST,BURL,DG,DLTR,KR,ULTA,LULU,NKE,DKS,BJ,ANF,AEO,"
            "URBN,WSM,RH,BBWI,VSCO,FL,SFM,ACI,CVS,WBA,EBAY,ETSY,W,CHWY,ORLY,AZO")   # override: BIP_PRIORITY_TICKERS

TABS = ["company_profile", "key_stats", "income_statement", "balance_sheet", "cash_flow", "ratios",
        "estimates", "forecasting", "segment_data", "ratings"]
# Tables each tab reads (recorded from the page's own SQL with every cache off, 2026-11-20). YF tables are the
# same data for non-SEC companies. Batches also record what they actually read and add it to the manifest.
DEPS = {
    "company_profile": ["coreiq_companies", "coreiq_av_company_overview", "coreiq_yf_company_overview", "coreiq_executives_compensation",
                        "coreiq_av_time_series_daily", "coreiq_yf_time_series_daily", "coreiq_av_shares_outstanding", "coreiq_av_forex_daily"],
    "key_stats": ["coreiq_companies", "coreiq_av_company_overview", "coreiq_yf_company_overview", "coreiq_av_financials_income_statement",
                  "coreiq_av_financials_balance_sheet", "coreiq_av_time_series_daily", "coreiq_yf_time_series_daily",
                  "coreiq_av_shares_outstanding", "coreiq_av_forex_daily", "coreiq_av_financials_earnings_estimates", "coreiq_model_forecasts",
                  "coreiq_yf_financials_income_statement", "coreiq_yf_financials_balance_sheet", "coreiq_yf_shares_outstanding",
                  "coreiq_yf_financials_earnings_estimates", "coreiq_model_forecasts_quarterly"],
    "income_statement": ["coreiq_av_financials_income_statement", "coreiq_yf_financials_income_statement", "coreiq_av_forex_daily"],
    "balance_sheet": ["coreiq_av_financials_balance_sheet", "coreiq_yf_financials_balance_sheet", "coreiq_av_forex_daily"],
    "cash_flow": ["coreiq_av_financials_cash_flow", "coreiq_yf_financials_cash_flow", "coreiq_av_forex_daily"],
    "ratios": ["coreiq_av_financials_income_statement", "coreiq_av_financials_balance_sheet", "coreiq_av_financials_cash_flow",
               "coreiq_av_time_series_daily", "coreiq_av_shares_outstanding", "coreiq_av_company_overview"],
    "estimates": ["coreiq_av_financials_earnings_estimates", "coreiq_yf_financials_earnings_estimates"],
    "forecasting": ["coreiq_model_forecasts", "coreiq_model_forecasts_quarterly", "coreiq_av_financials_income_statement"],
    "segment_data": ["coreiq_filing_metrics_v5", "coreiq_companies"],
    "ratings": ["coreiq_filing_metrics_v5"],
}
sys.path.insert(0, str(HERE / "pages"))
from calendar_data import TABLES as CAL_TABLES   # noqa: E402  (publisher/pages: the Calendar page's tables)
# pages run per choice whose opening view is prebuilt (v1/pages/<page>/<TICKER>.json.gz, or _default for a page with
# no company); the tables each reads (recorded from its own SQL, 2026-11-21). Their opening view is the same for every
# user. Earnings Calls, Company Filings and Home have native pages (2026-12-08: their prebuilt views were built for
# every company and never read).
PAGE_DEPS = {
    "forecasting": ["coreiq_av_financials_income_statement", "coreiq_companies", "coreiq_model_forecasts",
                    "coreiq_yf_financials_income_statement"],
    "market_size_forecasting": [],
    "live_earnings_transcript": [],
}
NO_COMPANY = {"market_size_forecasting", "live_earnings_transcript"}   # one opening view, no company picker
ALL_TABLES = sorted({t for v in DEPS.values() for t in v} | set(CAL_TABLES) | {t for v in PAGE_DEPS.values() for t in v})
CAL_MIN_S = int(os.environ.get("BIP_CAL_MIN_S", "600"))   # a busy events table rebuilds the calendar at most this often
HEADER_DEPS = ["coreiq_companies", "coreiq_av_company_overview", "coreiq_yf_company_overview"]   # name, exchange
SWEEP_S = int(os.environ.get("BIP_SWEEP_S", str(6 * 3600)))       # completeness sweep: anything missing or stale


DOC_FORMAT = "2026-11-20.1"   # bump when view_doc()/tables_of() change what a file holds (engine.py is not hashed)


def code_version() -> str:
    """Hash of what decides a file's content: the page's code (app/**/*.py, app/data/*.json), the renderer
    (render.py) and DOC_FORMAT. A file rendered by other code is re-rendered. The engine's scheduling code is left
    out on purpose: changing when things are rebuilt must not rebuild 779 companies."""
    h = hashlib.sha1(DOC_FORMAT.encode())
    for f in sorted([*APP_DIR.rglob("*.py"), *(APP_DIR / "data").glob("*.json"), HERE / "render.py"]):
        if " 2/" in str(f) or "/tests/" in str(f) or "__pycache__" in str(f):
            continue
        rel = f.relative_to(APP_DIR) if APP_DIR in f.parents else Path("publisher") / f.name
        h.update(str(rel).encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:12]


CODE = code_version()
VAR = PUB / "v1" / "var" / CODE          # variants of this code version; older versions' folders go at start
STATE = {"busy": "", "last_cycle": None, "last_error": None, "queue": 0, "checked_at": None}
LOCK = threading.Lock()
MANIFEST_LOCK = threading.Lock()          # the freshness thread and the builder thread both update the manifest
# One publish process at a time. The on-demand worker (a user is waiting) runs beside it only while the box could
# hold both at their ceilings and still keep KEEP_FREE_MB; otherwise the two take turns, idle workers stopped first.
# Page processes at once. STG: 1 (its RAM). A laptop preparing every company: BIP_PARALLEL=4 (each ~300 MB, and a
# page run mostly waits on the database over the VPN, so 4 at once finish ~4x sooner).
PARALLEL = max(1, int(os.environ.get("BIP_PARALLEL", "1")))
PAGE_SLOT = threading.BoundedSemaphore(PARALLEL)
SEC_SLOT = threading.BoundedSemaphore(max(1, PARALLEL // 2))    # Additional Data peaks 700-1270 MB: fewer at once (and the RAM guard)
SEC_LOCK = threading.Lock()               # one on-demand Additional Data process at a time (each may reach 1.3 GB)


HOST = socket.gethostname()


def temp_for(path: Path) -> Path:
    """The temporary name a file is written under before its atomic rename. During a deploy the old and the new
    container both run for a few minutes on the same /home: their process ids repeat (the same start order), so a
    name made of the pid alone was taken by both and one rename found its file gone (2026-12-08)."""
    return path.with_name(f"{path.name}.tmp-{HOST}-{os.getpid()}-{threading.get_ident()}")


REPLY_LIMIT_S = int(os.environ.get("BIP_REPLY_LIMIT_S", "170"))   # a page process silent this long is stuck: killed


def kill_stuck(proc, what: str) -> None:
    """A page process that has not answered within REPLY_LIMIT_S: killed, so the request fails and the next one
    gets a new process. Before this, one render that never answered held the worker for every user (2026-12-08)."""
    if proc.poll() is None:
        log(f"reply limit: {what} gave no answer in {REPLY_LIMIT_S} s; process killed")
        proc.kill()


class RamBusy(Exception):
    """The box has not had enough free RAM for a page process within the wait allowed: nothing was started."""


def ram_short() -> bool:
    """The box could not start one more data job now (its measured peak + KEEP_FREE_MB)."""
    f = free_mb()
    return f is not None and f < JOB_PEAK_MB + KEEP_FREE_MB


def wait_for_ram(reserve: int, label: str, wait_s: int, background: bool) -> None:
    """Return once the box has `reserve + KEEP_FREE_MB` free (and, for background work, load <= MAX_LOAD);
    raise RamBusy after wait_s. Never waits forever: a background pass pauses and retries, a user gets an answer.
    `reserve` is the process's measured peak, not its kill ceiling: reserving the ceiling (800-1500 MB + 500) kept
    every data job waiting on the 4.8 GB server CIP shares (1.0-1.6 GB free, 2026-12-08). The RAM guard still kills a
    process above its ceiling, and the emergency guard kills ours first when the box runs short."""
    need, end, said = reserve + KEEP_FREE_MB, time.time() + wait_s, False
    while True:
        f = free_mb()
        load = os.getloadavg()[0] if hasattr(os, "getloadavg") else 0.0
        if (f is None or f >= need) and not (background and load > MAX_LOAD):
            return
        if time.time() >= end:
            raise RamBusy(f"{label}: box has {f} MB free (needs {need}), load {load:.1f}")
        if not said:
            log(f"waiting: {f} MB free (need {need}), load {load:.1f} (max {MAX_LOAD:.0f}) for {label}")
            said = True
        time.sleep(5)


def say(line: str) -> None:
    """One whole line per write: print() writes the text and the newline separately, so lines from several threads
    (the page processes' logs relayed here) ran together in engine.log."""
    with SAY_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


SAY_LOCK = threading.Lock()


def log(msg: str) -> None:
    say(f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} engine {msg}")


# ── files ─────────────────────────────────────────────────────────────────────
def xlsx_of(path: Path) -> Path:
    """<view>.json.gz -> <view>.xlsx: the page's own Excel file for that view, next to it."""
    return path.with_name(path.name[:-len(".json.gz")] + ".xlsx")


def write_view(path: Path, doc: dict, excel: dict | None = None) -> bool:
    """A view goes to disk only if it has content: a render that came back empty (the page failed quietly) never
    replaces a good file. Returns False when refused (logged; the freshness loop retries next cycle).
    excel: the page's Excel button for this view ({name, data} from render.capture_excel), or None when the page
    has no Excel button here. The .xlsx is written first, so a view on disk always has its matching file."""
    if not doc.get("blocks"):
        log(f"refused empty view {path.relative_to(PUB) if PUB in path.parents else path}; previous file kept")
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path = path.parent.resolve() / path.name     # one folder for the .xlsx and the view, even if the link swaps
    xf = xlsx_of(path)
    if excel:
        data = excel.get("data")
        data = data.getvalue() if hasattr(data, "getvalue") else data
        doc["excel"] = {"name": excel["name"]}
        if data:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = temp_for(xf)
            tmp.write_bytes(data)
            os.replace(tmp, xf)
        else:                                   # the page says "No data available…" / "Could not build this file"
            doc["excel"]["empty" if "error" not in excel else "error"] = excel.get("empty") or excel.get("error")
            xf.unlink(missing_ok=True)
    else:
        xf.unlink(missing_ok=True)
    write_gz(path, doc)
    return True


def remove_view(path: Path) -> int:
    """View first, then its Excel file: nginx never serves an .xlsx whose view is gone."""
    n = 0
    for f in (path, xlsx_of(path)):
        if f.exists():
            f.unlink(missing_ok=True)
            n += 1
    return n


def write_gz(path: Path, obj) -> None:
    """Atomic: readers see the old file or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path = path.parent.resolve() / path.name     # v1/md/<TK> is a link a rebuild swaps: temp and rename in one folder
    tmp = temp_for(path)
    tmp.write_bytes(gzip.compress(json.dumps(obj, separators=(",", ":"), default=str).encode(), 6))
    os.replace(tmp, path)


# ── Atomic versions: a company's files (and the Calendar's) change together, in one rename ──
# v1/md/<TK> is a link to v1/.mdv/<TK>/<version>. A rebuild hard-links the served files into a new version (instant),
# writes the changed ones there, then swaps the link with one rename: a reader sees the old set or the new set, never a
# mix. The previous version stays KEEP_OLD_S for requests already reading it.
MDV = PUB / "v1" / ".mdv"
STAGE: dict[str, Path] = {}
KEEP_OLD_S = int(os.environ.get("BIP_KEEP_OLD_S", "120"))


def md(tk: str) -> Path:
    """Where a company's files are written: its new version while a batch rebuilds it, else the served one."""
    return STAGE.get(tk) or PUB / "v1" / "md" / tk


def company_files(pattern: str) -> list[Path]:
    """Files matching pattern in every company's folder. Each v1/md/<TK> is a link, and on the /home share (SMB) a
    directory listing reports a link as a plain file, so a "*/<pattern>" glob skipped every company (live 2026-12-08:
    the rates pass found no base files)."""
    root = PUB / "v1" / "md"
    return [f for d in (root.iterdir() if root.exists() else []) if d.is_dir() for f in d.glob(pattern)]


def adopt(live: Path, versions: Path) -> None:
    """A plain directory from before versions: becomes the first version, behind a link (once)."""
    if live.is_dir() and not live.is_symlink():
        ver = versions / str(time.time_ns())
        ver.parent.mkdir(parents=True, exist_ok=True)
        os.rename(live, ver)
        os.symlink(os.path.relpath(ver, live.parent), live)


def begin_version(live: Path, versions: Path) -> Path:
    adopt(live, versions)
    ver = versions / str(time.time_ns())
    ver.mkdir(parents=True)
    if live.exists():
        for f in live.iterdir():
            if f.is_file() and ".tmp" not in f.name:
                try:
                    os.link(f, ver / f.name)
                except FileNotFoundError:            # listed but gone: on the /home share (SMB) a file replaced while
                    log(f"version: {f.relative_to(PUB)} listed but unreadable (delete pending); left out, rebuilt when due")
    return ver


def commit_version(live: Path, ver: Path) -> float:
    """Swap the link to ver (atomic); returns the swap's duration in ms. Old versions past KEEP_OLD_S are removed."""
    import shutil
    previous = live.resolve() if live.is_symlink() else None
    if previous is not None and previous.exists():
        os.utime(previous)                           # kept KEEP_OLD_S from now: readers already in it finish
    live.parent.mkdir(parents=True, exist_ok=True)
    tmp = live.with_name(f".{live.name}.link{os.getpid()}")
    tmp.unlink(missing_ok=True)
    os.symlink(os.path.relpath(ver, live.parent), tmp)
    t0 = time.perf_counter()
    os.replace(tmp, live)
    ms = (time.perf_counter() - t0) * 1000
    for old in ver.parent.iterdir():
        if old.is_dir() and old != ver and old.stat().st_mtime < time.time() - KEEP_OLD_S:
            shutil.rmtree(old, ignore_errors=True)
    return ms


@contextlib.contextmanager
def company_version(tk: str):
    """Everything written for tk inside goes to a new version, swapped in at the end (or dropped on an error)."""
    import fcntl
    import shutil
    (MDV / tk).mkdir(parents=True, exist_ok=True)
    with open(MDV / tk / ".lock", "w") as lock:       # one rebuild of a company at a time (no lost writes)
        fcntl.flock(lock, fcntl.LOCK_EX)
        ver = STAGE[tk] = begin_version(PUB / "v1" / "md" / tk, MDV / tk)
        try:
            yield ver
            ms = commit_version(PUB / "v1" / "md" / tk, ver)
            log(f"swap: {tk} new version {ver.name} live in {ms:.3f} ms")
        except BaseException:
            shutil.rmtree(ver, ignore_errors=True)
            raise
        finally:
            STAGE.pop(tk, None)


def read_gz(path: Path):
    try:
        return json.loads(gzip.decompress(path.read_bytes()))
    except Exception:
        return None


def manifest() -> dict:
    try:
        return json.loads((PUB / "manifest.json").read_text())
    except Exception:
        return {"v": 1, "tickers": [], "deps": DEPS, "errors": {}}


def save_manifest(m: dict) -> None:
    PUB.mkdir(parents=True, exist_ok=True)
    tmp = temp_for(PUB / "manifest.json")
    tmp.write_text(json.dumps(m, indent=1, default=str))
    os.replace(tmp, PUB / "manifest.json")


def update_manifest(change) -> dict:
    """Read, change, write under one lock: the two engine threads never overwrite each other's fields."""
    with MANIFEST_LOCK:
        m = manifest()
        change(m)
        save_manifest(m)
        return m


def header_missing(out: Path) -> bool:
    """A company's default Company Profile view whose title block is gone (a write lost to a link swap): the Company
    Profile render writes the header too, so it renders again."""
    return out.name.startswith("company_profile.") and out.parent.parent.name == "md" \
        and not (out.parent / "header.json.gz").exists()


def period_slug(p: str | None) -> str:
    return (p or "na").lower()


# ── tables as JSON (for the API and MCP; the page shows the HTML) ─────────────
class TableText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self.row, self.cell, self.in_cell, self.depth, self.skip = [], None, [], False, 0, 0

    def handle_starttag(self, tag, attrs):
        if tag == "style":
            self.skip += 1
        elif tag == "table":
            self.tables.append({"rows": []})
        elif tag == "tr" and self.tables:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.in_cell, self.cell = True, []
        elif tag in ("span", "br", "div", "p", "sup") and self.in_cell:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "style":
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th") and self.in_cell and self.row is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.in_cell = False
        elif tag == "tr" and self.row is not None and self.tables:
            if any(self.row):
                self.tables[-1]["rows"].append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.in_cell and not self.skip:
            self.cell.append(data)


def tables_of(blocks: list) -> list:
    out = []

    def walk(bs):
        for b in bs:
            if b["t"] == "html" and "<table" in b["h"]:
                p = TableText()
                p.feed(b["h"])
                out.extend(t for t in p.tables if t["rows"])
            elif b["t"] == "row":
                for c in b["cols"]:
                    walk(c)
            elif b["t"] == "expander":
                walk(b["blocks"])
    walk(blocks)
    return out


# ── database: source times and per-ticker checksums (read-only) ───────────────
def db_conn():
    import pymysql
    ca = Path(os.environ.get("SSL_CA") or APP_DIR / "DigiCertGlobalRootG2.crt.pem")
    return pymysql.connect(host=os.environ["DB_HOST"], port=int(os.environ.get("DB_PORT", 3306)), user=os.environ["DB_USER"],
                           password=os.environ["DB_PASSWORD"], database=os.environ["DB_NAME"], connect_timeout=20,
                           read_timeout=120, ssl={"ca": str(ca)} if ca.exists() and os.environ.get("ENABLE_SSL", "true") != "false" else None,
                           autocommit=True)


TIMES_CONN: dict = {"c": None}
TIMES_LOCK = threading.Lock()


def source_times(tables=ALL_TABLES) -> dict:
    """{table: {t: UPDATE_TIME iso or None, rows}}. MySQL 8 caches these statistics for
    information_schema_stats_expiry seconds (86400 on STG, checked 2026-11-20): 0 for this session = read live.
    One connection kept per process: every on-demand render reads these before and after, and a new TLS connection
    cost ~2 s each over the VPN (a variant's Excel took 4.4 s for a 0.2 s render, measured 2026-11-21)."""
    sql = ("SELECT table_name, update_time, table_rows FROM information_schema.tables WHERE table_schema=%s AND table_name IN ("
           + ",".join(["%s"] * len(tables)) + ")")
    with TIMES_LOCK:
        for attempt in (0, 1):
            c = TIMES_CONN["c"]
            try:
                if c is None:
                    c = TIMES_CONN["c"] = db_conn()
                    with c.cursor() as cur:
                        cur.execute("SET SESSION information_schema_stats_expiry = 0")
                with c.cursor() as cur:
                    cur.execute(sql, [os.environ["DB_NAME"], *tables])
                    return {r[0]: {"t": r[1].isoformat() if r[1] else None, "rows": int(r[2] or 0)} for r in cur.fetchall()}
            except Exception:
                TIMES_CONN["c"] = None
                try:
                    c and c.close()
                except Exception:
                    pass
                if attempt:
                    raise


def ticker_checksums(table: str) -> dict | None:
    """{ticker: checksum of its rows} for a small table with a `ticker` column, else None (whole-tab rebuild).
    None too when the query errors or runs past CHECKSUM_MS: a slow database costs a wider rebuild, never a stale file."""
    try:
        with db_conn() as c, c.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                        [os.environ["DB_NAME"], table])
            cols = [r[0] for r in cur.fetchall()]
            if "ticker" not in cols:
                return None
            expr = ",".join(f"COALESCE(`{c}`,'')" for c in cols)
            cur.execute(f"SELECT /*+ MAX_EXECUTION_TIME({CHECKSUM_MS}) */ ticker, SUM(CRC32(CONCAT_WS('|',{expr}))), COUNT(*) "
                        f"FROM `{table}` GROUP BY ticker")
            return {r[0]: f"{r[1]}:{r[2]}" for r in cur.fetchall() if r[0]}
    except Exception as e:
        log(f"freshness: {table} checksum skipped ({type(e).__name__}: {e}); whole tab rebuilt")
        return None


# ── rendering (child process) ─────────────────────────────────────────────────
SEC_TABS = {"ratings"}     # Additional Data: database rows plus live SEC (EDGAR) data, polled by the page until settled


COMPILED: dict = {}
COMPILED_LOCK = threading.Lock()


def share_script_cache() -> None:
    """AppTest gives every run a new ScriptCache, so each page run compiled the page again, Streamlit's "magic" AST
    pass included: ~0.56 s of a 0.7 s Screening step (screening.py, profiled 2026-11-21). Streamlit itself compiles a
    page once and reuses the bytecode for every session. Here too: one cache per process, compiled again only when the
    page file changes (size or modification time)."""
    import streamlit.testing.v1.app_test as app_test
    import streamlit.testing.v1.local_script_runner as local_runner
    from streamlit.runtime.scriptrunner.script_cache import ScriptCache
    if getattr(local_runner.ScriptCache, "_bip", False):
        return

    class SharedScriptCache(ScriptCache):
        _bip = True

        def get_bytecode(self, script_path):
            path = os.path.abspath(script_path)
            st = os.stat(path)
            stamp = (st.st_mtime_ns, st.st_size)
            with COMPILED_LOCK:
                hit = COMPILED.get(path)
            if hit and hit[0] == stamp:
                return hit[1]
            code = ScriptCache.get_bytecode(self, path)
            with COMPILED_LOCK:
                COMPILED[path] = (stamp, code)
            return code
    local_runner.ScriptCache = app_test.ScriptCache = SharedScriptCache
    shutdown = local_runner.ScriptRunnerEvent.SHUTDOWN

    def script_stopped(self) -> bool:
        """AppTest polls this every millisecond while the page runs; the original scans every event of the run each
        time (hundreds per run), competing with the page's own thread for the interpreter. Same answer, new events only."""
        seen = getattr(self, "_bip_seen", 0)
        if not getattr(self, "_bip_stopped", False) and any(e == shutdown for e in self.events[seen:]):
            self._bip_stopped = True
        self._bip_seen = len(self.events)
        return getattr(self, "_bip_stopped", False)
    local_runner.LocalScriptRunner.script_stopped = script_stopped
    from streamlit.testing.v1 import element_tree
    shown_index = element_tree.Selectbox.index.fget

    def index(self):
        """A select box whose page shows labels through a format function (Screening's People category): the runner
        sets the label the user picked, which is what a browser sends; AppTest looked up format_func(label) and
        failed ("list.index(x): x not in list", the whole page run lost)."""
        try:
            return shown_index(self)
        except ValueError:
            v = self.value
            if isinstance(v, str) and v in self.options:
                return self.options.index(v)
            raise
    element_tree.Selectbox.index = property(index)


def boot_page_env(sec: bool = False, allow_writes: bool = False):
    """Prepare this process to run the page headless, with no disk caches. sec=False also stubs the page's
    background SEC preloads: for the 9 database-only tabs they draw nothing (same content measured on every tab)
    and cost ~400 MB. The Additional Data tab needs them (its content waits on SEC data), so it runs with sec=True
    in its own process (measured 2026-11-20)."""
    os.environ["PERSIST"] = "0"
    os.environ["PAGE_MATERIALIZE"] = "0"
    os.environ.setdefault("FORECAST_STORE_READONLY", "1")
    os.chdir(APP_DIR)
    sys.path.insert(0, str(APP_DIR))
    sys.path.insert(0, str(HERE))
    import streamlit.logger
    streamlit.logger.set_log_level("error")       # headless runs warn "no runtime" / "missing ScriptRunContext" per call
    read_only_database(allow_writes)              # read-only (the Data Team's DB) unless BIP_WRITES=1 for users' pages
    share_script_cache()
    if not sec:
        import data.repository as repo
        repo.preload_edgartools_ratings = lambda *a, **k: None
        repo.preload_store_totals = lambda *a, **k: None


def settled_view(pr, tab: str, **controls) -> dict:
    """The page's view once its SEC data has arrived: re-run like the page's own 1.5 s poll until the content is
    the same twice in a row (at most BIP_SEC_SETTLE_S seconds). Segments: the page shows "Preparing segment data…"
    until its store holds the company, so the store is built here first (raises on a database error)."""
    if tab == "segment_data":
        from data import segment_store
        segment_store.current(pr.ticker)
    v = pr.view(tab, **controls)
    if tab not in SEC_TABS:
        return v
    deadline, same = time.time() + int(os.environ.get("BIP_SEC_SETTLE_S", "40")), 0
    while time.time() < deadline and same < 2:
        time.sleep(2)
        nxt = pr.view(tab, **controls)            # a new run, as the page's own poll does
        same = same + 1 if nxt["blocks"] == v["blocks"] else 0
        v = nxt
    return v


def rss_mb() -> int:
    try:
        for line in open(f"/proc/{os.getpid()}/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    import resource
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024))


def cpu_now() -> float:
    """CPU seconds this process has used (all its threads)."""
    import resource
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime + r.ru_stime


def usage() -> str:
    """This process's peak RAM and CPU seconds so far, for the log (what STG really spends, not an estimate)."""
    import resource
    r = resource.getrusage(resource.RUSAGE_SELF)
    peak = r.ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
    return f"peak={peak:.0f}MB cpu={r.ru_utime + r.ru_stime:.1f}s"


ROLES = (("nginx:", "nginx"), ("api.main:app", "api"), ("engine.py serve", "scheduler"),
         ("engine.py newsworker", "app worker"), ("engine.py mirror", "search copy"), ("engine.py worker", "SEC render"),
         *((f"engine.py {job}", "data jobs") for job in
           ("batch", "pagebatch", "filingsprefetch", "fx", "calendar", "companies", "store", "values", "publish", "stale",
            "ecexport")))


def census() -> dict:
    """RAM (RSS) and CPU seconds of every BIP-next process right now, by role: measured on the box it runs on
    (STG: /proc of this container; a laptop: ps), so the numbers in /status and the Logs page are real ones."""
    out: dict = {}

    def add(cmd: str, rss_mb: float, cpu_s: float):
        role = next((r for key, r in ROLES if key in cmd), None)
        if role:
            o = out.setdefault(role, {"processes": 0, "rss_mb": 0, "cpu_s": 0.0})
            o["processes"] += 1
            o["rss_mb"] += round(rss_mb)
            o["cpu_s"] = round(o["cpu_s"] + cpu_s, 1)
    if os.path.isdir("/proc/self"):
        tick = os.sysconf("SC_CLK_TCK")
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
                rss = next(int(x.split()[1]) for x in open(f"/proc/{pid}/status") if x.startswith("VmRSS:")) / 1024
                stat = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
                add(cmd, rss, (int(stat[11]) + int(stat[12])) / tick)
            except Exception:
                continue
    else:
        for line in subprocess.run(["ps", "-axo", "rss=,time=,command="], capture_output=True, text=True).stdout.splitlines():
            rss, t, cmd = line.split(None, 2)
            mins, secs = t.split(":")
            add(cmd, int(rss) / 1024, int(mins) * 60 + float(secs))
    out["total_rss_mb"] = sum(v["rss_mb"] for v in out.values() if isinstance(v, dict))
    out["box_free_mb"] = free_mb()
    out["load_1m"] = round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None
    return out


def niceness(target: int):
    """preexec_fn: run the child at this absolute niceness (os.nice adds to the parent's; the cap is 19)."""
    return lambda: os.nice(max(0, target - os.nice(0))) if hasattr(os, "nice") else None


# Background work pauses above this load. Its processes run at nice 19, so they already take only CPU nobody else
# wants; the pause is for real overload. CPUs + 1 (3 on the 2-CPU CIP server, where CIP + BIP + waits on the /home
# network share keep the load at 4-7) held the Calendar and exchange rates back for hours (2026-12-08).
MAX_LOAD = float(os.environ.get("BIP_MAX_LOAD", str(4 * (os.cpu_count() or 1))))


RSS_KILL_MB = int(os.environ.get("BIP_CHILD_RSS_KILL_MB", "800"))   # SYF Segment peaked 649-665 MB (2026-11-20)
# Additional Data parses the company's SEC filings (edgartools, the page's own preloads): peaks measured 2026-11-20
# for M/WMT/TGT ranged 284-1,002 MB from run to run (macOS). It gets its own ceiling (+30 %), runs one at a time, and
# only starts when the box has ceiling + KEEP_FREE_MB free (1,800 MB with the defaults).
SEC_RSS_KILL_MB = int(os.environ.get("BIP_SEC_RSS_KILL_MB", "1300"))
# Measured peaks (VmHWM, 1 CPU / 4 GB container, 2026-12-08): what a process is given room for before it starts
JOB_PEAK_MB = int(os.environ.get("BIP_JOB_PEAK_MB", "400"))        # publish batch 275-280 MB; company list, fx, calendar
WORKER_PEAK_MB = int(os.environ.get("BIP_WORKER_PEAK_MB", "750"))  # the app worker: 430-708 MB
WORKER_RSS_KILL_MB = int(os.environ.get("BIP_PAGE_RSS_MB", "1300"))  # its ceiling: kept sessions + read cache (peaked 1,066 MB)
SEC_PEAK_MB = int(os.environ.get("BIP_SEC_PEAK_MB", "1000"))       # Additional Data renders: 700-1270 MB (killed at 1300)
STORE_PEAK_MB = {"people": 700, "companies": 450, "keydevs": 500}   # measured 641 / 379 / 411 MB


def proc_rss_mb(pid: int) -> int:
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    try:
        return int(subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout or 0) // 1024
    except Exception:
        return 0


def guard_rss(proc: subprocess.Popen, label: str, ceiling: int = RSS_KILL_MB) -> threading.Thread:
    """Watch a page process every 0.5 s; kill it the moment it passes its ceiling, or the moment the whole box
    falls below EMERGENCY_MB free (the Streamlit app on the same plan comes first)."""
    def watch():
        while proc.poll() is None:
            mb, free = proc_rss_mb(proc.pid), free_mb()
            if mb > ceiling or (free is not None and free < EMERGENCY_MB):
                log(f"RAM guard: {label} at {mb} MB (ceiling {ceiling}), box free {free} MB; killed")
                proc.kill()
                return
            time.sleep(0.5)
    t = threading.Thread(target=watch, name=f"rss-guard-{label}", daemon=True)
    t.start()
    return t


def cgroup_free_mb() -> int | None:
    """MB left under the container's own memory limit (cgroup v2), None without one: inside a limited container
    /proc/meminfo shows the whole host, which once made a 4 GB test container look like it had 5.9 GB free."""
    try:
        limit = open("/sys/fs/cgroup/memory.max").read().strip()
        if limit == "max":
            return None
        stat = dict(line.split() for line in open("/sys/fs/cgroup/memory.stat"))
        used = int(open("/sys/fs/cgroup/memory.current").read()) - int(stat.get("inactive_file", 0))
        return max(0, int(limit) - used) // 2**20
    except (OSError, ValueError):
        return None


def free_mb() -> int | None:
    """MB the box can still give: Linux MemAvailable, capped by the container's limit; a Mac:
    kern.memorystatus_level % of hw.memsize."""
    try:
        for line in open("/proc/meminfo"):
            if line.startswith("MemAvailable:"):
                box, limited = int(line.split()[1]) // 1024, cgroup_free_mb()
                return box if limited is None else min(box, limited)
    except Exception:
        pass
    try:                                   # macOS: the share of RAM the system itself counts as available
        level, total = (int(subprocess.run(["sysctl", "-n", k], capture_output=True, text=True, timeout=5).stdout)
                        for k in ("kern.memorystatus_level", "hw.memsize"))
        return total * level // 100 // (1024 * 1024)
    except Exception:
        return None


def view_doc(v: dict, period: str | None, stamp: dict) -> dict:
    return {"v": 1, "ticker": v["ticker"], "tab": v["tab"], "period": period, "code": CODE,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "src": {t: stamp.get(t, {}).get("t") for t in DEPS[v["tab"]]},
            "controls": v["controls"], "blocks": v["blocks"], "tables": tables_of(v["blocks"])}


def run_batch(tickers: list[str], tabs: list[str], stamp: dict, sec: bool = False) -> dict:
    """Render tickers x tabs (default view + the other period) and write files. Returns {ok, errors, css}."""
    boot_page_env(sec)
    from render import PageRunner
    css_seen, errors, done = {}, {}, []
    for tk in tickers:
        if rss_mb() > RSS_CAP_MB:
            log(f"batch: RSS {rss_mb()} MB above cap {RSS_CAP_MB}; stopping early before {tk}")
            break
        t0 = time.time()
        try:
          with company_version(tk):                  # all of tk's new files appear at once, at the end
            pr = PageRunner(tk)
            header, badges, footer = None, {}, ""
            for tab in tabs:
                v = settled_view(pr, tab)
                for c in v["css"]:
                    css_seen.setdefault(hashlib.sha1(c.encode()).hexdigest(), c)
                header = header or v["header"]
                badges = v.get("badges") or badges
                footer = footer or v.get("footer", "")
                per = v["controls"].get("period_type_select_shared", {})
                default_p = per.get("value")
                write_view(md(tk) / f"{tab}.{period_slug(default_p)}.json.gz", view_doc(v, default_p, stamp), v.get("excel"))
                write_base(pr, tk, tab, default_p, v, stamp)
                for other in [o for o in per.get("options", []) if o != default_p]:
                    vo = settled_view(pr, tab, period=other)
                    write_view(md(tk) / f"{tab}.{period_slug(other)}.json.gz", view_doc(vo, other, stamp), vo.get("excel"))
                    write_base(pr, tk, tab, other, vo, stamp)
            if header:
                write_gz(md(tk) / "header.json.gz", {"ticker": tk, "h": header, "badges": badges})
            if footer and read_gz(PUB / "v1" / "footer.json.gz") != {"h": footer}:
                write_gz(PUB / "v1" / "footer.json.gz", {"h": footer})
            done.append(tk)
            log(f"batch: {tk} {len(tabs)} tabs in {time.time() - t0:.1f}s rss={rss_mb()}MB {usage()}")
        except Exception as e:
            errors[tk] = f"{type(e).__name__}: {str(e)[:300]}"
            log(f"batch: {tk} FAILED {errors[tk]}")
    return {"done": done, "errors": errors, "css": css_seen}


def write_base(pr, tk: str, tab: str, period: str | None, view: dict, stamp: dict) -> None:
    """The base file of a statement tab (publisher/base.py): every filter choice is drawn from it in the browser."""
    import base
    money = tab in base.REPOS or tab in ("estimates", "forecasting", "segment_data", "key_stats")   # Units, currencies
    if not money and tab not in base.COLUMN_TABS:
        return
    path = md(tk) / f"{tab}.{period_slug(period)}.base.json.gz"
    c = view.get("controls", {})
    opts = (c.get("start_dt_shared") or {}).get("options") or []
    frm, to = (c.get("currency_from_unified") or {}).get("value"), (c.get("currency_to_unified") or {}).get("value")
    if not opts or (money and (not frm or not to or not period)):
        path.unlink(missing_ok=True)
        if opts:                                     # dates but no currency controls: remembered, or every pass
            path.with_name(path.name.replace(".base.json.gz", ".nobase")).write_text(  # re-renders it (8267.T)
                "the view has no currency controls")
        return
    try:
        full = view if tab in ("forecasting", "key_stats", "ratings") else \
            settled_view(pr, tab, **({"period": period} if period else {}), start=opts[0], end=opts[-1], excel=False)
        if tab == "ratings":                         # the page's own renderer for every range (base.ratings_base)
            doc, why = base.ratings_base(tk, view, lambda blocks: [r for t in tables_of(blocks) for r in t["rows"]])
        elif tab in base.COLUMN_TABS:
            doc, why = base.column_base(tab, full, view, lambda blocks: max(tables_of(blocks) or [{"rows": []}],
                                                                            key=lambda t: len(t["rows"]))["rows"])
        else:
            from data.repository import ForexRepository
            spot = 1.0 if frm == to else ForexRepository.get_conversion_rate(frm, to)
            if tab == "key_stats":                   # get_key_stats_data itself, over the full history
                doc, why = base.keystats_base(tk, period, view)
            elif tab == "forecasting":               # no date range on this tab: the default view is the base
                doc, why = base.forecasting_base(tk, period, view, spot)
            elif tab == "segment_data":              # both tables, every row: compared whole
                doc, why = base.segments_base(tk, period, full, view, spot,
                                              lambda blocks: [r for t in tables_of(blocks) for r in t["rows"]])
            else:
                doc, why = (base.estimates_base if tab == "estimates" else
                            lambda *a: base.statement_base(tk, tab, *a[1:]))(tk, period, full, spot)
    except Exception as e:
        doc, why = None, f"{type(e).__name__}: {str(e)[:200]}"
    refused = path.with_name(path.name.replace(".base.json.gz", ".nobase"))
    if not doc:
        path.unlink(missing_ok=True)
        refused.write_text(why)              # remembered across processes: not re-rendered every sweep
        log(f"base: {tk} {tab} {period}: not published ({why}); filters keep the server path")
        return
    refused.unlink(missing_ok=True)
    if doc.pop("view_fixed", False):                  # ratings: the settled output replaced the page's spinner
        write_gz(md(tk) / f"{tab}.{period_slug(period)}.json.gz", view)
    doc.update({"code": CODE, "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "src": {t: stamp.get(t, {}).get("t") for t in DEPS[tab]}})
    if money:
        doc.update({"from": frm, "to_options": (c.get("currency_to_unified") or {}).get("options") or [to]})
    write_gz(path, doc)


def fx_pass() -> dict:
    """v1/fx/<FROM>.json.gz for every reported currency of the published base files: the page's own spot and
    historical rates (publisher/base.build_fx) for every period date those companies show."""
    import base
    boot_page_env()
    want: dict[str, dict] = {}
    for f in company_files("*.base.json.gz"):
        d = read_gz(f) or {}
        w = want.setdefault(d.get("from") or "", {"to": set(), "dates": set()})
        w["to"].update(d.get("to_options") or [])
        w["dates"].update(p["date"] for p in d.get("periods") or [])
    stamp = source_times(["coreiq_av_forex_daily"])
    made = {}
    for frm, w in want.items():
        if not frm:
            continue
        doc = base.build_fx(frm, sorted(w["to"]), sorted(w["dates"]))
        doc.update({"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "src": {"coreiq_av_forex_daily": stamp.get("coreiq_av_forex_daily", {}).get("t")}})
        write_gz(PUB / "v1" / "fx" / f"{frm}.json.gz", doc)
        made[frm] = len(w["dates"])
    return made


def calendar_pass() -> dict:
    """v1/calendar/<year>.json.gz + meta.json.gz from the Calendar page's own functions (publisher/pages/calendar_data)."""
    boot_page_env()
    from calendar_data import build
    stamp = source_times(CAL_TABLES)                  # before reading: a load landing meanwhile rebuilds it again
    r = build()
    live = PUB / "v1" / "calendar"                   # every year and the meta change together (one link swap)
    out = begin_version(live, PUB / "v1" / ".calv")
    for f in out.glob("*.json.gz"):                   # a year with no events any more
        if f.name != "meta.json.gz" and int(f.name.split(".")[0]) not in r["years"]:
            f.unlink()
    for y, records in r["years"].items():
        write_gz(out / f"{y}.json.gz", records)
    r["meta"].update({"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      "src": {t: v.get("t") for t, v in stamp.items()}})
    write_gz(out / "meta.json.gz", r["meta"])
    ms = commit_version(live, out)
    log(f"swap: calendar new version {out.name} live in {ms:.3f} ms")
    return {"years": len(r["years"]), "events": r["meta"]["total"], "swap_ms": round(ms, 3)}


def run_calendar(reason: str) -> None:
    """The calendar pass in its own page process: after a publish pass, and (at most every CAL_MIN_S) when a
    calendar table moved."""
    proc = page_process([sys.executable, str(HERE / "engine.py"), "calendar"], "calendar")
    line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
    log(f"calendar: {line[7:] if line else 'failed: ' + proc.stderr[-200:]} ({reason})")
    if line:
        update_manifest(lambda mm: (mm.pop("calendar_due", None), mm.__setitem__("calendar_at", time.time())))


COMPANY_KEYS = {"forecasting": "estimates_ticker"}   # the page's company select: a pick = opening it for that company


# 2: views rendered while MySQL calls failed are no longer kept; those stored before are built again (2026-12-08)
PAGES_FORMAT = 2


def page_file(page: str, tk: str, variant: str = "") -> Path:
    """A prebuilt opening view: <TICKER>.json.gz, or _default.json.gz for the page opened with no company;
    <TICKER>~<variant>.json.gz for one of its common next choices (page_variant)."""
    return PUB / "v1" / "pages" / page / f"{tk.upper() if tk else '_default'}{'~' + variant if variant else ''}.json.gz"


# Common next choices of a prebuilt view, built with it and answered from file: Forecasting's tabs (a tab change
# reruns the page) and its Model Details buttons (each opens a dialog). Each was a cold run of the whole page in the
# one app worker: Model Details 1.3-3.1 s live, 6 s over the VPN, and every user's page waited behind it.
PAGE_TABS = {"forecasting": ("fc_main_tabs", "Overview", ("Models", "Test"))}
PAGE_CLICKS = {"forecasting": r"popup_[a-z0-9_]{1,40}"}


def page_variant(page: str, actions: list) -> str | None:
    """The prebuilt choice these actions come to ("" = the opening view), or None when the page must run them.
    A button is true for one run only, so clicks before the last action change nothing; a tab is its last choice."""
    if not actions:
        return ""
    if page not in PAGE_TABS:
        return None
    key, first, others = PAGE_TABS[page]
    tab = first
    for a in actions:
        if a[0] == "set" and a[1] == key and a[2] in (first, *others):
            tab = a[2]
        elif not (a[0] == "click" and re.fullmatch(PAGE_CLICKS[page], str(a[1]))):
            return None
    if actions[-1][0] == "click":                    # the buttons are on the first tab
        return f"click={actions[-1][1]}" if tab == first else None
    return "" if tab == first else f"tab={tab}"


def page_variants(page: str, doc: dict | None = None) -> list:
    """[(variant, actions)] to build beside a view: its tabs, and each Model Details button the view (doc) shows."""
    if page not in PAGE_TABS:
        return []
    key, _, others = PAGE_TABS[page]
    out = [(f"tab={t}", [["set", key, t]]) for t in others]
    if doc is not None:
        found = dict.fromkeys(re.findall(f'"key": ?"({PAGE_CLICKS[page]})"', json.dumps(doc)))
        out += [(f"click={k}", [["click", k]]) for k in found]
    return out


def page_stale(page: str, built_at: float, m: dict) -> bool:
    """Built before one of the page's tables last moved (the freshness thread records when it saw each move)."""
    moved = m.get("moved_at") or {}
    return any(moved.get(t, 0) > built_at for t in PAGE_DEPS[page])


def page_batch(items: list) -> dict:
    """Child: render [page, ticker] opening views with the page itself (publisher/pages/generic.py), read-only."""
    boot_page_env()
    query_cache(serve=False)                         # what it reads from MySQL goes to the shared cache for the users
    from generic import page_view
    done, failed = 0, 0
    for page, tk in items:
        built_at = time.time()                       # before reading: a load landing meanwhile marks it stale again
        DB_USE["failed"] = 0
        try:
            doc = page_view(page, {"qp": {"ticker": tk} if tk else {}}, PUB)
            if doc.get("redirect"):
                continue
            if DB_USE["failed"]:                         # the page drew its "not available" state: never kept as the
                failed += 1                              # opening view (live Forecasting said "no coverage" for a day)
                log(f"pages: {page} {tk} not kept: {DB_USE['failed']} database calls failed while it rendered")
                page_file(page, tk).unlink(missing_ok=True)   # rendered live until a later pass stores a good one
                continue
            doc.update({"built_at": built_at, "page": page, "ticker": tk})
            write_gz(page_file(page, tk), doc)
            done += 1
            for variant, acts in page_variants(page, doc):
                vdoc = page_view(page, {"qp": {"ticker": tk} if tk else {}, "actions": acts}, PUB)
                if DB_USE["failed"] or vdoc.get("redirect"):
                    page_file(page, tk, variant).unlink(missing_ok=True)   # the page runs it instead
                    continue
                vdoc.update({"built_at": built_at, "page": page, "ticker": tk})
                write_gz(page_file(page, tk, variant), vdoc)
        except Exception as e:
            failed += 1
            log(f"pages: {page} {tk} failed {type(e).__name__}: {str(e)[:200]}")
    return {"done": done, "failed": failed}


def filings_prefetch(job: dict) -> dict:
    """Child (no Streamlit): each company's landing filing opened as a user opens it, through the API's own filing
    functions: its served HTML in FILINGS_DIR and its three database reads in filings-data/ (api/filings_native)."""
    sys.path.insert(0, str(HERE.parent))
    from api import filings_native
    filings_native.fl.LIST.update(doc=job["companies"], at=time.time() + 10 ** 9)
    FILINGS_DIR.mkdir(parents=True, exist_ok=True)
    total = {"done": 0, "kept": 0, "failed": 0, "worker": 0}
    for tk in job["tickers"]:                        # one at a time: a company whose landing filing needs the app worker
        try:                                         # raises Worker (a BaseException), which ended the whole batch of 50
            got = filings_native.build_data([tk], str(FILINGS_DIR))   # (2026-12-10: 323 of 896 companies prefetched)
        except filings_native.Worker:
            total["worker"] += 1
            continue
        for k, v in got.items():
            total[k] += v
    return total


def run_filings_prefetch(reason: str) -> None:
    """Every company's landing filing ready to open from files (most-opened first), 50 companies per low-priority
    child; every 3 hours, so each file stays inside the app's own 6-hour freshness. A recent file costs one stat."""
    companies = idle_worker().ask({"kind": "filings", "op": "companies"})
    if not companies:
        log(f"filings prefetch: no company list ({reason})")
        return
    m = manifest()
    tickers = [t for t in PRIORITY.split(",") if t] + [t for t in m.get("tickers") or [] if t not in PRIORITY.split(",")]
    for i in range(0, len(tickers), 50):
        proc = page_process([sys.executable, str(HERE / "engine.py"), "filingsprefetch"], "filings prefetch",
                            stdin=json.dumps({"tickers": tickers[i:i + 50], "companies": companies}))
        line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
        log(f"filings prefetch {i + 1}-{i + 50}: {line[7:] if line else 'failed: ' + proc.stderr[-160:]} ({reason})")
    update_manifest(lambda mm: mm.__setitem__("filings_prefetch_at", time.time()))


def run_pages(reason: str, only_stale: bool = False) -> None:
    """Prebuild the opening view of each company on the pages in PAGE_DEPS: missing files first, then stale ones
    (a table moved since; served meanwhile, marked updating) once the page's tables have been quiet QUIET_S."""
    m = manifest()
    tickers = [""] + [t for t in PRIORITY.split(",") if t] + [t for t in m.get("tickers") or [] if t not in PRIORITY.split(",")]
    # once: every stored view is built again (a new view format, or the app's code changed: a view whose tables never
    # move would otherwise show the old code's page forever)
    again = (m.get("pages_format") != PAGES_FORMAT or m.get("pages_code") != CODE) and not only_stale
    todo = []
    for page in PAGE_DEPS:
        quiet = all(time.time() - (m.get("moved_at") or {}).get(t, 0) >= QUIET_S for t in PAGE_DEPS[page])
        for tk in [""] if page in NO_COMPANY else tickers:
            f = page_file(page, tk)
            if not only_stale and (not f.exists() or any(not page_file(page, tk, v).exists() for v, _ in page_variants(page))):
                todo.append([page, tk])
            elif f.exists() and (again or quiet and page_stale(page, f.stat().st_mtime, m)):
                todo.append([page, tk])
    if not todo:
        return
    log(f"pages: {len(todo)} opening views to build ({reason})")
    chunks = [todo[i:i + 10] for i in range(0, len(todo), 10)]   # a page process grows ~40 MB a company
    for chunk in chunks:                            # ponytail: one page process at a time; parallel if the queue is long
        proc = page_process([sys.executable, str(HERE / "engine.py"), "pagebatch"], "pages", stdin=json.dumps(chunk))
        for x in proc.stdout.splitlines():           # the child's own log lines (a page not kept, and why)
            if " engine pages: " in x:
                say(x)
        line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
        log(f"pages: {line[7:] if line else 'failed: ' + proc.stderr[-200:]}")
    if again:
        update_manifest(lambda mm: mm.update(pages_format=PAGES_FORMAT, pages_code=CODE))


def run_fx(reason: str) -> None:
    """The fx pass in its own page process (it needs the page's code). After a publish pass, and when the forex
    table moved: every reported currency's rates for every period date the base files show."""
    proc = page_process([sys.executable, str(HERE / "engine.py"), "fx"], "fx rates")
    line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
    log(f"fx: {line[7:] if line else 'failed: ' + proc.stderr[-200:]} ({reason})")
    if line:
        update_manifest(lambda mm: mm.pop("fx_due", None))


def company_list() -> list[dict]:
    """The page's own company selector options, e.g. "Macy's, Inc. (M)" -> {t: "M", n: "Macy's, Inc."}."""
    boot_page_env()
    from render import PageRunner
    opts = PageRunner("M").view("income_statement")["company_options"]
    out = []
    for o in opts:
        m = re.match(r"^(.*)\s\(([^()]+)\)\s*$", o)
        if m:
            out.append({"t": m.group(2), "n": m.group(1)})
    return out


# ── orchestration (parent) ────────────────────────────────────────────────────
def page_process(cmd: list[str], label: str, ceiling: int = RSS_KILL_MB, stdin: str | None = None,
                 slot: bool = True, reserve: int = 0) -> subprocess.CompletedProcess:
    """Every short-lived page process (publish batches, the company list, SEC renders): starts only when the box has
    its measured peak (`reserve`, default JOB_PEAK_MB) + KEEP_FREE_MB free (background: up to 120 s wait, a waiting user: 20 s, else RamBusy), one publish
    at a time (PAGE_SLOT; an idle warm worker gives its RAM back first when RAM is short), under the RAM guard."""
    with (PAGE_SLOT if slot else contextlib.nullcontext()):
        wait_for_ram(reserve or min(ceiling, JOB_PEAK_MB), label, 120 if slot else 20, background=slot)
        if IDLE_STOP_S and ram_short():                    # an idle warm worker gives its RAM back first, unless it is
            WORKER.stop_if_idle()                          # kept warm (lean: it serves users; a cold one costs 12-15 s)
        child = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin else None, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True,
                                 preexec_fn=niceness(19 if slot else 10))   # background 19, a waiting user 10
        guard_rss(child, label, ceiling)
        out, err = child.communicate(stdin)
        return subprocess.CompletedProcess(cmd, child.returncode, out, err)


def spawn_batch(tickers: list[str], tabs: list[str], stamp: dict, sec: bool = False) -> dict:
    """One child process per batch (see page_process)."""
    spec = PUB / f".batch-{os.getpid()}-{time.time_ns()}.json"
    spec.write_text(json.dumps({"tickers": tickers, "tabs": tabs, "stamp": stamp, "sec": sec}))
    cmd = [sys.executable, str(HERE / "engine.py"), "batch", str(spec)]
    with (SEC_SLOT if sec else contextlib.nullcontext()):
        proc = page_process(cmd, f"publish {','.join(tickers)}{' (SEC)' if sec else ''}", SEC_RSS_KILL_MB if sec else RSS_KILL_MB,
                            reserve=SEC_PEAK_MB if sec else 0)
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            spec.unlink(missing_ok=True)
            return json.loads(line[7:])
        if " engine " in line:
            print(line, flush=True)
    spec.unlink(missing_ok=True)
    return {"done": [], "errors": {t: f"batch process exited {proc.returncode}: {proc.stderr[-300:]}" for t in tickers}, "css": {}}


def stale_against(src: dict, now: dict) -> list[str]:
    """Tables a file reads (src: its stamp) that the database has changed since. A table whose UPDATE_TIME is NULL
    now but set in the stamp: MySQL restarted after the file was made, and a write just before that restart would
    be invisible, so the file counts as stale (re-rendered once; the new stamp then holds NULL too)."""
    out = []
    for t, ts in src.items():
        if t not in now:
            continue
        cur = now[t].get("t") if isinstance(now[t], dict) else now[t]
        ts = ts.get("t") if isinstance(ts, dict) else ts
        if (cur and (ts is None or cur > ts)) or (cur is None and ts):
            out.append(t)
    return out


def moved_tables(before: dict, after: dict) -> list[str]:
    """Tables whose UPDATE_TIME moved between two source_times() readings. A time that went from set to NULL is a
    MySQL restart (UPDATE_TIME is not persisted): anything written just before it could be unseen, so it counts."""
    out = []
    for t, v in after.items():
        old = (before.get(t) or {}).get("t") if isinstance(before.get(t), dict) else before.get(t)
        if (v["t"] and (old is None or v["t"] > old)) or (v["t"] is None and old):
            out.append(t)
    return out


def fresh_as(path: Path, stamp: dict) -> bool:
    """The file exists, comes from this code, and no table it reads is newer than its stamp."""
    d = read_gz(path)
    return bool(d) and d.get("code") == CODE and not stale_against(d.get("src") or {}, stamp)


def view_files(tk: str, tab: str) -> list[Path]:
    return sorted((PUB / "v1" / "md" / tk).glob(f"{tab}.*.json.gz"))


def is_fresh(tk: str, tab: str, now: dict) -> bool:
    """Every period of this tab is on disk and made by this code. Whether its data is current is the freshness
    thread's call (per ticker, by checksum): it queues what changed for a rebuild. Re-checking stamps here would
    re-render every ticker the checksum cleared (review 2026-11-20); rebuilds use is_current instead."""
    files = view_files(tk, tab)
    if not files:
        return False
    for f in files:
        d = read_gz(f)
        if not d or d.get("code") != CODE:
            return False
        periods = (d.get("controls", {}).get("period_type_select_shared") or {}).get("options") or []
        if any(not (PUB / "v1" / "md" / tk / f"{tab}.{period_slug(p)}.json.gz").exists() for p in periods):
            return False
        if tab in BASE_TABS and ".base." not in f.name and (d.get("controls", {}).get("start_dt_shared") or {}).get("options") \
                and not f.with_name(f.name.replace(".json.gz", ".base.json.gz")).exists() \
                and not f.with_name(f.name.replace(".json.gz", ".nobase")).exists():
            return False                          # filters are drawn from it (a refused base is remembered, not retried)
    return True


def is_current(tk: str, tab: str, now: dict) -> bool:
    """Published by this code AND stamped at the database's current times (a rebuild skips only these)."""
    return is_fresh(tk, tab, now) and all(fresh_as(f, now) for f in view_files(tk, tab))


BASE_TABS = ("income_statement", "balance_sheet", "cash_flow", "estimates", "forecasting", "segment_data", "ratios",
             "ratings", "key_stats")   # filters drawn in the browser (publisher/base.py, web/src/filters.ts)


def render_chunk(chunk: list[str], tabs: list[str], stamp: dict) -> dict:
    plain, sec_tabs = [t for t in tabs if t not in SEC_TABS], [t for t in tabs if t in SEC_TABS]
    r = spawn_batch(chunk, plain, stamp) if plain else {"done": list(chunk), "errors": {}, "css": {}}
    if sec_tabs:
        r2 = spawn_batch([t for t in chunk if t not in r["errors"]], sec_tabs, stamp, sec=True)
        r["errors"].update(r2["errors"])
        r["css"].update(r2["css"])
        r["done"] = [t for t in r["done"] if t not in r2["errors"]]
    return r


def publish(tickers: list[str] | None, tabs: list[str] = TABS, skip_fresh: bool = True, strict: bool = False) -> dict:
    """Build files for tickers (all when None), one ticker per page process.
    Each ticker is stamped just before it renders. skip_fresh leaves alone a tab already published by this code;
    strict (rebuilds) also re-renders one stamped before the database's current times, so a rebuild cut short by a
    restart resumes where it stopped. A load landing mid-render: the new file is kept (newer than what it replaces)
    and the freshness thread queues the follow-up rebuild."""
    with LOCK:
        STATE["busy"] = f"publish {len(tickers) if tickers else 'all'} x {len(tabs)} tabs"
    t0 = time.time()
    full = tickers is None
    m = manifest()
    if tickers is None or not m.get("tickers"):
        comp = run_in_child_companies()
        if comp:
            write_gz(PUB / "v1" / "companies.json.gz", comp)
            listed = {c["t"] for c in comp}
            for d in [*(PUB / "v1" / "md").glob("*"), *VAR.glob("*")]:
                if d.is_dir() and d.name not in listed:     # no longer in coreiq_companies: not served any more
                    if d.is_symlink():                       # a versioned company: the link, then its versions
                        import shutil
                        d.unlink()
                        shutil.rmtree(MDV / d.name, ignore_errors=True)
                        continue
                    for f in sorted(d.rglob("*"), reverse=True):
                        f.unlink() if f.is_file() else f.rmdir()
                    d.rmdir()
                    log(f"publish: {d.name} no longer listed; its files removed")
            m = update_manifest(lambda mm: mm.__setitem__("tickers", [c["t"] for c in comp]))
        tickers = tickers or m.get("tickers") or []
    only = {t for t in os.environ.get("BIP_ONLY_TICKERS", "").split(",") if t}   # tests: keep to a few tickers
    if only:
        tickers = [t for t in tickers if t in only]
    first = [t for t in os.environ.get("BIP_PRIORITY_TICKERS", PRIORITY).split(",") if t in set(tickers)]
    tickers = first + [t for t in tickers if t not in set(first)]   # the most-opened companies are ready first
    css, errors, done, skipped = {}, {}, [], 0
    pending = list(tickers)
    base = source_times()

    hot = {t for t in os.environ.get("BIP_PRIORITY_TICKERS", PRIORITY).split(",") if t}

    def one(chunk: list[str]) -> tuple[dict, int]:
        if LEAN and full and skip_fresh and all(tk not in hot and view_files(tk, "company_profile") for tk in chunk):
            return {"done": list(chunk), "errors": {}, "css": {}}, len(chunk)   # lean: refreshed when opened
        todo = [t for t in tabs if not skip_fresh or not all(
            (is_current if strict else is_fresh)(tk, t, base) for tk in chunk)]
        if not todo:
            return {"done": list(chunk), "errors": {}, "css": {}}, len(chunk)
        stamp = source_times()
        r = render_chunk(chunk, todo, stamp)
        hit = [t for t in todo if set(DEPS[t]) & set(moved_tables(stamp, source_times()))]
        if hit:
            log(f"publish: {','.join(chunk)} data moved during render ({hit}); kept, rebuilt after the next check")
        return r, 0

    def take(r: dict, skip: int) -> None:
        nonlocal skipped
        css.update(r["css"])
        done.extend(r["done"])
        errors.update(r["errors"])
        skipped += skip

    if PARALLEL > 1:                               # PARALLEL page processes always busy: a slot is refilled the
        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait   # moment one finishes
        chunks = [pending[j:j + BATCH] for j in range(0, len(pending), BATCH)]
        k, running, retried = 0, {}, set()
        with ThreadPoolExecutor(PARALLEL) as pool:
            while k < len(chunks) or running:
                while k < len(chunks) and len(running) < PARALLEL:
                    running[pool.submit(one, chunks[k])] = chunks[k]
                    k += 1
                finished, _ = wait(set(running), return_when=FIRST_COMPLETED)
                for f in finished:
                    chunk = running.pop(f)
                    r, skip = f.result()
                    take(r, skip)
                    left = [t for t in chunk if t not in r["done"] and t not in r["errors"] and t not in retried]
                    if left:                       # a child that stopped early: its companies go round once more
                        retried.update(left)
                        chunks.append(left)
                        log(f"publish: {','.join(left)} not finished by their process; queued again")
                with LOCK:
                    STATE["queue"] = len(chunks) - k + len(running)
                if full and not REBUILDING.locked() and manifest().get("rebuild"):
                    # data that just changed: rebuilt beside this pass (same process cap), never instead of it. A
                    # synchronous call here stalled the first pass all day while loads kept the queue full.
                    threading.Thread(target=run_rebuilds, daemon=True, name="rebuild").start()
    i = 0
    while PARALLEL == 1 and i < len(pending):
        if full and not REBUILDING.locked() and manifest().get("rebuild"):
            run_rebuilds()                         # data that just changed comes before a long pass
        chunk = pending[i:i + BATCH]
        r, skip = one(chunk)
        take(r, skip)
        finished = set(r["done"]) | set(r["errors"])
        i += max(1, len([t for t in chunk if t in finished]))   # a child that stopped early resumes at its next ticker
        with LOCK:
            STATE["queue"] = len(pending) - i
    if css:
        old = (PUB / "v1" / "md.css").read_text() if (PUB / "v1" / "md.css").exists() else ""
        known = {hashlib.sha1(c.encode()).hexdigest() for c in re.split(r"\n/\*bip-css\*/\n", old) if c}
        add = [c for h, c in sorted(css.items()) if h not in known]
        if add:
            (PUB / "v1").mkdir(parents=True, exist_ok=True)
            tmp = temp_for(PUB / "v1" / "md.css")
            tmp.write_text((old + "\n/*bip-css*/\n" if old else "") + "\n/*bip-css*/\n".join(add))
            os.replace(tmp, PUB / "v1" / "md.css")
    last = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tickers": len(tickers), "tabs": tabs,
            "seconds": round(time.time() - t0, 1), "errors": len(errors), "skipped_fresh": skipped}

    def record(mm):
        for tk in done:
            mm.setdefault("errors", {}).pop(tk, None)
        mm.setdefault("errors", {}).update(errors)
        mm["deps"] = DEPS
        mm["last_publish"] = last
        if full:
            mm["full_publish"] = last              # every listed company was visited (resume point after a restart)
    update_manifest(record)
    with LOCK:
        STATE["busy"], STATE["last_cycle"], STATE["queue"] = "", last, 0
    log(f"publish done: {last}")
    return last


def run_in_child_companies() -> list[dict]:
    proc = page_process([sys.executable, str(HERE / "engine.py"), "companies"], "company list")
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line[7:])
    log(f"company list failed: {proc.stderr[-300:]}")
    return []


def stale_files(now: dict | None = None) -> list[dict]:
    """Files (default views and variants) whose source tables changed after the file's stamp."""
    now = now or source_times()
    out = []
    for f in company_files("*.json.gz") + list(VAR.glob("*/*/*.json.gz")):
        if f.name.startswith("header"):
            continue
        d = read_gz(f)
        if not d:
            continue
        moved = stale_against(d.get("src") or {}, now)
        if moved:
            out.append({"file": str(f.relative_to(PUB)), "tables": moved})
    return out


LAST_TIMES: tuple = (0.0, {})                       # (when, source_times()) from the freshness thread


def check_freshness() -> dict:
    """Freshness thread, every WATCH_S: compare the database's UPDATE_TIMEs with the last ones handled. For each
    moved table, queue the files that depend on it for a rebuild (per company when a checksum says which ones; the
    whole tab otherwise, rebuilt once the table is quiet for QUIET_S), mark them "updating" in freshness.json, and
    stop the warm worker (no in-memory cache outlives a change). The files stay and are served, marked, until their
    rebuild replaces them: a click is never turned into a 30 s render by a data load. Never renders. Returns what
    it did."""
    recheck = manifest().get("recheck") or []     # read BEFORE the times: each was listed after its tables moved
    global LAST_TIMES
    now = source_times()
    LAST_TIMES = (time.time(), now)
    again: dict[str, set] = {}
    for rel in recheck:                           # on-demand renders whose data moved while a user waited: rebuild
        f = PUB / rel
        parts = Path(rel).parts                   # v1/md/<TICKER>/<tab>.<period>.json.gz
        if len(parts) == 4 and (f.name == "header.json.gz" or (f.exists() and not fresh_as(f, now))):
            again.setdefault(parts[2], set()).add("company_profile" if f.name == "header.json.gz" else f.name.split(".")[0])
    if recheck:
        def requeue(mm):
            mm["recheck"] = sorted(set(mm.get("recheck") or []) - set(recheck))
            rb = mm.setdefault("rebuild", {"tabs": [], "tickers": {}})
            for tk, tabs in again.items():
                rb.setdefault("tickers", {})[tk] = sorted(set(rb["tickers"].get(tk, [])) | tabs)
        update_manifest(requeue)
    with LOCK:
        STATE["checked_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    m = manifest()
    last = m.get("source_times") or {}
    sums_dir = PUB / "checksums"
    sums_dir.mkdir(parents=True, exist_ok=True)
    if not last:                                  # first check on this disk: the builder's first pass re-renders the rest
        removed = 0
        for t, v in now.items():                  # baseline checksums, so the first load is targeted per ticker
            if v["rows"] < SMALL_TABLE_ROWS and not (sums_dir / f"{t}.json").exists():
                sums = ticker_checksums(t)
                if sums is not None:
                    (sums_dir / f"{t}.json").write_text(json.dumps(sums))
        update_manifest(lambda mm: mm.__setitem__("source_times", {k: v["t"] for k, v in now.items()}))
        write_freshness({"moved": [], "removed_files": removed, "rebuilding_tabs": [], "rebuilding_tickers": 0,
                         "source_times": {k: v["t"] for k, v in now.items()}})
        return {"moved": [], "removed": removed}
    moved = moved_tables(last, now)
    if not moved:
        write_freshness({"moved": [], "removed_files": 0, "rebuilding_tabs": [], "rebuilding_tickers": 0,
                         "source_times": {k: v["t"] for k, v in now.items()}, "queued": bool(m.get("rebuild"))})
        return {"moved": [], "removed": 0}
    log(f"freshness: tables moved {moved}")
    whole_tabs, per_ticker = set(), {}
    for t in moved:
        tabs = [tab for tab, deps in DEPS.items() if t in deps]
        if t in HEADER_DEPS and "company_profile" not in tabs:
            tabs.append("company_profile")       # its render rewrites the title block (name, exchange)
        sums = ticker_checksums(t) if now[t]["rows"] < SMALL_TABLE_ROWS else None
        prev_f = sums_dir / f"{t}.json"
        prev = json.loads(prev_f.read_text()) if prev_f.exists() else None
        if sums is None or prev is None:
            whole_tabs.update(tabs)
        else:
            changed = {tk for tk in set(sums) | set(prev) if sums.get(tk) != prev.get(tk)}
            for tk in changed & set(m.get("tickers", [])):
                per_ticker.setdefault(tk, set()).update(tabs)
        if sums is not None:
            prev_f.write_text(json.dumps(sums))
    if not LEAN:                # lean: the shared page worker restarts before its next render instead (render_once)
        WORKER.stop_if_idle()   # a busy one finishes (its render is rechecked) and restarts before its next render
    drop_variants(moved)
    removed = 0                                  # files are kept and served, marked "updating", until rebuilt
    at = time.time()

    def queue(mm):
        rb = mm.setdefault("rebuild", {"tabs": [], "tickers": {}})
        rb["tabs"] = sorted(set(rb["tabs"]) | whole_tabs)
        for tk, tabs in per_ticker.items():
            rb["tickers"][tk] = sorted(set(rb["tickers"].get(tk, [])) | (tabs - whole_tabs))
        mm["source_times"] = {k: v["t"] for k, v in now.items()}
        for t in moved:
            mm.setdefault("moved_at", {})[t] = at
        if "coreiq_av_forex_daily" in moved or set(moved) & {t for tab in BASE_TABS[:6] for t in DEPS[tab]}:
            mm["fx_due"] = True                  # rates (or the dates they cover) changed: the fx pass runs again
        if set(moved) & set(CAL_TABLES):
            mm["calendar_due"] = True            # the Calendar page's events (run_calendar, throttled)
        if set(moved) & {t for v in PAGE_DEPS.values() for t in v}:
            mm["pages_due"] = True               # prebuilt page views: served marked updating, rebuilt when quiet
        if "coreiq_companies" in moved:
            rb["companies"] = True                 # the company list itself (new or removed companies)
    update_manifest(queue)
    write_freshness({"moved": moved, "removed_files": removed, "rebuilding_tabs": sorted(whole_tabs),
                     "rebuilding_tickers": len(per_ticker), "source_times": {k: v["t"] for k, v in now.items()}, "queued": True})
    log(f"freshness: queued {sorted(whole_tabs)} for all (after {QUIET_S} s quiet), {len(per_ticker)} tickers now; files kept, marked updating")
    return {"moved": moved, "removed": removed}


REBUILDING = threading.Lock()


def run_rebuilds() -> bool:
    """Builder thread: rebuild what the freshness check queued. The job leaves the queue only once done, so a
    restart or a RAM pause mid-way resumes it (files already stamped at the current times are skipped)."""
    with REBUILDING:
        return rebuild_once()


def quiet_tabs(tabs: list[str], m: dict) -> list[str]:
    """Whole tabs whose changed tables have all been still for QUIET_S (a data load has finished)."""
    moved_at = m.get("moved_at") or {}
    return [tab for tab in tabs if all(time.time() - moved_at.get(t, 0) >= QUIET_S for t in DEPS.get(tab, []))]


def rebuild_once() -> bool:
    m = manifest()
    job = m.get("rebuild") or {}
    if not job.get("tabs") and not job.get("tickers") and not job.get("companies"):
        return False
    job = {**job, "tabs": quiet_tabs(job.get("tabs") or [], m)}   # loads still running: their tabs wait, others go
    if not job["tabs"] and not job.get("tickers") and not job.get("companies"):
        return False
    if job.get("companies"):
        publish(None, [])                        # refresh the company list; new companies are published by the sweep
    tickers = manifest().get("tickers") or []
    if job.get("tabs"):                          # only companies that have this code's files: the others are
        tabs = [t for t in TABS if t in job["tabs"]]   # rendered whole by the first pass anyway (no double work)
        made = [tk for tk in tickers if any(is_fresh(tk, t, {}) for t in tabs)]
        if LEAN:                                 # the rest refresh when someone opens them (ticker_state)
            hot = {t for t in os.environ.get("BIP_PRIORITY_TICKERS", PRIORITY).split(",") if t}
            made = [tk for tk in made if tk in hot]
        publish(made, tabs, strict=True)
    groups: dict[tuple, list[str]] = {}         # companies needing the same tabs go together (parallel when allowed)
    for tk, tabs in (job.get("tickers") or {}).items():
        tabs = tuple(t for t in TABS if t in tabs and t not in job.get("tabs", []))
        if tabs:
            groups.setdefault(tabs, []).append(tk)
    for tabs, tks in groups.items():
        publish(tks, list(tabs), strict=True)

    def done(mm):
        rb = mm.get("rebuild") or {}
        if job.get("companies"):
            rb.pop("companies", None)
            mm["sweep_due"] = True
        rb["tabs"] = [t for t in rb.get("tabs", []) if t not in job.get("tabs", [])]
        for tk, tabs in (job.get("tickers") or {}).items():
            left = [t for t in rb.get("tickers", {}).get(tk, []) if t not in tabs]
            if left:
                rb["tickers"][tk] = left
            else:
                rb.get("tickers", {}).pop(tk, None)
        if rb.get("tabs") or rb.get("tickers") or rb.get("companies"):
            mm["rebuild"] = rb
        else:
            mm.pop("rebuild", None)
    update_manifest(done)
    return True


def freshness_cycle(m: dict | None = None) -> None:
    """Check, then rebuild in this thread (tests and one-off runs; `serve` runs the two on separate threads)."""
    check_freshness()
    run_rebuilds()
    f = PUB / "freshness.json"
    st = json.loads(f.read_text()) if f.exists() else {}
    write_freshness({**{k: v for k, v in st.items() if k not in ("checked_at", "watch_seconds")},
                     "moved": [], "removed_files": 0, "rebuilding_tabs": [], "rebuilding_tickers": 0, "queued": False})


def updating() -> dict:
    """What is queued for a rebuild: whole tabs (with the time their data last changed, and whether the load is
    still running) and per-company tabs. The screen marks these views "updating" until the rebuild replaces them."""
    m = manifest()
    rb, moved_at = m.get("rebuild") or {}, m.get("moved_at") or {}
    tabs = {}
    for tab in [] if LEAN else rb.get("tabs") or []:
        last = max((moved_at.get(t, 0) for t in DEPS.get(tab, [])), default=0)
        tabs[tab] = {"since": datetime.fromtimestamp(last, timezone.utc).isoformat(timespec="seconds") if last else None,
                     "load_running": time.time() - last < QUIET_S}
    return {"tabs": tabs, "tickers": rb.get("tickers") or {}, "quiet_seconds": QUIET_S}


def write_freshness(state: dict) -> None:
    PUB.mkdir(parents=True, exist_ok=True)
    tmp = temp_for(PUB / "freshness.json")
    tmp.write_text(json.dumps({**state, "updating": updating(),
                               "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "watch_seconds": WATCH_S}, default=str))
    os.replace(tmp, PUB / "freshness.json")


def drop_variants(moved_tables: list[str]) -> None:
    """On-demand variants of affected tabs are deleted; the next request renders them again from fresh data."""
    tabs = {tab for tab, deps in DEPS.items() if set(deps) & set(moved_tables)}
    if tabs:
        RANGES_DONE.clear()                          # their Range variants are built again in the next idle pass
    for f in VAR.glob("*/*/*.json.gz"):
        if f.parent.name in tabs:
            remove_view(f)


def freshness_loop() -> None:
    """Thread 1: only checks and queues (seconds), every WATCH_S, whatever the builder is doing."""
    while True:
        try:
            check_freshness()
            with LOCK:
                STATE["last_error"] = None
        except Exception as e:
            with LOCK:
                STATE["last_error"] = f"freshness: {type(e).__name__}: {e}"[:400]
            log(f"freshness error: {STATE['last_error']}")
        time.sleep(WATCH_S)


def builder_loop() -> None:
    """Thread 2: first publish, then the rebuild queue, then (idle only) the common control changes."""
    last_sweep, first_done = 0.0, False
    while True:
        try:
            WORKER.keep_warm()
            m = manifest()
            if not (PUB / "v1" / "companies.json.gz").exists() and m.get("tickers"):
                # the company list (search box, picker, readiness) missing while companies are published: written again
                # at once, not after the first-start passes (live 2026-12-08: gone after a deploy, picker said Loading)
                log("company list missing: writing it again")
                publish(None, [])
                continue
            if LEAN and not first_done:              # missing rates / calendar / opening views first: minutes, not hours
                first_done = True
                if not any((PUB / "v1" / "fx").glob("*.json.gz")) if (PUB / "v1" / "fx").exists() else True:
                    run_fx("first start: no rates yet")
                if not (PUB / "v1" / "calendar" / "meta.json.gz").exists():
                    run_calendar("first start: no calendar yet")
                run_pages("first start: missing opening views")
                continue
            if not m.get("full_publish") or m.get("sweep_due") or time.time() - last_sweep > SWEEP_S:
                last_sweep = time.time()              # also at start: resumes a cut-off first publish, re-renders on new code
                publish(None)
                update_manifest(lambda mm: mm.pop("sweep_due", None))
                run_fx("after the publish pass")
                run_calendar("after the publish pass")
                run_pages("after the publish pass")
            elif m.get("calendar_due") and time.time() - m.get("calendar_at", 0) > CAL_MIN_S:
                run_calendar("calendar tables changed")
            elif m.get("pages_due") and time.time() - m.get("pages_at", 0) > QUIET_S:
                update_manifest(lambda mm: (mm.pop("pages_due", None), mm.__setitem__("pages_at", time.time())))
                run_pages("page tables changed", only_stale=True)
            elif m.get("fx_due"):
                run_fx("forex table or base files changed")
            elif LEAN and [t for t, at in WANTED.items() if time.time() - at < 120]:
                wanted = sorted((t for t, at in WANTED.items() if time.time() - at < 120), key=lambda t: -WANTED[t])
                for t in wanted:
                    WANTED.pop(t, None)
                publish(wanted[:4], TABS, strict=True)     # only their stale tabs re-render (is_current)
            elif run_rebuilds():
                continue
            elif RANGES and time.time() - m.get("ranges_at", 0) > RANGES_EVERY_S:
                run_ranges("idle: the Company pages' Range choices")
            elif time.time() - m.get("filings_prefetch_at", 0) > 3 * 3600:
                run_filings_prefetch("landing filings, every 3 hours")   # idle only: after the views users wait for
            elif os.environ.get("BIP_PREBUILD", "0" if LEAN else "1") == "1" and not ram_short():
                first = [t for t in os.environ.get("BIP_PRIORITY_TICKERS", PRIORITY).split(",") if t in set(manifest().get("tickers", []))]
                only = {t for t in os.environ.get("BIP_ONLY_TICKERS", "").split(",") if t}
                made = prebuild_variants([t for t in first if not only or t in only])
                if made:
                    log(f"prebuild: {made} common control changes rendered as files")
        except RamBusy as e:                       # not enough free RAM: serve the files we have, try again in a minute
            with LOCK:
                STATE["busy"], STATE["last_error"] = "", f"paused for RAM: {e}"[:400]
            log(f"builder paused: {e}")
            time.sleep(60)
        except Exception as e:
            with LOCK:
                STATE["last_error"] = f"builder: {type(e).__name__}: {e}"[:400]
            log(f"builder error: {STATE['last_error']}")
            time.sleep(25)
        time.sleep(5)


# ── on-demand variants (127.0.0.1 only) ──────────────────────────────────────
VARIANT_PARAMS = {"units": "units_select", "sort": "sort_order_select_shared", "start": "start_dt_shared",
                  "end": "end_dt_shared", "currency": "currency_to_unified", "conversion": "conversion_mode_select"}
ASOF_MODES = ["Latest", "Calendar Year End", "Fiscal Year End"]          # Key Stats "As of" (render.ASOF_MODES)
VARIANT_KEYS = ("period", "units", "sort", "start", "end", "currency", "conversion", "asof_mode", "asof")
# the common control changes, rendered as files in idle time for the most-opened companies
PREBUILD = [{"units": "Billions (bn)"}, {"units": "Thousands (k)"}, {"sort": "Latest"},
            {"asof_mode": "Calendar Year End"}, {"asof_mode": "Fiscal Year End"}]


def canonical(q: dict, tk: str, tab: str) -> dict:
    """Drop every control equal to the tab's own default, so the same view always has the same key (and file),
    whichever way it was asked for. Unknown values are dropped too (the page would ignore them)."""
    period = q.get("period")
    default = read_gz(PUB / "v1" / "md" / tk / f"{tab}.{period_slug(period)}.json.gz")
    out = {k: v for k, v in q.items() if k not in VARIANT_PARAMS and k not in ("asof_mode", "asof")}
    controls = (default or {}).get("controls", {})
    for param, key in VARIANT_PARAMS.items():
        v = q.get(param)
        c = controls.get(key)
        if v and c and v != c.get("value") and v in c.get("options", []):
            out[param] = v
        elif v and not c and not default:
            out[param] = v                       # no default file yet: keep the request as asked
    if tab == "key_stats" and q.get("asof_mode") in ASOF_MODES[1:]:
        out["asof_mode"] = q["asof_mode"]
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", q.get("asof") or "")
        year_now = datetime.now(timezone.utc).year
        # no date = the page's default (latest year end); a date must be a plausible year end, so the set is bounded
        if m and 1990 <= int(m[1]) <= year_now and (q["asof_mode"] == "Fiscal Year End" or m[2] + m[3] == "1231"):
            out["asof"] = q["asof"]
    return out


def prebuild_variants(tickers: list[str]) -> int:
    """Idle time only: render the common control changes for the most-opened companies, so those clicks are files
    too. One render at a time (PAGE_SLOT), each skipped when its file already exists; stops as soon as the
    freshness check queues a rebuild (fresh data first)."""
    made = 0
    for tk in tickers:
        for tab in TABS:
            for slug in ("annual", "quarterly", "na"):
                doc = read_gz(PUB / "v1" / "md" / tk / f"{tab}.{slug}.json.gz")
                if not doc or tab in SEC_TABS:
                    continue
                for v in PREBUILD:
                    if manifest().get("rebuild"):
                        return made
                    param = next(iter(v))
                    if param in VARIANT_PARAMS and VARIANT_PARAMS[param] not in doc.get("controls", {}):
                        continue
                    if param == "asof_mode" and not any(b.get("t") == "asof" for b in doc.get("blocks", [])):
                        continue
                    q = canonical({"ticker": tk, "tab": tab, "period": doc.get("period"), **v}, tk, tab)
                    if len(q) <= 3:              # equal to the default view: nothing to build
                        continue
                    out = VAR / tk / tab / f"{variant_key(q)}.json.gz"
                    if not out.exists() and WORKER.render({**q, "ticker": tk}, out, DEPS[tab]):
                        made += 1
    return made


# The Company pages' Range filter (web/src/company/CompanyFrame.tsx startFor): "5" years is the default view; 3, 10 and all
# years are variants, prebuilt as files in idle time so a Range click never waits on a render (TGT 10 years: ~7 s cold).
# Cheapest tabs first; Additional Data (SEC process, up to 1.3 GB) stays on demand.
RANGE_YEARS = ("3", "10", "all")
RANGE_TABS = ("income_statement", "balance_sheet", "cash_flow", "ratios", "estimates", "key_stats", "forecasting", "segment_data")
RANGES = os.environ.get("BIP_RANGES", "0") == "1"   # off: Company pages cut ranges in the browser from the base views
RANGES_EVERY_S = int(os.environ.get("BIP_RANGES_S", "600"))
RANGES_DONE: dict = {}          # ticker -> its served folder's mtime once every Range variant was on disk


def range_start(controls: dict, years: str) -> str | None:
    """CompanyFrame.tsx startFor: N years before the view's end (same month), else the first option after that."""
    options = (controls.get("start_dt_shared") or {}).get("options") or []
    if not options:
        return None
    end = (controls.get("end_dt_shared") or {}).get("value") or options[-1]
    year = int(end[-4:]) - int(years) if years != "all" and end[-4:].isdigit() else None
    if year is None:
        return options[0]
    exact = f"{end[:-4]}{year}"
    return exact if exact in options else next((o for o in options if o[-4:].isdigit() and int(o[-4:]) >= year), options[0])


def range_jobs(tickers: list[str]) -> list[dict]:
    """The Range variants not on disk yet: [{ticker, tab, period, start, out}], company by company, cheapest tab first."""
    jobs, seen = [], set()
    for tk in tickers:
        for tab in RANGE_TABS:
            for slug in ("annual", "quarterly"):
                doc = read_gz(PUB / "v1" / "md" / tk / f"{tab}.{slug}.json.gz")
                if not doc:
                    continue
                c = doc.get("controls", {})
                for years in RANGE_YEARS:
                    start = range_start(c, years)
                    if not start or start == (c.get("start_dt_shared") or {}).get("value"):
                        continue
                    q = canonical({"ticker": tk, "tab": tab, "period": doc.get("period"), "start": start}, tk, tab)
                    out = VAR / tk / tab / f"{variant_key(q)}.json.gz"
                    if len(q) > 3 and out not in seen and not out.exists():   # 10 years can be "all" too
                        seen.add(out)
                        jobs.append({"out": str(out), **q})
    return jobs


def render_ranges(job: dict) -> dict:
    """Child: render the Range variants as render_request does (same page code, same doc), then exit."""
    boot_page_env()
    from render import PageRunner
    runners, done, failed = {}, 0, 0
    for j in job["jobs"]:
        if rss_mb() > RSS_CAP_MB:
            log(f"ranges: RSS {rss_mb()} MB above cap {RSS_CAP_MB}; the next pass continues")
            break
        tk = j["ticker"]
        try:
            if tk not in runners:
                runners.clear()
                runners[tk] = PageRunner(tk)
            v = settled_view(runners[tk], j["tab"], period=j.get("period"), units=j.get("units"), sort=j.get("sort"),
                             start=j.get("start"), end=j.get("end"), currency=j.get("currency"),
                             conversion=j.get("conversion"), asof_mode=j.get("asof_mode"), asof=j.get("asof"))
            doc = view_doc(v, v["controls"].get("period_type_select_shared", {}).get("value"), job["stamp"])
            doc["variant"] = {k: j.get(k) for k in VARIANT_KEYS[1:]}
            done += write_view(Path(j["out"]), doc, v.get("excel"))
        except Exception as e:
            failed += 1
            log(f"ranges: {tk} {j['tab']} {j.get('start')} failed {type(e).__name__}: {str(e)[:200]}")
    return {"done": done, "failed": failed}


def run_ranges(reason: str) -> None:
    """Idle time: every published company's Range variants as files (most-opened companies first), a few companies
    per low-priority child; stops when fresh data waits to be rebuilt. A table that moved during a child's renders
    drops its tabs' variants (drop_variants), so the next pass renders them from the new data."""
    m = manifest()
    have = m.get("tickers") or []
    served = {}
    for t in [t for t in PRIORITY.split(",") if t in set(have)] + [t for t in have if t not in PRIORITY.split(",")]:
        with contextlib.suppress(OSError):
            served[t] = (PUB / "v1" / "md" / t).stat().st_mtime_ns    # a new version is a new folder
    tickers = [t for t, ver in served.items() if RANGES_DONE.get(t) != ver]   # an idle pass only stats folders
    jobs = range_jobs(tickers)
    if jobs:
        log(f"ranges: {len(jobs)} Range variants to build ({reason})")
    for i in range(0, len(jobs), 40):                # ~2 companies per child (RSS_CAP_MB stops one early)
        if manifest().get("rebuild"):
            break
        stamp = source_times()
        t0 = time.time()
        proc = page_process([sys.executable, str(HERE / "engine.py"), "ranges"], "ranges",
                            stdin=json.dumps({"jobs": jobs[i:i + 40], "stamp": stamp}))
        line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
        log(f"ranges: {line[7:] if line else 'failed: ' + proc.stderr[-200:]} in {time.time() - t0:.1f}s")
        moved = moved_tables(stamp, source_times())
        if moved:
            drop_variants(moved)
    left = {j["ticker"] for j in range_jobs(tickers)}
    RANGES_DONE.update({t: served[t] for t in tickers if t not in left})
    update_manifest(lambda mm: mm.__setitem__("ranges_at", time.time()))


def variant_key(q: dict) -> str:
    raw = "|".join(f"{k}={q.get(k) or ''}" for k in VARIANT_KEYS)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


class RenderWorker:
    """One warm child process (`engine.py worker`) that renders views on request, so a control change costs one page
    run, not a Python start. Restarted when any source table moves (no in-memory cache outlives a data change),
    when its RSS passes the cap (keep_warm starts the next one in the background)."""

    def __init__(self, cmd: str = "worker"):
        self.cmd, self.proc, self.used, self.lock, self.boot = cmd, None, 0.0, threading.Lock(), {}
        self.inflight: dict[str, threading.Event] = {}
        self.warming = self.recycling = False

    def check_size(self, proc) -> None:
        """After an answer: a page process still over PAGE_RECYCLE_MB once it has trimmed itself is replaced by a fresh
        one, warmed before it takes users; meanwhile its users are sent to the other page processes (worker_for)."""
        time.sleep(1.0)                              # its own trim runs right after the answer
        if self.recycling or proc is not self.proc or child_rss_mb(proc.pid) <= PAGE_RECYCLE_MB:
            return
        self.recycling = True
        log(f"{self.cmd}: {child_rss_mb(proc.pid)} MB after trimming (limit {PAGE_RECYCLE_MB}); replacing it with a fresh process")

        def replace():
            try:
                with self.lock:
                    self.stop()
                    for q in PAGE_WARM:
                        self.ask_locked(q)
            finally:
                self.recycling = False
        threading.Thread(target=replace, name="recycle", daemon=True).start()

    def warm_latest(self, q: dict) -> None:
        """Prepare a session of the view a user just opened, as soon as this process is free; if they open another view
        before then, that one is prepared instead (one waiting warm-up per process). Off when LEAN."""
        if LEAN:
            return
        key = q.get("user") or ""
        self.wanted = getattr(self, "wanted", {})
        waiting = key in self.wanted
        self.wanted[key] = q
        if waiting:
            return

        def run():
            time.sleep(0.15)                         # a quick second switch replaces this one before it starts
            with self.lock:                          # after the run in progress; a click arriving now waits for this
                job = self.wanted.pop(key, None)     # and then continues the session it prepares
                if job is not None:
                    self.warming = True
                    try:
                        self.ask_locked(job)
                    finally:
                        self.warming = False
        threading.Thread(target=run, name="warm-latest", daemon=True).start()

    def warm(self, q: dict) -> None:
        """A background warm-up (marked, so a page open can go to an idle process instead of waiting behind it)."""
        self.warming = True
        try:
            self.ask(q)
        finally:
            self.warming = False

    def ask(self, q: dict) -> dict | None:
        """One request, its answer back as JSON, nothing written to disk (News: free-text search has no file).
        None when the page failed or the process died (a new one starts on the next request)."""
        with self.lock:
            return self.ask_locked(q)

    def ask_locked(self, q: dict) -> dict | None:
        if self.proc is None or self.proc.poll() is not None:
            wait_for_ram(WORKER_PEAK_MB, f"{self.cmd} process", 20, background=False)
            self.boot = source_times()                   # a Market Data render checks its data against this
            self.proc = subprocess.Popen([sys.executable, str(HERE / "engine.py"), self.cmd], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, text=True, bufsize=1, preexec_fn=niceness(5))
            guard_rss(self.proc, f"{self.cmd} process", WORKER_RSS_KILL_MB)
        proc = self.proc
        limit = threading.Timer(REPLY_LIMIT_S, kill_stuck, (proc, f"{self.cmd} {str(q)[:120]}"))
        limit.start()
        try:
            proc.stdin.write(json.dumps(q) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    self.proc = None
                    return None
                if line.startswith("DONE "):              # a render's reply to a non-render request: not this answer
                    return None
                if line.startswith(("DOC ", "FAIL")):
                    self.used = time.time()
                    if self.cmd == "newsworker":
                        threading.Thread(target=self.check_size, args=(proc,), daemon=True).start()
                    return json.loads(line[4:]) if line.startswith("DOC ") else None
                if " engine " in line:
                    say(line.rstrip())
        except (BrokenPipeError, ValueError, OSError):
            self.proc = None
            return None
        finally:
            limit.cancel()

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except Exception:
                proc.kill()

    def render(self, q: dict, out: Path, tables: list[str]) -> bool:
        """Render q into out. Source times are read just before and just after (recheck_if_moved): a render whose
        data moved meanwhile is served, then removed by the next freshness check."""
        key = str(out)
        with LOCK:
            ev = self.inflight.get(key)
            mine = ev is None
            if mine:
                ev = self.inflight[key] = threading.Event()
        if not mine:                       # the same view is already being rendered: wait for that one
            ev.wait(240)
            return out.exists()
        try:
            watch = sorted(set(tables) | set(HEADER_DEPS))
            # the freshness thread's reading (<= WATCH_S old) saves a database round trip: an older stamp can only make
            # the file look older than its data (rebuilt sooner), never newer
            at, seen = LAST_TIMES
            before = {t: seen[t] for t in watch if t in seen} if time.time() - at <= WATCH_S and set(watch) <= set(seen) \
                else source_times(watch)
            try:
                done = self.render_once(q, out, {t: v for t, v in before.items() if t in tables})
            except RamBusy as e:
                log(f"worker: {e}")
                raise
            if done:                                  # checked after the answer is sent
                threading.Thread(target=recheck_if_moved, args=(q["ticker"].upper(), out, before, watch), daemon=True).start()
            return done
        finally:
            with LOCK:
                self.inflight.pop(key, None)
            ev.set()

    def render_once(self, q: dict, out: Path, stamp: dict) -> bool:
        # a user is waiting: a warm worker renders at once; one that must start waits for a running job when RAM is short
        cold = self.proc is None or self.proc.poll() is not None
        with (PAGE_SLOT if cold and ram_short() else contextlib.nullcontext()), self.lock:
            if out.exists() and fresh_as(out, stamp) and not header_missing(out):   # rendered meanwhile
                return True
            if not LEAN and self.proc and moved_tables(self.boot, stamp):   # its caches may predate this data: restart
                log("worker: data moved since it started; restarting it before rendering")
                self.stop()
            self.spawn()
            proc = self.proc
            limit = threading.Timer(REPLY_LIMIT_S, kill_stuck, (proc, f"render {q.get('ticker')} {q.get('tab')}"))
            limit.start()
            try:
                proc.stdin.write(json.dumps({"q": q, "out": str(out), "stamp": stamp}) + "\n")
                proc.stdin.flush()
                while True:
                    line = proc.stdout.readline()
                    if not line:                    # killed (RAM guard, reply limit) or stopped: a new one next time
                        self.proc = None
                        return False
                    if line.startswith(("FAIL", "DOC ")):   # the other request kind's reply: this render failed
                        return False
                    if line.startswith("DONE "):
                        self.used = time.time()
                        if self.cmd == "worker" and int(line.split()[2]) > RSS_CAP_MB:
                            self.stop()               # the shared page worker trims and recycles itself instead
                        return line.split()[1] == "ok"
                    if " engine " in line:
                        say(line.rstrip())
            except (BrokenPipeError, ValueError, OSError):
                self.proc = None
                return False
            finally:
                limit.cancel()

    def spawn(self) -> None:
        """Start the render process if it is not running (its Python and page imports take seconds)."""
        if self.proc is None or self.proc.poll() is not None:
            wait_for_ram(WORKER_PEAK_MB if self.cmd == "newsworker" else JOB_PEAK_MB, "on-demand worker", 20, background=False)
            self.boot = source_times()                   # before it starts: every cache it fills is newer
            self.proc = subprocess.Popen([sys.executable, str(HERE / "engine.py"), self.cmd], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, text=True, bufsize=1,
                                         preexec_fn=niceness(5 if self.cmd == "newsworker" else 10))
            self.used = time.time()
            guard_rss(self.proc, "on-demand worker", WORKER_RSS_KILL_MB)

    def warm_view(self, q: dict) -> None:
        """A user is looking at this company's tab: load its data into the render process now (the view rendered to a
        scratch file), so the Excel of a filter choice on it takes one quick render. Latest view wins; skipped while a
        user's render runs. Off when LEAN: the one shared worker would make the next click wait behind it."""
        if LEAN:
            return
        self.view_wanted = q
        if getattr(self, "view_waiting", False):
            return
        self.view_waiting = True

        def run():
            time.sleep(0.5)                          # the browser fetches several files on a switch: the last one wins
            self.view_waiting = False
            job = self.view_wanted
            if self.lock.locked():                   # a user's render (or a start) is running: not now
                return
            tmp = STATE_DIR / f"warm-view-{os.getpid()}.json.gz"
            try:
                self.render_once(job, tmp, {})       # takes the process lock itself
            except Exception as e:
                log(f"worker: warm view failed {type(e).__name__}: {str(e)[:120]}")
            finally:
                for f in (tmp, xlsx_of(tmp)):
                    f.unlink(missing_ok=True)
        threading.Thread(target=run, name="warm-view", daemon=True).start()

    def keep_warm(self) -> None:
        """The render process is always ready: when the data its caches may hold moved, it is replaced in the background
        (not on the next click: a cold start cost ~12 s), and started again if it stopped. At most every WATCH_S.
        LEAN: only a running one is replaced after a data move; a stopped one waits for the next request."""
        if LEAN and (self.proc is None or self.proc.poll() is not None):
            return
        if time.time() - getattr(self, "checked", 0) < WATCH_S or not self.lock.acquire(blocking=False):
            return
        try:
            self.checked = time.time()
            if self.proc is not None and self.proc.poll() is None and moved_tables(self.boot, source_times()):
                log("worker: data moved since it started; replaced now, before anyone needs it")
                self.stop()
            fresh = self.proc is None or self.proc.poll() is not None
            self.spawn()
            if fresh:                                # its first render (page code, connections) before a user's
                self.warm_view({"ticker": "M", "tab": "income_statement", "default": True, "period": "Annual"})
        except Exception as e:
            log(f"worker: keep warm failed {type(e).__name__}: {str(e)[:120]}")
        finally:
            self.lock.release()

    def stop_if_idle(self) -> None:
        """Never mid-render: stopping a busy worker killed the render a user waited for (2026-11-20: during a long
        load the freshness check stopped it every 30 s, so requests failed with 503)."""
        if self.lock.acquire(blocking=False):
            try:
                self.stop()
            finally:
                self.lock.release()


WORKER = RenderWorker()
# A pool of warm page processes (News, the pages run per choice, Calendar panels). A user's requests always go to the
# same one (their kept sessions live there), so users on different processes never wait for each other.
# BIP_LEAN (default): ONE copy of the app's code, started on first use and stopped after BIP_IDLE_STOP_S idle; no
# read-ahead process, no warm-ups at start, no prebuilt variants. The old pool (2 page processes + read-ahead + warm
# render worker resident) used 1.9-3.9 GB with no users (2026-12-06).
LEAN = os.environ.get("BIP_LEAN", "1") == "1"
IDLE_STOP_S = int(os.environ.get("BIP_IDLE_STOP_S", "0"))   # 0 = never: a cold start costs 12-15 s on 1 CPU (measured)
PAGE_WORKERS = [RenderWorker("newsworker") for _ in range(1 if LEAN else max(1, int(os.environ.get("BIP_PAGE_WORKERS", "2"))))]


# Read-ahead runs in its own page process(es), never in one that answers users: a click never waits behind it.
if LEAN:                                             # one copy of the app's code: renders go to the page worker
    WORKER = PAGE_WORKERS[0]
AHEAD_WORKERS = [] if LEAN else [RenderWorker("newsworker") for _ in range(max(1, int(os.environ.get("BIP_AHEAD_WORKERS", "1"))))]
AHEAD: list = []                                     # newest first: the view a user is looking at now goes first
AHEAD_CV = threading.Condition()
AHEAD_SEEN: dict = {}
AHEAD_MAX_OPTIONS = 25                               # longer lists are company pickers (answered from prebuilt files)
# typed inputs read ahead on opening: a Company Filings search loads the filing's metrics once (3.4 s over the VPN),
# then each term is one query (0.28 s); searching once ahead loads them for any term the user types
# Screening opened: each Key Devs category on its own (the page's default timeframe), the most common first choice
# (its events query takes 1.6-2 s over the VPN the first time)
KD_CATEGORIES = ["Earnings", "Guidance", "Press Release", "M&A Activity", "Capital Raising", "Governance", "Capital Returns",
                 "Store Operations", "General News", "Legal", "Credit/Ratings", "Impairments", "Restatements",
                 "Proxy/Governance", "Auditor Changes", "Bankruptcy", "Debt Default", "Risk Factors", "Investor Activism",
                 "Investor / Institutional Ownership", "Trading/Listing", "Other Events"]
AHEAD_PROBES = {"company_filings": [("cf_search_input_0", "Revenue")],
                "screening": [[["set", "scr_screen_for_radio", "Key Devs"], ["click", "scr_pal_keydevs"],
                               ["set", "scr_kd_categories", [c]], ["click", "FormSubmitter:scr_keydevs_form-Add Criteria"],
                               ["click", "scr_keydevs_show"]] for c in KD_CATEGORIES]}


def choices_of(blocks: list, skip: frozenset = frozenset()):
    """(key, option) for every select box of a view with a short option list, nearest to its current value first
    (the year before this one before older ones), current value and the keys in `skip` excluded."""
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        opts = b.get("options") or []
        if b.get("t") == "widget" and b.get("kind") == "selectbox" and not b.get("disabled") and not b.get("form") \
                and 1 < len(opts) <= AHEAD_MAX_OPTIONS and b.get("key") not in skip:
            at = opts.index(b["value"]) if b.get("value") in opts else 0
            for o in sorted((o for o in opts if o != b.get("value")), key=lambda o: abs(opts.index(o) - at)):
                yield b["key"], o
        for k in ("cols", "tabs"):
            for sub in b.get(k) or []:
                yield from choices_of(sub, skip)
        yield from choices_of(b.get("blocks"), skip)


def read_ahead(page: str, q: dict, doc: dict) -> None:
    """A user just reached a view (opened a page, or made a choice on it): queue each likely next choice from there
    (choices_of; after a choice, only the select boxes it did not set) to run once in the read-ahead process, so its
    database reads are in the shared cache before the user clicks. Once per view per QCACHE_TTL_S. Off when LEAN."""
    if LEAN:
        return
    actions = q.get("actions") or []
    tag = json.dumps([page, q.get("qp") or {}, actions], sort_keys=True)
    if not doc or time.time() - AHEAD_SEEN.get(tag, 0) < QCACHE_TTL_S:
        return
    AHEAD_SEEN[tag] = time.time()
    while len(AHEAD_SEEN) > 20000:
        AHEAD_SEEN.pop(next(iter(AHEAD_SEEN)))
    probes = [] if actions else AHEAD_PROBES.get(page, [])
    base = {"kind": "speculate", "page": page, "qp": q.get("qp") or {}, "user": q.get("user") or ""}
    jobs = [{**base, "actions": p, "key": None, "value": None} if isinstance(p, list)       # a whole action sequence
            else {**base, "actions": actions, "key": p[0], "value": p[1]} for p in probes]
    jobs += [{**base, "actions": actions, "key": key, "value": value}
             for key, value in choices_of(doc.get("blocks"), frozenset(a[1] for a in actions if len(a) > 1))]
    start_read_ahead()
    with AHEAD_CV:
        at = next((i for i, j in enumerate(AHEAD) if j.get("kind") != "prefetch_user"), len(AHEAD))
        AHEAD[at:at] = jobs                          # after arriving users' prefetches, before older read-ahead
        del AHEAD[3000:]
        AHEAD_CV.notify_all()


def start_read_ahead() -> None:
    with AHEAD_CV:
        if not getattr(start_read_ahead, "started", False):
            start_read_ahead.started = True
            for w in AHEAD_WORKERS:
                threading.Thread(target=read_ahead_loop, args=(w,), name="read-ahead", daemon=True).start()


def read_ahead_loop(w: RenderWorker) -> None:
    while True:
        with AHEAD_CV:
            while not AHEAD:
                AHEAD_CV.wait()
            job = AHEAD.pop(0)
        w.warm(job)


# pages still run by the page runner, warmed in each page process at start (Screening, Earnings Calls, Company
# Filings and Home are BIP-next's own now: warming their page runs only spent CPU and RAM)
PAGE_WARM = ({}, *({"kind": "page", "page": pg} for pg in ("forecasting", "market_size_forecasting")))


WANTED: dict[str, float] = {}                       # LEAN: ticker -> when a user last opened it with stale files


TICKER_STATE: dict = {}                              # tk -> (folder version, mtime, database times), its stale tabs


def ticker_state(tk: str) -> dict:
    """LEAN: the tabs of one company whose files are older than the database (or than this code). Asked by the API
    each time Market Data shows the company (every 10-30 s); a stale one is queued for the builder at once, so a
    company nobody opens costs nothing after a data change."""
    now = LAST_TIMES[1] or source_times()
    folder = PUB / "v1" / "md" / tk
    try:                                             # same folder version, same files, same database times: same answer
        key = (os.path.realpath(folder), folder.stat().st_mtime_ns, json.dumps(now, sort_keys=True, default=str))
    except OSError:
        key = None
    if key is None or TICKER_STATE.get(tk, (None,))[0] != key:
        TICKER_STATE[tk] = (key, [tab for tab in TABS if view_files(tk, tab) and not is_current(tk, tab, now)])
    stale = TICKER_STATE[tk][1]
    if stale:
        WANTED[tk] = time.time()
    return {"stale": stale}


def stop_idle_workers() -> None:
    """LEAN: a worker unused for IDLE_STOP_S is stopped (never mid-request), so a server with no users holds only
    nginx, the API, this engine and the search-copy keeper."""
    while True:
        time.sleep(30)
        for w in [WORKER, *PAGE_WORKERS]:
            if IDLE_STOP_S and w.proc is not None and w.proc.poll() is None and time.time() - w.used > IDLE_STOP_S:
                log(f"{w.cmd}: idle {int(time.time() - w.used)} s, stopping (BIP_IDLE_STOP_S={IDLE_STOP_S})")
                w.stop_if_idle()


def idle_worker() -> RenderWorker:
    """For requests with no session to continue (shared News, a Calendar event panel): an idle page process."""
    return next((w for w in PAGE_WORKERS if not w.lock.locked()), PAGE_WORKERS[0])


STICKY: "dict[tuple, RenderWorker]" = {}          # (user, page) -> the process their open of that page ran in


HOME: "dict[str, tuple]" = {}                       # user -> (their page process, last seen)
HOME_LOCK = threading.Lock()


def worker_for(q: dict) -> RenderWorker:
    """The user's page process (their sessions live there). A user seen for the first time (or after 30 idle minutes)
    goes to the process with the fewest users active in the last 10 minutes: a burst of arrivals is spread evenly
    (hashing emails put 18 of 50 load-test users on one process)."""
    user = str(q.get("user") or "")
    w = STICKY.get((user, q.get("page", "")))
    if w is not None:                                 # their session of this page lives there (opened while their usual one was busy)
        return w
    if not user:
        return PAGE_WORKERS[0]
    now = time.time()
    with HOME_LOCK:
        home = HOME.get(user)
        if home is None or now - home[1] > 1800 or home[0].recycling:
            active = [h[0] for h in HOME.values() if now - h[1] < 600]
            ready = [x for x in PAGE_WORKERS if not x.recycling] or PAGE_WORKERS
            home = (min(ready, key=lambda x: (active.count(x), x.lock.locked())), now)
        HOME[user] = (home[0], now)
        if len(HOME) > 5000:
            for k in [k for k, h in HOME.items() if now - h[1] > 1800]:
                HOME.pop(k, None)
        return home[0]


WRITES_OFF = ("Saving is turned off on this BIP test server (BIP_WRITES=0): nothing was changed. "
              "Use the classic app to save, or ask an admin to turn writes on.")
WRITE_SQL = re.compile(r"^\s*(insert|update|delete|replace|create|drop|alter|truncate|rename|grant|revoke)\b", re.I)


def read_only_database(allow_writes: bool = False) -> None:
    """This process replays users' clicks on the pages, so a page's own write (Save Criteria, Save as Watchlist,
    alert settings) would reach the database under no user's name. Every statement goes through PyMySQL's
    Cursor.execute (SQLAlchemy engines, ORM sessions, raw connections alike): a write is refused there, and each
    query is counted and timed for the request's log line. (A SQLAlchemy engine-level listener did the same but put
    the reads off their one-round-trip path: 0.74 s -> 3.0 s per Screening step, measured 2026-11-21.)"""
    import pymysql.cursors as pc
    if getattr(pc.Cursor.execute, "_bip", False):
        return
    if not allow_writes:                              # Add Files writes to Azure Blob and Data Lake storage: refused the same way
        def refuse(*_a, **_k):
            raise PermissionError(WRITES_OFF)
        writers = {"azure.storage.blob": {"BlobClient": ("upload_blob", "delete_blob", "set_blob_metadata", "start_copy_from_url"),
                                          "ContainerClient": ("upload_blob", "delete_blob", "delete_blobs", "delete_container")},
                   "azure.storage.filedatalake": {
                       "DataLakeFileClient": ("create_file", "upload_data", "append_data", "flush_data", "delete_file", "rename_file"),
                       "DataLakeDirectoryClient": ("create_directory", "delete_directory", "rename_directory", "create_file",
                                                   "create_sub_directory", "delete_sub_directory"),
                       "FileSystemClient": ("create_directory", "delete_directory", "create_file", "delete_file",
                                            "delete_file_system", "create_file_system")}}
        for module_name, classes in writers.items():
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                continue
            for class_name, names in classes.items():
                for name in names:
                    if hasattr(getattr(module, class_name), name):
                        setattr(getattr(module, class_name), name, refuse)
    real_execute, real_many = pc.Cursor.execute, pc.Cursor.executemany
    existing: set = set()

    def tables_now() -> set:
        if not existing:                              # once per process: the schema's tables
            with db_conn() as c, c.cursor() as cur:
                real_execute(cur, "SELECT LOWER(table_name) FROM information_schema.tables WHERE table_schema=%s", [os.environ["DB_NAME"]])
                existing.update(r[0] for r in cur.fetchall())
        return existing

    def execute(self, query, args=None):
        text_q = query.decode() if isinstance(query, (bytes, bytearray)) else str(query)
        ensure = re.match(r"\s*create\s+table\s+if\s+not\s+exists\s+`?(\w+)`?", text_q, re.I)
        if ensure and ensure.group(1).lower() in tables_now():
            return 0                                  # the pages' "make sure the table exists": it does, nothing sent
        if WRITE_SQL.match(text_q) and not allow_writes:
            DB_USE["refused"] = DB_USE.get("refused", 0) + 1
            log(f"read-only: refused {' '.join(text_q.split())[:140]}")
            raise PermissionError(WRITES_OFF)
        t0 = time.perf_counter()
        try:
            return real_execute(self, query, args)
        except Exception:
            DB_USE["failed"] = DB_USE.get("failed", 0) + 1
            raise
        finally:
            DB_USE["n"] += 1
            DB_USE["ms"] += (time.perf_counter() - t0) * 1000

    def executemany(self, query, args):
        if WRITE_SQL.match(str(query)) and not allow_writes:
            raise PermissionError(WRITES_OFF)
        return real_many(self, query, args)
    import pymysql.connections as pconn
    real_connect = pconn.Connection.connect

    def connect(self, *a, **k):                       # a page that could not reach MySQL shows its empty state
        try:
            return real_connect(self, *a, **k)
        except Exception:
            DB_USE["failed"] = DB_USE.get("failed", 0) + 1
            raise
    pconn.Connection.connect = connect
    execute._bip = True
    pc.Cursor.execute, pc.Cursor.executemany = execute, executemany


DB_USE = {"n": 0, "ms": 0.0, "hits": 0, "shared": 0, "misses": 0, "dropped": 0}
QCACHE_TTL_S = int(os.environ.get("BIP_QCACHE_TTL_S", "1800"))
QCACHE_MAX = int(os.environ.get("BIP_QCACHE_MAX", "600"))
# by size too: 48 news reads of ~2.5 MB each held ~175 MB in the page worker (2026-12-10); a shared-file hit costs <4 ms
QCACHE_BYTES = int(os.environ.get("BIP_QCACHE_MB", "16")) * 2**20


STATE_DIR = Path(os.environ.get("BIP_STATE_DIR") or HERE.parent / ".local" / "state")
SHARED_CACHE = Path(os.environ.get("BIP_SHARED_CACHE") or STATE_DIR / "read_cache.sqlite")
SHARED_MAX_BYTES = 16 * 2**20
SHARED_CAP_BYTES = int(os.environ.get("BIP_SHARED_MB", "64")) * 2**20   # whole file: oldest reads go first (was 123 MB in 20 min)
USER_MARK = "\x00user\x00"
USER_NOW = [""]                                       # the user the page process is answering right now
MEM_CACHE: list = []                                  # this page process's in-memory read cache (for trim_memory)
QUERY_REAL: list = []                                 # the app's own read, before query_cache wrapped it
# lean: the one worker also renders Market Data, so it runs larger; a replacement is a 5-15 s cold start for its users
PAGE_SOFT_MB = int(os.environ.get("BIP_PAGE_SOFT_MB", "700" if LEAN else "450"))      # above this after a request: drop what can go
PAGE_RECYCLE_MB = int(os.environ.get("BIP_PAGE_RECYCLE_MB", "1000" if LEAN else "500"))  # still above: a fresh process replaces it


def child_rss_mb(pid: int) -> int:
    """Resident memory of a process now, MB (Linux /proc; a Mac: ps)."""
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    try:
        return int(subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout or 0) // 1024
    except ValueError:
        return 0


def trim_memory() -> None:
    """Page process, after answering, when over PAGE_SOFT_MB: keep only the two most recent page sessions (older
    users replay theirs from the shared cache in ~0.1 s), empty the in-memory read cache (the shared one keeps every
    result), collect garbage and give freed memory back to the system where it can (Linux malloc_trim)."""
    import gc
    sys.path.insert(0, str(HERE / "pages"))
    import generic
    if generic.SESSIONS:
        while len(generic.SESSIONS) > 2:
            generic.SESSIONS.popitem(last=False)
    for c in MEM_CACHE:
        c.clear()
    gc.collect()
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass
SHARED_TTL_S = int(os.environ.get("BIP_SHARED_TTL_S", "21600"))   # backstop only: a table change invalidates within WATCH_S


class SharedReads:
    """The page processes' read cache, shared: a result one process read from MySQL answers the same read in every
    other process (each had its own memory cache, so the same data was fetched again per process, ~0.25 s per query
    over the VPN). A SQLite file on local disk: key = the query and its parameters, the tables it reads, `born` = when
    the read STARTED, the rows (pickled). A table change seen by any process's watcher is recorded in `moves`; an entry
    is valid only if it was read after the last recorded change of every table it reads (and within SHARED_TTL_S)."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.lock = path, threading.Lock()
        try:
            self.open()
        except sqlite3.DatabaseError:
            self.reset()

    def reset(self) -> None:
        """A damaged file (a torn copy, a crash mid-write): it is only a cache, so it starts again empty."""
        log(f"shared read cache: {self.path} damaged; starting it again empty")
        with contextlib.suppress(Exception):
            self.c.close()
        for end in ("", "-wal", "-shm"):
            Path(str(self.path) + end).unlink(missing_ok=True)
        self.open()

    def open(self) -> None:
        self.c = sqlite3.connect(str(self.path), timeout=5, isolation_level=None, check_same_thread=False)
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=OFF")
        self.c.execute("CREATE TABLE IF NOT EXISTS qc (key TEXT PRIMARY KEY, tables TEXT, born REAL, rows BLOB)")
        self.c.execute("CREATE TABLE IF NOT EXISTS moves (tbl TEXT PRIMARY KEY, at REAL)")
        self.c.execute("CREATE TABLE IF NOT EXISTS user_reads (sql TEXT, params TEXT, PRIMARY KEY (sql, params))")

    @staticmethod
    def name(key: tuple) -> str:
        return hashlib.sha1("\x00".join(key).encode()).hexdigest()

    def get(self, key: tuple, tables: set):
        import pickle
        with self.lock:
            try:
                row = self.c.execute("SELECT born, rows FROM qc WHERE key = ?", (self.name(key),)).fetchone()
                if not row or time.time() - row[0] > SHARED_TTL_S:
                    return None
                last = self.c.execute(f"SELECT MAX(at) FROM moves WHERE tbl IN ({','.join('?' * len(tables))})",
                                      sorted(tables)).fetchone()[0]
            except sqlite3.DatabaseError:
                self.reset()
                return None
        return pickle.loads(row[1]) if last is None or row[0] > last else None

    def put(self, key: tuple, tables: set, born: float, rows: list) -> int:
        """Store a read; returns its pickled size. Over SHARED_CAP_BYTES the oldest reads go, down to 3/4 of it."""
        import pickle
        blob = pickle.dumps(rows, protocol=5)
        if len(blob) > SHARED_MAX_BYTES:
            return len(blob)
        with self.lock:
            try:
                self.c.execute("INSERT OR REPLACE INTO qc (key, tables, born, rows) VALUES (?, ?, ?, ?)",
                               (self.name(key), ",".join(sorted(tables)), born, blob))
                if (self.c.execute("SELECT SUM(length(rows)) FROM qc").fetchone()[0] or 0) > SHARED_CAP_BYTES:
                    self.c.execute("DELETE FROM qc WHERE key IN (SELECT key FROM (SELECT key, SUM(length(rows)) OVER "
                                   "(ORDER BY born DESC) AS kept FROM qc) WHERE kept > ?)", (SHARED_CAP_BYTES * 3 // 4,))
            except sqlite3.DatabaseError:
                self.reset()
        return len(blob)

    def remember_user_read(self, query: str, params: dict, user: str) -> None:
        """A read that carries the signed-in user's email: kept as a template (the email replaced by USER_MARK), so a
        user's reads can be made the moment they arrive (prefetch_user)."""
        marked = {k: (USER_MARK if isinstance(v, str) and v.lower() == user else v) for k, v in params.items()}
        if USER_MARK in marked.values():
            with self.lock:
                self.c.execute("INSERT OR IGNORE INTO user_reads (sql, params) VALUES (?, ?)",
                               (query, json.dumps(marked, sort_keys=True, default=str)))

    def user_reads(self) -> list:
        with self.lock:
            return self.c.execute("SELECT sql, params FROM user_reads LIMIT 100").fetchall()

    def moved(self, tables: set) -> None:
        now = time.time()
        with self.lock:
            try:
                self.c.executemany("INSERT INTO moves (tbl, at) VALUES (?, ?) ON CONFLICT(tbl) DO UPDATE SET at = MAX(at, excluded.at)",
                                   [(t, now) for t in tables])
                self.c.execute("DELETE FROM qc WHERE born < ?", (now - SHARED_TTL_S,))
            except sqlite3.DatabaseError:
                self.reset()


# Tables a loader writes all day (filing metrics moved every 30 s on 2026-12-08): their cached reads are dropped at most
# once per this many seconds, the page's own st.cache_data(ttl=300) on its filings reads. Otherwise the Filings page's
# per-company query (0.5-3 s) was never cached.
LOADED_ALL_DAY = {"coreiq_filing_metrics_v5": 300}


def query_cache(serve: bool = True) -> None:
    """Page processes: an identical read (db_manager.execute_query_readonly, the pages' read path) is answered from
    memory, then from the cache shared by every page process (SharedReads), until a table it reads changes. A watcher
    reads every table's UPDATE_TIME once per WATCH_S (one query), drops this process's results that read a moved
    table and records the move for the shared cache; QCACHE_TTL_S is the backstop. Reads go through the page's raising
    read, so an empty answer is kept and a failure (which the page's read turns into []) never is. serve=False (the builder of prebuilt views): every read goes to MySQL
    and is written to the shared cache for the page processes; nothing is answered from a cache."""
    from collections import OrderedDict
    from core.database import db_manager
    real = db_manager.execute_query_readonly
    QUERY_REAL[:] = [real]
    cache: "OrderedDict[tuple, tuple]" = OrderedDict()
    MEM_CACHE.append(cache)
    lock, seen, released = threading.Lock(), {}, {}
    shared = SharedReads(SHARED_CACHE)
    if not serve:
        def fill(query, params=None, *a, **k):
            tables = {t.lower() for t in re.findall(r"(?:FROM|JOIN)\s+`?(\w+)`?", str(query), re.I)}
            born = time.time()
            rows = real(query, params, *a, **k)
            if rows and tables and not a and not k:
                try:
                    shared.put((str(query), json.dumps(params or {}, sort_keys=True, default=str)), tables, born, rows)
                except Exception:
                    pass
            return rows
        db_manager.execute_query_readonly = fill
        return

    def watch():
        while True:
            time.sleep(WATCH_S)
            try:
                with db_conn() as c, c.cursor() as cur:
                    cur.execute("SET SESSION information_schema_stats_expiry = 0")
                    cur.execute("SELECT table_name, update_time FROM information_schema.tables WHERE table_schema=%s",
                                [os.environ["DB_NAME"]])
                    now = {r[0].lower(): str(r[1]) for r in cur.fetchall()}
                moved = {t for t, v in now.items() if t in seen and seen[t] != v}
                hold = {t for t in moved if time.time() - released.get(t, 0) < LOADED_ALL_DAY.get(t, 0)}
                moved -= hold                         # kept unseen: acted on once its wait is over
                released.update({t: time.time() for t in moved})
                seen.update({t: v for t, v in now.items() if t not in hold})
                if moved:
                    shared.moved(moved)
                    with lock:
                        gone = [k for k, e in cache.items() if e[1] & moved]
                        for k in gone:
                            cache.pop(k, None)
                    DB_USE["dropped"] += len(gone)
                    log(f"query cache: {sorted(moved)} moved; {len(gone)} cached results dropped")
            except Exception as e:
                log(f"query cache: watch failed {type(e).__name__}: {str(e)[:120]}")
    threading.Thread(target=watch, name="query-cache-watch", daemon=True).start()

    def cached(query, params=None, *a, **k):
        tables = {t.lower() for t in re.findall(r"(?:FROM|JOIN)\s+`?(\w+)`?", str(query), re.I)}
        if not tables or a or k:
            return real(query, params, *a, **k)
        key = (str(query), json.dumps(params or {}, sort_keys=True, default=str))
        with lock:
            hit = cache.get(key)
            if hit and time.time() - hit[0] < QCACHE_TTL_S:
                cache.move_to_end(key)
                DB_USE["hits"] += 1
                return [dict(r) for r in hit[2]]          # each row its own dict (a deep copy of 30k rows took 1.5 s)
        try:
            rows = shared.get(key, tables)
        except Exception:
            rows = None
        if rows is not None:                              # not copied into memory: the shared file answers again in ms
            DB_USE["shared"] = DB_USE.get("shared", 0) + 1
            return [dict(r) for r in rows]
        born = time.time()                                # before the read: a change during it invalidates it
        try:
            # the page's raising read: an empty answer is kept like any other, a failure is never kept
            rows = db_manager.execute_query_readonly_raising(query, params)
        except Exception as e:
            from utils.server_logger import log_structured_error
            log_structured_error(e, page="database", component="DatabaseManager.execute_query_readonly",
                                 operation="readonly_query")
            return []
        DB_USE["misses"] += 1
        if USER_NOW[0] and isinstance(params, dict):
            try:
                shared.remember_user_read(str(query), params, USER_NOW[0])
            except Exception:
                pass
        try:
            size = shared.put(key, tables, born, rows)
        except Exception:
            size = 0
        with lock:
            cache[key] = (born, tables, rows, size)
            while len(cache) > 1 and (len(cache) > QCACHE_MAX or sum(e[3] for e in cache.values()) > QCACHE_BYTES):
                cache.popitem(last=False)
        return [dict(r) for r in rows]
    db_manager.execute_query_readonly = cached


MIRROR_STATE = STATE_DIR / "news_mirror.json"
TRANSCRIPT_DIR = STATE_DIR / "transcripts"            # transcript PDFs and keyword exports the workers write
FILINGS_DIR = STATE_DIR / "filings"                    # filings as served (cleaned SEC HTML, PDFs)


def mirror_loop() -> None:
    """Child (`engine.py mirror`): the one owner of the page's local copy of the news and transcript tables
    (data/news_mirror.py: SQLite with full-text indexes on titles and transcript words), so News and transcript
    keyword search answer from local indexes instead of scanning 9.5 GB in MySQL. Streamlit's main.py starts it in its
    app process; BIP-next has several page processes, so it runs once here (reads only from MySQL; the copy is a local
    file) and the page processes read the file (follow_mirror). Every WATCH_S: sync the tables that moved, then write
    the copy's state for the readers."""
    os.chdir(APP_DIR)
    sys.path.insert(0, str(APP_DIR))
    read_only_database()
    from data import news_mirror as nm
    if not str(nm._snapshot_path() or "").startswith("/home/"):
        nm._maybe_snapshot = lambda c: None       # the working copy is on persistent disk here: no gzip snapshot
    from mirror_state import follow_file
    follow_file(nm, create=True)
    restore = nm._restore_snapshot

    def checked_restore() -> bool:
        """The app's restore, then SQLite's quick_check: a damaged snapshot (a deploy's two containers writing it at
        once) became a copy that failed every pass, forever (2026-12-08). Damaged: copy and snapshot go, and the
        copy is made again from MySQL."""
        work = nm._path()
        try:
            if not restore():
                return False
            with contextlib.closing(sqlite3.connect(work)) as c:
                ok = c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        except (gzip.BadGzipFile, EOFError, zlib.error, sqlite3.DatabaseError):   # a torn snapshot
            forget_copy(work + ".restore")
            ok = False
        if not ok:
            log("news mirror: the restored snapshot is damaged; copying from MySQL instead")
            forget_copy(work, nm._snapshot_path())
        return ok
    nm._restore_snapshot = checked_restore
    nm._write_snapshot = lambda: write_snapshot(nm)
    gen: dict[str, int] = {}
    for k in [*nm.TABLES, "companies"]:          # the copy took new or corrected rows: readers clear what they cached
        nm.on_change(f"bip-{k}", {k}, lambda k=k: gen.__setitem__(k, gen.get(k, 0) + 1))
    tables = [t["source"] for t in nm.TABLES.values()] + [nm.COMPANIES["source"]]
    seen, last = source_times(tables), None
    nm.start_background_copy()

    def learn_folds(state: dict):
        """Every non-ASCII character the transcripts use, its MySQL LIKE fold (like_folds: asked once per character),
        and the ids of the transcripts holding a character that equals an ASCII letter, digit or space for MySQL
        (é, ø, a no-break space): only those can match a plain phrase without containing it as written. Written with
        the copy state it describes (max_id, gen), so readers trust it only while the copy is that one."""
        per: dict = {}
        for rid, text in nm._conn().execute(f"SELECT id, transcript_text FROM {nm.TABLES['tx']['source']}"):
            found = set(NON_ASCII.findall(text or ""))
            if found:
                per[rid] = found
        folds = like_folds(set().union(*per.values()) if per else set())
        ids = sorted(rid for rid, cs in per.items() if any(folds[ch] != "\x00" for ch in cs))
        tmp = temp_for(TX_FOLDING)
        tmp.write_text(json.dumps({"max_id": state.get("max_id"), "gen": state.get("gen"), "ids": ids}))
        os.replace(tmp, TX_FOLDING)
        log(f"news mirror: {len(folds)} characters' LIKE folds known; {len(ids)} transcripts hold one that folds to ASCII")
    folds_for = None
    while True:
        time.sleep(WATCH_S)
        if not os.path.exists(nm._path()):          # still restoring (to a temp name) or not begun: opening it here
            continue                                 # would make an empty file the restore then replaces under us
        try:
            now = source_times(tables)
            moved, seen = moved_tables(seen, now), now
            if moved:
                nm.sync(moved)
            c = nm._conn()
            st = {k: {f: nm._get_state(c, f"{k}:{f}") for f in ("complete", "verify", "max_id")} | {"gen": gen.get(k, 0)}
                  for k in nm.TABLES}
            st["companies"] = {"complete": nm._get_state(c, "companies:complete"), "gen": gen.get("companies", 0)}
            with nm._STATE_LOCK:
                st["covered"], st["partial_ok"] = dict(nm._COVERED), dict(nm._PARTIAL_OK)
            tx_now = (st["tx"]["max_id"], st["tx"]["gen"])
            if not LEAN and st["tx"]["complete"] == "1" and tx_now != folds_for:   # lean: the app's trigram index answers phrases
                folds_for = tx_now                   # once per copy state (new or re-fetched transcripts move it)
                threading.Thread(target=learn_folds, args=(dict(st["tx"]),), name="like-folds", daemon=True).start()
            if st != last:
                tmp = temp_for(MIRROR_STATE)
                tmp.write_text(json.dumps(st))
                os.replace(tmp, MIRROR_STATE)
                log(f"news mirror: {json.dumps({k: v for k, v in st.items() if k in nm.TABLES})} covered={st['covered']}")
                last = st
        except sqlite3.DatabaseError as e:
            if not any(w in str(e) for w in ("malformed", "not a database")):   # "no such table": a copy just begun
                log(f"news mirror: pass failed {type(e).__name__}: {str(e)[:160]}")
                continue
            log(f"news mirror: the copy is damaged ({e}); deleting it and starting again")
            forget_copy(nm._path())
            os._exit(3)                              # the engine restarts this process; it restores or copies anew
        except Exception as e:
            log(f"news mirror: pass failed {type(e).__name__}: {str(e)[:160]}")


# "revenue", 10,000 transcripts: 810-830 MB measured (the app's window search holds ~420 MB of windows); it ran in
# the app worker before, which then stayed at ~1.1 GB
EXPORT_PEAK_MB = int(os.environ.get("BIP_EXPORT_PEAK_MB", "850"))
EXPORT_RSS_KILL_MB = int(os.environ.get("BIP_EXPORT_RSS_KILL_MB", "1100"))
EXPORT_LOCKS: dict = {}
EXPORT_RUNNING = [0]


def child_error(stderr: str) -> str:
    """A child's error without Streamlit's bare-mode warnings (they filled the 300 characters a failure kept)."""
    lines = [x for x in stderr.splitlines() if x.strip() and "ScriptRunContext" not in x and "MemoryCacheStorage" not in x]
    return " | ".join(lines[-4:])[-400:]


def export_csv(q: dict) -> dict | None:
    """An Earnings Calls CSV (every matching passage) in its own short-lived process, never in the page worker: a
    "revenue" export held it 15-28 s and every user's page waited behind it. Kept per choice and transcript copy
    state, so asking again (or clicking CSV after the search that started it, api/ec.py: q["ahead"]) sends a file.
    One build per choice at a time; a build started ahead never queues behind another export."""
    tx = (json.loads(MIRROR_STATE.read_text()) if MIRROR_STATE.exists() else {}).get("tx") or {}
    choice = {k: q.get(k) for k in ("keyword", "company", "year", "quarter", "wl", *(("user",) if q.get("wl") else ()))}
    key = hashlib.sha1(json.dumps([choice, tx.get("max_id"), tx.get("gen"), tx.get("complete")], sort_keys=True,
                                  default=str).encode()).hexdigest()[:24]
    out, meta = TRANSCRIPT_DIR / f"ec_{key}.csv.gz", TRANSCRIPT_DIR / f"ec_{key}.json"
    lock = EXPORT_LOCKS.setdefault(key, threading.Lock())
    if q.get("ahead") and (lock.locked() or EXPORT_RUNNING[0]):
        return None
    with lock:
        if not q.get("wl") and out.exists() and meta.exists():   # a watchlist's companies may change: built each time
            os.utime(out)
            return json.loads(meta.read_text())
        TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
        EXPORT_RUNNING[0] += 1
        t0 = time.time()
        try:
            proc = page_process([sys.executable, str(HERE / "engine.py"), "ecexport"], f"csv {q.get('keyword')!r}",
                                stdin=json.dumps({k: v for k, v in q.items() if k != "ahead"} | {"file": str(out)}),
                                ceiling=EXPORT_RSS_KILL_MB, slot=False, reserve=EXPORT_PEAK_MB)
        except RamBusy as e:
            log(f"transcripts: export not started: {e}")
            return None
        finally:
            EXPORT_RUNNING[0] -= 1
        line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
        log(f"transcripts: export {q.get('company')} {q.get('keyword')!r}{' (ahead)' if q.get('ahead') else ''} in "
            f"{time.time() - t0:.2f}s: {line[7:200] if line else 'failed: ' + child_error(proc.stderr)}")
        if not line:
            return None
        doc = json.loads(line[7:])
        tmp = temp_for(meta)
        tmp.write_text(json.dumps(doc))
        os.replace(tmp, meta)
    for old in sorted(TRANSCRIPT_DIR.glob("ec_*.csv.gz"), key=lambda f: f.stat().st_mtime)[:-100]:   # newest 100 kept
        old.unlink(missing_ok=True)
        old.with_name(old.name.replace(".csv.gz", ".json")).unlink(missing_ok=True)
    return doc


def forget_copy(*paths) -> None:
    for path in filter(None, paths):
        for end in ("", "-wal", "-shm", "-journal"):
            Path(str(path) + end).unlink(missing_ok=True)


def write_snapshot(nm) -> None:
    """news_mirror._write_snapshot with a temporary name of this container's own: the app's fixed `<snapshot>.tmp`
    on the shared /home let a deploy's old and new container write one file at once."""
    import gzip
    import shutil
    work, snap = nm._path(), nm._snapshot_path()
    if not snap or not work:
        return
    started = time.time()
    local_tmp, snap_tmp = work + ".snap", str(temp_for(Path(snap)))
    try:
        with contextlib.closing(sqlite3.connect(work)) as src, contextlib.closing(sqlite3.connect(local_tmp)) as dst:
            src.backup(dst)
        with open(local_tmp, "rb") as fin, gzip.open(snap_tmp, "wb", compresslevel=1) as fout:
            shutil.copyfileobj(fin, fout, 16 * 1024 * 1024)
        os.replace(snap_tmp, snap)
    finally:
        forget_copy(local_tmp)
        Path(snap_tmp).unlink(missing_ok=True)
    log(f"news mirror: snapshot written in {time.time() - started:.0f}s")


def follow_mirror(seen: dict) -> None:
    from mirror_state import follow                 # shared with the API (api/app_code.py)
    follow(seen)


NON_ASCII = re.compile(r"[^\x00-\x7f]")
LIKE_FOLDS_FILE = STATE_DIR / "like_folds.json"
TX_FOLDING = STATE_DIR / "tx_folding.json"
TX_FOLDING_SEEN: dict = {}
MIRROR_SEEN: dict = {}
LIKE_FOLDS: dict = {}
LIKE_FOLDS_LOCK = threading.Lock()


def like_folds(chars) -> dict:
    """What MySQL's LIKE makes of each non-ASCII text character when the pattern is plain ASCII. LIKE compares one
    character at a time under the column's collation (utf8mb4_0900_ai_ci): a text character matches a pattern
    character when their collation weights are equal (é = e, ø = o, a no-break space = space); nothing expands and
    nothing is skipped ("™" is not "tm", "ß" is not "ss", a soft hyphen blocks a match: checked on the STG database
    2026-11-21). So each character maps to the ASCII letter, digit or space with its weight, or to "\x00" (none).
    Weights come from MySQL itself (WEIGHT_STRING), once per character, kept in memory and in LIKE_FOLDS_FILE."""
    with LIKE_FOLDS_LOCK:
        if not LIKE_FOLDS and LIKE_FOLDS_FILE.exists():
            try:
                LIKE_FOLDS.update(json.loads(LIKE_FOLDS_FILE.read_text()))
            except ValueError:
                pass
        missing = sorted(set(chars) - set(LIKE_FOLDS))
        if missing:
            from core.database import db_manager
            plain = list("abcdefghijklmnopqrstuvwxyz0123456789 ")
            todo, weights = plain + missing, {}
            for n in range(0, len(todo), 150):
                part = todo[n:n + 150]
                cols = ", ".join(f"HEX(WEIGHT_STRING(CAST(:c{i} AS CHAR CHARACTER SET utf8mb4) COLLATE utf8mb4_0900_ai_ci)) AS w{i}"
                                 for i in range(len(part)))
                row = db_manager.execute_query_readonly_raising(f"SELECT {cols}", {f"c{i}": ch for i, ch in enumerate(part)})[0]
                weights.update({ch: row[f"w{i}"] for i, ch in enumerate(part)})
            by_weight = {weights[ch]: ch for ch in plain}
            LIKE_FOLDS.update({ch: by_weight.get(weights[ch], "\x00") for ch in missing})
            tmp = temp_for(LIKE_FOLDS_FILE)
            tmp.write_text(json.dumps(LIKE_FOLDS))
            os.replace(tmp, LIKE_FOLDS_FILE)
        return {ch: LIKE_FOLDS[ch] for ch in chars}


def phrase_search() -> None:
    """Page processes: transcript keyword search for phrases from the local copy, in under a second.

    The page's news_mirror.transcript_like_ids answers one word from the word index but sends a phrase ("store
    closures") to MySQL's LIKE scan (12 s here). And the page only ever shows the newest `cap` (500) matches, newest
    first (EarningsCallRepository._like_page_from_word_index). So for a phrase of plain words:
      1. candidates = the transcripts containing every one of its words (the page's own lookups, each exactly
         LIKE '%word%'): every phrase match contains every word;
      2. the page's own metadata query orders the candidates with the user's filters (companies, year, quarter, page);
      3. candidates are checked newest first for the whole phrase as MySQL's LIKE compares it, until there are as
         many matches as the page shows (its first 15; "load more" continues the same scan; `cap` for a list):
         SQLite instr(lower(text)) (C code) for plain matches; MySQL's own per-character weights (like_folds) for a
         text with non-ASCII characters;
      4. the page's own query runs on those matches, so it returns exactly what it would from the full match list.
    Anything else (one word, punctuation, a non-ASCII phrase) takes the page's own path unchanged."""
    from data import news_mirror as nm
    from data.repository import EarningsCallRepository as repo
    if getattr(repo._like_page_from_word_index, "_bip", False):
        return
    one, page = nm.transcript_like_ids, repo._like_page_from_word_index
    pinned = threading.local()                      # this search's candidate / match ids, handed to the page's query

    def like_ids(keyword):
        got = getattr(pinned, "ids", None)
        return got[1] if got is not None and got[0] == keyword else one(keyword)
    nm.transcript_like_ids = like_ids

    def words_docs():
        """The page's own vocabulary list in memory (it loads it on its first word search: 1.4-2 s)."""
        if nm._VOCAB["terms"] is None:
            nm._VOCAB["terms"] = [r[0] for r in nm._conn().execute("SELECT term FROM tx_vocab")]

    def folding_ids():
        """The transcripts holding a character MySQL folds to ASCII (written by the copy's owner), or None when that
        list does not describe the copy this process reads (then every candidate's text is checked)."""
        try:
            m = TX_FOLDING.stat().st_mtime_ns
            if TX_FOLDING_SEEN.get("m") != m:
                d = json.loads(TX_FOLDING.read_text())
                TX_FOLDING_SEEN.update(m=m, ids=set(d["ids"]), state=(d.get("max_id"), d.get("gen")))
        except (OSError, ValueError, KeyError):
            return None
        tx = (MIRROR_SEEN.get("st") or {}).get("tx") or {}
        return TX_FOLDING_SEEN["ids"] if TX_FOLDING_SEEN.get("state") == (tx.get("max_id"), tx.get("gen")) else None

    def pattern_of(needle: str):
        """LIKE '%needle%' as MySQL compares it, one character at a time: each ASCII character of the needle matches
        itself in either case and every text character MySQL gives the same weight (like_folds)."""
        folds = like_folds(LIKE_FOLDS.keys())
        same: dict = {}
        for ch, f in folds.items():
            if f != "\x00":
                same.setdefault(f, []).append(ch)
        return re.compile("".join("[" + re.escape(c + c.upper() + "".join(same.get(c, []))) + "]" for c in needle))

    def phrase_matches(raw: str, ids: list) -> set:
        """The ids whose text matches LIKE '%raw%' exactly as MySQL decides it."""
        c, src, needle = nm._conn(), nm.TABLES["tx"]["source"], raw.lower()
        marks = ", ".join("?" * len(ids))
        rows = c.execute(f"SELECT id, instr(lower(transcript_text), ?) > 0 FROM {src} WHERE id IN ({marks})",
                         [needle, *ids]).fetchall()                # plain ASCII matches, in SQLite's C code
        found = {rid for rid, hit in rows if hit}
        folding = folding_ids()
        rest = [rid for rid, hit in rows if not hit and (folding is None or rid in folding)]
        if rest:
            texts = c.execute(f"SELECT id, transcript_text FROM {src} WHERE id IN ({', '.join('?' * len(rest))})", rest).fetchall()
            like_folds(set().union(*(set(NON_ASCII.findall(t or "")) for _, t in texts)))   # any character not asked yet
            pat = pattern_of(needle)
            found |= {rid for rid, t in texts if pat.search(t or "")}      # a match through a folded character
        return found

    scans: "dict[tuple, dict]" = {}                # a search's candidates in page order and how far they are checked

    def phrase_page(keyword, scoped_tickers, year, q, limit, offset, cap=500, after=None):
        raw = (keyword or "").strip()
        words = nm.normalize(raw).split(" ")
        if len(words) < 2 or not raw.isascii() or not all(w.isalnum() for w in words) or not nm.ready("tx"):
            return page(keyword, scoped_tickers, year, q, limit, offset, cap=cap, after=after)
        tx = (MIRROR_SEEN.get("st") or {}).get("tx") or {}
        key = (raw.lower(), tuple(sorted(scoped_tickers or ())), year, q, tuple(after) if after else None,
               tx.get("max_id"), tx.get("gen"))
        # the page shows the newest matches: `cap` when it asks for a list, else the rows up to this page's end
        need = cap if limit is None else min(cap, (offset or 0) + limit)
        try:
            scan = scans.get(key)
            if scan is None:
                words_docs()                         # the vocabulary in memory: each word below is ~20 ms
                found = [one(w) for w in dict.fromkeys(words)]
                if any(f is None for f in found):
                    return page(keyword, scoped_tickers, year, q, limit, offset, cap=cap, after=after)
                candidates = sorted(set(found[0]).intersection(*found[1:]))
                pinned.ids = (keyword, candidates)
                ordered = page(keyword, scoped_tickers, year, q, None, 0, cap=max(1, len(candidates)), after=after)
                pinned.ids = None
                if ordered is None:
                    return page(keyword, scoped_tickers, year, q, limit, offset, cap=cap, after=after)
                scan = scans[key] = {"ids": [int(r["id"]) for r in ordered], "pos": 0, "keep": []}
                while len(scans) > 64:
                    scans.pop(next(iter(scans)))
            step = 100
            while len(scan["keep"]) < need and scan["pos"] < len(scan["ids"]):     # newest first, until enough
                part = scan["ids"][scan["pos"]:scan["pos"] + step]
                hit = phrase_matches(raw, part)
                scan["keep"] += [i for i in part if i in hit]
                scan["pos"] += len(part)
                step = min(step * 2, 1600)
            pinned.ids = (keyword, scan["keep"][:cap])
            return page(keyword, scoped_tickers, year, q, limit, offset, cap=cap, after=after)
        finally:
            pinned.ids = None
    phrase_page._bip = True
    repo._like_page_from_word_index = staticmethod(phrase_page)
    threading.Thread(target=lambda: nm.ready("tx") and words_docs(), name="tx-vocab", daemon=True).start()


def page_caches() -> None:
    """Page processes: the page's own materialized caches (utils/materialize.py: the Key Devs and People universes,
    segment caches ...) on, kept current by the page's own freshness watcher (utils/freshness.py), as in Streamlit.
    Without them Key Devs / People "Show Results" took 60-67 s (measured 2026-11-21). The page processes share one
    cache folder, so a rebuild runs in one of them at a time (a lock file per cache): the others wait for it, find the
    disk copy matching the database again and only clear their in-memory copy."""
    import fcntl
    os.environ["PAGE_MATERIALIZE"] = "1"
    from utils import freshness, materialize as mat
    if getattr(freshness._rebuild_one, "_bip", False):
        return
    one = freshness._rebuild_one

    held: set = set()                             # names this process holds the lock for (a rebuild then writes)

    def rebuild(name, why):
        with open(os.path.join(mat._cache_dir(), f"{name}.rebuild.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            held.add(name)
            try:
                rebuild_held(name, why)
            finally:
                held.discard(name)

    def rebuild_held(name, why):
        with freshness._REG_LOCK:
            entry = freshness._REGISTRY.get(name)
        meta = mat.read_meta(name)
        if entry and meta and meta.get("signature") == mat._live_signature(entry["sources"], fresh=True):
            if entry["clear"] is not None:
                entry["clear"]()                        # another page process rebuilt it a moment ago
            with freshness._REG_LOCK:
                freshness._QUEUED.discard(name)
                freshness._AGAIN.discard(name)
            return
        one(name, why)
    rebuild._bip = True
    freshness._rebuild_one = rebuild
    write = mat.write_materialized

    def write_locked(name, *a, **k):              # its temp file name is fixed: one writer at a time across processes
        if name in held:
            return write(name, *a, **k)
        with open(os.path.join(mat._cache_dir(), f"{name}.rebuild.lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return write(name, *a, **k)
    mat.write_materialized = write_locked
    freshness.start()


STORE_QUIET_S = int(os.environ.get("BIP_STORE_QUIET_S", "120"))   # rebuild once a changed table has been quiet this long


def store_loop() -> None:
    """Keep BIP-next's native datasets (publisher/store.py) as new as the database: every WATCH_S read the source
    tables' UPDATE_TIME; a dataset whose tables changed is marked updating (the screens say so) and rebuilt in a
    short-lived child once its tables have been quiet STORE_QUIET_S (a load moves a table every few seconds), then
    swapped in atomically. The previous version is served until then: never an empty or half-built screen."""
    import store
    sets = {"keydevs": store.KEYDEV_TABLES, "people": store.PEOPLE_TABLES, "companies": store.COMPANY_TABLES}
    state_file = store.STORE / "state.json"
    seen: dict = {}
    while True:
        for name, tables in sets.items():
            try:
                stamp = {t: v["t"] for t, v in sorted(source_times(tables).items())}
                state = json.loads(state_file.read_text()) if state_file.exists() else {}
                mine = state.get(name) or {}
                if store.current(name) is not None and mine.get("stamp") == stamp:
                    continue
                if seen.get(name, (None,))[0] != stamp:
                    seen[name] = (stamp, time.time())
                if store.current(name) is not None:
                    if not mine.get("updating"):
                        mine["updating"] = True
                        state[name] = mine
                        write_json(state_file, state)
                    if time.time() - seen[name][1] < STORE_QUIET_S:
                        continue
                t0 = time.time()
                proc = page_process([sys.executable, str(HERE / "engine.py"), "store", name], f"store {name}", 1500,
                                    reserve=STORE_PEAK_MB.get(name, 1000))
                line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
                if line:
                    state = json.loads(state_file.read_text()) if state_file.exists() else {}
                    state[name] = {"stamp": stamp, "built_at": t0, "updating": False, **json.loads(line[7:])}
                    write_json(state_file, state)
                    log(f"store: {name} rebuilt in {time.time() - t0:.0f}s {line[7:200]}")
                    try:
                        store.snapshot(name)
                    except OSError as e:
                        log(f"store: {name} not copied to /home: {e}")
                else:
                    log(f"store: {name} build failed: {proc.stderr[-300:]}")
            except Exception as e:
                log(f"store: {name} check failed {type(e).__name__}: {str(e)[:160]}")
        time.sleep(WATCH_S)


def write_json(path: Path, obj) -> None:
    tmp = temp_for(path)
    tmp.write_text(json.dumps(obj, default=str))
    os.replace(tmp, path)


def keep_mirror() -> None:
    """Engine: keep the mirror owner running (restarted 30 s after it exits; stopped with the engine)."""
    import atexit
    while True:
        proc = subprocess.Popen([sys.executable, str(HERE / "engine.py"), "mirror"], stdin=subprocess.DEVNULL,
                                preexec_fn=niceness(10))
        atexit.register(proc.terminate)
        proc.wait()
        log(f"news mirror: process exited ({proc.returncode}); restarting in 30 s")
        time.sleep(30)


def watchlists(user: str, wid=None) -> list[dict] | dict:
    """The pages' own watchlist list (data/watchlist_service.get_user_watchlists), each with its label as both pages
    show it; with `wid`, that watchlist's Calendar match scope (calendar.py _watchlist_rows_to_filter_scope over its
    companies), so the browser filters events by exactly the page's rule. Only the user's own list is answered."""
    from data.watchlist_service import get_user_watchlists, get_watchlist_companies
    lists = get_user_watchlists(user) if user else []
    if wid is None:
        return [{"id": w["id"], "name": w["name"], "label": f"{w['name']} ({w.get('company_count', 0)} companies)"} for w in lists]
    if not any(w["id"] == wid for w in lists):
        return {}
    from calendar_data import page
    rows = get_watchlist_companies(wid)
    sc = page()["_watchlist_rows_to_filter_scope"](rows)
    return {"id": wid, "companies": len(rows), "tickers": sorted(sc["ticker_variants"]),
            "pairs": sorted(f"{v}\u0001{n}" for v, n in sc["ticker_name_pairs"]), "named": sc["has_named_members"]}


PREFETCH = None


def prefetch_user(user: str) -> None:
    """Make the reads every page makes for a user (the templates page processes recorded: their watchlists, role,
    page access) for this user now, several at once, through the page's own read path: the results land in the shared
    cache before their first page asks. Returns at once; the reads run in this process's threads."""
    global PREFETCH
    from concurrent.futures import ThreadPoolExecutor
    from core.database import db_manager
    if not user:
        return
    if PREFETCH is None:
        PREFETCH = ThreadPoolExecutor(max_workers=8, thread_name_prefix="prefetch")
    for query, params in SharedReads(SHARED_CACHE).user_reads():
        p = {k: (user if v == USER_MARK else v) for k, v in json.loads(params).items()}
        PREFETCH.submit(db_manager.execute_query_readonly, query, p)


def news_worker_loop() -> None:
    """Child: one JSON choice per line -> `DOC <json>` (publisher/pages/news.py, the page itself) or `FAIL`."""
    # the app's own pool warm-up: 3 + 3 connections opened together at start. A new connection costs a TLS handshake
    # and 6 setup round trips (~1.4 s over the VPN); pages that query in parallel paid it mid-click
    os.environ.setdefault("DB_POOL_PREWARM", "1")
    boot_page_env(allow_writes=os.environ.get("BIP_WRITES") == "1")   # the user's own pages: writes only if turned on
    query_cache()
    sys.path.insert(0, str(HERE / "pages"))
    from news import news_view
    from calendar_data import detail
    from generic import page_view, speculate
    if not LEAN:                                     # lean: the app's own trigram index (news_mirror.transcript_search)
        phrase_search()
    page_caches()
    import filings
    import transcripts                                 # Earnings Calls' / Filings' company lists, ready before a visit
    threading.Thread(target=lambda: (transcripts.companies(), filings.companies()), name="lists-warm", daemon=True).start()
    runners: dict = {}
    for line in sys.stdin:
        t0, cpu0 = time.time(), cpu_now()
        DB_USE.update(n=0, ms=0.0, hits=0, shared=0, misses=0)
        follow_mirror(MIRROR_SEEN)
        try:
            q = json.loads(line)
            if "out" in q and "stamp" in q:                # lean: a Market Data render (the renderer's protocol)
                render_request(q, runners)
                continue
            USER_NOW[0] = str(q.get("user") or "").lower()
            if q.get("kind") == "prefetch_user":           # a user just arrived: their own reads, in the background
                prefetch_user(USER_NOW[0])
                USER_NOW[0] = ""
                print("DOC {}", flush=True)
                continue
            if q.get("kind") == "speculate":               # read ahead for a likely next choice (engine.read_ahead)
                speculate(q["page"], q, q.get("key"), q.get("value"))
                log(f"read-ahead: {q['page']} {q.get('qp')} {q.get('key') or q.get('actions')}={q.get('value')} in {time.time() - t0:.2f}s "
                    f"db={DB_USE['n']} queries {DB_USE['ms']:.0f}ms")
                print("DOC {}", flush=True)
                continue
            if q.get("kind") == "watchlists":              # the user's watchlists, as News and the Calendar list them
                print("DOC " + json.dumps(watchlists(q.get("user") or "", q.get("id"))), flush=True)
                continue
            if q.get("kind") == "filings":                 # Company Filings: the app's filing functions, no page run
                import filings
                FILINGS_DIR.mkdir(parents=True, exist_ok=True)
                doc = filings.call(q, str(FILINGS_DIR))
                log(f"filings: {q.get('op')} {q.get('ticker', '')} {q.get('year', '')} {q.get('doc', '')} {q.get('keyword') or ''} in "
                    f"{time.time() - t0:.2f}s cpu={cpu_now() - cpu0:.2f}s pid={os.getpid()} db={DB_USE['n']} queries")
                print("DOC " + json.dumps(doc, default=str), flush=True)
                continue
            if q.get("kind") == "transcripts":             # Earnings Calls: the app's transcript functions, no page run
                import transcripts
                TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
                doc = transcripts.call(q, str(TRANSCRIPT_DIR))
                log(f"transcripts: {q.get('op')} {q.get('ticker') or q.get('company') or ''} {q.get('keyword') or ''} in "
                    f"{time.time() - t0:.2f}s cpu={cpu_now() - cpu0:.2f}s pid={os.getpid()} db={DB_USE['n']} queries")
                print("DOC " + json.dumps(doc, default=str), flush=True)
                continue
            if q.get("kind") == "calendar_detail":         # the Calendar's event panel, same warm page process
                print("DOC " + json.dumps(detail(q["event"]), default=str), flush=True)
                continue
            if q.get("kind") == "page":                    # any page, run per choice (publisher/pages/generic.py)
                doc = page_view(q["page"], q, PUB)
                acts = doc['q'].get('actions') or []
                log(f"page: {q['page']} {doc['q'].get('qp')} actions={len(acts)} last={json.dumps(acts[-1:])[:120]} in {time.time() - t0:.2f}s"
                    f" cpu={cpu_now() - cpu0:.2f}s pid={os.getpid()} db={DB_USE['n']} queries {DB_USE['ms']:.0f}ms"
                    f" cache={DB_USE['hits']} hits/{DB_USE['shared']} shared/{DB_USE['misses']} misses {usage()}")
                print("DOC " + json.dumps(doc, default=str), flush=True)
                continue
            doc = news_view(q)
            log(f"news: {doc['q']} in {time.time() - t0:.2f}s cpu={cpu_now() - cpu0:.2f}s pid={os.getpid()} db={DB_USE['n']} queries"
                f" {DB_USE['ms']:.0f}ms cache={DB_USE['hits']} hits/{DB_USE['shared']} shared/{DB_USE['misses']} misses {usage()}")
            print("DOC " + json.dumps(doc, default=str), flush=True)
        except Exception as e:
            log(f"news: failed {type(e).__name__}: {str(e)[:300]}")
            print("FAIL", flush=True)
        finally:                                     # after every answer (news searches grew it to 718 MB untrimmed)
            if child_rss_mb(os.getpid()) > PAGE_SOFT_MB:
                trim_memory()


def calls_batch(tickers: list[str]) -> dict:
    """Child: Earnings Calls' calls files ({ticker: the worker's "calls" answer}) and the landing call's PDF, built off the
    app worker. Built in the worker, each took it 4-6 s here (20 queries over the VPN) and every click meanwhile waited
    (Live Transcript 0.03 s steps answered in 0.84-3.5 s, 2026-12-10)."""
    boot_page_env()
    query_cache()
    sys.path.insert(0, str(HERE / "pages"))
    import transcripts
    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for t in tickers:
        if rss_mb() > RSS_CAP_MB:
            break
        try:
            doc = transcripts.call({"op": "calls", "ticker": t}, str(TRANSCRIPT_DIR))
            land = doc.get("landing")
            if land and not land["transcript"].get("non_sec"):
                transcripts.call({"op": "pdf", "ticker": t, "year": land["year"], "quarter": land["quarter"]}, str(TRANSCRIPT_DIR))
            out[t] = doc
        except Exception as e:
            log(f"calls batch: {t} failed {type(e).__name__}: {str(e)[:200]}")
    return out


def render_sec(q: dict, out: Path, tables: list[str]) -> bool:
    """Additional Data (default or a Start/End/Sort change): a one-shot page process with the SEC preloads on,
    settled like the page's own poll; it renders beside a publish (a user is waiting) under the SEC RAM ceiling.
    Stamped before and checked after, like every render."""
    with SEC_LOCK:
        if out.exists() and fresh_as(out, source_times(tables)):     # a request just before this one made it
            return True
        return render_sec_once(q, out, tables)


def render_sec_once(q: dict, out: Path, tables: list[str]) -> bool:
    watch = sorted(set(tables) | set(HEADER_DEPS))
    before = source_times(watch)
    line = json.dumps({"q": q, "out": str(out), "stamp": {t: v for t, v in before.items() if t in tables}}) + "\n"
    proc = page_process([sys.executable, str(HERE / "engine.py"), "worker", "sec"], f"on-demand {q['ticker']} {q['tab']} (SEC)",
                        SEC_RSS_KILL_MB, stdin=line, slot=False, reserve=SEC_PEAK_MB)
    ok = any(x.startswith("DONE ok") for x in proc.stdout.splitlines())
    if ok:
        recheck_if_moved(q["ticker"].upper(), out, before, watch)
    return ok


def recheck_if_moved(tk: str, out: Path, before: dict, watch: list[str]) -> None:
    """After an on-demand render: if its tables moved meanwhile, it is still as new as the request (what Streamlit
    shows at that moment), so the waiting user gets it; it is listed for the next freshness check (<= WATCH_S),
    which removes it as older than the database, the title block too when its tables moved. Re-rendering until the
    data held still never ended during a long load (2026-11-20: three tries per request, 180 s, then a 503)."""
    moved = moved_tables(before, source_times(watch))
    if not moved:
        return
    paths = {str(out.relative_to(PUB))}
    if set(moved) & set(HEADER_DEPS):
        paths.add(f"v1/md/{tk}/header.json.gz")
    update_manifest(lambda mm: mm.__setitem__("recheck", sorted(set(mm.get("recheck") or []) | paths)))
    log(f"worker: data moved while rendering {out.relative_to(PUB)} ({', '.join(moved)}); served, removed at the next check")


def worker_loop(sec: bool = False) -> None:
    """Child: read one JSON request per line, render it, write the file, answer `DONE ok|fail <rss_mb>`.
    sec=True: the SEC preloads stay on (Additional Data), one request, settled like the page's poll."""
    if not sec:
        os.environ.setdefault("DB_POOL_PREWARM", "1")   # its connections open at start, not during a user's render
    boot_page_env(sec)
    from render import PageRunner
    # Caches stay warm between requests on purpose: the parent stops this process whenever any source table moves,
    # so nothing cached here can be older than the data. Two tickers kept open (switching back is one page run).
    runners: dict[str, PageRunner] = {}
    for line in sys.stdin:
        try:
            s = json.loads(line)
            q, t0 = s["q"], time.time()
            tk = q["ticker"].upper()
            if tk not in runners:
                if len(runners) >= 2:
                    runners.pop(next(iter(runners)))
                runners[tk] = PageRunner(tk)
            v = settled_view(runners[tk], q["tab"], period=q.get("period"), units=q.get("units"), sort=q.get("sort"),
                             start=q.get("start"), end=q.get("end"), currency=q.get("currency"),
                             conversion=q.get("conversion"), asof_mode=q.get("asof_mode"), asof=q.get("asof"))
            doc = view_doc(v, v["controls"].get("period_type_select_shared", {}).get("value"), s["stamp"])
            if not q.get("default"):
                doc["variant"] = {k: q.get(k) for k in VARIANT_KEYS[1:]}
            ok = write_render(tk, Path(s["out"]), doc, v.get("excel"),
                              {"ticker": tk, "h": v["header"], "badges": v.get("badges") or {}} if v.get("header") else None)
            log(f"worker: {tk} {q['tab']} rendered in {time.time() - t0:.1f}s {usage()}")
            print(f"DONE {'ok' if ok else 'empty'} {rss_mb()}", flush=True)
        except Exception as e:
            log(f"worker: render failed {type(e).__name__}: {str(e)[:300]}")
            print(f"DONE fail {rss_mb()}", flush=True)


def write_render(tk: str, out: Path, doc: dict, excel: dict | None, header: dict | None) -> bool:
    """An on-demand render's files. A variant (v1/var) is written as is. A company's served files (its default view, its
    header) go in through a new version, never replaced in place: on the /home share (SMB) a file that nginx or the API
    holds open is left "delete pending" by an in-place replace, listed but unreadable, and every later rebuild of the
    company failed on it (live 2026-12-08: M, JWN). A header equal to the served one is not written at all."""
    live = PUB / "v1" / "md" / tk
    new_header = header is not None and read_gz(live / "header.json.gz") != header
    served = out.parent == live
    if not served and not new_header:
        return write_view(out, doc, excel)
    with company_version(tk) as ver:
        ok = write_view(ver / out.name if served else out, doc, excel)
        if ok and new_header:
            write_gz(ver / "header.json.gz", header)
    return ok


RENDER_STAMP: dict = {}                              # the data times this page worker last rendered Market Data at


def render_request(s: dict, runners: dict) -> None:
    """One Market Data view rendered to its file, then `DONE ok|empty|fail <rss>` (as worker_loop). In the shared page
    worker the render reads the database directly: no read cache and no materialized cache, so the file holds what
    the database held at its stamp (the process itself is restarted first when data moved since it started)."""
    from render import PageRunner
    from core.database import db_manager
    import streamlit as st
    t0 = time.time()
    saved_read, saved_mat = db_manager.execute_query_readonly, os.environ.get("PAGE_MATERIALIZE")
    try:                                          # every outcome answers DONE: the engine waits for exactly that line
        if stale_against(RENDER_STAMP, s["stamp"]) or not RENDER_STAMP:   # data moved since this process last rendered:
            st.cache_data.clear()                 # its page caches go (milliseconds; a restart cost 5-15 s), and the
            runners.clear()                       # open page sessions, so nothing older than the stamp is reused
        RENDER_STAMP.update(s["stamp"])
        if QUERY_REAL:
            db_manager.execute_query_readonly = QUERY_REAL[0]
        os.environ["PAGE_MATERIALIZE"] = "0"
        q = s["q"]
        tk = q["ticker"].upper()
        if tk not in runners:
            if len(runners) >= 2:
                runners.pop(next(iter(runners)))
            runners[tk] = PageRunner(tk)
        v = settled_view(runners[tk], q["tab"], period=q.get("period"), units=q.get("units"), sort=q.get("sort"),
                         start=q.get("start"), end=q.get("end"), currency=q.get("currency"),
                         conversion=q.get("conversion"), asof_mode=q.get("asof_mode"), asof=q.get("asof"))
        doc = view_doc(v, v["controls"].get("period_type_select_shared", {}).get("value"), s["stamp"])
        if not q.get("default"):
            doc["variant"] = {k: q.get(k) for k in VARIANT_KEYS[1:]}
        ok = write_render(tk, Path(s["out"]), doc, v.get("excel"),
                          {"ticker": tk, "h": v["header"], "badges": v.get("badges") or {}} if v.get("header") else None)
        log(f"worker: {tk} {q['tab']} rendered in {time.time() - t0:.1f}s (shared page worker) {usage()}")
        print(f"DONE {'ok' if ok else 'empty'} {rss_mb()}", flush=True)
    except Exception as e:
        log(f"worker: render failed {type(e).__name__}: {str(e)[:300]}")
        print(f"DONE fail {rss_mb()}", flush=True)
    finally:
        db_manager.execute_query_readonly = saved_read
        if saved_mat is None:
            os.environ.pop("PAGE_MATERIALIZE", None)
        else:
            os.environ["PAGE_MATERIALIZE"] = saved_mat


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # keep-alive: the API reuses one connection per thread (no TIME_WAIT pile-up)

    def log_message(self, *a):
        pass

    def send(self, code: int, obj):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/ticker-state/"):
            tk = self.path.rsplit("/", 1)[-1]
            self.send(200, ticker_state(tk) if re.fullmatch(r"[A-Za-z0-9.\-]{1,15}", tk) else {"stale": []})
            return
        if self.path.startswith("/status"):
            with LOCK:
                state = dict(STATE)
            self.send(200, {**state, "free_mb": free_mb(), "rss_mb": rss_mb(), "rebuild_queued": bool(manifest().get("rebuild")),
                            "census": census(), "worker": "warm" if WORKER.proc and WORKER.proc.poll() is None else "stopped"})
            return
        self.send(404, {"error": "not found"})

    def do_POST(self):
        """Answer {"file": <path under the publish dir>} once the view (and its .xlsx) is on disk; the API sends the
        file itself (ETag, 304). Rendered first when missing: default views after a data change, variants."""
        if self.path.startswith("/page"):
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            acts = q.get("actions") or []
            if len(acts) == 1 and acts[0][0] == "set" and acts[0][1] == COMPANY_KEYS.get(q.get("page")):
                q = {**q, "qp": {"ticker": str(acts[0][2])}, "actions": []}
            qp = q.get("qp") or {}
            variant = page_variant(q.get("page", ""), q.get("actions") or []) if q.get("page") in PAGE_DEPS else None
            f = page_file(q["page"], str(qp.get("ticker", "")), variant) if variant is not None and set(qp) <= {"ticker"} \
                and re.fullmatch(r"[A-Za-z0-9.\-]{0,15}", str(qp.get("ticker", ""))) else None
            doc = read_gz(f) if f is not None and f.exists() else None
            if doc:                                   # the prebuilt opening view; marked when a table moved since
                doc["updating"] = page_stale(q["page"], doc.get("built_at", 0), manifest())
                doc["prebuilt"] = True
                self.send(200, doc)
                read_ahead(q["page"], q, doc)
                # the user's next action continues a warm session of this view, prepared in their page process as
                # soon as it is free (the latest view they opened replaces one still waiting)
                worker_for(q).warm_latest({**q, "kind": "page"})
                return
            w, warm = worker_for(q), q.pop("warm", False)
            if warm and w.lock.locked():               # a background warm-up never waits in front of a click, and never
                self.send(409, {"error": "busy"})      # takes another user's process (a burst of arrivals measured
                return                                 # 4.2 -> 5.3 s p50 when it did)
            if not q.get("actions") and not warm:      # a user opening a page: no session to continue yet
                STICKY.pop((str(q.get("user") or ""), q.get("page", "")), None)
                w = worker_for(q)
                if w.lock.locked() and w.warming:      # their process is warming another view: an idle one, and their
                    w = next((x for x in PAGE_WORKERS if not x.lock.locked()), w)      # next actions follow it there
                    STICKY[(str(q.get("user") or ""), q.get("page", ""))] = w
                    while len(STICKY) > 2000:
                        STICKY.pop(next(iter(STICKY)))
            doc = w.ask({**q, "kind": "page"})
            self.send(200, doc) if doc else self.send(503, {"error": "The page could not be prepared. Please try again."})
            if doc and not warm and not doc.get("redirect"):
                read_ahead(q.get("page", ""), q, doc)
            return
        if self.path.startswith("/filings"):          # Company Filings (publisher/pages/filings.py)
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            doc = idle_worker().ask({**q, "kind": "filings"})
            self.send(200, doc) if doc is not None else self.send(503, {"error": "The filing could not be prepared."})
            return
        if self.path.startswith("/calls-batch"):      # background calls files: a low-priority child, never the app worker
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            try:
                proc = page_process([sys.executable, str(HERE / "engine.py"), "callsbatch"], "calls batch",
                                    stdin=json.dumps([str(t) for t in q.get("tickers") or []][:100]))
            except RamBusy as e:
                self.send(503, {"error": str(e)})
                return
            line = next((x for x in proc.stdout.splitlines() if x.startswith("RESULT ")), None)
            self.send(200, json.loads(line[7:])) if line else self.send(502, {"error": proc.stderr[-300:]})
            return
        if self.path.startswith("/transcripts"):      # Earnings Calls (publisher/pages/transcripts.py)
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            doc = export_csv(q) if q.get("op") == "export" else idle_worker().ask({**q, "kind": "transcripts"})
            self.send(200, doc) if doc is not None else self.send(503, {"error": "Earnings calls could not be prepared."})
            return
        if self.path.startswith("/calendar-detail"):
            doc = idle_worker().ask({"kind": "calendar_detail",
                            "event": json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")})
            self.send(200, doc) if doc else self.send(503, {"error": "The event details could not be prepared."})
            return
        if self.path.startswith("/warm-view"):        # a user is looking at a company's tab (its filter base file)
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            tk, tab = str(q.get("ticker", "")).upper(), q.get("tab")
            if re.fullmatch(r"[A-Z0-9.\-]{1,15}", tk) and tab in TABS and tab not in SEC_TABS:
                WORKER.warm_view({"ticker": tk, "tab": tab, "default": True,
                                  "period": {"annual": "Annual", "quarterly": "Quarterly"}.get(q.get("period"))})
            self.send(200, {})
            return
        if self.path.startswith("/prefetch-user"):    # a user arrived: their reads, made by the read-ahead process
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            if q.get("user"):
                with AHEAD_CV:
                    AHEAD.insert(0, {"kind": "prefetch_user", "user": q["user"]})
                    AHEAD_CV.notify_all()
                start_read_ahead()
            self.send(200, {})
            return
        if self.path.startswith("/watchlists"):
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            w = worker_for(q)
            if q.get("warm") and w.lock.locked():
                self.send(409, {"error": "busy"})
                return
            doc = w.ask({"kind": "watchlists", "user": q.get("user"), "id": q.get("id")})
            if doc is None:
                self.send(503, {"error": "Watchlists are not available."})
            elif q.get("id") is None:
                self.send(200, {"watchlists": doc})
            else:                                     # one watchlist's scope; {} = not one of this user's
                self.send(200, doc) if doc else self.send(404, {"error": "unknown watchlist"})
            return
        if self.path.startswith("/news"):
            q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
            doc = (worker_for(q) if q.get("user") else idle_worker()).ask(q)      # shared News: no session, any process
            self.send(200, doc) if doc else self.send(503, {"error": "The news page could not be prepared. Please try again."})
            return
        if not self.path.startswith("/render"):
            self.send(404, {"error": "not found"})
            return
        q = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
        tk, tab = str(q.get("ticker", "")).upper(), q.get("tab")
        if not re.fullmatch(r"[A-Z0-9.\-]{1,15}", tk) or tab not in TABS:
            self.send(400, {"error": "bad ticker or tab"})
            return
        if q.get("default"):               # a default view missing (first request after a data change): render, keep as file
            out = PUB / "v1" / "md" / tk / f"{tab}.{period_slug(q.get('period'))}.json.gz"
        else:
            q = canonical({**q, "ticker": tk}, tk, tab)
            out = VAR / tk / tab / f"{variant_key(q)}.json.gz"
        need = not out.exists() or header_missing(out)
        try:
            if need and tab in SEC_TABS:
                render_sec({**q, "ticker": tk}, out, DEPS[tab])
            elif need:
                WORKER.render({**q, "ticker": tk}, out, DEPS[tab])
        except RamBusy as e:
            log(f"on-demand refused: {e}")
            self.send(503, {"error": "The server is short of memory right now, so this view cannot be prepared. "
                                     "Please try again in a minute."})
            return
        if out.exists():
            self.send(200, {"file": str(out.relative_to(PUB))})
        else:
            self.send(502, {"error": "render failed"})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["values", "serve", "publish", "batch", "companies", "worker", "newsworker", "stale", "fx",
                                    "calendar", "pagebatch", "mirror", "store", "filingsprefetch", "ecexport", "ranges", "callsbatch"])
    ap.add_argument("arg", nargs="?")
    ap.add_argument("--tickers")
    ap.add_argument("--tabs")
    ap.add_argument("--port", type=int, default=int(os.environ.get("BIP_ENGINE_PORT", "8001")))
    a = ap.parse_args()
    if a.cmd == "batch":
        spec = json.loads(Path(a.arg).read_text())
        r = run_batch(spec["tickers"], spec["tabs"], spec["stamp"], spec.get("sec", False))
        print("RESULT " + json.dumps(r), flush=True)
        os._exit(0)          # files are on disk: do not wait for the page's background SEC preload threads (RAM, CPU)
    elif a.cmd == "companies":
        print("RESULT " + json.dumps(company_list()), flush=True)
    elif a.cmd == "fx":
        print("RESULT " + json.dumps(fx_pass()), flush=True)
        os._exit(0)
    elif a.cmd == "calendar":
        print("RESULT " + json.dumps(calendar_pass()), flush=True)
        os._exit(0)
    elif a.cmd == "filingsprefetch":                 # landing filings to the local cache, then exit (lean builder)
        print("RESULT " + json.dumps(filings_prefetch(json.loads(sys.stdin.read()))), flush=True)
        os._exit(0)
    elif a.cmd == "ecexport":                        # one Earnings Calls CSV (export_csv), then exit
        boot_page_env()
        import transcripts
        print("RESULT " + json.dumps(transcripts.call({**json.loads(sys.stdin.read()), "op": "export"}, str(TRANSCRIPT_DIR)),
                                     default=str), flush=True)
        os._exit(0)
    elif a.cmd == "callsbatch":                      # calls files off the app worker (calls_batch), then exit
        print("RESULT " + json.dumps(calls_batch(json.loads(sys.stdin.read())), default=str), flush=True)
        os._exit(0)
    elif a.cmd == "ranges":                          # Range variants as files (run_ranges), then exit
        print("RESULT " + json.dumps(render_ranges(json.loads(sys.stdin.read()))), flush=True)
        os._exit(0)
    elif a.cmd == "pagebatch":
        print("RESULT " + json.dumps(page_batch(json.loads(sys.stdin.read()))), flush=True)
        os._exit(0)
    elif a.cmd == "values":                          # one Companies criterion's values, by the app's own pipeline
        boot_page_env()
        import store
        print("RESULT " + json.dumps(store.criterion_values(json.loads(sys.stdin.read())), default=str), flush=True)
        os._exit(0)
    elif a.cmd == "store":                           # build one native dataset (publisher/store.py), then exit
        boot_page_env()
        import store
        print("RESULT " + json.dumps({"keydevs": store.build_keydevs, "people": store.build_people,
                                              "companies": store.build_companies}[a.arg](), default=str), flush=True)
        os._exit(0)
    elif a.cmd == "mirror":
        mirror_loop()
    elif a.cmd == "newsworker":
        news_worker_loop()
        sys.stdout.flush()
        os._exit(0)
    elif a.cmd == "worker":
        worker_loop(sec=a.arg == "sec")
        sys.stdout.flush()
        os._exit(0)          # same: the page's background threads would keep this process (and its RAM) alive
    elif a.cmd == "publish":
        tabs = a.tabs.split(",") if a.tabs else TABS
        publish(a.tickers.split(",") if a.tickers else None, tabs)
    elif a.cmd == "stale":
        s = stale_files()
        print(json.dumps(s, indent=1))
        sys.exit(1 if s else 0)
    else:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        import shutil
        for d in (PUB / "v1" / "var").glob("*"):     # variants rendered by other code (or the old flat layout)
            if d.name != CODE:
                shutil.rmtree(d, ignore_errors=True)
                log(f"removed variants of other code: {d.name}")
        threading.Thread(target=freshness_loop, name="freshness", daemon=True).start()
        threading.Thread(target=builder_loop, name="builder", daemon=True).start()
        if os.environ.get("NEWS_MIRROR", "1") != "0":
            threading.Thread(target=keep_mirror, name="news-mirror", daemon=True).start()
        threading.Thread(target=store_loop, name="store", daemon=True).start()
        def warm(w):                                 # every page process: no 12-17 s cold start for a first user
            for q in PAGE_WARM:
                w.ask(q)
            import store                             # Screening is native: the page itself shows only while People's
            if w is PAGE_WORKERS[0] and store.current("people") is None:   # dataset is first built (Screening.tsx)
                steps = [["click", "scr_pal_people"], ["set", "scr_pp_roles", ["CEO"]],   # warmed: 80 s, +120 MB (2026-12-10)
                         ["click", "FormSubmitter:scr_people_form-Add Criteria"], ["click", "scr_people_show_btn"]]
                w.warm({"kind": "page", "page": "screening", "qp": {}, "actions": [["set", "scr_screen_for_radio", "People"], *steps]})
        def warm_render():                           # Market Data's on-demand renders (the Excel of a filter choice)
            with WORKER.lock:
                WORKER.spawn()
        if LEAN:                                     # ONE warm copy of the app's code, ready before the first click
            threading.Thread(target=warm, args=(PAGE_WORKERS[0],), name="page-warm", daemon=True).start()
            threading.Thread(target=stop_idle_workers, name="idle-stop", daemon=True).start()
        else:
            for w in PAGE_WORKERS + AHEAD_WORKERS:
                threading.Thread(target=warm, args=(w,), name="page-warm", daemon=True).start()
            threading.Thread(target=warm_render, name="render-warm", daemon=True).start()
        if not (PUB / "v1" / "calendar" / "meta.json.gz").exists():
            update_manifest(lambda mm: mm.__setitem__("calendar_due", True))
        log(f"serve on 127.0.0.1:{a.port}, publishing to {PUB}")
        ThreadingHTTPServer.request_queue_size = 128   # default 5 reset connections at 50 concurrent requests (measured)
        ThreadingHTTPServer.daemon_threads = True
        ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
