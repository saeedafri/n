"""/company/forecasting: Forecasting (BIP-NextJs web/src/company/forecasting/Forecasting.tsx). The Coresight revenue
forecast (forecasting views: seven models, Ensemble first, and three scenarios) against the consensus and the reported
revenue. Revenue only: EPS, stores and the other drivers are "—" (docs/REDESIGN.md, Gaps)."""
import re
from html import escape

import streamlit as st

from bip import company, data, ui

SCENARIOS = {"Base": "Baseline", "Upside": "Optimistic", "Downside": "Pessimistic"}
NO_SOURCE = ["New stores, gross", "Closures", "Comparable sales growth", "Sales per store, $M", "Operating margin", "EPS, diluted"]


def forecast(view) -> dict:
    """"Total Revenue Forecast" model rows (Ensemble first) and "Scenario Analysis" (Pessimistic / Baseline / Optimistic)."""
    t = company.table(view)
    rows = lambda name: next((s["rows"] for s in t["sections"] if s["name"] == name), [])
    return {"columns": t["columns"], "models": rows("Total Revenue Forecast"), "scenarios": rows("Scenario Analysis"), "title": t["title"]}


def last_actual(t: dict) -> int:
    return max((i for i, col in enumerate(t["columns"]) if col["kind"] == "A"), default=-1)


def at(cells, i: int):
    return cells[i] if cells is not None and 0 <= i < len(cells) else None


def forecast_cards(f: dict, key_stats, consensus: dict) -> list[dict]:
    """Per forecast period: the Ensemble revenue, its % change on the last actual (key_stats Total Revenue, last "A" column)
    or the period before, and on the consensus average of the same period (a quarter by end date, a year by its end's year)."""
    ks = company.table(key_stats)
    revenue = company.find_row(ks, "Total Revenue")
    actual = at(revenue["cells"] if revenue else None, last_actual(ks))
    ensemble = next((r for r in f["models"] if r["label"].startswith("Ensemble")), None)
    averages = next((r for r in consensus["groups"].get("Revenue Estimates", []) if r["label"] == "Average"), None)
    cards = []
    for i, column in enumerate(f["columns"]):
        year = m[0] if (m := re.search(r"\d{4}", column["label"])) else None
        match = next((k for k, col in enumerate(consensus["columns"])
                      if (col["end"] == column["end"] if column["end"] else (col["end"][:4] if col["end"] else None) == year)), -1)
        cons = at(averages["cells"] if averages else None, match) if match >= 0 else None
        value = at(ensemble["cells"] if ensemble else None, i)
        cards.append({"column": column, "ensemble": company.show(value),
                      "vs_actual": company.percent_change(actual if i == 0 else at(ensemble["cells"] if ensemble else None, i - 1), value),
                      "consensus": None if company.is_empty(cons) else cons, "vs_consensus": company.percent_change(cons, value)})
    return cards


def revenue_series(income, f: dict) -> list[dict]:
    """Actuals from the income statement, then the Ensemble forecast; annual periods named by fiscal year."""
    t = company.table(income)
    revenue = company.find_row(t, "Total Revenue")
    period = (income or {}).get("period")
    ensemble = next((r for r in f["models"] if r["label"].startswith("Ensemble")), None)
    return ([{"label": company.period_name(col, period), "actual": company.parse_number(at(revenue["cells"] if revenue else None, i)),
              "forecast": None} for i, col in enumerate(t["columns"])]
            + [{"label": company.period_name(col, period), "actual": None,
                "forecast": company.parse_number(at(ensemble["cells"] if ensemble else None, i))} for i, col in enumerate(f["columns"])])


c = company.frame()
if c:
    ticker, period = c["ticker"], c["period"]
    rate, sign = company.spot(c["currency"])          # the forecasts are in US dollars: shown in the Currency filter's currency
    per_m = "$M" if sign == "$" else f"{sign}M"
    mm = lambda cell: company.millions(None if (n := company.parse_number(cell)) is None else repr(n * rate))
    scenario = ui.segmented("Scenario", list(SCENARIOS), "scenario", "Base", show=False)
    forecast_view = company.view(ticker, "forecasting", period)
    f = forecast(forecast_view)
    key_stats = company.view(ticker, "key_stats", period)
    consensus = company.estimates(company.view(ticker, "estimates", period))
    income, _ = company.shown_view({**c, "currency": None}, "income_statement")   # the forecasts are in US dollars: no Currency filter here
    cards = forecast_cards(f, key_stats, consensus)
    name = lambda col: company.period_name(col, period)

    stats = company.table(key_stats)
    revenue = company.find_row(stats, "Total Revenue")
    last = last_actual(stats)
    actual = stats["columns"][last] if last >= 0 else None
    last_revenue = mm(at(revenue["cells"] if revenue else None, last))
    stores = company.table(company.view(ticker, "ratings", period))
    store_row = next((s["rows"][0] for s in stores["sections"] if s["name"].startswith("Store Count") and s["rows"]), None)
    store_at = next((i for i, col in enumerate(stores["columns"]) if col["end"] == actual["end"]), -1) if actual else -1
    dash = ["—"] * len(f["columns"])
    scenario_row = next((r for r in f["scenarios"] if r["label"] == SCENARIOS[scenario]), None)
    ensemble = f["models"][0] if f["models"] else None
    blend = ensemble["label"] if ensemble else "model blend"
    drivers = [
        ["Stores at year end", "—" if store_at < 0 else company.show(at(store_row["cells"] if store_row else None, store_at)), *dash],
        *[[label, "—", *dash] for label in NO_SOURCE[:4]],
        {"class": "a2-me", "cells": [f"Revenue, {per_m}, {SCENARIOS[scenario].lower()} scenario", last_revenue,
                                     *[mm(at(scenario_row["cells"] if scenario_row else None, i)) for i in range(len(dash))]]},
        [f"Revenue, {per_m}, {blend}", last_revenue, *[mm(at(ensemble["cells"] if ensemble else None, i)) for i in range(len(dash))]],
        [NO_SOURCE[4], "—", *dash],
        {"class": "a2-me", "cells": [NO_SOURCE[5], "—", *dash]},
    ]
    columns = ["Driver", f"{name(actual) if actual else 'Last'} actual", *[f"{name(col)} forecast" for col in f["columns"]]]
    year_ends = next((col["end"] for col in consensus["columns"] if (col["end"] or "")[:4] == f["columns"][0]["label"]), None) \
        if period == "annual" and f["columns"] else None

    series = revenue_series(income, f)
    actuals = [s for s in series if s["actual"] is not None]
    ahead = [s for s in series if s["forecast"] is not None]
    badge = ((data.load(f"v1/md/{ticker}/header") or {}).get("badges") or {}).get("forecasting")

    def vs_label(i: int) -> str:
        if i == 0:
            return f"vs {name(actual) if actual else 'last actual'}"
        return f"vs {name(f['columns'][i - 1]) if i - 1 < len(f['columns']) else 'the year before'}"

    def revenue_card(i: int) -> dict:
        card = cards[i] if i < len(cards) else None
        return {"label": f"{name(card['column'])} revenue" if card else "Revenue", "value": company.billions(repr(company.parse_number(card["ensemble"]) * rate)).replace("$", sign)
                if card and company.parse_number(card["ensemble"]) is not None else "—",
                "delta": company.delta_of(card["vs_actual"]) if card else None, "delta_label": vs_label(i), "note": None if card else "no forecast"}

    def eps_card(i: int) -> dict:
        return {"label": f"{name(cards[i]['column'])} EPS" if i < len(cards) else "EPS", "value": "—", "note": "revenue-only forecast"}

    if not f["columns"]:
        lead = "no forecast in the data"
    elif year_ends:
        lead = f"{name(f['columns'][0])} ends {company.day(year_ends)}"
    else:
        lead = f"{'fiscal years named by the year they end' if period == 'annual' else 'quarters'}, {len(f['columns'])} ahead"
    ui.page_title("Forecasting", ui.Html(f"Coresight revenue forecast · {escape(lead)}"
                                         + (f' · <span class="dk-badge">{escape(badge)}</span>' if badge else "")), entity_name=c["name"])
    if forecast_view is None and not c["preparing"]:
        st.html('<p class="dx-note" role="alert">The Coresight forecast could not be loaded. Reload the page to try again.</p>')

    with ui.grid():
        ui.metric_strip("Coresight forecast at a glance", [
            revenue_card(0), eps_card(0), {"label": "Stores, next year end", "value": "—", "note": "not forecast yet"}, revenue_card(1), eps_card(1)])

        with ui.card("Drivers and forecast", anchor="f-drv", note="Revenue is the only driver the forecast holds; the others have no source yet",
                     action=ui.segmented_markup("Scenario", list(SCENARIOS), "scenario", "Base"),
                     download={"data": lambda: ui.csv_bytes([columns, *[r["cells"] if isinstance(r, dict) else r for r in drivers]]),
                               "file_name": f"{ticker} drivers and forecast, {scenario.lower()} case.csv", "mime": "text/csv"} if f["columns"] else None):
            ui.data_table(f"Drivers and forecast, {scenario.lower()} case", columns, drivers)

        query = {k: v for k, v in st.query_params.to_dict().items() if k != "scenario"}
        compare = []
        for card in cards[:2]:
            diff = company.delta_of(company.difference(repr(company.parse_number(card["ensemble"]) * rate) if company.parse_number(card["ensemble"]) is not None else None,
                                                     repr(company.parse_number(card["consensus"]) * rate) if company.parse_number(card["consensus"]) is not None else None, 0)) if card["consensus"] else None
            pct = company.delta_of(card["vs_consensus"])
            compare += [[f"{name(card['column'])}, Revenue, {per_m}", mm(card["ensemble"]), mm(card["consensus"]),
                         ui.Html(ui.delta_html(*diff, " ")) if diff else "—", pct[0] if pct else "—"],
                        [f"{name(card['column'])}, EPS, diluted", "—", "—", "—", "—"]]
        with ui.card("Coresight against consensus", anchor="f-cmp",
                     note=ui.Html(f'<a class="dk-link" href="{escape(ui.href("/company/estimates", **query))}">See the consensus estimates</a>')):
            ui.data_table("Coresight forecast against consensus", ["Measure", "Coresight", "Consensus", "Difference", "Difference, %"], compare)

        legend = ('<span class="dk-legend" aria-hidden="true"><span><i class="as-sw-line"></i>Actual</span>'
                  '<span><i class="as-sw-line as-sw-line--dash"></i>Coresight forecast</span></span>')
        with ui.card("Revenue, actual and forecast", anchor="f-ch", action=legend, note="Axis does not start at zero"):
            if actuals:
                ui.forecast_chart([s["label"] for s in actuals + ahead], [s["actual"] * rate for s in actuals], [s["forecast"] * rate for s in ahead],
                                  key="revenue-forecast", fmt={"tiers": [{"at": 1e6, "prefix": sign, "suffix": "T", "digits": 2, "trim": True, "scale": 1e-6},
                                                                         {"prefix": sign, "suffix": "B", "digits": 1, "trim": True, "scale": 0.001}]},
                                  label=f"{c['name']} total revenue, billions of {'dollars' if sign == '$' else sign.strip()}. Actual: "
                                        f"{', '.join(s['label'] + ' ' + company.billions(repr(s['actual'] * rate)).replace('$', sign) for s in actuals)}. Coresight forecast: "
                                        f"{', '.join(s['label'] + ' ' + company.billions(repr(s['forecast'] * rate)).replace('$', sign) for s in ahead)}.")
            else:
                st.html('<p class="dk-card__src dx-note">No revenue to chart</p>')

        models = ", ".join(m["label"] for m in f["models"])
        with ui.card("Method", anchor="f-method", fold=True, sub="How the Coresight forecast is built",
                     download={"data": lambda: ui.csv_bytes([["Model or scenario, $M", *[name(col) for col in f["columns"]]],
                                                             *[[r["label"], *r["cells"]] for r in f["models"] + f["scenarios"]]]),
                               "file_name": f"{ticker} Coresight revenue forecast.csv", "mime": "text/csv"} if f["columns"] else None):
            st.html(f'<h4 class="as-h4">Models</h4><p class="as-p">Each model is fitted to reported total revenue: {escape(models)}. '
                    f'The headline figures are the first, {escape(ensemble["label"] if ensemble else "the blend")}.</p>'
                    f'<h4 class="as-h4">Scenarios</h4><p class="as-p">{escape(", ".join(s["label"] for s in f["scenarios"]))} paths give the range '
                    f'around the central case. Base on this page is {SCENARIOS["Base"]}, Upside {SCENARIOS["Upside"]}, Downside {SCENARIOS["Downside"]}.</p>')

    last_actual_note = m[0] if f["columns"] and (m := re.search(r"Last actual: [^|]*", f["title"])) else ""
    ui.sources([
        ("Drivers and forecast", f"Revenue by scenario and the {blend}, {sign.strip()} millions to the nearest million · stores at the last fiscal year end "
                                 "from the 10-K store count · other drivers not in the data"),
        ("Coresight against consensus", f"Consensus is the mean of analyst estimates for the same fiscal {'year' if period == 'annual' else 'quarter'} "
                                        "· difference worked out from the two figures shown"),
        ("Revenue, actual and forecast", f"Billions of {'dollars' if sign == '$' else sign.strip()} · total revenue from the income statement, then the {blend}"),
        ("Method", f"Coresight Research revenue models: {models or 'none in the data'}"),
    ], source=f"Source: Coresight Research revenue models{' · ' + last_actual_note if f['columns'] else ''} · consensus from Alpha Vantage "
              "· company filings for reported revenue", next_release="Updated after each earnings report")
