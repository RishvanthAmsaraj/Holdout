// Home: what the book is worth, what needs a person, what is held, and what happened lately.

import { get } from "../api.js";
import { monthOfDays, RANGES, ridge, spark } from "../charts.js";
import { button, command, h, picks, sheet, table } from "../dom.js";
import { capital, change, clock, fullDay, hourMinute, largeMoney, money, monthOf, num, ofDay, pct, price, qty, sessionsSince, tone, when, words } from "../format.js";
import { fromRule } from "../limits.js";
import { newYork, session } from "../sky.js";
import { addSymbols, moved } from "./markets.js";
import { ideaRow, openIdea } from "./radar.js";
import { openTicket, said, size } from "./ticket.js";

let span = 0;

export async function render(root, desk) {
  desk.title("Home", greeting(), { quiet: true });
  const [book, curve, risk, use, orders, ideas, journal, market, regime] = await Promise.all([
    desk.guarded(() => get("portfolio")), desk.guarded(() => get("portfolio/equity")), desk.guarded(() => get("risk")), desk.guarded(() => get("risk/usage")),
    desk.guarded(() => get("proposals", { limit: 6 })), desk.guarded(() => get("radar/signals", { limit: 30 })), desk.guarded(() => get("journal", { limit: 500 })),
    desk.guarded(() => get("market/symbols")), desk.guarded(() => get("radar/regime", { asset_class: "equity" })),
  ]);
  if (![book, curve, risk, use, orders, ideas, journal, market].every(Boolean) || !desk.alive()) return null;
  const began = orders.proposals.length || book.fills;
  const thisMonth = month(curve, journal, desk);
  root.replaceChildren(
    hero(book, curve),
    h(
      "div",
      { class: "grid" },
      h("div", { class: "c5 stack" }, needs(risk, use, book), closest(use, desk)),
      h("div", { class: "c7 stack" }, began ? held(book, market, desk) : firstSteps(market, desk), began ? latest(orders, desk) : null),
      h("div", { class: thisMonth ? "c7" : "c12" }, radar(ideas, regime, desk)),
      h("div", { class: "c5" }, thisMonth),
    ),
  );
  return null;
}

function greeting() {
  const now = newYork();
  return `New York ${now.time}, ${session(now)}`;
}

/** From when that figure is, unless it is of today. */
function asOf(book) {
  if (book.equity === null) return null;
  const at = book.account ? book.seen_at : book.positions.map((p) => p.mark_time).filter(Boolean).sort().at(-1);
  if (!at || ofDay(at) === "today") return null;
  return h("p", { class: "soft", text: book.account ? `As the account was ${ofDay(at)}, ${hourMinute(at)}` : `At the prices ${ofDay(at).replace(/^on /, "of ")}` });
}

// ---------------------------------------------------------------- the horizon
function hero(book, curve) {
  const figure = h("p", { class: "figure" });
  const delta = h("p", { class: "delta" });
  const land = h("div");
  const write = (worth, before, since) => {
    const [whole, cents] = largeMoney(worth);
    figure.replaceChildren(whole, h("small", { text: cents }));
    const gain = worth - before;
    delta.replaceChildren(h("span", { class: tone(gain), text: `${change(gain)}, ${change(before ? gain / before : null, pct)}` }), h("span", { class: "soft", text: ` ${since}` }));
  };
  const draw = () => {
    const days = { 21: 31, 63: 92, 126: 183, 252: 365 }[span];
    const last = curve.points.at(-1);
    const from = days ? new Date(new Date(last.day).getTime() - days * 86400000).toISOString().slice(0, 10) : "";
    const points = curve.points.filter((p) => p.day >= from);
    const before = span && points.length < curve.points.length ? points[0].equity : curve.start;
    const rest = () => write(book.equity ?? last.equity, before, span ? `since ${fullDay(points[0].day)}` : "since the start");
    rest();
    land.replaceChildren(...ridge({ points, start: before, label: `What the book was worth, from ${fullDay(points[0].day)} to ${fullDay(last.day)}`, read: (p) => (p ? write(p.equity, before, `by ${fullDay(p.day)}`) : rest()) }));
  };
  if (book.equity === null) {
    figure.textContent = "Not known yet";
    delta.textContent = "The account has not been asked. The next step of a strategy asks it.";
  } else if (curve.points.length < 2) {
    write(book.equity, curve.start || book.equity, "since the start");
  } else draw();
  const many = curve.points.length > 30;
  return h("section", { class: "hero", "aria-label": "What the book is worth" }, h("div", { class: "words" }, figure, delta, asOf(book)), land, many ? h("div", { class: "ranges" }, picks(RANGES, span, (n) => ((span = n), draw(), window.dispatchEvent(new Event("redrawn"))), "Range", { glass: true })) : null);
}

// ---------------------------------------------------------------- what needs a person
function needs(risk, use, book) {
  const waiting = risk.pending_approvals || [];
  const lines = [
    risk.kill_switch?.engaged ? [`Trading is halted: ${risk.kill_switch.reason || "no reason given"}`, ["Start again from a terminal:", command("quantradar kill-switch clear")], "down"] : null,
    ...(risk.halt?.left || []).map((x) => ["The halt left something open", x, "down"]),
    ...waiting.map((a) => [`${capital(a.order?.side)} ${qty(Number(a.order?.quantity))} ${a.order?.symbol} waits for a person`, [`Answer in a terminal until ${clock(a.expires_at)}:`, command("quantradar approvals list")], "wait"]),
    ...(use.usage || []).filter((u) => u.value > u.limit).map((u) => ["A limit is broken", "Orders may only make the book smaller until it is not. See Risk.", "down", u]),
    book.account && !book.seen_at ? ["The account has not been asked yet", "The next step of a strategy asks it.", "wait"] : null,
    book.seen_at && sessionsSince(book.seen_at) > 1 ? [`The account was last asked ${ofDay(book.seen_at)}`, "What it holds may have changed since. The next step of a strategy asks it again.", "wait"] : null,
  ].filter(Boolean);
  const mode = { BACKTEST: "Backtest mode: nothing leaves this machine.", SHADOW: "Shadow mode: orders fill in a simulation, and nothing leaves this machine.", PAPER: "Paper mode: orders go to a practice account.", LIVE: "Live mode: orders move real money." }[risk.mode];
  return sheet(
    { title: lines.length ? "Needs you" : "Nothing needs you", label: "What needs a person" },
    h("div", { class: "in" }, lines.length ? h("ul", { class: "stack" }, lines.map(([what, then, cls]) => h("li", {}, h("b", { class: cls, text: what }), h("p", { class: "soft" }, then)))) : h("p", { class: "soft", text: mode })),
  );
}

function closest(use, desk) {
  const near = [...(use.usage || [])].sort((a, b) => b.value / b.limit - a.value / a.limit).slice(0, 3);
  if (!near.length) return null;
  return sheet({ title: "Closest limits", tools: h("a", { class: "link", href: "#risk", text: "All limits" }) }, h("div", { class: "in limits" }, near.map((u) => fromRule({ ...u, passed: u.value <= u.limit }))));
}

// ---------------------------------------------------------------- what is held
function held(book, market, desk) {
  if (!book.positions.length) {
    return sheet({ title: "Held", tools: h("a", { class: "link", href: "#markets", text: "Markets" }) }, h("p", { class: "empty", text: `Nothing. The book is all cash, ${money(book.cash)}.` }));
  }
  const known = new Map(market.symbols.map((s) => [s.symbol, s]));
  const list = table(
    [
      { label: "Symbol", value: (p) => [h("b", { text: p.symbol }), h("small", { text: `${p.quantity > 0 ? "Long" : "Short"} ${qty(Math.abs(p.quantity))}` })] },
      { label: "Last month", value: (p) => h("span", { class: "soft", style: { display: "block", width: "88px" } }, spark(known.get(p.symbol)?.closes || [])), slim: true },
      { label: "Price", value: (p) => [price(p.mark), moved(known.get(p.symbol), market.symbols)], num: true },
      { label: "Worth", value: (p) => [money(Math.abs(p.market_value)), h("small", { class: tone(p.unrealized_pnl), text: change(p.unrealized_pnl) })], num: true, sort: (p) => Math.abs(p.market_value) },
    ],
    { key: (p) => p.symbol, open: (p) => desk.go("markets", p.symbol), label: "What is held" },
  );
  list.add([...book.positions].sort((a, b) => Math.abs(b.market_value) - Math.abs(a.market_value)));
  return sheet({ title: "Held", say: `and ${money(book.cash)} in cash`, tools: h("a", { class: "link", href: "#risk", text: "How it is spread" }) }, list.el);
}

function latest(orders, desk) {
  if (!orders.proposals.length) return null;
  const list = table(
    [
      { label: "Order", value: (p) => [h("b", { text: `${capital(p.side)} ${size(p)} ${p.symbol}` }), h("small", { text: when(p.at) })] },
      { label: "Outcome", value: said, num: true, clip: true },
    ],
    { key: (p) => p.seq, open: (p) => openTicket(desk, p.seq, { closed: () => list.release() }), label: "The latest orders" },
  );
  list.add(orders.proposals.slice(0, 5));
  return sheet({ title: "Latest orders", tools: h("a", { class: "link", href: "#orders", text: "All orders" }) }, list.el);
}

// ---------------------------------------------------------------- the radar, the month
function radar(ideas, regime, desk) {
  const strong = ideas.signals.filter((s) => s.direction !== "neutral");
  const newest = [...new Map([...strong].reverse().map((s) => [s.symbol, s])).values()].sort((a, b) => b.conviction - a.conviction).slice(0, 5);
  const say = regime?.regime ? `US stocks look ${words(regime.regime)}` : null;
  if (!newest.length) return sheet({ title: "From the radar", say }, h("p", { class: "empty" }, "No idea with a view yet. The radar writes them down while it runs: ", command("quantradar radar run")));
  const list = table(ideaRow, { key: (s) => s.signal_id, open: (s) => openIdea(desk, s.signal_id, { closed: () => list.release() }), label: "The strongest ideas" });
  list.add(newest);
  return sheet({ title: "From the radar", say, tools: h("a", { class: "link", href: "#radar", text: "All ideas" }) }, list.el);
}

/** What was made on each day that the line has. */
export function gainsOf(curve) {
  const gains = new Map();
  curve.points.forEach((p, i) => gains.set(p.day, p.equity - (i ? curve.points[i - 1].equity : curve.start)));
  return gains;
}

function month(curve, journal, desk) {
  const last = curve.points.at(-1);
  if (!last) return null;
  const gains = gainsOf(curve);
  const at = last.day.slice(0, 7);
  const some = [...gains].filter(([d]) => d.startsWith(at));
  const sum = some.reduce((s, [, v]) => s + v, 0);
  const done = journal.episodes.filter((e) => e.return_pct !== null && e.closed_at);
  const won = done.filter((e) => e.pnl > 0).length / (done.length || 1);
  return sheet(
    { title: capital(monthOf(`${at}-02`)), say: h("span", { class: tone(sum), text: change(sum) }), tools: h("a", { class: "link", href: "#calendar", text: "Calendar" }) },
    h("div", { class: "in stack" }, monthOfDays(at, gains, Math.max(...some.map(([, v]) => Math.abs(v)), 1), { format: (v) => change(v, (x) => num(x, 0)) }), done.length ? h("p", { class: "soft", text: `${num(done.length, 0)} trades closed since the start, ${pct(won, 0)} of them with a gain.` }) : null),
  );
}

// ---------------------------------------------------------------- before anything happened
function firstSteps(market, desk) {
  const step = (title, text, typed) => h("li", {}, h("b", { text: title }), h("p", { class: "soft", text }), typed ? h("p", {}, command(typed)) : null);
  return sheet(
    { title: "First steps", say: "three, and it runs" },
    h("ol", { class: "in stack" },
      step("Add some symbols", "Their daily prices of the last ten years are fetched once and kept on this machine."),
      step("Test a strategy on them", "In the Lab. The end of the data stays hidden until you decide to look."),
      step("Let it trade in the simulation", "Every order goes through the risk engine, and shows up here.", "quantradar trade shadow --symbol AAPL --strategy momentum"),
    ),
    h("div", { class: "in chips" }, market.symbols.length ? null : button("Add symbols", () => addSymbols(desk), { cls: "main" }), h("a", { class: `btn ${market.symbols.length ? "main" : "plain"}`, href: "#lab", text: "Open the Lab" })),
  );
}
