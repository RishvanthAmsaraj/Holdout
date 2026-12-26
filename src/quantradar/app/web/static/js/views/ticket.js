// One order, from the proposal to what became of it: how it is said in a list, and its whole path in the pane.

import { get } from "../api.js";
import { button, h, heading } from "../dom.js";
import { capital, clock, fullDay, num, price, qty, share, when, words } from "../format.js";
import { broken, fromRule, measured, ruleName } from "../limits.js";
import * as pane from "../pane.js";

const STATUS = {
  NEW: "About to be sent", SUBMITTED: "Sent, not yet confirmed", ACCEPTED: "Working", PARTIALLY_FILLED: "Partly filled",
  FILLED: "Filled", CANCELED: "Cancelled", REJECTED: "Not accepted", EXPIRED: "Expired",
};

/** What became of a proposal: [words, tone]. */
export function outcome(p) {
  const o = p.order;
  if (o) {
    if (o.status === "FILLED") return [`Filled at ${price(o.price)}`, ""];
    if (o.status === "PARTIALLY_FILLED") return [`${qty(o.filled)} of ${qty(o.quantity)} filled`, "wait"];
    return [STATUS[o.status] || o.status, o.status === "REJECTED" ? "down" : ["CANCELED", "EXPIRED"].includes(o.status) ? "soft" : "wait"];
  }
  if (p.decision === "REJECT") return [`Refused, ${broken(p.failed[0] || "a rule")}`, "down"];
  const a = p.approval;
  if (!a || a.status === "pending") return ["Waiting for a person", "wait"];
  if (a.overruled) return [`Approved by ${a.operator}, refused by the engine`, "down"];
  if (a.status === "rejected") return [`Turned down by ${a.operator || "a person"}`, "down"];
  return [a.status === "expired" ? "Nobody answered in time" : `Approved by ${a.operator || "a person"}`, "soft"];
}

export const size = (p) => (p.quantity !== null ? qty(p.quantity) : `to ${share(p.target_weight)}`);
export const said = (p) => {
  const [text, cls] = outcome(p);
  return h("span", { class: cls, text });
};

/** Open order `seq` in the pane. `closed()` when the reader is done; gives the order. */
export async function openTicket(desk, seq, { closed = null, chart = true } = {}) {
  const t = await desk.guarded(() => get(`proposals/${seq}`));
  if (!t || !desk.alive()) return null;
  pane.show(ticket(t, chart ? () => desk.go("markets", t.symbol, { mark: t.fills[0]?.at || null }) : null), { closed });
  return t;
}

function ticket(t, toChart) {
  const [text, cls] = outcome(t);
  const failed = t.rules.filter((r) => !r.passed);
  const measures = t.rules.filter(measured).sort((a, b) => a.passed - b.passed || Math.abs(b.value) / b.limit - Math.abs(a.value) / a.limit);
  const answers = t.rules.filter((r) => !measured(r));
  const wrong = answers.filter((r) => !r.passed);
  return [
    h("h1", { text: `${capital(t.side)} ${size(t)} ${t.symbol}` }),
    h("p", { class: `outcome ${cls}`, text }),
    t.hypothesis ? h("p", { class: "say", text: t.hypothesis }) : null,
    toChart ? button(`Show ${t.symbol} on its chart`, toChart, { cls: "plain small" }) : null,
    heading("Its path", t.mode ? capital(t.mode.toLowerCase()) : null),
    path(t, failed),
    heading("Room under each limit", "the line is the limit"),
    h("div", { class: "limits" }, measures.map(fromRule)),
    wrong.length ? h("ul", { class: "say" }, wrong.map((r) => h("li", { class: "down", text: r.message || capital(broken(r.rule)) }))) : null,
    h("details", {}, h("summary", { text: `${answers.length - wrong.length} more rules, answered yes` }), h("ul", { class: "passed" }, answers.filter((r) => r.passed).map((r) => h("li", { text: ruleName(r.rule) })))),
    heading("On the record", `no. ${num(t.record.seq, 0)}`),
    h("p", { class: "hash", text: t.record.hash }),
    h("p", { class: "note", text: "This decision stands in the audit chain under that fingerprint. Changing it would break every record after it." }),
  ];
}

function path(t, failed) {
  const checked = new Date(t.record.at).getTime();
  const later = (iso) => {
    const ms = new Date(iso).getTime() - checked;
    return ms >= 0 && ms < 60000 ? `+${num(ms, 0)} ms` : when(iso);
  };
  const step = (what, time, { bad = false, open = false, more = null } = {}) =>
    h("li", { class: bad ? "bad" : open ? "open" : null }, h("div", {}, what, more ? h("small", { text: more }) : null), h("time", { text: time }));
  const said_ = { NEW: null, SUBMITTED: "Sent", ACCEPTED: "Accepted by the broker", PARTIALLY_FILLED: "Partly filled", FILLED: "Filled", CANCELED: "Cancelled", REJECTED: "Not accepted", EXPIRED: "Expired" };
  const steps = t.steps.filter((s) => said_[s.status]);
  const done = t.fills.reduce((sum, f) => sum + f.quantity, 0);
  return h("ol", { class: "path" }, [
    step(`Proposed by ${words(t.strategy || t.origin)}`, fullDay(t.at)),
    failed.length && t.decision === "REJECT"
      ? step(`Refused, ${broken(failed[0].rule)}`, clock(t.record.at), { bad: true, more: "It was never sent." })
      : step(`Checked against ${t.rules.length} rules`, clock(t.record.at)),
    t.approval ? step(outcome({ ...t, order: null, decision: "REQUIRE_CONFIRMATION" })[0], when(t.approval.decided_at || t.approval.expires_at), { open: t.approval.status === "pending", bad: t.approval.overruled }) : null,
    steps.map((s) => step(s.status === "FILLED" && done ? `Filled at ${price(t.order?.price)}` : said_[s.status], later(s.at), { bad: s.status === "REJECTED", more: s.reason || null })),
  ]);
}
