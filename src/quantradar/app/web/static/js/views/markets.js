// Markets: everything held or watched, and one symbol in full: its chart, where it stands, our orders and the radar's view.

import { ApiError, get, post } from "../api.js";
import { average, priceChart, RANGES, spark } from "../charts.js";
import { button, chip, facts, h, heading, picks, sheet, table } from "../dom.js";
import { capital, change, day, fullDay, money, num, ofDay, pct, price, priceDay, qty, tone, when, words } from "../format.js";
import { icon } from "../icons.js";
import * as pane from "../pane.js";
import { ideaRow, openIdea } from "./radar.js";
import { openTicket, said, size } from "./ticket.js";

const SHOWN = [["averages", "Averages"], ["bands", "Bands"], ["volume", "Volume"], ["strength", "Strength"], ["fills", "Our fills"], ["line", "Line"], ["log", "Log scale"]];
const shown = { averages: false, bands: false, volume: true, strength: false, fills: true, line: false, log: false };
let range = 126;

export async function render(root, desk) {
  const [market, book] = await Promise.all([desk.guarded(() => get("market/symbols")), desk.guarded(() => get("portfolio"))]);
  if (!market || !book || !desk.alive()) return null;
  const phone = window.matchMedia("(max-width: 860px)").matches;
  const all = market.symbols;
  const chosen = all.find((s) => s.symbol === desk.arg)?.symbol || (phone ? null : (all.find((s) => s.quantity) || all.find((s) => s.closes.length > 2) || all[0])?.symbol);
  if (chosen && phone) desk.title(chosen, "", { back: () => desk.go("markets") });
  else desk.title("Prices", `${num(all.length, 0)} symbols held, watched or stored${asOf(all)}`);
  if (!all.length) {
    root.replaceChildren(sheet({ title: "No symbols yet" }, h("p", { class: "empty", text: "Add some, and their daily prices of the last ten years are kept on this machine." }), h("div", { class: "in" }, button("Add symbols", () => addSymbols(desk), { cls: "main", mark: icon("plus") }))));
    return null;
  }
  const place = h("div", { class: "symbol stack" });
  const list = sheet({ cls: "watch", title: "Symbols", tools: button("Add", () => addSymbols(desk), { cls: "plain small", mark: icon("plus") }) }, h("div", { class: "rows" }, listed(all, chosen, desk)));
  root.replaceChildren(h("div", { class: `market${chosen && desk.arg ? " one" : ""}` }, list, place));
  if (chosen) await symbolPage(place, chosen, { all, book, desk });
  return null;
}

const isCoin = (s) => s.asset_class === "crypto";
const newest = (all, coin) => all.filter((s) => s.at && isCoin(s) === coin).map((s) => priceDay(s.at, coin)).sort().at(-1);

/** From when the newest prices are, unless that is today. */
function asOf(all) {
  const at = newest(all, false) || newest(all, true);
  return at && at !== priceDay(new Date().toISOString()) ? `, prices of ${day(at)}` : "";
}

/** The change of a symbol's price since the close before, or, where the others have a newer one, the day it is of. */
export function moved(s, all) {
  if (!s || s.change === null) return h("small", { text: "" });
  const old = priceDay(s.at, isCoin(s)) !== newest(all, isCoin(s));
  return h("small", old ? { class: "wait", text: day(priceDay(s.at, isCoin(s))) } : { class: tone(s.change), text: change(s.change, pct) });
}

function listed(all, chosen, desk) {
  const row = (s) =>
    h("button", { class: "sym", type: "button", "aria-pressed": String(s.symbol === chosen), on: { click: () => desk.go("markets", s.symbol) } },
      h("span", {}, h("b", { text: s.symbol }), h("small", { text: s.quantity ? `${s.quantity > 0 ? "Long" : "Short"} ${qty(Math.abs(s.quantity))}` : "" })),
      spark(s.closes),
      h("span", { class: "last" }, price(s.last), moved(s, all)),
    );
  const groups = [["Held", all.filter((s) => s.quantity)], ["Stocks and funds", all.filter((s) => !s.quantity && !isCoin(s))], ["Crypto", all.filter((s) => !s.quantity && isCoin(s))]];
  return groups.filter(([, some]) => some.length).flatMap(([name, some]) => [h("h3", { text: name }), ...some.map(row)]);
}

async function symbolPage(place, symbol, { all, book, desk }) {
  const s = all.find((x) => x.symbol === symbol);
  const position = book.positions.find((p) => p.symbol === symbol);
  const marked = desk.take("mark");
  const [data, orders, ideas] = await Promise.all([
    desk.guarded(() => get("market/chart", { symbol, days: 1500 })), desk.guarded(() => get("proposals", { symbol, limit: 8 })), desk.guarded(() => get("radar/signals", { symbol, limit: 6 })),
  ]);
  if (!data || !orders || !ideas || !desk.alive()) return;
  const bars = data.bars;
  const quote = h("div", { class: "quote" }, h("h2", { text: symbol }), h("span", { class: "price", text: price(s.last) }), s.change === null ? null : h("span", { class: tone(s.change), text: `${change(s.change, pct)} ${ofDay(s.at, isCoin(s))}` }));
  const acts = [button("Test a strategy", () => desk.go("lab", "", { symbols: [symbol] }), { cls: "plain small" }), button("Rehearse an order", () => desk.go("orders", "", { rehearse: { symbol } }), { cls: "plain small" })];
  if (bars.length < 2) {
    place.replaceChildren(h("section", { class: "sheet" }, h("header", {}, quote, h("div", { class: "last" }, acts[1])), h("p", { class: "empty", text: `No daily prices of ${symbol} are stored.` }), h("div", { class: "in" }, button("Get them", () => addSymbols(desk, symbol), { cls: "main" }))), ...below(symbol, orders, ideas, desk));
    return;
  }
  const canvas = h("div", { class: "canvas" });
  let drawn = null;
  const draw = () => {
    drawn?.remove();
    drawn = priceChart(canvas, { bars, fills: data.fills, format: price, mark: (f) => `${capital(f.side)} ${qty(f.quantity)}`, shown });
    drawn.range(range);
    if (marked && shown.fills) drawn.mark(marked);
  };
  desk.onLeave(() => drawn?.remove());
  const turns = SHOWN.filter(([k]) => (k !== "fills" || data.fills.length) && (k !== "volume" || bars[0].volume !== undefined)).map(([k, name]) => chip(name, shown[k], (on) => ((shown[k] = on), draw())));
  place.replaceChildren(
    h("section", { class: "sheet", "aria-label": `${symbol}, daily prices` },
      h("header", {}, quote, h("div", { class: "last" }, acts)),
      h("div", { class: "plot" }, canvas),
      h("div", { class: "in stack" }, picks(RANGES, range, (n) => ((range = n), drawn.range(n)), "Range"), h("div", { class: "chips" }, turns), shown.fills && data.fills.length ? h("p", { class: "soft", text: `Our fills: circles are buys, squares are sells.${data.fills.some((f) => f.paid) ? " Those from before a split are drawn in the shares of now." : ""}` }) : null)),
    h("div", { class: "grid" }, h("div", { class: "c6" }, stands(symbol, bars)), h("div", { class: "c6" }, holding(symbol, position, book))),
    ...below(symbol, orders, ideas, desk),
  );
  draw();
}

/** Where the price stands in its own past year. */
function stands(symbol, bars) {
  const year = bars.slice(-252);
  const closes = bars.map((b) => b.close);
  const last = closes.at(-1);
  const [low, high] = [Math.min(...year.map((b) => b.low ?? b.close)), Math.max(...year.map((b) => b.high ?? b.close))];
  const moves = year.slice(1).map((b, i) => b.close / year[i].close - 1);
  const m = moves.reduce((a, b) => a + b, 0) / moves.length;
  const aYear = year.some((b) => [0, 6].includes(new Date(b.day).getUTCDay())) ? 365 : 252; // a coin has weekends
  const swings = Math.sqrt(moves.reduce((a, b) => a + (b - m) ** 2, 0) / Math.max(1, moves.length - 1)) * Math.sqrt(aYear);
  const volume = year.slice(-20).reduce((a, b) => a + (b.volume || 0), 0) / Math.min(20, year.length);
  const against = [50, 200].map((n) => [n, average(closes, n).at(-1)]).filter(([, v]) => v);
  return sheet({ title: "Where it stands", say: `in the past ${year.length > 240 ? "year" : `${year.length} days`}` },
    h("div", { class: "in stack" },
      h("div", {}, h("div", { class: "range52", "aria-hidden": "true" }, h("i", { style: { left: `${((last - low) / (high - low || 1)) * 100}%` } })), facts([[price(low), price(high)]])),
      facts([
        ["Below its high", pct(last / high - 1, 1)],
        ["Swings a year", pct(swings, 0)],
        ...against.map(([n, v]) => [`Against its ${n}-day average`, h("span", { class: tone(last / v - 1), text: change(last / v - 1, (x) => pct(x, 1)) })]),
        volume ? ["Volume a day", num(volume, 0)] : null,
        ["Prices since", fullDay(bars[0].day)],
      ])));
}

function holding(symbol, p, book) {
  if (!p) return sheet({ title: "Not held" }, h("p", { class: "empty", text: `The book has no ${symbol}. Only a strategy can propose an order for it.` }));
  return sheet({ title: p.quantity > 0 ? "Held long" : "Held short" },
    h("div", { class: "in" }, facts([
      ["Quantity", qty(Math.abs(p.quantity))],
      ["Worth", money(Math.abs(p.market_value))],
      ["Share of the book", pct(Math.abs(p.market_value) / book.equity, 1)],
      p.avg_cost === null ? ["Bought at", "not all of it by our orders"] : [p.quantity > 0 ? "Bought at" : "Sold at", price(p.avg_cost)],
      ["Gain so far", h("span", { class: tone(p.unrealized_pnl), text: change(p.unrealized_pnl) })],
    ])));
}

function below(symbol, orders, ideas, desk) {
  const out = [];
  if (orders.proposals.length) {
    const list = table(
      [
        { label: "Order", value: (p) => [h("b", { text: `${capital(p.side)} ${size(p)}` }), h("small", { text: when(p.at) })] },
        { label: "Strategy", value: (p) => capital(words(p.strategy || p.origin)), slim: true },
        { label: "Outcome", value: said, num: true, clip: true },
      ],
      { key: (p) => p.seq, open: (p) => openTicket(desk, p.seq, { closed: () => list.release(), chart: false }), label: `Orders in ${symbol}` },
    );
    list.add(orders.proposals);
    out.push(sheet({ title: `Orders in ${symbol}`, tools: button("All of them", () => desk.go("orders", symbol), { cls: "plain small" }) }, list.el));
  }
  if (ideas.signals.length) {
    const list = table(ideaRow, { key: (x) => x.signal_id, open: (x) => openIdea(desk, x.signal_id, { closed: () => list.release() }), label: `What the radar says of ${symbol}` });
    list.add(ideas.signals);
    out.push(sheet({ title: `What the radar says of ${symbol}` }, list.el));
  }
  return out;
}

// ---------------------------------------------------------------- more symbols
/** Ask for symbols, have the server fetch their prices, and say how it went. */
export async function addSymbols(desk, asked = "") {
  const known = await desk.guarded(() => get("data"));
  if (!known) return;
  const { stocks, coins, quote } = known.sources;
  const names = h("input", { type: "text", value: asked, autocomplete: "off", autocapitalize: "characters", spellcheck: "false", placeholder: "AAPL MSFT SPY", "aria-label": "Symbols" });
  let source = stocks[0];
  const answer = h("div", { "aria-live": "polite" });
  const go = button("Get their prices", () => start(), { cls: "main" });
  const say = (cls, ...text) => answer.replaceChildren(h("p", { class: `say ${cls}` }, ...text));
  const first = (yes) => (go.className = `btn ${yes ? "main" : "plain"}`); // the thing to do next is the white one
  const follow = async () => {
    const j = await get("data/fetching").catch(() => null);
    if (!answer.isConnected) return;
    if (!j || j.state === "running") return window.setTimeout(follow, 900);
    go.disabled = false;
    if (j.state === "failed") return say("down", capital(j.why));
    const failed = Object.entries(j.failed || {});
    const stored = j.stored || [];
    first(!stored.length);
    answer.replaceChildren(...[
      !stored.length && !failed.length && h("p", { class: "say", text: "The vendor has nothing under that name for these days." }),
      stored.length && heading("Stored"),
      stored.length && facts(stored.map((d) => [d.symbol, `${num(d.bars, 0)} days, to ${fullDay(d.last)}`])),
      failed.length && heading("Not found"),
      failed.length && facts(failed.map(([s, why]) => [s, h("span", { class: "down", text: capital(why.replace(/^\w+: /, "")) })])),
      stored.length && button("See them", () => desk.go("markets", stored[0].symbol.replace(/^.*:/, "").replace(/\/.*$/, "")), { cls: "main" }),
    ].filter(Boolean));
    return undefined;
  };
  const start = async () => {
    const symbols = names.value.toUpperCase().split(/[\s,;]+/).filter(Boolean).map((s) => (coins.includes(source) && !s.includes("/") ? `${s}/${quote}` : s));
    if (!symbols.length) return names.focus();
    go.disabled = true;
    say("busy", `Asking ${capital(source)} for ${symbols.join(", ")}`);
    try {
      await post("data/fetch", { symbols, source }, { "X-Holdout-Action": "fetch-prices" });
      return follow();
    } catch (err) {
      go.disabled = false;
      return say("down", err instanceof ApiError ? capital(err.message) : "The server cannot be reached.");
    }
  };
  names.addEventListener("keydown", (e) => e.key === "Enter" && start());
  names.addEventListener("input", () => first(true));
  pane.show([
    h("h1", { text: "Add symbols" }),
    h("p", { class: "say soft", text: "Daily prices of the last ten years, fetched once and kept on this machine. The vendor's own terms apply." }),
    h("div", { class: "fields", style: { "margin-top": "20px" } }, h("label", {}, h("span", { text: "Symbols" }), names), h("div", { class: "field" }, h("span", { text: "From" }), picks([...stocks.map((s) => [s, capital(s)]), ...coins.map((s) => [s, `${capital(s)}, coins`])], source, (s) => ((source = s), (names.placeholder = coins.includes(s) ? "BTC ETH SOL" : "AAPL MSFT SPY")), "From")), h("div", {}, go)),
    answer,
  ]);
  names.focus();
}
