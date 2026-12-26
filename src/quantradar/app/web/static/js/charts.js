// Charts. Prices are drawn by TradingView's Lightweight Charts (Apache-2.0, vendored; the page's foot links to TradingView
// as its licence asks); everything else is plain SVG that takes its colours from the stylesheet.

import {
  CandlestickSeries, createChart, createSeriesMarkers, HistogramSeries, LineSeries, LineStyle, PriceScaleMode,
} from "../vendor/lightweight-charts/lightweight-charts-5.4.0.js";
import { h, svg } from "./dom.js";

export const RANGES = [[21, "1M"], [63, "3M"], [126, "6M"], [252, "1Y"], [0, "All"]];

/** The stylesheet's colours in a form that a canvas library reads. */
function ink(el) {
  const css = window.getComputedStyle(el);
  const pen = document.createElement("canvas").getContext("2d");
  return (name, alpha = 1) => {
    pen.fillStyle = "#000";
    pen.fillStyle = css.getPropertyValue(`--${name}`).trim();
    const hex = String(pen.fillStyle);
    if (alpha === 1 || !hex.startsWith("#")) return hex;
    return `rgba(${[1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)).join(", ")}, ${alpha})`;
  };
}

/** Draw into `el` with `draw(width)`, again whenever its width changes. */
export function fitted(el, draw) {
  let width = 0;
  new ResizeObserver(() => {
    const now = Math.round(el.clientWidth);
    if (!now || now === width) return;
    width = now;
    el.replaceChildren(...[draw(width)].flat().filter(Boolean));
  }).observe(el);
  return el;
}

// ---------------------------------------------------------------- averages and the like, worked out here
const mean = (xs) => xs.reduce((a, b) => a + b, 0) / xs.length;

export function average(closes, n) {
  let sum = 0;
  return closes.map((c, i) => {
    sum += c - (i >= n ? closes[i - n] : 0);
    return i >= n - 1 ? sum / n : null;
  });
}

function spread(closes, n) {
  return closes.map((_, i) => {
    if (i < n - 1) return null;
    const some = closes.slice(i - n + 1, i + 1);
    const m = mean(some);
    return Math.sqrt(mean(some.map((c) => (c - m) ** 2)));
  });
}

/** Wilder's relative strength index. */
export function strength(closes, n = 14) {
  let [up, down] = [0, 0];
  return closes.map((c, i) => {
    if (!i) return null;
    const [gain, loss] = [Math.max(0, c - closes[i - 1]), Math.max(0, closes[i - 1] - c)];
    if (i <= n) {
      up += gain / n;
      down += loss / n;
      if (i < n) return null;
    } else {
      up += (gain - up) / n;
      down += (loss - down) / n;
    }
    return down === 0 ? 100 : 100 - 100 / (1 + up / down);
  });
}

// ---------------------------------------------------------------- prices
/** Daily candles (hollow up, solid down, so the direction does not rest on colour), our fills on them, and what `shown`
 * switches on: averages, bands, volume, strength, log, line. */
export function priceChart(el, { bars, fills, format, mark, shown }) {
  const colour = ink(el);
  const chart = createChart(el, {
    autoSize: true,
    layout: {
      background: { color: "transparent" }, textColor: colour("soft"), fontFamily: '"Special Gothic", "Helvetica Neue", Arial, sans-serif', fontSize: 12,
      attributionLogo: false, // it needs an inline style the content policy refuses; the page's foot has the link
      panes: { separatorColor: colour("line"), enableResize: false },
    },
    grid: { vertLines: { visible: false }, horzLines: { color: colour("line") } },
    rightPriceScale: { borderVisible: false, scaleMargins: { top: 0.08, bottom: shown.volume ? 0.2 : 0.06 }, mode: shown.log ? PriceScaleMode.Logarithmic : PriceScaleMode.Normal },
    timeScale: { borderVisible: false, rightOffset: 3, minBarSpacing: 0.4 },
    crosshair: {
      vertLine: { color: colour("soft"), style: LineStyle.Solid, width: 1, labelBackgroundColor: colour("ink") },
      horzLine: { color: colour("soft"), style: LineStyle.Solid, width: 1, labelBackgroundColor: colour("ink") },
    },
    handleScroll: { vertTouchDrag: false },
    localization: { priceFormatter: format },
  });
  const quiet = { priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false };
  const line = (values, color, width = 1.5, pane = 0, more = {}) => {
    const s = chart.addSeries(LineSeries, { color, lineWidth: width, ...quiet, ...more }, pane);
    s.setData(bars.map((b, i) => (values[i] === null ? { time: b.day } : { time: b.day, value: values[i] })));
    return s;
  };
  const closes = bars.map((b) => b.close);
  const candles = bars[0].open !== undefined && !shown.line;
  const series = candles
    ? chart.addSeries(CandlestickSeries, {
        upColor: "transparent", borderUpColor: colour("up"), wickUpColor: colour("up"), downColor: colour("down"), borderDownColor: colour("down"), wickDownColor: colour("down"),
        priceLineColor: colour("faint"), priceLineStyle: LineStyle.Dotted,
      })
    : chart.addSeries(LineSeries, { color: colour("ink"), lineWidth: 2, priceLineVisible: false });
  series.setData(bars.map((b) => (candles ? { time: b.day, open: b.open, high: b.high, low: b.low, close: b.close } : { time: b.day, value: b.close })));
  if (shown.averages) [[20, "ink", 0.95], [50, "ink", 0.6], [200, "ink", 0.35]].forEach(([n, name, alpha]) => bars.length > n && line(average(closes, n), colour(name, alpha), 1.5));
  if (shown.bands) {
    const [middle, wide] = [average(closes, 20), spread(closes, 20)];
    for (const side of [2, -2]) line(middle.map((m, i) => (m === null ? null : m + side * wide[i])), colour("wait", 0.85), 1);
  }
  if (shown.volume && bars[0].volume !== undefined) {
    const volume = chart.addSeries(HistogramSeries, { priceScaleId: "volume", color: colour("faint", 0.4), priceLineVisible: false, lastValueVisible: false });
    chart.priceScale("volume").applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });
    volume.setData(bars.map((b) => ({ time: b.day, value: b.volume })));
  }
  if (shown.strength) {
    const s = line(strength(closes), colour("ink", 0.8), 1.5, 1, { priceFormat: { type: "custom", formatter: (v) => String(Math.round(v)) }, lastValueVisible: true });
    for (const price of [30, 70]) s.createPriceLine({ price, color: colour("faint"), lineWidth: 1, lineStyle: LineStyle.Dotted, axisLabelVisible: false });
    chart.panes()[1]?.setHeight(84);
  }
  const days = new Set(bars.map((b) => b.day));
  const markers = createSeriesMarkers(series, []);
  const draw = (chosen) =>
    markers.setMarkers(
      fills.filter((f) => days.has(f.day)).map((f) => {
        const on = chosen && f.at === chosen;
        return { time: f.day, position: f.side === "buy" ? "belowBar" : "aboveBar", shape: f.side === "buy" ? "circle" : "square", color: colour(on ? "ink" : "faint"), size: on ? 1.3 : 0.45, text: on ? mark(f) : undefined };
      }),
    );
  if (shown.fills) draw(null);
  return {
    range: (n) => {
      if (n && bars.length > n) chart.timeScale().setVisibleLogicalRange({ from: bars.length - n, to: bars.length + 2 });
      else chart.timeScale().fitContent();
    },
    remove: () => chart.remove(),
    mark: draw,
  };
}

/** The last closes as one thin line. */
export function spark(closes) {
  if (closes.length < 2) return svg("svg", { class: "spark", "aria-hidden": "true" });
  const [low, high] = [Math.min(...closes), Math.max(...closes)];
  const at = (c, i) => `${((i / (closes.length - 1)) * 100).toFixed(1)} ${(24 - ((c - low) / (high - low || 1)) * 22).toFixed(1)}`;
  return svg("svg", { class: "spark", viewBox: "0 0 100 26", preserveAspectRatio: "none", "aria-hidden": "true" }, svg("path", { d: `M${closes.map(at).join("L")}` }));
}

// ---------------------------------------------------------------- the horizon
/**
 * What the book was worth, as the line of the land under the sky. A finger or a pointer that runs along it moves the
 * loupe, and `read(point)` hears of each day it passes; `read(null)` when it is let go.
 */
export function ridge({ points, start, read, label }) {
  const values = points.map((p) => p.equity);
  const [low, high] = [Math.min(...values, start), Math.max(...values, start)];
  const [W, H, top, floor] = [1000, 300, 26, 216];
  const x = (i) => (points.length > 1 ? (i / (points.length - 1)) * W : W);
  const y = (v) => floor - ((v - low) / (high - low || 1)) * (floor - top);
  const crest = `M${values.map((v, i) => `${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join("L")}`;
  const hair = svg("line", { class: "hair", y1: 0, y2: H, "vector-effect": "non-scaling-stroke", visibility: "hidden" });
  const picture = svg(
    "svg",
    { class: "ridge draw", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": label },
    svg("defs", {}, svg("linearGradient", { id: "land", x2: 0, y2: 1 }, svg("stop", {}), svg("stop", { offset: 1 }))),
    svg("path", { class: "land", d: `${crest}L${W} ${H}L0 ${H}z` }),
    svg("line", { class: "start", x1: 0, x2: W, y1: y(start), y2: y(start) }),
    svg("path", { class: "crest", d: crest }),
    hair,
  );
  const loupe = h("div", { class: "loupe glass lens", dataset: { blur: "0" }, "aria-hidden": "true" });
  const at = (e) => {
    const box = picture.getBoundingClientRect();
    const i = Math.round((Math.max(0, Math.min(e.clientX - box.left, box.width)) / box.width) * (points.length - 1));
    const home = loupe.offsetParent.getBoundingClientRect();
    const [px, py] = [box.left - home.left + (x(i) / W) * box.width, box.top - home.top + (y(values[i]) / H) * box.height];
    loupe.style.setProperty("translate", `${px - 37}px ${py - 37}px`);
    loupe.classList.add("on");
    for (const end of ["x1", "x2"]) hair.setAttribute(end, x(i));
    hair.setAttribute("visibility", "visible");
    read(points[i]);
  };
  const off = () => {
    loupe.classList.remove("on");
    hair.setAttribute("visibility", "hidden");
    read(null);
  };
  picture.addEventListener("pointermove", at);
  picture.addEventListener("pointerdown", at);
  picture.addEventListener("pointerleave", off);
  picture.addEventListener("pointercancel", off);
  return [picture, loupe];
}

// ---------------------------------------------------------------- lines over time
const NICE = [0.01, 0.02, 0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 25, 50, 100];

/** Lines of growth (1 is where they begin) over `total` days, of which only the first ones may be known.
 * `read(i)` hears which day is pointed at. The result has `el` and `edge`, where the known part ends, in percent. */
export function growth({ lines, days, total, format, day, read }, width, height = 330) {
  const [left, right, top, floor] = [22, 58, 14, height - 34];
  const all = lines.flatMap((l) => l.values);
  const [low, high] = [Math.min(1, ...all), Math.max(1, ...all)];
  const room = (high - low || 0.02) * 0.07;
  const x = (i) => left + (i / Math.max(1, total - 1)) * (width - left - right);
  const y = (v) => floor - ((v - low + room) / (high - low + 2 * room || 1)) * (floor - top);
  const step = NICE.find((s) => (high - low) / s <= 4) || 200;
  const ticks = [];
  for (let v = Math.ceil((low - 1) / step) * step; v <= high - 1 + 1e-9; v += step) ticks.push(v);
  const hair = svg("line", { class: "hair", y1: top, y2: floor, visibility: "hidden" });
  const dots = lines.map(() => svg("circle", { class: "at", r: 4, visibility: "hidden" }));
  const el = svg(
    "svg",
    { class: "draw", viewBox: `0 0 ${width} ${height}`, style: { height: `${height}px` }, role: "img", "aria-label": lines.map((l) => `${l.name}: ${format(l.values.at(-1) - 1)}`).join("; ") },
    ticks.map((v) => [svg("line", { class: Math.abs(v) < step / 2 ? "zero" : "rule", x1: left, x2: width - right, y1: y(1 + v), y2: y(1 + v) }), svg("text", { x: width - right + 10, y: y(1 + v), "dominant-baseline": "middle", text: format(v) })]),
    [...lines].reverse().map((l) => svg("path", { class: l.cls, d: `M${l.values.map((v, i) => `${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join("L")}` })),
    svg("text", { x: left, y: height - 10, text: day(days[0]) }),
    svg("text", { x: width - right, y: height - 10, "text-anchor": "end", text: day(days.at(-1)) }),
    hair,
    dots,
  );
  const known = lines[0].values.length;
  const point = (e) => {
    const box = el.getBoundingClientRect();
    const i = Math.round(((((e.clientX - box.left) / box.width) * width - left) / (width - left - right)) * (total - 1));
    if (i < 0 || i >= known) return off();
    for (const end of ["x1", "x2"]) hair.setAttribute(end, x(i));
    hair.setAttribute("visibility", "visible");
    dots.forEach((d, k) => (d.setAttribute("cx", x(i)), d.setAttribute("cy", y(lines[k].values[i])), d.setAttribute("visibility", "visible")));
    read(i);
    return undefined;
  };
  const off = () => {
    for (const x_ of [hair, ...dots]) x_.setAttribute("visibility", "hidden");
    read(null);
  };
  el.addEventListener("pointermove", point);
  el.addEventListener("pointerdown", point);
  el.addEventListener("pointerleave", off);
  return { el, edge: (x(known - 1) / width) * 100, end: (right / width) * 100 };
}

/** How far below its best the line was, day by day, over the same `total` days as `growth`. */
export function under(values, { total, width, height, format }) {
  let best = 1;
  const falls = values.map((v) => ((best = Math.max(best, v)), v / best - 1));
  const most = Math.min(...falls, -0.001);
  const [right, floor] = [58, height - 6];
  const x = (i) => 22 + (i / Math.max(1, total - 1)) * (width - 22 - right);
  const y = (v) => 4 + (v / most) * (floor - 4);
  const line = falls.map((v, i) => `${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join("L");
  return svg(
    "svg",
    { class: "draw", viewBox: `0 0 ${width} ${height}`, style: { height: `${height}px` }, role: "img", "aria-label": `Falls from the best so far, ${format(most)} at worst` },
    svg("defs", {}, svg("linearGradient", { id: "land", x2: 0, y2: 1 }, svg("stop", {}), svg("stop", { offset: 1 }))),
    svg("path", { d: `M22 4L${line}L${x(falls.length - 1)} 4z`, fill: "var(--down)", "fill-opacity": 0.28 }),
    svg("line", { class: "rule", x1: 22, x2: width - right, y1: 4, y2: 4 }),
    svg("text", { x: width - right + 10, y: y(most) - 4, "dominant-baseline": "middle", text: format(most) }),
  );
}

/** What each variant had returned by then, one line each; the chosen one bright, the one pointed at named. */
export function variants({ tried, start, end }, { width, height, name, format, day }) {
  const [left, right, top, floor] = [22, 74, 14, height - 30];
  const all = tried.flatMap((t) => t.curve);
  const [low, high] = [Math.min(0, ...all), Math.max(0, ...all)];
  const y = (v) => floor - ((v - low) / (high - low || 1)) * (floor - top);
  const line = (curve) => `M${curve.map((v, i) => `${(left + (i / Math.max(1, curve.length - 1)) * (width - left - right)).toFixed(1)} ${y(v).toFixed(1)}`).join("L")}`;
  const chosen = tried.find((t) => t.chosen);
  const label = svg("text", { x: left, y: top + 6, class: "named" });
  const last = svg("text", { x: width - right + 8, "dominant-baseline": "middle" });
  const read = (t) => {
    label.textContent = t ? `${name(t)}: ${format(t.curve.at(-1))}` : "";
    const shown = t || chosen;
    last.textContent = shown ? format(shown.curve.at(-1)) : "";
    if (shown) last.setAttribute("y", y(shown.curve.at(-1)));
  };
  const lines = [...tried].sort((a, b) => a.chosen - b.chosen).map((t) => {
    const d = line(t.curve);
    const seen = svg("path", { d, class: t.chosen ? "main" : "many" });
    const over = () => (seen.classList.add("on"), read(t));
    const reach = svg("path", { d, class: "reach", on: { pointerenter: over, pointerdown: over, pointerleave: () => (seen.classList.remove("on"), read(null)) } });
    return [seen, reach];
  });
  read(null);
  return svg(
    "svg",
    { class: "draw", viewBox: `0 0 ${width} ${height}`, style: { height: `${height}px` }, role: "img", "aria-label": `${tried.length} variants: ${tried.map((t) => `${name(t)} ${format(t.curve.at(-1))}`).join("; ")}` },
    svg("line", { class: "zero", x1: left, x2: width - right, y1: y(0), y2: y(0) }),
    lines.map(([seen]) => seen),
    lines.map(([, reach]) => reach),
    last,
    label,
    svg("text", { x: left, y: height - 8, text: day(start) }),
    svg("text", { x: width - right, y: height - 8, "text-anchor": "end", text: day(end) }),
  );
}

// ---------------------------------------------------------------- trades, months, days, pairs
/** Each trade a dot at its return; dots that would touch stand on one another. `open(id)` when one is chosen. */
export function swarm(trades, { width, height, format, open }) {
  const r = trades.length > 260 ? 3 : width < 500 ? 3.6 : 5;
  const most = Math.max(...trades.map((t) => Math.abs(t.value)), 0.001) * 1.06;
  const x = (v) => width / 2 + (v / most) * (width / 2 - 14);
  const [floor, columns] = [height - 28, new Map()];
  const dots = [...trades].sort((a, b) => a.value - b.value).map((t) => {
    const slot = Math.round(x(t.value) / (r * 2 + 1));
    const n = columns.get(slot) || 0;
    columns.set(slot, n + 1);
    const cy = Math.max(r, floor - r - 3 - n * (r * 2 + 1));
    return svg("circle", { cx: slot * (r * 2 + 1), cy, r, class: t.value > 0 ? "up" : "down", dataset: { id: t.id }, on: { click: () => open(t.id) } }, svg("title", { text: `${t.name}: ${format(t.value)}` }));
  });
  const step = [0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5].find((s) => (2 * most) / s < width / 64) || 1;
  const ticks = [];
  for (let v = -Math.floor(most / step) * step; v <= most; v += step) ticks.push(Math.abs(v) < step / 2 ? 0 : v);
  return svg(
    "svg",
    { class: "swarm draw", viewBox: `0 0 ${width} ${height}`, style: { height: `${height}px` }, role: "img", "aria-label": `${trades.length} closed trades by their return` },
    ticks.map((v) => [svg("line", { x1: x(v), x2: x(v), y1: v === 0 ? 0 : floor, y2: floor + 6, class: "rule" }), svg("text", { x: x(v), y: height - 6, "text-anchor": "middle", text: format(v) })]),
    svg("line", { class: "rule", x1: 0, x2: width, y1: floor, y2: floor }),
    dots,
  );
}

const deep = (v, most) => `${Math.round(18 + 62 * Math.min(1, Math.abs(v) / (most || 1)))}%`;
const heat = (tag, v, most, ...children) => h(tag, { class: v === null ? null : `heat ${v > 0 ? "gain" : v < 0 ? "loss" : ""}`.trim(), style: v ? { "--deep": deep(v, most) } : null }, ...children);

/** The return of each calendar month: { "2026": [12 numbers or null], ... } from days and growth. */
export function monthly(days, values) {
  const out = {};
  let before = 1;
  days.forEach((d, i) => {
    if (i + 1 < days.length && days[i + 1].slice(0, 7) === d.slice(0, 7)) return;
    const [year, month] = [d.slice(0, 4), Number(d.slice(5, 7)) - 1];
    (out[year] ||= Array(12).fill(null))[month] = values[i] / before - 1;
    before = values[i];
  });
  return out;
}

export function months(byYear, format) {
  const years = Object.keys(byYear).sort().reverse();
  const most = Math.max(...years.flatMap((y) => byYear[y]).map((v) => Math.abs(v || 0)), 0.001);
  const names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return h("div", { class: "years" }, years.map((y) => {
    const whole = byYear[y].reduce((g, v) => g * (1 + (v || 0)), 1) - 1;
    return h("section", { "aria-label": y }, h("h3", {}, y, h("span", { text: format(whole) })), h("div", { class: "months" }, byYear[y].map((v, i) => heat("span", v, most, h("small", { text: names[i] }), v === null ? "" : format(v)))));
  }));
}

/** One month of working days, or of all days where something was made on a weekend: `gains` maps a day to that. */
export function monthOfDays(month, gains, most, { format, open = null }) {
  const [year, m] = month.split("-").map(Number);
  const cells = [];
  const wide = [...gains].some(([day, v]) => v && day.startsWith(month) && [0, 6].includes(new Date(day).getUTCDay()));
  for (let d = 1; d <= new Date(Date.UTC(year, m, 0)).getUTCDate(); d++) {
    const at = new Date(Date.UTC(year, m - 1, d));
    const weekday = (at.getUTCDay() + 6) % 7;
    if (weekday > 4 && !wide) continue;
    if (!cells.length) for (let i = 0; i < weekday; i++) cells.push(h("span"));
    const day = at.toISOString().slice(0, 10);
    const v = gains.has(day) ? gains.get(day) : null;
    const cell = heat(open && v !== null ? "button" : "span", v, most, String(d), v === null ? null : h("b", { text: format(v) }));
    if (open && v !== null) cell.addEventListener("click", () => open(day));
    cells.push(cell);
  }
  return h("div", { class: wide ? "cal seven" : "cal" }, cells);
}

/** How alike each pair moved, from -1 to 1. */
export function pairs({ symbols, matrix }, format) {
  const cell = (v, same) => h("span", { class: same ? null : "heat", style: same ? null : { "--tone": v < 0 ? "var(--wait)" : "var(--ink)", "--deep": `${Math.round(Math.abs(v) * 62)}%` }, text: same ? "" : format(v) });
  return h("div", { class: "pairs", style: { "grid-template-columns": `64px repeat(${symbols.length}, minmax(42px, 1fr))` } },
    [h("span"), symbols.map((s) => h("span", { class: "soft", text: s }))],
    symbols.map((s, i) => [h("span", { class: "soft", text: s }), matrix[i].map((v, k) => cell(v, i === k))]),
  );
}
