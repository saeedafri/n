"""/company/calls (Calls.tsx): Company / Year / Quarter pickers, the call's figures (revenue and EPS against consensus,
call date), a sticky Contents panel beside the transcript (prepared remarks by speaker, each Q&A question),
find-in-transcript (in the browser, no rerun), the PDF download and the past calls. Transcripts: the company's prebuilt
calls file (periods + the call it opens on), else the app's own transcript functions (BIP publisher/pages/transcripts.py,
as BIP's API answers /api/v2/transcripts/*); revenue and EPS from the quarterly views, consensus from estimates or the
earnings calendar. The year and quarter live in the URL (?t=&year=&quarter=)."""
from __future__ import annotations

import json
import os
import re
import tempfile
from functools import cache
from html import escape
from pathlib import Path
from urllib.parse import urlencode

import streamlit as st

from bip import company, data, ui

STATE = Path(os.environ.get("BIP_STATE_DIR") or data.BIP_REPO / ".local" / "state")


@cache
def transcripts():
    """BIP's transcripts module over this app's own earnings-call functions (app/pages/earnings_calls.py) and
    repository (data.repository, read-only)."""
    from publisher.pages import transcripts as tx
    tx.PAGE.update({k: v for k, v in company.page_code("earnings_calls").items() if not k.startswith("__")})
    return tx


def calls_file(ticker: str) -> dict:
    return data.load(f"v1/calls/{ticker}") or {}


def remote_answer(op: str, **q) -> dict:
    """Remote mode: BIP's GET /api/v2/transcripts/{op} (the same functions, answered there); raises with BIP's error."""
    status, body = data.fetch(f"/api/v2/transcripts/{op}?{urlencode(q)}")
    try:
        doc = json.loads(body)
    except ValueError:
        doc = {}
    if status != 200:
        raise RuntimeError(doc.get("error") or f"BIP answered {status or 'nothing'}")
    return doc


@st.cache_data(max_entries=256, ttl=300, show_spinner=False)
def periods(ticker: str) -> dict:
    """Year and quarter choices and the defaults (GET /api/v2/transcripts/periods)."""
    return calls_file(ticker).get("periods") or (remote_answer("periods", ticker=ticker) if data.REMOTE else transcripts().periods(ticker))


@st.cache_data(max_entries=256, ttl=300, show_spinner=False)
def transcript(ticker: str, year: str, quarter: str) -> dict:
    """One call: speaker sections and its header (report date, quarter end, fiscal period), or {"error"}."""
    f = calls_file(ticker)
    landing = f.get("landing") or {}
    if (landing.get("year"), landing.get("quarter")) == (year, quarter):
        return landing["transcript"]
    try:
        doc = (remote_answer("transcript", ticker=ticker, year=year, quarter=quarter) if data.REMOTE
               else transcripts().transcript(ticker, year, quarter, with_head=False))
        if doc.get("segments"):
            head = next((c for c in f.get("calls", []) if (c["year"], c["quarter"]) == (year, quarter)), None)
            doc.update({k: head[k] for k in ("dates", "fiscal_period_label", "report_date", "fiscal_period_end_date")}
                       if head else {} if data.REMOTE else transcripts().head(ticker, year, quarter))
        return doc
    except Exception as e:
        return {"error": str(e) or type(e).__name__}


def transcript_pdf(ticker: str, year: str, quarter: str) -> bytes:
    """The transcript PDF: the one BIP wrote ahead, else the page's own generator (written once to a temp folder).
    Remote mode: BIP's /api/v2/transcripts/pdf (a PDF not written ahead is generated there: up to a minute)."""
    if data.REMOTE:
        status, body = data.fetch(f"/api/v2/transcripts/pdf?{urlencode({'ticker': ticker, 'year': year, 'quarter': quarter})}", timeout=60)
        return body if status == 200 else b""
    ready = STATE / "transcripts" / f"{ticker}_{year}_{quarter}_Earnings_Transcript.pdf"
    if ready.exists():
        return ready.read_bytes()
    out = Path(tempfile.gettempdir()) / "bip-transcripts"
    out.mkdir(exist_ok=True)
    path = transcripts().pdf(ticker, year, quarter, str(out))
    return Path(path).read_bytes() if path else b""


def landing(p: dict, year: str, quarter: str) -> dict:
    """The year and quarter a company opens on: the URL's if it has them, else its newest transcript."""
    y = year if year and year in p["years"] else p["default_year"]
    qs = p["quarters"].get(y) or p["all_quarters"]
    return {"year": y, "quarter": quarter if quarter and quarter in qs else qs[-1]}


def money(cell):
    """A view cell in millions ("27,067.00") as "$27.07B" / "$812M"."""
    n = company.parse_number(cell)
    return None if n is None else f"${company.fmt(n / 1000)}B" if abs(n) >= 1000 else f"${company.fmt(n, 0)}M"


def call_metrics(ticker: str, period_end, events: list, report_date) -> dict:
    """Revenue, EPS and their consensus for the call's quarter, matched by the fiscal period end date (data.ts callMetrics)."""
    def at(tab, spec, group=None):
        t = company.table(company.view(ticker, tab, "quarterly"))
        i = next((i for i, col in enumerate(t["columns"]) if period_end and col["end"] == period_end and col["kind"] != "F"), -1)
        row = next((r for r in next((s["rows"] for s in t["sections"] if s["name"] == group), []) if r["label"] == spec), None) \
            if group else company.find_row(t, spec)
        return "-" if i < 0 or row is None else row["cells"][i]
    in_view = at("estimates", "Average", "EPS Estimates")
    forecast = next((e["eps_forecast"] for e in events if e["date"] == report_date), None)
    return {"revenue": at("income_statement", "Total Revenue"), "revenue_consensus": at("estimates", "Average", "Revenue Estimates"),
            "eps": at("key_stats", "Diluted EPS Excl. Extra Items"),
            "eps_consensus": ("-" if forecast is None else company.to_fixed(forecast, 2)) if company.is_empty(in_view) else in_view}


def versus(m, actual, consensus, show, unit) -> dict:
    diff = company.difference(actual, consensus)
    if diff:
        return {"delta": (unit(diff), "down" if diff.startswith("-") else "up"), "delta_label": f"vs {show(consensus)} consensus"}
    return {"note": "Consensus not in the data" if m and not company.is_empty(actual) else None}


def figures(c: dict, doc: dict | None, quarter: str, events: list) -> None:
    m = call_metrics(c["ticker"], doc.get("fiscal_period_end_date"), events, doc.get("report_date")) if c["loaded"] and doc else None
    sign = lambda d: "−" if d[0] == "-" else "+"
    date = (doc or {}).get("report_date")
    ui.metric_strip(f"The {(doc or {}).get('fiscal_period_label') or ''} call", [
        {"label": f"{quarter} revenue", "value": m and money(m["revenue"]),
         **(versus(m, m["revenue"], m["revenue_consensus"], money, lambda d: f"{sign(d)}{money(d[1:]) or d[1:]}") if m else {})},
        {"label": f"{quarter} EPS", "value": f"${m['eps']}" if m and not company.is_empty(m["eps"]) else None,
         **(versus(m, m["eps"], m["eps_consensus"], lambda x: f"${x}", lambda d: f"{sign(d)}${d[1:]}") if m else {})},
        {"label": f"{quarter} comparable sales", "value": None, "note": "Not in the data"},
        {"label": "Call date", "value": company.day(date, False) if date else None, "note": company.weekday(date, "long") if date else None},
        {"label": "Call length", "value": None, "note": "Not in the transcript"},
    ], fig="s")


def is_operator(speaker: str) -> bool:
    return re.fullmatch(r"operator", speaker.strip(), re.I) is not None


def split_transcript(segments: list) -> tuple[list, list]:
    """Prepared remarks and Q&A: the Q&A starts where the operator announces it."""
    at = next((i for i, s in enumerate(segments) if re.search(r"question[- ]and[- ]answer|first question|take (our|your) (first )?question", s["text"], re.I)
               and re.search(r"operator", s["speaker"], re.I)), -1)
    return (segments, []) if at < 0 else (segments[:at], segments[at:])


# find in the transcript, in the browser (Calls.tsx Reader): marks every match, "n of N matches", previous / next
# no "<" before a letter or "/" in the script: Streamlit's DOMPurify drops a script whose text looks like markup
FIND_JS = """<script>(() => {
  // Streamlit runs an st.html script once, apart from its markup: one observer wires every form that appears, now or later
  if (window.bipFind) return window.bipFind();
  const wire = () => document.querySelectorAll("form.a2-find:not([data-on])").forEach(form => {
    form.dataset.on = "1";
    const box = form.parentElement;
    const input = form.querySelector("input"), count = form.querySelector(".a2-find__n"), [prev, next] = form.querySelectorAll("button");
    const body = box.querySelector(".a2-trs");
    let hits = [], current = 0, timer = 0;
    const clear = () => body.querySelectorAll("mark.a2-hit").forEach(m => m.replaceWith(m.textContent));
    const show = jump => {
      hits.forEach((m, i) => m.classList.toggle("a2-hit--cur", i === current));
      count.hidden = !input.value.trim() || input.value.trim().length < 2;
      count.textContent = hits.length ? `${current + 1} of ${hits.length} matches` : "No matches";
      prev.disabled = next.disabled = !hits.length;
      if (jump && hits[current]) hits[current].scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    };
    const find = () => {
      clear(); body.normalize(); hits = []; current = 0;
      const term = input.value.trim();
      if (term.length > 1) {
        const rx = new RegExp(term.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&"), "gi");
        for (const p of body.querySelectorAll("p")) {
          const text = p.textContent;
          if (!rx.test(text)) continue;
          rx.lastIndex = 0;
          p.innerHTML = text.replace(/[&<>]/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[ch])
            .replace(new RegExp(rx.source.replace(/&/g, "&amp;").replace(/[<]/g, "&lt;").replace(/>/g, "&gt;"), "gi"), s => `\\x3cmark class="a2-hit">${s}\\x3c/mark>`);
        }
        hits = [...body.querySelectorAll("mark.a2-hit")];
      }
      show(false);
    };
    const step = by => { if (hits.length) { current = (current + by + hits.length) % hits.length; show(true); } };
    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(find, 150); });
    form.addEventListener("submit", e => { e.preventDefault(); clearTimeout(timer); if (!hits.length) find(); step(1); });
    prev.addEventListener("click", () => step(-1));
    next.addEventListener("click", () => step(1));
  });
  window.bipFind = wire;
  new MutationObserver(wire).observe(document.body, { childList: true, subtree: true });
  wire();
})();</script>"""


def reader(c: dict, doc: dict | None, at: dict | None) -> None:
    segments = (doc or {}).get("segments") or []
    prepared, questions = split_transcript(segments)
    asked = [(len(prepared) + j + 1, questions[j + 1]["speaker"]) for j, s in enumerate(questions)
             if is_operator(s["speaker"]) and re.search("question", s["text"], re.I) and j + 1 < len(questions)
             and not is_operator(questions[j + 1]["speaker"])]
    toc = ""
    if segments:
        toc = ('<nav class="a2-toc" aria-label="Transcript contents"><p class="a2-toc__g">Prepared remarks</p>'
               + "".join(f'<a href="#t-{i}">{escape(s["speaker"])}</a>' for i, s in enumerate(prepared) if not is_operator(s["speaker"])))
        if questions:
            toc += (f'<p class="a2-toc__g">Questions and answers · {len(asked)} question{"" if len(asked) == 1 else "s"}</p>'
                    + "".join(f'<a href="#t-{i}">Question {n + 1} · {escape(who)}</a>' for n, (i, who) in enumerate(asked)))
        toc += "</nav>"
    left, right = st.columns([361, 727])  # Next.js .dk-card--4 / --8 widths (355 / 721 px at 1440): Streamlit takes ~6 px off each column for the gap
    with left:
        st.html('<section class="dk-card dk-card--4 bip-toc" aria-labelledby="c-toc" style="position: sticky; top: var(--cs-space-4); '
                'max-height: calc(100vh - var(--cs-space-8)); overflow-y: auto;"><header class="dk-card__head"><h2 id="c-toc">Contents</h2></header>'
                f'{toc}</section>')
    pdf = {"data": lambda: transcript_pdf(c["ticker"], at["year"], at["quarter"]), "mime": "application/pdf",
           "file_name": f"{c['ticker']}_{at['year']}_{at['quarter']}_Earnings_Transcript.pdf"} if at else None
    article = lambda s, i: (f'<article class="a2-tr" id="t-{i}"><h4 class="a2-tr__who">{escape(s["speaker"])}</h4>'
                            + "".join(f"<p>{escape(line.strip())}</p>" for line in s["text"].split("\n") if line.strip()) + "</article>")
    with right, ui.card("Transcript", key="bipcard-c-tr", anchor="c-tr", download=pdf, note="Speakers are shown as named in the transcript"):
        if segments:
            body = ('<form class="a2-find" role="search"><label class="dk-sr" for="a2-find">Search this transcript</label>'
                    '<input class="a2-find__in" id="a2-find" type="search" placeholder="Search this transcript" autocomplete="off">'
                    '<span class="a2-find__n" role="status" hidden></span>'
                    f'<button class="dk-icon-btn a2-find__prev" type="button" aria-label="Previous match" disabled>{ui.icon("down")}</button>'
                    f'<button class="dk-icon-btn" type="button" aria-label="Next match" disabled>{ui.icon("down")}</button></form>'
                    '<style>.stHtml .a2-tr__sec { padding-bottom: var(--cs-space-2); }</style>'  # bip.css zeroes st.html heading padding
                    '<div class="a2-trs"><h3 class="a2-tr__sec" id="t-prep">Prepared remarks</h3>'
                    + "".join(article(s, i) for i, s in enumerate(prepared))
                    + (('<h3 class="a2-tr__sec" id="t-qa">Questions and answers</h3>'
                        + "".join(article(s, len(prepared) + j) for j, s in enumerate(questions))) if questions else "") + "</div>")
            st.html(body + FIND_JS, unsafe_allow_javascript=True)
        elif doc and doc.get("non_sec"):
            hint = "Download it with the button above" if doc.get("pdf") else f"No transcript file for this {c['name']} call"
            st.html(f'<p class="dk-empty"><b>This call is a PDF</b>{escape(hint)}</p>')
        else:
            st.html('<p class="dx-note">No transcript for this call</p>')


def past_calls(c: dict, p: dict, at: dict) -> None:
    calls = [{"year": y, "quarter": q} for y in p["years"] if y != "ALL"
             for q in reversed([q for q in p["quarters"].get(y, []) if q != "ALL"])][:8]
    listed = calls_file(c["ticker"]).get("calls", [])
    items = ""
    for call in calls:
        t = next((x for x in listed if (x["year"], x["quarter"]) == (call["year"], call["quarter"])), None) or {}
        now = (call["year"], call["quarter"]) == (at["year"], at["quarter"])
        name = t.get("fiscal_period_label") or f"{call['quarter']} {call['year']}"
        items += (f'<li><a class="a2-calls__a" href="{escape(ui.here(year=call["year"], quarter=call["quarter"]))}"{" aria-current=page" if now else ""}>'
                  f'<span class="a2-calls__q">{escape(name)}</span>'
                  f'<span>{escape(company.call_day(t.get("report_date")))}</span>{"<span class=a2-calls__now>Viewing</span>" if now else ""}</a></li>')
    with ui.card("Past calls", key="bipcard-c-past", sub=f"The last {len(calls)} quarters · latest first", fold=True, open=False):
        st.html(f'<ul class="a2-calls">{items}</ul>')


c = company.frame()
if c:
    t = c["ticker"]
    try:
        p, problem = periods(t), ""
    except Exception as e:
        p, problem = None, str(e) or type(e).__name__
    years = [y for y in (p or {}).get("years", []) if y != "ALL"]
    at = landing(p, ui.query("year"), ui.query("quarter")) if p and years else None
    doc = transcript(t, at["year"], at["quarter"]) if at else None
    problem = problem or (doc or {}).get("error", "")
    doc = None if (doc or {}).get("error") else doc
    label = (doc or {}).get("fiscal_period_label")
    label = label if label is not None else (f"{at['quarter']} {at['year']}" if at else "")
    quarter = label.split(" ")[0] or "Quarter"
    date = (doc or {}).get("report_date")
    events = company.earnings(t, int(date[:4]) if date else None)
    upcoming = company.next_report(events)

    names = [data.short_name(x["n"]) for x in data.companies()]
    label_of = lambda x: f"{data.short_name(x['n'])} ({x['t']})" if names.count(data.short_name(x["n"])) > 1 else data.short_name(x["n"])
    listed = next((x for x in data.companies() if x["t"] == t), None)
    current = label_of(listed) if listed else c["name"]
    quarters = [q for q in p["quarters"].get(at["year"], []) if q != "ALL"] if at else []
    pills = (ui.pill_html("Company", current, [(label_of(x), ui.here(t=x["t"], year=None, quarter=None)) for x in data.companies()] or [(current, ui.here())])
             + ui.pill_html("Year", at["year"] if at else "—", [(y, ui.here(year=y, quarter=([q for q in p["quarters"].get(y, []) if q != "ALL"] or [None])[-1]))
                                                              for y in years] or [("—", ui.here())])
             + ui.pill_html("Quarter", at["quarter"] if at else "—", [(q, ui.here(year=at["year"], quarter=q)) for q in quarters] or [("—", ui.here())]))

    ui.page_title("Earnings calls", " · ".join(x for x in ("Earnings call transcript", label, company.call_day(date)) if x) if doc else "Earnings call transcript", c["name"])
    st.html(f'<div class="dk-filters as-filters" role="group" aria-label="Pick a call">{pills}</div>')
    if problem:
        st.html(f'<p class="dx-note" role="alert">The transcript could not be loaded: {escape(problem)}</p>')
    elif p and not years:
        st.html(f'<p class="dk-empty"><b>No earnings call transcripts</b>There are no transcripts for {escape(c["name"])}.</p>')
    else:
        with ui.grid():
            figures(c, doc, quarter, events)
            reader(c, doc, at)
            if p and at:
                past_calls(c, p, at)
    who = (doc or {}).get("company_name") or c["title"]["full"]
    ui.sources([
        ("Transcript", f"{who} earnings call{f', {company.call_day(date)}' if date else ''} · speakers as named in the transcript"),
        ("Revenue and EPS", "Quarterly income statement (total revenue) and key stats (diluted EPS excl. extra items), for the quarter the call covers"),
        ("Consensus", "Average analyst estimate for that quarter; once the quarter is reported, the earnings calendar's EPS forecast"),
        ("Past calls", f"{who} earnings calls · transcripts"),
    ], source=f"Source: {who} earnings call{f', {label}' if label else ''} · transcript",
        next_release=f"Next call: {company.call_day(upcoming['date'])}" if upcoming else "")
