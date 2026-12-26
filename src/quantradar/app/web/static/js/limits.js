// The risk engine's rules in words, and the desk's one picture: every value measured against the same line. Left of the
// line is allowed, past it is not, whatever the unit.

import { h } from "./dom.js";
import { num, share, span } from "./format.js";

const count = (x) => num(x, 0);
const abs = (format) => (x) => format(Math.abs(x));

// rule: [what it asks or limits, what is said when it is broken, how its number is written]. A rule without the last is a
// question with a yes or a no.
export const RULES = {
  mode: ["Made for the mode this desk is in", "made for another mode"],
  equity: ["The book is worth something", "the book is worth nothing"],
  symbol: ["The symbol names one market", "not a name of one market"],
  symbol_lists: ["The symbol may be traded", "symbol not allowed"],
  session: ["Its market is open", "market closed"],
  fresh_portfolio: ["The positions are up to date", "positions out of date"],
  nothing_on_its_way: ["No other order in it is on its way", "another order in it was on its way"],
  fresh_marks: ["Every position has a recent price", "a position has no recent price"],
  fresh_quote: ["Age of the price", "price too old", span],
  sizing: ["Its size could be worked out", "size could not be worked out"],
  as_shown: ["It is the order that was shown", "not the order that was shown"],
  agent_origin: ["No agent asked for it", "an agent asked, a person decides"],
  confirm_required: ["No person has to confirm it", "a person has to confirm"],
  lockout: ["The sender is not locked out", "sender locked out"],
  rate_per_min: ["Orders in a minute", "too many orders in a minute", count],
  rate_per_day: ["Orders in a day", "too many orders in a day", count],
  duplicate: ["Not the same order again", "same order again"],
  shorting: ["It opens no forbidden short", "short selling not allowed"],
  limit: ["Limit price near the market", "limit price too far from the market"],
  stop: ["Stop price near the market", "stop price too far from the market"],
  max_order_notional: ["Size of the order", "order too large", share],
  market_order_notional: ["Size as a market order", "too large for a market order", share],
  participation: ["Share of a day's volume", "too large for the day's volume", share],
  max_position_weight: ["Largest position", "position too large", share],
  max_gross_exposure: ["Longs plus shorts", "too much exposure", share],
  max_net_exposure: ["Longs minus shorts", "too much on one side", abs(share)],
  sector_cap: ["Largest sector", "too much in one sector", share],
  crypto_cap: ["All crypto", "too much crypto", share],
  max_open_positions: ["Open positions", "too many positions", count],
  daily_loss: ["Loss today", "daily loss limit reached", (x) => share(Math.max(0, x))], // below zero it is a gain
  drawdown_breaker: ["Fall from the peak", "fell too far from the peak", share],
};

const spelled = (rule) => rule.replaceAll("_", " ");
export const ruleName = (rule) => (RULES[rule] || [spelled(rule)])[0];
export const broken = (rule) => (RULES[rule] || [0, `${spelled(rule)} not met`])[1];

/** Is this rule one that measures something against a limit above zero? */
export const measured = (r) => Boolean(RULES[r.rule]?.[2]) && r.value !== null && r.limit !== null && r.limit > 0;

const AT = 78; // where the line stands, in percent of the width (the same as --line-at)
const wide = (ratio) => `${Math.min(100, ratio * AT)}%`;

/**
 * One value against its limit. `least`: the limit is what it has to reach, not what it may not pass. `over` marks it as
 * broken (given, not worked out here: the risk engine decides).
 */
export function limit({ name, value, limit: most, text, over = false, least = false }) {
  const ratio = Math.abs(value) / most;
  const cls = over ? " over" : !least && ratio >= 0.8 ? " near" : "";
  return h("div", { class: `limit${cls}` }, h("p", {}, name, h("span", { class: "value", text })), h("div", { class: "track", "aria-hidden": "true" }, h("i", { style: { width: wide(ratio) } })));
}

export function fromRule(r) {
  const format = RULES[r.rule]?.[2] || ((x) => num(x, 4));
  const value = r.rule === "daily_loss" ? Math.max(0, r.value) : r.value;
  return limit({ name: ruleName(r.rule), value, limit: r.limit, text: `${format(r.value)} of ${format(r.limit)}`, over: r.passed === false });
}

/** A limit before and after something: { rule, before, after, limit }. */
export function moved({ rule, before, after, limit: most }) {
  const format = RULES[rule]?.[2] || ((x) => num(x, 4));
  return h("div", { class: `limit${after > most ? " over" : ""}` },
    h("p", {}, ruleName(rule), h("span", { class: "value", text: `${format(before)} to ${format(after)}, of ${format(most)}` })),
    h("div", { class: "track", "aria-hidden": "true" }, h("i", { class: "then", style: { width: wide(Math.abs(after) / most) } }), h("i", { style: { width: wide(Math.min(Math.abs(before), Math.abs(after)) / most) } })));
}
