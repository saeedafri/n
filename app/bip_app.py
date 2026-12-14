"""BIP redesign in Streamlit: the second entry beside main.py (docs/BIP-STREAMLIT.md).

One st.Page per Next.js route (BIP-NextJs/web/app/**/page.tsx minus design-preview); Streamlit url paths are one
segment, so /macro/retail-sales is macro-retail-sales. The shell (rail, sidebar, entity header) is drawn before the page
and the footer after it; links anywhere on the page navigate inside this session (bip/ui.py).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from core import app_startup

app_startup.prepare_process(Path(__file__).parent)   # main.py's process setup: no bytecode, __pycache__ cleanup, boot overlay

from dotenv import load_dotenv

load_dotenv()

import pymysql.cursors  # noqa: F401  imported here, once: two boot threads importing it at once broke the import
import streamlit as st

st.set_page_config(   # no page_title: it would replace every st.Page's title
    page_icon="https://coresight.com/wp-content/uploads/2019/03/cropped-CoreSightTransparent_Logo_favico-32x32.png",
    layout="wide",
    initial_sidebar_state="collapsed",
)
app_startup.setup_ssl()

from bip import store, ui
store.open_connections()   # once per process, in the background: the first page's DB connections
from core import auth_manager
from core.auth_manager import get_auth_manager, require_auth

auth_manager.HOME_PAGE, auth_manager.HOME_PATH = ui.page_file("/"), "/"   # sign-in lands on BIP's home, not main.py's

pages = [st.Page(ui.page_file(route), title=" · ".join(x for x in (title, "BIP", "Coresight Research") if x), url_path=ui.url_path(route) or "index",
                 default=route == "/") for route, title in ui.ROUTES]
bridge = st.Page("pages/logout_bridge.py", title="Signing out", url_path="logout_bridge")   # main.py's sign-out, unchanged
login = st.Page("pages/login.py", title="Sign in · BIP · Coresight Research", url_path="login")   # main.py's sign-in, unchanged
current = st.navigation([*pages, bridge, login], position="hidden")
# the identity provider returns to "/" (OIDC_REDIRECT_URI): hand its answer to the sign-in page, query params kept
if current.url_path != login.url_path and {"code", "error", "oidc_handoff", "oidc_post_logout"} & set(st.query_params):
    st.switch_page(login, query_params=st.query_params.to_dict())
if current.url_path in (bridge.url_path, login.url_path):
    current.run()
    st.stop()
if st.query_params.get("action") == "logout":   # the rail's Log out, as main.py routes ?action=logout
    from core.auth_manager import stash_logout_context
    stash_logout_context(st.session_state.get("auth_data"))
    st.switch_page(bridge)
# main.py's background warmups and refreshers (they keep the caches current and the old pages warm). Before the sign-in
# gate, as in main.py, so the boot warm (startup.sh's script-health-check, no browser) starts them; the cookie is read
# first so the signed-in-only parts know the session.
get_auth_manager().is_authenticated()
app_startup.start_background_work(bool(st.session_state.get("authenticated") and st.session_state.get("auth_data")))
auth = require_auth(page=current.url_path or "home") or {}

store.take_waiting()
ui.shell(current, pages, auth)
current.run()
waiting = store.take_waiting()   # company data the builder process has not saved yet: rerun when it lands
if waiting:
    @st.fragment(run_every=3)
    def fill_when_built():
        if any(landed() for landed in waiting.values()):
            st.rerun()
    fill_when_built()
ui.footer()

from core.perf_panel import render_perf_panel_if_requested
render_perf_panel_if_requested()   # ?perf=1: the browser timing panel, as main.py
