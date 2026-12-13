"""Coresight's retail-inflation estimate and goods-imports changes, computed from the warehouse.

Both reproduce the analysts' monthly workbooks cell for cell (the workbooks are the specification;
see docs/retail-calcs-workbook-audit.md):

- US Retail Inflation.xlsx: retail-specific inflation = the BLS CPI-U 12-month changes (not seasonally
  adjusted) of 14 retail categories plus core goods, each weighted by its share of retail sales
  ("Categories vs. Retail" tab), summed. Inputs come from bls_observation; weights are the workbook's.
- BEA Imports data by month.xlsx, "Imports By Category": FT-900 Exhibit 8 imports of goods by end-use
  category and commodity (seasonally adjusted, $ millions) and their change on a year or two earlier.

Rules the workbook applies differently by year are kept per year in YEAR_RULES, not unified: the analysts
have not yet said which is intended (docs/retail-calcs-workbook-audit.md, open questions).
"""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from . import catalog

# CPI category -> BLS CPI-U U.S. city average, not seasonally adjusted. Order = "Categories vs. Retail" rows 25-38.
CPI_SERIES = {
    "Household furnishings and supplies": "CUUR0000SAH31",
    "Recreation commodities": "CUUR0000SARC",
    "Video and audio products": "CUUR0000SERAC",
    "Sports equipment": "CUUR0000SERC02",
    "Apparel": "CUUR0000SAA",
    "Food at home": "CUUR0000SAF11",
    "Housekeeping supplies": "CUUR0000SEHN",
    "Personal care products": "CUUR0000SEGB",
    "Medical care commodities": "CUUR0000SAM1",
    "Tobacco and smoking products": "CUUR0000SEGA",
    "Newspapers and magazines": "CUUR0000SERG01",
    "Stationery, stationery supplies, gift wrap": "CUUR0000SS33032",
    "Recreational books": "CUUR0000SERG02",
    "Music instruments and accessories": "CUUR0000SERE03",
}
CORE_GOODS = "CUUR0000SACL1E4"      # Commodities less food, energy, and used cars and trucks: the residual
IT_COMMODITIES = "CUUR0000SEEEC"    # averaged with video and audio products in the years that do so
ALL_ITEMS = "CUUR0000SA0"           # Total CPI, the line the workbook charts the estimate against (not an input)
RESIDUAL = "Residual: commodities less food, energy, and used cars and trucks"

# Share of retail sales by weight year: CPI_SERIES order, then the revised residual (row 40).
# Copied from the cached values of "Categories vs. Retail"!O25:S40 (2021-2025 columns) of the analysts' corrected
# workbook (2026-12-02): every year divides by its own retail total, so each year's shares sum to 1.
WEIGHTS = {
    2021: (0.09865191694345533, 0.047462134524007125, 0.07046655514746455, 0.023508315777633515, 0.1214420928577591, 0.2734782740323286, 0.03869574513063759, 0.03460976245694539, 0.13261544594269026, 0.02387738379572556, 0.016987973395306263, 0.007145766797551595, 0.005492872017088637, 0.0017819677657555724, 0.10378379341565086),
    2022: (0.09319458741067481, 0.05550141404340881, 0.06877682234648436, 0.02200937374979513, 0.11625033057284272, 0.2876860603771279, 0.03487918730960032, 0.03601864157176721, 0.1184452148523253, 0.023961996528298148, 0.01553884408823449, 0.005706989185155691, 0.00538409606183138, 0.0015453860575103554, 0.11510105584494339),
    2023: (0.09214490108827465, 0.05769221681242794, 0.0724924095916886, 0.02261506479235938, 0.1176205735023047, 0.2912266731591767, 0.035491517837991766, 0.037532357585901, 0.12815340608644846, 0.022963399505772187, 0.016700894392774508, 0.005822028762934372, 0.005636147835380018, 0.0016302986311327163, 0.09227811041543289),
    2024: (0.09160680545406075, 0.05865161142011312, 0.075303515633277, 0.02276902954161636, 0.11867821938086462, 0.2917917915952665, 0.03582164816424123, 0.03812851714022851, 0.1334362009223306, 0.021559077495921234, 0.017466035772670103, 0.005847852053822818, 0.0058108012488355554, 0.0016289255424955242, 0.08149996863425607),
    2025: (0.09113157106902388, 0.06012849601955458, 0.07674809366569005, 0.02287314200179265, 0.12039003848201149, 0.2904953764071268, 0.03587569685742816, 0.03850610414690155, 0.13861604967448296, 0.020169189973350717, 0.018025422219655293, 0.005875555072900661, 0.00594912830966867, 0.0016285535381891536, 0.07358758256222343),
}

# Report year -> (weight year, video input) exactly as that year's Calc tab applies them. "average" weights the
# mean of video-and-audio and IT commodities; "video" weights video-and-audio alone.
YEAR_RULES = {
    2021: (2021, "video"), 2022: (2022, "average"), 2023: (2023, "average"),
    2024: (2024, "average"), 2025: (2024, "average"), 2026: (2025, "average"),
}


def rules_for(year):
    """(weight_year, video_rule, carried_forward): a year the workbook never covered reuses the latest rule, flagged."""
    if year in YEAR_RULES:
        return (*YEAR_RULES[year], False)
    latest = max(y for y in YEAR_RULES if y < year) if any(y < year for y in YEAR_RULES) else min(YEAR_RULES)
    return (*YEAR_RULES[latest], True)


def twelve_month_change(now, year_ago):
    """The 12-month percent change BLS publishes: from the index levels, one decimal, half up."""
    if now is None or year_ago is None:
        return None
    # str() first: Decimal(100.05) from a float is 100.0499..., which would round the wrong way.
    return float(((Decimal(str(now)) / Decimal(str(year_ago)) - 1) * 100).quantize(Decimal("0.1"), ROUND_HALF_UP))


def retail_inflation(changes, year):
    """One month's estimate from {series_code: 12-month % change}. headline is None when any input is missing."""
    weight_year, video_rule, carried = rules_for(year)
    shares = WEIGHTS[weight_year]
    rows, missing = [], []
    for (label, code), share in zip(CPI_SERIES.items(), shares):
        change = changes.get(code)
        if code == CPI_SERIES["Video and audio products"] and video_rule == "average":
            it = changes.get(IT_COMMODITIES)
            change = None if change is None or it is None else (change + it) / 2
        rows.append({"category": label, "series": code, "change": change, "weight": share})
    rows.append({"category": RESIDUAL, "series": CORE_GOODS, "change": changes.get(CORE_GOODS), "weight": shares[-1]})
    for row in rows:
        row["contribution"] = None if row["change"] is None else row["change"] * row["weight"]
        if row["change"] is None:
            missing.append(row["series"])
    headline = None if missing else sum(row["contribution"] for row in rows)
    return {"headline": headline, "rows": rows, "weight_year": weight_year, "video_rule": video_rule,
            "rules_carried_forward": carried, "missing": missing}


def cpi_changes(conn=None, first_year=2020):
    """{date(year, month, 1): {series_code: 12-month % change}} from the warehouse CPI index levels."""
    codes = (*CPI_SERIES.values(), CORE_GOODS, IT_COMMODITIES, ALL_ITEMS)
    levels = {}
    with catalog.connection(conn) as db, db.cursor() as cur:
        cur.execute("SELECT s.series_code, o.period_date, o.value FROM bls_series s "
                    "JOIN bls_observation o ON o.series_id = s.series_id AND o.frequency = 'M' "
                    "WHERE s.series_code IN %s AND o.period_date >= %s",
                    (codes, date(first_year - 1, 1, 1)))
        for row in cur.fetchall():
            code, period, value = row.values() if isinstance(row, dict) else row
            levels[(code, period)] = value
    out = {}
    for (code, period), value in levels.items():
        if period.year < first_year:
            continue
        change = twelve_month_change(value, levels.get((code, period.replace(year=period.year - 1))))
        if change is not None:
            out.setdefault(period, {})[code] = change
    return out


def retail_inflation_history(conn=None, first_year=2021):
    """Every month from first_year: the estimate plus its inputs, rules, missing-input flags and Total CPI."""
    changes = cpi_changes(conn, first_year)
    if not changes:
        return []
    months, period = [], date(first_year, 1, 1)
    while period <= max(changes):
        found = changes.get(period, {})
        months.append({"period": period, "all_items": found.get(ALL_ITEMS), **retail_inflation(found, period.year)})
        period = date(period.year + period.month // 12, period.month % 12 + 1, 1)
    return months


def imports_by_category(conn=None):
    """FT-900 Exhibit 8 imports of goods, seasonally adjusted, $ millions, in the exhibit's order: one row per line,
    {category, level (0 totals, 1 end-use group, 2 commodity), group (its end-use group), values {period: value}}."""
    rows = {}
    with catalog.connection(conn) as db, db.cursor() as cur:
        cur.execute("SELECT s.category_desc, s.category_level, s.category_sort, o.period_date, o.value FROM census_series s "
                    "JOIN census_observation o ON o.series_id = s.series_id "
                    "WHERE s.program_code = 'FT900' AND s.measure_code = 'IMP' AND s.seasonally_adjusted = 1")
        for row in cur.fetchall():
            name, level, sort, period, value = row.values() if isinstance(row, dict) else row
            line = rows.setdefault(name, {"category": name, "level": level, "sort": sort, "values": {}})
            line["values"][period] = None if value is None else float(value)
    # A group's lines share its sort + 1 (Exhibit 8 re-sorts them by monthly change each release): name order is stable.
    ordered = sorted(rows.values(), key=lambda r: (r["sort"], r["level"] == 2, r["category"]))
    names = {r["sort"]: r["category"] for r in ordered if r["level"] == 1}
    for row in ordered:
        row["group"] = names.get(row["sort"] // 100 * 100) if row["level"] else None
    return ordered


def change_on_earlier(values, years=1):
    """{period: fraction} — (value / value `years` earlier) - 1, as the YoY and Yo2Y tabs compute it.
    No result where either value is missing or the earlier one is zero (Census prints "(-)" for zero)."""
    out = {}
    for period, value in values.items():
        earlier = values.get(period.replace(year=period.year - years))
        out[period] = None if value is None or not earlier else value / earlier - 1
    return out
