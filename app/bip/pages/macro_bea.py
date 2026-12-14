"""/macro/bea: BEA tables (BIP-NextJs web/src/macro/bea/BeaTables.tsx, design data/bip-bea.html).

Table chooser, the chosen NIPA table (frequency switch, every line, folded past the first 13, line and item kept in view
while periods scroll), latest and next release figures, the goods-against-services chart. Table and frequency ride in the
URL (?table=&freq=).
"""
import re
from html import escape

import streamlit as st

from bip import data, ui
from bip.macro_format import PREPARING, grouped, js_text, month_name, release_parts, sentence, signed
from bip.macro_series import live_answer, series_chart

FREQ_NAMES = {"M": "Monthly", "Q": "Quarterly", "A": "Annual"}
PER_YEAR = {"M": 12, "Q": 4, "A": 1}
DEFAULT_FREQ = {"U20405": "M", "U20404": "M", "T20305": "Q", "T20600": "M", "T20807": "M"}
SHOWN_LINES, SHOWN_PERIODS = 13, 4
STYLE = """<style>
#bea-table tr > :nth-child(1) { position: sticky; left: 0; z-index: 1; width: var(--cs-space-8); min-width: var(--cs-space-8); background: var(--pv-card); }
#bea-table tr > :nth-child(2) { position: sticky; left: var(--cs-space-8); z-index: 1; min-width: calc(var(--cs-size-overlay-sm) * .6);
  max-width: calc(var(--cs-size-overlay-sm) * .9); white-space: normal; text-wrap: pretty; background: var(--pv-card); }
#bea-table tbody tr > :nth-child(2) { padding-block: var(--cs-space-2); }
.bip-bea:not(:has(#bea-more:checked)) #bea-table tr.dx-detail { display: none; }
.bip-bea #bea-more { position: absolute; opacity: 0; width: 1px; height: 1px; }
.bip-bea .bip-fold__hide, .bip-bea:has(#bea-more:checked) .bip-fold__show { display: none; }
.bip-bea:has(#bea-more:checked) .bip-fold__hide { display: inline; }
.bip-bea:has(#bea-more:checked) .dx-more .dk-i { transform: rotate(180deg); }
.bip-bea:has(#bea-more:focus-visible) .dx-more { outline: 2px solid var(--cs-color-focus-ring, currentColor); outline-offset: 2px; }
</style>"""


def period_label(iso: str, freq: str, style: str = "short") -> str:
    """"Oct 2026" (short), "October 2026" (long), "October" (name); Q3 2026; 2025."""
    if freq == "A":
        return iso[:4]
    if freq == "Q":
        return f"Q{-(-int(iso[5:7]) // 3)} {iso[:4]}"
    return month_name(iso, {"short": "short-year", "long": "long", "name": "month"}[style])


def is_money(line: dict) -> bool:
    return line["unit"] == "USD bn"


def cell(line: dict, value) -> str:
    return grouped(value, 0 if is_money(line) else 1 if line["kind"] == "rate" else 3)


table_key = ui.query("table") or "U20405"
freq_param = ui.query("freq") if ui.query("freq") in FREQ_NAMES else ""
adj = "nsa" if ui.query("adj") == "nsa" else "sa"
view = f"bea/{table_key}.{freq_param or DEFAULT_FREQ.get(table_key, 'M')}"
answer = data.load(f"v1/macro/{view}")
error = ""
if answer is None:   # no published file: BIP's own builder answers, or says why (Next.js shows the API's text)
    answer, error = live_answer(view)
shown = answer and answer["table"]
f = shown["frequency"] if shown else "M"
lines = answer["lines"] if answer else []
top = lines[0] if lines else None
periods_all = answer["periods"] if answer else []
last = periods_all[-1] if periods_all else None
prior = periods_all[-2] if len(periods_all) > 1 else None
year_ago = len(periods_all) - 1 - PER_YEAR[f] if len(periods_all) > PER_YEAR[f] else -1
released = answer and answer["released"] and release_parts(answer["released"])
upcoming = answer and answer["next_release"] and release_parts(answer["next_release"])
periods = periods_all[-SHOWN_PERIODS:]
changes = any(l["change_prior_pct"] is not None or l["change_year_pct"] is not None for l in lines)
title = shown and f"Table {shown['number']}. {sentence(shown['title'] or '')}"


def money(value) -> str:
    if value is None or not top:
        return "—"
    return f"${grouped(value)}B" if is_money(top) else f"{grouped(value, 1)}%" if top["kind"] == "rate" else cell(top, value)


def table_csv() -> bytes:
    return ui.csv_bytes([["Line", "Item", "Unit", *[period_label(p, f) for p in periods_all],
                          f"On {period_label(prior, f, 'name') if prior else 'prior period'}, %", "On a year earlier, %"]]
                        + [[js_text(v) for v in (l["line"], l["item"], l["unit"], *l["values"], l["change_prior_pct"], l["change_year_pct"])]
                           for l in lines])


download = {"data": table_csv, "file_name": f"bea-table-{shown['number']}-{FREQ_NAMES[f].lower()}.csv", "mime": "text/csv"} if answer else None

ui.page_title("BEA tables", "National Income and Product Accounts tables for retail · monthly and quarterly", entity_name="United States",
              actions=ui.pill_html("Table", f"Table {shown['number']}", [(f"Table {t['number']}", ui.here(table=t["key"], freq=None))
                                                                          for t in answer["tables"]], "pv-pagepill") if answer else "")

headline = (answer or {}).get("headline") or {}
change_prior = headline.get("change_prior_pct")
st.html(STYLE)
with ui.grid():
    ui.metric_strip("Latest release", fig="s", metrics=[
        {"label": "Tables offered", "value": answer and str(len(answer["tables"])), "note": "selected for retail"},
        {"label": "Latest data", "value": last and period_label(last, f), "note": f"released {released['date']}" if released else "—"},
        {"label": sentence(re.sub(r"^Equals: | expenditures| \(PCE\)", "", top["item"])) if top else "Headline",
         "value": money(headline.get("value")), "delta": (signed(change_prior), "down" if change_prior < 0 else "up") if change_prior is not None else None,
         "delta_label": f"vs {period_label(prior, f, 'name')}" if prior else "", "note": "—"},
        {"label": "On a year earlier", "value": signed(headline.get("change_year_pct")),
         "note": f"{period_label(periods_all[year_ago], f, 'long')}, {money(top['values'][year_ago])}" if answer and year_ago >= 0 else "—"},
        {"label": "Next release", "value": upcoming["date"] if upcoming else "—", "note": (upcoming and upcoming["detail"]) or ("not yet scheduled" if answer else "—")},
    ])

    with ui.card("Choose a table", key="bipcard-pick"):
        options = "".join(
            f'<li><button class="a2-bea-opt" type="button" data-href="{escape(ui.here(table=t["key"], freq=None))}"'
            f'{" aria-current=true" if shown and t["key"] == shown["key"] else ""}><span class="a2-bea-opt__n">Table {t["number"]} · '
            f'{FREQ_NAMES[t["frequency"]]}</span><span class="a2-bea-opt__t">{escape(sentence(t["title"] or ""))}</span></button></li>'
            for t in (answer or {}).get("tables", []))
        st.html(f'<ul class="a2-bea-pick">{options}</ul>')

    frequency = ""
    if top and top["kind"] != "rate":
        frequency = ui.segmented_html("Frequency", [(name, ui.here(freq=key)) for key, name in FREQ_NAMES.items()], FREQ_NAMES[f])
    with ui.card(title or "Table", key="bipcard-c-tab", anchor="c-tab", action=frequency, download=download,
                 note="NIPA tables are seasonally adjusted only, so the Adjustment filter does not apply" if adj == "nsa" else ""):
        if not answer:
            st.html('<p class="dx-note" role="status">Preparing data…</p>' if error == PREPARING else f'<p class="a2-prose" role="alert">This table could not be loaded: {escape(error)}</p>')
        elif top:
            head = ('<th scope="col" class="num a2-rankh">Line</th><th scope="col">Item</th>'
                    + "".join(f'<th scope="col" class="num">{period_label(p, f)}</th>' for p in periods)
                    + (f'<th scope="col" class="num">On {period_label(prior, f, "name") if prior else "prior period"}</th>'
                       '<th scope="col" class="num">On a year earlier</th>' if changes else ""))
            body = "".join(
                f'<tr class="{" ".join(c for c in ("a2-bea-l0 a2-me" if i == 0 else "", "dx-detail" if i >= SHOWN_LINES else "") if c)}">'
                f'<td class="num">{l["line"]}</td><th scope="row">{escape(l["item"])}</th>'
                + "".join(f'<td class="num">{cell(l, v)}</td>' for v in l["values"][-SHOWN_PERIODS:])
                + (f'<td class="num">{signed(l["change_prior_pct"])}</td><td class="num">{signed(l["change_year_pct"])}</td>' if changes else "")
                + "</tr>" for i, l in enumerate(lines))
            more = ""
            if len(lines) > SHOWN_LINES:
                more = (f'<input type="checkbox" id="bea-more" aria-controls="bea-table"><label class="dx-more" for="bea-more">'
                        f'<span class="bip-fold__show">Show {len(lines) - SHOWN_LINES} more lines</span><span class="bip-fold__hide">Hide detail lines</span>'
                        f'{ui.icon("down")}</label>')
            st.html(f'<div class="bip-bea"><div class="dk-tablewrap" role="region" aria-label="{escape(title)}, scrolls sideways" tabindex="0">'
                    f'<table class="dk-rows as-table" id="bea-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>{more}</div>')

    mix = answer and f == "M" and answer["goods_services"]
    if mix:
        series_chart({"title": "Goods against services spending, year over year", "unit": "%", "legend": ["Goods", "Services"],
                      "dates": mix["dates"], "a": mix["goods"], "b": mix["services"]})

    coverage = ""
    if answer and periods:
        coverage = (f"Showing {len(periods)} of {len(periods_all)} {({'M': 'months', 'Q': 'quarters', 'A': 'years'})[f]} loaded, "
                    f"{period_label(periods[0], f)} to {period_label(last, f)} · {len(lines)} lines")
    with ui.card("About these tables", key="bipcard-about", fold=True, sub=f"{len(answer['tables']) if answer else 5} NIPA tables chosen for retail · monthly unless noted",
                 download=download, note=coverage or " "):
        note = escape(answer["note"]) if answer else ("Billions of dollars at seasonally adjusted annual rates where the line is money; "
                                                      "price-index and percent tables are as published.")
        st.html('<h4 class="as-h4">What is here</h4><p class="as-p">The tables come from the National Income and Product Accounts. Every line of the '
                'chosen table is shown, in BEA&apos;s line order. Table 2.6 carries the same personal income components as the Personal income page. '
                'Quarterly tables update with each GDP estimate.</p>'
                f'<h4 class="as-h4">Units</h4><p class="as-p">{note} The changes are BEA&apos;s own, on the prior period and on the same period a year earlier.</p>'
                '<h4 class="as-h4">Download</h4><p class="as-p">The download carries every line of the selected table for every period loaded here '
                '(13 months, 5 quarters or 5 years), with BEA&apos;s two changes.</p>')

if answer and top:
    ui.sources([(title, f"{'Billions of dollars at seasonally adjusted annual rates' if is_money(top) else top['unit']} · {len(lines)} lines in BEA's order"),
                ("About these tables", f"Source: {answer['source']}")],
               source=f"Source: {answer['source']} · {period_label(last, f, 'name') if last else ''} data",
               next_release=f"Next: {upcoming['weekday']}{f', {upcoming['time']}' if upcoming['time'] else ''}" if upcoming else "")
