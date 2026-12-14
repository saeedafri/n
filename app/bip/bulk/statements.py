"""Wave 8 (w8-a): Income Statement, Balance Sheet, Cash Flow, Ratios and Key Stats (annual + quarterly, views and
bases) and the company header, from the bulk `tables` (bip/bulk/__init__.py) with no database access.

How: Wave 7's build_company code makes each doc (MIP's own tab branches, BIP's vendored publisher/base.py), so the
docs are the parity oracle's by construction. While a view function runs, every SQL statement MIP's repository sends
(`db_manager.execute_query_readonly`) is answered from the frames in memory by `answer`, a small evaluator for the
statement shapes those functions use (SELECT [DISTINCT] columns / MAX(CASE ...) pivots / literals FROM one table WHERE
ANDed conditions [GROUP BY] [ORDER BY] [LIMIT]); values come back with the types PyMySQL gives (date, datetime, int,
Decimal, float, str, None). Any other statement, or any other way to the database, raises: a doc is never built
from a half-answered page. MIP's in-memory caches are cleared when the company or the frames change, and its disk
cache (@persistent) is bypassed while a view runs. Per company the frames are sliced once (tables.of) and turned into
rows once; a company's renders are shared by its views and bases.
"""
from __future__ import annotations

import bisect
import html as htmlmod
import json
import logging
import re
import threading
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache

import numpy as np
import pandas as pd

from bip import store

log = logging.getLogger("bip.bulk.statements")

# MIP's SQL table → the bulk frame holding its rows
FRAMES = {
    "coreiq_companies": "companies", "coreiq_av_company_overview": "av_overview", "coreiq_yf_company_overview": "yf_overview",
    "coreiq_av_time_series_daily": "av_prices", "coreiq_yf_time_series_daily": "yf_prices",
    "coreiq_av_shares_outstanding": "av_shares", "coreiq_yf_shares_outstanding": "yf_shares", "coreiq_av_forex_daily": "forex",
    "coreiq_av_financials_income_statement": "av_income", "coreiq_av_financials_balance_sheet": "av_balance",
    "coreiq_av_financials_cash_flow": "av_cash", "coreiq_yf_financials_income_statement": "yf_income",
    "coreiq_yf_financials_balance_sheet": "yf_balance", "coreiq_yf_financials_cash_flow": "yf_cash",
    "coreiq_av_financials_earnings_estimates": "av_estimates", "coreiq_yf_financials_earnings_estimates": "yf_estimates",
    "coreiq_model_forecasts": "forecasts", "coreiq_model_forecasts_quarterly": "forecasts_q",
}
CONSTANT = {"forecasts": {"metric": "total_revenue"}, "forecasts_q": {"metric": "total_revenue"},   # filtered at load
            "av_balance_raw": {"report_type": "annual"}}
# column types in the database (the frames hold float64 / datetime64): what PyMySQL returns for them
DECIMAL = {"adj_close", "close", "high", "low", "mape", "open", "value_millions"}
DOUBLE = {"analyst_target_price", "dividend_yield", "eps", "pe_ratio", "value", "numeric_value", "eps_est_analyst_count", "eps_est_avg",
          "eps_est_avg_30d_ago", "eps_est_avg_60d_ago", "eps_est_avg_7d_ago", "eps_est_avg_90d_ago", "eps_est_high",
          "eps_est_low", "eps_rev_down_30d", "eps_rev_down_7d", "eps_rev_up_30d", "eps_rev_up_7d", "rev_est_analyst_count",
          "rev_est_avg", "rev_est_high", "rev_est_low"}
DATETIME = {"computed_at", "data_inserted_at", "extracted_at", "fetched_at_utc", "ingested_at"}
TICKER_KEYS = {"ticker", "yf_symbol"}


class Unanswered(RuntimeError):
    """A statement (or a database call) the frames cannot answer."""


# ── the statements: parsed once per text ────────────────────────────────────────────────────────────────────────────
STATEMENT = re.compile(r"SELECT (?P<distinct>DISTINCT )?(?P<items>.+?) FROM (?P<table>\w+)(?: (?!WHERE\b|GROUP\b|ORDER\b|LIMIT\b)\w+)?"
                       r"(?: WHERE (?P<where>.+?))?(?: GROUP BY (?P<group>[\w.]+))?(?: ORDER BY (?P<order>.+?))?"
                       r"(?: LIMIT (?P<limit>\d+))?$", re.I | re.S)
PIVOT = re.compile(r"MAX\(CASE WHEN line_item (?:= '([^']*)'|IN \(([^)]*)\)) THEN value END\) as (\w+)$", re.I)
LITERAL = re.compile(r"'([^']*)' as (\w+)$", re.I)
COALESCE = re.compile(r"COALESCE\(([\w.]+), ([\w.]+)\)(?: AS (\w+))?$", re.I)
COLUMN = re.compile(r"([\w.]+)(?: as (\w+))?$", re.I)
VALUE = r"(TRIM\(:\w+\)|YEAR\(:\w+\)|:\w+|'[^']*'|-?\d+(?:\.\d+)?)"
CONDITIONS = [
    ("empty", re.compile(r"\(([\w.]+) IS NULL OR \1 = ''\)", re.I)),
    ("in", re.compile(r"(LOWER\()?([\w.]+)\)? IN \(([^)]*)\)", re.I)),
    ("between", re.compile(r"([\w.]+) BETWEEN " + VALUE + " AND " + VALUE, re.I)),
    ("notnull", re.compile(r"([\w.]+) IS NOT NULL", re.I)),
    ("coalesce", re.compile(r"COALESCE\(([\w.]+), ([\w.]+)\) (<=|>=|<>|!=|=|<|>) " + VALUE, re.I)),
    ("compare", re.compile(r"([\w.]+) (<=|>=|<>|!=|=|<|>) " + VALUE, re.I)),
]


def bare(name: str) -> str:
    return name.split(".")[-1]


def strings(listed: str) -> list:
    return re.findall(r"'([^']*)'", listed)


def value_of(token: str):
    """(kind, payload) of a value in a condition: a parameter (plain / TRIM / YEAR), a string or a number."""
    if m := re.fullmatch(r"(TRIM|YEAR)\(:(\w+)\)", token, re.I):
        return m[1].upper(), m[2]
    if token.startswith(":"):
        return "param", token[1:]
    if token.startswith("'"):
        return "const", token[1:-1]
    return "const", float(token) if "." in token else int(token)


@lru_cache(maxsize=512)
def parse(sql: str) -> dict:
    text = re.sub(r"\s+", " ", re.sub(r"--[^\n]*", "", sql)).strip().rstrip(";").strip()
    m = STATEMENT.match(text)
    if not m:
        raise Unanswered(f"statement shape: {text[:200]}")
    items, depth, part = [], 0, ""
    for ch in m["items"] + ",":
        if ch == "," and depth == 0:
            items.append(part.strip())
            part = ""
            continue
        depth += (ch == "(") - (ch == ")")
        part += ch
    select = []
    for item in items:
        if p := PIVOT.match(item):
            select.append(("pivot", p[3], {s.casefold() for s in ([p[1]] if p[1] is not None else strings(p[2]))}))
        elif p := LITERAL.match(item):
            select.append(("const", p[2], p[1]))
        elif p := COALESCE.match(item):
            select.append(("coalesce", p[3] or item, (bare(p[1]), bare(p[2]))))
        elif p := COLUMN.match(item):
            select.append(("column", p[2] or bare(p[1]), bare(p[1])))
        else:
            raise Unanswered(f"select item: {item}")
    where, rest = [], m["where"] or ""
    while rest:
        for kind, pattern in CONDITIONS:
            c = pattern.match(rest)
            if c:
                break
        else:
            raise Unanswered(f"condition: {rest[:120]}")
        g = c.groups()
        if kind == "empty":
            where.append(("empty", bare(g[0])))
        elif kind == "in":
            where.append(("in", bare(g[1]), bool(g[0]), {s.casefold() for s in strings(g[2])}))
        elif kind == "between":
            where.append(("between", bare(g[0]), value_of(g[1]), value_of(g[2])))
        elif kind == "notnull":
            where.append(("notnull", bare(g[0])))
        elif kind == "coalesce":
            where.append(("coalesce", (bare(g[0]), bare(g[1])), g[2], value_of(g[3])))
        else:
            where.append(("compare", bare(g[0]), g[1], value_of(g[2])))
        rest = rest[c.end():]
        if rest and not rest.upper().startswith(" AND "):
            raise Unanswered(f"condition join: {rest[:120]}")
        rest = rest[5:]
    order = []
    for o in (m["order"] or "").split(","):
        if o.strip():
            name, *direction = o.split()
            order.append((bare(name), bool(direction) and direction[0].upper() == "DESC"))
    used = {s[2] for s in select if s[0] == "column"} | {c for s in select if s[0] == "coalesce" for c in s[2]}
    used |= {w[1] for w in where if isinstance(w[1], str)} | {c for w in where if w[0] == "coalesce" for c in w[1]}
    return {"text": text, "distinct": bool(m["distinct"]), "select": select, "table": m["table"], "where": where,
            "group": bare(m["group"]) if m["group"] else None, "order": order,
            "limit": int(m["limit"]) if m["limit"] else None, "used": used}


# ── values: SQL comparison semantics on PyMySQL types ───────────────────────────────────────────────────────────────
def resolve(value, params: dict):
    kind, payload = value
    if kind == "const":
        return payload
    v = params[payload]
    if kind == "TRIM":
        return v.strip() if isinstance(v, str) else v
    if kind == "YEAR":
        return as_date(v).year if v is not None else None
    return v


def as_date(v):
    if isinstance(v, str):
        return datetime.fromisoformat(v) if len(v) > 10 else date.fromisoformat(v)
    return v


def comparable(a, b):
    """MySQL compares strings without case, DATE with DATETIME at midnight, a date string as a date."""
    if isinstance(a, str) and isinstance(b, str):
        return a.casefold(), b.casefold()
    if isinstance(a, date) and isinstance(b, str):
        b = as_date(b)
    elif isinstance(b, date) and isinstance(a, str):
        a = as_date(a)
    if isinstance(a, date) and isinstance(b, date) and isinstance(a, datetime) != isinstance(b, datetime):
        a, b = [x if isinstance(x, datetime) else datetime(x.year, x.month, x.day) for x in (a, b)]
    return a, b


def compare(a, op: str, b) -> bool:
    if a is None or b is None:
        return False
    a, b = comparable(a, b)
    return {"=": a == b, "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b, "<>": a != b, "!=": a != b}[op]


def passes(row: dict, where: list, params: dict) -> bool:
    for w in where:
        kind = w[0]
        if kind == "compare":
            if not compare(row[w[1]], w[2], resolve(w[3], params)):
                return False
        elif kind == "in":
            v = row[w[1]]
            if v is None or str(v).casefold() not in w[3]:
                return False
        elif kind == "between":
            v = row[w[1]]
            if not (compare(v, ">=", resolve(w[2], params)) and compare(v, "<=", resolve(w[3], params))):
                return False
        elif kind == "notnull":
            if row[w[1]] is None:
                return False
        elif kind == "empty":
            if row[w[1]] not in (None, ""):
                return False
        elif kind == "coalesce":
            v = next((row[c] for c in w[1] if row[c] is not None), None)
            if not compare(v, w[2], resolve(w[3], params)):
                return False
    return True


def sort_key(v):
    """ORDER BY: NULL first (MySQL), strings without case."""
    if v is None:
        return (0, 0)
    if isinstance(v, str):
        return (1, v.casefold())
    if isinstance(v, datetime):
        return (1, v)
    if isinstance(v, date):
        return (1, datetime(v.year, v.month, v.day))
    return (1, v)


def ordered(rows: list, order: list, pick) -> list:
    for name, desc in reversed(order):
        rows = sorted(rows, key=lambda r: sort_key(pick(r, name)), reverse=desc)
    return rows


# ── rows from the frames, with PyMySQL's types ──────────────────────────────────────────────────────────────────────
def python_values(name: str, series: pd.Series) -> list:
    if isinstance(series.dtype, pd.CategoricalDtype):
        return [None if v is None or v != v else v for v in series.tolist()]
    if pd.api.types.is_datetime64_any_dtype(series.dtype):
        if name in DATETIME:
            return [None if pd.isna(v) else v.to_pydatetime() for v in series]
        return [None if pd.isna(v) else v.date() for v in series]
    if series.dtype == np.float64:
        values = series.tolist()
        if name in DECIMAL:
            return [None if v != v else Decimal(repr(v)) for v in values]
        if name in DOUBLE:
            return [None if v != v else v for v in values]
        return [None if v != v else int(v) for v in values]
    if series.dtype == np.int64:
        values = series.tolist()
        return [Decimal(v) for v in values] if name in DECIMAL else [float(v) for v in values] if name in DOUBLE else values
    return [None if v is None or (isinstance(v, float) and v != v) else v for v in series.tolist()]


def to_rows(frame: pd.DataFrame, constant: dict) -> list:
    if not len(frame):
        return []
    columns = {c: python_values(c, frame[c]) for c in frame.columns}
    if "raw_diluted_eps" in columns:                  # av_income's raw_json, reduced to the keys MIP reads from it
        columns["raw_json"] = [None if a is None and b is None else
                               json.dumps({k: v for k, v in (("dilutedEPS", a), ("dilutedEps", b)) if v is not None})
                               for a, b in zip(columns["raw_diluted_eps"], columns["raw_diluted_eps2"])]
    for c, v in constant.items():
        columns[c] = [v] * len(frame)
    names = list(columns)
    return [dict(zip(names, values)) for values in zip(*columns.values())]


class Context:
    """One company's rows from the frames (sliced and converted once) and its renders, for the views of one build."""
    def __init__(self, tables, ticker: str):
        self.tables, self.ticker = tables, ticker
        self.stamp = stamp_of(tables, ticker)
        self.rows: dict = {}
        self.sorted: dict = {}
        self.dated: dict = {}
        self.renders: dict = {}
        self.who = None

    def frame_rows(self, name: str, key: str | None, value) -> list:
        k = (name, key, value)
        if k not in self.rows:
            frame = self.tables[name]
            if key is not None:
                if key not in frame.columns:
                    raise Unanswered(f"{name} has no column {key}")
                frame = self.tables.of(name, value, key=key)
                if not len(frame) and isinstance(value, str) and value.strip() != value:
                    frame = self.tables.of(name, value.strip(), key=key)
            self.rows[k] = to_rows(frame, CONSTANT.get(name, {}))
        return self.rows[k]

    def sorted_rows(self, name: str, key, value, column: str, rows: list):
        """`rows` (the key's) without NULL `column`, sorted on it, and their sort keys; per company, or shared."""
        cache, k = (self.sorted, (name, key, value, column)) if key in TICKER_KEYS else \
            (SHARED, ("sorted", name, id(self.tables[name]), key, value, column))
        if k not in cache:
            kept = sorted((r for r in rows if r[column] is not None), key=lambda r: sort_key(r[column]))
            cache[k] = (kept, [sort_key(r[column]) for r in kept])
        return cache[k]


def stamp_of(tables, ticker: str):
    return ticker, tuple(sorted((n, id(f)) for n, f in tables.items()))


SHARED: dict = {}                                    # rows of frames not keyed by company (forex, companies): per frame object


def frame_name(plan: dict, tables) -> str:
    table = plan["table"]
    if table not in FRAMES:
        raise Unanswered(f"table {table}")
    name = FRAMES[table]
    if name == "av_balance" and "raw_json" in plan["used"]:
        name = "av_balance_raw"                       # only the latest annual row's raw_json is loaded (MIP's only use)
    columns = set(tables[name].columns) | set(CONSTANT.get(name, {})) | ({"raw_json"} if name == "av_income" else set())
    missing = plan["used"] - columns - {s[1] for s in plan["select"]}
    if missing:
        raise Unanswered(f"{name} lacks {sorted(missing)}")
    return name


def candidates(ctx: Context, name: str, plan: dict, params: dict):
    """(conditions used, their key, rows) from the frame's index on an equality with a parameter (narrowed by the
    statement's other equalities with parameters, e.g. a forex pair), else every row."""
    columns = ctx.tables[name].columns
    equal = [w for w in plan["where"]
             if w[0] == "compare" and w[2] == "=" and w[3][0] in ("param", "TRIM") and w[1] in columns]
    if not equal:
        k = (name, id(ctx.tables[name]), None, None)
        if k not in SHARED:
            SHARED[k] = to_rows(ctx.tables[name], CONSTANT.get(name, {}))
        return [], None, SHARED[k]
    first, value = equal[0], resolve(equal[0][3], params)
    if first[1] in TICKER_KEYS:
        return [first], value, ctx.frame_rows(name, first[1], value)
    k = (name, id(ctx.tables[name]), first[1], value)
    if k not in SHARED:
        SHARED[k] = to_rows(ctx.tables.of(name, value, key=first[1]), CONSTANT.get(name, {}))
    rows, key = SHARED[k], (value,)
    if len(equal) > 1:                                # shared frames only: company rows are small
        key = tuple(resolve(w[3], params) for w in equal)
        narrowed = ("narrowed",) + k[:3] + (key,)
        if narrowed not in SHARED:
            SHARED[narrowed] = [r for r in rows if passes(r, equal[1:], params)]
        rows = SHARED[narrowed]
    return equal, key, rows


def dated(ctx: Context, name: str, plan: dict, params: dict):
    """The rows of a company's dated frame around a date (prices: "the last close on or before D"), bisected on the
    frame's own datetime64 column (the frames come in date order) and turned into rows only when looked at; None when
    the statement is not of that shape."""
    order, frame = plan["order"], ctx.tables[name]
    if plan["group"] or plan["distinct"] or len(order) != 1:
        return None
    column, desc = order[0]
    if column not in frame.columns or not pd.api.types.is_datetime64_any_dtype(frame[column].dtype):
        return None
    equal = [w for w in plan["where"] if w[0] == "compare" and w[2] == "=" and w[3][0] in ("param", "TRIM")
             and w[1] in TICKER_KEYS and w[1] in frame.columns]
    ranged = [w for w in plan["where"] if w[1] == column and (w[0] == "between" or (w[0] == "compare" and w[2] in RANGE_OPS))]
    if not equal or not ranged:
        return None
    key, value = equal[0][1], resolve(equal[0][3], params)
    k = (name, key, value, column)
    if k not in ctx.dated:
        part = ctx.tables.of(name, value, key=key)
        if not len(part) and isinstance(value, str) and value.strip() != value:
            part = ctx.tables.of(name, value.strip(), key=key)
        days = part[column].values.astype("datetime64[us]")   # [ns] cannot hold date.max (MIP's "no as-of date")
        ctx.dated[k] = (part, days, {}) if not np.isnat(days).any() and bool((days[1:] >= days[:-1]).all()) else None
    if ctx.dated[k] is None:
        return None
    part, days, seen = ctx.dated[k]
    lo, hi = 0, len(days)
    for w in ranged:
        for op, v in ([(">=", w[2]), ("<=", w[3])] if w[0] == "between" else [(w[2], w[3])]):
            v = resolve(v, params)
            if v is None:
                return []
            at = np.datetime64(as_date(v), "us")
            if op in (">", ">="):
                lo = max(lo, int(np.searchsorted(days, at, "right" if op == ">" else "left")))
            else:
                hi = min(hi, int(np.searchsorted(days, at, "left" if op == "<" else "right")))
    rest, found = [w for w in plan["where"] if w is not equal[0]], []
    for i in (range(hi - 1, lo - 1, -1) if desc else range(lo, hi)):
        if i not in seen:
            seen[i] = to_rows(part.iloc[i:i + 1], CONSTANT.get(name, {}))[0]
        if passes(seen[i], rest, params):
            found.append(seen[i])
            if plan["limit"] is not None and len(found) >= plan["limit"]:
                break
    return [project(plan, r) for r in found]


RANGE_OPS = {"<", "<=", ">", ">=", "between"}


def answer(ctx: Context, sql: str, params: dict | None) -> list:
    plan, params = parse(sql), params or {}
    name = frame_name(plan, ctx.tables)
    fast = dated(ctx, name, plan, params)
    if fast is not None:
        return fast
    used, value, rows = candidates(ctx, name, plan, params)
    where = [w for w in plan["where"] if not any(w is u for u in used)]
    order, limit = plan["order"], plan["limit"]
    ranged = [w for w in where if (w[0] == "between" or (w[0] == "compare" and w[2] in RANGE_OPS))
              and len(order) == 1 and w[1] == order[0][0]]
    if ranged and used and not plan["group"] and not plan["distinct"]:
        # last/first rows around a date (prices, forex): bisect the rows sorted on the ORDER BY column
        column, desc = order[0]
        rows, keys = ctx.sorted_rows(name, used[0][1], value, column, rows)
        lo, hi = 0, len(rows)
        for w in ranged:
            bounds = [(">=", w[2]), ("<=", w[3])] if w[0] == "between" else [(w[2], w[3])]
            for op, v in bounds:
                v = resolve(v, params)
                if v is None:
                    return []
                sample = rows[0][column] if rows else None
                k = sort_key(comparable(sample, v)[1]) if sample is not None else sort_key(v)
                if op in (">", ">="):
                    lo = max(lo, (bisect.bisect_right if op == ">" else bisect.bisect_left)(keys, k))
                else:
                    hi = min(hi, (bisect.bisect_left if op == "<" else bisect.bisect_right)(keys, k))
        window = rows[lo:hi] if lo < hi else []
        found = []
        for r in (reversed(window) if desc else window):
            if passes(r, where, params):
                found.append(r)
                if limit is not None and len(found) >= limit:
                    break
        return [project(plan, r) for r in found]
    rows = [r for r in rows if passes(r, where, params)]
    if plan["group"]:
        groups: dict = {}
        for r in rows:
            groups.setdefault(r[plan["group"]], []).append(r)
        out = [project_group(plan, g) for g in groups.values()]
        aliases = {s[2]: s[1] for s in plan["select"] if s[0] == "column"}
        out = ordered(out, order, lambda r, n: r[aliases.get(n, n)])
    else:
        rows = ordered(rows, order, lambda r, n: r[n])
        out = [project(plan, r) for r in rows]
    if plan["distinct"]:
        seen, unique = set(), []
        for r in out:
            k = tuple(v.casefold() if isinstance(v, str) else v for v in r.values())
            if k not in seen:
                seen.add(k)
                unique.append(r)
        out = unique
    return out[:limit] if limit is not None else out


def project(plan: dict, row: dict) -> dict:
    out = {}
    for kind, alias, what in plan["select"]:
        if kind == "column":
            out[alias] = row[what]
        elif kind == "const":
            out[alias] = what
        elif kind == "coalesce":
            out[alias] = next((row[c] for c in what if row[c] is not None), None)
        else:
            raise Unanswered(f"aggregate without GROUP BY: {plan['text'][:120]}")
    return out


def project_group(plan: dict, group: list) -> dict:
    out = {}
    for kind, alias, what in plan["select"]:
        if kind == "column":
            out[alias] = group[0][what]
        elif kind == "const":
            out[alias] = what
        elif kind == "pivot":
            found = [r["value"] for r in group if r["value"] is not None and r["line_item"] is not None
                     and r["line_item"].casefold() in what]
            out[alias] = max(found) if found else None
        else:
            out[alias] = next((group[0][c] for c in what if group[0][c] is not None), None)
    return out


# ── running MIP's code on the frames ────────────────────────────────────────────────────────────────────────────────
LOCK = threading.RLock()
STATE = {"ctx": None, "installed": False, "failed": []}


def install() -> None:
    """Route MIP's database calls to the current company's frames while a view runs (process-wide: MIP's own thread
    pools run inside a view too); outside a view, and from the builder process's warm threads (store.DIRECT), they go
    to the database as before."""
    if STATE["installed"]:
        return
    import pymysql.cursors as cursors
    from core.database import db_manager
    from utils import persist
    real_read, real_query, real_session = db_manager.execute_query_readonly, db_manager.execute_query, db_manager.get_session

    def read(query, params=None, *a, **k):
        ctx = STATE["ctx"]
        if ctx is None or getattr(store.DIRECT, "on", False):
            return real_read(query, params, *a, **k)
        try:
            return answer(ctx, str(query), params)
        except Exception as e:
            STATE["failed"].append(f"{type(e).__name__}: {e}")
            raise

    def refuse(real):
        def call(*a, **k):
            if STATE["ctx"] is not None and not getattr(store.DIRECT, "on", False):
                STATE["failed"].append(f"database call {real.__name__} in a bulk view")
                raise Unanswered(f"database call {real.__name__} in a bulk view")
            return real(*a, **k)
        return call
    db_manager.execute_query_readonly = read
    db_manager.execute_query = refuse(real_query)
    db_manager.get_session = refuse(real_session)
    cursors.Cursor.execute = refuse(cursors.Cursor.execute)
    persist_on = persist.enabled
    persist.enabled = lambda: STATE["ctx"] is None and persist_on()
    from bip import data
    slow_tables = data.tables_of
    data.tables_of = lambda blocks: tables_of(blocks) if STATE["ctx"] is not None else slow_tables(blocks)
    STATE["installed"] = True


# BIP's TableText (publisher/engine.py, behind data.tables_of) without HTMLParser: same cell texts, ~10x faster.
# data.tables_of also re-reads engine.py's source on every call. Checked equal on every call of a full build.
TOKEN = re.compile(r"<!--.*?-->|<(/?)([A-Za-z][^\s/>]*)((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>|([^<]+|<)", re.S)
SPACE = re.compile(r"\s+")


def table_text(fragment: str) -> list:
    tables, row, cell, in_cell, skip = [], None, [], False, 0
    for m in TOKEN.finditer(fragment):
        closing, tag, _, text = m.groups()
        if tag is None:
            if text is not None and in_cell and not skip:
                cell.append(htmlmod.unescape(text))
            continue
        tag = tag.lower()
        if not closing:
            if tag == "style":
                skip += 1
            elif tag == "table":
                tables.append({"rows": []})
            elif tag == "tr" and tables:
                row = []
            elif tag in ("td", "th") and row is not None:
                in_cell, cell = True, []
            elif tag in ("span", "br", "div", "p", "sup") and in_cell:
                cell.append(" ")
        elif tag == "style":
            skip = max(0, skip - 1)
        elif tag in ("td", "th") and in_cell and row is not None:
            row.append(SPACE.sub(" ", "".join(cell)).strip())
            in_cell = False
        elif tag == "tr" and row is not None and tables:
            if any(row):
                tables[-1]["rows"].append(row)
            row = None
    return tables


def tables_of(blocks: list) -> list:
    out = []
    for b in blocks:
        if b["t"] == "html" and "<table" in b["h"]:
            out.extend(t for t in table_text(b["h"]) if t["rows"])
        elif b["t"] == "row":
            for c in b["cols"]:
                out.extend(tables_of(c))
        elif b["t"] == "expander":
            out.extend(tables_of(b["blocks"]))
    return out


def run(tables, ticker: str, make):
    """make(ctx) with MIP's database calls answered from `tables`; raises when any call could not be answered."""
    from bip import build_company as bc
    with LOCK:
        install()
        ctx = STATE.get("last")
        if ctx is None or ctx.stamp != stamp_of(tables, ticker):
            bc.clear_caches()                         # MIP's caches hold the previous company / frames
            if ctx is not None and ctx.stamp[1] != stamp_of(tables, ticker)[1]:
                SHARED.clear()
            ctx = STATE["last"] = Context(tables, ticker)
        STATE["ctx"], STATE["failed"] = ctx, []
        try:
            doc = make(ctx)
        finally:
            STATE["ctx"] = None
        if STATE["failed"]:
            ctx.renders.clear()
            raise Unanswered(f"{ticker}: {STATE['failed'][0]}")
        return doc


def who(ctx: Context):
    from bip import build_company as bc
    if ctx.who is None:
        ctx.who = bc.who_is(ctx.ticker) or False
    return ctx.who or None


def rendered(ctx: Context, tab: str, period: str):
    """build_company.render's raw view (with its Excel builder and dates) for the company, made once."""
    from bip import build_company as bc
    if (tab, period) not in ctx.renders:
        w = who(ctx)
        ctx.renders[tab, period] = bc.render(ctx.ticker, tab, period, w) if w else None
    return ctx.renders[tab, period]


def view_fn(tab: str):
    def view(tables, ticker: str, period: str):
        def make(ctx):
            raw = rendered(ctx, tab, period)
            if raw is None:
                return None
            doc = {k: v for k, v in raw.items() if k not in ("_excel", "_dates")}
            doc["blocks"] = [b for b in raw["blocks"] if b["t"] == "note"]
            return doc
        return run(tables, ticker, make)
    return view


def base_fn(tab: str):
    def base(tables, ticker: str, period: str):
        def make(ctx):
            from bip import build_company as bc
            # build_company: the base of the view's own period, from the first period's view showing it
            for p in ("annual", "quarterly"):
                raw = rendered(ctx, tab, p)
                if raw is not None and (raw["period"] or "na").lower() == period:
                    return bc.base_of(ctx.ticker, tab, raw, who(ctx))
            return None
        return run(tables, ticker, make)
    return base


def header(tables, ticker: str, period=None):
    from bip import build_company as bc
    return run(tables, ticker, lambda ctx: bc.header(ctx.ticker, who(ctx)) if who(ctx) else None)


TABS = ("income_statement", "balance_sheet", "cash_flow", "ratios", "key_stats")
VIEWS = {"header": header, **{tab: view_fn(tab) for tab in TABS}, **{f"{tab}.base": base_fn(tab) for tab in TABS}}
