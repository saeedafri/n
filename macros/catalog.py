"""Bounded catalogue reads and full native history from the staging warehouse."""
from collections import deque
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
import os
import re

import pymysql

DATABASE = "coresight_market_data_stg"
SOURCES = ("census", "bls", "bea", "fred")
STEPS = {"M": 1, "Q": 3, "S": 6, "A": 12}
POP_LABELS = {"M": "MoM", "Q": "QoQ", "S": "half-year", "A": "annual"}


def validate_scope(source, dataset=None, series_ids=None, start=None, end=None):
    source = str(source).lower()
    if source not in (*SOURCES, "all"):
        raise ValueError("source must be census, bls, bea, fred or all")
    if dataset is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", str(dataset)):
        raise ValueError("invalid dataset code")
    ids = None
    if series_ids is not None:
        if source == "all":
            raise ValueError("series_ids requires one source")
        ids = list(series_ids)
        if not ids or len(ids) > 5000 or any(isinstance(i, bool) or not str(i).isdigit() or int(i) < 1 for i in ids):
            raise ValueError("series_ids must contain 1 to 5000 positive integers")
        ids = list(dict.fromkeys(int(i) for i in ids))
    def parsed(value):
        if value is None or value == "":
            return None
        try:
            return date.fromisoformat(str(value))
        except ValueError as exc:
            raise ValueError("dates must use YYYY-MM-DD") from exc
    first, last = parsed(start), parsed(end)
    if first and last and first > last:
        raise ValueError("start must be no later than end")
    return source, dataset, ids, first, last


def connect_readonly():
    """Use the ETL's credential profile, disabling local files and all SQL writes."""
    from .config import connection_kwargs
    conn = pymysql.connect(**connection_kwargs(readonly=True))
    try:
        _prepare(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _prepare(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        selected = next(iter(row.values())) if isinstance(row, dict) else row[0]
        if selected != DATABASE:
            raise ValueError(f"macro reads require database {DATABASE}")
        cur.execute("SET SESSION TRANSACTION READ ONLY")


@contextmanager
def connection(conn=None):
    owned = conn is None
    conn = connect_readonly() if owned else conn
    if not owned:
        _prepare(conn)
    try:
        yield conn
    finally:
        if owned:
            conn.rollback()
            conn.close()


def serializable(row):
    return {key: value.isoformat() if isinstance(value, (date, datetime)) else float(value) if isinstance(value, Decimal) else value
            for key, value in row.items()}


def stream(conn, sql, params=()):
    with conn.cursor(pymysql.cursors.SSDictCursor) as cur:
        cur.execute(sql, params)
        while True:
            batch = cur.fetchmany(1000)
            if not batch:
                break
            yield from batch


def series_select(source):
    if source == "census":
        return """s.series_id AS id,
            CONCAT_WS(':', s.program_code,s.category_code,s.measure_code,s.geo_code,s.seasonally_adjusted) AS code,
            CONCAT_WS(' / ',s.category_desc,s.measure_desc,s.geo_desc) AS title,
            s.program_code AS dataset, s.unit,s.seasonally_adjusted AS sa,
            CASE WHEN s.measure_kind <> 'value' THEN 'error' WHEN s.unit='PCT' THEN 'rate'
                 WHEN s.unit='RATIO' THEN 'ratio' ELSE 'level' END AS unit_kind,
            s.first_period,s.last_period,s.observation_count,s.latest_value,s.latest_yoy_pct AS latest_yoy,
            s.frequency,s.category_code,s.category_desc,s.category_level,s.category_sort,
            s.measure_code,s.measure_desc,s.measure_kind,s.geo_code,s.geo_desc"""
    return """s.series_id AS id,s.series_code AS code,s.title,s.dataset_code AS dataset,
        s.unit,s.seasonally_adjusted AS sa,s.unit_kind,s.first_period,s.last_period,
        s.observation_count,s.latest_value,s.latest_yoy_pct AS latest_yoy,
        s.subject,s.measure,s.area,s.dimensions"""


def series_filter(source, dataset=None, series_ids=None, alias="s"):
    parts, params = ["1=1"], []
    if dataset is not None:
        column = "program_code" if source == "census" else "dataset_code"
        parts.append(f"{alias}.{column}=%s")
        params.append(dataset)
    if series_ids is not None:
        parts.append(f"{alias}.series_id IN ({','.join(['%s'] * len(series_ids))})")
        params.extend(series_ids)
    return " AND ".join(parts), params


def coverage(conn=None):
    result = []
    with connection(conn) as db:
        for source in SOURCES:
            table, code, name = ("program", "program_code", "program_name") if source == "census" else ("dataset", "dataset_code", "dataset_name")
            period = "r.reference_period" if source == "census" else "NULL"
            calendar = f"FROM {source}_release_calendar r WHERE r.{code}=d.{code}"
            # Agencies build files before the release minute (FT900 zips the day before): ours went public at the next release.
            released = (f"{calendar} AND r.release_at BETWEEN d.source_updated_at AND "
                        f"LEAST(d.source_updated_at + INTERVAL 2 DAY, d.last_loaded_at) ORDER BY r.release_at LIMIT 1")
            sql = f"""SELECT {code} AS code,{name} AS name,series_count,observation_count,
                first_period,last_period,last_loaded_at,last_status,source_url,source_updated_at,
                COALESCE((SELECT r.release_at {released}), source_updated_at) AS released_at,
                (SELECT {period} {released}) AS released_period,
                (SELECT MIN(r.release_at) {calendar} AND r.release_at>UTC_TIMESTAMP()) AS next_release_at,
                {"content_sha256" if source == "census" else "content_signature"} AS content_signature
                FROM {source}_{table} d ORDER BY {code}"""
            for row in stream(db, sql):
                result.append({"source": source, "dataset": row["code"], **serializable(row)})
    return result


def sectors(source, dataset, conn=None):
    """Sector choices for one dataset: Census categories in release order, else the series subject."""
    source, dataset, _, _, _ = validate_scope(source, dataset)
    if source == "census":
        sql = """SELECT category_code AS code, MIN(category_desc) AS name FROM census_series
            WHERE program_code=%s GROUP BY category_code ORDER BY MIN(category_sort), category_code"""
    else:
        sql = f"""SELECT subject AS code, subject AS name FROM {source}_series
            WHERE dataset_code=%s AND subject<>'' GROUP BY subject ORDER BY subject"""
    with connection(conn) as db:
        return list(stream(db, sql, (dataset,)))


# A Census headline series owns its published percent change (MPC<code> monthly, P<code> otherwise)
# and its sampling errors (E_<code>); the selector lists the headline only.
CENSUS_HEADLINE = """s.measure_kind='value' AND NOT (s.unit='PCT' AND EXISTS (
    SELECT 1 FROM census_series b WHERE b.program_code=s.program_code AND b.category_code=s.category_code
    AND b.geo_code=s.geo_code AND b.seasonally_adjusted=s.seasonally_adjusted
    AND s.measure_code IN (CONCAT('MPC', b.measure_code), CONCAT('P', b.measure_code))))"""


def census_companions(conn, series):
    code = series["measure_code"]
    codes = [f"MPC{code}", f"P{code}", f"E_{code}", f"E_MPC{code}", f"E_P{code}"]
    return list(stream(conn, f"""SELECT series_id AS id, measure_kind, unit FROM census_series
        WHERE program_code=%s AND category_code=%s AND geo_code=%s AND seasonally_adjusted=%s
        AND measure_code IN ({','.join(['%s'] * len(codes))})""",
        (series["dataset"], series["category_code"], series["geo_code"], series["sa"], *codes)))


def browse(source, dataset=None, after=0, limit=50, sa=None, sector=None, headline=False, conn=None):
    source, dataset, _, _, _ = validate_scope(source, dataset)
    if source == "all":
        raise ValueError("browse requires one source")
    if isinstance(after, bool) or not str(after).isdigit():
        raise ValueError("after must be a nonnegative integer")
    if isinstance(limit, bool) or not str(limit).isdigit() or not 1 <= int(limit) <= 500:
        raise ValueError("limit must be between 1 and 500")
    if sa not in (None, 0, 1, False, True):
        raise ValueError("sa must be 0 or 1")
    if sector is not None and (not isinstance(sector, str) or not 0 < len(sector) <= 512):
        raise ValueError("sector must be 1 to 512 characters")
    clause, params = series_filter(source, dataset)
    clause += " AND s.series_id>%s"
    params.append(int(after))
    if sa is not None:
        clause += " AND s.seasonally_adjusted=%s"
        params.append(int(sa))
    if sector is not None:
        clause += f" AND s.{'category_code' if source == 'census' else 'subject'}=%s"
        params.append(sector)
    if headline and source == "census":
        clause += " AND " + CENSUS_HEADLINE
    with connection(conn) as db:
        rows = list(stream(db, f"SELECT {series_select(source)} FROM {source}_series s WHERE {clause} ORDER BY s.series_id LIMIT %s", (*params, int(limit) + 1)))
    has_more = len(rows) > int(limit)
    rows = [{"source": source, **serializable(row)} for row in rows[:int(limit)]]
    return {"rows": rows, "next_after": rows[-1]["id"] if has_more else None,
            "has_more": has_more, "source": source, "dataset": dataset}


def observations_sql(source, dataset=None, series_ids=None, start=None, end=None):
    clause, params = series_filter(source, dataset, series_ids)
    # Include one calendar year before a requested range so rate differences remain date-aware.
    if start:
        prior = date(start.year - 1, start.month, min(start.day, 28)) if start.year > 1 else start
        clause += " AND o.period_date>=%s"
        params.append(prior)
    if end:
        clause += " AND o.period_date<=%s"
        params.append(end)
    freq = "s.frequency" if source == "census" else "o.frequency"
    flag = "o.value_flag" if source == "census" else "o.footnote_codes"
    period_code = "NULL" if source == "census" else "o.period_code"
    dataset_col = "s.program_code" if source == "census" else "s.dataset_code"
    kind = "CASE WHEN s.measure_kind <> 'value' THEN 'error' WHEN s.unit='PCT' THEN 'rate' WHEN s.unit='RATIO' THEN 'ratio' ELSE 'level' END" if source == "census" else "s.unit_kind"
    return f"""SELECT s.series_id,{dataset_col} AS dataset,{freq} AS frequency,
        {kind} AS unit_kind,o.period_date AS date,{period_code} AS period_code,
        o.value,{flag} AS flags,o.yoy_pct,o.pop_pct
        FROM {source}_series s JOIN {source}_observation o ON o.series_id=s.series_id
        WHERE {clause} ORDER BY s.series_id,{freq},o.period_date""", params


def changed_rows(rows):
    """Compute exact calendar changes with at most 13 monthly entries per group."""
    previous_group, window = None, deque()
    for original in rows:
        row = dict(original)
        group = (row["series_id"], row["frequency"])
        if group != previous_group:
            window.clear()
            previous_group = group
        period = row["date"]
        if isinstance(period, str):
            period = date.fromisoformat(period)
            row["date"] = period
        month = period.year * 12 + period.month
        while window and month - window[0][0] > 12:
            window.popleft()
        by_month = dict(window)
        row["yoy_diff"] = row["pop_diff"] = None
        if row["unit_kind"] in ("rate", "ratio") and row["value"] is not None:
            for field, step in (("yoy_diff", 12), ("pop_diff", STEPS.get(row["frequency"]))):
                prior = by_month.get(month - step) if step else None
                if prior is not None:
                    row[field] = row["value"] - prior
        row["change_unit"] = "pp" if row["unit_kind"] == "rate" else "ratio points" if row["unit_kind"] == "ratio" else "%"
        row["pop_label"] = POP_LABELS.get(row["frequency"], "previous period")
        window.append((month, row["value"]))
        yield row


def history(source, series_id, conn=None, start=None, end=None):
    source, _, ids, first, last = validate_scope(source, series_ids=[series_id], start=start, end=end)
    with connection(conn) as db:
        metadata = list(stream(db, f"SELECT {series_select(source)} FROM {source}_series s WHERE s.series_id=%s", (ids[0],)))
        if not metadata:
            raise ValueError("series not found")
        sql, params = observations_sql(source, series_ids=ids, start=first, end=last)
        points = [serializable(row) for row in changed_rows(stream(db, sql, params)) if not first or row["date"] >= first]
        companions = census_companions(db, metadata[0]) if source == "census" else []
        published = next((c["id"] for c in companions if c["measure_kind"] == "value" and c["unit"] == "PCT"), None)
        if published:
            values = {row["date"].isoformat(): row["value"] for row in stream(db,
                      "SELECT period_date AS date, value FROM census_observation WHERE series_id=%s", (published,))}
            for point in points:
                value = values.get(point["date"])
                point["published_pct"] = float(value) if value is not None else None
    return {"source": source, "series": serializable(metadata[0]), "metadata": serializable(metadata[0]), "points": points,
            "companions": [c["id"] for c in companions],
            "start": first.isoformat() if first else None, "end": last.isoformat() if last else None}


def export_observations(conn, source, dataset=None, series_ids=None, start=None, end=None):
    """Read bounded series batches, then primary-key observation ranges without a global join sort."""
    after = 0
    clause, params = series_filter(source, dataset, series_ids)
    while True:
        metadata = list(stream(conn,
            f"SELECT {series_select(source)} FROM {source}_series s WHERE {clause} AND s.series_id>%s ORDER BY s.series_id LIMIT 1000",
            (*params, after)))
        if not metadata:
            break
        by_id = {row["id"]: row for row in metadata}
        after = metadata[-1]["id"]
        ids = list(by_id)
        where, arguments = [f"o.series_id IN ({','.join(['%s'] * len(ids))})"], ids
        if start:
            prior = date(start.year - 1, start.month, min(start.day, 28)) if start.year > 1 else start
            where.append("o.period_date>=%s")
            arguments.append(prior)
        if end:
            where.append("o.period_date<=%s")
            arguments.append(end)
        native_freq = "" if source == "census" else "o.frequency,"
        flags = "o.value_flag" if source == "census" else "o.footnote_codes"
        period_code = "NULL" if source == "census" else "o.period_code"
        order = "o.series_id,o.period_date" if source == "census" else "o.series_id,o.frequency,o.period_date"
        sql = f"""SELECT o.series_id,{native_freq}o.period_date AS date,{period_code} AS period_code,
            o.value,{flags} AS flags,o.yoy_pct,o.pop_pct FROM {source}_observation o FORCE INDEX (PRIMARY)
            WHERE {' AND '.join(where)} ORDER BY {order}"""
        for row in stream(conn, sql, arguments):
            series = by_id[row["series_id"]]
            row["dataset"], row["unit_kind"] = series["dataset"], series["unit_kind"]
            if source == "census":
                row["frequency"] = series["frequency"]
            yield row
