"""/company-filings: Company filings, the app's own page (app/pages/company_filings.py) in the BIP shell."""
import streamlit as st

from bip import legacy, ui

ui.page_title("Company filings")
legacy.run("company_filings")
# the page's own title column gives way to the shell's title, so its filters take the whole row (Next.js: beside the h1)
st.html("""<style>
[data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .filings-title) > [data-testid="stColumn"]:has(.filings-title) { display: none; }
[data-testid="stHorizontalBlock"]:has(> [data-testid="stColumn"] .filings-title) > [data-testid="stColumn"] { flex: 1 1 0 !important; }
/* the filing is a light document in a frame: on paper in the dark theme too, as Next.js shows it */
[data-cs-theme="dark"] .st-key-bip-legacy-company-filings iframe.stIFrame { background: #fff; color-scheme: light; }
</style>""")

# Next.js keeps the open filing in the URL (CompanyFilings.tsx: ticker, doc_type, year, filing_unit); the page writes only
# the ticker. Marked as the page's applied link, so the page does not re-apply it over the user's next choice.
state = st.session_state
if state.get("cf_company") and not ui.query("accession"):
    link = (state.cf_company, state.get("cf_doc_type_select") or state.get("cf_doc_type", ""),
            str(state.get("cf_year_select") or ""), state.get("cf_filing_unit") or "")
    st.query_params.from_dict({k: v for k, v in zip(("ticker", "doc_type", "year", "filing_unit"), link) if v})
    state["_cf_applied_link"] = link
