"""/: BIP Home (BIP-NextJs web/app/page.tsx): look up a company or sector, recent visits, saved views and watch lists,
this week's releases, the three levels and "Show me around". Drawn in the browser by static/home.js; saved views and
recent visits are the browser's own, as in Next.js."""
import streamlit as st

from bip import data, ui

calendar = data.load("v1/macro/calendar.key")
email = st.session_state.get("auth_data", {}).get("user_email", "")
ui.HOME(key="bip_home", data={
    "companies": len(data.companies()),
    "sectors": [{"name": s["name"], "companies": s["companies"]} for s in data.sectors()],
    "watchlists": data.watchlists(email),
    "releases": None if calendar is None else calendar["recent"] + calendar["upcoming"],
})
