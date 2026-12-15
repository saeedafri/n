"""Data for the BIP pages, identical to the Next.js app's.

`load(name)` answers a name the Next.js app fetches ("v1/macro/overview.sa", "v1/md/TGT/key_stats.annual") from
bip/store.py, which MIP builds itself from the market-data database (read-only); downloads (`published_file`) are built
on click. BIP_DATA=files reads BIP-NextJs's prebuilt files instead (BIP_PUBLISH_DIR), the oracle for parity tests.
Live answers (admin, watch lists): BIP's own Python functions compiled from its source (bip/vendor without the repo).
"""
from __future__ import annotations

import gzip
import json
import os
import re
import sys
import threading
import time
from html import unescape
from pathlib import Path
from urllib.parse import quote

import streamlit as st

from bip import store

BIP_REPO = Path(os.environ.get("BIP_REPO") or Path.home() / "All-Code-Base" / "BIP-NextJs")
if not BIP_REPO.exists():
    BIP_REPO = Path(__file__).parent / "vendor"     # the few BIP files this app reads (admin, watch lists, tables_of)
PUB = Path(os.environ.get("BIP_PUBLISH_DIR") or Path.home() / "All-Code-Base" / "BIP-NextJs" / ".local" / "pub")
FILES = os.environ.get("BIP_DATA", "") == "files"
# the BIP code bundled in vendor/ first: a local BIP-NextJs checkout must never stand in for it (its api/ is another version)
for _path in (Path(__file__).parent / "vendor", BIP_REPO):
    if str(_path) not in sys.path:
        sys.path.append(str(_path))
# BIP's api/db.py reads DB_*; this app's .env names them STG_DB_* (the mapping BIP's deploy/dev_env.sh makes)
for _name in ("HOST", "PORT", "NAME", "USER", "PASSWORD"):
    if os.environ.get(f"STG_DB_{_name}"):
        os.environ.setdefault(f"DB_{_name}", os.environ[f"STG_DB_{_name}"])
if (BIP_REPO / "vendor" / "mip" / "app" / "DigiCertGlobalRootG2.crt.pem").exists():
    os.environ.setdefault("SSL_CA", str(BIP_REPO / "vendor" / "mip" / "app" / "DigiCertGlobalRootG2.crt.pem"))

os.environ.setdefault("BIP_APP_DIR", str(Path(__file__).resolve().parents[1]))   # api.app_code, if a page loads it: this app's code

TTL_S = 300


def pub_path(name: str) -> Path:
    """A BIP prebuilt file's path (BIP_DATA=files): `pub_path("v1/md/TGT/income_statement.annual.xlsx")`."""
    return PUB / name


def published_file(name: str):
    """A download (`"v1/md/TGT/income_statement.annual.xlsx"`) as a function returning its bytes, built on click; None
    when there is nothing to download."""
    if FILES:
        path = pub_path(name)
        return path.read_bytes if path.exists() else None
    return store.file(name)


@st.cache_data(max_entries=512, ttl=TTL_S, show_spinner=False)
def read_json(path: str, mtime: float):
    return json.loads(gzip.decompress(Path(path).read_bytes()))


def load(name: str, default=None):
    """The doc for a name the Next.js app fetches, its URL path without `.json.gz`: `load("v1/macro/overview.sa")`,
    `load("v1/md/TGT/key_stats.annual")`. `default` when there is none."""
    if not FILES:
        found = store.get(name)
        return default if found is None else found
    path = PUB / f"{name}.json.gz"
    try:
        return read_json(str(path), path.stat().st_mtime)
    except FileNotFoundError:
        return default


PREPARING_NOTE = '<p class="dx-note" role="status">Preparing data…</p>'


def preparing(name: str | None = None) -> bool:
    """True when this page run read `name` (None: any name) that the builder process has not written yet: the page
    reruns when it lands (bip_app.py), so it shows "—" and PREPARING_NOTE, never an error."""
    checks = getattr(store.WAITING, "checks", {})
    return bool(checks) if name is None else name in checks


def source_problem() -> str:
    """Why BIP's data can't be read, in words an admin can act on; "" when it can."""
    return f"BIP_DATA=files, but {PUB} is not on this server." if FILES and not PUB.exists() else ""


def companies() -> list[dict]:
    """[{"t": ticker, "n": name}], the company list every picker searches."""
    return load("v1/companies", [])


def sectors() -> list[dict]:
    """[{"name", "slug", "companies", "group"}] (GET /api/v1/sectors)."""
    return (load("v1/sectors") or {}).get("sectors", [])


def find_companies(text: str, limit: int = 50) -> list[dict]:
    """Exact ticker first, then tickers or names starting with the text, then containing it (CompanySearch.tsx)."""
    query = text.strip().lower()
    if not query:
        return companies()[:limit]
    exact, starts, contains = [], [], []
    for c in companies():
        ticker, name = c["t"].lower(), c["n"].lower()
        if ticker == query:
            exact.append(c)
        elif ticker.startswith(query) or name.startswith(query):
            starts.append(c)
        elif query in ticker or query in name:
            contains.append(c)
    return (exact + starts + contains)[:limit]


def company_count(n: int) -> str:
    return f"{n:,} {'company' if n == 1 else 'companies'}"


@st.cache_resource
def bip_code(file: str, names: tuple[str, ...]) -> dict:
    """Top-level names (functions, classes, constants) from a BIP source file, compiled from its source without importing
    the module: api/main.py through api.app_code blocks streamlit, pandas and sqlalchemy imports for the whole process
    and puts vendor/mip/app first on sys.path; api/signin.py needs starlette, which MIP does not install;
    publisher/engine.py imports the whole publisher. `bip_code("api/main.py", ("user_watchlists",))["user_watchlists"]`."""
    import ast
    from html.parser import HTMLParser
    from api import db
    path = BIP_REPO / file
    named = lambda n: [n.target] if isinstance(n, ast.AnnAssign) else getattr(n, "targets", [])
    nodes = [n for n in ast.parse(path.read_text()).body
             if getattr(n, "name", "") in names or any(getattr(t, "id", "") in names for t in named(n))]
    scope = {"os": os, "re": re, "time": time, "threading": threading, "db": db, "HTMLParser": HTMLParser}
    exec(compile(ast.Module(nodes, []), str(path), "exec"), scope)
    return scope


ADMIN_EMAIL = "mohdsaeedafri@coresight.com"   # the only BIP admin (the Logs menu and page)


def is_admin(email: str) -> bool:
    return (email or "").strip().lower() == ADMIN_EMAIL


def me(auth: dict) -> dict:
    """Who is signed in, as GET /api/v1/me answers: {"email", "name", "admin"}."""
    email = (auth or {}).get("user_email", "")
    return {"email": email, "name": (auth or {}).get("user_display_name", ""), "admin": is_admin(email)}


def tables_of(blocks: list) -> list:
    """Every table's cell texts in a view's blocks (BIP publisher/engine.py tables_of)."""
    return bip_code("publisher/engine.py", ("TableText", "tables_of"))["tables_of"](blocks)


@st.cache_data(max_entries=256, ttl=120, show_spinner=False)
def watchlists(email: str) -> list[dict]:
    """The user's watch lists (GET /api/v1/watchlists): id, name, label, companies, href (News for that list)."""
    if not email:
        return []
    try:
        rows = bip_code("api/main.py", ("WATCHLIST_SQL", "WATCHLISTS", "WATCHLIST_TTL_S", "user_watchlists"))["user_watchlists"](email)
    except Exception:
        return []
    return [{"id": w["id"], "name": w["name"], "label": w["label"],
             "companies": int(m[1]) if (m := re.search(r"\((\d+) compan", w["label"])) else 0,
             "href": "/news?wl=" + quote(w["label"], safe="-_.!~*'()")}
            for w in rows]


def html_text(fragment: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def links_in(fragment: str) -> list[dict]:
    return [{"text": html_text(text), "href": href} for href, text in re.findall(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', fragment, re.S)
            if html_text(text) and href and href != "#"]


@st.cache_data(max_entries=4, ttl=TTL_S, show_spinner=False)
def footer_parts(html: str) -> dict:
    columns = []
    for block in re.split(r'<div class="footer-col-nav"', html)[1:]:
        head = re.search(r'footer-nav-header[^>]*>(.*?)</', block, re.S)
        title = html_text(re.sub(r"<br\s*/?>", " ", head[1])) if head else ""
        links = links_in(block.split("footer-nav-links", 1)[-1].split("</div>", 1)[0])
        if links:
            columns.append({"title": title[:1].upper() + title[1:].lower(), "links": links})
    legal = re.search(r'class="footer-legal-row[^"]*"[^>]*>(.*?)</div>', html, re.S)
    copyright = re.search(r'class="footer-copyright-centered[^"]*"[^>]*>(.*?)</div>', html, re.S)
    return {"columns": columns, "legal": links_in(legal[1]) if legal else [],
            "copyright": html_text(copyright[1]) if copyright else ""}


GATED_LINKS = {"/company_filings_add_files", "/retailer_adding", "/forecasting", "/access_management"}


@st.cache_data(max_entries=64, ttl=60, show_spinner=False)
def viewer_links(email: str) -> list[dict]:
    """The Quick links only some viewers get, decided as the app's own footer decides them
    (components/navigation.py render_coresight_footer): Azure File Storage and Add Retailers on staging, Forecasting Admin
    and Access Management by role."""
    from components import navigation
    links = []
    if os.getenv("APP_ENV", "").strip().lower() == "staging":
        links.append({"text": "Azure File Storage", "href": "/company_filings_add_files"})
        if email.lower() in {e.lower() for e in navigation._RETAILER_ALLOWLIST}:
            links.append({"text": "Add Retailers", "href": "/retailer_adding"})
    if navigation._can_open_forecast_admin(email):
        links.append({"text": "Forecasting Admin", "href": "/forecasting"})
    if navigation._can_access_mgmt(email):
        links.append({"text": "Access Management", "href": "/access_management"})
    return links


def footer(email: str = "") -> dict:
    """The app's footer (GET /api/v1/footer) as {"columns": [{"title", "links"}], "legal": links, "copyright"}, its Quick
    links gated for this viewer (the published copy holds the links of whoever published it)."""
    parts = footer_parts((load("v1/footer") or {}).get("h", ""))
    gated = viewer_links(email) if email else []
    columns = [{**c, "links": [x for x in c["links"] if x["href"] not in GATED_LINKS] + (gated if c["title"] == "Quick links" else [])}
               for c in parts["columns"]]
    return {**parts, "columns": columns}


def short_name(full: str) -> str:
    """"Target Corporation" → "Target" (CompanyFrame.tsx shortName)."""
    return re.sub(r",?\s+(Inc|Corporation|Corp|Co|Company|Ltd|plc|Holdings?|Group)\b\.?", "", full, flags=re.I).strip() or full


def html_blocks(blocks: list):
    """Every HTML block of a Market Data view, rows and expanders included (company/data.ts htmlOf)."""
    for b in blocks:
        if b.get("t") == "html":
            yield b["h"]
        elif b.get("t") == "row":
            for col in b["cols"]:
                yield from html_blocks(col)
        elif b.get("t") == "expander":
            yield from html_blocks(b["blocks"])


@st.cache_data(max_entries=128, ttl=TTL_S, show_spinner=False)
def company_title(ticker: str) -> dict:
    """The entity header's text for a ticker (company/data.ts companyTitle + useCompanyTitle): name (short), full,
    sector, line ("Full name · sector · EXCHANGE: TICKER"), known (in the company list)."""
    listed = next((c["n"] for c in companies() if c["t"] == ticker), "")
    header = load(f"v1/md/{ticker}/header")
    if not header:
        full = listed or ticker
        return {"name": short_name(full), "full": full, "sector": "", "line": full, "known": bool(listed)}
    raw = (m[1].strip() if (m := re.search(r'company-name-dropdown">\s*<span>([^<]*)</span>', header.get("h", ""))) else ticker)
    m = re.match(r"^(.*?)\s*\((?:([A-Za-z.]+):)?([^)]+)\)$", raw)
    name, exchange, symbol = (m[1], m[2] or "", m[3]) if m else (raw, "", ticker)
    html = "".join(html_blocks((load(f"v1/md/{ticker}/company_profile.na") or {}).get("blocks", [])))
    found = re.search(r'info-label(?:-right)?"[^>]*>\s*Coresight Sector\s*</div>\s*<div class="info-value(?:-right)?"[^>]*>(.*?)</div>', html)
    sector = html_text(found[1]) if found else ""
    line = " · ".join(x for x in (name, sector, exchange and f"{exchange}: {symbol}") if x)
    return {"name": short_name(name), "full": name, "sector": sector, "line": line, "known": bool(listed)}
