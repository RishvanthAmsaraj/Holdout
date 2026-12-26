// Strategies: what each certification found. A strategy earns the right to trade by passing on data it was not chosen on.

import { download, get } from "../api.js";
import { fitted, variants } from "../charts.js";
import { button, facts, h, sheet, table } from "../dom.js";
import { capital, change, fullDay, num, pct, share, tone, when, words } from "../format.js";
import { limit } from "../limits.js";

const VERDICT = { PASS: ["Passed", "up"], WARN: ["Passed with doubts", "wait"], FAIL: ["Not good enough", "down"] };
const verdict = (v) => h("span", { class: (VERDICT[v] || ["", ""])[1], text: (VERDICT[v] || [v])[0] });
const name = (c) => capital(words(c.strategy_id));

const COLUMNS = [
  { label: "Strategy", value: (c) => [h("b", { text: name(c) }), h("small", { text: (c.symbols || []).join(", ") })], clip: true, sort: (c) => c.strategy_id },
  { label: "Held-out Sharpe", value: (c) => num(c.median_oos_sharpe), num: true, slim: true, sort: (c) => c.median_oos_sharpe },
  { label: "Return a year", value: (c) => pct(c.metrics?.cagr, 1), num: true, slim: true, sort: (c) => c.metrics?.cagr },
  { label: "Worst fall", value: (c) => pct(c.metrics?.max_drawdown, 1), num: true, slim: true, sort: (c) => c.metrics?.max_drawdown },
  { label: "Variants tried", value: (c) => num(c.n_trials, 0), num: true, slim: true, sort: (c) => c.n_trials },
  { label: "Verdict", value: (c) => [verdict(c.verdict), h("small", { text: fullDay(c.created_at) })], num: true, sort: (c) => c.verdict },
];

export async function render(root, desk) {
  const page = await desk.guarded(() => get("certifications", { limit: 100 }));
  if (!page || !desk.alive()) return null;
  const rows = page.certifications;
  const one = rows.find((c) => String(c.id) === desk.arg);
  if (one) return certificate(root, desk, one);
  desk.title("Strategies", "Each one judged on data it was not chosen on.");
  if (!rows.length) {
    root.replaceChildren(sheet({ title: "Nothing has been judged yet" }, h("p", { class: "empty", text: "Test a strategy in the Lab, then have it judged. Its certificate stands here." }), h("div", { class: "in" }, h("a", { class: "btn main", href: "#lab", text: "Open the Lab" }))));
    return null;
  }
  const list = table(COLUMNS, { key: (c) => c.id, open: (c) => desk.go("strategies", c.id), label: "Certificates" });
  list.add(rows);
  root.replaceChildren(sheet({ title: "Certificates", tools: h("a", { class: "btn plain small", href: "#lab", text: "Test another" }) }, list.el));
  return null;
}

/** The settings of a variant in short: "lookback 20, tilt". */
const settings = (p) => Object.entries(p || {}).flatMap(([k, v]) => (v && typeof v === "object" ? settings(v) : typeof v === "string" ? [words(v)] : [`${words(k)} ${v}`]));
const long = (bars) => (bars >= 504 ? `${num(bars / 252, 1)} years` : `${num(bars / 21, 0)} months`);

async function certificate(root, desk, c) {
  desk.title(name(c), settings(c.params).join(", "), { back: () => desk.go("strategies") });
  const [said, cls] = VERDICT[c.verdict] || [c.verdict, ""];
  const p = c.policy || {};
  const [need, most, few] = [p.dsr_pass_at || 0.95, p.pbo_pass_at || 0.2, p.min_trades_warn || 30];
  const m = c.metrics || {};
  const plot = h("div");
  const few_ = h("p", { class: "plot-note", hidden: true });
  const regimes = (c.regimes || []).filter((r) => r.bars);
  const knobs = Object.fromEntries(Object.entries(c.params || {}).filter(([, v]) => typeof v !== "object"));
  root.replaceChildren(
    h("div", { class: "grid" },
      h("div", { class: "c5 stack" },
        h("section", { class: "sheet", "aria-label": "The verdict" }, h("header", {}, h("h2", { class: cls, text: said })), h("div", { class: "in stack" },
          h("p", { text: c.verdict === "PASS" ? "It may trade with real money, once you switch that on." : "It cannot trade with real money. It can still run in the shadow mode and on paper." }),
          c.reasons?.length ? h("details", {}, h("summary", { text: "In the judge's own words" }), h("ul", { class: "soft" }, c.reasons.map((r) => h("li", { text: r })))) : null,
          h("div", { class: "chips" }, button("Change it in the Lab", () => desk.go("lab", "", { strategy: c.strategy_id, params: knobs, symbols: c.symbols }), { cls: "plain small" }), button("Save the full report", () => desk.guarded(() => download(`certifications/${c.id}/tearsheet`, `${c.strategy_id}-${c.id}.html`)), { cls: "plain small saves" })))),
        sheet({ title: "What it had to show", say: "the line is what is asked" }, h("div", { class: "in limits" },
          c.dsr === null ? null : limit({ name: `Not just luck, after ${num(c.n_trials, 0)} tries`, value: c.dsr, limit: need, text: `${share(c.dsr)}, needs ${share(need)}`, over: c.dsr < need, least: true }),
          c.min_track_record && Number.isFinite(c.min_track_record) ? limit({ name: "Length of its history", value: c.n_bars, limit: c.min_track_record, text: `${long(c.n_bars)}, needs ${long(c.min_track_record)}`, over: c.n_bars < c.min_track_record, least: true }) : null,
          limit({ name: "Number of trades", value: c.n_trades, limit: few, text: `${num(c.n_trades, 0)}, needs ${num(few, 0)}`, over: c.n_trades < few, least: true }),
          c.pbo === null || c.pbo === undefined ? null : limit({ name: "Chance that the pick was overfitted", value: c.pbo, limit: most, text: `${share(c.pbo)}, at most ${share(most)}`, over: c.pbo > most })))),
      h("div", { class: "c7 stack" },
        sheet({ title: "Every variant that was tried", say: "the chosen one is bright; point at a line to read it" }, plot, few_),
        sheet({ title: "How it did, costs included" }, h("div", { class: "in" }, facts([
          ["Return a year", pct(m.cagr, 1)], ["Swings a year", pct(m.ann_vol, 1)], ["Sharpe", num(m.sharpe)], ["Held-out Sharpe", num(c.median_oos_sharpe)], ["Worst fall", pct(m.max_drawdown, 1)], ["Return per worst fall", num(m.calmar)],
          c.radar_influence === null || c.radar_influence === undefined ? null : ["Led by the radar", pct(c.radar_influence, 0)],
        ], "sum"))),
        c.held_back ? behind(c.held_back) : null,
        regimes.length ? sheet({ title: "In each kind of market" }, kinds(regimes)) : null,
        sheet({ title: "Checks on the test itself" }, h("div", { class: "in" }, facts([
          ["Looks ahead", c.lookahead === "passed" ? "never" : words(c.lookahead || "not checked")], ["Two engines agree", c.parity === "passed" ? "yes" : words(c.parity || "not checked")],
          ["Prices", c.dataset], ["From, to", `${fullDay(c.start)} to ${fullDay(c.end)}`], ["Judged", when(c.created_at)],
        ])))),
    ),
  );
  const t = await desk.guarded(() => get(`certifications/${c.id}/tried`));
  if (!t || !desk.alive()) return null;
  if (!t.count) plot.replaceChildren(h("p", { class: "empty", text: "Their results are no longer on record." }));
  else if (t.count < c.n_trials) [few_.hidden, few_.textContent] = [false, `${num(t.count, 0)} of ${num(c.n_trials, 0)}: the others did the same as one of these, or were run on other days or symbols. They count too.`];
  if (t.count) fitted(plot, (width) => variants(t, { width, height: 280, name: (v) => [words(v.family), ...settings(v.params)].join(", "), format: (x) => change(x, (v) => pct(v, 1)), day: fullDay }));
  return null;
}

/** What it did on the days that the Lab had kept behind glass, and how much that proves. */
function behind(b) {
  const untouched = b.looks === 0;
  return sheet({ title: "On the days behind the glass", say: `${fullDay(b.from)} to ${fullDay(b.to)}` }, h("div", { class: "in stack" },
    facts([["Return a year", h("span", { class: tone(b.cagr), text: pct(b.cagr, 1) })], ["Sharpe", num(b.sharpe)], ["Worst fall", pct(b.max_drawdown, 1)]], "sum"),
    h("p", { class: untouched ? "soft" : "wait", text: untouched ? "Nobody had looked at them before the judge did. No choice was made on these days." : `${num(b.looks, 0)} ${b.looks === 1 ? "variant" : "variants"} had been run on them before, so they prove less.` })));
}

function kinds(regimes) {
  const list = table([
    { label: "Market", value: (r) => capital(words(r.regime)) },
    { label: "Share of the time", value: (r) => pct(r.share, 0), num: true, slim: true },
    { label: "Return a year", value: (r) => pct(r.ann_return, 1), num: true },
    { label: "Sharpe", value: (r) => num(r.sharpe), num: true, slim: true },
  ], { key: (r) => r.regime, label: "Results by kind of market" });
  list.add(regimes);
  return list.el;
}
