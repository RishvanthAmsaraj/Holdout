// Calendar: what each day and each month brought.

import { get } from "../api.js";
import { monthly, monthOfDays, months } from "../charts.js";
import { facts, h, heading, sheet } from "../dom.js";
import { capital, change, fullDay, money, monthOf, num, pct, price, qty, tone } from "../format.js";
import * as pane from "../pane.js";
import { gainsOf } from "./home.js";

export async function render(root, desk) {
  desk.title("Calendar", "What each day brought.");
  const [curve, journal] = await Promise.all([desk.guarded(() => get("portfolio/equity")), desk.guarded(() => get("journal", { limit: 500 }))]);
  if (!curve || !journal || !desk.alive()) return null;
  if (!curve.points.length) {
    root.replaceChildren(sheet({ title: "No days yet" }, h("p", { class: "empty", text: "A day stands here once an order was filled on it, or the account was asked." })));
    return null;
  }
  const gains = gainsOf(curve);
  const each = [...gains];
  const most = [...gains.values()].map(Math.abs).sort((a, b) => a - b)[Math.floor(gains.size * 0.95)] || 1; // one wild day does not pale the rest
  const [best, worst] = [each.reduce((a, b) => (b[1] > a[1] ? b : a)), each.reduce((a, b) => (b[1] < a[1] ? b : a))];
  const up = each.filter(([, v]) => v > 0).length;
  const open = (day) => {
    const ended = journal.episodes.filter((e) => e.closed_at?.slice(0, 10) === day);
    const began = journal.episodes.filter((e) => e.opened_at.slice(0, 10) === day);
    const line = (e, x) => [`${capital(e.side)} ${qty(e.quantity)} ${e.symbol}`, x];
    pane.show([
      h("h1", { text: fullDay(day) }),
      h("p", { class: `outcome ${tone(gains.get(day))}`, text: change(gains.get(day)) }),
      ended.length ? [heading("Closed", num(ended.length, 0)), facts(ended.map((e) => line(e, h("span", { class: tone(e.pnl), text: change(e.pnl) }))))] : null,
      began.length ? [heading("Opened", num(began.length, 0)), facts(began.map((e) => line(e, `at ${price(e.entry_price)}`)))] : null,
      ended.length || began.length ? null : h("p", { class: "say soft", text: "No trade opened or closed. The prices of what was held moved." }),
    ]);
  };
  const byMonth = [...new Set(each.map(([d]) => d.slice(0, 7)))].reverse();
  root.replaceChildren(h("div", { class: "stack" },
    sheet({ title: "Month by month" }, h("div", { class: "in stack" }, months(monthly(curve.points.map((p) => p.day), curve.points.map((p) => p.equity / curve.start)), (x) => pct(x, 1)),
      facts([["Days with a gain", pct(up / each.length, 0)], ["Best day", h("span", { class: "up", text: change(best[1]) })], ["Worst day", h("span", { class: tone(worst[1]), text: change(worst[1]) })]], "sum"))),
    sheet({ title: "Day by day", say: "choose a day to see its trades" }, h("div", { class: "in calendar" }, byMonth.map((m) => {
      const sum = each.filter(([d]) => d.startsWith(m)).reduce((s, [, v]) => s + v, 0);
      return h("section", { class: "month" }, h("h3", {}, monthOf(`${m}-02`), h("span", { class: tone(sum), text: change(sum, (x) => money(x)) })), monthOfDays(m, gains, most, { format: (v) => change(v, (x) => num(x, 0)), open }));
    }))),
  ));
  return null;
}
