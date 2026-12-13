// The design's charts (BIP-NextJs web/src/shell/charts.tsx, line for line): SVG drawn at the element's real pixel width
// (ResizeObserver), so chart text keeps its token size at any card width; hover and keyboard tooltip (Tab to the chart,
// then arrow keys) with the exact value; colours from design.css (.as-ch, .a2-mk, .a2-sgch), so both themes follow.
// Formats arrive as data (bip/ui.py fmt): "usd" | "int" | "%" | "$" or {prefix, suffix, digits, trim, scale, min, max,
// group, sign, zero} or {tiers: [{at, ...format}, ...]} (the first tier whose `at` ≤ |n|, or without `at`).
const MINUS = "−";
const { esc } = bip;

function formatter(f) {
  if (f == null || f === "") return n => String(n);
  if (typeof f === "string") return n => f === "usd" ? "$" + n.toLocaleString("en-US") : f === "int" ? n.toLocaleString("en-US")
    : f === "%" ? (n < 0 ? MINUS + Math.abs(n) : n) + "%" : f === "$" ? "$" + n : String(n);
  if (f.tiers) return n => one(f.tiers.find(t => t.at == null || Math.abs(n) >= t.at) ?? f.tiers[f.tiers.length - 1], n);
  return n => one(f, n);
}
function one(f, n) {
  if (f.zero != null && n === 0) return f.zero;
  const v = n * (f.scale ?? 1), a = Math.abs(v);
  let text;
  if (f.min != null || f.max != null) text = a.toLocaleString("en-US", { minimumFractionDigits: f.min ?? 0, maximumFractionDigits: f.max ?? 3 });
  else if (f.digits != null) text = f.trim ? String(+a.toFixed(f.digits)) : f.group ? a.toLocaleString("en-US", { minimumFractionDigits: f.digits, maximumFractionDigits: f.digits }) : a.toFixed(f.digits);
  else text = f.group ? a.toLocaleString("en-US") : String(a);
  const sign = v < 0 && +text.replace(/,/g, "") !== 0 ? MINUS : f.sign && v > 0 ? "+" : "";
  return `${sign}${f.prefix ?? ""}${text}${f.suffix ?? ""}`;
}
const signed = (v, f) => v < 0 ? MINUS + f(-v) : f(v);

function barPath(x, y, w, h, down = false) {
  const r = Math.min(2, w / 2, h);
  return down
    ? `M${x},${y}V${y + h - r}Q${x},${y + h} ${x + r},${y + h}H${x + w - r}Q${x + w},${y + h} ${x + w},${y + h - r}V${y}Z`
    : `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
}
function labelShown(labels, every, spacing, edge = 1) {
  const widest = (Math.max(0, ...labels.map(t => String(t).length)) * 7 + 12) * edge, z = labels.length - 1;
  const step = every * Math.max(1, Math.ceil(widest / (spacing * every || 1)));
  return k => k === z || (k % step === 0 && (z - k) * spacing >= widest);
}
const dim = (active, k) => active != null && active !== k ? " bip-dim" : "";
function ticks(lo, hi, count = 4) {
  const raw = (hi - lo) / count || 1, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw);
  const out = [];
  for (let v = Math.floor(lo / step) * step; v <= hi + step * 1e-9; v += step) out.push(+v.toPrecision(12));
  return out;
}
const text = (x, y, t, attrs = "") => `<text x="${x}" y="${y}"${attrs}>${esc(t)}</text>`;

function bar(d, height) {
  const { values, labels, titles, floor = 0, every = 1, showValues = true } = d, f = formatter(d.format);
  return { cls: "as-ch", count: values.length, draw: (w, active) => {
    const max = Math.max(...values, floor), lo = Math.min(...values, floor), below = lo < floor;
    const top = showValues ? 24 : 8, base = height - 26 - (below && showValues ? 20 : 0), L = 2, R = w - 2;
    const Y = n => base - (n - lo) / ((max - lo) || 1) * (base - top), axis = Y(floor);
    const slot = (R - L) / values.length, bw = Math.min(32, slot * 0.42);
    const shown = labelShown(labels, every, slot);
    const box = (n, k) => { const down = n < floor, hh = Math.max(2, Math.abs(Y(n) - axis)); return { x: L + k * slot + (slot - bw) / 2, hh, down, y: down ? axis : axis - hh }; };
    return {
      marks: values.map((n, k) => {
        const { x, hh, down, y } = box(n, k);
        return `<g><path class="ink${dim(active, k)}" d="${barPath(x, y, bw, hh, down)}"/>`
          + (showValues && (k === 0 || k === values.length - 1) ? text(x + bw / 2, down ? y + hh + 16 : y - 8, f(n), ` class="v" text-anchor="middle"`) : "")
          + (shown(k) ? text(x + bw / 2, height - 6, labels[k], ` text-anchor="middle"`) : "") + "</g>";
      }).join("") + `<line class="ax" x1="${L}" x2="${R}" y1="${axis}" y2="${axis}"/>`,
      slots: values.map((n, k) => { const { x, y } = box(n, k); return { x: x + bw / 2, y: Math.min(y, axis) - 6 }; }),
      tip: k => ({ title: titles?.[k] ?? labels[k], lines: [f(values[k])] }),
    };
  } };
}

function line(d, height) {
  const { a, b, labels, titles, unit = "", every = 1, labelA, labelB } = d;
  const nameA = d.nameA || labelA, nameB = d.nameB || labelB;
  return { cls: "as-ch", count: a.length, draw: (w, active) => {
    const all = a.concat(b ?? []);
    let lo = Math.min(...all), hi = Math.max(...all);
    const pad = (hi - lo) * 0.15 || 1;
    lo -= pad; hi += pad;
    const ends = !!(labelA && b), top = 12, base = height - 28, L = 44, R = w - (ends ? 150 : 40);
    const X = k => L + k * (R - L) / Math.max(1, a.length - 1), Y = n => base - (n - lo) / (hi - lo) * (base - top);
    const f = n => { const r = unit === "%" ? +n.toFixed(1) : Math.round(n), t = signed(r || 0, v => unit === "%" ? v.toFixed(1) : String(v));
      return unit === "$" ? (r < 0 ? MINUS + "$" + -r : "$" + r) : unit === "%" ? t + "%" : t; };
    const exact = d.format ? formatter(d.format) : n => unit === "$" ? signed(n, v => "$" + v) : unit === "%" ? signed(n, v => v + "%") : String(n);
    const z = a.length - 1, above = !b || a[z] >= b[z];
    const shown = labelShown(labels, every, (R - L) / Math.max(1, a.length - 1), 1.5);
    const points = s => s.map((n, k) => `${X(k)},${Y(n)}`).join(" ");
    let m = [lo + pad, (lo + hi) / 2, hi - pad].map(g => `<g><line class="gr" x1="${L}" x2="${R}" y1="${Y(g)}" y2="${Y(g)}"/>${text(L - 10, Y(g) + 4, f(g), ` text-anchor="end"`)}</g>`).join("");
    m += `<line class="ax" x1="${L}" x2="${R}" y1="${base}" y2="${base}"/>`;
    if (active != null) m += `<line class="gr" x1="${X(active)}" x2="${X(active)}" y1="${top}" y2="${base}"/>`;
    if (b) m += `<polyline class="ln2" points="${points(b)}"/><circle class="pt2" cx="${X(b.length - 1)}" cy="${Y(b[b.length - 1])}" r="3"/>`;
    m += `<polyline class="ln" points="${points(a)}"/><circle class="pt" cx="${X(z)}" cy="${Y(a[z])}" r="4"/>`;
    if (active != null && active !== z) m += (b ? `<circle class="pt2" cx="${X(active)}" cy="${Y(b[active])}" r="3"/>` : "") + `<circle class="pt" cx="${X(active)}" cy="${Y(a[active])}" r="4"/>`;
    m += labels.map((t, k) => shown(k) ? text(X(k), height - 6, t, ` text-anchor="${k === 0 ? "start" : k === labels.length - 1 ? "end" : "middle"}"`) : "").join("");
    m += ends
      ? text(R + 12, Y(a[z]) + 4, `${labelA} ${f(a[z])}`, ` class="lab"`) + text(R + 12, Y(b[z]) + 4, `${labelB} ${f(b[z])}`)
      : text(X(z) + 10, Y(a[z]) + (above ? -6 : 14), f(a[z]), ` class="lab"`) + (b ? text(X(z) + 10, Y(b[z]) + (above ? 14 : -6), f(b[z])) : "");
    return {
      marks: m,
      slots: a.map((n, k) => ({ x: X(k), y: Y(b ? Math.max(n, b[k]) : n) - 10 })),
      tip: k => ({ title: titles?.[k] ?? labels[k],
        lines: b ? [nameA ? `${nameA} ${exact(a[k])}` : exact(a[k]), nameB ? `${nameB} ${exact(b[k])}` : exact(b[k])] : [exact(a[k])] }),
    };
  } };
}

function forecast(d, height) {
  const { labels, actual, forecast: fc, low, high, ends = true } = d, format = formatter(d.format);
  const values = [...actual, ...fc];
  return { cls: "a2-mk", count: values.length, draw: (w, active) => {
    const all = [...values, ...(low ?? []), ...(high ?? [])];
    const grid = ticks(Math.min(...all), Math.max(...all));
    const lo = grid[0], hi = Math.max(...all, grid[grid.length - 1]);
    const base = height - 40, top = 36, L = 56, R = w - 24;
    const X = k => L + k * (R - L) / Math.max(1, values.length - 1), Y = n => base - (n - lo) / ((hi - lo) || 1) * (base - top);
    const shown = labelShown(labels, 1, (R - L) / Math.max(1, values.length - 1), 1.5);
    const n0 = actual.length - 1, path = (s, from) => s.map((v, k) => `${k ? "L" : "M"}${X(from + k)} ${Y(v)}`).join("");
    const z = values.length - 1;
    const tops = values.map((v, k) => Y(k > n0 && high ? high[k - n0 - 1] : v)), bottoms = values.map((v, k) => Y(k > n0 && low ? low[k - n0 - 1] : v));
    const at = (ys, x) => {
      const k = Math.max(0, Math.min(z - 1, Math.floor((x - L) / ((R - L) / Math.max(1, z))))), t = (x - X(k)) / ((X(k + 1) - X(k)) || 1);
      return ys[k] + (ys[Math.min(z, k + 1)] - ys[k]) * Math.max(0, Math.min(1, t));
    };
    const hits = (x0, x1, baseline) => {
      if (baseline - 11 < 2 || baseline + 3 > height - 32) return 99;
      if (x0 < L + 28 && grid.some(g => Math.abs(baseline - 4 - Y(g)) < 12)) return 99;
      let n = 0;
      for (let x = Math.max(L, x0); x <= Math.min(R, x1); x += 3) if (at(tops, x) - 2 < baseline + 3 && at(bottoms, x) + 2 > baseline - 11) n++;
      return n;
    };
    const endLabel = (k, anchor) => {
      const t = format(values[k]), span = t.length * 7.2, x = X(k), y = Y(values[k]);
      const box = dx => anchor === "start" ? [x + dx, x + dx + span] : [x - dx - span, x - dx];
      const rises = Y(values[anchor === "start" ? 1 : z - 1]) < y;
      const above = { dx: 0, b: tops[k] - 10 }, below = { dx: 0, b: bottoms[k] + 18 };
      const beside = [{ dx: 10, b: y + 4 }, { dx: 10, b: y + (rises ? 14 : -6) }];
      const best = (rises ? [below, above, ...beside] : [above, below, ...beside]).find(p => hits(...box(p.dx), p.b) === 0);
      return best ? text(anchor === "start" ? x + best.dx : x - best.dx, best.b, t, ` class="a2-mk__t bip-ch__end" text-anchor="${anchor}"`) : "";
    };
    const band = low && high && `${path([actual[n0], ...high], n0)}${[...low].reverse().map((v, k) => `L${X(values.length - 1 - k)} ${Y(v)}`).join("")}L${X(n0)} ${Y(actual[n0])}Z`;
    let m = grid.filter(g => g <= hi).map(g => `<g><line class="a2-mk__g" x1="${L}" x2="${R}" y1="${Y(g)}" y2="${Y(g)}"/>${text(L - 8, Y(g) + 4, format(g), ` class="a2-mk__t" text-anchor="end"`)}</g>`).join("");
    if (band) m += `<path class="a2-mk__band" d="${band}"/>`;
    m += `<path class="a2-mk__a" d="${path(actual, 0)}"/>`;
    if (fc.length) m += `<path class="a2-mk__f" d="${path([actual[n0], ...fc], n0)}"/>`;
    m += values.map((v, k) => `<circle class="a2-mk__d${k > n0 ? " a2-mk__d--f" : ""}${dim(active, k)}" cx="${X(k)}" cy="${Y(v)}" r="${active === k ? 5 : 4}"/>`).join("");
    if (ends && z > 0) m += endLabel(0, "start") + endLabel(z, "end");
    m += labels.map((t, k) => {
      const tight = k === labels.length - 1 && X(k) + String(t).length * 3.5 > w;
      return shown(k) ? text(tight ? w - 2 : X(k), height - 14, t, ` class="a2-mk__t" text-anchor="${tight ? "end" : "middle"}"`) : "";
    }).join("");
    return {
      marks: m,
      slots: values.map((v, k) => ({ x: X(k), y: Y(k > n0 && high ? high[k - n0 - 1] : v) - 10 })),
      tip: k => ({ title: labels[k], lines: k <= n0 ? [`Actual ${format(values[k])}`]
        : [`Forecast ${format(values[k])}`, ...(low && high ? [`Range ${format(low[k - n0 - 1])} to ${format(high[k - n0 - 1])}`] : [])] }),
    };
  } };
}

function stacked(d, height) {
  const { labels, series } = d, format = formatter(d.format);
  return { cls: "as-ch a2-sgch", count: labels.length, draw: (w, active) => {
    const totals = labels.map((_, k) => +series.reduce((sum, s) => sum + (s.values[k] ?? 0), 0).toPrecision(12));
    const grid = ticks(0, Math.max(...totals));
    const legend = Math.min(280, w * 0.3), base = height - 36, top = 30, L = 50, R = w - legend;
    const Y = n => base - n / (Math.max(...totals) || 1) * (base - top);
    const slot = (R - L) / labels.length, bw = Math.min(90, slot * 0.7);
    const x = k => L + k * slot + (slot - bw) / 2, z = labels.length - 1;
    const stack = (k, i) => series.slice(0, i).reduce((sum, s) => sum + (s.values[k] ?? 0), 0);
    let m = grid.map((g, i) => `<g><line class="${i ? "gr" : "ax0"}" x1="${L}" x2="${R}" y1="${Y(g)}" y2="${Y(g)}"/>${text(L - 8, Y(g) + 4, format(g), ` class="v" text-anchor="end"`)}</g>`).join("");
    m += labels.map((t, k) => `<g${dim(active, k) ? ` class="bip-dim"` : ""}>` + series.map((s, i) => {
      const y0 = Y(stack(k, i)), y1 = Y(stack(k, i) + (s.values[k] ?? 0));
      return `<rect class="a2-sg a2-sg-${Math.min(i, 5)}" x="${x(k)}" y="${y1}" width="${bw}" height="${Math.max(0, y0 - y1)}"/>`;
    }).join("") + text(x(k) + bw / 2, Y(totals[k]) - 8, format(totals[k]), ` class="v lab" text-anchor="middle"`) + text(x(k) + bw / 2, height - 14, t, ` text-anchor="middle"`) + "</g>").join("");
    m += series.map((s, i) => `<text x="${R + 8}" y="${(Y(stack(z, i)) + Y(stack(z, i + 1))) / 2 + 4}"><tspan class="lab">${esc(s.name)}</tspan><tspan dx="6">${totals[z] ? Math.round(s.values[z] / totals[z] * 100) : 0}%</tspan></text>`).join("");
    return {
      marks: m,
      slots: labels.map((_, k) => ({ x: x(k) + bw / 2, y: Y(totals[k]) - 28 })),
      tip: k => ({ title: `${labels[k]} · ${format(totals[k])}`, lines: series.map(s => `${s.name} ${format(s.values[k] ?? 0)}`).reverse() }),
    };
  } };
}

const KINDS = { bar, line, forecast, stacked };

export default function (component) {
  const { data: d, parentElement } = component;
  const height = d.height, chart = KINDS[d.kind](d, height);
  let root = parentElement.querySelector(".bip-ch");
  if (!root) { root = document.createElement("div"); root.className = "bip-ch"; parentElement.appendChild(root); }
  root.innerHTML = `<svg class="${chart.cls}" role="img" aria-label="${esc(d.label)}" tabindex="0" height="${height}" style="height:${height}px"></svg>
    <div class="a2-tip" aria-hidden="true" hidden></div><p class="dk-sr" role="status"></p>`;
  const svg = root.querySelector("svg"), tipBox = root.querySelector(".a2-tip"), status = root.querySelector("[role=status]");
  let width = 0, active = null, fresh = true;
  const paint = () => {
    if (!width) return;
    const drawing = chart.draw(width, active), slot = width / Math.max(1, chart.count);
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.innerHTML = `<g class="bip-ch__in"${fresh ? "" : ` style="animation:none"`}>${drawing.marks}</g>`
      + drawing.slots.map((s, k) => `<rect class="bip-ch__hit" data-k="${k}" x="${s.x - slot / 2}" y="0" width="${slot}" height="${height}"/>`).join("");
    fresh = false;
    const tip = active != null && drawing.tip(active), spot = active != null && drawing.slots[active];
    tipBox.hidden = !tip;
    if (tip) {
      tipBox.innerHTML = `<b>${esc(tip.title)}</b>${tip.lines.map(l => `<span>${esc(l)}</span>`).join("")}`;
      tipBox.style.left = `${Math.max(64, Math.min(width - 64, spot.x))}px`;
      tipBox.style.top = `${spot.y}px`;
    }
    status.textContent = tip ? `${tip.title}: ${tip.lines.join(", ")}` : "";
  };
  const setActive = k => { if (k !== active) { active = k; paint(); } };
  const observer = new ResizeObserver(() => { const w = Math.round(svg.getBoundingClientRect().width); if (w !== width) { width = w; paint(); } });
  observer.observe(svg);
  svg.addEventListener("pointerover", e => { const k = e.target.dataset?.k; if (k != null) setActive(+k); });
  svg.addEventListener("pointerleave", () => setActive(null));
  svg.addEventListener("focus", () => setActive(chart.count - 1));
  svg.addEventListener("blur", () => setActive(null));
  svg.addEventListener("keydown", e => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const at = active ?? chart.count - 1;
    setActive(Math.max(0, Math.min(chart.count - 1, at + (e.key === "ArrowRight" ? 1 : -1))));
  });
  root.observer?.disconnect();   // Streamlit runs this again on a data change and the cleanup only on unmount
  root.observer = observer;
  return () => observer.disconnect();
}
