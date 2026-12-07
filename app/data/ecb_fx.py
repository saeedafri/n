"""ECB euro reference rates: BIP's currency conversion source (replaces Alpha Vantage FX).

Why: coreiq_av_forex_daily stopped every EUR->X and GBP->X pair except EUR->GBP on
29 May 2026, so every later EUR or GBP conversion used a six-month-old rate
(EUR->USD 1.1659 vs ECB 1.0827 on 3 Dec 2026, 7.7% off). The ECB publishes ~30
currencies against the euro every working day, free and without a key; any pair is
a cross through EUR. ECB vs AV close, 2016-2026, all 30 AV pairs: median gap
0.01-0.26%, p95 under 1% (spec 2026-12-04-fx-to-ecb-design.md).

Called by data/repository.py (ForexRepository, so fx_rate too), data/people_service.py
(year-end pay rates) and utils/cache_manager.py (boot warm-up, so no viewer waits on
the download). The history file (~650 KB zip) lives in the persistent cache dir
(/home/mdp-cache on Azure, survives deploys) and is re-downloaded when older than
REFRESH_HOURS. ECB unreachable -> the last copy is used; no copy at all -> None, and
callers fall back to the Alpha Vantage table.
"""
import time
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
import requests
import streamlit as st

from utils.server_logger import log_structured_error, log_timing

HISTORY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
FILE_NAME = "ecb-eurofxref-hist.zip"
# ECB publishes once a working day around 16:00 CET; 6 h keeps a copy at most a
# few hours behind without downloading on every rerun.
REFRESH_HOURS = 6


def parse_history(source) -> pd.DataFrame:
    """ECB history CSV (path, zip or buffer) -> units of each currency per 1 EUR,
    indexed by date ascending. "N/A" marks a currency not quoted that day."""
    table = pd.read_csv(source, na_values=["N/A"], index_col="Date", parse_dates=["Date"])
    table = table.loc[:, ~table.columns.str.startswith("Unnamed")].sort_index()
    table["EUR"] = 1.0
    return table


def download_history(path: Path) -> None:
    """Fetch the history zip and replace `path` atomically (readers never see half a file)."""
    started = time.perf_counter()
    response = requests.get(HISTORY_URL, timeout=30)
    response.raise_for_status()
    scratch = path.with_suffix(".tmp")
    scratch.write_bytes(response.content)
    scratch.replace(path)
    log_timing("ECB_FX_DOWNLOAD", (time.perf_counter() - started) * 1000,
               details=f"bytes={len(response.content)}")


@st.cache_data(ttl=REFRESH_HOURS * 3600, show_spinner=False)
def load_rates() -> pd.DataFrame:
    """The ECB table, refreshed from the web when the disk copy is stale. Raises when
    there is no usable copy: st.cache_data does not keep exceptions, so the next call
    tries again instead of remembering "no rates" for REFRESH_HOURS."""
    from utils.materialize import _cache_dir
    directory = _cache_dir()
    if directory is None:
        raise FileNotFoundError("no writable cache dir for the ECB file")
    path = Path(directory) / FILE_NAME
    if not path.exists() or time.time() - path.stat().st_mtime > REFRESH_HOURS * 3600:
        try:
            download_history(path)
        except Exception as exc:
            if not path.exists():
                raise
            log_structured_error(exc, page="ecb_fx", component="load_rates",
                                 operation="download_history", context="serving the previous copy")
    return parse_history(path)


def read_rates() -> Optional[pd.DataFrame]:
    """load_rates(), or None (logged) so callers fall back to the Alpha Vantage table."""
    try:
        return load_rates()
    except Exception as exc:
        log_structured_error(exc, page="ecb_fx", component="read_rates", operation="load_rates")
        return None


def pair_series(table: Optional[pd.DataFrame], from_currency: str, to_currency: str) -> Optional[pd.Series]:
    """Units of to_currency per 1 from_currency on every ECB day both are quoted,
    or None when the ECB does not quote one of them."""
    if table is None or from_currency not in table.columns or to_currency not in table.columns:
        return None
    pair = (table[to_currency] / table[from_currency]).dropna()
    return pair if not pair.empty else None


def rate_on(pair: pd.Series, on: Optional[date] = None) -> Optional[float]:
    """Last rate on or before `on` (latest when None); None before the first quote."""
    value = pair.iloc[-1] if on is None else pair.asof(pd.Timestamp(on))
    return None if pd.isna(value) else float(value)


def quoted_currencies(table: Optional[pd.DataFrame]) -> List[str]:
    """Currencies with a rate on the newest ECB day (drops RUB, CYP and other retired codes)."""
    if table is None:
        return []
    return sorted(table.columns[table.iloc[-1].notna()])


def year_end_usd_rates(table: Optional[pd.DataFrame]) -> Dict[str, Dict[int, float]]:
    """{currency: {year: units per 1 USD on the year's last ECB day}} for people pay."""
    if table is None or "USD" not in table.columns:
        return {}
    per_usd = table.div(table["USD"], axis=0)
    year_end = per_usd.groupby(per_usd.index.year).last().dropna(axis=1, how="all")
    return {currency: {int(year): float(value) for year, value in column.dropna().items()}
            for currency, column in year_end.items()}
