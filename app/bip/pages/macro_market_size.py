"""/macro/market-size: Market size forecasting (BIP-NextJs web/src/macro/market/MarketSize.tsx, design data/bip-market.html).

Annual US retail and food services sales, actual (Census Monthly Retail Trade, sums of 12 months), the sector table and
the growth figures. No Coresight forecast is in the data, so the chart draws the actual only.
"""
from html import escape

import streamlit as st

from bip import data, ui
from bip.macro_format import fixed, grouped, js_text, month_name, release_time, signed


def trillions(value: float) -> str:
    return f"${fixed(value / 1000, 2)}T"


def head(year: dict) -> str:
    return f"{year['year']} to date" if year["ytd"] else str(year["year"])


market = data.load("v1/macro/market-size")
calendar = data.load("v1/macro/calendar.key") or {}
next_release = next((r for r in calendar.get("upcoming", []) if r["key"] == "retail-sales"), None)
years = market["years"] if market else []
full = [y for y in years if not y["ytd"]]
latest, ytd = (full[-1] if full else None), next((y for y in years if y["ytd"]), None)
span = market and market["cagr_span"]
through = market and month_name(market["actual_through"])
ytd_note = ytd and market and f"{trillions(ytd['total'])} to date, January to {through.split(' ')[0]}"
axis_note = ""
if full:
    axis_note = f"Axis starts at ${int(min(y['total'] for y in full) // 1000)}T" + \
        (f" · {ytd['year']} is not drawn: only {ytd['months']} months are in ({ytd_note})" if ytd else "")
growth_head = f"Growth{f', {span[0]} to {span[1]}' if span else ''}"

def sectors_csv() -> bytes:
    return ui.csv_bytes([["Sector", *[f"{head(y)}, $B" for y in years], f"{growth_head}, %"]]
                        + [[s["label"], *[js_text(y["sectors"][s["key"]]) for y in years], js_text(s["cagr_pct"])] for s in market["sectors"]]
                        + [["Retail and food services, total", *[js_text(y["total"]) for y in years], js_text(market["total_cagr_pct"])]])



def years_csv() -> bytes:
    return ui.csv_bytes([["Year", "Months", "Retail and food services, $B", "On the year before, %", "Kind"]]
                        + [[js_text(v) for v in (y["year"], y["months"], y["total"], y["total_yoy_pct"])] + ["actual, year to date" if y["ytd"] else "actual"]
                           for y in years])



ui.page_title("Market size forecasting",
              f"US retail sales · annual · actual {full[0]['year'] if full else span[0]} to {span[1]}" if span else "US retail sales · annual",
              entity_name="United States")
with ui.grid():
    if not market:
        st.html(data.PREPARING_NOTE if data.preparing() else '<p class="a2-prose" role="alert">The market size could not be loaded: no published file</p>')

    yoy = latest and latest["total_yoy_pct"]
    ui.metric_strip("Headline numbers", [
        {"label": f"{latest['year'] if latest else ''} market size".strip(), "value": latest and trillions(latest["total"]),
         "delta": (signed(yoy), "down" if yoy < 0 else "up") if yoy is not None else None,
         "delta_label": f"vs {latest['year'] - 1}" if latest else "", "note": "actual, retail and food services"},
        {"label": f"{ytd['year'] if ytd else ''} estimate".strip(), "value": "—", "note": ytd_note or "no Coresight estimate in the data"},
        {"label": "Forecast", "value": "—", "note": "no Coresight forecast in the data yet"},
        {"label": "Annual growth", "value": f"{fixed(market['total_cagr_pct'], 1)}%" if market and market["total_cagr_pct"] is not None else "—",
         "note": f"compound rate, {span[0]} to {span[1]}" if span else "compound rate, actual"},
        {"label": "Actual through", "value": market and month_name(market["actual_through"], "short-year"), "note": "Census Monthly Retail Trade"},
    ])

    with ui.card("US retail market size, actual", key="bipcard-market", note=axis_note or " ",
                 action='<span class="dk-legend" aria-hidden="true"><span><i class="as-sw-line"></i>Actual</span></span>'):
        if full:
            ui.forecast_chart([str(y["year"]) for y in full], [y["total"] for y in full], [], key="market-chart",
                              fmt={"prefix": "$", "suffix": "T", "digits": 2, "scale": 0.001, "trim": True},
                              label="US retail and food services market size by year, trillions of dollars. Actual: "
                                    + ", ".join(f"{y['year']} {trillions(y['total'])}" for y in full) + ". No Coresight forecast is in the data.")
        else:
            st.html('<div class="bip-ch"><svg class="a2-mk" height="360" style="height:360px" aria-hidden="true"></svg></div>')

    with ui.card("Market size by sector", key="bipcard-sectors", note=f"Growth is the compound annual rate, {span[0]} to {span[1]}" if span else " ",
                 download={"data": sectors_csv, "file_name": "market-size-by-sector.csv", "mime": "text/csv"} if market else None):
        rows = [[s["label"], *[grouped(y["sectors"][s["key"]]) for y in years], signed(s["cagr_pct"])] for s in market["sectors"]] + \
            [{"cells": ["Retail and food services, total", *[grouped(y["total"]) for y in years], signed(market["total_cagr_pct"])], "class": "a2-me"}] \
            if market else [[" "]] * 13
        ui.data_table("Market size by sector", ["Sector", *[f"{head(y)}, $B" for y in years], growth_head], rows)

    with ui.card("Method", key="bipcard-method", sub="How the figures are built", fold=True,
                 download={"data": years_csv, "file_name": "market-size.csv", "mime": "text/csv"} if market else None):
        st.html('<h4 class="as-h4">Actual</h4><p class="as-p">Each year is the sum of the twelve monthly not-adjusted sales in the Census Monthly '
                'Retail Trade Survey, for retail and food services and for each sector. Other retail is the total less the eleven sectors shown, '
                'so the sectors add to the total in every column. The current year is to date.</p>'
                '<h4 class="as-h4">Forecast</h4><p class="as-p">No Coresight forecast, low case or high case is stored in the data yet, so none is '
                f'shown. The <a class="dk-link" href="{escape(ui.href("/market-size-forecasting"))}">Market size forecasting tool</a> runs the '
                'forecasting models on a series you upload.</p>')

if market:
    ui.sources([("US retail market size, actual", f"Trillions of dollars{f' · {axis_note[0].lower()}{axis_note[1:]}' if axis_note else ''}"),
                ("Market size by sector", "Billions of dollars · the sectors add to the total in every column · growth is the compound annual rate"),
                ("Method", f"Source: {market['source']}")],
               source=f"Source: {market['source']} · actual through {through}",
               next_release=f"Next update: after the {release_time(next_release['date'])} release" if next_release else "")
