"""Starts the BIP Streamlit app: `cd app && APP_ENV=LOCAL python bip/serve.py --server.port 8551 --server.headless true`.

Streamlit treats a `pages/` folder beside the entry script as old-style pages until a first run calls st.navigation, and
app/pages/ (main.py's) sits beside bip_app.py: a first request to /screening after a start would run app/pages/screening.py
bare, without the shell. This turns that off before the first session, then runs `streamlit run bip_app.py <args>`.

Two more changes to this process's Streamlit server (the shared install is not touched):
  - index.html gets the Next.js layout's theme script in its <head>, so the first paint is already in the reader's theme
    (Streamlit's own page is white until the app's first element arrives, ~1 s), and the boot overlays other apps
    patched into the shared index.html stay hidden;
  - a deferred download's file stays referenced by the session that asked for it. Streamlit leaves it unreferenced, so
    any two sessions ending before the browser fetches it delete it and the download fails with 404.
"""
import sys
import time
from pathlib import Path

from streamlit.runtime.media_file_manager import MediaFileManager
from streamlit.runtime.pages_manager import PagesManager
from streamlit.web import cli
from streamlit.web.server import routes

PagesManager.uses_pages_directory = False

# BIP-NextJs web/app/layout.tsx THEME, plus the canvas colour (design.css --pv-canvas) for the empty page before the app draws
THEME_HEAD = (b'<script>try{var t=new URLSearchParams(location.search).get("theme")||localStorage.getItem("bip-theme"),'
              b'm=matchMedia("(prefers-color-scheme: dark)"),set=function(v){document.documentElement.setAttribute("data-cs-theme",v)};'
              b'if(t==="light"||t==="dark")set(t);else{set(m.matches?"dark":"light");'
              b'm.addEventListener("change",function(e){if(!localStorage.getItem("bip-theme"))set(e.matches?"dark":"light")})}}catch(e){}</script>'
              b'<style>html,html body,html .stApp{background:#F4F5FA}html[data-cs-theme="dark"],html[data-cs-theme="dark"] body,'
              b'html[data-cs-theme="dark"] .stApp{background:#101013;color-scheme:dark}#cs-boot-overlay,#sip-boot{display:none!important}</style>')


def with_theme(path: str) -> bytes:
    return Path(path).read_bytes().replace(b"<head>", b"<head>" + THEME_HEAD, 1)


content = routes.StaticFileHandler.get_content.__func__
content_size = routes.StaticFileHandler.get_content_size


def get_content(cls, abspath, start=None, end=None):
    if abspath.endswith("index.html"):
        return with_theme(abspath)[start:end]
    return content(cls, abspath, start, end)


def get_content_size(self):
    if self.absolute_path.endswith("index.html"):
        return len(with_theme(self.absolute_path))
    return content_size(self)


serve_static = routes.StaticFileHandler.get


async def get(self, path, include_body=True):
    """A Next.js route two deep (/company/financials?t=TGT, opened directly or reloaded) → its one-segment page
    (/company-financials?t=TGT): Streamlit looks for its server only at the path and its parent, so the page stayed blank."""
    parts = path.strip("/").split("/")
    if len(parts) == 2 and not {"static", "media", "component", "app", "_stcore"} & set(parts) and "." not in parts[-1]:
        query = self.request.query
        return self.redirect("/" + "-".join(parts) + (f"?{query}" if query else ""))
    return await serve_static(self, path, include_body)


routes.StaticFileHandler.get = get
routes.StaticFileHandler.get_content = classmethod(get_content)
routes.StaticFileHandler.get_content_size = get_content_size

execute_deferred = MediaFileManager.execute_deferred


def keep_deferred_file(self, file_id: str) -> str:
    url = execute_deferred(self, file_id)
    made = url.rsplit("/", 1)[-1].split(".", 1)[0]
    with self._lock:
        for files in self._files_by_session_and_coord.values():
            for coordinates, placeholder in list(files.items()):
                if placeholder == file_id:
                    files[f"{coordinates}:file"] = made
    return url


MediaFileManager.execute_deferred = keep_deferred_file

# A download button's callable is dropped by the orphan sweep at the end of ANY session's run once its own session has
# started a new run, so a click on the still-shown button failed ("Deferred file … not found", 2 of 6 with two users).
# Keep each callable for 2 minutes after it was registered (cost: the closures made in the last 2 minutes).
DEFERRED_KEEP_S = 120
add_deferred, sweep_deferred = MediaFileManager.add_deferred, MediaFileManager._remove_orphaned_deferred_callables


def add_deferred_kept(self, *args, **kwargs):
    file_id = add_deferred(self, *args, **kwargs)
    with self._lock:
        self._deferred_callables[file_id]["made_at"] = time.time()
    return file_id


def sweep_old_deferred(self):
    young = {k: v for k, v in self._deferred_callables.items() if time.time() - v.get("made_at", 0) < DEFERRED_KEEP_S}
    sweep_deferred(self)
    self._deferred_callables.update(young)


MediaFileManager.add_deferred, MediaFileManager._remove_orphaned_deferred_callables = add_deferred_kept, sweep_old_deferred

sys.argv = ["streamlit", "run", str(Path(__file__).resolve().parents[1] / "bip_app.py"), "--ui.hideTopBar", "true", *sys.argv[1:]]
sys.exit(cli.main())
