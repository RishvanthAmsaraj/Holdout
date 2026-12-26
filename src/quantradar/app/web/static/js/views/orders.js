// Orders: every one that was proposed, sent or not, and the rehearsal of one: what the risk engine would say of it.

import { ApiError, get, post } from "../api.js";
import { button, facts, h, heading, picks, saveTable, sheet, table } from "../dom.js";
import { capital, money, num, pct, price, qty, when, words } from "../format.js";
import { icon } from "../icons.js";
import { broken, moved, RULES } from "../limits.js";
import * as pane from "../pane.js";
import { openTicket, outcome, said, size } from "./ticket.js";

const PAGE = 60;
const KINDS = [["all", "All"], ["refused", "Refused"], ["waiting", "Needed a person"]];
const DECISION = { refused: "REJECT", waiting: "REQUIRE_CONFIRMATION" };
let kind = "all";

const by = (p) => capital(words(p.strategy || p.origin));
const COLUMNS = [
  { label: "Order", value: (p) => [h("b", { text: `${capital(p.side)} ${size(p)} ${p.symbol}` }), h("small", { class: "phone", text: when(p.at) })], sort: (p) => p.symbol },
  { label: "Proposed", value: (p) => when(p.at), slim: true, sort: (p) => p.at },
  { label: "Strategy", value: by, slim: true, sort: by },
  { label: "Outcome", value: said, num: true, clip: true, sort: (p) => outcome(p)[0] },
];

export async function render(root, desk) {
  const symbol = desk.arg;
  desk.title(symbol ? `Orders in ${symbol}` : "Orders", "Every one that was proposed, sent or not.", symbol ? { back: () => desk.go("orders") } : {});
  const place = h("div");
  const more = h("button", { class: "more", type: "button", text: "Show older orders", hidden: true });
  let [list, rows, next] = [null, [], null];
  const query = (before) => ({ symbol, decision: DECISION[kind], limit: PAGE, before });

  const load = async () => {
    const page = await desk.guarded(() => get("proposals", query()));
    if (!page || !desk.alive()) return;
    list = table(COLUMNS, { key: (p) => p.seq, open: (p) => openTicket(desk, p.seq, { closed: () => list.release() }), label: "Orders" });
    list.add((rows = page.proposals));
    next = page.next;
    more.hidden = !next;
    const none = { all: "Nothing has been proposed yet. Orders appear here as strategies propose them.", refused: "The risk engine has refused nothing here.", waiting: "Nothing has needed a person here." }[kind];
    place.replaceChildren(rows.length ? list.el : h("p", { class: "empty", text: none }));
  };
  more.addEventListener("click", async () => {
    const older = await desk.guarded(() => get("proposals", query(next)));
    if (!older) return;
    list.add(older.proposals);
    rows = [...rows, ...older.proposals];
    next = older.next;
    more.hidden = !next;
  });
  const save = () => saveTable(`orders${symbol ? `-${symbol}` : ""}`, rows.map((p) => ({ proposed: p.at, side: p.side, quantity: p.quantity, symbol: p.symbol, strategy: p.strategy, decision: p.decision, outcome: outcome(p)[0], price: p.order?.price })));
  root.replaceChildren(
    sheet(
      { label: "Orders", tools: [button("Save as a table", save, { cls: "plain small saves", mark: icon("save") }), button("Rehearse an order", () => rehearsal(desk, { symbol }), { cls: "main small" })], title: symbol ? null : "All symbols" },
      h("div", { class: "in" }, picks(KINDS, kind, (k) => ((kind = k), load()), "Which orders")),
      place,
      more,
    ),
  );
  await load();
  const asked = desk.take("rehearse");
  if (asked && desk.alive()) rehearsal(desk, asked);

  return async () => {
    const page = await get("proposals", query());
    if (!desk.alive() || !list) return;
    for (const tr of list.add(page.proposals, { first: true })) tr.classList.add("fresh");
  };
}

// ---------------------------------------------------------------- the rehearsal
async function rehearsal(desk, { symbol = "" } = {}) {
  const market = await desk.guarded(() => get("market/symbols"));
  if (!market || !desk.alive()) return;
  const names = market.symbols.filter((s) => s.last !== null).map((s) => s.symbol);
  const what = h("select", {}, names.map((n) => h("option", { value: n, text: n, selected: n === symbol })));
  let side = "buy";
  const amount = h("input", { type: "range", min: 0.25, max: 25, step: 0.25, value: 2 });
  const read = h("output");
  const limit = h("input", { type: "number", min: 0, step: "any", inputmode: "decimal", placeholder: "At the market" });
  const answer = h("div", { "aria-live": "polite" });
  const show = () => {
    amount.style.setProperty("--at", `${((amount.value - amount.min) / (amount.max - amount.min)) * 100}%`);
    read.textContent = `${num(Number(amount.value), 2)}% of equity`;
  };
  let asked = 0;
  const ask = async () => {
    const mine = ++asked;
    try {
      const said_ = await post("risk/rehearse", { symbol: what.value, side, share: Number(amount.value) / 100, limit_price: limit.value ? Number(limit.value) : null }, { "X-Holdout-Action": "rehearse" });
      if (mine === asked) answer.replaceChildren(...verdict(said_).flat(Infinity).filter(Boolean));
    } catch (err) {
      if (mine === asked) answer.replaceChildren(h("p", { class: "say soft", text: err instanceof ApiError ? capital(err.message) : "The server cannot be reached." }));
    }
  };
  amount.addEventListener("input", show);
  for (const el of [what, amount, limit]) el.addEventListener("change", ask);
  show();
  pane.show([
    h("h1", { text: "Rehearse an order" }),
    h("p", { class: "say soft", text: "What the risk engine would say of it now, if a strategy asked that it has not locked out. Nothing is sent or kept, and no limit counts the question." }),
    h("div", { class: "fields", style: { "margin-top": "20px" } },
      picks([["buy", "Buy"], ["sell", "Sell"]], side, (s) => ((side = s), ask()), "Side"),
      h("label", {}, h("span", { text: "Symbol" }), what),
      h("label", {}, h("span", {}, "How much", read), amount),
      h("label", {}, h("span", { text: "Limit price" }), limit)),
    answer,
  ]);
  if (names.length) await ask();
  else answer.replaceChildren(h("p", { class: "say soft", text: "Nothing has a price yet." }));
}

function verdict(r) {
  const failed = r.rules.filter((x) => !x.passed);
  const clock = new Set(["session", "fresh_quote", "fresh_marks"]);
  const now = failed.filter((x) => clock.has(x.rule));
  const lasting = failed.filter((x) => !clock.has(x.rule));
  const head = r.halted ? ["Trading is halted: nothing goes out", "down"] : !failed.length ? ["It would go out", "up"] : lasting.some((x) => x.hard) ? ["It would be refused", "down"] : lasting.length ? ["It would wait for a person", "wait"] : ["Not now, but its size is fine", "wait"];
  const line = (x) => h("li", { class: x.hard ? "down" : "wait", text: capital(x.value === null && x.message ? x.message : broken(x.rule)) });
  const taken = r.room.filter((x) => RULES[x.rule]?.[2] && (Math.abs(x.after - x.before) > 1e-9 || x.after > x.limit));
  return [
    heading("The answer"),
    h("p", { class: `outcome ${head[1]}`, text: head[0] }),
    failed.length ? h("ul", { class: "say" }, lasting.map(line), now.map(line)) : null,
    r.order ? [heading("The order"), facts([["Quantity", `${qty(r.order.quantity)} ${r.order.symbol}`], ["At about", price(r.order.price)], ["Worth", `${money(r.order.worth)}, ${pct(r.order.share)}`], r.could_lose ? ["Could lose in a bad day", money(r.could_lose.amount)] : null])] : null,
    r.could_lose ? h("p", { class: "note", text: `The loss is ${r.could_lose.how}.` }) : null,
    taken.length ? [heading("Room it would take", "the line is the limit"), h("div", { class: "limits" }, taken.map(moved))] : null,
  ];
}
