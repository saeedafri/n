"""The BIP shell and the parts every page shares (docs/BIP-STREAMLIT.md, "Shell API").

The design's own markup and CSS (BIP-NextJs web/app/design.css, served once as a static file and cached by the
browser), drawn three ways:
  - st.html for markup without behaviour (header, page title, cards' heads, tables, segmented, pills, footer); links,
    segmented buttons and pill selects in it navigate through the delegated handlers in static/core.js;
  - st.components.v2 components (no iframe, the page's own DOM) where the design needs script: the frame (rail,
    sidebar, picker; it also carries the in-session navigation trigger), the charts and Home;
  - Streamlit containers styled as the design's cards, so pages put any Streamlit element inside a card.
Every link navigates inside the session: core.js catches same-origin clicks and sends the URL to the frame's trigger,
and shell() turns it into st.switch_page (another page) or st.query_params (same page, new filters).
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import streamlit as st
import streamlit.components.v1 as components_v1

from bip import data

STATIC = Path(__file__).parent / "static"
# the design's stylesheet and font, verbatim from the Next.js app (refreshed here when that copy changes)
for _src, _dst in ((data.BIP_REPO / "web" / "app" / "design.css", STATIC / "app" / "design.css"),
                   (data.BIP_REPO / "web" / "public" / "fonts" / "inter-variable.woff2", STATIC / "public" / "fonts" / "inter-variable.woff2")):
    if _src.exists() and (not _dst.exists() or _src.stat().st_mtime > _dst.stat().st_mtime):
        _dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_src, _dst)

# Streamlit serves a declared component's folder at /component/<module>.<name>/: that is how the static files reach the
# browser (one request each, then the browser's cache) without enableStaticServing.
components_v1.declare_component("static", path=str(STATIC))
STATIC_NAME = f"{__name__}.static"

# the old Streamlit paths the app's own footer writes, to BIP's routes (BIP-NextJs web/src/api.ts LOCAL_PAGES)
LOCAL_PAGES = {"/earnings_calls": "/earnings-calls", "/newsroom": "/news", "/calendar": "/calendar", "/market_data": "/market-data",
               "/company_filings": "/company-filings", "/forecasting": "/forecasting", "/market_size_forecasting": "/market-size-forecasting",
               "/home": "/", "/screening": "/screening", "/live_earnings_transcript": "/live-transcript",
               "/company_filings_add_files": "/add-files", "/retailer_adding": "/retailers", "/access_management": "/access-management",
               "/logs": "/logs", "/login": "/", "/earnings_calendar": "/calendar"}
# The app's own pages keep the URLs main.py gave them (/company_filings, /market_data, /earnings_calls, …): a BIP route
# with one of these is served at that URL, never a renamed one. Bookmarks and shared links depend on them.
CLASSIC_URLS: dict[str, str] = {}
for old, route in LOCAL_PAGES.items():
    if route != "/":
        CLASSIC_URLS.setdefault(route, old.strip("/"))   # first wins: /calendar, not /earnings_calendar
MACRO_PAGES = [("Overview", "/macro"), ("Retail sales", "/macro/retail-sales"), ("Retail inflation", "/macro/inflation"),
               ("Goods imports", "/macro/imports"), ("Personal income", "/macro/income"), ("BEA tables", "/macro/bea"),
               ("Source data", "/macro/source")]
COMPANY_PAGES = [("Profile", "profile", ""), ("Financials", "financials", ""), ("Key stats", "financials", "f-key"),
                 ("Income statement", "financials", "f-is"), ("Balance sheet", "financials", "f-bs"), ("Cash flow", "financials", "f-cf"),
                 ("Ratios", "financials", "f-ra"), ("Estimates", "estimates", ""), ("Forecasting", "forecasting", ""),
                 ("Segments", "segments", ""), ("Additional data", "additional", ""), ("Earnings calls", "calls", ""), ("News", "news", "")]
NO_FILTERS = ("/macro/source",)
PAGE_FILTERS = ("/sector",)   # pages that add a header_filter: their header is drawn once, by header_filter
FILTER_KEYS = ("period", "range", "cur", "adj", "companies")
FILTERS = {
    "period": {"fallback": "annual", "company": {"annual": "Annual", "quarterly": "Quarterly"},
               "sector": {"annual": "Latest fiscal year", "quarterly": "Latest quarter"}},
    "range": {"fallback": "5", "labels": {"3": "Last 3 years", "5": "Last 5 years", "10": "Last 10 years", "all": "All years"}},
    "adj": {"fallback": "sa", "labels": {"sa": "Seasonally adjusted", "nsa": "Not seasonally adjusted"}},
}
ICONS = {
    "external": "M14 5h5v5M19 5l-8 8M17 14v4.5a1.5 1.5 0 0 1-1.5 1.5h-10A1.5 1.5 0 0 1 4 18.5v-10A1.5 1.5 0 0 1 5.5 7H10",
    "bookmark": "M7 4h10v16l-5-3.5L7 20z", "info": "M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16zM12 11v5M12 8h.01",
    "down": "M6 9l6 6 6-6", "download": "M12 4v11M7 10l5 5 5-5M5 19.5h14", "next": "M9 6l6 6-6 6",
    "calendar": "M5.5 5.5h13a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1h-13a1 1 0 0 1-1-1v-12a1 1 0 0 1 1-1zM4.5 10h15M8.5 3.5v4M15.5 3.5v4",
    "file": "M7 4h7l4 4v11.5a.5.5 0 0 1-.5.5h-10.5a.5.5 0 0 1-.5-.5V4.5A.5.5 0 0 1 7 4zM14 4v4h4M9.5 12h5M9.5 15.5h5",
    "dashboard": "M5.5 4h13A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18.5v-13A1.5 1.5 0 0 1 5.5 4zM4 9.5h16M11 9.5V20",
    "deltaUp": "M12 5l8 14H4z", "deltaDown": "M12 19L4 5h16z",
}


# (Next.js route, page title; "" where Next.js gives the page no title of its own): one st.Page each (bip_app.py)
ROUTES = [
    ("/", ""),
    ("/macro", "Macro overview"), ("/macro/retail-sales", "Retail sales"), ("/macro/inflation", "Retail inflation"),
    ("/macro/imports", "Goods imports"), ("/macro/income", "Personal income"), ("/macro/bea", "BEA tables"),
    ("/macro/source", "Source data"),
    ("/sector", "Sector overview"),
    ("/company/profile", "Profile"), ("/company/financials", "Financials"), ("/company/estimates", "Estimates"),
    ("/company/forecasting", "Forecasting"), ("/company/segments", "Segments"), ("/company/additional", "Additional data"),
    ("/company/calls", "Earnings calls"), ("/company/news", "News"),
    ("/screening", "Screening"), ("/calendar", "Calendar"), ("/news", "News"), ("/earnings-calls", "Earnings calls"),
    ("/company-filings", "Company filings"), ("/live-transcript", "Live transcript"), ("/market-data", "Market data"),
    ("/forecasting", "Forecasting"), ("/market-size-forecasting", "Market size forecasting"),
    ("/access-management", "Access management"), ("/add-files", "Add files"), ("/retailers", "Retailers"),
    ("/logs", ""), ("/home", ""),
]


# ── routes and links ─────────────────────────────────────────────────────────────────────────────────────────────────
def url_path(route: str) -> str:
    """A route as this app's one-segment url path: the app's own pages keep main.py's ("/company-filings" →
    "company_filings"); BIP's own pages: "/macro/retail-sales" → "macro_retail_sales", "/" → "" (underscores, Streamlit style)."""
    return CLASSIC_URLS.get(route) or route.strip("/").replace("/", "_").replace("-", "_")


ROUTE_OF = {url_path(r): r for r, _ in ROUTES}


def page_file(route: str) -> str:
    """The page file for a route, relative to app/: "/macro/retail-sales" → "bip/pages/macro_retail_sales.py"."""
    name = {"/": "home", "/home": "old_home"}.get(route, route.strip("/").replace("/", "_").replace("-", "_"))
    return f"bip/pages/{name}.py"


def base_path() -> str:
    base = (st.get_option("server.baseUrlPath") or "").strip("/")
    return f"/{base}" if base else ""


def href(route: str, **params) -> str:
    """A link to a page by its Next.js route, with query params (None and "" left out):
    `href("/company/financials", t="TGT")` → "/company_financials?t=TGT"."""
    path, _, frag = route.partition("#")
    query = urlencode({k: v for k, v in params.items() if v not in (None, "")})
    return f"{base_path()}/{url_path(path)}{'?' + query if query else ''}{'#' + frag if frag else ''}"


def here(**changes) -> str:
    """This page's URL with some query params changed (None removes one): `here(period="quarterly")`."""
    params = {k: v for k, v in {**st.query_params.to_dict(), **changes}.items() if v not in (None, "")}
    return f"{base_path()}/{st.session_state.get('bip-page', '')}" + (f"?{urlencode(params)}" if params else "")


def query(key: str, default: str = "") -> str:
    return st.query_params.get(key, default)


def icon(name: str, cls: str = "") -> str:
    """A design icon for st.html markup (its sanitizer drops <svg>; static/core.js draws <i data-svg> as the svg)."""
    return f'<i class="dk-i {cls}" data-svg="{ICONS[name]}"></i>'


def static_url(name: str) -> str:
    """A file under bip/static as the browser fetches it (with the file time, so a change is fetched again)."""
    return f"{base_path()}/component/{STATIC_NAME}/{name}?v={int((STATIC / name).stat().st_mtime)}"


def loader(module: str) -> str:
    """A components.v2 module that imports core.js and static/<module>.js once (the browser caches both), so each run
    sends a few hundred bytes instead of the scripts."""
    return (f'export default async function (c) {{\n  const at = p => new URL(p, location.href).href;\n'
            f'  await import(at("{static_url("core.js")}"));\n  window.bip.base = "{base_path()}";\n'
            f'  window.bip.urls = {json.dumps(CLASSIC_URLS)};\n'
            f'  window.bip.static = "{base_path()}/component/{STATIC_NAME}";\n'
            f'  return (await import(at("{static_url(module + ".js")}"))).default(c);\n}}\n')


FRAME = st.components.v2.component("bip_frame", js=loader("shell"), isolate_styles=False)
CHART = st.components.v2.component("bip_chart", js=loader("chart"), isolate_styles=False)
HOME = st.components.v2.component("bip_home", js=loader("home"), isolate_styles=False)
LOOKUP = st.components.v2.component("bip_lookup", js=loader("lookup"), isolate_styles=False)

BOOT = """<script>(() => {
  const d = document, h = d.documentElement;
  // loaders other apps patched into the shared Streamlit index.html (main.py's, and another app's splash)
  for (const id of ["cs-boot-overlay", "sip-boot"]) d.getElementById(id)?.remove();
  for (const [id, href] of %s) if (!d.getElementById(id)) {
    const l = d.createElement("link"); l.id = id; l.rel = "stylesheet"; l.href = href; d.head.appendChild(l);
  }
  h.dataset.csTheme = "light";   // one theme: the design has no dark/light switch
  h.dataset.csDensity = "compact"; h.setAttribute("data-mvp", ""); h.classList.add("dx-js"); h.lang = "en";
  d.body.classList.add("dk-root", "as-app", "pv-app"); d.body.dataset.product = "bip";
})();</script>"""


# ── the shell ────────────────────────────────────────────────────────────────────────────────────────────────────────
def level_of(route: str) -> str | None:
    return next((lvl for lvl in ("macro", "sector", "company") if route == f"/{lvl}" or route.startswith(f"/{lvl}/")), None)


def page_key(url: str, keys: tuple = ()) -> tuple:
    path, _, q = url.split("#")[0].partition("?")
    params = dict(parse_qsl(q))
    return (path, *(params.get(k, "") for k in ("t", "s", *keys)))


def with_query(base: str, params: dict) -> str:
    return f"{base}?{urlencode(params)}" if params else base


def follow(target: str, current, pages) -> None:
    """Opens the page a clicked link names (this app's URL or a Next.js route), in this session."""
    parts = urlsplit(target)
    path = parts.path[len(base_path()):] if parts.path.startswith(base_path()) else parts.path
    key = url_path(LOCAL_PAGES.get(path, path))
    params = dict(parse_qsl(parts.query, keep_blank_values=False))
    page = next((p for p in pages if p.url_path == key), None)
    if page is None:
        return
    if page.url_path == current.url_path:
        st.query_params.from_dict(params)
        st.rerun()   # this run drew the frame for the old URL; the rerun draws frame, header and page for the new one
    st.switch_page(page, query_params=params)   # browser history: static/core.js keeps one entry per click


def entity(route: str, params: dict) -> dict:
    """What the sidebar's Viewing card and the entity header show for a URL (AppShell.tsx Body)."""
    level, ticker, sector = level_of(route), params.get("t", "").upper(), params.get("s", "")
    filters = {k: v for k, v in params.items() if k in FILTER_KEYS}
    keep = f"&{urlencode(filters)}" if filters else ""
    company_page = route.split("/")[2] if level == "company" and len(route.split("/")) > 2 else "financials"
    sectors = data.sectors()
    size = next((s["companies"] for s in sectors if s["name"] == sector), 0)
    sector_href = lambda s, k="": f"/sector?{urlencode({'s': s})}{k}"
    company = data.company_title(ticker) if level == "company" and ticker else None
    viewing = None
    if level == "macro":
        viewing = {"name": "United States", "meta": "US retail economy",
                   "pages": [{"label": label, "href": with_query(r, filters)} for label, r in MACRO_PAGES]}
    elif company:
        viewing = {"name": company["name"], "meta": company["sector"] or ticker,
                   "pages": [{"label": label, "sub": bool(frag),
                              "href": f"/company/{page}?{urlencode({'t': ticker})}{keep}{'#' + frag if frag else ''}"}
                             for label, page, frag in COMPANY_PAGES if not frag or route == f"/company/{page}"]}
    elif level == "sector" and sector:
        viewing = {"name": sector, "meta": data.company_count(size) if size else "Sector",
                   "pages": [{"label": "Sector overview", "href": sector_href(sector, keep)},
                             {"label": "Companies compared", "href": f"{sector_href(sector, keep)}#compare"}]}
    here_url = with_query(route, params)
    for p in (viewing or {}).get("pages", []):
        p["current"] = not p.get("sub") and "#" not in p["href"] and page_key(p["href"]) == page_key(here_url)
    label = next((p["label"] for p in (viewing or {}).get("pages", []) if p["current"]), "")
    title = ""
    if viewing:
        title = ("US macro" if level == "macro" else viewing["name"]) + \
            (f", {label if re.match(r'^[A-Z]{2}', label) else label[0].lower() + label[1:]}" if label else "")
    company_sector = company["sector"] if company and any(s["name"] == company["sector"] for s in sectors) else ""
    recent = None
    if company:
        listed = next((c["n"] for c in data.companies() if c["t"] == ticker), ticker)
        recent = {"label": listed, "url": f"/company/{company_page}?{urlencode({'t': ticker})}", "kind": "company", "ticker": ticker}
    elif level == "sector" and sector:
        recent = {"label": sector, "url": sector_href(sector), "kind": "sector"}
    elif level == "macro" and any(r == route for _, r in MACRO_PAGES):
        recent = {"label": "US macro overview" if route == "/macro" else next(lbl for lbl, r in MACRO_PAGES if r == route),
                  "url": route, "kind": "macro"}
    return {"level": level, "ticker": ticker, "sector": sector, "size": size, "company": company, "viewing": viewing,
            "title": title, "here": here_url, "keep": keep, "company_page": company_page, "company_sector": company_sector,
            "recent": recent, "known": level == "macro" or (bool(size) if level == "sector" else bool(company and company["known"]))}


def pill_html(label: str, value: str, options: list[tuple[str, str]], cls: str = "") -> str:
    """The design's dropdown pill ("Range Last 5 years"): a native select laid over it; each option's value is the URL
    it opens (core.js navigates on change). `options`: [(label, url)]."""
    return (f'<label class="dk-pill pv-pill {cls}"><span class="dk-pill__k">{escape(label)}</span><span class="dk-pill__v">{escape(value)}</span>'
            f'{icon("down")}<select aria-label="{escape(label)}" data-go="">'
            + "".join(f'<option value="{escape(url)}"{" selected" if text == value else ""}>{escape(text)}</option>' for text, url in options)
            + "</select></label>")


def segmented_html(label: str, options: list[tuple[str, str]], value: str, cls: str = "") -> str:
    """The design's segmented switch (Annual | Quarterly); each button opens its URL. `options`: [(label, url)]."""
    return (f'<div class="dk-vswitch as-seg {cls}" role="group" aria-label="{escape(label)}">'
            + "".join(f'<button type="button" data-href="{escape(url)}"{" aria-current=\"true\"" if text == value else ""}>{escape(text)}</button>'
                      for text, url in options) + "</div>")


def filter_url(key: str, value: str) -> str:
    return here(**{key: None if value == FILTERS[key]["fallback"] else value})


def currencies(ticker: str) -> tuple[str, list[str]]:
    """(reported currency, currencies its figures can be shown in) from the company's income statement view."""
    control = ((data.load(f"v1/md/{ticker}/income_statement.annual") or {}).get("controls") or {}).get("currency_to_unified") or {}
    reported = control.get("value") or "USD"
    return reported, control.get("options") or [reported]


def header_html(route: str, e: dict, extra: str = "") -> str:
    """The entity header card (parts.tsx EntityHeader with AppShell.tsx Header's filters)."""
    level, viewing = e["level"], e["viewing"]
    period = "quarterly" if query("period") == "quarterly" else "annual"
    rng = query("range") if query("range") in ("3", "10", "all") else "5"
    adj = "nsa" if query("adj") == "nsa" else "sa"
    options = lambda key, labels: [(text, filter_url(key, value)) for value, text in labels.items()]
    filters = {
        "company": segmented_html("Period basis", options("period", FILTERS["period"]["company"]), FILTERS["period"]["company"][period], "pv-seg")
        + pill_html("Range", FILTERS["range"]["labels"][rng], options("range", FILTERS["range"]["labels"]))
        + currency_pill(e["ticker"]) if level == "company" else "",
        "sector": pill_html("Period", FILTERS["period"]["sector"][period], options("period", FILTERS["period"]["sector"])),
        "macro": pill_html("Adjustment", FILTERS["adj"]["labels"][adj], options("adj", FILTERS["adj"]["labels"])),
    }[level]
    name, bare, dashboard = viewing["name"], route in NO_FILTERS, ""
    if level == "company":
        meta, note, bare = e["company"]["line"], f"Filters apply on every {name} page", False
        dashboard = (f'<div class="pv-dashwrap"><a class="pv-dashbtn" href="{escape(href("/market-data", ticker=e["ticker"]))}" target="_blank" rel="noopener"'
                     f' title="{escape(name)}’s one-page dashboard, to read or download as a PDF">{icon("dashboard")}<span>Company dashboard</span>'
                     f'{icon("external")}<span class="dk-sr"> (opens in a new tab)</span></a></div>')
    else:
        size = f" · {data.company_count(e['size'])}" if e["size"] else ""
        meta = f"Sector{size}" if level == "sector" else "Macro · US retail economy"
        note = f"Filters apply on every {'Sector' if level == 'sector' else 'Macro'} page"
    save = ""
    if e["known"]:
        save = (f'<div class="pv-view__save"><button class="dk-btn dk-btn--outline pv-save" type="button" data-act="save"'
                f' data-title="{escape(e["title"])}" data-kind="{level}" data-name="{escape(name)}" data-url="{escape(e["here"])}"'
                f' aria-pressed="false">{icon("bookmark")}Save view</button></div>')
    head = (f'<section class="{"pv-view pv-view--nof" if bare else "pv-view"}" aria-labelledby="pv-view-n"><span class="dk-sr">Viewing</span>'
            f'<div class="pv-view__id"><div class="pv-view__tx"><p class="pv-view__n"><span id="pv-view-n">{escape(name)}</span></p>'
            f'<p class="pv-view__m">{escape(meta)}</p></div>{dashboard}{save if bare else ""}</div>')
    if not bare:
        head += (f'<div class="pv-view__row"><p class="pv-view__note">{escape(note)}</p>'
                 f'<div class="dk-filters as-filters pv-view__f" role="group" aria-label="{escape(f"Filters for {name}, kept on every {name} page")}">'
                 f'{filters}{extra}</div>{save}</div>')
    return head + "</section><script>window.bip?.syncSave?.()</script>"


def currency_pill(ticker: str) -> str:
    """The company header's Currency filter (?cur=EUR; the reported currency is left out of the URL)."""
    reported, choices = currencies(ticker)
    shown = query("cur").upper() if query("cur").upper() in choices else reported
    return pill_html("Currency", shown, [(c, here(cur=None if c == reported else c)) for c in choices])


def lookup(kind: str, company_page: str = "financials") -> None:
    """The search box of the Company and Sector pages with nothing chosen: `kind` "company" or "sector"."""
    LOOKUP(key="bip_lookup", data={
        "kinds": [kind], "companyPage": company_page, "sectors": [{"name": s["name"], "companies": s["companies"]} for s in data.sectors()],
        "label": f"Look up a {kind}", "placeholder": "Target, TGT, Starbucks…" if kind == "company" else "Food Retail, Coffee & Beverage…"})


def shell(current, pages, auth: dict) -> None:
    """Draws the frame (rail, sidebar) and, on Macro/Sector/Company pages, the entity header; follows a link clicked on
    the last run. Called by bip_app.py before the page runs."""
    st.html(BOOT % json.dumps([["bip-design", static_url("app/design.css")], ["bip-css", static_url("bip.css")]]),
            unsafe_allow_javascript=True)
    st.session_state["bip-page"] = current.url_path
    route = ROUTE_OF[current.url_path]
    params = st.query_params.to_dict()
    e = entity(route, params)
    me = data.me(auth)
    sent = st.session_state.get("bip-companies-sent")
    state = FRAME(key="bip_frame", on_nav_change=lambda: None, on_feedback_change=lambda: None, data={
        "route": route, "query": params, "me": me, "level": e["level"], "here": e["here"], "ticker": e["ticker"],
        "viewing": e["viewing"], "companyPage": e["company_page"], "keep": e["keep"], "companySector": e["company_sector"],
        "recent": e["recent"], "sectors": [{"name": s["name"], "companies": s["companies"]} for s in data.sectors()],
        "watchlists": data.watchlists(me["email"]), "companies": None if sent else data.companies(),
    })
    st.session_state["bip-companies-sent"] = True
    if state.feedback:
        send_feedback(me["email"], state.feedback)
    if state.nav:
        follow(state.nav, current, pages)
    st.session_state["bip-entity"] = e
    st.session_state["bip-route"] = route
    st.session_state["bip-header-extra"] = []
    # a container keeps the last run's header on screen until this run's replaces it (st.empty would blank it first)
    st.session_state["bip-header"] = st.container()
    st.session_state["bip-header-drawn"] = not (e["viewing"] and e["level"])
    if problem := data.source_problem():                # every page would be empty: say why, once, at the top
        print(f"[BIP] data source: {problem}", flush=True)
        st.error(problem, icon=":material/cloud_off:")
    if route not in PAGE_FILTERS:
        draw_header()


def send_feedback(email: str, raw: str) -> None:
    """Send feedback from the rail: written to the server log (the /logs page) until it has a destination."""
    from utils.server_logger import log_warning
    try:
        sent = json.loads(raw)
        log_warning(f"[FEEDBACK] user={email} | kind={sent.get('kind', '')} | page={sent.get('page', '')} | {sent.get('text', '')[:4000]!r}")
        st.toast("Thanks. Your feedback was sent.", icon=":material/check:")
    except (TypeError, ValueError):
        st.toast("Your feedback could not be sent. Please try again.", icon=":material/error:")


def draw_header() -> None:
    if st.session_state.get("bip-header-drawn"):
        return
    st.session_state["bip-header-drawn"] = True
    with st.session_state["bip-header"]:
        st.html(header_html(st.session_state["bip-route"], st.session_state["bip-entity"], "".join(st.session_state["bip-header-extra"])),
                unsafe_allow_javascript=True)


def header_filter(markup: str) -> None:
    """A page's own filter in the entity header, after the level's filters (Next.js HeaderFilter; the Sector page's
    Companies pill). `markup`: e.g. pill_html(...). Only on a route listed in PAGE_FILTERS, early in the page: the header
    waits for it and is drawn once, with it."""
    st.session_state.setdefault("bip-header-extra", []).append(markup)
    draw_header()


def footer() -> None:
    """The quiet footer (Footer.tsx): the app's footer link columns (Quick links gated for this viewer, as the app's
    own footer), copyright and legal links. Draws the header if the page never called header_filter."""
    draw_header()
    parts = data.footer((st.session_state.get("auth_data") or {}).get("user_email", ""))
    if not parts["columns"]:
        return

    def anchor(link: dict) -> str:
        if link["href"].startswith("/"):
            path, _, q = link["href"].partition("?")
            return f'<a href="{escape(href(LOCAL_PAGES.get(path, "/")) + ("?" + q if q else ""))}">{escape(link["text"])}</a>'
        return (f'<a href="{escape(link["href"])}" target="_blank" rel="noopener">{escape(link["text"])}'
                f'<span class="dk-sr"> (opens in a new tab)</span></a>')
    cols = "".join(f'<nav aria-label="{escape(c["title"])}"><h2>{escape(c["title"])}</h2><ul>'
                   + "".join(f"<li>{anchor(link)}</li>" for link in c["links"]) + "</ul></nav>" for c in parts["columns"])
    legal = (f'<span>© {escape(re.sub(r"^©\s*", "", parts["copyright"]))}</span>' if parts["copyright"] else "") + \
        "".join(anchor(link) for link in parts["legal"])
    with st.container(key="bip-foot"):
        st.html(f'<footer class="bip-foot"><div class="bip-foot__cols">{cols}</div><p class="bip-foot__legal">{legal}</p></footer>')


# ── page parts ───────────────────────────────────────────────────────────────────────────────────────────────────────
def page_title(title: str, sub: str = "", entity_name: str = "", actions: str = "", jump: list[tuple[str, str]] | None = None,
               jump_label: str = "On this page") -> None:
    """The page title under the header (parts.tsx PageTitle): h1, one-line description, controls on the right
    (`actions`: segmented_html / pill_html markup) and a row of links under it (`jump=[("Key stats", "#f-key")]` or
    other pages' URLs, named by `jump_label`)."""
    sr = f'<span class="dk-sr">{escape(entity_name)}: </span>' if entity_name else ""
    acts = f'<div class="pv-title__acts">{actions}</div>' if actions else ""
    jumps = (f'<div class="pv-jump"><nav class="as-jump" aria-label="{escape(jump_label)}">'
             + "".join(f'<a href="{escape(url)}">{escape(n)}</a>' for n, url in jump) + "</nav></div>") if jump else ""
    st.html(f'<div class="pv-title"><div class="pv-title__tx"><h1>{sr}{cell_html(title)}</h1><p class="pv-title__d">{cell_html(sub) if sub else "&nbsp;"}</p></div>{acts}</div>{jumps}')


def delta_html(value: str, direction: str, rest: str = "") -> str:
    """A change figure with its triangle (parts.tsx Delta): `delta_html("+0.4%", "up", " on September")`."""
    d = ICONS["deltaUp" if direction == "up" else "deltaDown"]
    return (f'<span class="dk-delta dk-delta--{direction}"><i class="dk-delta__g" data-svg="{d}"></i>'
            f'<span class="dk-delta__n">{escape(value)}</span>{f"<span class=dk-delta__r>{escape(rest)}</span>" if rest else ""}</span>')


def metric_strip(label: str, metrics: list[dict], strip_id: str = "", fig: str = "") -> None:
    """The row of figures (parts.tsx MetricStrip + MetricCard). Each metric: {"label", "value", "delta": ("−1.8%",
    "down") or None, "delta_label": "vs a year ago", "note"}; a missing value shows "—". `fig="s"`: smaller figures."""
    cells = ""
    for m in metrics:
        tail = ""
        if m.get("delta"):
            tail = f'<p class="pv-q">{delta_html(*m["delta"])}<span class="pv-q__l">{escape(m.get("delta_label", "vs a year ago"))}</span></p>'
        elif m.get("note") is not None:
            tail = f'<p class="a2-kpi__d pv-d">{cell_html(m["note"])}</p>'
        size = len(str(m.get("value") or ""))
        fit = ' data-fit="l"' if size > 15 else ' data-fit="m"' if size > 11 else ""   # long figures step down to fit the card
        cells += (f'<div class="a2-kpi__c"><p class="a2-kpi__k">{cell_html(m["label"])}</p>'
                  f'<p class="a2-kpi__n"{fit}><b>{cell_html(m.get("value"))}</b></p>{tail}</div>')
    st.html(f'<section class="a2-kpi pv-kpi"{f" id={escape(strip_id)}" if strip_id else ""}{f" data-fig={escape(fig)}" if fig else ""} aria-label="{escape(label)}"><div class="a2-kpi__g">{cells}</div></section>')


def card_key(title: str) -> str:
    return "bipcard-" + re.sub(r"[^a-z0-9]+", "-", str(title).lower()).strip("-")


@contextlib.contextmanager
def card(title: str, *, key: str | None = None, sub: str = "", note: str = "", action: str = "",
         download: dict | None = None, anchor: str = "", fold: bool = False, open: bool = True, cls: str = ""):
    """A design card (parts.tsx Card) holding any Streamlit elements: `with ui.card("Retail sales"): ui.line_chart(...)`.
    `action`: markup at the right of the title (a link, segmented_markup); `download`: {"data": bytes|str|callable,
    "file_name", "mime"} puts the card's download icon in its title row; `note`: the source line under the card (str or
    Html); `anchor`: an id the sidebar's #links land on; `fold=True`: the foldable card (title + `sub`, Hide/Show,
    chevron; `open` = starts open; CSS only, no rerun); `cls`: extra design class ("as-macro"). Key must be unique on
    the page (default from the title). Lay cards side by side with st.columns, a page's cards in ui.grid()."""
    key = key or card_key(title)
    marks = " ".join(x for x in ("bip-card", "bip-card--fold" if fold else "", "bip-card--dl" if download else "",
                                 *(f"bip-cls-{c}" for c in cls.split())) if x)
    with st.container(key=key):
        st.html(f'<span class="bip-card-mark {marks}" hidden></span>')   # the classes the card's CSS reads (Streamlit containers take no class)
        if fold:
            st.html(f'<input type="checkbox" class="bip-foldbox" id="{key}-open"{" checked" if open else ""}>'
                    f'<label class="as-fold__sum" for="{key}-open"{f" id={escape(anchor)}" if anchor else ""}><span class="as-fold__t">'
                    f'<span class="as-fold__h">{cell_html(title)}</span>{f"<span class=as-fold__s>{cell_html(sub)}</span>" if sub else ""}</span>'
                    f'<span class="as-fold__hint" data-open="Hide" data-closed="Show"></span>{icon("down", "as-fold__chev")}</label>')
        else:
            st.html(f'<header class="dk-card__head"{f" id={escape(anchor)}" if anchor else ""}><h2>{cell_html(title)}</h2>'
                    f'{f"<span class=bip-card__sub>{cell_html(sub)}</span>" if sub else ""}{action}</header>')
        if download:   # parts.tsx: aria-label "Download <title>", the design's download icon (drawn by bip.css), title "Download"
            name = f"Download {title}" if type(title) is str else "Download this card"
            st.download_button(name, download["data"], file_name=download["file_name"], mime=download.get("mime"),
                               key=f"{key}--download", on_click="ignore", help="Download")
        yield
        if note:
            st.html(f'<p class="dk-card__src dx-note">{cell_html(note)}</p>')


def grid(key: str = "bip-grid"):
    """The page's card grid (Next.js .dk-pgrid): cards inside sit space-4 apart, the grid space-6 below the title.
    `with ui.grid(): ...`"""
    return st.container(key=key if key.startswith("bip-grid") else f"bip-grid-{key}")


class Html(str):
    """A table cell or label that is already markup (not escaped): `Html(delta_html("+2%", "up"))`."""


def cell_html(value) -> str:
    if value is None or value == "":
        return "—"
    return value if isinstance(value, Html) else escape(str(value))


def data_table(label: str, columns: list, rows: list, fold: dict | None = None, key: str = "") -> None:
    """The design's table (parts.tsx DataTable): hairline rows, numbers right-aligned in tabular figures, the first
    column sticky while it scrolls sideways.
    columns: labels (every column after the first is numeric) or (label, numeric) pairs.
    rows: lists of cells (the first is the row header); {"cells", "class": "a2-me", "detail": True}; {"group": "Next"}.
    fold: {"after": 4, "show": "Show 8 earlier months", "hide": "Hide earlier months"} folds rows past `after` and rows
    marked detail behind a button (CSS only, no rerun)."""
    cols = [(c[0], c[1]) if isinstance(c, tuple) else (c, i > 0) for i, c in enumerate(columns)]
    table_id = key or re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    head = "".join(f'<th scope="col"{" class=num" if num else ""}>{cell_html(text)}</th>' for text, num in cols)
    body, seen, folded = "", 0, 0
    for r in rows:
        if isinstance(r, dict) and "group" in r:
            hidden = bool(fold and r.get("detail"))
            folded += hidden
            body += f'<tr class="dk-rows__group{" dx-detail" if hidden else ""}"><th scope="rowgroup" colspan="{len(cols)}">{cell_html(r["group"])}</th></tr>'
            continue
        cells = r["cells"] if isinstance(r, dict) else r
        hidden = bool(fold) and ((isinstance(r, dict) and r.get("detail")) or (fold.get("after") is not None and seen >= fold["after"]))
        seen += 1
        folded += hidden
        cls = " ".join(x for x in ((r.get("class", "") if isinstance(r, dict) else ""), "dx-detail" if hidden else "") if x)
        body += (f'<tr{f" class={chr(34)}{cls}{chr(34)}" if cls else ""}><th scope="row">{cell_html(cells[0])}</th>'
                 + "".join(f'<td{" class=num" if cols[j + 1][1] else ""}>{cell_html(v)}</td>' for j, v in enumerate(cells[1:]) if j + 1 < len(cols))
                 + "</tr>")
    toggle = more = ""
    if fold and folded:
        toggle = f'<input type="checkbox" class="bip-fold" id="{table_id}-fold">'
        more = (f'<label class="dx-more" for="{table_id}-fold"><span class="bip-fold__show">{escape(fold["show"])}</span>'
                f'<span class="bip-fold__hide">{escape(fold["hide"])}</span>{icon("down")}</label>')
    st.html(f'<div class="bip-table">{toggle}<div class="dk-tablewrap" role="region" aria-label="{escape(label)}, scrolls sideways" tabindex="0">'
            f'<table class="dk-rows as-table{" dx-fold" if fold else ""}" id="{table_id}"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>{more}</div>')


def options_of(options) -> list[tuple[str, str]]:
    """[(value, label)] from labels, (value, label) pairs or a {value: label} dict."""
    if isinstance(options, dict):
        return list(options.items())
    return [(o, o) if isinstance(o, str) else (o[0], o[1]) for o in options]


def choice(param: str, options, default: str) -> str:
    """The value of a query param among `options`' values, else `default`."""
    value = query(param, default)
    return value if value in {v for v, _ in options_of(options)} else default


def segmented(label: str, options, param: str, default: str, cls: str = "", show: bool = True) -> str:
    """A segmented switch bound to the query param `param` (Next.js Segmented + useChoose): returns the current value;
    pressing a button reruns the page with the new value in the URL (the default is left out of it). `show=False`
    only reads the value (draw it with segmented_markup, e.g. in page_title's actions)."""
    value = choice(param, options, default)
    if show:
        st.html(segmented_markup(label, options, param, default, cls))
    return value


def segmented_markup(label: str, options, param: str, default: str, cls: str = "") -> str:
    value = choice(param, options, default)
    opts = options_of(options)
    return segmented_html(label, [(text, here(**{param: None if v == default else v})) for v, text in opts],
                          dict(opts)[value], cls)


def range_pill(label: str, options, param: str, default: str, cls: str = "", show: bool = True) -> str:
    """A dropdown pill bound to the query param `param` (Next.js Pill): returns the current value; choosing an
    option reruns the page with it in the URL. `cls="pv-pagepill"` beside a page title; `show=False` as segmented."""
    value = choice(param, options, default)
    if show:
        st.html(range_pill_markup(label, options, param, default, cls))
    return value


def range_pill_markup(label: str, options, param: str, default: str, cls: str = "") -> str:
    value = choice(param, options, default)
    opts = options_of(options)
    return pill_html(label, dict(opts)[value], [(text, here(**{param: None if v == default else v})) for v, text in opts], cls)


def chart(kind: str, key: str, height: int, **props) -> None:
    # the box takes its content's height: the inline svg plus its line's descent, 4 px more than the svg, as in Next.js
    CHART(key=key, data={"kind": kind, "height": height, **props})


def line_chart(a: list, labels: list, *, key: str, b: list | None = None, titles: list | None = None, unit: str = "",
               fmt: dict | str | None = None, every: int = 1, label_a: str = "", label_b: str = "", name_a: str = "",
               name_b: str = "", height: int = 200, label: str = "") -> None:
    """One line (charcoal) with an optional dashed comparison, three gridlines, last points marked and labelled, hover
    and arrow-key tooltip with the exact value (charts.tsx LineChart). `unit`: "%", "$" or ""; `fmt`: the tooltip's
    value text (see FORMAT in static/chart.js: {"prefix", "suffix", "digits", "sign"} or "usd" | "int" | "%" | "$")."""
    chart("line", key, height, a=a, b=b, labels=labels, titles=titles, unit=unit, format=fmt, every=every, labelA=label_a,
          labelB=label_b, nameA=name_a or label_a, nameB=name_b or label_b, label=label)


def bar_chart(values: list, labels: list, *, key: str, titles: list | None = None, floor: float = 0, every: int = 1,
              show_values: bool = True, fmt: dict | str | None = None, height: int = 200, label: str = "") -> None:
    """Bars in the one chart ink; the first and last carry a value label; values under `floor` hang below the axis
    (charts.tsx BarChart)."""
    chart("bar", key, height, values=values, labels=labels, titles=titles, floor=floor, every=every, showValues=show_values,
          format=fmt, label=label)


def forecast_chart(labels: list, actual: list, forecast: list, *, key: str, low: list | None = None, high: list | None = None,
                   fmt: dict | str | None = None, ends: bool = True, height: int = 360, label: str = "") -> None:
    """Actual (solid, filled points) then forecast (dashed, hollow points) with an optional low–high band, the first and
    last values printed where they are clear of the lines (charts.tsx ForecastChart)."""
    chart("forecast", key, height, labels=labels, actual=actual, forecast=forecast, low=low, high=high, format=fmt, ends=ends, label=label)


def stacked_bar_chart(labels: list, series: list[dict], *, key: str, fmt: dict | str | None = None, height: int = 300, label: str = "") -> None:
    """Stacked bars, one ink in falling strengths, totals above, parts named at the right with their share of the last
    bar (charts.tsx StackedBarChart). `series`: [{"name", "values"}], biggest first."""
    chart("stacked", key, height, labels=labels, series=series, format=fmt, label=label)


def csv_bytes(rows: list[list]) -> bytes:
    """Rows (the first is the header) as CSV byte for byte as the Next.js downloadCsv writes it: BOM, CRLF between
    rows (none after the last), a cell quoted only when it holds a comma, quote or line break."""
    def cell(v) -> str:
        t = "" if v is None else str(v)
        return '"' + t.replace('"', '""') + '"' if re.search(r'[",\r\n]', t) else t
    return ("\ufeff" + "\r\n".join(",".join(cell(v) for v in r) for r in rows)).encode("utf-8")


def excel_bytes(sheets: dict[str, list[list]]) -> bytes:
    """Rows per sheet name (the first row is the header) as an .xlsx file."""
    from openpyxl import Workbook
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name[:31])
        for r in rows:
            sheet.append(list(r))
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def download_csv(label: str, file_name: str, rows, key: str) -> None:
    """A CSV download button (deferred: `rows` may be a function returning the rows); no rerun on click."""
    st.download_button(label, (lambda: csv_bytes(rows())) if callable(rows) else csv_bytes(rows), file_name=file_name,
                       mime="text/csv", key=key, on_click="ignore", icon=":material/download:")


def download_excel(label: str, file_name: str, sheets, key: str) -> None:
    """An Excel download button (deferred: `sheets` may be a function); no rerun on click. For a published .xlsx
    (v1/md/<T>/<tab>.<period>.xlsx) pass its bytes: data.pub_path(...).read_bytes."""
    payload = sheets if isinstance(sheets, (bytes, bytearray)) else (lambda: excel_bytes(sheets())) if callable(sheets) else excel_bytes(sheets)
    st.download_button(label, payload, file_name=file_name, key=key, on_click="ignore", icon=":material/download:",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def sources(notes: list[tuple[str, str]], source: str = "", next_release: str = "", file: bool = False) -> None:
    """"Sources and notes" (parts.tsx Sources): one line per figure, then a source line with the next release."""
    items = "".join(f"<li><b>{cell_html(w)}</b><span>{cell_html(f)}</span></li>" for w, f in notes)
    out = f'<section class="dx-src" aria-labelledby="dx-src-h"><h2 id="dx-src-h">{icon("info")}Sources and notes</h2><ul>{items}</ul></section>'
    if source or next_release:
        out += (f'<p class="{"as-filings" if file else "as-filings a2-src"}">{icon("file") if file else ""}<span>{cell_html(source)}</span>'
                + (f'<span class="as-next">{icon("calendar")}{escape(next_release)}</span>' if next_release else "") + "</p>")
    st.html(out)


def stub(title: str) -> None:
    """What a page shows until its agent builds it."""
    page_title(title, "Being built")
