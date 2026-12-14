// The BIP frame (BIP-NextJs web/src/shell/AppShell.tsx Rail, Sidebar and Picker; same markup and classes), fixed to
// the left of the page. bip/ui.py shell() sends what the URL decides (the Viewing card and its pages, the user, the
// lists); what the Next.js app keeps in the browser (saved views, recent visits, last company and sector, the
// rail's pin) is read here, under the same keys. Its trigger "nav" is how every link opens a page in this session.
const TOOLS = [["Screening", "/screening"], ["Calendar", "/calendar"], ["News", "/news"], ["Earnings calls", "/earnings-calls"],
  ["Company filings", "/company-filings"], ["Live transcript", "/live-transcript"]];
const ADMIN = [["Logs", "/logs"]];
// the rail's data products: [name, icon, [[page, link], …]]; a link starting "/" opens inside BIP, any other in a new tab
const PRODUCTS = [
  ["BIP", bip.ICONS.chart, [["Home", "/"], ["Macro", "/macro"]]],
  ["REIP", bip.ICONS.building, [["Home", "https://sip-portal-stg.coresight.com/"]]],
];
const RESEARCH_LIBRARY = "https://researchlib.coresight.com/";
const FEEDBACK = "M5.5 5h13A1.5 1.5 0 0 1 20 6.5v8a1.5 1.5 0 0 1-1.5 1.5H11l-4 3.5V16H5.5A1.5 1.5 0 0 1 4 14.5v-8A1.5 1.5 0 0 1 5.5 5z";
const FILTER_KEYS = ["period", "range", "adj", "companies"];
const LOGOUT = "M14 4h4.5A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5H14M10 8l-4 4 4 4M6 12h10";
const { esc, icon, ICONS, link } = bip;

const pageKey = (url, keys = []) => {
  const [path, query = ""] = url.split("#")[0].split("?"), q = new URLSearchParams(query);
  return [path, ...["t", "s", ...keys].map(k => q.get(k) ?? "")].join("|");
};
const sectorHref = s => `/sector?s=${encodeURIComponent(s)}`;
const current = on => on ? ` aria-current="page"` : "";
const a = (href, inner, attrs = "") => `<a href="${esc(link(href))}"${attrs}>${inner}</a>`;

function rail(me, path) {
  const pinned = !!bip.pinned;
  const who = me.name || me.email || "";
  const initials = who.split(/[\s@.]+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join("");
  const pinTitle = pinned ? "Let the sidebar collapse" : "Keep the sidebar open";
  const go = (href, label) => href.startsWith("/")
    ? a(href, `<span class="as-lbl">${esc(label)}</span>`, ` class="as-row as-row--kid"${current(path === href)}`)
    : `<a class="as-row as-row--kid" href="${esc(href)}" target="_blank" rel="noopener"><span class="as-lbl">${esc(label)}</span>${icon(ICONS.external, "dk-ext as-fade")}<span class="dk-sr"> (opens in a new tab)</span></a>`;
  const group = (name, iconPath, items, here = false) => `<details class="as-grp" data-grp="${esc(name)}"${bip.railOpen.has(name) ? " open" : ""}>
      <summary class="as-row"${here ? ` aria-current="true"` : ""}>${icon(iconPath)}<span class="as-lbl">${esc(name)}</span>${icon(ICONS.down, "as-grp__chev as-fade")}</summary>
      <div class="as-grp__kids as-fade">${items.map(([label, href]) => go(href, label)).join("")}</div></details>`;
  return `<div class="as-nav" data-as-nav=""><aside class="as-side" id="as-side" aria-label="Coresight Research">
    <div class="as-side__top">
      <button class="as-toggle" type="button" aria-pressed="${pinned}" aria-controls="as-side" title="${pinTitle}" data-act="pin">${icon(ICONS.panel)}<span class="dk-sr">${pinTitle}</span></button>
      ${a("/", `<svg class="dk-logo" viewBox="0 0 3005.73 1348" width="71" height="32" aria-hidden="true"><use href="${bip.static}/logo.svg#logo"/></svg>`, ` class="as-logo" aria-label="BIP home"`)}
      <span class="dk-beta as-fade">Beta</span>
    </div>
    <nav class="as-side__scroll" aria-label="Coresight products">
      <a class="as-row" href="${RESEARCH_LIBRARY}" target="_blank" rel="noopener">${icon(ICONS.library)}<span class="as-lbl">Research library</span>${icon(ICONS.external, "dk-ext as-fade")}<span class="dk-sr"> (opens in a new tab)</span></a>
      <p class="as-label"><span class="as-fade">Data products</span></p>
      ${PRODUCTS.map(([name, iconPath, pages]) => group(name, iconPath, pages, name === "BIP")).join("")}
      ${group("All data products", ICONS.layers, PRODUCTS.map(([name, , pages]) => [name, pages[0][1]]))}
    </nav>
    <div class="as-side__foot">
      <button class="as-row" type="button" data-act="feedback">${icon(FEEDBACK)}<span class="as-lbl">Send feedback</span></button>
      <div class="as-row as-row--who"><span class="dk-avatar" aria-hidden="true">${esc(initials || "·")}</span>
        <span class="as-lbl as-who"><b>${esc(me.name || "Signed in")}</b><span>${esc(me.email || "")}</span></span></div>
      ${a("/?action=logout", `${icon(LOGOUT)}<span class="as-lbl">Log out</span>`, ` class="as-row"`)}
    </div>
  </aside></div>`;
}

/** Send feedback: kind and text, sent to the server through the frame's "feedback" trigger. */
const FEEDBACK_DIALOG = `<dialog class="bip-fb" id="bip-fb" aria-labelledby="bip-fb-h"><form method="dialog">
  <h2 id="bip-fb-h">Send feedback</h2>
  <fieldset class="bip-fb__kind"><legend class="dk-sr">Kind of feedback</legend>
    ${["Problem", "Idea", "Other"].map((k, i) => `<label><input type="radio" name="kind" value="${k}"${i ? "" : " checked"}><span>${k}</span></label>`).join("")}</fieldset>
  <label class="bip-fb__lbl" for="bip-fb-text">What would you like to tell us?</label>
  <textarea id="bip-fb-text" name="text" rows="5" maxlength="4000" required></textarea>
  <div class="bip-fb__acts"><button type="submit" value="cancel" formnovalidate>Cancel</button><button type="submit" value="send" class="bip-fb__send">Send</button></div>
</form></dialog>`;

function picker(inner, buttonClass, buttonLabel) {
  return `<div class="dk-pick as-pick a2-pick pv-pick">
    <button type="button" class="${buttonClass}" popovertarget="as-pick-pop" aria-label="${esc(buttonLabel)}">${inner}</button>
    <div class="dk-pick__pop as-pop" id="as-pick-pop" popover="auto" role="dialog" aria-label="Choose what to view">
      <label class="dk-sr" for="as-find-bip">Find a company, sector or watch list</label>
      <div class="dk-pick__search">${icon(ICONS.search)}<input id="as-find-bip" type="search" placeholder="Find a company, sector or watch list" autocomplete="off"></div>
      <div class="dk-pick__scroll"></div>
    </div></div>`;
}

function topBar() {
  const open = document.body.dataset.drawer === "open";
  return `<a class="as-skip" href="#main">Skip to the page</a>
    <header class="bip-mbar">
      <button class="dk-icon-btn" type="button" data-act="drawer" aria-expanded="${open}" aria-controls="bip-nav">${icon(open ? ICONS.close : ICONS.menu)}<span class="dk-sr">Menu</span></button>
      ${a("/", `<svg class="dk-logo" viewBox="0 0 3005.73 1348" width="71" height="32" aria-hidden="true"><use href="${bip.static}/logo.svg#logo"/></svg>`, ` class="as-logo" aria-label="BIP home"`)}
      <span class="bip-mbar__name">BIP</span>
    </header>
    <button class="bip-scrim" type="button" tabindex="-1" aria-hidden="true" data-act="scrim"></button>`;
}

/** The small-screen drawer (AppShell.tsx): open focuses the current or first link and makes the page inert; Escape,
 *  the scrim, a link or a window wider than 900 px close it. */
function setDrawer(open) {
  if (open) document.body.dataset.drawer = "open"; else delete document.body.dataset.drawer;
  // the page behind is inert (the frame lives inside Streamlit's main, so main itself cannot be)
  for (const el of document.querySelectorAll('.stMainBlockContainer > [data-testid="stVerticalBlock"] > :not(:has(.bip-frame))')) el.toggleAttribute("inert", open);
  const menu = document.querySelector(".bip-mbar [data-act=drawer]");
  if (menu) { menu.setAttribute("aria-expanded", open); menu.innerHTML = `${icon(open ? ICONS.close : ICONS.menu)}<span class="dk-sr">Menu</span>`; }
  // (Next.js's one selector list finds the hidden BIP head link first, so its focus stays on Menu)
  if (open) (document.querySelector('#bip-nav [aria-current="page"]:not(.pv-switch a)') ?? document.querySelector("#bip-nav a:not(.a2-head)"))?.focus();
}

/** The picker's list: Macro, companies (recent, or matches as you type), sectors, watch lists. */
function pickerItems(d, text) {
  const companies = bip.companies ?? [], query = text.trim().toLowerCase();
  const companyHref = t => `/company/${d.companyPage}?t=${encodeURIComponent(t)}${d.level === "company" ? d.keep : ""}`;
  const item = (href, name, meta) => `<a class="dk-pick__item" href="${esc(link(href))}"><span class="dk-pick__tx"><span class="dk-pick__name">${esc(name)}</span><span class="dk-pick__meta">${esc(meta)}</span></span></a>`;
  const found = query ? bip.findCompanies(companies, query).slice(0, 8) : [];
  const recent = bip.recent().filter(r => r.kind === "company" && r.ticker).slice(0, 5);
  const match = list => (query ? list.filter(x => x.name.toLowerCase().includes(query)) : list).slice(0, query ? 8 : 6);
  const sectors = match(d.sectors), lists = match(d.watchlists);
  const macro = !query || "united states macro us retail".includes(query);
  let out = macro ? `<p class="dk-pick__group">Macro</p>${item("/macro", "United States", "Retail sales, inflation, imports, income")}` : "";
  if (query) out += (found.length ? `<p class="dk-pick__group">Companies</p>` : "") + found.map(c => item(companyHref(c.t), c.n, c.t)).join("");
  else if (recent.length) out += `<p class="dk-pick__group">Companies <span>recent</span></p>` + recent.map(r => item(companyHref(r.ticker), r.label, r.ticker)).join("");
  if (sectors.length) out += `<p class="dk-pick__group">Sectors</p>` + sectors.map(s => item(sectorHref(s.name), s.name, bip.companyCount(s.companies))).join("");
  if (lists.length) out += `<p class="dk-pick__group">My watch lists <span>${d.watchlists.length}</span></p>` + lists.map(w => item(w.href, w.name, bip.companyCount(w.companies))).join("");
  if (query && !found.length && !sectors.length && !macro && !lists.length)
    out += `<p class="dk-pick__group"><span>${companies.length ? "No company, sector or watch list matches" : "Loading companies…"}</span></p>`;
  return out;
}

function sidebar(d) {
  const { viewing, level, route: path, here } = d;
  const last = bip.last(), lastSector = d.companySector || last.sector;
  const lastCompany = (bip.companies ?? []).find(c => c.t === last.ticker);
  const switchTo = [
    ["macro", "Macro", "/macro", "Macro: United States"],
    ["sector", "Sector", lastSector ? sectorHref(lastSector) : "/sector", lastSector ? `Sector: ${lastSector}` : "Sector"],
    ["company", "Company", last.ticker ? `/company/financials?t=${encodeURIComponent(last.ticker)}` : "/company/financials",
      last.ticker ? `Company: ${lastCompany ? bip.shortName(lastCompany.n) : last.ticker}` : "Company"],
  ];
  const label = level ? { macro: "Macro", sector: "Sector", company: "Company" }[level] : "";
  const saved = bip.saved(), shown = Math.max(0, 4 - saved.length);
  const card = viewing
    ? `<section class="pv-card pv-card--lvl" aria-label="${esc(`Viewing ${viewing.name}`)}">
        ${picker(`<span class="pv-card__id"><span class="a2-scope__tx"><span class="a2-scope__n">${esc(viewing.name)}</span><span class="a2-scope__m">${esc(viewing.meta)}</span></span></span><span class="pv-card__arrow">${icon(ICONS.updown)}</span>`,
          "pv-card__h pv-card__h--lvl", `Viewing ${viewing.name}, ${label} · ${viewing.meta}. Choose what to view`)}
        <div class="a2-list pv-card__pages" role="group" aria-label="${esc(`Pages for ${viewing.name}`)}">
          ${viewing.pages.map(p => a(p.href, `<span class="a2-item__l">${esc(p.label)}</span>`, ` class="${p.sub ? "a2-item a2-item--d1" : "a2-item"}"${current(p.current)}`)).join("")}
        </div></section>`
    : `<section class="pv-card pv-card--none" aria-label="Nothing chosen to view">
        ${picker(`<span class="pv-card__k">Viewing</span><span class="pv-card__arrow">${icon(ICONS.updown)}</span><span class="pv-card__field">${icon(ICONS.search, "a2-find")}<span>Company or sector</span></span>`,
          "pv-card__h pv-card__h--none", "Choose a company or sector")}</section>`;
  const savedList = saved.length + d.watchlists.length
    ? `<div class="a2-list">${saved.slice(0, 4).map(v => a(v.url, `${icon(ICONS.bookmark)}<span class="a2-item__l">${esc(v.title)}</span><span class="dk-sr"> (saved view)</span>`,
        ` class="a2-item" title="${esc(v.title)}"${current(pageKey(v.url, FILTER_KEYS) === pageKey(here, FILTER_KEYS))}`)).join("")}
      ${d.watchlists.slice(0, shown).map(w => a(w.href, `${icon(ICONS.list)}<span class="a2-item__l">${esc(w.name)}</span><span class="dk-sr"> (watch list)</span>`, ` class="a2-item" title="${esc(w.name)}"`)).join("")}
      ${saved.length + d.watchlists.length > 4 ? a("/#saved-h", `<span class="a2-item__l">See all</span>`, ` class="a2-item a2-all"`) : ""}</div>`
    : `<p class="pv-card__note">Save view on any page keeps it here.</p>`;
  return `<nav class="as-prod a2-bar pv-bar" id="bip-nav" aria-label="BIP"><div class="as-prod__in a2-in">
    ${a("/", "BIP", ` class="a2-head" title="Business Intelligence Platform"`)}
    <div class="a2-list pv-prod">${a("/", `<span class="a2-item__l">Home</span>`, ` class="a2-item pv-home"${current(path === "/")}`)}</div>
    <nav class="pv-switch" aria-label="BIP level">${switchTo.map(([key, name, href, title]) => a(href, esc(name), ` title="${esc(title)}"${current(level === key)}`)).join("")}</nav>
    ${card}
    <section class="a2-saved" aria-labelledby="a2-saved-h"><p class="a2-label" id="a2-saved-h">Saved</p>${savedList}</section>
    ${d.me.admin ? `<div class="a2-list bip-admin" role="group" aria-labelledby="bip-admin-h"><p class="a2-label" id="bip-admin-h">Admin</p>
      ${ADMIN.map(([name, href]) => a(href, `<span class="a2-item__l">${name}</span>`, ` class="a2-item"${current(path === href)}`)).join("")}</div>` : ""}
    <div class="a2-tools" role="group" aria-label="Across BIP">${TOOLS.map(([name, href]) => a(
      href === "/company-filings" && level === "company" && d.ticker ? `${href}?ticker=${encodeURIComponent(d.ticker)}` : href,
      `<span class="a2-item__l">${name}</span>`, ` class="a2-item"${current(path === href)}`)).join("")}</div>
  </div></nav>`;
}

export default function (component) {
  const { data: d, parentElement, setTriggerValue } = component;
  bip.nav = href => setTriggerValue("nav", href);
  bip.feedback = value => setTriggerValue("feedback", value);
  bip.railOpen ??= new Set(["BIP"]);
  bip.arrived(link(d.here));
  if (d.companies) { bip.companies = d.companies; dispatchEvent(new Event("bip-companies")); }
  if (bip.pinned === undefined) {   // once per load: ?pinned=1|0 sets and stores the pin, ?fly=open reveals the rail (AppShell.tsx)
    const query = new URLSearchParams(location.search);
    if (query.has("pinned")) {
      bip.pinned = query.get("pinned") === "1";
      try { sessionStorage.setItem("cs-nav-a-pinned", bip.pinned ? "1" : ""); } catch { /* storage off */ }
    } else try { bip.pinned = sessionStorage.getItem("cs-nav-a-pinned") === "1"; } catch { bip.pinned = false; }
    if (query.get("fly") === "open") document.body.dataset.fly = "open";
  }
  const main = document.querySelector('section[data-testid="stMain"]');   // the skip link's target (Next.js <main id="main" tabindex="-1">)
  if (main && main.id !== "main") { main.id = "main"; main.tabIndex = -1; }
  if (bip.pinned) document.body.dataset.primary = "pinned"; else delete document.body.dataset.primary;

  // remember the entity: the level switch returns to it, Home lists it under Recent
  if (d.level === "company" && d.ticker) { bip.rememberTicker(d.ticker); if (d.companySector) bip.setItem("bip-last-sector", d.companySector); }
  if (d.level === "sector" && d.recent) bip.setItem("bip-last-sector", d.recent.label);
  if (d.recent) bip.addRecent(d.recent);

  // Streamlit runs this function again on every data change and calls the returned cleanup only on unmount, so the
  // listeners are wired once per root and read the latest data from it
  let root = parentElement.querySelector(".bip-frame");
  const fresh = !root;
  if (fresh) { root = document.createElement("div"); root.className = "bip-frame"; parentElement.appendChild(root); }
  root.data = d;
  const draw = () => {
    if (root.querySelector("#as-pick-pop:popover-open")) return;   // a redraw while the picker is open keeps it open
    root.innerHTML = topBar() + rail(root.data.me, root.data.route) + sidebar(root.data);
  };
  draw();
  bip.syncSave();
  scrollToHash(new URL(link(d.here), location.href).pathname);
  if (!fresh) return;

  const onClick = e => {
    const act = e.target.closest("[data-act]")?.dataset.act;
    if (act === "pin") {
      bip.pinned = !bip.pinned;
      try { sessionStorage.setItem("cs-nav-a-pinned", bip.pinned ? "1" : ""); } catch { /* storage off */ }
      if (bip.pinned) document.body.dataset.primary = "pinned"; else delete document.body.dataset.primary;
      draw();
    } else if (act === "feedback") document.getElementById("bip-fb")?.showModal();
    else if (act === "drawer") setDrawer(document.body.dataset.drawer !== "open");
    else if (act === "scrim" || (document.body.dataset.drawer === "open" && e.target.closest("#bip-nav a"))) setDrawer(false);
  };
  const onInput = e => { if (e.target.id === "as-find-bip") root.querySelector(".dk-pick__scroll").innerHTML = pickerItems(root.data, e.target.value); };
  const onKey = e => {
    if (e.target.id === "as-find-bip" && e.key === "Enter") { e.preventDefault(); root.querySelector(".dk-pick__item")?.click(); }
    if (e.key === "Escape" && document.body.dataset.drawer === "open" && !document.querySelector("#bip-nav :popover-open")) {
      setDrawer(false); root.querySelector(".bip-mbar [data-act=drawer]")?.focus(); return;
    }
    if (e.key === "Escape" && !bip.pinned) {   // Escape closes the revealed rail until the pointer leaves it or focus moves out
      const side = root.querySelector(".as-side");
      if (side && (side.contains(document.activeElement) || side.parentElement.matches(":hover"))) side.setAttribute("data-esc", "");
    }
  };
  const onToggle = e => {
    if (e.target.id !== "as-pick-pop") return;
    const pop = e.target, input = pop.querySelector("input");
    if (e.newState !== "open") { input.value = ""; return; }
    const r = pop.parentElement.querySelector("button").getBoundingClientRect();
    pop.style.setProperty("--as-pop-x", `${Math.round(r.left)}px`);
    pop.style.setProperty("--as-pop-y", `${Math.round(r.bottom + 4)}px`);
    pop.querySelector(".dk-pick__scroll").innerHTML = pickerItems(root.data, "");
    requestAnimationFrame(() => input.focus());
  };
  root.addEventListener("click", onClick);
  root.addEventListener("input", onInput);
  document.addEventListener("keydown", onKey);   // Escape with focus on the page (body) must reach it
  root.addEventListener("beforetoggle", onToggle, true);
  root.addEventListener("pointerleave", e => { if (e.target.classList?.contains("as-nav")) e.target.querySelector(".as-side")?.removeAttribute("data-esc"); }, true);
  root.addEventListener("focusout", e => { const side = root.querySelector(".as-side"); if (side && !side.contains(e.relatedTarget)) side.removeAttribute("data-esc"); });
  addEventListener("bip-store", draw);
  root.addEventListener("toggle", e => {   // the rail's groups stay as the user left them across redraws
    const name = e.target.dataset?.grp;
    if (name) e.target.open ? bip.railOpen.add(name) : bip.railOpen.delete(name);
  }, true);
  if (!document.getElementById("bip-fb")) {
    parentElement.insertAdjacentHTML("beforeend", FEEDBACK_DIALOG);
    const dialog = document.getElementById("bip-fb");
    dialog.addEventListener("close", () => {
      const form = dialog.querySelector("form"), text = form.text.value.trim();
      if (dialog.returnValue === "send" && text)
        bip.feedback(JSON.stringify({ kind: form.kind.value, text, page: location.pathname + location.search }));
      form.reset();
    });
  }
  matchMedia("(min-width: 900px)").addEventListener("change", e => { if (e.matches) setDrawer(false); });
}

/** A link to another page's #card: scroll there once that page (`path`, the page this frame was drawn for) shows it. */
function scrollToHash(path) {
  let target;
  try { target = JSON.parse(sessionStorage.getItem("bip-hash")); } catch { return; }
  if (!target || target[0] !== path) return;
  const hash = target[1];
  sessionStorage.removeItem("bip-hash");
  let tries = 0;
  const timer = setInterval(() => {
    const el = document.getElementById(hash);
    if (el || ++tries > 50) {
      clearInterval(timer);
      if (el) {
        el.scrollIntoView();
        setTimeout(() => el.isConnected && el.scrollIntoView(), 400);   // again once the page has finished drawing around it
        history.replaceState(history.state, "", `#${hash}`);
      }
    }
  }, 100);
}
