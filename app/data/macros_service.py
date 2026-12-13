"""Cached read-only macros data and a single bounded selected-series export worker."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import os
import queue
import re
import sys
import threading
from uuid import uuid4

import pymysql
import streamlit as st

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from macros import catalog, exports, retail_calcs


# Finest first: cards and the detail view open on the most granular stored frequency.
FREQUENCY_ORDER = 'DWMQSA'
TREND_POINTS = 36


def fineness(frequency):
    position = FREQUENCY_ORDER.find(frequency)
    return position if position >= 0 else len(FREQUENCY_ORDER)


@st.cache_resource(show_spinner=False)
def idle_connections():
    return queue.SimpleQueue()


def read(function, *args, **kwargs):
    """Run one catalog read on a reused read-only connection instead of a new TLS handshake per read."""
    # ponytail: unbounded idle pool sized by peak concurrent reads; add a cap if sessions grow past dozens.
    idle = idle_connections()
    for attempt in range(2):
        try:
            conn = idle.get_nowait()
        except queue.Empty:
            conn = catalog.connect_readonly()
        try:
            result = function(*args, conn=conn, **kwargs)
            conn.rollback()  # end the read snapshot so the next reader sees fresh rows
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError):
            conn.close()  # server dropped an idle connection: retry once on a new one
            if attempt:
                raise
            continue
        except Exception:
            conn.close()
            raise
        idle.put(conn)
        return result


def trends(source, series_ids, conn):
    """Last TREND_POINTS stored values per series (finest frequency), oldest first, for the card sparklines.

    `conn` must already be prepared read-only by a catalog read in the same call (measures)."""
    source, _, ids, _, _ = catalog.validate_scope(source, series_ids=series_ids)
    census = source == 'census'
    frequency = 's.frequency' if census else 'o.frequency'
    join = 'JOIN census_series s ON s.series_id=o.series_id' if census else ''
    sql = f"""SELECT series_id, frequency, date, value, yoy_pct FROM (
        SELECT o.series_id, {frequency} AS frequency, o.period_date AS date, o.value, o.yoy_pct,
               ROW_NUMBER() OVER (PARTITION BY o.series_id, {frequency} ORDER BY o.period_date DESC) AS n
        FROM {source}_observation o {join}
        WHERE o.series_id IN ({','.join(['%s'] * len(ids))}) AND o.value IS NOT NULL) t
        WHERE n <= %s ORDER BY series_id, date"""
    found = {}
    for row in catalog.stream(conn, sql, (*ids, TREND_POINTS)):
        found.setdefault(row['series_id'], {}).setdefault(row['frequency'], []).append(catalog.serializable(row))
    result = {}
    for series_id, by_frequency in found.items():
        usable = [f for f in by_frequency if len(by_frequency[f]) > 1] or list(by_frequency)
        best = min(usable, key=fineness)
        result[series_id] = {'frequency': best, 'points': by_frequency[best]}
    return result


# Coverage carries each dataset's content signature; the other reads take it as `version`, so a new load
# changes the cache key at once and an unchanged dataset is served from memory without touching the database.
@st.cache_data(ttl=300, max_entries=1, show_spinner=False)
def coverage():
    return read(catalog.coverage)


@st.cache_data(ttl=3600, max_entries=64, show_spinner=False)
def sectors(source, dataset, version=None):
    return read(catalog.sectors, source, dataset)


# What a measure's seasonally adjusted and unadjusted series share. FRED stores each concept one way only and
# BEA leaves the adjustment unset, so their series never pair.
PAIR_KEYS = {
    'census': "CONCAT_WS('|', s.category_code, s.measure_code, s.geo_code, s.frequency)",
    # BLS codes differ only in the seasonal letter (CES/CEU, CUSR/CUUR); LN also in the digit after it (LNS14/LNU04).
    'bls': "CONCAT(LEFT(s.series_code, 2), SUBSTRING(s.series_code, IF(LEFT(s.series_code, 2)='LN', 5, 4)))",
}


def measures(source, dataset, after, sector, conn, limit=50):
    """One page of cards: one per measure, the seasonally adjusted series first, its unadjusted twin in `twins`.

    A key pairs only when it holds exactly one adjusted and one unadjusted series; anything else stays separate."""
    source, dataset, _, _, _ = catalog.validate_scope(source, dataset)
    clause, params = catalog.series_filter(source, dataset)
    if sector is not None:
        clause += f" AND s.{'category_code' if source == 'census' else 'subject'}=%s"
        params.append(sector)
    if source == 'census':
        clause += ' AND ' + catalog.CENSUS_HEADLINE
    key = PAIR_KEYS.get(source, 'CAST(s.series_id AS CHAR)')
    sql = f"""SELECT MIN(series_id) AS first_id, MAX(IF(sa=1, series_id, NULL)) AS sa_id, MAX(IF(sa=0, series_id, NULL)) AS nsa_id FROM (
        SELECT s.series_id, s.seasonally_adjusted AS sa,
               IF(COUNT(*) OVER w = 2 AND SUM(s.seasonally_adjusted=1) OVER w = 1 AND SUM(s.seasonally_adjusted=0) OVER w = 1,
                  {key}, CONCAT('#', s.series_id)) AS measure
        FROM {source}_series s WHERE {clause} WINDOW w AS (PARTITION BY {key})) t
        GROUP BY measure HAVING first_id > %s ORDER BY first_id LIMIT %s"""
    with catalog.connection(conn) as db:
        groups = list(catalog.stream(db, sql, (*params, int(after), limit + 1)))
        has_more = len(groups) > limit
        groups = groups[:limit]
        shown = [group['sa_id'] or group['first_id'] for group in groups]
        twins = {group['sa_id']: group['nsa_id'] for group in groups if group['sa_id'] and group['nsa_id']}
        ids = shown + list(twins.values())
        rows = {}
        if ids:
            where, values = catalog.series_filter(source, series_ids=ids)
            rows = {row['id']: {'source': source, **catalog.serializable(row)}
                    for row in catalog.stream(db, f"SELECT {catalog.series_select(source)} FROM {source}_series s WHERE {where}", values)}
        return {'rows': [rows[i] for i in shown], 'twins': {sa: rows[nsa] for sa, nsa in twins.items()},
                'next_after': groups[-1]['first_id'] if has_more else None, 'has_more': has_more,
                'trends': trends(source, shown, db) if shown else {}}


@st.cache_data(ttl=3600, max_entries=64, show_spinner=False)
def browse(source, dataset, after=0, sector=None, version=None):
    return read(measures, source, dataset, after, sector)


@st.cache_data(ttl=3600, max_entries=64, show_spinner=False)
def history(source, series_id, version=None):
    return read(catalog.history, source, series_id)


@st.cache_data(ttl=3600, max_entries=4, show_spinner=False)
def retail_inflation(version=None):
    """Coresight's monthly retail-inflation estimate from 2021 (macros/retail_calcs.py); `version` = BLS CPI's signature."""
    return read(retail_calcs.retail_inflation_history)


@st.cache_data(ttl=3600, max_entries=4, show_spinner=False)
def imports(version=None):
    """FT-900 Exhibit 8 imports by end-use group and commodity; `version` = FT900's signature."""
    return read(retail_calcs.imports_by_category)


def table_list(conn):
    """Every BEA table the NIPA load holds, in table-number order: [{id, title}]."""
    sql = 'SELECT table_id AS id, MAX(table_title) AS title FROM bea_table_line GROUP BY table_id'
    with catalog.connection(conn) as db:
        tables = list(catalog.stream(db, sql))
    def number(table):  # "Table 2.4.5U. Personal…" -> [2, 4, 5]; untitled tables last
        found = re.match(r'Table ([\d.]+)', table['title'] or '')
        return [int(n) for n in re.findall(r'\d+', found.group(1))] if found else [999]
    return sorted(tables, key=lambda t: (number(t), t['id']))


def table_lines(table_id, conn):
    """One BEA table as published: its lines in order, each {line, code, title, unit, scale, values {frequency: {date: value}}}."""
    if not re.fullmatch(r'[A-Z0-9]{1,16}', table_id):
        raise ValueError('invalid BEA table id')
    sql = """SELECT t.line_no, t.series_code, s.title, s.unit, JSON_UNQUOTE(JSON_EXTRACT(s.dimensions, '$.scale')) AS scale,
                    o.frequency, o.period_date, o.value
             FROM bea_table_line t JOIN bea_series s ON s.series_code = t.series_code
             JOIN bea_observation o ON o.series_id = s.series_id
             WHERE t.table_id = %s ORDER BY t.line_no"""
    lines = {}
    with catalog.connection(conn) as db:
        for row in catalog.stream(db, sql, (table_id,)):
            line = lines.setdefault((row['line_no'], row['series_code']), {
                'line': row['line_no'], 'code': row['series_code'], 'title': row['title'], 'unit': row['unit'],
                'scale': row['scale'], 'values': {}})
            value = None if row['value'] is None else float(row['value'])
            line['values'].setdefault(row['frequency'], {})[row['period_date'].isoformat()] = value
    return list(lines.values())


@st.cache_data(ttl=3600, max_entries=4, show_spinner=False)
def bea_tables(version=None):
    return read(table_list)


@st.cache_data(ttl=3600, max_entries=16, show_spinner=False)
def bea_table(table_id, version=None):
    return read(table_lines, table_id)


class ExportWorker:
    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='macros-excel')
        self.lock = threading.Lock()
        self.jobs = {}

    def submit(self, source, dataset, series_id, start=None, end=None, companions=()):
        series_ids = [series_id, *companions]
        catalog.validate_scope(source, dataset, series_ids, start, end)
        with self.lock:
            active = sum(j['status'] in ('queued', 'running') for j in self.jobs.values())
            if active >= 8:
                raise ValueError('The Excel queue is full. Retry after a download finishes.')
            finished = [key for key, item in self.jobs.items() if item['status'] in ('ready', 'failed')]
            while len(self.jobs) >= 128 and finished:
                old = self.jobs.pop(finished.pop(0))
                Path(old['path']).unlink(missing_ok=True)
            key = uuid4().hex
            folder = Path(os.environ.get('MACROS_EXPORT_DIR') or os.environ.get('MACRO_EXPORT_DIR') or _ROOT / '.cache' / 'macros' / 'exports')
            folder.mkdir(parents=True, exist_ok=True)
            job = dict(id=key, status='queued', source=source, dataset=dataset, series_id=series_id, series_ids=series_ids,
                       start=str(start) if start else None, end=str(end) if end else None,
                       created_at=datetime.now(timezone.utc).isoformat(), path=str(folder / (key + '.xlsx')))
            self.jobs[key] = job
            self.executor.submit(self._build, key)
        return key

    def _build(self, key):
        with self.lock:
            job = dict(self.jobs[key])
            self.jobs[key]['status'] = 'running'
        try:
            manifest = exports.export_workbook(job['path'], source=job['source'], dataset=job['dataset'],
                                               series_ids=job['series_ids'], start=job['start'], end=job['end'])
            with self.lock:
                self.jobs[key].update(status='ready', manifest=manifest)
        except Exception as exc:
            with self.lock:
                self.jobs[key].update(status='failed', error=f'{type(exc).__name__}: {exc}')

    def get(self, key):
        with self.lock:
            value = self.jobs.get(key)
            return dict(value) if value else None


@st.cache_resource(show_spinner=False)
def export_worker():
    return ExportWorker()
