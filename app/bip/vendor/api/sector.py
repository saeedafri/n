"""Sector screen data: one industry's US-listed companies side by side (the design's Sector page).

  GET /api/v1/sectors                          -> the industries, their slugs and US-listed company counts
  GET /api/v1/sector/<slug>.<annual|quarterly> -> cards + one row per company (every member: the browser does subsets)
  GET /api/v1/sector?s=<name>&period=&t=<TICKER,TICKER>  -> the same, for existing callers; t = a subset

Prebuilt files (nginx serves them from $BIP_PUBLISH_DIR, this API only when one is missing): v1/sectors.json.gz and
v1/sector/<slug>.<period>.json.gz. `python -m api.sector publish [--force]` writes them all from six indexed
read-only queries over every US-listed company, on one connection opened for the run and closed after; it does
nothing when no source table moved since the last run (information_schema UPDATE_TIME, read live) and the day is
the same. macro.keep_published() runs that in a child process every WATCH_S, so the API holds no rows and no connection.
Source of every number: docs/pages/sector.md.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import statistics
import sys
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


from api import db
from api.macro import marks

ROOT = Path(__file__).resolve().parents[1]
PUB = Path(os.environ.get("BIP_PUBLISH_DIR") or ROOT / ".local" / "pub")
LIST_FILE, OUT = PUB / "v1" / "sectors.json.gz", PUB / "v1" / "sector"
STAMP = OUT / "stamp.json"
WATCH_S = int(os.environ.get("BIP_SECTOR_WATCH_S", 300))
SOURCES = ("coreiq_companies", "coreiq_av_company_overview", "coreiq_av_financials_income_statement",
           "coreiq_filing_metrics_v5", "coreiq_av_time_series_daily", "coreiq_av_shares_outstanding")
US_EXCHANGES = ("NYSE", "NYSE American", "NYSE MKT", "NYSE ARCA", "AMEX", "Nasdaq", "NasdaqGS", "NasdaqGM", "NasdaqCM",
                "NASDAQ", "BATS")
# The design's "Mass merchants" is not an industry in the data: Coresight splits it three ways.
GROUPS = {"Mass merchants": ["Mass Merchandiser", "Discount Stores", "Wholesale Clubs"]}
PERIODS = {"annual": "latest fiscal year", "quarterly": "latest quarter"}
MAX_PICKED = 200
LOCK = threading.Lock()


def fetch(conn, sql: str, args: tuple = ()) -> list:
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return list(cur.fetchall())


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def universe(conn) -> list[dict]:
    """Every US-listed public SEC filer with an industry: {ticker, name, industry, exchange}."""
    rows = fetch(conn, f"SELECT ticker, COALESCE(NULLIF(name_coresight, ''), name), primary_industry_coresight, exchange "
                       f"FROM coreiq_companies WHERE source = 'SEC' AND listing_status = 'Public' "
                       f"AND primary_industry_coresight <> '' AND exchange IN ({marks(US_EXCHANGES)}) "
                       f"ORDER BY ticker", US_EXCHANGES)
    return [{"ticker": t, "name": n, "industry": i, "exchange": e} for t, n, i, e in rows if t and i]


def sectors(people: list[dict]) -> list[dict]:
    count: dict = {}
    for r in people:
        count[r["industry"]] = count.get(r["industry"], 0) + 1
    out = [{"name": k, "slug": slug(k), "companies": v, "group": False} for k, v in count.items()]
    for name, parts in GROUPS.items():
        out.append({"name": name, "slug": slug(name), "companies": sum(count.get(p, 0) for p in parts), "group": True,
                    "industries": parts})
    return sorted(out, key=lambda s: (-s["companies"], s["name"]))


def members(people: list[dict], sector: str) -> list[dict]:
    wanted = set(GROUPS.get(sector) or [sector])
    return [r for r in people if r["industry"] in wanted]


def day(v) -> date | None:
    return v.date() if isinstance(v, datetime) else v


def newest_per_ticker(rows, date_at: int, value_at: int, on_or_before: date | None = None) -> dict:
    """{ticker: (date, value)}: each ticker's newest row, only rows on or before a date when one is given."""
    best: dict = {}
    for r in rows:
        d, v = day(r[date_at]), r[value_at]
        if v is None or d is None or (on_or_before and d > on_or_before):
            continue
        if r[0] not in best or d > best[r[0]][0]:
            best[r[0]] = (d, float(v))
    return best


def drop_odd_newest(items: list[tuple], at: int) -> list[tuple]:
    """Newest-first items without a newest one whose figure is off its predecessor by 50x or more (the feed
    sometimes lands one period in thousands instead of dollars; showing it would be a wrong number)."""
    while len(items) > 1 and items[0][at] and items[1][at] and not 0.02 < items[0][at] / items[1][at] < 50:
        items = items[1:]
    return items


def statements(rows, report_type: str) -> list[tuple]:
    """One company's (period end, revenue, operating income) newest first. Non-USD reporters get no figures: sums
    across a sector must not mix currencies."""
    out = [(day(r[2]), r[3], r[4]) for r in rows if r[1] == report_type and r[5] in (None, "", "None", "USD")]
    return drop_odd_newest(sorted(out, key=lambda x: x[0], reverse=True), 1)


def year_ago(items: list[tuple], latest: date, low: int, high: int):
    """The item whose period end is low..high days before `latest` (same period a year earlier)."""
    return next((it for it in items if low <= (latest - it[0]).days <= high), None)


def store_counts(rows) -> dict:
    """{ticker: {latest, as_of, prior}}. Per fiscal year the larger count (the Screening page's rule); prior is
    the year before only when its date really is about a year earlier (a filing tagged twice for one year has none)."""
    by_year: dict = {}
    for t, year, value, instant in rows:
        if value is None or year is None:
            continue
        held = by_year.setdefault(t, {}).get(year)
        if held is None or float(value) > held[0]:
            by_year[t][year] = (float(value), day(instant))
    out = {}
    for t, years in by_year.items():
        value, instant = years[max(years)]
        before = years.get(max(years) - 1)
        prior = before[0] if before and before[1] and instant and 300 <= (instant - before[1]).days <= 430 else None
        out[t] = {"latest": value, "as_of": instant, "prior": prior}
    return out


def ratio(a, b):
    return a / b if a is not None and b else None


def change(now, before):
    return now / before - 1 if now is not None and before else None


def iso(d) -> str | None:
    return d.isoformat() if d else None


def company_rows(conn, people: list[dict]) -> dict:
    """{"annual": {ticker: row}, "quarterly": {ticker: row}, "as_of": {...}} for these companies, from six queries."""
    tickers = tuple(p["ticker"] for p in people)
    if not tickers:
        return {"annual": {}, "quarterly": {}, "as_of": {"market_value": None, "market_value_prior": None}}
    today, inl = datetime.now(timezone.utc).date(), marks(tickers)

    def query(sql, *args):
        return fetch(conn, sql.format(inl=inl), (*tickers, *args))

    overview = {r[0]: r[1] for r in query("SELECT ticker, market_capitalization FROM coreiq_av_company_overview "
                                          "WHERE ticker IN ({inl})")}
    income: dict = {}
    for r in query("SELECT ticker, report_type, fiscal_date_ending, total_revenue, operating_income, reported_currency "
                   "FROM coreiq_av_financials_income_statement WHERE ticker IN ({inl}) AND fiscal_date_ending >= %s",
                   today - timedelta(days=800)):
        income.setdefault(r[0], []).append(r)
    stores = store_counts(query("SELECT ticker, report_fiscal_year, numeric_value, period_instant FROM coreiq_filing_metrics_v5 "
                                "WHERE ticker IN ({inl}) AND source = 'store_count'"))
    px_now = newest_per_ticker(query("SELECT ticker, day_date, close FROM coreiq_av_time_series_daily WHERE ticker IN ({inl}) "
                                     "AND day_date >= %s", today - timedelta(days=10)), 1, 2)
    px_date = max((d for d, _ in px_now.values()), default=None)
    then_day = (px_date or today) - timedelta(days=365)
    px_then = newest_per_ticker(query("SELECT ticker, day_date, close FROM coreiq_av_time_series_daily WHERE ticker IN ({inl}) "
                                      "AND day_date BETWEEN %s AND %s", today - timedelta(days=380), today - timedelta(days=355)),
                                1, 2, then_day)
    shares: dict = {}                                  # {ticker: [(report date, shares)] newest first}
    for t, d, v in query("SELECT ticker, report_date, shares_outstanding_basic FROM coreiq_av_shares_outstanding "
                         "WHERE ticker IN ({inl}) AND report_date >= %s", today - timedelta(days=640)):
        if v:
            shares.setdefault(t, []).append((day(d), float(v)))
    for t in shares:
        shares[t] = drop_odd_newest(sorted(shares[t], reverse=True), 1)

    out: dict = {"annual": {}, "quarterly": {}, "as_of": {"market_value": iso(px_date), "market_value_prior": iso(then_day)}}
    for p in people:
        t, cap, now, then, st = p["ticker"], overview.get(p["ticker"]), px_now.get(p["ticker"]), px_then.get(p["ticker"]), stores.get(p["ticker"])
        sh_now = shares.get(t, [(None, None)])[0][1]
        sh_then = next((v for d, v in shares.get(t, []) if d <= then_day), None)
        calc_now = now[1] * sh_now if now and sh_now else None
        calc_then = then[1] * sh_then if then and sh_then else None
        mv = float(cap) if cap else calc_now
        annual, quarterly = statements(income.get(t, []), "annual"), statements(income.get(t, []), "quarterly")
        per_store = None                               # latest fiscal year's revenue over the year-end store count
        if st and st["latest"] and st["as_of"] and annual and annual[0][1] and abs((st["as_of"] - annual[0][0]).days) <= 60:
            per_store = annual[0][1] / st["latest"]
        base = {"ticker": t, "name": p["name"], "exchange": p["exchange"], "industry": p["industry"],
                "market_value": mv, "market_value_prior": mv * calc_then / calc_now if mv and calc_now and calc_then else None,
                "market_value_as_of": iso(now and now[0])}
        for period, items in (("annual", annual), ("quarterly", quarterly)):
            cur = items[0] if items else (None, None, None)
            old = (year_ago(items, cur[0], 335, 395) if items else None) or (None, None, None)
            out[period][t] = {**base, "revenue": cur[1], "revenue_prior": old[1], "revenue_growth": change(cur[1], old[1]),
                              "operating_income": cur[2], "operating_margin": ratio(cur[2], cur[1]),
                              "operating_margin_prior": ratio(old[2], old[1]),
                              "period_end": iso(cur[0]), "period_end_prior": iso(old[0]),
                              "stores": st and st["latest"], "stores_prior": st and st["prior"],
                              "stores_as_of": iso(st and st["as_of"]), "sales_per_store": per_store}
    return out


def cards_for(rows: list[dict], count: int) -> dict:
    """The metric strip over the rows shown (same rules as docs/pages/sector.md cardsFor, which the browser runs)."""
    def total(key, need=None):
        use = [r[key] for r in rows if r[key] is not None and (need is None or r[need] is not None)]
        return sum(use), len(use)

    mv, mv_n = total("market_value")
    mv_pair, mv_pair_n = total("market_value", "market_value_prior")
    mv_prior, _ = total("market_value_prior", "market_value")
    rev, rev_n = total("revenue")
    rev_pair, rev_pair_n = total("revenue", "revenue_prior")
    rev_prior, _ = total("revenue_prior", "revenue")
    margins = [r["operating_margin"] for r in rows if r["operating_margin"] is not None]
    both = [r for r in rows if r["operating_margin"] is not None and r["operating_margin_prior"] is not None]
    med_prior = statistics.median(r["operating_margin_prior"] for r in both) if both else None
    med_both = statistics.median(r["operating_margin"] for r in both) if both else None
    stores, stores_n = total("stores")
    stores_pair, net_n = total("stores", "stores_prior")
    stores_prior, _ = total("stores_prior", "stores")
    return {
        "market_value": {"total": mv, "n": mv_n, "prior_total": mv_prior or None, "change": change(mv_pair, mv_prior),
                         "n_change": mv_pair_n},
        "revenue": {"total": rev, "n": rev_n, "prior_total": rev_prior or None, "change": change(rev_pair, rev_prior),
                    "n_change": rev_pair_n},
        "operating_margin": {"median": statistics.median(margins) if margins else None, "n": len(margins),
                             "prior_median": med_prior,
                             "change_points": (med_both - med_prior) * 100 if both else None, "n_change": len(both)},
        "stores": {"total": stores or None, "n": stores_n, "net_change": stores_pair - stores_prior if net_n else None,
                   "n_change": net_n},
        "companies": {"count": count, "compared": len(rows)},
    }


def view(doc: dict, rows: list[dict]) -> dict:
    """The page's payload for these rows (all members, or the chosen ones) of a sector file."""
    n = len(doc["members"])
    return {**doc, "selected": None if len(rows) == n else [r["ticker"] for r in rows], "cards": cards_for(rows, n),
            "as_of": {**doc["as_of"], "financials": max((r["period_end"] for r in rows if r["period_end"]), default=None),
                      "stores": max((r["stores_as_of"] for r in rows if r["stores_as_of"]), default=None)},
            "rows": rows}


def stamp(conn) -> dict:
    """UPDATE_TIME of every source table, read live (STG caches it 24 h otherwise), plus today: the windows move daily."""
    fetch(conn, "SET SESSION information_schema_stats_expiry = 0")
    rows = fetch(conn, f"SELECT table_name, update_time FROM information_schema.tables WHERE table_schema = DATABASE() "
                       f"AND table_name IN ({marks(SOURCES)})", SOURCES)
    return {"day": datetime.now(timezone.utc).date().isoformat(), **{t: iso(u) for t, u in sorted(rows)}}


def publish(names: list[str] | None = None, force: bool = False) -> dict | None:
    """Write sectors.json.gz and both period files of each sector named (every sector when None). A full run is
    skipped (None) when the stamp matches the last full run's, unless force."""
    from publisher.engine import write_gz             # the engine is heavy: loaded only by the publishing child
    started = time.perf_counter()
    with LOCK, closing(db.connect()) as conn:
        if names is None:
            src = stamp(conn)
            if not force and STAMP.exists() and json.loads(STAMP.read_text()) == src:
                return None
        people = universe(conn)
        listed = sectors(people)
        write_gz(LIST_FILE, {"sectors": listed})
        size = LIST_FILE.stat().st_size
        wanted = [s for s in listed if names is None or s["name"] in names]
        chosen = {p["ticker"] for s in wanted for p in members(people, s["name"])}
        data = company_rows(conn, [p for p in people if p["ticker"] in chosen])
    built = datetime.now(timezone.utc).isoformat(timespec="seconds")
    written = set()
    for s in wanted:
        group = [{"ticker": p["ticker"], "name": p["name"]} for p in members(people, s["name"])]
        for period, label in PERIODS.items():
            rows = sorted((data[period][p["ticker"]] for p in group),
                          key=lambda r: (r["market_value"] is None, -(r["market_value"] or 0), r["ticker"]))
            doc = {"sector": s["name"], "slug": s["slug"], "period": period, "period_label": label,
                   "n_companies": len(rows), "as_of": {**data["as_of"], "built_at": built}, "members": group}
            name = f"{s['slug']}.{period}.json.gz"
            write_gz(OUT / name, view(doc, rows))
            size += (OUT / name).stat().st_size
            written.add(name)
    if names is None:
        for f in OUT.glob("*.json.gz"):
            if f.name not in written:
                f.unlink()
        STAMP.write_text(json.dumps(src))
    return {"sectors": len(wanted), "files": len(written) + 1, "bytes": size,
            "seconds": round(time.perf_counter() - started, 2)}


def listed() -> list[dict]:
    if not LIST_FILE.exists():
        publish([])
    return json.loads(gzip.decompress(LIST_FILE.read_bytes()))["sectors"]


def sector_file(entry: dict, period: str) -> Path:
    """The sector's file for a period, built first when missing (a fresh box before the first publish)."""
    f = OUT / f"{entry['slug']}.{period}.json.gz"
    if not f.exists():
        publish([entry["name"]])
    return f


def error_response(message: str, status: int = 400) -> JSONResponse:
    from starlette.responses import JSONResponse
    return JSONResponse({"error": message}, status_code=status)


async def sectors_route(request, who):
    from starlette.concurrency import run_in_threadpool
    from api.main import gz_file                      # main imports this module: borrow its file answer at call time
    await run_in_threadpool(listed)
    return gz_file(LIST_FILE, request=request)


async def sector_file_route(request, who):
    from starlette.concurrency import run_in_threadpool
    from api.main import gz_file
    m = re.fullmatch(r"([a-z0-9-]+)\.(annual|quarterly)", request.path_params["name"])
    entry = m and next((s for s in await run_in_threadpool(listed) if s["slug"] == m[1]), None)
    if not entry:
        return error_response("unknown sector", 404)
    return gz_file(await run_in_threadpool(sector_file, entry, m[2]), request=request)


async def sector_route(request, who):
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse
    name = (request.query_params.get("s") or "").strip()
    period = request.query_params.get("period") or "annual"
    if period not in PERIODS:
        return error_response("period must be annual or quarterly")
    if not name:
        return error_response("s (the sector name) is required")
    entry = next((s for s in await run_in_threadpool(listed) if s["name"] == name), None)
    if not entry:
        return error_response("unknown sector", 404)
    doc = json.loads(gzip.decompress((await run_in_threadpool(sector_file, entry, period)).read_bytes()))
    if request.query_params.get("t"):
        picked = set([t.strip() for t in request.query_params["t"].split(",") if t.strip()][:MAX_PICKED])
        doc = view(doc, [r for r in doc["rows"] if r["ticker"] in picked])
    return JSONResponse(doc, headers={"Cache-Control": "private, max-age=60"})


ROUTES = [("/api/v1/sectors", sectors_route, ["GET"], False),
          ("/api/v1/sector", sector_route, ["GET"], False),
          ("/api/v1/sector/{name}", sector_file_route, ["GET"], False)]

if __name__ == "__main__":
    if sys.argv[1:2] != ["publish"]:
        sys.exit("usage: python -m api.sector publish [--force]")
    done = publish(force="--force" in sys.argv[2:])
    if done:
        print(f"sector publish: {json.dumps(done)}", flush=True)
