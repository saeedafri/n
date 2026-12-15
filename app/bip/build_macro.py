"""Every BIP view that is not per company, computed when a page opens (milliseconds) from a few bulk reads of the
market-data database held in memory and kept on disk (store.DATA_DIR/<kind>.v1.pkl.gz: a restart serves at once):

  v1/macro/<name>         BIP's own macro code (vendor/api/macro.py) against one memo of every table read it makes
  v1/sectors, v1/sector/  BIP's sector code (vendor/api/sector.py) over its six bulk queries
  v1/fx/<FROM>            one read of coreiq_av_forex_daily; a rate is a bisect, as ForexRepository answers it
  v1/calendar/<year>      MIP's own earnings list (EarningsCalendarRepository, materialized), only what pages read
  v1/companies            MIP's company list, trimmed to the viewer's scope (core/company_scope)
  v1/footer               the app's footer, drawn once per process

The builder process (bip/bulk, store.start) runs `warm` and writes the disk copies; the web process never reads the
database for these bulk reads: it loads each copy in a background thread when it appears or changes (`from_builder`)
and answers None ("—"; the page reruns when the copy lands) until then. A macro view the builder's memo lacks is still
read on the call. The warm re-reads only what moved: macro by its loaders' last_loaded_at and calendar checksums (one
small query a minute, on one kept connection), the others by the tables' update time. Nothing is prebuilt per view, so
nothing is rebuilt daily, no release status is stored (it is worked out on each call), and no unused or duplicate view
(source .nsa, calendar.all, md.css, old calendar years, series .nsa copies) exists. Report: docs/bip/wave7-macro.md.
"""
from __future__ import annotations

import bisect
import gzip
import math
import os
import pickle
import re
import sys
import threading
import time
from array import array
from collections.abc import Mapping
from contextlib import closing
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from types import FunctionType

from bip import store
from bip.macro_format import PREPARING

VENDOR = Path(__file__).parent / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.append(str(VENDOR))
from api import db, macro, sector  # noqa: E402

HELD: dict = {}                       # kind -> its bulk read
LOCKS = {kind: threading.Lock() for kind in ("macro", "sector", "fx", "earnings")}
SLOW_FORMAT = 2     # raise when a slow read's rows change shape: a saved copy in the old shape is read again at once
SLOW_MIN_S = 3600   # ponytail: sector/fx/earnings re-read at most hourly after their tables move (a load moves them hundreds of times)
ANSWER_KEYS = {"overview"}            # memo entries that hold the time of the call (release cards): never kept
FORMAT = 1                            # of the disk copies: a change of their shape here bumps it (older copies are ignored)
LOADED: dict = {}                     # web process: kind -> mtime of the disk copy held


def disk(kind: str) -> Path:
    return store.DATA_DIR / f"{kind}.v{FORMAT}.pkl.gz"


def save(kind: str, bulk) -> None:
    part = disk(kind).with_suffix(".tmp")
    part.write_bytes(gzip.compress(pickle.dumps(bulk, pickle.HIGHEST_PROTOCOL), 1))
    part.replace(disk(kind))


def from_disk(kind: str):
    try:
        return pickle.loads(gzip.decompress(disk(kind).read_bytes()))
    except Exception:                 # none yet, or written by older code
        return None


def web() -> bool:
    return os.environ.get("BIP_BULK_PROCESS") != "1"


def from_builder(kind: str):
    """Web process: the builder's disk copy of a kind, None until it wrote one. A new or changed copy is loaded in a
    background thread (the call never waits on it); the old one is served meanwhile."""
    try:
        mtime = disk(kind).stat().st_mtime
    except FileNotFoundError:
        return HELD.get(kind)
    if mtime != LOADED.get(kind) and LOCKS[kind].acquire(blocking=False):
        def load():
            try:
                bulk = from_disk(kind)
                if bulk is not None:
                    HELD[kind], LOADED[kind] = bulk, mtime
            finally:
                LOCKS[kind].release()
        threading.Thread(target=load, name=f"bip-load-{kind}", daemon=True).start()
    return HELD.get(kind)


def ready(name: str, kind: str):
    """The held copy of a kind for view `name`; None (and the page reruns when it lands) while the builder has none."""
    bulk = held(kind)
    if bulk is None:
        store.wait_for(name, lambda: held(kind) is not None)
    return bulk


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


# ── macro: one memo of BIP's table reads; every view is answered against it on the call ──────────────────────────────
def macro_bulk() -> dict | None:
    if web():
        return from_builder("macro")
    if "macro" not in HELD:
        with LOCKS["macro"]:
            HELD.setdefault("macro", from_disk("macro") or {"stamp": {}, "memo": {}})
    return HELD["macro"]


def with_memo(call, *args):
    """call(*args) against a copy of the held memo: what it reads from the database is kept, its answer is not."""
    shared = macro_bulk()["memo"]
    local = dict(shared)
    macro.MEMO.values = local
    try:
        return call(*args)
    finally:
        macro.MEMO.values = None
        for key in local.keys() - shared.keys():
            if (key[0] if isinstance(key, tuple) else key) not in ANSWER_KEYS:
                shared[key] = local[key]


def releases_now(catalog: dict) -> dict:
    """source_catalog with each dataset's last and next release as of now (BIP stores them as of its build)."""
    calendars, now = macro.calendars(), macro.utc_now()
    shown = lambda e: {"at": macro.eastern(e[0]), "period": e[3]}
    datasets = []
    for d in catalog["datasets"]:
        events = [e for e in calendars[d["source"]] if e[1] == d["code"]]
        past, ahead = [e for e in events if e[0] <= now], [e for e in events if e[0] > now]
        datasets.append({**d, "last_release": shown(past[-1]) if past else None, "next_release": shown(ahead[0]) if ahead else None})
    return {**catalog, "datasets": datasets}


def macro_answer(name: str):
    if name.startswith("source/"):
        macro.MEMO.values["source-catalog"] = releases_now(macro.source_catalog())
    return macro.answer(name)


def macro_view(name: str) -> tuple[dict | None, str]:
    """(answer, "") or (None, why) for v1/macro/<name>: "overview.sa", "series/inflation.nsa.all_retail", ..."""
    bulk = ready(f"v1/macro/{name}", "macro")
    if bulk is None:
        return None, PREPARING
    refused = bulk["memo"].get(("refused", name))
    if refused:
        return None, refused
    try:
        return with_memo(macro_answer, name), ""
    except macro.RequestError as e:
        return None, e.message


def deps(key) -> tuple:
    """Stamp keys (prefixes, as BIP's DEPS) whose move drops a memo entry."""
    name = key[0] if isinstance(key, tuple) else key
    if name == "source-series":
        return (f"{key[1]}:{key[2]}",)
    if name.startswith("bea") or name == "income":
        return ("bea:",)
    return {"retail-catalog": ("census:MARTS",), "retail-histories": ("census:MARTS",), "import-levels": ("census:FT900",),
            "market-size": ("census:MRTS",), "census-measures": ("census:",), "inflation": ("bls:cu",), "calendars": ("cal:",),
            "calendar": ("cal:",), "source-catalog": ("census:", "bls:", "bea:", "fred:")}.get(name, ("",))


def macro_stamp() -> dict:
    """BIP's stamp without what moves by itself (the day, the count of passed releases); "code" is vendor/api/macro.py's hash."""
    return {k: v.split("/")[0] for k, v in macro.stamp().items() if k != "day"}


def source_key(d: dict, per: dict) -> tuple:
    """source_series' memo key for a dataset's sa view (census: 100 series, others 12)."""
    if d["source"] != "census":
        return ("source-series", d["source"], d["code"], None, 12)
    mine = per.get(d["code"], {})
    measure = max(mine, key=lambda m: (sum(mine[m].values()), m), default=None)
    return ("source-series", "census", d["code"], "sa" if measure is not None and len(mine[measure]) == 2 else None, 100)


def read_sources() -> None:
    """Every Source data dataset's series (macro.source_series, sa) from 2-3 queries per source instead of 2-3 per
    dataset (BIP: 143 queries for 86 files); ties in category_sort go by series_id (BIP's LIMIT had no tiebreak)."""
    memo, per = macro.MEMO.values, macro.census_measures()
    wanted = [d for d in macro.source_catalog()["datasets"] if source_key(d, per) not in memo]
    census = [d for d in wanted if d["source"] == "census"]
    if census:
        rows = macro.query("SELECT series_id, category_code, category_desc, unit, last_period, latest_value, latest_yoy_pct, seasonally_adjusted, "
                           "measure_desc, program_code, measure_code FROM census_series WHERE geo_code='US' ORDER BY category_sort, series_id")
        picked = {}
        for d in census:
            mine = per.get(d["code"], {})
            measure = max(mine, key=lambda m: (sum(mine[m].values()), m), default=None)
            if measure is None:
                picked[source_key(d, per)] = (0, [])
                continue
            both = len(mine[measure]) == 2
            picked[source_key(d, per)] = (mine[measure][1] if both else sum(mine[measure].values()),
                                          [r for r in rows if r[9] == d["code"] and r[10] == measure and (not both or r[7] == 1)][:100])
        keep_series(memo, picked, "census_observation", "")
    for source in ("bls", "bea", "fred"):
        codes = [d["code"] for d in wanted if d["source"] == source]
        if not codes:
            continue
        totals = dict(macro.query(f"SELECT dataset_code, COUNT(*) FROM {source}_series WHERE dataset_code IN ({macro.marks(codes)}) GROUP BY dataset_code", codes))
        got = macro.query(" UNION ALL ".join(f"(SELECT series_id, series_code, title, unit, last_period, latest_value, latest_yoy_pct, seasonally_adjusted, "
                                             f"measure, dataset_code FROM {source}_series WHERE dataset_code=%s ORDER BY series_code LIMIT 12)" for _ in codes), codes)
        keep_series(memo, {("source-series", source, c, None, 12): (totals.get(c, 0), [r for r in got if r[9] == c]) for c in codes},
                    f"{source}_observation", "AND frequency='M'")


def keep_series(memo: dict, picked: dict, table: str, frequency: str) -> None:
    """source_series' answer for each picked dataset, its 12-point lines from one observation read."""
    since = {}
    for total, rows in picked.values():
        last = max((r[4] for r in rows if r[4]), default=None)
        for r in rows if last else ():
            since[r[0]] = macro.month_back(last, 12)
    lines = {}
    if since:
        for series_id, day, value in macro.query(f"SELECT series_id, period_date, value FROM {table} WHERE series_id IN ({macro.marks(since)}) {frequency} "
                                                 "AND period_date > %s ORDER BY period_date", (*since, min(since.values()))):
            if value is not None and day > since[series_id]:
                lines.setdefault(series_id, []).append([day.isoformat(), float(value)])
    for key, (total, rows) in picked.items():
        memo[key] = {"total": total, "series": [
            {"code": r[1], "title": r[2].split(": ", 1)[-1], "unit": r[3], "period": r[4].isoformat() if r[4] else None, "value": macro.number(r[5]),
             "yoy_pct": macro.number(r[6]), "sa": None if r[7] is None else bool(r[7]), "measure": r[8], "line": lines.get(r[0], [])[-12:]}
            for r in rows]}


def warm_names() -> list[str]:
    """Every view the pages open, in the order a visitor most likely needs them (answers are not kept: this only fills the
    memo; the series pages' .nsa answers reuse the .sa reads)."""
    names = ["calendar.key", "overview.sa", "overview.nsa"]
    for family in ("series/retail-sales", "series/inflation", "series/imports", "series/income", "bea", "source"):
        names += [n for n in with_memo(macro.family_names, family) if not n.endswith(".nsa") or n.startswith("series/retail-sales")]
    return names


def warm_macro() -> None:
    bulk, stamp = macro_bulk(), macro_stamp()
    moved = {k for k in stamp.keys() | bulk["stamp"].keys() if stamp.get(k) != bulk["stamp"].get(k)}
    if not moved:
        return
    memo = {k: v for k, v in list(bulk["memo"].items())            # list(): views may add to it meanwhile
            if "code" not in moved and k[0] != "refused" and not any(m.startswith(d) for m in moved for d in deps(k))}
    HELD["macro"] = {"stamp": bulk["stamp"], "memo": memo}      # the new stamp only once everything is read again
    sources_read = False
    for name in warm_names():
        if name.startswith("source/") and not sources_read:
            with_memo(read_sources)
            sources_read = True
        try:
            with_memo(macro_answer, name)
        except macro.RequestError as e:           # an option the data does not have (a BEA table without that frequency)
            memo[("refused", name)] = e.message
    HELD["macro"] = {"stamp": stamp, "memo": memo}
    save("macro", HELD["macro"])


# ── sector, fx, earnings calendar: one bulk read each, re-read when its tables move ───────────────────────────────────
def read_sector() -> dict:
    with closing(db.connect()) as conn:
        people = sector.universe(conn)
        rows = sector.company_rows(conn, people)
    return {"people": people, "sectors": sector.sectors(people), "rows": rows,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def read_fx() -> dict:
    """{(from, to): (day ordinals, closes)} for every pair; a missing close is NaN."""
    from pymysql.cursors import SSCursor
    with closing(db.connect()) as conn, conn.cursor(SSCursor) as cur:         # streamed: 108k rows never held at once
        cur.execute("SELECT from_currency, to_currency, day_date, close FROM coreiq_av_forex_daily ORDER BY from_currency, to_currency, day_date")
        pairs = {}
        for frm, to, day, close in cur:
            days, closes = pairs.setdefault((frm, to), (array("i"), array("d")))
            days.append(day.toordinal())
            closes.append(math.nan if close is None else float(close))
    return {"pairs": pairs}


def iso_day(value) -> str | None:
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value.isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        return None


def plain(value):
    """A Decimal or numpy number as float (the JSON files held floats)."""
    return value if value is None or isinstance(value, (int, float, str)) else float(value)


def read_earnings() -> dict:
    """{year: [(day, ticker, kind, fiscal_q, fiscal_year, fiscal_qe, eps_actual, eps_forecast, num_estimates)]} from MIP's
    earnings list: what company.earnings reads of the Calendar page's cards (_to_fullcalendar: no card without a date or
    fiscal quarter). Tuples with shared strings: 8 MB for ~37k events (BIP's card records took 30 MB)."""
    from data.repository import EarningsCalendarRepository
    years: dict = {}
    for e in EarningsCalendarRepository.get_calendar_events_full():
        day, quarter = iso_day(e.get("earnings_date")) if e.get("earnings_date") else None, e.get("fiscal_q")
        try:
            kind = f"Q{int(quarter)}" if 1 <= int(quarter) <= 4 else None
        except (TypeError, ValueError):
            kind = None
        if day and kind:
            years.setdefault(int(day[:4]), []).append((
                sys.intern(day), sys.intern(str(e.get("ticker") or "")), kind, plain(quarter), plain(e.get("report_fiscal_year")),
                sys.intern(str(e.get("fiscal_quarter_ending") or "")), plain(e.get("eps_actual")), plain(e.get("eps_forecast")),
                plain(e.get("num_estimates"))))
    return {"years": years}


@lru_cache(maxsize=8)
def earnings_year(year: int, version: float) -> list:
    """A year's events as the calendar files held them: ["earnings", day, ticker, "Q1", {"extendedProps": {...}}]."""
    return [("earnings", day, ticker, kind, {"extendedProps": {"fiscal_q": q, "fiscal_year": fy, "fiscal_qe": qe, "eps_actual": actual,
                                                               "eps_forecast": forecast, "num_estimates": n}})
            for day, ticker, kind, q, fy, qe, actual, forecast, n in held("earnings")["years"].get(year, [])]


SLOW = {"sector": (sector.SOURCES, read_sector), "fx": (("coreiq_av_forex_daily",), read_fx), "earnings": ((), read_earnings)}


def read_now(kind: str) -> dict:
    tables, read = SLOW[kind]
    times = store.update_times(tables)            # before reading: a load landing meanwhile is read next time
    bulk = {"times": times, "tables": list(tables), "format": SLOW_FORMAT, "at": time.time(), "day": today(), **read()}
    save(kind, bulk)
    return bulk


def held(kind: str) -> dict | None:
    """The bulk read of a kind. Builder: memory, else its disk copy, else read now. Web: from_builder (None until then)."""
    if web():
        return from_builder(kind)
    if kind not in HELD:
        with LOCKS[kind]:
            if kind not in HELD:
                HELD[kind] = from_disk(kind) or read_now(kind)
    return HELD[kind]


def refresh(kind: str) -> None:
    bulk = held(kind)
    tables = SLOW[kind][0]
    moved = not tables or store.update_times(tables) != bulk["times"]
    older = bulk.get("tables") != list(tables) or bulk.get("format") != SLOW_FORMAT   # saved by older code: read again now
    if older or (kind == "sector" and bulk["day"] != today()) or (moved and time.time() - bulk["at"] >= SLOW_MIN_S):
        HELD[kind] = read_now(kind)


def warm() -> None:
    for step in (warm_macro, lambda: refresh("sector"), lambda: refresh("fx"), lambda: refresh("earnings")):
        try:
            step()
        except Exception:
            store.log.exception("bip build_macro warm failed")


# ── the views ────────────────────────────────────────────────────────────────────────────────────────────────────
def sector_view(name: str):
    bulk = ready(name, "sector")
    if bulk is None:
        return None
    if name == "v1/sectors":
        return {"sectors": bulk["sectors"]}
    found = re.fullmatch(r"v1/sector/([a-z0-9-]+)\.(annual|quarterly)", name)
    entry = found and next((s for s in bulk["sectors"] if s["slug"] == found[1]), None)
    if not entry:
        return None
    period = found[2]
    group = [{"ticker": p["ticker"], "name": p["name"]} for p in sector.members(bulk["people"], entry["name"])]
    rows = sorted((bulk["rows"][period][p.get("key", p["ticker"])] for p in sector.members(bulk["people"], entry["name"])), key=lambda r: (r["market_value"] is None, -(r["market_value"] or 0), r["ticker"]))
    return sector.view({"sector": entry["name"], "slug": entry["slug"], "period": period, "period_label": sector.PERIODS[period],
                        "n_companies": len(rows), "as_of": {**bulk["rows"]["as_of"], "built_at": bulk["built_at"]}, "members": group}, rows)


class Rates(Mapping):
    """One currency pair's close on or before a day ("2026-01-31" -> 0.92); 1.0 before its first day or for a missing
    close (ForexRepository.get_conversion_rates_bulk)."""

    def __init__(self, days: array, closes: array):
        self.days, self.closes = days, closes

    def __getitem__(self, day: str) -> float:
        try:
            at = bisect.bisect_right(self.days, date.fromisoformat(day).toordinal()) - 1
        except (TypeError, ValueError):
            raise KeyError(day) from None
        return 1.0 if at < 0 or math.isnan(self.closes[at]) else self.closes[at]

    def __iter__(self):
        return (date.fromordinal(d).isoformat() for d in self.days)

    def __len__(self) -> int:
        return len(self.days)


def fx_view(name: str) -> dict | None:
    """v1/fx/<FROM>: {"from", "spot": {to: latest close (1.0 when none)}, "hist": {to: Rates}} (publisher/base.build_fx)."""
    frm = name.rsplit("/", 1)[-1]
    bulk = ready(name, "fx")
    if bulk is None:
        return None
    mine = {to: pair for (f, to), pair in bulk["pairs"].items() if f == frm and to != frm}
    spot = {to: closes[-1] if closes[-1] and not math.isnan(closes[-1]) else 1.0 for to, (_, closes) in mine.items()}
    return {"from": frm, "spot": {frm: 1.0, **spot}, "hist": {to: Rates(*pair) for to, pair in mine.items()}}


def earnings_view(name: str) -> list | None:
    bulk = ready(name, "earnings")
    return None if bulk is None else earnings_year(int(name.rsplit("/", 1)[-1]), bulk["at"])


COMPANIES = {"at": 0.0, "rows": []}


def companies_view(name: str) -> list[dict]:
    """[{"t", "n"}]: the Market Data page's company picker (CompanyRepository.get_companies), only the companies this
    viewer may see (core/company_scope: SEC-only users)."""
    from core.company_scope import filter_company_rows
    if time.time() - COMPANIES["at"] > 300:
        from data.repository import CompanyRepository
        COMPANIES.update(at=time.time(), rows=[{"t": c["ticker"], "n": c["name"]} for c in CompanyRepository.get_companies()])
    return filter_company_rows(COMPANIES["rows"], ticker_key="t")


def footer_view(name: str) -> dict:
    """{"h": the footer's HTML} as components/navigation.render_coresight_footer draws it (data.footer re-gates its links)."""
    if "footer" not in HELD:
        from components import navigation
        drawn = []

        class Page:                                   # stands in for streamlit while the footer draws itself
            session_state: dict = {}

            def html(self, body, **_):
                drawn.append(body)
            markdown = html

        draw = navigation.render_coresight_footer
        FunctionType(draw.__code__, {**vars(navigation), "st": Page()}, None, draw.__defaults__)()
        HELD["footer"] = {"h": "".join(drawn)}
    return HELD["footer"]


store.provider(r"v1/macro/", lambda name: macro_view(name[len("v1/macro/"):])[0], warm)
store.provider(r"v1/sectors?(/|$)", sector_view)
store.provider(r"v1/fx/[A-Z]+$", fx_view)
store.provider(r"v1/calendar/\d+$", earnings_view)
store.provider(r"v1/companies$", companies_view)
store.provider(r"v1/footer$", footer_view)

if __name__ == "__main__":
    r = Rates(array("i", [date(2026, 1, 2).toordinal(), date(2026, 1, 5).toordinal()]), array("d", [0.9, math.nan]))
    assert (r["2026-01-01"], r["2026-01-02"], r["2026-01-04"], r["2026-01-09"], r.get("x")) == (1.0, 0.9, 0.9, 1.0, None)
    assert list(r) == ["2026-01-02", "2026-01-05"] and len(r) == 2
    assert deps(("source-series", "census", "MARTS", "sa", 100)) == ("census:MARTS",) and deps(("bea", "T20600", "M", 13)) == ("bea:",)
    assert deps(("overview", "sa")) == ("",) and deps("income") == ("bea:",)
    assert iso_day("2026-03-04T00:00:00") == "2026-03-04" and iso_day(datetime(2026, 3, 4, 5)) == "2026-03-04" and iso_day("x") is None
    import tempfile
    store.DATA_DIR = Path(tempfile.mkdtemp())        # web side: None until the builder's copy exists, then loaded off-call
    assert web() and from_builder("fx") is None
    save("fx", {"pairs": {}})
    for _ in range(100):
        if from_builder("fx") is not None:
            break
        time.sleep(0.02)
    assert from_builder("fx") == {"pairs": {}}
    print("ok")
