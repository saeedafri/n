"""
Screening Service
=================
Data-access layer for the Coresight Screening feature.

Responsibilities:
- Fetch option lists (industries, countries)
- Build base company universe DataFrame
- Apply each criterion type (industry, geography, financial) to a working DataFrame
- Handle SEC vs YFinance source routing for financial data
- Return production-ready DataFrames and debug metadata

This module NEVER touches Streamlit UI. All caching uses @st.cache_data.
All DB access goes through db_manager from core.database.
All logging via server_logger only.

Assumptions / Schema Notes:
- coreiq_companies.source = 'SEC' | 'YFinance'
- coreiq_companies.primary_industry_coresight = industry label
- coreiq_companies.country_of_incorporation = country label (may not exist in all envs)
- SEC financial tables: direct snake_case columns + fiscal_date_ending + report_type
- YF financial tables: ticker, period_end, frequency, line_item, value (long format)
- DB stores raw dollar values; UI shows / user enters in $mm (divide/multiply by 1,000,000)
"""

import functools
import hashlib
import json
import os
import re
import time
import pandas as pd
import streamlit as st
from utils.persist import persistent, bind_ram_clear
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

from core.database import db_manager
from data.screening_config import (
    STATEMENT_CONFIG,
    DB_SCALE,
    KEYDEV_CATEGORIES,
    KEYDEV_CATEGORY_ALIASES,
    KEYDEV_CATEGORY_REVERSE_ALIASES,
    KEYDEV_EARNINGS,
    KEYDEV_EARNINGS_GUIDANCE,
    KEYDEV_GUIDANCE,
    KEYDEV_GUIDANCE_HEADLINE_WORDS,
    KEYDEV_GUIDANCE_SUBTYPE_WORDS,
    KEYDEV_NEWS_GUIDANCE_SUBTYPE,
    keydev_display_subtype,
    keydev_is_guidance_row,
    keydev_is_guidance_subtype,
    TABULAR_MARKET_DATA_STMTS,
    SEGMENT_STATEMENT_TYPES,
    TRAILING_QUARTERS_DEFAULT,
    TRAILING_QUARTERS_STMTS,
)
from data.repository import (
    CompanyRepository,
    KeyStatsRepository,
    RatiosRepository,
    SegmentDataRepository,
    _format_company_name,
    _get_fiscal_year_end_cached,
)
from data.models import get_fiscal_quarter, parse_fiscal_year_end

from utils.ma_8k_extract import format_ma_amount, sanitize_ma_name
from utils.ma_overrides_auto import sec_closure_for_event

try:
    from utils.server_logger import (
        log_error, log_exception, log_info, log_timing, log_db_timing,
        log_structured_error, log_warning, timed_operation,
    )
except ImportError:
    import logging
    _lg = logging.getLogger(__name__)
    log_error = _lg.error
    log_info = _lg.info
    log_warning = _lg.warning
    def log_structured_error(exc, **kw): _lg.error("%s %s", exc, kw)
    def log_timing(*a, **kw): pass
    def log_db_timing(*a, **kw): pass
    from contextlib import contextmanager as _cm
    @_cm
    def timed_operation(*a, **kw): yield


# =============================================================================
# OPTION LISTS  (cached 1 hour — stable, rarely changes)
# =============================================================================

def get_all_industries() -> List[str]:
    """Return sorted list of distinct non-empty industries from companies_map.

    Uses the 1-hour cached companies_map — zero DB overhead.
    """
    return CompanyRepository.get_all_sectors()


@st.cache_data(ttl=1800, show_spinner=False)
def _get_segment_names_cached(ticker_sample: tuple) -> List[str]:
    """Single DB query for segment names. Sampled to first 50 tickers for speed.

    One call serves both geo and biz option lists — avoids two identical queries.
    MAX_EXECUTION_TIME(3000) + 5s Python thread timeout ensures the form never
    blocks even if v4 has no ticker index.
    """
    if not ticker_sample:
        return []
    ticker_sql = _build_ticker_in_list(list(ticker_sample))

    result: List[List[str]] = []  # mutable container for thread result

    def _run():
        try:
            rows = db_manager.execute_query_readonly(f"""
                SELECT /*+ MAX_EXECUTION_TIME(3000) */ DISTINCT dimension_member_label
                FROM coreiq_filing_metrics_v5
                WHERE ticker IN ({ticker_sql})
                  AND is_dimensioned = 1
                  AND dimension_member_label IS NOT NULL
                  AND dimension_member_label != ''
                ORDER BY dimension_member_label
                LIMIT 500
            """)
            result.append([r["dimension_member_label"] for r in (rows or [])])
        except Exception as exc:
            log_error(f"[SCREENING] _get_segment_names_cached failed: {exc}")
            result.append([])

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(_run)
        try:
            fut.result(timeout=5)  # 5-second Python-level ceiling
        except Exception:
            log_error("[SCREENING] _get_segment_names_cached timed out (5s)")
            return []

    return result[0] if result else []


_GEO_SEGMENT_PRESETS: List[str] = sorted([
    # Major geographic regions / blocs
    "Americas", "Americas Retail", "Americas Wholesale", "Americas Segment",
    "North America", "North America Segment",
    "International", "International Segment",
    "Europe", "Europe Segment", "Europe, Middle East and Africa", "EMEA",
    "Asia", "Asia Segment", "Asia Pacific", "Asia-Pacific",
    "Rest of Asia Pacific", "APAC Segment",
    "Greater China", "China",
    "Japan",
    "Latin America",
    "Middle East",
    "Africa",
    # Country-level segments
    "United States", "Canada", "Mexico",
    "United Kingdom", "Germany", "France", "Italy", "Spain",
    "Australia", "South Korea", "India", "Brazil",
    # Retail-specific geo segments
    "Domestic", "Foreign",
    "International Retail Stores and E-commerce Operations",
    "Wholly-owned Retail Stores", "Wholly-owned Retail Store and E-commerce Operations",
])


def get_all_geo_segment_names(ticker_tuple: tuple = ()) -> List[str]:
    """Return hardcoded geographic segment labels drawn from coreiq_filing_metrics_v5.

    These are the actual dimension_member_label values on geo axes (StatementGeographicalAxis
    etc.) for revenue metrics — the same values shown in the market data Segments tab.
    No DB call at render time; loads instantly.
    """
    cached = [label for label, _ in read_segment_member_options_cache("geographical")]
    return sorted(cached) if cached else _GEO_SEGMENT_PRESETS


_BIZ_SEGMENT_PRESETS: List[str] = sorted([
    # Geographic / Regional segments
    "Americas", "Americas Retail", "Americas Wholesale", "Americas Segment",
    "Asia", "Asia Segment", "Asia-Related", "APAC Segment",
    "Europe", "Europe Segment", "Europe, Middle East and Africa", "Greater China",
    "International", "International Segment", "Japan",
    "North America", "North America Segment", "Rest of Asia Pacific",
    "United States", "Walmart U.S.", "Walmart International", "Sam's Club",
    # Brand / Product segments (Retail & Apparel)
    "NIKE Brand", "Jordan Brand", "Converse",
    "Abercrombie", "Abercrombie Kids", "Hollister", "Gilly Hicks",
    "Aerie", "Coach", "Coach Brand", "Calvin Klein", "Tommy Hilfiger",
    "Kate Spade", "Versace", "Michael Kors",
    "Old Navy", "Gap", "Banana Republic", "Athleta",
    "Free People", "Anthropologie Group", "Urban Outfitters",
    "PVH Heritage Brands", "VF International",
    # Product category segments
    "Apparel", "Footwear", "Equipment", "Accessories",
    "Hardlines", "Softlines", "Electronics and other general merchandise",
    "General merchandise", "Grocery", "Foods", "Fresh Foods", "Non-Foods",
    "Sundries", "Food and Sundries",
    "Beauty", "Health and wellness", "Pharmacy",
    "Pet Supplies", "Home furnishings & décor",
    "Technology, office and entertainment",
    # Channel / Sales type segments
    "Wholesale", "Direct-to-Consumer Operations",
    "Company-operated stores", "Retail Stores",
    "Online stores", "Physical stores",
    "Net product sales", "Net service sales", "Services",
    "Subscription services", "Advertising revenue", "Media",
    # Digital / Tech
    "Amazon Web Services", "AWS",
    "iPhone", "Mac", "iPad", "Wearables, Home and Accessories",
    "Products", "Product", "Membership", "Membership fees",
])


def get_all_biz_segment_names(ticker_tuple: tuple = ()) -> List[str]:
    """Return hardcoded business segment labels drawn from the DB across the Coresight universe.

    These are the same segment names that appear in the market data Segments tab.
    No DB call at render time — instant, never blocks the form.
    """
    cached = [label for label, _ in read_segment_member_options_cache("business")]
    return sorted(cached) if cached else _BIZ_SEGMENT_PRESETS


@st.cache_data(ttl=3600, show_spinner=False)
@persistent("countries")
def get_all_countries() -> List[str]:
    """Return sorted list of distinct non-null country_of_incorporation values.

    Falls back gracefully if column doesn't exist in the current schema.
    """
    query = """
        SELECT DISTINCT country_of_incorporation
        FROM coreiq_companies
        WHERE country_of_incorporation IS NOT NULL
          AND country_of_incorporation != ''
        ORDER BY country_of_incorporation
    """
    try:
        rows    = db_manager.execute_query_readonly(query)
        countries = [r["country_of_incorporation"] for r in rows]
        return countries

    except Exception:
        return []


# =============================================================================
# BASE UNIVERSE
# =============================================================================

def _scope_universe(df: pd.DataFrame) -> pd.DataFrame:
    """Trim a universe DataFrame to the companies this user may see.

    Both universes below are cached across sessions — materialized_or_build
    writes to disk, and get_all_companies_universe carries @st.cache_data — so a
    restricted user's view must never be built INSIDE them. One such user
    priming the cache would hand every Coresight user the trimmed universe until
    it expired. The caches stay global; this trims what comes out of them.
    """
    try:
        from core.company_scope import allowed_tickers
        allowed = allowed_tickers()
        if allowed is None or df is None or df.empty:
            return df
        return df[df["ticker"].astype(str).isin(allowed)].reset_index(drop=True)
    except Exception as exc:
        log_error(f"[SCREENING] universe scoping failed: {exc}")
        return df


def _base_company_universe_unscoped() -> pd.DataFrame:
    """Every company in the base screening universe, for ALL users.

    Backed by a disk-materialized cache shared across sessions, so it must
    never be filtered per user. Callers want get_base_company_universe().
    """

    def _build_universe() -> pd.DataFrame:
        # materialized_or_build only calls this when the DB freshness signal has
        # MOVED, so the 1-hour st.cache_data snapshot behind get_companies_rows()
        # is by definition out of date at this point. Without the clear, a rebuild
        # re-materialises the OLD rows under the NEW signature — the disk cache
        # then looks fresh forever and the staleness becomes permanent. That is
        # how the universe sat at 465 rows while coreiq_companies held 510: 45
        # companies (Allbirds, On Holding, Gildan, Hugo Boss, CarGurus, Chefs'
        # Warehouse…) were missing from every screen, and the three industries
        # only they carry — Food & Beverage, Specialty Retail, Apparel & Footwear
        # — were offered in the criterion dropdown but could never match a row.
        try:
            CompanyRepository.get_companies_rows.clear()
        except Exception:
            pass
        company_rows = CompanyRepository.get_companies_rows()
        rows = []
        for c in company_rows:
            # name_coresight is blank for 14 companies (BBXIB, GO, NGVC, ...;
            # 2026-10-16): the SEC name then, never an empty Company cell.
            raw_name = (c.get("name_coresight") or "").strip() or c.get("name") or ""
            rows.append({
                "ticker":       c["ticker"],
                "company_name": _format_company_name(raw_name),
                "sector":       c.get("primary_industry_coresight") or "",
                "exchange":     c.get("exchange") or "",
                "country":      c.get("country_of_incorporation") or "",
            })
        df = pd.DataFrame(rows, columns=["ticker", "company_name", "sector", "exchange", "country"])
        from utils.mem_opt import optimize_frame_memory, audit_frame_numbers, release_memory
        df = optimize_frame_memory(df, name="screening_universe")
        audit_frame_numbers("screening_universe", df)
        release_memory()
        return df

    from utils.materialize import materialized_or_build
    # The freshness signal has to be a CHECKSUM, not the default COUNT(*).
    # coreiq_companies has no updated_at, and re-classifying a company is an
    # UPDATE — the row count does not move, so the materialized snapshot never
    # rebuilt and served industries the DB had already changed: NVDA/AMD/INTC/QCOM
    # were still 'Chips' here long after coreiq_companies said 'Semiconductors',
    # and 13 such retired values (Grocery, Footwear, Hardware, Drug Stores…) were
    # being filtered on. That matters most for the Industry criterion, whose
    # dropdown reads the live table while this frame answered from the stale one,
    # so those companies could not be found under their current industry at all.
    # CRC32 over the columns materialized below moves whenever any of them does;
    # 465 rows, ~40ms. SUM (not GROUP_CONCAT) because group_concat_max_len would
    # truncate at 1 KB and silently stop noticing changes past that point.
    _sources = [{
        "table": "coreiq_companies",
        "signal": ("SUM(CRC32(CONCAT_WS('|', ticker, primary_industry_coresight, "
                   "country_of_incorporation, exchange, exchange_acronym, name_coresight)))"),
    }]
    # _v2: blank name_coresight falls back to coreiq_companies.name (2026-10-16).
    return materialized_or_build("screening_universe_v2", _build_universe, _sources,
                                 clear=lambda: _all_companies_universe_unscoped.clear())


def get_base_company_universe() -> pd.DataFrame:
    """Base screening universe, trimmed to what the current user may see."""
    return _scope_universe(_base_company_universe_unscoped())


# Which of Alpha Vantage's two names to trust, decided by listing_status.
#
# AV holds `company_name` from the bulk LISTING feed and `overview_name` from the
# per-symbol overview fetch, and NEITHER is reliably the current issuer:
#
#   Delisted row (166 of our 2,636 tickers, 103 with differing names) — the ticker
#   was REUSED, so the listing row describes the dead former holder and only the
#   overview knows who holds it now: MRNA listing "Marina Biotech" (delisted 2018)
#   vs overview "Moderna"; COR "CoreSite Realty" (2021) vs "Cencora"; AMTD
#   "TD Ameritrade" vs "AMTD IDEA Group". Overview wins.
#
#   Active row (2,470 tickers) — the listing feed is the fresher of the two and the
#   overview snapshot can predate a rename: NEM listing "Newmont Corp" vs overview
#   "Newmont Goldcorp Corp" (renamed away 2020); FCX "Freeport-McMoRan Inc" vs
#   "Freeport-McMoran Copper & Gold Inc" (2014); ACNT "Ascent Industries" vs
#   "Synalloy Corporation" (2022). Listing wins.
#
# Preferring the overview unconditionally was tried first and regressed exactly the
# active cases above, which is why this is a CASE and not a flat COALESCE. Both
# columns also carry the literal string 'null' and bare-ticker placeholders
# (e.g. overview_name 'ACR-P-D'), which NULLIF strips so the next fallback applies.
_AV_LISTING_NAME  = "NULLIF(NULLIF(TRIM(av.company_name),  'null'), e.ticker)"
_AV_OVERVIEW_NAME = "NULLIF(NULLIF(TRIM(av.overview_name), 'null'), e.ticker)"
_AV_COMPANY_NAME = (
    f"CASE WHEN av.listing_status = 'Delisted' "
    f"THEN COALESCE({_AV_OVERVIEW_NAME}, {_AV_LISTING_NAME}) "
    f"ELSE COALESCE({_AV_LISTING_NAME}, {_AV_OVERVIEW_NAME}) END"
)


# One row per ticker from the non-SEC master. It is NOT unique on ticker — 77
# tickers repeat, 66 of them under conflicting industries — so every JOIN to it
# must go through this, or one event row becomes two. (coreiq_sec_companies_all
# IS unique on ticker: verified 0 duplicates, so it is joined directly.)
# MIN() makes the pick deterministic rather than whatever the optimiser returns.
_NON_SEC_INDUSTRY_SUBQUERY = """
            SELECT ticker, MIN(primary_industry_coresight) AS industry
            FROM coreiq_non_sec_companies_all
            WHERE ticker IS NOT NULL AND ticker <> ''
              AND primary_industry_coresight IS NOT NULL
            GROUP BY ticker
"""


@st.cache_data(ttl=3600, show_spinner=False)
def _all_companies_universe_unscoped() -> pd.DataFrame:
    """Base universe widened to EVERY ticker that has key-development events.

    coreiq_companies is the 450-row Coresight coverage list, which is why key-dev
    screening reached only 426 of the 4,327 tickers in coreiq_company_events and
    hid 9,691 of the 20,753 M&A Activity events (46.7% of that category). This
    universe is the union: the Coresight rows verbatim, plus one row per extra
    event ticker with whatever name/exchange/country the fallback masters know.

    `sector` is the curated Coresight classification and nothing else — it is what
    the Industry criterion filters on, and its dropdown is the Coresight taxonomy.
    It used to be blank for every event-only ticker, because coreiq_companies (450
    rows) was the only table carrying `primary_industry_coresight`. That silently
    made Industry a Coresight-coverage filter: picking "Food Retail" on a 4,374-event
    screen returned 20 rows, having dropped every out-of-coverage company as
    "no sector" rather than as "not Food Retail".

    The data team has since tagged `primary_industry_coresight` on
    coreiq_sec_companies_all (10,338 rows) and coreiq_non_sec_companies_all (9,828),
    from that same curated list — verified: every value in both is already one of
    the coreiq_companies values, so the existing dropdown needs no new options.
    Reading them here covers 4,218 of the 4,392 event tickers (96.0%, up from 439)
    and is the whole fix for Industry filtering: `apply_industry_criterion` is
    unchanged and simply has a populated column to work with.

    Precedence is coreiq_companies > SEC > non-SEC: `base` is concatenated verbatim
    and extras are only built for tickers it does not already carry.
    non-SEC is grouped to one row per ticker — 77 of its tickers repeat, 66 of them
    under conflicting industries (NANO is both 'Software and Services' and
    'Technology'), which would otherwise multiply this universe's rows.
    """
    def _build() -> pd.DataFrame:
        base = _base_company_universe_unscoped()
        known = set(base["ticker"].dropna().astype(str))

        query = f"""
            SELECT DISTINCT e.ticker,
                   COALESCE({_AV_COMPANY_NAME}, sc.name) AS company_name,
                   COALESCE(sc.primary_industry_coresight, nsc.industry) AS sector,
                   av.exchange,
                   av.country
            FROM (SELECT DISTINCT ticker FROM coreiq_company_events) e
            LEFT JOIN coreiq_av_companies_all av  ON av.symbol = e.ticker
            LEFT JOIN coreiq_sec_companies_all sc ON sc.ticker = e.ticker
            LEFT JOIN ({_NON_SEC_INDUSTRY_SUBQUERY}) nsc ON nsc.ticker = e.ticker
        """
        # Tickers are de-duplicated before the joins (same rows): joining all ~157k
        # events first cost 4.7 s warm vs 1.9 s.
        rows = db_manager.execute_query_readonly(query) or []
        # Same trap as the subtype taxonomy: execute_query_readonly returns [] for a
        # failure as well as for an empty table, and materializing that would pin the
        # universe back to the 510 Coresight rows — silently dropping ~4,000 tickers
        # from every key-dev screen until the signal moved. coreiq_company_events is
        # never empty, so raise instead and let the previous generation stand.
        if not rows:
            raise RuntimeError(
                "all-companies universe query returned no rows — the DISTINCT over "
                "coreiq_company_events failed; refusing to materialize an empty widening")

        extra = [
            {
                "ticker":       r["ticker"],
                "company_name": _format_company_name(r.get("company_name") or "") or r["ticker"],
                "sector":       (r.get("sector") or "").strip(),
                "exchange":     r.get("exchange") or "",
                "country":      r.get("country") or "",
            }
            for r in rows
            if r.get("ticker") and r["ticker"] not in known
        ]
        if not extra:
            return base

        out = pd.concat([base, pd.DataFrame(extra, columns=base.columns)],
                        ignore_index=True)
        with_sector = int((out["sector"].fillna("").astype(str).str.strip() != "").sum())
        log_info(f"[SCREENING] all-companies universe: {len(base)} Coresight "
                 f"+ {len(extra)} event-only = {len(out)} "
                 f"({with_sector} with a Coresight industry)")
        return out

    # Materialized, because this query is what froze the Key Devs screen.
    # Measured on STG 18-Sep 13:13:48: 34.7s for its 4,481 rows
    # (DB_READ_SPLIT exec+deserialize_ms=34659), page black for all of it. It is a
    # DISTINCT over the 211,290-row coreiq_company_events joined to three masters,
    # and @st.cache_data(ttl=3600) on its own meant every app restart AND every
    # hourly expiry handed those 34s to whichever user clicked first.
    # materialized_or_build serves the previous generation instantly and rebuilds
    # off the request path, so nobody ever waits for it twice.
    #
    # Freshness signal: MAX(event_id) (an index max — a new ticker only ever
    # arrives as a new event) plus CRC32 sums over the two masters' industry
    # columns, which change by UPDATE and would be invisible to COUNT(*).
    # coreiq_companies is covered by get_base_company_universe's own signature, and
    # is repeated here because `base` is concatenated into this frame.
    # Whole signature measured at 0.33s warm, 7.1s on a cold buffer pool.
    from utils.materialize import materialized_or_build
    _sources = [
        {"table": "coreiq_company_events", "signal": "MAX(event_id)"},
        {"table": "coreiq_companies",
         "signal": ("SUM(CRC32(CONCAT_WS('|', ticker, primary_industry_coresight, "
                    "country_of_incorporation, exchange, name_coresight)))")},
        {"table": "coreiq_sec_companies_all",
         "signal": "SUM(CRC32(CONCAT_WS('|', ticker, name, primary_industry_coresight)))"},
        {"table": "coreiq_non_sec_companies_all",
         "signal": "SUM(CRC32(CONCAT_WS('|', ticker, primary_industry_coresight)))"},
    ]
    try:
        # _v2: built on screening_universe_v2 (company names never blank) (2026-10-16).
        return materialized_or_build("screening_all_companies_universe_v2", _build, _sources, clear=lambda: _all_companies_universe_unscoped.clear())
    except Exception as exc:
        log_error(f"[SCREENING] all-companies universe failed: {exc}")
        return _base_company_universe_unscoped()


def get_all_companies_universe() -> pd.DataFrame:
    """Widened screening universe, trimmed to what the current user may see."""
    return _scope_universe(_all_companies_universe_unscoped())


# =============================================================================
# CRITERION APPLICATIONS
# =============================================================================

# Criterion types that NARROW the universe rather than only annotating it.
# Both of these forms tell the user they filter ("Filter companies to those in
# selected industries" / "Filter companies by country of incorporation"), and the
# pipeline below honours that. Financial, key-dev and segment criteria remain
# annotate-only — unchanged.
FILTERING_CRITERION_TYPES = frozenset({"industry", "geography"})


def shows_available_data_only(criterion: Dict) -> bool:
    """Business / Geographical Segments and Additional Data list only companies
    that have the data; every other financial statement keeps the universe and
    shows N/A (multi-year views need the empty cells). An Additional Data
    checkbox riding on an Income Statement criterion (`hidden`) annotates that
    criterion's grid and must not shrink it.
    """
    if criterion.get("hidden"):
        return False
    ctype = criterion.get("type")
    if ctype in ("additional", "biz_segments", "geo_segments"):
        return True
    return ctype == "financial" and criterion.get("statement") in SEGMENT_STATEMENT_TYPES


class KeydevsQueryError(RuntimeError):
    """The key-dev event query failed — this is NOT "no events".

    Both fetches used to swallow the DB exception and hand back an empty result,
    so a query that timed out looked exactly like a company with no news and the
    page printed "No key development events found". Measured cause on STG: the
    unfiltered All-History screen pulls 0.59 MB of `situation` (Summary) text for
    500 rows and takes ~80s over the VPN, past the read timeout — which is why the
    screen "worked sometimes". Callers must tell the user to retry, never cache
    the empty result as an answer.
    """


def apply_industry_criterion(
    industries: List[str],
    working_df: pd.DataFrame,
    display_col: str = "Industry",
) -> Tuple[pd.DataFrame, Dict]:
    """Keep only companies whose sector is in `industries`, and show that sector.

    This criterion does what the form's own help text has always promised —
    "Filter companies to those in selected industries". It used to keep all 431
    companies and merely annotate them, so picking "Coffee & Beverage" still
    reported "431 companies matched" and the results were full of unrelated
    companies. Matching is exact against coreiq_companies.primary_industry_coresight,
    which is where both the dropdown options and this column come from.

    An empty selection is not a filter — every company is kept.
    """
    rows_in = len(working_df)
    out = working_df.copy()

    if not industries:
        out[display_col] = out["sector"] if "sector" in out.columns else None
        return out, {
            "type": "industry", "rows_in": rows_in, "rows_out": rows_in,
            "with_data": rows_in, "elapsed_ms": 0,
        }

    industry_set = set(industries)
    if "sector" in out.columns:
        out = out[out["sector"].isin(industry_set)].copy()
        out[display_col] = out["sector"]
    else:
        out = out.iloc[0:0].copy()
        out[display_col] = None

    return out, {
        "type":       "industry",
        "industries": industries,
        "rows_in":    rows_in,
        "rows_out":   len(out),
        "with_data":  len(out),
        "elapsed_ms": 0,
    }


def apply_geography_criterion(
    countries: List[str],
    working_df: pd.DataFrame,
    display_col: str = "Country of Incorporation",
) -> Tuple[pd.DataFrame, Dict]:
    """Keep only companies incorporated in `countries`, and show that country.

    Same correction as apply_industry_criterion: the form promises "Filter
    companies by country of incorporation" but this used to keep every company
    and only annotate. Uses the in-memory 'country' column (no DB round-trip).

    An empty selection is not a filter — every company is kept.
    """
    t_start = time.perf_counter()
    rows_in = len(working_df)
    out = working_df.copy()

    if "country" not in out.columns:
        out[display_col] = None
        return out, {
            "type": "geography", "rows_in": rows_in, "rows_out": rows_in,
            "with_data": 0, "elapsed_ms": 0,
        }

    if not countries:
        out[display_col] = out["country"]
        return out, {
            "type": "geography", "rows_in": rows_in, "rows_out": rows_in,
            "with_data": rows_in, "elapsed_ms": 0,
        }

    country_set = set(countries)
    out = out[out["country"].isin(country_set)].copy()
    out[display_col] = out["country"]
    elapsed  = (time.perf_counter() - t_start) * 1000
    return out, {
        "type":      "geography",
        "countries": countries,
        "rows_in":   rows_in,
        "rows_out":  len(out),
        "with_data": len(out),
        "source":    "in_memory",
        "elapsed_ms": elapsed,
    }


def _calendar_quarter_label(d) -> str:
    """Calendar-quarter label from a date, e.g. 'Q3 2025'."""
    q = (d.month - 1) // 3 + 1
    return f"Q{q} {d.year}"


def _apply_trailing_quarters_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
    cfg: Dict,
    metric_info: Dict,
    tickers: List[str],
    rows_in: int,
) -> Tuple[pd.DataFrame, Dict]:
    """Annotate the universe with the last N quarterly values of a metric.

    Display-only: no operator/threshold filter is applied. Produces one value
    column per quarter (aligned by calendar quarter of period-end, most recent
    first), e.g. ``Inventory ($mm) [Q3 2025]``. Companies missing a quarter show
    N/A. The produced column names are stamped onto ``criterion['quarter_cols']``
    so the UI can surface them.
    """
    t_total = time.perf_counter()
    num_q = int(criterion.get("num_quarters") or TRAILING_QUARTERS_DEFAULT)
    label = metric_info["label"]
    unit = metric_info.get("unit", "$mm") or "$mm"

    # ── Source split (SEC vs YF) ──
    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]

    need_sec = bool(sec_tickers and metric_info.get("sec_col"))
    need_yf  = bool(yf_tickers  and metric_info.get("yf_item"))

    # ── Fetch ALL quarterly rows (date, value) per ticker, parallel ──
    all_rows: List[tuple] = []
    futures = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        if need_sec:
            futures["sec"] = pool.submit(
                _query_sec_quarterly_with_dates,
                sec_tickers, cfg, metric_info["sec_col"], None,
            )
        if need_yf:
            futures["yf"] = pool.submit(
                _query_yf_quarterly_with_dates,
                yf_tickers, cfg, metric_info["yf_item"], None,
            )
    for k in ("sec", "yf"):
        if k in futures:
            try:
                all_rows.extend(futures[k].result())
            except Exception as exc:
                log_error(f"[SCREENING] TQ {k} query failed: {exc}")

    # ── Per-ticker: keep latest num_q quarters, keyed by calendar-quarter label ──
    per_ticker: Dict[str, list] = {}
    for ticker, dt, val in all_rows:
        per_ticker.setdefault(ticker, []).append((dt, val))

    label_dates: Dict[str, object] = {}            # label → representative (max) date
    ticker_label_val: Dict[str, Dict[str, float]] = {}
    for ticker, rows_list in per_ticker.items():
        rows_sorted = sorted(rows_list, key=lambda x: x[0], reverse=True)
        lv: Dict[str, float] = {}
        for dt, val in rows_sorted:
            lbl = _calendar_quarter_label(dt)
            if lbl in lv:                           # already took this quarter (latest wins)
                continue
            try:
                lv[lbl] = float(val) / DB_SCALE
            except (TypeError, ValueError):
                continue
            if lbl not in label_dates or dt > label_dates[lbl]:
                label_dates[lbl] = dt
            if len(lv) >= num_q:
                break
        ticker_label_val[ticker] = lv

    # ── Global: most recent num_q quarter labels across the universe ──
    ordered_labels = sorted(
        label_dates.keys(), key=lambda l: label_dates[l], reverse=True
    )[:num_q]
    col_names = [f"{label} ({unit}) [{lbl}]" for lbl in ordered_labels]

    # ── Build annotated universe ──
    out = working_df.copy()
    for lbl, col in zip(ordered_labels, col_names):
        out[col] = out["ticker"].map(
            lambda t, _l=lbl: ticker_label_val.get(t, {}).get(_l)
        )

    # Stamp produced columns onto the criterion so the UI can render them.
    criterion["quarter_cols"] = col_names

    with_data = sum(1 for t in tickers if ticker_label_val.get(t))
    ms_total = (time.perf_counter() - t_total) * 1000
    log_timing("SCREENING_FIN_TQ_TOTAL", ms_total,
               f"metric={label} quarters={num_q} cols={len(col_names)} "
               f"sec={len(sec_tickers)} yf={len(yf_tickers)} with_data={with_data}")

    return out, {
        "type":         "financial",
        "statement":    criterion.get("statement"),
        "metric":       label,
        "period_type":  "TQ",
        "num_quarters": num_q,
        "quarter_cols": col_names,
        "rows_in":      rows_in,
        "rows_out":     len(out),
        "sec_tickers":  len(sec_tickers),
        "yf_tickers":   len(yf_tickers),
        "with_data":    with_data,
        "elapsed_ms":   ms_total,
    }


def _quarter_range_labels(from_q: int, from_y: int, to_q: int, to_y: int,
                          prefix: str = "Q") -> List[str]:
    """Quarter labels for every quarter in [from, to], chronological.

    e.g. (1, 2023, 4, 2024) -> ['Q1 2023','Q2 2023',...,'Q4 2024']. Order-agnostic
    (swaps if from > to). With prefix='Q' mirrors `_calendar_quarter_label`'s
    'Q{n} {year}' format; with prefix='FQ' produces fiscal-quarter labels.
    """
    start = int(from_y) * 4 + (int(from_q) - 1)
    end = int(to_y) * 4 + (int(to_q) - 1)
    if start > end:
        start, end = end, start
    labels: List[str] = []
    for idx in range(start, end + 1):
        y, q = divmod(idx, 4)
        labels.append(f"{prefix}{q + 1} {y}")
    return labels


def _apply_quarter_range_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
    cfg: Dict,
    metric_info: Dict,
    tickers: List[str],
    rows_in: int,
) -> Tuple[pd.DataFrame, Dict]:
    """Annotate the universe with one value column per quarter in a range.

    Calendar Quarter (CQ) buckets by calendar quarter of the period-end date;
    Fiscal Quarter (FQ) buckets by each company's fiscal quarter (using its
    fiscal_year_end). EVERY quarter in the range gets a column (N/A where a
    company has no data) so nothing in the window is missed; columns are
    chronological (oldest → newest) and stamped onto ``criterion['quarter_cols']``
    for the UI + Excel pipeline.

    A value filter (operator/value) gates the result on the LATEST in-range
    quarter: companies that fail show N/A across the window (rows are never
    dropped — the screen is non-filtering).
    """
    t_total = time.perf_counter()
    qr = criterion.get("quarter_range") or {}
    period_type = criterion.get("period_type") or "CQ"
    is_fq = (period_type == "FQ")
    _prefix = "FQ" if is_fq else "Q"
    target = _quarter_range_labels(
        qr.get("from_q", 1), qr.get("from_y"), qr.get("to_q", 4), qr.get("to_y"),
        prefix=_prefix,
    )
    target_set = set(target)
    label = metric_info["label"]
    unit = metric_info.get("unit", "$mm") or "$mm"

    operator = criterion.get("operator") or "Greater Than"
    threshold1_raw = float(criterion.get("value1") or 0.0) * DB_SCALE
    threshold2_raw = float(criterion.get("value2") or 0.0) * DB_SCALE

    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]
    need_sec = bool(sec_tickers and metric_info.get("sec_col"))
    need_yf  = bool(yf_tickers  and metric_info.get("yf_item"))

    all_rows: List[tuple] = []
    futures = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        if need_sec:
            futures["sec"] = pool.submit(
                _query_sec_quarterly_with_dates, sec_tickers, cfg, metric_info["sec_col"], None,
            )
        if need_yf:
            futures["yf"] = pool.submit(
                _query_yf_quarterly_with_dates, yf_tickers, cfg, metric_info["yf_item"], None,
            )
    for k in ("sec", "yf"):
        if k in futures:
            try:
                all_rows.extend(futures[k].result())
            except Exception as exc:
                log_error(f"[SCREENING] quarter-range {k} query failed: {exc}")

    def _label_for(ticker: str, dt) -> str:
        """Bucket a period-end date into its in-range quarter label."""
        if not is_fq:
            return _calendar_quarter_label(dt)   # 'Q{cq} {cal_year}'
        fy_end_str = _get_fiscal_year_end_cached(ticker)
        fy_end_month = parse_fiscal_year_end(fy_end_str) if fy_end_str else None
        if fy_end_month:
            fq = get_fiscal_quarter(dt.month, fy_end_month)
        else:
            fq = (dt.month - 1) // 3 + 1   # fall back to calendar quarter
        return f"FQ{fq} {dt.year}"

    # Per ticker: value per in-range quarter (latest date wins per quarter).
    per_ticker: Dict[str, list] = {}
    for ticker, dt, val in all_rows:
        per_ticker.setdefault(ticker, []).append((dt, val))
    ticker_label_val: Dict[str, Dict[str, float]] = {}
    for ticker, rows_list in per_ticker.items():
        lv: Dict[str, float] = {}
        for dt, val in sorted(rows_list, key=lambda x: x[0], reverse=True):
            lbl = _label_for(ticker, dt)
            if lbl not in target_set or lbl in lv:
                continue
            try:
                lv[lbl] = float(val) / DB_SCALE
            except (TypeError, ValueError):
                continue
        ticker_label_val[ticker] = lv

    # Value filter gates on the latest in-range quarter (target is chronological,
    # so the last present label is the most recent). Failing companies → blank.
    passing = 0
    for ticker, lv in ticker_label_val.items():
        latest_val = None
        for lbl in reversed(target):
            if lbl in lv:
                latest_val = lv[lbl]
                break
        if latest_val is None or not _apply_operator(
            latest_val * DB_SCALE, operator, threshold1_raw, threshold2_raw,
        ):
            ticker_label_val[ticker] = {}   # all quarter cells → N/A
        else:
            passing += 1

    col_names = [f"{label} ({unit}) [{lbl}]" for lbl in target]
    out = working_df.copy()
    for lbl, col in zip(target, col_names):
        out[col] = out["ticker"].map(
            lambda t, _l=lbl: ticker_label_val.get(t, {}).get(_l)
        )

    criterion["quarter_cols"] = col_names
    with_data = passing
    ms_total = (time.perf_counter() - t_total) * 1000
    log_timing("SCREENING_FIN_QRANGE_TOTAL", ms_total,
               f"metric={label} pt={period_type} cols={len(col_names)} "
               f"sec={len(sec_tickers)} yf={len(yf_tickers)} "
               f"op={operator} passing={passing}")

    return out, {
        "type":          "financial",
        "statement":     criterion.get("statement"),
        "metric":        label,
        "period_type":   period_type,
        "quarter_range": qr,
        "quarter_cols":  col_names,
        "operator":      operator,
        "value1":        criterion.get("value1"),
        "value2":        criterion.get("value2"),
        "rows_in":       rows_in,
        "rows_out":      len(out),
        "sec_tickers":   len(sec_tickers),
        "yf_tickers":    len(yf_tickers),
        "with_data":     with_data,
        "elapsed_ms":    ms_total,
    }


def _apply_year_range_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
    cfg: Dict,
    metric_info: Dict,
    tickers: List[str],
    rows_in: int,
) -> Tuple[pd.DataFrame, Dict]:
    """Annotate the universe with one annual value column per fiscal year in a range.

    Display-only: no operator/threshold filter is applied (mirrors trailing-quarters).
    Produces one column per year, e.g. ``Total Revenue ($mm) [FY 2023]``. Companies
    missing a year show N/A. Produced column names are stamped onto
    ``criterion['year_cols']`` so the UI + Excel render them side by side.
    """
    t_total = time.perf_counter()
    years = sorted({int(y) for y in (criterion.get("year_range") or [])})
    label = metric_info["label"]
    unit = metric_info.get("unit", "$mm") or "$mm"
    stmt = criterion.get("statement")

    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]
    need_sec = bool(sec_tickers and metric_info.get("sec_col"))
    need_yf  = bool(yf_tickers  and metric_info.get("yf_item"))

    out = working_df.copy()
    col_names: List[str] = []
    for y in years:
        raw: Dict[str, Optional[float]] = {}
        futures = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            if need_sec:
                futures["sec"] = pool.submit(
                    _query_sec_latest, sec_tickers, cfg, metric_info["sec_col"],
                    f"{stmt}/{label}", y, "annual", None,
                )
            if need_yf:
                futures["yf"] = pool.submit(
                    _query_yf_latest, yf_tickers, cfg, metric_info["yf_item"],
                    f"{stmt}/{label}", y, "annual", None,
                )
        for k in ("sec", "yf"):
            if k in futures:
                try:
                    raw.update(futures[k].result())
                except Exception as exc:
                    log_error(f"[SCREENING] year-range {k} fetch failed (FY {y}): {exc}")
        col = f"{label} ({unit}) [FY {y}]"
        col_names.append(col)

        def _to_mm(t, _raw=raw):
            v = _raw.get(t)
            if v is None:
                return None
            try:
                return float(v) / DB_SCALE
            except (TypeError, ValueError):
                return None
        out[col] = out["ticker"].map(_to_mm)

    criterion["year_cols"] = col_names
    with_data = int(out[col_names].notna().any(axis=1).sum()) if col_names else 0
    ms_total = (time.perf_counter() - t_total) * 1000
    log_timing("SCREENING_FIN_YEAR_RANGE_TOTAL", ms_total,
               f"metric={label} years={years} cols={len(col_names)} "
               f"sec={len(sec_tickers)} yf={len(yf_tickers)} with_data={with_data}")

    return out, {
        "type":        "financial",
        "statement":   stmt,
        "metric":      label,
        "period_type": "FY",
        "year_range":  years,
        "year_cols":   col_names,
        "rows_in":     rows_in,
        "rows_out":    len(out),
        "sec_tickers": len(sec_tickers),
        "yf_tickers":  len(yf_tickers),
        "with_data":   with_data,
        "elapsed_ms":  ms_total,
    }


def apply_financial_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Apply a financial metric criterion to working_df.

    Companies without data for the metric are excluded from results.
    Supports Annual, Quarterly (CQ/FQ), and Trailing-Quarters (TQ) period types.
    """
    t_total = time.perf_counter()
    rows_in = len(working_df)

    stmt        = criterion["statement"]
    metric_info = criterion["metric_info"]
    # operator/value are unused in trailing-quarters (display-only) mode, so read
    # them defensively — a TQ criterion need not carry filter fields.
    operator    = criterion.get("operator", "Greater Than")
    value1      = float(criterion.get("value1") or 0.0)
    value2      = float(criterion.get("value2") or 0.0)
    timeframe   = criterion.get("timeframe", "Latest")
    display_col = criterion.get("display_col", f"{metric_info['label']} ($mm)")
    period_type = criterion.get("period_type", "FY")
    quarter     = criterion.get("quarter")        # "Q1"..."Q4" or None
    year_sel    = criterion.get("year", "Latest")  # "Latest" or int year

    cfg = STATEMENT_CONFIG.get(stmt)
    if not cfg:
        log_error(f"[SCREENING] Unknown statement type: {stmt}")
        return working_df.copy(), {
            "type": "financial", "error": f"Unknown statement: {stmt}",
            "rows_in": rows_in, "rows_out": rows_in,
        }

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return pd.DataFrame(columns=list(working_df.columns) + [display_col]), {
            "type": "financial", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0
        }

    log_info(f"[TIMING] SCREENING_FIN_START | stmt={stmt} metric={metric_info['label']} "
             f"op={operator} period={period_type} tickers={len(tickers)}")

    # Trailing-quarters mode: return the last N quarterly values as separate
    # columns (display-only) instead of a single filtered value column.
    if period_type == "TQ":
        return _apply_trailing_quarters_criterion(
            criterion, working_df, cfg, metric_info, tickers, rows_in,
        )

    # Year-range mode (annual): return the metric for each fiscal year in the
    # range as separate display-only columns (no operator filter) — the annual
    # analog of trailing-quarters. Lets analysts read year-over-year side by side.
    if criterion.get("year_range"):
        return _apply_year_range_criterion(
            criterion, working_df, cfg, metric_info, tickers, rows_in,
        )

    # Quarter-range mode (CQ/FQ): one column per quarter in the chosen [from, to]
    # window, gated by the value filter on the latest in-range quarter. Reuses the
    # quarter_cols pipeline (render + Excel).
    if criterion.get("quarter_range"):
        return _apply_quarter_range_criterion(
            criterion, working_df, cfg, metric_info, tickers, rows_in,
        )

    # Determine DB period value: "annual" for FY, "quarterly" for CQ/FQ
    period_value = "quarterly" if period_type in ("CQ", "FQ") else "annual"

    # Parse year
    year = None
    if year_sel and year_sel != "Latest":
        try:
            year = int(year_sel)
        except (ValueError, TypeError):
            year = None

    # Parse quarter number (1-4) for CQ/FQ filtering
    quarter_num = None
    if period_type in ("CQ", "FQ") and quarter:
        try:
            quarter_num = int(quarter.replace("Q", ""))
        except (ValueError, TypeError):
            quarter_num = None

    # ── Phase 1: source split (in-memory) ──
    t_split = time.perf_counter()
    companies_map = CompanyRepository.get_companies_map()
    sec_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers   = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]
    unk_tickers  = [t for t in tickers
                    if t not in sec_tickers and t not in yf_tickers]
    ms_split = (time.perf_counter() - t_split) * 1000
    log_timing("SCREENING_FIN_SOURCE_SPLIT", ms_split,
               f"sec={len(sec_tickers)} yf={len(yf_tickers)} unk={len(unk_tickers)}")

    # ── Phase 2+3: SEC and YF queries — run PARALLEL ──
    raw_values: Dict[str, Optional[float]] = {}

    need_sec = bool(sec_tickers and metric_info.get("sec_col"))
    need_yf  = bool(yf_tickers  and metric_info.get("yf_item"))

    ms_sec_query = 0.0
    ms_yf_query = 0.0
    ms_fq_post = 0.0

    if period_type == "FQ" and quarter_num:
        # FQ: fetch all quarterly rows with dates, then post-filter by fiscal quarter
        t_parallel = time.perf_counter()
        futures = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            if need_sec:
                futures["sec"] = pool.submit(
                    _query_sec_quarterly_with_dates,
                    sec_tickers, cfg, metric_info["sec_col"],
                    year,
                )
            if need_yf:
                futures["yf"] = pool.submit(
                    _query_yf_quarterly_with_dates,
                    yf_tickers, cfg, metric_info["yf_item"],
                    year,
                )

        # Collect all (ticker, date, value) rows
        all_rows = []
        if "sec" in futures:
            try:
                all_rows.extend(futures["sec"].result())
            except Exception:
                pass
        if "yf" in futures:
            try:
                all_rows.extend(futures["yf"].result())
            except Exception:
                pass
        ms_parallel = (time.perf_counter() - t_parallel) * 1000
        log_timing("SCREENING_FIN_FQ_DB_PARALLEL", ms_parallel,
                   f"rows_fetched={len(all_rows)}")

        # Post-filter by fiscal quarter: look up each company's fiscal_year_end
        # and compute which FQ each row belongs to
        t_fq_post = time.perf_counter()
        from data.models import parse_fiscal_year_end
        # Group rows by ticker, keep only the one matching the desired FQ
        ticker_candidates: Dict[str, list] = {}
        for ticker, dt, val in all_rows:
            ticker_candidates.setdefault(ticker, []).append((dt, val))

        for ticker, rows_list in ticker_candidates.items():
            fy_end_str = _get_fiscal_year_end_cached(ticker)
            fy_end_month = parse_fiscal_year_end(fy_end_str) if fy_end_str else None
            # Filter rows where fiscal quarter matches
            for dt, val in sorted(rows_list, key=lambda x: x[0], reverse=True):
                if fy_end_month:
                    fq = get_fiscal_quarter(dt.month, fy_end_month)
                else:
                    # No fiscal_year_end data — fall back to calendar quarter
                    fq = (dt.month - 1) // 3 + 1
                if fq == quarter_num:
                    raw_values[ticker] = val
                    break  # take the latest matching row
        ms_fq_post = (time.perf_counter() - t_fq_post) * 1000
        log_timing("SCREENING_FIN_FQ_POST_FILTER", ms_fq_post,
                   f"candidates={len(ticker_candidates)} matched={len(raw_values)}")
    else:
        # FY or CQ: use existing SQL-level filtering
        t_parallel = time.perf_counter()
        futures = {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            if need_sec:
                futures["sec"] = pool.submit(
                    _query_sec_latest,
                    sec_tickers, cfg, metric_info["sec_col"],
                    f"{stmt}/{metric_info['label']}",
                    year, period_value, quarter_num,
                )
            if need_yf:
                futures["yf"] = pool.submit(
                    _query_yf_latest,
                    yf_tickers, cfg, metric_info["yf_item"],
                    f"{stmt}/{metric_info['label']}",
                    year, period_value, quarter_num,
                )

        if "sec" in futures:
            try:
                t_sec = time.perf_counter()
                sec_vals = futures["sec"].result()
                ms_sec_query = (time.perf_counter() - t_sec) * 1000
                raw_values.update(sec_vals)
                log_timing("SCREENING_FIN_SEC_RESULT", ms_sec_query,
                           f"tickers_queried={len(sec_tickers)} values_returned={len(sec_vals)}")
            except Exception as exc:
                log_error(f"[SCREENING] SEC query failed: {exc}")

        if "yf" in futures:
            try:
                t_yf = time.perf_counter()
                yf_vals = futures["yf"].result()
                ms_yf_query = (time.perf_counter() - t_yf) * 1000
                raw_values.update(yf_vals)
                log_timing("SCREENING_FIN_YF_RESULT", ms_yf_query,
                           f"tickers_queried={len(yf_tickers)} values_returned={len(yf_vals)}")
            except Exception as exc:
                log_error(f"[SCREENING] YF query failed: {exc}")

        ms_parallel = (time.perf_counter() - t_parallel) * 1000
        log_timing("SCREENING_FIN_DB_PARALLEL", ms_parallel,
                   f"raw_values_total={len(raw_values)}")

    # ── Phase 4: operator filter (pure Python) ──
    t_op = time.perf_counter()
    threshold1_raw = value1 * DB_SCALE
    threshold2_raw = value2 * DB_SCALE
    passing: Dict[str, float] = {}

    for ticker, raw_val in raw_values.items():
        if raw_val is None:
            continue
        try:
            raw_float = float(raw_val)
        except (TypeError, ValueError):
            continue
        if _apply_operator(raw_float, operator, threshold1_raw, threshold2_raw):
            passing[ticker] = raw_float / DB_SCALE   # → $mm for display
    ms_op = (time.perf_counter() - t_op) * 1000
    log_timing("SCREENING_FIN_OPERATOR_FILTER", ms_op,
               f"raw_values={len(raw_values)} passing={len(passing)} op={operator}")

    # ── Phase 5: DataFrame join ──
    t_join = time.perf_counter()
    filtered = working_df[working_df["ticker"].isin(passing.keys())].copy()
    filtered[display_col] = filtered["ticker"].map(passing)
    rows_out = len(filtered)
    ms_join = (time.perf_counter() - t_join) * 1000
    log_timing("SCREENING_FIN_DF_JOIN", ms_join,
               f"rows_in={rows_in} rows_out={rows_out}")

    ms_total = (time.perf_counter() - t_total) * 1000
    log_timing("SCREENING_FIN_TOTAL", ms_total,
               f"stmt={stmt} metric={metric_info['label']} rows_in={rows_in} "
               f"rows_out={rows_out} sec={len(sec_tickers)} yf={len(yf_tickers)}")

    return filtered, {
        "type":        "financial",
        "statement":   stmt,
        "metric":      metric_info["label"],
        "operator":    operator,
        "value1":      value1,
        "value2":      value2,
        "timeframe":   timeframe,
        "period_type": period_type,
        "rows_in":     rows_in,
        "rows_out":    rows_out,
        "sec_tickers": len(sec_tickers),
        "yf_tickers":  len(yf_tickers),
        "raw_values":  len(raw_values),
        "passing":     len(passing),
        "elapsed_ms":  ms_total,
        "phase_ms": {
            "source_split":      ms_split,
            "sec_query":         ms_sec_query,
            "yf_query":          ms_yf_query,
            "operator_filter":   ms_op,
            "df_join":           ms_join,
        },
    }


# =============================================================================
# TABULAR MARKET DATA CRITERION  (Key Stats / Ratios — period-based, tab-equivalent)
# =============================================================================

_TABULAR_MAX_WORKERS = 12


def _screening_period_to_repo(period_type: str) -> str:
    return "quarterly" if period_type in ("CQ", "FQ") else "annual"


def _screening_date_window(
    period_type: str,
    year_sel,
    quarter: Optional[str],
) -> Tuple[date, date]:
    """Wide fetch window so repository can return all periods for index resolution."""
    today = date.today()
    if year_sel and year_sel != "Latest":
        try:
            y = int(year_sel)
        except (ValueError, TypeError):
            y = today.year
        if period_type in ("CQ", "FQ") and quarter:
            qn = int(str(quarter).replace("Q", ""))
            start_m = (qn - 1) * 3 + 1
            end_m = qn * 3
            start = date(y, start_m, 1)
            if end_m in (1, 3, 5, 7, 8, 10, 12):
                end_d = 31
            elif end_m in (4, 6, 9, 11):
                end_d = 30
            else:
                end_d = 29
            end = date(y, end_m, end_d)
            return date(y - 2, 1, 1), date(y + 1, 12, 31)
        return date(y - 1, 1, 1), date(y + 1, 12, 31)
    return date(today.year - 4, 1, 1), today


def _resolve_tabular_period_index(
    periods: list,
    period_type: str,
    year_sel,
    quarter: Optional[str],
    ticker: str,
) -> Optional[int]:
    """Pick period column index matching screening FY/CQ/FQ + year selection."""
    if not periods:
        return None

    candidates = [
        (i, p) for i, p in enumerate(periods)
        if not getattr(p, "is_forecast", False)
    ]
    if not candidates:
        candidates = list(enumerate(periods))

    def _latest_idx(matching):
        if not matching:
            return None
        return max(matching, key=lambda x: x[1].date)[0]

    if year_sel == "Latest" or year_sel is None:
        if period_type in ("CQ", "FQ") and quarter:
            qn = int(str(quarter).replace("Q", ""))
            if period_type == "CQ":
                matching = [(i, p) for i, p in candidates if p.calendar_quarter == qn]
            else:
                matching = [(i, p) for i, p in candidates if p.fiscal_quarter == qn]
            return _latest_idx(matching)
        return _latest_idx(candidates)

    try:
        year = int(year_sel)
    except (ValueError, TypeError):
        return _latest_idx(candidates)

    if period_type in ("CQ", "FQ") and quarter:
        qn = int(str(quarter).replace("Q", ""))
        if period_type == "CQ":
            matching = [
                (i, p) for i, p in candidates
                if p.calendar_quarter == qn and p.date.year == year
            ]
        else:
            matching = [
                (i, p) for i, p in candidates
                if p.fiscal_quarter == qn and p.date.year == year
            ]
        if matching:
            return _latest_idx(matching)
        matching = [(i, p) for i, p in candidates if p.fiscal_quarter == qn]
        return _latest_idx(matching)

    matching = [(i, p) for i, p in candidates if p.date.year == year]
    return _latest_idx(matching)


def _format_tabular_display_value(val: Optional[float], unit: str) -> Optional[float]:
    """Normalize display numeric for results column (already in tab units)."""
    if val is None:
        return None
    try:
        return round(float(val), 4)
    except (TypeError, ValueError):
        return None


_KEY_STATS_SEC_COL = {
    "total_revenue": "total_revenue",
    "gross_profit": "gross_profit",
    "ebitda": "ebitda",
    "ebit": "ebit",
    "cont_ops_income": "net_income_from_continuing_operations",
    "net_income": "net_income",
}

_KEY_STATS_YF_ITEM = {
    "total_revenue": "Total Revenue",
    "gross_profit": "Gross Profit",
    "ebitda": "EBITDA",
    "ebit": "EBIT",
    "cont_ops_income": "Net Income From Continuing Operations",
    "net_income": "Net Income",
}

_KEY_STATS_MARGIN = {
    "gross_profit_margin": ("gross_profit", "total_revenue"),
    "ebitda_margin": ("ebitda", "total_revenue"),
    "ebit_margin": ("ebit", "total_revenue"),
    "cont_ops_margin": ("net_income_from_continuing_operations", "total_revenue"),
    "net_income_margin": ("net_income", "total_revenue"),
}

_KEY_STATS_GROWTH_COL = {
    "revenue_growth_yoy": ("total_revenue", "Total Revenue"),
}


def _to_millions(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    return float(val) / DB_SCALE


def _bulk_margin_values(
    numerator: Dict[str, float],
    denominator: Dict[str, float],
    as_percent: bool = True,
) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for ticker, num_raw in numerator.items():
        den_raw = denominator.get(ticker)
        if num_raw is None or den_raw is None or den_raw == 0:
            continue
        num = num_raw / DB_SCALE
        den = den_raw / DB_SCALE
        if den == 0:
            continue
        pct = (num / den) * 100 if as_percent else (num / den)
        out[ticker] = round(pct, 4)
    return out


def _bulk_key_stats_growth(
    sec_tickers: List[str],
    yf_tickers: List[str],
    sec_col: str,
    yf_item: str,
    year: Optional[int],
    period_value: str,
    quarter_num: Optional[int],
) -> Dict[str, float]:
    """Bulk YoY / sequential growth (%) for revenue-like columns."""
    result: Dict[str, float] = {}
    is_cfg = STATEMENT_CONFIG["Income Statement"]

    def _growth_from_pairs(pairs: Dict[str, list]) -> None:
        for ticker, rows in pairs.items():
            if len(rows) < 2:
                continue
            rows_sorted = sorted(rows, key=lambda x: x[0])
            curr_dt, curr_val = rows_sorted[-1]
            prev_dt, prev_val = rows_sorted[-2]
            if period_value == "quarterly" and quarter_num:
                # YoY: match same quarter prior calendar year when possible
                try:
                    target = curr_dt.replace(year=curr_dt.year - 1)
                except ValueError:
                    target = curr_dt.replace(year=curr_dt.year - 1, day=28)
                prior = next((v for d, v in rows if d == target), None)
                if prior is not None and curr_val is not None and prior != 0:
                    result[ticker] = round(((curr_val - prior) / abs(prior)) * 100, 4)
                    continue
            if curr_val is not None and prev_val is not None and prev_val != 0:
                result[ticker] = round(((curr_val - prev_val) / abs(prev_val)) * 100, 4)

    if sec_tickers and sec_col:
        ticker_sql = _build_ticker_in_list(sec_tickers)
        date_clause = ""
        if year:
            date_clause = f"AND fiscal_date_ending BETWEEN '{year - 1}-01-01' AND '{year}-12-31'"
        query = f"""
            SELECT ticker, fiscal_date_ending, {sec_col} AS metric_value
            FROM {is_cfg['sec_table']}
            WHERE ticker IN ({ticker_sql})
              AND report_type = '{period_value}'
              AND {sec_col} IS NOT NULL
              {date_clause}
            ORDER BY ticker, fiscal_date_ending
        """
        rows = db_manager.execute_query_readonly(query) or []
        pairs: Dict[str, list] = {}
        for r in rows:
            pairs.setdefault(r["ticker"], []).append((r["fiscal_date_ending"], float(r["metric_value"])))
        if year:
            filtered: Dict[str, list] = {}
            for t, rs in pairs.items():
                yr_rows = [x for x in rs if x[0].year == year]
                prior_rows = [x for x in rs if x[0].year == year - 1]
                if yr_rows and prior_rows:
                    filtered[t] = [prior_rows[-1], yr_rows[-1]]
            pairs = filtered
        else:
            pairs = {t: rs[-2:] for t, rs in pairs.items() if len(rs) >= 2}
        _growth_from_pairs(pairs)

    if yf_tickers and yf_item:
        ticker_sql = _build_ticker_in_list(yf_tickers)
        safe_item = yf_item.replace("'", "''")
        date_clause = ""
        if year:
            date_clause = f"AND period_end BETWEEN '{year - 1}-01-01' AND '{year}-12-31'"
        query = f"""
            SELECT ticker, period_end AS fiscal_date_ending, value AS metric_value
            FROM {is_cfg['yf_table']}
            WHERE ticker IN ({ticker_sql})
              AND frequency = '{period_value}'
              AND line_item = '{safe_item}'
              AND value IS NOT NULL
              {date_clause}
            ORDER BY ticker, period_end
        """
        rows = db_manager.execute_query_readonly(query) or []
        pairs = {}
        for r in rows:
            pairs.setdefault(r["ticker"], []).append((r["fiscal_date_ending"], float(r["metric_value"])))
        if year:
            filtered = {}
            for t, rs in pairs.items():
                yr_rows = [x for x in rs if x[0].year == year]
                prior_rows = [x for x in rs if x[0].year == year - 1]
                if yr_rows and prior_rows:
                    filtered[t] = [prior_rows[-1], yr_rows[-1]]
            pairs = filtered
        else:
            pairs = {t: rs[-2:] for t, rs in pairs.items() if len(rs) >= 2}
        _growth_from_pairs(pairs)

    return result


def _try_bulk_tabular_values(
    tickers: List[str],
    statement: str,
    metric_key: str,
    period_type: str,
    year_sel,
    quarter: Optional[str],
) -> Optional[Dict[str, float]]:
    """Bulk SQL path for Key Stats (and simple Ratios later). Returns None if unsupported."""
    if statement != "Key Stats":
        return None

    period_value = _screening_period_to_repo(period_type)
    quarter_num = None
    if period_type in ("CQ", "FQ") and quarter:
        try:
            quarter_num = int(str(quarter).replace("Q", ""))
        except (ValueError, TypeError):
            quarter_num = None

    year = None
    if year_sel and year_sel != "Latest":
        try:
            year = int(year_sel)
        except (ValueError, TypeError):
            year = None

    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]
    is_cfg = STATEMENT_CONFIG["Income Statement"]

    if metric_key in _KEY_STATS_GROWTH_COL:
        sec_col, yf_item = _KEY_STATS_GROWTH_COL[metric_key]
        return _bulk_key_stats_growth(
            sec_tickers, yf_tickers, sec_col, yf_item, year, period_value, quarter_num,
        )

    if metric_key in _KEY_STATS_MARGIN:
        num_col, den_col = _KEY_STATS_MARGIN[metric_key]
        num_sec = _query_sec_latest(
            sec_tickers, is_cfg, num_col, year=year, period_value=period_value, quarter_num=quarter_num,
        )
        den_sec = _query_sec_latest(
            sec_tickers, is_cfg, den_col, year=year, period_value=period_value, quarter_num=quarter_num,
        )
        num_yf = _query_yf_latest(
            yf_tickers, is_cfg, _KEY_STATS_YF_ITEM.get(num_col, num_col),
            year=year, period_value=period_value, quarter_num=quarter_num,
        )
        den_yf = _query_yf_latest(
            yf_tickers, is_cfg, _KEY_STATS_YF_ITEM.get(den_col, den_col),
            year=year, period_value=period_value, quarter_num=quarter_num,
        )
        num_all = {**num_sec, **num_yf}
        den_all = {**den_sec, **den_yf}
        return _bulk_margin_values(num_all, den_all, as_percent=True)

    if metric_key in _KEY_STATS_SEC_COL:
        sec_col = _KEY_STATS_SEC_COL[metric_key]
        yf_item = _KEY_STATS_YF_ITEM[metric_key]
        raw: Dict[str, float] = {}
        sec_vals = _query_sec_latest(
            sec_tickers, is_cfg, sec_col, year=year, period_value=period_value, quarter_num=quarter_num,
        )
        yf_vals = _query_yf_latest(
            yf_tickers, is_cfg, yf_item, year=year, period_value=period_value, quarter_num=quarter_num,
        )
        for t, v in {**sec_vals, **yf_vals}.items():
            if v is not None:
                raw[t] = round(v / DB_SCALE, 4)
        return raw

    return None


def _fetch_ticker_tabular_metric(
    ticker: str,
    statement: str,
    metric_key: str,
    period_type: str,
    year_sel,
    quarter: Optional[str],
) -> Tuple[Optional[float], Optional[date], Optional[str]]:
    """Fetch one tab-equivalent metric value for a ticker. Returns (value, period_date, period_label)."""
    t0 = time.perf_counter()
    repo_pt = _screening_period_to_repo(period_type)
    start_date, end_date = _screening_date_window(period_type, year_sel, quarter)

    try:
        if statement == "Key Stats":
            data = KeyStatsRepository.get_key_stats_data(ticker, start_date, end_date, repo_pt)
            extract = KeyStatsRepository.extract_metric_value
        elif statement == "Ratios":
            data = RatiosRepository.get_ratios_data(ticker, start_date, end_date, repo_pt)
            extract = RatiosRepository.extract_metric_value
        else:
            return None, None, None
    except Exception as exc:
        log_error(f"[SCREENING] tabular fetch failed ticker={ticker} stmt={statement}: {exc}")
        return None, None, None

    periods = data.get("periods") or []
    idx = _resolve_tabular_period_index(periods, period_type, year_sel, quarter, ticker)
    if idx is None:
        return None, None, None

    val = extract(data, metric_key, idx)
    period = periods[idx]
    elapsed_ms = (time.perf_counter() - t0) * 1000
    if elapsed_ms > 500:
        log_timing(
            "SCREENING_TABULAR_SLOW_TICKER",
            elapsed_ms,
            f"ticker={ticker} stmt={statement} metric_key={metric_key} "
            f"period={period_type} year={year_sel}",
        )
    return val, period.date, getattr(period, "label", None)


def _tabular_thresholds(unit: str, value1: float, value2: float) -> Tuple[float, float]:
    """Compare using user-entered units (already $mm / % / x / $ per tab)."""
    return value1, value2


def apply_tabular_market_data_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Apply Key Stats or Ratios criterion using tab-equivalent repository data."""
    t_total = time.perf_counter()
    rows_in = len(working_df)

    stmt = criterion.get("statement")
    metric_info = criterion["metric_info"]
    metric_key = metric_info.get("metric_key")
    metric_label = metric_info.get("label", metric_key or "")
    operator = criterion["operator"]
    value1 = float(criterion["value1"])
    value2 = float(criterion.get("value2") or 0.0)
    display_col = criterion.get("display_col", metric_label)
    unit = metric_info.get("unit", "x")
    period_type = criterion.get("period_type", "FY")
    quarter = criterion.get("quarter")
    year_sel = criterion.get("year", "Latest")
    threshold1, threshold2 = _tabular_thresholds(unit, value1, value2)

    tickers = list(working_df["ticker"].values)
    if not tickers or not metric_key:
        return pd.DataFrame(columns=list(working_df.columns) + [display_col]), {
            "type": "financial", "rows_in": rows_in, "rows_out": 0, "elapsed_ms": 0,
        }

    log_info(
        f"[TIMING] SCREENING_TABULAR_START | stmt={stmt} metric={metric_label} "
        f"key={metric_key} period={period_type} year={year_sel} tickers={len(tickers)}"
    )

    passing: Dict[str, float] = {}
    missing = 0
    matched_periods: Dict[str, str] = {}
    raw_values: Dict[str, float] = {}
    used_bulk = False
    repo_calls = 0
    per_ticker_ms: List[Tuple[str, float]] = []
    ms_pool = 0.0

    t_bulk = time.perf_counter()
    bulk_vals = _try_bulk_tabular_values(
        tickers, stmt, metric_key, period_type, year_sel, quarter,
    )
    ms_bulk = (time.perf_counter() - t_bulk) * 1000

    if bulk_vals is not None:
        used_bulk = True
        raw_values = {t: v for t, v in bulk_vals.items() if v is not None}
        log_timing(
            "SCREENING_TABULAR_BULK_FETCH",
            ms_bulk,
            f"stmt={stmt} metric={metric_label} tickers={len(tickers)} values={len(raw_values)}",
        )
    else:
        def _process_one(ticker: str):
            t_one = time.perf_counter()
            val, pdate, plabel = _fetch_ticker_tabular_metric(
                ticker, stmt, metric_key, period_type, year_sel, quarter,
            )
            return ticker, val, pdate, plabel, (time.perf_counter() - t_one) * 1000

        t_pool = time.perf_counter()
        with ThreadPoolExecutor(max_workers=_TABULAR_MAX_WORKERS) as pool:
            futures = {pool.submit(_process_one, t): t for t in tickers}
            for fut in as_completed(futures):
                repo_calls += 1
                try:
                    ticker, val, pdate, plabel, elapsed_one = fut.result()
                except Exception as exc:
                    log_error(f"[SCREENING] tabular worker failed: {exc}")
                    continue
                per_ticker_ms.append((ticker, elapsed_one))
                if val is None:
                    missing += 1
                    continue
                try:
                    raw_values[ticker] = float(val)
                except (TypeError, ValueError):
                    missing += 1
                    continue
                if pdate:
                    matched_periods[ticker] = str(pdate)
        ms_pool = (time.perf_counter() - t_pool) * 1000
        avg_ms = (sum(ms for _, ms in per_ticker_ms) / len(per_ticker_ms)) if per_ticker_ms else 0
        slowest = sorted(per_ticker_ms, key=lambda x: x[1], reverse=True)[:10]
        slowest_str = ",".join(f"{t}:{ms:.0f}ms" for t, ms in slowest[:5])
        log_timing(
            "SCREENING_TABULAR_TICKER_FETCH_SUMMARY",
            ms_pool,
            f"stmt={stmt} metric={metric_label} tickers={len(tickers)} "
            f"repo_calls={repo_calls} avg_ms={avg_ms:.1f} missing={missing} "
            f"slowest={slowest_str}",
        )

    # annotate_only: year-range mode shows one column per year and applies NO
    # threshold, exactly like trailing quarters. Without this the per-year calls
    # would each filter to the companies passing a value test, and a company
    # would silently vanish from the years it did not pass.
    annotate_only = bool(criterion.get("annotate_only"))
    for ticker, fv in raw_values.items():
        if annotate_only or _apply_operator(fv, operator, threshold1, threshold2):
            disp = _format_tabular_display_value(fv, unit)
            if disp is not None:
                passing[ticker] = disp

    missing = len(tickers) - len(raw_values)
    if used_bulk:
        ms_pool = ms_bulk
    filtered = working_df[working_df["ticker"].isin(passing.keys())].copy()
    filtered[display_col] = filtered["ticker"].map(passing)
    rows_out = len(filtered)
    ms_total = (time.perf_counter() - t_total) * 1000

    log_timing(
        "SCREENING_TABULAR_TOTAL",
        ms_total,
        f"stmt={stmt} metric={metric_label} tickers={len(tickers)} "
        f"passing={len(passing)} missing={missing} rows_in={rows_in} rows_out={rows_out} "
        f"pool_ms={ms_pool:.0f} bulk={used_bulk} repo_calls={repo_calls}",
    )

    return filtered, {
        "type":           "financial",
        "statement":      stmt,
        "metric":         metric_label,
        "metric_key":     metric_key,
        "operator":       operator,
        "period_type":    period_type,
        "year":           year_sel,
        "rows_in":        rows_in,
        "rows_out":       rows_out,
        "missing":        missing,
        "passing":        len(passing),
        "elapsed_ms":     ms_total,
        "pool_ms":        ms_pool,
        "matched_periods": len(matched_periods),
    }


def apply_key_stats_criterion(criterion: Dict, working_df: pd.DataFrame) -> Tuple[pd.DataFrame, Dict]:
    criterion = {**criterion, "statement": "Key Stats"}
    return apply_tabular_market_data_criterion(criterion, working_df)


def apply_ratios_criterion(criterion: Dict, working_df: pd.DataFrame) -> Tuple[pd.DataFrame, Dict]:
    criterion = {**criterion, "statement": "Ratios"}
    return apply_tabular_market_data_criterion(criterion, working_df)


# =============================================================================
# SEGMENT STATEMENT CRITERIA  (Business / Geographical Segments)
# =============================================================================

_SEGMENT_BULK_CHUNK = 20
_SEGMENT_VALUES_CACHE_CHUNK = 500
_SEGMENT_OPTIONS_LIMIT = 500
# Geographic members collapse to ~220 named places, so the raw read must not be
# capped at the display size — a cap applied before collapsing would silently
# drop places as filings add spellings. Business members (~1.8K) are read whole
# too: a 500 cap left every one-company segment out of the dropdown, and the
# workbook's filters (Product = Pet Food & Treats) mostly land on those.
_SEGMENT_GEO_ROWS_LIMIT = 1500
_SEGMENT_BUSINESS_ROWS_LIMIT = 6000
_SEGMENT_OPTIONS_UI_TIMEOUT_S = 3.0
_SEGMENT_STATEMENT_DB_TIMEOUT_MS = 15000
ENABLE_SEGMENT_REPOSITORY_FALLBACK = False
ENABLE_SEGMENT_LIVE_SQL_FALLBACK = False
if os.environ.get("ENABLE_SEGMENT_LIVE_SQL_FALLBACK", "").strip().lower() in ("1", "true", "yes", "on"):
    ENABLE_SEGMENT_LIVE_SQL_FALLBACK = True
SEGMENT_MEMBER_CACHE_TABLE = "coreiq_screening_segment_member_cache"
SEGMENT_VALUES_CACHE_TABLE = "coreiq_screening_segment_values_cache"
SEGMENT_CACHE_UNAVAILABLE_MESSAGE = (
    "Segment screening cache is not available. Please build the segment values cache "
    "or run this in slow fallback mode."
)

# ─── Preset segment member labels (hardcoded from real v4 dimension_member_label
#     values, same as used in the market data Segments tab). These are inserted
#     into SEGMENT_MEMBER_CACHE_TABLE on startup so segment member dropdowns load
#     in <5ms even before the full values cache is built.
_BIZ_MEMBER_PRESETS: List[Tuple[str, str, int]] = [
    # (segment_type, member_label, approx_company_count)
    ("business", "AWS",                         1),
    ("business", "Abercrombie",                 1),
    ("business", "Accessories",                 3),
    ("business", "Advertising",                 2),
    ("business", "Apparel",                     8),
    ("business", "Asia",                        2),
    ("business", "APAC Segment",                2),
    ("business", "Calvin Klein",                1),
    ("business", "Coach",                       1),
    ("business", "Converse",                    1),
    ("business", "Digital Advertising",         1),
    ("business", "Direct-to-Consumer",          4),
    ("business", "E-Commerce",                  3),
    ("business", "Equipment",                   4),
    ("business", "Footwear",                    6),
    ("business", "Google Cloud",                1),
    ("business", "Google Services",             1),
    ("business", "Hardware",                    2),
    ("business", "Hollister",                   1),
    ("business", "Kate Spade",                  1),
    ("business", "Menswear",                    2),
    ("business", "Microsoft Cloud",             1),
    ("business", "NIKE Brand",                  1),
    ("business", "Online stores",               1),
    ("business", "Other Bets",                  1),
    ("business", "Other businesses",            3),
    ("business", "Physical stores",             1),
    ("business", "Productivity and Business Processes", 1),
    ("business", "Sam's Club",                  1),
    ("business", "Services",                    3),
    ("business", "Software",                    2),
    ("business", "Stuart Weitzman",             1),
    ("business", "Tapestry",                    1),
    ("business", "Third-party seller services", 1),
    ("business", "Tommy Hilfiger",              1),
    ("business", "Walmart U.S.",                1),
    ("business", "Walmart International",       1),
    ("business", "Wholesale",                   4),
    ("business", "Womenswear",                  2),
]
_GEO_MEMBER_PRESETS: List[Tuple[str, str, int]] = [
    ("geographical", "Africa",                              3),
    ("geographical", "Americas",                            8),
    ("geographical", "Americas Retail",                     1),
    ("geographical", "APAC Segment",                        3),
    ("geographical", "Asia",                                8),
    ("geographical", "Asia Pacific",                        5),
    ("geographical", "Asia-Pacific",                        4),
    ("geographical", "Australia",                           2),
    ("geographical", "Canada",                              4),
    ("geographical", "China",                               4),
    ("geographical", "Domestic",                            6),
    ("geographical", "EMEA",                                5),
    ("geographical", "Europe",                              12),
    ("geographical", "Europe, Middle East and Africa",      4),
    ("geographical", "Foreign",                             5),
    ("geographical", "France",                              2),
    ("geographical", "Germany",                             2),
    ("geographical", "Greater China",                       3),
    ("geographical", "India",                               2),
    ("geographical", "International",                       15),
    ("geographical", "International Retail Stores and E-commerce Operations", 1),
    ("geographical", "Japan",                               5),
    ("geographical", "Latin America",                       4),
    ("geographical", "Middle East",                         2),
    ("geographical", "North America",                       12),
    ("geographical", "Other",                               6),
    ("geographical", "Rest of Asia Pacific",                3),
    ("geographical", "Rest of World",                       5),
    ("geographical", "South Korea",                         1),
    ("geographical", "United Kingdom",                      4),
    ("geographical", "United States",                       10),
]


def populate_segment_member_cache_from_presets() -> int:
    """Upsert the hardcoded preset segment member labels into the member cache.

    Called on startup so the 'Load Segment Members' dropdown works instantly
    even before the full values cache is built.  Returns the number of rows
    written.
    """
    try:
        ensure_segment_member_cache_table()
        all_presets = _BIZ_MEMBER_PRESETS + _GEO_MEMBER_PRESETS
        rows_written = 0
        batch: List[tuple] = []
        for seg_type, label, cnt in all_presets:
            normalized = label.lower().strip()
            batch.append((seg_type, label, normalized, cnt))

        if not batch:
            return 0

        # Individual upserts (small set — ~75 rows, run once on startup)
        upsert_sql = f"""
            INSERT INTO {SEGMENT_MEMBER_CACHE_TABLE}
                (segment_type, member_label, member_label_normalized, company_count)
            VALUES (:seg_type, :label, :norm, :cnt)
            ON DUPLICATE KEY UPDATE
                company_count = GREATEST(company_count, VALUES(company_count)),
                updated_at    = CURRENT_TIMESTAMP
        """
        rows_written = 0
        for seg_type, label, normalized, cnt in batch:
            db_manager.execute_insert(upsert_sql, {
                "seg_type": seg_type,
                "label": label,
                "norm": normalized,
                "cnt": cnt,
            })
            rows_written += 1
        log_info(f"[SCREENING] segment member cache: upserted {rows_written} preset labels")
        return rows_written
    except Exception as exc:
        log_error(f"[SCREENING] populate_segment_member_cache_from_presets failed: {exc}")
        return 0


# Background job state (module-level, survives across Streamlit reruns in same process)
import threading as _threading
_segment_cache_build_lock  = _threading.Lock()
_segment_cache_build_state = {"running": False, "progress": 0, "total": 0, "last_error": ""}

# Cooldown for the user-request lazy rebuild (19-Jul-2026 crash-loop fix). The
# segment cache is normally populated by the off-hours auto-refresh scheduler; a
# user's screening click should NOT keep kicking off the multi-minute v5 rebuild.
# When the cache is empty we degrade to "unavailable" (N/A) and start at most ONE
# background rebuild per this window, letting the scheduler own the real refresh.
_LAZY_REBUILD_COOLDOWN_SEC = 1800  # 30 min
_last_lazy_rebuild_ts = 0.0


def get_segment_cache_build_state() -> dict:
    """Return a snapshot of the background cache-build state."""
    with _segment_cache_build_lock:
        return dict(_segment_cache_build_state)


def _segment_cache_universe() -> List[str]:
    """Tickers to (re)build the segment cache for.

    Sourced from the small ``coreiq_companies`` master — a fast indexed read.
    Companies without dimensioned 10-K segment facts yield zero entries in the
    per-ticker pass that follows. No fallback to filing_metrics_v5 (7.75M-row scan).
  """
    try:
        rows = db_manager.execute_query_readonly(
            "SELECT ticker FROM coreiq_companies "
            "WHERE ticker IS NOT NULL AND TRIM(ticker) <> ''"
        ) or []
        tickers = sorted({r["ticker"] for r in rows if r.get("ticker")})
        if tickers:
            return tickers
    except Exception as exc:
        log_error(f"[SCREENING] _segment_cache_universe: company-master lookup failed: {exc}")

    raise RuntimeError(SEGMENT_CACHE_UNAVAILABLE_MESSAGE)


def _segment_cache_entries(ticker: str, biz: Dict, geo: Dict) -> List[tuple]:
    """One company's classified segments as cache rows:
    (ticker, segment_type, metric_key, member, year, value_mm).

    Business segments are screened as the business team's workbook names them
    (business_segment_map): spellings of one segment merge into its member,
    non-segments (corporate, eliminations, guarantor columns) are dropped, and
    places move to geography. The Segments tab is unaffected: it still shows
    the member where and how the filer put it.

    A place moved out of Business is indexed under geography. It is the only
    geography some filers publish — McDonald's reports "United States" as a
    segment and files no geographic revenue at all, so screening on a geography
    used to miss it entirely.

    The company's own geographic disclosure always wins, whole. Amazon reports a
    "North America" segment AND a United States / Germany / UK / Japan geographic
    breakdown — different cuts of the same revenue, so mixing them would list
    426bn of "North America" beside 490bn of "United States". The segment copy is
    written only for a metric and year where the geographic disclosure says
    nothing at all, which is why matching member by member is not enough.
    """
    from data.business_segment_map import split_business_members

    filed_as_geo = {
        (metric_key, int(year))
        for metric_key, members in geo.items()
        for by_year in members.values()
        for year, value in by_year.items() if value is not None
    }
    entries: List[tuple] = []
    for metric_key, members in geo.items():
        for member, by_year in members.items():
            for year, value in by_year.items():
                if value is not None:
                    entries.append((ticker, "geographical", metric_key, member, int(year), float(value)))
    for metric_key, members in biz.items():
        business, places = split_business_members(members)
        for segment_type, data in (("business", business), ("geographical", places)):
            for member, by_year in data.items():
                for year, value in by_year.items():
                    year = int(year)
                    if segment_type == "geographical" and (metric_key, year) in filed_as_geo:
                        continue
                    entries.append((ticker, segment_type, metric_key, member, year, value))
    return entries


def _segment_entries_for_tickers(tickers, ticker_chunk: int = 12, progress_cb=None,
                                 raise_on_timeout: bool = True):
    """The Segments tab's own tables for `tickers`, as screener cache rows.

    Read from SegmentDataRepository.full_segment_tables — the stored tables the tab
    itself shows — so every number on the Segments tab is the number the screener
    filters on, for every company, including rows only the tab's builder adds
    (US-only companies' "United States = total revenue"). Deriving them a second
    way here had drifted: Kroger, Macy's and CVS were missing 13-14 cells each.

    Returns (entries, skipped_tickers). Each entry is
    (ticker, segment_type, metric_key, member, year, value_mm).
    With `raise_on_timeout` (the full rebuild) any failed company aborts the run,
    because that build republishes the whole table and a partial result would drop
    good data. The incremental path clears the flag instead: it writes per ticker,
    so the tickers that succeeded are safe to publish and the failed ones are
    reported back so the caller can retry them rather than lose them.
    ``ticker_chunk`` is kept for callers; companies are read one at a time.
    """
    import time as _seg_time
    entries: List[tuple] = []
    skipped: List[str] = []
    for done, tk in enumerate(tickers, 1):
        try:
            tables = SegmentDataRepository.full_segment_tables(tk, "annual", fresh=True) or {}
        except Exception as exc:
            skipped.append(tk)
            log_error(f"[SCREENING] segment cache: {tk} failed — {str(exc)[:160]}")
            continue
        entries.extend(_segment_cache_entries(
            tk, tables.get("business_segments") or {}, tables.get("geo_segments") or {}))
        if progress_cb:
            try:
                progress_cb(done, len(tickers))
            except Exception:
                pass
        _seg_time.sleep(0.02)      # yield the GIL to interactive requests between companies
    if skipped and raise_on_timeout:
        # ABORT before the whole-table swap. The zero-downtime publish REPLACES the
        # live cache, so publishing a build that skipped chunks would drop those
        # tickers' existing (good) segment data. Raise instead: callers catch it,
        # leave the live cache untouched, and last_built_max_id is not advanced, so
        # it simply retries on the next poll.
        raise RuntimeError(
            f"segment cache build aborted: {len(skipped)} tickers timed out — "
            f"first few: {', '.join(skipped[:10])}"
        )

    return entries, skipped


# Incremental refresh guardrails. Past these, a whole-table staging swap is both
# faster than thousands of per-ticker statements and safer (atomic publish).
_SEGMENT_INCREMENTAL_MAX_TICKERS = 60
_SEGMENT_INCREMENTAL_MAX_SHARE = 0.25


def _tickers_changed_since(last_max_id: int, cur_max_id: int) -> List[str]:
    """Tickers with dimensioned 10-K rows added since the last cache build.

    A primary-key range scan over the delta only, so cost tracks how much new
    data arrived, not how big the table is (16.7M rows and growing).
    """
    if cur_max_id <= last_max_id:
        return []
    rows = db_manager.execute_query_readonly(
        """
        SELECT DISTINCT ticker
        FROM   coreiq_filing_metrics_v5
        WHERE  id > :last_id AND id <= :cur_id
          AND  is_dimensioned = 1
          AND  doc_type = '10-K'
          AND  ticker IS NOT NULL AND TRIM(ticker) <> ''
        """,
        {"last_id": last_max_id, "cur_id": cur_max_id},
    ) or []
    return sorted({r["ticker"] for r in rows if r.get("ticker")})


def _refresh_segment_member_cache() -> int:
    """Recompute the member dropdown cache from the live values table.

    Aggregate-only (one GROUP BY over ~57K rows), published by rename so the
    dropdown is never observed empty mid-refresh.
    """
    member_stg = f"{SEGMENT_MEMBER_CACHE_TABLE}_staging"
    for _t in (member_stg, f"{member_stg}_old"):
        db_manager.execute_delete(f"DROP TABLE IF EXISTS {_t}")
    db_manager.execute_insert(f"CREATE TABLE {member_stg} LIKE {SEGMENT_MEMBER_CACHE_TABLE}")
    rows = db_manager.execute_insert(
        f"""
        INSERT INTO {member_stg}
            (segment_type, member_label, member_label_normalized, company_count)
        SELECT segment_type, member_label, LOWER(TRIM(member_label)),
               COUNT(DISTINCT ticker)
        FROM {SEGMENT_VALUES_CACHE_TABLE}
        WHERE metric_key = 'Revenues'
        GROUP BY segment_type, member_label
        ON DUPLICATE KEY UPDATE
            company_count = GREATEST(company_count, VALUES(company_count)),
            updated_at = CURRENT_TIMESTAMP
        """
    )
    db_manager.execute_insert(
        f"RENAME TABLE {SEGMENT_MEMBER_CACHE_TABLE} TO {member_stg}_old, "
        f"{member_stg} TO {SEGMENT_MEMBER_CACHE_TABLE}"
    )
    db_manager.execute_delete(f"DROP TABLE IF EXISTS {member_stg}_old")
    return int(rows or 0)


def build_segment_values_cache_for_tickers(tickers: List[str]) -> Dict[str, int]:
    """Refresh the segment cache for just `tickers`, leaving every other row alone.

    The full rebuild replays all ~400 tickers and swaps the whole 57K-row table.
    When one new 10-K lands, that is almost entirely wasted work: the incremental
    path reclassifies only the companies whose source rows actually changed and
    replaces those tickers' rows in place.

    Per ticker the old rows are deleted and the fresh ones inserted, so members
    that disappeared from a restated filing are removed rather than lingering.
    A ticker that legitimately yields no entries still has its stale rows cleared.
    """
    if not tickers:
        return {"tickers": 0, "rows": 0, "entries": 0}

    ensure_segment_values_cache_table()
    ensure_segment_member_cache_table()

    # Small chunks: a changed-ticker set is tiny, and narrower queries are far
    # less likely to hit the 20s server-side ceiling on data-heavy filers.
    entries, skipped = _segment_entries_for_tickers(
        tickers, ticker_chunk=4, raise_on_timeout=False)
    done = [t for t in tickers if t not in set(skipped)]

    # Only tickers whose scan completed are rewritten. A ticker that timed out
    # keeps its existing (good) rows and is reported back for retry — deleting
    # them and inserting nothing would silently blank a company's segments.
    by_ticker: Dict[str, List[tuple]] = {t: [] for t in done}
    for entry in entries:
        if entry[0] in by_ticker:
            by_ticker[entry[0]].append(entry)

    written = 0
    for ticker, rows in by_ticker.items():
        db_manager.execute_delete(
            f"DELETE FROM {SEGMENT_VALUES_CACHE_TABLE} WHERE ticker = :tk", {"tk": ticker}
        )
        ch = _SEGMENT_VALUES_CACHE_CHUNK
        for off in range(0, len(rows), ch):
            block = rows[off:off + ch]
            vals, params = [], {}
            for i, (tk, seg_type, metric_key, member, year, value) in enumerate(block):
                vals.append(f"(:tk{i}, :st{i}, :mk{i}, :mem{i}, :yr{i}, :val{i})")
                params.update({f"tk{i}": tk, f"st{i}": seg_type, f"mk{i}": metric_key,
                               f"mem{i}": member, f"yr{i}": year, f"val{i}": value})
            db_manager.execute_insert(
                f"""
                INSERT INTO {SEGMENT_VALUES_CACHE_TABLE}
                    (ticker, segment_type, metric_key, member_label, report_fiscal_year, value_mm)
                VALUES {", ".join(vals)}
                ON DUPLICATE KEY UPDATE value_mm = VALUES(value_mm), updated_at = CURRENT_TIMESTAMP
                """,
                params,
            )
            written += len(block)

    members = _refresh_segment_member_cache()
    log_info(
        f"[SCREENING] incremental segment cache: {len(done)}/{len(tickers)} ticker(s) → "
        f"{written} rows, {members} member rows refreshed"
        + (f"; {len(skipped)} timed out, will retry: {', '.join(skipped[:10])}" if skipped else "")
    )
    return {"tickers": len(done), "rows": written, "entries": len(entries),
            "members": members, "mode": "incremental", "skipped": skipped}


def build_segment_values_cache(progress_cb=None, ticker_chunk: int = 12) -> Dict[str, int]:
    """Rebuild the screening segment values cache from the SAME classification
    logic the market-data Segments tab uses.

    Replays ``SegmentDataRepository._classify_segment_rows`` (wrapper-unwrap +
    geo-routing + canonicalisation + first-wins) over every SEC ticker, so the
    screener can never drift from the Segments tab. Unlike the old pure-SQL
    ``REPLACE INTO ... SELECT`` build, this correctly:
      • unwraps multi-axis 'Operating Segments' wrapper facts (Costco geo,
        Honeywell/AMD business segments that live only on the wrapper),
      • routes business-tagged geographies to the geo table,
      • canonicalises geo drift ('United States Operations' → 'United States'),
      • drops aggregate/elimination/pension members that polluted the cache
        (e.g. the 114 tickers previously cached under member 'Operating Segments').

    The whole table is replaced (not upserted) so stale members are removed, then
    the member cache is refreshed. Returns {'tickers','rows','entries'} counts.
    """
    from utils.constants import SEGMENT_ALL_AXES

    ensure_segment_values_cache_table()
    ensure_segment_member_cache_table()

    tickers = _segment_cache_universe()
    total_t = len(tickers)
    entries, _skipped = _segment_entries_for_tickers(
        tickers, ticker_chunk=ticker_chunk, progress_cb=progress_cb)

    # Completeness guard (19-Jul-2026). Never PUBLISH a build that covers far fewer
    # tickers than the live cache — that signals a partial/failed run (e.g. silent
    # empty chunks from a swallowed read error), not a genuine shrink. Abort and keep
    # the live cache rather than swapping in a regression. (A real drop that large
    # would need a data change, which the next run picks up once the count recovers.)
    new_tickers = len({e[0] for e in entries})
    try:
        _cur_tickers = int((get_segment_values_cache_status() or {}).get("distinct_tickers", 0) or 0)
    except Exception:
        _cur_tickers = 0
    if _cur_tickers >= 30 and new_tickers < 0.7 * _cur_tickers:
        raise RuntimeError(
            f"segment cache build aborted: new build covers {new_tickers} tickers "
            f"with data vs {_cur_tickers} in the live cache — looks partial, not publishing"
        )

    # Zero-downtime publish (18-Jul-2026): build the full fresh set into STAGING
    # tables, then atomically RENAME them into place. Once this rebuild became
    # automated/periodic, the old in-place DELETE-then-INSERT left the live table
    # partially populated for ~20-60s each run — a user hitting the screener then
    # saw missing segments. The staging swap makes readers see either the whole
    # old cache or the whole new one, never a partial state. The rows written are
    # byte-for-byte identical to the old path (same columns, VALUES, and
    # ON DUPLICATE KEY dedup) — only the publish mechanism changed, not the data.
    values_stg = f"{SEGMENT_VALUES_CACHE_TABLE}_staging"
    member_stg = f"{SEGMENT_MEMBER_CACHE_TABLE}_staging"
    # Clean any leftovers from a prior crashed build, then clone the live schema
    # (CREATE ... LIKE copies columns, PK, and every index verbatim).
    for _t in (values_stg, member_stg, f"{values_stg}_old", f"{member_stg}_old"):
        db_manager.execute_delete(f"DROP TABLE IF EXISTS {_t}")
    db_manager.execute_insert(f"CREATE TABLE {values_stg} LIKE {SEGMENT_VALUES_CACHE_TABLE}")
    db_manager.execute_insert(f"CREATE TABLE {member_stg} LIKE {SEGMENT_MEMBER_CACHE_TABLE}")

    inserted = 0
    ch = _SEGMENT_VALUES_CACHE_CHUNK
    for off in range(0, len(entries), ch):
        block = entries[off:off + ch]
        vals, p = [], {}
        for i, (tk, st_, mk, mem, yr, val) in enumerate(block):
            vals.append(f"(:tk{i}, :st{i}, :mk{i}, :mem{i}, :yr{i}, :val{i})")
            p[f"tk{i}"] = tk
            p[f"st{i}"] = st_
            p[f"mk{i}"] = mk
            p[f"mem{i}"] = mem
            p[f"yr{i}"] = yr
            p[f"val{i}"] = val
        # PK collisions within the fresh set are deduped via ON DUPLICATE KEY
        # (last-wins; entries already first-wins-ordered upstream).
        db_manager.execute_insert(
            f"""
            INSERT INTO {values_stg}
                (ticker, segment_type, metric_key, member_label, report_fiscal_year, value_mm)
            VALUES {", ".join(vals)}
            ON DUPLICATE KEY UPDATE value_mm = VALUES(value_mm), updated_at = CURRENT_TIMESTAMP
            """,
            p,
        )
        inserted += len(block)

    # Build the member dropdown cache from the freshly staged values.
    db_manager.execute_insert(
        f"""
        INSERT INTO {member_stg}
            (segment_type, member_label, member_label_normalized, company_count)
        SELECT segment_type, member_label, LOWER(TRIM(member_label)),
               COUNT(DISTINCT ticker)
        FROM {values_stg}
        WHERE metric_key = 'Revenues'
        GROUP BY segment_type, member_label
        ON DUPLICATE KEY UPDATE
            company_count = GREATEST(company_count, VALUES(company_count)),
            updated_at = CURRENT_TIMESTAMP
        """
    )

    # Atomic swap: both live tables flip to the fresh set in ONE statement
    # (MySQL RENAME TABLE is all-or-nothing across every pair). Then drop old.
    db_manager.execute_insert(
        f"RENAME TABLE "
        f"{SEGMENT_VALUES_CACHE_TABLE} TO {values_stg}_old, {values_stg} TO {SEGMENT_VALUES_CACHE_TABLE}, "
        f"{SEGMENT_MEMBER_CACHE_TABLE} TO {member_stg}_old, {member_stg} TO {SEGMENT_MEMBER_CACHE_TABLE}"
    )
    db_manager.execute_delete(f"DROP TABLE IF EXISTS {values_stg}_old")
    db_manager.execute_delete(f"DROP TABLE IF EXISTS {member_stg}_old")

    log_info(
        f"[SCREENING] build_segment_values_cache: {total_t} tickers → "
        f"{inserted} rows ({len(entries)} entries) [zero-downtime swap]"
    )
    return {"tickers": total_t, "rows": inserted, "entries": len(entries)}


def rebuild_segment_values_cache_async() -> bool:
    """Start the segment values cache build in a background thread.

    Uses a server-side MySQL INSERT...SELECT that runs entirely within the DB
    engine — no Python row iteration.  Returns False if already running.
    """
    with _segment_cache_build_lock:
        if _segment_cache_build_state["running"]:
            return False
        _segment_cache_build_state.update(running=True, progress=0, total=2, last_error="")

    def _run():
        try:
            # Single source of truth: replay the Segments-tab classifier over the
            # whole universe (wrapper-unwrap + geo-routing + first-wins). Replaces
            # the old pure-SQL build that missed wrapper-only segments (Costco geo,
            # Honeywell business) and cached garbage 'Operating Segments' members.
            def _cb(done: int, total: int) -> None:
                with _segment_cache_build_lock:
                    _segment_cache_build_state["progress"] = done
                    _segment_cache_build_state["total"] = total

            log_info("[SCREENING] rebuild_segment_cache: building from shared classifier...")
            stats = build_segment_values_cache(progress_cb=_cb)
            log_info(
                f"[SCREENING] rebuild_segment_cache done: "
                f"{stats['tickers']} tickers, {stats['rows']} rows"
            )

            with _segment_cache_build_lock:
                _segment_cache_build_state.update(
                    running=False, progress=stats["tickers"],
                    total=stats["tickers"], last_error="",
                )

        except Exception as exc:
            err = str(exc)
            log_error(f"[SCREENING] rebuild_segment_cache FAILED: {err}")
            with _segment_cache_build_lock:
                _segment_cache_build_state.update(running=False, last_error=err)

    t = _threading.Thread(target=_run, daemon=True, name="seg-cache-rebuild")
    t.start()
    return True


# ---------------------------------------------------------------------------
# Scheduled staleness-driven refresh  (18-Jul-2026)
# The lazy trigger (rebuild_segment_values_cache_async on total_rows==0) only
# fires when the cache is EMPTY, but this is a persistent DB table that never
# empties — so it never auto-refreshed and drifted 24 days stale (STG: last built
# 2026-06-24) as new 10-K filings landed. Source coreiq_filing_metrics_v5 is
# append-only, so MAX(id) (a PK seek — instant; data_insert_timestamp is
# unindexed and full-scans 14.4M rows) is a cheap high-water mark: rebuild only
# when it grew. Exactly-once across instances via an atomic conditional-UPDATE.
# Spec: docs/superpowers/specs/2026-07-18-log-investigation-and-segment-cache-automation-design.md
# ---------------------------------------------------------------------------
SEGMENT_REFRESH_STATE_TABLE = "coreiq_screening_segment_refresh_state"
_SEGMENT_STALE_RECLAIM_HOURS = 3  # a crashed build releases its claim after this


def _ensure_segment_refresh_state_table() -> None:
    db_manager.execute_insert(
        f"""
        CREATE TABLE IF NOT EXISTS {SEGMENT_REFRESH_STATE_TABLE} (
            id                TINYINT   NOT NULL DEFAULT 1,
            last_built_max_id BIGINT    NOT NULL DEFAULT 0,
            last_built_at     DATETIME  NULL,
            building          TINYINT   NOT NULL DEFAULT 0,
            building_since    DATETIME  NULL,
            PRIMARY KEY (id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    # Added 2026-10-06 with the classifier gate below; the table predates it.
    # MySQL 8 has no ADD COLUMN IF NOT EXISTS; firing the ALTER on every call logged a
    # "Duplicate column" ERROR each time, so look the column up first.
    has_column = db_manager.fetch_one(
        "SELECT 1 AS present FROM information_schema.columns "
        "WHERE table_schema = DATABASE() AND table_name = :table_name "
        "AND column_name = 'classifier_version'",
        {"table_name": SEGMENT_REFRESH_STATE_TABLE},
    )
    if not has_column:
        try:
            db_manager.execute_insert(
                f"ALTER TABLE {SEGMENT_REFRESH_STATE_TABLE} "
                f"ADD COLUMN classifier_version VARCHAR(16) NOT NULL DEFAULT ''"
            )
        except Exception:
            pass
    db_manager.execute_insert(
        f"INSERT IGNORE INTO {SEGMENT_REFRESH_STATE_TABLE} (id, last_built_max_id) VALUES (1, 0)"
    )


@functools.lru_cache(maxsize=1)
def _segment_classifier_version() -> str:
    """Hash of the code that decides what a segment is and where it belongs.

    The refresh gate below watches coreiq_filing_metrics_v5 growing, so a deploy
    that changes classification alone never rebuilt anything: segment data comes
    from 10-Ks, which land in a burst each spring, and until the next one the
    screener kept serving members the previous rules produced. The fix that put
    McDonald's "United States" into the geographic index would have sat dormant
    for months. Hashing the segment rules (SegmentDataRepository.rules_version)
    means a change to them is itself a reason to rebuild, once.
    """
    import inspect
    from data import business_segment_map

    # The business workbook decides which business members exist, so a new
    # workbook (a regenerated JSON) is a reason to rebuild just like new rules.
    sources = [SegmentDataRepository.rules_version(), inspect.getsource(_segment_cache_entries),
               inspect.getsource(business_segment_map),
               business_segment_map.MAP_PATH.read_text(encoding="utf-8")]
    return hashlib.sha1("".join(sources).encode("utf-8", "replace")).hexdigest()[:12]


def _v5_max_id() -> int:
    """Cheap append-only high-water mark of the source table (PK seek, instant)."""
    rows = db_manager.execute_query_readonly(
        "SELECT MAX(id) AS mx FROM coreiq_filing_metrics_v5", {}
    ) or []
    try:
        return int(rows[0]["mx"] or 0) if rows else 0
    except Exception:
        return 0


def refresh_segment_cache_if_stale(force: bool = False) -> dict:
    """Rebuild the segment values+member caches ONLY when the source table grew.

    Returns an action dict: {'action': 'built'|'fresh'|'claimed_elsewhere'|
    'in_process'|'error', ...}. Safe to call from a scheduler tick or admin button.
    On the very first run (last_built_max_id=0) it always rebuilds once, then only
    when v5's MAX(id) advances.
    """
    out: dict = {"action": "fresh"}
    try:
        _ensure_segment_refresh_state_table()
        cur_max = _v5_max_id()
        st_rows = db_manager.execute_query_readonly(
            f"SELECT last_built_max_id, classifier_version "
            f"FROM {SEGMENT_REFRESH_STATE_TABLE} WHERE id = 1", {}
        ) or []
        last_max = int(st_rows[0]["last_built_max_id"] or 0) if st_rows else 0
        built_with = (st_rows[0].get("classifier_version") or "") if st_rows else ""
        classifier = _segment_classifier_version()

        if not force and cur_max <= last_max and built_with == classifier:
            out.update(action="fresh", max_id=cur_max, last_built_max_id=last_max)
            return out

        # In-process guard: never run alongside the lazy async rebuild.
        with _segment_cache_build_lock:
            if _segment_cache_build_state["running"]:
                out["action"] = "in_process"
                return out
            _segment_cache_build_state.update(running=True, progress=0, total=0, last_error="")

        try:
            # Cross-instance exactly-once: only the winner (building 0→1, or a
            # >N-hour-stale stuck build reclaimed) proceeds. rowcount 1 == we won.
            claimed = db_manager.execute_update(
                f"""
                UPDATE {SEGMENT_REFRESH_STATE_TABLE}
                   SET building = 1, building_since = UTC_TIMESTAMP()
                 WHERE id = 1
                   AND (building = 0
                        OR building_since IS NULL
                        OR building_since < UTC_TIMESTAMP() - INTERVAL {_SEGMENT_STALE_RECLAIM_HOURS} HOUR)
                """
            )
            if not force and claimed != 1:
                out["action"] = "claimed_elsewhere"
                return out

            # Incremental by default: reclassify only the companies whose source
            # rows actually changed. Fall back to a full rebuild when there is no
            # usable baseline (first ever build) or when so much changed that the
            # whole-table staging swap is both cheaper and safer.
            changed = [] if last_max <= 0 else _tickers_changed_since(last_max, cur_max)
            universe_size = len(_segment_cache_universe())
            full_rebuild = (
                force
                or last_max <= 0
                or built_with != classifier   # new rules reach every ticker
                or not changed
                or len(changed) > _SEGMENT_INCREMENTAL_MAX_TICKERS
                or len(changed) > universe_size * _SEGMENT_INCREMENTAL_MAX_SHARE
            )
            log_info(
                f"[SEG_REFRESH] building — v5 max_id {last_max}→{cur_max} force={force} "
                f"changed_tickers={len(changed)} mode={'full' if full_rebuild else 'incremental'}"
            )
            t0 = time.perf_counter()
            if full_rebuild:
                stats = build_segment_values_cache()
                stats["mode"] = "full"
            else:
                stats = build_segment_values_cache_for_tickers(changed)
                stats["changed_tickers"] = ", ".join(changed[:20])
            # Same freshness gate rebuilds the additional-data cache (credit
            # ratings / store counts) — both derive from coreiq_filing_metrics_v5.
            try:
                _addl = build_additional_data_cache()
                log_info(f"[SEG_REFRESH] additional-data cache: {_addl}")
            except Exception as _ae:
                log_error(f"[SEG_REFRESH] additional-data cache build failed: {_ae}")
            elapsed = time.perf_counter() - t0

            # Only advance the high-water mark when every changed ticker was
            # actually rebuilt. If some timed out, leaving the mark where it is
            # means the next tick re-derives the same delta and retries them —
            # advancing would skip past their new filings permanently.
            retry_pending = bool(stats.get("skipped"))
            db_manager.execute_update(
                f"""
                UPDATE {SEGMENT_REFRESH_STATE_TABLE}
                   SET building = 0,
                       last_built_max_id = :mx,
                       classifier_version = :cv,
                       last_built_at = UTC_TIMESTAMP()
                 WHERE id = 1
                """,
                {"mx": last_max if retry_pending else cur_max,
                 "cv": "" if retry_pending else classifier},
            )
            log_timing(
                "SEGMENT_CACHE_REFRESH", elapsed * 1000,
                f"tickers={stats.get('tickers')} rows={stats.get('rows')} max_id={cur_max}",
                level="WARNING",
            )
            out.update(action="built", max_id=cur_max, elapsed_s=round(elapsed, 1), **stats)
            return out
        finally:
            with _segment_cache_build_lock:
                _segment_cache_build_state["running"] = False
            # Release the claim if we bailed before the success UPDATE (build raised).
            try:
                db_manager.execute_update(
                    f"UPDATE {SEGMENT_REFRESH_STATE_TABLE} SET building = 0 "
                    f"WHERE id = 1 AND building = 1"
                )
            except Exception:
                pass
    except Exception as exc:
        out.update(action="error", error=str(exc)[:200])
        log_error(f"[SEG_REFRESH] refresh_segment_cache_if_stale failed: {exc}")
        return out


def _segment_statement_type(criterion: Dict) -> str:
    """Return 'business' or 'geographical' from criterion."""
    stype = criterion.get("segment_type")
    if stype in ("business", "geographical"):
        return stype
    stmt = criterion.get("statement", "")
    if stmt == "Geographical Segments":
        return "geographical"
    return "business"


def _segment_row_section(row: Dict) -> str:
    """Classify a dimensioned row as 'business' or 'geo' (Segment tab rules)."""
    fdl = row.get("full_dimension_label") or ""
    heading = SegmentDataRepository._get_heading(fdl)
    return SegmentDataRepository._classify_heading(heading)


def _segment_member_raw(row: Dict) -> Optional[str]:
    member_raw = (row.get("dimension_member_label") or "").strip()
    if not member_raw:
        return None
    from utils.constants import SEGMENT_SKIP_MEMBERS
    if member_raw.lower().strip() in SEGMENT_SKIP_MEMBERS:
        return None
    member = SegmentDataRepository._title_case_member(member_raw)
    return member or None


def _segment_row_matches_metric(row: Dict, metric_key: str) -> bool:
    from utils.constants import SEGMENT_METRIC_GROUPS
    cfg = SEGMENT_METRIC_GROUPS.get(metric_key)
    if not cfg:
        return False
    if not SegmentDataRepository._is_monetary_row(row):
        return False
    orig_label = row.get("original_label") or ""
    return SegmentDataRepository._matches_metric(orig_label, cfg, row.get("concept") or "")


def _segment_axes_clause(segment_type: str, table_alias: str = "f") -> Tuple[str, Dict]:
    from utils.constants import (
        SEGMENT_BUSINESS_AXES,
        SEGMENT_GEO_AXES,
        SEGMENT_PRODUCT_AXES,
    )
    if segment_type == "geographical":
        axes = SEGMENT_GEO_AXES
    else:
        axes = SEGMENT_BUSINESS_AXES + SEGMENT_PRODUCT_AXES
    clause, params = SegmentDataRepository._build_dim_clause(axes)
    if table_alias:
        clause = clause.replace("dimension ", f"{table_alias}.dimension ")
    return clause, params


def _segment_year_filter_sql(year_sel: str) -> Tuple[str, Dict]:
    """SQL fragment + params for explicit fiscal year (not Latest)."""
    if year_sel and year_sel != "Latest":
        try:
            yr = int(year_sel)
            return " AND f.report_fiscal_year = :seg_year ", {"seg_year": yr}
        except (TypeError, ValueError):
            pass
    return "", {}


def _metric_label_sql(metric_key: str) -> Tuple[str, Dict]:
    """Build SQL include/exclude clauses for original_label from SEGMENT_METRIC_GROUPS."""
    from utils.constants import SEGMENT_METRIC_GROUPS

    cfg = SEGMENT_METRIC_GROUPS.get(metric_key) or SEGMENT_METRIC_GROUPS.get("Revenues", {})
    params: Dict = {}
    include_parts = []
    for i, kw in enumerate(cfg.get("db_include", ["revenue"])[:8]):
        key = f"inc{i}"
        params[key] = f"%{kw.lower()}%"
        include_parts.append(f"LOWER(f.original_label) LIKE :{key}")
    exclude_parts = []
    for i, kw in enumerate(cfg.get("db_exclude", [])[:12]):
        key = f"exc{i}"
        params[key] = f"%{kw.lower()}%"
        exclude_parts.append(f"LOWER(f.original_label) NOT LIKE :{key}")
    include_clause = "(" + " OR ".join(include_parts) + ")" if include_parts else "1=1"
    exclude_clause = " AND ".join(exclude_parts) if exclude_parts else "1=1"
    return include_clause, exclude_clause, params


def _selected_segments_sql(selected_segments: List[str]) -> Tuple[str, Dict]:
    if not selected_segments:
        return "", {}
    keys = []
    params: Dict = {}
    for i, seg in enumerate(selected_segments):
        if not seg:
            continue
        key = f"segm{i}"
        params[key] = seg.lower().strip()
        keys.append(f":{key}")
    if not keys:
        return "", {}
    return f" AND LOWER(TRIM(f.dimension_member_label)) IN ({', '.join(keys)}) ", params


_SEGMENT_MEMBER_TABLE_READY = False


def ensure_segment_member_cache_table() -> bool:
    """Create cache table if missing (idempotent).

    Process-guarded: the screening page calls this on every rerun, and the table
    cannot vanish while the process lives, so the DDL round trip is paid once.
    """
    global _SEGMENT_MEMBER_TABLE_READY
    if _SEGMENT_MEMBER_TABLE_READY:
        return True
    ddl = f"""
        CREATE TABLE IF NOT EXISTS {SEGMENT_MEMBER_CACHE_TABLE} (
            segment_type VARCHAR(32) NOT NULL,
            member_label VARCHAR(512) NOT NULL,
            member_label_normalized VARCHAR(512) NOT NULL,
            company_count INT NOT NULL DEFAULT 0,
            latest_report_fiscal_year INT NULL,
            updated_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            PRIMARY KEY (segment_type, member_label_normalized)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    try:
        db_manager.execute_insert(ddl)
        globals()['_SEGMENT_MEMBER_TABLE_READY'] = True
        return True
    except Exception as exc:
        log_error(f"[SCREENING] ensure_segment_member_cache_table failed: {exc}")
        return False


@st.cache_data(ttl=300, show_spinner=False)
def read_segment_member_labels_raw(segment_type: str) -> List[Tuple[str, int]]:
    """One cached read of the raw (uncollapsed) member cache rows.

    The dropdown and the geo group expansion both need these labels, so the
    query is cached once and shared — selecting members costs no extra round
    trip on top of rendering the dropdown.
    """
    t0 = time.perf_counter()
    row_limit = (_SEGMENT_GEO_ROWS_LIMIT if segment_type == "geographical"
                 else _SEGMENT_BUSINESS_ROWS_LIMIT)
    sql = f"""
        SELECT member_label, company_count
        FROM {SEGMENT_MEMBER_CACHE_TABLE}
        WHERE segment_type = :segment_type
        ORDER BY company_count DESC, member_label ASC
        LIMIT {row_limit}
    """
    try:
        rows = db_manager.execute_query_readonly(sql, {"segment_type": segment_type}) or []
    except Exception:
        rows = []
    out = [(r["member_label"], int(r["company_count"] or 0)) for r in rows if r.get("member_label")]
    source = "member_cache"
    if not out:
        try:
            rows = db_manager.execute_query_readonly(
                f"""
                SELECT member_label, COUNT(DISTINCT ticker) AS company_count
                FROM {SEGMENT_VALUES_CACHE_TABLE}
                WHERE segment_type = :segment_type
                GROUP BY member_label
                ORDER BY company_count DESC, member_label ASC
                LIMIT {row_limit}
                """,
                {"segment_type": segment_type},
            ) or []
            out = [
                (r["member_label"], int(r["company_count"] or 0))
                for r in rows
                if r.get("member_label")
            ]
            source = "values_cache"
        except Exception as exc:
            log_error(f"[SCREENING] segment member values-cache fallback failed: {exc}")
    log_timing(
        "SCREENING_SEGMENT_OPTIONS_CACHE_HIT" if out else "SCREENING_SEGMENT_OPTIONS_CACHE_MISS",
        (time.perf_counter() - t0) * 1000,
        f"type={segment_type} raw_members={len(out)} source={source}",
    )
    return out


def read_segment_member_options_cache(segment_type: str) -> List[Tuple[str, int]]:
    """Segment member dropdown options — geo labels collapsed to one per place,
    business labels as the business workbook names them."""
    out = read_segment_member_labels_raw(segment_type)
    if segment_type == "geographical":
        out = _collapse_geo_canonical_options(out)
    else:
        out = _business_workbook_options(out)
    return out


@st.cache_data(ttl=300, show_spinner=False)
def read_business_member_options_for_year(year_sel: str) -> List[Tuple[str, int]]:
    """Business members that have revenue in `year_sel`, with company counts.

    "Latest" means each company's latest year — the same rule the screen applies
    — so a segment a company has since renamed (Central Garden's "Pet", now "Pet
    Products") is not offered under Latest only to come back empty. A past year
    offers exactly what was filed that year. Falls back to every member ever
    filed when the read fails.
    """
    if str(year_sel).isdigit():
        sql = f"""
            SELECT member_label, COUNT(DISTINCT ticker) AS company_count
            FROM {SEGMENT_VALUES_CACHE_TABLE}
            WHERE segment_type = 'business' AND metric_key = 'Revenues'
              AND report_fiscal_year = :year
            GROUP BY member_label
        """
        params = {"year": int(year_sel)}
    else:
        sql = f"""
            SELECT c.member_label, COUNT(DISTINCT c.ticker) AS company_count
            FROM {SEGMENT_VALUES_CACHE_TABLE} c
            INNER JOIN (
                SELECT ticker, MAX(report_fiscal_year) AS report_fiscal_year
                FROM {SEGMENT_VALUES_CACHE_TABLE}
                WHERE segment_type = 'business' AND metric_key = 'Revenues'
                GROUP BY ticker
            ) latest ON latest.ticker = c.ticker
                AND latest.report_fiscal_year = c.report_fiscal_year
            WHERE c.segment_type = 'business' AND c.metric_key = 'Revenues'
            GROUP BY c.member_label
        """
        params = {}
    try:
        rows = db_manager.execute_query_readonly(sql, params) or []
    except Exception as exc:
        log_error(f"[SCREENING] business members for {year_sel} failed: {exc}")
        rows = []
    if not rows:
        return read_segment_member_options_cache("business")
    return _business_workbook_options(
        [(r["member_label"], int(r["company_count"] or 0)) for r in rows if r.get("member_label")])


def _business_workbook_options(raw_opts: List[Tuple[str, int]]) -> List[Tuple[str, int]]:
    """Business options per the workbook: removed and moved labels gone, spellings
    merged into their member. A rebuilt cache already holds member names, so this
    only changes anything on a cache written before the workbook did."""
    from data.business_segment_map import business_verdict

    counts: Dict[str, int] = {}
    for label, cnt in raw_opts:
        action, member = business_verdict(label)
        if action == "keep":
            counts[member] = counts.get(member, 0) + cnt
    return sorted(counts.items(), key=lambda x: (-x[1], x[0].lower()))


def _collapse_geo_canonical_options(
    raw_opts: List[Tuple[str, int]],
) -> List[Tuple[str, int]]:
    """Collapse the geo dropdown to one option per real place.

    Every raw spelling of a place ("EMEA", "Europe, Middle East and Africa",
    'Europe/Middle East/Africa') becomes the single business-approved name from
    ``geo_label_map.json``; labels the business team ruled are not geographies
    (business segments, facility descriptions, tax and pension categories,
    scraper artifacts) drop out.  Pure dict work over at most a few thousand
    cached rows, so this costs microseconds on both cold and warm loads.

    Company counts are summed across the group.  That can over-count slightly
    when one filer drifts between two spellings across years, which is the same
    trade the per-alias counts already made and is not worth a second query.
    """
    from data.segment_aliases import build_geo_label_groups

    counts = {label: cnt for label, cnt in raw_opts if label}
    groups = build_geo_label_groups(counts)
    result = [
        (display, sum(counts.get(member, 0) for member in members))
        for display, members in groups.items()
    ]
    result.sort(key=lambda x: (-x[1], x[0].lower()))
    return result


def geo_label_groups() -> Dict[str, List[str]]:
    """``{display name: [raw member labels]}`` for the geo segment cache.

    Built from the cached member-cache read, so it costs no extra query. Used to
    expand a chosen display name back to every raw spelling SQL must match, and
    to label results with the name the dropdown showed.
    """
    from data.segment_aliases import build_geo_label_groups

    return build_geo_label_groups(
        label for label, _cnt in read_segment_member_labels_raw("geographical")
    )


_SEGMENT_VALUES_TABLE_READY = False


def ensure_segment_values_cache_table() -> bool:
    """Create screening-ready segment value cache (idempotent).

    Process-guarded for the same reason as the member cache table above.
    """
    global _SEGMENT_VALUES_TABLE_READY
    if _SEGMENT_VALUES_TABLE_READY:
        return True
    ddl = f"""
        CREATE TABLE IF NOT EXISTS {SEGMENT_VALUES_CACHE_TABLE} (
            ticker VARCHAR(32) NOT NULL,
            segment_type VARCHAR(32) NOT NULL,
            metric_key VARCHAR(128) NOT NULL,
            member_label VARCHAR(512) NOT NULL,
            report_fiscal_year INT NOT NULL,
            value_mm DECIMAL(24, 6) NOT NULL,
            updated_at TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP,
            PRIMARY KEY (ticker, segment_type, metric_key, member_label, report_fiscal_year),
            KEY idx_seg_metric_year_ticker (segment_type, metric_key, report_fiscal_year, ticker),
            KEY idx_seg_metric_year_member (segment_type, metric_key, report_fiscal_year, member_label),
            KEY idx_ticker_seg_metric_year (ticker, segment_type, metric_key, report_fiscal_year)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    try:
        db_manager.execute_insert(ddl)
        globals()['_SEGMENT_VALUES_TABLE_READY'] = True
        return True
    except Exception as exc:
        log_error(f"[SCREENING] ensure_segment_values_cache_table failed: {exc}")
        return False


@st.cache_data(ttl=60, show_spinner=False)
@persistent("segment_cache_status", store_if=lambda status: status.get("is_healthy"))
def get_segment_values_cache_status() -> dict:
    """Return health metadata for the screening segment values cache."""
    t0 = time.perf_counter()
    status = {
        "table_exists": False,
        "total_rows": 0,
        "business_rows_count": 0,
        "geographical_rows_count": 0,
        "distinct_tickers": 0,
        "distinct_metrics": 0,
        "min_report_fiscal_year": None,
        "max_report_fiscal_year": None,
        "last_updated_timestamp": None,
        "is_healthy": False,
    }
    try:
        exists_rows = db_manager.execute_query_readonly(
            """
            SELECT COUNT(*) AS table_count
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_name = :table_name
            """,
            {"table_name": SEGMENT_VALUES_CACHE_TABLE},
        ) or []
        status["table_exists"] = bool(exists_rows and int(exists_rows[0].get("table_count") or 0))
        if not status["table_exists"]:
            return status

        rows = db_manager.execute_query_readonly(
            f"""
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN segment_type = 'business' THEN 1 ELSE 0 END) AS business_rows_count,
                SUM(CASE WHEN segment_type = 'geographical' THEN 1 ELSE 0 END) AS geographical_rows_count,
                COUNT(DISTINCT ticker) AS distinct_tickers,
                COUNT(DISTINCT metric_key) AS distinct_metrics,
                MIN(report_fiscal_year) AS min_report_fiscal_year,
                MAX(report_fiscal_year) AS max_report_fiscal_year,
                MAX(updated_at) AS last_updated_timestamp
            FROM {SEGMENT_VALUES_CACHE_TABLE}
            """
        ) or []
        if rows:
            row = rows[0]
            for key in (
                "total_rows",
                "business_rows_count",
                "geographical_rows_count",
                "distinct_tickers",
                "distinct_metrics",
            ):
                status[key] = int(row.get(key) or 0)
            status["min_report_fiscal_year"] = row.get("min_report_fiscal_year")
            status["max_report_fiscal_year"] = row.get("max_report_fiscal_year")
            updated = row.get("last_updated_timestamp")
            status["last_updated_timestamp"] = str(updated) if updated is not None else None
            status["is_healthy"] = bool(status["total_rows"] > 0)
        return status
    except Exception as exc:
        log_error(f"[SCREENING] get_segment_values_cache_status failed: {exc}")
        return status
    finally:
        log_timing(
            "SCREENING_SEGMENT_VALUES_CACHE_STATUS",
            (time.perf_counter() - t0) * 1000,
            f"table_exists={status['table_exists']} rows={status['total_rows']}",
        )


@st.cache_data(ttl=120, show_spinner=False)
def _segment_values_cache_has_rows(segment_type: str, metric_key: str) -> bool:
    try:
        rows = db_manager.execute_query_readonly(
            f"""
            SELECT 1 AS ok FROM {SEGMENT_VALUES_CACHE_TABLE}
            WHERE segment_type = :st AND metric_key = :mk
            LIMIT 1
            """,
            {"st": segment_type, "mk": metric_key},
        ) or []
        return bool(rows)
    except Exception:
        return False


@st.cache_data(ttl=300, show_spinner=False)
def _segment_cache_tickers(segment_type: str, metric_key: str) -> frozenset:
    """Tickers the segment values cache actually holds, for this type+metric.

    The screening universe is ~4,500 tickers; this cache covers ~390 of them.
    Sending the other 4,100 as IN-list literals costs a full extra round trip
    per 500 and buys nothing, because a ticker with no row contributes no row.
    One small query up front turns ten chunked queries into one.
    """
    rows = db_manager.execute_query_readonly(
        f"""
        SELECT DISTINCT ticker
        FROM {SEGMENT_VALUES_CACHE_TABLE}
        WHERE segment_type = :st AND metric_key = :mk
        """,
        {"st": segment_type, "mk": metric_key},
    ) or []
    return frozenset(r["ticker"] for r in rows if r.get("ticker"))


def _tickers_in_segment_cache(
    tickers: List[str], segment_type: str, metric_key: str
) -> List[str]:
    """`tickers` narrowed to the ones the cache can answer, order preserved.

    Falls back to the caller's list if the lookup fails — a slow correct answer
    beats a fast empty one.
    """
    try:
        present = _segment_cache_tickers(segment_type, metric_key)
    except Exception as exc:
        log_error(f"[SCREENING] segment cache ticker probe failed: {exc}")
        return tickers
    if not present:
        return tickers
    return [t for t in tickers if t in present]


def _segment_values_cache_scope_status(
    tickers: List[str],
    segment_type: str,
    metric_key: str,
    year_sel: str,
) -> Dict:
    """Check whether the values cache can answer this segment criterion."""
    t0 = time.perf_counter()
    out = {
        "available": False,
        "rows": 0,
        "distinct_tickers": 0,
        "min_report_fiscal_year": None,
        "max_report_fiscal_year": None,
        "elapsed_ms": 0.0,
    }
    if not tickers:
        return out

    tickers = _tickers_in_segment_cache(tickers, segment_type, metric_key)
    if not tickers:
        return out

    year_clause = ""
    year_params: Dict = {}
    if year_sel and year_sel != "Latest":
        try:
            year_clause = " AND report_fiscal_year = :seg_year "
            year_params = {"seg_year": int(year_sel)}
        except (TypeError, ValueError):
            pass

    try:
        for i in range(0, len(tickers), _SEGMENT_VALUES_CACHE_CHUNK):
            chunk = tickers[i : i + _SEGMENT_VALUES_CACHE_CHUNK]
            ticker_sql = _build_ticker_in_list(chunk)
            rows = db_manager.execute_query_readonly(
                f"""
                SELECT
                    COUNT(*) AS row_count,
                    COUNT(DISTINCT ticker) AS ticker_count,
                    MIN(report_fiscal_year) AS min_report_fiscal_year,
                    MAX(report_fiscal_year) AS max_report_fiscal_year
                FROM {SEGMENT_VALUES_CACHE_TABLE}
                WHERE segment_type = :st
                  AND metric_key = :mk
                  AND ticker IN ({ticker_sql})
                  {year_clause}
                """,
                {"st": segment_type, "mk": metric_key, **year_params},
            ) or []
            if not rows:
                continue
            row = rows[0]
            row_count = int(row.get("row_count") or 0)
            if row_count <= 0:
                continue
            out["rows"] += row_count
            out["distinct_tickers"] += int(row.get("ticker_count") or 0)
            min_year = row.get("min_report_fiscal_year")
            max_year = row.get("max_report_fiscal_year")
            if min_year is not None:
                out["min_report_fiscal_year"] = (
                    min_year
                    if out["min_report_fiscal_year"] is None
                    else min(out["min_report_fiscal_year"], min_year)
                )
            if max_year is not None:
                out["max_report_fiscal_year"] = (
                    max_year
                    if out["max_report_fiscal_year"] is None
                    else max(out["max_report_fiscal_year"], max_year)
                )

        out["available"] = out["rows"] > 0
        return out
    except Exception as exc:
        log_error(f"[SCREENING] segment values cache scope check failed: {exc}")
        return out
    finally:
        out["elapsed_ms"] = (time.perf_counter() - t0) * 1000
        log_timing(
            "SCREENING_SEGMENT_VALUES_CACHE_HIT" if out["available"] else "SCREENING_SEGMENT_VALUES_CACHE_MISS",
            out["elapsed_ms"],
            f"type={segment_type} metric={metric_key} year={year_sel} "
            f"tickers={len(tickers)} matching_tickers={out['distinct_tickers']} "
            f"scope_rows={out['rows']}",
        )


def read_segment_values_cache(
    tickers: List[str],
    segment_type: str,
    metric_key: str,
    year_sel: str,
    selected_segments: Optional[List[str]] = None,
) -> List[Dict]:
    """Read precomputed latest segment values for screening (fast path)."""
    if not tickers:
        return []

    tickers = _tickers_in_segment_cache(tickers, segment_type, metric_key)
    if not tickers:
        return []

    t0 = time.perf_counter()
    all_rows: List[Dict] = []
    year_clause = ""
    year_params: Dict = {}
    if year_sel and year_sel != "Latest":
        try:
            year_clause = " AND report_fiscal_year = :seg_year "
            year_params = {"seg_year": int(year_sel)}
        except (TypeError, ValueError):
            pass

    member_clause = ""
    member_params: Dict = {}
    if selected_segments:
        # One IN list, not one OR per label: a single place now expands to every
        # raw spelling filers used for it (United States has 8, EMEA 12).
        keys = []
        for i, seg in enumerate(selected_segments):
            if not seg:
                continue
            key = f"cm{i}"
            member_params[key] = seg.lower().strip()
            keys.append(f":{key}")
        if keys:
            member_clause = f" AND LOWER(TRIM(member_label)) IN ({', '.join(keys)}) "

    for i in range(0, len(tickers), _SEGMENT_VALUES_CACHE_CHUNK):
        chunk = tickers[i : i + _SEGMENT_VALUES_CACHE_CHUNK]
        ticker_sql = _build_ticker_in_list(chunk)
        if year_clause:
            sql = f"""
                SELECT ticker, member_label, value_mm, report_fiscal_year
                FROM {SEGMENT_VALUES_CACHE_TABLE}
                WHERE segment_type = :st
                  AND metric_key = :mk
                  AND ticker IN ({ticker_sql})
                  {year_clause}
                  {member_clause}
            """
        elif segment_type == "business":
            # Latest is the company's latest year. A segment it stopped reporting
            # is not part of its latest picture: per-member latest listed
            # McDonald's "High-Growth Markets" (last filed FY2018) beside its
            # FY2025 segments — 577 such rows in the 17-Nov business review.
            sql = f"""
                SELECT c.ticker, c.member_label, c.value_mm, c.report_fiscal_year
                FROM {SEGMENT_VALUES_CACHE_TABLE} c
                INNER JOIN (
                    SELECT ticker, MAX(report_fiscal_year) AS report_fiscal_year
                    FROM {SEGMENT_VALUES_CACHE_TABLE}
                    WHERE segment_type = :st
                      AND metric_key = :mk
                      AND ticker IN ({ticker_sql})
                    GROUP BY ticker
                ) latest ON latest.ticker = c.ticker
                    AND latest.report_fiscal_year = c.report_fiscal_year
                WHERE c.segment_type = :st
                  AND c.metric_key = :mk
                  AND c.ticker IN ({ticker_sql})
                  {member_clause}
            """
        else:
            sql = f"""
                SELECT c.ticker, c.member_label, c.value_mm, c.report_fiscal_year
                FROM {SEGMENT_VALUES_CACHE_TABLE} c
                INNER JOIN (
                    SELECT ticker, member_label, MAX(report_fiscal_year) AS report_fiscal_year
                    FROM {SEGMENT_VALUES_CACHE_TABLE}
                    WHERE segment_type = :st
                      AND metric_key = :mk
                      AND ticker IN ({ticker_sql})
                      {member_clause}
                    GROUP BY ticker, member_label
                ) latest ON latest.ticker = c.ticker
                    AND latest.member_label = c.member_label
                    AND latest.report_fiscal_year = c.report_fiscal_year
                WHERE c.segment_type = :st
                  AND c.metric_key = :mk
                  AND c.ticker IN ({ticker_sql})
            """
        params = {"st": segment_type, "mk": metric_key, **year_params, **member_params}
        try:
            rows = db_manager.execute_query_readonly(sql, params) or []
            all_rows.extend(rows)
        except Exception as exc:
            log_error(f"[SCREENING] read_segment_values_cache chunk failed: {exc}")
            return []

    if segment_type != "geographical":
        # Same verdict as the dropdown. A rebuilt cache already holds member
        # names; rows written before a workbook change would otherwise reach the
        # results grid as "Corporate" or "United States" business segments.
        from data.business_segment_map import business_verdict
        kept = []
        for row in all_rows:
            action, member = business_verdict(row.get("member_label") or "")
            if action == "keep":
                kept.append({**row, "member_label": member})
        all_rows = kept

    ms = (time.perf_counter() - t0) * 1000
    log_timing(
        "SCREENING_SEGMENT_VALUES_CACHE_ROWS",
        ms,
        f"type={segment_type} metric={metric_key} year={year_sel} "
        f"tickers={len(tickers)} rows={len(all_rows)} "
        f"selected_members={len(selected_segments or [])}",
    )
    return all_rows


def _build_ticker_segment_values_from_cache(
    rows: List[Dict],
    resolve_display=None,
) -> Dict[str, Dict[str, float]]:
    """``{ticker: {display label: value}}`` from cached rows.

    When two raw spellings of one place collapse to the same display name, the
    newest fiscal year wins. Uber renamed "United States And Canada" to
    'United States and Canada ("US&CAN")', so each spelling has its own latest
    year (2023 and 2025) — picking the larger value instead of the newer year
    would have shown a two-year-old number for any segment that shrank.
    """
    out: Dict[str, Dict[str, float]] = {}
    chosen_year: Dict[Tuple[str, str], Optional[int]] = {}
    for row in rows:
        ticker = row.get("ticker")
        member = row.get("member_label")
        val = row.get("value_mm")
        if not ticker or not member or val is None:
            continue
        label = resolve_display(member) if resolve_display else member
        value = float(val)
        year = row.get("report_fiscal_year")
        key = (ticker, label)
        if key in chosen_year:
            prior = chosen_year[key]
            if year is None or (prior is not None and year < prior):
                continue
            if year == prior and value <= out[ticker][label]:
                continue
        chosen_year[key] = year
        out.setdefault(ticker, {})[label] = value
    return out


def _canonicalize_geo_ticker_values(
    ticker_values: Dict[str, Dict[str, float]],
    resolve_display=None,
) -> Dict[str, Dict[str, float]]:
    """Label fetched values with the name the dropdown showed, dropping non-places.

    Values already collapsed by ``_build_ticker_segment_values_from_cache`` pass
    through unchanged; this also covers the live-SQL path, where two spellings of
    one place resolve to the larger value because no year is available there.
    """
    from data.segment_aliases import is_geo_excluded_label

    resolve = resolve_display or _geo_display_resolver()
    result: Dict[str, Dict[str, float]] = {}
    for ticker, member_values in ticker_values.items():
        canonical_mv: Dict[str, float] = {}
        for label, val in member_values.items():
            if is_geo_excluded_label(label):
                continue
            canon = resolve(label)
            if canon in canonical_mv:
                canonical_mv[canon] = max(canonical_mv[canon], val)
            else:
                canonical_mv[canon] = val
        if canonical_mv:
            result[ticker] = canonical_mv
    return result


def _geo_display_resolver(extra_labels: Iterable[str] = ()):
    """Raw geo label → the display name the dropdown shows.

    The member cache alone is not the full label universe: the case-insensitive
    ``GROUP BY`` that builds it keeps one arbitrary spelling per place, so Uber's
    "United States And Canada" is missing while "United States and Canada" is
    present.  Grouping the labels just fetched alongside the cache closes that
    hole, so a value can never be labelled with a raw spelling the dropdown
    does not offer.
    """
    from data.segment_aliases import build_geo_label_groups, canonicalize_geo_label

    # De-duplicate first: an unfiltered fetch hands over ~19K rows carrying only
    # ~300 distinct labels, and grouping normalises text per label — building
    # from the rows verbatim cost 700ms, from the distinct set it costs ~12ms.
    labels = {label for label, _cnt in read_segment_member_labels_raw("geographical")}
    labels.update(extra_labels)
    display_of = {
        raw: display
        for display, members in build_geo_label_groups(labels).items()
        for raw in members
    }
    return lambda label: display_of.get(label) or canonicalize_geo_label(label)


def _normalize_segment_options_rows(
    rows: List[Dict],
    segment_type: str,
) -> List[Tuple[str, int]]:
    """Normalize aggregated SQL rows to (label, company_count), applying skip rules."""
    want_geo = segment_type == "geographical"
    counts: Dict[str, int] = {}
    for row in rows:
        raw = (row.get("dimension_member_label") or "").strip()
        if not raw:
            continue
        member = _segment_member_raw({"dimension_member_label": raw})
        if not member:
            continue
        fdl = row.get("full_dimension_label") or ""
        if fdl:
            section = _segment_row_section({"full_dimension_label": fdl})
            if want_geo and section != "geo":
                continue
            if not want_geo and section != "business":
                continue
        cnt = int(row.get("company_count") or row.get("cnt") or 0)
        counts[member] = counts.get(member, 0) + cnt
    out = sorted(counts.items(), key=lambda x: (-x[1], x[0].lower()))
    if want_geo:
        out = _collapse_geo_canonical_options(out)
    return out[:_SEGMENT_OPTIONS_LIMIT]


def _fetch_segment_options_aggregated_sql(
    tickers: List[str],
    segment_type: str,
    year_sel: str,
    timeout_ms: int = 3000,
) -> List[Dict]:
    """DB-side aggregation for member dropdown (no row-level metric values)."""
    if not tickers:
        return []
    dim_clause, dim_params = _segment_axes_clause(segment_type)
    year_clause, year_params = _segment_year_filter_sql(year_sel)
    include_clause, exclude_clause, metric_params = _metric_label_sql("Revenues")

    all_rows: List[Dict] = []
    hint = f"/*+ MAX_EXECUTION_TIME({timeout_ms}) */"
    for i in range(0, len(tickers), _SEGMENT_BULK_CHUNK):
        chunk = tickers[i : i + _SEGMENT_BULK_CHUNK]
        ticker_sql = _build_ticker_in_list(chunk)
        sql = f"""
            SELECT {hint}
                f.dimension_member_label,
                MAX(f.full_dimension_label) AS full_dimension_label,
                COUNT(DISTINCT f.ticker) AS company_count
            FROM coreiq_filing_metrics_v5 f
            WHERE f.ticker IN ({ticker_sql})
              AND f.is_dimensioned = 1
              AND f.numeric_value IS NOT NULL
              AND f.doc_type = '10-K'
              AND f.dimension_member_label IS NOT NULL
              AND TRIM(f.dimension_member_label) != ''
              AND ({dim_clause})
              AND ({include_clause})
              AND ({exclude_clause})
              {year_clause}
            GROUP BY f.dimension_member_label
            ORDER BY company_count DESC, f.dimension_member_label ASC
            LIMIT {_SEGMENT_OPTIONS_LIMIT}
        """
        try:
            rows = db_manager.execute_query_readonly(
                sql, {**dim_params, **year_params, **metric_params},
            ) or []
            all_rows.extend(rows)
        except Exception as exc:
            log_error(f"[SCREENING] segment options aggregated SQL failed: {exc}")
    return all_rows


def _bulk_fetch_segment_v4_rows(
    tickers: List[str],
    segment_type: str,
    year_sel: str,
    metric_key: str,
    selected_segments: Optional[List[str]] = None,
) -> List[Dict]:
    """Bulk-fetch segment rows with metric/year/member filters pushed into SQL."""
    if not tickers:
        return []
    dim_clause, dim_params = _segment_axes_clause(segment_type)
    year_clause, year_params = _segment_year_filter_sql(year_sel)
    include_clause, exclude_clause, metric_params = _metric_label_sql(metric_key)
    member_clause, member_params = _selected_segments_sql(selected_segments or [])
    use_latest = not year_clause
    hint = f"/*+ MAX_EXECUTION_TIME({_SEGMENT_STATEMENT_DB_TIMEOUT_MS}) */"

    def _fetch_chunk(chunk: List[str]) -> List[Dict]:
        ticker_sql = _build_ticker_in_list(chunk)
        latest_join = ""
        if use_latest:
            latest_join = f"""
            INNER JOIN (
                SELECT ticker, MAX(report_fiscal_year) AS latest_year
                FROM coreiq_filing_metrics_v5
                WHERE ticker IN ({ticker_sql})
                  AND is_dimensioned = 1
                  AND numeric_value IS NOT NULL
                  AND doc_type = '10-K'
                GROUP BY ticker
            ) latest ON latest.ticker = f.ticker
                AND latest.latest_year = f.report_fiscal_year
            """
        sql = f"""
            SELECT {hint}
                f.ticker, f.original_label, f.numeric_value, f.unit_ref,
                f.report_fiscal_year, f.dimension_member_label, f.full_dimension_label,
                f.dimension, f.period_type, f.period_start, f.period_end,
                f.period_instant, f.filing_date
            FROM coreiq_filing_metrics_v5 f
            {latest_join}
            WHERE f.ticker IN ({ticker_sql})
              AND f.is_dimensioned = 1
              AND f.numeric_value IS NOT NULL
              AND f.doc_type = '10-K'
              AND ({dim_clause})
              AND ({include_clause})
              AND ({exclude_clause})
              {year_clause}
              {member_clause}
            ORDER BY f.ticker ASC, f.report_fiscal_year DESC,
                     f.full_dimension_label ASC, f.original_label ASC, f.filing_date DESC
        """
        params = {**dim_params, **year_params, **metric_params, **member_params}
        try:
            return db_manager.execute_query_readonly(sql, params) or []
        except Exception as exc:
            log_error(
                f"[SCREENING] _bulk_fetch_segment_v4_rows failed chunk_size={len(chunk)}: {exc}"
            )
            raise RuntimeError(
                f"Segment data query failed for {len(chunk)} tickers: {exc}"
            ) from exc

    chunks = [tickers[i : i + _SEGMENT_BULK_CHUNK] for i in range(0, len(tickers), _SEGMENT_BULK_CHUNK)]
    all_rows: List[Dict] = []
    if len(chunks) == 1:
        all_rows.extend(_fetch_chunk(chunks[0]))
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
            for fut in as_completed({pool.submit(_fetch_chunk, c): c for c in chunks}):
                all_rows.extend(fut.result())
    return all_rows


def _resolve_segment_target_year(rows: List[Dict], year_sel: str) -> Optional[int]:
    if year_sel and year_sel != "Latest":
        try:
            return int(year_sel)
        except (TypeError, ValueError):
            return None
    years = []
    for r in rows:
        y = SegmentDataRepository._get_row_year(r)
        if y is not None:
            years.append(int(y))
    return max(years) if years else None


def _build_ticker_segment_values(
    rows: List[Dict],
    segment_type: str,
    metric_key: str,
    year_sel: str,
) -> Dict[str, Dict[str, float]]:
    """Return {ticker: {member_label: value_mm}} — SQL pre-filters metric/year."""
    want_geo = segment_type == "geographical"
    out: Dict[str, Dict[str, float]] = {}
    for row in rows:
        ticker = row.get("ticker")
        if not ticker:
            continue
        if _segment_row_section(row) != ("geo" if want_geo else "business"):
            continue
        if not SegmentDataRepository._is_monetary_row(row):
            continue
        member = _segment_member_raw(row)
        if not member:
            continue
        members = out.setdefault(ticker, {})
        if member in members:
            continue
        raw_val = row.get("numeric_value")
        if raw_val is None:
            continue
        members[member] = float(raw_val) / 1_000_000
    return {t: m for t, m in out.items() if m}


def _format_segment_value_mm(val: float) -> str:
    return f"{val:,.2f}"


def _format_segment_cell(
    member_values: Dict[str, float],
    selected_segments: List[str],
    all_segments_mode: bool,
) -> str:
    if not member_values:
        return "-"
    selected = [s for s in selected_segments if s in member_values]
    if selected:
        ordered = list(selected)
        remaining = sorted(
            [m for m in member_values if m not in set(ordered)],
            key=lambda m: (-member_values[m], m.lower()),
        )
        ordered.extend(remaining)
    elif all_segments_mode:
        ordered = sorted(member_values.keys(), key=lambda m: (-member_values[m], m.lower()))
    else:
        ordered = sorted(member_values.keys(), key=lambda m: m.lower())
    parts = [f"{m}: {_format_segment_value_mm(member_values[m])}" for m in ordered]
    return "; ".join(parts) if parts else "-"


def _ticker_passes_segment_filter(
    member_values: Dict[str, float],
    selected_segments: List[str],
    operator: str,
    threshold1: float,
    threshold2: float,
) -> bool:
    if not member_values:
        return False
    if selected_segments:
        candidates = [member_values[m] for m in selected_segments if m in member_values]
    else:
        candidates = list(member_values.values())
    if not candidates:
        return False
    return any(_apply_operator(v, operator, threshold1, threshold2) for v in candidates)


def get_segment_member_options(
    segment_type: str,
    ticker_tuple: tuple,
    period_type: str = "FY",
    year: str = "Latest",
    *,
    use_watchlist_exact: bool = True,
) -> List[Tuple[str, int]]:
    """Load segment member options (explicit UI action only — not for render path)."""
    t0 = time.perf_counter()
    tickers = list(ticker_tuple) if use_watchlist_exact else []
    cached = read_segment_member_options_cache(segment_type)
    if cached and not use_watchlist_exact:
        log_timing(
            "SCREENING_SEGMENT_OPTIONS_TOTAL",
            (time.perf_counter() - t0) * 1000,
            f"type={segment_type} source=global_cache members={len(cached)}",
        )
        return cached

    if not tickers:
        tickers = list(ticker_tuple)
    if not tickers:
        return cached or []

    result_holder: List[List[Tuple[str, int]]] = []
    err_holder: List[str] = []

    def _run():
        try:
            rows = _fetch_segment_options_aggregated_sql(
                tickers, segment_type, year, timeout_ms=3000,
            )
            result_holder.append(_normalize_segment_options_rows(rows, segment_type))
        except Exception as exc:
            err_holder.append(str(exc))

    from concurrent.futures import ThreadPoolExecutor as _TPE
    with _TPE(max_workers=1) as ex:
        fut = ex.submit(_run)
        try:
            fut.result(timeout=_SEGMENT_OPTIONS_UI_TIMEOUT_S)
        except Exception:
            log_timing(
                "SCREENING_SEGMENT_OPTIONS_TIMEOUT",
                (time.perf_counter() - t0) * 1000,
                f"type={segment_type} tickers={len(tickers)} year={year}",
            )
            return cached or []

    options = result_holder[0] if result_holder else (cached or [])
    ms = (time.perf_counter() - t0) * 1000
    log_timing(
        "SCREENING_SEGMENT_OPTIONS_DB_FETCH",
        ms,
        f"type={segment_type} tickers={len(tickers)} members={len(options)} "
        f"year={year} period={period_type} err={err_holder[0] if err_holder else ''}",
    )
    log_timing(
        "SCREENING_SEGMENT_OPTIONS_TOTAL",
        ms,
        f"type={segment_type} members={len(options)}",
    )
    return options


def apply_segment_statement_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Filter working set using Business/Geographical Segments statement criteria."""
    t_total = time.perf_counter()
    rows_in = len(working_df)

    stmt = criterion.get("statement", "")
    segment_type = _segment_statement_type(criterion)
    # A range is one ordinary fetch per year, so the two modes cannot disagree.
    if criterion.get("year_range"):
        return _apply_segment_year_range_criterion(criterion, working_df)
    metric_info = criterion.get("metric_info") or {}
    metric_key = metric_info.get("metric_key") or criterion.get("metric_label", "Revenues")
    metric_label = metric_info.get("label", metric_key)
    operator = criterion.get("operator", "Greater Than")
    value1 = float(criterion.get("value1") or 0)
    value2 = float(criterion.get("value2") or 0)
    display_col = criterion.get("display_col", metric_label)
    year_sel = criterion.get("year", "Latest")
    selected_segments = list(criterion.get("selected_segments") or [])
    unit = metric_info.get("unit", "$mm")
    threshold1, threshold2 = value1, value2
    if unit == "$mm":
        pass  # user enters $mm; values stored in $mm
    elif unit == "%":
        threshold1, threshold2 = value1 / 100.0, value2 / 100.0

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return working_df.copy(), {
            "type": "financial", "statement": stmt, "rows_in": rows_in,
            "rows_out": 0, "elapsed_ms": 0,
        }

    # For geographical segments: normalize any saved raw alias → canonical label
    # (backward-compat for criteria saved before canonicalization), then expand
    # canonicals to all raw aliases for DB matching.
    query_segments = selected_segments
    if segment_type == "geographical" and selected_segments:
        from data.segment_aliases import canonicalize_geo_label
        groups = geo_label_groups()
        selected_segments = list(dict.fromkeys(
            canonicalize_geo_label(s) for s in selected_segments
        ))
        query_segments = list(dict.fromkeys(
            raw
            for display in selected_segments
            for raw in (groups.get(display) or [display])
        ))
    elif selected_segments:
        # A criterion saved before the business workbook names its member the
        # way the filer spelled it ("Gourmet Food and Gift Baskets"). A pick the
        # workbook removed stays as picked and finds nothing, rather than
        # silently widening to every segment.
        from data.business_segment_map import business_verdict, member_spellings
        selected_segments = list(dict.fromkeys(
            member for action, member in map(business_verdict, selected_segments)
            if action == "keep")) or selected_segments
        # Every spelling of each member, so a cache not yet rebuilt under the
        # workbook still finds it (rows are renamed to the member on read).
        query_segments = list(dict.fromkeys(
            spelling for member in selected_segments for spelling in member_spellings(member)))

    log_info(
        f"[TIMING] SCREENING_SEGMENT_STATEMENT_START | stmt={stmt} "
        f"metric={metric_label} type={segment_type} year={year_sel} "
        f"tickers={len(tickers)} selected_members={len(selected_segments)}"
    )

    t_db = time.perf_counter()
    rows: List[Dict] = []
    data_source = "values_cache"
    cache_scope = _segment_values_cache_scope_status(
        tickers, segment_type, metric_key, year_sel,
    )
    if cache_scope.get("available"):
        rows = read_segment_values_cache(
            tickers, segment_type, metric_key, year_sel, query_segments,
        )
    elif ENABLE_SEGMENT_LIVE_SQL_FALLBACK:
        data_source = "v4_live_sql_fallback"
        log_timing(
            "SCREENING_SEGMENT_LIVE_SQL_FALLBACK_ENABLED",
            (time.perf_counter() - t_db) * 1000,
            f"stmt={stmt} metric={metric_key} type={segment_type} tickers={len(tickers)}",
        )
        rows = _bulk_fetch_segment_v4_rows(
            tickers,
            segment_type,
            year_sel,
            metric_key,
            selected_segments=query_segments,
        )
    else:
        # Cache empty → degrade to "unavailable" (caller shows N/A). Kick off a
        # background rebuild at most once per cooldown from the user path — the
        # scheduler owns the real refresh; a user click must never repeatedly start
        # the multi-minute v5 rebuild (that was the crash-loop amplifier, 19-Jul).
        try:
            overall = get_segment_values_cache_status()
            if int(overall.get("total_rows", 0) or 0) == 0:
                global _last_lazy_rebuild_ts
                if time.time() - _last_lazy_rebuild_ts > _LAZY_REBUILD_COOLDOWN_SEC:
                    _last_lazy_rebuild_ts = time.time()
                    rebuild_segment_values_cache_async()  # no-op if already running
        except Exception as _bx:
            log_error(f"[SCREENING] auto segment cache rebuild check failed: {_bx}")
        log_timing(
            "SCREENING_SEGMENT_CACHE_UNAVAILABLE",
            (time.perf_counter() - t_db) * 1000,
            f"stmt={stmt} metric={metric_key} type={segment_type} tickers={len(tickers)}",
        )
        raise RuntimeError(SEGMENT_CACHE_UNAVAILABLE_MESSAGE)
    ms_db = (time.perf_counter() - t_db) * 1000
    log_timing(
        "SEGMENT_SQL_TOTAL",
        ms_db,
        f"source={data_source} stmt={stmt} tickers={len(tickers)} rows={len(rows)} "
        f"metric={metric_key} selected_members={len(selected_segments)} year={year_sel}",
    )
    log_timing(
        "SEGMENT_ROWS_FETCHED",
        ms_db,
        f"rows={len(rows)} source={data_source}",
    )

    t_build = time.perf_counter()
    geo_display = None
    if segment_type == "geographical":
        # Built from the labels actually fetched, so a spelling the member cache
        # dropped still gets the dropdown's name.
        geo_display = _geo_display_resolver(
            row.get("member_label") or row.get("dimension_member_label") or ""
            for row in rows
        )
    if data_source == "values_cache":
        ticker_values = _build_ticker_segment_values_from_cache(rows, geo_display)
    else:
        ticker_values = _build_ticker_segment_values(rows, segment_type, metric_key, year_sel)
    if segment_type == "geographical":
        ticker_values = _canonicalize_geo_ticker_values(ticker_values, geo_display)
    ms_build = (time.perf_counter() - t_build) * 1000
    log_timing(
        "SEGMENT_BUILD_VALUES",
        ms_build,
        f"tickers_with_data={len(ticker_values)} source={data_source}",
    )

    fallback_count = 0
    missing_tickers = [t for t in tickers if t not in ticker_values]
    if ENABLE_SEGMENT_REPOSITORY_FALLBACK and missing_tickers and len(missing_tickers) <= 25:
        from datetime import date as _date
        end = _date.today()
        start = _date(end.year - 8, 1, 1)
        for t in missing_tickers:
            try:
                data = SegmentDataRepository.get_segment_data(
                    t, start, end, period_type="annual",
                )
                seg_key = "geo_segments" if segment_type == "geographical" else "business_segments"
                seg_tables = data.get(seg_key) or {}
                metric_map = seg_tables.get(metric_key) or {}
                if not metric_map:
                    continue
                target_year = None
                if year_sel and year_sel != "Latest":
                    target_year = int(year_sel)
                else:
                    years = data.get("years") or []
                    target_year = max(years) if years else None
                if target_year is None:
                    continue
                members: Dict[str, float] = {}
                for member, year_vals in metric_map.items():
                    v = year_vals.get(target_year)
                    if v is not None:
                        members[member] = float(v)
                if members:
                    ticker_values[t] = members
                    fallback_count += 1
            except Exception as exc:
                log_error(f"[SCREENING] segment fallback failed ticker={t}: {exc}")

    # The filters above the member list (Region … City, or Sales Channel …
    # Product) are kept on the criterion and applied here, to whatever the data
    # holds today: a segment filed tomorrow is screened without anyone re-saving
    # the criterion. They used to only narrow the picker, so a Country pick with
    # no member picked screened every segment.
    segment_filters = criterion.get("segment_filters") or {}
    if segment_filters:
        allowed = set(segment_filter_members(
            sorted({m for mv in ticker_values.values() for m in mv}), segment_filters, segment_type))
        ticker_values = {t: kept for t, mv in ticker_values.items()
                         if (kept := {m: v for m, v in mv.items() if m in allowed})}

    t_filter = time.perf_counter()
    passing_display: Dict[str, str] = {}
    companies_with_data = 0
    for ticker in tickers:
        mv = ticker_values.get(ticker)
        if not mv:
            continue
        companies_with_data += 1
        if _ticker_passes_segment_filter(mv, selected_segments, operator, threshold1, threshold2):
            passing_display[ticker] = _format_segment_cell(
                mv, selected_segments, all_segments_mode=not selected_segments,
            )

    filtered = working_df[working_df["ticker"].isin(passing_display.keys())].copy()
    filtered[display_col] = filtered["ticker"].map(passing_display)
    # Store raw {segment: value_mm} dict for expanded table rendering in UI
    filtered[f"{display_col}__raw"] = filtered["ticker"].map(
        lambda tk: {k: round(v, 2) for k, v in (ticker_values.get(tk) or {}).items()}
    )
    # Store the actual fiscal year used
    filtered[f"{display_col}__year"] = str(year_sel)
    rows_out = len(filtered)
    ms_filter = (time.perf_counter() - t_filter) * 1000
    ms_total = (time.perf_counter() - t_total) * 1000

    log_timing(
        "SEGMENT_FILTER_TOTAL",
        ms_filter,
        f"passing={len(passing_display)} with_data={companies_with_data} rows_out={rows_out}",
    )
    log_timing(
        "SCREENING_SEGMENT_STATEMENT_TOTAL",
        ms_total,
        f"stmt={stmt} metric={metric_label} tickers={len(tickers)} "
        f"passing={len(passing_display)} fallback={fallback_count} rows_in={rows_in} rows_out={rows_out} "
        f"source={data_source} cache_scope_rows={cache_scope.get('rows', 0)}",
    )

    return filtered, {
        "type":              "financial",
        "statement":         stmt,
        "segment_type":      segment_type,
        "metric":            metric_label,
        "rows_in":           rows_in,
        "rows_out":          rows_out,
        "passing":           len(passing_display),
        "with_segment_data": companies_with_data,
        "fallback_count":    fallback_count,
        "elapsed_ms":        ms_total,
        "db_ms":             ms_db,
        "data_source":       data_source,
        "cache_status":      (
            "HIT" if cache_scope.get("available")
            else ("UNAVAILABLE_DEGRADED" if data_source == "cache_unavailable" else "MISS")
        ),
        "cache_rows":        len(rows) if data_source == "values_cache" else 0,
        "cache_scope_rows":  cache_scope.get("rows", 0),
    }


def _apply_segment_year_range_criterion(
    criterion: Dict, working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """One segment column per fiscal year, side by side.

    Display-only, like the financial year range it mirrors: nobody is dropped for
    missing a year, they just read N/A there. Each year is the ordinary
    single-year path, so a range can never disagree with what the same criterion
    shows on its own.
    """
    t_total = time.perf_counter()
    years = sorted({int(y) for y in (criterion.get("year_range") or [])})
    base_col = criterion.get("display_col") or criterion.get("metric_label", "Segments")
    out = working_df.copy()
    year_cols: List[str] = []
    with_data = 0

    for year in years:
        col = f"{base_col} [FY {year}]"
        one = {k: v for k, v in criterion.items() if k != "year_range"}
        one.update(year=year, display_col=col, filter_enabled=False,
                   operator="Greater Than", value1=0.0, value2=0.0)
        try:
            frame, _stats = apply_segment_statement_criterion(one, working_df)
        except Exception as exc:
            log_error(f"[SCREENING] segment year-range FY {year} failed: {exc}")
            continue
        year_cols.append(col)
        # Shared-ticker siblings (TSCO = Tractor Supply + Tesco) repeat a ticker;
        # Series.map needs a unique index, and segment values are per ticker anyway.
        by_ticker = frame.drop_duplicates(subset=["ticker"]).set_index("ticker")
        if col in frame.columns:
            out[col] = out["ticker"].map(by_ticker[col])
            with_data = max(with_data, int(out[col].notna().sum()))
        raw = f"{col}__raw"
        if raw in frame.columns:
            out[raw] = out["ticker"].map(by_ticker[raw])

    criterion["year_cols"] = year_cols
    ms_total = (time.perf_counter() - t_total) * 1000
    log_timing(
        "SCREENING_SEGMENT_YEAR_RANGE_TOTAL", ms_total,
        f"type={_segment_statement_type(criterion)} years={years} "
        f"cols={len(year_cols)} tickers={len(out)} with_data={with_data}",
    )
    return out, {
        "type":         "financial",
        "statement":    criterion.get("statement", ""),
        "segment_type": _segment_statement_type(criterion),
        "metric":       criterion.get("metric_label", base_col),
        "year_range":   years,
        "year_cols":    year_cols,
        "rows_in":      len(working_df),
        "rows_out":     len(out),
        "with_data":    with_data,
        "elapsed_ms":   ms_total,
    }


def segment_filter_members(members: List[str], filters: Dict, segment_type: str) -> List[str]:
    """The members a criterion's filters keep — the same rule the picker uses:
    geography downward (the picked place and everything below it, nothing above),
    business by the workbook's tags."""
    if segment_type == "geographical":
        from data.geo_hierarchy import filter_members as geo_filter_members
        return geo_filter_members(members, filters, include_broader=False)
    from data.business_segment_map import filter_members as business_filter_members
    return business_filter_members(members, filters)


def apply_business_segments_statement_criterion(
    criterion: Dict, working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    criterion = {**criterion, "statement": "Business Segments", "segment_type": "business"}
    return apply_segment_statement_criterion(criterion, working_df)


def apply_geographical_segments_statement_criterion(
    criterion: Dict, working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    criterion = {**criterion, "statement": "Geographical Segments", "segment_type": "geographical"}
    return apply_segment_statement_criterion(criterion, working_df)


# =============================================================================
# LEGACY OVERVIEW SNAPSHOT CRITERION (retained for reference; not used for Key Stats/Ratios)
# =============================================================================

@st.cache_data(ttl=3600, show_spinner=False)
def _fetch_overview_values(ticker_tuple: tuple, metric_info: dict) -> Dict[str, Optional[float]]:
    """Fetch Key Stats / Ratio metric values from company overview tables.

    Uses coreiq_av_company_overview for SEC companies and
    coreiq_yf_company_overview (payload_json) for YF companies.
    Returns {ticker: float_value}.
    """
    tickers = list(ticker_tuple)
    if not tickers:
        return {}

    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]

    results: Dict[str, Optional[float]] = {}

    # ── SEC: direct columns or raw_json JSON extract ──
    if sec_tickers:
        sec_sql = _build_ticker_in_list(sec_tickers)
        sec_col  = metric_info.get("sec_col")
        json_key = metric_info.get("sec_json_key")

        if sec_col:
            try:
                rows = db_manager.execute_query_readonly(f"""
                    SELECT ticker, {sec_col} AS val
                    FROM coreiq_av_company_overview
                    WHERE ticker IN ({sec_sql})
                      AND {sec_col} IS NOT NULL
                """)
                for r in (rows or []):
                    try:
                        results[r["ticker"]] = float(r["val"])
                    except (TypeError, ValueError):
                        pass
            except Exception as exc:
                log_error(f"[SCREENING] overview SEC col failed: {exc}")
        elif json_key:
            try:
                rows = db_manager.execute_query_readonly(f"""
                    SELECT ticker, JSON_UNQUOTE(JSON_EXTRACT(raw_json, '$.{json_key}')) AS val
                    FROM coreiq_av_company_overview
                    WHERE ticker IN ({sec_sql})
                """)
                for r in (rows or []):
                    try:
                        v = r.get("val")
                        if v and v not in ("None", "null", "NULL", ""):
                            results[r["ticker"]] = float(v)
                    except (TypeError, ValueError):
                        pass
            except Exception as exc:
                log_error(f"[SCREENING] overview SEC json failed: {exc}")

    # ── YF: payload_json field ──
    if yf_tickers:
        yf_sql   = _build_ticker_in_list(yf_tickers)
        yf_item  = metric_info.get("yf_item")
        if yf_item:
            try:
                rows = db_manager.execute_query_readonly(f"""
                    SELECT ticker,
                           JSON_UNQUOTE(JSON_EXTRACT(payload_json, '$.info.{yf_item}')) AS val
                    FROM coreiq_yf_company_overview
                    WHERE ticker IN ({yf_sql})
                """)
                for r in (rows or []):
                    try:
                        v = r.get("val")
                        if v and v not in ("None", "null", "NULL", ""):
                            results[r["ticker"]] = float(v)
                    except (TypeError, ValueError):
                        pass
            except Exception as exc:
                log_error(f"[SCREENING] overview YF json failed: {exc}")

    return results


def apply_overview_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Apply a Key Stats / Ratios criterion to working_df.

    Fetches values from company overview tables (point-in-time snapshots).
    Companies without data for the metric are excluded (hard filter).
    """
    t_total = time.perf_counter()
    rows_in = len(working_df)

    metric_info  = criterion["metric_info"]
    operator     = criterion["operator"]
    value1       = float(criterion["value1"])
    value2       = float(criterion.get("value2") or 0.0)
    display_col  = criterion.get("display_col", metric_info["label"])
    unit         = metric_info.get("unit", "x")

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return pd.DataFrame(columns=list(working_df.columns) + [display_col]), {
            "type": "financial", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0,
        }

    ticker_tuple = tuple(sorted(tickers))
    raw_values   = _fetch_overview_values(ticker_tuple, metric_info)

    # Scale: market cap stored as raw dollars → convert to $mm
    if metric_info.get("label") == "Market Cap":
        raw_values = {t: v / DB_SCALE for t, v in raw_values.items() if v is not None}
    # Percentages: some fields store as fraction (0.05 = 5%) → multiply by 100
    if unit == "%":
        raw_values = {t: v * 100 if abs(v) < 50 else v
                      for t, v in raw_values.items() if v is not None}

    # Operator filter
    passing: Dict[str, float] = {}
    for ticker, val in raw_values.items():
        if val is None:
            continue
        try:
            fv = float(val)
        except (TypeError, ValueError):
            continue
        if _apply_operator(fv, operator, value1, value2):
            passing[ticker] = round(fv, 4)

    filtered = working_df[working_df["ticker"].isin(passing.keys())].copy()
    filtered[display_col] = filtered["ticker"].map(passing)
    rows_out = len(filtered)
    ms_total = (time.perf_counter() - t_total) * 1000

    return filtered, {
        "type":       "financial",
        "statement":  criterion.get("statement"),
        "metric":     metric_info["label"],
        "rows_in":    rows_in,
        "rows_out":   rows_out,
        "elapsed_ms": ms_total,
    }


# =============================================================================
# ESTIMATES CRITERION  (analyst consensus — coreiq_*_earnings_estimates)
# =============================================================================

@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_estimates_for_year(
    ticker_tuple: tuple,
    av_col: str,
    yf_type: str,
    yf_metric: str,
    year: Optional[int],
) -> Dict[str, float]:
    """One estimate metric for one fiscal year, {ticker: raw value}.

    year=None is "Latest": each company's next fiscal year, the year after the one
    in progress (last reported annual year + 2), as YF labels '+1y'.

    AV rows carry the fiscal-period end (estimate_date) under three horizon labels
    ('fiscal year' is the current feed; 'historical fiscal year' and 'next fiscal
    year' are older loads): the fiscal year is YEAR(estimate_date) and the newest
    fetch wins. YF only labels its years relative to today ('0y' = current, '+1y' =
    next), so they are anchored on each company's last reported annual period:
    0y = that year + 1. Fiscal year = calendar year of the period end, like the
    annual statement screens.
    """
    tickers = list(ticker_tuple)
    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]
    out: Dict[str, float] = {}

    if sec_tickers and av_col:
        try:
            sec_sql = _build_ticker_in_list(sec_tickers)
            if year is None:
                anchor = f"""INNER JOIN (
                        SELECT ticker, YEAR(MAX(fiscal_date_ending)) AS last_fy
                        FROM coreiq_av_financials_income_statement
                        WHERE ticker IN ({sec_sql}) AND report_type = 'annual'
                        GROUP BY ticker
                    ) a ON a.ticker = e.ticker"""
                year_sql = "YEAR(e.estimate_date) = a.last_fy + 2"
            else:
                anchor = ""
                year_sql = f"e.estimate_date BETWEEN '{int(year)}-01-01' AND '{int(year)}-12-31'"
            rows = db_manager.execute_query_readonly(f"""
                SELECT ticker, val FROM (
                    SELECT e.ticker, e.{av_col} AS val,
                           ROW_NUMBER() OVER (PARTITION BY e.ticker
                                              ORDER BY e.fetched_at_utc DESC, e.id DESC) AS rn
                    FROM coreiq_av_financials_earnings_estimates e
                    {anchor}
                    WHERE e.ticker IN ({sec_sql})
                      AND LOWER(e.horizon) IN ('fiscal year', 'historical fiscal year', 'next fiscal year')
                      AND {year_sql}
                      AND e.{av_col} IS NOT NULL
                ) ranked WHERE rn = 1
            """)
            for r in (rows or []):
                try:
                    out[r["ticker"]] = float(r["val"])
                except (TypeError, ValueError):
                    pass
        except Exception as exc:
            log_error(f"[SCREENING] estimates AV FY{year} failed: {exc}")

    if yf_tickers and yf_type and yf_metric:
        yf_sql = _build_ticker_in_list(yf_tickers)
        try:
            rows = db_manager.execute_query_readonly(f"""
                SELECT e.ticker, e.period_label, e.value AS val, a.last_fy
                FROM coreiq_yf_financials_earnings_estimates e
                INNER JOIN (
                    SELECT ticker, MAX(run_id) AS rid
                    FROM coreiq_yf_financials_earnings_estimates
                    WHERE ticker IN ({yf_sql})
                    GROUP BY ticker
                ) latest ON e.ticker = latest.ticker AND e.run_id = latest.rid
                LEFT JOIN (
                    SELECT ticker, YEAR(MAX(period_end)) AS last_fy
                    FROM coreiq_yf_financials_income_statement
                    WHERE ticker IN ({yf_sql}) AND frequency = 'annual'
                    GROUP BY ticker
                ) a ON a.ticker = e.ticker
                WHERE e.estimate_type = '{yf_type}'
                  AND e.metric        = '{yf_metric}'
                  AND e.period_label IN ('0y', '+1y')
                  AND e.value IS NOT NULL
                  AND e.value <> 0   -- YF writes 0 (with 0 analysts) for no estimate
            """)
            for r in (rows or []):
                ahead = 1 if r["period_label"] == "0y" else 2
                try:
                    if (ahead == 2 if year is None else int(r["last_fy"]) + ahead == int(year)):
                        out[r["ticker"]] = float(r["val"])
                except (TypeError, ValueError):
                    pass
        except Exception as exc:
            log_error(f"[SCREENING] estimates YF FY{year} failed: {exc}")

    return out


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_estimates_for_quarter(
    ticker_tuple: tuple,
    av_col: str,
    yf_type: str,
    yf_metric: str,
    period_type: str,
    quarter_num: Optional[int],
    year: Optional[int],
) -> Dict[str, float]:
    """One quarterly estimate per company, {ticker: raw value}.

    Quarters follow the quarterly statement screens: the year is the calendar year
    of the quarter end, and the quarter is its calendar quarter (CQ) or its fiscal
    quarter counted back from the fiscal-year-end month (FQ, get_fiscal_quarter).
    year=None is "Latest": the first such quarter not yet reported (after the last
    reported quarter end). AV rows carry the quarter end. YF only labels quarters
    '0q' / '+1q', the one and two quarters after the last reported quarter (or,
    without quarterly statements, the quarter the estimate run falls in and the next).
    """
    tickers = list(ticker_tuple)
    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]
    rows: List[tuple] = []   # (ticker, quarter end, value, fiscal-year-end month, last reported quarter end)

    def as_date(v):
        return v.date() if hasattr(v, "date") and callable(v.date) else v

    if sec_tickers and av_col:
        sec_sql = _build_ticker_in_list(sec_tickers)
        if year is None:
            date_sql = "AND estimate_date > CURDATE() - INTERVAL 18 MONTH"
        else:
            date_sql = f"AND estimate_date BETWEEN '{int(year)}-01-01' AND '{int(year)}-12-31'"
        try:
            for r in db_manager.execute_query_readonly(f"""
                SELECT e.ticker, e.estimate_date AS d, e.val, a.fy_month, a.last_q FROM (
                    SELECT ticker, estimate_date, {av_col} AS val,
                           ROW_NUMBER() OVER (PARTITION BY ticker, estimate_date
                                              ORDER BY fetched_at_utc DESC, id DESC) AS rn
                    FROM coreiq_av_financials_earnings_estimates
                    WHERE ticker IN ({sec_sql})
                      AND LOWER(horizon) IN ('fiscal quarter', 'historical fiscal quarter', 'next fiscal quarter')
                      AND {av_col} IS NOT NULL {date_sql}
                ) e
                LEFT JOIN (
                    SELECT ticker,
                           MONTH(MAX(CASE WHEN report_type = 'annual' THEN fiscal_date_ending END)) AS fy_month,
                           MAX(CASE WHEN report_type = 'quarterly' THEN fiscal_date_ending END) AS last_q
                    FROM coreiq_av_financials_income_statement
                    WHERE ticker IN ({sec_sql})
                    GROUP BY ticker
                ) a ON a.ticker = e.ticker
                WHERE e.rn = 1
            """) or []:
                rows.append((r["ticker"], as_date(r["d"]), r["val"], r["fy_month"], as_date(r["last_q"])))
        except Exception as exc:
            log_error(f"[SCREENING] estimates AV quarter failed: {exc}")

    if yf_tickers and yf_type and yf_metric:
        yf_sql = _build_ticker_in_list(yf_tickers)
        try:
            for r in db_manager.execute_query_readonly(f"""
                SELECT e.ticker, e.period_label, e.value AS val, e.run_id, a.fy_month, a.last_q
                FROM coreiq_yf_financials_earnings_estimates e
                INNER JOIN (
                    SELECT ticker, MAX(run_id) AS rid
                    FROM coreiq_yf_financials_earnings_estimates
                    WHERE ticker IN ({yf_sql})
                    GROUP BY ticker
                ) latest ON e.ticker = latest.ticker AND e.run_id = latest.rid
                LEFT JOIN (
                    SELECT ticker,
                           MONTH(MAX(CASE WHEN frequency = 'annual' THEN period_end END)) AS fy_month,
                           MAX(CASE WHEN frequency = 'quarterly' THEN period_end END) AS last_q
                    FROM coreiq_yf_financials_income_statement
                    WHERE ticker IN ({yf_sql})
                    GROUP BY ticker
                ) a ON a.ticker = e.ticker
                WHERE e.estimate_type = '{yf_type}'
                  AND e.metric        = '{yf_metric}'
                  AND e.period_label IN ('0q', '+1q')
                  AND e.value IS NOT NULL
                  AND e.value <> 0   -- YF writes 0 (with 0 analysts) for no estimate
            """) or []:
                try:
                    last_q = as_date(r["last_q"])
                    if last_q is None:
                        # The quarter the run falls in, on the company's quarter grid.
                        run = pd.Timestamp(str(r["run_id"])[:8])
                        shift = (int(r["fy_month"] or 12) - run.month) % 3
                        last_q = (run + pd.DateOffset(months=shift - 3)).date()
                    ahead = 1 if r["period_label"] == "0q" else 2
                    d = (pd.Timestamp(last_q) + pd.DateOffset(months=3 * ahead)).date()
                    rows.append((r["ticker"], d, r["val"], r["fy_month"], last_q))
                except (TypeError, ValueError):
                    pass
        except Exception as exc:
            log_error(f"[SCREENING] estimates YF quarter failed: {exc}")

    best: Dict[str, tuple] = {}
    for ticker, d, val, fy_month, last_q in rows:
        if d is None or val is None:
            continue
        if period_type == "FQ" and fy_month:
            qn = get_fiscal_quarter(d.month, int(fy_month))
        else:
            qn = (d.month - 1) // 3 + 1
        if quarter_num and qn != quarter_num:
            continue
        if year is None:
            if last_q is not None and d <= last_q:
                continue
            # Latest: the nearest quarter still to be reported.
            if ticker not in best or d < best[ticker][0]:
                best[ticker] = (d, val)
        elif d.year == year and (ticker not in best or d > best[ticker][0]):
            best[ticker] = (d, val)
    out: Dict[str, float] = {}
    for ticker, (_, val) in best.items():
        try:
            out[ticker] = float(val)
        except (TypeError, ValueError):
            pass
    return out


def apply_estimates_criterion(
    criterion: Dict, working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Annotate working_df with an analyst-estimate metric (non-filtering)."""
    t_total = time.perf_counter()
    rows_in = len(working_df)
    mi = criterion["metric_info"]
    display_col = criterion.get("display_col", mi["label"])
    unit = mi.get("unit", "$mm")
    period_type = criterion.get("period_type", "FY")
    year_str = criterion.get("year", "Latest")

    tickers = list(working_df["ticker"].values)
    if not tickers:
        out = working_df.copy(); out[display_col] = None
        return out, {"type": "financial", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0}

    # FY reads the fiscal-year rows (Latest = each company's next fiscal year);
    # quarters read the quarter rows (Latest = the next quarter still to report).
    try:
        _yr = None if (not year_str or year_str == "Latest") else int(year_str)
    except (TypeError, ValueError):
        _yr = None
    fetch_args = (tuple(sorted(tickers)),
                  mi.get("av_col", ""), mi.get("yf_type", ""), mi.get("yf_metric", ""))
    qr = criterion.get("quarter_range") or {}
    if period_type != "FY" and qr:
        # Quarter range: one display-only column per quarter in [from, to].
        labels = _quarter_range_labels(qr.get("from_q", 1), qr.get("from_y"),
                                       qr.get("to_q", 4), qr.get("to_y"),
                                       prefix=("FQ" if period_type == "FQ" else "Q"))

        def one_quarter(label):
            q, y = label.split()
            return _fetch_estimates_for_quarter(*fetch_args, period_type, int(q[-1]), int(y))

        with ThreadPoolExecutor(max_workers=min(len(labels), 6)) as pool:
            per_quarter = list(pool.map(one_quarter, labels))
        out = working_df.copy()
        cols = [f"{mi['label']} ({unit}) [{lbl}]" for lbl in labels]
        scale = DB_SCALE if mi.get("scale_mm") else 1
        for col, vals in zip(cols, per_quarter):
            out[col] = out["ticker"].map(lambda t, v=vals: round(v[t] / scale, 4) if t in v else None)
        criterion["quarter_cols"] = cols
        return out, {
            "type": "financial", "statement": "Estimates", "metric": mi["label"],
            "period_type": period_type, "quarter_range": qr, "quarter_cols": cols,
            "rows_in": rows_in, "rows_out": rows_in,
            "with_data": int(out[cols].notna().any(axis=1).sum()),
            "elapsed_ms": (time.perf_counter() - t_total) * 1000,
        }
    if period_type == "FY":
        vals = _fetch_estimates_for_year(*fetch_args, _yr)
    else:
        try:
            _qn = int(str(criterion.get("quarter") or "").replace("Q", "")) or None
        except ValueError:
            _qn = None
        vals = _fetch_estimates_for_quarter(*fetch_args, period_type, _qn, _yr)
    if mi.get("scale_mm"):
        vals = {t: v / DB_SCALE for t, v in vals.items() if v is not None}

    out = working_df.copy()
    out[display_col] = out["ticker"].map(lambda t: round(vals[t], 4) if t in vals else None)
    with_data = int(out[display_col].notna().sum())
    return out, {
        "type": "financial", "statement": "Estimates", "metric": mi["label"],
        "rows_in": rows_in, "rows_out": rows_in, "with_data": with_data,
        "elapsed_ms": (time.perf_counter() - t_total) * 1000,
    }


# =============================================================================
# FORECASTING CRITERION  (revenue model forecasts — coreiq_model_forecasts)
# =============================================================================

@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_forecast_bulk(
    ticker_tuple: tuple,
    model_key: str,
    year: Optional[int],
) -> Dict[str, float]:
    """Bulk-fetch revenue forecast (value_millions) for all tickers (cached).

    coreiq_model_forecasts stores YF tickers as composite (e.g. 'ADS.DE'); we
    normalise to the base ticker so the working-set ticker matches.
    year=None → each ticker's nearest (min) forecast fiscal_year.
    Returns {base_ticker: value_mm}.
    """
    tickers = list(ticker_tuple)
    if not tickers or not model_key:
        return {}

    # Build a set of candidate DB tickers: base + composite forms
    companies_map = CompanyRepository.get_companies_map()
    db_to_base: Dict[str, str] = {}
    for t in tickers:
        db_to_base[t] = t
        info = companies_map.get(t, {})
        if info.get("source") == "YFinance":
            exch = info.get("exchange_acronym")
            if exch:
                db_to_base[f"{t}.{exch}"] = t
        # also map any composite already containing '.'
    db_tickers = list(db_to_base.keys())
    db_sql = _build_ticker_in_list(db_tickers)

    try:
        if year:
            rows = db_manager.execute_query_readonly(f"""
                SELECT ticker, value_millions AS val
                FROM coreiq_model_forecasts
                WHERE ticker IN ({db_sql})
                  AND metric = 'total_revenue'
                  AND model_key = '{model_key}'
                  AND fiscal_year = {int(year)}
                  AND value_millions IS NOT NULL
            """)
            out: Dict[str, float] = {}
            for r in (rows or []):
                base = db_to_base.get(r["ticker"], r["ticker"])
                try:
                    out[base] = float(r["val"])
                except (TypeError, ValueError):
                    pass
            return out
        else:
            # Nearest (min) forecast year per ticker
            rows = db_manager.execute_query_readonly(f"""
                SELECT f.ticker, f.value_millions AS val
                FROM coreiq_model_forecasts f
                INNER JOIN (
                    SELECT ticker, MIN(fiscal_year) AS fy
                    FROM coreiq_model_forecasts
                    WHERE ticker IN ({db_sql})
                      AND metric = 'total_revenue'
                      AND model_key = '{model_key}'
                    GROUP BY ticker
                ) nearest ON f.ticker = nearest.ticker AND f.fiscal_year = nearest.fy
                WHERE f.metric = 'total_revenue'
                  AND f.model_key = '{model_key}'
                  AND f.value_millions IS NOT NULL
            """)
            out = {}
            for r in (rows or []):
                base = db_to_base.get(r["ticker"], r["ticker"])
                try:
                    out[base] = float(r["val"])
                except (TypeError, ValueError):
                    pass
            return out
    except Exception as exc:
        log_error(f"[SCREENING] forecast bulk failed: {exc}")
        return {}


def _forecast_db_ticker_map(tickers: List[str]) -> Dict[str, str]:
    """{db_ticker: base_ticker} covering both bare and composite YF forms."""
    companies_map = CompanyRepository.get_companies_map()
    db_to_base: Dict[str, str] = {}
    for t in tickers:
        db_to_base[t] = t
        info = companies_map.get(t, {})
        if info.get("source") == "YFinance":
            exch = info.get("exchange_acronym")
            if exch:
                db_to_base[f"{t}.{exch}"] = t
    return db_to_base


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_quarterly_forecast_bulk(
    ticker_tuple: tuple,
    model_key: str,
    period_type: str,
    quarter: int,
    year: Optional[int],
) -> Dict[str, float]:
    """Bulk-fetch ONE quarter's revenue forecast from the quarterly store.

    FQ matches the company's own fiscal quarter; CQ matches the calendar
    quarter of `forecast_date` (the period-end date), so the two agree only for
    calendar-year filers. year=None → each ticker's nearest matching quarter.
    """
    tickers = list(ticker_tuple)
    if not tickers or not model_key or not quarter:
        return {}

    db_to_base = _forecast_db_ticker_map(tickers)
    db_sql = _build_ticker_in_list(list(db_to_base.keys()))
    is_fq = (period_type or "FQ").upper() == "FQ"
    quarter_expr = "fiscal_quarter" if is_fq else "QUARTER(forecast_date)"
    year_expr = "fiscal_year" if is_fq else "YEAR(forecast_date)"

    where = (f"ticker IN ({db_sql}) AND metric = 'total_revenue' "
             f"AND model_key = '{model_key}' AND value_millions IS NOT NULL "
             f"AND {quarter_expr} = {int(quarter)}")
    try:
        if year:
            rows = db_manager.execute_query_readonly(
                f"SELECT ticker, value_millions AS val "
                f"FROM coreiq_model_forecasts_quarterly "
                f"WHERE {where} AND {year_expr} = {int(year)}")
        else:
            # Nearest matching quarter per ticker.
            rows = db_manager.execute_query_readonly(f"""
                SELECT q.ticker, q.value_millions AS val
                FROM coreiq_model_forecasts_quarterly q
                INNER JOIN (
                    SELECT ticker, MIN(periods_ahead) AS pa
                    FROM coreiq_model_forecasts_quarterly
                    WHERE {where}
                    GROUP BY ticker
                ) nearest
                  ON q.ticker = nearest.ticker AND q.periods_ahead = nearest.pa
                WHERE q.metric = 'total_revenue'
                  AND q.model_key = '{model_key}'
                  AND q.value_millions IS NOT NULL
            """)
        out: Dict[str, float] = {}
        for r in (rows or []):
            base = db_to_base.get(r["ticker"], r["ticker"])
            try:
                out[base] = float(r["val"])
            except (TypeError, ValueError):
                pass
        return out
    except Exception as exc:
        log_error(f"[SCREENING] quarterly forecast bulk failed: {exc}")
        return {}


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_quarterly_forecast_range_bulk(
    ticker_tuple: tuple,
    model_key: str,
    period_type: str,
    labels_tuple: tuple,
) -> Dict[str, Dict[str, float]]:
    """Bulk-fetch a span of quarters → {base_ticker: {label: value}}.

    Labels are the same 'Q{n} {year}' / 'FQ{n} {year}' strings the financial
    quarter-range path produces, so the render + Excel pipeline is unchanged.
    """
    tickers = list(ticker_tuple)
    labels = list(labels_tuple)
    if not tickers or not model_key or not labels:
        return {}

    db_to_base = _forecast_db_ticker_map(tickers)
    db_sql = _build_ticker_in_list(list(db_to_base.keys()))
    is_fq = (period_type or "FQ").upper() == "FQ"
    prefix = "FQ" if is_fq else "Q"
    quarter_expr = "fiscal_quarter" if is_fq else "QUARTER(forecast_date)"
    year_expr = "fiscal_year" if is_fq else "YEAR(forecast_date)"

    wanted = set(labels)
    try:
        rows = db_manager.execute_query_readonly(f"""
            SELECT ticker, {year_expr} AS y, {quarter_expr} AS q, value_millions AS val
            FROM coreiq_model_forecasts_quarterly
            WHERE ticker IN ({db_sql}) AND metric = 'total_revenue'
              AND model_key = '{model_key}' AND value_millions IS NOT NULL
        """)
    except Exception as exc:
        log_error(f"[SCREENING] quarterly forecast range bulk failed: {exc}")
        return {}

    out: Dict[str, Dict[str, float]] = {}
    for r in (rows or []):
        label = f"{prefix}{int(r['q'])} {int(r['y'])}"
        if label not in wanted:
            continue
        base = db_to_base.get(r["ticker"], r["ticker"])
        try:
            out.setdefault(base, {})[label] = float(r["val"])
        except (TypeError, ValueError):
            pass
    return out


def apply_forecast_criterion(
    criterion: Dict, working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Annotate working_df with a revenue forecast metric (non-filtering).

    FY reads the annual store; CQ/FQ read the quarterly store. Routing on the
    criterion's period type matters: before this, a column labelled "FQ3 2027"
    carried the FULL-YEAR figure, roughly 4x the quarter it claimed to show.
    """
    t_total = time.perf_counter()
    rows_in = len(working_df)
    mi = criterion["metric_info"]
    model_key = mi.get("model_key", "")
    display_col = criterion.get("display_col", mi["label"])
    year_str = criterion.get("year", "Latest")
    year = None if (not year_str or year_str == "Latest") else int(year_str)
    period_type = (criterion.get("period_type") or "FY").upper()
    is_quarterly = period_type in ("CQ", "FQ")
    quarter_range = criterion.get("quarter_range") or {}

    tickers = list(working_df["ticker"].values)
    if not tickers:
        out = working_df.copy(); out[display_col] = None
        return out, {"type": "financial", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0}

    ticker_key = tuple(sorted(tickers))
    out = working_df.copy()

    if is_quarterly and quarter_range:
        labels = _quarter_range_labels(
            quarter_range.get("from_q", 1), quarter_range.get("from_y"),
            quarter_range.get("to_q", 4), quarter_range.get("to_y"),
            prefix=("FQ" if period_type == "FQ" else "Q"),
        )
        per_ticker = _fetch_quarterly_forecast_range_bulk(
            ticker_key, model_key, period_type, tuple(labels))
        unit = mi.get("unit", "$mm") or "$mm"
        col_names = [f"{mi['label']} ({unit}) [{lbl}]" for lbl in labels]
        for lbl, col in zip(labels, col_names):
            out[col] = out["ticker"].map(
                lambda t, _l=lbl: round(per_ticker[t][_l], 4)
                if _l in per_ticker.get(t, {}) else None
            )
        criterion["quarter_cols"] = col_names
        with_data = int(sum(1 for t in tickers if per_ticker.get(t)))
        return out, {
            "type": "financial", "statement": "Forecasting", "metric": mi["label"],
            "period_type": period_type, "quarter_range": quarter_range,
            "quarter_cols": col_names,
            "rows_in": rows_in, "rows_out": rows_in, "with_data": with_data,
            "elapsed_ms": (time.perf_counter() - t_total) * 1000,
        }

    if is_quarterly:
        q_raw = str(criterion.get("quarter") or "").replace("Q", "").strip()
        quarter = int(q_raw) if q_raw.isdigit() else 0
        vals = _fetch_quarterly_forecast_bulk(
            ticker_key, model_key, period_type, quarter, year)
    else:
        vals = _fetch_forecast_bulk(ticker_key, model_key, year)

    out[display_col] = out["ticker"].map(lambda t: round(vals[t], 4) if t in vals else None)
    with_data = int(out[display_col].notna().sum())
    return out, {
        "type": "financial", "statement": "Forecasting", "metric": mi["label"],
        "period_type": period_type,
        "rows_in": rows_in, "rows_out": rows_in, "with_data": with_data,
        "elapsed_ms": (time.perf_counter() - t_total) * 1000,
    }


# =============================================================================
# KEY DEVELOPMENTS CRITERION
# =============================================================================

_KEYDEV_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _safe_keydev_iso_date(value) -> Optional[str]:
    """Return YYYY-MM-DD or None (guards SQL date literals)."""
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        s = value.isoformat()
    else:
        s = str(value).strip()[:10]
    return s if _KEYDEV_ISO_DATE.match(s) else None


def _build_keydev_date_clause(criterion: Dict) -> str:
    """Build SQL AND-clause for event_date from a keydevs criterion dict."""
    mode = criterion.get("date_filter_mode", "timeframe")
    if mode == "date_range":
        start = _safe_keydev_iso_date(criterion.get("start_date"))
        end = _safe_keydev_iso_date(criterion.get("end_date"))
        parts = []
        if start:
            parts.append(f"AND event_date >= '{start}'")
        if end:
            parts.append(f"AND event_date <= '{end}'")
        return " ".join(parts)

    days = criterion.get("days")
    if days is not None:
        return f"AND event_date >= DATE_SUB(CURDATE(), INTERVAL {int(days)} DAY)"
    return ""


def resolve_keydevs_event_window(keydev_criteria: List[Dict]) -> Dict:
    """Merge date filters across keydev criteria for the results events table.

    Timeframe criteria use the widest (max) day window. Date-range criteria use
    the earliest start and latest end. Mixed criteria expand to cover both.
    """
    if not keydev_criteria:
        return {"days": 365}

    starts: List[str] = []
    ends: List[str] = []
    max_days = 0
    has_all_history = False

    for kc in keydev_criteria:
        mode = kc.get("date_filter_mode", "timeframe")
        if mode == "date_range":
            s = _safe_keydev_iso_date(kc.get("start_date"))
            e = _safe_keydev_iso_date(kc.get("end_date"))
            if s:
                starts.append(s)
            if e:
                ends.append(e)
        else:
            days = kc.get("days")
            if days is None:
                has_all_history = True
            else:
                max_days = max(max_days, int(days))

    if has_all_history and not starts and not ends:
        return {"days": None}

    today = date.today()
    if starts or ends:
        start = min(starts) if starts else None
        end = max(ends) if ends else None
        if max_days and not has_all_history:
            tf_start = (today - timedelta(days=max_days)).isoformat()
            if start is None or tf_start < start:
                start = tf_start
            if end is None:
                end = today.isoformat()
        return {
            "days": None,
            "start_date": start,
            "end_date": end or today.isoformat(),
        }

    if has_all_history:
        return {"days": None}
    return {"days": max_days or None}


# Sentinel `tickers` value meaning "every ticker in coreiq_company_events".
# The all-companies screen IS the whole event table, so an IN list naming all
# 4,327 tickers is a 40 KB no-op. Dropping the clause instead measured 260 ms for
# the M&A all-history COUNT, against ~4 s for the 450-ticker IN list it replaces.
# It also keeps the @st.cache_data key a 1-tuple rather than a 4,327-tuple.
ALL_TICKERS = ("__ALL_EVENT_TICKERS__",)


def _keydev_ticker_clause(tickers: tuple, alias: str = "") -> str:
    """AND-clause restricting key-dev events to `tickers`; empty for ALL_TICKERS."""
    if tickers == ALL_TICKERS:
        return ""
    col = f"{alias}.ticker" if alias else "ticker"
    return f"AND {col} IN ({_build_ticker_in_list(tickers)})"


# Name / industry fallback for tickers that are NOT in the Coresight master.
# coreiq_company_events has no name or industry column of its own (only ticker),
# so both labels come from a JOIN. coreiq_companies covers the 465 Coresight rows;
# coreiq_av_companies_all (21,975 rows, symbol unique — verified 0 dupes, so it
# cannot fan out rows) supplies names only, and the SEC / non-SEC masters supply
# both. Measured on M&A all-history (21,346 joined rows): 19,568 get a name and
# 21,067 (98.7%) get a Coresight industry.
#
# Only coreiq_companies can multiply a row here, and that is intentional and
# pre-existing: JD / LULU / TSCO each name two real companies, so one event is
# listed once per candidate and `_event_id` collapses it downstream (see
# keep_working_set_companies). Verified the non-SEC join adds nothing to that —
# 21,346 rows / 21,284 events both with and without it.
_KEYDEV_COMPANY_JOINS = f"""
        LEFT JOIN coreiq_companies c         ON c.ticker = e.ticker
        LEFT JOIN coreiq_av_companies_all av ON av.symbol = e.ticker
        LEFT JOIN coreiq_sec_companies_all sc ON sc.ticker = e.ticker
        LEFT JOIN ({_NON_SEC_INDUSTRY_SUBQUERY}) nsc ON nsc.ticker = e.ticker
"""

# Industry is now Coresight-only, from all three tables that carry the curated
# `primary_industry_coresight`. Alpha Vantage is deliberately NOT a fallback here:
# it is a different (Yahoo/Morningstar) taxonomy, so mixing it in would put values
# like 'BANKS - REGIONAL' into a column the user filters with the Coresight
# dropdown — a filter whose options and whose data disagree. Measured on M&A
# all-history: the three Coresight sources label 21,067 of 21,346 rows (98.7%),
# and AV would recover only 84 of the 279 that stay blank.
_KEYDEV_COMPANY_COLS = f"""
            COALESCE(NULLIF(TRIM(c.name_coresight), ''), {_AV_COMPANY_NAME}, sc.name, c.name) AS company_name,
            COALESCE(c.exchange_acronym, av.exchange)               AS exchange_acronym,
            COALESCE(c.primary_industry_coresight,
                     sc.primary_industry_coresight,
                     nsc.industry)                                  AS industry,
            c.ticker IS NOT NULL                                    AS in_coresight_universe
"""

# M&A deal parties. Selected ONLY when the user picked the 'M&A Activity' category:
# every other category leaves these columns NULL on ~99% of rows, and the grid must
# not grow three empty columns for a Management-Changes screen.
MA_KEYDEV_CATEGORY = "M&A Activity"
_KEYDEV_MA_COLS = """,
            e.ma_acquirer, e.ma_target, e.ma_deal_type,
            e.ma_transaction_value, e.ma_transaction_value_usd_m
"""


def _keydev_ma_select(categories) -> str:
    """Extra SELECT list for M&A screens, empty string otherwise."""
    return _KEYDEV_MA_COLS if MA_KEYDEV_CATEGORY in keydev_db_categories(categories) else ""


# ── Earnings vs Guidance: one stored category, two selectable halves ─────────
#
# The UI hands us tokens, not DB categories: every other token IS its category,
# but 'Earnings' and 'Guidance' are the two halves of the stored
# 'Earnings & Guidance' (see keydev_is_guidance_row in screening_config, which
# owns the rule). Everything that turns a token tuple into SQL goes through
# keydev_category_clause so the halves can never drift between the five queries
# that read this table; everything that needs real DB category values (the M&A
# column add-on, the subtype filter domain) goes through keydev_db_categories.

# No LOWER() on the column: all three columns are utf8mb4_0900_ai_ci, so LIKE is
# already case-insensitive, and wrapping them cost 138s instead of 5.6s on the
# all-history count (measured on STG 2026-10-19) — past the 120s read timeout,
# which execute_query_readonly turns into a silent empty result.
_GUIDANCE_SUBTYPE_SQL = " OR ".join(
    f"{{alias}}.event_subtype LIKE '%{word}%'"
    for word in KEYDEV_GUIDANCE_SUBTYPE_WORDS)
_GUIDANCE_HEADLINE_SQL = " OR ".join(
    f"{{alias}}.headline LIKE '%{word}%'"
    for word in KEYDEV_GUIDANCE_HEADLINE_WORDS)


def _guidance_sql(alias: str) -> str:
    """SQL mirror of keydev_is_guidance_row for one row of the events table."""
    subtype = _GUIDANCE_SUBTYPE_SQL.format(alias=alias)
    headline = _GUIDANCE_HEADLINE_SQL.format(alias=alias)
    return (f"(({subtype}) AND ("
            f"{alias}.event_subtype <> '{KEYDEV_NEWS_GUIDANCE_SUBTYPE}' "
            f"OR ({headline})))")


def keydev_db_categories(categories) -> tuple:
    """The real event_category values behind a tuple of UI tokens."""
    out = []
    for token in (categories or ()):
        token = str(token)
        resolved = (KEYDEV_EARNINGS_GUIDANCE
                    if token in (KEYDEV_EARNINGS, KEYDEV_GUIDANCE) else token)
        if resolved not in out:
            out.append(resolved)
    return tuple(out)


def keydev_category_clause(categories, alias: str = "e") -> str:
    """The `WHERE` fragment matching a tuple of UI category tokens.

    Returns a single parenthesised boolean, never a bare IN list, because the
    Earnings/Guidance halves need the subtype (and, for news rows, the headline)
    alongside the category. Picking both halves reproduces the plain
    `event_category = 'Earnings & Guidance'` set exactly.
    """
    plain, wants_earnings, wants_guidance = [], False, False
    for token in (categories or ()):
        token = str(token)
        if token == KEYDEV_EARNINGS:
            wants_earnings = True
        elif token == KEYDEV_GUIDANCE:
            wants_guidance = True
        elif token == KEYDEV_EARNINGS_GUIDANCE:
            # Saved screens from before the split asked for the whole category.
            wants_earnings = wants_guidance = True
        else:
            plain.append(token)

    terms = []
    if plain:
        cat_sql = ", ".join("'" + c.replace("'", "''") + "'" for c in plain)
        terms.append(f"{alias}.event_category IN ({cat_sql})")
    if wants_earnings or wants_guidance:
        category = f"{alias}.event_category = '{KEYDEV_EARNINGS_GUIDANCE}'"
        if wants_earnings and wants_guidance:
            terms.append(category)
        elif wants_guidance:
            terms.append(f"({category} AND {_guidance_sql(alias)})")
        else:
            terms.append(f"({category} AND NOT {_guidance_sql(alias)})")
    if not terms:
        return "1 = 0"
    return "(" + " OR ".join(terms) + ")"


def apply_keydevs_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
    detail_column: bool = True,
    all_tickers: bool = False,
) -> Tuple[pd.DataFrame, Dict]:
    """Filter working_df to companies that have key development events
    matching the selected categories and timeframe.

    Reads from coreiq_company_events (canonical events table).
    Optionally attaches a CIQ-style result column with the latest event.

    ``detail_column=False`` skips the per-company event detail entirely and asks
    only WHICH tickers have a matching event. Key Devs mode renders one row per
    event, so it never displays this column — building it there fetched ~3,450 rows
    to throw them away. Profiled: 1.46s of the 1.37s call was pymysql
    ``_read_packet`` (3,461 packets for 3,453 rows — one network round-trip per row
    over the VPN), so cutting to 388 distinct tickers takes it to 0.36s.
    """
    rows_in = len(working_df)

    categories = criterion.get("categories", [])    # UI tokens (see keydev_category_clause)

    if not categories:
        return working_df.copy(), {
            "type": "keydevs", "rows_in": rows_in, "rows_out": rows_in,
            "elapsed_ms": 0,
        }

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return working_df.copy(), {
            "type": "keydevs", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0,
        }

    ticker_clause = _keydev_ticker_clause(ALL_TICKERS if all_tickers else tuple(tickers))
    # No alias inside the ROW_NUMBER() subquery below — it reads the table directly.
    cat_clause = keydev_category_clause(categories, "coreiq_company_events")

    date_clause = _build_keydev_date_clause(criterion)

    if not detail_column:
        # Key Devs mode: results are one row per EVENT from the event query, and
        # this criterion never drops a company, so a per-company "has an event"
        # marker is never shown. The DISTINCT ticker scan it used to run took
        # 33-45 s on STG for an undated category (loose index scan across every
        # date partition) — on each Add Criteria / Show Results (2026-10-16).
        return working_df.copy(), {
            "type": "keydevs", "rows_in": rows_in, "rows_out": rows_in,
            "detail_column": False, "elapsed_ms": 0,
        }

    # Step 1+2 merged: single ROW_NUMBER() query replaces filter + headline queries
    _MAX_EVENTS_PER_COMPANY = 10

    # Key-dev screening ALWAYS returns the event DETAILS (date · type · headline,
    # ≤10 per company) for the results column — never a bare "matched" marker; the
    # detail column IS the whole point of the criterion.
    # Late row lookup: window over NARROW columns only (event_id/event_date —
    # served index-only from idx_ticker_cat), then join back by PK for the fat
    # headline TEXT of just the surviving ~10 rows/ticker. Carrying headline
    # through the ROW_NUMBER() temp table spilled to disk and took 37-48s on
    # STG (measured 03-Jul); this shape returns byte-identical rows in ~2.7s
    # worst-case (5 largest categories × 349 tickers, no date filter).
    combined_query = f"""
        SELECT e.ticker, e.event_date, e.event_subtype, e.event_category, e.headline
        FROM (
            SELECT event_id, event_date
            FROM (
                SELECT event_id, event_date,
                       ROW_NUMBER() OVER (
                           PARTITION BY ticker
                           ORDER BY event_date DESC, event_id DESC
                       ) AS rn
                FROM coreiq_company_events
                WHERE {cat_clause}
                  {ticker_clause}
                  {date_clause}
            ) ranked
            WHERE rn <= {_MAX_EVENTS_PER_COMPANY}
        ) ids
        JOIN coreiq_company_events e
          ON e.event_id = ids.event_id AND e.event_date = ids.event_date
    """

    try:
        combined_rows = db_manager.execute_query_readonly(combined_query)
    except Exception as exc:
        log_error(f"[SCREENING] keydevs combined query failed: {exc}")
        combined_rows = []

    # Derive matched tickers and event map from single result
    matched_tickers = {r["ticker"] for r in combined_rows}
    event_map: Dict[str, str] = {}

    if combined_rows:
        from collections import defaultdict
        ticker_events: Dict[str, list] = defaultdict(list)
        for r in combined_rows:
            ticker_events[r["ticker"]].append(r)

        for t, events in ticker_events.items():
            lines = []
            for r in events:
                ev_date = r.get("event_date")
                subtype = keydev_display_subtype(
                    r.get("event_subtype"), r.get("headline")
                ) or KEYDEV_CATEGORIES.get(r.get("event_category"), "Key Development")
                headline = (r.get("headline") or "")[:120]
                if ev_date:
                    date_str = f"{ev_date.month}/{ev_date.day}/{ev_date.year}"
                else:
                    date_str = "—"
                line1 = f"{date_str}  ({subtype})"
                entry = f"{line1}\n{headline}" if headline else line1
                lines.append(entry)
            event_map[t] = "\n\n".join(lines)

    # Step 3: filter working_df
    filtered = working_df[working_df["ticker"].isin(matched_tickers)].copy()

    # Always populate the results column with the actual event DETAILS (date ·
    # type · headline). Matched companies carry their latest events; everyone else
    # stays N/A via the non-filtering left-merge upstream. Never a bare "✓ Matched"
    # marker — the user asked for the developments, not a match flag.
    display_col = criterion.get("display_col")
    if display_col:
        filtered[display_col] = filtered["ticker"].map(lambda t: event_map.get(t, ""))

    rows_out = len(filtered)

    return filtered, {
        "type":        "keydevs",
        "rows_in":     rows_in,
        "rows_out":    rows_out,
        "matched":     len(matched_tickers),
        "elapsed_ms":  0,
        "phase_ms": {
            "db_filter":  0,
            "headline":   0,
            "df_join":    0,
        },
    }


# Human-readable source display names (CIQ-style)
_SOURCE_DISPLAY = {
    "8k":           "SEC Form 8-K",
    "edgartools":   "SEC Form 8-K",
    "earnings_cal": "Nasdaq Earnings Calendar",
    "estimates":    "Alpha Vantage Estimates",
    # "news" intentionally absent — handled by _resolve_source_display() below
}

# Whitelist of recognized professional wires/publications for news events.
# Only these appear by their own name. Everything else → "Other".
_KNOWN_NEWS_SOURCES = {
    "Business Wire", "Businesswire", "BusinessWire",
    "PR Newswire", "PRNewswire", "PR-Newswire",
    "GlobeNewswire", "Globe Newswire", "Globenewswire",
    "Reuters", "Bloomberg", "Associated Press", "AP News",
    "Dow Jones Newswires", "The Wall Street Journal",
    "Financial Times", "CNBC", "MarketWatch",
    "Seeking Alpha", "Benzinga", "Zacks",
    "TheStreet", "Motley Fool", "Investopedia",
    "S&P Global", "Morningstar",
    "Yahoo Finance", "Yahoo! Finance",
    "The Motley Fool", "MotleyFool",
    "CNBC.com", "Fox Business", "NBC News",
    "The New York Times", "New York Times",
    "Washington Post", "The Washington Post",
    "Forbes", "Fortune", "Fast Company",
    "TechCrunch", "Barron's", "Barrons",
    "Investor's Business Daily", "IBD",
    "Nasdaq.com", "StockAnalysis",
    "Simply Wall St", "The Street",
    "Proactive Investors", "GuruFocus",
    "Globe and Mail", "Financial Post",
}

# Pre-compute lowercase lookup for case-insensitive matching
_KNOWN_NEWS_SOURCES_LOWER = {s.lower(): s for s in _KNOWN_NEWS_SOURCES}


def _resolve_source_display(source_raw: str, source_detail: str) -> str:
    """Return display string for a source — full detail when available."""
    detail = (source_detail or "").strip()
    if detail and detail not in ("sec_edgar", "nasdaq", "alpha_vantage"):
        # Already has rich detail (new format from ETL) — show it directly
        return detail[:200]
    # Fallback to friendly name mapping
    mapped = _SOURCE_DISPLAY.get(source_raw)
    if mapped:
        return mapped
    if source_raw == "news":
        canonical = _KNOWN_NEWS_SOURCES_LOWER.get(detail.lower())
        return canonical if canonical else "Other"
    return source_raw or "—"





@st.cache_data(ttl=3600, show_spinner=False)
def get_keydev_subtypes_by_category() -> Dict[str, List[str]]:
    """Every event_subtype that exists per category — the full filter domain.

    The results grid's header filter builds its checkbox list from the rows it has
    LOADED, which is one 500-row page of a result that can hold 20,753. On the M&A
    all-history screen that list held 8 of the 10 real subtypes: 'M&A Cancellation'
    (508 events) and 'Change in Control' (32) were simply not offerable. Harmless
    while the filter was display-only, but the Excel export now honours it, so an
    incomplete domain silently dropped 540 rows from a download.

    It returns 130 pairs and it is the single slowest thing on this page. There is
    no index on (event_category, event_subtype), so MySQL runs `type: ALL,
    Using temporary` across all 34 date partitions of a 211,290-row table:
    measured 87s from a dev machine and **119.2s on STG** on 18-Sep at 13:14:44
    (DB_READ_SPLIT exec+deserialize_ms=119176 rows=130) — that two-minute freeze,
    with the branded "Loading Key Developments" card up the whole time, is exactly
    what the user reported. @st.cache_data(ttl=3600) did not save anyone: it is
    per-worker and per-hour, so a restart or an hourly expiry re-ran it in full.

    So it is materialized: served from disk instantly, rebuilt in a background
    thread only when the signal below has moved. The signal is MAX(event_id) —
    a new event type reaches this table as an INSERT, never as an UPDATE of an
    existing row's subtype — plus the framework's own COUNT(*), together ~0.3s.

    The index that would make even the rebuild cheap is the data team's to add:
        ALTER TABLE coreiq_company_events
          ADD INDEX idx_cat_subtype (event_category, event_subtype);
    """
    def _build() -> Dict[str, List[str]]:
        # Walked in event_id ranges, not as one DISTINCT over the table.
        # The single query sits right ON the 120s DB_READ_TIMEOUT — 119.2s on STG
        # (it squeaked through), 124.7s from a dev box (it did not) — so whether the
        # taxonomy loads at all was a coin flip. Each PK range is bounded work
        # instead: measured 16.4s / 27.1s / 20.7s for the three populated ranges and
        # 0.25s for every empty one, so no single query is anywhere near the ceiling.
        #
        # Read on a RAISING connection, deliberately. execute_query_readonly swallows
        # the exception and returns [], and here most chunks are LEGITIMATELY empty,
        # so a swallowed timeout would look like a normal gap, quietly drop whatever
        # subtypes lived in that range, and materialized_or_build would write the
        # gap-ridden result to disk as the answer. (An empty dict got written exactly
        # that way while this was one big query — hence the final guard too.)
        from sqlalchemy import text as _sql_text
        _CHUNK = 25_000
        _max_id = (db_manager.fetch_one(
            "SELECT MAX(event_id) AS m FROM coreiq_company_events") or {}).get("m") or 0
        _sql = _sql_text(
            "SELECT DISTINCT event_category AS c, event_subtype AS s "
            "FROM coreiq_company_events "
            "WHERE event_id >= :lo AND event_id < :hi "
            "  AND event_subtype IS NOT NULL AND event_subtype <> ''")
        pairs = set()
        with db_manager._read_engine.connect() as _conn:
            for _lo in range(0, int(_max_id) + 1, _CHUNK):
                for _r in _conn.execute(_sql, {"lo": _lo, "hi": _lo + _CHUNK}).mappings():
                    if _r["c"]:
                        pairs.add((_r["c"], _r["s"]))
        if not pairs:
            raise KeydevsQueryError(
                "subtype taxonomy scan produced no category/subtype pairs — "
                "coreiq_company_events is never empty, so this is a failed read; "
                "refusing to materialize it as the answer")
        out: Dict[str, List[str]] = {}
        for _c, _s in pairs:
            out.setdefault(_c, []).append(_s)
        log_info(f"[SCREENING] keydev subtype taxonomy: {len(pairs)} pairs "
                 f"across {len(out)} categories (scanned to event_id {_max_id})")
        return {k: sorted(set(v)) for k, v in out.items()}

    from utils.materialize import materialized_or_build
    try:
        return materialized_or_build(
            "keydev_subtype_taxonomy", _build,
            [{"table": "coreiq_company_events", "signal": "MAX(event_id)"}],
        clear=lambda: get_keydev_subtypes_by_category.clear())
    except Exception as exc:
        log_error(f"[SCREENING] get_keydev_subtypes_by_category failed: {exc}")
        return {}


def keydev_subtype_domain(categories) -> List[str]:
    """Sorted subtypes across the selected categories — empty if unknown.

    Empty means "no domain to publish", and the grid falls back to the values it
    loaded. It must never be a partial list presented as complete.
    """
    by_cat = get_keydev_subtypes_by_category()
    if not by_cat:
        return []
    tokens = {str(c) for c in (categories or [])}
    values = set()
    for category in keydev_db_categories(categories):
        subtypes = by_cat.get(category, [])
        if category == KEYDEV_EARNINGS_GUIDANCE and KEYDEV_EARNINGS_GUIDANCE not in tokens:
            # Only the half (or halves) the user picked — a Guidance screen must not
            # offer 'Earnings Release' in its Type filter, or the Excel export built
            # from that filter would promise rows the query never returned.
            if KEYDEV_GUIDANCE not in tokens:
                subtypes = [s for s in subtypes if not keydev_is_guidance_subtype(s)]
            elif KEYDEV_EARNINGS not in tokens:
                subtypes = [s for s in subtypes if keydev_is_guidance_subtype(s)]
        values.update(subtypes)
    return sorted(values)


@st.cache_data(ttl=3600, show_spinner=False)
def keydev_industry_domain() -> List[str]:
    """Every Coresight industry any master can label an event row with.

    Published to the results grid so the Industry header filter offers the whole
    taxonomy instead of only the industries on the loaded page — a 100-row page of
    a 21,000-row result carries a fraction of the 69, and the Excel export honours
    this filter, so a missing value would silently drop rows from the download.

    Read from the DB rather than reusing `get_all_industries()` (which sees only
    coreiq_companies) so that an industry the data team adds to the SEC or non-SEC
    master appears here on its own. The three tables agree exactly today — all 69
    values, no drift — so this is currently the same list, arrived at safely.
    """
    query = """
        SELECT DISTINCT primary_industry_coresight AS v FROM coreiq_companies
        WHERE primary_industry_coresight IS NOT NULL AND primary_industry_coresight <> ''
        UNION SELECT DISTINCT primary_industry_coresight FROM coreiq_sec_companies_all
        WHERE primary_industry_coresight IS NOT NULL AND primary_industry_coresight <> ''
        UNION SELECT DISTINCT primary_industry_coresight FROM coreiq_non_sec_companies_all
        WHERE primary_industry_coresight IS NOT NULL AND primary_industry_coresight <> ''
        ORDER BY v
    """
    try:
        rows = db_manager.execute_query_readonly(query) or []
    except Exception as exc:
        # Never block the grid on this: an empty domain just means "no domain to
        # publish" and the filter falls back to the values the page loaded.
        log_error(f"[SCREENING] keydev_industry_domain failed: {exc}")
        return []
    return [r["v"] for r in rows if r.get("v")]


@st.cache_data(ttl=300, show_spinner=False)
def get_keydevs_events_count(
    tickers: tuple,
    categories: tuple,
    days: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> int:
    """Total number of key-dev events matching the criteria — for the paginated
    results header. Cheap COUNT (no JOIN; index-served by idx_ticker_cat /
    idx_cat_date). Lets the UI show the honest total instead of a capped count."""
    if not tickers or not categories:
        return 0
    ticker_clause = _keydev_ticker_clause(tickers, "e")
    cat_clause = keydev_category_clause(categories, "e")
    date_clause = _build_keydev_date_clause({
        "date_filter_mode": "date_range" if (start_date or end_date) else "timeframe",
        "start_date": start_date,
        "end_date": end_date,
        "days": days,
    })
    query = f"""
        SELECT COUNT(*) AS c
        FROM coreiq_company_events e
        WHERE {cat_clause}
          {ticker_clause}
          {date_clause}
    """
    try:
        rows = db_manager.execute_query_readonly(query)
        return int(rows[0]["c"]) if rows else 0
    except Exception as exc:
        log_error(f"[SCREENING] get_keydevs_events_count failed: {exc}")
        raise KeydevsQueryError(str(exc)) from exc


@st.cache_data(ttl=300, show_spinner=False)
def get_keydevs_events_for_tickers(
    tickers: tuple,
    categories: tuple,
    days: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    limit: int = 500,
    before_date: Optional[str] = None,
    before_id: Optional[int] = None,
) -> Tuple[pd.DataFrame, Optional[Tuple[str, int]]]:
    """Return (events_df, next_cursor) for Key Devs mode — ONE page, newest-first.

    Keyset pagination: pass the previous page's ``next_cursor`` as
    (before_date, before_id) to fetch the next-older page. ``next_cursor`` is None
    once the final page is returned (fewer than ``limit`` rows). This replaces the
    old hard ``LIMIT 2000`` that silently truncated "All History" to the newest
    ~17 days (Jul-2026 alone has 2,118 events; the table holds ~119k since 2016).

    Display columns:
      Key Developments By Date, Key Developments by Type, Company Name(s),
      Key Development Headline, Summary, Key Development Sources, Source Reference
    """
    if not tickers or not categories:
        return pd.DataFrame(), None

    ticker_clause = _keydev_ticker_clause(tickers, "e")
    cat_clause = keydev_category_clause(categories, "e")
    date_clause = _build_keydev_date_clause({
        "date_filter_mode": "date_range" if (start_date or end_date) else "timeframe",
        "start_date": start_date,
        "end_date": end_date,
        "days": days,
    })

    # Keyset (seek) pagination: fetch the page strictly older than the cursor.
    # before_date is our own ISO date string; before_id is cast to int — safe to
    # inline (same convention as ticker_sql/cat_sql literals above).
    keyset_clause = ""
    if before_date is not None and before_id is not None:
        keyset_clause = (
            f"AND (e.event_date < '{before_date}' "
            f"OR (e.event_date = '{before_date}' AND e.event_id < {int(before_id)}))"
        )
    _lim = max(1, int(limit))
    with_ma = MA_KEYDEV_CATEGORY in keydev_db_categories(categories)
    query = f"""
        SELECT
            e.event_id,
            e.event_date,
            e.event_subtype,
            e.event_category,
            e.ticker,
            e.headline,
            e.situation,
            e.source,
            e.source_ref,
            e.source_detail,
            {_KEYDEV_COMPANY_COLS}{_keydev_ma_select(categories)}
        FROM coreiq_company_events e
        {_KEYDEV_COMPANY_JOINS}
        WHERE {cat_clause}
          {ticker_clause}
          {date_clause}
          {keyset_clause}
        ORDER BY e.event_date DESC, e.event_id DESC
        LIMIT {_lim}
    """
    try:
        rows = db_manager.execute_query_readonly(query)
    except Exception as exc:
        log_error(f"[SCREENING] get_keydevs_events_for_tickers failed: {exc}")
        raise KeydevsQueryError(str(exc)) from exc

    if not rows:
        return pd.DataFrame(), None

    # Next-page cursor = last row's (event_date, event_id). None on the final page
    # (a short page means no more rows exist).
    next_cursor: Optional[Tuple[str, int]] = None
    if len(rows) >= _lim:
        _last = rows[-1]
        _ld = _last.get("event_date")
        if _ld is not None and _last.get("event_id") is not None:
            next_cursor = (_ld.isoformat(), int(_last["event_id"]))

    return pd.DataFrame(_keydevs_records_from_rows(rows, with_ma)), next_cursor


# How many of each industry's newest events the unbounded first page carries.
# 8 x ~69 industries lands at ~520 rows — the same page weight as the old flat
# newest-500, but spread so EVERY industry is represented instead of 36 of them.
KEYDEV_PER_INDUSTRY = 8


# v2 carries is_guidance — the Earnings/Guidance half of each row, decided once
# at build time by keydev_is_guidance_row. The subtype and headline it is derived
# from are NOT kept: the flag is one bool per row, the headline would be ~200k
# rows of TEXT on disk. Renamed from v1 so the frame change forces a rebuild
# rather than unpickling a frame without the column.
KEYDEV_EVENT_INDEX = "keydev_event_index_v2"
KEYDEV_INDEX_SOURCES = [{"table": "coreiq_company_events", "signal": "MAX(event_id)"}]
_keydev_index_started = False


def build_keydev_event_index() -> pd.DataFrame:
    rows = db_manager.execute_query_readonly_raising(
        "SELECT event_id, event_date, ticker, event_category, event_subtype, headline "
        "FROM coreiq_company_events")
    df = pd.DataFrame(rows, columns=["event_id", "event_date", "ticker",
                                     "event_category", "event_subtype", "headline"])
    df["event_date"] = pd.to_datetime(df["event_date"], errors="coerce")
    df["is_guidance"] = [
        keydev_is_guidance_row(s, h)
        for s, h in zip(df["event_subtype"], df["headline"])
    ]
    df = df.drop(columns=["event_subtype", "headline"])
    return df.astype({"ticker": "category", "event_category": "category"})


def keydev_event_index() -> Optional[pd.DataFrame]:
    """(event_id, event_date, ticker, event_category, is_guidance) per event, from disk.

    None until the first build lands — that build (~217k rows, 10-20 s) runs in
    the background, never on a click; callers fall back to SQL meanwhile.
    """
    from utils.materialize import materialized_or_build, on_disk, storing
    global _keydev_index_started

    def build():
        return materialized_or_build(KEYDEV_EVENT_INDEX, build_keydev_event_index,
                                     KEYDEV_INDEX_SOURCES)

    if not storing():
        return None
    if not on_disk(KEYDEV_EVENT_INDEX):
        if not _keydev_index_started:
            import threading
            _keydev_index_started = True

            def build_in_background():
                try:
                    build()
                    log_warning("[SCREENING] keydev event index written")
                except Exception as exc:
                    log_error(f"[SCREENING] keydev event index build failed: {exc!r}")
            threading.Thread(target=build_in_background, name="keydev-index-build",
                             daemon=True).start()
        return None
    return build()


def _keydev_index_half_mask(rows: pd.DataFrame, categories) -> pd.Series:
    """Pandas mirror of keydev_category_clause's Earnings/Guidance half.

    Only rows of the stored 'Earnings & Guidance' category are ever excluded;
    every other category passes untouched.
    """
    tokens = {str(c) for c in (categories or ())}
    both = KEYDEV_EARNINGS_GUIDANCE in tokens or (
        KEYDEV_EARNINGS in tokens and KEYDEV_GUIDANCE in tokens)
    if both or not (tokens & {KEYDEV_EARNINGS, KEYDEV_GUIDANCE}):
        return pd.Series(True, index=rows.index)
    split = rows["event_category"].astype(str) == KEYDEV_EARNINGS_GUIDANCE
    wanted = rows["is_guidance"] if KEYDEV_GUIDANCE in tokens else ~rows["is_guidance"]
    return ~split | wanted


def pick_per_industry(index: pd.DataFrame, industries: pd.Series, categories, start, end,
                      lo: int, hi: int) -> pd.DataFrame:
    """Rows lo+1..hi of each industry's events, newest first — the same pick as the
    ROW_NUMBER() OVER (PARTITION BY industry) query, done in memory."""
    rows = index[index["event_category"].isin(list(keydev_db_categories(categories)))]
    rows = rows[_keydev_index_half_mask(rows, categories)]
    if start is not None:
        rows = rows[rows["event_date"] >= start]
    if end is not None:
        rows = rows[rows["event_date"] <= end]
    rows = rows.assign(industry=rows["ticker"].astype(str).map(industries).fillna(""))
    rows = rows.sort_values(["event_date", "event_id"], ascending=False)
    rank = rows.groupby("industry", sort=False).cumcount()
    return rows[(rank >= lo) & (rank < hi)]


def _keydev_industry_window_query(categories, date_clause: str,
                                  lo: int, hi: int) -> str:
    """The SQL pick, used until the event index is on disk."""
    cat_clause = keydev_category_clause(categories, "e2")
    return f"""
        SELECT
            e.event_id,
            e.event_date,
            e.event_subtype,
            e.event_category,
            e.ticker,
            e.headline,
            e.situation,
            e.source,
            e.source_ref,
            e.source_detail,
            {_KEYDEV_COMPANY_COLS}{_keydev_ma_select(categories)}
        FROM (
            SELECT t.event_id FROM (
                SELECT e2.event_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY COALESCE(c2.primary_industry_coresight,
                                                 sc2.primary_industry_coresight,
                                                 nsc2.industry)
                           ORDER BY e2.event_date DESC, e2.event_id DESC
                       ) AS rn
                FROM coreiq_company_events e2
                LEFT JOIN coreiq_companies c2          ON c2.ticker  = e2.ticker
                LEFT JOIN coreiq_sec_companies_all sc2 ON sc2.ticker = e2.ticker
                LEFT JOIN ({_NON_SEC_INDUSTRY_SUBQUERY}) nsc2 ON nsc2.ticker = e2.ticker
                WHERE {cat_clause}
                  {date_clause}
            ) t
            WHERE t.rn > {lo} AND t.rn <= {hi}
        ) picked
        JOIN coreiq_company_events e ON e.event_id = picked.event_id
        {_KEYDEV_COMPANY_JOINS}
        ORDER BY e.event_date DESC, e.event_id DESC
    """


@st.cache_data(ttl=900, show_spinner=False)
@persistent("keydevs_events")
def get_keydevs_events_by_industry(
    categories: tuple,
    days: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    per_industry: int = KEYDEV_PER_INDUSTRY,
    rn_from: int = 0,
) -> Tuple[pd.DataFrame, bool]:
    """Newest `per_industry` events for EVERY industry, as one page.

    Used only when the screen is unbounded (no Industry / Geography criterion, so
    the universe is every ticker that has events). A flat "newest 500" page is
    dominated by whatever is busy right now: on M&A / All History it carried just
    36 of the 69 industries, so filtering the Industry column to Restaurants +
    Coffee & Beverage showed 6 rows out of the 610 that actually match. Slicing
    per industry instead guarantees every industry is on the page.

    The moment the user DOES pick an industry the universe is already narrow, and
    the caller goes back to the plain newest-first page over those tickers — which
    is the right answer there and needs no stratification.

    Shape: the window runs over a LEAN subquery (event_id only) and the display
    columns are joined on afterwards. Selecting the wide columns inside the window
    makes MySQL materialise every matching row with all its text — measured 11.9s
    versus 2.2s for this shape on M&A / All History.

    `rn_from` is the paging handle: 0 gives each industry's newest slice, then
    "Load more" asks for the next one. Returns (df, has_more).
    """
    if not categories:
        return pd.DataFrame(), False

    date_clause = _build_keydev_date_clause({
        "date_filter_mode": "date_range" if (start_date or end_date) else "timeframe",
        "start_date": start_date,
        "end_date": end_date,
        "days": days,
    })
    lo = max(0, int(rn_from))
    hi = lo + max(1, int(per_industry))

    with_ma = MA_KEYDEV_CATEGORY in keydev_db_categories(categories)
    index = keydev_event_index()
    if index is not None:
        # Pick in memory and fetch only the picked rows by primary key: the
        # window query below joins three company tables over every matching
        # event and took 50 s on STG for Management Changes / All History.
        first = get_all_companies_universe().drop_duplicates("ticker")
        industries = pd.Series(first["sector"].values,
                               index=first["ticker"].astype(str)).replace("", pd.NA)
        # The DB's CURDATE() (UTC), so this window and the SQL count agree.
        today = pd.Timestamp.now(tz="UTC").normalize().tz_localize(None)
        start = (pd.Timestamp(start_date) if start_date
                 else today - pd.Timedelta(days=int(days)) if days is not None and not end_date
                 else None)
        end = pd.Timestamp(end_date) if end_date else None
        picked = pick_per_industry(index, industries, categories, start, end, lo, hi)
        if picked.empty:
            return pd.DataFrame(), False
        ids = ", ".join(str(int(i)) for i in picked["event_id"])
        query = f"""
            SELECT
                e.event_id, e.event_date, e.event_subtype, e.event_category, e.ticker,
                e.headline, e.situation, e.source, e.source_ref, e.source_detail,
                {_KEYDEV_COMPANY_COLS}{_keydev_ma_select(categories)}
            FROM coreiq_company_events e
            {_KEYDEV_COMPANY_JOINS}
            WHERE e.event_id IN ({ids})
              AND e.event_date BETWEEN '{picked["event_date"].min():%Y-%m-%d}'
                                   AND '{picked["event_date"].max():%Y-%m-%d}'
            ORDER BY e.event_date DESC, e.event_id DESC
        """
    else:
        query = _keydev_industry_window_query(categories, date_clause, lo, hi)
    try:
        rows = db_manager.execute_query_readonly(query)
    except Exception as exc:
        log_error(f"[SCREENING] get_keydevs_events_by_industry failed: {exc}")
        raise KeydevsQueryError(str(exc)) from exc

    if not rows:
        return pd.DataFrame(), False

    # More to come only if some industry actually filled this slice; an industry
    # that returned fewer than `per_industry` rows has no deeper history left.
    counts: Dict[str, int] = {}
    for r in rows:
        _k = (r.get("industry") or "")
        counts[_k] = counts.get(_k, 0) + 1
    has_more = any(v >= per_industry for v in counts.values())

    log_info(f"[SCREENING] keydevs per-industry page: rn {lo + 1}-{hi} → "
             f"{len(rows)} rows across {len(counts)} industries, has_more={has_more}")
    return pd.DataFrame(_keydevs_records_from_rows(rows, with_ma)), has_more


def _keydevs_records_from_rows(rows: list, with_ma: bool = False) -> list:
    """Map raw coreiq_company_events rows → the 7 display columns. Shared by the
    paginated fetch and the full-export fetch so both stay identical.

    ``with_ma`` adds Acquirer / Target / Transaction Amount — only on an
    'M&A Activity' screen, and only ever showing values that survive the overlay
    merge and the amount gate (see utils/ma_8k_extract)."""
    overlays = _load_ma_overlays_safe() if with_ma else {}
    records = []
    for r in rows:
        ev_date = r.get("event_date")
        date_str = ev_date.strftime("%b-%d-%Y") if ev_date else "—"
        subtype = keydev_display_subtype(
            r.get("event_subtype"), r.get("headline")
        ) or KEYDEV_CATEGORIES.get(r.get("event_category"), "Key Development")
        cname = r.get("company_name") or r.get("ticker", "")
        exch = r.get("exchange_acronym") or ""
        ticker = r.get("ticker", "")
        company_display = f"{cname} ({exch}:{ticker})" if exch else f"{cname} ({ticker})"
        source_raw = r.get("source", "")
        source_display = _resolve_source_display(source_raw, r.get("source_detail") or "")
        situation = r.get("situation") or "—"
        industry = _keydev_industry_label(r)

        source_ref = r.get("source_ref") or ""
        record = {
            # Hidden: lets the fan-out from the bare-ticker company JOIN be
            # collapsed to one row per event. Never shown, never exported.
            "_event_id": r.get("event_id"),
            "Key Developments By Date": date_str,
            "Key Developments by Type": subtype,
            "Company Name(s)": company_display,
            # Un-parked once the data team tagged primary_industry_coresight on the
            # SEC and non-SEC masters. The question this column was parked on —
            # "is the Alpha Vantage taxonomy acceptable alongside the curated one?"
            # — is answered by not needing AV at all: the blank rate went 8.7% -> 1.3%
            # on Coresight sources alone, so the AV half of the COALESCE was dropped.
            "Industry": industry,
            "Key Development Headline": r.get("headline") or "",
            "Summary": situation,
        }
        # Deal parties sit between the Summary and the provenance columns, so the
        # reader goes headline → summary → who/whom/how much → where it came from.
        # dict order IS the grid's column order (pandas keeps insertion order).
        if with_ma:
            record.update(_ma_display_fields(r, overlays))
        record["Key Development Sources"] = source_display
        record["Source Reference"] = source_ref
        records.append(record)
    return records


def _load_ma_overlays_safe() -> dict:
    """Overlay corrections for the M&A columns; never fails a screen."""
    try:
        from utils.ma_overrides_auto import load_ma_overlays
        return load_ma_overlays()
    except Exception as exc:
        log_structured_error(exc, page="screening_service",
                             component="_load_ma_overlays_safe",
                             operation="load_ma_overlays")
        return {}


def _ma_display_fields(row: dict, overlays: dict) -> dict:
    """Acquirer / Target / Transaction Amount for one event row.

    An overlay entry (LLM-verified gold, or a deterministic EDGAR re-extraction)
    wins over the DB column. Where the overlay has nothing to say, the DB value is
    shown only if it survives `sanitize_ma_name` — the nightly ETL still writes
    8-K boilerplate such as "Financial Statements of Businesses or Funds" into
    ma_acquirer. Anything unproven renders "—", never a guess.
    """
    fix = overlays.get(str(row.get("event_id"))) or {}
    # Deal status comes from SEC structure, not from ma_deal_status: verified
    # against 5,775 filings, that column is right on only 29.2% of the rows it
    # marks 'closed'. An 8-K declaring Item 2.01, or the target's delisting, is
    # 92%+ precise. Absence of evidence is shown as "—", never as "not closed".
    closure = sec_closure_for_event(row.get("ticker"), row.get("event_date"))
    acquirer = sanitize_ma_name(fix.get("acquirer") or row.get("ma_acquirer"))
    target = sanitize_ma_name(fix.get("target") or row.get("ma_target"))
    subtype = row.get("event_subtype")
    overlay_amount = fix.get("transaction_value_usd_m")
    if overlay_amount is not None:
        # an overlay figure is LLM-verified against the filing — no financing check
        amount = format_ma_amount(f"${overlay_amount} million", None, subtype)
    else:
        # 8-K Item 1.01 carries both merger and credit agreements, so the row's own
        # words decide: a revolver names itself, an acquisition names two parties
        context = " ".join(str(v) for v in (row.get("headline"),
                                            (row.get("situation") or "")[:400],
                                            row.get("ma_acquirer"),
                                            row.get("ma_target")) if v)
        amount = format_ma_amount(row.get("ma_transaction_value"), None,
                                  subtype, financing_context=context,
                                  parties_known=bool(acquirer and target))
    return {
        "Acquirer": acquirer or "—",
        "Target": target or "—",
        "Transaction Amount": amount,
        "Deal Status": f"Closed ({closure})" if closure else "—",
    }


def _keydev_industry_label(row: dict) -> str:
    """Industry shown on an event row — the curated Coresight classification.

    coreiq_company_events carries no industry of its own, so this is the JOINed
    `primary_industry_coresight` from coreiq_companies / the SEC master / the
    non-SEC master, in that order of precedence (see _KEYDEV_COMPANY_COLS).

    Returned verbatim, with no "(Primary)" suffix. The suffix used to mark which
    of two taxonomies a value came from; now that there is only one, it would just
    make every grid-filter option read "Healthcare (Primary)" while the Industry
    criterion's dropdown offers "Healthcare" — two spellings of one value the user
    is expected to filter by. Bare keeps the grid filter, the criterion dropdown
    and the DB in exact agreement.

    Blank (1.3% of rows) means no Coresight source knows this ticker. It is left
    empty rather than backfilled from Alpha Vantage's different taxonomy.
    """
    return (row.get("industry") or "").strip()


def fetch_all_keydevs_events(
    tickers: tuple,
    categories: tuple,
    days: Optional[int] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    cap: int = 200000,
) -> pd.DataFrame:
    """Full (unpaginated) fetch of ALL matching key-dev events for the Excel export,
    up to ``cap`` rows. Deliberately NOT @st.cache_data — a 100k+ row frame must be
    freed right after the workbook is built, not held in the cache for 5 min."""
    if not tickers or not categories:
        return pd.DataFrame()
    ticker_clause = _keydev_ticker_clause(tickers, "e")
    cat_clause = keydev_category_clause(categories, "e")
    date_clause = _build_keydev_date_clause({
        "date_filter_mode": "date_range" if (start_date or end_date) else "timeframe",
        "start_date": start_date,
        "end_date": end_date,
        "days": days,
    })
    with_ma = MA_KEYDEV_CATEGORY in keydev_db_categories(categories)
    query = f"""
        SELECT
            e.event_id, e.event_date, e.event_subtype, e.event_category, e.ticker,
            e.headline, e.situation, e.source, e.source_ref, e.source_detail,
            {_KEYDEV_COMPANY_COLS}{_keydev_ma_select(categories)}
        FROM coreiq_company_events e
        {_KEYDEV_COMPANY_JOINS}
        WHERE {cat_clause}
          {ticker_clause}
          {date_clause}
        ORDER BY e.event_date DESC, e.event_id DESC
        LIMIT {int(cap)}
    """
    try:
        rows = db_manager.execute_query_readonly(query)
    except Exception as exc:
        log_error(f"[SCREENING] fetch_all_keydevs_events failed: {exc}")
        return pd.DataFrame()
    return pd.DataFrame(_keydevs_records_from_rows(rows or [], with_ma))


# =============================================================================
# SEGMENTS CRITERION  (Business Segments / Geographic Segments)
# =============================================================================

# ── Fast income-statement helpers ────────────────────────────────────────────
# Business/Geographic segments reuse the income-statement tables (fast, small)
# ── Segment v4 revenue helper ────────────────────────────────────────────────
# Used ONLY when specific geo/biz segment labels are selected (Steps 4/5).
# Accepts slower v4 query because the user explicitly chose specific segments.

@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_segment_revenue_v4(
    ticker_tuple: tuple,
    segment_labels_tuple: tuple,
    year: Optional[int],
    use_geo_axes: bool = False,
) -> Dict[str, float]:
    """Revenue of the selected segments per company, read from the Segments tab's
    own tables (SegmentDataRepository.full_segment_tables), so the screener shows
    exactly the tab's numbers. The sum of the selected members that company has,
    for `year` or, when None, the latest year any of them is filed.
    Returns {ticker: revenue_mm}."""
    from data.business_segment_map import business_verdict, split_business_members

    if not use_geo_axes:
        segment_labels_tuple = tuple(business_verdict(l)[1] or l for l in segment_labels_tuple if l)
    labels = {SegmentDataRepository._member_key(l) for l in segment_labels_tuple if l}
    if not ticker_tuple or not labels:
        return {}
    part = "geo_segments" if use_geo_axes else "business_segments"
    out: Dict[str, float] = {}
    for tk in ticker_tuple:
        try:
            tables = SegmentDataRepository.full_segment_tables(tk, "annual") or {}
        except Exception as exc:
            log_error(f"[SCREENING] segment revenue: {tk} failed — {str(exc)[:160]}")
            continue
        revenues = (tables.get(part) or {}).get("Revenues") or {}
        if not use_geo_axes:
            revenues = split_business_members(revenues)[0]
        chosen = {m: by for m, by in revenues.items()
                  if SegmentDataRepository._member_key(m) in labels}
        years = sorted({y for by in chosen.values() for y, v in by.items() if v is not None})
        pick = year if year is not None else (years[-1] if years else None)
        values = [by.get(pick) for by in chosen.values() if by.get(pick) is not None]
        if values:
            out[tk] = float(sum(values))
    return out

def _fetch_revenue_from_is(ticker_tuple: tuple) -> Dict[str, float]:
    """Return {ticker: latest_annual_total_revenue_mm} from income-statement tables.

    Uses the same fast SEC + YF parallel path as apply_financial_criterion.
    Returns in $mm (raw DB values / DB_SCALE).
    """
    tickers = list(ticker_tuple)
    if not tickers:
        return {}

    companies_map = CompanyRepository.get_companies_map()
    sec_tickers = [t for t in tickers if companies_map.get(t, {}).get("source") == "SEC"]
    yf_tickers  = [t for t in tickers if companies_map.get(t, {}).get("source") == "YFinance"]

    cfg = STATEMENT_CONFIG.get("Income Statement", {})
    results: Dict[str, float] = {}

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {}
            if sec_tickers and cfg.get("sec_table"):
                futures["sec"] = pool.submit(
                    _query_sec_latest, sec_tickers, cfg, "total_revenue",
                    "total_revenue", None, "annual",
                )
            if yf_tickers and cfg.get("yf_table"):
                futures["yf"] = pool.submit(
                    _query_yf_latest, yf_tickers, cfg, "Total Revenue",
                    "Total Revenue", None, "annual",
                )

        for key, fut in futures.items():
            try:
                raw = fut.result()
                for tk, val in raw.items():
                    if val is not None:
                        # DB stores raw dollars; divide by DB_SCALE → $mm
                        results[tk] = float(val) / DB_SCALE
            except Exception as exc:
                log_error(f"[SCREENING] _fetch_revenue_from_is {key} failed: {exc}")
    except Exception as exc:
        log_error(f"[SCREENING] _fetch_revenue_from_is failed: {exc}")

    return results


# ── Precomputed additional-data cache (credit ratings / store counts) ─────────
# The live latest-value queries scan coreiq_filing_metrics_v5 (14.4M rows) and,
# on a cold buffer, the credit-rating fetch took ~12s (the optimizer picks
# idx_v2_source and reads every credit_rating row). That is the buffer-dependent
# slowness behind the screener's "additional data" lag. These values change only
# when a new 10-K lands, so we precompute the latest value per ticker into a tiny
# (~150-row) cache table read in <1ms, refreshed by the same scheduler as the
# segment cache (see refresh_segment_cache_if_stale). Falls back to the live
# query only until the cache is first built.
ADDITIONAL_CACHE_TABLE = "coreiq_screening_additional_cache"
_ADDITIONAL_SOURCE = {"credit_ratings": "credit_rating", "store_counts": "store_count"}


def ensure_additional_cache_table() -> bool:
    try:
        db_manager.execute_insert(
            f"""
            CREATE TABLE IF NOT EXISTS {ADDITIONAL_CACHE_TABLE} (
                data_type     VARCHAR(32) NOT NULL,
                ticker        VARCHAR(32) NOT NULL,
                display_value VARCHAR(64) NOT NULL,
                updated_at    TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP
                    ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (data_type, ticker)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        return True
    except Exception as exc:
        log_error(f"[SCREENING] ensure_additional_cache_table failed: {exc}")
        return False


def _additional_cache_ready(data_type: str) -> bool:
    """True once the precomputed cache holds rows for this data_type (instant probe)."""
    try:
        rows = db_manager.execute_query_readonly(
            f"SELECT 1 FROM {ADDITIONAL_CACHE_TABLE} WHERE data_type = '{data_type}' LIMIT 1"
        )
        return bool(rows)
    except Exception:
        return False


def _read_additional_cache(data_type: str, ticker_tuple: tuple) -> Dict[str, str]:
    """{ticker: display_value} from the precomputed cache for the given tickers."""
    ticker_sql = _build_ticker_in_list(list(ticker_tuple))
    rows = db_manager.execute_query_readonly(
        f"SELECT ticker, display_value FROM {ADDITIONAL_CACHE_TABLE} "
        f"WHERE data_type = '{data_type}' AND ticker IN ({ticker_sql})"
    ) or []
    return {r["ticker"]: r["display_value"] for r in rows}


def _fetch_additional_values_all(data_type: str) -> Dict[str, str]:
    """Latest value per ticker for ALL tickers (no ticker filter) — build-time only."""
    src = _ADDITIONAL_SOURCE.get(data_type)
    if not src:
        return {}
    if data_type == "credit_ratings":
        rows = db_manager.execute_query_readonly(
            f"""
            SELECT fmv.ticker, fmv.value AS v
            FROM coreiq_filing_metrics_v5 fmv
            INNER JOIN (
                SELECT ticker, MAX(report_fiscal_year) AS yr
                FROM coreiq_filing_metrics_v5 WHERE source = '{src}' GROUP BY ticker
            ) ly ON fmv.ticker = ly.ticker AND fmv.report_fiscal_year = ly.yr
            WHERE fmv.source = '{src}'
            """
        ) or []
        seen: set = set()
        out: Dict[str, str] = {}
        for r in rows:
            tk = r["ticker"]
            if tk not in seen and r.get("v"):
                out[tk] = str(r["v"]); seen.add(tk)
        return out
    rows = db_manager.execute_query_readonly(
        f"""
        SELECT fmv.ticker, MAX(fmv.numeric_value) AS v
        FROM coreiq_filing_metrics_v5 fmv
        INNER JOIN (
            SELECT ticker, MAX(report_fiscal_year) AS yr
            FROM coreiq_filing_metrics_v5 WHERE source = '{src}' GROUP BY ticker
        ) ly ON fmv.ticker = ly.ticker AND fmv.report_fiscal_year = ly.yr
        WHERE fmv.source = '{src}' GROUP BY fmv.ticker
        """
    ) or []
    return {r["ticker"]: str(int(r["v"])) for r in rows if r.get("v") is not None}


def build_additional_data_cache() -> dict:
    """Rebuild the precomputed additional-data cache (credit ratings + store counts).
    Per-data_type replace; ~150 rows total, so a single DELETE+INSERT is sub-second."""
    ensure_additional_cache_table()
    counts: Dict[str, int] = {}
    for dt in ("credit_ratings", "store_counts"):
        vals = _fetch_additional_values_all(dt)
        db_manager.execute_delete(
            f"DELETE FROM {ADDITIONAL_CACHE_TABLE} WHERE data_type = '{dt}'"
        )
        items = list(vals.items())
        for off in range(0, len(items), 500):
            block = items[off:off + 500]
            vparts, p = [], {}
            for i, (tk, val) in enumerate(block):
                vparts.append(f"('{dt}', :tk{i}, :val{i})")
                p[f"tk{i}"] = tk
                p[f"val{i}"] = val
            if vparts:
                db_manager.execute_insert(
                    f"INSERT INTO {ADDITIONAL_CACHE_TABLE} (data_type, ticker, display_value) "
                    f"VALUES {', '.join(vparts)} "
                    f"ON DUPLICATE KEY UPDATE display_value = VALUES(display_value)",
                    p,
                )
        counts[dt] = len(vals)
    log_info(f"[SCREENING] build_additional_data_cache: {counts}")
    return counts


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_additional_tickers(ticker_tuple: tuple, source_val: str) -> set:
    """Return tickers that have credit_rating or store_count rows.
    Precomputed cache first (instant); live idx_v2_source fallback until built."""
    data_type = "credit_ratings" if source_val == "credit_rating" else "store_counts"
    try:
        if _additional_cache_ready(data_type):
            return set(_read_additional_cache(data_type, ticker_tuple).keys())
    except Exception:
        pass
    ticker_sql = _build_ticker_in_list(list(ticker_tuple))
    try:
        rows = db_manager.execute_query_readonly(f"""
            SELECT DISTINCT ticker
            FROM coreiq_filing_metrics_v5
            WHERE ticker IN ({ticker_sql})
              AND source = '{source_val}'
        """)
        return {r["ticker"] for r in (rows or [])}
    except Exception as exc:
        log_error(f"[SCREENING] _fetch_additional_tickers failed: {exc}")
        return set()


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_additional_display_values(ticker_tuple: tuple, data_type: str) -> Dict[str, str]:
    """Return {ticker: display_value} for credit ratings or store counts.
    Precomputed cache first (<1ms); the live v5 scan runs only until the cache is
    first built (it was the ~12s cold-buffer credit-rating query in the screener)."""
    try:
        if _additional_cache_ready(data_type):
            return _read_additional_cache(data_type, ticker_tuple)
    except Exception:
        pass
    ticker_sql = _build_ticker_in_list(list(ticker_tuple))
    try:
        if data_type == "credit_ratings":
            rows = db_manager.execute_query_readonly(f"""
                SELECT fmv.ticker, fmv.value AS rating_val
                FROM coreiq_filing_metrics_v5 fmv
                INNER JOIN (
                    SELECT ticker, MAX(report_fiscal_year) AS yr
                    FROM coreiq_filing_metrics_v5
                    WHERE ticker IN ({ticker_sql})
                      AND source = 'credit_rating'
                    GROUP BY ticker
                ) ly ON fmv.ticker = ly.ticker AND fmv.report_fiscal_year = ly.yr
                WHERE fmv.source = 'credit_rating'
                  AND fmv.ticker IN ({ticker_sql})
            """)
            seen: set = set()
            result: Dict[str, str] = {}
            for r in (rows or []):
                tk = r["ticker"]
                if tk not in seen and r.get("rating_val"):
                    result[tk] = str(r["rating_val"])
                    seen.add(tk)
            return result
        else:
            # MAX, not SUM: duplicate rows / overlapping store types at the latest
            # year would double a SUM (AAP FY2023 showed 5,086+5,107=10,193 while
            # that was its newest year). Every ticker currently has one row at its
            # latest year, so MAX == the row value.
            rows = db_manager.execute_query_readonly(f"""
                SELECT fmv.ticker, MAX(fmv.numeric_value) AS store_total
                FROM coreiq_filing_metrics_v5 fmv
                INNER JOIN (
                    SELECT ticker, MAX(report_fiscal_year) AS yr
                    FROM coreiq_filing_metrics_v5
                    WHERE ticker IN ({ticker_sql})
                      AND source = 'store_count'
                    GROUP BY ticker
                ) ly ON fmv.ticker = ly.ticker AND fmv.report_fiscal_year = ly.yr
                WHERE fmv.source = 'store_count'
                  AND fmv.ticker IN ({ticker_sql})
                GROUP BY fmv.ticker
            """)
            return {r["ticker"]: str(int(r["store_total"]))
                    for r in (rows or []) if r.get("store_total") is not None}
    except Exception as exc:
        log_error(f"[SCREENING] _fetch_additional_display_values failed: {exc}")
        return {}


# ── Store counts / credit ratings by fiscal year ─────────────────────────────
# Every year on file, not just the latest: ~1,200 rows in all (0.8s warm, 6s on a
# cold buffer), so they are materialized and the screener reads them from memory.
ADDITIONAL_HISTORY_CACHE = "screening_additional_history_v1"
_ADDITIONAL_HISTORY_SOURCES = [{"table": "coreiq_filing_metrics_v5", "signal": "MAX(id)",
                                "where": "source IN ('store_count', 'credit_rating')"}]


def additional_year_column(display_col: str, year: int) -> str:
    return f"{display_col} [FY {year}]"


def resolve_additional_history(rows: Iterable[Dict]) -> Dict[str, Dict[str, Dict[int, object]]]:
    """{data_type: {ticker: {fiscal_year: value}}} for store counts and credit ratings.

    The year is the fiscal year of the value's own date (period_instant), the
    rule the segment columns use: report_fiscal_year is the filing's label and
    is a year late for 100 of 761 store-count rows (UAA's 2020-12-31 count is
    filed under 2021). Rows without a date keep report_fiscal_year.
    Within a year the newest date wins. Ties keep what the Latest value keeps:
    the larger store count, the first-filed (lowest id) credit rating.
    """
    best: Dict[Tuple[str, str, int], Tuple] = {}
    for row in sorted(rows, key=lambda r: r.get("id") or 0):
        data_type = {"store_count": "store_counts", "credit_rating": "credit_ratings"}.get(row.get("source"))
        day = row.get("period_instant")
        year = SegmentDataRepository._fiscal_year_of(day) if day else row.get("report_fiscal_year")
        if not data_type or not year:
            continue
        if data_type == "store_counts":
            try:
                value = int(float(row["numeric_value"]))
            except (TypeError, ValueError, KeyError):
                continue
            rank = (str(day or ""), value)
        else:
            value = str(row.get("value") or "").strip()
            if not value:
                continue
            rank = (str(day or ""),)
        key = (data_type, row["ticker"], int(year))
        held = best.get(key)
        if held is None or rank > held[0]:
            best[key] = (rank, value)
    out: Dict[str, Dict[str, Dict[int, object]]] = {"store_counts": {}, "credit_ratings": {}}
    for (data_type, ticker, year), (_rank, value) in best.items():
        out[data_type].setdefault(ticker, {})[year] = value
    return out


def _build_additional_history() -> Dict[str, Dict[str, Dict[int, object]]]:
    rows = db_manager.execute_query_readonly(
        "SELECT id, ticker, source, report_fiscal_year, value, numeric_value, period_instant "
        "FROM coreiq_filing_metrics_v5 WHERE source IN ('store_count', 'credit_rating')")
    if not rows:
        # [] is also what a read timeout returns; never materialize it as "no data".
        raise RuntimeError("no store_count / credit_rating rows read")
    return resolve_additional_history(rows)


@st.cache_data(ttl=3600, show_spinner=False)
def get_additional_history() -> Dict[str, Dict[str, Dict[int, object]]]:
    from utils.materialize import materialized_or_build

    return materialized_or_build(ADDITIONAL_HISTORY_CACHE, _build_additional_history,
                                 _ADDITIONAL_HISTORY_SOURCES,
                                 clear=lambda: get_additional_history.clear()) or {}


def additional_data_years(data_type: str) -> List[int]:
    """Fiscal years that have a value for this data type, newest first."""
    years = {y for by_year in get_additional_history().get(data_type, {}).values() for y in by_year}
    return sorted(years, reverse=True)


def _apply_additional_years(
    criterion: Dict,
    working_df: pd.DataFrame,
    rows_in: int,
    t_start: float,
) -> Tuple[pd.DataFrame, Dict]:
    """One column per chosen fiscal year; only companies with a value in at least
    one of them come back (Additional Data shows available data only)."""
    data_type = criterion.get("data_type", "credit_ratings")
    years = sorted({int(y) for y in (criterion.get("year_range") or [criterion["year"]])})
    by_ticker = get_additional_history().get(data_type, {})
    display_col = criterion.get("display_col") or "Value"
    out = working_df[working_df["ticker"].isin(
        [t for t, held in by_ticker.items() if any(y in held for y in years)])].copy()
    col_names = [additional_year_column(display_col, y) for y in years]
    for year, col in zip(years, col_names):
        out[col] = out["ticker"].map(lambda t, _y=year: by_ticker.get(t, {}).get(_y))
    criterion["year_cols"] = col_names
    elapsed = (time.perf_counter() - t_start) * 1000
    log_timing("SCREENING_ADDITIONAL_BY_YEAR", elapsed,
               f"data_type={data_type} years={years} rows_in={rows_in} with_data={len(out)}")
    return out.reset_index(drop=True), {
        "type": "additional", "data_type": data_type, "year_cols": col_names,
        "rows_in": rows_in, "rows_out": len(out), "with_data": len(out), "elapsed_ms": elapsed,
    }


# ── Store counts by geographic location ──────────────────────────────────────
# The per-location counts are the XBRL store facts filers tag on a geographic
# axis (us-gaap:NumberOfStores … by srt:StatementGeographicalAxis = country:CA,
# stpr:TX, or a custom member such as "Other International"). Reading them costs
# ~3s per ticker — `concept` has no index, so the only way in is the ticker
# index — so they are materialized once and the screener reads them from disk.
# v2 adds the per-year counts ("years").
STORE_LOCATIONS_CACHE = "screening_store_locations_v2"
# Signal: the store_count rows are rewritten whenever the store pipeline
# re-ingests a 10-K, the same event that brings new geographic store facts.
_STORE_LOCATION_SOURCES = [{"table": "coreiq_filing_metrics_v5", "signal": "MAX(id)",
                            "where": "source = 'store_count'"}]


def store_location_name(member: str, member_label: str) -> str:
    """The location a geographic store fact counts, named the way the
    Geographical Segments filter names it.

    `country:XX` is an ISO code, so the filer's spelling of it ("Canadian
    Operations", "FRANCE") is irrelevant. Every other member is the filer's label
    run through the business workbook (geo_label_map.json); a label the workbook
    does not name is kept exactly as filed, never guessed at.
    """
    from data.segment_aliases import ISO2_COUNTRY_NAMES, canonicalize_geo_label

    member = (member or "").strip()
    label = " ".join(str(member_label or "").split())
    if member.lower().startswith("country:"):
        country = ISO2_COUNTRY_NAMES.get(member.split(":", 1)[1].upper())
        if country:
            return canonicalize_geo_label(country)
    return canonicalize_geo_label(label or member)


def resolve_store_locations(rows: Iterable[Dict]) -> Dict[str, Dict[str, Dict]]:
    """{ticker: {location: {"count", "as_of", "years": {fiscal_year: count}}}} —
    each location's latest figure plus its figure for every fiscal year.

    Two facts for one location on one date are the same fleet counted twice (a
    whole and a slice of it, or one qname under two labels), so the larger one
    stands, as in store_count_sources.xbrl_by_year. Across dates the newest wins,
    overall and within a fiscal year (the year of the count's own date: a 10-K
    repeats last year's count as a comparative). Locations are never added
    together: a country and its states are both kept as reported.
    """
    from data.store_count_extractor import MAX_PLAUSIBLE_COUNT
    from data.store_count_sources import COUNTRY_AXIS

    best: Dict[Tuple[str, str], Dict] = {}
    for row in rows:
        axis = str(row.get("full_dimension_label") or row.get("dimension") or "")
        if not COUNTRY_AXIS.search(axis):
            continue
        try:
            count = int(float(row["numeric_value"]))
        except (TypeError, ValueError, KeyError):
            continue
        if not 0 < count <= MAX_PLAUSIBLE_COUNT:
            continue
        as_of = str(row.get("period_instant") or row.get("period_end") or "")[:10]
        if not as_of:
            continue
        location = store_location_name(row.get("member"), row.get("dimension_member_label"))
        if not location:
            continue
        year = SegmentDataRepository._fiscal_year_of(date.fromisoformat(as_of))
        for key in ((row["ticker"], location, None), (row["ticker"], location, year)):
            held = best.get(key)
            if held is None or as_of > held["as_of"] or (as_of == held["as_of"] and count > held["count"]):
                best[key] = {"count": count, "as_of": as_of}
    out: Dict[str, Dict[str, Dict]] = {}
    for (ticker, location, year), value in sorted(best.items(), key=lambda kv: kv[0][2] is not None):
        if year is None:
            out.setdefault(ticker, {})[location] = {**value, "years": {}}
        else:
            out[ticker][location]["years"][year] = value["count"]
    return out


def _build_store_locations() -> Dict[str, Dict[str, Dict]]:
    """Sweep every store-count ticker's geographic store facts (build-time only).

    Read on a RAISING connection: execute_query_readonly turns a 120s timeout
    into an empty list, and an empty list here is indistinguishable from "this
    company tags no locations" — a batched first draft lost 100 of 146 tickers
    exactly that way. One ticker per query keeps each read to a few seconds.
    """
    from sqlalchemy import text as sql_text
    from data.store_count_extractor import XBRL_CONCEPTS

    tickers = [r["ticker"] for r in db_manager.execute_query_readonly(
        "SELECT DISTINCT ticker FROM coreiq_filing_metrics_v5 WHERE source = 'store_count'") or []]
    if not tickers:
        raise RuntimeError("no store_count tickers — refusing to materialize an empty store-location cache")
    concepts = ", ".join(f"'{c}'" for c in XBRL_CONCEPTS)
    query = sql_text(f"""
        SELECT ticker, member, dimension, dimension_member_label, full_dimension_label,
               numeric_value, period_instant, period_end
        FROM coreiq_filing_metrics_v5 FORCE INDEX (idx_v5_ticker_dim_doctype)
        WHERE ticker = :ticker AND is_dimensioned = 1 AND doc_type = '10-K'
          AND concept IN ({concepts}) AND numeric_value IS NOT NULL
    """)
    db_manager.connect()

    def fetch(ticker):
        with db_manager._read_engine.connect() as conn:
            return [dict(r) for r in conn.execute(query, {"ticker": ticker}).mappings()]

    t_start = time.perf_counter()
    rows: List[Dict] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for part in pool.map(fetch, tickers):
            rows.extend(part)
    result = resolve_store_locations(rows)
    log_timing("SCREENING_STORE_LOCATIONS_BUILD", (time.perf_counter() - t_start) * 1000,
               f"tickers={len(tickers)} facts={len(rows)} with_locations={len(result)}")
    return result


class StoreLocationsPending(RuntimeError):
    """The store-location cache is still being built for the first time."""


_store_locations_started = False


@st.cache_data(ttl=3600, show_spinner=False)
def get_store_locations() -> Dict[str, Dict[str, Dict]]:
    """The materialized per-ticker store locations; {} until the first build lands.

    Never builds on a request: with nothing on disk the build (minutes) is
    started in the background and the caller is told there is nothing yet.
    """
    from utils.materialize import materialized_or_build, on_disk, storing

    def build():
        return materialized_or_build(STORE_LOCATIONS_CACHE, _build_store_locations,
                                     _STORE_LOCATION_SOURCES,
                                     clear=lambda: get_store_locations.clear())

    def build_in_background():
        # A daemon thread dies silently; these lines are the only trace of it.
        log_warning("[SCREENING] store-locations first build started")
        try:
            build()
            get_store_locations.clear()
            log_warning("[SCREENING] store-locations first build written")
        except Exception as exc:
            log_error(f"[SCREENING] store-locations first build failed: {exc!r}")

    global _store_locations_started
    if storing() and not on_disk(STORE_LOCATIONS_CACHE):
        if not _store_locations_started:
            import threading
            _store_locations_started = True
            threading.Thread(target=build_in_background, name="store-locations-build",
                             daemon=True).start()
        raise StoreLocationsPending()
    return build() or {}


def store_location_options() -> List[Tuple[str, int]]:
    """[(location, companies reporting it)], most-reported first."""
    counts: Dict[str, int] = {}
    for locations in get_store_locations().values():
        for name in locations:
            counts[name] = counts.get(name, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def store_location_column(location: str) -> str:
    return f"Store Count — {location}"


def _apply_store_counts_by_location(
    criterion: Dict,
    working_df: pd.DataFrame,
    rows_in: int,
    t_start: float,
) -> Tuple[pd.DataFrame, Dict]:
    """One column per chosen location, plus the as-of date(s) they come from.

    Only companies that report at least one chosen location come back; the
    pipeline drops the rest (Additional Data shows available data only).
    """
    locations = list(criterion.get("locations") or [])
    by_ticker = get_store_locations()
    years = sorted({int(y) for y in (criterion.get("year_range")
                                     or ([criterion["year"]] if str(criterion.get("year", "")).isdigit() else []))})

    def count(ticker, location, year=None):
        held = by_ticker.get(ticker, {}).get(location) or {}
        return held.get("count") if year is None else held.get("years", {}).get(year)

    if years:
        # One column per location per fiscal year; the year is in the heading.
        cells = [(l, y, additional_year_column(store_location_column(l), y))
                 for l in locations for y in years]
    else:
        cells = [(l, None, store_location_column(l)) for l in locations]
    out = working_df[working_df["ticker"].isin(
        [t for t in by_ticker if any(count(t, l, y) is not None for l, y, _c in cells)])].copy()
    col_names = [col for _l, _y, col in cells]
    for location, year, col in cells:
        out[col] = out["ticker"].map(lambda t, _l=location, _y=year: count(t, _l, _y))
    if not years:
        out["Store Count As Of"] = out["ticker"].map(lambda t: ", ".join(sorted({
            held["as_of"] for l, held in by_ticker.get(t, {}).items() if l in locations})))
    criterion["location_cols"] = col_names
    elapsed = (time.perf_counter() - t_start) * 1000
    log_timing("SCREENING_STORE_COUNT_BY_LOCATION", elapsed,
               f"locations={len(locations)} years={years} rows_in={rows_in} with_data={len(out)}")
    return out.reset_index(drop=True), {
        "type": "additional", "data_type": "store_counts", "location_cols": col_names,
        "rows_in": rows_in, "rows_out": len(out), "with_data": len(out), "elapsed_ms": elapsed,
    }


# ── Criterion functions ──────────────────────────────────────────────────────

def apply_biz_segments_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Add business segment revenue column to working_df. N/A for companies without data.

    Does NOT filter companies — all companies stay in working_df.
    Only filters when filter_enabled=True AND the company HAS data that fails the condition.
    Fast path (IS tables): when no specific segments selected.
    Slow path (v4):        when specific segment labels are selected.
    """
    t_start = time.perf_counter()
    rows_in = len(working_df)

    display_col    = criterion.get("display_col")
    filter_enabled = criterion.get("filter_enabled", False)
    operator       = criterion.get("operator", "Greater Than")
    value1         = float(criterion.get("value1", 0) or 0)
    value2         = float(criterion.get("value2", 0) or 0)
    segments       = criterion.get("segments", [])
    year_str       = criterion.get("year", "Latest")
    year           = None if (not year_str or year_str == "Latest") else int(year_str)

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return working_df.copy(), {"type": "biz_segments", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0}

    ticker_tuple = tuple(sorted(tickers))

    if segments:
        seg_tuple     = tuple(sorted(segments))
        metric_values = _fetch_segment_revenue_v4(ticker_tuple, seg_tuple, year, use_geo_axes=False)
        # Fall back to IS tables if v4 timed out (empty result for large working sets)
        if not metric_values:
            metric_values = _fetch_revenue_from_is(ticker_tuple)
    else:
        metric_values = _fetch_revenue_from_is(ticker_tuple)

    # Keep ALL companies (N/A for those without data); only filter if condition fails on existing data
    result = working_df.copy()

    if filter_enabled and metric_values:
        keep = []
        for _, row in result.iterrows():
            tk = row["ticker"]
            if tk in metric_values:
                keep.append(_apply_operator(metric_values[tk], operator, value1, value2))
            else:
                keep.append(True)  # no data → keep (show N/A)
        result = result[keep].reset_index(drop=True)

    if display_col:
        result[display_col] = result["ticker"].map(
            lambda tk: round(metric_values[tk], 2) if tk in metric_values else None
        )

    elapsed = (time.perf_counter() - t_start) * 1000
    return result.reset_index(drop=True), {
        "type": "biz_segments", "metric": "Revenues", "segments": segments,
        "rows_in": rows_in, "rows_out": len(result), "elapsed_ms": elapsed,
    }


def apply_geo_segments_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Add geographic segment revenue column to working_df. N/A for companies without data.

    Does NOT filter companies — all companies stay in working_df.
    Only filters when filter_enabled=True AND the company HAS data that fails the condition.
    Fast path (IS tables): when no specific countries selected.
    Slow path (v4):        when specific country/region labels are selected.
    """
    t_start = time.perf_counter()
    rows_in = len(working_df)

    display_col    = criterion.get("display_col")
    filter_enabled = criterion.get("filter_enabled", False)
    operator       = criterion.get("operator", "Greater Than")
    value1         = float(criterion.get("value1", 0) or 0)
    value2         = float(criterion.get("value2", 0) or 0)
    countries      = criterion.get("countries", [])
    year_str       = criterion.get("year", "Latest")
    year           = None if (not year_str or year_str == "Latest") else int(year_str)

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return working_df.copy(), {"type": "geo_segments", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0}

    ticker_tuple = tuple(sorted(tickers))

    if countries:
        seg_tuple     = tuple(sorted(countries))
        metric_values = _fetch_segment_revenue_v4(ticker_tuple, seg_tuple, year, use_geo_axes=True)
        # Fall back to IS tables if v4 timed out (empty result for large working sets)
        if not metric_values:
            metric_values = _fetch_revenue_from_is(ticker_tuple)
    else:
        metric_values = _fetch_revenue_from_is(ticker_tuple)

    # Keep ALL companies (N/A for those without data); only filter if condition fails on existing data
    result = working_df.copy()

    if filter_enabled and metric_values:
        keep = []
        for _, row in result.iterrows():
            tk = row["ticker"]
            if tk in metric_values:
                keep.append(_apply_operator(metric_values[tk], operator, value1, value2))
            else:
                keep.append(True)  # no data → keep (show N/A)
        result = result[keep].reset_index(drop=True)

    if display_col:
        result[display_col] = result["ticker"].map(
            lambda tk: round(metric_values[tk], 2) if tk in metric_values else None
        )

    elapsed = (time.perf_counter() - t_start) * 1000
    return result.reset_index(drop=True), {
        "type": "geo_segments", "metric": "Revenues", "countries": countries,
        "rows_in": rows_in, "rows_out": len(result), "elapsed_ms": elapsed,
    }


@st.cache_data(ttl=21600, show_spinner=False)
def _fetch_store_counts_by_category(ticker_tuple: tuple) -> Dict[str, Dict[str, float]]:
    """{ticker: {category: count}} using each (ticker, category)'s latest year.

    The store-count rows in coreiq_filing_metrics_v5 carry the category in
    `dimension` — stores, locations, restaurants, dealerships, warehouses,
    supermarkets, clubs, branches… 18 distinct values on STG. A company
    normally reports one or two of them.
    """
    if not ticker_tuple:
        return {}
    ticker_sql = _build_ticker_in_list(list(ticker_tuple))
    try:
        rows = db_manager.execute_query_readonly(f"""
            SELECT fmv.ticker, fmv.dimension, fmv.numeric_value
            FROM coreiq_filing_metrics_v5 fmv
            INNER JOIN (
                SELECT ticker, dimension, MAX(report_fiscal_year) AS yr
                FROM coreiq_filing_metrics_v5
                WHERE ticker IN ({ticker_sql}) AND source = 'store_count'
                GROUP BY ticker, dimension
            ) ly
              ON fmv.ticker = ly.ticker
             AND fmv.dimension = ly.dimension
             AND fmv.report_fiscal_year = ly.yr
            WHERE fmv.source = 'store_count'
              AND fmv.ticker IN ({ticker_sql})
              AND fmv.numeric_value IS NOT NULL
        """)
    except Exception as exc:
        log_error(f"[SCREENING] store-count-by-category fetch failed: {exc}")
        return {}
    out: Dict[str, Dict[str, float]] = {}
    for r in rows or []:
        dim = (r.get("dimension") or "").strip()
        if not dim:
            continue
        try:
            val = float(r["numeric_value"])
        except (TypeError, ValueError, KeyError):
            continue
        # Several filings in one year -> keep the largest (a partial extraction
        # reads low; the consolidated figure is the one worth showing).
        bucket = out.setdefault(r["ticker"], {})
        bucket[dim] = max(val, bucket.get(dim, 0.0))
    return out


def _apply_store_counts_by_category(
    criterion: Dict,
    working_df: pd.DataFrame,
    rows_in: int,
    t_start: float,
) -> Tuple[pd.DataFrame, Dict]:
    """One display-only column per store category present in the result set."""
    tickers = tuple(sorted(working_df["ticker"].values))
    by_ticker = _fetch_store_counts_by_category(tickers)

    # Order by how many in-scope companies report the category, not
    # alphabetically: 'stores' (88 tickers) and 'locations' (44) belong at the
    # left, 'venues' and 'homes' (1 each) at the far right. Alphabetical put
    # Branches first and Stores fourteenth, so the grid opened on empty columns.
    counts: Dict[str, int] = {}
    for v in by_ticker.values():
        for c in v:
            counts[c] = counts.get(c, 0) + 1
    categories = sorted(counts, key=lambda c: (-counts[c], c))
    out = working_df.copy()
    col_names: List[str] = []
    for cat in categories:
        col = f"Store Count — {cat.title()}"
        out[col] = out["ticker"].map(
            lambda t, _c=cat: by_ticker.get(t, {}).get(_c))
        col_names.append(col)

    criterion["category_cols"] = col_names
    with_data = int(out[col_names].notna().any(axis=1).sum()) if col_names else 0
    elapsed = (time.perf_counter() - t_start) * 1000
    log_timing("SCREENING_STORE_COUNT_BY_CATEGORY", elapsed,
               f"tickers={len(tickers)} categories={len(categories)} with_data={with_data}")
    return out, {
        "type": "additional", "data_type": "store_counts_by_category",
        "category_cols": col_names, "categories": categories,
        "rows_in": rows_in, "rows_out": len(out),
        "with_data": with_data, "elapsed_ms": elapsed,
    }


def apply_additional_criterion(
    criterion: Dict,
    working_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, Dict]:
    """Filter working_df to companies with Additional Data. Uses cached helpers."""
    t_start = time.perf_counter()
    rows_in = len(working_df)

    data_type   = criterion.get("data_type", "credit_ratings")
    display_col = criterion.get("display_col")

    if data_type == "store_counts_by_category":
        if working_df.empty:
            return working_df.copy(), {"type": "additional", "rows_in": 0,
                                       "rows_out": 0, "elapsed_ms": 0}
        return _apply_store_counts_by_category(criterion, working_df, rows_in, t_start)
    if data_type == "store_counts" and criterion.get("locations"):
        return _apply_store_counts_by_location(criterion, working_df, rows_in, t_start)
    if criterion.get("year_range") or str(criterion.get("year", "")).isdigit():
        return _apply_additional_years(criterion, working_df, rows_in, t_start)

    tickers = list(working_df["ticker"].values)
    if not tickers:
        return working_df.copy(), {"type": "additional", "rows_in": 0, "rows_out": 0, "elapsed_ms": 0}

    ticker_tuple = tuple(sorted(tickers))
    source_val   = "credit_rating" if data_type == "credit_ratings" else "store_count"

    matched_tickers = _fetch_additional_tickers(ticker_tuple, source_val)

    if not matched_tickers:
        elapsed = (time.perf_counter() - t_start) * 1000
        return working_df.iloc[0:0].copy(), {
            "type": "additional", "rows_in": rows_in, "rows_out": 0, "elapsed_ms": elapsed
        }

    filtered = working_df[working_df["ticker"].isin(matched_tickers)].copy()

    if display_col:
        seg_tuple      = tuple(sorted(matched_tickers))
        display_values = _fetch_additional_display_values(seg_tuple, data_type)
        filtered[display_col] = filtered["ticker"].map(lambda tk: display_values.get(tk))

    elapsed = (time.perf_counter() - t_start) * 1000
    return filtered.reset_index(drop=True), {
        "type": "additional", "data_type": data_type,
        "rows_in": rows_in, "rows_out": len(filtered), "elapsed_ms": elapsed,
    }


def build_biz_segments_summary(metric: str, filter_enabled: bool, operator: str = "", value1: float = 0, value2: float = 0) -> str:
    """Build human-readable summary for a business segments criterion."""
    if not filter_enabled:
        return f"Business Segments: Has {metric} data"
    v1_fmt = f"{value1:,.0f}"
    if operator == "Between":
        v2_fmt = f"{value2:,.0f}"
        return f"Business Segments: {metric} between ${v1_fmt}mm – ${v2_fmt}mm"
    op_map = {"Greater Than": ">", "Less Than": "<", "Equals": "=",
              "Greater Than or Equal To": "≥", "Less Than or Equal To": "≤"}
    op_sym = op_map.get(operator, operator)
    return f"Business Segments: {metric} {op_sym} ${v1_fmt}mm"


def build_geo_segments_summary(metric: str, filter_enabled: bool, operator: str = "", value1: float = 0, value2: float = 0) -> str:
    """Build human-readable summary for a geographic segments criterion."""
    if not filter_enabled:
        return f"Geographic Segments: Has {metric} data"
    v1_fmt = f"{value1:,.0f}"
    if operator == "Between":
        v2_fmt = f"{value2:,.0f}"
        return f"Geographic Segments: {metric} between ${v1_fmt}mm – ${v2_fmt}mm"
    op_map = {"Greater Than": ">", "Less Than": "<", "Equals": "=",
              "Greater Than or Equal To": "≥", "Less Than or Equal To": "≤"}
    op_sym = op_map.get(operator, operator)
    return f"Geographic Segments: {metric} {op_sym} ${v1_fmt}mm"


def build_additional_summary(data_type: str) -> str:
    """Build human-readable summary for an additional data criterion."""
    labels = {"credit_ratings": "Credit Ratings", "store_counts": "Store Counts"}
    return f"Additional Data: {labels.get(data_type, data_type)}"


# =============================================================================
# PROGRESSIVE PIPELINE
# =============================================================================

def _apply_generic_year_range(
    criterion: Dict,
    working_df: pd.DataFrame,
    single_year_fn,
) -> Tuple[pd.DataFrame, Dict]:
    """One column per fiscal year, by replaying a statement's own single-year applier.

    Display-only, exactly like trailing quarters and the Income-Statement year
    range: no operator/threshold is applied, and a company missing a year shows
    N/A rather than dropping out.

    Key Stats, Ratios, Estimates and Forecasting each read a different table through
    their own applier, so the Income-Statement year-range path
    (``_apply_year_range_criterion``) cannot serve them — it is wired to
    ``sec_col`` / ``yf_item``. Replaying the per-year applier keeps one source of
    truth per statement and costs one query per year.
    """
    t_total = time.perf_counter()
    rows_in = len(working_df)
    years = sorted({int(y) for y in (criterion.get("year_range") or [])})
    mi = criterion.get("metric_info") or {}
    label = mi.get("label") or criterion.get("display_col") or "Value"
    unit = mi.get("unit") or ""
    stmt = criterion.get("statement")

    def _col_for(y: int) -> str:
        return f"{label} ({unit}) [FY {y}]" if unit else f"{label} [FY {y}]"

    def _one_year(y: int):
        per_year = {
            **criterion,
            "year": y,
            "display_col": _col_for(y),
            # Display-only: never let a per-year call filter the universe.
            "annotate_only": True,
        }
        per_year.pop("year_range", None)
        return single_year_fn(per_year, working_df)

    # The years are independent queries, so run them together. Serially, a
    # 3-year Ratios range took 12.0s on STG — the tabular path spends ~3.2s per
    # ticker-fetch pass and paid it once per year. One pass per year in parallel
    # brings it back to roughly the cost of a single year.
    out = working_df.copy()
    col_names: List[str] = []
    results: Dict[int, pd.DataFrame] = {}
    if years:
        with ThreadPoolExecutor(max_workers=min(len(years), 6)) as pool:
            futures = {pool.submit(_one_year, y): y for y in years}
            for fut in as_completed(futures):
                y = futures[fut]
                try:
                    results[y] = fut.result()[0]
                except Exception as exc:
                    log_error(f"[SCREENING] {stmt} year-range FY{y} failed: {exc}")

    for y in years:                      # keep chronological column order
        col = _col_for(y)
        res = results.get(y)
        if res is not None and col in res.columns:
            out[col] = out["ticker"].map(dict(zip(res["ticker"], res[col])))
            col_names.append(col)

    criterion["year_cols"] = col_names
    with_data = int(out[col_names].notna().any(axis=1).sum()) if col_names else 0
    ms_total = (time.perf_counter() - t_total) * 1000
    log_timing("SCREENING_GENERIC_YEAR_RANGE_TOTAL", ms_total,
               f"stmt={stmt} metric={label} years={years} cols={len(col_names)} "
               f"with_data={with_data}")
    return out, {
        "type": "financial", "statement": stmt, "metric": label,
        "period_type": "FY", "year_range": years, "year_cols": col_names,
        "rows_in": rows_in, "rows_out": len(out),
        "with_data": with_data, "elapsed_ms": ms_total,
    }


def recompute_working_set(
    active_criteria: List[Dict],
    criterion_cache: Optional[Dict] = None,
    allowed_tickers: Optional[set] = None,
    allowed_members: Optional[set] = None,
    keydev_details: bool = True,
    all_companies: bool = False,
) -> Tuple[pd.DataFrame, List[Dict]]:
    """Re-apply all criteria in order from the base universe.

    Always starts from scratch to guarantee correctness when criteria
    are added, removed, or edited mid-stack.

    Args:
        active_criteria:  Current ordered list of criterion dicts.
        criterion_cache:  Optional mutable dict (from session state) used to
            cache per-criterion results.  Key = (_criterion_fingerprint, frozenset
            of input tickers).  Pass the same dict across calls so cache hits
            accumulate across reruns — saves all DB round-trips for unchanged
            criteria at unchanged positions.
        allowed_tickers:  Optional set of tickers to restrict the base universe
            (used by the Watchlist feature).  When provided only companies whose
            ticker is in this set are considered.  None means full universe.
    """
    t_pipeline = time.perf_counter()

    # ── Load base universe ──
    t_base = time.perf_counter()
    working_df  = get_all_companies_universe() if all_companies else get_base_company_universe()
    ms_base = (time.perf_counter() - t_base) * 1000
    log_timing("SCREENING_BASE_UNIVERSE_LOAD", ms_base,
               f"rows={len(working_df)} all_companies={all_companies}")

    # ── Watchlist filter (applied before any criteria) ──
    # Prefer composite (ticker, company_name) membership — ticker alone wrongly
    # over-includes a shared-ticker sibling (TSCO=Tractor Supply/Tesco) that is
    # not actually in the watchlist, and collapses the company count.
    if allowed_members is not None:
        before_wl = len(working_df)
        working_df = filter_universe_to_members(working_df, allowed_members)
        log_info(f"[TIMING] SCREENING_WATCHLIST_FILTER | "
                 f"before={before_wl} after={len(working_df)} "
                 f"watchlist_members={len(allowed_members)}")
    elif allowed_tickers is not None:
        before_wl = len(working_df)
        working_df = working_df[working_df["ticker"].isin(allowed_tickers)].reset_index(drop=True)
        log_info(f"[TIMING] SCREENING_WATCHLIST_FILTER | "
                 f"before={before_wl} after={len(working_df)} "
                 f"watchlist_size={len(allowed_tickers)}")

    debug_trace: List[Dict] = []
    log_info(f"[TIMING] SCREENING_PIPELINE_START | criteria={len(active_criteria)} "
             f"base_universe={len(working_df)}"
             f"{' watchlist_filter=' + str(len(allowed_tickers)) if allowed_tickers else ''}")

    # NON-FILTERING MODE: criteria never drop companies. The full universe
    # (`full_df`, 253 companies) is preserved; each criterion is run against it
    # and the value column(s) it produces are left-merged back so companies
    # without data simply show N/A. The "matched" count always equals the
    # universe size; each criterion's trace records how many had actual data.
    full_df = working_df.copy()

    def _run_criterion(crit, ctype_, src_df):
        """Dispatch a single criterion against src_df (full universe)."""
        if ctype_ == "industry":
            return apply_industry_criterion(crit.get("industries", []), src_df)
        if ctype_ == "geography":
            return apply_geography_criterion(crit.get("countries", []), src_df)
        if ctype_ == "financial":
            stmt_name = crit.get("statement")
            if stmt_name in SEGMENT_STATEMENT_TYPES:
                if stmt_name == "Business Segments":
                    return apply_business_segments_statement_criterion(crit, src_df)
                if stmt_name == "Geographical Segments":
                    return apply_geographical_segments_statement_criterion(crit, src_df)
                return apply_segment_statement_criterion(crit, src_df)
            if stmt_name in TABULAR_MARKET_DATA_STMTS:
                if crit.get("year_range"):
                    _fn = (apply_key_stats_criterion if stmt_name == "Key Stats"
                           else apply_ratios_criterion if stmt_name == "Ratios"
                           else apply_tabular_market_data_criterion)
                    return _apply_generic_year_range(crit, src_df, _fn)
                if stmt_name == "Key Stats":
                    return apply_key_stats_criterion(crit, src_df)
                if stmt_name == "Ratios":
                    return apply_ratios_criterion(crit, src_df)
                return apply_tabular_market_data_criterion(crit, src_df)
            if stmt_name == "Estimates":
                if crit.get("year_range"):
                    return _apply_generic_year_range(
                        crit, src_df, apply_estimates_criterion)
                return apply_estimates_criterion(crit, src_df)
            if stmt_name == "Forecasting":
                if crit.get("year_range"):
                    return _apply_generic_year_range(
                        crit, src_df, apply_forecast_criterion)
                return apply_forecast_criterion(crit, src_df)
            return apply_financial_criterion(crit, src_df)
        if ctype_ == "keydevs":
            # all_companies means src_df already IS every event ticker, so the
            # IN list would name all 4,327 — drop it (see _keydev_ticker_clause).
            return apply_keydevs_criterion(crit, src_df,
                                           detail_column=keydev_details,
                                           all_tickers=all_companies)
        if ctype_ == "biz_segments":
            return apply_biz_segments_criterion(crit, src_df)
        if ctype_ == "geo_segments":
            return apply_geo_segments_criterion(crit, src_df)
        if ctype_ == "additional":
            return apply_additional_criterion(crit, src_df)
        if ctype_ == "people":
            # People Attributes filters PEOPLE rows, not companies. The company
            # pipeline must leave the universe untouched — the People results
            # renderer applies it to the people frame in pandas. Declared
            # explicitly (rather than relying on the fallthrough) so the debug
            # trace reports a deliberate no-op instead of an unknown type.
            return src_df, {"type": "people", "non_company_filter": True}
        return src_df, {}

    for i, criterion in enumerate(active_criteria):
        ctype  = criterion.get("type", "?")
        t_crit = time.perf_counter()

        # Criterion-level cache, keyed on criterion + THE INPUT IT ACTUALLY SEES.
        #
        # The input is `full_df`, and `full_df` NARROWS below as each filtering
        # criterion (industry / geography) is applied — so a criterion's result
        # depends on which filters ran before it. Keying on the constant
        # `universe_tickers` could not tell those cases apart, and served a result
        # computed under a filter that had since been removed:
        #   add Key Devs -> Industry=Healthcare -> Geography=US   (8 companies)
        #   remove Industry                                       (should widen to 396)
        # still reported "Country of Incorporation: United States — 8 companies matched",
        # because Geography's 8-row result was cached under the same key. Every
        # downstream count and the whole results grid inherited that stale narrowing.
        #
        # Keying on the tickers of the frame the criterion is about to run against
        # makes the key change exactly when the upstream filters change, and stay
        # identical when they do not — so the cache still hits on repeat renders.
        cache_key = None
        result_df = None
        dbg = None
        if criterion_cache is not None:
            # keydev_details is part of the key: the same criterion yields a
            # different SHAPE in Key Devs mode (membership only, no detail column),
            # and a mode switch must never serve the wrong one from cache.
            cache_key = (_criterion_fingerprint(criterion),
                         frozenset(full_df["ticker"].values),
                         keydev_details if ctype == "keydevs" else None)
            if cache_key in criterion_cache:
                result_df, cached_dbg = criterion_cache[cache_key]
                dbg = dict(cached_dbg)
                dbg["cache_hit"] = True

        # Annotate-only for financial / key-dev / segment criteria; industry and
        # geography additionally narrow the universe (see FILTERING_CRITERION_TYPES).
        if result_df is None:
            run_src = full_df.copy()
            # SAFETY NET — a single malformed/failing criterion must NEVER break
            # the whole screen. On any error, degrade that criterion to a no-op:
            # the universe is preserved and its column simply shows N/A, exactly
            # like missing data. This is the centralized "never breaks" guarantee.
            try:
                result_df, dbg = _run_criterion(criterion, ctype, run_src)
            except Exception as crit_exc:
                log_error(
                    f"[SCREENING] criterion idx={i} type={ctype} "
                    f"stmt={criterion.get('statement')} failed; degrading to N/A: {crit_exc}"
                )
                result_df = run_src
                dbg = {"type": ctype, "error": str(crit_exc), "degraded": True}
            if criterion_cache is not None and cache_key is not None:
                # don't cache transient errors — only cache real results
                if not dbg.get("degraded"):
                    criterion_cache[cache_key] = (result_df.copy(), dict(dbg))

        # Stamp derived columns the UI needs from the stats, on cache hits AND
        # fresh runs: the segment wrappers hand the service a copy of the
        # criterion, so a stamp made there never reaches this dict.
        if dbg.get("quarter_cols"):
            criterion["quarter_cols"] = dbg["quarter_cols"]
        if dbg.get("year_cols"):
            criterion["year_cols"] = dbg["year_cols"]
        if dbg.get("location_cols"):
            criterion["location_cols"] = dbg["location_cols"]

        # Merge NEW value columns onto the full universe; missing → NaN (N/A)
        with_data = 0
        new_cols = [c for c in result_df.columns
                    if c not in full_df.columns and c != "ticker"]
        if new_cols and "ticker" in result_df.columns:
            merge_src = result_df[["ticker"] + new_cols].drop_duplicates(subset=["ticker"])
            full_df = full_df.merge(merge_src, on="ticker", how="left")
            primary = criterion.get("display_col")
            # Industry/geography default annotation column names
            if not primary:
                primary = {"industry": "Industry", "geography": "Country of Incorporation"}.get(ctype)
            if primary and primary in full_df.columns:
                with_data = int(full_df[primary].notna().sum())
            # Trailing-quarters: display_col is a friendly label (not a data
            # column). Count companies with any quarter value instead.
            elif criterion.get("quarter_cols"):
                q_cols = [c for c in criterion["quarter_cols"] if c in full_df.columns]
                if q_cols:
                    with_data = int(full_df[q_cols].notna().any(axis=1).sum())
            # Year-range: count companies with any year value (display-only columns).
            elif criterion.get("year_cols"):
                y_cols = [c for c in criterion["year_cols"] if c in full_df.columns]
                if y_cols:
                    with_data = int(full_df[y_cols].notna().any(axis=1).sum())

        # Segments / Additional Data: only companies with a value stay. A failed
        # criterion (degraded) keeps the universe rather than emptying the grid.
        if shows_available_data_only(criterion) and not (dbg or {}).get("degraded"):
            data_cols = [c for c in new_cols if c in full_df.columns]
            if not data_cols and criterion.get("display_col") in full_df.columns:
                data_cols = [criterion["display_col"]]
            if data_cols:
                full_df = full_df[full_df[data_cols].notna().any(axis=1)].reset_index(drop=True)
            else:
                full_df = full_df.iloc[0:0].copy()
            with_data = len(full_df)

        # Industry / Geography NARROW the universe. Merging their column onto the
        # untouched 431-company universe and calling it done is why picking
        # "Coffee & Beverage" still reported "431 companies matched" and listed
        # every other company. Identity is (ticker, company_name), never ticker
        # alone — TSCO is Tractor Supply AND Tesco.
        if ctype in FILTERING_CRITERION_TYPES:
            if result_df is None or result_df.empty or "ticker" not in result_df.columns:
                full_df = full_df.iloc[0:0].copy()
            else:
                kept_names = (result_df["company_name"]
                              if "company_name" in result_df.columns
                              else result_df["ticker"])
                full_df = filter_universe_to_members(
                    full_df, list(zip(result_df["ticker"], kept_names)))
            with_data = len(full_df)

        dbg = dict(dbg or {})
        dbg["criterion_idx"]     = i
        dbg["criterion_summary"] = criterion.get("summary", "")
        dbg["rows_out"]   = len(full_df)      # what the criterion card reports
        dbg["with_data"]  = with_data
        ms_crit = (time.perf_counter() - t_crit) * 1000
        dbg["elapsed_ms"] = ms_crit
        debug_trace.append(dbg)

        log_timing("SCREENING_CRITERION_APPLIED", ms_crit,
                   f"idx={i} type={ctype} universe={len(full_df)} "
                   f"with_data={with_data} "
                   f"({'filtering' if ctype in FILTERING_CRITERION_TYPES else 'non-filtering'})")

    working_df = full_df
    ms_pipeline = (time.perf_counter() - t_pipeline) * 1000
    log_timing("SCREENING_PIPELINE_TOTAL", ms_pipeline,
               f"criteria={len(active_criteria)} rows_out={len(working_df)}")

    return working_df, debug_trace


# =============================================================================
# INTERNAL HELPERS
# =============================================================================

def _parse_timeframe_year(timeframe: str) -> Optional[int]:
    """Extract calendar year from 'FY YYYY'. Returns None for 'Latest'."""
    if not timeframe or timeframe == "Latest":
        return None
    try:
        return int(timeframe.strip().split()[-1])
    except (ValueError, IndexError):
        return None


def _criterion_fingerprint(criterion: Dict) -> str:
    """Stable string key for a criterion dict used for cache lookup.

    Excludes ephemeral / derived fields (summary, display_col) so that
    two identical criteria always produce the same fingerprint.
    """
    skip = {"summary", "display_col", "quarter_cols", "year_cols", "location_cols"}
    safe = {k: v for k, v in criterion.items() if k not in skip}
    return json.dumps(safe, sort_keys=True, default=str)


def keep_working_set_companies(
    grid_df: pd.DataFrame,
    working_df: pd.DataFrame,
    ticker_col: str = "Ticker",
    name_col: str = "_CompanyName",
) -> pd.DataFrame:
    """Drop event rows whose company is not in the working set.

    coreiq_company_events is keyed on the bare ticker and the events query joins
    coreiq_companies on that ticker alone, so one TSCO event comes back TWICE —
    once as Tractor Supply Company, once as Tesco PLC (4,366 joined rows for 2,183
    distinct events across JD/LULU/TSCO). Harmless-looking until the Industry and
    Geography criteria actually filter: screening for "Food Retail" then still
    listed Tractor Supply rows, i.e. a company the user had just excluded.

    Identity is (ticker, company_name) — the same composite `filter_universe_to_members`
    uses for watchlists, and name_coresight is stored verbatim on both sides.
    A ticker that appears under only ONE company name is never touched, so a name
    that fails to parse can never empty the grid.

    When NO criterion disambiguates (both same-ticker companies are legitimately in
    scope) the filter cannot drop either, so the same event would still be listed
    twice — 10,773 exported rows against a header of 10,708. `_event_id` collapses
    those to one row each, keeping the first in the query's own newest-first order.
    Which of the two companies an event belongs to is genuinely unknowable from the
    data: coreiq_company_events stores only the bare ticker.
    """
    if grid_df is None or grid_df.empty:
        return grid_df
    if ticker_col not in grid_df.columns or name_col not in grid_df.columns:
        return grid_df
    if working_df is None or not {"ticker", "company_name"} <= set(working_df.columns):
        return grid_df

    try:
        tickers = grid_df[ticker_col].astype(str).str.strip()
        names = grid_df[name_col].astype(str).str.strip()
        ambiguous = set(tickers[tickers.duplicated(keep=False)][
            names.groupby(tickers).transform("nunique") > 1])
        if not ambiguous:
            return grid_df

        allowed = set(zip(working_df["ticker"].astype(str).str.strip(),
                          working_df["company_name"].astype(str).str.strip()))
        keep = [t not in ambiguous or (t, n) in allowed
                for t, n in zip(tickers, names)]
        out = grid_df[keep]
        dropped = len(grid_df) - len(out)
        if "_event_id" in out.columns:
            before = len(out)
            out = out.drop_duplicates(subset=["_event_id"], keep="first")
            dropped += before - len(out)
        if dropped:
            log_info(f"[SCREENING] collapsed {dropped} duplicate event rows from the "
                     f"bare-ticker company JOIN (shared tickers: {sorted(ambiguous)})")
        return out.reset_index(drop=True)
    except Exception as exc:
        log_error(f"[SCREENING] keep_working_set_companies failed: {exc}")
        return grid_df


def merge_company_columns(
    grid_df: pd.DataFrame,
    working_df: pd.DataFrame,
    columns: List[str],
    ticker_col: str = "Ticker",
    name_col: str = "_CompanyName",
    after: Optional[str] = None,
) -> pd.DataFrame:
    """Carry per-company criterion columns onto a per-event results grid.

    Key Devs mode renders one row per EVENT, so the criterion annotations that
    `apply_*_criterion` wrote onto the per-COMPANY working set never reached it —
    an active "Industry Classifications" criterion showed no Industry column,
    while Companies and People mode both showed one. The columns are joined here
    instead of re-queried: the values are already computed and carry the
    criterion's own semantics (a company outside the selection is blank, not
    labelled with whatever sector it happens to have).

    The ticker is NOT a unique key — JD, LULU and TSCO each name two different
    companies in coreiq_companies (JD.com vs JD Sports, Lululemon vs Lulu Retail,
    Tractor Supply vs Tesco). A plain merge would multiply every event row for
    those three, so the right side is collapsed to one row per key first. Matching
    is on (ticker, company name) where the grid carries a name, falling back to
    ticker alone: the events table is keyed on the bare ticker, so its own company
    JOIN already emits one row per candidate company, and the name is the only
    thing that says which of the two a given row is about. Without it, a Tractor
    Supply row would inherit Tesco's industry and country.

    Per column the first NON-NULL value wins, so where one of two same-ticker
    companies matched the criterion, that is the value shown.

    ``after`` (the company column) is moved to the front and the new columns land
    directly behind it, so they read as company attributes and are visible without
    scrolling — with or without the grid's left-pinning, which reorders the display
    but not the frame. Rows are never added or dropped.
    """
    wanted = [c for c in (columns or []) if c in working_df.columns]
    if grid_df is None or grid_df.empty or not wanted:
        return grid_df
    if ticker_col not in grid_df.columns or "ticker" not in working_df.columns:
        return grid_df

    def clean(series):
        return series.astype(str).str.strip()

    try:
        source = working_df.copy()
        source["ticker"] = clean(source["ticker"])
        by_ticker = source.groupby("ticker", sort=False)[wanted].first()

        by_name = None
        use_name = name_col in grid_df.columns and "company_name" in source.columns
        if use_name:
            source["_key"] = source["ticker"] + "\x00" + clean(source["company_name"])
            by_name = source.groupby("_key", sort=False)[wanted].first()

        out = grid_df.copy()
        ticker_key = clean(out[ticker_col])
        name_key = (ticker_key + "\x00" + clean(out[name_col])) if use_name else None
        # A name that IS in the universe settles the row, blank value included —
        # falling back to the ticker there would hand Tractor Supply whichever
        # value Tesco happened to have. Only an unrecognised name falls back.
        named_row_exists = name_key.isin(by_name.index) if use_name else None

        for col in wanted:
            values = ticker_key.map(by_ticker[col])
            if use_name:
                values = name_key.map(by_name[col]).where(named_row_exists, values)
            out[col] = values.where(values.notna(), "N/A").values

        anchor = after if (after and after in out.columns) else out.columns[0]
        rest = [c for c in out.columns if c != anchor and c not in wanted]
        return out[[anchor] + wanted + rest]
    except Exception as exc:
        log_error(f"[SCREENING] merge_company_columns failed: {exc}")
        return grid_df


def filter_universe_to_members(
    df: pd.DataFrame,
    members,
) -> pd.DataFrame:
    """Restrict the universe to a watchlist's exact companies.

    members: iterable of (ticker, company_name) pairs from the watchlist.

    Why not a plain `ticker.isin(...)`: JD / LULU / TSCO are each shared by two
    distinct companies on different exchanges (e.g. TSCO = Tractor Supply AND
    Tesco PLC). Filtering by ticker alone both (a) over-includes the sibling that
    is NOT in the watchlist and (b) collapses the count.

    Matching rule (robust to historical company_name casing drift in the
    watchlist table):
      • normal ticker (unique in the universe) → match by ticker alone;
      • shared ticker → disambiguate by case-insensitive company_name.
    """
    # None = no watchlist. An EMPTY watchlist (or one whose read failed) keeps
    # nothing — never the whole universe.
    if df is None or len(df) == 0 or members is None:
        return df
    members = list(members)
    wl_tickers = {t for t, _ in members}
    tcount = df["ticker"].value_counts()
    shared = {t for t in wl_tickers if int(tcount.get(t, 0)) > 1}
    allowed_named = {
        (t, (n or "").strip().casefold())
        for t, n in members if t in shared
    }

    def _keep(ticker, name) -> bool:
        if ticker not in wl_tickers:
            return False
        if ticker in shared:
            return (ticker, (name or "").strip().casefold()) in allowed_named
        return True

    mask = [
        _keep(t, n)
        for t, n in zip(df["ticker"].values, df["company_name"].values)
    ]
    return df[pd.Series(mask, index=df.index)].reset_index(drop=True)


def criteria_stack_fingerprint(
    active_criteria: List[Dict],
    allowed_tickers: Optional[set] = None,
    allowed_members: Optional[set] = None,
) -> str:
    """Fingerprint for the full visible criteria stack + watchlist scope.

    Prefers allowed_members (composite identity) so adding a ticker-sibling
    company to a watchlist busts the cache; falls back to allowed_tickers.
    """
    visible = [c for c in active_criteria if not c.get("hidden")]
    parts = [_criterion_fingerprint(c) for c in visible]
    if allowed_members is not None:
        wl_key = sorted((str(t), str(n)) for t, n in allowed_members)
    elif allowed_tickers is not None:
        wl_key = sorted(allowed_tickers)
    else:
        wl_key = None
    return json.dumps({"criteria": parts, "watchlist": wl_key}, sort_keys=True, default=str)


def _build_ticker_in_list(tickers: List[str]) -> str:
    """Build a safe SQL IN clause value list from a list of tickers.

    Uses whitelist sanitization: only alphanumeric chars, dots, dashes,
    and forward slashes are allowed (covering all valid ticker formats).
    """
    import re as _re
    safe = []
    for t in tickers:
        if not t:
            continue
        # Whitelist: keep only valid ticker characters (A-Z, 0-9, ., -, /)
        cleaned = _re.sub(r"[^A-Za-z0-9.\-/]", "", t.strip())
        if cleaned and len(cleaned) <= 20:  # Tickers are max ~10 chars
            safe.append(cleaned)
    if not safe:
        return "''"
    return ", ".join(f"'{t}'" for t in safe)


def _apply_operator(
    raw_value: float,
    operator: str,
    threshold1: float,
    threshold2: float,
) -> bool:
    """Apply comparison operator. Returns True if raw_value passes."""
    if operator == "Greater Than":
        return raw_value > threshold1
    elif operator == "Less Than":
        return raw_value < threshold1
    elif operator == "Equals":
        return abs(raw_value - threshold1) < 1.0   # $1 tolerance
    elif operator == "Greater Than or Equal To":
        return raw_value >= threshold1
    elif operator == "Less Than or Equal To":
        return raw_value <= threshold1
    elif operator == "Between":
        lo, hi = min(threshold1, threshold2), max(threshold1, threshold2)
        return lo <= raw_value <= hi
    return False


class _MetricCache:
    """ticker -> value maps, one per (table, metric, period) key.

    Re-running a screen re-asks for the same metric over the same tickers; each miss is a
    multi-second scan. Bounded and short-lived on purpose: the maps are process-global, so
    without a cap and an expiry a data refresh would be invisible until restart and every
    new metric would stay in RAM forever. Callers hold _METRIC_CACHE_LOCK.
    """

    def __init__(self, max_keys: int = 64, ttl_seconds: float = 1800.0):
        self._entries: Dict[Tuple, Tuple[float, Dict[str, Optional[float]]]] = {}
        self._max_keys = max_keys
        self._ttl_seconds = ttl_seconds

    def get(self, key: Tuple) -> Optional[Dict[str, Optional[float]]]:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if time.monotonic() - entry[0] > self._ttl_seconds:
            del self._entries[key]
            return None
        return entry[1]

    def merge(self, key: Tuple, values: Dict[str, Optional[float]]) -> Dict[str, Optional[float]]:
        current = self.get(key)
        if current is None:
            if len(self._entries) >= self._max_keys:
                del self._entries[min(self._entries, key=lambda k: self._entries[k][0])]
            self._entries[key] = (time.monotonic(), {})
            current = self._entries[key][1]
        current.update(values)
        return current


_SEC_METRIC_CACHE = _MetricCache()
_YF_METRIC_CACHE = _MetricCache()
_METRIC_CACHE_LOCK = _threading.Lock()


def _query_sec_latest(
    tickers: List[str],
    cfg: Dict,
    col: str,
    label: str = "",
    year: Optional[int] = None,
    period_value: str = "annual",
    quarter_num: Optional[int] = None,
) -> Dict[str, Optional[float]]:
    """Query value of `col` for each SEC ticker.

    period_value = "annual" | "quarterly"
    quarter_num  = 1..4 (only used when period_value == "quarterly")
    year=None    → MAX(date) subquery (latest period per ticker)
    year=YYYY    → date range scan for that year
    """
    if not tickers:
        return {}

    table      = cfg["sec_table"]
    cache_key  = (table, col, period_value, year, quarter_num)

    with _METRIC_CACHE_LOCK:
        cached_map = _SEC_METRIC_CACHE.get(cache_key)
        if cached_map is not None and not [t for t in tickers if t not in cached_map]:
            try:
                log_timing("[PERF] SCREENING_METRIC_CACHE", 0.0,
                           f"source=sec hit=1 col={col} period={period_value} "
                           f"year={year} tickers={len(tickers)}")
            except Exception:
                pass
            return {t: cached_map.get(t) for t in tickers}

    t_sec_start = time.perf_counter()
    date_col   = cfg["sec_date_col"]
    period_col = cfg["sec_period_col"]
    ticker_sql = _build_ticker_in_list(tickers)

    # Build date range clause for quarterly + specific year + specific quarter
    date_clause = ""
    if year and quarter_num and period_value == "quarterly":
        q_start_month = (quarter_num - 1) * 3 + 1
        q_end_month = quarter_num * 3
        start_date = f"{year}-{q_start_month:02d}-01"
        # End of quarter: last day of the quarter month
        if q_end_month in (1, 3, 5, 7, 8, 10, 12):
            end_day = 31
        elif q_end_month in (4, 6, 9, 11):
            end_day = 30
        else:
            end_day = 29  # Feb — safe upper bound
        end_date = f"{year}-{q_end_month:02d}-{end_day}"
        date_clause = f"AND {date_col} BETWEEN '{start_date}' AND '{end_date}'"
    elif year:
        date_clause = f"AND {date_col} BETWEEN '{year}-01-01' AND '{year}-12-31'"

    if year and date_clause:
        query = f"""
            SELECT ticker, {col} AS metric_value
            FROM {table}
            WHERE ticker IN ({ticker_sql})
              AND {period_col} = '{period_value}'
              {date_clause}
              AND {col} IS NOT NULL
        """
    elif period_value == "quarterly" and quarter_num and not year:
        # Latest quarter with specific quarter number: use ROW_NUMBER + QUARTER filter
        query = f"""
            SELECT ticker, {col} AS metric_value
            FROM (
                SELECT ticker, {col},
                       ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY {date_col} DESC) AS rn
                FROM {table}
                WHERE ticker IN ({ticker_sql})
                  AND {period_col} = '{period_value}'
                  AND QUARTER({date_col}) = {quarter_num}
                  AND {col} IS NOT NULL
            ) ranked
            WHERE rn = 1
        """
    else:
        # ROW_NUMBER() window function — latest period per ticker
        query = f"""
            SELECT ticker, {col} AS metric_value
            FROM (
                SELECT ticker, {col},
                       ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY {date_col} DESC) AS rn
                FROM {table}
                WHERE ticker IN ({ticker_sql})
                  AND {period_col} = '{period_value}'
                  AND {col} IS NOT NULL
            ) ranked
            WHERE rn = 1
        """

    rows = db_manager.execute_query_readonly(query)
    t_sec_end = time.perf_counter()
    log_db_timing("SEC_SCREENING_QUERY", cfg["sec_table"],
                  (t_sec_end - t_sec_start) * 1000,
                  rows=len(rows), ticker=f"{len(tickers)}_tickers")

    # ── Parse results ──
    result: Dict[str, Optional[float]] = {}
    for r in rows:
        ticker = r.get("ticker")
        val    = r.get("metric_value")
        if ticker and val is not None:
            try:
                result[ticker] = float(val)
            except (TypeError, ValueError):
                pass

    with _METRIC_CACHE_LOCK:
        merged = _SEC_METRIC_CACHE.merge(cache_key, {t: result.get(t) for t in tickers})
        answer = {t: merged.get(t) for t in tickers}
    try:
        log_timing("[PERF] SCREENING_METRIC_CACHE", (time.perf_counter() - t_sec_start) * 1000,
                   f"source=sec hit=0 col={col} period={period_value} "
                   f"year={year} tickers={len(tickers)}")
    except Exception:
        pass
    return answer


def _query_yf_latest(
    tickers: List[str],
    cfg: Dict,
    line_item: str,
    label: str = "",
    year: Optional[int] = None,
    period_value: str = "annual",
    quarter_num: Optional[int] = None,
) -> Dict[str, Optional[float]]:
    """Query value of `line_item` for each YF ticker.

    YF tables are long-format: (ticker, period_end, frequency, line_item, value).
    period_value = "annual" | "quarterly"
    quarter_num  = 1..4 (only used when period_value == "quarterly")
    year=None    → MAX(date) subquery (latest period per ticker)
    year=YYYY    → date range scan for that year
    """
    if not tickers:
        return {}

    table      = cfg["yf_table"]
    cache_key  = (table, line_item, period_value, year, quarter_num)

    with _METRIC_CACHE_LOCK:
        cached_map = _YF_METRIC_CACHE.get(cache_key)
        if cached_map is not None and not [t for t in tickers if t not in cached_map]:
            try:
                log_timing("[PERF] SCREENING_METRIC_CACHE", 0.0,
                           f"source=yf hit=1 item={line_item} period={period_value} "
                           f"year={year} tickers={len(tickers)}")
            except Exception:
                pass
            return {t: cached_map.get(t) for t in tickers}

    t_yf_start = time.perf_counter()
    date_col   = cfg["yf_date_col"]
    period_col = cfg["yf_period_col"]
    ticker_sql = _build_ticker_in_list(tickers)
    safe_item  = line_item.replace("'", "''")

    # Build date range clause for quarterly + specific year + specific quarter
    date_clause = ""
    if year and quarter_num and period_value == "quarterly":
        q_start_month = (quarter_num - 1) * 3 + 1
        q_end_month = quarter_num * 3
        start_date = f"{year}-{q_start_month:02d}-01"
        if q_end_month in (1, 3, 5, 7, 8, 10, 12):
            end_day = 31
        elif q_end_month in (4, 6, 9, 11):
            end_day = 30
        else:
            end_day = 29
        end_date = f"{year}-{q_end_month:02d}-{end_day}"
        date_clause = f"AND {date_col} BETWEEN '{start_date}' AND '{end_date}'"
    elif year:
        date_clause = f"AND {date_col} BETWEEN '{year}-01-01' AND '{year}-12-31'"

    if year and date_clause:
        query = f"""
            SELECT ticker, value AS metric_value
            FROM {table}
            WHERE ticker IN ({ticker_sql})
              AND {period_col} = '{period_value}'
              AND line_item = '{safe_item}'
              {date_clause}
              AND value IS NOT NULL
        """
    elif period_value == "quarterly" and quarter_num and not year:
        # Latest quarter with specific quarter number
        query = f"""
            SELECT ticker, value AS metric_value
            FROM (
                SELECT ticker, value,
                       ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY {date_col} DESC) AS rn
                FROM {table}
                WHERE ticker IN ({ticker_sql})
                  AND {period_col} = '{period_value}'
                  AND line_item = '{safe_item}'
                  AND QUARTER({date_col}) = {quarter_num}
                  AND value IS NOT NULL
            ) ranked
            WHERE rn = 1
        """
    else:
        # ROW_NUMBER() window function — latest period per ticker
        query = f"""
            SELECT ticker, value AS metric_value
            FROM (
                SELECT ticker, value,
                       ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY {date_col} DESC) AS rn
                FROM {table}
                WHERE ticker IN ({ticker_sql})
                  AND {period_col} = '{period_value}'
                  AND line_item = '{safe_item}'
                  AND value IS NOT NULL
            ) ranked
            WHERE rn = 1
        """

    rows = db_manager.execute_query_readonly(query)
    t_yf_end = time.perf_counter()
    log_db_timing("YF_SCREENING_QUERY", cfg["yf_table"],
                  (t_yf_end - t_yf_start) * 1000,
                  rows=len(rows), ticker=f"{len(tickers)}_tickers")

    # ── Parse results ──
    result: Dict[str, Optional[float]] = {}
    for r in rows:
        ticker = r.get("ticker")
        val    = r.get("metric_value")
        if ticker and val is not None:
            try:
                result[ticker] = float(val)
            except (TypeError, ValueError):
                pass

    with _METRIC_CACHE_LOCK:
        merged = _YF_METRIC_CACHE.merge(cache_key, {t: result.get(t) for t in tickers})
        answer = {t: merged.get(t) for t in tickers}
    try:
        log_timing("[PERF] SCREENING_METRIC_CACHE", (time.perf_counter() - t_yf_start) * 1000,
                   f"source=yf hit=0 item={line_item} period={period_value} "
                   f"year={year} tickers={len(tickers)}")
    except Exception:
        pass
    return answer


def _query_sec_quarterly_with_dates(
    tickers: List[str],
    cfg: Dict,
    col: str,
    year: Optional[int] = None,
) -> List[tuple]:
    """Query ALL quarterly rows with dates for FQ post-filtering.

    Returns list of (ticker, date, value) tuples.
    """
    if not tickers:
        return []

    t_sq_start = time.perf_counter()
    table      = cfg["sec_table"]
    date_col   = cfg["sec_date_col"]
    period_col = cfg["sec_period_col"]
    ticker_sql = _build_ticker_in_list(tickers)

    date_clause = ""
    if year:
        date_clause = f"AND {date_col} BETWEEN '{year}-01-01' AND '{year}-12-31'"

    query = f"""
        SELECT ticker, {date_col} AS fiscal_date, {col} AS metric_value
        FROM {table}
        WHERE ticker IN ({ticker_sql})
          AND {period_col} = 'quarterly'
          {date_clause}
          AND {col} IS NOT NULL
        ORDER BY {date_col} DESC
    """

    rows = db_manager.execute_query_readonly(query)
    t_sq_end = time.perf_counter()
    log_db_timing("SEC_QUARTERLY_SCREENING", cfg["sec_table"],
                  (t_sq_end - t_sq_start) * 1000,
                  rows=len(rows), ticker=f"{len(tickers)}_tickers")
    result = []
    for r in rows:
        ticker = r.get("ticker")
        dt = r.get("fiscal_date")
        val = r.get("metric_value")
        if ticker and dt and val is not None:
            try:
                result.append((ticker, dt, float(val)))
            except (TypeError, ValueError):
                pass
    return result


def _query_yf_quarterly_with_dates(
    tickers: List[str],
    cfg: Dict,
    line_item: str,
    year: Optional[int] = None,
) -> List[tuple]:
    """Query ALL quarterly rows with dates for FQ post-filtering.

    Returns list of (ticker, date, value) tuples.
    """
    if not tickers:
        return []

    t_yq_start = time.perf_counter()
    table      = cfg["yf_table"]
    date_col   = cfg["yf_date_col"]
    period_col = cfg["yf_period_col"]
    ticker_sql = _build_ticker_in_list(tickers)
    safe_item  = line_item.replace("'", "''")

    date_clause = ""
    if year:
        date_clause = f"AND {date_col} BETWEEN '{year}-01-01' AND '{year}-12-31'"

    query = f"""
        SELECT ticker, {date_col} AS fiscal_date, value AS metric_value
        FROM {table}
        WHERE ticker IN ({ticker_sql})
          AND {period_col} = 'quarterly'
          AND line_item = '{safe_item}'
          {date_clause}
          AND value IS NOT NULL
        ORDER BY {date_col} DESC
    """

    rows = db_manager.execute_query_readonly(query)
    t_yq_end = time.perf_counter()
    log_db_timing("YF_QUARTERLY_SCREENING", cfg["yf_table"],
                  (t_yq_end - t_yq_start) * 1000,
                  rows=len(rows), ticker=f"{len(tickers)}_tickers")
    result = []
    for r in rows:
        ticker = r.get("ticker")
        dt = r.get("fiscal_date")
        val = r.get("metric_value")
        if ticker and dt and val is not None:
            try:
                result.append((ticker, dt, float(val)))
            except (TypeError, ValueError):
                pass
    return result


# =============================================================================
# CRITERION SUMMARY HELPERS  (for UI display)
# =============================================================================

def build_industry_summary(industries: List[str]) -> str:
    if not industries:
        return "Industry Classifications: (none)"
    if len(industries) <= 3:
        return f"Industry Classifications: {', '.join(industries)}"
    return f"Industry Classifications: {len(industries)} selected"


def build_geography_summary(countries: List[str]) -> str:
    if not countries:
        return "Country of Incorporation: (none)"
    if len(countries) <= 3:
        return f"Country of Incorporation: {', '.join(countries)}"
    return f"Country of Incorporation: {len(countries)} countries"


def build_financial_summary(
    statement: str,
    metric_label: str,
    operator: str,
    value1: float,
    value2: float,
    timeframe: str,
    unit: str = "$mm",
) -> str:
    if unit == "$mm":
        fmt = lambda v: f"{v:,.2f}"
        unit_suffix = "($mm)"
    elif unit == "%":
        fmt = lambda v: f"{v:,.1f}%"
        unit_suffix = ""
    else:
        fmt = lambda v: f"{v:,.2f}"
        unit_suffix = f"({unit})" if unit else ""

    if operator == "Between":
        if unit_suffix:
            val_str = f"{operator} {fmt(value1)} – {fmt(value2)} {unit_suffix}"
        else:
            val_str = f"{operator} {fmt(value1)} – {fmt(value2)}"
    else:
        if unit_suffix:
            val_str = f"{operator} {fmt(value1)} {unit_suffix}"
        else:
            val_str = f"{operator} {fmt(value1)}"
    return f"{statement} / {metric_label}: {val_str} [{timeframe}]"


def build_keydevs_summary(
    category_labels: List[str],
    timeframe_label: str,
    date_filter_mode: str = "timeframe",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> str:
    """Concise summary: show count of categories selected."""
    if date_filter_mode == "date_range" and start_date and end_date:
        period = f"{start_date} to {end_date}"
    else:
        period = timeframe_label
    if not category_labels:
        return "Key Developments by Category: (none)"
    n = len(category_labels)
    if n == 1:
        base = f"Key Developments by Category: {category_labels[0]}"
    else:
        base = f"Key Developments: {n} categories selected"
    return f"{base} [{period}]"


def keydevs_period_display_label(criterion: Dict) -> str:
    """Human-readable period label for UI (timeframe preset or explicit dates)."""
    if criterion.get("date_filter_mode") == "date_range":
        start = _safe_keydev_iso_date(criterion.get("start_date"))
        end = _safe_keydev_iso_date(criterion.get("end_date"))
        if start and end:
            return f"{start} to {end}"
    return criterion.get("timeframe_label", "")


bind_ram_clear("countries", lambda: get_all_countries.clear())


bind_ram_clear("segment_cache_status", lambda: get_segment_values_cache_status.clear())


bind_ram_clear("keydevs_events", lambda: get_keydevs_events_by_industry.clear())
