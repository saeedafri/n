"""The four Macro series pages (BIP-NextJs web/src/macro/series/SeriesPage.tsx; design data/bip-series.html,
bip-inflation.html, bip-imports.html, bip-income.html): one template, one build per series that turns its prebuilt file
(api/macro.py, v1/macro/series/<key>.<adj>.<category>) into the strip, the chart, the category table and the monthly
table. Category is ?category=, the adjustment the header's ?adj=; the chart range is ?span= (client state in Next.js).
"""
from __future__ import annotations

import json
import math
import re
from html import escape

import streamlit as st

from bip import data, ui
from bip.macro_format import MINUS, billions, fixed, grouped, month_name, months_before, rate, release_time, sentence, signed

RANGES = {"3M": 3, "1Y": 12, "2Y": 24, "All": math.inf}
SHOWN, FOLD_AFTER = 12, 4
DEFAULT_CATEGORY = {"retail-sales": "44X72", "inflation": "all_retail", "imports": "CONSUMER_GOODS", "income": "personal_income"}
TITLES = {"retail-sales": "Retail sales", "inflation": "Retail inflation", "imports": "Goods imports", "income": "Personal income"}


def adjusted(adj: str) -> str:
    return "seasonally adjusted" if adj == "sa" else "not seasonally adjusted"


def choice_name(c: dict) -> str:
    """Census calls the retail total "Retail trade and food services", the design "Total retail and food services"."""
    return "Total retail and food services" if c["key"] == "44X72" else sentence(c["label"])


def point(p: dict | None, style: str) -> str | None:
    return f"{month_name(p['period'], style)}, {billions(p['value'])}" if p and p.get("value") is not None else None


def next_release(nxt: dict | None) -> dict:
    time = release_time(nxt["at"]).split(", ")[1] if nxt and nxt["at"][11:] else ""
    note = f"{month_name(nxt['period'], 'month')} data{f', {time}' if time else ''}" if nxt and nxt.get("period") else None
    return {"label": "Next release", "value": release_time(nxt["at"][:10]) if nxt else "—", "note": note}


def build_retail_sales(d: dict) -> dict:
    history, latest, adj, released = d["history"], d["latest"], adjusted(d["adj_applied"]), d.get("released")
    name = "Retail sales" if d["category"]["key"] == d["categories"][0]["key"] else sentence(d["category"]["label"])
    released_note = None
    if released and released.get("period") == latest["period"]:
        released_note = "advance estimate"
    elif released and released.get("period"):
        released_note = f"{month_name(released['period'], 'month')} data"
    return {
        "sub": f"{'Retail and food services, total' if d['category']['key'] == '44X72' else sentence(d['category']['label'])} · monthly · billions of dollars",
        "kpis": [
            {"label": month_name(latest["period"]), "value": billions(latest["value"]), "note": adj},
            {"label": "On the prior month", "value": signed(latest["mom_pct"]), "note": point(d.get("prior"), "month")},
            {"label": "On a year earlier", "value": signed(latest["yoy_pct"]), "note": point(d.get("year_ago"), "long")},
            {"label": "Released", "value": release_time(released["at"][:10]) if released else "—", "note": released_note},
            next_release(d.get("next_release")),
        ],
        "chart": {"title": f"{name}, {adj}", "dates": history["dates"], "a": history["value"], "unit": "$", "note": "Not adjusted for price changes"},
        "data": {"sub": f"Monthly · {adj} · billions of dollars · latest first",
                 "columns": ["Month", f"{name}, $B", "Change on the prior month", "Change on a year earlier"],
                 "row": lambda i: [grouped(history["value"][i], 1), signed(history["mom"][i]), signed(history["yoy"][i])]},
        "notes": [(f"{name}, {adj}", "Billions of dollars · not adjusted for price changes")],
        "footer": f"{month_name(latest['period'], 'month')} is an advance estimate",
    }


def build_inflation(d: dict) -> dict:
    history, latest, adj = d["history"], d["latest"], adjusted(d["adj_applied"])
    everything = d["category"]["key"] == "all_retail"
    name = "Coresight retail estimate" if everything else sentence(d["category"]["label"])
    short = "Coresight" if everything else name
    gap, index, period = latest["gap_pts"], history.get("price_index"), latest["period"]
    i = history["dates"].index(period)
    index_mom = history.get("price_index_mom_pct") or [None] * len(history["dates"])
    head = f"{'Retail inflation' if everything else name} against total CPI, year over year"
    prior_note = "no price index for the estimate"
    if index and i > 0 and index[i - 1] is not None:
        prior_note = f"{month_name(history['dates'][i - 1], 'month')}, index {fixed(index[i - 1], 2)}"
    return {
        "sub": f"{name} against total CPI · monthly from {month_name(d['coverage']['first'])} · year-over-year change",
        "kpis": [
            {"label": name, "value": "—" if latest["estimate_yoy"] is None else rate(latest["estimate_yoy"]), "note": f"year over year, {month_name(period)}"},
            {"label": "Total CPI", "value": "—" if latest["total_cpi_yoy"] is None else rate(latest["total_cpi_yoy"]),
             "note": None if gap is None else f"{short} is {fixed(abs(gap), 1)} pts {'below' if gap < 0 else 'above'}"},
            {"label": "On the prior month", "value": signed(latest["price_index_mom_pct"]), "note": prior_note},
            {"label": "Price index", "value": "—" if latest["price_index"] is None else fixed(latest["price_index"], 2), "note": "December 2020 = 100"},
            next_release(d.get("next_release")),
        ],
        "chart": {"title": head, "dates": history["dates"], "a": history["estimate_yoy"], "b": history["total_cpi_yoy"], "unit": "%",
                  "legend": (name, "Total CPI"), "ends": ("Coresight retail", "Total CPI") if everything else None},
        "table": {"title": f"Inflation by category, {month_name(period)}",
                  "columns": ["Category", f"Year over year, {month_name(period, 'short-year')}",
                              f"Year over year, {month_name(months_before(period, 12), 'short-year')}", "Change on the prior month"],
                  "rows": [[r["label"], signed(r["yoy"]), signed(r["yoy_year_ago"]), signed(r["mom"])] for r in d["category_table"]],
                  "note": f"Source: US Bureau of Labor Statistics, Consumer Price Index (CPI-U) · retail goods categories, {adj} · "
                          f"the Coresight estimate weights them by {d['weights']['weight_year']} retail sales share"},
        "data": {"sub": f"Monthly · {adj} · latest first",
                 "columns": ["Month", *(["Price index, Dec 2020 = 100", "Change on the prior month"] if index else []),
                             f"{'Coresight estimate' if everything else name}, year over year", "Total CPI, year over year", "Gap, pts"],
                 "row": lambda j: [*([grouped(index[j], 2), signed(index_mom[j])] if index else []),
                                   signed(history["estimate_yoy"][j]), signed(history["total_cpi_yoy"][j]), signed(history["gap_pts"][j], "")]},
        "notes": [(head, f"Percent change on the same month a year earlier · {'Coresight estimate' if everything else f'{name} CPI-U'} and total CPI-U")],
    }


def build_imports(d: dict) -> dict:
    history, latest, adj, name = d["history"], d["latest"], adjusted(d["adj_applied"]), sentence(d["category"]["label"])
    head = f"{name if re.search(r'imports$', name, re.I) else f'{name} imports'}, {adj}"
    share, period = latest["consumer_share_pct"], latest["period"]
    return {
        "sub": f"{'Total goods' if re.match(r'total', name, re.I) else f'{name} and total goods'} · monthly · billions of dollars",
        "kpis": [
            {"label": month_name(period), "value": "—" if latest["value"] is None else billions(latest["value"]), "note": f"{name[0].lower() + name[1:]}, {adj}"},
            {"label": "On the prior month", "value": signed(latest["mom_pct"]), "note": point(d.get("prior"), "month")},
            {"label": "On a year earlier", "value": signed(latest["yoy_pct"]), "note": point(d.get("year_ago"), "long")},
            {"label": "Total goods imports", "value": billions(latest["total_goods_value"]),
             "note": None if share is None else f"consumer goods are {fixed(share, 1)}% of it"},
            next_release(d.get("next_release")),
        ],
        "chart": {"title": head, "dates": history["dates"], "a": history["value"], "unit": "$"},
        "table": {"title": f"Imports by category, {month_name(period)}",
                  "columns": ["Category", f"{month_name(period)}, $B", "Change on the prior month", "Change on a year earlier"],
                  "rows": [{"cells": [r["label"], grouped(r["value"], 1), signed(r["mom_pct"]), signed(r["yoy_pct"])],
                            "class": "a2-me" if r.get("kind") == "total" else ""} for r in d["category_table"]],
                  "note": "Source: US Census Bureau and BEA · seasonally adjusted, balance of payments basis · "
                          "the five named categories and other consumer goods add to consumer goods"},
        "data": {"sub": f"Monthly · {adj} · billions of dollars · latest first",
                 "columns": ["Month", f"{name}, $B", "Change on the prior month", "Change on a year earlier", "Total goods, $B", "Consumer share"],
                 "row": lambda i: [grouped(history["value"][i], 1), signed(history["mom"][i]), signed(history["yoy"][i]),
                                   grouped(history["total_goods"][i], 1), "—" if history["consumer_share"][i] is None else rate(history["consumer_share"][i])]},
        "notes": [(head, "Billions of dollars" if share is None else
                   f"Billions of dollars · consumer goods are {fixed(share, 1)}% of the {billions(latest['total_goods_value'])} "
                   f"of total goods imports in {month_name(period)}")],
    }


def build_income(d: dict) -> dict:
    series, latest, key, dates = d["history"]["series"], d["latest"], d["category"]["key"], d["history"]["dates"]
    chosen = series[key]
    name = "Personal income" if key == "personal_income" else sentence(d["category"]["label"])
    is_rate = key == "saving_rate"
    head = ("Personal saving rate" if is_rate else f"{name}, year over year" if key == "real_disposable"
            else f"{name} against real disposable income, year over year")
    change, period = latest["saving_rate_change_pts"], latest["period"]
    i = dates.index(period)
    saving = {"label": "Personal saving rate", "value": "—" if latest["saving_rate_pct"] is None else rate(latest["saving_rate_pct"])}
    if change is not None:
        saving["delta"] = (signed(change, " pts"), "down" if change < 0 else "up")
        if i > 0:
            saving["delta_label"] = f"vs {month_name(dates[i - 1], 'month')}"
    if is_rate:
        chart = {"title": head, "dates": dates, "a": chosen["value"], "unit": "%"}
    else:
        chart = {"title": head, "dates": dates, "a": chosen["yoy"], "unit": "%",
                 "ends": ("Personal income", "Real disposable") if key == "personal_income" else None}
        if key != "real_disposable":
            chart |= {"b": series["real_disposable"]["yoy"], "legend": (name, "Real disposable income")}
    rate_of = lambda v: "—" if v is None else rate(v)
    return {
        "sub": "Personal income and disposable income · monthly · change on a year earlier",
        "kpis": [
            {"label": "Personal income", "value": signed(latest["personal_income_yoy_pct"]), "note": f"{month_name(period)}, on a year earlier"},
            {"label": "Disposable income", "value": signed(latest["disposable_yoy_pct"]), "note": "after taxes, on a year earlier"},
            {"label": "Real disposable income", "value": signed(latest["real_disposable_yoy_pct"]), "note": "after inflation, on a year earlier"},
            saving,
            next_release(d.get("next_release")),
        ],
        "chart": chart,
        "table": {"title": f"Components of personal income, {month_name(period)}",
                  "columns": ["Component", f"{month_name(period)}, $B, annual rate", "Change on a year earlier"],
                  "rows": [{"cells": [r["label"], grouped(r["value"]), signed(r["yoy_pct"])],
                            "class": "a2-me" if r["key"] in ("personal_income", "disposable") else ""} for r in d["components"]],
                  "note": "Source: US Bureau of Economic Analysis, Personal Income and Outlays · seasonally adjusted at annual rates · "
                          "the components add to personal income and disposable income"},
        "data": {"sub": f"Monthly · {adjusted(d['adj_applied'])} · latest first",
                 "columns": ["Month", *([] if is_rate else [f"{name}, on a year earlier", "On the prior month"]),
                             "Disposable, on a year earlier", "Real disposable, on a year earlier", "Saving rate"],
                 "row": lambda j: [*([] if is_rate else [signed(chosen["yoy"][j]), signed(chosen["mom"][j])]),
                                   signed(series["disposable"]["yoy"][j]), signed(series["real_disposable"]["yoy"][j]),
                                   rate_of(series["saving_rate"]["value"][j])]},
        "notes": [(head, "Personal saving as a percent of disposable personal income" if is_rate
                   else "Percent change on the same month a year earlier · real disposable income is BEA's chained-dollar series")],
    }


BUILD = {"retail-sales": build_retail_sales, "inflation": build_inflation, "imports": build_imports, "income": build_income}


@st.cache_data(max_entries=32, ttl=data.TTL_S, show_spinner=False)
def live_answer(name: str) -> tuple[dict | None, str]:
    """A view with no published file, answered by BIP's own builder (read-only), or its error ("unknown retail category X").
    Remote mode: BIP's API already answered it live (data.load); only its error text is read here."""
    if data.REMOTE:
        status, body = data.fetch(data.remote_path(f"v1/macro/{name}"))
        try:
            return None, json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            return None, f"BIP answered {status or 'nothing'}"
    from api import macro
    try:
        return macro.answer(name), ""
    except macro.RequestError as e:
        return None, e.message


def series_answer(series: str, adj: str, category: str) -> tuple[dict | None, str]:
    name = f"series/{series}.{adj}.{category or DEFAULT_CATEGORY[series]}"
    found = data.load(f"v1/macro/{name}")
    return (found, "") if found is not None else live_answer(name)


def window_of(chart: dict, months: float) -> dict:
    """The last `months` points up to the latest value of `a`, without months where a shown series has no value; the
    axis as the design writes it ("Nov 25", "Mar", the year on the first, last and January points, "Mar 2026" past two years)."""
    a, b, dates = chart["a"], chart.get("b"), chart["dates"]
    end = len(a) - 1
    while end >= 0 and a[end] is None:
        end -= 1
    start = 0 if months == math.inf else max(0, end - int(months) + 1)
    keep = [k for k in range(start, end + 1) if a[k] is not None and (b is None or b[k] is not None)]
    long = len(keep) > 25

    def label(n: int, k: int) -> str:
        if long:
            return month_name(dates[k], "short-year")
        edge = n in (0, len(keep) - 1) or dates[k][5:7] == "01"
        return f"{month_name(dates[k], 'short')} {dates[k][2:4]}" if edge else month_name(dates[k], "short")
    return {"a": [a[k] for k in keep], "b": [b[k] for k in keep] if b else None,
            "labels": [label(n, k) for n, k in enumerate(keep)], "titles": [month_name(dates[k]) for k in keep]}




def series_chart(chart: dict) -> None:
    """The chart card with its 3M | 1Y | 2Y | All switch (SeriesPage.tsx SeriesChart)."""
    span = ui.choice("span", list(RANGES), "1Y")
    w = window_of(chart, RANGES[span])
    a, b, labels, legend = w["a"], w["b"], w["labels"], chart.get("legend")
    f = billions if chart["unit"] == "$" else rate
    label = chart["title"]
    if a:
        label = (f"{chart['title']}, {labels[0]} to {labels[-1]}: {f'{legend[0]} ' if legend else ''}from {f(a[0])} to {f(a[-1])}"
                 + (f"; {legend[1]} from {f(b[0])} to {f(b[-1])}" if b and legend else ""))
    keys = ""
    if legend and b:
        keys = (f'<span class="dk-legend" aria-hidden="true"><span><i class="as-sw-line"></i>{escape(legend[0])}</span>'
                f'<span><i class="as-sw-line as-sw-line--dash"></i>{escape(legend[1])}</span></span>')
    ends = chart.get("ends") or ("", "")
    with ui.card(chart["title"], key="bipcard-chart", note=chart.get("note", ""),
                 action=keys + ui.segmented_markup("Range", list(RANGES), "span", "1Y")):
        if len(a) > 1:
            fmt = {"prefix": "$", "suffix": "B", "digits": 1, "group": True} if chart["unit"] == "$" else {"suffix": "%", "digits": 1}
            ui.line_chart(a, labels, key="series-chart", b=b, titles=w["titles"], unit=chart["unit"], fmt=fmt,
                          every=max(1, math.ceil(len(labels) / 6)), label_a=ends[0], label_b=ends[1],
                          name_a=legend[0] if legend else "", name_b=legend[1] if legend else "", height=260, label=label)
        else:
            st.html(f'<svg class="as-ch" height="260" role="img" aria-label="{escape(chart["title"])}: no data in this range"></svg>')


def data_card(series: str, d: dict, view: dict, adj: str, category: str) -> None:
    """The foldable "Data" card: the latest 12 months (8 behind "Show"), and a CSV of every month, both adjustments for
    retail sales (the only series published both ways)."""
    def rows() -> list[list]:
        both = series == "retail-sales"
        other = series_answer(series, "nsa" if adj == "sa" else "sa", category)[0] if both else None
        out = [["Adjustment", *view["data"]["columns"]]]
        for answer in [d, *([other] if other else [])]:
            row = view["data"]["row"] if answer is d else BUILD[series](answer)["data"]["row"]
            out += [[adjusted(answer["adj_applied"]), month_name(day, "short-year"),
                     *(cell.replace(MINUS, "-").replace("—", "") for cell in row(i))]
                    for i, day in reversed(list(enumerate(answer["history"]["dates"])))]
        return out
    title = TITLES[series]
    with ui.card("Data", key="bipcard-data", sub=view["data"]["sub"], fold=True,
                 download={"data": lambda: ui.csv_bytes(rows()), "file_name": f"{series}-{d['category']['key']}.csv", "mime": "text/csv"}):
        end = d["history"]["dates"].index(d["latest"]["period"])
        latest = [end - k for k in range(min(SHOWN, end + 1))]
        ui.data_table(f"{title} data", view["data"]["columns"],
                      [[month_name(d["history"]["dates"][i], "short-year"), *view["data"]["row"](i)] for i in latest],
                      fold={"after": FOLD_AFTER, "show": f"Show {SHOWN - FOLD_AFTER} earlier months", "hide": "Hide earlier months"},
                      key="series-data")


def page(series: str) -> None:
    """One series page: `page("retail-sales")`."""
    adj = "nsa" if ui.query("adj") == "nsa" else "sa"
    category = ui.query("category")
    d, error = series_answer(series, adj, category)
    title = TITLES[series]
    if d is None:
        ui.page_title(title, "", entity_name="United States")
        st.html(f'<p class="dk-empty" role="alert"><b>Could not load this page</b>{escape(error)}</p>')
        return
    view = BUILD[series](d)
    choices = [(c["key"], choice_name(c)) for c in d["categories"]]
    ui.page_title(title, view["sub"], entity_name="United States",
                  actions=ui.range_pill_markup("Category", choices, "category", choices[0][0], "pv-pagepill"))
    table = view.get("table")
    with ui.grid():
        ui.metric_strip("Latest release", view["kpis"])
        series_chart(view["chart"])
        if table:
            with ui.card(table["title"], key="bipcard-table"):
                ui.data_table(table["title"], table["columns"], table["rows"], key="series-table")
        data_card(series, d, view, adj, category)
    both = series == "retail-sales"
    months = d["coverage"]["months"]
    notes = [*view["notes"], *([(table["title"], table["note"])] if table else []),
             *([("Adjustment", d["note"])] if d["adj_requested"] != d["adj_applied"] else []),
             ("Data", f"Showing {min(SHOWN, months)} of {months} months, {month_name(d['coverage']['first'])} to {month_name(d['coverage']['last'])}"
                      f" · the download carries every month, {'adjusted and not adjusted' if both else f'{adjusted(d['adj_applied'])} (the only adjustment published)'}")]
    nxt = d.get("next_release")
    ui.sources(notes, source=f"Source: {d['source']}{f' · ' + view['footer'] if view.get('footer') else ''}",
               next_release=f"Next: {release_time(nxt['at'], weekday=True)}" if nxt else "")
