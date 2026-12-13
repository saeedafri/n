// BIP Home (BIP-NextJs web/app/page.tsx, same markup and classes): look up a company or sector, recent visits, saved
// views and watch lists, this week's releases, the three levels and "Show me around". Saved views, recent and last
// visits are the browser's own (localStorage, as in Next.js); the lists come from bip/pages/home.py.
const { esc, icon, ICONS, link } = bip;
const PAGE_OF = { company: ["Company", ICONS.building], sector: ["Sector overview", ICONS.layers], macro: ["Macro", ICONS.globe] };
const CARDS = 4;
const day = iso => new Date(`${iso.slice(0, 10)}T12:00:00`);
const short = (d, opts) => d.toLocaleDateString("en-US", opts);
const isoDay = d => d.toLocaleDateString("en-CA");
const a = (href, inner, attrs = "") => `<a href="${esc(link(href))}"${attrs}>${inner}</a>`;

/** A saved view's entity and filters in words: "TGT · quarterly · last 10 years". */
function describe(url) {
  const q = new URLSearchParams(url.split("?")[1]?.split("#")[0]);
  return [q.get("t") ?? q.get("s") ?? (url.startsWith("/macro") ? "United States" : ""),
    q.get("period") === "quarterly" ? "quarterly" : "", q.get("adj") === "nsa" ? "not seasonally adjusted" : "",
    q.get("range") ? (q.get("range") === "all" ? "all years" : `last ${q.get("range")} years`) : ""].filter(Boolean).join(" · ");
}

function savedSection(d, all) {
  const saved = bip.saved(), lists = d.watchlists, total = saved.length + lists.length;
  const hidden = all ? 0 : Math.max(0, total - CARDS);
  const count = [saved.length && `${saved.length} saved`, lists.length && `${lists.length} watch ${lists.length === 1 ? "list" : "lists"}`].filter(Boolean).join(" · ");
  const head = `<div class="dk-door__sechead"><h2 id="saved-h">Your saved views and watch lists</h2>
    ${total ? `<span class="dk-door__count">${count}</span>` : ""}
    ${hidden > 0 || all ? `<button class="dk-link" type="button" aria-expanded="${all}" data-act="all">${all ? "Show fewer" : `See all ${total}${icon(ICONS.next)}`}</button>` : ""}</div>`;
  if (!total) return head + `<p class="dk-empty"><b>Nothing saved yet</b>Press Save view on any company, sector or macro page; it shows here and in the sidebar.</p>`;
  const cards = saved.map(v => {
    const [page, glyph] = PAGE_OF[v.kind] ?? PAGE_OF.company;
    return a(v.url, `<span class="dk-vcard__page">${icon(glyph)}${page}</span><span class="dk-vcard__name">${esc(v.title)}</span>
      <span class="dk-vcard__sel">${esc(describe(v.url))}</span>${v.at ? `<span class="dk-vcard__meta">Saved ${short(new Date(v.at), { month: "short", day: "numeric" })}</span>` : ""}`, ` class="dk-vcard"`);
  }).concat(lists.slice(0, Math.max(0, lists.length - hidden)).map(w => a(w.href,
    `<span class="dk-vcard__page">${icon(ICONS.list)}Watch list</span><span class="dk-vcard__name">${esc(w.name)}</span>
     <span class="dk-vcard__fig"><b>${w.companies}</b> ${w.companies === 1 ? "company" : "companies"}</span><span class="dk-vcard__meta">News for this list</span>`, ` class="dk-vcard"`)));
  return head + `<div class="dk-vcards">${cards.join("")}</div>`;
}

function releases(d) {
  const today = new Date(), monday = new Date(today);
  monday.setDate(today.getDate() - ((today.getDay() + 6) % 7));
  const sunday = new Date(monday); sunday.setDate(monday.getDate() + 6);
  const [from, to, now] = [isoDay(monday), isoDay(sunday), isoDay(today)];
  const sorted = (d.releases ?? []).slice().sort((x, y) => x.at.localeCompare(y.at));
  const week = sorted.filter(r => r.date >= from && r.date <= to), next = sorted.find(r => r.date > to);
  const range = `${short(monday, { month: "short", day: "numeric" })} to ${short(sunday, { day: "numeric" })}`;
  const head = `<div class="dk-door__sechead"><h2 id="week-h">This week's releases</h2><span class="dk-door__count">${range}${next ? ", then next up" : ""}</span>
    ${a("/calendar", `Calendar${icon(ICONS.next)}`, ` class="dk-link"`)}</div>`;
  if (d.releases === null) return head;
  if (!week.length && !next) return head + `<p class="dk-empty"><b>No releases this week</b>The release calendar has nothing between ${range}.</p>`;
  return head + `<ol class="as-cal">${[...week, ...(next ? [next] : [])].map(r => {
    const when = day(r.date), period = r.period ? short(day(r.period), { month: "long" }) : "";
    const time = r.has_time ? `${new Date(r.at).toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit", timeZone: "America/New_York" })} ET` : "";
    const cls = r === next ? "as-cal__next" : r.status === "released" ? "is-done" : r.date === now ? "is-today" : "";
    return `<li${cls ? ` class="${cls}"` : ""}><time datetime="${esc(r.date)}"><b>${short(when, { weekday: "short" })}</b>${short(when, { month: "short", day: "numeric" })}</time>
      <span class="as-cal__tx"><b>${esc(r.series)}${period ? `, ${period}` : ""}</b><span>${esc([r.source, time, r.status === "released" ? "released" : ""].filter(Boolean).join(" · "))}</span></span>
      <span class="as-tag">Macro</span></li>`;
  }).join("")}</ol>`;
}

function levels() {
  const last = bip.last();
  const company = last.ticker ? (bip.companies ?? []).find(c => c.t === last.ticker)?.n ?? last.ticker : "";
  const rows = [
    ["/macro", ICONS.globe, "Macro", "Retail sales, inflation, imports and income for the US"],
    [last.sector ? `/sector?s=${encodeURIComponent(last.sector)}` : "/sector", ICONS.layers, "Sectors",
      `Market value, stores and margins across a sector.${last.sector ? ` Last: ${last.sector}` : ""}`],
    [last.ticker ? `/company/financials?t=${encodeURIComponent(last.ticker)}` : "/company/financials", ICONS.building, "Companies",
      `Profile, financials, estimates, segments and earnings calls.${company ? ` Last: ${company}` : ""}`],
  ];
  return `<div class="dk-door__sechead"><h2 id="lvl-h">Start at a level</h2></div><ul class="as-levels-door">${rows.map(([href, glyph, name, text]) =>
    `<li>${a(href, `<span class="as-glyph as-glyph--icon" aria-hidden="true">${icon(glyph)}</span><span class="as-sugg__tx"><b>${name}</b><span>${esc(text)}</span></span>${icon(ICONS.next)}`)}</li>`).join("")}</ul>`;
}

const TOUR = `<dialog class="bip-tour" aria-labelledby="tour-h"><div class="dk-fb__box"><div class="dk-fb__form">
  <div class="dk-fb__head"><h2 id="tour-h">How BIP is laid out</h2><button class="dk-icon-btn" type="button" aria-label="Close" data-act="close">${icon(ICONS.close)}</button></div>
  <ul class="bip-tour__steps">
    <li><b>Three levels.</b> Macro for the US retail economy, Sector for a group of companies, Company for one company. Switch at the top of the sidebar.</li>
    <li><b>Viewing.</b> The box under the switch holds what you are looking at, with its pages beneath. Press it to choose another company or sector.</li>
    <li><b>Filters and Save view.</b> Filters at the top of a page hold on every page of that company, sector or macro. Save view keeps the page and its filters under Saved.</li>
    <li><b>Across BIP.</b> Screening, the calendar and news sit at the foot of the sidebar.</li>
  </ul>
  <div class="dk-fb__acts"><button class="dk-btn dk-btn--primary" type="button" data-act="close">Got it</button></div>
</div></div></dialog>`;

export default function (component) {
  const { data, parentElement } = component;
  // run again on every data change, cleanup only on unmount: wired once per root, reading the latest data from it
  let root = parentElement.querySelector(".as-door");
  if (root) { root.data = data; root.draw(); return; }
  {
    root = document.createElement("div");
    root.className = "as-door";
    root.innerHTML = `<header class="as-door__head"><div><h1>BIP</h1><p></p></div>
        <button class="dk-btn dk-btn--ghost" type="button" data-act="tour">${icon(ICONS.info)}Show me around</button></header>
      <form class="dk-lookup" role="search"><label for="lookup">Look up a company or sector</label>
        <div style="position: relative"><div class="dk-lookup__bar">${icon(ICONS.search)}
          <input id="lookup" name="q" type="search" placeholder="Target, TGT, mass merchants…" autocomplete="off" role="combobox" aria-expanded="false" aria-controls="lookup-list">
          <button class="dk-send" type="submit" aria-label="Look up">${icon(ICONS.arrow)}</button></div>
          <div class="dk-pick__pop" id="lookup-list" role="listbox" aria-label="Companies and sectors" hidden><div class="dk-pick__scroll"></div></div></div>
        <p class="dk-lookup__recent" hidden></p></form>
      <section aria-labelledby="saved-h" class="bip-saved"></section>
      <div class="as-door__split"><section aria-labelledby="week-h" class="bip-week"></section><section aria-labelledby="lvl-h" class="bip-levels"></section></div>${TOUR}`;
    parentElement.appendChild(root);
  }
  root.data = data;
  let all = false, found = [], at = 0;
  const input = root.querySelector("#lookup"), list = root.querySelector("#lookup-list");
  const draw = root.draw = () => {
    if (!root.isConnected) { removeEventListener("bip-store", draw); removeEventListener("bip-companies", draw); return; }   // Home was left
    const d = root.data;
    root.querySelector(".as-door__head p").textContent =
      `Business Intelligence Platform · financials, estimates and the US retail economy${d.companies ? ` · ${d.companies.toLocaleString("en-US")} companies` : ""}`;
    const recent = bip.recent().slice(0, 5), chips = root.querySelector(".dk-lookup__recent");
    chips.hidden = !recent.length;
    chips.innerHTML = recent.length ? `<span>Recent</span>${recent.map(r => a(r.url, esc(r.label))).join("")}` : "";
    root.querySelector(".bip-saved").innerHTML = savedSection(d, all);
    root.querySelector(".bip-week").innerHTML = releases(d);
    root.querySelector(".bip-levels").innerHTML = levels();
  };
  const showList = open => {
    const listed = open && found.length > 0;
    list.hidden = !listed;
    input.setAttribute("aria-expanded", listed);
    if (listed) input.setAttribute("aria-activedescendant", `lookup-${at}`); else input.removeAttribute("aria-activedescendant");
    list.firstElementChild.innerHTML = found.map((c, i) => `<div id="lookup-${i}" role="option" aria-selected="${i === at}" class="dk-pick__item"${i === at ? ' aria-current="true"' : ""} data-i="${i}" style="cursor: pointer">
      <span class="dk-pick__tx"><span class="dk-pick__name">${esc(c.name)}</span><span class="dk-pick__meta">${esc(c.meta)}</span></span></div>`).join("");
  };
  const search = () => {
    const query = input.value.trim().toLowerCase();
    found = !query ? [] : [
      ...bip.findCompanies(bip.companies ?? [], query).slice(0, 8).map(c => ({ name: c.n, meta: c.t, href: `/company/financials?t=${encodeURIComponent(c.t)}` })),
      ...root.data.sectors.filter(s => s.name.toLowerCase().includes(query)).slice(0, 4)
        .map(s => ({ name: s.name, meta: `Sector · ${bip.companyCount(s.companies)}`, href: `/sector?s=${encodeURIComponent(s.name)}` }))];
  };
  const go = href => { showList(false); bip.go(link(href)); };
  const onInput = e => { if (e.target === input) { search(); at = 0; showList(true); } };
  const onKey = e => {
    if (e.target !== input) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); at = (at + (e.key === "ArrowDown" ? 1 : -1) + found.length) % Math.max(1, found.length); showList(true); }
    if (e.key === "Escape") showList(false);
  };
  const onClick = e => {
    const act = e.target.closest("[data-act]")?.dataset.act, option = e.target.closest("[data-i]");
    if (option) return go(found[+option.dataset.i].href);
    if (act === "all") { all = !all; draw(); }
    else if (act === "tour") root.querySelector(".bip-tour").showModal();
    else if (act === "close" || e.target.matches("dialog.bip-tour")) root.querySelector(".bip-tour").close();
  };
  const onSubmit = e => { e.preventDefault(); if (found[at]) go(found[at].href); };
  const onOver = e => { const option = e.target.closest("[data-i]"); if (option && +option.dataset.i !== at) { at = +option.dataset.i; showList(true); } };
  const onDown = e => { if (e.target.closest("#lookup-list")) e.preventDefault(); };   // a click on the list keeps the input's focus
  const onFocus = e => { if (e.target === input) showList(true); };
  const onBlur = e => { if (e.target === input) showList(false); };
  draw();
  root.addEventListener("input", onInput);
  root.addEventListener("keydown", onKey);
  root.addEventListener("click", onClick);
  root.addEventListener("submit", onSubmit);
  root.addEventListener("pointerover", onOver);
  root.addEventListener("mousedown", onDown);
  root.addEventListener("focusin", onFocus);
  root.addEventListener("focusout", onBlur);
  addEventListener("bip-store", draw);
  addEventListener("bip-companies", draw);
}
