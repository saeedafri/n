"""Wave 8 (w8-c): Segments (`segment_data`, annual + quarterly, views and bases) from MIP's own segment store, with no
database access.

Same way as statements.py / outlook.py, on their machinery: build_company's render of the tab (MIP's page code)
runs with every SQL statement answered from the frames (company, currency, To-currency list) and SEC off
(outlook.run). The tables themselves come from MIP's segment store files (data/segment_store), read from disk for
every company (this process's memory copy may be older than what MIP's worker wrote), never queued, built or
written. build_company also checked the store against the filing rows and rebuilt it; here MIP's own worker keeps
it current and the builder recomputes a company when its file changes.

Additional Data (`ratings`, view and base) is outlook.py's (w8-b) on the same machinery; the /market-data dashboard
runs MIP's page live, and Calls' revenue/EPS read the quarterly income statement, key stats and estimates views
(statements.py, outlook.py). So this module only adds Segments.
"""
from __future__ import annotations

import os

from bip.bulk import outlook
from bip.bulk import statements as st


def fresh_store(ctx) -> None:
    """Drop this process's memory copy of the company's bundle, and the renders made from an older file."""
    from data import segment_store
    path = segment_store._path(ctx.ticker) if segment_store._TICKER.fullmatch(ctx.ticker or "") else None
    mark = os.stat(path).st_mtime if path and os.path.exists(path) else None
    if getattr(ctx, "segment_mark", 0) != mark:
        with segment_store._COND:
            segment_store._MEM.pop(ctx.ticker, None)
        for key in [k for k in ctx.renders if k[0] == "segment_data"]:
            del ctx.renders[key]
        ctx.segment_mark = mark


def has_filing_rows(tables, t: str) -> bool:
    if "filing_tickers" in tables:
        return len(tables.of("filing_tickers", t)) > 0
    # ponytail: SEC source stands in for "has filing rows" (wrong for 12 of 932: 11 SEC without rows, WALMEX);
    # exact once w8-infra adds filing_tickers (SELECT DISTINCT ticker FROM coreiq_filing_metrics_v5, 3 s)
    return any(s == "SEC" for s in tables.of("companies", t)["source"].astype(object))


def segments(tables, t: str, period: str):
    def make(ctx):
        from data import segment_store
        fresh_store(ctx)
        raw = st.rendered(ctx, "segment_data", period)
        if raw is None:
            return None
        doc = {k: v for k, v in raw.items() if k not in ("_excel", "_dates")}
        doc["blocks"] = [b for b in raw["blocks"] if b["t"] == "note"]
        if segment_store.read(t) is None and has_filing_rows(tables, t):
            doc["segments_on_visit"] = True           # the first visitor starts MIP's own segment build (with SEC)
        return doc
    return outlook.run(tables, t, make)


def segments_base(tables, t: str, period: str):
    """The base of the view's own period, from the first period's view showing it (None for a quarterly view that
    fell back to annual, and for a company with no segment dates), as build_company.parts_of."""
    def make(ctx):
        from bip import build_company as bc
        fresh_store(ctx)
        for p in ("annual", "quarterly"):
            raw = st.rendered(ctx, "segment_data", p)
            if raw is not None and (raw["period"] or "na").lower() == period:
                return bc.base_of(t, "segment_data", raw, st.who(ctx))
        return None
    return outlook.run(tables, t, make)


VIEWS = {"segment_data": segments, "segment_data.base": segments_base}
