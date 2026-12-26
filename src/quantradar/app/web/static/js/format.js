// Numbers, dates and the desk's words. A minus is a real minus sign, and a figure keeps its width in a column.

import { holiday } from "./exchange.js";

const DASH = "–";
const minus = (s) => (/^-[^1-9]*$/.test(s) ? s.replace("-", "") : s.replace("-", "−")); // nothing is less than nothing
const known = (x) => x !== null && x !== undefined && !Number.isNaN(x);

export const num = (x, digits = 2) =>
  known(x) ? minus(new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits }).format(x)) : DASH;

/** A quantity: as many decimals as it needs, four at most. */
export const qty = (x) => (known(x) ? minus(new Intl.NumberFormat("en-US", { maximumFractionDigits: 4 }).format(x)) : DASH);

/** A price: two decimals, more below one. */
export const price = (x) => (known(x) ? num(x, Math.abs(x) >= 1 ? 2 : 4) : DASH);

export const money = (x) =>
  known(x) ? minus(new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(x)) : DASH;

/** Money as [the dollars, the cents], for a figure that is set large. */
export const largeMoney = (x) => {
  if (!known(x)) return [DASH, ""];
  const text = money(x);
  return [text.slice(0, -3), text.slice(-3)];
};

/** Whole dollars, for an axis. */
export const dollars = (x) => (known(x) ? minus(`${x < 0 ? "-" : ""}$${num(Math.abs(x), 0)}`) : DASH);

/** With its sign, for gains and losses. */
export const change = (x, format = money) => {
  if (!known(x)) return DASH;
  const text = format(x);
  return x > 0 && /[1-9]/.test(text) ? `+${text}` : text;
};

export const pct = (x, digits = 2) => (known(x) ? `${num(x * 100, digits)}%` : DASH);

/** A percentage without needless zeros: 2%, 0.75%, 0.0002%. */
export const share = (x) =>
  known(x) ? `${minus(new Intl.NumberFormat("en-US", { maximumSignificantDigits: 3 }).format(x * 100))}%` : DASH;

const date = (iso) => {
  const d = new Date(iso);
  return iso && !Number.isNaN(d.getTime()) ? d : null;
};
const PLAIN = /^\d{4}-\d\d-\d\d$/; // a day without a time is that day everywhere, not midnight in Greenwich
const written = (options) => {
  const [here, plain] = [new Intl.DateTimeFormat("en-US", options), new Intl.DateTimeFormat("en-US", { ...options, timeZone: "UTC" })];
  return (iso) => (date(iso) ? (PLAIN.test(iso) ? plain : here).format(date(iso)) : DASH);
};
const HM = { hour: "2-digit", minute: "2-digit", hourCycle: "h23" };
export const day = written({ month: "short", day: "numeric" });
export const fullDay = written({ month: "short", day: "numeric", year: "numeric" });
export const monthOf = written({ month: "long", year: "numeric", timeZone: "UTC" });
export const clock = written({ ...HM, second: "2-digit" });
export const hourMinute = written(HM);
export const when = (iso) => (date(iso) ? `${day(iso)}, ${hourMinute(iso)}` : DASH);

const DAY = { year: "numeric", month: "2-digit", day: "2-digit" };
const [NEW_YORK, UTC] = ["America/New_York", "UTC"].map((timeZone) => new Intl.DateTimeFormat("en-CA", { ...DAY, timeZone }));
/** The day a price is of: New York's, or UTC's for a coin. A daily bar ends as the next day begins, so a moment less. */
export const priceDay = (at, coin = false) => (date(at) ? (coin ? UTC : NEW_YORK).format(new Date(date(at).getTime() - 1000)) : null);

/** When that was: "today", or "on Dec 4". */
export const ofDay = (at, coin = false) => {
  const [then, now] = [priceDay(at, coin), priceDay(new Date().toISOString(), coin)];
  return then === null ? "" : then === now ? "today" : `on ${then.slice(0, 4) === now.slice(0, 4) ? day(then) : fullDay(then)}`;
};

/** How many sessions began since: 0 today, 1 for the last one before it. */
export const sessionsSince = (at) => {
  const [then, now] = [priceDay(at), priceDay(new Date().toISOString())].map((d) => Date.parse(d));
  let n = 0;
  for (let t = then + 86400000; t <= now; t += 86400000) n += [0, 6].includes(new Date(t).getUTCDay()) || holiday(new Date(t).toISOString().slice(0, 10)) ? 0 : 1;
  return n;
};

/** Days from one plain date to another, both counted. */
export const daysOf = (from, to) => Math.round((Date.parse(to) - Date.parse(from)) / 86400000) + 1;

/** How long ago, or for how long, in one unit. */
export function span(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  if (s < 129600) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}

export const tone = (x) => (x > 0 ? "up" : x < 0 ? "down" : "");
export const capital = (s) => (s ? s[0].toUpperCase() + s.slice(1) : "");
export const words = (s) => String(s || "").replaceAll("_", " ");
