"""/company/additional: Additional data (BIP-NextJs web/src/company/additional/Additional.tsx). Operating metrics from the
ratings view (the 10-K store count and, for some companies, credit ratings); every other metric of the design is "—"."""
import re

import streamlit as st

from bip import company, data, ui

MISSING = [
    ("Sales drivers", ["Comparable sales change", "Stores comparable sales", "Digital comparable sales", "Traffic change", "Average ticket change"]),
    ("Channels", ["Digitally originated share of sales", "Same-day services share of digital sales"]),
    ("People", ["Team members, year end"]),
]

c = company.frame()
if c:
    if not data.FILES:
        from bip import build_company
        build_company.sec_on_open(c["ticker"])        # only this page starts the live SEC (+ sqft) lookup
    view, excel = company.shown_view(c, "ratings")
    t = company.table(view)
    store_rows = next((s["rows"] for s in t["sections"] if s["name"].startswith("Store Count")), [])
    stores = next((r for r in store_rows if r["label"] != "YoY Change"), None)
    yoy = next((r for r in store_rows if r["label"] == "YoY Change"), None)
    ratings = next((s["rows"] for s in t["sections"] if s["name"] == "Credit Ratings"), [])
    columns = t["columns"]
    last, blank = len(columns) - 1, ["—"] * len(columns)
    change = company.difference(stores["cells"][last], stores["cells"][last - 1], 0) if stores and last > 0 else None
    fiscal = company.year_end(c["ticker"])

    ui.page_title("Additional data", "Operating metrics · company-reported, outside the three statements · "
                  + (f"fiscal years end {fiscal}" if fiscal else "by fiscal year")
                  + (" (annual only, from the 10-K)" if c["period"] == "quarterly" else ""), entity_name=c["name"])
    if view is None and not c["preparing"]:
        st.html('<p class="dx-note" role="alert">The operating metrics could not be loaded. Reload the page to try again.</p>')

    with ui.grid():
        ui.metric_strip(f"Operating metrics, {columns[last]['label'] if columns else 'latest fiscal year'}", [
            {"label": "Stores", "value": company.show(stores["cells"][last]) if stores else "—", "delta": company.delta_of(change),
             "delta_label": f"vs {company.show(stores['cells'][last - 1])} in {columns[last - 1]['label']}" if stores and last > 0 else "",
             "note": None if stores else "no store count in the 10-K data" if view else " "},
            {"label": "Comparable sales", "value": "—", "note": "not in the data yet"},
            {"label": "Digital share", "value": "—", "note": "not in the data yet"},
            {"label": "Average ticket", "value": "—", "note": "not in the data yet"},
            {"label": "Team members", "value": "—", "note": "not in the data yet"},
        ])

        rows = [
            {"group": "Stores and space"},
            ["Stores at fiscal year end", *([company.show(x) for x in stores["cells"]] if stores else blank)],
            ["Change on prior year", *([re.sub(r"^-", "−", company.show(x)) for x in yoy["cells"]] if yoy else blank)],
            ["Gross square feet, millions", *blank],
            ["Average store size, sq ft", *blank],
        ]
        for group, labels in MISSING:
            rows += [{"group": group}, *[[label, *blank] for label in labels]]
        with ui.card("Operating metrics by fiscal year", anchor="a-tab", download=excel):
            ui.data_table("Operating metrics by fiscal year", ["Metric", *[col["label"] for col in columns]], rows)

        with ui.card("Comparable sales: traffic and average ticket", anchor="a-ch"):
            st.html('<p class="dk-card__src dx-note">Comparable sales, traffic and average ticket are not in the data yet</p>')

        if ratings:
            with ui.card("Credit ratings", anchor="a-rat"):
                ui.data_table("Credit ratings", ["Agency", *[col["label"] for col in columns]],
                              [[f"{re.sub(r' Rating$', '', r['after'])} outlook" if r["label"] == "Outlook" else r["label"],
                                *[company.show(x) for x in r["cells"]]] for r in ratings])

    source = t["title"] or "Ratings and store data"
    company.sources(c, [
        ("Operating metrics by fiscal year", f"{source} · {(view or {}).get('excel', {}).get('name', '')} · stores at each fiscal year end as the 10-K "
         "gives them; change on the prior year as the data has it · square feet, store size, comparable sales and their split, digital share, "
         "same-day share and team members not in the data yet"),
        ("Comparable sales: traffic and average ticket", "Not in the data yet"),
        *([("Credit ratings", f"{source} · each agency’s rating and outlook at the fiscal year end")] if ratings else []),
    ])
