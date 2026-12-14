"""BIP's data layer: every name the pages pass to `data.load` ("v1/companies", "v1/md/TGT/key_stats.annual",
"v1/news/TGT", ...) is answered by the provider registered for it, from memory or disk in milliseconds.

Providers (bip/build_*.py) register at import:
    store.provider(r"v1/md/", view_fn, warm_fn=None, file_fn=None)
`view_fn(name) -> dict | None` answers one name (building it on demand when it is missing); `file_fn(name)` answers a
download ("v1/md/TGT/income_statement.annual.xlsx") with a function building its bytes on click, or None; `warm_fn()` runs in the ONE
background builder thread, round robin with the others: it does one slice of work and returns True while it has more
(called again next round), falsy when caught up (then every REFRESH_S; it decides itself what changed, e.g. with
`update_times`). That thread runs only in the builder process (bip/bulk, one per data dir: its lock), beside the company
build; the web process only reads what it wrote. A page that read a not-yet-built name reruns when it lands (`wait_for`).
"""
from __future__ import annotations

import importlib
import logging
import os
import re
import threading
import time
from pathlib import Path

log = logging.getLogger("bip.store")

REPO = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("BIP_DATA_DIR") or ("/home/bip-data" if Path("/home/site").exists() else REPO / ".cache" / "bip"))
REFRESH_S = float(os.environ.get("BIP_REFRESH_S", "60"))
MODULES = ("build_company", "build_macro", "build_news")   # registration order = warm order: companies first

PROVIDERS: list[tuple[re.Pattern, object, object, object]] = []
STATE = {"loaded": False, "builder": None, "warms": {}}
START_LOCK = threading.Lock()
BUILDING = threading.local()          # .on = True in the builder thread and in the helper threads it starts
DIRECT = threading.local()            # .on: this thread's DB calls reach the database even while a bulk view runs (bip/bulk)
WAITING = threading.local()           # .checks: {name: fn() -> True once the name's doc landed}, per script run


def provider(prefix: str, view_fn, warm_fn=None, file_fn=None) -> None:
    """Answer every name matching `prefix` (a regex, matched at the start) with `view_fn(name)` (downloads with
    `file_fn(name)`); `warm_fn()` runs in the builder thread."""
    PROVIDERS.append((re.compile(prefix), view_fn, warm_fn, file_fn))


def load_providers() -> None:
    with START_LOCK:
        if STATE["loaded"]:
            return
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / ".gitignore").write_text("*\n")
        for name in MODULES:
            try:
                importlib.import_module(f"bip.{name}")
            except ModuleNotFoundError as e:
                if e.name != f"bip.{name}":
                    raise              # a failed import leaves "loaded" unset, so the next request tries again
        STATE["loaded"] = True
    start()


def get(name: str):
    """The doc for `name`, None when nothing answers it."""
    if not STATE["loaded"]:
        load_providers()
    for pattern, view_fn, _, _ in PROVIDERS:
        if pattern.match(name):
            try:
                return view_fn(name)
            except Exception:                  # a slow or failed read shows "—" on the page, never a traceback
                log.exception("bip store: %s failed", name)
                return None
    return None


def file(name: str):
    """A download by name as a function returning its bytes (built on click), None when nothing makes it."""
    if not STATE["loaded"]:
        load_providers()
    for pattern, _, _, file_fn in PROVIDERS:
        if file_fn and pattern.match(name):
            return file_fn(name)
    return None


def wait_for(name: str, landed) -> None:
    """A provider answered `name` without its (complete) doc; `landed()` turns True when the builder process saved it.
    bip_app.py reruns the page then."""
    if not hasattr(WAITING, "checks"):
        WAITING.checks = {}
    WAITING.checks[name] = landed


def take_waiting() -> dict:
    """The names this thread's script run is waiting for (and forget them)."""
    checks, WAITING.checks = getattr(WAITING, "checks", {}), {}
    return checks


def building() -> bool:
    """True inside the builder thread or a helper thread that set `store.BUILDING.on = True` (providers use it to skip
    work only a user's visit should start, e.g. live SEC lookups)."""
    return getattr(BUILDING, "on", False)


def start() -> None:
    """Start the builder thread once, in the builder process only (bip/bulk holds the data dir's lock)."""
    if STATE["builder"] or os.environ.get("BIP_BULK_PROCESS") != "1":
        return
    STATE["builder"] = threading.Thread(target=build_forever, name="bip-builder", daemon=True)
    STATE["builder"].start()


def build_forever() -> None:
    """Round robin over the warms: a warm that returns True has more to do (it did one slice: a batch of companies)
    and is called again in the next round, so no kind waits for another's whole first pass; the thread sleeps
    REFRESH_S only when every warm is caught up."""
    BUILDING.on = DIRECT.on = True
    while True:
        more = False
        for pattern, _, warm_fn, _ in PROVIDERS:
            if not warm_fn:
                continue
            started = time.perf_counter()
            try:
                more = bool(warm_fn()) or more
            except Exception:
                log.exception("bip warm %s failed", pattern.pattern)
            STATE["warms"][pattern.pattern] = {"at": time.time(), "s": round(time.perf_counter() - started, 2)}
        if not more:
            time.sleep(REFRESH_S)


def open_connections() -> None:
    """Web process, once, in a background thread: open the connections the first page's shell reads (sign-in role and
    watch lists on BIP's api.db, footer links on MIP's read pool), so the first visitor after a start does not wait
    for TLS handshakes (~2-3 s each over a VPN)."""
    if STATE.get("connections"):
        return
    STATE["connections"] = True

    def run():
        from concurrent.futures import ThreadPoolExecutor
        from bip import data  # noqa: F401  maps STG_DB_* to the DB_* api.db reads
        from api import db
        from core.database import db_manager
        with ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(db.fetch_all, "SELECT 1") for _ in range(2)]
            jobs += [pool.submit(db_manager.execute_query_readonly, "SELECT 1") for _ in range(2)]
        for job in jobs:
            if job.exception():
                log.warning("bip: opening a connection failed: %s", job.exception())
    threading.Thread(target=run, name="bip-connections", daemon=True).start()


def update_times(tables) -> dict:
    """{table: "YYYY-MM-DD HH:MM:SS" or ""} of the market-data DB's tables, from one information_schema query with fresh
    statistics (the server otherwise caches UPDATE_TIME for a day)."""
    from core.database import db_manager
    names = sorted(set(tables))
    if not names:
        return {}
    marks = ", ".join(f":t{i}" for i in range(len(names)))
    rows = db_manager.execute_query_readonly(
        "SELECT /*+ SET_VAR(information_schema_stats_expiry=0) */ TABLE_NAME AS t, UPDATE_TIME AS u FROM information_schema.tables "
        f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN ({marks})", {f"t{i}": n for i, n in enumerate(names)})
    found = {r["t"]: str(r["u"] or "") for r in rows}
    return {n: found.get(n, "") for n in names}
