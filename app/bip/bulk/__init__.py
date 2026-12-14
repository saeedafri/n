"""Wave 8: every company's views from source tables read ONCE for all companies, in a separate low-priority process.

The `tables` contract (what the group modules code against)
----------------------------------------------------------
`load()` returns `tables`: {name: pandas.DataFrame} for every name in TABLES below, one frame per source table holding
ALL companies' rows, only the columns listed, in the SQL's ORDER BY.
  - `tables.of(name, "TGT")` → that company's rows (a DataFrame, same order; empty frame when none), from a per-table
    index built once. Another key: `tables.of("forex", "USD", key="from_currency")`, `tables.of("yf_income", sym, key="yf_symbol")`.
  - Row order = MySQL's for MIP's own query where ties matter (ties in id order: companies, estimates, ratings/sqft rows;
    forecasts are read in id order and sorted here, SORTED).
  - sqft_rows is EMPTY in the builder (all companies = ~1-1.5 h of cold server I/O for ~10 rows): a company's sqft rows
    are read on a user's first open of its Additional Data, with the SEC lookup (build_company.live_ratings, run by the
    builder); the parity harness reads them for the companies it tests.
  - dtypes: dates/datetimes → datetime64[ns] (missing NaT); numbers → float64 (missing NaN; DECIMAL is float(Decimal),
    exactly what MIP's code gets from float(row[...])), integer columns without NULLs → int64; text → object (None);
    the CATEGORY columns (ticker, line_item, report_type, ...) → pandas category. MIP's repository rows hold
    datetime.date / Decimal / None: convert with `.dt.date`, `pd.isna(v)` (NaN is truthy, unlike None).
  - Segments are NOT a table: read MIP's own segment store (`data.segment_store.read(t)`), never write it.
  - Need another column or table? Ask w8-infra (it owns TABLES); don't query the DB from a group module.
Group modules (bip/bulk/statements.py, outlook.py, extra.py) expose VIEWS = {key: fn(tables, ticker, period) -> doc | None}:
  key "header" → part "header" (period None); "<tab>" → "<tab>.<period>"; "<tab>.base" → "<tab>.<period>.base";
  period is "annual"/"quarterly" for company.PERIOD_TABS, else "na". The doc must equal what Wave 7's build_company
  stores under that name (the parity oracle); return None where Wave 7 stores nothing or None (a refused base, a
  quarterly base the view fell back from) — the reader treats both as "no doc".

The process
-----------
`start_process()` (core/app_startup.py, both entries, once per container) spawns `python -m bip.bulk build` at nice 19.
It holds <BIP_DATA_DIR>/company-builder.lock (a second one exits), loads the tables, computes every company's views and
writes them into build_company's SQLite store (one transaction per company: readers see the old or the new company,
never a mix), then every BIP_REFRESH_S checks the tables' UPDATE_TIME, reloads the moved ones, and recomputes only the
companies whose rows changed (per-company row hashes) or whose MIP segment-store file changed. The web process only
reads; a company not built yet shows nothing and asks the builder to put it first (`want`), and the page reruns when
it lands (store.wait_for, bip_app.py). A failed load (DB away) is tried again; the builder starts over, the store stays.

Parity: `python -m bip.bulk parity TGT WMT ...` compares every view of the bulk path with Wave 7's build_company output
(run once per company in a separate process with PERSIST=0, cached under <BIP_DATA_DIR>/oracle; --fresh rebuilds).
"""
from __future__ import annotations

import fcntl
import importlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from bip import store

log = logging.getLogger("bip.bulk")

# ── the contract: name → SQL (columns = its SELECT list) ────────────────────────────────────────────────────────────
TABLES = {
    "companies": "SELECT ticker, name, name_coresight, exchange, exchange_acronym, source, primary_industry_coresight, "
                 "country_of_incorporation, cik, listing_status FROM coreiq_companies ORDER BY id",
    # latest row per ticker (MIP: ORDER BY fetched_at_utc / ingested_at DESC LIMIT 1)
    "av_overview": "SELECT ticker, name, exchange, currency, country, sector, industry, company_description, official_site, "
                   "fiscal_year_end, cik, market_capitalization, pe_ratio, eps, dividend_yield, analyst_target_price, raw_json, "
                   "fetched_at_utc FROM (SELECT o.*, ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY fetched_at_utc DESC) AS rn "
                   "FROM coreiq_av_company_overview o) x WHERE rn = 1 ORDER BY ticker",
    "yf_overview": "SELECT o.ticker, o.yf_symbol, o.company_name, o.payload_json, o.ingested_at FROM coreiq_yf_company_overview o "
                   "JOIN (SELECT ticker, MAX(ingested_at) AS d FROM coreiq_yf_company_overview GROUP BY ticker) m "
                   "ON o.ticker = m.ticker AND o.ingested_at = m.d ORDER BY o.ticker",
    "executives": "SELECT ticker, executive_name, position, compensation_year, salary, bonus, stock_awards, total_compensation "
                  "FROM coreiq_executives_compensation ORDER BY ticker, compensation_year DESC",
    # every trading day with a close (packed server-side, one row per ticker: 3.2 M rows decode in 0.7 CPU-s, not 17):
    # frame columns ticker, day_date, close. The latest bar's raw_json is in av_quote / yf_quote.
    "av_prices": "SELECT ticker, GROUP_CONCAT(TO_DAYS(day_date), ':', close ORDER BY day_date SEPARATOR ',') AS days "
                 "FROM coreiq_av_time_series_daily WHERE close IS NOT NULL GROUP BY ticker ORDER BY ticker",
    "yf_prices": "SELECT ticker, GROUP_CONCAT(TO_DAYS(day_date), ':', close ORDER BY day_date SEPARATOR ',') AS days "
                 "FROM coreiq_yf_time_series_daily WHERE close IS NOT NULL GROUP BY ticker ORDER BY ticker",
    "av_quote": "SELECT t.ticker, t.day_date, t.close, t.raw_json FROM coreiq_av_time_series_daily t JOIN (SELECT ticker, "
                "MAX(day_date) AS d FROM coreiq_av_time_series_daily GROUP BY ticker) m ON t.ticker = m.ticker AND t.day_date = m.d "
                "ORDER BY t.ticker",
    "yf_quote": "SELECT t.ticker, t.yf_symbol, t.day_date, t.close, t.raw_json FROM coreiq_yf_time_series_daily t JOIN (SELECT "
                "ticker, MAX(day_date) AS d FROM coreiq_yf_time_series_daily GROUP BY ticker) m ON t.ticker = m.ticker "
                "AND t.day_date = m.d ORDER BY t.ticker",
    "av_shares": "SELECT ticker, report_date, shares_outstanding_basic, shares_outstanding_diluted FROM coreiq_av_shares_outstanding "
                 "ORDER BY ticker, report_date",
    "yf_shares": "SELECT ticker, yf_symbol, asof_date, shares_outstanding FROM coreiq_yf_shares_outstanding ORDER BY ticker, asof_date",
    "forex": "SELECT from_currency, to_currency, day_date, close FROM coreiq_av_forex_daily ORDER BY from_currency, to_currency, day_date",
    # AV statements: every typed column (MIP builds its raw_json dicts from these). raw_json itself is not read: key
    # stats' diluted EPS keys come extracted (JSON text, json.loads it), and the latest annual balance raw_json is av_balance_raw.
    "av_income": "SELECT ticker, report_type, fiscal_date_ending, reported_currency, gross_profit, total_revenue, cost_of_revenue, "
                 "cost_of_goods_and_services_sold, operating_income, selling_general_and_administrative, research_and_development, "
                 "operating_expenses, investment_income_net, net_interest_income, interest_income, interest_expense, "
                 "non_interest_income, other_non_operating_income, depreciation, depreciation_and_amortization, income_before_tax, "
                 "income_tax_expense, interest_and_debt_expense, net_income_from_continuing_operations, "
                 "comprehensive_income_net_of_tax, ebit, ebitda, net_income, JSON_EXTRACT(raw_json, '$.dilutedEPS') AS raw_diluted_eps, "
                 "JSON_EXTRACT(raw_json, '$.dilutedEps') AS raw_diluted_eps2 FROM coreiq_av_financials_income_statement "
                 "ORDER BY ticker, report_type, fiscal_date_ending",
    "av_balance": "SELECT ticker, report_type, fiscal_date_ending, reported_currency, total_assets, total_current_assets, "
                  "cash_and_cash_equivalents_at_carrying_value, cash_and_short_term_investments, inventory, current_net_receivables, "
                  "total_non_current_assets, property_plant_equipment, accumulated_depreciation_amortization_ppe, intangible_assets, "
                  "intangible_assets_excluding_goodwill, goodwill, investments, long_term_investments, short_term_investments, "
                  "other_current_assets, other_non_current_assets, total_liabilities, total_current_liabilities, "
                  "current_accounts_payable, deferred_revenue, current_debt, short_term_debt, total_non_current_liabilities, "
                  "capital_lease_obligations, long_term_debt, current_long_term_debt, long_term_debt_noncurrent, "
                  "short_long_term_debt_total, other_current_liabilities, other_non_current_liabilities, total_shareholder_equity, "
                  "treasury_stock, retained_earnings, common_stock, common_stock_shares_outstanding "
                  "FROM coreiq_av_financials_balance_sheet ORDER BY ticker, report_type, fiscal_date_ending",
    "av_balance_raw": "SELECT b.ticker, b.fiscal_date_ending, b.raw_json FROM coreiq_av_financials_balance_sheet b JOIN (SELECT "
                      "ticker, MAX(fiscal_date_ending) AS d FROM coreiq_av_financials_balance_sheet WHERE report_type = 'annual' "
                      "GROUP BY ticker) m ON b.ticker = m.ticker AND b.fiscal_date_ending = m.d WHERE b.report_type = 'annual' "
                      "ORDER BY b.ticker",
    "av_cash": "SELECT ticker, report_type, fiscal_date_ending, reported_currency, operating_cashflow, payments_for_operating_activities, "
               "proceeds_from_operating_activities, change_in_operating_liabilities, change_in_operating_assets, "
               "depreciation_depletion_and_amortization, capital_expenditures, change_in_receivables, change_in_inventory, profit_loss, "
               "cashflow_from_investment, cashflow_from_financing, proceeds_from_repayments_of_short_term_debt, "
               "payments_for_repurchase_of_common_stock, payments_for_repurchase_of_equity, payments_for_repurchase_of_preferred_stock, "
               "dividend_payout, dividend_payout_common_stock, dividend_payout_preferred_stock, proceeds_from_issuance_of_common_stock, "
               "proceeds_from_lt_debt_and_capital_net, proceeds_from_issuance_of_preferred_stock, proceeds_from_repurchase_of_equity, "
               "proceeds_from_sale_of_treasury_stock, change_in_cash_and_cash_equivalents, change_in_exchange_rate, net_income "
               "FROM coreiq_av_financials_cash_flow ORDER BY ticker, report_type, fiscal_date_ending",
    # YF statements stay long (MIP pivots them with MAX(CASE line_item ...) GROUP BY period_end)
    "yf_income": "SELECT ticker, yf_symbol, frequency, period_end, line_item, value FROM coreiq_yf_financials_income_statement "
                 "ORDER BY ticker, frequency, period_end",
    "yf_balance": "SELECT ticker, yf_symbol, frequency, period_end, line_item, value FROM coreiq_yf_financials_balance_sheet "
                  "ORDER BY ticker, frequency, period_end",
    "yf_cash": "SELECT ticker, yf_symbol, frequency, period_end, line_item, value FROM coreiq_yf_financials_cash_flow "
               "ORDER BY ticker, frequency, period_end",
    "av_estimates": "SELECT ticker, estimate_date, horizon, eps_est_avg, eps_est_high, eps_est_low, eps_est_analyst_count, "
                    "eps_est_avg_7d_ago, eps_est_avg_30d_ago, eps_est_avg_60d_ago, eps_est_avg_90d_ago, eps_rev_up_7d, eps_rev_down_7d, "
                    "eps_rev_up_30d, eps_rev_down_30d, rev_est_avg, rev_est_high, rev_est_low, rev_est_analyst_count, fetched_at_utc "
                    "FROM coreiq_av_financials_earnings_estimates ORDER BY ticker, estimate_date, id",
    "yf_estimates": "SELECT ticker, yf_symbol, run_id, estimate_type, period_label, metric, value, ingested_at "
                    "FROM coreiq_yf_financials_earnings_estimates ORDER BY ticker, id",
    # every MIP query filters metric = 'total_revenue'. Read in primary-key order and sorted here (SORTED): the server's
    # filesort of these compressed tables takes ~100 s and its metric index ~117 s; the scan 0.2-1 s
    "forecasts": "SELECT ticker, fiscal_year, forecast_date, model_key, value_millions, is_best_model, is_ensemble, mape, periods_ahead, "
                 "computed_at, last_actual_date FROM coreiq_model_forecasts FORCE INDEX (PRIMARY) WHERE metric = 'total_revenue'",
    "forecasts_q": "SELECT ticker, fiscal_year, fiscal_quarter, forecast_date, model_key, value_millions, is_best_model, is_ensemble, "
                   "mape, periods_ahead, computed_at, last_actual_date FROM coreiq_model_forecasts_quarterly "
                   "FORCE INDEX (PRIMARY) WHERE metric = 'total_revenue'",
    # Additional Data: RatingsDataRepository._ALL_ROWS_QUERY without its ticker filter (built from MIP's own text at load)
    "ratings_rows": None,
    # companies with any filing rows (segments: "no store file but rows exist")
    "filing_tickers": "SELECT DISTINCT ticker FROM coreiq_filing_metrics_v5 ORDER BY ticker",
    # square footage facts: RatingsDataRepository._SQFT_DB_QUERY through the ticker index, BATCH tickers per query. The
    # builder leaves it EMPTY (all companies = ~1-1.5 h of cold server I/O for ~10 rows): as on MIP's page, a company's
    # sqft rows are read on a user's first open of its Additional Data (with the SEC lookup, build_company.live_ratings).
    # The parity harness reads it for the companies it tests.
    "sqft_rows": None,
}
CATEGORY = {"ticker", "yf_symbol", "report_type", "reported_currency", "frequency", "line_item", "horizon", "run_id",
            "estimate_type", "period_label", "metric", "model_key", "from_currency", "to_currency", "currency", "exchange",
            "exchange_acronym", "source", "doc_type", "unit_ref", "period_type", "statement_type", "listing_status"}
SORTED = {"forecasts": ["ticker", "fiscal_year", "model_key"],          # = ORDER BY these, id (stable sort of
           "forecasts_q": ["ticker", "fiscal_year", "fiscal_quarter", "model_key"]}   # rows read in id order)
BATCHED = {"sqft_rows"}                             # read BATCH tickers per query through the ticker index
BATCH = 5                                            # ~6-9 s of cold server I/O per ticker: one query stays < read_timeout
PACKED = {"av_prices", "yf_prices"}                 # (ticker, "TO_DAYS:close,...") rows, unpacked by read_packed
GROUPS = ("statements", "outlook", "extra")
PRIORITY = ("M,WMT,TGT,COST,AMZN,HD,LOW,BBY,KSS,JWN,GAP,TJX,ROST,BURL,DG,DLTR,KR,ULTA,LULU,NKE,DKS,BJ,ANF,AEO,"
            "URBN,WSM,RH,BBWI,VSCO,FL,SFM,ACI,CVS,WBA,EBAY,ETSY,W,CHWY,ORLY,AZO").split(",")
CONNECTIONS = int(os.environ.get("BIP_BUILD_CONNECTIONS", "4"))
QUIET_S = 60                                         # a moved table is reloaded once its UPDATE_TIME held this long
APP_DIR = Path(__file__).resolve().parents[2]
LOCK = store.DATA_DIR / "company-builder.lock"
LOAD_TIMES: dict = {}                                # name → {"s", "cpu_s", "rows", "mb"} of the last load


def sql_of(name: str) -> str:
    if TABLES[name]:
        return TABLES[name]
    from data.repository import RatingsDataRepository as R
    mip = R._ALL_ROWS_QUERY if name == "ratings_rows" else R._SQFT_DB_QUERY
    sql = re.sub(r"WHERE ticker = :ticker\s+AND", "WHERE ticker IN %s AND" if name in BATCHED else "WHERE", mip)
    if ":ticker" in sql:
        raise RuntimeError(f"{name}: MIP's query changed, the bulk load needs its WHERE clause")
    # MIP's per-ticker read walks the ticker index, so ties come back in id order: keep that order
    return re.sub(r"ORDER BY (.*?)\s*$", r"ORDER BY ticker, \1, id ASC", sql.rstrip(), flags=re.S)


def sources(name: str) -> set:
    """The DB tables a frame reads (for UPDATE_TIME change detection)."""
    return set(re.findall(r"\b(coreiq_\w+)", sql_of(name)))


class Tables(dict):
    """{name: DataFrame}; `of(name, value, key="ticker")` → the rows whose `key` equals value."""
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.index: dict = {}

    def of(self, name: str, value, key: str = "ticker") -> pd.DataFrame:
        frame = self[name]
        found = self.index.get((name, key))
        if found is None:
            found = self.index[name, key] = frame.groupby(key, observed=True, sort=False).indices
        rows = found.get(value)
        return frame.iloc[rows] if rows is not None else frame.iloc[:0]

    def __setitem__(self, name, frame):
        super().__setitem__(name, frame)
        for k in [k for k in self.index if k[0] == name]:
            del self.index[k]


# ── loading ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def connection():
    """A raw read-only PyMySQL connection from MIP's own engine (SSL, credentials from the env)."""
    from bip import legacy
    from core.database import db_manager
    legacy.refuse_writes()
    db_manager.connect()
    conn = db_manager._read_engine.raw_connection()
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")
    return conn


def column(name: str, values: list, kind: str, codes: dict | None):
    if codes is not None:
        return np.fromiter((-1 if v is None else codes.setdefault(v, len(codes)) for v in values), np.int32, len(values))
    if kind == "date":
        return np.array(values, dtype="datetime64[ns]")
    if kind == "number":
        return np.array([np.nan if v is None else float(v) for v in values], dtype=np.float64)
    if kind == "json":
        return np.array([None if v is None else json.loads(v) for v in values], dtype=object)
    return np.array(values, dtype=object)


def kind_of(name: str, type_code: int) -> str:
    from pymysql.constants import FIELD_TYPE as F
    if name.startswith("raw_diluted_eps"):
        return "json"
    if type_code in (F.DATE, F.DATETIME, F.TIMESTAMP, F.NEWDATE):
        return "date"
    if type_code in (F.TINY, F.SHORT, F.LONG, F.LONGLONG, F.INT24, F.FLOAT, F.DOUBLE, F.DECIMAL, F.NEWDECIMAL, F.YEAR):
        return "number"
    return "text"


EPOCH_DAYS = 719528                                  # TO_DAYS('1970-01-01')


def read_packed(cur) -> pd.DataFrame:
    names, codes, days, closes = [], [], [], []
    for ticker, packed in cur:
        pairs = np.array(packed.replace(":", ",").split(","), dtype=np.float64).reshape(-1, 2)
        codes.append(np.full(len(pairs), len(names), dtype=np.int32))
        names.append(ticker)
        days.append(pairs[:, 0].astype(np.int64) - EPOCH_DAYS)
        closes.append(pairs[:, 1])
    join = lambda parts, dtype: np.concatenate(parts) if parts else np.array([], dtype=dtype)
    return pd.DataFrame({"ticker": pd.Categorical.from_codes(join(codes, np.int32), categories=names),
                         "day_date": join(days, np.int64).astype("datetime64[D]").astype("datetime64[ns]"),
                         "close": join(closes, np.float64)})


def read_rows(cur) -> pd.DataFrame:
    """A result set streamed in chunks (no full list of row tuples in memory), as typed columns."""
    cols = [d[0] for d in cur.description]
    kinds = [kind_of(c, d[1]) for c, d in zip(cols, cur.description)]
    integer = [d[1] in (1, 2, 3, 8, 9, 13) for d in cur.description]
    codes = {c: {} for c in cols if c in CATEGORY}
    parts = {c: [] for c in cols}
    while chunk := cur.fetchmany(50_000):
        for c, k, values in zip(cols, kinds, zip(*chunk)):
            parts[c].append(column(c, list(values), k, codes.get(c)))
    out = {}
    for c, k, whole in zip(cols, kinds, integer):
        arr = np.concatenate(parts.pop(c)) if parts.get(c) else np.array([], dtype=object)
        if c in codes:
            out[c] = pd.Categorical.from_codes(arr, categories=list(codes[c])) if len(arr) else pd.Categorical([])
        elif k == "number" and whole and len(arr) and not np.isnan(arr).any():
            out[c] = arr.astype(np.int64)
        else:
            out[c] = arr
    return pd.DataFrame(out, columns=cols)


def read_table(name: str, tickers=None) -> pd.DataFrame:
    """One frame; a BATCHED frame for `tickers` only (default: every company in coreiq_companies)."""
    import pymysql.cursors
    started, cpu = time.perf_counter(), time.thread_time()
    conn = connection()
    try:
        with conn.cursor(pymysql.cursors.SSCursor) as cur:
            if name in BATCHED:
                if tickers is None:
                    cur.execute("SELECT DISTINCT ticker FROM coreiq_companies ORDER BY ticker")
                    tickers = [t for (t,) in cur]
                tickers = sorted(tickers) or [""]     # none: an empty frame with the columns
                frames = []
                for at in range(0, len(tickers), BATCH):
                    cur.execute(sql_of(name), (tuple(tickers[at:at + BATCH]),))
                    frames.append(read_rows(cur))
                frame = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
                for c in CATEGORY & set(frame.columns):
                    frame[c] = frame[c].astype("category")
            else:
                if name in PACKED:
                    cur.execute("SET SESSION group_concat_max_len = 1000000000")
                cur.execute(sql_of(name))
                frame = read_packed(cur) if name in PACKED else read_rows(cur)
    finally:
        conn.close()
    if name in SORTED:                                # strings compared case-blind, as MySQL's _ci collation
        text = lambda c: c.astype(object).str.lower() if c.dtype == object or isinstance(c.dtype, pd.CategoricalDtype) else c
        frame = frame.sort_values(SORTED[name], kind="stable", key=text, ignore_index=True)
    LOAD_TIMES[name] = {"s": round(time.perf_counter() - started, 2), "cpu_s": round(time.thread_time() - cpu, 2),
                        "rows": len(frame), "mb": round(frame.memory_usage(deep=True).sum() / 1e6, 1)}
    return frame


def read_again(name: str, tickers=None, tries: int = 3) -> pd.DataFrame:
    """read_table, tried again after a dropped connection or a timeout (VPN, a busy server)."""
    for attempt in range(tries):
        try:
            return read_table(name, tickers)
        except Exception:
            if attempt == tries - 1:
                raise
            log.exception("bip bulk read %s failed, again in 15 s", name)
            time.sleep(15)


def load(names=None, connections: int = CONNECTIONS, tickers=None) -> Tables:
    """Every frame in TABLES (or `names`), `connections` at a time, the biggest first; BATCHED frames (sqft_rows) only
    for `tickers` when given (all companies otherwise: ~1-1.5 h of cold server I/O)."""
    names = list(names or TABLES)
    order = sorted(names, key=lambda n: -(n in BATCHED) * 4 - ("prices" in n) * 2 - ("yf_" in n or "forecasts_q" in n))
    with ThreadPoolExecutor(connections, thread_name_prefix="bip-bulk-load") as pool:
        frames = dict(zip(order, pool.map(lambda n: read_again(n, tickers if n in BATCHED else None), order)))
    return Tables({n: frames[n] for n in names})


# ── views ───────────────────────────────────────────────────────────────────────────────────────────────────────────
def views() -> dict:
    """{key: fn} from every group module that exists (statements, outlook, extra)."""
    found = {}
    for group in GROUPS:
        try:
            module = importlib.import_module(f"bip.bulk.{group}")
        except ModuleNotFoundError as e:
            if e.name != f"bip.bulk.{group}":
                raise
            continue
        found.update(module.VIEWS)
    return found


def periods(key: str):
    from bip import company
    tab = key.split(".")[0]
    return (None,) if tab == "header" else ("annual", "quarterly") if tab in company.PERIOD_TABS else ("na",)


def part_name(key: str, period) -> str:
    if period is None:
        return key
    return f"{key[:-5]}.{period}.base" if key.endswith(".base") else f"{key}.{period}"


ERRORS: dict = {}                                    # "TGT income_statement.annual" → last exception text


def compute(tables: Tables, t: str, fns: dict) -> dict:
    """{part name: doc} for one company from the given VIEWS."""
    docs = {}
    for key, fn in fns.items():
        for period in periods(key):
            name = part_name(key, period)
            try:
                doc = fn(tables, t, period)
            except Exception as e:
                ERRORS[f"{t} {name}"] = f"{type(e).__name__}: {e}"
                log.exception("bip bulk %s %s", t, name)
                continue
            if doc is not None:
                docs[name] = doc
    return docs


# ── the store: build_company's SQLite, one transaction per company ─────────────────────────────────────────────────
def save(t: str, docs: dict, keys) -> None:
    """Replace the company's parts of the tabs in `keys` with `docs` in one transaction (atomic for readers)."""
    import zlib
    from bip import build_company as bc
    tabs = {k.split(".")[0] for k in keys}
    prefix = f"v1/md/{t}/"
    rows = [(prefix + n, t, time.time(), zlib.compress(json.dumps(d, separators=(",", ":"), default=str).encode(), 6))
            for n, d in docs.items()]
    with bc.WRITE_LOCK, bc.db() as conn:
        old = [n for (n,) in conn.execute("SELECT name FROM part WHERE ticker = ?", (t,))
               if n[len(prefix):].split(".")[0] in tabs]
        conn.executemany("DELETE FROM part WHERE name = ?", [(n,) for n in old])
        conn.executemany("INSERT OR REPLACE INTO part VALUES (?, ?, ?, ?)", rows)
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"built:{t}", bc.VERSION))


def want_dir() -> Path:
    from bip import build_company as bc
    return bc.LIVE_DIR / "want"


COMPANY_WANTS = ("build", "sec")


def want(t: str, what: str = "build") -> None:
    """Ask the builder to do a company next ("build"; "sec": Additional Data with the live SEC lookup; "news"/"calls":
    its build_news file). Web process."""
    folder = want_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{t}.{what}").touch()


def wanted(kinds=COMPANY_WANTS) -> list[tuple[str, str]]:
    """The asks of these kinds, oldest first (taken: their files are removed)."""
    folder = want_dir()
    if not folder.exists():
        return []
    found = [p for p in folder.iterdir() if p.name.rsplit(".", 1)[-1] in kinds]
    try:
        found.sort(key=lambda p: p.stat().st_mtime)
    except FileNotFoundError:                         # taken meanwhile by the other thread's kinds: next round
        return []
    for p in found:
        p.unlink(missing_ok=True)
    return [tuple(p.name.rsplit(".", 1)) for p in found if "." in p.name]


# ── change detection ────────────────────────────────────────────────────────────────────────────────────────────────
def signatures(name: str, frame: pd.DataFrame) -> dict:
    """{ticker: hash of its rows} ("*" for frames without a ticker: forex moves every company)."""
    if "ticker" not in frame.columns:
        return {"*": int(pd.util.hash_pandas_object(frame, index=False).sum()) if len(frame) else 0}
    hashed = pd.util.hash_pandas_object(frame.astype({c: object for c in frame.columns if c in CATEGORY}), index=False)
    return hashed.groupby(frame["ticker"].astype(object).values).sum().astype(np.int64).to_dict()


def segment_marks(tickers) -> dict:
    """{ticker: mtime of MIP's segment-store file} (MIP refreshes it; a change recomputes the company)."""
    from data import segment_store
    marks = {}
    for t in tickers:
        path = segment_store._path(t)
        try:
            marks[t] = os.stat(path).st_mtime if path else 0
        except OSError:
            marks[t] = 0
    return marks


# ── the builder process ─────────────────────────────────────────────────────────────────────────────────────────────
def start_process() -> None:
    """Spawn the builder once per container (core/app_startup.py). BIP_BUILD=0: never."""
    if os.environ.get("BIP_BUILD", "1") == "0":
        return
    store.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a") as probe:                    # held: a builder already runs for this data dir
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe, fcntl.LOCK_UN)
        except OSError:
            return
    out = open(store.DATA_DIR / "builder.log", "a")
    subprocess.Popen([sys.executable, "-m", "bip.bulk", "build"], cwd=APP_DIR, stdout=out, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, env={**os.environ, "BIP_PARENT_PID": str(os.getpid())})


def log_line(what: str, ms: float, details: str) -> None:
    from utils.server_logger import log_timing
    log_timing(what, ms, details)
    print(f"[TIMING] {what} | {ms:.0f}ms | {details}", flush=True)


def peak_mb() -> float:
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1e6 if sys.platform == "darwin" else peak / 1e3


class Builder:
    def __init__(self):
        self.tables = Tables()
        self.marks: dict = {}                        # name → {ticker: hash}
        self.times: dict = {}                        # DB table → UPDATE_TIME the frames were read at
        self.quiet: dict = {}                        # DB table → (UPDATE_TIME seen, since)
        self.segments: dict = {}
        self.fns = views()
        self.mark = 0                                # filing_metrics MAX(id) seen: opened companies' Additional Data follows it

    def put(self, name: str, frame: pd.DataFrame) -> set:
        """Swap one frame in; the companies whose rows changed ("*": every company)."""
        self.tables[name] = frame
        marks, old = signatures(name, frame), self.marks.get(name, {})
        self.marks[name] = marks
        if "*" in marks:
            return {"*"} if marks != old else set()
        return {t for t in marks.keys() | old.keys() if marks.get(t) != old.get(t)}

    def tickers(self) -> list[str]:
        from bip import build_company as bc
        listed = [c["t"] for c in bc.companies()]
        return [t for t in PRIORITY if t in listed] + [t for t in listed if t not in PRIORITY]

    def build(self, todo, kind: str) -> None:
        from bip import build_company as bc
        started, failed, computing, saving = time.perf_counter(), 0, 0.0, 0.0
        done = set()
        queue, looked_up = list(dict.fromkeys(todo)), 0
        while True:
            for t, what in wanted():                 # a visitor's company goes first
                if what == "sec":
                    self.sec(t)
                    looked_up += 1
                elif t not in done:
                    queue.insert(0, t)
            if not queue:
                break
            t = queue.pop(0)
            if t in done:
                continue
            done.add(t)
            fns = self.fns
            if bc.meta(f"sec:{t}"):                  # Additional Data built with SEC: kept, redone by `sec`
                fns = {k: f for k, f in fns.items() if k.split(".")[0] != "ratings"}
            for k in [k for k in ERRORS if k.startswith(f"{t} ")]:
                del ERRORS[k]
            at = time.perf_counter()
            try:
                docs = compute(self.tables, t, fns)
                at, computing = time.perf_counter(), computing + time.perf_counter() - at
                save(t, docs, fns)
                saving += time.perf_counter() - at
            except Exception:
                log.exception("bip bulk save %s", t)
                failed += 1
            failed += any(k.startswith(f"{t} ") for k in ERRORS)
            if len(done) % 50 == 0:
                print(f"bip bulk {kind}: {len(done)} companies, {time.perf_counter() - started:.0f} s, failed {failed}, "
                      f"peak {peak_mb():.0f} MB", flush=True)
        if not done and not looked_up:
            return
        took = (time.perf_counter() - started) * 1000
        log_line("BIP_BULK_PASS", took, f"kind={kind} companies={len(done)} sec={looked_up} failed={failed} views={len(self.fns)} "
                                        f"compute_s={computing:.1f} save_s={saving:.1f} peak_mb={peak_mb():.0f}")
        if done:
            bc.snapshot()

    def sec(self, t: str) -> None:
        """Additional Data with the old page's live SEC lookup (Wave 7's path, the lead's decision), here, not in the web."""
        from bip import build_company as bc
        bc.SEC_TRIED.discard(t)
        bc.live_ratings(t)
        bc.clear_caches()
        bc.set_meta(f"sec_done:{t}", str(time.time()))

    def load(self, names) -> set:
        """Reload frames; the companies whose rows changed (all of them for a frame without tickers)."""
        names = list(names)
        started = time.perf_counter()
        fresh = load(names)
        changed = set()
        for name in names:
            changed |= self.put(name, fresh[name])
        log_line("BIP_BULK_LOAD", (time.perf_counter() - started) * 1000,
                 " ".join(f"{n}={LOAD_TIMES[n]['s']}s/{LOAD_TIMES[n]['rows']}" for n in names))
        return changed

    def moved(self) -> set:
        """Frames whose DB tables were written and then stayed quiet QUIET_S."""
        now = store.update_times({s for n in TABLES for s in sources(n)})
        ready = set()
        for table, stamp in now.items():
            if stamp == self.times.get(table):
                continue
            seen, since = self.quiet.get(table, (None, time.time()))
            if seen != stamp:
                self.quiet[table] = (stamp, time.time())
            elif time.time() - since >= QUIET_S:
                ready.add(table)
        for table in ready:
            self.times[table] = now[table]
            self.quiet.pop(table, None)
        return {n for n in TABLES if sources(n) & ready}

    def run(self) -> None:
        tickers = self.tickers()
        self.times = store.update_times({s for n in TABLES for s in sources(n)})   # before the read: later writes are seen
        self.load(set(TABLES) - BATCHED)
        self.put("sqft_rows", read_table("sqft_rows", []))   # empty: read on a user's first open (build_company.live_ratings)
        self.mark = filing_max_id()
        self.segments = segment_marks(tickers)
        if not self.fns:
            log_line("BIP_BULK_PASS", 0, "kind=first companies=0 (no group module yet)")
        else:
            self.build(tickers, "first")
        parent = int(os.environ.get("BIP_PARENT_PID") or 0)
        while True:
            for _ in range(int(store.REFRESH_S)):
                time.sleep(1)
                if parent and not alive(parent):
                    return
                if self.fns and want_dir().exists() and any(p.name.rsplit(".", 1)[-1] in COMPANY_WANTS for p in want_dir().iterdir()):
                    self.build([], "wanted")
            tickers = self.tickers()
            moved = self.moved()
            changed = self.load(moved - BATCHED) if moved - BATCHED else set()
            marks = segment_marks(tickers)
            changed |= {t for t in tickers if marks.get(t) != self.segments.get(t)}
            self.segments = marks
            if "ratings_rows" in moved:              # opened companies' Additional Data (SEC + sqft) follows their rows
                from bip import build_company as bc
                top = filing_max_id()
                touched = set(filing_tickers_since(self.mark)) if top != self.mark else set()
                self.mark = top
                for t in [t for t in tickers if (t in changed or t in touched) and bc.meta(f"sec:{t}")]:
                    self.sec(t)
            if changed and self.fns:
                self.build(tickers if "*" in changed else [t for t in tickers if t in changed], "refresh " + ",".join(sorted(moved)))


def filing_max_id() -> int:
    conn = connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT MAX(id) FROM coreiq_filing_metrics_v5")
            return int(cur.fetchone()[0] or 0)
    finally:
        conn.close()


def filing_tickers_since(mark: int) -> list[str]:
    """Tickers with filing_metrics rows added after `mark` (a primary-key range, as segment_store's watermark)."""
    conn = connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT ticker FROM coreiq_filing_metrics_v5 WHERE id > %s", (mark,))
            return [t for (t,) in cur.fetchall() if t]
    finally:
        conn.close()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main_build() -> None:
    os.nice(19)
    store.DATA_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return                                        # another builder owns this data dir
    os.environ["BIP_BUILD"] = "0"                     # this process never spawns another builder
    os.environ["BIP_BULK_PROCESS"] = "1"
    from core.ssl_setup import ensure_ca_cert
    ensure_ca_cert()
    store.BUILDING.on = True
    store.load_providers()                            # starts store's warm thread here: macro, sector, fx, calendar, news, calls
    threading.Thread(target=serve_wants, name="bip-wants", daemon=True).start()
    parent = int(os.environ.get("BIP_PARENT_PID") or 0)
    while not parent or alive(parent):                # a failed load (DB away) starts over; pages keep the last store
        try:
            Builder().run()
            return
        except Exception:
            log.exception("bip bulk builder failed, starting over in 60 s")
            log_line("BIP_BULK_FAILED", 0, "starting over in 60 s")
            time.sleep(60)


def serve_wants() -> None:
    """A visitor's company news / calls file, built within a second of the ask (the warm thread's pass may be minutes)."""
    from bip import build_news
    store.BUILDING.on = store.DIRECT.on = True
    while True:
        for t, what in wanted(("news", "calls")):
            try:
                build_news.build_now(what, t)
            except Exception:
                log.exception("bip wanted %s %s", what, t)
        time.sleep(1)


# ── parity harness ──────────────────────────────────────────────────────────────────────────────────────────────────
ORACLE_DIR = Path(os.environ.get("BIP_ORACLE_DIR") or store.DATA_DIR / "oracle")


def oracle(t: str) -> None:
    """Wave 7's build_company output for one company (DB rows only for Additional Data, as its builder), as JSON."""
    from bip import build_company as bc
    store.BUILDING.on = True
    docs = bc.build_parts(t)
    ORACLE_DIR.mkdir(parents=True, exist_ok=True)
    path = ORACLE_DIR / f"{t}.json"
    path.with_suffix(".tmp").write_text(json.dumps(docs, default=str))
    os.replace(path.with_suffix(".tmp"), path)


def plain(doc):
    """JSON round trip without volatile fields (built_at), so both sides compare as stored."""
    doc = json.loads(json.dumps(doc, default=str))
    if isinstance(doc, dict):
        doc.pop("built_at", None)
    return doc


def differences(a, b, path="", out=None, limit=8) -> list:
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(a.keys() | b.keys(), key=str):
            if k not in a or k not in b:
                out.append(f"{path}/{k}: {'missing in bulk' if k not in b else 'only in bulk'}")
            else:
                differences(a[k], b[k], f"{path}/{k}", out, limit)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} items in oracle, {len(b)} in bulk")
        for i, (x, y) in enumerate(zip(a, b)):
            differences(x, y, f"{path}[{i}]", out, limit)
    elif a != b:
        out.append(f"{path}: oracle {json.dumps(a)[:120]} != bulk {json.dumps(b)[:120]}")
    return out[:limit]


def parity(tickers: list[str], fresh: bool = False, keys=None) -> dict:
    """Every view of the bulk path vs Wave 7's per-company output; prints and returns {ticker: {name: diffs}}."""
    todo = [t for t in tickers if fresh or not (ORACLE_DIR / f"{t}.json").exists()]
    for t in todo:                                    # slowly, one at a time, each in its own process
        started = time.perf_counter()
        subprocess.run([sys.executable, "-m", "bip.bulk", "oracle", t], cwd=APP_DIR, check=False,
                       env={**os.environ, "PERSIST": "0"})   # MIP's disk cache can hold rows
                                                                  # the table no longer has (overwritten in place)
        print(f"oracle {t}: {time.perf_counter() - started:.0f} s", flush=True)
    fns = views()
    if keys:
        fns = {k: f for k, f in fns.items() if k in keys}
    started = time.perf_counter()
    tables = load(tickers=tickers)
    print(f"bulk load {time.perf_counter() - started:.0f} s", flush=True)
    report, counts = {}, {"equal": 0, "different": 0}
    for t in tickers:
        path = ORACLE_DIR / f"{t}.json"
        if not path.exists():
            print(f"{t}: no oracle (its build failed)")
            continue
        want_docs = json.loads(path.read_text())
        got = compute(tables, t, fns)
        names = {part_name(k, p) for k in fns for p in periods(k)}
        report[t] = {}
        for name in sorted(names):
            a, b = plain(want_docs.get(name)), plain(got.get(name))
            diffs = [] if a == b else differences(a, b) or ["(differs)"]
            counts["different" if diffs else "equal"] += 1
            report[t][name] = diffs
            print(f"{t} {name}: {'equal' if not diffs else 'DIFFERENT'}")
            for d in diffs:
                print(f"    {d}")
    print(f"total: {counts['equal']} equal, {counts['different']} different; errors: {len(ERRORS)}")
    for k, v in list(ERRORS.items())[:20]:
        print(f"  error {k}: {v}")
    return report


def cli(argv) -> None:
    from dotenv import load_dotenv
    load_dotenv(APP_DIR.parent / ".env")
    command, args = (argv[0] if argv else "build"), argv[1:]
    if command == "build":
        main_build()
    elif command == "oracle":
        from core.ssl_setup import ensure_ca_cert
        ensure_ca_cert()
        oracle(args[0])
    elif command == "parity":
        fresh = "--fresh" in args
        parity([a for a in args if not a.startswith("--")], fresh)
    else:
        raise SystemExit("usage: python -m bip.bulk build | oracle T | parity [--fresh] T ...")
