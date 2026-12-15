// Shared by every BIP component (each one's loader imports it first, from bip/ui.py): the design's icons, the browser store
// (saved views, recent, last company and sector), links in this app's URL form and in-session navigation.
// Mirrors BIP-NextJs web/src/shell/{icons,store}.tsx and api.ts; the keys are the Next.js app's own.
window.bip ??= (() => {
  const ICONS = {
    panel: "M5.5 5h13A1.5 1.5 0 0 1 20 6.5v11a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 17.5v-11A1.5 1.5 0 0 1 5.5 5zM9.5 5v14",
    library: "M5 4v16M9 4v16M13 6v14M16.2 6.4l3.6 13.2M3.5 20h17",
    chart: "M4 4v14.5A1.5 1.5 0 0 0 5.5 20H20M8 15l3.5-3.5 3 3L20 9",
    external: "M14 5h5v5M19 5l-8 8M17 14v4.5a1.5 1.5 0 0 1-1.5 1.5h-10A1.5 1.5 0 0 1 4 18.5v-10A1.5 1.5 0 0 1 5.5 7H10",
    updown: "M8 9.5l4-4 4 4M8 14.5l4 4 4-4",
    search: "M10.5 17a6.5 6.5 0 1 0 0-13 6.5 6.5 0 0 0 0 13zM20 20l-4.6-4.6",
    bookmark: "M7 4h10v16l-5-3.5L7 20z",
    list: "M9 7h11M9 12h11M9 17h11M4.5 7h.01M4.5 12h.01M4.5 17h.01",
    info: "M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16zM12 11v5M12 8h.01",
    arrow: "M5 12h14M13 6l6 6-6 6",
    next: "M9 6l6 6-6 6",
    calendar: "M5.5 5.5h13a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1h-13a1 1 0 0 1-1-1v-12a1 1 0 0 1 1-1zM4.5 10h15M8.5 3.5v4M15.5 3.5v4",
    file: "M7 4h7l4 4v11.5a.5.5 0 0 1-.5.5h-10.5a.5.5 0 0 1-.5-.5V4.5A.5.5 0 0 1 7 4zM14 4v4h4M9.5 12h5M9.5 15.5h5",
    down: "M6 9l6 6 6-6",
    download: "M12 4v11M7 10l5 5 5-5M5 19.5h14",
    close: "M6 6l12 12M18 6L6 18",
    menu: "M4 7h16M4 12h16M4 17h16",
    globe: "M12 20a8 8 0 1 0 0-16 8 8 0 0 0 0 16zM4 12h16M12 4c2.2 2.3 3.3 5 3.3 8s-1.1 5.7-3.3 8c-2.2-2.3-3.3-5-3.3-8s1.1-5.7 3.3-8z",
    layers: "M12 4l8 4-8 4-8-4zM4 12l8 4 8-4M4 16l8 4 8-4",
    building: "M5 20.5V4.5h9v16M14 9.5h5v11M3.5 20.5h17M8 8h3M8 11.5h3M8 15h3",
    dashboard: "M5.5 4h13A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18.5v-13A1.5 1.5 0 0 1 5.5 4zM4 9.5h16M11 9.5V20",
    deltaUp: "M12 5l8 14H4z",
    deltaDown: "M12 19L4 5h16z",
  };
  const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const icon = (d, cls = "") => `<svg class="dk-i ${cls}" viewBox="0 0 24 24" aria-hidden="true"><path d="${d}"/></svg>`;
  const read = (key, fallback) => { try { const raw = localStorage.getItem(key); return raw ? JSON.parse(raw) : fallback; } catch { return fallback; } };
  const write = (key, value) => { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* private window */ } dispatchEvent(new Event("bip-store")); };
  const getItem = key => { try { return localStorage.getItem(key) ?? ""; } catch { return ""; } };
  const setItem = (key, value) => { try { localStorage.setItem(key, value); } catch { /* private window */ } };

  const self = {
    ICONS, esc, icon, getItem, setItem, base: "", static: "", arrived: () => {},
    saved: () => read("bip-saved", []),
    recent: () => read("bip-recent", []),
    saveView: view => write("bip-saved", [{ ...view, at: new Date().toISOString() }, ...self.saved().filter(v => v.url !== view.url)]),
    removeView: url => write("bip-saved", self.saved().filter(v => v.url !== url)),
    addRecent: item => {
      const key = item.ticker ?? item.url;
      const before = self.recent();
      const next = [item, ...before.filter(r => (r.ticker ?? r.url) !== key)].slice(0, 8);
      if (JSON.stringify(next) !== JSON.stringify(before)) write("bip-recent", next);
    },
    last: () => ({ ticker: getItem("bip:last-ticker"), sector: getItem("bip-last-sector") }),
    rememberTicker: t => { if (t && t !== "ALL") setItem("bip:last-ticker", t); },
    companyCount: n => `${Number(n).toLocaleString("en-US")} ${n === 1 ? "company" : "companies"}`,
    shortName: full => full.replace(/,?\s+(Inc|Corporation|Corp|Co|Company|Ltd|plc|Holdings?|Group)\b\.?/gi, "").trim() || full,
    findCompanies: (companies, text) => {
      const query = text.trim().toLowerCase(), exact = [], starts = [], contains = [];
      if (!query) return companies.slice(0, 50);
      for (const c of companies) {
        const t = c.t.toLowerCase(), n = c.n.toLowerCase();
        if (t === query) exact.push(c);
        else if (t.startsWith(query) || n.startsWith(query)) starts.push(c);
        else if (t.includes(query) || n.includes(query)) contains.push(c);
      }
      return [...exact, ...starts, ...contains].slice(0, 50);
    },
    /** "/macro/retail-sales?adj=nsa#x" (a route) → this app's URL "/macro_retail_sales?adj=nsa#x"; the app's own pages
     *  keep main.py's URLs: "/company-filings" → "/company_filings" (ui.py CLASSIC_URLS, set by the loader). */
    urls: {},
    link: url => {
      const [rest, hash = ""] = url.split("#"), [path, query = ""] = rest.split("?");
      const route = "/" + path.replace(/^\/+|\/+$/g, "");
      const page = route === "/" ? "/" : "/" + (self.urls[route] ?? route.slice(1).replace(/[\/-]/g, "_"));
      return `${self.base}${page}${query ? `?${query}` : ""}${hash ? `#${hash}` : ""}`;
    },
    /** Opens a page inside this session (the shell's trigger); without the shell yet, an ordinary load. */
    go: url => { if (self.nav) self.nav(url); else location.href = url; },
  };

  /** "Look up a company or sector" (Home's search; also the Company and Sector pages with nothing chosen). */
  self.lookupForm = (label, placeholder) => `<form class="dk-lookup" role="search"><label for="lookup">${esc(label)}</label>
      <div style="position: relative"><div class="dk-lookup__bar">${icon(ICONS.search)}
        <input id="lookup" name="q" type="search" placeholder="${esc(placeholder)}" autocomplete="off" role="combobox" aria-expanded="false" aria-controls="lookup-list">
        <button class="dk-send" type="submit" aria-label="Look up">${icon(ICONS.arrow)}</button></div>
        <div class="dk-pick__pop" id="lookup-list" role="listbox" aria-label="${esc(label)}" hidden><div class="dk-pick__scroll"></div></div></div>
      <p class="dk-lookup__recent" hidden></p></form>`;
  /** Wires a lookupForm: matches listed as you type (arrows, Enter or a click open one), Recent visits as chips.
   *  `options()`: { kinds: ["company", "sector", "macro"], sectors, companyPage }. Returns the chips' redraw. */
  self.wireLookup = (form, options) => {
    const input = form.querySelector("input"), list = form.querySelector("#lookup-list"), chips = form.querySelector(".dk-lookup__recent");
    let found = [], at = 0;
    const show = open => {
      const listed = open && found.length > 0;
      list.hidden = !listed;
      input.setAttribute("aria-expanded", listed);
      if (listed) input.setAttribute("aria-activedescendant", `lookup-${at}`); else input.removeAttribute("aria-activedescendant");
      list.firstElementChild.innerHTML = found.map((c, i) => `<div id="lookup-${i}" role="option" aria-selected="${i === at}" class="dk-pick__item"${i === at ? ' aria-current="true"' : ""} data-i="${i}" style="cursor: pointer">
        <span class="dk-pick__tx"><span class="dk-pick__name">${esc(c.name)}</span><span class="dk-pick__meta">${esc(c.meta)}</span></span></div>`).join("");
    };
    const search = () => {
      const { kinds, sectors = [], companyPage = "financials" } = options(), query = input.value.trim().toLowerCase();
      const companies = kinds.includes("company") ? self.findCompanies(self.companies ?? [], query).slice(0, 8)
        .map(c => ({ name: c.n, meta: c.t, href: `/company/${companyPage}?t=${encodeURIComponent(c.t)}` })) : [];
      const groups = kinds.includes("sector") ? sectors.filter(s => s.name.toLowerCase().includes(query)).slice(0, companies.length ? 4 : 8)
        .map(s => ({ name: s.name, meta: `Sector · ${self.companyCount(s.companies)}`, href: `/sector?s=${encodeURIComponent(s.name)}` })) : [];
      found = query ? [...companies, ...groups] : [];
    };
    const go = href => { show(false); self.go(self.link(href)); };
    form.addEventListener("input", () => { search(); at = 0; show(true); });
    form.addEventListener("keydown", e => {
      if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); at = (at + (e.key === "ArrowDown" ? 1 : -1) + found.length) % Math.max(1, found.length); show(true); }
      if (e.key === "Escape") show(false);
    });
    form.addEventListener("click", e => { const option = e.target.closest("[data-i]"); if (option) go(found[+option.dataset.i].href); });
    form.addEventListener("submit", e => { e.preventDefault(); search(); if (found[at]) go(found[at].href); });
    form.addEventListener("pointerover", e => { const option = e.target.closest("[data-i]"); if (option && +option.dataset.i !== at) { at = +option.dataset.i; show(true); } });
    form.addEventListener("mousedown", e => { if (e.target.closest("#lookup-list")) e.preventDefault(); });   // a click on the list keeps the input's focus
    input.addEventListener("focus", () => show(true));
    input.addEventListener("blur", () => show(false));
    return () => {
      const recent = self.recent().filter(r => options().kinds.includes(r.kind)).slice(0, 5);
      chips.hidden = !recent.length;
      chips.innerHTML = recent.length ? `<span>Recent</span>${recent.map(r => `<a href="${esc(self.link(r.url))}">${esc(r.label)}</a>`).join("")}` : "";
    };
  };

  // st.html's sanitizer drops <svg>: ui.icon() writes <i data-svg="path" class="dk-i">, drawn here as the design's svg
  // (data-view: another viewBox; data-fit: preserveAspectRatio, e.g. "none" for a sparkline)
  // (a MutationObserver callback runs before the next paint, so the icon appears with its markup)
  const draw = root => {
    const found = root.matches?.("i[data-svg]") ? [root] : [...(root.querySelectorAll?.("i[data-svg]") ?? [])];
    for (const i of found) i.outerHTML = `<svg class="${esc(i.className)}" viewBox="${esc(i.dataset.view || "0 0 24 24")}"${i.dataset.fit ? ` preserveAspectRatio="${esc(i.dataset.fit)}"` : ""} aria-hidden="true"><path d="${esc(i.dataset.svg)}"/></svg>`;
  };
  new MutationObserver(list => { for (const m of list) for (const n of m.addedNodes) if (n.nodeType === 1) draw(n); })
    .observe(document.body, { childList: true, subtree: true });
  draw(document);

  /** Save view buttons (the entity header's) show whether this page and its filters are saved. */
  self.syncSave = () => {
    const saved = self.saved();
    for (const b of document.querySelectorAll("button.pv-save[data-url]")) {
      const on = saved.some(v => v.url === b.dataset.url), { title, name } = b.dataset;
      b.setAttribute("aria-pressed", on);
      b.setAttribute("aria-label", on ? `Saved: ${title}. Press to remove` : `Save view: ${name} with these filters`);
      b.title = on ? "Remove this saved view" : `Save ${name} and these filters as a view`;
      b.innerHTML = `${icon(ICONS.bookmark, on ? "pv-save__on" : "")}${on ? "Saved" : "Save view"}`;
    }
  };
  addEventListener("bip-store", self.syncSave);

  // links anywhere on the page (st.html, components) open in this session: same origin, same tab, plain click; buttons
  // with data-href (segmented switches) and selects with data-go (pills: each option's value is a URL) do the same
  const open = (target, keepHash) => {
    const url = new URL(target, location.href), sorted = q => [...new URLSearchParams(q)].sort().join("&");
    if (url.pathname === location.pathname && sorted(url.search) === sorted(location.search) && url.hash) {
      const el = document.getElementById(decodeURIComponent(url.hash.slice(1)));
      el?.scrollIntoView();
      if (el?.hasAttribute("tabindex")) el.focus({ preventScroll: true });   // the skip link moves focus to the page
      history.replaceState(history.state, "", url.hash);
      return;
    }
    const hash = url.hash ? url.hash.slice(1) : keepHash ? location.hash.slice(1) : "";
    if (hash) sessionStorage.setItem("bip-hash", JSON.stringify([url.pathname, hash]));
    history.pushState(null, "", url.pathname + url.search);
    expect(url.pathname + url.search);
    self.go(url.pathname + url.search);
  };
  // Browser history, one entry per click as in Next.js. Streamlit's own handling pushes an entry for every query change
  // from the server (st.switch_page writes the new query on the old page first), and reruns Back/Forward with the query it
  // last held. So: a click pushes its URL here, Streamlit's pushes while that page loads replace it, and Back/Forward
  // open the URL the browser shows through the same trigger.
  const push = history.pushState.bind(history), replace = history.replaceState.bind(history);
  let awaiting = "", until = 0;
  const expect = url => { awaiting = url; until = Date.now() + 8000; };
  self.arrived = url => {
    const sorted = u => { const x = new URL(u, location.href); return x.pathname + "?" + [...x.searchParams].sort().join("&"); };
    if (awaiting && sorted(url) === sorted(awaiting)) awaiting = "";
  };
  history.pushState = (state, title, url) => {
    if (awaiting && Date.now() < until) return replace(state, title, awaiting);
    return push(state, title, url);
  };
  addEventListener("popstate", e => {
    e.stopImmediatePropagation();   // capture listeners at the window run before Streamlit's own
    const here = location.pathname + location.search;
    if (location.hash) sessionStorage.setItem("bip-hash", JSON.stringify([location.pathname, location.hash.slice(1)]));
    expect(here);
    self.go(here);
  }, true);
  if (location.hash) sessionStorage.setItem("bip-hash", JSON.stringify([location.pathname, location.hash.slice(1)]));   // a link opened cold
  document.addEventListener("click", e => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const button = e.target.closest?.("button[data-href]");
    if (button) { e.preventDefault(); return open(button.dataset.href, true); }
    const save = e.target.closest?.("button.pv-save[data-url]");
    if (save) {
      const { url, title, kind } = save.dataset;
      if (self.saved().some(v => v.url === url)) self.removeView(url);
      else self.saveView({ title, kind, url: url + location.hash });
      return;
    }
    const a = e.target.closest?.("a[href]");
    if (!a || (a.target && a.target !== "_self") || a.hasAttribute("download") || a.dataset.native != null) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin || /^\/(_stcore|media|component)\//.test(url.pathname.slice(self.base.length))) return;
    e.preventDefault();
    a.closest("[popover]")?.hidePopover?.();
    open(a.href, false);
  }, true);
  document.addEventListener("change", e => {
    const select = e.target.closest?.("select[data-go]");
    if (select) open(select.value, true);
  }, true);
  return self;
})();
