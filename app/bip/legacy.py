"""The app's older Streamlit pages (app/pages/*.py) inside the BIP shell, as the Next.js app's PageView serves them
(BIP-NextJs web/src/components/PageView.tsx, publisher/pages/generic.py): the page itself runs, every feature kept,
under the shell's one page title. Its own header, footer and layout CSS are left out; its own CSS and inline styles
are recoloured onto the design tokens (PageView's tokenFor), so a light-only page reads in both themes; its h1 becomes
an h2 under the shell's h1. Saves work as in the classic app, except on a local test server (APP_ENV=LOCAL, which
points at the shared STG database) or with BIP_WRITES=0: there a page's save is refused with a note.

`run("forecasting")` runs app/pages/forecasting.py.
"""
from __future__ import annotations

import colorsys
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

import streamlit as st
from streamlit.delta_generator import DeltaGenerator
from streamlit.runtime.scriptrunner import get_script_run_ctx

from bip import data

APP = Path(__file__).resolve().parents[1]
# Saves are refused only on a local test server or when turned off; on MIP STG / production they work as in main.py.
READ_ONLY = os.environ.get("BIP_WRITES") == "0" or (os.environ.get("APP_ENV", "").upper() == "LOCAL" and os.environ.get("BIP_WRITES") != "1")
WRITES_OFF = ("Saving is turned off on this test server: nothing was changed. "
              "Use the classic app to save, or ask an admin to turn writes on.")
WRITE_SQL = re.compile(r"^\s*(insert|update|delete|replace|create|drop|alter|truncate|rename|grant|revoke)\b", re.I)
HUES = [(15, "red"), (40, "orange"), (65, "yellow"), (150, "green"), (185, "teal"), (200, "cyan"), (245, "blue"),
        (265, "indigo"), (330, "purple"), (361, "red")]
COLOUR = re.compile(r"#[\da-f]{3,8}\b|rgba?\([^)]*\)|\b(?:white|black)\b", re.I)
DECLARATION = re.compile(r"([\w-]+)(\s*:\s*)([^;{}\"]+)")


# the page's own title lines give way to the shell's page title (Next.js legacy-pages.css)
PAGE_CSS = """<style>
:is(.live-title, .est-page-title, .msf-page-title, .msf-page-name, .am-badge, .filings-title) { display: none !important; }
[class*="st-key-bip-legacy"] .stHeading h2 { font-size: 1.5rem; padding: 0.75rem 0; }
[class*="st-key-bip-legacy"] .stHeading h3 { font-size: 1.25rem; padding: 0.5rem 0 0.75rem; }
/* dark: the pages' Plotly charts on the card (their dark inks and grid onto tokens), Streamlit's light-themed canvas
   tables inverted, drop zones and code on the raised surface; inputs take the shell's colours */
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] .js-plotly-plot .main-svg { background: transparent !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] .js-plotly-plot rect.bg { fill: transparent !important; stroke: var(--cs-color-border-subtle) !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] .js-plotly-plot :is(.gridlayer, .zerolinelayer) path { stroke: var(--cs-color-border-subtle) !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] .js-plotly-plot :is(text, path, .point)[style*="fill: rgb("]:is(
  [style*="fill: rgb(0, 0, 0)"], [style*="fill: rgb(17, 24, 39)"], [style*="fill: rgb(45, 42, 41)"], [style*="fill: rgb(68, 68, 68)"],
  [style*="fill: rgb(42, 63, 95)"], [style*="fill: rgb(31, 41, 55)"], [style*="fill: rgb(55, 65, 81)"], [style*="fill: rgb(75, 85, 99)"],
  [style*="fill: rgb(17, 17, 17)"], [style*="fill: rgb(51, 51, 51)"], [style*="fill: rgb(38, 39, 48)"], [style*="fill: rgb(49, 51, 63)"], [style*="fill: rgb(107, 114, 128)"], [style*="fill: rgb(136, 136, 136)"]) {
  fill: var(--cs-color-text-secondary) !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] .js-plotly-plot path:is([style*="stroke: rgb(0, 0, 0)"], [style*="stroke: rgb(17, 24, 39)"],
  [style*="stroke: rgb(45, 42, 41)"], [style*="stroke: rgb(17, 17, 17)"], [style*="stroke: rgb(31, 41, 55)"], [style*="stroke: rgb(51, 51, 51)"]) {
  stroke: var(--cs-color-text-primary) !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] [data-testid="stRadio"] [role="radiogroup"] label :is(p, div) { color: var(--cs-color-text-primary); }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] [data-testid="stDataFrame"] { filter: invert(0.9) hue-rotate(180deg); }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] :is([data-testid="stFileUploaderDropzone"], [data-testid="stCode"] pre) {
  background: var(--cs-color-surface-raised) !important; color: var(--cs-color-text-primary); }
[class*="st-key-bip-legacy"] [data-baseweb="base-input"] { background: transparent !important; }
/* dark: radio and checkbox faces and slider ticks stay on the light server theme (white discs and boxes, dark ticks) */
[data-cs-theme="dark"] body:has([class*="st-key-bip-legacy"]) :is([class*="st-key-bip-legacy"], [data-testid="stDialog"]) label[data-baseweb="radio"]:has(input:not(:checked)) > div:first-child {
  background: var(--cs-color-border-strong) !important; }
[data-cs-theme="dark"] body:has([class*="st-key-bip-legacy"]) :is([class*="st-key-bip-legacy"], [data-testid="stDialog"]) label[data-baseweb="radio"] > div:first-child > div {
  background: var(--pv-card) !important; }
[data-cs-theme="dark"] body:has([class*="st-key-bip-legacy"]) :is([class*="st-key-bip-legacy"], [data-testid="stDialog"]) label[data-baseweb="checkbox"]:has(input:not(:checked)) > span {
  background: var(--pv-card) !important; border-color: var(--cs-color-border-strong) !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] [data-testid="stSliderTickBar"] * { color: var(--cs-color-text-secondary) !important; }
/* dark: the pages' loading veil (components/loading.py) is a light see-through grey that washes the page out */
[data-cs-theme="dark"] .cs-al-ov { background: color-mix(in srgb, var(--pv-canvas) 62%, transparent) !important; }
[data-cs-theme="dark"] [class*="st-key-bip-legacy"] [data-testid="stAlert"] [data-testid="stMarkdownContainer"] :is(p, li, span) { color: var(--cs-color-text-primary); }
:where([class*="st-key-bip-legacy"]) :is(.stButton, .stDownloadButton, .stFormSubmitButton) > button { border: 1px solid var(--cs-color-border-strong); }
</style>"""


def skip(*args, **kwargs):
    return None


def quiet_chrome() -> None:
    """The old chrome (nav bar, footer, sidebar hiding, page width) off: the shell draws its own. Done before every run,
    since a reloaded components module would bring it back."""
    from components import navigation, styles
    for module, names in ((navigation, ("render_header", "render_coresight_footer")),
                          (styles, ("hide_sidebar", "render_styles", "set_page_layout"))):
        for name in names:
            setattr(module, name, skip)


def refuse_writes() -> None:
    """Every statement goes through PyMySQL's Cursor.execute (SQLAlchemy and raw connections alike): writes stop there,
    as in BIP's engine (publisher/engine.py read_only_database). "CREATE TABLE IF NOT EXISTS" is skipped: the tables exist.
    Only when READ_ONLY."""
    if not READ_ONLY:
        return
    import pymysql   # parent first: "import pymysql.cursors" alone holds the child's import lock while it waits for a
    import pymysql.cursors as cursors   # background thread's "import pymysql" (SQLAlchemy), which needs it: _DeadlockError
    if getattr(cursors.Cursor.execute, "bip_read_only", False):
        return
    real_execute, real_many = cursors.Cursor.execute, cursors.Cursor.executemany

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, (bytes, bytearray)) else str(query)
        if re.match(r"\s*create\s+table\s+if\s+not\s+exists", text, re.I):
            return 0
        if WRITE_SQL.match(text):
            raise PermissionError(WRITES_OFF)
        return real_execute(self, query, args)

    def executemany(self, query, args):
        text = query.decode() if isinstance(query, (bytes, bytearray)) else str(query)
        if WRITE_SQL.match(text):
            raise PermissionError(WRITES_OFF)
        return real_many(self, query, args)
    execute.bip_read_only = True
    cursors.Cursor.execute, cursors.Cursor.executemany = execute, executemany


refuse_writes()


def refuse_storage_writes() -> None:
    """Add files writes to Azure storage (Blob and Data Lake): refused too when READ_ONLY, so no click changes a file."""
    if not READ_ONLY:
        return
    def refuse(*args, **kwargs):
        raise PermissionError(WRITES_OFF)
    try:
        from azure.storage import blob, filedatalake
    except ImportError:
        return
    for cls in (blob.BlobClient, blob.ContainerClient, filedatalake.DataLakeServiceClient, filedatalake.FileSystemClient,
                filedatalake.DataLakeDirectoryClient, filedatalake.DataLakeFileClient):
        for name in ("upload_blob", "delete_blob", "delete_blobs", "set_blob_metadata", "create_file_system",
                     "delete_file_system", "create_directory", "delete_directory", "create_sub_directory",
                     "delete_sub_directory", "rename_directory", "create_file", "delete_file", "rename_file",
                     "upload_data", "append_data", "flush_data"):
            if hasattr(cls, name):
                setattr(cls, name, refuse)


refuse_storage_writes()


def token_for(prop: str, literal: str) -> str:
    """A colour in a colour property as the token of its role and hue (PageView.tsx tokenFor); fills, shadows and
    see-through tints stay as they are."""
    hex_part = re.fullmatch(r"#([\da-f]{3,8})", literal, re.I)
    if hex_part:
        h = hex_part[1]
        parts = [int(c * 2, 16) for c in h] if len(h) < 5 else [int(h[i:i + 2], 16) for i in range(0, len(h) - 1, 2)]
    elif literal in ("white", "black"):
        parts = [255] * 3 if literal == "white" else [0] * 3
    else:
        parts = [] if "%" in literal else [float(x) for x in re.findall(r"[\d.]+", literal)]
    if len(parts) < 3:
        return literal
    r, g, b = (x / 255 for x in parts[:3])
    alpha = (parts[3] / 255 if len(parts) > 3 else 1) if hex_part else (parts[3] if len(parts) > 3 else 1)
    high, low = max(r, g, b), min(r, g, b)
    light = (high + low) / 2
    sat = 0 if high == low else (high - low) / (1 - abs(2 * light - 1))
    role = ("bg" if re.match(r"^(background|fill)", prop) else "line" if re.match(r"^(border|outline|column-rule)", prop)
            else "text" if re.search(r"color$|^stroke$", prop) else "")
    if not role or alpha == 0:
        return literal
    if high - low < 0.06 or sat < 0.25:
        if role == "text":
            return (("var(--cs-color-text-secondary)" if light < 0.8 else literal) if alpha < 1 or light >= 0.3
                    else "var(--cs-color-text-primary)")
        if role == "bg":   # a near-white tint (a gradient's white end) is the card too; PageView keeps it white
            return ("var(--pv-card)" if light > 0.97 and alpha > 0.5 else literal if alpha < 1
                    else "var(--cs-color-surface-raised)" if light > 0.85 else literal)
        return "var(--cs-color-border-subtle)" if alpha < 1 or light > 0.7 else "var(--cs-color-border)" if light > 0.45 else literal
    hue = colorsys.rgb_to_hsv(r, g, b)[0] * 360
    family = next(name for upto, name in HUES if hue < upto)
    if role == "text":
        return literal if light > 0.9 else f"var(--cs-color-{family}-11)"
    if alpha < 1:
        return literal
    if role == "bg":
        return f"var(--cs-color-{family}-3)" if light > 0.85 else literal
    return f"var(--cs-color-{family}-6)" if light > 0.75 else literal


def recolour(css: str) -> str:
    return DECLARATION.sub(lambda m: m[1] + m[2] + COLOUR.sub(lambda c: token_for(m[1].lower(), c[0].lower()), m[3]), css)


def inside_page() -> bool:
    """While an old page draws: its run, or a rerun of one of its dialogs or fragments."""
    if st.session_state.get("bip-legacy-on"):
        return True
    ctx = get_script_run_ctx()
    return bool(ctx and ctx.fragment_ids_this_run) and st.session_state.get("bip-legacy") == st.session_state.get("bip-page")


def restyle(body):
    """A page's markup with its colours on tokens and its h1s as h2s."""
    if not isinstance(body, str) or not inside_page():
        return body
    body = re.sub(r"(<style[^>]*>)(.*?)(</style>)", lambda m: m[1] + recolour(m[2]) + m[3], body, flags=re.S | re.I)
    body = re.sub(r"""style=(["'])(.*?)\1""", lambda m: f"style={m[1]}{recolour(m[2])}{m[1]}", body, flags=re.S)
    return re.sub(r"<(/?)h1\b", r"<\1h2", body)


def latest():
    """This module as last (re)loaded: the hooks below outlive a runOnSave reload, so they call through it (this copy while
    the reloaded one is not imported yet)."""
    return sys.modules.get(__name__) or THIS


def hook(name: str, wrapper) -> None:
    """Puts `wrapper(real, ...)` in place of DeltaGenerator.<name> (and st.<name>); the original is kept, so a reload
    replaces the hook instead of stacking another on it."""
    real = DeltaGenerator.__dict__.get(f"bip_real_{name}") or getattr(DeltaGenerator, name)
    setattr(DeltaGenerator, f"bip_real_{name}", real)
    setattr(DeltaGenerator, name, lambda self, *args, **kwargs: wrapper(real, self, *args, **kwargs))
    setattr(st, name, lambda *args, **kwargs: getattr(DeltaGenerator, name)(st._main, *args, **kwargs))


THIS = sys.modules[__name__]
for _name in ("markdown", "html"):
    hook(_name, lambda real, self, body="", *args, **kwargs: real(self, latest().restyle(body), *args, **kwargs))
hook("title", lambda real, self, body, *args, **kwargs: (self.header(body, *args, **kwargs) if latest().inside_page()
                                                         else real(self, body, *args, **kwargs)))
real_config = getattr(st.set_page_config, "bip_real", st.set_page_config)


def set_page_config(*args, **kwargs):
    """The shell names the browser tab; an old page's own set_page_config is left out."""
    return None if latest().inside_page() else real_config(*args, **kwargs)


set_page_config.bip_real = real_config
st.set_page_config = set_page_config


@lru_cache(maxsize=32)
def compiled(path: str, mtime: float):
    return compile(Path(path).read_text(), path, "exec")


def run(name: str) -> None:
    """Runs the app's page `name` (app/pages/<name>.py) here, under the shell's page title."""
    path = APP / "pages" / f"{name}.py"
    quiet_chrome()
    refuse_writes()
    st.session_state["bip-legacy"] = st.session_state.get("bip-page")
    st.html(PAGE_CSS)
    st.session_state["bip-legacy-on"] = True
    try:
        with st.container(key=f"bip-legacy-{name.replace('_', '-')}"):
            exec(compiled(str(path), path.stat().st_mtime), {"__name__": "__main__", "__file__": str(path)})
    finally:
        st.session_state["bip-legacy-on"] = False


def admins_only() -> bool:
    """True for the BIP admin (data.is_admin); anyone else sees "Admins only." (Logs)."""
    if data.is_admin((st.session_state.get("auth_data") or {}).get("user_email", "")):
        return True
    st.html('<p class="dk-empty">Admins only.</p>')
    return False


if __name__ == "__main__":   # run from app/: python -m bip.legacy
    assert recolour("background: linear-gradient(135deg, rgba(99,102,241,.08) 0%, rgba(255,255,255,.95) 60%, #fff 100%)").count("--pv-card") == 2
    assert recolour("color:#2D2A29") == "color:var(--cs-color-text-primary)"
    assert recolour("border:1px solid #E5E7EB") == "border:1px solid var(--cs-color-border-subtle)"
    assert recolour("color:#D62E2F; color:#fff") == "color:var(--cs-color-red-11); color:#fff"
    assert restyle("<h1>x</h1>") == "<h1>x</h1>"   # outside an old page nothing changes
    st.session_state["bip-legacy-on"] = True
    assert restyle("<h1 style='background:#f6f8fa'>x</h1>") == "<h2 style='background:var(--pv-card)'>x</h2>"
    print("legacy ok")
