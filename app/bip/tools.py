"""The six older tools page-tools-a owns (Screening, Calendar, News, Earnings calls, Live transcript, Market data):
each runs its app/pages/<name>.py through bip.legacy (every feature kept) under the shell's page title, then takes
the look of its Next.js page (BIP-NextJs web/src/sector/legacy.css and the components it fits in) from the CSS here.

`run(name, css, frames)`: `css` is the page's own rules, scoped by `{page}` (its legacy container); `frames` maps an
iframe selector (Streamlit components: FullCalendar, AG Grid, the PDF viewer) to CSS put inside that iframe, with the
design tokens it names copied in from the page, again whenever the theme changes; the iframe's body gets the id
`bip-frame`, so rules written `#bip-frame …` beat the component's own `!important` CSS.
"""
from __future__ import annotations

import json
import re

import streamlit as st

from bip import legacy, ui

# the shell's page, whatever the old page's own CSS says about Streamlit's main column, and the old two-line title
# ("CORESIGHT BUSINESS INTELLIGENCE PLATFORM" over the page name) left out: the shell's h1 is the page's one heading
BASE = """
@import url("https://fonts.googleapis.com/css2?family=Montserrat:wght@500;600;700&family=Roboto:wght@400;500;700&display=swap");
body .stApp .stMainBlockContainer.block-container, body .stApp .main .block-container {
  padding: 0 !important; max-width: none !important; margin: 0 !important; }
body .stApp section[data-testid="stMain"] { overflow-x: hidden; }
.stMainBlockContainer:has({page}) > [data-testid="stVerticalBlock"] { padding-top: var(--cs-space-6) !important; }
.stMainBlockContainer:has({page}) .pv-title { margin: 0 0 var(--cs-space-4); }
{page} { color: var(--cs-color-text-primary); }
{page} .stElementContainer:has(> .stMarkdown div[style*="letter-spacing: 1px"][style*="font-size: 24px"]),
{page} .stElementContainer:has(> .stMarkdown [data-testid="stMarkdownContainer"] > div > div[style*="letter-spacing: 1px"][style*="font-size: 24px"]) { display: none !important; }
{page} .stElementContainer:has(> .stMarkdown [data-testid="stMarkdownContainer"] > :is(style, script, link):only-child),
{page} .stElementContainer:has(> .stHtml > :is(style, script, link):only-child) { display: none; }
{page} .stButton > button:is([kind="tertiary"], [kind="tertiaryFormSubmit"]) { background: transparent; border-color: transparent; box-shadow: none; }
{page} [data-testid="stWidgetLabel"] p, {page} label p { color: var(--cs-color-text-primary); }
{page} :is(.stCaption, [data-testid="stCaptionContainer"]) { color: var(--cs-color-text-secondary); }
{page} [data-testid="stExpander"] details { border-color: var(--cs-color-border-subtle); background: var(--pv-card); }
{page} [data-testid="stExpander"] summary, {page} [data-testid="stExpander"] summary p { color: var(--cs-color-text-primary); }
{page} [data-testid="stVerticalBlockBorderWrapper"] { border-color: var(--cs-color-border-subtle); }
{page} [data-baseweb="tab-list"] { border-color: var(--cs-color-border-subtle); }
{page} [data-baseweb="tab"] p { color: var(--cs-color-text-secondary); }
{page} [data-baseweb="tab"][aria-selected="true"] p { color: var(--cs-color-text-primary); }
{page} [data-testid="stAlert"] { color: var(--cs-color-text-primary); }
{page} .stButton > button[kind="primary"], {page} .stDownloadButton > button[kind="primary"] {
  background: var(--cs-color-brand-red); border-color: var(--cs-color-brand-red); color: #fff; }
{page} .stButton > button[kind="primary"]:hover { background: var(--cs-color-red-10); border-color: var(--cs-color-red-10); color: #fff; }
{page} .stButton > button:disabled, {page} .stButton > button:disabled:hover { background: var(--cs-color-fill-disabled) !important; border-color: var(--cs-color-border-disabled) !important; color: var(--cs-color-text-disabled) !important; }
{page} .stButton > button:disabled * { color: inherit !important; }
/* the page's dialogs (watch lists, saved screenings, email alerts) render outside its container, on the tokens too */
body:has({page}) [data-testid="stDialog"] div[role="dialog"] { background: var(--pv-card); color: var(--cs-color-text-primary); border: 1px solid var(--pv-card-edge); }
body:has({page}) [data-testid="stDialog"] div[role="dialog"] :is(h1, h2, h3, [data-testid="stMarkdownContainer"], [data-testid="stWidgetLabel"] p) { color: var(--cs-color-text-primary); }
body:has({page}) [data-testid="stDialog"] div[role="dialog"] > button, body:has({page}) [data-testid="stDialog"] div[role="dialog"] button[aria-label="Close"] { color: var(--cs-color-text-secondary); }
body:has({page}) [data-testid="stDialog"] .stButton > button:not([kind="primary"]) { color: var(--cs-color-text-primary); }
body:has({page}) [data-testid="stDialog"] :is([data-baseweb="input"], [data-baseweb="base-input"], [data-baseweb="select"] > div, [data-baseweb="textarea"]) {
  background: var(--cs-color-surface-page); border-color: var(--cs-color-border-strong); color: var(--cs-color-text-primary); }
body:has({page}) [data-testid="stDialog"] :is(input, textarea) { color: var(--cs-color-text-primary); -webkit-text-fill-color: var(--cs-color-text-primary); }
body:has({page}) [data-testid="stDialog"] :is(input, textarea):disabled { -webkit-text-fill-color: var(--cs-color-text-secondary); }
body:has({page}) [data-baseweb="popover"] :is(ul, [role="listbox"]) { background: var(--cs-color-surface-page); color: var(--cs-color-text-primary); }
/* Plotly charts on the tokens (both themes): see-through paper, secondary text, subtle grid */
{page} .js-plotly-plot .main-svg { background: transparent !important; }
{page} .js-plotly-plot :is(.bglayer .bg, rect.bg) { fill: transparent !important; }
{page} .js-plotly-plot :is(.xtick, .ytick, .g-xtitle, .g-ytitle, .legendtext, .gtitle, .annotation-text) text, {page} .js-plotly-plot .gtitle { fill: var(--cs-color-text-secondary) !important; }
{page} .js-plotly-plot :is(.gridlayer path, .zerolinelayer path) { stroke: var(--cs-color-border-subtle) !important; }
{page} [data-testid="stPlotlyChart"] { background: var(--pv-card) !important; box-shadow: none !important; border: 1px solid var(--pv-card-edge); border-radius: var(--cs-radius-4); }
{page} input[type="checkbox"], {page} input[type="radio"] { accent-color: var(--cs-color-brand-red); }
{page} [data-testid="stDataFrame"], {page} [data-testid="stTable"] { color-scheme: light dark; }
"""

# installed once per browser page: puts each registered selector's CSS (with the tokens it names) into matching
# iframes when they load, and again on a theme change; points the old page's links to the classic paths
# (/company_filings?ticker=, /market_data?…, also those opening a new tab) at this app's routes, as Next.js localHref does
FRAMES = """<script>(() => {
  const w = window, reg = w.bipFrames = Object.assign(w.bipFrames || {}, %s), paths = %s;
  const relink = () => document.querySelectorAll("[data-testid=stMain] a[href^='/']").forEach(a => {
    const u = new URL(a.href), to = paths[u.pathname];
    if (to === undefined) return;
    const href = to + u.search + u.hash;
    if (a.getAttribute("href") !== href) a.setAttribute("href", href);   // unchanged: no write (it runs every 1.5 s)
    // st.markdown gives every link without a target target=_blank; News's tagged companies open in place in Next.js
    if (a.classList.contains("company-link")) a.removeAttribute("target");
  });
  const fill = f => {
    let doc; try { doc = f.contentDocument; } catch (e) { return; }
    if (!doc || !doc.head || !doc.body) return;
    if (!doc.bipLinks) {   // a classic path in a component (Screening's grid: /company_filings?…) opens its BIP route here
      doc.bipLinks = 1;
      doc.addEventListener("click", e => {
        const a = e.target.closest?.("a[href]");
        if (!a || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
        const u = new URL(a.href, location.href), to = paths[u.pathname];
        if (u.origin !== location.origin || to === undefined) return;
        e.preventDefault();
        const top = document.createElement("a");
        top.href = to + u.search + u.hash;
        document.body.appendChild(top); top.click(); top.remove();
      }, true);
    }
    doc.body.id = "bip-frame";
    const css = Object.entries(reg).filter(([sel]) => f.matches(sel)).map(([, c]) => c).join("\\n");
    if (!css) return;
    const top = getComputedStyle(document.body), names = [...new Set(css.match(/--[\\w-]+/g) || [])];
    const vars = names.map(n => `${n}:${top.getPropertyValue(n).trim()}`).join(";");
    let s = doc.getElementById("bip-frame-css");
    if (!s) { s = doc.createElement("style"); s.id = "bip-frame-css"; doc.head.appendChild(s); }
    const text = `:root{${vars};color-scheme:${document.documentElement.dataset.csTheme === "dark" ? "dark" : "light"}}\\n${css}`;
    if (s.textContent !== text) s.textContent = text;
    if (doc.head.lastElementChild !== s) doc.head.appendChild(s);
  };
  const all = () => { relink(); document.querySelectorAll("iframe").forEach(f => { fill(f); if (!f.bipFrame) { f.bipFrame = 1; f.addEventListener("load", () => fill(f)); } }); };
  all();
  if (!w.bipFramesOn) {
    w.bipFramesOn = 1;
    addEventListener("bip-theme", () => setTimeout(all, 0));
    let t = 0;
    new MutationObserver(() => { clearTimeout(t); t = setTimeout(all, 120); }).observe(document.body, { childList: true, subtree: true });
    setInterval(all, 1500);   // a component redraws its own document (FullCalendar's view switch) without a DOM change here
  }
})();</script>"""


def scope(name: str) -> str:
    return f".st-key-bip-legacy-{name.replace('_', '-')}"


def run(name: str, css: str = "", frames: dict[str, str] | None = None) -> None:
    """Runs app/pages/<name>.py in the shell with BASE and `css` (`{page}` = its container) applied."""
    st.html("<style>" + re.sub(r"\{page\}", scope(name), BASE + css) + "</style>")
    legacy.run(name)
    paths = {old: ui.href(route) for old, route in ui.LOCAL_PAGES.items()}
    st.html(FRAMES % (json.dumps(frames or {}), json.dumps(paths)), unsafe_allow_javascript=True)
