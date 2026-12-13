"""/logs (admins, as in Next.js): the app's own Logs page (app/pages/logs.py) in the BIP shell."""
import streamlit as st

from bip import legacy, ui

ui.page_title("Logs")
if legacy.admins_only():
    legacy.run("logs")
st.html("""<style>
/* the page's tab CSS (written for an older Streamlit) lays the panel beside the tab list; the list stays on top */
.st-key-bip-legacy-logs [data-testid="stTabs"] > div:first-child { display: block !important; }
</style>""")
