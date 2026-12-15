"""/company/financials (Financials.tsx): page title with links to the company's other pages (Key stats … Ratios are in
the sidebar under Financials), the key stats figures, one foldable card per
statement (Income statement, Balance sheet, Cash flow, Ratios) with the view's own Excel download, then Sources and notes.
Every cell is the view's; free cash flow is the one derived row."""
import streamlit as st

from bip import company, ui

OTHER_PAGES = [(label, page) for label, page, part in ui.COMPANY_PAGES if not part and page not in ("profile", "financials")]
INCOME_PICKS = [("Total revenue", "Total Revenue", None), ("Cost of sales", "Cost Of Goods Sold", None), ("Gross margin", "Gross Profit", None),
                ("SG&A expenses", "Selling General & Admin Exp.", None), ("Operating income", "Operating Income", None),
                ("Net earnings", "Net Income", None), ("EPS, diluted", "Diluted EPS Excl. Extra Items", "key_stats")]
BALANCE_PICKS = [("Total assets", "Total Assets", None), ("Total liabilities", "Total Liabilities", None),
                 ("Shareholders' equity", "Total Shareholder Equity", None)]
CASH_PICKS = [("Operating cash flow", "Operating Cash Flow", None), ("Capital expenditure", "Capital Expenditures", None)]
RATIO_PICKS = [("Gross margin", "Gross Margin %", None), ("EBIT margin", "EBIT Margin %", None), ("Return on equity", "ROE %", None)]


def free_cash_flow(s: dict) -> dict:
    """Operating cash flow less capital expenditure (the data has no free cash flow row)."""
    op = next((r for r in s["rows"] if r["label"] == "Operating cash flow"), {"cells": []})
    cap = next((r for r in s["rows"] if r["label"] == "Capital expenditure"), {"cells": []})
    cells = []
    for i in range(len(s["columns"])):
        a = company.parse_number(op["cells"][i] if i < len(op["cells"]) else None)
        b = company.parse_number(cap["cells"][i] if i < len(cap["cells"]) else None)
        cells.append("-" if a is None or b is None else company.fmt(a - b))
    return {"label": "Free cash flow", "cells": cells}


def statement_card(c, anchor, title, shown, picks, views=None, derive=None, note="", open_=False):
    v, excel = shown
    s = company.statement(v, picks, views)
    rows = s["rows"] + ([derive(s)] if derive else [])
    controls = (v or {}).get("controls", {})
    units = (controls.get("units_select") or {}).get("value")
    units = units and units.split(" (")[0].lower()
    unit_label = f"{(controls.get('currency_to_unified') or {}).get('value') or ''} {units}".strip() if units else ""
    sub = " · ".join(x for x in ("Annual" if c["period"] == "annual" else "Quarterly", unit_label) if x)

    with ui.card(title, key=f"bipcard-{anchor}", sub=sub, note=note, download=excel, anchor=anchor, fold=True, open=open_):
        if not s["columns"]:
            st.html(f'<p class="dx-note">{"No " + title.lower() + " in the data" if c["loaded"] else "—" if c["preparing"] else "Could not be loaded"}</p>')
            return
        lines = [[r["label"], *map(company.tidy, r["cells"])] for r in rows + s["more"]]
        fold = {"after": len(rows), "show": f"Show all {len(rows) + len(s['more'])} rows", "hide": "Show fewer rows"} if s["more"] else None
        ui.data_table(title, [unit_label or "Ratio", *(col["label"] for col in s["columns"])], lines, fold=fold, key=f"{anchor}-t")


c = company.frame()
if c:
    f = company.figures(company.view(c["ticker"], "company_profile"))
    income, key_stats = company.shown_view(c, "income_statement"), company.shown_view(c, "key_stats")
    filters = {k: ui.query(k) for k in ui.FILTER_KEYS}
    ui.page_title("Financials", company.year_end_note(c["ticker"]) or "", c["name"], jump_label=f"{c['name']} pages",
                  jump=[(label, ui.href(f"/company/{page}", t=c["ticker"], **filters)) for label, page in OTHER_PAGES])
    if c["loaded"]:
        with ui.grid():
            ui.metric_strip("Key stats", [
                {"label": "Market cap", "value": company.in_currency(f["market_cap"], c["currency"]), "note": company.in_currency(f["close_note"], c["currency"])},
                {"label": "Revenue, TTM", "value": company.in_currency(f["revenue_ttm"], c["currency"]), "note": f["latest_quarter"] and f"Through {f['latest_quarter']}"},
                {"label": "Operating margin, TTM", "value": None, "note": "Not in the data"},
                {"label": "EPS, diluted, TTM", "value": company.in_currency(f["eps_ttm"], c["currency"]), "note": f["pe"] and f"P/E {f['pe']}"},
                {"label": "52-week range", "value": company.in_currency(f["range52"], c["currency"]), "note": f["dividend_yield"] and f"dividend yield {f['dividend_yield']}"},
            ], strip_id="f-key")
            statement_card(c, "f-is", "Income statement", income, INCOME_PICKS, {f"key_stats.{c['period']}": key_stats[0]}, open_=True)
            statement_card(c, "f-bs", "Balance sheet", company.shown_view(c, "balance_sheet"), BALANCE_PICKS)
            statement_card(c, "f-cf", "Cash flow", company.shown_view(c, "cash_flow"), CASH_PICKS, derive=free_cash_flow,
                           note="Free cash flow is operating cash flow less capital expenditure, worked out from the two rows above")
            statement_card(c, "f-ra", "Ratios", company.shown_view(c, "ratios"), RATIO_PICKS,
                           note="EBIT margin stands in for operating margin: the ratios hold EBIT, not operating income")
    header = (income[0] or {}).get("tables") or [{"rows": [[""]]}]
    last_end = company.day(header[0]["rows"][0][-1])
    as_of = f" at the {f['as_of']} close" if f["as_of"] else ""
    ttm = f" · TTM through {f['latest_quarter']}" if f["latest_quarter"] else ""
    company.sources(c, [
        ("Key stats", f"Company profile market data{as_of}{ttm}"),
        ("Income statement", f"Company filings{f' · latest period ended {last_end}' if last_end else ''} · EPS from Key stats"),
        ("Balance sheet", "Company filings"),
        ("Cash flow", "Company filings · free cash flow worked out from the filed rows"),
        ("Ratios", "Calculated from company filings"),
    ])
