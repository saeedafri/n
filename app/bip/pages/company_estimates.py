"""/company/estimates: Estimates (BIP-NextJs web/src/company/estimates/Estimates.tsx). Wall Street consensus from the
estimates views (Alpha Vantage) and the earnings calendar files (next report, surprises). The cards and the EPS chart
follow Annual / Quarterly."""
from datetime import datetime, timezone

import streamlit as st

from bip import company, ui

TREND = ["90 Days Ago", "60 Days Ago", "30 Days Ago", "7 Days Ago", "Current"]
WHEN = ["90 days ago", "60 days ago", "30 days ago", "7 days ago", "Now"]
rate, sign = 1.0, "$"   # the Currency filter's spot rate from US dollars, and how amounts are written (set below)


def amount(cell):
    """A dollar cell in the Currency filter's currency, as a plain number text (None when empty)."""
    n = company.parse_number(cell)
    return None if n is None else repr(n * rate)


def dollars(cell) -> str:
    n = company.parse_number(cell)
    return "—" if n is None else f"{'−' if n < 0 else ''}{sign}{company.fmt(abs(n) * rate)}"


def minus(text) -> str:
    return "—" if text is None else text.replace("-", "−", 1) if text.startswith("-") else text


def cell_at(rows, label: str, i: int):
    row = next((r for r in rows or [] if r["label"] == label), None)
    return row["cells"][i] if row and 0 <= i < len(row["cells"]) else None


def first_ahead(columns: list, today: str) -> int:
    return next((i for i, col in enumerate(columns) if (col["end"] or "") >= today), -1)


def estimate_cards(e: dict, today: str) -> dict:
    """The first column ending on or after today (the fiscal year or quarter being estimated), else the last."""
    i = first_ahead(e["columns"], today)
    if i < 0:
        i = len(e["columns"]) - 1
    if i < 0:
        return {"period": None, "revenue": None, "eps": None}
    pack = lambda g: {k: company.show(cell_at(g, label, i)) for k, label in
                      (("average", "Average"), ("low", "Low"), ("high", "High"), ("analysts", "No. of Analysts"))} if g is not None else None
    return {"period": e["columns"][i], "revenue": pack(e["groups"].get("Revenue Estimates")), "eps": pack(e["groups"].get("EPS Estimates"))}


def surprises(events: list, count: int = 8) -> list[dict]:
    """The last `count` reported quarters; consensus = the calendar's forecast; surprise $ and % worked out from the two."""
    out = []
    for e in [e for e in events if e["eps_actual"] is not None][:count]:
        e = {**e, "eps_actual": e["eps_actual"] * rate, "eps_forecast": None if e["eps_forecast"] is None else e["eps_forecast"] * rate}
        diff = None if e["eps_forecast"] is None else e["eps_actual"] - e["eps_forecast"]
        plus = "+" if diff is not None and diff >= 0 else "-"
        out.append({**e, "surprise": None if diff is None else f"{plus}{sign}{company.fmt(abs(diff))}",
                    "surprise_percent": None if diff is None or not e["eps_forecast"]
                    else f"{plus}{company.fmt(abs(diff / e['eps_forecast']) * 100, 1)}%"})
    return out


def surprise_row(s: dict, surprise) -> list:
    return [f"Q{s['fiscal_quarter']} FY{s['fiscal_year']}", "—" if s["eps_forecast"] is None else f"{sign}{company.fmt(s['eps_forecast'])}",
            f"{sign}{company.fmt(s['eps_actual'])}", surprise(s["surprise"]) if s["surprise"] else "—", minus(s["surprise_percent"])]


c = company.frame()
if c:
    ticker, period = c["ticker"], c["period"]
    rate, sign = company.spot(c["currency"])
    money = sign.strip()                                # "$" or "HKD"
    today = datetime.now(timezone.utc).date().isoformat()
    shown_view = company.view(ticker, "estimates", period)
    annual_view = company.view(ticker, "estimates", "annual")
    quarterly_view = company.view(ticker, "estimates", "quarterly")
    shown, annual, quarterly = company.estimates(shown_view), company.estimates(annual_view), company.estimates(quarterly_view)
    cards = estimate_cards(shown, today)
    at = shown["columns"].index(cards["period"]) if cards["period"] else -1
    quarter = lambda col: f"Quarter to {col['label']}"
    span = (company.fiscal_year if period == "annual" else quarter)(cards["period"]) if cards["period"] else ""
    g = shown["groups"].get("EPS Trend")
    trend = [] if at < 0 else [{"label": label, "value": None if (n := company.parse_number(cell_at(g, label, at))) is None else n * rate,
                                "text": "—" if n is None else company.fmt(n * rate)} for label in TREND]
    moved = company.difference(trend[4]["text"], trend[0]["text"]) if trend else None
    readings = [{**r, "when": WHEN[k]} for k, r in enumerate(trend) if r["value"] is not None]
    # two calendar years back: the design's last 8 reported quarters
    earnings = company.earnings(ticker, datetime.now().year - 2)
    next_report = company.next_report(earnings)
    reported = surprises(earnings)
    beats = sum(1 for s in reported if s["surprise"] and s["surprise"].startswith("+") and s["surprise"] != f"+{sign}0.00")

    # the design's three columns: the quarter being estimated, this fiscal year, the next one
    q, y = first_ahead(quarterly["columns"], today), first_ahead(annual["columns"], today)
    picks = ([(quarterly, q, quarter(quarterly["columns"][q]))] if q >= 0 else []) + \
        ([(annual, y + k, company.fiscal_year(col)) for k, col in enumerate(annual["columns"][y:y + 2])] if y >= 0 else [])
    fiscal = company.year_end(ticker)
    this_year = annual["columns"][y] if y >= 0 else None
    cell = lambda e, group, label, i: cell_at(e["groups"].get(group), label, i)

    def block(group, title, money, ninety) -> list:
        def spread(e, i):
            low, high = cell(e, group, "Low", i), cell(e, group, "High", i)
            return "—" if company.show(low) == "—" or company.show(high) == "—" else f"{money(low)} to {money(high)}"
        return [{"class": "a2-me", "cells": [title, *[money(cell(e, group, "Average", i)) for e, i, _ in picks]]},
                {"class": "a2-bea-l1 dx-range", "cells": ["Range, low to high", *[spread(e, i) for e, i, _ in picks]]},
                {"class": "a2-bea-l1", "detail": True, "cells": ["Number of estimates", *[company.show(cell(e, group, "No. of Analysts", i)) for e, i, _ in picks]]},
                {"class": "a2-bea-l1", "detail": True, "cells": ["Change in consensus, last 90 days", *[ninety(e, i) for e, i, _ in picks]]}]

    consensus = [*block("Revenue Estimates", f"Revenue, {money}M, consensus" if money == "$" else f"Revenue, {money} M, consensus",
                        lambda cell: company.millions(amount(cell)), lambda e, i: "—"),
                 *block("EPS Estimates", "EPS, diluted, consensus", dollars,
                        lambda e, i: minus(company.percent_change(cell(e, "EPS Trend", "90 Days Ago", i), cell(e, "EPS Trend", "Current", i))))] if picks else []
    chart_title = f"How the {span or 'next'} EPS estimate has moved"
    source = "Alpha Vantage analyst consensus" if shown["columns"] else ""

    ui.page_title("Estimates", "Wall Street consensus estimates · " + (
        f"fiscal years end {fiscal}, so {company.fiscal_year(this_year)} ends {company.day(this_year['end'])}"
        if fiscal and this_year and this_year["end"] else "fiscal years are named by the year they end"), entity_name=c["name"])
    if (annual_view is None or quarterly_view is None) and not c["preparing"]:
        st.html('<p class="dx-note" role="alert">The consensus estimates could not be loaded. Reload the page to try again.</p>')

    with ui.grid():
        ui.metric_strip("Consensus at a glance", [
            {"label": "Next report", "value": company.day(next_report["date"]) if next_report else "—",
             "note": f"Q{next_report['fiscal_quarter']} FY{next_report['fiscal_year']}, a {company.weekday(next_report['date'], 'long')}"
             if next_report else "no date in the calendar yet"},
            {"label": f"{span} revenue".strip(), "value": company.billions(amount(cards["revenue"]["average"])).replace("$", sign) if cards["revenue"] else "—",
             "note": f"range {company.billions(amount(cards['revenue']['low'])).replace('$', sign)} to "
                     f"{company.billions(amount(cards['revenue']['high'])).replace('$', sign)}" if cards["revenue"] else None},
            {"label": f"{span} EPS".strip(), "value": dollars(cards["eps"]["average"]) if cards["eps"] else "—",
             "note": f"range {dollars(cards['eps']['low'])} to {dollars(cards['eps']['high'])}" if cards["eps"] else None},
            {"label": "Analysts", "value": cards["eps"]["analysts"] if cards["eps"] else "—", "note": f"estimating {span} EPS" if cards["eps"] else None},
            {"label": "Price target", "value": "—", "note": "not in the data yet"},
        ])

        header = ["Measure", *[p[2] for p in picks]]
        with ui.card("Consensus estimates", anchor="e-tab", download={
                "data": lambda: ui.csv_bytes([header, *[r["cells"] for r in consensus]]), "file_name": f"{ticker} consensus estimates.csv",
                "mime": "text/csv"} if consensus else None):
            ui.data_table("Consensus estimates", header, consensus or [["No consensus estimates for the coming periods"]],
                          fold={"show": "Show detail: number of estimates and 90-day change", "hide": "Hide detail"})

        with ui.card(chart_title, key="bipcard-eps-trend", anchor="e-ch",
                     note=f"{'Down' if moved.startswith('-') else 'Up'} {sign}{moved[1:]} in 90 days · axis does not start at zero" if moved else ""):
            if readings:
                ui.forecast_chart([r["when"] for r in readings], [r["value"] for r in readings], [], key="eps-trend",
                                  fmt={"prefix": sign, "min": 2, "max": 3},
                                  label=f"Consensus EPS estimate for {span}, {'dollars' if money == '$' else money}: {', '.join(r['label'] + ' ' + r['text'] for r in trend)}")
            else:
                st.html('<p class="dk-card__src dx-note">No EPS trend for this period</p>')

        n = len(reported)
        columns = ["Quarter", ui.Html('<span class="pv-k pv-k--fc">Consensus EPS</span>'), ui.Html('<span class="pv-k">Actual EPS</span>'),
                   f"Surprise, {money}", "Surprise, %"]
        with ui.card("Earnings surprises", anchor="e-sur", download={
                "data": lambda: ui.csv_bytes([["Quarter", "Consensus EPS", "Actual EPS", f"Surprise, {money}", "Surprise, %"],
                                              *[surprise_row(s, lambda text: text.replace("-", "−", 1)) for s in reported]]),
                "file_name": f"{ticker} earnings surprises.csv", "mime": "text/csv"} if reported else None,
                action=f'<span class="as-fold__s">Last {n} reported quarters · EPS beat in {beats} of {n}</span>' if reported else ""):
            ui.data_table(f"Earnings surprises, last {n} quarters", columns,
                          [surprise_row(s, lambda text: ui.Html(ui.delta_html(*company.delta_of(text), " "))) for s in reported]
                          or [["No reported quarters in the earnings calendar"]],
                          fold={"after": 4, "show": f"Show {max(0, n - 4)} earlier quarters", "hide": "Hide earlier quarters"})

    built = f" · view built {company.day(annual_view['built_at'][:10])}" if annual_view else ""
    ui.sources([
        ("Consensus estimates", f"Mean, high and low of analyst estimates and their number · revenue in {money} millions, to the nearest million · "
                                "90-day change worked out from the EPS trend (90 days ago and now); no revenue trend in the data"),
        (chart_title, f"{'Dollars' if money == '$' else money} per diluted share · the five readings the EPS trend holds: 90, 60, 30 and 7 days ago, and now"),
        ("Earnings surprises", "Calendar consensus and actual EPS per report · surprise worked out from the two · latest first"),
    ], source=f"Source: {source or 'analyst consensus'}{built} · earnings calendar for report dates and surprises",
        next_release=f"Next report: {company.call_day(next_report['date']) if next_report else '—'}")
