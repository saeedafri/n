"""/company/profile (Profile.tsx): company at a glance, business description, revenue share by segment (latest fiscal
year), executive compensation, then Sources and notes. Headquarters and employees are not in any view: "—"."""
from html import escape

import streamlit as st

from bip import company, ui


def segment_shares(lines: list[dict]) -> list[dict]:
    """Revenue rows of the latest fiscal year, largest share first; a subtotal (a row equal to the excess of the rows'
    sum over Total, e.g. TGT "Merchandise sales") is dropped so the shares add up to the total."""
    total = next((x for x in lines if x["total"]), None)
    rest = [x for x in lines if not x["total"] and x["share"]]
    value = lambda x: company.parse_number(x["cells"][-1] if x["cells"] else None) or 0
    excess = sum(value(x) for x in rest) - (value(total) if total else 0)
    # ponytail: removes one subtotal level; nested subtotals would need the filing's hierarchy
    return sorted((x for x in rest if abs(value(x) - excess) > 0.5), key=value, reverse=True)


# an empty pay cell stays empty, as Next.js's DataTable draws it (ui.data_table writes "—" for "")
BLANK = ui.Html("<span></span>")

# the two half cards share the row's height, as in the Next.js grid
SIDE_BY_SIDE = """<style>
[data-testid="stHorizontalBlock"]:has(.st-key-bipcard-p-biz) > [data-testid="stColumn"] > [data-testid="stVerticalBlock"],
[data-testid="stHorizontalBlock"]:has(.st-key-bipcard-p-biz) > [data-testid="stColumn"] > [data-testid="stVerticalBlock"] > [class*="st-key-bipcard-p-"] { height: 100%; }
</style>"""

c = company.frame()
if c:
    t = c["ticker"]
    profile = company.view(t, "company_profile")
    facts = company.profile_facts(profile)
    f = company.figures(profile)
    _, excel = company.shown_view(c, "company_profile")
    income = company.table(company.view(t, "income_statement", "annual"))
    last_year = company.day(income["columns"][-1]["end"] if income["columns"] else None)
    fiscal = company.year_end(t)
    ratings = company.table(company.view(t, "ratings"))
    stores = next((r for r in ratings["rows"] if not r["header"] and r["section"].startswith("Store Count") and r["label"] in ("Stores", "Total")), None)
    store_end = company.day(ratings["columns"][-1]["end"] if ratings["columns"] else None)
    segment_table = company.table(company.view(t, "segment_data", "annual"))
    segments = segment_shares(company.segment_revenue(segment_table))
    segment_year = company.day(segment_table["columns"][-1]["end"] if segment_table["columns"] else None)
    seen, people = set(), []
    for e in facts["executives"]:
        key = (e.get("name"), e.get("position"), e.get("year"))
        if key not in seen:
            seen.add(key)
            people.append(e)

    glance = [
        ("Ticker and exchange", t, f["exchange"]),
        ("Sector", c["title"]["sector"] or None, None),
        ("Market cap", company.in_currency(f["market_cap"], c["currency"]), company.in_currency(f["close_note"], c["currency"])),
        ("Revenue, TTM", company.in_currency(f["revenue_ttm"], c["currency"]), f["latest_quarter"] and f"Through {f['latest_quarter']}"),
        ("EPS, diluted, TTM", company.in_currency(f["eps_ttm"], c["currency"]), None),
        ("P/E", f["pe"], f["as_of_short"] and f"At the {f['as_of_short']} close"),
        ("Shares outstanding", f["shares_out"], None),
        ("52-week range", company.in_currency(f["range52"], c["currency"]), f["dividend_yield"] and f"Dividend yield {f['dividend_yield']}"),
        ("Fiscal year end", fiscal[0].upper() + fiscal[1:] if fiscal else f["fiscal_year_end"], last_year and f"Last fiscal year ended {last_year}"),
        ("Headquarters", None, None),
        ("Employees", None, None),
        ("Stores", stores["cells"][-1] if stores else None, stores and store_end and f"At fiscal year end, {store_end}"),
    ]

    ui.page_title("Profile", company.year_end_note(t) or "", c["name"])
    if c["loaded"]:
        with ui.grid():
            with ui.card("Company at a glance", key="bipcard-p-id", anchor="p-id"):
                st.html('<dl class="a2-id">' + "".join(
                    f'<div class="a2-id__c"><dt>{escape(label)}</dt><dd><b>{escape(value) if value and value != "-" else "—"}</b>'
                    f'{f"<span>{escape(sub)}</span>" if sub else ""}</dd></div>' for label, value, sub in glance) + "</dl>")
            st.html(SIDE_BY_SIDE)
            left, right = st.columns(2)
            with left, ui.card("Business description", key="bipcard-p-biz", anchor="p-biz"):
                st.html(f'<p class="a2-prose">{escape(facts["description"]) or "—"}</p>')
            open_segments = (f'<a class="dk-link as-open" href="{escape(ui.href("/company/segments", **st.query_params.to_dict()))}">'
                             f'Open Segments{ui.icon("next")}</a>')
            with right, ui.card("Segments", key="bipcard-p-seg", anchor="p-seg", action=open_segments):
                if segments:
                    ui.data_table("Segments, share of revenue", ["Category", "Share of revenue"], [[s["label"], s["share"]] for s in segments], key="p-seg-t")
                else:
                    st.html('<p class="a2-prose">No segment revenue in the data</p>')
            with ui.card("Executive compensation", key="bipcard-p-exec", anchor="p-exec", download=excel):
                if people:
                    ui.data_table("Executive compensation", ["Executive", "Salary", "Stock awards", "Total", "Latest fiscal year"],
                                  [[ui.Html(f'{escape(e.get("name") or "")}<span class="dk-sr">, </span> <span class="as-vs">{escape(e.get("position") or "")}</span>'),
                                    *[company.in_currency(e.get(k), c["currency"]) or BLANK for k in ("salary", "stock", "total")], e.get("year") or BLANK] for e in people], key="p-exec-t")
                else:
                    st.html('<p class="a2-prose">—</p>')
    market = f" · market data at the {f['as_of']} close" if f["as_of"] else ""
    company.sources(c, [
        ("Company at a glance", f"Company profile{market} · stores from 10-K filings · headquarters and employees are not in the data"),
        ("Business description", "Company profile"),
        ("Segments", f"Company filings{f' · fiscal year ended {segment_year}' if segment_year else ''} · share of total revenue, worked out from the filed rows"),
        ("Executive compensation", "Company proxy statements · the total includes bonus and other pay that is not shown"),
    ], lead="Company documents:", filings="10-K and 10-Q filings")
