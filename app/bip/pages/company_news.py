"""/company/news (News.tsx): Date / Category / Source / Sort pills, a debounced search, the company's articles (date,
category, source, headline, summary) and the next report. One file per company (the articles tagged with it over 12
months: v1/news/<T>, api/news_native.py); every filter runs on it here. Every filter lives in the URL
(?date=&cat=&src=&sort=&q=)."""
from __future__ import annotations

import json
import unicodedata
from datetime import date, datetime, timedelta
from html import escape

import streamlit as st

from bip import company, data, ui

DATES = {"1m": ("Last 30 days", 30), "3m": ("Last 3 months", 91), "6m": ("Last 6 months", 182), "12m": ("Last 12 months", 365)}
SORTS = {"Newest": "Latest", "Oldest": "Earliest"}
PAGE = 100
# the Streamlit button drawn as the design's .dx-more (News.tsx "Show 100 more of …")
MORE_CSS = """<style>
.st-key-company-news-more button { min-height: var(--cs-density-control-height); padding: 0 var(--cs-space-3); margin: var(--cs-space-2) 0 0 calc(-1 * var(--cs-space-3));
  border: 0; border-radius: var(--cs-radius-4); background: none; color: var(--cs-color-text-primary); font-family: inherit; }
.st-key-company-news-more button:hover { background: var(--cs-color-surface-raised-hover); color: var(--cs-color-text-primary); }
.st-key-company-news-more button p { font-size: var(--cs-type-size-2); font-weight: var(--cs-type-weight-bold); }
</style>"""

# typing in the search box sets ?q= after 350 ms (Enter at once), in this session (core.js bip.go), as News.tsx does
SEARCH_JS = """<script>(() => {
  // Streamlit runs an st.html script once, apart from its markup: one observer wires every form that appears, now or later
  if (window.bipNewsSearch) return window.bipNewsSearch();
  const wire = () => document.querySelectorAll("form.a2-find--news:not([data-on])").forEach(form => {
    form.dataset.on = "1";
    const input = form.querySelector("input");
    let timer = 0;
    const go = () => {
      const url = new URL(location.href), q = input.value.trim();
      if (q === (url.searchParams.get("q") || "")) return;
      if (q) url.searchParams.set("q", q); else url.searchParams.delete("q");
      window.bip.go(url.pathname + url.search);
    };
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(go, 350); });
    form.addEventListener("submit", e => { e.preventDefault(); clearTimeout(timer); go(); });
  });
  window.bipNewsSearch = wire;
  new MutationObserver(wire).observe(document.body, { childList: true, subtree: true });
  wire();
})();</script>"""


@st.cache_data(max_entries=64, ttl=300, show_spinner=False)
def built_news(ticker: str) -> dict | None:
    """A company without a published file: the same file built in memory by BIP's own function (read-only SELECTs)."""
    from contextlib import closing
    from api import db, news_native
    with closing(db.connect()) as conn:
        doc = news_native.company_news(conn, ticker, date.today() - timedelta(days=news_native.DAYS))
    return json.loads(json.dumps(doc, default=str))


def news_file(ticker: str):
    doc = data.load(f"v1/news/{ticker}")              # remote mode: BIP's API builds a missing file itself
    if doc is None and not data.REMOTE and data.company_title(ticker)["known"]:
        try:
            doc = built_news(ticker)
        except Exception as e:
            return None, str(e) or type(e).__name__
    return doc, "" if doc is not None else "unknown company"


def folded(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)).lower()


def local_day(item: dict) -> str:
    """The article's local calendar day (the browser's en-CA date in Next.js)."""
    try:
        return datetime.fromisoformat(item["date"].replace("Z", "+00:00")).astimezone().date().isoformat()
    except ValueError:
        return ""


def news_items(doc: dict | None, since: str, category: str, q: str, sort: str) -> list[dict]:
    """data.ts newsItems: on or after `since` (local day), with `category` among its topics, every word of `q`."""
    words = folded(q).split()
    start = datetime.fromisoformat(f"{since}T00:00:00").astimezone()
    out = []
    for i in (doc or {}).get("items", []):
        try:
            when = datetime.fromisoformat(i["date"].replace("Z", "+00:00"))
        except ValueError:
            continue
        if when < start or (category and (bool(i["topics"]) if category == "uncategorized" else category not in i["topics"])):
            continue
        if words and not all(w in folded(f"{i['title']} {i['summary']}") for w in words):
            continue
        out.append(i)
    return out[::-1] if sort == "Earliest" else out


def item_html(item: dict, tag: str) -> str:
    iso = local_day(item)
    title = escape(item["title"])
    link = (f'<a class="dk-link" href="{escape(item["url"])}" target="_blank" rel="noopener noreferrer">{title}'
            f'<span class="dk-sr"> (opens in a new tab)</span></a>') if item["url"] else title
    summary = f'<p class="a2-news__p">{escape(item["summary"])}</p>' if item["summary"] and item["summary"] != item["title"] else ""
    return (f'<li class="a2-news__i"><time class="a2-news__d" datetime="{iso}">{company.day(iso) if iso else escape(item["date"])}</time>'
            f'<div class="a2-news__b"><p class="a2-news__m">{f"<span class=dk-tag>{escape(tag)}</span>" if tag else ""}<span>{escape(item["source"])}</span></p>'
            f'<h4 class="a2-news__h">{link}</h4>{summary}</div></li>')


c = company.frame()
if c:
    t = c["ticker"]
    when = ui.query("date") if ui.query("date") in DATES else "12m"
    sort = "Earliest" if ui.query("sort") == "Earliest" else "Latest"
    category, source, q = ui.query("cat"), ui.query("src"), ui.query("q")
    doc, problem = news_file(t)
    since = (date.today() - timedelta(days=DATES[when][1])).isoformat()
    every = news_items(doc, since, category, q, sort)
    sources = sorted({i["source"] for i in every if i["source"]})
    items = [i for i in every if i["source"] == source] if source else every
    labels = (doc or {}).get("labels", {})
    sort_label = "Oldest" if sort == "Earliest" else "Newest"
    cut = bool(doc and doc.get("capped") and doc["from"] > since)
    upcoming = company.next_report(company.earnings(t))

    pills = (ui.pill_html("Date", DATES[when][0], [(label, ui.here(date=None if key == "12m" else key)) for key, (label, _) in DATES.items()], "pv-pagepill")
             + ui.pill_html("Category", labels.get(category, "All"), [("All", ui.here(cat=None))] + [(v, ui.here(cat=k)) for k, v in labels.items()], "pv-pagepill")
             + ui.pill_html("Source", source or "All", [("All", ui.here(src=None))] + [(s, ui.here(src=s)) for s in ([source] if source and source not in sources else []) + sources], "pv-pagepill")
             + ui.pill_html("Sort", sort_label, [(k, ui.here(sort=None if v == "Latest" else v)) for k, v in SORTS.items()], "pv-pagepill"))
    ui.page_title("News", "From news sources, articles tagged with the company", c["name"], actions=pills)
    st.html(f'<form class="a2-find a2-find--news" role="search"><label class="dk-sr" for="a2-news-q">Search news about {escape(c["name"])}</label>'
            f'<input class="a2-find__in" id="a2-news-q" type="search" value="{escape(q)}" placeholder="Search news about {escape(c["name"])}" '
            f'autocomplete="off" maxlength="120"></form>{SEARCH_JS}', unsafe_allow_javascript=True)

    signature = (t, when, category, source, q, sort)
    if st.session_state.get("company-news-filters") != signature:
        st.session_state["company-news-filters"], st.session_state["company-news-limit"] = signature, PAGE
    limit = st.session_state["company-news-limit"]
    count = f"{len(items):,} item{'' if len(items) == 1 else 's'} · {sort_label.lower()} first{f" · from {company.day(doc['from'])}" if cut else ''}" if doc else ""
    csv = {"data": lambda: ui.csv_bytes([["Date", "Source", "Headline", "Summary", "Link"]] + [[i["date"], i["source"], i["title"], i["summary"], i["url"]] for i in items]),
           "file_name": f"{t}_news.csv", "mime": "text/csv"} if items else None
    with ui.grid():
        left, right = st.columns([8, 4])
        with left, ui.card(f"{c['name']} news", key="bipcard-n-list", sub=count, download=csv):
            if problem and not doc:
                st.html(f'<p class="dx-note" role="alert">News could not be loaded: {escape(problem)}</p>')
            elif not items:
                st.html(f'<p class="dk-empty"><b>No articles tagged {escape(t)}</b>Try a longer date range or fewer filters</p>')
            else:
                st.html('<ul class="a2-news">' + "".join(item_html(i, labels.get(category or (i["topics"] or [""])[0], "")) for i in items[:limit]) + "</ul>")
                if len(items) > limit:
                    st.html(MORE_CSS)
                    if st.button(f"Show {min(PAGE, len(items) - limit)} more of {len(items) - limit:,}", key="company-news-more", type="tertiary"):
                        st.session_state["company-news-limit"] = limit + PAGE
                        st.rerun()
        with right, ui.card("Upcoming", key="bipcard-n-up"):
            if upcoming:
                body = (f'<a class="a2-up__a" href="{escape(ui.href("/company/estimates", **st.query_params.to_dict()))}"><b>{company.call_day(upcoming["date"])}</b>'
                        f'<span>Q{upcoming["fiscal_quarter"]} FY{upcoming["fiscal_year"]} results and earnings call</span></a>')
            else:
                body = '<span class="a2-up__a"><b>No report date</b><span>The earnings calendar has no upcoming report</span></span>'
            st.html(f'<ul class="a2-news a2-news--up"><li>{body}</li></ul>')
    through = local_day(items[0] if sort == "Latest" else items[-1]) if items else ""
    capped = f" (from {company.day(doc['from'])})" if doc and doc.get("capped") else ""
    ui.sources([
        (f"{c['name']} news", f"Articles tagged with {t} in the news feeds over the last 12 months, newest 2,500 at most{capped}; "
                              "search covers headlines and the first 140 characters of summaries"),
        ("Category", "The article's topic with the highest relevance; picking a category keeps articles with that topic among theirs"),
    ], source=f"Source: news articles tagged {t}{f' · through {company.day(through)}' if through else ''}",
        next_release=f"Next report: {company.call_day(upcoming['date'])}" if upcoming else "")
