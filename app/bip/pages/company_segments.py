"""/company/segments: Segments (BIP-NextJs web/src/company/segments/Segments.tsx). Revenue by segment as stacked bars,
then every segment table of the view (TGT: merchandise categories; WMT: business segments, then United States / Non-US)
with share and change."""
import re
from html import escape

import streamlit as st

from bip import company, ui

# rows that add up other rows of the same section: never stacked with the rows they add up
SUBTOTALS = {"Total", "Merchandise sales", "Sales", "Currency"}
SLICES = 5
CHART_TITLE = "Revenue by reported segment"


def table_name(i: int) -> str:
    return "Revenue by geography" if i > 0 else "Revenue by segment"


def draw_chart(t: dict, sign: str) -> None:
    """The five largest rows of the last column and the rest of Total, in $ billions, in the columns where all five have
    a value (segment names change over the years). `sign`: "$", or the currency code and a space ("EUR ")."""
    rows = next((s["rows"] for s in t["sections"] if s["name"] == "Revenues"), [])
    total = next((r for r in rows if r["label"] == "Total"), None)
    last = len(t["columns"]) - 1
    top = sorted((r for r in rows if r["label"] not in SUBTOTALS and (company.parse_number(r["cells"][last]) or 0) > 0),
                 key=lambda r: -company.parse_number(r["cells"][last]))[:SLICES]
    cols = [i for i in range(len(t["columns"]))
            if total and not company.is_empty(total["cells"][i]) and all(not company.is_empty(r["cells"][i]) for r in top)]
    if not total or not top or not cols:
        st.html('<p class="dk-card__src dx-note">No segment revenue to chart</p>')
        return
    series = [{"name": r["label"], "values": [company.parse_number(r["cells"][i]) / 1000 for i in cols]} for r in top]
    rest = [max(0, company.parse_number(total["cells"][i]) / 1000 - sum(s["values"][k] for s in series)) for k, i in enumerate(cols)]
    if any(v >= 0.05 for v in rest):
        series.append({"name": "The rest", "values": rest})
    labels = [t["columns"][i]["label"] for i in cols]
    ui.stacked_bar_chart(labels, series, key="segments-chart", height=330, fmt={"prefix": sign, "suffix": "B", "digits": 1, "trim": True, "zero": f"{sign}0"},
                         label=f"Stacked bars of revenue by segment, {labels[0]} to {t['columns'][last]['label']}: "
                               f"{', '.join(r['label'] for r in top)}, and the rest. Total "
                               f"{', '.join(t['columns'][i]['label'] + ' ' + company.billions(total['cells'][i]).replace('$', sign) for i in cols)}. "
                               "The table below carries every figure.")


c = company.frame()
if c:
    view, excel = company.shown_view(c, "segment_data")
    tables = [company.table(view, i) for i in range(len((view or {}).get("tables", [])))]
    unit = (m[1] if tables and (m := re.search(r"(Thousands|Millions|Billions) of [A-Z]{3}", tables[0]["title"])) else "Millions").lower()
    fiscal = company.year_end(c["ticker"])
    basis = "Annual" if c["period"] == "annual" else "Quarterly"
    sign, money = ("$", "dollars") if c["currency"] == "USD" else (f"{c['currency']} ", c["currency"])

    ui.page_title("Segments", f"Fiscal year ends {fiscal}" if fiscal else "Revenue by segment as the company reports it", entity_name=c["name"])
    if view is None and not c["preparing"]:
        st.html('<p class="dx-note" role="alert">The segment figures could not be loaded. Reload the page to try again.</p>')
    with ui.grid():
        if tables:
            with ui.card(CHART_TITLE, anchor="s-ch"):
                draw_chart(tables[0], sign)
        for i, t in enumerate(tables):
            last = len(t["columns"]) - 1
            size = lambda line: company.parse_number(line["cells"][last])
            rank = lambda line: 2 if line["total"] else 3 if size(line) is None else 1 if line["label"] in SUBTOTALS else 0
            lines = sorted(company.segment_revenue(t), key=lambda line: (rank(line), -(size(line) or 0)))
            if not lines:
                continue
            gone = sum(rank(line) == 3 for line in lines)
            last_label = t["columns"][last]["label"] if t["columns"] else ""
            columns = [f"{sign.strip()} {unit}", *[col["label"] for col in t["columns"]], f"Share, {last_label}",
                       f"Change on {t['columns'][last - 1]['label'] if last > 0 else 'prior'}"]
            rows = [{"class": "a2-me" if line["total"] else "", "detail": rank(line) == 3,
                     "cells": ["Total revenue" if line["total"] else line["label"], *[re.sub(r"\.00$", "", company.show(x)) for x in line["cells"]],
                               line["share"] or "—", line["change"].replace("-", "−", 1) if line["change"] else "—"]} for line in lines]
            fold = {"show": f"Show {gone} {'row' if gone == 1 else 'rows'} with no figure for {last_label}",
                    "hide": f"Hide rows with no figure for {last_label}"}
            with ui.card(table_name(i), key=f"bipcard-s-tab-{i}", anchor=f"s-tab-{i}", fold=True, sub=f"{basis} · {unit} of {money}", download=excel):
                ui.data_table(table_name(i), columns, rows, fold=fold, key=f"seg-rows-{i}")
        if not tables and view:
            with ui.card("Revenue by segment"):
                st.html(f'<p class="dk-card__src dx-note">{escape(c["name"])} reports no segment revenue in this view</p>')
        with ui.card("Revenue by channel", anchor="s-chan", fold=True, sub=f"{basis} · sold in stores and ordered digitally"):
            st.html('<p class="dk-card__src dx-note">Revenue by channel (sold in stores, ordered digitally) is not in the data yet</p>')

    excel_name = ((view or {}).get("excel") or {}).get("name") or "segment view"
    company.sources(c, [
        (CHART_TITLE, f"Company filings, segment note · billions of {money} · the {SLICES} largest rows of the last column and the rest "
                      f"of Total, in the columns where all {SLICES} have a figure"),
        *[(table_name(i), f"Company filings, segment note · {excel_name} · names as each filing gives them; “—” where a name was not "
                          "used that year · share of the last column’s Total and change on the column before, worked out from the cells shown")
          for i in range(len(tables))],
        ("Revenue by channel", "Not in the data yet"),
    ])
