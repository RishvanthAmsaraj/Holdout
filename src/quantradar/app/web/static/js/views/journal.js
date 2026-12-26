// Journal: every round trip with what was thought at the time.

import { get } from "../api.js";
import { fitted, swarm } from "../charts.js";
import { button, facts, h, heading, saveTable, sheet, table } from "../dom.js";
import { capital, change, day, fullDay, money, num, pct, price, qty, span, tone, words } from "../format.js";
import { icon } from "../icons.js";
import * as pane from "../pane.js";

const held = (e) => (new Date(e.closed_at || Date.now()) - new Date(e.opened_at)) / 1000;
const signed = (x, format) => h("span", { class: tone(x), text: change(x, format) });

const COLUMNS = [
  { label: "Trade", value: (e) => [h("b", { text: `${e.symbol} ${e.side}` }), h("small", { text: `${fullDay(e.opened_at)}, ${e.closed_at ? span(held(e)) : "still open"}` })], sort: (e) => e.opened_at },
  { label: "In", value: (e) => price(e.entry_price), num: true, slim: true },
  { label: "Out", value: (e) => price(e.exit_price), num: true, slim: true },
  { label: "Market then", value: (e) => capital(e.regime_entry || "not known"), slim: true, sort: (e) => e.regime_entry },
  { label: "Strategy", value: (e) => words(e.strategy_id), slim: true, sort: (e) => e.strategy_id },
  { label: "Return", value: (e) => (e.return_pct === null ? "open" : [signed(e.return_pct, pct), h("small", { class: tone(e.pnl), text: change(e.pnl, money) })]), num: true, sort: (e) => e.return_pct },
];

export async function render(root, desk) {
  desk.title("Trades", "Every round trip, with the reason it was made.");
  const page = await desk.guarded(() => get("journal", { limit: 500 }));
  if (!page || !desk.alive()) return null;
  const all = page.episodes;
  if (!all.length) {
    root.replaceChildren(sheet({ title: "No trades yet" }, h("p", { class: "empty", text: "A round trip is written down here when it opens, with the reason for it." })));
    return null;
  }
  const done = all.filter((e) => e.return_pct !== null && e.closed_at);
  const [won, lost] = [done.filter((e) => e.pnl > 0), done.filter((e) => e.pnl <= 0)];
  const sum = (xs, f) => xs.reduce((s, e) => s + f(e), 0);
  const byId = new Map(all.map((e) => [e.episode_id, e]));
  const dots = h("div");
  const open = async (e) => {
    for (const c of dots.querySelectorAll("circle")) c.classList.toggle("on", c.dataset.id === e.episode_id);
    const like = await get("journal/similar", { regime: e.regime_entry, direction: e.radar_direction, conviction: e.radar_conviction, limit: 100 }).catch(() => null);
    if (desk.alive()) pane.show(trade(e, like), { closed: () => (list.release(), dots.querySelector(".on")?.classList.remove("on")) });
  };
  const list = table(COLUMNS, { key: (e) => e.episode_id, open, label: "Trades" });
  list.add(all);
  const save = () => saveTable("trades", all.map(({ radar, ...e }) => e));
  root.replaceChildren(
    h("div", { class: "stack" },
      done.length > 1
        ? sheet({ title: "Closed trades", say: "each dot is one, at what it returned" }, fitted(dots, (width) => swarm(done.map((e) => ({ id: e.episode_id, value: e.return_pct, name: `${e.symbol} ${e.side}` })), { width, height: 210, format: (x) => change(x, (v) => pct(v, 1)), open: (id) => list.select(id) && byId.get(id) })),
            h("div", { class: "in" }, facts([
              ["Closed", num(done.length, 0)], ["With a gain", pct(won.length / done.length, 0)], ["Average gain", signed(sum(won, (e) => e.return_pct) / (won.length || 1), pct)], ["Average loss", signed(sum(lost, (e) => e.return_pct) / (lost.length || 1), pct)],
              ["Won for each dollar lost", lost.length ? num(sum(won, (e) => e.pnl) / -(sum(lost, (e) => e.pnl) || -1)) : "–"], ["Together", signed(sum(done, (e) => e.pnl), money)],
            ], "sum")))
        : null,
      h("div", { class: "grid" }, h("div", { class: "c6" }, groups("By symbol", done, (e) => e.symbol)), h("div", { class: "c6" }, groups("By kind of market", done, (e) => capital(e.regime_entry || "not known")))),
      sheet({ title: "All of them", tools: button("Save as a table", save, { cls: "plain small saves", mark: icon("save") }) }, list.el)),
  );
  return null;
}

function groups(title, trades, of) {
  const found = new Map();
  for (const e of trades) found.set(of(e), [...(found.get(of(e)) || []), e]);
  const rows = [...found].map(([name, es]) => ({ name, n: es.length, won: es.filter((e) => e.pnl > 0).length / es.length, sum: es.reduce((s, e) => s + e.pnl, 0) })).sort((a, b) => b.sum - a.sum);
  if (!rows.length) return null;
  const list = table([
    { label: title.replace("By ", "").replace(/^./, (x) => x.toUpperCase()), value: (r) => [h("b", { text: r.name }), h("small", { text: `${num(r.n, 0)} trades` })], sort: (r) => r.name },
    { label: "With a gain", value: (r) => pct(r.won, 0), num: true, sort: (r) => r.won },
    { label: "Together", value: (r) => signed(r.sum, money), num: true, sort: (r) => r.sum },
  ], { key: (r) => r.name, label: title });
  list.add(rows);
  return sheet({ title }, list.el);
}

function trade(e, like) {
  const over = e.closed_at !== null;
  return [
    h("h1", { text: `${capital(e.side)} ${e.symbol}` }),
    h("p", { class: `outcome ${tone(e.pnl)}`, text: over ? `${change(e.return_pct, pct)}, ${change(e.pnl)}` : "Still open" }),
    e.hypothesis ? h("p", { class: "say", text: e.hypothesis }) : null,
    heading("The trade", words(e.strategy_id)),
    facts([
      ["Opened", `${fullDay(e.opened_at)} at ${price(e.entry_price)}`],
      ["Closed", over ? `${fullDay(e.closed_at)} at ${price(e.exit_price)}` : "not yet"],
      ["Held", span(held(e))],
      ["Quantity", qty(e.quantity)],
      ["Fees", money(e.fees)],
      e.exit_reason ? ["Why it ended", words(e.exit_reason)] : null,
      ["Market when it opened", e.regime_entry || "not known"],
      over ? ["Market when it closed", e.regime_exit || "not known"] : null,
    ]),
    heading("What the radar said then"),
    e.radar?.length ? facts(e.radar.map((r) => [`${capital(String(r.direction).toLowerCase())}, ${day(r.as_of)}`, num(r.conviction, 2)])) : h("p", { class: "note", text: "Nothing." }),
    like && like.count
      ? [heading("Trades like it", num(like.count, 0)), facts([["With a gain", pct(like.win_rate, 0)], ["Average return", signed(like.mean_return_pct, pct)]]), h("p", { class: "note", text: "Alike in the kind of market and in what the radar said." })]
      : null,
  ];
}
