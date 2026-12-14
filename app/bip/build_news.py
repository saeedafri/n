"""Company News and Earnings calls data from MIP's own database reads (read-only): v1/news/<T> and v1/calls/<T>.

news/<T>: the articles tagged with the company over 12 months, newest 2,500 at most, only the fields the page reads
(no `tickers`: BIP's per-article GROUP_CONCAT subquery and ticker_sentiment_json fed only that; docs/bip/wave7-news.md).
calls/<T>: the periods answer, the last 8 calls' headers (MIP's earnings-calendar functions), the company name and
whether its transcripts are filed PDFs (non-SEC). No transcript text and no PDF are stored: a transcript is one
indexed query on open (`transcript`), its PDF is built on click (`transcript_pdf`).
Files: gzipped JSON under store.DATA_DIR. The builder thread writes every listed company's on its first pass
(BIP_BUILD_CONNECTIONS reads at a time, default 4), then only companies whose rows moved (news: MAX(id) of both
tables, every 5 min; calls: transcript count and newest quarter per company, every 15 min) or whose file is a day old.
A pass runs SLICE companies per warm call (store round robin), so the other builders are never stuck behind it.
The builder thread runs in the builder process (bip/bulk); the web process only reads the files. A company with no
file yet: the page gets None now, the builder process is asked to build it next (`bulk.want`), and the page reruns
when the file lands.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import cache, lru_cache

from bip import store

log = logging.getLogger("bip.news")

NEWS_DIR, CALLS_DIR = store.DATA_DIR / "news", store.DATA_DIR / "calls"
DAYS, SUMMARY, MOST, CALLS = 366, 140, 2500, 8       # 12 months (+1 day: the page cuts it), summary chars, items, calls
CONNECTIONS = int(os.environ.get("BIP_BUILD_CONNECTIONS") or 4)
NEWS_EVERY, CALLS_EVERY, MAX_AGE = 300, 900, 86400
TICKER = re.compile(r"[A-Za-z0-9.\-]{1,20}")
SLICE = int(os.environ.get("BIP_NEWS_SLICE") or 25)  # companies per warm call, per kind
LAST = {"news": 0.0, "calls": 0.0}
PASS: dict = {"news": None, "calls": None}            # a pass in progress: {"due", "build", "finish", "failed", "done", "at"}

# idx_ticker_time_title / idx_yf_ticker_published_at, newest first
AV_SQL = ("SELECT time_published_utc AS at, title, LEFT(summary, 400) AS summary, url, source_name AS source, topics_json AS topics "
          "FROM coreiq_av_market_news_sentiment WHERE ticker = :t AND time_published_utc >= :since "
          "ORDER BY time_published_utc DESC LIMIT :most")
YF_SQL = ("SELECT published_at AS at, title, publisher AS source, link AS url, primary_topic_v1 AS v1, primary_topic_v2 AS v2 "
          "FROM coreiq_yf_market_news_sentiment WHERE ticker = :t AND published_at >= :since ORDER BY published_at DESC LIMIT :most")


def rows(sql: str, **args) -> list[dict]:
    from core.database import db_manager
    return db_manager.execute_query_readonly_raising(sql, args)


def write(path, doc) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = gzip.compress(json.dumps(doc, separators=(",", ":"), ensure_ascii=False, default=str).encode(), 6)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(body)
    os.replace(tmp, path)
    return len(body)


@lru_cache(maxsize=256)
def read(path: str, mtime: float):
    return json.loads(gzip.decompress(open(path, "rb").read()))


def stored(path):
    try:
        return read(str(path), path.stat().st_mtime)
    except FileNotFoundError:
        return None


def listed() -> list[str]:
    return [c["t"] for c in store.get("v1/companies") or []]


def trim(text: str | None) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= SUMMARY else text[:SUMMARY].rsplit(" ", 1)[0] + "…"


# ── news ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
def company_news(ticker: str) -> dict:
    """The company's articles since 12 months ago, newest first, one per headline (AV first: it carries a summary), at
    most MOST; a company with more starts later (`from`, `capped`). Same items as BIP's api/news_native.company_news."""
    from utils.constants import AV_TOPIC_LABELS
    since = date.today() - timedelta(days=DAYS)
    av, yf = rows(AV_SQL, t=ticker, since=since, most=MOST), rows(YF_SQL, t=ticker, since=since, most=MOST)
    items, seen, out = [], set(), []
    for r in av:
        topics = sorted(json.loads(r["topics"] or "[]"), key=lambda t: -float(t.get("relevance_score") or 0))
        summary = trim(r["summary"])
        items.append({"date": r["at"], "title": r["title"] or "", "summary": "" if summary == r["title"] else summary,
                      "url": r["url"] or "", "source": r["source"] or "", "topics": [t["topic"] for t in topics if t.get("topic")]})
    for r in yf:
        items.append({"date": r["at"], "title": r["title"] or "", "summary": "", "url": r["url"] or "", "source": r["source"] or "",
                      "topics": list(dict.fromkeys(t for t in (r["v1"], r["v2"]) if t))})
    for item in items:                                # the stable sort below keeps AV ahead of a YF copy of the same story
        key = re.sub(r"\W+", "", item["title"].lower())
        if item["title"] and key not in seen:
            seen.add(key)
            out.append(item)
    out.sort(key=lambda i: i["date"], reverse=True)
    cuts = [found[-1]["at"] for found in (av, yf) if len(found) == MOST] + [i["date"] for i in out[MOST:MOST + 1]]
    start = max(cuts) if cuts else None               # older than a cut: not every article of that time is here
    out = [i for i in out[:MOST] if start is None or i["date"] > start]
    start = start.date() + timedelta(days=1) if start else since
    for item in out:
        item["date"] = item["date"].strftime("%Y-%m-%dT%H:%MZ")
    labels = {**AV_TOPIC_LABELS, "uncategorized": "Uncategorized"}
    used = {t for i in out for t in i["topics"]}
    return {"ticker": ticker, "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "from": start.isoformat(),
            "capped": start != since, "labels": {t: labels.get(t, t.replace("_", " ").title()) for t in sorted(used)}, "items": out}


def news_stamp() -> dict:
    return {"av": rows("SELECT MAX(id) AS m FROM coreiq_av_market_news_sentiment")[0]["m"],
            "yf": rows("SELECT MAX(id) AS m FROM coreiq_yf_market_news_sentiment")[0]["m"]}


def news_pass(companies: list[str]) -> dict:
    """The companies tagged in rows added since the last pass, missing or a day old; the stamp is written when every
    one of them is built."""
    stamp_file, now = NEWS_DIR / "stamp.json", news_stamp()
    old = json.loads(stamp_file.read_text()) if stamp_file.exists() else None
    moved = set()
    if old:
        for table, last in (("coreiq_av_market_news_sentiment", old["av"]), ("coreiq_yf_market_news_sentiment", old["yf"])):
            moved |= {r["ticker"] for r in rows(f"SELECT DISTINCT ticker FROM {table} WHERE id > :last", last=last)}

    def finish(p):
        if not p["failed"]:
            NEWS_DIR.mkdir(parents=True, exist_ok=True)
            stamp_file.write_text(json.dumps(now))
    return {"due": [t for t in companies if t in moved or stale(NEWS_DIR / f"{t}.json.gz")],
            "build": lambda t: write(NEWS_DIR / f"{t}.json.gz", company_news(t)), "finish": finish}


# ── calls ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
@cache
def page() -> dict:
    """app/pages/earnings_calls.py's functions, loaded without running the page."""
    from bip import company
    return company.page_code("earnings_calls")


def transcript_companies() -> tuple[dict, set]:
    """({ticker: name}, non-SEC-only tickers), merged as the Earnings calls page merges its company list."""
    from data.repository import EarningsCallRepository as R
    comps = list(R.get_companies_with_earnings() or [])
    sec = {c["ticker"] for c in comps}
    seen, names, non_sec = set(sec), {c["name"].strip().lower() for c in comps}, set()
    for c in R.get_non_sec_transcript_companies() or []:
        norm = c["name"].strip().lower()
        if c["ticker"] not in seen and norm not in names:
            non_sec.add(c["ticker"])
            comps.append(c)
            seen.add(c["ticker"])
            names.add(norm)
        elif c["ticker"] not in sec:
            non_sec.add(c["ticker"])
    return {c["ticker"]: c["name"] for c in comps}, non_sec


def all_periods() -> dict:
    """{ticker: {year: [quarters]}} of every company's transcripts in one query (get_years_and_quarters for all)."""
    out: dict = {}
    for r in rows("SELECT DISTINCT ticker, year, q FROM coreiq_av_earnings_call_transcripts WHERE has_transcript = 1 "
                  "ORDER BY ticker, year DESC, q ASC"):
        out.setdefault(r["ticker"], {}).setdefault(r["year"], []).append(f"Q{r['q']}")
    return out


def periods_of(yq: dict) -> dict:
    """Year choices and, per year, quarter choices (each list starting with ALL), and the page's defaults."""
    years = sorted(yq, reverse=True)
    year_opts = ["ALL"] + ([str(y) for y in years] if years else ["2025", "2024"])
    quarters = {str(y): ["ALL"] + (sorted(q) if q else ["Q1", "Q2", "Q3", "Q4"]) for y, q in yq.items()}
    default_year = year_opts[1] if len(year_opts) > 1 else year_opts[0]
    qs = quarters.get(default_year, ["ALL", "Q1", "Q2", "Q3", "Q4"])
    return {"years": year_opts, "quarters": quarters, "default_year": default_year,
            "default_quarter": qs[-1] if len(qs) > 1 else qs[0], "all_quarters": ["ALL", "Q1", "Q2", "Q3", "Q4"]}


def head(ticker: str, year: str, quarter: str) -> dict:
    """The report date, quarter end and fiscal period shown above a transcript (MIP's earnings calendar)."""
    from data.repository import EarningsCalendarRepository as C
    f = page()
    q, y = int(str(quarter).replace("Q", "")), int(year)
    event = C.get_earnings_event_dates(ticker, q, y) or {}
    report, end, label = event.get("report_date"), event.get("fiscal_period_end_date"), ""
    if report:
        period = C.get_earnings_display_period(ticker, report, source_q=q, source_year=y)
        if period and period.get("fiscal_q") and period.get("report_fiscal_year"):
            label = f"Q{period['fiscal_q']} FY{period['report_fiscal_year']}"
    fmt = f["_format_ec_display_date"]
    dates = [f"Report date: {fmt(report)}"] if report else []
    if end and not f["_ec_date_equals"](end, report):
        dates.append(f"Quarter ended: {fmt(end)}")
    iso = lambda d: d.isoformat() if hasattr(d, "isoformat") else d
    return {"dates": dates, "fiscal_period_label": label, "report_date": iso(report), "fiscal_period_end_date": iso(end)}


def company_calls(ticker: str, context: tuple) -> dict:
    """What opening Earnings calls needs: the periods answer and the last CALLS calls, newest first, with their headers."""
    from data.repository import EarningsCallRepository as R
    periods, (names, non_sec) = context
    yq = R.get_non_sec_transcript_years_and_quarters(ticker) if ticker in non_sec else periods.get(ticker, {})
    p = periods_of(yq or {})
    pairs = [(y, q) for y in p["years"] if y != "ALL" for q in reversed(p["quarters"].get(y, [])) if q != "ALL"][:CALLS]
    # the listed name first: the transcript list joins coreiq_companies by ticker alone (ENR reads "Siemens Energy AG")
    name = next((c["n"] for c in store.get("v1/companies") or [] if c["t"] == ticker), None) or names.get(ticker, ticker)
    return {"ticker": ticker, "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "name": name,
            "non_sec": ticker in non_sec, "periods": p, "calls": [{"year": y, "quarter": q, **head(ticker, y, q)} for y, q in pairs]}


def calls_stamp() -> dict:
    """Per company: how many transcripts it has and its newest one (idx_ec_list_ordered, ~700 rows)."""
    return {r["ticker"]: f"{r['n']}:{r['last']}" for r in rows(
        "SELECT ticker, SUM(has_transcript) AS n, MAX(IF(has_transcript = 1, year * 10 + q, 0)) AS last "
        "FROM coreiq_av_earnings_call_transcripts GROUP BY ticker")}


def calls_pass(companies: list[str]) -> dict:
    """The companies whose transcripts moved since the last pass, missing or a day old; each built company's stamp is
    written after its slice."""
    stamp_file, now = CALLS_DIR / "stamp.json", calls_stamp()
    old = json.loads(stamp_file.read_text()) if stamp_file.exists() else {}
    due = [t for t in companies if old.get(t) != now.get(t) or stale(CALLS_DIR / f"{t}.json.gz")]
    context = (all_periods(), transcript_companies()) if due else None

    def build(t):
        write(CALLS_DIR / f"{t}.json.gz", company_calls(t, context))
        old[t] = now.get(t)

    def finish(p):
        CALLS_DIR.mkdir(parents=True, exist_ok=True)
        stamp_file.write_text(json.dumps(old))
    return {"due": due, "build": build, "finish": finish}


# ── transcripts, on open ──────────────────────────────────────────────────────────────────────────────────────────────
def non_sec_pdf(ticker: str, year: str, quarter: str) -> str | None:
    from utils.azure_blob import ensure_local_blob_for_transcript
    try:
        path = ensure_local_blob_for_transcript(f"{ticker}/{year}/transcript-{quarter}/transcript.pdf")
    except Exception:
        return None
    return path if path and os.path.exists(path) else None


def transcript(ticker: str, year: str, quarter: str) -> dict:
    """One call: speaker sections and its header (from the calls file, else the calendar); a non-SEC company has a PDF."""
    from data.repository import EarningsCallRepository as R
    index = store.get(f"v1/calls/{ticker}") or {}
    name = index.get("name") or ticker
    if index.get("non_sec"):
        return {"non_sec": True, "company_name": name, "pdf": bool(non_sec_pdf(ticker, year, quarter))}
    calls = R.get_earnings_calls(ticker=ticker, year=year, quarter=quarter) or []
    if not calls or not calls[0].transcript_text:
        return {"segments": [], "company_name": name}
    parse = page()["parse_transcript"]
    known = next((c for c in index.get("calls", []) if (c["year"], c["quarter"]) == (year, quarter)), None)
    header = {k: known[k] for k in ("dates", "fiscal_period_label", "report_date", "fiscal_period_end_date")} if known else head(ticker, year, quarter)
    return {"segments": getattr(parse, "__wrapped__", parse)(calls[0].transcript_text), "company_name": name, **header}


def transcript_pdf(ticker: str, year: str, quarter: str, doc: dict) -> bytes:
    """The transcript PDF the Earnings calls page offers (its own generator); a non-SEC company's filed PDF as it is."""
    if doc.get("non_sec"):
        path = non_sec_pdf(ticker, year, quarter)
        return open(path, "rb").read() if path else b""
    if not doc.get("segments"):
        return b""
    f = page()
    fmt, meta = f["_format_ec_display_date"], []
    if doc.get("report_date"):
        meta.append(f"Report {fmt(doc['report_date'])}")
    if doc.get("fiscal_period_end_date") and not f["_ec_date_equals"](doc["fiscal_period_end_date"], doc.get("report_date")):
        meta.append(f"QE {fmt(doc['fiscal_period_end_date'])}")
    return f["_cached_transcript_pdf"](doc["company_name"], ticker, str(year), str(quarter), " · ".join(meta) or None,
                                       doc["segments"]) or b""


# ── store provider ────────────────────────────────────────────────────────────────────────────────────────────────────
def stale(path) -> bool:
    try:
        return time.time() - path.stat().st_mtime > MAX_AGE
    except FileNotFoundError:
        return True


def build_all(tickers: list[str], build) -> int:
    """build(t) for each ticker, CONNECTIONS at a time (one pooled read connection each); returns how many failed."""
    def one(t):
        store.BUILDING.on = store.DIRECT.on = True
        try:
            build(t)
            return 0
        except Exception:
            log.exception("bip news/calls build %s failed", t)
            return 1
    with ThreadPoolExecutor(CONNECTIONS) as pool:
        return sum(pool.map(one, tickers))


def build_now(kind: str, ticker: str) -> None:
    """One company's news or calls file, now (builder process: a visitor asked for it)."""
    if kind == "news":
        write(NEWS_DIR / f"{ticker}.json.gz", company_news(ticker))
    else:
        from data.repository import EarningsCallRepository as R
        context = ({ticker: R.get_years_and_quarters(ticker)}, transcript_companies())
        write(CALLS_DIR / f"{ticker}.json.gz", company_calls(ticker, context))


def view(name: str):
    """v1/news/<T> or v1/calls/<T>: the stored file, else (a listed company) None now and the builder process builds it."""
    kind, ticker = name.split("/")[1:3]
    path = (NEWS_DIR if kind == "news" else CALLS_DIR) / f"{ticker}.json.gz"
    doc = stored(path)
    if doc is None and TICKER.fullmatch(ticker) and ticker in listed():
        from bip import bulk
        bulk.want(ticker, kind)
        store.wait_for(name, path.exists)
    return doc


def warm() -> bool:
    """One slice: up to SLICE news and SLICE calls companies of the passes in progress (a pass starts every NEWS_EVERY /
    CALLS_EVERY); True while a pass has companies left."""
    companies, now = listed(), time.time()
    if not companies:
        return False
    for kind, every, start in (("news", NEWS_EVERY, news_pass), ("calls", CALLS_EVERY, calls_pass)):
        if PASS[kind] is None and now - LAST[kind] >= every:
            LAST[kind] = now
            PASS[kind] = {**start(companies), "failed": 0, "total": 0, "at": time.perf_counter()}
        p = PASS[kind]
        if p is None:
            continue
        batch, p["due"] = p["due"][:SLICE], p["due"][SLICE:]
        p["failed"] += build_all(batch, p["build"])
        p["total"] += len(batch)
        if p["due"]:
            continue
        p["finish"](p)
        PASS[kind] = None
        if p["total"]:
            log.info("bip %s: %d files (%d failed) in %.1f s", kind, p["total"], p["failed"], time.perf_counter() - p["at"])
    return any(PASS.values())


store.provider(r"v1/(news|calls)/[^/]+$", view, warm)
