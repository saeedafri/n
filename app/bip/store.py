"""BIP's data layer: every name the pages pass to `data.load` ("v1/companies", "v1/md/TGT/key_stats.annual",
"v1/news/TGT", ...) is answered by the provider registered for it, from memory or disk in milliseconds.

Providers (bip/build_*.py) register at import:
    store.provider(r"v1/md/", view_fn, warm_fn=None, file_fn=None)
`view_fn(name) -> dict | None` answers one name (building it on demand when it is missing); `file_fn(name)` answers a
download ("v1/md/TGT/income_statement.annual.xlsx") with a function building its bytes on click, or None; `warm_fn()` runs in the ONE
background builder thread, round robin with the others: it does one slice of work and returns True while it has more
(called again next round), falsy when caught up (then every REFRESH_S; it decides itself what changed, e.g. with
`update_times`). Only one process per data dir builds (a file lock); the others only read.
"""
from __future__ import annotations

import fcntl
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
STATE = {"loaded": False, "builder": None, "lock": None, "warms": {}}
START_LOCK = threading.Lock()
BUILDING = threading.local()          # .on = True in the builder thread and in the helper threads it starts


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


def building() -> bool:
    """True inside the builder thread or a helper thread that set `store.BUILDING.on = True` (providers use it to skip
    work only a user's visit should start, e.g. live SEC lookups)."""
    return getattr(BUILDING, "on", False)


def start() -> None:
    """Start the builder thread once, in the one process that holds the data dir's lock (BIP_BUILD=0: never)."""
    if STATE["builder"] or os.environ.get("BIP_BUILD", "1") == "0":
        return
    handle = open(DATA_DIR / "builder.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return
    STATE["lock"] = handle
    STATE["builder"] = threading.Thread(target=build_forever, name="bip-builder", daemon=True)
    STATE["builder"].start()


def build_forever() -> None:
    """Round robin over the warms: a warm that returns True has more to do (it did one slice: a batch of companies)
    and is called again in the next round, so no kind waits for another's whole first pass; the thread sleeps
    REFRESH_S only when every warm is caught up."""
    BUILDING.on = True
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
