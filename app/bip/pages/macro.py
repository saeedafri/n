"""/macro: Macro overview (BIP-NextJs web/src/macro/overview/Overview.tsx, design data/bip-macro.html).

The four headline series as cards (latest figure, changes against the chosen comparison, a chart over the chosen range,
next release), then the release calendar. One file: v1/macro/overview.<adj> (the calendar comes inside it).
"""
import math
import re
from html import escape

import streamlit as st

from bip import data, ui
from bip.macro_format import billions, month_name, months_before, rate, release_time, signed

CHANGES = {"1m": "On the prior month", "3m": "On 3 months earlier", "1y": "On a year earlier", "2y": "On 2 years earlier", "all": "Since the first month"}
MONTHS_BACK = {"1m": 1, "3m": 3, "1y": 12, "2y": 24, "all": math.inf}
SPANS = {"3m": "3 months", "1y": "1 year", "2y": "2 years", "all": "All"}
CHART_HEIGHT = 150
BILLIONS = {"prefix": "$", "suffix": "B", "digits": 1, "group": True}
PAGE_SERIES = {"retail-sales", "cpi", "inflation", "imports", "income"}


def against(period: str, change: str) -> str:
    if change == "all":
        return " since the first month"
    before = months_before(period, MONTHS_BACK[change])
    return f" on {month_name(before, 'long' if change in ('1y', '2y') else 'month')}"


def change_html(value, period: str, change: str) -> str:
    return "" if value is None else ui.delta_html(signed(value), "down" if value < 0 else "up", against(period, change))


def last_months(span: str, a: dict, b: dict | None = None) -> dict:
    """The last `span` months of one or two series without the months where either has no value; axis labels as the
    design writes them ("Oct" up to a year, "Oct 2025" up to two, then "2025")."""
    start = 0 if span == "all" else max(0, len(a["dates"]) - MONTHS_BACK[span])
    keep = [k for k in range(start, len(a["dates"])) if a["values"][k] is not None and (b is None or b["values"][k] is not None)]
    dates, n = [a["dates"][k] for k in keep], len(keep)
    style = "short" if n <= 12 else "short-year" if n <= 24 else "year"
    return {"dates": dates, "a": [a["values"][k] for k in keep], "b": b and [b["values"][k] for k in keep],
            "labels": [month_name(d, style) for d in dates], "titles": [month_name(d) for d in dates],
            "every": 1 if n <= 4 else 3 if n <= 12 else math.ceil(n / 4),
            "from": month_name(dates[0]) if n else "", "to": month_name(dates[-1]) if n else ""}


def month_table(caption: str, dates: list, columns: list) -> str:
    """The chart's months and values as a table for screen readers."""
    head = "".join(f'<th scope="col">{escape(name)}</th>' for name, _, _ in columns)
    body = "".join(f'<tr><th scope="row">{month_name(d)}</th>' + "".join(f"<td>{f(values[k])}</td>" for _, values, f in columns) + "</tr>"
                   for k, d in enumerate(dates))
    return f'<table class="dk-sr"><caption>{escape(caption)}</caption><thead><tr><th scope="col">Month</th>{head}</tr></thead><tbody>{body}</tbody></table>'


def bars(name: str, spark: dict, span: str, key: str) -> None:
    w = last_months(span, spark)
    if not w["a"]:
        return
    low, high, last = min(w["a"]), max(w["a"]), w["a"][-1]
    ui.bar_chart(w["a"], w["labels"], key=key, titles=w["titles"], every=w["every"], floor=max(0, low - (high - low)), show_values=False,
                 fmt=BILLIONS, height=CHART_HEIGHT,
                 label=f"{name}, billions of dollars, {w['from']} to {w['to']}, between {round(low)} and {round(high)}; {w['to']} {round(last)}.")
    st.html(month_table(f"{name}, billions of dollars", w["dates"], [(name, w["a"], billions)]))


def macro_card(anchor: str, title: str, page: str, adj: str, figure=None, period=None, deltas: str = "", chart=None,
               next_release=None, adj_note: str = "", error: bool = False) -> None:
    link = ui.href(page, adj="nsa" if adj == "nsa" else None)
    when = release_time(next_release["at"]) if next_release else "—"
    note = ui.Html(f'<span class="as-next">{ui.icon("calendar")}Next: {escape(when)}</span>{f"<span>{escape(adj_note)}</span>" if adj_note else ""}')
    with ui.card(title, key=f"bipcard-{anchor}", anchor=anchor, cls="as-macro", note=note,
                 action=f'<a class="dk-link as-open" href="{escape(link)}">Open series{ui.icon("next")}</a>'):
        line = '<span class="as-vs">Could not load the latest figures. Reload the page to try again</span>' if error else deltas or " "
        st.html(f'<p class="as-macro__fig"><b>{escape(figure or "—")}</b><span>{escape(period or " ")}</span></p><div class="as-macro__d">{line}</div>')
        if chart:
            chart()
        else:
            st.html(f'<div class="as-ch" style="height:{CHART_HEIGHT}px" aria-hidden="true"></div>')


def cards(answer: dict | None, adj: str, change: str, span: str) -> None:
    error = answer is None and not data.preparing()
    c = (answer or {}).get("cards", {})
    retail, inflation, imports, income = (c.get(k) for k in ("retail_sales", "retail_inflation", "goods_imports", "personal_income"))
    second = "1m" if change == "1y" else "1y"
    only_adjusted = "Seasonally adjusted only" if adj == "nsa" else ""
    left, right = st.columns(2, gap="small")
    with left:
        macro_card("m-rs", "Retail sales", "/macro/retail-sales", adj, error=error,
                   figure=retail and billions(retail["value"]), period=retail and month_name(retail["period"]),
                   deltas=retail and change_html(retail["changes_pct"][change], retail["period"], change)
                   + change_html(retail["changes_pct"][second], retail["period"], second),
                   chart=retail and (lambda: bars("Retail sales", retail["spark"], span, "ov-rs")), next_release=retail and retail["next_release"])
    with right:
        lines = inflation and last_months(span, inflation["spark"], inflation["spark_total_cpi"])
        deltas = ""
        if inflation and inflation["total_cpi_yoy"] is not None:
            gap = inflation["gap_pts"]
            deltas = (f'<span class="as-vs">against <b>{rate(inflation["total_cpi_yoy"])}</b> total CPI</span>'
                      + (ui.delta_html(signed(gap, " pts"), "down" if gap < 0 else "up", " gap") if gap is not None else ""))

        def inflation_chart():
            a, b = lines["a"], lines["b"]
            ui.line_chart(a, lines["labels"], key="ov-inf", b=b, titles=lines["titles"], every=lines["every"], unit="%",
                          fmt={"suffix": "%", "digits": 1}, label_a="Coresight retail", label_b="Total CPI", height=CHART_HEIGHT,
                          label=f"Year-over-year inflation, {lines['from']} to {lines['to']}. Coresight retail estimate from {rate(a[0])} to "
                                f"{rate(a[-1])}; total CPI from {rate(b[0])} to {rate(b[-1])}.")
            st.html(month_table("Year-over-year inflation", lines["dates"], [("Coresight retail estimate", a, rate), ("Total CPI", b, rate)]))
        macro_card("m-inf", "Retail inflation", "/macro/inflation", adj, error=error,
                   figure=inflation and rate(inflation["estimate_yoy"]),
                   period=inflation and f"Coresight estimate, {month_name(inflation['period'])}", deltas=deltas,
                   chart=inflation_chart if lines and lines["a"] else None, next_release=inflation and inflation["next_release"],
                   adj_note="Not seasonally adjusted" if inflation and adj == "sa" else "")
    left, right = st.columns(2, gap="small")
    with left:
        macro_card("m-imp", "Goods imports", "/macro/imports", adj, error=error,
                   figure=imports and billions(imports["value"]), period=imports and month_name(imports["period"]),
                   deltas=imports and change_html(imports["changes_pct"][change], imports["period"], change)
                   + change_html(imports["changes_pct"][second], imports["period"], second),
                   chart=imports and (lambda: bars("Goods imports", imports["spark"], span, "ov-imp")),
                   next_release=imports and imports["next_release"], adj_note=imports and only_adjusted)
    with right:
        line = income and last_months(span, income["spark_yoy"])
        deltas = ""
        if income:
            near = "1m" if change == "1y" else change
            deltas = change_html(income["changes_pct"][near], income["period"], near)
            if income["wages_yoy_pct"] is not None:
                deltas += f'<span class="as-vs">wages and salaries <b>{signed(income["wages_yoy_pct"])}</b></span>'

        def income_chart():
            a = line["a"]
            ui.line_chart(a, line["labels"], key="ov-inc", titles=line["titles"], every=line["every"], unit="%",
                          fmt={"suffix": "%", "digits": 1, "sign": True}, height=CHART_HEIGHT,
                          label=f"Personal income, change on a year earlier, {line['from']} to {line['to']}, from {rate(a[0])} to {rate(a[-1])}.")
            st.html(month_table("Personal income, change on a year earlier", line["dates"], [("Personal income", a, signed)]))
        macro_card("m-inc", "Personal income", "/macro/income", adj, error=error,
                   figure=signed(income["yoy_pct"]) if income and income["yoy_pct"] is not None else None,
                   period=income and f"on a year earlier, {month_name(income['period'])}", deltas=deltas,
                   chart=income_chart if line and line["a"] else None, next_release=income and income["next_release"],
                   adj_note=income and only_adjusted)


def first_of_each(rows: list, count: int) -> list:
    """One row per series of the Macro pages: the nearest upcoming (or latest past) release of each."""
    seen, out = set(), []
    for r in rows:
        if r["key"] in PAGE_SERIES and r["key"] not in seen:
            seen.add(r["key"])
            out.append(r)
    return out[:count]


def period_of(r: dict) -> str:
    if r["period"]:
        return month_name(r["period"], "month")
    quarter = re.search(r"(\d)(?:st|nd|rd|th) Quarter (\d{4})", r["series"])
    return f"Q{quarter[1]} {quarter[2]}" if quarter else "—"


def cells(r: dict) -> list:
    return [r["series"].split(",")[0], period_of(r), release_time(r["at"], weekday=True), r["source"]]


def release_calendar(answer: dict | None) -> None:
    calendar = (answer or {}).get("calendar")
    download = None
    if calendar:
        download = {"data": lambda: ui.csv_bytes([["When", "Series", "Period", "Release", "Source"]]
                                                 + [["Next", *cells(r)] for r in calendar["upcoming"]]
                                                 + [["Recent", *cells(r)] for r in calendar["recent"]]),
                    "file_name": "release-calendar.csv", "mime": "text/csv"}
    with ui.card("Release calendar", key="bipcard-m-cal", anchor="m-cal", sub="Next and recent releases for every series",
                 note="Times are Eastern", download=download, fold=True):
        if not calendar:
            st.html('<p class="dx-note">—</p>' if data.preparing() else '<p class="dx-note">Could not load the release calendar. Reload the page to try again</p>')
            return
        rows = [{"group": "Next"}, *map(cells, first_of_each(calendar["upcoming"], 4)), {"group": "Recent"}, *map(cells, first_of_each(calendar["recent"], 3))]
        ui.data_table("Release calendar", ["Series", ("Period", False), ("Release", False), ("Source", False)], rows)


adj = "nsa" if ui.query("adj") == "nsa" else "sa"
change = ui.choice("change", CHANGES, "1m")
span = ui.choice("span", SPANS, "1y")
answer = data.load(f"v1/macro/overview.{adj}")
latest = max((card["released"]["at"][:10] if card.get("released") else "" for card in answer["cards"].values()), default="") if answer else ""
ui.page_title("Overview", f"The US retail economy{f' · latest releases through {release_time(latest, year=True)}' if latest else ''}",
              entity_name="United States",
              actions=ui.range_pill_markup("Change", CHANGES, "change", "1m", "pv-pagepill") + ui.segmented_markup("Range", SPANS, "span", "1y"))
if answer is None and data.preparing():
    st.html(data.PREPARING_NOTE)
with ui.grid():
    cards(answer, adj, change, span)
    release_calendar(answer)
ui.sources([
    ("Retail sales", "Census Bureau · MARTS, advance monthly retail trade"),
    ("Retail inflation", "Coresight Research, from BLS CPI-U weighted by retail sales share; not seasonally adjusted"),
    ("Goods imports", "Census Bureau · FT-900, goods on a balance of payments basis; seasonally adjusted"),
    ("Personal income", "Bureau of Economic Analysis · seasonally adjusted annual rate"),
    ("Release calendar", "Times are Eastern · dates from each agency’s published schedule; the Coresight estimate follows each CPI release by one working day")])
