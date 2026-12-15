"""What every Company page shares (BIP-NextJs web/src/company: CompanyFrame.tsx, data.ts, feed.ts, financials/figures.ts).

The company of the URL (?t=&period=&range=), its published views (the same files the Next.js app fetches), the selectors
that read cells out of them, the view each tab shows under the Range filter (cut here from the tab's base file, as
filters.ts does in the browser), the headline figures, the earnings calendar and the sources footer. Every number shown
comes from a view cell; the only arithmetic is data.ts's: a change or share between two shown cells, free cash flow.
"""
from __future__ import annotations

import ast
import math
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from functools import cache
from html import escape, unescape
from pathlib import Path
from types import SimpleNamespace

import streamlit as st

from bip import data, ui

PERIOD_TABS = {"key_stats", "income_statement", "balance_sheet", "cash_flow", "ratios", "estimates", "forecasting", "segment_data"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
MON = {m[:3]: i + 1 for i, m in enumerate(MONTHS)}
UNITS = {"Millions (mm)": (1.0, "Millions"), "Billions (bn)": (0.001, "Billions"), "Thousands (k)": (1000.0, "Thousands")}
MONEY_TABS = {"income_statement", "balance_sheet", "cash_flow", "key_stats", "segment_data"}   # the tabs the Currency filter converts
EXCEL_TITLES = {"income_statement": "Income Statement", "balance_sheet": "Balance Sheet", "cash_flow": "Cash Flow"}


# ── numbers and text (data.ts, figures.ts) ───────────────────────────────────────────────────────────────────────────
def is_empty(cell) -> bool:
    return cell is None or cell == "" or cell == "-"


def show(cell) -> str:
    return "—" if is_empty(cell) else cell


def parse_number(cell):
    """"93,561.00" → 93561, "12.5%" → 12.5, "(4)" → -4, "-" → None; text around the number → None."""
    if is_empty(cell):
        return None
    text = re.sub(r"^\((.*)\)$", r"-\1", re.sub(r"[$,%\s+]", "", cell))
    try:
        n = float(text)
    except ValueError:
        return None
    return n if text and math.isfinite(n) else None


def fmt(n: float, digits: int = 2) -> str:
    """n.toLocaleString("en-US", {fixed digits}): the shortest decimal of the double, halves away from zero."""
    q = Decimal(repr(float(n))).quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP)
    return f"{q:,.{digits}f}"


def to_fixed(n: float, digits: int) -> str:
    """JavaScript's n.toFixed(digits): the exact binary value, a tie rounds up (away from zero)."""
    q = Decimal(abs(n)).quantize(Decimal(1).scaleb(-digits), ROUND_HALF_UP)
    return f"{'-' if n < 0 else ''}{q:.{digits}f}"


def tidy(cell) -> str:
    """"$ 78.60B" → "$78.60B", "4,368.00" → "4,368", a leading "-" → "−"."""
    return re.sub(r"^-(?=[\d$])", "−", re.sub(r"\.00$", "", re.sub(r"\$\s+", "$", show(cell))))


def day(text, year: bool = True) -> str:
    """"Dec-09-2026" or "2026-12-09" → "Dec 9, 2026" (`year=False` → "Dec 9"); "" when there is no date."""
    m = re.search(r"([A-Z][a-z]{2})-(\d{2})-(\d{4})", text or "")
    iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text or "")
    try:
        d = date(int(m[3]), MON[m[1]], int(m[2])) if m else date(int(iso[1]), int(iso[2]), int(iso[3])) if iso else None
    except (KeyError, ValueError):
        d = None
    return "" if d is None else f"{d:%b} {d.day}" + (f", {d.year}" if year else "")


def weekday(iso: str, style: str) -> str:
    """"2026-11-18" → "Wed" ("short") or "Wednesday" ("long")."""
    return date.fromisoformat(iso[:10]).strftime("%a" if style == "short" else "%A")


def call_day(iso) -> str:
    """"2026-11-18" → "Wed Nov 18, 2026"."""
    return f"{weekday(iso, 'short')} {day(iso)}" if iso else ""


def percent_change(start, end):
    a, b = parse_number(start), parse_number(end)
    return None if a is None or b is None or a == 0 else f"{'+' if b >= a else '-'}{fmt(abs((b - a) / abs(a)) * 100, 1)}%"


def share(part, total):
    a, b = parse_number(part), parse_number(total)
    return None if a is None or b is None or b == 0 else f"{fmt(a / b * 100, 0)}%"


def difference(actual, base, digits: int = 2):
    a, b = parse_number(actual), parse_number(base)
    return None if a is None or b is None else f"{'+' if a >= b else '-'}{fmt(abs(a - b), digits)}"


def delta_of(text):
    """A signed change ("+1.9%", "-4,908") as (value, direction) for ui.delta_html / metric "delta"."""
    if not text:
        return None
    down = text.startswith("-")
    return ("−" + text[1:] if down else text, "down" if down else "up")


def billions(cell) -> str:
    n = parse_number(cell)
    return "—" if n is None else f"{'−' if n < 0 else ''}${to_fixed(abs(n) / 1000, 1)}B"


def millions(cell) -> str:
    n = parse_number(cell)
    return "—" if n is None else fmt(n, 0).replace("-", "−")


def fiscal_year(col: dict) -> str:
    return f"FY{col['end'][:4] if col['end'] else col['label']}"


def period_name(col: dict, period) -> str:
    return fiscal_year(col) if (period or "").lower() == "annual" else col["label"]


# ── tables (data.ts table, findRow, statement) ───────────────────────────────────────────────────────────────────────
def parse_column(raw: str) -> dict:
    found = re.search(r"([A-Z][a-z]{2})-(\d{2})-(\d{4})", raw)
    end = f"{found[3]}-{MON.get(found[1], 0):02d}-{found[2]}" if found else None
    kind = (re.search(r"\s([AEF])$", raw) or [None, ""])[1]
    fiscal = (re.search(r"FQ\d", raw) or [None])[0]
    year = re.match(r"^Annual (\d{4})", raw)
    label = f"{fiscal + ' ' if fiscal else ''}{found[1]} {found[3]}" if found else year[1] if year else raw
    return {"key": raw, "label": label, "end": end, "kind": kind, "fiscal": fiscal}


def table(view, index: int = 0) -> dict:
    """Table `index` of a view: {"title", "columns", "rows", "sections"} (the first row of the view's table is its header)."""
    tables = (view or {}).get("tables") or []
    rows = tables[index]["rows"] if index < len(tables) else []
    if not rows:
        return {"title": "", "columns": [], "rows": [], "sections": []}
    parsed, sections, section, after = [], [], "", ""
    for cells in rows[1:]:
        label, *more = cells[0].split(" ⓘ")
        header = all(c == "" for c in cells[1:])
        row = {"label": label, "cells": cells[1:], "header": header, "section": section, "after": after}
        if more:
            row["note"] = " ⓘ".join(more)
        if header:
            section = label
            sections.append({"name": label, "rows": []})
        else:
            after = label
            if not sections:
                sections.append({"name": "", "rows": []})
            sections[-1]["rows"].append(row)
        parsed.append(row)
    return {"title": rows[0][0], "columns": [parse_column(c) for c in rows[0][1:]], "rows": parsed, "sections": sections}


def find_row(t: dict, spec: str):
    """A row by label: "Total Revenue", or "Gross Profit > Margin %" (parent = its section or the row above)."""
    parent, label = spec.split(" > ") if " > " in spec else (None, spec)
    return next((r for r in t["rows"] if not r["header"] and r["label"] == label
                 and (parent is None or parent in (r["section"], r["after"]))), None)


def statement(view, picks: list[tuple], views: dict | None = None, index: int = 0) -> dict:
    """The picked rows (label drawn, source row, other tab or None) in order, then every other data row (`more`). A pick
    from another tab is joined to this view's columns by period end date (actual columns only)."""
    t = table(view, index)
    rows = []
    for label, source, tab in picks:
        other = table((views or {}).get(f"{tab}.{(view or {}).get('period', '').lower()}")) if tab else t
        found = find_row(other, source)
        if not found:
            rows.append({"label": label, "cells": ["-"] * len(t["columns"]), "header": False, "section": "", "after": "", "missing": True})
        elif other is t:
            rows.append({**found, "label": label})
        else:
            at = lambda col: next((i for i, c in enumerate(other["columns"]) if col["end"] and c["end"] == col["end"] and c["kind"] not in ("E", "F")), -1)
            rows.append({**found, "label": label, "cells": [found["cells"][i] if (i := at(col)) >= 0 else "-" for col in t["columns"]]})
    used = {source for _, source, _ in picks}
    return {"columns": t["columns"], "rows": rows, "more": [r for r in t["rows"] if not r["header"] and r["label"] not in used]}


def segment_revenue(t: dict) -> list[dict]:
    """The Revenues section as the design's category rows: share of the last column's Total, change on the column before."""
    rows = [r for r in next((s["rows"] for s in t["sections"] if s["name"] == "Revenues"), []) if r["label"] != "Currency"]
    total = next((r for r in rows if r["label"] == "Total"), None)
    last = len(t["columns"]) - 1
    return [{"label": r["label"], "cells": r["cells"], "share": share(r["cells"][last], total and total["cells"][last]),
             "change": percent_change(r["cells"][last - 1], r["cells"][last]), "total": r["label"] == "Total"}
            for r in rows if not all(is_empty(c) for c in r["cells"])]


def estimates(v) -> dict:
    """Estimates view: {"columns", "groups": {"Revenue Estimates": rows, "EPS Estimates": ..., "EPS Trend", "EPS Revisions"}}."""
    t = table(v)
    return {"columns": t["columns"], "groups": {s["name"]: s["rows"] for s in t["sections"]}}


# ── profile and headline figures (data.ts profileFacts, keyStatCards; figures.ts) ─────────────────────────────────────
def plain(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", re.sub(r"<style[\s\S]*?</style>", "", html))
    return re.sub(r"\s+", " ", text.replace("&nbsp;", " ").replace("&amp;", "&")).strip()


def profile_facts(view) -> dict:
    """The Company Profile view as facts (At a glance), quote (Stock Quote), description and executive pay."""
    facts, description = {}, ""
    for h in data.html_blocks((view or {}).get("blocks", [])):
        for m in re.finditer(r'<div class="info-label(?:-right)?"[^>]*>([\s\S]*?)</div>\s*<div class="info-value(?:-right)?"[^>]*>([\s\S]*?)</div>', h):
            facts[plain(m[1])] = plain(m[2])
        if d := re.search(r'business-description-text">([\s\S]*?)</div>', h):
            description = plain(d[1])
    tables = (view or {}).get("tables") or []
    quote = {r[0]: r[1] for r in (tables[1]["rows"] if len(tables) > 1 else []) if len(r) > 1}
    executives = [dict(zip(("name", "position", "year", "salary", "bonus", "stock", "total"), r)) for r in (tables[0]["rows"][1:] if tables else [])]
    return {"facts": facts, "quote": quote, "description": description, "executives": executives}


def spot(to: str | None):
    """(rate, sign): US dollars into the Currency filter's currency at today's spot rate, and how an amount is written
    ("$" or "HKD "). Without a rate the page stays in dollars."""
    rate = ((data.load("v1/fx/USD") or {}).get("spot") or {}).get(to) if to and to != "USD" else None
    return (rate, f"{to} ") if rate else (1.0, "$")


def in_currency(text, to: str):
    """Every dollar amount in a figure's text ("$117.62B", "Dec 9 close, $171.77", "$91–$181", "−$1.23") in the
    Currency filter's currency at today's spot rate ("HKD 913.31B"); per-share figures included."""
    rate, sign = spot(to)
    if not text or sign == "$":
        return text
    def one(m):
        digits = len(m[1].split(".")[1]) if "." in m[1] else 0
        value, unit = float(m[1].replace(',', '')) * rate, m[2]
        while unit in ("M", "B") and value >= 1000:      # KRW 109,931B → KRW 109.93T: short enough for a card
            value, unit = value / 1000, {"M": "B", "B": "T"}[unit]
        return f"{sign}{fmt(value, digits)}{unit}"
    return re.sub(r"\$([\d,]+(?:\.\d+)?)([TBM]?)", one, text).replace(f"–{sign}", "–")   # a range names it once


def figures(profile) -> dict:
    """Market cap, revenue TTM, EPS, P/E, 52-week range ... written the design's way ("$78.60B", "Dec 9 close, $171.77")."""
    p = profile_facts(profile)
    facts, quote = p["facts"], p["quote"]
    cap = quote.get("Market Capitalization")
    as_of = (re.search(r"as of (\S+)", cap or "") or [None, None])[1]
    close = quote.get("Closing Price")
    high, low = ([parse_number(s) for s in quote.get("52 Week High/Low", "").split("/")] + [None])[:2]
    revenue = re.match(r"^\$\s*([\d,.]+)\s*\(in (Billions|Millions)\)", facts.get("Revenue (TTM)", ""))
    eps = parse_number(facts.get("EPS"))
    dividend = parse_number(facts.get("Dividend Yield"))
    exchange = facts.get("Exchange")
    return {
        "market_cap": tidy(re.sub(r" as of .*", "", cap)) if cap else None,
        "close_note": f"{day(as_of, False)} close, {tidy(close)}" if as_of and close else None,
        "as_of": day(as_of), "as_of_short": day(as_of, False),
        "revenue_ttm": f"${revenue[1]}{'B' if revenue[2] == 'Billions' else 'M'}" if revenue else None,
        "latest_quarter": day(facts.get("Latest Quarter")),
        "eps_ttm": None if eps is None else f"{'−' if eps < 0 else ''}${fmt(abs(eps))}",
        "pe": facts.get("P/E Ratio"),
        "range52": f"${fmt(low, 0 if low >= 10 else 2)}–${fmt(high, 0 if low >= 10 else 2)}" if high is not None and low is not None else None,
        "dividend_yield": None if dividend is None else f"{fmt(dividend * 100)}%",
        "shares_out": f"{quote['Shares Out. (mm)']}M" if quote.get("Shares Out. (mm)") else None,
        "exchange": (re.search(r"\(([^)]+)\)$", exchange) or [None, exchange])[1] if exchange else None,
        "fiscal_year_end": facts.get("Fiscal Year End"),
    }


# ── the company and its views (CompanyFrame.tsx) ────────────────────────────────────────────────────────────────────
def view(ticker: str, tab: str, period: str = "annual"):
    """A tab's published default view (period "annual" | "quarterly"; a tab without periods reads its "na" file)."""
    return data.load(f"v1/md/{ticker}/{tab}.{period if tab in PERIOD_TABS else 'na'}")


def views(ticker: str) -> dict:
    """Every default view of the ticker by "tab.period" (company/data.ts loadCompany)."""
    return {f"{tab}.{p}": view(ticker, tab, p) for tab in PERIOD_TABS | {"company_profile", "ratings"}
            for p in (("annual", "quarterly") if tab in PERIOD_TABS else ("na",))}


def frame():
    """The company of the URL, or None after drawing what Next.js draws without one (CompanyFrame)."""
    ticker = ui.query("t").upper()
    if not ticker:
        st.html('<div class="pv-title"><div class="pv-title__tx"><h1>Company</h1>'
                '<p class="pv-title__d">Choose a company to see its pages</p></div></div>')
        ui.lookup("company", st.session_state.get("bip-route", "/company/financials").split("/")[-1])
        return None
    title = data.company_title(ticker)
    loaded = data.load(f"v1/md/{ticker}/header") or view(ticker, "company_profile")
    if not loaded and not title["known"]:
        st.html(f'<p class="dk-empty"><b>No company with the ticker {escape(ticker)}</b>Choose a company in the sidebar</p>')
        return None
    c = {"ticker": ticker, "period": "quarterly" if ui.query("period") == "quarterly" else "annual",
         "range": ui.query("range") if ui.query("range") in ("3", "10", "all") else "5",
         "name": title["name"], "title": title, "loaded": bool(loaded), "preparing": data.preparing(f"v1/md/{ticker}/header")}
    reported, choices = ui.currencies(ticker)
    c["currency"] = ui.query("cur").upper() if ui.query("cur").upper() in choices else reported
    if c["preparing"]:                                # not built yet: "—" everywhere, the page reruns when it lands
        st.html(data.PREPARING_NOTE)
    elif not loaded:
        st.html(f'<p class="dx-note" role="alert">{escape(c["name"])}’s data could not be loaded: company data not available</p>')
    return c


def start_for(v: dict, years: str):
    """The Start option for "last N years": N years before the view's end (same month), else the first option after."""
    options = v["controls"]["start_dt_shared"]["options"]
    end = v["controls"].get("end_dt_shared", {}).get("value") or (options[-1] if options else "")
    if years == "all":
        return options[0] if options else None
    year = int(end[-4:]) - int(years)
    exact = f"{end[:-4]}{year}"
    return exact if exact in options else next((o for o in options if int(o[-4:]) >= year), options[0] if options else None)


def month_year(iso: str) -> str:
    return f"{MONTHS[int(iso[5:7]) - 1]} {iso[:4]}"


def by_label(dates) -> dict:
    """The page's date_values: "January 2026" → its date (a later date of the same month wins)."""
    return {month_year(d): d for d in dates}


def head_cell(label: str, kind: str = "") -> str:
    lines = label.split("\n")
    return re.sub(r"\s+", " ", f"{lines[0] if len(lines) >= 2 else ''} {lines[1] if len(lines) >= 2 else label} {kind}").strip()


def rate_for(base: dict, to: str, when: str | None, historical: bool):
    if to == base["from"]:
        return 1.0
    fx = data.load(f"v1/fx/{base['from']}") or {}
    return (fx.get("hist", {}).get(to, {}).get(when) if historical else fx.get("spot", {}).get(to)) if fx.get("from") == base["from"] else None


def statement_rows(base: dict, c: dict):
    """filters.ts statementTable as the table's cell texts (None: not drawable here; [] : "No data available")."""
    units = UNITS.get(c["units_select"])
    labels = by_label(p["date"] for p in base["periods"])
    start, end = labels.get(c["start_dt_shared"]), labels.get(c["end_dt_shared"])
    if not units or not start or not end:
        return None
    cols = [(i, p) for i, p in enumerate(base["periods"]) if start <= p["date"] <= end]
    historical = c["conversion_mode_select"] == "Historical"
    rates = [rate_for(base, c["currency_to_unified"], p["date"], historical) for _, p in cols]
    if any(r is None for r in rates):
        return None
    if c["sort_order_select_shared"] == "Latest":
        cols, rates = cols[::-1], rates[::-1]
    rows = [r for r in base["rows"] if base["keep"] == "all" or any(r["values"][i] is not None for i, _ in cols)]
    if not cols or not rows:
        return []
    out = [[f"For Fiscal Period Ending {units[1]} of {c['currency_to_unified']}, except per share items."] + [head_cell(p["label"]) for _, p in cols]]
    for r in rows:
        out.append([data.html_text(r["label"])] + ["-" if r["values"][i] is None else f"{r['values'][i] * rate * units[0]:,.2f}"
                                                   for (i, _), rate in zip(cols, rates)])
    return out


def ratio_rows(base: dict, c: dict):
    """filters.ts columnView: the full-history ratios table cut to Start..End, ordered by Sort (the page's own cells)."""
    labels = by_label(base["dates"])
    start, end = labels.get(c["start_dt_shared"]), labels.get(c["end_dt_shared"])
    if not start or not end:
        return None
    keep = [i for i, d in enumerate(base["dates"]) if start <= d <= end]
    if c["sort_order_select_shared"] == "Latest":
        keep.reverse()
    tables = data.tables_of([b for b in base["blocks"] if b["t"] == "html" and "data-table" in b["h"]])
    if not tables or any(len(r) != len(base["dates"]) + 1 for r in tables[0]["rows"]):
        return None
    out = []
    for r in tables[0]["rows"]:
        cut = [r[0]] + [r[1 + i] for i in keep]
        if r[0] == "YoY Change" and keep:
            cut[1 + keep.index(min(keep))] = "-"   # the page computes it within the chosen years
        if any(cut):
            out.append(cut)
    return out if keep else []


def key_stat_rows(base: dict, c: dict):
    """filters.ts keyStatsView (ksColumns) as the table's cell texts: the actual columns in range, then the analyst
    estimates and Coresight forecasts after them."""
    units = UNITS.get(c["units_select"])
    labels = by_label(base["option_dates"])
    start, end = labels.get(c["start_dt_shared"]), labels.get(c["end_dt_shared"])
    if not units or not start or not end:
        return None
    quarterly = base["period"].lower() == "quarterly"
    idx = [i for i, p in enumerate(base["periods"]) if start <= p["date"] <= end]
    if not idx:
        return []
    cols = [{"kind": "A", **base["periods"][i]} for i in idx]
    rows = [[r["values"][i] for i in idx] for r in base["rows"]]
    for g in (1, 13):                                 # growth rows look back only inside the chosen range
        for k, i in enumerate(idx):
            d = base["periods"][i]["date"]
            prior = f"{int(d[:4]) - 1}{d[4:]}" if d[5:] != "02-29" else f"{int(d[:4]) - 1}-02-28"
            if (quarterly and prior < start) or (not quarterly and k == 0):
                rows[g][k] = None
    growth = lambda v, prev: (v - prev) / abs(prev) * 100 if v is not None and prev is not None and prev != 0 else None
    last = base["periods"][idx[-1]]["date"]

    def add(kind, label, cells):
        cols.append({"kind": kind, "label": label, "date": ""})
        for j, r in enumerate(rows):
            r.append(cells.get(j))
    prev_rev, prev_eps = rows[0][-1], rows[12][-1]
    if base["source"] != "YFinance":
        extra = [(e["label"], e["rev"], e["eps"]) for e in base["est"] if e["date"] > last]
    else:
        names = (base.get("yf_dates") or {}).get(last) or []
        extra = [(names[o][1] if o < len(names) else "", rev, eps) for o, (rev, eps) in enumerate(base.get("yf") or [])
                 if rev is not None or eps is not None]
    for label, rev, eps in extra:
        add("E", label, {0: rev, 12: eps, 1: growth(rev, prev_rev), 13: growth(eps, prev_eps)})
        prev_rev = rev if rev is not None else prev_rev
        prev_eps = eps if eps is not None else prev_eps
    prev = rows[0][len(idx) - 1]
    forecasts = [f for f in base["fc"] if f["date"] > last][:8] if quarterly else [f for f in base["fc"] if (f.get("fy") or 0) > int(last[:4])][:5]
    for f in forecasts:
        add("F", f["label"], {0: f["rev"], 1: growth(f["rev"], prev)})
        prev = f["rev"] if f["rev"] is not None else prev
    to, historical = c["currency_to_unified"], c["conversion_mode_select"] == "Historical"
    spot = rate_for(base, to, None, False)
    in_range = {d for d in base["option_dates"] if start <= d <= end}
    rates = [rate_for(base, to, p["date"], True) if p["kind"] == "A" and historical and p["date"] in in_range else spot for p in cols]
    if any(r is None for r in rates):
        return None
    order = list(range(len(cols)))[::-1 if c["sort_order_select_shared"] == "Latest" else 1]
    out = [[f"For Fiscal Period Ending {units[1]} of {to}; per share items in {to}."] + [head_cell(cols[i]["label"], cols[i]["kind"]) for i in order]]
    for k, r in enumerate(base["rows"]):
        cells = []
        for i in order:
            v = rows[k][i]
            cells.append("-" if v is None else f"{v:.2f}%" if r["pct"] else f"{v * rates[i]:.2f}" if r["label"] == "Diluted EPS Excl. Extra Items"
                         else f"{v * rates[i] * units[0]:,.2f}")
        out.append([data.html_text(r["label"])] + cells)
    return out


def segment_rows(base: dict, c: dict):
    """filters.ts segmentsView (render_segment_data): Business then Geographic segments, each a table of its own."""
    units = UNITS.get(c["units_select"])
    to = c["currency_to_unified"]
    rate = rate_for(base, to, None, False)
    if not units or rate is None or not base.get("option_dates"):
        return None
    start, end = base["option_dates"].get(c["start_dt_shared"]), base["option_dates"].get(c["end_dt_shared"])
    if not start or not end:
        return None
    if base.get("none"):
        return False                                  # no segments in any year: the page's note stays
    inside = lambda y: (bool(base["dates"].get(y)) and start <= base["dates"][y] <= end) or \
        (y.isdigit() and int(y) < 10000 and int(start[:4]) <= int(y) <= int(end[:4]))
    years = [y for y in base["years"] if inside(y)][::-1 if c["sort_order_select_shared"] == "Latest" else 1]
    money = lambda v: "-" if v is None else f"{v * rate * units[0]:,.2f}"
    text = lambda x: re.sub(r"\s+", " ", x).strip()
    out = []
    for key in ("business", "geo") if years else ():
        seg = {metric: kept for metric, members in (base["segments"].get(key) or {}).items()
               if (kept := {m: v for m, v in members.items() if any(v.get(y) is not None for y in years)})}
        if not seg:
            continue
        rows = [[f"For Fiscal Period Ending {units[1]} of {to}, except per share items."] + [text(" ".join(base["heads"][y])) for y in years],
                ["Currency"] + [to] * len(years)]
        totals = (base.get("metric_totals") or {}).get(key) or {}
        for metric, display in base["groups"]:
            members = seg.get(metric)
            if not members:
                continue
            rows.append([text(display)] + [""] * len(years))
            names = sorted(members, key=str.lower)
            rows += [[text(m)] + [money(members[m].get(y)) for y in years] for m in names]
            source = totals[metric] if metric in totals else base["revenue_totals"] if metric == "Revenues" and base["revenue_totals"] else None
            values = [(source or {}).get(y) for y in years]
            if len(names) > 1 and any(v is not None for v in values):
                rows.append(["Total"] + [money(v) for v in values])
        out.append(rows)
    return out


def rating_tables(v: dict, base: dict, c: dict):
    """filters.ts rangesView: the page's own Additional Data output for the chosen range and sort."""
    labels = by_label(base["dates"])
    start, end = labels.get(c["start_dt_shared"]), labels.get(c["end_dt_shared"])
    found = base["at"].get(f"{start}|{end}|{0 if c['sort_order_select_shared'] == 'Latest' else 1}")
    at = next((i for i, b in enumerate(v["blocks"]) if (b["t"] == "html" and "data-table" in b["h"])
               or (b["t"] == "note" and b["text"].startswith("No extracted data available"))), -1)
    if found is None or at < 0:
        return None
    return data.tables_of(v["blocks"][:at] + base["outs"][found] + v["blocks"][at + 1:])


CUTTERS = {"income_statement": statement_rows, "balance_sheet": statement_rows, "cash_flow": statement_rows,
           "ratios": ratio_rows, "key_stats": key_stat_rows, "segment_data": segment_rows}


def page_path(name: str) -> Path:
    return Path(__file__).resolve().parents[1] / "pages" / f"{name}.py"


@cache
def page_tree(name: str) -> ast.Module:
    return ast.parse(page_path(name).read_text(), str(page_path(name)))


@cache
def page_code(name: str) -> dict:
    """An app page's imports, constants and functions without running it (app/pages/<name>.py draws itself at its top
    level; bare calls are skipped), as BIP's publisher/store.py page_functions reads the same pages."""
    path = page_path(name)
    space = {"__name__": f"bip_{name}", "__file__": str(path)}
    for node in page_tree(name).body:
        if not isinstance(node, ast.Expr):
            try:
                exec(compile(ast.Module([node], []), str(path), "exec"), space)
            except Exception:
                pass
    return space


def ratio_excel(v: dict, base: dict, choice: dict) -> bytes | None:
    """The Ratios Excel for a Start/End the published file does not cover: the page's own _build_ratios_xl (its
    repository read, Altman rows, rows and workbook builder)."""
    from data.repository import RatiosRepository
    from utils.excel_export import export_financial_excel
    md = page_code("market_data")
    labels = by_label(base["dates"])
    start, end = (date.fromisoformat(labels[choice[k]]) for k in ("start_dt_shared", "end_dt_shared"))
    period = v["period"].lower()
    d = RatiosRepository.get_ratios_data(v["ticker"], start, end, period)
    md["add_altman_rows"](d, v["ticker"], start, end, period)
    if choice["sort_order_select_shared"] == "Latest":
        d["periods"] = d["periods"][::-1]
        for item in d["line_items"]:
            item["values"] = item["values"][::-1]
    if not (d["periods"] and d["line_items"]):
        return None
    return export_financial_excel("Ratios", data.company_title(v["ticker"])["full"], v["ticker"], [p.label for p in d["periods"]],
                                  md["_ratios_excel_rows"](d), "", "USD", f"{start:%b %Y}", f"{end:%b %Y}")


def page_function(name: str, **scope):
    """A function market_data.py defines inside its run (the Segment and Ratings Excel builders), bound to the page's
    names plus `scope`: the values it reads from that run (ticker, dates, sort, units ...)."""
    node = next(n for n in ast.walk(page_tree("market_data")) if isinstance(n, ast.FunctionDef) and n.name == name)
    space = {**page_code("market_data"), **scope}
    exec(compile(ast.Module([node], []), str(page_path("market_data")), "exec"), space)
    return space[name]


def table_excel(v: dict, base: dict, choice: dict) -> bytes | None:
    """The Segment or Ratings Excel for a Start/End the published file does not cover: the page's own _build_seg_xl /
    _build_rat_xl (its repository read and workbook builder), as BIP's engine runs the page for Next.js's variant."""
    from data import segment_store
    from data.repository import CompanyOverviewRepository, RatingsDataRepository
    segments = v["tab"] == "segment_data"
    dates = base["option_dates"] if segments else by_label(base["dates"])
    start, end = (date.fromisoformat(dates[choice[k]]) for k in ("start_dt_shared", "end_dt_shared"))
    overview = CompanyOverviewRepository.get_company_overview_or_master(v["ticker"])
    to = choice.get("currency_to_unified") or "USD"
    scope = {"selected_ticker": v["ticker"], "start_date": start, "end_date": end, "company": overview,
             "sort_ascending": choice["sort_order_select_shared"] != "Latest",
             "st": SimpleNamespace(session_state={"target_currency": to})}   # no page session here: read the DB
    # the page's own waits ("Preparing segment data", "Loading store & ratings data"): both are warmed in the background
    # (the Store Count heading names the segment store's geographies)
    for _ in range(40):
        pending = [] if segments else RatingsDataRepository.get_ratings_data(v["ticker"], start, end).get("_pending_fetches") or []
        if segment_store.get(v["ticker"]) is not None and not set(pending) & {"db_rows", "credit_ratings", "store_totals", "stores_by_country"}:
            break
        time.sleep(1.5)
    if not segments:
        return page_function("_build_rat_xl", **scope)()
    units = UNITS[choice["units_select"]]
    return page_function("_build_seg_xl", **scope, _seg_period_type=v["period"].lower(), units_scale=units[0], units_label=units[1],
                         _seg_fye=getattr(overview, "fiscal_year_end", None), conversion_rate=rate_for(base, to, None, False))()


def published_excel(v: dict):
    """The view's own .xlsx (written beside it), or None when the page has nothing to export."""
    info = v.get("excel") or {}
    name = f"v1/md/{v['ticker']}/{v['tab']}.{(v.get('period') or 'na').lower()}.xlsx"
    read = data.published_file(name)
    if not info or info.get("empty") or info.get("error") or not read:
        return None
    # Next.js links the file itself (no Content-Disposition): the browser saves it under the URL's name
    return {"data": read, "file_name": name.rsplit("/", 1)[1],
            "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def ranged_excel(v: dict, base: dict, choice: dict):
    """The Excel file of a ranged statement view, built by the page's own builder (utils/excel_export) from the tab's
    base file, as the page's _build_*_xl does for these Start/End choices."""
    if not published_excel(v) or v["tab"] not in (*EXCEL_TITLES, "ratios", "segment_data", "ratings"):
        return None
    if v["tab"] in ("ratios", "segment_data", "ratings"):
        builder = ratio_excel if v["tab"] == "ratios" else table_excel
        if v["tab"] == "segment_data":
            from data import segment_store
            segment_store.get(v["ticker"])            # queues the background build now, so a click finds it ready
        return {"data": lambda: builder(v, base, choice) or b"", "file_name": v["excel"].get("name") or f"{v['ticker']}.xlsx",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}

    def build():
        from utils.excel_export import export_financial_excel
        units = UNITS[choice["units_select"]]
        labels = by_label(p["date"] for p in base["periods"])
        start, end = labels[choice["start_dt_shared"]], labels[choice["end_dt_shared"]]
        cols = [(i, p) for i, p in enumerate(base["periods"]) if start <= p["date"] <= end]
        historical = choice["conversion_mode_select"] == "Historical"
        rates = [rate_for(base, choice["currency_to_unified"], p["date"], historical) for _, p in cols]
        rows = [{"label": unescape(r["label"]) if v["tab"] == "income_statement" else unescape(r["label"]).strip(),
                 "values": [None if r["values"][i] is None else r["values"][i] * rate * units[0] for (i, _), rate in zip(cols, rates)],
                 "is_bold": r["bold"], "indent": r["indent"], "is_percent": False, "is_text": False, "has_separator": r["grey"],
                 "is_estimated": [False] * len(cols)}
                for r in base["rows"] if base["keep"] == "all" or any(r["values"][i] is not None for i, _ in cols)]
        stamp = lambda iso: datetime.fromisoformat(iso).strftime("%b %Y")
        return export_financial_excel(EXCEL_TITLES[v["tab"]], data.company_title(v["ticker"])["full"], v["ticker"],
                                      [p["label"] for _, p in cols], rows, units[1], choice["currency_to_unified"], stamp(start), stamp(end))
    return {"data": build, "file_name": (v.get("excel") or {}).get("name") or f"{v['ticker']}.xlsx",
            "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def shown_view(c: dict, tab: str):
    """(view, excel) a page shows for one tab under the Period and Range filters (CompanyFrame.tsx useCompanyView).
    Range "5" is the published default; another range is cut from the tab's base file. `excel`: ui.card's download."""
    v = view(c["ticker"], tab, c["period"])
    if not v:
        return None, None
    control = v["controls"].get("start_dt_shared")
    start = start_for(v, c["range"]) if control else None
    shown_in = (v["controls"].get("currency_to_unified") or {}).get("value")
    to = (c.get("currency") or shown_in) if tab in MONEY_TABS else shown_in
    if not start or (start == control["value"] and to == shown_in) or tab not in (*CUTTERS, "ratings"):
        return v, published_excel(v)
    base = data.load(f"v1/md/{c['ticker']}/{tab}.{(v.get('period') or 'na').lower()}.base")
    choice = {k: (ctl or {}).get("value") or "" for k, ctl in v["controls"].items()} | {"start_dt_shared": start}
    if to:
        choice["currency_to_unified"] = to
    if not base:                                      # Next.js asks the server for this variant; not drawable here
        return v, published_excel(v)
    if tab == "ratings":
        tables = rating_tables(v, base, choice)
    else:
        rows = CUTTERS[tab](base, choice)
        if rows is False:
            tables = v["tables"]
        elif rows is not None:                        # key stats keep the capitalization table after the cut one
            tables = [{"rows": r} for r in rows] if tab == "segment_data" else ([{"rows": rows}] if rows else []) + v["tables"][1:]
        else:
            tables = None
    if tables is None:
        return v, published_excel(v)
    controls = {**v["controls"], "start_dt_shared": {**control, "value": start}}
    if to:
        controls["currency_to_unified"] = {**v["controls"]["currency_to_unified"], "value": to}
    cut = {**v, "tables": tables, "controls": controls}
    return cut, ranged_excel(v, base, choice)


# ── fiscal year, earnings calendar (feed.ts) ─────────────────────────────────────────────────────────────────────────
def year_end(ticker: str):
    """"late January", from the end of the last fiscal year in the annual income statement; a year closed in a month's
    first week counts as the month before. None without a date."""
    cols = table(view(ticker, "income_statement", "annual"))["columns"]
    end = cols[-1]["end"] if cols else None
    if not end:
        return None
    d = date.fromisoformat(end)
    if d.day <= 7:
        d = d.replace(day=1) - timedelta(days=1)
    return f"{'late' if d.day > 20 else 'mid' if d.day > 10 else 'early'} {d:%B}"


def year_end_note(ticker: str):
    end = year_end(ticker)
    fact = profile_facts(view(ticker, "company_profile"))["facts"].get("Fiscal Year End")
    return f"Fiscal year ends {end}" if end else f"Fiscal year ends in {fact}" if fact else None


def earnings(ticker: str, year: int | None = None) -> list[dict]:
    """One company's earnings events, newest first, from every calendar file from `year` (this year) to next year."""
    now = date.today().year
    year = year or now
    events = [e for y in range(year, year + max(1, now + 2 - year)) for e in (data.load(f"v1/calendar/{y}") or [])]
    found = [{"date": e[1], "fiscal_quarter": int(p["fiscal_q"]), "fiscal_year": int(p["fiscal_year"]), "quarter_end": str(p.get("fiscal_qe") or ""),
              "eps_actual": p.get("eps_actual"), "eps_forecast": p.get("eps_forecast"), "analysts": p.get("num_estimates")}
             for e in events if e[0] == "earnings" and e[2] == ticker for p in [e[4]["extendedProps"]]]
    return sorted(found, key=lambda e: e["date"], reverse=True)


def next_report(events: list[dict]):
    """The next report on or after today (UTC), None when the calendar has none."""
    today = datetime.now(timezone.utc).date().isoformat()
    upcoming = [e for e in events if e["date"] >= today]
    return upcoming[-1] if upcoming else None


# ── page parts ───────────────────────────────────────────────────────────────────────────────────────────────────────
def fold_card(anchor: str, title: str, sub: str, open_: bool, excel, body, note: str = "") -> None:
    """A foldable card drawing `body()` (kept for page-company-b's pages; new code: `ui.card(fold=True)`)."""
    with ui.card(title, key=f"bipcard-{anchor}", sub=sub, note=note, download=excel, anchor=anchor, fold=True, open=open_):
        body()


def documents_link(ticker: str, text: str) -> str:
    return (f'<a class="dk-link" href="{escape(ui.href("/company-filings", ticker=ticker))}" target="_blank" rel="noopener">{escape(text)}'
            f'{ui.icon("external", "dk-ext")}<span class="dk-sr"> (opens in a new tab)</span></a>')


def sources(c: dict, notes: list[tuple[str, str]], lead: str | None = None, filings: str = "10-K, 10-Q and other filings") -> None:
    """CompanySources: "Sources and notes", then the filings line ("Figures are drawn from Target’s SEC filings. 10-K…")."""
    lead = lead if lead is not None else f"Figures are drawn from {c['name']}’s SEC filings."
    ui.sources(notes, source=ui.Html(f"{escape(lead)} {documents_link(c['ticker'], filings)}"), file=True)


if __name__ == "__main__":                            # JS rounding, checked against node: toLocaleString and toFixed
    assert [fmt(x) for x in (1.005, 2.125, 2.675, -2.125)] == ["1.01", "2.13", "2.68", "-2.13"]
    assert [to_fixed(x, 2) for x in (1.005, 2.125, 2.675)] == ["1.00", "2.13", "2.67"] and fmt(1234.5, 0) == "1,235"
    assert day("Jan-31-2026") == "Jan 31, 2026" and day("2026-12-09", False) == "Dec 9" and tidy("-4,368.00") == "−4,368"
