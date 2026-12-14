"""Macro screens of the redesign (Overview, Retail sales, Retail inflation, Goods imports, Personal income, BEA tables,
Source data, Market size, release calendar): read-only JSON from the macro tables of the market-data database
(census_*, bls_*, bea_*, fred_*). SELECT only: no DDL, no writes, no temp tables; every read goes through a primary or
unique key range (series catalogue by unique key, observations by (series_id, [frequency], period_date)).

The maths and the series codes are the US-census-ETL warehouse's own (~/All-Code-Base/US-census-ETL):
  retail_calcs.py  Coresight retail inflation estimate (CPI_SERIES, weights, YEAR_RULES), FT-900 imports by end use
  api/dashboards.py  retail category codes, annual sums of Monthly Retail Trade (market size actuals)
  census_etl.py / bea_etl.py / bls_etl.py  series codes, units, what each program carries

Every view the screens offer is a prebuilt gzipped file, v1/macro/<name>.json.gz under $BIP_PUBLISH_DIR, served by
nginx at /api/v1/macro/<name> (names: FILES). `python -m api.macro publish [--force]` writes them in one process that
reads each table once and exits; it rebuilds only the files whose loader or calendar stamp moved (stamp()), and does
nothing when none did. keep_published() runs it every CHECK_S from a thread of the API, so the API holds no rows. The
API answers a missing file itself and writes it. Details of every shape: docs/pages/macro.md.

Mounted by api/main.py from ROUTES = [(path, handler, methods, needs_admin)]."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo


from api import db

EASTERN = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parents[1]
OUT = Path(os.environ.get("BIP_PUBLISH_DIR") or ROOT / ".local" / "pub") / "v1" / "macro"
STAMP_FILE = OUT / "stamp.json.gz"
CHECK_S = int(os.environ.get("BIP_MACRO_CHECK_S", 60))
SPARK_POINTS = 121

# ── database: its own connection (api/db.py pools the sign-in and watchlist reads), reopened on error ─────────────────────
LINK = {"conn": None}
LINK_LOCK = threading.Lock()


def query(sql: str, args=()):
    with LINK_LOCK:
        for attempt in (1, 2):
            try:
                if LINK["conn"] is None:
                    LINK["conn"] = db.connect()
                with LINK["conn"].cursor() as cur:
                    cur.execute(sql, args)
                    return cur.fetchall()
            except Exception:
                LINK["conn"] = None
                if attempt == 2:
                    raise


def marks(items) -> str:
    return ",".join(["%s"] * len(items))


# ── memo: one publish run (or one answer) reads each table once; nothing is kept after it ──────────────────────────────
MEMO = threading.local()


def cached(key, build):
    memo = getattr(MEMO, "values", None)
    if memo is None:
        return build()
    if key not in memo:
        memo[key] = build()
    return memo[key]


def memoized(call, *args):
    """call(*args) with a memo of this thread that lives for this call only."""
    MEMO.values = {}
    try:
        return call(*args)
    finally:
        MEMO.values = None


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message


def number(value, digits=4):
    return None if value is None else round(float(value), digits)


def percent(now, before, digits=4):
    if now is None or before is None or before == 0:
        return None
    return round((float(now) / float(before) - 1) * 100, digits)


def month_back(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


def month_label_to_date(text: str):
    try:
        return datetime.strptime(text.strip(), "%B %Y").date()
    except ValueError:
        return None


def eastern(moment: datetime) -> str:
    return moment.replace(tzinfo=timezone.utc).astimezone(EASTERN).isoformat(timespec="minutes")


def adjustment(adj: str) -> str:
    if adj not in ("sa", "nsa"):
        raise RequestError(400, "adj must be sa or nsa")
    return adj


# ── release calendars (times in the tables are UTC; answered as Eastern ISO) ────────────────────────────────────────────
def load_calendars():
    """Every row of the four calendars, as {"census"|"bls"|"bea"|"fred": [(release_at, code, name, reference)]}."""
    out = {"census": [], "bls": [], "bea": [], "fred": []}
    for source, code, at, name, ref in query(
            "SELECT 'census', program_code, release_at, indicator_name, reference_period FROM census_release_calendar UNION ALL "
            "SELECT 'bls', dataset_code, release_at, release_name, NULL FROM bls_release_calendar UNION ALL "
            "SELECT 'bea', dataset_code, release_at, release_name, NULL FROM bea_release_calendar UNION ALL "
            "SELECT 'fred', dataset_code, release_at, release_name, NULL FROM fred_release_calendar"):
        out[source].append((at, code, name, ref))
    for rows in out.values():
        rows.sort(key=lambda r: r[0])
    return out


def calendars():
    return cached("calendars", load_calendars)


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def next_weekday(day: date) -> date:
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def indicator_rows(topic: str):
    """[(release_at | date, period date | None)] for one headline indicator, oldest first."""
    cal = calendars()
    if topic == "retail-sales":
        return [(at, month_label_to_date(ref)) for at, code, name, ref in cal["census"] if code == "MARTS"]
    if topic == "imports":
        return [(at, month_label_to_date(ref)) for at, code, name, ref in cal["census"] if code == "FT900"]
    if topic == "cpi":
        return [(at, month_back(at.date().replace(day=1), 1)) for at, code, name, ref in cal["bls"] if code == "cu"]
    if topic == "inflation":
        return [(next_weekday(at.date()), month_back(at.date().replace(day=1), 1)) for at, code, name, ref in cal["bls"] if code == "cu"]
    if topic == "income":
        rows = []
        for at, code, name, ref in cal["bea"]:
            if "Personal Income and Outlays" in name:
                rows.append((at, month_label_to_date(name.split("Personal Income and Outlays,")[-1])))
        return rows
    raise RequestError(404, f"unknown indicator {topic}")


def release_info(topic: str, latest_period: date | None):
    """{"released": {...}|None, "next": {...}|None} for the headline indicator, from its calendar."""
    now, rows = utc_now(), indicator_rows(topic)

    def shown(at, period):
        if isinstance(at, datetime):
            return {"at": eastern(at), "period": period.isoformat() if period else None}
        return {"at": at.isoformat(), "period": period.isoformat() if period else None}

    def moment(at):
        return at if isinstance(at, datetime) else datetime.combine(at, datetime.min.time()) + timedelta(hours=23)

    released = next((shown(at, p) for at, p in reversed(rows) if latest_period and p == latest_period and moment(at) <= now), None)
    if released is None:
        released = next((shown(at, p) for at, p in reversed(rows) if moment(at) <= now), None)
    following = next((shown(at, p) for at, p in rows if moment(at) > now), None)
    return {"released": released, "next": following}


def releases(topic: str, latest_period: date | None) -> dict:
    info = release_info(topic, latest_period)
    return {"released": info["released"], "next_release": info["next"]}


KEY_NAMES = {"retail-sales": ("Retail sales", "Census"), "imports": ("Goods imports", "Census"),
             "cpi": ("Consumer prices", "BLS"), "inflation": ("Coresight retail inflation", "Coresight"),
             "income": ("Personal income and outlays", "BEA")}


def calendar(start: date | None = None, stop: date | None = None, scope: str = "key"):
    """Releases between two dates (default: 30 days back to 45 ahead), nearest first for upcoming, newest first for recent."""
    today = utc_now().date()
    start, stop = start or today - timedelta(days=30), stop or today + timedelta(days=45)
    if start > stop:
        raise RequestError(400, "from must be on or before to")
    if scope not in ("key", "all"):
        raise RequestError(400, "scope must be key or all")

    def build():
        items, seen = [], set()

        def add(source, key, label, at, period, program):
            when = at if isinstance(at, datetime) else None
            day = (eastern(at)[:10] if when else at.isoformat())
            mark = (source, label, at, period)
            if mark in seen:
                return
            seen.add(mark)
            items.append({"key": key, "series": label, "source": source, "program": program, "period": period.isoformat() if period else None,
                          "at": eastern(when) if when else at.isoformat(), "date": day, "has_time": bool(when)})

        if scope == "key":
            for topic, (label, source) in KEY_NAMES.items():
                for at, period in indicator_rows(topic):
                    add(source, topic, label, at, period, {"retail-sales": "MARTS", "imports": "FT900", "cpi": "cu", "inflation": "derived", "income": "NIPA"}[topic])
            for at, code, name, ref in calendars()["bls"]:
                if name == "Employment Situation" and code == "ce":
                    add("BLS", "jobs", "Employment situation", at, month_back(at.date().replace(day=1), 1), "ce")
            for at, code, name, ref in calendars()["bea"]:
                if name.startswith("GDP"):
                    add("BEA", "gdp", name.split(" + ")[0], at, None, "NIPA")
        else:
            for at, code, name, ref in calendars()["census"]:
                add("Census", f"census:{code}", name, at, month_label_to_date(ref) if ref else None, code)
            for source in ("bls", "bea", "fred"):
                for at, code, name, ref in calendars()[source]:
                    add(source.upper(), f"{source}:{code}", name, at, None, code)
        return items

    items = [dict(row) for row in cached(("calendar", scope), build) if start.isoformat() <= row["date"] <= stop.isoformat()]
    now = utc_now()
    now_iso = eastern(now)
    for row in items:
        row["status"] = "released" if (row["at"] <= now_iso if row["has_time"] else row["date"] < today.isoformat()) else "upcoming"
    upcoming = sorted((r for r in items if r["status"] == "upcoming"), key=lambda r: r["at"])
    recent = sorted((r for r in items if r["status"] == "released"), key=lambda r: r["at"], reverse=True)
    return {"from": start.isoformat(), "to": stop.isoformat(), "scope": scope, "now": now_iso, "timezone": "America/New_York",
            "upcoming": upcoming, "recent": recent}


# ── generic month series helpers ────────────────────────────────────────────────────────────────────────────────────────
def latest_index(values: list) -> int:
    for index in range(len(values) - 1, -1, -1):
        if values[index] is not None:
            return index
    return -1


def point(dates, values, index, back=None):
    """{"period", "value"} at index (or `back` months before it, matched on date)."""
    if index < 0:
        return None
    day = dates[index] if back is None else month_back(dates[index], back)
    try:
        value = values[dates.index(day)] if back is not None else values[index]
    except ValueError:
        return None
    return {"period": day.isoformat(), "value": value}


def changes(dates, values) -> dict:
    """Percent change of the level on 1, 3, 12 and 24 months before the latest, and on the first value ('all')."""
    index = latest_index(values)
    if index < 0:
        return {}
    out = {}
    for name, months in (("1m", 1), ("3m", 3), ("1y", 12), ("2y", 24)):
        before = point(dates, values, index, months)
        out[name] = percent(values[index], before["value"]) if before else None
    first = next((v for v in values if v), None)
    out["all"] = percent(values[index], first)
    return out


def with_changes(dates: list, values: list) -> dict:
    """Month-on-month and year-on-year percent change computed from the levels (for sums and derived series)."""
    by_date = dict(zip(dates, values))
    return {"mom": [percent(v, by_date.get(month_back(d, 1))) for d, v in zip(dates, values)],
            "yoy": [percent(v, by_date.get(month_back(d, 12))) for d, v in zip(dates, values)]}


def spark(dates: list, values: list) -> dict:
    return {"dates": [d.isoformat() for d in dates[-SPARK_POINTS:]], "values": values[-SPARK_POINTS:]}


def iso(days: list) -> list:
    return [d.isoformat() for d in days]


# ── retail sales: Census MARTS (advance monthly retail trade), sales in $ millions ──────────────────────────────────────
RETAIL_PROGRAM, RETAIL_TOTAL = "MARTS", "44X72"


def retail_catalog():
    def build():
        rows = query("SELECT series_id, category_code, category_desc, category_sort, seasonally_adjusted FROM census_series "
                     "WHERE program_code=%s AND measure_code='SM' AND geo_code='US' ORDER BY category_sort", (RETAIL_PROGRAM,))
        out = {}
        for series_id, code, desc, order, sa in rows:
            out.setdefault(code, {"key": code, "label": desc.split(": ", 1)[-1], "order": order})["sa" if sa else "nsa"] = series_id
        return out
    return cached("retail-catalog", build)


def retail_histories() -> dict:
    """{(category, adj): {"dates", "value", "mom", "yoy"}} for every MARTS category and adjustment, in one range read."""
    def build():
        ids = {entry[adj]: (code, adj) for code, entry in retail_catalog().items() for adj in ("sa", "nsa") if adj in entry}
        out = {key: {"dates": [], "value": [], "mom": [], "yoy": []} for key in ids.values()}
        for series_id, day, value, mom, yoy in query("SELECT series_id, period_date, value, pop_pct, yoy_pct FROM census_observation "
                                                     f"WHERE series_id IN ({marks(ids)}) ORDER BY series_id, period_date", list(ids)):
            h = out[ids[series_id]]
            h["dates"].append(day)
            h["value"].append(None if value is None else round(float(value) / 1000, 3))
            h["mom"].append(number(mom))
            h["yoy"].append(number(yoy))
        return out
    return cached("retail-histories", build)


def retail_history(code: str, adj: str) -> dict:
    if code not in retail_catalog():
        raise RequestError(404, f"unknown retail category {code}")
    return retail_histories()[(code, adj)]


def retail_series(adj: str, category: str | None):
    adj, code = adjustment(adj), category or RETAIL_TOTAL
    data, entry = retail_history(code, adj), retail_catalog()[code]
    dates, value = data["dates"], data["value"]
    index = latest_index(value)
    prior, year_ago = point(dates, value, index, 1), point(dates, value, index, 12)
    info = release_info("retail-sales", dates[index])
    return {"key": "retail-sales", "title": "Retail sales", "adj_requested": adj, "adj_applied": adj, "unit": "USD bn", "frequency": "M",
            "category": {"key": code, "label": entry["label"]},
            "categories": [{"key": c["key"], "label": c["label"]} for c in sorted(retail_catalog().values(), key=lambda c: c["order"])],
            "latest": {"period": dates[index].isoformat(), "value": value[index], "mom_pct": data["mom"][index], "yoy_pct": data["yoy"][index]},
            "prior": prior, "year_ago": year_ago, "released": info["released"], "next_release": info["next"],
            "history": {"dates": iso(dates), "value": value, "mom": data["mom"], "yoy": data["yoy"]},
            "coverage": {"first": dates[0].isoformat(), "last": dates[-1].isoformat(), "months": len(dates)},
            "note": "Advance estimate for the latest month; not adjusted for price changes.",
            "source": "US Census Bureau, Advance Monthly Retail Trade Survey (MARTS), series SM"}


# ── retail inflation: the warehouse's retail_calcs.py (weights from the analysts' workbook, 2026-12-02) ─────────────────
CPI_SERIES = {
    "Household furnishings and supplies": "CUUR0000SAH31", "Recreation commodities": "CUUR0000SARC",
    "Video and audio products": "CUUR0000SERAC", "Sports equipment": "CUUR0000SERC02", "Apparel": "CUUR0000SAA",
    "Food at home": "CUUR0000SAF11", "Housekeeping supplies": "CUUR0000SEHN", "Personal care products": "CUUR0000SEGB",
    "Medical care commodities": "CUUR0000SAM1", "Tobacco and smoking products": "CUUR0000SEGA",
    "Newspapers and magazines": "CUUR0000SERG01", "Stationery, stationery supplies, gift wrap": "CUUR0000SS33032",
    "Recreational books": "CUUR0000SERG02", "Music instruments and accessories": "CUUR0000SERE03",
}
CORE_GOODS, IT_COMMODITIES, ALL_ITEMS = "CUUR0000SACL1E4", "CUUR0000SEEEC", "CUUR0000SA0"
RESIDUAL = "Residual: commodities less food, energy, and used cars and trucks"
WEIGHTS = {
    2021: (0.09865191694345533, 0.047462134524007125, 0.07046655514746455, 0.023508315777633515, 0.1214420928577591, 0.2734782740323286, 0.03869574513063759, 0.03460976245694539, 0.13261544594269026, 0.02387738379572556, 0.016987973395306263, 0.007145766797551595, 0.005492872017088637, 0.0017819677657555724, 0.10378379341565086),
    2022: (0.09319458741067481, 0.05550141404340881, 0.06877682234648436, 0.02200937374979513, 0.11625033057284272, 0.2876860603771279, 0.03487918730960032, 0.03601864157176721, 0.1184452148523253, 0.023961996528298148, 0.01553884408823449, 0.005706989185155691, 0.00538409606183138, 0.0015453860575103554, 0.11510105584494339),
    2023: (0.09214490108827465, 0.05769221681242794, 0.0724924095916886, 0.02261506479235938, 0.1176205735023047, 0.2912266731591767, 0.035491517837991766, 0.037532357585901, 0.12815340608644846, 0.022963399505772187, 0.016700894392774508, 0.005822028762934372, 0.005636147835380018, 0.0016302986311327163, 0.09227811041543289),
    2024: (0.09160680545406075, 0.05865161142011312, 0.075303515633277, 0.02276902954161636, 0.11867821938086462, 0.2917917915952665, 0.03582164816424123, 0.03812851714022851, 0.1334362009223306, 0.021559077495921234, 0.017466035772670103, 0.005847852053822818, 0.0058108012488355554, 0.0016289255424955242, 0.08149996863425607),
    2025: (0.09113157106902388, 0.06012849601955458, 0.07674809366569005, 0.02287314200179265, 0.12039003848201149, 0.2904953764071268, 0.03587569685742816, 0.03850610414690155, 0.13861604967448296, 0.020169189973350717, 0.018025422219655293, 0.005875555072900661, 0.00594912830966867, 0.0016285535381891536, 0.07358758256222343),
}
YEAR_RULES = {2021: (2021, "video"), 2022: (2022, "average"), 2023: (2023, "average"), 2024: (2024, "average"),
              2025: (2024, "average"), 2026: (2025, "average")}
INFLATION_FIRST_YEAR, BASE_MONTH = 2021, date(2020, 12, 1)


def rules_for(year: int):
    """(weight year, video rule, carried forward): a year the workbook never covered reuses the latest rule."""
    if year in YEAR_RULES:
        return (*YEAR_RULES[year], False)
    earlier = [y for y in YEAR_RULES if y < year]
    return (*YEAR_RULES[max(earlier) if earlier else min(YEAR_RULES)], True)


def twelve_month_change(now, year_ago):
    """BLS's published 12-month change from index levels: one decimal, half up (retail_calcs.twelve_month_change)."""
    if now is None or year_ago is None:
        return None
    return float(((Decimal(str(now)) / Decimal(str(year_ago)) - 1) * 100).quantize(Decimal("0.1"), ROUND_HALF_UP))


def retail_inflation(change_by_code: dict, year: int) -> dict:
    """One month's estimate from {series: 12-month % change} (retail_calcs.retail_inflation)."""
    weight_year, video_rule, carried = rules_for(year)
    shares = WEIGHTS[weight_year]
    rows = []
    for (label, code), share in zip(CPI_SERIES.items(), shares):
        change = change_by_code.get(code)
        if code == CPI_SERIES["Video and audio products"] and video_rule == "average":
            it = change_by_code.get(IT_COMMODITIES)
            change = None if change is None or it is None else (change + it) / 2
        rows.append({"label": label, "series": code, "change": change, "weight": share})
    rows.append({"label": RESIDUAL, "series": CORE_GOODS, "change": change_by_code.get(CORE_GOODS), "weight": shares[-1]})
    missing = [r["series"] for r in rows if r["change"] is None]
    for row in rows:
        row["contribution"] = None if row["change"] is None else row["change"] * row["weight"]
    return {"headline": None if missing else sum(r["contribution"] for r in rows), "rows": rows, "weight_year": weight_year,
            "video_rule": video_rule, "rules_carried_forward": carried, "missing": missing}


def inflation_data() -> dict:
    """Index levels of the 17 CPI series from Jan 2020, the estimate and the 12-month changes for every month from Jan 2021."""
    def build():
        codes = (*CPI_SERIES.values(), CORE_GOODS, IT_COMMODITIES, ALL_ITEMS)
        levels = {}
        for code, day, value in query(
                "SELECT s.series_code, o.period_date, o.value FROM bls_series s JOIN bls_observation o "
                f"ON o.series_id = s.series_id AND o.frequency = 'M' WHERE s.series_code IN ({marks(codes)}) AND o.period_date >= %s",
                (*codes, date(INFLATION_FIRST_YEAR - 1, 1, 1))):
            levels[(code, day)] = value
        changes_by_month = {}
        for (code, day), value in levels.items():
            if day.year >= INFLATION_FIRST_YEAR:
                change = twelve_month_change(value, levels.get((code, day.replace(year=day.year - 1))))
                if change is not None:
                    changes_by_month.setdefault(day, {})[code] = change
        months = []
        if changes_by_month:
            day = date(INFLATION_FIRST_YEAR, 1, 1)
            while day <= max(changes_by_month):
                found = changes_by_month.get(day, {})
                months.append({"period": day, "total_cpi": found.get(ALL_ITEMS), "changes": found, **retail_inflation(found, day.year)})
                day = month_back(day, -1)
        return {"levels": levels, "months": months}
    return cached("inflation", build)


def inflation_series(adj: str, category: str | None):
    adj = adjustment(adj)
    data = inflation_data()
    months = data["months"]
    done = [m for m in months if m["headline"] is not None]
    if not done:
        raise RequestError(503, "retail inflation inputs are not loaded")
    latest = done[-1]
    dates = [m["period"] for m in months]
    estimate = [None if m["headline"] is None else round(m["headline"], 4) for m in months]
    cpi = [m["total_cpi"] for m in months]
    gap = [None if e is None or c is None else round(e - c, 4) for e, c in zip(estimate, cpi)]
    step = [None] + [None if a is None or b is None else round(b - a, 4) for a, b in zip(estimate, estimate[1:])]
    index = months.index(latest)
    year_ago_month = next((m for m in months if m["period"] == month_back(latest["period"], 12)), None)
    levels = data["levels"]

    def level(code, day):
        value = levels.get((code, day))
        return None if value is None else float(value)

    def category_row(row):
        code = row["series"]
        before = level(code, month_back(latest["period"], 1))
        old = next((r for r in year_ago_month["rows"] if r["series"] == code), None) if year_ago_month else None
        return {"key": code, "label": row["label"], "series": code, "weight": number(row["weight"], 6), "yoy": row["change"],
                "yoy_year_ago": old["change"] if old else None, "mom": percent(level(code, latest["period"]), before, 1),
                "contribution": number(row["contribution"], 4)}

    categories = [{"key": "all_retail", "label": "All retail goods"}] + [{"key": r["series"], "label": r["label"]} for r in latest["rows"]]
    code = category or "all_retail"
    release = release_info("inflation", latest["period"])
    base = {"key": "inflation", "title": "Retail inflation", "adj_requested": adj, "adj_applied": "nsa", "frequency": "M", "unit": "%",
            "categories": categories, "category_table": [category_row(r) for r in latest["rows"]],
            "released": release["released"], "next_release": release["next"],
            "weights": {"weight_year": latest["weight_year"], "video_rule": latest["video_rule"], "rules_carried_forward": latest["rules_carried_forward"]},
            "coverage": {"first": dates[0].isoformat(), "last": dates[-1].isoformat(), "months": len(months)},
            "note": "The estimate is built on not-adjusted CPI-U 12-month changes (the analysts' workbook); the adjustment filter does not change it.",
            "source": "Coresight Research, from BLS CPI-U (cu) weighted by retail sales share; total CPI = CUUR0000SA0"}
    if code == "all_retail":
        return {**base, "category": categories[0],
                "latest": {"period": latest["period"].isoformat(), "estimate_yoy": number(latest["headline"]), "total_cpi_yoy": latest["total_cpi"],
                           "gap_pts": gap[index], "estimate_change_pts_prior_month": step[index], "price_index": None, "price_index_mom_pct": None},
                "history": {"dates": iso(dates), "estimate_yoy": estimate, "total_cpi_yoy": cpi, "gap_pts": gap,
                            "estimate_change_pts": step, "price_index": None}}
    row = next((r for r in latest["rows"] if r["series"] == code), None)
    if row is None:
        raise RequestError(404, f"unknown inflation category {code}")
    own = [m["changes"].get(code) if code != CPI_SERIES["Video and audio products"] or m["video_rule"] == "video"
           else next(r["change"] for r in m["rows"] if r["series"] == code) for m in months]
    base_level = level(code, BASE_MONTH)
    price = [None if level(code, d) is None or not base_level else round(level(code, d) / base_level * 100, 3) for d in dates]
    mom = [percent(level(code, d), level(code, month_back(d, 1)), 1) for d in dates]
    gap_own = [None if a is None or c is None else round(a - c, 4) for a, c in zip(own, cpi)]
    return {**base, "category": {"key": code, "label": row["label"]},
            "latest": {"period": latest["period"].isoformat(), "estimate_yoy": own[index], "total_cpi_yoy": latest["total_cpi"], "gap_pts": gap_own[index],
                       "price_index": price[index], "price_index_mom_pct": mom[index], "estimate_change_pts_prior_month": None},
            "history": {"dates": iso(dates), "estimate_yoy": own, "total_cpi_yoy": cpi, "gap_pts": gap_own, "price_index": price, "price_index_mom_pct": mom},
            "price_index_base": "December 2020 = 100 (the category's own CPI-U index, not seasonally adjusted)"}


# ── goods imports: Census FT-900 exhibit 8 (end-use categories, balance of payments basis, seasonally adjusted, $ millions) ─
IMPORT_GROUPS = [   # design group -> FT-900 commodity lines (Coresight grouping of the 30 consumer goods lines; to be confirmed by the analysts)
    ("apparel_footwear", "Apparel and footwear", ("COTTON_APPAREL_AND_HOUSEHOLD_GOODS", "WOOL_APPAREL_AND_HOUSEHOLD_GOODS", "OTHER_TEXTILE_APPAREL_AND_HOUSEHOLD_GOODS",
                                                  "NONTEXTILE_APPAREL_AND_HOUSEHOLD_GOODS", "FOOTWEAR")),
    ("household_goods", "Household goods", ("FURNITURE_HOUSEHOLD_GOODS_ETC", "HOUSEHOLD_APPLIANCES", "COOKWARE_CUTLERY_TOOLS", "GLASSWARE_CHINAWARE", "RUGS")),
    ("toys_sporting", "Toys and sporting goods", ("TOYS_GAMES_AND_SPORTING_GOODS", "CAMPING_APPAREL_AND_GEAR", "MUSICAL_INSTRUMENTS", "PLEASURE_BOATS_AND_MOTORS",
                                                  "MOTORCYCLES_AND_PARTS")),
    ("electronics", "Electronics", ("CELL_PHONES_AND_OTHER_HOUSEHOLD_GOODS", "TELEVISIONS_AND_VIDEO_EQUIPMENT", "STEREO_EQUIPMENT_ETC", "PHOTO_EQUIPMENT", "RECORDED_MEDIA")),
]
IMPORT_LEVEL_ONE = {"FOODS_FEEDS_BEVERAGES", "INDUSTRIAL_SUPPLIES", "CAPITAL_GOODS", "AUTOMOTIVE", "CONSUMER_GOODS", "OTHER_GOODS"}


def import_levels() -> dict:
    """{code: {"label", "level", "values": {period: $ millions}}} for every FT-900 SA import line, one catalogue read and one range read."""
    def build():
        catalogue = query("SELECT series_id, category_code, category_desc, category_level, category_sort FROM census_series "
                          "WHERE program_code='FT900' AND measure_code='IMP' AND seasonally_adjusted=1")
        by_id = {r[0]: {"code": r[1], "label": r[2], "level": r[3], "sort": r[4], "values": {}} for r in catalogue}
        wanted = [i for i, r in by_id.items() if r["code"] in IMPORT_LEVEL_ONE or r["code"] == "TOTAL_BOP" or r["sort"] // 100 == 5 or r["level"] == 0]
        for series_id, day, value in query("SELECT series_id, period_date, value FROM census_observation WHERE series_id IN (%s)" % marks(wanted), wanted):
            if value is not None:
                by_id[series_id]["values"][day] = float(value)
        return {r["code"]: r for i, r in by_id.items() if i in wanted}
    return cached("import-levels", build)


def summed(lines: list, days: list) -> list:
    out = []
    for day in days:
        parts = [line["values"].get(day) for line in lines]
        out.append(None if any(p is None for p in parts) else sum(parts))
    return out


def imports_series(adj: str, category: str | None):
    adj = adjustment(adj)
    lines = import_levels()
    consumer, total, autos = lines["CONSUMER_GOODS"], lines["TOTAL_BOP"], lines["AUTOMOTIVE"]
    days = sorted(consumer["values"])
    commodities = [l for l in lines.values() if l["sort"] == 501 and l["level"] == 2]
    group_lines = {key: [lines[c] for c in codes if c in lines] for key, _, codes in IMPORT_GROUPS}
    used = {c for _, _, codes in IMPORT_GROUPS for c in codes}
    other = [l for l in commodities if l["code"] not in used]
    members = {key: group_lines[key] for key, _, _ in IMPORT_GROUPS}
    members["other_consumer"] = other
    labels = {**{key: label for key, label, _ in IMPORT_GROUPS}, "other_consumer": "Other consumer goods"}

    def series_for(key):
        if key in members:
            return summed(members[key], days)
        line = lines.get(key)
        if line is None or (key not in IMPORT_LEVEL_ONE and key not in ("TOTAL_BOP",)):
            raise RequestError(404, f"unknown imports category {key}")
        return [line["values"].get(d) for d in days]

    code = category or "CONSUMER_GOODS"
    values = series_for(code)
    billions = [None if v is None else round(v / 1000, 3) for v in values]
    change = with_changes(days, values)
    consumer_values, total_values = series_for("CONSUMER_GOODS"), series_for("TOTAL_BOP")
    index = latest_index(billions)
    latest_day = days[index]
    consumer_change = with_changes(days, consumer_values)

    def row(key, label, kind):
        vals = series_for(key)
        ch = with_changes(days, vals)
        return {"key": key, "label": label, "kind": kind, "value": None if vals[index] is None else round(vals[index] / 1000, 3),
                "mom_pct": ch["mom"][index], "yoy_pct": ch["yoy"][index]}

    table = [row("CONSUMER_GOODS", "Consumer goods, total", "total")] + [row(k, labels[k], "group") for k in list(members)] \
        + [row("AUTOMOTIVE", "Autos and parts (not in consumer goods)", "memo")]
    detail = []
    for line in sorted(commodities, key=lambda l: l["label"]):
        vals = [line["values"].get(d) for d in days]
        ch = with_changes(days, vals)
        detail.append({"key": line["code"], "label": line["label"], "value": None if vals[index] is None else round(vals[index] / 1000, 3),
                       "mom_pct": ch["mom"][index], "yoy_pct": ch["yoy"][index]})
    names = [{"key": "CONSUMER_GOODS", "label": "Consumer goods"}] + [{"key": k, "label": labels[k]} for k in members] \
        + [{"key": "TOTAL_BOP", "label": "Total goods imports"}] + [{"key": c, "label": lines[c]["label"]} for c in sorted(IMPORT_LEVEL_ONE - {"CONSUMER_GOODS"}, key=lambda c: lines[c]["sort"])]
    share = [None if c is None or t in (None, 0) else round(c / t * 100, 3) for c, t in zip(consumer_values, total_values)]
    release = release_info("imports", latest_day)
    return {"key": "imports", "title": "Goods imports", "adj_requested": adj, "adj_applied": "sa", "unit": "USD bn", "frequency": "M",
            "category": next(n for n in names if n["key"] == code) if code in {n["key"] for n in names} else {"key": code, "label": lines[code]["label"]},
            "categories": names,
            "latest": {"period": latest_day.isoformat(), "value": billions[index], "mom_pct": change["mom"][index], "yoy_pct": change["yoy"][index],
                       "consumer_value": round(consumer_values[index] / 1000, 3), "total_goods_value": round(total_values[index] / 1000, 3),
                       "consumer_share_pct": share[index]},
            "prior": point(days, billions, index, 1), "year_ago": point(days, billions, index, 12),
            "released": release["released"], "next_release": release["next"],
            "category_table": table, "detail_lines": detail,
            "history": {"dates": iso(days), "value": billions, "mom": change["mom"], "yoy": change["yoy"],
                        "consumer_goods": [None if v is None else round(v / 1000, 3) for v in consumer_values], "consumer_mom": consumer_change["mom"],
                        "consumer_yoy": consumer_change["yoy"], "total_goods": [None if v is None else round(v / 1000, 3) for v in total_values],
                        "consumer_share": share},
            "coverage": {"first": days[0].isoformat(), "last": days[-1].isoformat(), "months": len(days)},
            "note": "Balance of payments basis, seasonally adjusted. FT-900 exhibit 8 has no not-adjusted lines; the five design groups are a Coresight grouping of the exhibit's consumer goods lines.",
            "source": "US Census Bureau and BEA, FT-900 exhibit 8 (US international trade in goods by end-use category)"}


# ── personal income: BEA NIPA table 2.6 (monthly, seasonally adjusted at annual rates, $ millions) ────────────────────
INCOME_SERIES = {"personal_income": ("A065RC", "Total personal income"), "disposable": ("A067RC", "Disposable personal income"),
                 "real_disposable": ("A067RX", "Real disposable personal income"), "saving_rate": ("A072RC", "Personal saving rate"),
                 "wages": ("A034RC", "Wages and salaries")}
INCOME_COMPONENTS = [("wages", "A034RC", "Wages and salaries", 1), ("supplements", "A038RC", "Supplements to wages and salaries", 1),
                     ("proprietors", "A041RC", "Proprietors' income", 1), ("rental", "A048RC", "Rental income", 1),
                     ("interest_dividends", "W210RC", "Interest and dividends", 1), ("transfers", "A577RC", "Transfer receipts", 1),
                     ("social_insurance", "A061RC", "Less: contributions for social insurance", -1),
                     ("personal_income", "A065RC", "Personal income", 1), ("taxes", "W055RC", "Less: personal current taxes", -1),
                     ("disposable", "A067RC", "Disposable personal income", 1)]


def income_data() -> dict:
    def build():
        codes = [code for code, _ in INCOME_SERIES.values()]
        rows = query("SELECT s.series_code, o.period_date, o.value, o.yoy_pct, o.pop_pct FROM bea_series s JOIN bea_observation o "
                     f"ON o.series_id = s.series_id AND o.frequency = 'M' WHERE s.series_code IN ({marks(codes)}) ORDER BY o.period_date", codes)
        by_code = {}
        for code, day, value, yoy, mom in rows:
            by_code.setdefault(code, {})[day] = (value, yoy, mom)
        dates = sorted(by_code["A065RC"])
        out = {"dates": dates, "series": {}}
        for key, (code, label) in INCOME_SERIES.items():
            scale = 1 if key == "saving_rate" else 1000
            cells = [by_code.get(code, {}).get(d, (None, None, None)) for d in dates]
            out["series"][key] = {"label": label, "value": [None if c[0] is None else round(float(c[0]) / scale, 3) for c in cells],
                                  "yoy": [number(c[1]) for c in cells], "mom": [number(c[2]) for c in cells]}
        latest = dates[-1]
        codes = [c[1] for c in INCOME_COMPONENTS]
        comps = {code: (value, yoy) for code, value, yoy in query(
            "SELECT s.series_code, o.value, o.yoy_pct FROM bea_series s JOIN bea_observation o ON o.series_id = s.series_id AND o.frequency = 'M' "
            f"AND o.period_date = %s WHERE s.series_code IN ({marks(codes)})", (latest, *codes))}
        out["components"] = [{"key": key, "label": label, "series": code, "value": None if code not in comps or comps[code][0] is None else round(sign * float(comps[code][0]) / 1000, 3),
                              "yoy_pct": number(comps[code][1]) if code in comps else None} for key, code, label, sign in INCOME_COMPONENTS]
        return out
    return cached("income", build)


def income_series(adj: str, category: str | None):
    adj = adjustment(adj)
    data = income_data()
    code = category or "personal_income"
    if code not in INCOME_SERIES:
        raise RequestError(404, f"unknown income category {code}")
    dates, chosen = data["dates"], data["series"][code]
    index = latest_index(chosen["value"])
    unit = "%" if code == "saving_rate" else ("USD bn, chained 2017 dollars, annual rate" if code == "real_disposable" else "USD bn, annual rate")
    saving = data["series"]["saving_rate"]["value"]
    release = release_info("income", dates[index])
    return {"key": "income", "title": "Personal income", "adj_requested": adj, "adj_applied": "sa", "frequency": "M", "unit": unit,
            "category": {"key": code, "label": INCOME_SERIES[code][1]}, "categories": [{"key": k, "label": v[1]} for k, v in INCOME_SERIES.items()],
            "latest": {"period": dates[index].isoformat(), "value": chosen["value"][index], "yoy_pct": chosen["yoy"][index], "mom_pct": chosen["mom"][index],
                       "personal_income_yoy_pct": data["series"]["personal_income"]["yoy"][index], "disposable_yoy_pct": data["series"]["disposable"]["yoy"][index],
                       "real_disposable_yoy_pct": data["series"]["real_disposable"]["yoy"][index], "saving_rate_pct": saving[index],
                       "saving_rate_change_pts": None if saving[index] is None or saving[index - 1] is None else round(saving[index] - saving[index - 1], 3)},
            "prior": point(dates, chosen["value"], index, 1), "year_ago": point(dates, chosen["value"], index, 12),
            "released": release["released"], "next_release": release["next"],
            "components": data["components"],
            "history": {"dates": iso(dates), "series": data["series"]},
            "coverage": {"first": dates[0].isoformat(), "last": dates[-1].isoformat(), "months": len(dates)},
            "note": "NIPA has no not-adjusted monthly series; everything is seasonally adjusted at annual rates. Real disposable income is BEA's chained-dollar series (A067RX), not a CPI-deflated figure.",
            "source": "US Bureau of Economic Analysis, NIPA table 2.6 (Personal Income and Its Disposition, monthly)"}


# ── BEA tables ───────────────────────────────────────────────────────────────────────────────────────────────────────
BEA_TABLES = [("U20405", "2.4.5U", "M"), ("U20404", "2.4.4U", "M"), ("T20305", "2.3.5", "Q"), ("T20600", "2.6", "M"), ("T20807", "2.8.7", "M")]
STEP_MONTHS = {"M": 1, "Q": 3, "A": 12}
MONEY_UNITS = ("Current Dollars millions", "Chained Dollars millions")


def bea_tables_list():
    def build():
        titles = dict(query("SELECT table_id, MAX(table_title) FROM bea_table_line WHERE table_id IN (%s) GROUP BY table_id" % marks(BEA_TABLES),
                            [t[0] for t in BEA_TABLES]))
        return [{"key": table_id, "number": number_, "title": (titles.get(table_id) or "").split(". ", 1)[-1] or None, "frequency": freq}
                for table_id, number_, freq in BEA_TABLES]
    return cached("bea-tables", build)


def bea_series(table: str | None, freq: str | None, periods: int = 4):
    tables = bea_tables_list()
    chosen = next((t for t in tables if t["key"] == (table or tables[0]["key"]) or t["number"] == table), None)
    if chosen is None:
        raise RequestError(404, f"unknown BEA table {table}")
    freq = (freq or chosen["frequency"]).upper()
    if freq not in STEP_MONTHS:
        raise RequestError(400, "freq must be M, Q or A")
    periods = max(1, min(periods, 24))

    def build():
        lines = cached(("bea-lines", chosen["key"]), lambda: query(
            "SELECT l.line_no, s.series_id, s.series_code, s.title, s.unit, s.unit_kind FROM bea_table_line l JOIN bea_series s "
            "ON s.series_code = l.series_code WHERE l.table_id=%s ORDER BY l.line_no, s.series_code", (chosen["key"],)))
        ids = [l[1] for l in lines]
        latest = query("SELECT MAX(period_date) FROM bea_observation WHERE series_id=%s AND frequency=%s", (ids[0], freq))[0][0]
        if latest is None:
            raise RequestError(404, f"table {chosen['number']} has no {freq} data")
        first = month_back(latest, STEP_MONTHS[freq] * (periods - 1))
        cells = {}
        for series_id, day, value, yoy, pop in query(
                f"SELECT series_id, period_date, value, yoy_pct, pop_pct FROM bea_observation WHERE series_id IN ({marks(ids)}) AND frequency=%s AND period_date >= %s",
                (*ids, freq, first)):
            cells.setdefault(series_id, {})[day] = (value, yoy, pop)
        days = [month_back(latest, STEP_MONTHS[freq] * i) for i in range(periods - 1, -1, -1)]
        rows = []
        for line_no, series_id, code, title, unit, kind in lines:
            money = unit in MONEY_UNITS
            own = cells.get(series_id, {})
            now = own.get(latest, (None, None, None))
            rows.append({"line": line_no, "series": code, "item": title.rsplit(" (", 1)[0] if title.endswith(")") else title, "unit": "USD bn" if money else unit,
                         "values": [None if own.get(d, (None,))[0] is None else round(float(own[d][0]) / (1000 if money else 1), 3) for d in days],
                         "change_prior_pct": number(now[2]), "change_year_pct": number(now[1]), "kind": kind})
        series_ids = {row["item"]: line[1] for row, line in zip(rows, lines) if row["item"] in ("Goods", "Services") and row["unit"] == "USD bn"}
        history = None
        if len(series_ids) == 2:    # the page's "Goods against services spending, year over year" chart, every period published
            by_day = {}
            for series_id, day, yoy in query("SELECT series_id, period_date, yoy_pct FROM bea_observation WHERE series_id IN (%s, %s) "
                                             "AND frequency=%s AND yoy_pct IS NOT NULL ORDER BY period_date", (series_ids["Goods"], series_ids["Services"], freq)):
                by_day.setdefault(day, {})[series_id] = number(yoy, 2)
            both = [d for d, v in by_day.items() if len(v) == 2]
            history = {"dates": iso(both), "goods": [by_day[d][series_ids["Goods"]] for d in both], "services": [by_day[d][series_ids["Services"]] for d in both]} if both else None
        return {"periods": iso(days), "lines": rows, "goods_services": history}

    body = cached(("bea", chosen["key"], freq, periods), build)
    top = body["lines"][0]
    release = release_info("income", date.fromisoformat(body["periods"][-1]))
    return {"key": "bea", "adj_applied": "sa", "tables": tables, "table": {**chosen, "frequency": freq}, "periods": body["periods"],
            "headline": {"item": top["item"], "period": body["periods"][-1], "value": top["values"][-1], "change_prior_pct": top["change_prior_pct"],
                         "change_year_pct": top["change_year_pct"], "year_ago_value": None},
            "lines": body["lines"], "goods_services": body["goods_services"], "released": release["released"], "next_release": release["next"],
            "note": "Billions of dollars at seasonally adjusted annual rates where the line is money; price-index and percent tables are as published.",
            "source": "US Bureau of Economic Analysis, National Income and Product Accounts"}


# ── source data ──────────────────────────────────────────────────────────────────────────────────────────────────────
SOURCES = [("census", "US Census Bureau", "census_program", "program_code", "program_name", "frequency"),
           ("bls", "US Bureau of Labor Statistics", "bls_dataset", "dataset_code", "dataset_name", None),
           ("bea", "US Bureau of Economic Analysis", "bea_dataset", "dataset_code", "dataset_name", None),
           ("fred", "Federal Reserve (FRED)", "fred_dataset", "dataset_code", "dataset_name", None)]


def source_catalog():
    def build():
        datasets, adjusts = [], {}
        for program, sa, count in query("SELECT program_code, seasonally_adjusted, COUNT(*) FROM census_series GROUP BY program_code, seasonally_adjusted"):
            adjusts.setdefault(program, {})[sa] = count
        cal = calendars()
        now = utc_now()
        for source, label, table, code_col, name_col, freq_col in SOURCES:
            extra = f", {freq_col}" if freq_col else ", NULL"
            for row in query(f"SELECT {code_col}, {name_col}, series_count, observation_count, first_period, last_period, last_loaded_at, source_updated_at{extra} FROM {table} ORDER BY {code_col}"):
                code, name, series, observations, first, last, loaded, updated, freq = row
                events = [e for e in cal[source] if e[1] == code]
                previous = [e for e in events if e[0] <= now]
                upcoming = [e for e in events if e[0] > now]
                have = adjusts.get(code, {})
                datasets.append({"source": source, "code": code, "name": name, "frequency": freq, "series": series, "observations": observations,
                                 "first_period": first.isoformat() if first else None, "last_period": last.isoformat() if last else None,
                                 "adjustment": ("both" if len(have) == 2 else "sa" if have.get(1) else "nsa" if have.get(0) else None) if source == "census" else None,
                                 "last_loaded_at": loaded.isoformat() if loaded else None, "source_updated_at": updated.isoformat() if updated else None,
                                 "last_release": {"at": eastern(previous[-1][0]), "period": previous[-1][3]} if previous else None,
                                 "next_release": {"at": eastern(upcoming[0][0]), "period": upcoming[0][3]} if upcoming else None})
        sources = []
        for source, label, *_ in SOURCES:
            mine = [d for d in datasets if d["source"] == source]
            sources.append({"key": source, "name": label, "datasets": len(mine), "series": sum(d["series"] or 0 for d in mine),
                            "observations": sum(d["observations"] or 0 for d in mine),
                            "first_period": min((d["first_period"] for d in mine if d["first_period"]), default=None),
                            "last_period": max((d["last_period"] for d in mine if d["last_period"]), default=None)})
        return {"sources": sources, "datasets": datasets,
                "totals": {"sources": len(sources), "datasets": len(datasets), "series": sum(s["series"] for s in sources),
                           "observations": sum(s["observations"] for s in sources)}}
    return cached("source-catalog", build)


def census_measures() -> dict:
    """{program: {measure: {seasonally adjusted flag: series count}}} for every Census program's US value series (one
    scan of the k_browse index, 15k entries)."""
    def build():
        out = {}
        for program, measure, sa_flag, count in query("SELECT program_code, measure_code, seasonally_adjusted, COUNT(*) FROM census_series "
                                                      "WHERE measure_kind='value' AND geo_code='US' GROUP BY program_code, measure_code, seasonally_adjusted"):
            out.setdefault(program, {}).setdefault(measure, {})[sa_flag] = count
        return out
    return cached("census-measures", build)


def source_series(source: str, dataset: str, adj: str, limit: int):
    """Series of one dataset with the latest value, change on a year earlier and a 12-point line."""
    per_measure = census_measures().get(dataset, {}) if source == "census" else {}
    measure = max(per_measure, key=lambda m: (sum(per_measure[m].values()), m), default=None)
    both = measure is not None and len(per_measure[measure]) == 2

    def build():
        if source == "census":
            if measure is None:
                return {"total": 0, "series": []}
            flag = 1 if adj == "sa" else 0
            where, args = "program_code=%s AND measure_code=%s AND geo_code='US'" + (" AND seasonally_adjusted=%s" if both else ""), \
                (dataset, measure) + ((flag,) if both else ())
            total = per_measure[measure][flag] if both else sum(per_measure[measure].values())
            rows = query(f"SELECT series_id, category_code, category_desc, unit, last_period, latest_value, latest_yoy_pct, seasonally_adjusted, measure_desc FROM census_series WHERE {where} "
                         "ORDER BY category_sort LIMIT %s", (*args, limit))
            table = "census_observation"
            window = "AND TRUE"
        else:
            table_name = f"{source}_series"
            total = query(f"SELECT COUNT(*) FROM {table_name} WHERE dataset_code=%s", (dataset,))[0][0]
            rows = query(f"SELECT series_id, series_code, title, unit, last_period, latest_value, latest_yoy_pct, seasonally_adjusted, measure FROM {table_name} WHERE dataset_code=%s "
                         "ORDER BY series_code LIMIT %s", (dataset, limit))
            table = f"{source}_observation"
            window = "AND frequency='M'"
        if not rows:
            return {"total": total, "series": []}
        last = max((r[4] for r in rows if r[4]), default=None)
        ids = [r[0] for r in rows]
        lines = {}
        if last:
            for series_id, day, value in query(f"SELECT series_id, period_date, value FROM {table} WHERE series_id IN ({marks(ids)}) {window} AND period_date > %s ORDER BY period_date",
                                              (*ids, month_back(last, 12))):
                if value is not None:
                    lines.setdefault(series_id, []).append([day.isoformat(), float(value)])
        return {"total": total, "series": [{"code": r[1], "title": r[2].split(": ", 1)[-1], "unit": r[3], "period": r[4].isoformat() if r[4] else None,
                                            "value": number(r[5]), "yoy_pct": number(r[6]), "sa": None if r[7] is None else bool(r[7]), "measure": r[8],
                                            "line": lines.get(r[0], [])[-12:]} for r in rows]}
    return cached(("source-series", source, dataset, adj if both else None, limit), build)   # one adjustment: one answer


def source_view(dataset: str | None, adj: str, limit: int = 12):
    adj = adjustment(adj)
    catalog = source_catalog()
    source, _, code = (dataset or "census:MARTS").partition(":")
    chosen = next((d for d in catalog["datasets"] if d["source"] == source and d["code"] == code), None)
    if chosen is None:
        raise RequestError(404, f"unknown dataset {dataset}")
    limit = max(1, min(limit, 100))
    return {"key": "source", "adj_requested": adj, **catalog, "selected": {**chosen, **source_series(source, code, adj, limit)},
            "note": "Counts are the loader's own persisted counters per dataset. Values are as stored (unit shown per series; MLN$ is millions of dollars)."}


# ── market size: actual annual retail sales (Monthly Retail Trade, not adjusted, sums of 12 months) ─────────────────────
MARKET_SECTORS = [("441", "Motor vehicle and parts dealers"), ("452", "General merchandise stores"), ("454", "Nonstore retailers"),
                  ("445", "Food and beverage stores"), ("722", "Food services and drinking places"), ("447", "Gasoline stations"),
                  ("446", "Health and personal care stores"), ("444", "Building materials and garden stores"),
                  ("448", "Clothing and accessories stores"), ("442", "Furniture and home furnishings stores"), ("443", "Electronics and appliance stores")]
MARKET_FIRST_YEAR = 2020


def market_size():
    def build():
        codes = [c for c, _ in MARKET_SECTORS] + [RETAIL_TOTAL]
        monthly = {}
        for code, day, value in query(
                "SELECT s.category_code, o.period_date, o.value FROM census_series s JOIN census_observation o ON o.series_id = s.series_id "
                f"WHERE s.program_code='MRTS' AND s.category_code IN ({marks(codes)}) AND s.measure_code='SM' AND s.geo_code='US' AND s.seasonally_adjusted=0 AND o.period_date >= %s",
                (*codes, date(MARKET_FIRST_YEAR, 1, 1))):
            if value is not None:
                monthly.setdefault(code, {})[day] = float(value)
        total = monthly.get(RETAIL_TOTAL, {})
        last = max(total)
        years = []
        for year in range(MARKET_FIRST_YEAR, last.year + 1):
            months = [d for d in total if d.year == year]
            if not months:
                continue
            row = {"year": year, "months": len(months), "ytd": len(months) < 12, "actual": True,
                   "total": round(sum(total[d] for d in months) / 1000, 1), "sectors": {}}
            for code, _ in MARKET_SECTORS:
                mine = [monthly.get(code, {}).get(d) for d in months]
                row["sectors"][code] = None if any(v is None for v in mine) else round(sum(mine) / 1000, 1)
            listed = [v for v in row["sectors"].values()]
            row["sectors"]["other"] = None if any(v is None for v in listed) else round(row["total"] - sum(listed), 1)
            years.append(row)
        for row in years:
            before = next((r for r in years if r["year"] == row["year"] - 1), None)
            row["total_yoy_pct"] = percent(row["total"], before["total"], 2) if before and not row["ytd"] and not before["ytd"] else None
        complete = [r for r in years if not r["ytd"]]
        span = complete[-1]["year"] - complete[0]["year"] if len(complete) > 1 else 0
        cagr = lambda a, b: None if not span or not a or not b else round(((b / a) ** (1 / span) - 1) * 100, 2)
        sectors = [{"key": c, "label": l, "cagr_pct": cagr(complete[0]["sectors"][c], complete[-1]["sectors"][c]) if complete else None} for c, l in MARKET_SECTORS]
        sectors.append({"key": "other", "label": "Other retail", "cagr_pct": cagr(complete[0]["sectors"]["other"], complete[-1]["sectors"]["other"]) if complete else None})
        return {"key": "market-size", "unit": "USD bn", "actual_through": last.isoformat(), "years": years, "sectors": sectors,
                "total_cagr_pct": cagr(complete[0]["total"], complete[-1]["total"]) if complete else None,
                "cagr_span": [complete[0]["year"], complete[-1]["year"]] if complete else None,
                "forecast": None, "forecast_available": False,
                "note": "Actual only: sums of the Census Monthly Retail Trade (MRTS) not-adjusted monthly sales for retail and food services (44X72) and its sectors; the current year is year to date. "
                        "No Coresight forecast (base, low, high) is stored in the database; the Market Size Forecasting page is an upload-driven model run.",
                "source": "US Census Bureau, Monthly Retail Trade Survey (MRTS), series SM, not adjusted"}
    return cached("market-size", build)


# ── overview ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def overview(adj: str):
    adj = adjustment(adj)

    def build():
        retail = retail_history(RETAIL_TOTAL, adj)
        rd, rv = retail["dates"], retail["value"]
        ri = latest_index(rv)
        rel = release_info("retail-sales", rd[ri])
        imp = imports_series(adj, "CONSUMER_GOODS")
        ih = imp["history"]
        idates = [date.fromisoformat(d) for d in ih["dates"]]
        ii = latest_index(ih["value"])
        data = inflation_data()
        months = [m for m in data["months"]]
        done = [m for m in months if m["headline"] is not None]
        latest = done[-1]
        est = [None if m["headline"] is None else round(m["headline"], 4) for m in months]
        edates = [m["period"] for m in months]
        inc = income_data()
        pd_, pi = inc["dates"], inc["series"]["personal_income"]
        xi = latest_index(pi["value"])
        est_changes = {}
        for name, n in (("1m", 1), ("3m", 3), ("1y", 12), ("2y", 24)):
            before = next((m for m in months if m["period"] == month_back(latest["period"], n)), None)
            est_changes[name] = None if before is None or before["headline"] is None else round(latest["headline"] - before["headline"], 4)
        est_changes["all"] = None if est[0] is None else round(latest["headline"] - est[0], 4)
        wages = inc["series"]["wages"]
        return {"key": "overview", "adj_requested": adj, "adj_applied": adj, "cards": {
            "retail_sales": {"label": "Retail sales", "unit": "USD bn", "period": rd[ri].isoformat(), "value": rv[ri], "mom_pct": retail["mom"][ri], "yoy_pct": retail["yoy"][ri],
                             "changes_pct": changes(rd, rv), "spark": spark(rd, rv), "released": rel["released"], "next_release": rel["next"]},
            "retail_inflation": {"label": "Retail inflation", "unit": "%", "adj_applied": "nsa", "period": latest["period"].isoformat(),
                                 "estimate_yoy": number(latest["headline"]), "total_cpi_yoy": latest["total_cpi"],
                                 "gap_pts": None if latest["total_cpi"] is None else round(latest["headline"] - latest["total_cpi"], 4),
                                 "changes_pts": est_changes, "spark": spark(edates, est),
                                 "spark_total_cpi": spark(edates, [m["total_cpi"] for m in months]),
                                 **releases("inflation", latest["period"])},
            "goods_imports": {"label": "Goods imports", "unit": "USD bn", "adj_applied": "sa", "period": ih["dates"][ii], "value": ih["total_goods"][ii],
                              "consumer_goods_value": ih["consumer_goods"][ii], "consumer_share_pct": ih["consumer_share"][ii],
                              "mom_pct": with_changes(idates, ih["total_goods"])["mom"][ii], "yoy_pct": with_changes(idates, ih["total_goods"])["yoy"][ii],
                              "changes_pct": changes(idates, ih["total_goods"]), "spark": spark(idates, ih["total_goods"]),
                              "released": imp["released"], "next_release": imp["next_release"]},
            "personal_income": {"label": "Personal income", "unit": "USD bn, annual rate", "adj_applied": "sa", "period": pd_[xi].isoformat(), "value": pi["value"][xi],
                                "yoy_pct": pi["yoy"][xi], "mom_pct": pi["mom"][xi], "wages_yoy_pct": wages["yoy"][xi],
                                "changes_pct": changes(pd_, pi["value"]), "spark": spark(pd_, pi["value"]), "spark_yoy": spark(pd_, pi["yoy"]),
                                **releases("income", pd_[xi])}},
                "note": "changes_pct: percent change of the level on 1, 3, 12 and 24 months earlier and on the first point of the series ('all'); retail_inflation.changes_pts: change of the estimate in points. "
                        "spark carries up to the last 121 monthly points.",
                "calendar": calendar(scope="key")}
    return cached(("overview", adj), build)


# ── files ────────────────────────────────────────────────────────────────────────────────────────────────────────
ADJ = ("sa", "nsa")
BEA_PERIODS = {"M": 13, "Q": 5, "A": 5}     # what /macro/bea shows: enough for the year-earlier column
SERIES = {"retail-sales": retail_series, "inflation": inflation_series, "imports": imports_series, "income": income_series}
FILES = [   # file name under v1/macro (= URL under /api/v1/macro) -> its answer
    (r"overview\.(sa|nsa)", overview),
    (r"series/(retail-sales|inflation|imports|income)\.(sa|nsa)\.(\w+)", lambda key, adj, category: SERIES[key](adj, category)),
    (r"bea/(\w+)\.([MQA])", lambda table, freq: bea_series(table, freq, BEA_PERIODS[freq])),
    (r"source/(census|bls|bea|fred)\.(\w+)\.(sa|nsa)",          # census: every category (the sector picker); others: 12 shown
     lambda source, code, adj: source_view(f"{source}:{code}", adj, 100 if source == "census" else 12)),
    (r"market-size", market_size),
    (r"calendar\.(key|all)", lambda scope: calendar(scope=scope)),
]
DEPS = {    # file family -> stamp keys (prefixes) whose move rebuilds it; the release cards follow their calendar
    "overview": ("census:MARTS", "census:FT900", "bls:cu", "bea:", "cal:census", "cal:bls", "cal:bea", "day"),
    "series/retail-sales": ("census:MARTS", "cal:census", "day"),
    "series/inflation": ("bls:cu", "cal:bls", "day"),
    "series/imports": ("census:FT900", "cal:census", "day"),
    "series/income": ("bea:", "cal:bea", "day"),
    "bea": ("bea:", "cal:bea", "day"),
    "source": ("",),
    "market-size": ("census:MRTS",),
    "calendar": ("cal:", "day"),
}


def stamp() -> dict:
    """What the files follow, in one small query: each loader's last load, a checksum of each calendar's rows (they are
    refetched hourly, mostly unchanged) and how many of its releases have passed (a release card flips), and the day
    (the calendar window and date-only releases move); and this file's hash (new code rewrites every file)."""
    rows = query(" UNION ALL ".join(
        [f"SELECT CONCAT('{source}:', {code}), last_loaded_at FROM {table}" for source, _, table, code, *_ in SOURCES]
        + [f"SELECT 'cal:{source}', CONCAT(SUM(CRC32(CONCAT_WS('|', release_at, {cols}))), '/', SUM(release_at <= UTC_TIMESTAMP())) "
           f"FROM {source}_release_calendar" for source, cols in (("census", "program_code, indicator_name, reference_period"),
                                                                    ("bls", "dataset_code, release_name"), ("bea", "dataset_code, release_name"),
                                                                    ("fred", "dataset_code, release_name"))]
        + ["SELECT 'day', UTC_DATE()"]))
    return {**{key: str(value) for key, value in rows}, "code": hashlib.sha1(Path(__file__).read_bytes()).hexdigest()[:12]}


def answer(name: str):
    for pattern, build in FILES:
        found = re.fullmatch(pattern, name)
        if found:
            return build(*found.groups())
    raise RequestError(404, f"no macro view {name}")


def family_names(family: str) -> list:
    """Every file of a family: each option the screens offer (series categories as the answer lists them)."""
    if family == "overview":
        return [f"overview.{adj}" for adj in ADJ]
    if family.startswith("series/"):
        return [f"{family}.{adj}.{c['key']}" for c in SERIES[family[7:]]("sa", None)["categories"] for adj in ADJ]
    if family == "bea":
        return [f"bea/{t['key']}.{freq}" for t in bea_tables_list() for freq in BEA_PERIODS]
    if family == "source":
        return [f"source/{d['source']}.{d['code']}.{adj}" for d in source_catalog()["datasets"] for adj in ADJ]
    if family == "calendar":
        return ["calendar.key", "calendar.all"]
    return [family]


def write(name: str, doc) -> int:
    from publisher.engine import write_gz         # the engine's atomic write (temp file + rename in the same folder)
    path = OUT / f"{name}.json.gz"
    write_gz(path, doc)
    return path.stat().st_size


def publish(force: bool = False) -> dict | None:
    """Rewrite the files whose stamps moved since the last run (all of them with force or on a fresh disk)."""
    started = time.perf_counter()
    now = stamp()
    before = {} if force or not STAMP_FILE.exists() else json.loads(gzip.decompress(STAMP_FILE.read_bytes()))
    moved = {key for key in now.keys() | before.keys() if now.get(key) != before.get(key)}
    families = [f for f, deps in DEPS.items() if "code" in moved or any(key.startswith(dep) for key in moved for dep in deps)]
    if not families:
        return None
    done = {"families": families, "files": 0, "bytes": 0, "refused": {}}
    def write_all():
        for family in families:
            for name in family_names(family):
                try:
                    done["bytes"] += write(name, answer(name))
                    done["files"] += 1
                except RequestError as e:          # an option with no data (a table without that frequency): no file
                    done["refused"][name] = e.message

    memoized(write_all)
    write("stamp", now)
    if "bea" in families:
        write("refused", done["refused"])
    done["seconds"] = round(time.perf_counter() - started, 2)
    return done


def keep_published(module: str, every_s: int) -> None:
    """For a background thread in the API: every every_s run `python -m <module> publish` in a child process (it
    exits at once when nothing moved), so the API's own memory never holds the rows or a connection."""
    while True:
        try:
            subprocess.run([sys.executable, "-m", module, "publish"], cwd=ROOT, timeout=900)
        except Exception as e:
            print(f"{module} publish failed: {e}", file=sys.stderr)
        time.sleep(every_s)


# ── HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
def send(request: Request, doc, status: int = 200) -> Response:
    from starlette.responses import Response
    body = json.dumps(doc, separators=(",", ":"), default=lambda o: o.isoformat() if hasattr(o, "isoformat") else float(o)).encode()
    headers = {"Cache-Control": "private, no-cache"} if status == 200 else {}
    if len(body) > 1400 and "gzip" in request.headers.get("accept-encoding", ""):
        body, headers = gzip.compress(body, 5), {**headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
    return Response(body, status_code=status, media_type="application/json", headers=headers)


def file_path(name: str) -> Path:
    """The view's file, written first when it is missing (a fresh disk before the first publish)."""
    path, refused = OUT / f"{name}.json.gz", OUT / "refused.json.gz"
    if not path.exists():
        known = json.loads(gzip.decompress(refused.read_bytes())) if refused.exists() else {}
        if name in known:                             # an option the data does not have: no file, no database call
            raise RequestError(404, known[name])
        write(name, memoized(answer, name))
    return path


async def file_route(request: Request, who: dict):
    from starlette.concurrency import run_in_threadpool
    name = request.path_params["name"]
    if not any(re.fullmatch(pattern, name) for pattern, _ in FILES):
        return send(request, {"error": f"no macro view {name}"}, 404)
    try:
        path = await run_in_threadpool(file_path, name)
    except RequestError as e:
        return send(request, {"error": e.message}, e.status)
    from api.main import gz_file                      # main imports this module: borrow its file answer at call time
    return gz_file(path, request=request)


async def calendar_route(request: Request, who: dict):
    """/api/v1/macro/calendar?from=&to=&scope=: a window of your choosing, answered live (the default windows are files)."""
    from starlette.concurrency import run_in_threadpool
    q = request.query_params
    try:
        return send(request, await run_in_threadpool(memoized, calendar, *(date.fromisoformat(q[k]) if q.get(k) else None for k in ("from", "to")),
                                                     q.get("scope", "key")))
    except RequestError as e:
        return send(request, {"error": e.message}, e.status)
    except ValueError as e:
        return send(request, {"error": str(e)}, 400)


ROUTES = [
    ("/api/v1/macro/calendar", calendar_route, ["GET"], False),
    ("/api/v1/macro/{name:path}", file_route, ["GET"], False),
]

if __name__ == "__main__":
    if sys.argv[1:2] != ["publish"]:
        sys.exit("usage: python -m api.macro publish [--force]")
    done = publish(force="--force" in sys.argv[2:])
    if done:
        print(f"macro publish: {json.dumps(done)}", flush=True)
