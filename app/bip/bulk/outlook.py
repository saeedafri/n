"""Wave 8 (w8-b): Estimates, Forecasting (annual + quarterly), Additional Data (ratings, view and base) and Company
Profile, from the bulk `tables` (bip/bulk/__init__.py) with no database access.

Same way as statements.py, on its machinery: build_company's own render of the tab (MIP's page code and repository)
runs with every SQL statement answered from the frames (statements.run / answer), so each doc is the oracle's by
construction. The few statement shapes statements.answer does not evaluate (aggregates, LIKE, a subquery, CURDATE,
the filing-metrics reads of Additional Data) are answered here (READS), in front of it. Additional Data is built as
build_company's builder builds it: the live SEC lookups answer nothing (build_company.SEC_OFF), so its rows come from
`ratings_rows` / `sqft_rows` only.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from bip.bulk import statements as st


def rows(ctx, name: str, t: str, key: str = "ticker") -> list:
    return ctx.frame_rows(name, key, t)


def unsigned(text) -> int:
    """MySQL CAST(text AS UNSIGNED): the leading integer, 0 when there is none, a negative wrapped around."""
    m = re.match(r"\s*(-?)(\d+)", str(text))
    if not m:
        return 0
    return 2 ** 64 - int(m[2]) if m[1] and int(m[2]) else int(m[2])


def executives(ctx, sql, p):
    found = rows(ctx, "executives", p["ticker"])
    years = [r["compensation_year"] for r in found if r["compensation_year"] is not None]
    if not years:
        return []
    top = max(years)
    pay = lambda r: unsigned(r["total_compensation"]) if r["total_compensation"] not in (None, "") else 0
    return sorted((r for r in found if r["compensation_year"] == top), key=pay, reverse=True)


def horizon(sql: str, found: list) -> list:
    word = "year" if "LIKE '%year%'" in sql else "quarter"
    return [r for r in found if word in (r["horizon"] or "").lower()]


def estimates(ctx, sql, p):
    found = horizon(sql, rows(ctx, "av_estimates", p["ticker"]))
    if "BETWEEN" in sql:
        found = [r for r in found if p["start_date"] <= r["estimate_date"] <= p["end_date"]]
    return found


def lowest_highest(found: list, column: str, lo: str, hi: str) -> list:
    values = [r[column] for r in found if r[column] is not None]
    return [{lo: min(values) if values else None, hi: max(values) if values else None}]


def ordered_estimates(found: list) -> list:
    """ORDER BY estimate_date ASC, fetched_at_utc DESC (the frame is in estimate_date order only)."""
    found = sorted(found, key=lambda r: r["fetched_at_utc"], reverse=True)
    return sorted(found, key=lambda r: r["estimate_date"])


def distinct(found: list, *columns) -> list:
    seen = {}
    for r in found:
        seen.setdefault(tuple(r[c] for c in columns), {c: r[c] for c in columns})
    return [seen[k] for k in sorted(seen)]


def yf_income_last(ctx, sql, p):
    key = "yf_symbol" if "WHERE yf_symbol" in sql else "ticker"
    days = [r["period_end"] for r in rows(ctx, "yf_income", p["t"], key) if r["frequency"] == p["freq"]]
    return [{"last_date": max(days, default=None)}]


def recent(found: list, days: int) -> list:
    start = date.today() - timedelta(days=days)
    return [r for r in found if r["day_date"] >= start]


def price_history(ctx, sql, p):
    """The profile only asks whether there is a 5-year history (its chart is not kept). AV: any close in the window
    = the last close is in it. YF: MIP keeps the bars whose raw_json has a close: the last day with a close column
    (yf_prices) stands for them, as a bar carrying that close."""
    last = rows(ctx, "av_prices" if "coreiq_av_" in sql else "yf_prices", p["ticker"])[-1:]
    if "coreiq_av_" in sql:
        return [{"day_date": r["day_date"], "close": r["close"], "volume": None} for r in recent(last, p["days"])]
    return [{"day_date": r["day_date"], "raw_json": json.dumps({"bar": {"Close": float(r["close"])}})}
            for r in recent(last, p["days"])]


def latest_quote(ctx, sql, p):
    found = [r for r in rows(ctx, "av_quote" if "coreiq_av_" in sql else "yf_quote", p["ticker"]) if r["raw_json"] is not None]
    if not found and rows(ctx, "av_quote" if "coreiq_av_" in sql else "yf_quote", p["ticker"]):
        raise st.Unanswered("latest bar has no raw_json: the bar before it is not in the frames")
    return [{"raw_json": r["raw_json"], "day_date": r["day_date"]} for r in found[:1]]


def model_years(name: str, quarterly: bool):
    def read(ctx, sql, p):
        found = rows(ctx, name, p["ticker"])
        if "MIN(fiscal_year)" in sql:
            lo, hi = ("mn_y", "mx_y") if quarterly else ("mn", "mx")
            return lowest_highest(found, "fiscal_year", lo, hi)
        return distinct(found, "fiscal_year", "fiscal_quarter") if quarterly else distinct(found, "fiscal_year")
    return read


# (pattern over the statement with whitespace collapsed, answer(ctx, sql, params) -> rows), tried before statements.answer
READS = [(re.compile(p), fn) for p, fn in [
    (r"SELECT executive_name, position, compensation_year, .* FROM coreiq_executives_compensation WHERE ticker = :ticker "
     r"AND compensation_year = \( SELECT MAX", executives),
    (r"SELECT MIN\(estimate_date\) AS min_date, MAX\(estimate_date\) AS max_date FROM coreiq_av_financials_earnings_estimates",
     lambda ctx, s, p: lowest_highest(estimates(ctx, s, p), "estimate_date", "min_date", "max_date")),
    (r"SELECT DISTINCT estimate_date FROM coreiq_av_financials_earnings_estimates",
     lambda ctx, s, p: distinct(estimates(ctx, s, p), "estimate_date")),
    (r"SELECT estimate_date, horizon, eps_est_avg, .* FROM coreiq_av_financials_earnings_estimates",
     lambda ctx, s, p: ordered_estimates(estimates(ctx, s, p))),
    (r"SELECT MAX\(period_end\) AS last_date FROM coreiq_yf_financials_income_statement", yf_income_last),
    (r"SELECT MIN\(fiscal_year\) AS mn, MAX\(fiscal_year\) AS mx FROM coreiq_model_forecasts WHERE", model_years("forecasts", False)),
    (r"SELECT DISTINCT fiscal_year FROM coreiq_model_forecasts WHERE", model_years("forecasts", False)),
    (r"SELECT MIN\(fiscal_year\) AS mn_y, MAX\(fiscal_year\) AS mx_y FROM coreiq_model_forecasts_quarterly", model_years("forecasts_q", True)),
    (r"SELECT DISTINCT fiscal_year, fiscal_quarter FROM coreiq_model_forecasts_quarterly", model_years("forecasts_q", True)),
    # the forecasting chart's actuals (get_forecasts_data's historical_rows): a view draws no chart
    (r"SELECT YEAR\((fiscal_date_ending|period_end)\) AS yr", lambda ctx, s, p: []),
    (r"SELECT raw_json, day_date FROM coreiq_(av|yf)_time_series_daily WHERE ticker = :ticker AND raw_json IS NOT NULL", latest_quote),
    (r"SELECT day_date, (close, volume|raw_json) FROM coreiq_(av|yf)_time_series_daily WHERE ticker = :ticker AND day_date >= DATE_SUB",
     price_history),
    # the Market Cap sheet of the profile's Excel, built on click (not in the view)
    (r"SELECT s\.(report|asof)_date, .* INNER JOIN coreiq_(av|yf)_time_series_daily ts", lambda ctx, s, p: []),
    (r"SELECT ticker, company_name, report_fiscal_year, doc_type, .* source IN \('credit_rating', 'store_count'\)",
     lambda ctx, s, p: rows(ctx, "ratings_rows", p["ticker"])),
    (r"SELECT ticker, concept, label, numeric_value, unit_ref, report_fiscal_year, fiscal_period, .* FROM coreiq_filing_metrics_v5",
     # sqft_rows: being added by w8-infra; until then none (build_company's 0.4 s wait never got them either)
     lambda ctx, s, p: rows(ctx, "sqft_rows", p["ticker"]) if "sqft_rows" in ctx.tables else []),
]]
GENERIC = {}


def answer(ctx, sql, params):
    text = " ".join(str(sql).split())
    for pattern, fn in READS:
        if pattern.match(text):
            return fn(ctx, text, params or {})
    return GENERIC["answer"](ctx, sql, params)


def install() -> None:
    """statements.answer with READS in front; build_company's SEC switch; while a view runs: no geo-members rebuild
    (it queries in a thread of its own) and no Plotly figures (a view keeps no chart; the profile's price chart was
    a third of its time)."""
    if GENERIC:
        return
    from bip import build_company as bc
    from data import repository
    bc.gate_sec()
    GENERIC["answer"], st.answer = st.answer, answer
    refresh = repository._schedule_geo_members_refresh
    repository._schedule_geo_members_refresh = lambda t: None if st.STATE["ctx"] is not None else refresh(t)
    R = repository.RatingsDataRepository             # the ratings base renders each Start/End twice (both sorts)
    ratings_data = R.get_ratings_data

    def same_ratings(t, start, end):
        ctx = st.STATE["ctx"]
        if ctx is None:
            return ratings_data(t, start, end)
        key = ("ratings_data", t, start, end)
        if key not in ctx.renders:
            ctx.renders[key] = ratings_data(t, start, end)
        return ctx.renders[key]
    R.get_ratings_data = staticmethod(same_ratings)
    import plotly.graph_objects as go
    for name in ("Figure", "Scatter"):
        real = getattr(go, name)
        setattr(go, name, lambda *a, real=real, **k: Chart() if st.STATE["ctx"] is not None else real(*a, **k))


class Chart:
    """A Plotly figure nobody draws: every call does nothing."""
    def __getattr__(self, name):
        return lambda *a, **k: self


def run(tables, t: str, make):
    """statements.run with the company's live SEC lookups off (as build_company's builder renders it)."""
    from bip import build_company as bc
    install()

    def gated(ctx):
        bc.SEC_OFF[t] += 1
        bc.SEG.quiet = True
        try:
            return make(ctx)
        finally:
            bc.SEG.quiet = False
            bc.SEC_OFF[t] -= 1
            if not bc.SEC_OFF[t]:
                del bc.SEC_OFF[t]
    return st.run(tables, t, gated)


def view_fn(tab: str):
    def view(tables, t: str, period: str):
        def make(ctx):
            raw = st.rendered(ctx, tab, "annual" if period == "na" else period)
            if raw is None:
                return None
            doc = {k: v for k, v in raw.items() if k not in ("_excel", "_dates")}
            if tab not in ("company_profile", "ratings"):
                doc["blocks"] = [b for b in raw["blocks"] if b["t"] == "note"]
            if tab == "ratings":
                doc["sec"] = False                    # built without the live SEC lookups
            return doc
        return run(tables, t, make)
    return view


def ratings_base(tables, t: str, period: str = "na"):
    from bip import build_company as bc

    def make(ctx):
        raw = st.rendered(ctx, "ratings", "annual")
        return bc.base_of(t, "ratings", raw, st.who(ctx)) if raw is not None else None
    return run(tables, t, make)


VIEWS = {**{tab: view_fn(tab) for tab in ("company_profile", "estimates", "forecasting", "ratings")},
         "ratings.base": ratings_base}
