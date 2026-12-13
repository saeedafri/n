"""BIP-next API: the requests nginx cannot answer from a published file.

Run by deploy/start.sh: gunicorn api.main:app -k uvicorn.workers.UvicornWorker -w 1 -b 127.0.0.1:8000
(local: uvicorn api.main:app --port 8000, from the bip-next folder).

Most traffic never reaches this process: nginx serves /api/v1/companies, /api/v1/md.css and every published
Market Data view straight from BIP_PUBLISH_DIR after asking /auth/check. This app answers:
  sign-in (/auth/*), /api/v1/me, /api/v1/freshness, /api/v1/logs, /api/v1/keys, /mcp,
  a view that has no file yet (first request after a data change, or a non-default unit/sort/date/currency):
  it asks the engine (publisher/engine.py, 127.0.0.1:8001), which renders it with the Streamlit page's own code.
It imports no pandas and no Streamlit, so it stays small (measured with the rest in docs/).
"""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import os
import re
import time
import http.client
import threading
from datetime import datetime, timezone
import urllib.parse
from collections import deque
from pathlib import Path

import duckdb
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

from api import mcp, metrics, people, screen, signin, sector, macro
from api import companies as company_screen
from api import app_code, ec, filings_native, news_native

HERE = Path(__file__).resolve().parents[1]
PUB = Path(os.environ.get("BIP_PUBLISH_DIR") or HERE / ".local" / "pub")
LOG_DIR = Path(os.environ.get("BIP_LOG_DIR") or HERE / ".local" / "logs")
ENGINE = os.environ.get("BIP_ENGINE_URL", "http://127.0.0.1:8001")
BUILD = os.environ.get("BIP_BUILD", "dev")
TABS = ["company_profile", "key_stats", "income_statement", "balance_sheet", "cash_flow", "ratios",
        "estimates", "forecasting", "segment_data", "ratings"]
VARIANT_KEYS = ("period", "units", "sort", "start", "end", "currency", "conversion", "asof_mode", "asof")
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
LOG_FILES = {"nginx": ["nginx-access.log", "nginx-error.log"], "api": ["api.log"], "engine": ["engine.log"],
             "container": ["container.log"], "console": ["console.log"]}
COMPANIES: dict = {"at": 0.0, "set": set(), "list": []}


def companies() -> list:
    if time.time() - COMPANIES["at"] > 300 or not COMPANIES["list"]:
        try:
            COMPANIES["list"] = json.loads(gzip.decompress((PUB / "v1" / "companies.json.gz").read_bytes()))
            COMPANIES["set"] = {c["t"] for c in COMPANIES["list"]}
            COMPANIES["at"] = time.time()
        except Exception:
            pass
    return COMPANIES["list"]


def known(ticker: str) -> bool:
    companies()
    return ticker in COMPANIES["set"]


def gz_file(path: Path, media: str = "application/json", request: Request | None = None) -> Response:
    """A published .gz file as the browser expects it, with the same ETag/304 rule nginx uses: the browser always
    asks "has it changed?" (no-cache) and gets 304 in microseconds when it has not."""
    st = path.stat()
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    src = {"X-BIP-Source": "file"}
    if request is not None and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache", **src})
    if request is not None and "gzip" not in request.headers.get("accept-encoding", ""):   # curl without --compressed
        return Response(gzip.decompress(path.read_bytes()), media_type=media, headers={"Cache-Control": "no-cache", "ETag": etag, **src})
    return Response(path.read_bytes(), media_type=media,
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding", **src})


ENGINE_CONN = threading.local()


class EngineError(Exception):
    def __init__(self, code: int, body: bytes):
        super().__init__(code)
        self.code, self.body = code, body


def engine(path: str, body: dict | None = None, timeout: int = 200):
    """One kept-alive connection per thread to the engine (a new TCP connection per call left thousands of
    TIME_WAIT sockets at load and starved the engine's database connections, measured 2026-11-20)."""
    host, port = urllib.parse.urlsplit(ENGINE).hostname, urllib.parse.urlsplit(ENGINE).port
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(2):                  # a kept connection the engine closed (restart): reconnect once
        conn = getattr(ENGINE_CONN, "c", None)
        if conn is None or conn.timeout != timeout:
            conn = ENGINE_CONN.c = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("POST" if data is not None else "GET", path, body=data, headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            raw = r.read()
        except TimeoutError:                  # the engine is working through others' requests: retrying only doubles it
            conn.close()
            ENGINE_CONN.c = None
            raise EngineError(503, b'{"detail": "Busy: please retry in a few seconds"}')
        except (http.client.HTTPException, OSError):
            conn.close()
            ENGINE_CONN.c = None
            if attempt:
                raise
            continue
        if r.status >= 400:
            raise EngineError(r.status, raw)
        return json.loads(raw)


class NotRendered(Exception):
    """The engine could not prepare the view; .args[0] is the reason to show."""


def render_file(body: dict) -> Path:
    """Ask the engine for a view; it answers with the file's path once the view (and its .xlsx) is on disk.
    One retry (a render that failed or whose worker was restarted). A 503 (short of memory) is not retried: its
    reason goes straight back to the page."""
    reason = "This view could not be prepared just now; please try again shortly."
    for _ in range(2):
        try:
            f = (PUB / engine("/render", body)["file"]).resolve()
            if PUB.resolve() in f.parents and f.exists():
                return f
        except EngineError as e:
            try:
                reason = json.loads(e.body).get("error") or reason
            except Exception:
                pass
            if e.code == 503:
                break
        except Exception:
            pass
    raise NotRendered(reason)


def view_path(ticker: str, tab: str, slug: str | None, q: dict) -> Path:
    """The file for a default view (slug, no controls) or a variant; rendered by the engine when missing."""
    if slug and not q:
        f = PUB / "v1" / "md" / ticker / f"{tab}.{slug}.json.gz"
        if f.exists():
            return f
        return render_file({"ticker": ticker, "tab": tab, "default": True,
                            "period": {"annual": "Annual", "quarterly": "Quarterly"}.get(slug)})
    return render_file({"ticker": ticker, "tab": tab, **q})


def guarded(handler, need=signin.user):
    """Run need(request) first (signed-in user, or admin); answer its 401/403/429 as JSON."""
    async def wrapped(request: Request):
        try:
            who = need(request)
        except HTTPException as e:
            return JSONResponse({"error": e.detail}, status_code=e.status_code)
        return await handler(request, who)
    return wrapped


# ── health ────────────────────────────────────────────────────────────────────
async def healthz(request: Request):
    return JSONResponse({"ok": True, "build": BUILD})


STATE_DIR = Path(os.environ.get("BIP_STATE_DIR") or HERE / ".local" / "state")


def components() -> dict:
    """Every part of BIP, each {"ok": bool, "detail": str}. `required` ones decide /readyz; the data ones report how
    far their first build has got (a new server prepares them in the background while it already serves)."""
    out: dict = {}

    def put(name, ok, detail="", required=True):
        out[name] = {"ok": bool(ok), "detail": str(detail)[:200], "required": required}

    put("api", True, f"build {BUILD}, pid {os.getpid()}")
    try:
        st = engine("/status", None, 3)
        put("engine", True, f"busy: {st.get('busy') or 'idle'}; worker {st.get('worker')}")
    except Exception as e:
        st = {}
        put("engine", False, type(e).__name__)
    try:
        from api import db
        row = db.fetch_all("SELECT CURRENT_USER(), @@hostname")[0]
        put("database", True, f"{row[0]} on {os.environ.get('DB_HOST', '')}")
    except Exception as e:
        put("database", False, f"{type(e).__name__}: {e}")
    try:
        secret_ok = bool(signin.secret())
    except RuntimeError:
        secret_ok = False
    cip = signin.via_cip() and len(os.environ.get("CIP_SESSION_SECRET", "")) >= 32
    oidc = bool(os.environ.get("BIP_OIDC_ISSUER") and os.environ.get("BIP_OIDC_CLIENT_ID"))
    put("sign_in", secret_ok and (oidc or cip or os.environ.get("BIP_DEMO_LOGIN") == "1"),
        f"session secret {'set' if secret_ok else 'MISSING'}; {'CIP sign-in' if cip else 'OIDC' if oidc else 'demo login' if os.environ.get('BIP_DEMO_LOGIN') == '1' else 'NO sign-in method'}")
    put("web_app", (HERE / "www" / "bip" / "market-data.html").exists() or (HERE / "web" / "out" / "market-data.html").exists(),
        "static pages built")
    put("mcp_and_api_keys", True, "POST /bip/mcp, /bip/api/v1/keys (admins)")
    mirror = STATE_DIR / "news_mirror.json"
    try:
        m = json.loads(mirror.read_text())
        done = {k: v.get("complete") == "1" for k, v in m.items() if isinstance(v, dict) and "complete" in v}
        put("search_copy", all(done.values()) and bool(done), f"complete: {done}", required=False)
    except Exception:
        put("search_copy", False, "not built yet (first copy ~15 min)", required=False)
    for name in ("companies", "keydevs", "people"):
        try:
            put(f"screening_{name}", screen.dataset(name).exists(), str(screen.dataset(name).name), required=False)
        except Exception as e:
            put(f"screening_{name}", False, f"not built yet ({type(e).__name__})", required=False)
    md = PUB / "v1" / "md"
    n = sum(1 for d in md.iterdir() if d.is_dir()) if md.exists() else 0
    put("market_data", (PUB / "v1" / "companies.json.gz").exists() and n > 0, f"{n} companies prepared of {len(companies())}",
        required=False)
    put("calendar", (PUB / "v1" / "calendar" / "meta.json.gz").exists(), "events per year", required=False)
    put("exchange_rates", any((PUB / "v1" / "fx").glob("*.json.gz")) if (PUB / "v1" / "fx").exists() else False, "", required=False)
    put("filings_storage", bool(os.environ.get("AZURE_STORAGE_ACCOUNT_NAME") and (os.environ.get("AZURE_STORAGE_ACCOUNT_KEY")
                                or os.environ.get("AZURE_STORAGE_CONNECTION_STRING"))), "Azure Blob settings", required=False)
    return out


async def readyz(request: Request):
    parts = await run_in_threadpool(components)
    ready = all(v["ok"] for v in parts.values() if v["required"])
    return JSONResponse({"ready": ready, "build": BUILD, "components": parts}, status_code=200 if ready else 503)


# ── data ──────────────────────────────────────────────────────────────────────
WARMED: dict[str, float] = {}


def warm_user(email: str) -> None:
    """Right after a user arrives: the reads every page makes for them (watchlists, role, page access) are made at
    once by the read-ahead process (engine /prefetch-user), and their watchlist list. (Screening and Earnings Calls
    used to be prepared here as page runs; they are BIP-next's own pages now.)"""
    if os.environ.get("BIP_LEAN", "1") != "1":       # lean: no read-ahead process
        try:
            engine("/prefetch-user", {"user": email}, 10)
        except Exception:
            pass
    try:
        user_watchlists(email)                        # their watchlist list, read here (never the page worker's queue)
    except Exception:
        pass


async def me(request: Request, who: dict):
    if time.time() - WARMED.get(who["email"], 0) > 600:     # once per user per 10 min
        WARMED[who["email"]] = time.time()
        threading.Thread(target=warm_user, args=(who["email"],), daemon=True).start()
    return JSONResponse({"email": who["email"], "name": who.get("name", ""), "admin": who["via"] in ("session", "cip-session") and
                         await run_in_threadpool(signin.is_admin, who["email"])})


async def companies_route(request: Request, who: dict):
    f = PUB / "v1" / "companies.json.gz"
    return gz_file(f, request=request) if f.exists() else JSONResponse({"error": "not published yet"}, status_code=503)


async def footer_route(request: Request, who: dict):
    f = PUB / "v1" / "footer.json.gz"
    return gz_file(f, request=request) if f.exists() else JSONResponse({"h": ""})


async def css_route(request: Request, who: dict):
    f = PUB / "v1" / "md.css"
    return Response(f.read_bytes(), media_type="text/css") if f.exists() else PlainTextResponse("", status_code=503)


async def fx_route(request: Request, who: dict):
    """/api/v1/fx/{FROM}: the page's own exchange rates for one reported currency (publisher/base.build_fx)."""
    cur = request.path_params["cur"]
    f = PUB / "v1" / "fx" / f"{cur}.json.gz"
    if not re.fullmatch(r"[A-Z]{3}", cur) or not f.exists():
        return JSONResponse({"error": "no rates"}, status_code=404)
    return gz_file(f, request=request)


def quietly(path: str, body: dict) -> None:
    """A background hint to the engine; an engine that is busy or restarting simply misses it."""
    try:
        engine(path, body, 5)
    except Exception:
        pass


async def view_route(request: Request, who: dict):
    """/api/v1/md/{T}/header | /api/v1/md/{T}/{tab}.{period} (default view) | /api/v1/md/{T}/{tab}?period=… (variant)."""
    ticker, name = request.path_params["ticker"].upper(), request.path_params["name"]
    if not known(ticker):
        return JSONResponse({"error": f"unknown ticker {ticker}"}, status_code=404)
    if name == "header":
        f = PUB / "v1" / "md" / ticker / "header.json.gz"
        if not f.exists():                                # the default Company Profile render writes the header too
            try:
                await run_in_threadpool(render_file, {"ticker": ticker, "tab": "company_profile", "default": True})
            except NotRendered as e:
                return JSONResponse({"error": e.args[0]}, status_code=503)
        return gz_file(f, request=request) if f.exists() else JSONResponse({"error": "header not available"}, status_code=502)
    b = re.fullmatch(r"([a-z_]+)\.(annual|quarterly)\.base", name)
    if b:                                                 # a statement tab's base file (publisher/base.py): never rendered here
        f = PUB / "v1" / "md" / ticker / f"{b.group(1)}.{b.group(2)}.base.json.gz"
        # the user is on this tab: its data loaded into the render process, so the Excel of a filter choice is quick
        threading.Thread(target=quietly, args=("/warm-view", {"ticker": ticker, "tab": b.group(1), "period": b.group(2)}),
                         daemon=True).start()
        return gz_file(f, request=request) if f.exists() else JSONResponse({"error": "no base file"}, status_code=404)
    m = re.fullmatch(r"([a-z_]+)(?:\.(annual|quarterly|na))?(\.xlsx)?", name)
    if not m or m.group(1) not in TABS:
        return JSONResponse({"error": "unknown tab"}, status_code=404)
    tab, slug, excel = m.group(1), m.group(2), bool(m.group(3))
    q = {k: request.query_params.get(k) for k in VARIANT_KEYS if request.query_params.get(k)}
    for k, v in q.items():                                # variant values are the page's own option labels
        if len(v) > 40 or not re.fullmatch(r"[\w .()'$&/-]+", v):
            return JSONResponse({"error": f"bad {k}"}, status_code=400)
    try:
        f = await run_in_threadpool(view_path, ticker, tab, slug, q)
    except NotRendered as e:
        return JSONResponse({"error": e.args[0]}, status_code=503)
    if not excel:
        return gz_file(f, request=request)
    # the page's own Excel file for this view (built by the page's build function when the view was rendered)
    x = f.with_name(f.name[:-len(".json.gz")] + ".xlsx")
    info = (json.loads(gzip.decompress(f.read_bytes())).get("excel") or {})
    if x.exists():
        return Response(x.read_bytes(), media_type=XLSX, headers={
            "Cache-Control": "private, no-cache",
            "Content-Disposition": f'attachment; filename="{info.get("name") or x.name}"'})
    return JSONResponse({"error": info.get("empty") or info.get("error") or "This tab has no Excel download."}, status_code=404)


NEWS_CACHE: dict[str, tuple[float, bytes]] = {}
INFLIGHT: dict[str, "asyncio.Future"] = {}


async def once(key: str, fn):
    """Concurrent requests for the same answer share one engine call (no stampede when a cache entry expires)."""
    import asyncio
    running = INFLIGHT.get(key)
    if running is not None:
        return await asyncio.shield(running)
    fut = INFLIGHT[key] = asyncio.get_running_loop().create_future()
    try:
        result = await run_in_threadpool(fn)
        fut.set_result(result)
        return result
    except BaseException as e:
        fut.set_exception(e)
        fut.exception()                                 # retrieved: no "never retrieved" warning when nobody waited
        raise
    finally:
        INFLIGHT.pop(key, None)
NEWS_TTL_S = int(os.environ.get("BIP_NEWS_TTL_S", "60"))   # the page's own caches hold news 300 s or more


# pages BIP-next serves by running the Streamlit page per choice (publisher/pages/generic.py); the rest are native
# (Earnings Calls, Company Filings and Home have native pages: a run of theirs held the one app worker up to 69 s)
PAGES = {"forecasting", "market_size_forecasting", "screening", "live_earnings_transcript", "company_filings_add_files",
         "retailer_adding", "access_management"}
PAGE_CACHE: dict[str, tuple[float, bytes]] = {}


async def page_route(request: Request, who: dict):
    """/api/v1/page/{name}?s=<JSON {qp, actions}>: the page itself for these choices, each answer kept 60 s."""
    name, raw = request.path_params["name"], request.query_params.get("s", "{}")
    try:
        s = json.loads(raw)
        q = {"qp": {str(k): str(v)[:80] for k, v in (s.get("qp") or {}).items()},
             "actions": [["set", str(a[1])[:160], [str(x)[:200] for x in a[2]][:200] if isinstance(a[2], list) else str(a[2])[:300]]
                         if a[0] == "set" else ["click", str(a[1])[:160]] for a in (s.get("actions") or [])][:60]}
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"error": "bad choice"}, status_code=400)
    if name not in PAGES or len(raw) > 6000:
        return JSONResponse({"error": "unknown page"}, status_code=404)
    q["user"] = who["email"]                            # the page runs as this user (watchlists, saved screenings)
    key = name + json.dumps(q, sort_keys=True)
    hit = PAGE_CACHE.get(key)
    via = "cache"
    if not hit or time.time() - hit[0] > NEWS_TTL_S:
        try:
            doc = await once(key, lambda: engine("/page", {**q, "page": name}, 180))
        except EngineError as e:
            return JSONResponse({"error": json.loads(e.body or b"{}").get("error", "not available")}, status_code=503)
        via = "prebuilt" if doc.get("prebuilt") else doc.get("via", "run")
        hit = PAGE_CACHE[key] = (time.time(), gzip.compress(json.dumps(doc).encode(), 5))
        for k in sorted(PAGE_CACHE, key=lambda k: PAGE_CACHE[k][0])[:max(0, len(PAGE_CACHE) - 200)]:
            PAGE_CACHE.pop(k, None)
    return Response(hit[1], media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Cache-Control": f"private, max-age={NEWS_TTL_S}", "X-BIP-Source": via})


async def media_route(request: Request, who: dict):
    """/api/v1/media/{file}: a file a page offers (e.g. the transcript PDF), copied from its run (generic.media_out)."""
    name = request.path_params["name"]
    f = PUB / "v1" / "media" / name
    if not re.fullmatch(r"[0-9a-f]{20,80}\.[a-z0-9]{2,5}", name) or not f.exists():
        return JSONResponse({"error": "no such file"}, status_code=404)
    kinds = {"pdf": "application/pdf", "csv": "text/csv", "xlsx": XLSX, "png": "image/png", "json": "application/json"}
    return Response(f.read_bytes(), media_type=kinds.get(name.rsplit(".", 1)[1], "application/octet-stream"),
                    headers={"Cache-Control": "private, max-age=86400"})


async def calendar_detail_route(request: Request, who: dict):
    """/api/v1/calendar/detail?year=&id=&type=: the page's own panel for one published event (the event is taken from
    the published year file, never from the request)."""
    year, eid, kind = (request.query_params.get(k, "") for k in ("year", "id", "type"))
    f = PUB / "v1" / "calendar" / f"{year}.json.gz"
    if not re.fullmatch(r"\d{4}", year) or not f.exists() or len(eid) > 40:
        return JSONResponse({"error": "unknown event"}, status_code=404)
    card = next((r[4] for r in json.loads(gzip.decompress(f.read_bytes()))
                 if r[0] == kind and r[4] and str(r[4].get("id")) == eid), None)
    if not card:
        return JSONResponse({"error": "unknown event"}, status_code=404)
    try:
        doc = await run_in_threadpool(engine, "/calendar-detail", card, 60)
    except EngineError as e:
        return JSONResponse({"error": json.loads(e.body or b"{}").get("error", "not available")}, status_code=503)
    return JSONResponse(doc, headers={"Cache-Control": "private, max-age=60"})


async def calendar_route(request: Request, who: dict):
    """/api/v1/calendar/{meta|YYYY}: the Calendar page's published events (nginx serves them; this answers when the
    browser cannot take gzip, or the file is missing)."""
    name = request.path_params["name"]
    f = PUB / "v1" / "calendar" / f"{name}.json.gz"
    if not re.fullmatch(r"meta|\d{4}", name) or not f.exists():
        return JSONResponse({"error": "not published"}, status_code=404)
    return gz_file(f, request=request)


async def news_route(request: Request, who: dict):
    """/api/v1/news?q=&from=&to=&sort=&sector=&category=&more=: the News page itself for these choices (engine
    newsworker, publisher/pages/news.py). Each answer is kept NEWS_TTL_S seconds, then asked again."""
    q = {k: request.query_params.get(k) for k in ("q", "from", "to", "sort", "sector", "category", "more", "wl")
         if request.query_params.get(k)}
    if len(q.get("q", "")) > 200 or any(len(v) > 120 for k, v in q.items() if k != "q") \
            or any(not re.fullmatch(r"\d{4}-\d{2}-\d{2}", q[k]) for k in ("from", "to") if k in q) \
            or not re.fullmatch(r"\d{0,2}", q.get("more", "")):
        return JSONResponse({"error": "bad choice"}, status_code=400)
    # one News for everyone (all users share one warm session and cache) until a user picks one of their watchlists:
    # that answer is theirs (the page runs signed in as them and filters by that watchlist)
    if q.get("wl"):
        q["user"] = who["email"]
    key = json.dumps(q, sort_keys=True)
    hit, via = NEWS_CACHE.get(key), "cache"

    def compute():
        """The app's own functions here (api/news_native.py); the app worker when they cannot answer."""
        try:
            return news_native.answer(dict(q), engine)
        except Exception as e:
            if not isinstance(e, app_code.AppOnly):
                print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} news: answered by the worker "
                      f"({type(e).__name__}: {str(e)[:160]})", flush=True)
            return engine("/news", q, 180)

    async def refresh():
        doc = await once("news" + key, compute)
        NEWS_CACHE[key] = (time.time(), gzip.compress(json.dumps(doc).encode(), 5))
        for k in sorted(NEWS_CACHE, key=lambda k: NEWS_CACHE[k][0])[:max(0, len(NEWS_CACHE) - 200)]:
            NEWS_CACHE.pop(k, None)
        return NEWS_CACHE[key]
    if hit and time.time() - hit[0] > NEWS_TTL_S:
        # older than NEWS_TTL_S: answered now, refreshed in the background (one refresh at a time). The page's own
        # caches hold news 300 s, so this answer is no older than the page itself would show
        import asyncio
        via = "stale"
        if "news" + key not in INFLIGHT:
            asyncio.get_running_loop().create_task(refresh()).add_done_callback(lambda t: t.exception())
    elif not hit:
        via = "run"
        try:
            hit = await refresh()
        except EngineError as e:
            return JSONResponse({"error": json.loads(e.body or b"{}").get("error", "News is not available")}, status_code=503)
    return Response(hit[1], media_type="application/json",
                    headers={"Content-Encoding": "gzip", "Cache-Control": f"private, max-age={NEWS_TTL_S}", "X-BIP-Source": via})


TX_OPS = {"companies", "periods", "transcript", "search_in", "search_all", "pdf", "pdf_search", "export"}
TX_FIELDS = ("ticker", "year", "quarter", "keyword", "company", "offset", "wl")
TX_CACHE: dict = {}


def company_labels(op: str) -> dict:
    """An export's company names, from the list this process keeps (api/ec.py): its own process need not build it."""
    doc = ec.tx.LIST.get("doc") if op == "export" else None
    return {"options": doc["options"]} if doc else {}


def export_ahead(q: dict) -> None:
    """The CSV a search across transcripts offers, built while the user reads the results (engine export_csv keeps
    it): the CSV click then sends a file. Skipped when another export is building."""
    try:
        engine("/transcripts", q, 300)
    except (EngineError, OSError):
        pass


async def transcripts_answer(op: str, q: dict, who: dict) -> tuple[dict, str]:
    """One transcripts answer: kept 5 minutes (companies, periods, transcript), the app's functions here when they can
    (api/ec.py), the app worker otherwise. Raises EngineError when the worker cannot answer."""
    key = json.dumps([op, q], sort_keys=True)
    hit = TX_CACHE.get(key) if op in ("companies", "periods", "transcript") else None
    native = None
    if not (hit and time.time() - hit[0] < 300) and (op in ec.NATIVE or op == "companies"):
        try:                                          # the app's own functions here, no worker queue (api/ec.py)
            native = await run_in_threadpool(ec.answer, op, q, engine)
        except Exception as e:
            if not isinstance(e, app_code.AppOnly):
                print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} ec: {op} answered by the worker "
                      f"({type(e).__name__}: {str(e)[:160]})", flush=True)
    if native is not None:
        doc, source = native, "api-native"
        if op in ("companies", "periods", "transcript"):
            TX_CACHE[key] = (time.time(), doc, source)
    elif hit and time.time() - hit[0] < 300:
        doc, source = hit[1], hit[2] if len(hit) > 2 else "cache"
    else:
        doc = await run_in_threadpool(engine, "/transcripts", {**q, "op": op, "user": who["email"], **company_labels(op)}, 300)
        source = "app-worker"
        if op in ("companies", "periods", "transcript"):
            TX_CACHE[key] = (time.time(), doc, source)
            while len(TX_CACHE) > 500:
                TX_CACHE.pop(next(iter(TX_CACHE)))
    return doc, source


async def transcripts_route(request: Request, who: dict):
    """/api/v2/transcripts/{op}: Earnings Calls, answered by a page process with the app's own transcript functions
    (publisher/pages/transcripts.py; no page run). pdf / export answer with the file itself."""
    op = request.path_params["op"]
    if op not in TX_OPS:
        return JSONResponse({"error": "unknown"}, status_code=404)
    q = {k: request.query_params[k] for k in TX_FIELDS if k in request.query_params}
    if any(len(v) > 300 for v in q.values()) or (q.get("wl") and not q["wl"].isdigit()):
        return JSONResponse({"error": "bad request"}, status_code=400)
    if request.query_params.get("after"):
        try:
            q["after"] = json.loads(request.query_params["after"])
        except ValueError:
            return JSONResponse({"error": "bad cursor"}, status_code=400)
    if op == "periods" and re.fullmatch(r"[A-Za-z0-9.\-]+", q.get("ticker", "")) and q["ticker"] != "ALL" and not q.get("wl"):
        f = news_native.CALLS_DIR / f"{q['ticker']}.json.gz"
        if f.exists():                                # periods + the opening transcript with its header, prebuilt
            doc = json.loads(gzip.decompress(f.read_bytes()))
            return JSONResponse({**doc["periods"], "landing": doc["landing"]} if doc.get("landing") else doc["periods"],
                                headers={"Cache-Control": "private, max-age=300", "X-BIP-Source": "file"})
    if op == "pdf" and re.fullmatch(r"[A-Za-z0-9.\-]+", q.get("ticker", "")) and re.fullmatch(r"\d{4}", q.get("year", "")) \
            and re.fullmatch(r"Q[1-4]", q.get("quarter", "")):
        ready = STATE_DIR / "transcripts" / f"{q['ticker']}_{q['year']}_{q['quarter']}_Earnings_Transcript.pdf"
        if ready.exists():                            # written ahead by news_native.write_calls (or an earlier click)
            download = "download" in request.query_params
            return FileResponse(ready, media_type="application/pdf", filename=ready.name if download else None,
                                content_disposition_type="attachment" if download else "inline")
    try:
        doc, source = await transcripts_answer(op, q, who)
    except EngineError as e:
        return JSONResponse({"error": json.loads(e.body or b"{}").get("error", "not available")}, status_code=503)
    if op == "periods" and q.get("ticker", "ALL") != "ALL" and doc.get("default_year") not in (None, "", "ALL"):
        year = doc["default_year"]                    # the transcript a company opens on, in the same answer: one
        quarters = (doc.get("quarters") or {}).get(year) or doc.get("all_quarters") or []   # round trip less per
        if quarters and quarters[-1] != "ALL":        # company change (the page's defaults: its newest transcript)
            try:
                landing, _ = await transcripts_answer("transcript", {"ticker": q["ticker"], "year": year, "quarter": quarters[-1]}, who)
                doc = {**doc, "landing": {"year": year, "quarter": quarters[-1], "transcript": landing}}
            except EngineError:
                pass
    if op == "search_all" and doc.get("results") and not int(q.get("offset") or 0) and "after" not in q:
        ahead = {k: q[k] for k in ("keyword", "company", "year", "quarter", "wl") if k in q}
        threading.Thread(target=export_ahead, args=({**ahead, "op": "export", "user": who["email"], "ahead": True,
                                                     **company_labels("export")},),
                         daemon=True).start()
    if op == "pdf":
        path = Path(doc.get("path") or "")
        if not path.suffix == ".pdf" or not path.exists():
            return JSONResponse({"error": "No transcript PDF for this company, year and quarter."}, status_code=404)
        return FileResponse(path, media_type="application/pdf", filename=path.name if "download" in request.query_params else None,
                            content_disposition_type="attachment" if "download" in request.query_params else "inline")
    if op == "export":
        path = Path(doc.get("path") or "")
        if not path.name.endswith(".csv.gz") or not path.exists():
            return JSONResponse({"error": "export failed"}, status_code=503)
        headers = {"X-BIP-Rows": str(doc.get("rows", "")), "X-BIP-Truncated": "1" if doc.get("truncated") else "0",
                   "Content-Disposition": f'attachment; filename="{doc.get("name") or "Earnings_Calls.csv"}"'}
        if "gzip" not in request.headers.get("accept-encoding", ""):     # stored gzipped (a quarter of the bytes)
            return StreamingResponse(iter(lambda f=gzip.open(path): f.read(1 << 20), b""), media_type="text/csv", headers=headers)
        return FileResponse(path, media_type="text/csv", headers={**headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return JSONResponse(doc, headers={"Cache-Control": f"private, max-age={300 if op in ('companies', 'periods', 'transcript') else 60}",
                                      "X-BIP-Source": source})


IMG_SRC = re.compile(rb"(<img\b[^>]*?\s)src=([\"'])(?![a-z][a-z0-9+.-]*:|/)", re.I)   # a relative <img src>
FILINGS_DIR = Path(os.environ.get("BIP_STATE_DIR") or Path(__file__).resolve().parents[1] / ".local" / "state") / "filings"
FL_OPS = {"companies", "filters", "document", "search", "download"}
FL_CACHE: dict = {}
# a fact or a passage the metric / keyword search points at: found in the served filing, scrolled to and marked
HIGHLIGHT_JS = r"""<script>(function(){var id=%s,n=0;function mark(e){e.style.background='#FDF5F5';e.style.boxShadow=
'0 0 10px rgba(214,46,47,.3)';e.style.border='2px solid #D62E2F';e.style.borderRadius='4px';e.style.padding='4px';
[0,150,380,680].forEach(function(t,i){setTimeout(function(){e.scrollIntoView({behavior:i<3?'instant':'smooth',block:'center'});},t);});}
function find(){if(id.indexOf('TEXT:')===0){var t=id.slice(5).replace(/\s+/g,' ').trim(),v=[t,t.slice(0,80),t.slice(0,50),t.slice(0,30)];
for(var i=0;i<v.length;i++){if(v[i].length<15)continue;var best=null,size=1e12;document.body.querySelectorAll('p,td,li,div,span,section,article')
.forEach(function(e){var s=(e.textContent||'').replace(/\s+/g,' ');if(s.indexOf(v[i])>=0&&s.length<size){size=s.length;best=e;}});
if(best)return mark(best)||true;}return false;}var e=document.getElementById(id)||document.querySelector('[name="'+id+'"]');
return e?(mark(e)||true):false;}function go(){if(!find()&&++n<30)setTimeout(go,300);}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',go);else go();})();</script>"""


async def filings_route(request: Request, who: dict):
    """/api/v2/filings/{op}: Company Filings, answered by a page process with the app's own filing functions
    (publisher/pages/filings.py; no page run)."""
    op = request.path_params["op"]
    if op not in FL_OPS:
        return JSONResponse({"error": "unknown"}, status_code=404)
    q = {k: request.query_params[k] for k in ("ticker", "year", "doc", "unit", "change", "keyword", "accession")
         if k in request.query_params}
    if any(len(v) > 300 for v in q.values()):
        return JSONResponse({"error": "bad request"}, status_code=400)
    key = json.dumps([op, q], sort_keys=True)
    hit = FL_CACHE.get(key) if op in ("companies", "filters", "document") else None
    if hit and time.time() - hit[0] < 300:
        return JSONResponse(hit[1], headers={"Cache-Control": "private, max-age=300"})   # pages prefetch these
    def compute():
        """The app's own functions here (api/filings_native.py); the app worker when they cannot answer."""
        try:
            doc = filings_native.answer(op, dict(q), engine)
            if op == "filters" and doc.get("doc") and doc.get("year"):   # the filing it lands on, in the same answer:
                try:                                                      # one round trip less per company change
                    doc = {**doc, "document": filings_native.answer("document", {k: str(doc.get(k) or "") for k in
                                                                                    ("ticker", "year", "doc", "unit")}, engine)}
                except Exception:
                    pass
            return doc, "api-native"
        except Exception as e:
            if not isinstance(e, app_code.AppOnly):
                print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} filings: {op} answered by the worker "
                      f"({type(e).__name__}: {str(e)[:160]})", flush=True)
            return engine("/filings", {**q, "op": op, "user": who["email"]}, 300), "app-worker"
    try:
        doc, source = await run_in_threadpool(compute)
    except EngineError as e:
        return JSONResponse({"error": json.loads(e.body or b"{}").get("error", "not available")}, status_code=503)
    if op in ("companies", "filters", "document"):
        FL_CACHE[key] = (time.time(), doc)
        while len(FL_CACHE) > 500:
            FL_CACHE.pop(next(iter(FL_CACHE)))
    return JSONResponse(doc, headers={"Cache-Control": f"private, max-age={300 if op in ('companies', 'filters', 'document') else 60}",
                                      "X-BIP-Source": source})


async def filing_file_route(request: Request, who: dict):
    """/api/v2/filings/file/{name}[?h=<fact id or TEXT:passage>][&download=<file name>]: a served filing."""
    name = request.path_params["name"]
    if not re.fullmatch(r"[0-9a-f]{24}(?:\.dl)?\.(?:pdf|html)", name) or not (FILINGS_DIR / name).exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    path = FILINGS_DIR / name
    dl = request.query_params.get("download", "")
    if dl:
        return FileResponse(path, media_type="application/pdf", filename=re.sub(r"[^\w.\-]", "_", dl)[:120])
    if name.endswith(".pdf"):
        return FileResponse(path, media_type="application/pdf", content_disposition_type="inline")
    h = request.query_params.get("h", "")
    body = path.read_bytes()
    if not body[:200].lstrip().lower().startswith(b"<!doctype"):
        body = b"<!DOCTYPE html>" + body      # standards mode, as the app's viewer (a doctype page document.write()s it)
    # its images sit beside the original on EDGAR and are not stored here (the app's viewer misses them too): no request
    # for them (a JSON 404 the browser blocks) and no broken-image boxes
    body = IMG_SRC.sub(rb"\1data-src=\2", body) + b"<style>img[data-src]{display:none}</style>"
    if not h:                                 # inline scripts only: the app's own link handler in the cleaned filing
        return Response(body, media_type="text/html; charset=utf-8",
                        headers={"Content-Security-Policy": "script-src 'unsafe-inline'", "Cache-Control": "private, max-age=3600"})
    body += (HIGHLIGHT_JS % json.dumps(h[:300])).encode()
    return Response(body, media_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": "script-src 'unsafe-inline'", "Cache-Control": "private, max-age=600"})


# data/watchlist_service._select_user_watchlists, the same statement (its 120 s cache is WATCHLIST_TTL_S here)
WATCHLIST_SQL = """SELECT wl.id, wl.name, COALESCE(wlc_cnt.cnt, 0) AS company_count, wl.created_by
    FROM coreiq_watchlists wl
    LEFT JOIN coreiq_watchlist_access wla ON wla.watchlist_id = wl.id AND wla.user_email = %(email)s
    LEFT JOIN (SELECT watchlist_id, COUNT(*) AS cnt FROM coreiq_watchlist_companies GROUP BY watchlist_id) wlc_cnt
           ON wlc_cnt.watchlist_id = wl.id
    WHERE wl.is_active = 1 ORDER BY wl.updated_at DESC"""
WATCHLISTS: dict = {}
WATCHLIST_TTL_S = 120


def user_watchlists(email: str) -> list:
    hit = WATCHLISTS.get(email)
    if hit and time.time() - hit[0] < WATCHLIST_TTL_S:
        return hit[1]
    from api import db
    rows = [{"id": i, "name": n, "label": f"{n} ({c or 0} companies)", "creator": (by or "").split("@")[0]}
            for i, n, c, by in db.fetch_all(WATCHLIST_SQL, {"email": email})]
    WATCHLISTS[email] = (time.time(), rows)
    return rows


WATCHLIST_MEMBERS: dict = {}


def watchlist_members(email: str, wid: int) -> list:
    """One of the user's watchlists as the Screening page scopes by it: [[ticker, company name]] (watchlist_service
    get_watchlist_companies; the same 120 s cache as the list)."""
    if wid not in {w["id"] for w in user_watchlists(email)}:
        raise ValueError("no such watchlist")
    hit = WATCHLIST_MEMBERS.get(wid)
    if hit and time.time() - hit[0] < WATCHLIST_TTL_S:
        return hit[1]
    from api import db
    rows = [[t, n or ""] for t, n in db.fetch_all(
        "SELECT ticker, company_name FROM coreiq_watchlist_companies WHERE watchlist_id = %(id)s ORDER BY company_name", {"id": wid})]
    WATCHLIST_MEMBERS[wid] = (time.time(), rows)
    return rows


async def watchlists_route(request: Request, who: dict):
    """/api/v1/watchlists: the user's watchlists as News and the Calendar list them; ?id=: one watchlist's Calendar
    match scope (the pages' own functions, in the user's page process; its read cache drops them when tables change)."""
    wid = request.query_params.get("id", "")
    if wid and not wid.isdigit():
        return JSONResponse({"error": "bad id"}, status_code=400)
    if not wid:                                       # the list: one read here, never queued behind a page run
        try:
            return JSONResponse({"watchlists": await run_in_threadpool(user_watchlists, who["email"])},
                                headers={"Cache-Control": "private, no-cache", "X-BIP-Source": "api"})
        except Exception:
            pass                                      # the database read failed: the app's own function below
    try:
        doc = await run_in_threadpool(engine, "/watchlists", {"user": who["email"], "id": int(wid) if wid else None}, 60)
    except EngineError as e:
        return JSONResponse({"error": json.loads(e.body or b"{}").get("error", "not available")}, status_code=503)
    return JSONResponse(doc, headers={"Cache-Control": "private, no-cache", "X-BIP-Source": "run"})


# ── native screens (api/screen.py: DuckDB over the store's Parquet files) ──────────────────────────────────────
KD_TOKENS = {"Earnings", "Guidance", "Earnings & Guidance", "Press Release", "Restatements", "M&A Activity",
             "Capital Raising", "Governance", "Proxy/Governance", "Auditor Changes", "Capital Returns", "Bankruptcy",
             "Debt Default", "Impairments", "Risk Factors", "Legal", "Investor Activism",
             "Investor / Institutional Ownership", "Trading/Listing", "Credit/Ratings", "Store Operations",
             "General News", "Other Events"}


async def screen_body(request: Request) -> dict:
    return screen_criteria(await request.body())


def screen_criteria(raw: bytes | str) -> dict:
    if len(raw) > 200_000:
        raise ValueError("too large")
    crit = json.loads(raw or b"{}")
    if not isinstance(crit, dict) or any(c not in KD_TOKENS for c in crit.get("categories") or []):
        raise ValueError("bad criteria")
    return crit


async def scoped(crit: dict, who: dict) -> dict:
    """The criteria with the chosen watchlist's members (crit["watchlist"]: one of the user's watchlist ids)."""
    crit.pop("members", None)
    wid = crit.get("watchlist")
    if wid not in (None, "", 0):
        if not str(wid).isdigit():
            raise ValueError("bad watchlist")
        crit["members"] = await run_in_threadpool(watchlist_members, who["email"], int(wid))
    return crit


# Screens run a few at a time against the one DuckDB (256 MB): 100 users screening at once overflowed it (2026-12-08,
# "Out of Memory"); queued, they each wait their turn and memory stays flat whatever the number of users.
SCREEN_SLOTS = asyncio.Semaphore(int(os.environ.get("BIP_SCREEN_SLOTS", "2")))


def screen_answer(fn, *args, kind: str = "json"):
    async def run():
        try:
            async with SCREEN_SLOTS:
                return await run_in_threadpool(fn, *args)
        except duckdb.OutOfMemoryException:
            return JSONResponse({"error": "Busy: please retry in a few seconds"}, status_code=503, headers={"Retry-After": "3"})
        except FileNotFoundError as e:
            return JSONResponse({"error": str(e)}, status_code=503)
        except (ValueError, KeyError, TypeError) as e:
            return JSONResponse({"error": f"bad request: {e}"}, status_code=400)
    return run()


async def keydevs_route(request: Request, who: dict):
    """POST /api/v2/screen/keydevs {categories, window, industries, countries, filters, sort, offset, limit}."""
    try:
        crit = await scoped(await screen_body(request), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(screen.keydevs, crit)
    if isinstance(out, Response):
        return out
    return Response(json.dumps(out, default=str), media_type="application/json", headers={"X-BIP-Source": "native"})


async def keydevs_facets_route(request: Request, who: dict):
    try:
        crit = await scoped(await screen_body(request), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(screen.keydevs_facets, crit, str(crit.get("column", "")))
    return out if isinstance(out, Response) else JSONResponse(out, headers={"X-BIP-Source": "native"})


async def keydevs_excel_route(request: Request, who: dict):
    """GET /api/v2/screen/keydevs/excel?c=<criteria JSON>: the browser downloads it itself, so the file streams to disk
    from the first rows (a big screen starts at once and is never held whole by the page or the server)."""
    try:
        crit = await scoped(screen_criteria(request.query_params.get("c") or "{}"), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(screen.keydevs_excel, crit, int(crit.get("criteria_count") or 1))
    if isinstance(out, Response):
        return out
    n, done, chunks = out
    name = f"KeyDev_Screening_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    head = {"Content-Disposition": f'attachment; filename="{name}"', "X-BIP-Source": "native", "X-BIP-Rows": str(n)}
    if done:
        return FileResponse(done, media_type=XLSX, headers=head)
    return StreamingResponse(chunks, media_type=XLSX, headers=head)


def people_criteria(raw) -> dict:
    crit = screen_criteria(raw)
    if crit.get("category") not in people.CATEGORIES:
        raise ValueError("bad category")
    return crit


async def people_route(request: Request, who: dict):
    """POST /api/v2/screen/people {category, window, roles, years, age_min, age_max, metrics, money_min, money_max,
    industries, countries, filters, sort, offset, limit}."""
    try:
        crit = await scoped(people_criteria(await request.body()), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(people.people, crit)
    if isinstance(out, Response):
        return out
    return Response(json.dumps(out, default=str), media_type="application/json", headers={"X-BIP-Source": "native"})


async def people_excel_route(request: Request, who: dict):
    """GET /api/v2/screen/people/excel?c=<criteria JSON>: the page's People workbook, streamed."""
    try:
        crit = await scoped(people_criteria(request.query_params.get("c") or "{}"), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(people.people_excel, crit)
    if isinstance(out, Response):
        return out
    n, name, chunks = out
    return StreamingResponse(chunks, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                               "X-BIP-Source": "native", "X-BIP-Rows": str(n)})


async def screen_companies_route(request: Request, who: dict):
    """POST /api/v2/screen/companies {criteria: [the page's criterion dicts], filters, sort, offset, limit}."""
    try:
        crit = await scoped(screen_criteria(await request.body()), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(company_screen.companies, crit)
    if isinstance(out, Response):
        return out
    return Response(json.dumps(out, default=str), media_type="application/json", headers={"X-BIP-Source": "native"})


async def companies_excel_route(request: Request, who: dict):
    """GET /api/v2/screen/companies/excel?c=<criteria JSON>: the page's Screening Results workbook."""
    try:
        crit = await scoped(screen_criteria(request.query_params.get("c") or "{}"), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(company_screen.companies_excel, crit)
    if isinstance(out, Response):
        return out
    n, name, data = out
    return Response(data, media_type=XLSX, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                    "X-BIP-Source": "native", "X-BIP-Rows": str(n)})


async def segment_options_route(request: Request, who: dict):
    """GET /api/v2/screen/companies/segments?type=business|geographical|locations&year=Latest|2024|range: the member
    choices; with &filters=<JSON {filter: [picks]}> also the filters above them and what those leave."""
    kind, year = request.query_params.get("type", "business"), request.query_params.get("year", "Latest")
    picks = request.query_params.get("filters")
    if picks is None:
        out = await screen_answer(company_screen.segment_options, kind, year)
    else:
        try:
            picks = json.loads(picks)
            if not isinstance(picks, dict):
                raise ValueError
        except ValueError:
            return JSONResponse({"error": "bad filters"}, status_code=400)
        out = await screen_answer(company_screen.segment_choices, kind, year, picks)
    return out if isinstance(out, Response) else JSONResponse(out, headers={"Cache-Control": "private, max-age=300"})


async def screen_scope_route(request: Request, who: dict):
    """POST /api/v2/screen/scope {criteria, watchlist}: Key Devs / People universe and Industry / Country card counts."""
    try:
        crit = await scoped(await screen_body(request), who)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = await screen_answer(screen.scope, crit)
    return out if isinstance(out, Response) else JSONResponse(out)


async def screen_options_route(request: Request, who: dict):
    """The choices the native Screening offers: Key Devs categories (in the app's order), industries, countries."""
    out = await screen_answer(screen.options)
    if isinstance(out, Response):
        return out
    for name, fn in (("people", people.options), ("companies", company_screen.options)):
        try:
            out[name] = await run_in_threadpool(fn)
        except FileNotFoundError:
            out[name] = None
    return JSONResponse(out, headers={"Cache-Control": "private, max-age=300"})


async def freshness(request: Request, who: dict):
    """The freshness state; `checks_delayed` is true when the engine has not compared the files with the database
    for 5 minutes (it checks every 30 s): the web page then says so instead of implying the numbers are current."""
    f = PUB / "freshness.json"
    state = json.loads(f.read_text()) if f.exists() else {}
    state["checks_delayed"] = (not f.exists()) or (time.time() - f.stat().st_mtime > 300)
    try:
        state["engine"] = await run_in_threadpool(engine, "/status", None, 3)
    except Exception as e:
        state["engine"] = {"error": type(e).__name__}
    tk = request.query_params.get("ticker", "")
    if tk and known(tk):                              # the company on screen: its tabs older than the database
        try:                                         # (the engine refreshes them now)
            stale = (await run_in_threadpool(engine, f"/ticker-state/{tk}", None, 5)).get("stale") or []
            if stale:
                state.setdefault("updating", {}).setdefault("tickers", {})[tk] = stale
        except Exception:
            pass
    return JSONResponse(state)


# ── admin: logs and API keys ──────────────────────────────────────────────────
async def logs(request: Request, who: dict):
    source = request.query_params.get("source", "api")
    lines = max(10, min(int(request.query_params.get("lines", "500") or 500), 5000))
    if source not in LOG_FILES:
        return JSONResponse({"error": "unknown source"}, status_code=400)

    def tail() -> list[str]:
        out = []
        for name in LOG_FILES[source]:
            p = LOG_DIR / name
            if p.exists():
                with p.open(errors="replace") as fh:
                    out += [f"[{name}] {line.rstrip()}" for line in deque(fh, maxlen=lines)]
        return out[-lines:]
    return JSONResponse({"source": source, "lines": await run_in_threadpool(tail)})


async def keys(request: Request, who: dict):
    if request.method == "GET":
        return JSONResponse({"keys": signin.list_keys()})
    if request.method == "POST":
        body = await request.json() if await request.body() else {}
        owner = str(body.get("owner") or who["email"]).lower()
        return JSONResponse(await run_in_threadpool(signin.create_key, owner, str(body.get("name") or body.get("label") or "")))
    key_id = request.path_params.get("key_id") or request.query_params.get("id", "")
    ok = await run_in_threadpool(signin.revoke_key, key_id)
    return JSONResponse({"revoked": ok}, status_code=200 if ok else 404)


async def root(request: Request):
    return RedirectResponse(f"{signin.BASE}/market-data", status_code=303)


WEB_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".json": "application/json",
             ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".woff2": "font/woff2", ".txt": "text/plain"}


async def web_static(request: Request):
    """The web app's files (single-server mode, BIP_WEB_DIR): /x tries x, x.html, x/index.html as nginx's try_files.
    Versioned assets (/_next/static/) are kept a year; pages are revalidated (ETag, 304) so a deploy shows at once."""
    base = Path(os.environ["BIP_WEB_DIR"]).resolve()
    rel = request.path_params["path"]
    for cand in (rel, f"{rel}.html", f"{rel}/index.html"):
        f = (base / cand).resolve()
        if base in f.parents and f.is_file():
            st = f.stat()
            etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
            cache = "public, max-age=31536000, immutable" if rel.startswith("_next/static/") else "no-cache"
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache, "X-BIP-Source": "static"})
            body, enc = f.read_bytes(), {}
            if f.suffix in (".html", ".js", ".css", ".json", ".svg", ".txt") and "gzip" in request.headers.get("accept-encoding", ""):
                body, enc = WEB_GZ.get(f, st.st_mtime_ns, body), {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
            return Response(body, media_type=WEB_TYPES.get(f.suffix, "application/octet-stream"),
                            headers={"ETag": etag, "Cache-Control": cache, "X-BIP-Source": "static", **enc})
    return PlainTextResponse("not found", status_code=404)


class WebGzip:
    """Each web file gzipped once per version (in memory: ~0.6 MB for the whole app), not on every request."""
    def __init__(self):
        self.done: dict[Path, tuple[int, bytes]] = {}

    def get(self, f: Path, version: int, body: bytes) -> bytes:
        hit = self.done.get(f)
        if not hit or hit[0] != version:
            hit = self.done[f] = (version, gzip.compress(body, 6))
        return hit[1]


WEB_GZ = WebGzip()


class AccessLog:
    """Single-server mode (BIP_ACCESS_LOG): every request in nginx's `main` format (api/metrics.py reads it) - time,
    status, seconds, request, bytes, agent, and which layer answered (the X-BIP-Source header; `api` when none)."""
    def __init__(self, app, path: Path):
        self.app, self.lock = app, threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.out = path.open("a", buffering=1)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        t0, seen = time.perf_counter(), {"status": 0, "bytes": 0, "src": "api"}

        async def spy(message):
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
                for k, v in message.get("headers", []):
                    if k.lower() == b"x-bip-source":
                        seen["src"] = v.decode()
            elif message["type"] == "http.response.body":
                seen["bytes"] += len(message.get("body", b""))
            await send(message)
        try:
            await self.app(scope, receive, spy)
        finally:
            path = scope["path"] + (("?" + scope["query_string"].decode()) if scope.get("query_string") else "")
            ua = next((v.decode() for k, v in scope.get("headers", []) if k == b"user-agent"), "-").replace('"', "'")
            line = (f'{datetime.now(timezone.utc).isoformat(timespec="seconds")} {seen["status"] or 500} '
                    f'{time.perf_counter() - t0:.4f} "{scope["method"]} {path} HTTP/1.1" {seen["bytes"]} "{ua}" {seen["src"]}\n')
            with self.lock:
                self.out.write(line)


signin.load_revoked()
@contextlib.asynccontextmanager
async def lifespan(app):
    child = None
    if os.environ.get("BIP_SPAWN_ENGINE") == "1":     # single-server mode: this process starts (and stops) the engine
        import subprocess
        import sys
        log_dir = Path(os.environ.get("BIP_LOG_DIR", "."))
        child = subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve().parents[1] / "publisher" / "engine.py"), "serve"],
                                 stdout=open(log_dir / "engine.log", "ab"), stderr=subprocess.STDOUT)
    metrics.start_sampler(lambda: engine("/status", None, 3))   # machine.log: one sample every 30 s
    threading.Thread(target=signin.is_admin, args=("",), daemon=True).start()   # the roles table, before the first user

    def news_default():                               # News as it opens, in this cache before the first user asks
        for _ in range(60):
            try:
                doc = engine("/news", {}, 180)
                NEWS_CACHE[json.dumps({}, sort_keys=True)] = (time.time(), gzip.compress(json.dumps(doc).encode(), 5))
                return
            except Exception:
                time.sleep(5)
    threading.Thread(target=news_default, daemon=True).start()   # News as it opens, ready before the first user
    for module, every_s in (("api.sector", sector.WATCH_S), ("api.macro", macro.CHECK_S), ("api.news_native", news_native.WATCH_S)):
        threading.Thread(target=macro.keep_published, args=(module, every_s), daemon=True).start()   # prebuilt files
    threading.Thread(target=news_native.keep_calls, daemon=True).start()

    def filings_ready():                              # the filing functions loaded and the company list in hand before the
        for _ in range(60):                           # first user (a cold first visit after a deploy took 4-6 s)
            try:
                filings_native.answer("companies", {}, engine)
                return
            except Exception:
                time.sleep(5)
    threading.Thread(target=filings_ready, daemon=True).start()

    def transcripts_ready():                          # Earnings Calls' functions loaded and one search run before the
        for _ in range(60):                           # first user (the first search after a restart took 4.4 s)
            try:
                p = ec.answer("periods", {"ticker": "WMT"}, engine)
                ec.answer("search_in", {"ticker": "WMT", "year": str(p["default_year"]), "quarter": str(p["default_quarter"]),
                                        "keyword": "revenue"}, engine)
                return
            except Exception:
                time.sleep(5)
    threading.Thread(target=transcripts_ready, daemon=True).start()
    yield
    if child is not None:
        child.terminate()
        try:
            child.wait(15)
        except Exception:
            child.kill()


METRICS, METRICS_XLSX, CONSOLE = metrics.routes(lambda: engine("/status", None, 3))
async def engine_failed(request: Request, e: EngineError):
    """A route that lets an engine answer through: its status and body as they are (a busy engine: 503, which the
    web app retries), never a bare 500."""
    return Response(e.body, status_code=e.code, media_type="application/json", headers={"Retry-After": "3"})


app = Starlette(lifespan=lifespan, exception_handlers={EngineError: engine_failed}, routes=[
    Route("/", root),
    Route("/healthz", healthz), Route("/readyz", readyz),
    Route("/auth/login", signin.login), Route("/auth/callback", signin.callback), Route("/auth/logout", signin.logout),
    Route("/auth/check", signin.check), Route("/auth/dev-login", signin.dev_login),
    Route("/api/v1/me", guarded(me)),
    Route("/api/v1/companies", guarded(companies_route)),
    Route("/api/v1/md.css", guarded(css_route)),
    Route("/api/v1/footer", guarded(footer_route)),
    Route("/api/v1/md/{ticker}/{name}", guarded(view_route)),
    Route("/api/v1/fx/{cur}", guarded(fx_route)),
    Route("/api/v1/news", guarded(news_route)),
    Route("/api/v1/calendar/detail", guarded(calendar_detail_route)),
    Route("/api/v1/watchlists", guarded(watchlists_route)),
    *[Route(p, guarded(h, signin.admin if admin else signin.user), methods=m)
      for module in (sector, macro, news_native) for p, h, m, admin in module.ROUTES],
    Route("/api/v2/transcripts/{op}", guarded(transcripts_route)),
    Route("/api/v2/filings/file/{name}", guarded(filing_file_route)),
    Route("/api/v2/filings/{op}", guarded(filings_route)),
    Route("/api/v2/screen/options", guarded(screen_options_route)),
    Route("/api/v2/screen/scope", guarded(screen_scope_route), methods=["POST"]),
    Route("/api/v2/screen/keydevs", guarded(keydevs_route), methods=["POST"]),
    Route("/api/v2/screen/keydevs/facets", guarded(keydevs_facets_route), methods=["POST"]),
    Route("/api/v2/screen/keydevs/excel", guarded(keydevs_excel_route)),
    Route("/api/v2/screen/people", guarded(people_route), methods=["POST"]),
    Route("/api/v2/screen/companies", guarded(screen_companies_route), methods=["POST"]),
    Route("/api/v2/screen/companies/excel", guarded(companies_excel_route)),
    Route("/api/v2/screen/companies/segments", guarded(segment_options_route)),
    Route("/api/v2/screen/people/excel", guarded(people_excel_route)),
    Route("/api/v1/page/{name}", guarded(page_route)),
    Route("/api/v1/media/{name}", guarded(media_route)),
    Route("/api/v1/calendar/{name}", guarded(calendar_route)),
    Route("/api/v1/freshness", guarded(freshness)),
    Route("/api/v1/logs", guarded(logs, signin.admin)),
    Route("/api/v1/admin/metrics", guarded(METRICS, signin.admin)),
    Route("/api/v1/admin/metrics/download", guarded(METRICS_XLSX, signin.admin)),
    Route("/api/v1/admin/console", guarded(CONSOLE, signin.admin), methods=["GET", "POST"]),
    Route("/api/v1/keys", guarded(keys, signin.admin), methods=["GET", "POST", "DELETE"]),
    Route("/api/v1/keys/{key_id}", guarded(keys, signin.admin), methods=["DELETE"]),
    Route("/mcp", guarded(mcp.handle), methods=["POST"]),
    Route("/mcp", mcp.no_stream, methods=["GET"]),
])
if os.environ.get("BIP_WEB_DIR"):                      # single-server mode: the web app from this process too
    app.router.routes.append(Route("/{path:path}", web_static))
if os.environ.get("BIP_ACCESS_LOG"):                   # single-server mode: no nginx to log requests
    app = AccessLog(app, LOG_DIR / os.environ["BIP_ACCESS_LOG"])
