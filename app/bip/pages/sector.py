"""/sector: the sector overview (BIP-NextJs web/src/sector/Sector.tsx, design data/bip-sector.html).

Entity header with Period and Companies, metric strip, two bar charts and the sortable "Companies compared" table. Every
figure is the sector file's (v1/sector/<slug>.<period>); a company subset is cut from its rows here (cards_for, the
same rules as the file's own cards). A figure with no source shows "—". The Companies picker, the table's sort and its
CSV run in the browser (one delegated script, SCRIPT), as in Next.js: sorting or searching never reruns the page.
"""
import json
import math
import statistics
from datetime import date
from html import escape

import streamlit as st

from bip import data, ui
from bip.macro_format import fixed, grouped

CHART_MAX = 8
MINUS = "−"
SORT_UP = "M12 19V5M6 11l6-6 6 6"
SORT_DOWN = "M12 5v14M6 13l6 6 6-6"
UPDOWN = "M8 9.5l4-4 4 4M8 14.5l4 4 4-4"
SEARCH = "M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13zM20 20l-4.6-4.6"
COLUMNS = [("name", "Company"), ("market_value", "Market value"), ("revenue", "Revenue"), ("revenue_growth", "Revenue growth"),
           ("operating_margin", "Operating margin"), ("stores", "Stores"), ("sales_per_store", "Sales per store")]


# ── numbers as Sector.tsx writes them ────────────────────────────────────────────────────────────────────────────────
def sign(v: float) -> str:
    return MINUS if v < 0 else "+"


def money(v) -> str:
    if v is None:
        return "—"
    a, s = abs(v), MINUS if v < 0 else ""
    for size, unit, digits in ((1e12, "T", 2), (1e9, "B", 1), (1e6, "M", 1), (1e3, "K", 1)):
        if a >= size:
            return f"{s}${fixed(a / size, digits)}{unit}"
    return f"{s}${fixed(a, 0)}"


def percent(v, signed: bool = False) -> str:
    if v is None:
        return "—"
    shown = fixed(abs(v) * 100, 1)
    lead = "" if float(shown) == 0 else sign(v) if signed else MINUS if v < 0 else ""
    return f"{lead}{shown}%"


def billions(v: float) -> float:
    """Market value in $ billions for the chart: whole above 10, else enough decimals to stay above zero ($0.24)."""
    b = v / 1e9
    scale = 1 if b >= 10 else 10 if b >= 1 else 100
    return math.floor(b * scale + 0.5) / scale


def close_date(iso: str | None, year: bool = False) -> str:
    if not iso:
        return "latest"
    d = date.fromisoformat(iso)
    return f"{d:%b} {d.day}" + (f", {d.year}" if year else "")


def figure(v: float):
    """A number as JavaScript prints it (12.0 → 12), for the charts' read-out labels."""
    return int(v) if float(v).is_integer() else v


# ── the metric strip for a company subset (Sector cards.ts, api/sector.py cards_for) ─────────────────────────────────
def cards_for(rows: list[dict], members: int) -> dict:
    def median(values):
        return statistics.median(values) if values else None

    def total(key, need=None):
        use = [r for r in rows if r.get(key) is not None and (need is None or r.get(need) is not None)]
        return sum(r[key] for r in use), len(use)

    def change(now, before):
        return now / before - 1 if before else None

    (mv, mv_n), (mv_pair, mv_pair_n), (mv_prior, _) = total("market_value"), total("market_value", "market_value_prior"), total("market_value_prior", "market_value")
    (rev, rev_n), (rev_pair, rev_pair_n), (rev_prior, _) = total("revenue"), total("revenue", "revenue_prior"), total("revenue_prior", "revenue")
    margins = [r["operating_margin"] for r in rows if r.get("operating_margin") is not None]
    both = [r for r in rows if r.get("operating_margin") is not None and r.get("operating_margin_prior") is not None]
    med_prior, med_both = median([r["operating_margin_prior"] for r in both]), median([r["operating_margin"] for r in both])
    (stores, stores_n), (stores_pair, net_n), (stores_prior, _) = total("stores"), total("stores", "stores_prior"), total("stores_prior", "stores")
    return {
        "market_value": {"total": mv, "n": mv_n, "prior_total": mv_prior or None, "change": change(mv_pair, mv_prior), "n_change": mv_pair_n},
        "revenue": {"total": rev, "n": rev_n, "prior_total": rev_prior or None, "change": change(rev_pair, rev_prior), "n_change": rev_pair_n},
        "operating_margin": {"median": median(margins), "n": len(margins), "prior_median": med_prior,
                             "change_points": (med_both - med_prior) * 100 if both else None, "n_change": len(both)},
        "stores": {"total": stores or None, "n": stores_n, "net_change": stores_pair - stores_prior if net_n else None, "n_change": net_n},
        "companies": {"count": members, "compared": len(rows)},
    }


# ── the browser side: Companies picker, sort, CSV, fold state, #compare ──────────────────────────────────────────────
STYLE = """<style>
.sc-pop { position: fixed; inset: auto; margin: 0; color: var(--cs-color-text-primary);
  opacity: 1; transform: none; transition: opacity var(--cs-motion-enter-1) var(--cs-motion-easing-enter), transform var(--cs-motion-enter-1) var(--cs-motion-easing-enter), display var(--cs-motion-enter-1) allow-discrete, overlay var(--cs-motion-enter-1) allow-discrete; }
.sc-pop:not(:popover-open) { opacity: 0; transform: translateY(-4px); }
@starting-style { .sc-pop:popover-open { opacity: 0; transform: translateY(-4px); } }
.sc-pop .dk-pick__item { cursor: pointer; }
.sc-pop :is(.dk-pick__item, [data-none])[hidden] { display: none; }
.sc-pop .dk-pick__item:has(input:disabled) { cursor: default; }
.sc-pop input[type="checkbox"] { flex: none; width: var(--cs-density-indicator-size); height: var(--cs-density-indicator-size); margin: 0; accent-color: var(--cs-color-action-neutral); }
.sc-pop .dk-pick__foot { align-items: center; }
@media (prefers-reduced-motion: reduce) { .sc-pop { transition: none; } }
</style>"""

SCRIPT = """<script>(() => {
const V = 5, d = document;
if (window.bipSector?.v === V) return window.bipSector.draw();
window.bipSector?.off();
const ICON = { up: "%(up)s", down: "%(down)s", none: "%(none)s" };
const state = { v: V, sort: { key: "market_value", desc: true }, open: false, focus: "", pending: null, folded: false, scrolled: false };
const pop = () => d.getElementById("sector-companies"), pill = () => d.querySelector("button[popovertarget='sector-companies'].dk-pill");
const shortName = full => full.replace(/,?\\s+(Inc|Corporation|Corp|Co|Company|Ltd|plc|Holdings?|Group)\\b\\.?/gi, "").trim() || full;
const glyph = path => {   // no markup in this script: st.html's sanitizer drops a script whose text has tags
  const NS = "http://www.w3.org/2000/svg", svg = d.createElementNS(NS, "svg"), p = d.createElementNS(NS, "path");
  svg.setAttribute("class", "dk-i"); svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("aria-hidden", "true");
  p.setAttribute("d", path); svg.append(p);
  return svg;
};
const info = () => JSON.parse(d.getElementById("sc-data")?.textContent || "null");

// the table: sorted as last chosen (Sector.tsx keeps its sort while the page changes period or companies)
function sortRows() {
  const t = d.getElementById("sc-table"), page = info();
  if (!t || !page) return;
  const { key, desc } = state.sort, value = r => key === "name" ? shortName(r.name) : r[key];
  const order = page.rows.map((r, i) => [r, i]).sort(([a], [b]) => {
    const x = value(a), y = value(b);
    if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1;
    const o = typeof x === "string" ? x.localeCompare(y) : x - y;
    return desc ? -o : o;
  });
  const body = t.tBodies[0], trs = [];
  for (const tr of body.rows) trs[tr.dataset.i] = tr;
  for (const [, i] of order) body.appendChild(trs[i]);
  for (const th of t.tHead.rows[0].cells) {
    const on = th.dataset.key === key;
    on ? th.setAttribute("aria-sort", desc ? "descending" : "ascending") : th.removeAttribute("aria-sort");
    th.querySelector(".dk-i").replaceWith(glyph(on ? (desc ? ICON.down : ICON.up) : ICON.none));
  }
  const label = d.getElementById("sc-sorted");
  if (label) label.textContent = page.labels[key].toLowerCase();
  state.order = order.map(([r]) => r);
}
function download() {
  const page = info();
  if (!page) return;
  const cell = v => { const t = v == null ? "" : String(v); return /[",\\r\\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t; };
  const keys = Object.keys(page.labels).slice(1);
  const rows = [["Company", "Ticker", ...keys.map(k => page.labels[k])], ...(state.order || page.rows).map(r => [r.name, r.ticker, ...keys.map(k => r[k])])];
  const a = d.createElement("a");
  a.href = URL.createObjectURL(new Blob(["\\uFEFF" + rows.map(r => r.map(cell).join(",")).join("\\r\\n")], { type: "text/csv;charset=utf-8" }));
  a.download = page.file;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
}

// the Companies picker: ticks change the URL (one rerun each); the list shows the new state at once
function place() {
  const p = pop(), b = pill();
  if (!p || !b) return;
  const r = b.getBoundingClientRect();
  p.style.left = `${Math.round(Math.min(r.left, innerWidth - p.offsetWidth - 16))}px`;
  p.style.top = `${Math.round(r.bottom + 4)}px`;
}
function show(list) {
  const p = pop();
  if (!p) return;
  const all = JSON.parse(p.dataset.members), names = Object.fromEntries(all.map(m => [m.ticker, m.name]));
  const ticked = list.length ? list : all.map(m => m.ticker);
  for (const box of p.querySelectorAll("input[type=checkbox]")) {
    box.checked = ticked.includes(box.value);
    box.disabled = ticked.length === 1 && ticked[0] === box.value;
  }
  p.querySelector("[data-all]").disabled = !list.length;
  const v = pill()?.querySelector(".dk-pill__v");
  if (v) v.textContent = !list.length ? `All ${all.length || ""}`.trim()
    : list.length <= 2 ? list.map(t => shortName(names[t] ?? t)).join(", ") : `${list.length} of ${all.length}`;
}
function choose(change) {
  const p = pop(), all = JSON.parse(p.dataset.members).map(m => m.ticker);
  const current = state.pending ?? p.dataset.chosen.split(",").filter(Boolean);
  let list = change(current, all);
  if (list.length === all.length) list = [];
  state.pending = list;
  show(list);
  const q = new URLSearchParams(location.search);
  list.length ? q.set("companies", list.join(",")) : q.delete("companies");
  window.bip.go(`${location.pathname}?${q}`);
}
function filter(text) {
  const p = pop(), query = text.trim().toLowerCase();
  let any = false;
  for (const item of p.querySelectorAll(".dk-pick__item")) {
    item.hidden = !!query && !item.dataset.find.includes(query);
    any ||= !item.hidden;
  }
  const none = p.querySelector("[data-none]");
  none.hidden = any;
  none.replaceChildren(...(any ? [] : [Object.assign(d.createElement("span"), { textContent: "No company matches" })]));
}
// each time the header is drawn again (a rerun): the picker stays open, with the ticks not yet answered
function reopen() {
  const p = pop();
  if (!p) return;
  if (state.pending && state.pending.join(",") === p.dataset.chosen) state.pending = null;
  if (state.pending) show(state.pending);
  if (state.open && !p.matches(":popover-open")) {
    p.showPopover();
    place();
    p.querySelector(`input[value="${CSS.escape(state.focus)}"]`)?.focus({ preventScroll: true });
  }
}

const on = {
  click: e => {
    const sortBy = e.target.closest?.("#sc-table button.a2-sort");
    if (sortBy) {
      const key = sortBy.closest("th").dataset.key;
      state.sort = { key, desc: state.sort.key === key ? !state.sort.desc : key !== "name" };
      return sortRows();
    }
    if (e.target.closest?.("#compare [data-csv]")) return download();
    if (e.target.closest?.("#sector-companies [data-all]")) choose(() => []);
  },
  change: e => {
    const box = e.target.closest?.("#sector-companies input[type=checkbox]");
    if (!box) return;
    state.focus = box.value;
    choose((current, all) => { const on = current.length ? current : all; return on.includes(box.value) ? on.filter(t => t !== box.value) : [...on, box.value]; });
  },
  input: e => { if (e.target.closest?.("#sector-companies input[type=search]")) filter(e.target.value); },
  toggle: e => {
    if (e.target.id === "sector-companies") {
      state.open = e.newState === "open";
      if (state.open) place();
      else { const s = e.target.querySelector("input[type=search]"); if (s) { s.value = ""; filter(""); } }
    } else if (e.target.matches?.("#compare > details")) state.folded = !e.target.open;
  },
  focusout: e => {
    const p = pop(), to = e.relatedTarget;
    if (p && p.contains(e.target) && to && !p.contains(to) && to !== pill()) p.hidePopover();
  },
};
for (const [k, f] of Object.entries(on)) d.addEventListener(k, f, true);
const redrawn = new MutationObserver(list => {
  if (list.some(m => [...m.addedNodes].some(n => n.nodeType === 1 && (n.id === "sector-companies" || n.querySelector("#sector-companies"))))) reopen();
});
redrawn.observe(d.body, { childList: true, subtree: true });
state.off = () => { redrawn.disconnect(); for (const [k, f] of Object.entries(on)) d.removeEventListener(k, f, true); };
state.draw = () => {
  sortRows();
  const fold = d.querySelector("#compare > details");
  if (fold && state.folded) fold.open = false;
  // "Companies compared" opened by its link (#compare) on a fresh load: once the table is drawn
  if (!state.scrolled && location.hash === "#compare" && d.getElementById("compare")) { state.scrolled = true; d.getElementById("compare").scrollIntoView(); }
};
window.bipSector = state;
state.draw();
})();</script>""" % {"up": SORT_UP, "down": SORT_DOWN, "none": UPDOWN}


def companies_pill(members: list[dict], chosen: list[str]) -> str:
    """The Companies filter (Sector.tsx CompaniesPill): a pill opening a checkbox list of the sector's members (native
    popover). None ticked = all."""
    names = {m["ticker"]: m["name"] for m in members}
    value = (f"All {len(members) or ''}".strip() if not chosen
             else ", ".join(data.short_name(names.get(t, t)) for t in chosen) if len(chosen) <= 2
             else f"{len(chosen)} of {len(members)}")
    ticked = chosen or list(names)
    items = "".join(
        f'<label class="dk-pick__item" data-find="{escape(f"{m["name"]} {m["ticker"]}".lower())}">'
        f'<input type="checkbox" value="{escape(m["ticker"])}"{" checked" if m["ticker"] in ticked else ""}'
        f'{" disabled" if ticked == [m["ticker"]] else ""}>'
        f'<span class="dk-pick__tx"><span class="dk-pick__name">{escape(data.short_name(m["name"]))}</span>'
        f'<span class="dk-pick__meta">{escape(m["ticker"])}</span></span></label>' for m in members)
    search = (f'<div class="dk-pick__search"><i class="dk-i" data-svg="{SEARCH}"></i>'
              '<input type="search" placeholder="Find a company" aria-label="Find a company" autocomplete="off"></div>') if len(members) > 10 else ""
    none = '<p class="dk-pick__group" data-none><span>No company matches</span></p>' if not members else '<p class="dk-pick__group" data-none hidden></p>'
    return (f'<button class="dk-pill" type="button" popovertarget="sector-companies" aria-haspopup="dialog"{"" if members else " disabled"}>'
            f'<span class="dk-pill__k">Companies</span><span class="dk-pill__v">{escape(value)}</span>{ui.icon("down")}</button>'
            f'<div id="sector-companies" class="dk-pick__pop sc-pop" popover="auto" role="dialog" tabindex="-1" aria-label="Choose companies to compare"'
            f' data-members="{escape(json.dumps(members))}" data-chosen="{escape(",".join(chosen))}">{search}'
            f'<div class="dk-pick__scroll" role="group" aria-label="Companies">{items}{none}</div>'
            f'<div class="dk-pick__foot"><button class="dk-btn dk-btn--ghost" type="button" data-all{"" if chosen else " disabled"}>All companies</button>'
            '<button class="dk-btn dk-btn--outline" type="button" popovertarget="sector-companies" popovertargetaction="hide">Done</button></div></div>')


def compare_card(sector: str, basis: str, rows: list[dict], n) -> str:
    """"Companies compared": the design's fold card, sortable headers, a row per company linking to its Financials, and
    the CSV of the rows as sorted (both in the browser)."""
    show = {"name": lambda r: data.short_name(r["name"]), "market_value": lambda r: money(r["market_value"]), "revenue": lambda r: money(r["revenue"]),
            "revenue_growth": lambda r: percent(r["revenue_growth"], True), "operating_margin": lambda r: percent(r["operating_margin"]),
            "stores": lambda r: grouped(r["stores"]), "sales_per_store": lambda r: money(r["sales_per_store"])}
    head = "".join(f'<th scope="col" data-key="{key}"{" class=num" if i else ""}{" aria-sort=descending" if key == "market_value" else ""}>'
                   f'<button class="a2-sort" type="button">{label}<i class="dk-i" data-svg="{SORT_DOWN if key == "market_value" else UPDOWN}"></i>'
                   f'</button></th>' for i, (key, label) in enumerate(COLUMNS))
    body = "".join(
        f'<tr data-i="{i}"><th scope="row"><a class="dk-link" href="{escape(ui.href("/company/financials", t=r["ticker"]))}" title="{escape(r["name"])}">'
        f'{escape(show["name"](r))}</a> <span class="as-vs">{escape(r["ticker"])}</span></th>'
        + "".join(f'<td class="num">{show[key](r)}</td>' for key, _ in COLUMNS[1:]) + "</tr>" for i, r in enumerate(rows))
    payload = {"file": f"{sector} · companies compared ({basis}).csv", "labels": dict(COLUMNS),
               "rows": [{"ticker": r["ticker"], "name": r["name"], **{k: r.get(k) for k, _ in COLUMNS[1:]}} for r in rows]}
    download = (f'<button class="dk-icon-btn as-fold__dl" type="button" data-csv aria-label="Download Companies compared" title="Download">'
                f'{ui.icon("download")}</button>') if rows else ""
    return (f'<section class="dk-card dk-card--12 as-fold" id="compare" aria-labelledby="sc-compare-h"><details open>'
            f'<summary class="as-fold__sum"><span class="as-fold__t"><span id="sc-compare-h" class="as-fold__h">Companies compared</span>'
            f'<span class="as-fold__s">{len(rows)} of {n if n is not None else "—"} · {basis} · sorted by <span id="sc-sorted">market value</span></span></span>'
            f'<span class="as-fold__hint" data-open="Hide" data-closed="Show"></span>{ui.icon("down", "as-fold__chev")}</summary>'
            f'<div class="as-fold__body"><div class="dk-tablewrap" role="region" aria-label="Companies compared, scrolls sideways" tabindex="0">'
            f'<table class="dk-rows as-table" id="sc-table"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div></div></details>'
            f'{download}</section><script type="application/json" id="sc-data">{json.dumps(payload).replace("</", "<\\/")}</script>')


def change_delta(change):
    return (percent(change, True), "down" if change < 0 else "up") if change is not None else None


def overview(shown: dict) -> None:
    """Metric strip, the two charts, Companies compared and Sources, for the rows shown (all, or the chosen companies')."""
    rows = [r for r in shown["rows"] if not chosen or r["ticker"] in chosen]
    cards = cards_for(rows, shown["n_companies"]) if chosen else shown["cards"]
    n = shown["n_companies"]
    margin, stores = cards["operating_margin"], cards["stores"]
    margin_still = margin["change_points"] is not None and abs(margin["change_points"]) < 0.05
    with ui.grid():
        ui.metric_strip("The sector in figures", [
            {"label": "Market value", "value": money(cards["market_value"]["total"]), "delta": change_delta(cards["market_value"]["change"])},
            {"label": f"Revenue, {basis}", "value": money(cards["revenue"]["total"]), "delta": change_delta(cards["revenue"]["change"])},
            {"label": "Operating margin, median", "value": percent(margin["median"]),
             "delta": (f"{sign(margin['change_points'])}{fixed(abs(margin['change_points']), 1)} pts", "down" if margin["change_points"] < 0 else "up")
             if margin["change_points"] is not None and not margin_still else None,
             "note": "no change on a year ago" if margin_still else None},
            {"label": "Stores", "value": grouped(stores["total"]), "delta_label": "net, fiscal year",
             "delta": (f"{sign(stores['net_change'])}{grouped(abs(stores['net_change']))}", "down" if stores["net_change"] < 0 else "up")
             if stores["net_change"] is not None else None},
            {"label": "Companies", "value": str(cards["companies"]["count"]), "note": f"{cards['companies']['compared']} compared below"},
        ])

        charted = [r for r in rows if r["market_value"] is not None][:CHART_MAX]
        tickers = len(charted) > 6 or any(len(data.short_name(r["name"])) > 16 for r in charted)   # long names collide under bars
        label = (lambda r: r["ticker"]) if tickers else (lambda r: data.short_name(r["name"]))
        margins = sorted((r for r in charted if r["operating_margin"] is not None), key=lambda r: -r["operating_margin"])
        chart_note = f"The {CHART_MAX} largest of {len(rows)} by market value" if len(rows) > CHART_MAX else ""
        left, right = st.columns(2, gap="small")
        with left, ui.card("Market value, $ billions", note=chart_note):
            ui.bar_chart([billions(r["market_value"]) for r in charted], [label(r) for r in charted], key="sector-mv", fmt="usd",
                         label=f"Market value at the {close_date(as_of)} close, billions of dollars: "
                               + ", ".join(f"{data.short_name(r['name'])} {figure(billions(r['market_value']))}" for r in charted) + ".")
        with right, ui.card(f"Operating margin, {basis}", key="bipcard-operating-margin", note=chart_note):
            ui.bar_chart([math.floor(r["operating_margin"] * 1000 + 0.5) / 10 for r in margins], [label(r) for r in margins], key="sector-om",
                         fmt={"suffix": "%", "digits": 1},
                         label=f"Operating margin, {basis}: " + ", ".join(f"{data.short_name(r['name'])} {percent(r['operating_margin'])}" for r in margins)
                               + f". Sector median {percent(margin['median'])}.")

        st.html(STYLE + compare_card(sector, basis, rows, n) + SCRIPT, unsafe_allow_javascript=True)

    compared = cards["companies"]["compared"]
    store_note = "—"
    if stores:
        store_note = f"{stores['n']} of {data.company_count(compared)} report one" + (
            f"; the net change covers the {stores['n_change']} with two year-end counts" if stores["n_change"] else "; none has two year-end counts, so no net change")
    ui.sources([
        ("Market value, $ billions", f"Market data at the {close_date(as_of, True)} close · a year ago: the same company valued at that day’s close and share count"),
        (f"Operating margin, {basis}", f"Company filings · operating income over revenue · sector median of {data.company_count(margin['n'])} is {percent(margin['median'])}"
         + (" · change against the same quarter a year earlier" if period == "quarterly" else "")),
        ("Stores", f"Company filings, count at each fiscal year end; net = latest year-end count less the one before · {store_note}"),
        ("Companies compared", f"Company filings, {basis} · sales per store is latest fiscal year revenue over year-end stores · market value at the {close_date(as_of)} close"),
        *([(sector, f"Coresight industries {', '.join(group['industries'])} · US-listed companies only")] if group.get("industries") else []),
    ])


# ── the page ─────────────────────────────────────────────────────────────────────────────────────────────────────────
sector = ui.query("s")
if not sector:   # no ?s=: nothing opens by default, the reader looks a sector up
    ui.page_title("Sector", "Choose a sector to see its companies")
    ui.lookup("sector")
else:
    period = "quarterly" if ui.query("period") == "quarterly" else "annual"
    chosen = [t for t in ui.query("companies").split(",") if t]
    group = next((s for s in data.sectors() if s["name"] == sector), None)
    unknown = bool(data.sectors()) and not group
    file = data.load(f"v1/sector/{group['slug']}.{period}") if group else None
    if group:   # the other period is read now, so switching draws at once
        data.load(f"v1/sector/{group['slug']}.{'quarterly' if period == 'annual' else 'annual'}")
    shown = file if file and file.get("sector") == sector else None   # never another sector's numbers under this name

    members = shown["members"] if shown else []
    ui.header_filter(companies_pill(members, chosen))

    basis = "latest quarter" if period == "quarterly" else "latest fiscal year"
    as_of = shown["as_of"].get("market_value") if shown else None
    ui.page_title("Sector overview", "" if unknown else f"{basis[0].upper()}{basis[1:]} for each company · market value at the {close_date(as_of)} close",
                  entity_name=sector,
                  actions="" if unknown else ui.segmented_markup("Period", {"annual": "Annual", "quarterly": "Quarterly"}, "period", "annual"))

    if not shown and data.preparing():
        st.html(data.PREPARING_NOTE)
    elif unknown or not shown:
        reason = (f"There is no sector named “{sector}”. Choose one from Viewing in the sidebar." if unknown or file is None
                  else "The sector file names another sector.")
        st.html(f'<div class="dk-empty"><b>This sector could not be loaded</b>{escape(reason)}</div>')
    else:
        overview(shown)
