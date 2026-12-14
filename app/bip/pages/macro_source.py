"""/macro/source: Source data (BIP-NextJs web/src/macro/source/SourceData.tsx, design data/bip-source.html).

The four sources, their datasets and programs, counts, coverage and release dates, and the series of one dataset with
their latest value. Source, dataset and sector ride in the URL (?dataset=census:MARTS&series=441).
"""
from html import escape

import streamlit as st

from bip import data, ui
from bip.macro_format import PREPARING, fixed, grouped, js_text, month_name, release_parts, sentence, signed
from bip.macro_series import live_answer

DEFAULT = "census:MARTS"
SHOWN = 12
FREQ_NAMES = {"M": "Monthly", "Q": "Quarterly", "A": "Annual"}
ADJ_NAMES = {"both": "Seasonally adjusted and not adjusted", "sa": "Seasonally adjusted", "nsa": "Not seasonally adjusted"}


def value_of(s: dict) -> str:
    v = s["value"]
    if v is None:
        return "—"
    return f"${grouped(v / 1000, 1)}B" if s["unit"] == "MLN$" else grouped(v, 2 if abs(v) < 100 else 1 if abs(v) < 1000 else 0)


def spark_path(line: list) -> str:
    values = [p[1] for p in line]
    lo, hi = min(values), max(values)
    return "".join(f"{'L' if i else 'M'}{fixed(i * 120 / max(1, len(values) - 1))} {fixed(30 - (v - lo) / ((hi - lo) or 1) * 28)}"
                   for i, v in enumerate(values))


def series_card(s: dict, linked: bool) -> str:
    unit = f" · {s['unit']}" if s["unit"] != "MLN$" and s["unit"] else ""
    change = "—" if s["yoy_pct"] is None else ui.delta_html(signed(s["yoy_pct"]), "down" if s["yoy_pct"] < 0 else "up", " on a year earlier")
    spark = f'<i class="a2-sd__spark" data-svg="{spark_path(s["line"])}" data-view="0 0 120 32" data-fit="none"></i>' if len(s["line"]) > 1 else ""
    body = (f'<span class="a2-sd__name">{escape(sentence(s["title"]) + unit)}</span><span class="a2-sd__val">{value_of(s)}</span>'
            f'<span class="a2-sd__chg">{change}</span>{spark}')
    if not linked:
        return f'<li><div class="a2-sd__card">{body}</div></li>'
    link = ui.href("/macro/retail-sales", category=None if s["code"] == "44X72" else s["code"])
    return f'<li><a class="a2-sd__card" href="{escape(link)}">{body}</a></li>'


dataset = ui.query("dataset", DEFAULT)
pick = ui.query("series")
census = dataset.startswith("census:")
view = f"source/{dataset.replace(':', '.')}.sa"
answer = data.load(f"v1/macro/{view}")
error = ""
if answer is None:   # no published file: BIP's own builder answers, or says why (Next.js shows the API's text)
    answer, error = live_answer(view)
sel = answer and answer["selected"]
source = next((s for s in answer["sources"] if s["key"] == sel["source"]), None) if answer else None
mine = [d for d in answer["datasets"] if d["source"] == sel["source"]] if answer else []
others = [d["name"] for d in mine if d["code"] != sel["code"]][:3] if sel else []
chosen = next((s for s in sel["series"] if s["code"] == pick), None) if sel else None
everything = "All retail" if not sel or "retail" in sel["name"].lower() else "All series"
shown = [chosen] if chosen else (sel["series"][:SHOWN] if sel else [])
last = sel and sel["last_release"] and release_parts(sel["last_release"])
upcoming = sel and sel["next_release"] and release_parts(sel["next_release"])
line = next((c["line"] for c in shown if c["line"]), None)
line_range = line and f"{month_name(line[0][0])} to {month_name(line[-1][0])}"
adjusted = "" if not shown or shown[0]["sa"] is None else " · seasonally adjusted" if shown[0]["sa"] else " · not seasonally adjusted"

ui.page_title("Source data", "The raw series behind the Macro pages"
              + (f" · {answer['totals']['sources']} sources, {answer['totals']['datasets']} datasets and programs" if answer else ""),
              entity_name="United States")


def source_url(key: str) -> str:
    first = next(d for d in answer["datasets"] if d["source"] == key)
    return ui.here(dataset=DEFAULT if key == "census" else f"{key}:{first['code']}", series=None)


# drawn with or without an answer ("—"), as Next.js
pills = ui.pill_html("Source", source["name"] if source else "—", [(s["name"], source_url(s["key"])) for s in answer["sources"]] if answer else [])
pills += ui.pill_html("Dataset", sel["name"] if sel else "—", [(d["name"], ui.here(dataset=f"{sel['source']}:{d['code']}", series=None)) for d in mine])
if census:
    pills += ui.pill_html("Sector", sentence(chosen["title"]) if chosen else everything,
                          [(everything, ui.here(series=None))] + [(sentence(s["title"]), ui.here(series=s["code"])) for s in (sel["series"] if sel else [])])
st.html(f'<div class="dk-filters as-filters" role="group" aria-label="Pick a source, a dataset and a sector">{pills}</div>')
with ui.grid():
    if not answer:
        st.html('<p class="dx-note" role="status">Preparing data…</p>' if error == PREPARING else f'<p class="a2-prose" role="alert">The source data could not be loaded: {escape(error)}</p>')

    def datasets_csv() -> bytes:
        names = {s["key"]: s["name"] for s in answer["sources"]}
        return ui.csv_bytes([["Source", "Code", "Dataset or program", "Frequency", "Series", "Observations", "First period", "Last period",
                              "Adjustment", "Last release", "Next release"]]
                            + [[js_text(v) for v in (names.get(d["source"], d["source"]), d["code"], d["name"], d["frequency"], d["series"],
                                                     d["observations"], d["first_period"], d["last_period"], d["adjustment"],
                                                     (d["last_release"] or {}).get("at"), (d["next_release"] or {}).get("at"))]
                               for d in answer["datasets"]])


    ui.metric_strip("What the source data holds", [
        {"label": "Sources", "value": answer and str(answer["totals"]["sources"]), "note": "Census, BEA, BLS and the Fed"},
        {"label": "Datasets and programs", "value": answer and grouped(answer["totals"]["datasets"]), "note": "across the four sources"},
        {"label": "Series", "value": answer and grouped(answer["totals"]["series"]), "note": "each one a time series"},
        {"label": "Observations", "value": answer and grouped(answer["totals"]["observations"]), "note": "individual data points"},
        {"label": "Next release", "value": upcoming["date"] if upcoming else "—",
         "note": upcoming["detail"] if upcoming else "no release calendar for this dataset" if answer else "—"},
    ])

    with ui.card(sel["name"] if sel else "Dataset", key="bipcard-dataset",
                 download={"data": datasets_csv, "file_name": "macro-datasets.csv", "mime": "text/csv"} if answer else None):
        if sel:
            freq = FREQ_NAMES.get(sel["frequency"] or "")
            coverage = f"{f'{freq} from' if freq else 'From'} {month_name(sel['first_period'])}" if sel["first_period"] else "—"
            reach = ADJ_NAMES[sel["adjustment"]] if sel["adjustment"] else f"to {month_name(sel['last_period'])}" if sel["last_period"] else "—"
            cells = [("Source", source["name"] if source else "", f"{len(mine)} datasets and programs"), ("Coverage", coverage, reach),
                     ("Last release", last["full"] if last else "—", (last and last["detail"]) or "no release calendar for this dataset"),
                     ("Next release", upcoming["year"] if upcoming else "—", (upcoming and upcoming["detail"]) or "not yet scheduled")]
            st.html('<dl class="a2-id">' + "".join(f'<div class="a2-id__c"><dt>{k}</dt><dd><b>{escape(b)}</b><span>{escape(s)}</span></dd></div>'
                                                   for k, b, s in cells) + "</dl>")
        if others:
            st.html(f'<p class="a2-prose">Other datasets and programs in this source include {escape(", ".join(others[:-1]))}'
                    f'{" and " if len(others) > 1 else ""}{escape(others[-1])}.</p>')

    showing = ""
    if sel:
        showing = (f'<span class="as-fold__s">Showing {len(shown)} of {grouped(sel["total"])} series'
                   f'{f" · {month_name(shown[0]["period"])}" if shown and shown[0]["period"] else ""}{adjusted}</span>')
    with ui.card("Series in this dataset", key="bipcard-series", action=showing, note=f"The line shows {line_range}" if line_range else ""):
        if sel and not shown:
            st.html('<p class="a2-prose">This dataset has no series with values to show.</p>')
        marts = bool(sel) and sel["code"] == "MARTS"
        link = (f'<p class="a2-prose">Open a series for its frequency, adjustment, date range, chart and historical table. '
                f'<a class="dk-link" href="{escape(ui.href("/macro/retail-sales"))}">Open the Retail sales series page</a></p>') if marts else ""
        st.html('<ul class="a2-sd">' + "".join(series_card(s, marts) for s in shown) + "</ul>" + link)   # one block: design.css .a2-sd + .a2-prose

if sel:
    ui.sources([("Series in this dataset", "Values as stored, unit shown per series (MLN$ shown as billions of dollars) · change on the same "
                 f"period a year earlier{f' · the line shows {line_range}' if line_range else ''}"), ("Counts", answer["note"])],
               source=f"Source: {source['name'] if source else ''}, {sel['name']}"
                      + (f" · {f'{last['period']} data ' if last['period'] else ''}released {last['full']}" if last else ""),
               next_release=f"Next: {upcoming['weekday']}{f', {upcoming['time']}' if upcoming['time'] else ''}" if upcoming else "")
