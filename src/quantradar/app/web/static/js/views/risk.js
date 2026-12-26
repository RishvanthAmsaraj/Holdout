// Risk: how much of each limit the book uses now, every rule an order has to meet, and the switch that stops it all.

import { ApiError, get, post } from "../api.js";
import { pairs } from "../charts.js";
import { command, facts, h, sheet } from "../dom.js";
import { capital, fullDay, money, num, pct, price, qty, share, span, when } from "../format.js";
import { fromRule } from "../limits.js";

const count = (x) => num(x, 0);
const ofEquity = (x) => `${share(x)} of equity`;
const list = (none) => (x) => (x === null ? none : x.join(", ") || none);

// Every setting in words, in groups. One that is missing here is shown under its own name (tests/app/test_dashboard_static.py).
export const GROUPS = [
  ["An order", {
    max_order_notional_pct: ["Largest order", ofEquity],
    market_order_max_notional_pct: ["Largest market order", ofEquity],
    max_adv_participation: ["Share of a day's volume, before a person is asked", share],
    collar_bps: ["Furthest a price may be from the market", (x) => share(x / 10000)],
    collar_atr_mult: ["Or this many average daily ranges, if that is wider", (x) => num(x, 1)],
    quote_max_age_s: ["Oldest price it may rest on", span],
    allow_shorting: ["Short selling", (x) => (x ? "allowed" : "not allowed")],
  }],
  ["The book", {
    max_position_weight: ["Largest position", ofEquity],
    max_gross_exposure: ["Longs plus shorts", ofEquity],
    max_net_exposure: ["Longs minus shorts", ofEquity],
    max_sector_weight: ["Largest sector", ofEquity],
    max_crypto_weight: ["All crypto", ofEquity],
    max_open_positions: ["Open positions, before a person is asked", count],
    mark_max_age_s: ["Oldest price a position may be valued at", span],
  }],
  ["Losses", {
    daily_loss_limit_pct: ["Loss in a day, then orders may only reduce", share],
    rolling_drawdown_pct: ["Fall from the peak, then everything halts", share],
  }],
  ["Whoever sends orders", {
    strategy_orders_per_min: ["Orders a minute from a strategy", count],
    agent_orders_per_min: ["Orders a minute from an agent", count],
    agent_orders_per_day: ["Orders a day from an agent", count],
    reject_lockout_after: ["Refusals in a row that lock it out", count],
    reject_lockout_s: ["For how long", span],
    duplicate_window_s: ["The same order again is refused for", span],
  }],
  ["Symbols", {
    symbol_allowlist: ["Only these", list("any symbol")],
    symbol_denylist: ["Never these", list("none")],
    sectors: ["Sectors set by hand", (x) => Object.entries(x).map(([k, v]) => `${k} ${v}`).join(", ") || "none"],
  }],
];

export async function render(root, desk) {
  desk.title("Risk", "How much room is left, and what could go wrong.");
  const told = desk.take("told"); // what the server said when a halt could not do everything
  const draw = async () => {
    const [r, u, x] = await Promise.all([desk.guarded(() => get("risk")), desk.guarded(() => get("risk/usage")), desk.guarded(() => get("risk/exposure"))]);
    if (!r || !u || !x || !desk.alive()) return;
    const none = u.usage ? "The book is worth nothing, so no share of it can be worked out." : "The account has not been asked yet, so what it is worth is not known here. The next step of a strategy asks it.";
    root.replaceChildren(
      h("div", { class: "stack" },
        h("div", { class: "grid" }, h("div", { class: "c5 stack" }, stateOf(r, told), waiting(r)), h("div", { class: "c7 stack" },
          sheet({ title: "Limits in use", say: u.seen_at ? `the line is the limit; the account as asked ${when(u.seen_at)}` : "the line is the limit" }, u.usage?.length ? h("div", { class: "in limits wide" }, u.usage.map((l) => fromRule({ ...l, passed: l.value <= l.limit }))) : h("p", { class: "empty", text: none })))),
        x.positions.length ? h("div", { class: "grid" }, h("div", { class: "c6 stack" }, spread(x)), h("div", { class: "c6 stack" }, together(x), badDays(x))) : null,
        sheet({ title: "What every order has to meet", say: "set in your configuration, checked before anything is sent" }, h("div", { class: "in" }, rules(r.limits)))),
    );
  };
  await draw();
  return draw;
}

// ---------------------------------------------------------------- the state
function stateOf(r, told) {
  const k = r.kill_switch || {};
  const last = r.last_order;
  const mode = { BACKTEST: "Backtest: nothing leaves this machine.", SHADOW: "Shadow: orders fill in a simulation, nothing leaves this machine.", PAPER: "Paper: orders go to a broker's practice account.", LIVE: "Live: orders move real money." }[r.mode];
  return h("section", { class: "sheet", "aria-label": "Is trading on" }, h("header", {}, h("h2", { class: k.engaged ? "down" : null, text: k.engaged ? "Trading is halted" : "Trading is on" })), h("div", { class: "in stack" },
    h("p", { text: mode || r.mode }),
    k.engaged ? facts([["By", k.actor || "–"], ["Why", k.reason || "–"], ["Since", when(k.ts || k.since)]]) : null,
    h("p", { class: "soft" }, k.engaged ? ["No order goes out. Start again from a terminal: ", command("quantradar kill-switch clear")] : "Halt it from any page, with the button at the top. Open orders are cancelled at once."),
    last ? facts([["Last order sent", `${capital(last.side)} ${qty(last.quantity)} ${last.symbol}, ${when(last.sent_at)}`]]) : null,
    k.engaged ? whatIsLeft(r.halt, told) : null));
}

function waiting(r) {
  const [asked, open] = [r.pending_approvals || [], r.open_orders || []];
  return sheet({ title: "Waiting for a person", say: asked.length ? num(asked.length, 0) : "nothing" }, h("div", { class: "in stack" },
    asked.length
      ? asked.map((a) => h("div", { class: "outside" },
          h("p", {}, h("b", { text: orderText(a.order || {}) })),
          h("p", { class: "soft", text: (a.tripped || []).join("; ") }),
          h("p", { text: `${a.worst_case_loss === null ? "" : `Could lose ${money(Number(a.worst_case_loss))}. `}Until ${when(a.expires_at)}.` })))
      : h("p", { class: "soft" }, "Orders that trip a soft limit, or that an agent asks for, wait here. You answer them in a terminal: ", command("quantradar approvals list")),
    open.length ? [h("h3", { text: `Working at a broker: ${num(open.length, 0)}` }), facts(open.map((o) => [`${capital(o.side)} ${qty(Number(o.quantity))} ${o.symbol}`, o.broker]))] : null));
}

// ---------------------------------------------------------------- how it is spread, and what that has meant
function spread(x) {
  const swings = x.history?.share_of_swings;
  const bar = (p) => h("li", {}, h("b", { text: p.symbol }), h("span", { class: "track" },
    h("i", { class: p.weight < 0 ? "short" : null, style: { width: `${(Math.abs(p.weight) / biggest) * 100}%` } }),
    swings?.[p.symbol] ? h("i", { class: "swing", style: { width: `${Math.max(0, swings[p.symbol] / swung) * 100}%` } }) : null), h("span", { class: "num", text: pct(p.weight, 1) }));
  const biggest = Math.max(...x.positions.map((p) => Math.abs(p.weight)), 0.001);
  const swung = Math.max(...Object.values(swings || {}), 0.001);
  const long = x.positions.filter((p) => p.weight > 0).reduce((s, p) => s + p.weight, 0);
  const short = x.positions.filter((p) => p.weight < 0).reduce((s, p) => s - p.weight, 0);
  const sectors = new Map();
  for (const p of x.positions) if (p.sector) sectors.set(p.sector, (sectors.get(p.sector) || 0) + Math.abs(p.weight));
  return sheet({ title: "How it is spread", say: "shares of equity" }, h("div", { class: "in stack" },
    facts([["Long", pct(long, 1)], ["Short", pct(short, 1)], ["Cash", pct(x.cash, 1)]], "sum"),
    h("ul", { class: "split" }, x.positions.map(bar)),
    h("p", { class: "soft", text: `A hollow bar is a short.${swings ? " The thin line is how much of the book's swings it makes." : ""}` }),
    sectors.size ? facts([...sectors].sort((a, b) => b[1] - a[1]).map(([s, w]) => [capital(s), pct(w, 1)])) : null));
}

function badDays(x) {
  const past = x.history;
  if (!past) return sheet({ title: "What could go wrong" }, h("p", { class: "empty", text: "Not enough stored prices of what is held to say how it would have moved." }));
  const cost = (share_) => `${money(share_ * x.equity)}, ${pct(share_)}`;
  const read = h("output");
  const fall = h("input", { type: "range", min: 1, max: 40, step: 1, value: 10, "aria-label": "If everything falls by" });
  const net = x.positions.reduce((s, p) => s + p.weight, 0);
  const said = h("p", {});
  const move = () => {
    fall.style.setProperty("--at", `${((fall.value - 1) / 39) * 100}%`);
    read.textContent = pct(Number(fall.value) / 100, 0);
    const change_ = (-net * Number(fall.value)) / 100;
    said.replaceChildren(change_ < 0 ? "The book would lose " : "The book would make ", h("b", { class: change_ < 0 ? "down" : "up", text: money(Math.abs(change_) * x.equity) }), ` (${pct(Math.abs(change_))}).`);
  };
  fall.addEventListener("input", move);
  move();
  return sheet({ title: "What could go wrong", say: `today's book over the last ${num(past.days, 0)} days` }, h("div", { class: "in stack" },
    facts([["A bad day, one in twenty", cost(past.var_95)], ["The average of those", cost(past.expected_shortfall)], ["Swings a year", pct(past.swings_a_year, 1)]]),
    past.worst_days.length ? [h("h3", { class: "soft", text: "The worst days it would have had" }), facts(past.worst_days.map((d) => [fullDay(d.day), h("span", { class: "down", text: cost(d.loss) })]))] : null,
    h("div", { class: "field" }, h("span", {}, "If everything falls by", read), fall, said),
    past.without.length ? h("p", { class: "soft", text: `Without ${past.without.join(", ")}: too few stored prices.` }) : null));
}

function together(x) {
  const t = x.history?.together;
  if (!t || t.symbols.length < 2) return null;
  return sheet({ title: "What moves together", say: "from -1 to 1" }, h("div", { class: "in stack" }, h("div", { class: "scroller" }, pairs(t, (v) => num(v, 2))), h("p", { class: "soft", text: "Near 1, two positions are one bet. Near 0, they have nothing to do with each other." })));
}

function rules(limits) {
  const named = new Set(GROUPS.flatMap(([, rows]) => Object.keys(rows)));
  const rest = Object.fromEntries(Object.keys(limits).filter((k) => !named.has(k)).map((k) => [k, [k, (x) => JSON.stringify(x)]]));
  return h(
    "div",
    { class: "rules" },
    [...GROUPS, ["Others", rest]]
      .map(([name, rows]) => [name, Object.entries(rows).filter(([k]) => k in limits)])
      .filter(([, rows]) => rows.length)
      .map(([name, rows]) => h("section", {}, h("h3", { text: name }), h("dl", {}, rows.map(([k, [label, format]]) => [h("dt", { text: label, title: k }), h("dd", { text: format(limits[k]) })])))),
  );
}

/** What a halt could not do, until it is settled or trading is on again. */
function whatIsLeft(halt, told) {
  if (!halt && !told) return null;
  const left = halt?.left || [];
  const orders = halt?.cancelled ? `${num(halt.cancelled, 0)} open ${halt.cancelled === 1 ? "order was" : "orders were"} cancelled` : "No open order was cancelled";
  const done = halt ? `${orders}${halt.flattened ? ", and every position was closed" : ""}${halt.settled ? `; ${num(halt.settled, 0)} more settled since` : ""}.` : "";
  return [
    h("h3", {}, h("b", { text: left.length || told ? "The halt did not do everything" : "The halt did all of it" })),
    done ? h("p", { text: done }) : null,
    left.length ? h("ul", {}, left.map((x) => h("li", { class: "down", text: x }))) : told ? h("p", { class: "down", text: told }) : null,
  ];
}

const orderText = (o) => `${capital(o.side)} ${qty(Number(o.quantity))} ${o.symbol}${o.limit_price ? ` at ${price(Number(o.limit_price))}` : ""}`;

/**
 * The dialog behind "Halt trading". It stays until the server has said that trading is halted: nothing here may look done
 * that is not. `done(told)` after the halt; `told`: what it could not do, if anything.
 */
export function initHalt({ guarded, done }) {
  const [dialog, reason, state] = ["halt-dialog", "halt-reason", "halt-state"].map((id) => document.getElementById(id));
  const [sure, not] = [dialog.querySelector("button[value=halt]"), dialog.querySelector("[data-close]")];
  const busy = (yes) => ([sure.disabled, not.disabled, sure.textContent] = [yes, yes, yes ? "Halting" : "Halt trading"]);
  dialog.addEventListener("cancel", (e) => not.disabled && e.preventDefault());
  document.getElementById("halt-btn").addEventListener("click", () => {
    if (document.documentElement.classList.contains("halted")) return;
    state.replaceChildren();
    dialog.showModal();
  });
  dialog.querySelector("form").addEventListener("submit", async (e) => {
    if (e.submitter !== sure) return;
    e.preventDefault();
    busy(true);
    let [halted, told] = [false, null];
    const refused = (text) => (state.replaceChildren(h("p", { class: "down", text }), h("p", { class: "soft", text: "Halt in a terminal:" }), command('quantradar kill-switch engage --reason "halted by hand"')), dialog.open || dialog.showModal());
    const slow = window.setTimeout(() => (refused("The server has not answered yet."), (not.disabled = false)), 5000);
    try {
      await post("kill-switch/engage", { reason: reason.value.trim(), actor: "dashboard" }, { "X-Holdout-Action": "engage-kill-switch" }, { first: true });
      halted = true;
    } catch (err) {
      const now = err instanceof ApiError && err.status === 500 ? await get("risk").catch(() => null) : null;
      if (now?.kill_switch?.engaged) [halted, told] = [true, err.message]; // it is halted, and not everything was done
      else if (err instanceof ApiError && err.status === 401) guarded(() => Promise.reject(err));
      else refused(err instanceof ApiError ? `Not halted. The server says: ${err.message}` : "Not halted: the server does not answer.");
    }
    window.clearTimeout(slow);
    busy(false);
    if (!halted) return;
    dialog.close();
    reason.value = "";
    done(told);
  });
}
