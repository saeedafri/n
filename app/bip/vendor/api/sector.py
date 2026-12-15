"""Sector screen data: one Coresight industry's companies side by side (the design's Sector page).

  GET /api/v1/sectors                          -> the industries, their slugs and company counts
  GET /api/v1/sector/<slug>.<annual|quarterly> -> cards + one row per company (every member: the browser does subsets)
  GET /api/v1/sector?s=<name>&period=&t=<TICKER,TICKER>  -> the same, for existing callers; t = a subset

Prebuilt files (nginx serves them from $BIP_PUBLISH_DIR, this API only when one is missing): v1/sectors.json.gz and
v1/sector/<slug>.<period>.json.gz. `python -m api.sector publish [--force]` writes them all from six indexed
read-only queries over every company with a Coresight industry, on one connection opened for the run and closed after; it does
nothing when no source table moved since the last run (information_schema UPDATE_TIME, read live) and the day is
the same. macro.keep_published() runs that in a child process every WATCH_S, so the API holds no rows and no connection.
Source of every number: docs/pages/sector.md.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import bisect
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
           "coreiq_filing_metrics_v5", "coreiq_av_time_series_daily", "coreiq_av_shares_outstanding",
           "coreiq_yf_company_overview", "coreiq_yf_financials_income_statement", "coreiq_yf_time_series_daily",
           "coreiq_yf_shares_outstanding", "coreiq_av_forex_daily")
SUBUNITS = {"GBp": ("GBP", 100), "GBX": ("GBP", 100), "ZAc": ("ZAR", 100)}   # quotes in pence or cents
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
    """Every company with a Coresight industry filled in, whatever its source, status or exchange:
    {ticker, name, industry, exchange}. The sector is the industry exactly as written in primary_industry_coresight."""
    try:                                              # MIP's own rule for a Yahoo company's ticker (PPE on the ASX → PPE.AX)
        from utils.constants import yahoo_symbol
    except ImportError:
        yahoo_symbol = lambda t, acronym: t
    rows = fetch(conn, "SELECT ticker, COALESCE(NULLIF(name_coresight, ''), name), TRIM(primary_industry_coresight), exchange, source, "
                       "exchange_acronym "
                       "FROM coreiq_companies WHERE TRIM(COALESCE(primary_industry_coresight, '')) <> '' "
                       "ORDER BY ticker, exchange IS NULL, id")
    out, seen = [], set()
    for t, n, i, e, src, acronym in rows:
        if t and i and (t, i, src) not in seen:      # a company entered twice (with and without its exchange) counts once
            seen.add((t, i, src))
            yf = src == "YFinance"
            # "ticker": the one MIP's company list and Company pages know; "base": the one the data tables hold
            out.append({"ticker": yahoo_symbol(t, acronym), "base": t, "name": n, "industry": i, "exchange": e,
                        "yf": yf, "key": f"{t}|{i}|{src}"})
    return out


def sectors(people: list[dict]) -> list[dict]:
    count: dict = {}
    for r in people:
        count[r["industry"]] = count.get(r["industry"], 0) + 1
    return sorted(({"name": k, "slug": slug(k), "companies": v} for k, v in count.items()),
                  key=lambda s: (-s["companies"], s["name"]))


def members(people: list[dict], sector: str) -> list[dict]:
    return [r for r in people if r["industry"] == sector]


def usd_rates(conn, since: date):
    """rate(currency, day) -> US dollars per unit on or before that day, from coreiq_av_forex_daily (X/USD, or 1 over
    USD/X); None for a currency the table does not carry, so its figures stay out of the sums."""
    direct: dict = {}
    inverse: dict = {}
    for frm, to, d, close in fetch(conn, "SELECT from_currency, to_currency, day_date, close FROM coreiq_av_forex_daily "
                                         "WHERE day_date >= %s AND close > 0 AND (to_currency = 'USD' OR from_currency = 'USD') "
                                         "ORDER BY day_date", (since,)):
        days, values = (direct.setdefault(frm, ([], [])) if to == "USD" else inverse.setdefault(to, ([], [])))
        days.append(day(d))
        values.append(float(close) if to == "USD" else 1 / float(close))
    series = {**inverse, **direct}                     # a direct X/USD series wins over 1 / (USD/X)

    def rate(currency, on: date | None):
        if currency in (None, "", "None", "null", "USD"):
            return 1.0
        base, unit = SUBUNITS.get(currency, (currency, 1))
        if base == "USD":
            return 1 / unit
        if base not in series or on is None:
            return None
        days, values = series[base]
        return values[max(bisect.bisect_right(days, on) - 1, 0)] / unit
    return rate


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


def in_usd(value, rate):
    return float(value) * rate if value is not None and rate is not None else None


def statements(rows, report_type: str, rate) -> list[tuple]:
    """One company's (period end, revenue, operating income) newest first, in US dollars at each period end's rate.
    A currency the rate table lacks gives no figures: sums across a sector must not mix currencies."""
    out = []
    for r in rows:
        fx = rate(r[5], day(r[2])) if r[1] == report_type else None
        if fx is not None:
            out.append((day(r[2]), in_usd(r[3], fx), in_usd(r[4], fx)))
    return drop_odd_newest(sorted(out, key=lambda x: x[0], reverse=True), 1)


def yf_statements(rows, currency, rate) -> dict:
    """{"annual": [...], "quarterly": [...]} like statements(), from Yahoo's line items (the newest row per period wins)."""
    periods: dict = {}
    for _, freq, end, item, value in rows:            # rows come oldest id first
        periods.setdefault(freq, {}).setdefault(day(end), {})[item] = value
    out = {}
    for freq in ("annual", "quarterly"):
        items = []
        for end, v in periods.get(freq, {}).items():
            fx = rate(currency, end)
            if fx is not None and v.get("Total Revenue") is not None:
                items.append((end, in_usd(v["Total Revenue"], fx), in_usd(v.get("Operating Income"), fx)))
        out[freq] = drop_odd_newest(sorted(items, key=lambda x: x[0], reverse=True), 1)
    return out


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
    tickers = tuple({p.get("base", p["ticker"]) for p in people})
    if not tickers:
        return {"annual": {}, "quarterly": {}, "as_of": {"market_value": None, "market_value_prior": None}}
    today, inl = datetime.now(timezone.utc).date(), marks(tickers)

    def query(sql, *args):
        return fetch(conn, sql.format(inl=inl), (*tickers, *args))

    overview = {r[0]: r[1] for r in query("SELECT ticker, market_capitalization FROM coreiq_av_company_overview "
                                          "WHERE ticker IN ({inl})")}
    rate = usd_rates(conn, today - timedelta(days=900))
    # Yahoo (coreiq_yf_*) for companies the Alpha Vantage tables lack: non-SEC filers, mostly listed outside the US
    yf_info = {t: (cap, cur, fin) for t, cap, cur, fin in query(
        "SELECT o.ticker, JSON_UNQUOTE(JSON_EXTRACT(o.payload_json, '$.info.marketCap')), "
        "JSON_UNQUOTE(JSON_EXTRACT(o.payload_json, '$.info.currency')), "
        "JSON_UNQUOTE(JSON_EXTRACT(o.payload_json, '$.info.financialCurrency')) FROM coreiq_yf_company_overview o "
        "JOIN (SELECT ticker, MAX(ingested_at) m FROM coreiq_yf_company_overview WHERE ticker IN ({inl}) GROUP BY ticker) x "
        "ON x.ticker = o.ticker AND x.m = o.ingested_at")}
    yf_income: dict = {}
    for r in query("SELECT ticker, id, frequency, period_end, line_item, value FROM coreiq_yf_financials_income_statement "
                   "WHERE ticker IN ({inl}) AND line_item IN ('Total Revenue', 'Operating Income') AND period_end >= %s ORDER BY id",
                   today - timedelta(days=800)):
        yf_income.setdefault(r[0], []).append(r[1:])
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
    for t, d, v in query("SELECT ticker, asof_date, shares_outstanding FROM coreiq_yf_shares_outstanding "
                         "WHERE ticker IN ({inl}) AND asof_date >= %s", today - timedelta(days=640)):
        if v:
            shares.setdefault(("yf", t), []).append((day(d), float(v)))
    for t in shares:
        shares[t] = drop_odd_newest(sorted(shares[t], reverse=True), 1)
    yf_now = newest_per_ticker(query("SELECT ticker, day_date, close FROM coreiq_yf_time_series_daily WHERE ticker IN ({inl}) "
                                     "AND day_date >= %s AND close IS NOT NULL", today - timedelta(days=10)), 1, 2)
    yf_then = newest_per_ticker(query("SELECT ticker, day_date, close FROM coreiq_yf_time_series_daily WHERE ticker IN ({inl}) "
                                      "AND day_date BETWEEN %s AND %s AND close IS NOT NULL", today - timedelta(days=380),
                                      today - timedelta(days=355)), 1, 2, then_day)

    yf_tickers = {p["base"] for p in people if p["yf"]}   # a ticker two companies share (JD: JD.com, JD Sports)

    def known(v):
        return v not in (None, "", "None", "null")

    out: dict = {"annual": {}, "quarterly": {}, "as_of": {"market_value": iso(px_date), "market_value_prior": iso(then_day)}}
    for p in people:
        t, st = p["base"], stores.get(p["base"])
        av = not p["yf"]                               # Alpha Vantage tables hold SEC filers; Yahoo the rest
        may_yf = p["yf"] or t not in yf_tickers
        cap, now, then = (overview.get(t), px_now.get(t), px_then.get(t)) if av else (None, None, None)
        sh_now = shares.get(t, [(None, None)])[0][1] if av else None
        sh_then = next((v for d, v in shares.get(t, []) if d <= then_day), None) if av else None
        calc_now = now[1] * sh_now if now and sh_now else None
        calc_then = then[1] * sh_then if then and sh_then else None
        mv = float(cap) if cap else calc_now
        info = yf_info.get(t)
        if mv is None and may_yf and info and known(info[0]):   # Yahoo's market cap at today's rate
            money = SUBUNITS.get(info[1], (info[1],))[0]        # quoted in pence, the market cap is in pounds
            fx = rate(money, today)
            now, then = yf_now.get(t), yf_then.get(t)
            ys = shares.get(("yf", t), [])
            y_now = now[1] * ys[0][1] if now and ys else None
            y_then = then[1] * next((v for d, v in ys if d <= then_day), 0) if then and ys else None
            fx_then = rate(money, then_day)
            mv = in_usd(info[0], fx)
            calc_now, calc_then = (y_now, y_then * fx_then / fx) if y_now and y_then and fx and fx_then else (None, None)
        mine = income.get(t, []) if av else []
        annual, quarterly = statements(mine, "annual", rate), statements(mine, "quarterly", rate)
        if not annual and not quarterly and may_yf and t in yf_income:
            yf = yf_statements(yf_income[t], info[2], rate) if info and known(info[2]) else {}   # currency unknown: no figures
            annual, quarterly = yf.get("annual", []), yf.get("quarterly", [])
        per_store = None                               # latest fiscal year's revenue over the year-end store count
        if st and st["latest"] and st["as_of"] and annual and annual[0][1] and abs((st["as_of"] - annual[0][0]).days) <= 60:
            per_store = annual[0][1] / st["latest"]
        base = {"ticker": p["ticker"], "name": p["name"], "exchange": p["exchange"], "industry": p["industry"],
                "market_value": mv, "market_value_prior": mv * calc_then / calc_now if mv and calc_now and calc_then else None,
                "market_value_as_of": iso(now and now[0])}
        for period, items in (("annual", annual), ("quarterly", quarterly)):
            cur = items[0] if items else (None, None, None)
            old = (year_ago(items, cur[0], 335, 395) if items else None) or (None, None, None)
            out[period][p["key"]] = {**base, "revenue": cur[1], "revenue_prior": old[1], "revenue_growth": change(cur[1], old[1]),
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
            rows = sorted((data[period][p["key"]] for p in members(people, s["name"])),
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
