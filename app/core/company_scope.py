#!/usr/bin/env python3
"""
Company scope — restrict which companies a user may see.

Most users see the whole universe. A small set of external guests are limited
to SEC-filing companies (coreiq_companies.source == 'SEC'), hiding the
YFinance-sourced international names.

Two things are needed to actually restrict a user, and both live here:

  * filter_company_rows() / filter_company_map() — trim the lists the UI builds
    (dropdowns, screening universe, calendars).
  * require_company_access() — block a company reached directly by URL
    (?ticker=...), which no amount of list-filtering can prevent.

WHY THE FILTER IS NOT INSIDE CompanyRepository
----------------------------------------------
CompanyRepository.get_companies_map() / get_companies_rows() carry both
@st.cache_data and @persistent(strict=True). Those caches are shared across
every session and persisted to disk — they are keyed on the function's
arguments, not on who is asking. Filtering inside them would let the first
restricted user poison the cache, and every Coresight user would then get the
SEC-only universe until the TTL expired. So the repository stays global and
unfiltered, and the per-user trim happens here, above the cache.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional

# Users limited to SEC-filing companies. Exact, lowercased email match.
# Extend without a redeploy via SEC_ONLY_USERS (comma-separated).
_SEC_ONLY_USERS_DEFAULT = (
    "companytest1@test.com",      # test account — WP user 107601
    "jamesd.cook@jll.com",        # JLL — WP user 83556
    "keisha.virtue@jll.com",      # JLL — WP user 107626
)

SEC_ONLY_USERS = frozenset(
    e.strip().lower()
    for e in (
        *_SEC_ONLY_USERS_DEFAULT,
        *os.getenv("SEC_ONLY_USERS", "").split(","),
    )
    if e.strip()
)

SEC_ONLY_SOURCES = frozenset({"SEC"})


def _current_email() -> str:
    """Signed-in user's email, or '' when it cannot be resolved."""
    try:
        from core.auth_manager import get_current_user
        return (get_current_user() or "").strip().lower()
    except Exception:
        return ""


def allowed_sources(user_email: Optional[str] = None) -> Optional[frozenset]:
    """Sources this user may see, or None when unrestricted.

    None (not an empty set) means "no restriction" — callers must treat it as
    a pass-through, never as "nothing allowed".
    """
    email = (user_email or _current_email() or "").strip().lower()
    if not email:
        # Pages already sit behind require_auth; an unresolved email here means
        # a session read failed, not an anonymous visitor. Do not filter — a
        # false restriction would silently empty the universe for a real user.
        return None
    return SEC_ONLY_SOURCES if email in SEC_ONLY_USERS else None


def is_restricted(user_email: Optional[str] = None) -> bool:
    """True when this user sees less than the full company universe."""
    return allowed_sources(user_email) is not None


def filter_company_rows(
    rows: Iterable[Dict[str, Any]],
    user_email: Optional[str] = None,
    ticker_key: str = "ticker",
) -> List[Dict[str, Any]]:
    """Trim a list of company dicts to the sources this user may see.

    Rows carrying a 'source' key are filtered on it directly. Rows without one
    (CompanyRepository.get_companies() returns only ticker + name) have their
    source resolved from the cached company map.
    """
    rows = list(rows or [])
    sources = allowed_sources(user_email)
    if sources is None:
        return rows

    lookup: Dict[str, Dict[str, Any]] = {}
    if any("source" not in r for r in rows):
        try:
            from data.repository import CompanyRepository
            lookup = CompanyRepository.get_companies_map() or {}
        except Exception:
            # Without the map an unlabelled row cannot be proven in scope.
            # Drop those rather than leak them.
            lookup = {}

    kept = []
    for r in rows:
        source = r.get("source")
        if source is None:
            source = (lookup.get((r.get(ticker_key) or "").strip()) or {}).get("source")
        if (source or "") in sources:
            kept.append(r)
    return kept


def filter_ticker_pairs(
    pairs: Iterable[Any],
    user_email: Optional[str] = None,
) -> List[Any]:
    """Trim [(ticker, label), ...] tuples to the sources this user may see."""
    pairs = list(pairs or [])
    sources = allowed_sources(user_email)
    if sources is None:
        return pairs
    try:
        from data.repository import CompanyRepository
        lookup = CompanyRepository.get_companies_map() or {}
    except Exception:
        return []  # cannot prove anything is in scope — show nothing
    return [
        p for p in pairs
        if ((lookup.get((p[0] or "").strip()) or {}).get("source") or "") in sources
    ]


def filter_tickers(
    tickers: Iterable[str],
    user_email: Optional[str] = None,
) -> List[str]:
    """Trim a plain list of tickers to the sources this user may see."""
    tickers = list(tickers or [])
    sources = allowed_sources(user_email)
    if sources is None:
        return tickers
    try:
        from data.repository import CompanyRepository
        lookup = CompanyRepository.get_companies_map() or {}
    except Exception:
        return []
    return [
        t for t in tickers
        if ((lookup.get((t or "").strip()) or {}).get("source") or "") in sources
    ]


def filter_company_map(
    companies_map: Dict[str, Dict[str, Any]],
    user_email: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Trim a ticker -> row map to the sources this user may see."""
    companies_map = companies_map or {}
    sources = allowed_sources(user_email)
    if sources is None:
        return companies_map
    return {
        t: r for t, r in companies_map.items()
        if (r.get("source") or "") in sources
    }


def allowed_tickers(user_email: Optional[str] = None) -> Optional[frozenset]:
    """Tickers this user may see, or None when unrestricted.

    For filtering something that carries tickers but no 'source' column — a
    screening DataFrame, say — where a per-row lookup would be wasteful.
    """
    sources = allowed_sources(user_email)
    if sources is None:
        return None
    try:
        from data.repository import CompanyRepository
        companies_map = CompanyRepository.get_companies_map() or {}
    except Exception:
        return frozenset()  # cannot prove anything is in scope — allow nothing
    return frozenset(
        t for t, r in companies_map.items()
        if (r.get("source") or "") in sources
    )


def can_view_ticker(ticker: str, user_email: Optional[str] = None) -> bool:
    """True when this user may open this company."""
    sources = allowed_sources(user_email)
    if sources is None:
        return True
    ticker = (ticker or "").strip()
    if not ticker:
        return True  # nothing selected yet — let the page render its picker

    # Prefer the cached map: no extra DB round trip on a hot path.
    try:
        from data.repository import CompanyRepository
        row = (CompanyRepository.get_companies_map() or {}).get(ticker)
        if row:
            return (row.get("source") or "") in sources
    except Exception:
        pass

    # Fall back to the source router, which handles composite tickers.
    try:
        from data.source_router import get_company_source
        source = get_company_source(ticker)
    except Exception:
        return False  # cannot prove it is allowed — deny

    # An unknown ticker is not demonstrably in scope, so deny it.
    return source is not None and source in sources


def require_company_access(ticker: str, user_email: Optional[str] = None) -> None:
    """Stop the page when this user may not open this company.

    List-filtering alone is not enough: pages read the company from
    st.query_params, so a restricted user can type any ticker into the URL.
    Call this right after resolving the ticker.
    """
    if can_view_ticker(ticker, user_email):
        return

    import streamlit as st
    st.error(
        "This company is not available on your plan. "
        "Your access covers SEC-filing companies only."
    )
    try:
        from utils.server_logger import log_info
        log_info(
            f"[COMPANY_SCOPE] blocked | user={user_email or _current_email()!r} "
            f"ticker={ticker!r}"
        )
    except Exception:
        pass
    st.stop()
