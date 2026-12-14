"""Base files: what the browser needs to draw ANY filter choice of a statement tab in milliseconds.

One file per company x tab x period (Income Statement, Balance Sheet, Cash Flow): the page's own full-history numbers
(the same repository function the page calls), the rows exactly as the page's own full-history render shows them
(label, indent, bold, grey separator), and which rows the page keeps when a date range is chosen. Exchange rates come
from v1/fx/<FROM>.json.gz (the page's own ForexRepository, see build_fx). The browser then applies Units, Sort,
Start/End, To Currency and Conversion with the page's own formula: format_value = f"{value * rate * units_scale:,.2f}".

Self-check while building: every cell of the page's full-history render is recomputed from these numbers and must be
identical, text for text; otherwise no base file is written and that view keeps its server path (never a wrong number).
"""
from __future__ import annotations

import html as htmlmod
import json
import re
from datetime import date

# tab -> (repository class, function, which rows a date range keeps: "all" = every row, "any" = rows with a value)
REPOS = {
    "income_statement": ("IncomeStatementRepository", "get_income_statement_data", "all"),
    "balance_sheet": ("BalanceSheetRepository", "get_balance_sheet_data", "any"),
    "cash_flow": ("CashFlowRepository", "get_cash_flow_data", "any"),
}
# tabs whose only filters are Start, End and Sort: the page's full-history render, cut and ordered by column
COLUMN_TABS = ("ratios", "ratings")
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
ROW = re.compile(r'<tr class="([^"]*)"><td class="indent-(\d+)">(.*?)</td>(.*?)</tr>', re.S)
CELL = re.compile(r'<td class="data-cell">(.*?)</td>', re.S)
HEAD = re.compile(r'<th class="data-col"><span class="period-label">(.*?)</span><span class="period-date">(.*?)</span></th>')
SUB = re.compile(r'<span class="header-subtext">(.*?) of (.*?), except per share items\.</span>')


def fmt(value, rate: float, scale: float) -> str:
    """The page's format_value, exactly."""
    if value is None:
        return "-"
    return f"{value * rate * scale:,.2f}"


def table_html(view: dict) -> str | None:
    return next((b["h"] for b in view.get("blocks", []) if b.get("t") == "html" and "data-table" in b.get("h", "")), None)


def statement_base(tk: str, tab: str, period: str, full_view: dict, spot_default: float) -> tuple[dict | None, str]:
    """(base, "") or (None, why). full_view: the page's own render with Start = earliest, End = latest."""
    import data.repository as repo
    cls, fn, keep = REPOS[tab]
    data = getattr(getattr(repo, cls), fn)(tk, date(1900, 1, 1), date(2100, 12, 31), period.lower())
    page = table_html(full_view)
    if not page or not getattr(data, "periods", None):
        return None, "no table"
    heads = HEAD.findall(page)
    rows = ROW.findall(page)
    if len(heads) != len(data.periods) or len(rows) != len(data.line_items):
        return None, f"shape differs: page {len(heads)}x{len(rows)}, data {len(data.periods)}x{len(data.line_items)}"
    for (plabel, pdate), p in zip(heads, data.periods):
        parts = p.label.split("\n")
        want = (parts[0], parts[1]) if len(parts) >= 2 else ("", p.label)
        if (htmlmod.unescape(plabel), htmlmod.unescape(pdate)) != want:
            return None, f"period differs: {plabel} {pdate} vs {p.label!r}"
    sub = SUB.search(page)
    if not sub:
        return None, "no header subtext"
    for (cls_attr, indent, label, cells), item in zip(rows, data.line_items):
        got = CELL.findall(cells)
        want = [fmt(v, spot_default, 1.0) for v in item.values]
        if got != want:                     # the page's own text, cell for cell, or nothing is published
            return None, f"cells differ in {label!r}: {got[:3]} vs {want[:3]}"
    return {
        "v": 1, "ticker": tk, "tab": tab, "period": period, "keep": keep,
        "periods": [{"label": p.label, "date": p.date.isoformat()} for p in data.periods],
        "rows": [{"label": label, "indent": int(indent), "bold": "row-bold" in c.split(), "grey": "row-grey-separator" in c.split(),
                  "values": list(item.values)}
                 for (c, indent, label, _), item in zip(rows, data.line_items)],
    }, ""


def build_fx(from_currency: str, to_currencies: list[str], dates: list[str]) -> dict:
    """The page's own rates: spot (ForexRepository.get_conversion_rate) and historical for each period date
    (get_conversion_rates_bulk: closest rate on or before the date; 1.0 when none), for one reported currency."""
    from data.repository import ForexRepository as F
    ds = tuple(sorted({date.fromisoformat(d) for d in dates if d}))   # Yahoo estimates' periods carry no date
    out = {"from": from_currency, "spot": {}, "hist": {}}
    for to in to_currencies:
        out["spot"][to] = 1.0 if to == from_currency else F.get_conversion_rate(from_currency, to)
        rates = F.get_conversion_rates_bulk(from_currency, to, ds) if ds else {}
        out["hist"][to] = {d.isoformat(): r for d, r in rates.items()}
    return out


def column_dates(page_html: str) -> list[str]:
    """ISO date of each data column, from the page's own header ("Jan-31-2023")."""
    out = []
    for _, d in HEAD.findall(page_html):
        m = re.fullmatch(r"([A-Z][a-z]{2})-(\d{2})-(\d{4})", htmlmod.unescape(d).strip())
        if not m:
            return []
        out.append(f"{m.group(3)}-{MONTHS.index(m.group(1)) + 1:02d}-{m.group(2)}")
    return out


def column_base(tab: str, full_view: dict, default_view: dict, rows_of) -> tuple[dict | None, str]:
    """(base, "") or (None, why): the full-history render, proven to give the page's own default view when cut to
    the default Start..End (text of every cell); the browser cuts it for any other range and order."""
    page = table_html(full_view)
    dates = column_dates(page or "")
    if not page or not dates:
        return None, "no dated columns"
    c = default_view.get("controls", {})
    def iso(label):                                  # the page's option label "January 2023" -> the column's date
        hits = [d for d in dates if label == f"{['January','February','March','April','May','June','July','August','September','October','November','December'][int(d[5:7]) - 1]} {d[:4]}"]
        return hits[-1] if hits else None
    lo, hi = iso((c.get("start_dt_shared") or {}).get("value")), iso((c.get("end_dt_shared") or {}).get("value"))
    if not lo or not hi:
        return None, "default range not among the columns"
    keep = [i for i, d in enumerate(dates) if lo <= d <= hi]
    if (c.get("sort_order_select_shared") or {}).get("value") == "Latest":
        keep.reverse()
    full_rows, want = rows_of(full_view["blocks"]), rows_of(default_view["blocks"])
    cut = [[r[0]] + [("-" if r[0].strip() == "YoY Change" and keep and i == min(keep) else r[1 + i]) for i in keep]
           for r in full_rows if len(r) == len(dates) + 1]   # YoY: the page compares only within the chosen years
    if cut != want:
        return None, "cutting the full history does not give the page's default view"
    return {"v": 1, "kind": "columns", "tab": tab, "dates": dates, "blocks": full_view["blocks"]}, ""


# ── Estimates: AnalystEstimatesRepository rows, the page's _fmt_est (spot rate only; EPS in reported currency) ──
def fmt_est(val, row: dict, rate: float, scale: float) -> str:
    """The page's _fmt_est, exactly."""
    if val is None:
        return "-"
    if row.get("is_count"):
        return f"{int(val)}" if val == int(val) else f"{val:.1f}"
    if row.get("is_eps"):
        return f"{val:.2f}"
    if row.get("is_percent"):
        return f"{val:.1f}%"
    if row.get("is_currency"):
        return fmt(val, rate, scale)
    return f"{val:.4f}"


def estimates_base(tk: str, period: str, full_view: dict, spot_default: float) -> tuple[dict | None, str]:
    from data.repository import AnalystEstimatesRepository
    d = AnalystEstimatesRepository.get_estimates_data(tk, date(1900, 1, 1), date(2100, 12, 31), period.lower())
    page = table_html(full_view)
    periods, sections = d.get("periods") or [], d.get("sections") or []
    note = "No analyst estimates available for the selected ticker and filters."
    if not page and not (periods and sections) and any(b.get("t") == "note" and b.get("text") == note for b in full_view.get("blocks", [])):
        # no estimates in the whole history (the page's full-range render shows its note): the note for every choice
        return {"v": 1, "kind": "estimates", "none": True, "source": "", "periods": [], "rows": []}, ""
    if not page or not periods or not sections:
        return None, "no table"
    heads = HEAD.findall(page)
    if [(htmlmod.unescape(a), htmlmod.unescape(b)) for a, b in heads] != \
            [(p.get("label", "").split("\n")[0], (p.get("label", "").split("\n") + [""])[1]) for p in periods]:
        return None, "periods differ from the page's full-history render"
    rows = [r for sec in sections for r in sec]
    page_rows = ROW.findall(page)
    if len(page_rows) != len(rows):
        return None, f"rows differ: page {len(page_rows)}, data {len(rows)}"
    for (_, _, label, cells), r in zip(page_rows, rows):
        want = ["" for _ in r.get("values", [])] if r.get("is_header") else [fmt_est(v, r, spot_default, 1.0) for v in r.get("values", [])]
        if CELL.findall(cells) != want:
            return None, f"cells differ in {label!r}"
    keys = ("is_header", "is_bold", "has_grey_sep", "is_currency", "is_eps", "is_count", "is_percent")
    return {"v": 1, "kind": "estimates", "ticker": tk, "tab": "estimates", "period": period, "source": d.get("source", "AV"),
            "periods": [{"label": p.get("label", ""), "date": str(p.get("date") or p.get("fiscal_date") or "")[:10]} for p in periods],
            "rows": [{"label": label, "indent": int(indent), **{k: bool(r.get(k)) for k in keys}, "values": list(r.get("values", []))}
                     for (_, indent, label, _), r in zip(page_rows, rows)]}, ""


# ── Forecasting: the page's own table, only its numbers rewritten (no date range: the page fetches no dates) ──
ANYCELL = re.compile(r'<td class="data-cell[^"]*">(.*?)</td>', re.S)


def forecasting_base(tk: str, period: str, view: dict, spot_default: float) -> tuple[dict | None, str]:
    from data.repository import ModelForecastsRepository as M
    from utils.constants import QUARTERLY_FORECASTING_ENABLED
    quarterly = QUARTERLY_FORECASTING_ENABLED and (period or "").lower() == "quarterly"
    d = M.get_quarterly_forecasts_data(tk, max_quarters=8) if quarterly else M.get_forecasts_data(tk)
    rows = [r for sec in d.get("sections") or [] for r in sec]
    page = table_html(view)
    if not page or not rows:
        return None, "no table"
    latest = ((view.get("controls") or {}).get("sort_order_select_shared") or {}).get("value") == "Latest"
    page_rows = ROW.findall(page)
    if len(page_rows) != len(rows):
        return None, f"rows differ: page {len(page_rows)}, data {len(rows)}"
    for (_, _, label, cells), r in zip(page_rows, rows):
        vals = list(r.get("values") or [])
        want = [""] * len(vals) if r.get("is_header") else [fmt(v, spot_default, 1.0) for v in (vals[::-1] if latest else vals)]
        if ANYCELL.findall(cells) != want:
            return None, f"cells differ in {label!r}"
    return {"v": 1, "kind": "cells", "tab": "forecasting", "period": period, "latest_default": latest,
            "values": [None if r.get("is_header") else list(r.get("values") or []) for r in rows]}, ""


# ── Segments: SegmentDataRepository data rebuilt into the page's two tables (render_segment_data), spot rate only ──
def _esc(s: str) -> str:
    return htmlmod.escape(str(s), quote=True)


def segments_html(b: dict, years: list, rate: float, scale: float, units_label: str, to: str) -> str:
    """The page's render_segment_data tables for these years (already in display order), or "" (its info note).
    Members with no value in the years are dropped and a Total shows only with more than one member and a total in
    range, as the page's data function and builder do."""
    if not years:
        return ""
    out = []
    for title, key in (("Business Segments", "business"), ("Geographic Segments", "geo")):
        seg = {}
        for metric, members in (b["segments"].get(key) or {}).items():
            kept = {m: v for m, v in members.items() if any(v.get(y) is not None for y in years)}
            if kept:
                seg[metric] = kept
        if not seg:
            continue
        p = [f'<h4 style="margin:18px 0 6px 0;font-size:15px;font-weight:700;color:#1E293B;">{_esc(title)}</h4>',
             '<div class="table-container"><div class="table-scroll"><table class="data-table"><thead>',
             f'<tr class="row-grey-separator"><th>For Fiscal Period Ending<span class="header-subtext">{_esc(units_label)} of {_esc(to)}, except per share items.</span></th>']
        for y in years:
            top, dt = b["heads"][y]
            p.append(f'<th class="data-col"><span class="period-label">{top}</span><span class="period-date">{dt}</span></th>')
        p.append('</tr></thead><tbody>')
        p.append('<tr><td style="font-weight:500;color:#6B7280;">Currency</td>' + "".join(f'<td class="data-cell" style="color:#6B7280;">{_esc(to)}</td>' for _ in years) + '</tr>')
        totals = (b["metric_totals"].get(key) or {})
        for metric, display in b["groups"]:
            members = seg.get(metric)
            if not members:
                continue
            p.append(f'<tr class="row-bold row-grey-separator"><td style="font-weight:700;padding-left:8px;">{_esc(display)}</td>' + '<td class="data-cell"></td>' * len(years) + '</tr>')
            names = sorted(members, key=lambda m: m.lower())
            for m in names:
                p.append(f'<tr><td class="indent-1" style="padding-left:24px;">{_esc(m)}</td>' + "".join(f'<td class="data-cell">{fmt(members[m].get(y), rate, scale)}</td>' for y in years) + '</tr>')
            if len(names) > 1:
                src = totals.get(metric) if metric in totals else (b["revenue_totals"] if metric == "Revenues" and b["revenue_totals"] else None)
                tv = {y: (src or {}).get(y) for y in years}
                if any(v is not None for v in tv.values()):
                    p.append('<tr class="row-bold" style="border-top:1px solid #D1D5DB;"><td style="font-weight:600;padding-left:24px;">Total</td>' + "".join(f'<td class="data-cell" style="font-weight:600;">{fmt(tv[y], rate, scale)}</td>' for y in years) + '</tr>')
        p.append('</tbody></table></div></div>')
        out.append("".join(p))
    return "".join(out)


def segment_inside(column: str, when: str, lo: str, hi: str) -> bool:
    """SegmentDataRepository._within_dates: a dated column inside [lo, hi], or an annual column (a year) whose year is
    between the two years."""
    year = column.isdigit() and int(column) < 10000 and int(lo[:4]) <= int(column) <= int(hi[:4])
    return bool(when and lo <= when <= hi) or year


def segments_base(tk: str, period: str, full_view: dict, default_view: dict, spot_default: float, rows_of) -> tuple[dict | None, str]:
    from data.repository import SegmentDataRepository
    from utils.constants import SEGMENT_METRIC_GROUPS
    d = SegmentDataRepository.get_segment_data(tk, date(1900, 1, 1), date(2100, 12, 31), period.lower())
    years = [str(y) for y in d.get("years") or []]
    note = "No extracted data available. Check official filings."
    if not years or not (d.get("business_segments") or d.get("geo_segments")):
        # render_segment_data shows this note when the range has no segments; none in the whole history means none in
        # any range, so every choice shows it (checked: the page's own default view shows it too)
        shown = default_view.get("blocks", [])
        if any(b.get("t") == "note" and b.get("text") == note for b in shown) and not rows_of(shown):
            return {"v": 1, "kind": "segments", "tab": "segment_data", "period": period, "years": [], "none": True,
                    "option_dates": {x.strftime("%B %Y"): x.isoformat() for x in SegmentDataRepository.get_available_dates(tk, period.lower()) or []},
                    "heads": {}, "dates": {}, "groups": [], "segments": {"business": {}, "geo": {}}, "revenue_totals": {},
                    "metric_totals": {}}, ""
    full_html = "".join(b.get("h", "") for b in full_view.get("blocks", []) if b.get("t") == "html" and "data-table" in b.get("h", ""))
    heads = HEAD.findall(full_html)[:len(years)]
    if not years or len(heads) != len(years):
        return None, "no table, or headers differ"
    full_latest = ((full_view.get("controls") or {}).get("sort_order_select_shared") or {}).get("value") == "Latest"
    order = years[::-1] if full_latest else years
    pdates = d.get("period_dates") or {}
    b = {"v": 1, "kind": "segments", "tab": "segment_data", "period": period, "years": years,
         "heads": {y: [h[0], h[1]] for y, h in zip(order, heads)},
         "dates": {y: str(pdates.get(int(y)) or pdates.get(y) or "")[:10] for y in years},
         # the page's own Start/End options and their dates (its date_values: a later date wins a shared label)
         "option_dates": {d.strftime("%B %Y"): d.isoformat() for d in SegmentDataRepository.get_available_dates(tk, period.lower()) or []},
         "groups": [[k, v["display"]] for k, v in SEGMENT_METRIC_GROUPS.items()],
         "segments": {"business": {m: {mem: {str(y): v for y, v in vals.items()} for mem, vals in ms.items()} for m, ms in (d.get("business_segments") or {}).items()},
                      "geo": {m: {mem: {str(y): v for y, v in vals.items()} for mem, vals in ms.items()} for m, ms in (d.get("geo_segments") or {}).items()}},
         "revenue_totals": {str(y): v for y, v in (d.get("revenue_totals") or {}).items()},
         "metric_totals": {k: {m: {str(y): v for y, v in t.items()} for m, t in (mt or {}).items()} for k, mt in (d.get("metric_totals") or {}).items()}}
    # self-check: the full history and the default range, text for text with the page's own renders
    for view, ys in ((full_view, order), (default_view, None)):
        c = view.get("controls") or {}
        if ys is None:
            lo, hi = (b["option_dates"].get((c.get(k) or {}).get("value")) for k in ("start_dt_shared", "end_dt_shared"))
            if not lo or not hi:
                return None, "default range not among the page's options"
            ys = [y for y in years if segment_inside(y, b["dates"][y], lo, hi)]
            if (c.get("sort_order_select_shared") or {}).get("value") == "Latest":
                ys = ys[::-1]
        mine = rows_of([{"t": "html", "h": segments_html(b, ys, spot_default, 1.0, "Millions", (c.get("currency_to_unified") or {}).get("value") or "")}])
        if mine != rows_of(view["blocks"]):
            return None, "rebuilt tables differ from the page's own"
    return b, ""


# ── Key Stats: get_key_stats_data's actual columns + every estimate / forecast row it can append ──
KS_REV, KS_REV_G, KS_EPS, KS_EPS_G = 0, 1, 12, 13          # Total Revenue, its growth, Diluted EPS, its growth


def ks_growth(v, prev):
    """get_key_stats_data's chained growth for estimate and forecast columns."""
    return ((v - prev) / abs(prev) * 100) if (v is not None and prev not in (None, 0)) else None


def ks_sources(tk: str, pt: str) -> dict:
    """Every estimate / forecast row get_key_stats_data can append, whatever the last actual date: its own queries
    without their "after the last actual" condition, which ks_columns (and the browser) apply."""
    from data import repository as repo
    from data.models import FiscalPeriod
    from data.source_router import get_company_source
    db, source, fye = repo.db_manager, get_company_source(tk), repo._get_fiscal_year_end_cached(tk)
    out = {"source": source, "est": [], "yf": None, "fc": []}
    if source != "YFinance":
        hor = ("LOWER(horizon) IN ('fiscal year', 'next fiscal year')" if pt == "annual"
               else "LOWER(horizon) IN ('fiscal quarter', 'next fiscal quarter')")
        for r in db.execute_query_readonly(
                f"SELECT estimate_date, eps_est_avg, rev_est_avg FROM coreiq_av_financials_earnings_estimates "
                f"WHERE ticker = :ticker AND {hor} ORDER BY estimate_date ASC", {"ticker": tk}):
            if r.get("eps_est_avg") is None and r.get("rev_est_avg") is None:
                continue
            d = r["estimate_date"]
            d = d.date() if hasattr(d, "date") else d
            out["est"].append({"date": d.isoformat(), "label": FiscalPeriod.from_date(d, pt, fye).label,
                               "rev": float(r["rev_est_avg"]) / 1_000_000 if r.get("rev_est_avg") is not None else None,
                               "eps": float(r["eps_est_avg"]) if r.get("eps_est_avg") is not None else None})
    else:
        keys = ["0y", "+1y"] if pt == "annual" else ["0q", "+1q"]
        rows = db.execute_query_readonly(
            "SELECT estimate_type, period_label, value FROM coreiq_yf_financials_earnings_estimates WHERE ticker = :t "
            "AND estimate_type IN ('revenue_estimate', 'earnings_estimate') AND metric = 'avg' "
            f"AND period_label IN ({', '.join(repr(k) for k in keys)}) ORDER BY estimate_type, period_label",
            {"t": tk.split(".")[0]})
        m = {(r["estimate_type"], r["period_label"]): r["value"] for r in rows}
        out["yf"] = [[float(rv) / 1_000_000 if (rv is not None and rv != 0) else None,
                      float(ep) if (ep is not None and ep != 0) else None]
                     for rv, ep in ((m.get(("revenue_estimate", k)), m.get(("earnings_estimate", k))) for k in keys)]
    if source == "YFinance" and "." not in tk:
        ft = repo.yahoo_symbol(tk, (repo.CompanyRepository.get_companies_map().get(tk) or {}).get("exchange_acronym"))
    else:
        ft = tk
    if pt == "annual":
        for r in db.execute_query_readonly(
                "SELECT fiscal_year, forecast_date, value_millions FROM coreiq_model_forecasts WHERE ticker = :ticker "
                "AND metric = 'total_revenue' AND model_key = 'ensemble' ORDER BY fiscal_year ASC", {"ticker": ft}):
            d = r.get("forecast_date") or date(int(r["fiscal_year"]), 12, 31)
            out["fc"].append({"fy": int(r["fiscal_year"]), "date": d.isoformat(), "label": f"12 Months\n{d.strftime('%b-%d-%Y')}",
                              "rev": float(r["value_millions"]) if r.get("value_millions") is not None else None})
    else:
        for r in db.execute_query_readonly(
                "SELECT forecast_date, value_millions FROM coreiq_model_forecasts_quarterly WHERE ticker = :ticker "
                "AND metric = 'total_revenue' AND model_key = 'ensemble' AND forecast_date IS NOT NULL "
                "ORDER BY fiscal_year ASC, fiscal_quarter ASC", {"ticker": ft}):
            d = r["forecast_date"]
            out["fc"].append({"date": d.isoformat(), "label": f"3 Months\n{d.strftime('%b-%d-%Y')}",
                              "rev": float(r["value_millions"]) if r.get("value_millions") is not None else None})
    return out


def ks_columns(b: dict, start: str, end: str):
    """get_key_stats_data(start, end) rebuilt from the base: ([(kind A/E/F, label)], rows of values), or None when no
    actual period is in the range (the page then shows "No key stats data available ...")."""
    q = b["period"].lower() == "quarterly"
    idx = [i for i, p in enumerate(b["periods"]) if start <= p["date"] <= end]
    if not idx:
        return None
    cols = [("A", b["periods"][i]["label"]) for i in idx]
    rows = [[r["values"][i] for i in idx] for r in b["rows"]]
    for g in (KS_REV_G, KS_EPS_G):                 # growth looks back only inside the chosen range
        for k, i in enumerate(idx):
            d = b["periods"][i]["date"]
            prior = f"{int(d[:4]) - 1}{d[4:]}" if d[5:] != "02-29" else f"{int(d[:4]) - 1}-02-28"
            if (q and prior < start) or (not q and k == 0):
                rows[g][k] = None
    last = b["periods"][idx[-1]]["date"]

    def add(kind, label, cells):
        cols.append((kind, label))
        for j, r in enumerate(rows):
            r.append(cells.get(j))
    prev_rev, prev_eps = rows[KS_REV][-1], rows[KS_EPS][-1]
    extra = ([(e["label"], e["rev"], e["eps"]) for e in b["est"] if e["date"] > last] if b["source"] != "YFinance" else
             [(b["yf_dates"][last][o][1], rev, eps) for o, (rev, eps) in enumerate(b["yf"]) if rev is not None or eps is not None])
    for label, rev, eps in extra:
        add("E", label, {KS_REV: rev, KS_EPS: eps, KS_REV_G: ks_growth(rev, prev_rev), KS_EPS_G: ks_growth(eps, prev_eps)})
        prev_rev, prev_eps = (rev if rev is not None else prev_rev), (eps if eps is not None else prev_eps)
    prev = rows[KS_REV][len(idx) - 1]
    fc = [f for f in b["fc"] if f["date"] > last][:8] if q else [f for f in b["fc"] if f["fy"] > int(last[:4])][:5]
    for f in fc:
        add("F", f["label"], {KS_REV: f["rev"], KS_REV_G: ks_growth(f["rev"], prev)})
        prev = f["rev"] if f["rev"] is not None else prev
    return cols, rows


def keystats_base(tk: str, period: str, default_view: dict) -> tuple[dict | None, str]:
    """(base, "") or (None, why): actual columns from the page's own get_key_stats_data over the full history, plus
    ks_sources; proven equal to get_key_stats_data for the default and four other ranges before it is published."""
    import calendar
    from datetime import date as D
    from data.repository import KeyStatsRepository as K, _get_fiscal_year_end_cached
    from data.models import FiscalPeriod
    pt = period.lower()
    opts = [d for d in K.get_available_dates(tk, pt)]
    if not opts:
        return None, "no dates"
    full = K.get_key_stats_data(tk, opts[0], opts[-1], pt)
    n = sum(1 for p in full["periods"] if not p.is_estimated and not getattr(p, "is_forecast", False))
    if not n:
        return None, "no key stats"
    b = {"v": 1, "kind": "keystats", "ticker": tk, "tab": "key_stats", "period": period,
         "option_dates": [d.isoformat() for d in opts],
         "periods": [{"label": p.label, "date": p.date.isoformat()} for p in full["periods"][:n]],
         "rows": [{"label": it["label"], "bold": bool(it.get("is_bold")), "indent": int(it.get("indent", 0)),
                   "grey": bool(it.get("has_grey_sep")), "pct": bool(it.get("is_percent")), "text": bool(it.get("is_text")),
                   "values": list(it["values"][:n])} for it in full["line_items"]],
         **ks_sources(tk, pt)}
    if [r["label"] for r in b["rows"]][KS_EPS] != "Diluted EPS Excl. Extra Items":
        return None, "line items differ from the known layout"
    if b["source"] == "YFinance":                  # the page dates Yahoo's estimates from the last actual period
        fye = _get_fiscal_year_end_cached(tk)

        def shifted(d, k):
            if pt == "annual":
                try:
                    return d.replace(year=d.year + k)
                except ValueError:
                    return d.replace(year=d.year + k, day=28)
            m = d.month + k * 3
            y, m = d.year + (m - 1) // 12, (m - 1) % 12 + 1
            return D(y, m, min(d.day, calendar.monthrange(y, m)[1]))
        b["yf_dates"] = {p.date.isoformat(): [[shifted(p.date, k).isoformat(), FiscalPeriod.from_date(shifted(p.date, k), pt, fye).label]
                                               for k in (1, 2)] for p in full["periods"][:n]}
    by_label = {f"{d:%B %Y}": d for d in opts}     # the page's date_values: a later date wins
    c = default_view.get("controls", {})
    lo, hi = by_label.get((c.get("start_dt_shared") or {}).get("value")), by_label.get((c.get("end_dt_shared") or {}).get("value"))
    mid = opts[len(opts) // 2]
    for s, e in {(lo, hi), (opts[0], opts[-1]), (opts[0], opts[0]), (mid, mid), (mid, opts[-1])}:
        if not s or not e:
            return None, "default range not among the dates"
        page = K.get_key_stats_data(tk, s, e, pt)
        mine = ks_columns(b, s.isoformat(), e.isoformat())
        want = None if not page["periods"] else (
            [("F" if getattr(p, "is_forecast", False) else "E" if p.is_estimated else "A", p.label) for p in page["periods"]],
            [list(it["values"]) for it in page["line_items"]])
        if mine != want:
            return None, f"range {s}..{e} differs from get_key_stats_data"
    b["cap"] = ks_cap(tk, (c.get("currency_to_unified") or {}).get("options") or [])
    return b, ""


def ks_cap(tk: str, to_options: list[str]) -> dict:
    """Key Stats' capitalization box for every "As of" the page offers (pick_capitalization_date): the page's own
    StockQuoteRepository.get_latest_capitalization for each date, and its fx_rate at the price date for every To
    Currency. The browser formats them exactly as render_latest_capitalization does."""
    from data.repository import StockQuoteRepository as S, fx_rate
    from utils.constants import get_currency_symbol
    day = lambda d: d.strftime("%b-%d-%Y") if d else "n/a"
    today = date.today()
    dates = S.get_capitalization_dates(tk)
    first = dates["first_close"]
    cy = [date(y, 12, 31) for y in range(first.year if first else today.year, today.year + 1) if date(y, 12, 31) <= today]
    fy = [d for d in dates["fiscal_year_ends"] if d <= today and (not first or d >= first)]
    entries = {}
    for as_of in [None, *cy, *fy]:
        key = as_of.isoformat() if as_of else "latest"
        if key in entries:
            continue
        cap = S.get_latest_capitalization(tk, as_of)
        if not cap or not cap.get("market_cap"):
            entries[key] = None
            continue
        pd = cap["price_date"]
        entries[key] = {
            "currency": cap["currency"], "sym": get_currency_symbol(cap["currency"]), "price": cap["price"],
            "price_day": day(pd), "shares": cap["shares"], "shares_day": day(cap["shares_date"]) if cap["shares_date"] else None,
            "market_cap": cap["market_cap"], "bs_day": day(cap["balance_date"]), "reported": cap["reported_currency"],
            "balance": {k: cap["balance"].get(k) for k in ("cash_st", "total_debt", "preferred", "minority", "common_equity")},
            "rates": {to: [fx_rate(cap["currency"], to, pd), fx_rate(cap["reported_currency"], to, pd)] for to in to_options},
            "own_bs_rate": fx_rate(cap["reported_currency"], cap["currency"], pd),
        }
    return {"first_close": first.isoformat() if first else None, "fy_ends": [d.isoformat() for d in dates["fiscal_year_ends"]],
            "entries": entries}


# ── Additional Data: the page's own render_ratings_data for every Start / End / Sort (milliseconds each, warm) ──
_PAGE: dict = {}


def page_functions() -> dict:
    """pages/market_data.py's functions without running the page (its last line, main(), is left out). Loaded once."""
    if not _PAGE:
        import os
        path = os.path.join(os.environ.get("BIP_APP_DIR") or os.getcwd(), "pages", "market_data.py")
        src = open(path).read()
        _PAGE.update({"__name__": "bip_market_data", "__file__": path})
        exec(compile(src[:src.rindex("\nmain()")], path, "exec"), _PAGE)
    return _PAGE


class PageOutput:
    """Stands in for `st` inside one page function: keeps what it draws, a plain dict as its session state."""
    def __init__(self):
        import streamlit
        self._st, self.out, self.session_state = streamlit, [], {}

    def __getattr__(self, name):
        return getattr(self._st, name)

    def html(self, h, **_):
        self.out.append({"t": "html", "h": h})

    def info(self, text, **_):
        self.out.append({"t": "note", "level": "info", "text": str(text)})

    def error(self, text, **_):
        self.out.append({"t": "note", "level": "error", "text": str(text)})

    def markdown(self, text, **_):          # only the page's "still loading" spinner draws markdown here
        self.out.append({"t": "markdown", "h": text})


def ratings_base(tk: str, view: dict, rows_of) -> tuple[dict | None, str]:
    """(base, "") or (None, why): render_ratings_data's own output for every Start <= End and both sorts, stored once
    per distinct output, each as the page shows it once settled (the published view is a settled render too: a fetch
    still running after the page's retries is shown without). Refused when the default choice differs from the view."""
    import time
    from data import repository as repo
    from data.repository import RatingsDataRepository as R
    page = page_functions()
    # The "Store Count (...)" header names the company's geographies from a disk file; when it is missing the page
    # starts building it and says "Worldwide" for that one render (geo_segment_members). Let it finish first.
    repo.geo_segment_members(tk)
    deadline = time.time() + 90
    while tk.upper() in repo._geo_members_inflight and time.time() < deadline:
        time.sleep(0.5)
    if tk.upper() in repo._geo_members_inflight:
        return None, "the geography list is still being built"
    opts = R.get_available_dates(tk)
    c = view.get("controls", {})
    if [f"{d:%B %Y}" for d in opts] != (c.get("start_dt_shared") or {}).get("options"):
        return None, "date options differ from the page's"
    by_label = {f"{d:%B %Y}": d for d in opts}
    default = (by_label.get((c.get("start_dt_shared") or {}).get("value")), by_label.get((c.get("end_dt_shared") or {}).get("value")),
               (c.get("sort_order_select_shared") or {}).get("value") != "Latest")
    outs, at, seen, pending = [], {}, {}, set()
    out = PageOutput()
    page["st"] = out
    try:
        for i, s in enumerate(opts):
            for e in opts[i:]:
                pending.update(R.get_ratings_data(tk, s, e).get("_pending_fetches") or [])
                for asc in (True, False):
                    out.out, out.session_state = [], {f"_ratings_settled_{tk}": True}
                    page["render_ratings_data"](tk, s, e, asc)
                    if not out.out or any(b["t"] == "markdown" for b in out.out):
                        return None, f"no settled output for {s}..{e}"
                    key = json.dumps(out.out)
                    if key not in seen:
                        seen[key] = len(outs)
                        outs.append(out.out)
                    at[f"{s.isoformat()}|{e.isoformat()}|{int(asc)}"] = seen[key]
    finally:
        import streamlit
        page["st"] = streamlit
    if None in default[:2]:
        return None, "default range not among the dates"
    mine = outs[at[f"{default[0].isoformat()}|{default[1].isoformat()}|{int(default[2])}"]]
    spinner = [i for i, b in enumerate(view["blocks"]) if b["t"] == "html" and "rd-spin" in b["h"]]
    if spinner:
        # The published view caught the page's "Loading store & ratings data" spinner: each publisher render is a fresh
        # session, so the page's retry count never runs out while an EDGAR fetch is still going. A user's session
        # shows the settled output after those retries; that output (the page's own renderer) replaces the spinner.
        view["blocks"][spinner[0]:spinner[0] + 1] = mine
        return {"v": 1, "kind": "ranges", "tab": "ratings", "dates": [d.isoformat() for d in opts], "outs": outs, "at": at,
                "pending": sorted(pending), "view_fixed": True}, ""
    notes = lambda bs: [b["text"] for b in bs if b["t"] == "note"]
    if rows_of(mine) != rows_of(view["blocks"]) or (not rows_of(mine) and notes(mine)[:1] != notes(view["blocks"])[-1:]):
        diff = next(((a, b) for a, b in zip(rows_of(mine), rows_of(view["blocks"])) if a != b), None)
        return None, f"render_ratings_data's default output differs from the page's view: {str(diff)[:300]}"
    return {"v": 1, "kind": "ranges", "tab": "ratings", "dates": [d.isoformat() for d in opts], "outs": outs, "at": at,
            "pending": sorted(pending)}, ""
