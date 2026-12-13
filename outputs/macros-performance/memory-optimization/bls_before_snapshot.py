"""U.S. Bureau of Labor Statistics (BLS) data, from the official LABSTAT flat files, into MySQL.

One file, start to finish: download, parse, work out what changed, load it, and schedule the next run.

    python -m bls_etl init-db                     create the bls_ tables (once)
    python -m bls_etl load cu ce ln [--force]     load the given databases (or --all)
    python -m bls_etl run [--install launchd|cron]  what the scheduler runs at each release minute
    python -m bls_etl schedule --target cron      install the exact release-time schedule
    python -m bls_etl calendar | status

Source: https://download.bls.gov/pub/time.series/ — the complete published history of every series,
no API key and no request quota. BLS blocks downloads without a contact email in the User-Agent,
so set BLS_CONTACT_EMAIL.

Tables written (prefix from BLS_TABLE_PREFIX, default bls_):
    bls_dataset              one row per LABSTAT database (cu, ce, ln, ...): freshness and row counts
    bls_series               one row per published series code, with its decoded description
    bls_observation          one row per series / frequency / period: the numbers
    bls_chunk                fingerprint of every series-year, so a run uploads only what changed
    bls_observation_revision every value BLS revised or withdrew, with the old and new number
    bls_etl_run              one row per run: trigger, status, rows in and out, duration
    bls_release_calendar     the official BLS release schedule, read from the BLS iCalendar feed

Connection: DB_HOST, DB_USER, DB_PASSWORD, DB_NAME, DB_SSL_CA_PATH, optionally via --env-file.
MACRO_DB_PROFILE=DWH switches to DB_USER_DWH / DB_PASSWORD_DWH / DB_NAME_DWH (the dwh_stg warehouse).
"""

import argparse
import hashlib
import json
import logging
import os
import plistlib
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pymysql
import requests
from dotenv import load_dotenv
import io

log = logging.getLogger(Path(__file__).stem)


# ============================================================================================================
# 1. CONFIGURATION — what this file loads, and into which tables
# Everything source-specific is here: the dataset list, the URLs and the table definitions.
# ============================================================================================================

NAME = "bls"


BASE_URL = "https://download.bls.gov/pub/time.series/"


CALENDAR_URL = "https://www.bls.gov/schedule/news_release/bls.ics"


# code: (name, url). Order = load order for --all: small, retail-critical datasets first.
DATASETS = {
    "cu": ("Consumer Price Index - All Urban Consumers (CPI-U)", f"{BASE_URL}cu/"),
    "cw": ("Consumer Price Index - Urban Wage Earners and Clerical Workers (CPI-W)", f"{BASE_URL}cw/"),
    "su": ("Chained Consumer Price Index - All Urban Consumers (C-CPI-U)", f"{BASE_URL}su/"),
    "ap": ("Average Price Data (food, gasoline, household fuels)", f"{BASE_URL}ap/"),
    "ce": ("Current Employment Statistics - National (employment, hours, earnings)", f"{BASE_URL}ce/"),
    "ln": ("Current Population Survey - Labor Force Statistics", f"{BASE_URL}ln/"),
    "jt": ("Job Openings and Labor Turnover Survey (JOLTS)", f"{BASE_URL}jt/"),
    "wp": ("Producer Price Index - Commodities", f"{BASE_URL}wp/"),
    "pc": ("Producer Price Index - Industry", f"{BASE_URL}pc/"),
    "ci": ("Employment Cost Index", f"{BASE_URL}ci/"),
    "ei": ("Import/Export Price Indexes", f"{BASE_URL}ei/"),
    "pr": ("Major Sector Productivity and Costs", f"{BASE_URL}pr/"),
    "cx": ("Consumer Expenditure Survey", f"{BASE_URL}cx/"),
    "sm": ("State and Metro Area Employment, Hours, and Earnings", f"{BASE_URL}sm/"),
    "la": ("Local Area Unemployment Statistics (states, metros, counties, cities)", f"{BASE_URL}la/"),
}


# Data files that together hold every observation of the dataset (patterns match the directory listing).
# "0.Current" files hold only recent years for CPI, PPI and import prices, so those datasets read every group file;
# overlapping rows are de-duplicated and the Current file, read last, wins.
ALL_FILES = r"\w+\.data\..+"


DATA_FILES = {
    "cu": [ALL_FILES], "cw": [ALL_FILES], "su": [ALL_FILES], "ap": [ALL_FILES], "wp": [ALL_FILES], "pc": [ALL_FILES],
    "ei": [ALL_FILES], "ce": [r"ce\.data\.0\.AllCESSeries"], "ln": [r"ln\.data\.1\.AllData"], "jt": [r"jt\.data\.1\.AllItems"],
    "ci": [r"ci\.data\.1\.AllData"], "pr": [r"pr\.data\.1\.AllData"], "cx": [r"cx\.data\.1\.AllData"],
    "sm": [r"sm\.data\.1\.AllData"],
    # all areas 1990+ by year range, seasonally adjusted, and states/regions back to 1976
    "la": [r"la\.data\.0\.CurrentU\d\d-\d\d", r"la\.data\.1\.CurrentS", r"la\.data\.[2-5]\.\w+"],
}


# BLS news release (as named in the official calendar) -> datasets whose files it updates.
RELEASE_DATASETS = [
    ("Consumer Price Index", ["cu", "cw", "su", "ap"]),
    ("Real Earnings", ["ce"]),
    ("Employment Situation", ["ce", "ln"]),
    ("Usual Weekly Earnings", ["ln"]),
    ("Job Openings and Labor Turnover", ["jt"]),
    ("State Job Openings and Labor Turnover", ["jt"]),
    ("Producer Price Index", ["wp", "pc"]),
    ("U.S. Import and Export Price Indexes", ["ei"]),
    ("Employment Cost Index", ["ci"]),
    ("Productivity and Costs", ["pr"]),
    ("Consumer Expenditures", ["cx"]),
    ("State Employment and Unemployment", ["sm", "la"]),
    ("Metropolitan Area Employment and Unemployment", ["sm", "la"]),
]


# Which decoded attribute becomes the common subject / measure / area columns (first one present wins).
SUBJECT_FIELDS = ["product", "item", "industry", "sector", "index", "subcategory", "category", "indy", "occupation"]


MEASURE_FIELDS = ["data_type", "dataelement", "measure", "estimate", "lfst", "duration"]


AREA_FIELDS = ["area", "state", "srd"]


RATE_PATTERN = re.compile(r"\brates?\b|\bratios?\b|\bpercent|% change|\bdiffusion|\bshares?\b", re.I)


TITLE_SKIP = {"periodicity", "base", "base_period", "base_date", "base_year", "seasonal", "footnote"}


NOT_DIMENSIONS = {"series_id", "series_title", "footnote_codes", "begin_year", "begin_period", "end_year", "end_period"}


PERIODS = {**{f"M{m:02d}": ("M", m - 1) for m in range(1, 13)}, "M13": ("A", 0),
           **{f"Q{q:02d}": ("Q", 3 * q - 3) for q in range(1, 5)}, "Q05": ("A", 0),
           "S01": ("S", 0), "S02": ("S", 6), "S03": ("A", 0), "A01": ("A", 0)}


SCHEMA = """
-- U.S. Bureau of Labor Statistics time series warehouse. Every table name starts with the {prefix} prefix.
-- Both agencies identify a series by a published code (BLS CUUR0000SA0, BEA A229RX), so series_code is the natural key.
-- {prefix}observation is clustered on (series_id, frequency, period_date): one series at one frequency is a single range scan.

CREATE TABLE IF NOT EXISTS {prefix}dataset (
    dataset_code        VARCHAR(16) COLLATE utf8mb4_bin NOT NULL COMMENT 'BLS database code (cu, ce, ln) or BEA NIPA',
    dataset_name        VARCHAR(255) NOT NULL,
    source_url          VARCHAR(512) NOT NULL,
    source_updated_at   DATETIME     NULL COMMENT 'Newest Last-Modified of the source files (UTC)',
    content_signature   CHAR(64)     NULL COMMENT 'Hash of file names, sizes and Last-Modified stamps',
    series_count        INT UNSIGNED NULL,
    observation_count   INT UNSIGNED NULL,
    first_period        DATE         NULL,
    last_period         DATE         NULL,
    last_checked_at     DATETIME     NULL,
    last_loaded_at      DATETIME     NULL,
    last_status         VARCHAR(16)  NULL,
    PRIMARY KEY (dataset_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS {prefix}series (
    series_id           INT UNSIGNED NOT NULL AUTO_INCREMENT,
    series_code         VARCHAR(32) COLLATE utf8mb4_bin NOT NULL COMMENT 'Code as published by the agency',
    dataset_code        VARCHAR(16) COLLATE utf8mb4_bin NOT NULL,
    title               VARCHAR(512) NOT NULL,
    subject             VARCHAR(255) NULL COMMENT 'Item, industry, commodity or line label',
    measure             VARCHAR(255) NULL COMMENT 'Data type, e.g. All employees / Unemployment rate / Current dollars',
    area                VARCHAR(255) NULL,
    seasonally_adjusted TINYINT(1)   NULL,
    unit_kind           VARCHAR(8)   NOT NULL COMMENT 'level: yoy/pop % computed | rate: already a rate or % change',
    unit                VARCHAR(64)  NULL COMMENT 'Base period, BEA metric and scale',
    dimensions          JSON         NULL COMMENT 'Every coded attribute of the series, decoded',
    first_period        DATE         NULL,
    last_period         DATE         NULL,
    observation_count   INT UNSIGNED NULL,
    latest_value        DECIMAL(20,4) NULL,
    latest_yoy_pct      DECIMAL(14,4) NULL,
    meta_hash           CHAR(16)     NULL COMMENT 'Fingerprint of the descriptive columns, to skip unchanged upserts',
    updated_at          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (series_id),
    UNIQUE KEY uq_series_code (series_code),
    KEY k_dataset (dataset_code, series_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS {prefix}observation (
    series_id           INT UNSIGNED NOT NULL,
    frequency           CHAR(1)      NOT NULL COMMENT 'M monthly, Q quarterly, S semiannual, A annual (incl. BLS annual averages M13)',
    period_date         DATE         NOT NULL COMMENT 'First day of the month, quarter, half or year',
    period_code         CHAR(3)      NOT NULL COMMENT 'As published: M01-M13, Q01-Q05, S01-S03, A01',
    value               DECIMAL(20,4) NULL,
    footnote_codes      VARCHAR(16)  NULL COMMENT 'BLS: P preliminary etc. BEA: non-numeric marker',
    yoy_pct             DECIMAL(14,4) NULL COMMENT 'Change vs same period a year earlier, level series only',
    pop_pct             DECIMAL(14,4) NULL COMMENT 'Change vs previous period, level series only',
    PRIMARY KEY (series_id, frequency, period_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Fingerprint of every series-year as last loaded: a run uploads only the series-years whose fingerprint changed.
CREATE TABLE IF NOT EXISTS {prefix}chunk (
    series_id           INT UNSIGNED NOT NULL,
    year                SMALLINT UNSIGNED NOT NULL,
    hash                BIGINT UNSIGNED NOT NULL,
    PRIMARY KEY (series_id, year)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS {prefix}observation_revision (
    revision_id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    run_id              INT UNSIGNED NOT NULL,
    series_id           INT UNSIGNED NOT NULL,
    frequency           CHAR(1)      NOT NULL,
    period_date         DATE         NOT NULL,
    change_type         VARCHAR(8)   NOT NULL COMMENT 'update | delete',
    old_value           DECIMAL(20,4) NULL,
    new_value           DECIMAL(20,4) NULL,
    detected_at         DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (revision_id),
    KEY k_series (series_id, frequency, period_date),
    KEY k_run (run_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS {prefix}etl_run (
    run_id              INT UNSIGNED NOT NULL AUTO_INCREMENT,
    dataset_code        VARCHAR(16) COLLATE utf8mb4_bin NOT NULL,
    run_trigger         VARCHAR(16)  NOT NULL COMMENT 'release | sweep | manual',
    status              VARCHAR(16)  NOT NULL COMMENT 'running | loaded | unchanged | failed',
    started_at          DATETIME     NOT NULL,
    finished_at         DATETIME     NULL,
    source_updated_at   DATETIME     NULL,
    rows_parsed         INT UNSIGNED NULL,
    rows_inserted       INT UNSIGNED NULL,
    rows_updated        INT UNSIGNED NULL,
    rows_deleted        INT UNSIGNED NULL,
    duration_ms         INT UNSIGNED NULL,
    message             TEXT         NULL,
    PRIMARY KEY (run_id),
    KEY k_dataset (dataset_code, started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS {prefix}release_calendar (
    dataset_code        VARCHAR(16) COLLATE utf8mb4_bin NOT NULL,
    release_at          DATETIME     NOT NULL COMMENT 'UTC',
    release_name        VARCHAR(255) NOT NULL,
    fetched_at          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (dataset_code, release_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


CREATE OR REPLACE VIEW {prefix}v_observation AS
SELECT s.series_code, s.dataset_code, s.title, s.subject, s.measure, s.area, s.seasonally_adjusted, s.unit_kind, s.unit,
       o.frequency, o.period_code, o.period_date, YEAR(o.period_date) AS year, MONTH(o.period_date) AS month,
       o.value, o.footnote_codes, o.yoy_pct, o.pop_pct
FROM {prefix}observation o
JOIN {prefix}series s ON s.series_id = o.series_id;
"""


EASTERN = ZoneInfo("America/New_York")


FREQUENCIES = "MQSA"                       # index = sort rank; M preferred for "latest value"


PERIOD_STEP = {"M": 1, "Q": 3, "S": 6, "A": 12}


SERIES_COLUMNS = ["series_code", "title", "subject", "measure", "area", "seasonally_adjusted", "unit_kind", "unit", "dimensions"]


OBSERVATION_COLUMNS = ["series_code", "frequency", "month", "period_code", "value", "footnote_codes"]


MIN_ROW_RATIO = 0.9


RELEASE_LOOKBACK = timedelta(days=7)   # releases not yet loaded are retried for a week, then the weekly sweep


WAIT_FOR_FILES = timedelta(minutes=90)


RETRY_EVERY = timedelta(minutes=5)


SWEEP_EVERY = timedelta(days=6)
DOWNLOAD_WORKERS = 4      # files fetched at once per dataset: overlaps network wait without hammering BLS


BATCH_ROWS = 2_000_000          # observations per committed batch: a failed run resumes from the last batch


# ============================================================================================================
# 2. EXTRACT — download the published files and parse them into two frames
# Output: Parsed(series = one row per series, observations = one row per series/period).
# ============================================================================================================

class SourceError(Exception):
    """The source could not be downloaded or did not look like the expected file."""


@dataclass
class Parsed:
    """series: SERIES_COLUMNS. observations: OBSERVATION_COLUMNS, month = year * 12 + month - 1."""
    dataset_code: str
    series: pd.DataFrame
    observations: pd.DataFrame
    updated_at: datetime | None
    signature: str


SESSIONS = threading.local()


def http_session():
    """One keep-alive connection pool per thread: a TLS handshake per host, not per file."""
    session = getattr(SESSIONS, "session", None)
    if session is None:
        session = SESSIONS.session = requests.Session()
    return session


def http_get(url, user_agent, attempts=5, stream_to=None, method="GET"):
    """GET with retries. Returns the response; with stream_to, the body is written to that path instead."""
    last_error = None
    for attempt in range(attempts):
        try:
            response = http_session().request(method, url, headers={"User-Agent": user_agent, "Accept-Language": "en-US"},
                                        timeout=(30, 300), stream=bool(stream_to))
            if response.status_code == 404:
                raise SourceError(f"404 Not Found: {url}")
            if response.status_code == 403:
                raise SourceError(f"403 Forbidden: {url} (BLS needs a contact email in the User-Agent: set BLS_CONTACT_EMAIL)")
            response.raise_for_status()
            if stream_to:
                with open(stream_to, "wb") as handle:
                    for chunk in response.iter_content(1 << 20):
                        handle.write(chunk)
            elif method == "GET" and response.content[:200].lstrip().lower().startswith((b"<!doctype", b"<html")) \
                    and not url.endswith(("/", ".htm", ".html")):
                raise requests.RequestException(f"HTML page instead of data from {url}")
            return response
        except SourceError:
            raise
        except requests.RequestException as err:
            last_error = err
            time.sleep(min(5 * 2 ** attempt, 120))
    raise SourceError(f"Giving up on {url} after {attempts} attempts: {last_error}")


def parse_ics(text):
    """[(summary, start_utc_naive)] from an iCalendar feed; handles folded lines, TZID=US-Eastern and Z times."""
    text = re.sub(r"\r?\n[ \t]", "", text)
    events = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        summary = re.search(r"^SUMMARY[^:]*:(.*)$", block, re.M)
        start = re.search(r"^DTSTART([^:]*):(\d{8}T\d{6})(Z?)\s*$", block, re.M)
        if not summary or not start:
            continue
        stamp = datetime.strptime(start.group(2), "%Y%m%dT%H%M%S")
        zone = timezone.utc if start.group(3) else EASTERN
        start_utc = stamp.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)
        name = re.sub(r"\\([,;\\])", r"\1", summary.group(1)).replace("\\n", " ").strip()
        events.append((name, start_utc))
    return events


def calendar_from_ics(text, minimum):
    """[(dataset_code, release_at_utc, release names)] for the feed's datasets; same-minute releases share one row."""
    releases = {}
    for name, start in parse_ics(text):
        for code in datasets_for_release(name):
            releases.setdefault((code, start), []).append(name)
    if len(releases) < minimum:
        raise SourceError(f"{NAME} calendar looks wrong: only {len(releases)} dataset releases parsed")
    return [(code, start, " + ".join(dict.fromkeys(names))[:255]) for (code, start), names in sorted(releases.items())]


def dimensions_json(record):
    return json.dumps({k: v for k, v in record.items() if v not in (None, "")}, ensure_ascii=False)


def user_agent():
    email = os.environ.get("BLS_CONTACT_EMAIL")
    if not email:
        raise SourceError("BLS blocks downloads without a contact email in the User-Agent: set BLS_CONTACT_EMAIL")
    return f"coresight-macro-etl/1.0 (contact: {email})"


def listing(code):
    """{file name: (last_modified_utc, size)} from the dataset's directory page."""
    page = http_get(DATASETS[code][1], user_agent()).text
    files = {}
    for stamp, size, name in re.findall(r"(\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s+[AP]M)\s+(\d+)\s+<A HREF=\"[^\"]*\">([^<]+)</A>", page):
        local = datetime.strptime(re.sub(r"\s+", " ", stamp), "%m/%d/%Y %I:%M %p").replace(tzinfo=EASTERN)
        files[name] = (local.astimezone(timezone.utc).replace(tzinfo=None), int(size))
    if f"{code}.series" not in files:
        raise SourceError(f"{code}: directory listing has no {code}.series file")
    return files


def data_file_names(code, files):
    names = sorted((n for n in files if n.startswith(f"{code}.data.") and any(re.fullmatch(p, n) for p in DATA_FILES[code])),
                   key=lambda n: (".data.0." in n, n))
    if not names:
        raise SourceError(f"{code}: no data files match {DATA_FILES[code]}")
    return names


def check_from(code, files):
    used = data_file_names(code, files) + [n for n in files if not n.startswith(f"{code}.data.")]
    return hashlib.sha256(repr(sorted((n, files[n]) for n in used)).encode()).hexdigest(), max(files[n][0] for n in used)


def check(code):
    return check_from(code, listing(code))


def read_table(text_or_path):
    """BLS tab-separated file with padded headers and values, all as strings."""
    table = pd.read_csv(text_or_path, sep="\t", dtype=str, keep_default_na=False, na_values=[], quoting=3)
    table.columns = [c.strip() for c in table.columns]
    table = table.loc[:, [c for c in table.columns if c and not c.startswith("Unnamed")]]
    return table.apply(lambda column: column.str.strip())


def decode_series(code, series, mapping_files):
    """Replace every *_code column with its label from the matching mapping file (e.g. item_code -> cu.item)."""
    decoded = pd.DataFrame(index=series.index)
    for column in series.columns:
        if not column.endswith("_code") or column in NOT_DIMENSIONS:
            continue
        stem = column[:-5]
        decoded[stem] = series[column]
        mapping = next((mapping_files[n] for n in (f"{code}.{stem}", f"{code}.{stem.replace('_', '')}") if n in mapping_files), None)
        if mapping is None or column not in mapping.columns:
            continue
        label = next((c for c in mapping.columns if c.endswith(("_name", "_text", "_title"))),
                     next((c for c in mapping.columns if c != column), None))
        keys = [c for c in mapping.columns if c.endswith("_code") and c in series.columns]
        if column not in keys:
            keys = [column]
        lookup = mapping.drop_duplicates(keys).set_index(keys)[label]
        index = pd.MultiIndex.from_frame(series[keys]) if len(keys) > 1 else series[column]
        decoded[stem] = pd.Series(lookup.reindex(index).to_numpy(), index=series.index).fillna(series[column])
    for column in ("seasonal", "periodicity", "base_period", "base_date", "base_year", "series_name"):
        if column in series.columns and column not in decoded.columns:
            decoded[column] = series[column]
    return decoded


def build_series(code, series, decoded):
    def pick(fields, record):
        return next((record[f] for f in fields if record.get(f) not in (None, "", "-")), None)

    rows = []
    records = decoded.to_dict("records")
    titles = series["series_title"] if "series_title" in series.columns else pd.Series("", index=series.index)
    for series_code, title, record in zip(series.series_id, titles, records):
        seasonal_code = series_code[2] if len(series_code) > 2 else ""
        seasonal = {"S": 1, "U": 0}.get(seasonal_code)
        subject, measure, area = pick(SUBJECT_FIELDS, record), pick(MEASURE_FIELDS, record), pick(AREA_FIELDS, record)
        if not title:
            used = {f for f in SUBJECT_FIELDS + MEASURE_FIELDS + AREA_FIELDS if record.get(f) in (measure, subject, area)}
            extra = [v for k, v in record.items() if k not in used and k not in TITLE_SKIP and v not in (None, "", "-", "N/A")]
            adjustment = {1: "seasonally adjusted", 0: "not seasonally adjusted"}.get(seasonal)
            title = ", ".join(dict.fromkeys(str(p) for p in [measure, subject, area, *extra, adjustment] if p)) or series_code
        kind_text = " ".join(str(v) for v in (title, measure, record.get("ratelevel"), record.get("duration")) if v)
        unit = record.get("base_period") or record.get("base_date") or record.get("base_year")
        rows.append((series_code, title, subject, measure, area, seasonal,
                     "rate" if RATE_PATTERN.search(kind_text) else "level",
                     None if unit in (None, "", "-") else f"base {unit}", dimensions_json(record)))
    return pd.DataFrame(rows, columns=SERIES_COLUMNS)


def parse_data_file(path, series_codes):
    """One LABSTAT data file -> OBSERVATION_COLUMNS with series_code as a categorical over series_codes."""
    raw = pd.read_csv(path, sep="\t", dtype={0: "category", 1: np.int32, 2: "category", 3: str, 4: str},
                      keep_default_na=False, na_values=[], quoting=3)
    raw.columns = ["series_id", "year", "period", "value", "footnote_codes"][:raw.shape[1]]
    codes = raw.series_id.cat.rename_categories([c.strip() for c in raw.series_id.cat.categories])
    periods = raw.period.cat.rename_categories([c.strip() for c in raw.period.cat.categories])
    known = periods.isin(PERIODS.keys())
    if not known.all():
        raise SourceError(f"{os.path.basename(path)}: unknown period codes {sorted(set(periods[~known]))[:5]}")
    frequency = periods.map({p: f for p, (f, _) in PERIODS.items()})
    offset = periods.map({p: o for p, (_, o) in PERIODS.items()}).astype(np.int32)
    value_text = raw.value.str.strip()
    footnotes = raw.footnote_codes.str.strip() if "footnote_codes" in raw.columns else pd.Series("", index=raw.index)
    frame = pd.DataFrame({
        "series_code": codes.cat.set_categories(series_codes),
        "frequency": pd.Categorical(frequency, categories=list(FREQUENCIES)),
        "month": raw.year.astype(np.int32) * 12 + offset,
        "period_code": periods,
        "value": pd.to_numeric(value_text, errors="coerce"),
        "footnote_codes": footnotes.replace("", np.nan).str[:16].astype("category"),
    })
    missing_value = frame.value.isna() & (value_text != "")
    if missing_value.any():   # "-" etc.: keep the marker so a withheld number is distinguishable from a blank
        frame["footnote_codes"] = frame.footnote_codes.astype(object)
        frame.loc[missing_value, "footnote_codes"] = frame.loc[missing_value, "footnote_codes"].fillna("") \
            .radd(value_text[missing_value].str[:4] + " ").str.strip()
    return frame[OBSERVATION_COLUMNS]


def report_coverage(code, series, observations):
    """Warn when a series' loaded history starts after the begin year BLS publishes for it (a missing data file)."""
    if "begin_year" not in series.columns:
        return
    first_year = observations.groupby("series_code", observed=True).month.min() // 12
    begin = pd.to_numeric(series.set_index("series_id").begin_year, errors="coerce")
    short = (first_year > begin.reindex(first_year.index)).sum()
    if short:
        log.warning("%s: %d series start later than their published begin year", code, short)


def fetch(code):
    files = listing(code)
    agent = user_agent()
    base = DATASETS[code][1]
    mapping_names = [n for n in files if n.startswith(f"{code}.") and not n.startswith(f"{code}.data.")
                     and n not in (f"{code}.series", f"{code}.txt", f"{code}.contacts") and files[n][1] < 20_000_000]

    def read_mapping(name):
        try:
            return name, read_table(io.StringIO(http_get(f"{base}{name}", agent).text))
        except (SourceError, pd.errors.ParserError, ValueError):
            return name, None     # documentation-style files that are not tables

    with ThreadPoolExecutor(DOWNLOAD_WORKERS) as pool:
        series_text = pool.submit(lambda: http_get(f"{base}{code}.series", agent).text)
        mapping_files = {name: table for name, table in pool.map(read_mapping, mapping_names) if table is not None}
        series = read_table(io.StringIO(series_text.result()))
    series = series.drop_duplicates("series_id")
    series_frame = build_series(code, series, decode_series(code, series, mapping_files))

    parts = []
    names = data_file_names(code, files)
    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(DOWNLOAD_WORKERS) as pool:
        paths = [os.path.join(folder, name) for name in names]
        start = lambda i: pool.submit(http_get, f"{base}{names[i]}", agent, stream_to=paths[i])
        downloads = [start(i) for i in range(min(DOWNLOAD_WORKERS, len(names)))]
        try:
            for i, path in enumerate(paths):          # parse in published order while the next files download
                downloads[i].result()
                if len(downloads) < len(names):
                    downloads.append(start(len(downloads)))   # at most DOWNLOAD_WORKERS files on disk at once
                parts.append(parse_data_file(path, series_frame.series_code.tolist()))
                os.unlink(path)
        except BaseException:
            pool.shutdown(cancel_futures=True)        # a failed file must not wait for the rest to download
            raise
    observations = pd.concat(parts, ignore_index=True) if len(parts) > 1 else parts[0]
    report_coverage(code, series, observations)
    signature, updated_at = check_from(code, files)
    return Parsed(code, series_frame, observations, updated_at, signature)


def fetch_calendar():
    text = http_get(CALENDAR_URL, user_agent()).text
    return calendar_from_ics(text, minimum=50)


# ============================================================================================================
# 3. TRANSFORM — add year-over-year and period-over-period change, then check the load is sane
# Output: one frame keyed by (series, frequency, month), with yoy_pct and pop_pct for level series.
# ============================================================================================================

def prepare_observations(observations, series_ids, level_ids):
    """Map codes to ids, drop duplicates, add yoy_pct / pop_pct for level series. Returns a frame sorted by key."""
    ids = observations.series_code.map(series_ids)
    unmapped = ids.isna()
    if unmapped.any():
        log.warning("%d observations belong to series missing from the series list; skipped", unmapped.sum())
    frame = observations.loc[~unmapped].copy()
    frame["series_id"] = ids[~unmapped].astype(np.int64)
    freq_rank = frame.frequency.map(FREQUENCIES.index).astype(np.int64)
    frame["key"] = (frame.series_id * 4 + freq_rank) * 32768 + frame.month.astype(np.int64)
    frame = frame.drop_duplicates("key", keep="last").sort_values("key", kind="stable").reset_index(drop=True)

    index = pd.Index(frame.key)
    values = frame.value.to_numpy(dtype=float)
    is_level = frame.series_id.isin(level_ids).to_numpy()
    steps = frame.frequency.map(PERIOD_STEP).to_numpy(dtype=np.int64)
    for column, offset in (("yoy_pct", 12), ("pop_pct", steps)):
        position = index.get_indexer(frame.key.to_numpy() - offset)
        prior = np.where(position >= 0, values[position], np.nan)
        with np.errstate(divide="ignore", invalid="ignore"):
            change = (values - prior) / np.abs(prior) * 100
        valid = is_level & np.isfinite(change)
        frame[column] = np.where(valid, np.clip(np.round(change, 4), -9_999_999_999, 9_999_999_999), np.nan)
    return frame


def series_stats(frame):
    """first/last period, count, latest value and yoy per series; latest uses the most frequent frequency present."""
    frame = frame.assign(rank=frame.key // 32768 % 4)
    primary = frame[frame["rank"] == frame.groupby("series_id")["rank"].transform("min")]
    last = primary.groupby("series_id").tail(1).set_index("series_id")
    grouped = frame.groupby("series_id")
    stats = pd.DataFrame({"first_month": grouped.month.min(), "count": grouped.size()})
    stats = stats.join(last[["month", "value", "yoy_pct"]])
    return stats.reset_index()


def month_to_date(month):
    return f"{month // 12:04d}-{month % 12 + 1:02d}-01"


def fingerprint(frame, columns):
    return pd.util.hash_pandas_object(frame[columns], index=False).to_numpy()


def validate(parsed, previous):
    if parsed.observations.empty or parsed.series.empty:
        raise SourceError(f"{parsed.dataset_code}: parsed zero rows")
    if previous and previous["observation_count"]:
        if len(parsed.observations) < previous["observation_count"] * MIN_ROW_RATIO:
            raise SourceError(f"{parsed.dataset_code}: {len(parsed.observations)} rows vs "
                              f"{previous['observation_count']} loaded before (>10% drop)")
        latest = month_to_date(int(parsed.observations.month.max()))
        if previous["last_period"] and latest < str(previous["last_period"]):
            raise SourceError(f"{parsed.dataset_code}: latest period {latest} is older than loaded {previous['last_period']}")


# ============================================================================================================
# 4. LOAD — write only what changed, keeping a revision history
# Series-year fingerprints decide what is uploaded; every overwritten or deleted value is logged first.
# ============================================================================================================

def connect():
    """Connect to the warehouse. MACRO_DB_PROFILE=DWH switches to the DB_USER_DWH / DB_NAME_DWH account (dwh_stg)."""
    ssl_ca = os.environ.get("DB_SSL_CA_PATH")
    suffix = f"_{os.environ['MACRO_DB_PROFILE'].upper()}" if os.environ.get("MACRO_DB_PROFILE") else ""
    setting = lambda name: os.environ.get(f"{name}{suffix}") or os.environ[name]
    return pymysql.connect(
        host=os.environ["DB_HOST"], user=setting("DB_USER"), password=setting("DB_PASSWORD"),
        database=setting("DB_NAME"), port=int(os.environ.get("DB_PORT", 3306)),
        ssl={"ca": ssl_ca} if ssl_ca else None, local_infile=True, autocommit=False,
        connect_timeout=30, read_timeout=900, write_timeout=900, charset="utf8mb4",
    )


class Tables:
    """Prefixed table names, e.g. t.observation -> census_observation."""

    def __init__(self, prefix):
        self.prefix = prefix

    def __getattr__(self, name):
        return f"{self.prefix}{name}"


def table_prefix():
    return os.environ.get(f"{NAME.upper()}_TABLE_PREFIX", f"{NAME}_")


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def init_db(conn):
    prefix = table_prefix()
    ddl = SCHEMA.replace("{prefix}", prefix)
    ddl = "\n".join(line for line in ddl.splitlines() if not line.strip().startswith("--"))
    with conn.cursor() as cur:
        for statement in filter(None, (s.strip() for s in ddl.split(";"))):
            cur.execute(statement)
    conn.commit()
    log.info("Schema ready with prefix %s", prefix)


def insert_many(cur, sql_head, rows, sql_tail="", chunk=2000):
    """Multi-row INSERT in chunks: one round trip per chunk instead of per row."""
    if not rows:
        return
    placeholder = "(" + ", ".join(["%s"] * len(rows[0])) + ")"
    for start in range(0, len(rows), chunk):
        batch = rows[start:start + chunk]
        cur.execute(f"{sql_head} VALUES {', '.join([placeholder] * len(batch))} {sql_tail}",
                    [value for row in batch for value in row])


def fetch_dict(cur, sql, args=()):
    cur.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def hold_lock(conn, name=None):
    """Make sure this session owns the run lock; a reconnect silently drops it, so take it again or stop."""
    name = name or lock_name()
    with conn.cursor() as cur:
        cur.execute("SELECT IS_USED_LOCK(%s) = CONNECTION_ID()", (name,))
        if cur.fetchone()[0] == 1:
            return
        cur.execute("SELECT GET_LOCK(%s, 0)", (name,))
        if cur.fetchone()[0] != 1:
            raise RuntimeError("Lost the ETL lock after a reconnect and another run now holds it; stopping")


def lock_name():
    return f"{table_prefix()}etl"


def none_if_blank(value, limit):
    if value is None or (isinstance(value, float) and np.isnan(value)) or str(value).strip() == "":
        return None
    return str(value)[:limit]


def upsert_series(cur, t, dataset_code, series):
    """Insert new series and update changed ones only. Returns ({series_code: id}, {level ids})."""
    series = series.assign(meta_hash=[f"{h:016x}" for h in fingerprint(series, SERIES_COLUMNS)])
    cur.execute(f"SELECT series_code, meta_hash FROM {t.series} WHERE dataset_code = %s", (dataset_code,))
    known = dict(cur.fetchall())
    changed = series[[known.get(code) != meta for code, meta in zip(series.series_code, series.meta_hash)]]
    rows = [(r.series_code, dataset_code, str(r.title)[:512], none_if_blank(r.subject, 255), none_if_blank(r.measure, 255),
             none_if_blank(r.area, 255), None if pd.isna(r.seasonally_adjusted) else int(r.seasonally_adjusted),
             r.unit_kind, none_if_blank(r.unit, 64), r.dimensions, r.meta_hash) for r in changed.itertuples(index=False)]
    insert_many(cur, f"""INSERT INTO {t.series} (series_code, dataset_code, title, subject, measure, area,
                                                 seasonally_adjusted, unit_kind, unit, dimensions, meta_hash)""", rows,
                """AS new ON DUPLICATE KEY UPDATE dataset_code = new.dataset_code, title = new.title, subject = new.subject,
                       measure = new.measure, area = new.area, seasonally_adjusted = new.seasonally_adjusted,
                       unit_kind = new.unit_kind, unit = new.unit, dimensions = new.dimensions, meta_hash = new.meta_hash""",
                chunk=1000)
    if rows:
        log.info("%-8s %d series added or changed", dataset_code, len(rows))
    cur.execute(f"SELECT series_code, series_id, unit_kind FROM {t.series} WHERE dataset_code = %s", (dataset_code,))
    fetched = cur.fetchall()
    return {code: sid for code, sid, _ in fetched}, {sid for _, sid, kind in fetched if kind == "level"}


def changed_chunks(cur, t, dataset_code, frame):
    """Compare series-year fingerprints with the stored ones.
    Returns (row mask of frame rows to upload, DataFrame[series_id, year, hash] of chunks to replace; hash NaN = gone)."""
    # Categoricals hash by value, so the fingerprint is the same whatever dtype a parser produced.
    row_hash = fingerprint(frame.assign(period_code=frame.period_code.astype("category"),
                                        footnote_codes=frame.footnote_codes.astype("category")),
                           ["key", "period_code", "value", "footnote_codes", "yoy_pct", "pop_pct"])
    chunk_key = frame.series_id.to_numpy(dtype=np.int64) * 4096 + frame.month.to_numpy(dtype=np.int64) // 12
    order = np.argsort(chunk_key, kind="stable")
    sorted_keys = chunk_key[order]
    starts = np.flatnonzero(np.r_[True, sorted_keys[1:] != sorted_keys[:-1]])
    new = pd.Series(np.bitwise_xor.reduceat(row_hash[order], starts), index=sorted_keys[starts])

    cur.execute(f"""SELECT c.series_id * 4096 + c.year, c.hash FROM {t.chunk} c
                    JOIN {t.series} s ON s.series_id = c.series_id AND s.dataset_code = %s""", (dataset_code,))
    old = pd.Series({key: np.uint64(value) for key, value in cur.fetchall()}, dtype=np.uint64)
    common = new.index.intersection(old.index)
    differs = common[new[common].to_numpy() != old[common].to_numpy()]
    upload_keys = new.index.difference(old.index).union(differs)
    gone_keys = old.index.difference(new.index)
    chunks = pd.DataFrame({"key": np.r_[upload_keys.to_numpy(), gone_keys.to_numpy()].astype(np.int64),
                           "hash": pd.array([int(h) for h in new[upload_keys].to_numpy()] + [None] * len(gone_keys),
                                            dtype="UInt64")})   # float64 would round 64-bit hashes
    chunks["series_id"], chunks["year"] = chunks.key // 4096, chunks.key % 4096
    return np.isin(chunk_key, upload_keys.to_numpy()), chunks


def write_tsv(frame, columns):
    handle = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False, newline="")
    frame[columns].to_csv(handle, sep="\t", header=False, index=False, lineterminator="\n", na_rep="\\N", float_format="%.4f")
    handle.close()
    return handle.name


def load_tsv(cur, path, table, columns, set_clause=""):
    try:
        cur.execute(f"""LOAD DATA LOCAL INFILE %s INTO TABLE {table}
                        FIELDS TERMINATED BY '\\t' LINES TERMINATED BY '\\n' ({', '.join(columns)}) {set_clause}""", (path,))
    finally:
        os.unlink(path)


def merge_batch(cur, t, run_id, rows, chunks):
    """Replace the given series-years with `rows`, logging revisions and removals. Returns (inserted, updated, deleted)."""
    stage, stage_chunk = f"{t.prefix}stage_observation", f"{t.prefix}stage_chunk"
    cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {stage}")
    cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {stage_chunk}")
    cur.execute(f"""CREATE TEMPORARY TABLE {stage} (
                        series_id INT UNSIGNED NOT NULL, frequency CHAR(1) NOT NULL, period_date DATE NOT NULL,
                        period_code CHAR(3) NOT NULL, value DECIMAL(20,4) NULL, footnote_codes VARCHAR(16) NULL,
                        yoy_pct DECIMAL(14,4) NULL, pop_pct DECIMAL(14,4) NULL,
                        PRIMARY KEY (series_id, frequency, period_date)) ENGINE=InnoDB""")
    cur.execute(f"""CREATE TEMPORARY TABLE {stage_chunk} (series_id INT UNSIGNED NOT NULL, year SMALLINT UNSIGNED NOT NULL,
                        hash BIGINT UNSIGNED NULL, PRIMARY KEY (series_id, year)) ENGINE=InnoDB""")
    if len(rows):
        load_tsv(cur, write_tsv(rows, ["series_id", "frequency", "month", "period_code", "value", "footnote_codes", "yoy_pct", "pop_pct"]),
                 stage, ["series_id", "frequency", "@month", "period_code", "value", "footnote_codes", "yoy_pct", "pop_pct"],
                 "SET period_date = MAKEDATE(@month DIV 12, 1) + INTERVAL (@month MOD 12) MONTH")
    load_tsv(cur, write_tsv(chunks, ["series_id", "year", "hash"]), stage_chunk, ["series_id", "year", "hash"])
    cur.execute(f"SELECT COUNT(*) FROM {stage}")
    if cur.fetchone()[0] != len(rows):
        raise SourceError(f"staged row count does not match the {len(rows)} rows sent")

    same_row = "o.series_id = s.series_id AND o.frequency = s.frequency AND o.period_date = s.period_date"
    in_chunk = f"""{stage_chunk} c JOIN {t.observation} o ON o.series_id = c.series_id
                   AND o.period_date >= MAKEDATE(c.year, 1) AND o.period_date < MAKEDATE(c.year + 1, 1)"""
    cur.execute(f"""INSERT INTO {t.observation_revision} (run_id, series_id, frequency, period_date, change_type, old_value, new_value)
                    SELECT %s, s.series_id, s.frequency, s.period_date, 'update', o.value, s.value
                    FROM {stage} s JOIN {t.observation} o ON {same_row}
                    WHERE NOT (o.value <=> s.value)""", (run_id,))
    updated = cur.rowcount
    cur.execute(f"""INSERT INTO {t.observation_revision} (run_id, series_id, frequency, period_date, change_type, old_value)
                    SELECT %s, o.series_id, o.frequency, o.period_date, 'delete', o.value
                    FROM {in_chunk} LEFT JOIN {stage} s ON {same_row} WHERE s.series_id IS NULL""", (run_id,))
    deleted = cur.rowcount
    if deleted:
        cur.execute(f"DELETE o FROM {in_chunk} LEFT JOIN {stage} s ON {same_row} WHERE s.series_id IS NULL")
    cur.execute(f"SELECT COUNT(*) FROM {stage} s LEFT JOIN {t.observation} o ON {same_row} WHERE o.series_id IS NULL")
    inserted = cur.fetchone()[0]
    cur.execute(f"""INSERT INTO {t.observation} (series_id, frequency, period_date, period_code, value, footnote_codes, yoy_pct, pop_pct)
                    SELECT * FROM (
                        SELECT s.series_id, s.frequency, s.period_date, s.period_code, s.value, s.footnote_codes, s.yoy_pct, s.pop_pct
                        FROM {stage} s LEFT JOIN {t.observation} o ON {same_row}
                        WHERE o.series_id IS NULL
                           OR NOT (o.value <=> s.value AND o.footnote_codes <=> s.footnote_codes AND o.period_code = s.period_code
                                   AND o.yoy_pct <=> s.yoy_pct AND o.pop_pct <=> s.pop_pct)
                    ) AS new
                    ON DUPLICATE KEY UPDATE period_code = new.period_code, value = new.value, footnote_codes = new.footnote_codes,
                                            yoy_pct = new.yoy_pct, pop_pct = new.pop_pct""")
    cur.execute(f"DELETE ch FROM {t.chunk} ch JOIN {stage_chunk} c ON c.series_id = ch.series_id AND c.year = ch.year")
    cur.execute(f"INSERT INTO {t.chunk} (series_id, year, hash) SELECT series_id, year, hash FROM {stage_chunk} WHERE hash IS NOT NULL")
    cur.execute(f"DROP TEMPORARY TABLE {stage}")
    cur.execute(f"DROP TEMPORARY TABLE {stage_chunk}")
    return inserted, updated, deleted


def ping_connection(conn):
    """Ensure the connection is alive, reconnecting cleanly without deprecation warnings."""
    if getattr(conn, "_sock", None) is None:
        conn.connect()
    else:
        try:
            conn.ping(reconnect=False)
        except Exception:
            conn.connect()


def merge_observations(conn, t, run_id, dataset_code, frame):
    """Upload changed series-years in batches, each committed with its fingerprints.
    Returns ([inserted, updated, deleted], ids of series that changed)."""
    with conn.cursor() as cur:
        upload, chunks = changed_chunks(cur, t, dataset_code, frame)
    rows = frame[upload]
    log.info("%-8s %d series-years changed: uploading %d of %d rows", dataset_code, len(chunks), len(rows), len(frame))
    totals = np.zeros(3, dtype=np.int64)
    if chunks.empty:
        return totals, set()
    chunks = chunks.sort_values("key").reset_index(drop=True)
    rows_per_chunk = pd.Series(rows.series_id.to_numpy() * 4096 + rows.month.to_numpy() // 12).value_counts()
    batch_of_chunk = (rows_per_chunk.reindex(chunks.key).fillna(0).cumsum().to_numpy() // BATCH_ROWS).astype(np.int64)
    row_keys = rows.series_id.to_numpy() * 4096 + rows.month.to_numpy() // 12
    for batch in np.unique(batch_of_chunk):
        batch_chunks = chunks[batch_of_chunk == batch]
        batch_rows = rows[np.isin(row_keys, batch_chunks.key.to_numpy())]
        ping_connection(conn)
        hold_lock(conn, lock_name())
        with conn.cursor() as cur:
            totals += merge_batch(cur, t, run_id, batch_rows, batch_chunks)
        conn.commit()
        log.info("%-8s batch %d/%d committed (%d rows)", dataset_code, batch + 1, batch_of_chunk.max() + 1, len(batch_rows))
    return totals, set(chunks.series_id.tolist())


def refresh_stats(conn, t, parsed, frame):
    """Update per-series stats for series that changed, drop series with no data, and update the dataset row."""
    stats = series_stats(frame)
    with conn.cursor() as cur:
        table = f"{t.prefix}stage_series_stats"
        cur.execute(f"DROP TEMPORARY TABLE IF EXISTS {table}")
        cur.execute(f"""CREATE TEMPORARY TABLE {table} (series_id INT UNSIGNED PRIMARY KEY, first_period DATE, last_period DATE,
                            n INT UNSIGNED, latest_value DECIMAL(20,4) NULL, latest_yoy_pct DECIMAL(14,4) NULL)""")
        subset = stats   # all series: repairs summaries a run interrupted between batches left stale
        insert_many(cur, f"INSERT INTO {table} (series_id, first_period, last_period, n, latest_value, latest_yoy_pct)",
                    [(int(r.series_id), month_to_date(int(r.first_month)), month_to_date(int(r.month)), int(r.count),
                      None if pd.isna(r.value) else round(float(r.value), 4),
                      None if pd.isna(r.yoy_pct) else float(r.yoy_pct)) for r in subset.itertuples(index=False)], chunk=5000)
        cur.execute(f"""UPDATE {t.series} se JOIN {table} x ON x.series_id = se.series_id
                        SET se.first_period = x.first_period, se.last_period = x.last_period, se.observation_count = x.n,
                            se.latest_value = x.latest_value, se.latest_yoy_pct = x.latest_yoy_pct""")
        cur.execute(f"DROP TEMPORARY TABLE {table}")
        cur.execute(f"SELECT series_id FROM {t.series} WHERE dataset_code = %s", (parsed.dataset_code,))
        empty = sorted(set(r[0] for r in cur.fetchall()) - set(stats.series_id.tolist()))
        for start in range(0, len(empty), 5000):
            ids = empty[start:start + 5000]
            cur.execute(f"DELETE FROM {t.series} WHERE series_id IN ({', '.join(['%s'] * len(ids))})", ids)
        cur.execute(f"""UPDATE {t.dataset} SET series_count = %s, observation_count = %s, first_period = %s, last_period = %s,
                            source_updated_at = %s, content_signature = %s, last_loaded_at = %s, last_checked_at = %s,
                            last_status = 'loaded'
                        WHERE dataset_code = %s""",
                    (len(stats), len(frame), month_to_date(int(stats.first_month.min())), month_to_date(int(stats.month.max())),
                     parsed.updated_at, parsed.signature, utc_now(), utc_now(), parsed.dataset_code))
    conn.commit()
    return len(empty)


def close_abandoned_runs(conn):
    """Mark runs a killed process left 'running'. Called only while holding this agency's lock, so none is live."""
    t = Tables(table_prefix())
    with conn.cursor() as cur:
        cur.execute(f"""UPDATE {t.etl_run} SET status = 'abandoned', finished_at = %s,
                               message = 'the process ended before the run finished'
                        WHERE status = 'running'""", (utc_now(),))
        closed = cur.rowcount
    conn.commit()
    if closed:
        log.warning("Marked %d interrupted run(s) as abandoned", closed)


def start_run(conn, t, dataset_code, trigger):
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO {t.etl_run} (dataset_code, run_trigger, status, started_at) VALUES (%s, %s, 'running', %s)",
                    (dataset_code, trigger, utc_now()))
        run_id = cur.lastrowid
    conn.commit()
    return run_id


def finish_run(conn, t, run_id, status, started, **fields):
    fields.update(status=status, finished_at=utc_now(), duration_ms=int((time.monotonic() - started) * 1000))
    with conn.cursor() as cur:
        cur.execute(f"UPDATE {t.etl_run} SET {', '.join(f'{k} = %s' for k in fields)} WHERE run_id = %s",
                    (*fields.values(), run_id))
    conn.commit()


def load_datasets(conn, codes_with_triggers, force=False):
    results = {}
    for code, trigger in codes_with_triggers.items():
        try:
            results[code] = load_dataset(conn, code, trigger, force)
        except Exception:
            log.exception("%s could not be processed", code)
            results[code] = "failed"
    return results


def load_dataset(conn, dataset_code, trigger="manual", force=False):
    t = Tables(table_prefix())
    started = time.monotonic()
    ping_connection(conn)
    hold_lock(conn, lock_name())
    run_id = start_run(conn, t, dataset_code, trigger)
    try:
        with conn.cursor() as cur:
            rows = fetch_dict(cur, f"SELECT * FROM {t.dataset} WHERE dataset_code = %s", (dataset_code,))
            name, url = DATASETS[dataset_code]
            cur.execute(f"""INSERT INTO {t.dataset} (dataset_code, dataset_name, source_url) VALUES (%s, %s, %s) AS new
                            ON DUPLICATE KEY UPDATE dataset_name = new.dataset_name, source_url = new.source_url""",
                        (dataset_code, name, url))
        conn.commit()
        previous = rows[0] if rows else None

        signature, updated_at = check(dataset_code)
        if previous and previous["content_signature"] == signature and not force:
            with conn.cursor() as cur:
                cur.execute(f"UPDATE {t.dataset} SET last_checked_at = %s, last_status = 'unchanged' WHERE dataset_code = %s",
                            (utc_now(), dataset_code))
            finish_run(conn, t, run_id, "unchanged", started, source_updated_at=updated_at)
            log.info("%-8s unchanged (source files %s)", dataset_code, updated_at)
            return "unchanged"

        parsed = fetch(dataset_code)
        log.info("%-8s parsed %d series, %d observations (%.0fs)", dataset_code, len(parsed.series),
                 len(parsed.observations), time.monotonic() - started)
        if not force:
            validate(parsed, previous)
        observed = set(parsed.observations.series_code.dropna().unique())
        parsed.series = parsed.series[parsed.series.series_code.isin(observed)]   # listed but never published: skip
        ping_connection(conn)
        hold_lock(conn, lock_name())
        with conn.cursor() as cur:
            series_ids, level_ids = upsert_series(cur, t, dataset_code, parsed.series)
        conn.commit()
        frame = prepare_observations(parsed.observations, series_ids, level_ids)
        parsed.observations = None
        (inserted, updated, deleted), _ = merge_observations(conn, t, run_id, dataset_code, frame)
        removed_series = refresh_stats(conn, t, parsed, frame)
        finish_run(conn, t, run_id, "loaded", started, source_updated_at=parsed.updated_at, rows_parsed=len(frame),
                   rows_inserted=int(inserted), rows_updated=int(updated), rows_deleted=int(deleted))
        log.info("%-8s loaded %d rows: +%d new, %d revised, %d removed, %d series dropped (%.0fs)", dataset_code, len(frame),
                 inserted, updated, deleted, removed_series, time.monotonic() - started)
        return "loaded"
    except Exception as err:
        ping_connection(conn)
        conn.rollback()
        log.exception("%s failed", dataset_code)
        with conn.cursor() as cur:
            cur.execute(f"UPDATE {t.dataset} SET last_checked_at = %s, last_status = 'failed' WHERE dataset_code = %s",
                        (utc_now(), dataset_code))
        finish_run(conn, t, run_id, "failed", started, message=f"{type(err).__name__}: {err}"[:60000])
        return "failed"


# ============================================================================================================
# 5. RELEASE CALENDAR AND SCHEDULE — run at the official release minute, never in between
# The calendar comes from the agency itself; each run rewrites its own launchd/cron entries.
# ============================================================================================================

def datasets_for_release(name):
    return next((codes for prefix, codes in RELEASE_DATASETS if name.startswith(prefix)), [])


def refresh_calendar(conn):
    t = Tables(table_prefix())
    releases = fetch_calendar()
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {t.release_calendar} WHERE release_at >= %s", (utc_now() - timedelta(days=1),))
        insert_many(cur, f"INSERT INTO {t.release_calendar} (dataset_code, release_at, release_name, fetched_at)",
                    [(*r, utc_now()) for r in releases],
                    "AS new ON DUPLICATE KEY UPDATE release_name = new.release_name, fetched_at = new.fetched_at")
    conn.commit()
    log.info("Release calendar refreshed: %d dataset releases", len(releases))


def released_datasets(conn, now=None):
    """Datasets with a release in the last 7 days whose source files have not been loaded since."""
    t = Tables(table_prefix())
    now = now or utc_now()
    with conn.cursor() as cur:
        loaded = {r["dataset_code"]: r["source_updated_at"] for r in
                  fetch_dict(cur, f"SELECT dataset_code, source_updated_at FROM {t.dataset}")}
        releases = fetch_dict(cur, f"""SELECT dataset_code, MAX(release_at) release_at FROM {t.release_calendar}
                                       WHERE release_at <= %s AND release_at >= %s GROUP BY dataset_code""",
                              (now + timedelta(minutes=5), now - RELEASE_LOOKBACK))
    return {r["dataset_code"]: r["release_at"] for r in releases
            if r["dataset_code"] in DATASETS
            and (not loaded.get(r["dataset_code"]) or loaded[r["dataset_code"]] < r["release_at"] - timedelta(hours=6))}


def stale_datasets(conn, now=None):
    t = Tables(table_prefix())
    now = now or utc_now()
    with conn.cursor() as cur:
        checked = {r["dataset_code"]: r["last_checked_at"] for r in
                   fetch_dict(cur, f"SELECT dataset_code, last_checked_at FROM {t.dataset}")}
    return [code for code in DATASETS if not checked.get(code) or now - checked[code] >= SWEEP_EVERY]


def run_scheduled(conn, install_target=None, env_file=None):
    t = Tables(table_prefix())
    with conn.cursor() as cur:
        cur.execute(f"SELECT MAX(fetched_at) FROM {t.release_calendar}")
        fetched = cur.fetchone()[0]
    if not fetched or utc_now() - fetched > timedelta(hours=20):
        try:
            refresh_calendar(conn)
        except Exception:
            conn.rollback()
            log.exception("Calendar refresh failed; continuing with the stored calendar")

    results = {}
    pending = released_datasets(conn)
    while pending:
        log.info("Released and not yet loaded: %s", ", ".join(sorted(pending)))
        results.update(load_datasets(conn, {code: "release" for code in pending}))
        pending = released_datasets(conn)
        if not pending:
            break
        if utc_now() > max(pending.values()) + WAIT_FOR_FILES:   # the newest release decides; an old stuck one must not
            log.warning("No new files for %s within %s of release; the weekly sweep will retry", ", ".join(sorted(pending)),
                        WAIT_FOR_FILES)
            break
        time.sleep(RETRY_EVERY.total_seconds())

    stale = [code for code in stale_datasets(conn) if code not in results]
    if stale:
        results.update(load_datasets(conn, {code: "sweep" for code in stale}))
    if not results:
        log.info("Nothing released or stale")
    if install_target:
        install_schedule(conn, install_target, env_file)
    return results


def install_schedule(conn, target, env_file):
    t = Tables(table_prefix())
    with conn.cursor() as cur:
        cur.execute(f"SELECT DISTINCT release_at FROM {t.release_calendar} WHERE release_at > UTC_TIMESTAMP()")
        release_times = [row[0] for row in cur.fetchall()]
    workdir = Path(__file__).resolve().parent
    log_path = log_dir() / f"{NAME}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    times, changed = install_times(release_times, target, env_file, workdir, log_path)
    if target != "print":
        log.info("Schedule %s: %d release runs (next %s) + weekly sweep", "updated" if changed else "unchanged",
                 len(times), times[0] if times else "none")


LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"
RUN_DELAY = timedelta(minutes=2)          # start 2 minutes after the official release minute
SWEEP_WEEKDAY, SWEEP_HOUR_ET = 0, 11      # Mondays 11:00 ET, after the 8:30 / 10:00 releases


def log_dir():
    """Where run logs go. Set ETL_LOG_DIR when installed with pip, so nothing is written into site-packages."""
    return Path(os.environ.get("ETL_LOG_DIR") or Path(__file__).resolve().parent / "logs")


def run_times(release_times, now=None, horizon_days=400):
    """Distinct local run times (naive, machine-local) for upcoming releases given in naive UTC."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    times = set()
    for released in release_times:
        start = released + RUN_DELAY
        if now <= start <= now + timedelta(days=horizon_days):
            times.add(start.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None, second=0))
    return sorted(times)


def sweep_time_local():
    """Local weekday/hour/minute of the weekly sweep (Monday 11:00 ET)."""
    today = datetime.now(EASTERN)
    monday = (today + timedelta(days=(SWEEP_WEEKDAY - today.weekday()) % 7)).replace(hour=SWEEP_HOUR_ET, minute=0,
                                                                                    second=0, microsecond=0)
    local = monday.astimezone()
    return local.isoweekday() % 7, local.hour, local.minute   # launchd/cron: Sunday = 0


def job_label():
    return f"com.coresight.{NAME}-etl"


def cron_markers():
    return f"# BEGIN {NAME}-etl (generated, do not edit)", f"# END {NAME}-etl"


def command(env_file, target):
    """The exact command a scheduled run executes: this file, on this interpreter."""
    args = [sys.executable, "-m", "pipeline", "--only", "bls"]
    if env_file:
        args += ["--env-file", str(Path(env_file).resolve())]
    return args + ["run", "--install", target]


PASSED_VARIABLES = ["BLS_CONTACT_EMAIL", "MACRO_DB_PROFILE", "ETL_LOG_DIR"]   # needed by the job, not stored in the database .env


def passed_environment():
    return {name: os.environ[name] for name in PASSED_VARIABLES if os.environ.get(name)}


def launchd_plist(times, env_file, workdir, log_path):
    weekday, hour, minute = sweep_time_local()
    intervals = [{"Month": t.month, "Day": t.day, "Hour": t.hour, "Minute": t.minute} for t in times]
    intervals.append({"Weekday": weekday, "Hour": hour, "Minute": minute})
    return {
        "Label": job_label(),
        "ProgramArguments": command(env_file, "launchd"),
        "WorkingDirectory": str(workdir),
        "StartCalendarInterval": intervals,
        "EnvironmentVariables": passed_environment(),
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        "ProcessType": "Background",
    }


def cron_block(times, env_file, workdir, log_path):
    weekday, hour, minute = sweep_time_local()
    variables = "".join(f"{k}={shlex.quote(v)} " for k, v in passed_environment().items())
    run = f"cd {workdir} && {variables}{' '.join(command(env_file, 'cron'))} >> {log_path} 2>&1"
    begin, end = cron_markers()
    lines = [begin, f"{minute} {hour} * * {weekday} {run}"]
    lines += [f"{t.minute} {t.hour} {t.day} {t.month} * {run}" for t in times]
    return "\n".join(lines + [end])


def install_launchd(times, env_file, workdir, log_path):
    """Write the plist; reload launchd only when the schedule actually changed. Returns True if changed."""
    plist_path = LAUNCH_AGENTS / f"{job_label()}.plist"
    new = plistlib.dumps(launchd_plist(times, env_file, workdir, log_path))
    if plist_path.exists() and plist_path.read_bytes() == new:
        return False
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(new)
    domain = f"gui/{os.getuid()}"
    reload = f"launchctl bootout {domain}/{job_label()} 2>/dev/null; launchctl bootstrap {domain} {plist_path}"
    if os.environ.get("XPC_SERVICE_NAME") == job_label():
        # Running inside the job itself: reload after this process exits so launchd does not kill it mid-run.
        subprocess.Popen(["/bin/sh", "-c", f"sleep 60; {reload}"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["/bin/sh", "-c", reload], check=False)
    return True


def install_cron(times, env_file, workdir, log_path):
    """Rewrite this job's own block in the user's crontab, leaving every other line alone."""
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    begin, end = cron_markers()
    kept, skipping = [], False
    for line in current.splitlines():
        if line == begin:
            skipping = True
        elif line == end:
            skipping = False
        elif not skipping:
            kept.append(line)
    new = "\n".join(kept + [cron_block(times, env_file, workdir, log_path)]) + "\n"
    if new == current:
        return False
    subprocess.run(["crontab", "-"], input=new, text=True, check=True)
    return True


def install_times(release_times, target, env_file, workdir, log_path):
    times = run_times(release_times)
    if target == "launchd":
        changed = install_launchd(times, env_file, workdir, log_path)
    elif target == "cron":
        changed = install_cron(times, env_file, workdir, log_path)
    else:
        print(cron_block(times, env_file, workdir, log_path))
        changed = False
    return times, changed


# ============================================================================================================
# 6. COMMAND LINE
# init-db | load | run | schedule | calendar | status
# ============================================================================================================

def print_status(conn):
    t = Tables(table_prefix())
    with conn.cursor() as cur:
        rows = fetch_dict(cur, f"""SELECT d.dataset_code, d.last_status, d.series_count, d.observation_count, d.last_period,
                                          d.source_updated_at, d.last_checked_at,
                                          (SELECT MIN(release_at) FROM {t.release_calendar} r
                                           WHERE r.dataset_code = d.dataset_code AND r.release_at > UTC_TIMESTAMP()) next_release
                                   FROM {t.dataset} d ORDER BY d.dataset_code""")
    print(pd.DataFrame(rows).to_string(index=False) if rows else "No datasets loaded yet")


def main(argv=None):
    parser = argparse.ArgumentParser(prog=f"python -m {Path(__file__).stem}", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", help="Load DB settings from this .env file")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db")
    load = sub.add_parser("load")
    load.add_argument("datasets", nargs="*", help=f"Dataset codes: {' '.join(DATASETS)}")
    load.add_argument("--all", action="store_true")
    load.add_argument("--force", action="store_true", help="Reload even if unchanged and skip safety checks")
    run = sub.add_parser("run", help="Scheduler entry point: load new releases, sweep stale datasets, refresh schedule")
    run.add_argument("--install", choices=["launchd", "cron"])
    sched = sub.add_parser("schedule", help="Install exact run times from the official release calendar")
    sched.add_argument("--target", choices=["launchd", "cron", "print"], default="print")
    sub.add_parser("calendar")
    sub.add_parser("status")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if args.env_file:
        load_dotenv(args.env_file, override=False)

    if args.command == "run" and os.environ.get("MACRO_PIPELINE_RUNNING") != "1":
        from pipeline import main as run_pipeline
        forwarded = ["--only", "bls"]
        if args.env_file:
            forwarded += ["--env-file", args.env_file]
        forwarded += ["run"]
        if args.install:
            forwarded += ["--install", args.install]
        return run_pipeline(forwarded)

    conn = connect()
    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 0)", (lock_name(),))
        if cur.fetchone()[0] != 1:
            log.warning("Another %s run holds the lock; exiting", NAME)
            return 0
    try:
        if args.command in ("load", "run"):
            close_abandoned_runs(conn)
        if args.command == "init-db":
            init_db(conn)
        elif args.command == "load":
            codes = list(DATASETS) if args.all else args.datasets
            unknown = [c for c in codes if c not in DATASETS]
            if unknown or not codes:
                parser.error(f"Unknown or missing datasets: {unknown}. Choose from {' '.join(DATASETS)}")
            results = load_datasets(conn, {code: "manual" for code in codes}, args.force)
            return 1 if "failed" in results.values() else 0
        elif args.command == "run":
            return 1 if "failed" in run_scheduled(conn, args.install, args.env_file).values() else 0
        elif args.command == "schedule":
            refresh_calendar(conn)
            install_schedule(conn, args.target, args.env_file)
        elif args.command == "calendar":
            refresh_calendar(conn)
        elif args.command == "status":
            print_status(conn)
        return 0
    finally:
        ping_connection(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT RELEASE_LOCK(%s)", (lock_name(),))
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
