"""/logs (admins, as in Next.js): the app's own Logs page (app/pages/logs.py) in the BIP shell."""
import streamlit as st

from bip import legacy, ui

ui.page_title("Logs")
if legacy.admins_only():
    from utils.server_logger import get_log_content
    # the builder's lines drown in the log view's last 500 lines (its page code logs hundreds a company): newest 20 here
    built = [f"{line[:24]}  {line[line.index('BIP_COMPANY_'):]}"
             for line in get_log_content(max_lines=200_000, max_bytes=5_000_000).splitlines() if "BIP_COMPANY_" in line]
    st.html('<p class="bip-logs__head">Data builder: the last companies built (BIP_COMPANY_BUILD / BIP_COMPANY_PASS)</p>'
            '<style>.bip-logs__head { font-size: var(--cs-type-size-2); font-weight: 600; color: var(--cs-color-text-primary); }</style>')
    st.code("\n".join(built[-20:][::-1]) or "(no company built yet)", language=None)
    legacy.run("logs")
st.html("""<style>
/* the page's tab CSS (written for an older Streamlit) lays the panel beside the tab list; the list stays on top */
.st-key-bip-legacy-logs [data-testid="stTabs"] > div:first-child { display: block !important; }
</style>""")
