"""/earnings-calls: the Earnings calls page (app/pages/earnings_calls.py, every feature) inside the shell, as Next.js
EarningsCalls.tsx."""
import streamlit as st

from bip import data, tools, ui

# Next.js opens ?ticker=&year=&quarter= as that transcript and writes the choices back (EarningsCalls.tsx replaceState).
# The page itself reads year/quarter only with ?highlight= or ?from=calendar: a new link without either goes through
# its calendar path (latest year/quarter when one is missing), and after the run the choices are written back. Calendar
# links (?from=calendar) take the same path, so a View Transcript for an older quarter opens that quarter. A link with
# ?highlight= in a new session also needs the ticker marked seen, else the page resets its year and quarter to the latest.
state = st.session_state
# ?clear_cache=1 empties st.cache_data for every session on the server: admins only (PARITY finding 10)
if ui.query("clear_cache") and not data.is_admin((state.get("auth_data") or {}).get("user_email", "")):
    st.query_params.pop("clear_cache")
link = tuple(ui.query(k) for k in ("ticker", "year", "quarter", "highlight"))
if link != state.get("ec-link"):
    state["ec-link"] = link
    if link[0] and link[1] and not ui.query("pdf_page"):
        state._ec_last_url_ticker = link[0]   # else the page resets a new ticker's year and quarter to its latest
        if link[3]:
            state._ec_quarter_user_set = True   # a ?highlight= link sets year and quarter itself
        else:
            st.query_params["from"] = "calendar"

ui.page_title("Earnings calls", "Search and read company earnings call transcripts")
tools.run("earnings_calls")

shown = {"ticker": state.get("ec_company", ""), "year": str(state.get("ec_year", "")), "quarter": state.get("ec_quarter", ""),
         "highlight": state.get("ec_search", "")}
if "ec_company" in state and not ui.query("pdf_page"):
    shown = {k: v for k, v in shown.items() if v}
    if shown != {k: ui.query(k) for k in ("ticker", "year", "quarter", "highlight") if ui.query(k)} or ui.query("from"):
        st.query_params.from_dict(shown)
        state["ec-link"] = tuple(shown.get(k, "") for k in ("ticker", "year", "quarter", "highlight"))
        # our own ?highlight= URL, not a new link: else the page applies its year and quarter over the next choice
        state._ec_nav_id = "nav_{}_{}_{}_{}_".format(*state["ec-link"])
