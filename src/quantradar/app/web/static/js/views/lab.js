// The Lab: choose a strategy, turn its knobs, see what it would have done. The end of the data stays behind glass until the
// reader decides to look: what was chosen on all of the data has nothing left to be judged on.

import { ApiError, get, post } from "../api.js";
import { fitted, growth, monthly, months, under, variants } from "../charts.js";
import { button, chip, h, picks, sheet } from "../dom.js";
import { capital, change, daysOf, fullDay, money, num, pct, tone, words } from "../format.js";
import { cut } from "../glass.js";
import { icon } from "../icons.js";
import { addSymbols } from "./markets.js";

const ACTION = { "X-Holdout-Action": "research" };
const ABOUT = {
  momentum: "Buys what has been rising, sells short what has been falling.",
  mean_reversion: "Buys after a sharp fall, sells short after a sharp rise.",
  trend_following: "Follows a fast average over a slow one, while there is a trend.",
  ensemble: "Lets the three rules above vote.",
  radar_overlay: "Momentum, held back when the radar disagrees.",
  forecast_sign: "Learns from past days, and trades its forecast of the next.",
};
const KNOBS = {
  lookback: "Days it looks back", threshold: "Move it needs before it acts", rsi_period: "Days of the strength index", oversold: "Oversold below", overbought: "Overbought above",
  bb_period: "Days of the bands", bb_std: "Width of the bands", bb_threshold: "How near to a band", fast: "Days of the fast average", slow: "Days of the slow average",
  adx_period: "Days of the trend measure", adx_threshold: "Trend it needs", ma: "Kind of average", vote: "Who has to agree", mode: "What the radar may do",
  min_conviction: "Conviction it needs", max_age_hours: "Hours an idea stays fresh", model: "Model", train: "Days it learns from", test: "Days until it learns again",
};
const CHOICES = { sma: "simple", ema: "weighted", any: "any one", majority: "most", unanimous: "all", gate: "stop a trade", tilt: "make it smaller", ridge: "ridge", logistic: "logistic", lstm: "neural net" };
const PERIODS = [[365, "1 year"], [1095, "3 years"], [3650, "All"]];
const SHARE = /^(threshold|bb_threshold)$/;
const knobText = (k, v) => (SHARE.test(k.name) ? pct(v, 1) : typeof v === "number" ? num(v, Number.isInteger(k.step ?? 1) ? 0 : 2) : CHOICES[v] || words(v));

let setup = null; // kept while the page is open: { strategy, params, symbols, days, held_back }
let agreed = null; // the symbols and days that the reader asked for a run on: to run on others is to choose among datasets
let every = false; // all of the symbols are shown to choose from, however many
let kept = []; // runs that are kept to compare the next ones with: { name, on, values }

export async function render(root, desk) {
  desk.title("Lab", "Test an idea. The end of the data stays hidden until you look.");
  const [offered, data] = await Promise.all([desk.guarded(() => get("lab/strategies")), desk.guarded(() => get("data"))]);
  if (!offered || !data || !desk.alive()) return null;
  const strategies = offered.strategies;
  const names = data.stored.filter((d) => d.timeframe === "1d" && d.bars >= 120).map((d) => d.symbol.replace(/^.*:/, "").replace(/\/.*$/, ""));
  const symbols = [...new Set(names)];
  if (!symbols.length) {
    root.replaceChildren(sheet({ title: "The Lab needs prices first" }, h("p", { class: "empty", text: "Daily prices of whatever you want to trade: fetched once, and kept on this machine." }), h("div", { class: "in" }, button("Add symbols", () => addSymbols(desk), { cls: "main", mark: icon("plus") }))));
    return null;
  }
  setup ||= { strategy: strategies[0].id, params: {}, symbols: symbols.slice(0, 4), days: 3650, held_back: 0.25 };
  const [wanted, about] = [desk.take("strategy"), desk.take("symbols")];
  if (wanted && strategies.some((s) => s.id === wanted)) Object.assign(setup, { strategy: wanted, params: desk.take("params") || {} });
  if (about) setup.symbols = about.filter((s) => symbols.includes(s));
  setup.symbols = setup.symbols.filter((s) => symbols.includes(s));
  if (!setup.symbols.length) setup.symbols = symbols.slice(0, 1);

  const [first, rest, panel] = [h("div", { class: "first" }), h("div", { class: "rest stack" }), h("div", { class: "panel stack" })];
  // a run's picture stays in sight on a phone while the knobs below it are turned; the rest of what it says comes after
  const put = (picture, ...more) => (first.replaceChildren(picture), rest.replaceChildren(...more));
  const bench = { desk, strategies, first, rest, put };
  const draw = () => panel.replaceChildren(...controls(bench, symbols, draw));
  root.replaceChildren(h("div", { class: "lab" }, h("div", { class: "turn" }, first, panel), rest));
  draw();
  await go(bench);
  return null;
}

const prices = () => `${setup.symbols.join(" ")} ${setup.days}`;
/** Show what is set up: a run, where the reader has asked for one on these prices, else the prices alone. */
const go = (bench) => (agreed === prices() ? run(bench) : preview(bench));

// ---------------------------------------------------------------- the knobs
function controls(bench, symbols, again) {
  const s = bench.strategies.find((x) => x.id === setup.strategy);
  const value = (k) => setup.params[k.name] ?? k.default;
  const choose = (id) => {
    setup.strategy = id;
    setup.params = {};
    again();
    go(bench);
  };
  const knob = (k) => {
    if (k.kind === "choice") {
      return h("div", { class: "field" }, h("span", {}, KNOBS[k.name] || capital(words(k.name))), picks(k.choices.map((c) => [c, CHOICES[c] || words(c)]), value(k), (v) => ((setup.params[k.name] = v), go(bench)), KNOBS[k.name] || k.name));
    }
    const read = h("output", { text: knobText(k, value(k)) });
    const slide = h("input", { type: "range", min: k.low, max: k.high, step: k.step, value: value(k), "aria-label": KNOBS[k.name] || words(k.name) });
    const at = () => slide.style.setProperty("--at", `${((slide.value - k.low) / (k.high - k.low || 1)) * 100}%`);
    slide.addEventListener("input", () => (at(), (read.textContent = knobText(k, Number(slide.value)))));
    slide.addEventListener("change", () => ((setup.params[k.name] = Number(slide.value)), go(bench)));
    at();
    return h("label", {}, h("span", { title: k.about }, KNOBS[k.name] || capital(words(k.name)), read), slide);
  };
  const turn = (sym) => (on) => {
    setup.symbols = on ? [...setup.symbols, sym] : setup.symbols.filter((x) => x !== sym);
    if (setup.symbols.length) go(bench);
    else bench.put(sheet({ title: "Choose a symbol" }, h("p", { class: "empty", text: "A strategy needs something to trade." })));
  };
  const sweepable = s.params.filter((k) => k.kind !== "choice");
  const offered = symbols.filter((sym, i) => every || i < 18 || setup.symbols.includes(sym));
  return [
    sheet({ title: "Strategy" }, h("div", { class: "in stack" },
      h("div", { class: "chips" }, bench.strategies.map((x) => h("button", { class: "chip", type: "button", "aria-pressed": String(x.id === s.id), on: { click: () => choose(x.id) } }, capital(words(x.id))))),
      h("p", { class: "soft", text: ABOUT[s.id] || s.about }))),
    s.params.length ? sheet({ title: "Knobs", tools: h("button", { class: "link", type: "button", text: "Reset", on: { click: () => choose(s.id) } }) }, h("div", { class: "in fields" }, s.params.map(knob), sweepable.length ? h("div", { class: "field" }, h("span", { text: "Try a range of one of them" }), h("div", { class: "chips" }, sweepable.map((k) => h("button", { class: "chip", type: "button", text: KNOBS[k.name] || words(k.name), on: { click: () => sweep(bench, s, k) } })))) : null)) : null,
    sheet({ title: "Prices" }, h("div", { class: "in fields" },
      h("div", { class: "chips" }, offered.map((sym) => chip(sym, setup.symbols.includes(sym), turn(sym))), offered.length < symbols.length ? h("button", { class: "chip", type: "button", text: `${symbols.length - offered.length} more`, on: { click: () => ((every = true), again()) } }) : null),
      picks(PERIODS, setup.days, (d) => ((setup.days = d), go(bench)), "How far back"),
      h("div", { class: "field" }, h("span", { text: "Kept behind glass" }), picks([[0, "Nothing"], [0.15, "15%"], [0.25, "25%"], [0.4, "40%"]], setup.held_back, (v) => ((setup.held_back = v), go(bench)), "How much of the end is held back")))),
  ].filter(Boolean);
}

// ---------------------------------------------------------------- one run
let asked = 0;
let going = null; // the run that is on its way: there is one at a time, and only the newest question waits for it
const pause = (ms) => new Promise((done) => window.setTimeout(done, ms));
async function ask(bench, path, more = {}) {
  const mine = ++asked;
  const stale = () => mine !== asked || !bench.desk.alive();
  try {
    for (;;) {
      while (going) await going.catch(() => null).then(() => pause(0));
      if (stale()) return null;
      going = post(`lab/${path}`, { ...setup, ...more }, ACTION);
      try {
        const answer = await going;
        return stale() ? null : answer;
      } catch (err) {
        if (!(err instanceof ApiError) || err.status !== 409) throw err;
      } finally {
        going = null;
      }
      await pause(700); // somebody else's run is not done yet
    }
  } catch (err) {
    if (stale()) return null;
    if (!(err instanceof ApiError) || err.status === 401) return bench.desk.guarded(() => Promise.reject(err));
    bench.put(sheet({ title: "That did not run" }, h("p", { class: "empty", text: capital(err.message.split("\n").slice(-2).join(" ")) })));
    return null;
  }
}

async function run(bench) {
  agreed = prices();
  const wait = window.setTimeout(() => bench.first.querySelector("header")?.append(h("p", { class: "busy last", text: "Running" })), 250);
  const r = await ask(bench, "run");
  window.clearTimeout(wait);
  if (r) show(bench, r);
}

/** The prices that a run would be on. Nothing is run before the reader says so: each run is a try that counts. */
async function preview(bench) {
  const mine = ++asked;
  const { symbols, days, held_back } = setup;
  let r = null;
  try {
    r = await get("lab/prices", { symbols, days, held_back });
  } catch (err) {
    if (mine !== asked) return;
    if (!(err instanceof ApiError) || err.status === 401) await bench.desk.guarded(() => Promise.reject(err));
    else bench.put(sheet({ title: "That cannot be tested" }, h("p", { class: "empty", text: capital(err.message) })));
    return;
  }
  if (mine !== asked || !bench.desk.alive()) return;
  const { read, plot } = picture(bench, r, [{ name: "Just holding them", values: r.held_all, cls: "other" }], null);
  bench.put(
    sheet({ title: "Not run yet", say: `${capital(words(setup.strategy))} on ${symbols.length > 3 ? `${symbols.length} symbols` : symbols.join(", ")}`, tools: button("Run it", () => run(bench), { cls: "main small" }) },
      h("p", { class: "legend" }, h("span", {}, h("i", { class: "other" }), "Just holding them"), read), plot),
    sheet({ title: "Before you run it" }, h("div", { class: "in" }, h("p", { class: "soft", text: "Under Prices, choose the symbols and the period first. Every run is a try that counts against the strategy, and a run on other symbols or days counts as choosing among them. So nothing is run until you ask." }))),
  );
}

/** The lines over the days that are shown, and the glass over the rest. `lift` shows that too; null: there is no run. */
function picture(bench, r, lines, lift) {
  const held = r.held_back;
  const covered = held && !r.behind;
  const total = r.days.length + (covered ? held.bars : 0);
  const read = h("span", { class: "soft" });
  const say = (i) => {
    const at = i ?? r.days.length - 1;
    const told = (l) => h("span", { class: tone(l.values[at] - 1), text: change(l.values[at] - 1, (x) => pct(x, 1)) });
    read.replaceChildren(`${fullDay(r.days[at])}: `, ...(lines[0].cls === "main" ? [told(lines[0]), ", holding ", told(lines[1])] : [told(lines[0])]));
  };
  const plot = h("div", { class: "plot" });
  plot.append(fitted(h("div"), (width) => {
    const drawn = growth({ lines, days: covered ? [...r.days, held.to] : r.days, total, format: (x) => pct(x, 0), day: fullDay, read: say }, width, plot.clientHeight || 340);
    if (covered) window.requestAnimationFrame(() => cover(plot, r, drawn, lift));
    return drawn.el;
  }));
  say(null);
  return { read, plot, total };
}

function show(bench, r) {
  const held = r.held_back;
  const on = `${r.symbols.join(" ")} ${r.days[0]}`; // runs compare only on the same symbols and days
  kept = kept.filter((k) => k.on === on);
  const beside = kept.map((k) => ({ ...k, values: k.values.slice(0, r.days.length), cls: "kept" }));
  const lines = [{ name: called(bench, r), values: r.equity, cls: "main" }, { name: "Just holding them", values: r.held_all, cls: "other" }, ...beside];
  const { read, plot, total } = picture(bench, r, lines, async () => {
    const whole = await ask(bench, "run", { look: true });
    return whole && (() => show(bench, whole));
  });
  const f = r.shown;
  const [t, b] = [r.trading, r.behind];
  const figure = (name, k, format, toned = false) => [h("span", { text: name }), h("span", { class: `big ${toned ? tone(f[k]) : ""}`, text: format(f[k]) }), b ? h("span", { class: `big ${toned ? tone(b[k]) : ""}`, text: format(b[k]) }) : h("span", { class: "faint", text: held ? "behind glass" : "" })];
  bench.put(
    sheet({ title: "What it would have done", say: held && !b ? `costs included; the last ${num(daysOf(held.from, held.to), 0)} days are behind glass` : "costs included", tools: kept.some((k) => k.name === lines[0].name) ? null : button(h("span", {}, "Keep", h("span", { class: "longer", text: " to compare" })), () => ((kept = [...kept.slice(-2), { name: lines[0].name, on, values: r.equity }]), show(bench, r)), { cls: "plain small" }) },
      h("p", { class: "legend" }, h("span", {}, h("i"), "The strategy"), h("span", {}, h("i", { class: "other" }), "Just holding them"), read),
      beside.length ? h("p", { class: "legend" }, beside.map((k) => h("button", { type: "button", title: "Take it away", on: { click: () => ((kept = kept.filter((x) => x.name !== k.name)), show(bench, r)) } }, h("i", { class: "kept" }), `${k.name} `, h("span", { class: tone(k.values.at(-1) - 1), text: change(k.values.at(-1) - 1, (x) => pct(x, 1)) })))) : null,
      plot,
      fitted(h("div", { class: "falls" }), (width) => under(r.equity, { total, width, height: 66, format: (x) => pct(x, 1) }))),
    h("div", { class: "grid" },
      h("div", { class: "c7" }, sheet({ title: b ? "Did it hold up?" : "The figures", say: b ? verdict(f, b) : "costs included" },
        h("div", { class: "in versus" }, h("span"), h("span", { class: "head", text: b ? "What you saw" : "Shown" }), h("span", { class: "head", text: held ? "Held back" : "" }),
          figure("Return a year", "cagr", (x) => pct(x, 1), true), figure("Sharpe ratio", "sharpe", (x) => num(x)), figure("Worst fall", "max_drawdown", (x) => pct(x, 1)), figure("Swings a year", "ann_vol", (x) => pct(x, 1))))),
      h("div", { class: "c5" }, sheet({ title: "How it traded" }, h("div", { class: "in" }, h("dl", { class: "facts" }, [
        ["Trades closed", num(t.n_trades, 0)], ["With a gain", pct(t.win_rate, 0)], ["Won for each dollar lost", num(t.profit_factor)], ["Time in the market", pct(t.exposure, 0)], ["Costs on $100,000", money(t.costs)],
      ].map(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]))))),
      sheet({ title: "Month by month" }, h("div", { class: "in" }, months(monthly(r.days, r.equity), (x) => pct(x, 1))))),
    judging(bench, r),
  );
}

/** A run in short: the strategy, and the knobs that are not where they began. */
function called(bench, r) {
  const knobs = bench.strategies.find((s) => s.id === r.strategy).params.filter((k) => r.params[k.name] !== undefined && r.params[k.name] !== k.default);
  return [capital(words(r.strategy)), ...knobs.map((k) => knobText(k, r.params[k.name]))].join(", ");
}

/** What the part behind the glass says of the part before it. */
function verdict(f, b) {
  if (f.sharpe === null || b.sharpe === null) return null;
  if (f.sharpe <= 0) return h("span", { class: "soft", text: "There was nothing to hold up." });
  if (b.sharpe <= 0) return h("span", { class: "down", text: "No. What you saw was luck, or it is over." });
  if (b.sharpe < f.sharpe / 2) return h("span", { class: "wait", text: "Partly. It did much worse than it looked." });
  return h("span", { class: "up", text: "Yes, on this stretch." });
}

/** The pane of glass over the part that is held back. `lift` gets what is behind it, and gives a function to show it. */
function cover(plot, r, { edge, end }, lift) {
  plot.querySelector(".held")?.remove();
  const held = r.held_back;
  const narrow = plot.clientWidth * (1 - (edge + end) / 100) < 150;
  const raise = async () => {
    look.disabled = true;
    if (!narrow) look.lastChild.textContent = "Looking";
    const reveal = await lift();
    if (!reveal) return;
    pane.classList.add("lifted");
    window.setTimeout(reveal, 620);
  };
  const look = !lift ? null : narrow ? h("button", { class: "round look", type: "button", "aria-label": "Look at what is held back", on: { click: raise } }, icon("look")) : button("Look", raise, { cls: "main small", mark: icon("look") });
  const seen = r.count.seen ? `${num(r.count.seen, 0)} ${r.count.seen === 1 ? "variant has" : "variants have"} been run on them already.` : "Nobody has looked at them yet.";
  const pane = h("div", { class: "held glass lens", style: { left: `${edge}%`, right: `${end}%` } }, narrow ? null : h("p", {}, `The last ${num(daysOf(held.from, held.to), 0)} days are held back. ${seen}`), look);
  plot.append(pane);
  cut(plot);
}

// ---------------------------------------------------------------- a range of one knob
async function sweep(bench, s, k) {
  const count = 9;
  const steps = Array.from({ length: count }, (_, i) => k.low + ((k.high - k.low) * i) / (count - 1)).map((v) => Number((Math.round(v / k.step) * k.step).toFixed(6)));
  const values = [...new Set(steps)];
  agreed = prices();
  bench.put(sheet({ title: `Trying ${values.length} values` }, h("div", { class: "in" }, h("p", { class: "busy", text: "One backtest for each" }))));
  const r = await ask(bench, "sweep", { vary: k.name, values });
  if (!r) return;
  const ran = r.tried.filter((t) => !t.error && t.sharpe !== null);
  if (!ran.length) {
    const why = r.tried.find((t) => t.error)?.error;
    bench.put(sheet({ title: "None of these values trades" }, h("p", { class: "empty", text: why ? capital(why) : "At each of them the strategy stayed in cash all the time. Another knob may have to move first." })));
    return;
  }
  const best = ran.reduce((a, b) => (b.sharpe > a.sharpe ? b : a), ran[0]);
  const top = Math.max(...ran.map((t) => t.sharpe), r.luck, 0.1);
  const low = Math.min(...ran.map((t) => t.sharpe), 0);
  const title = KNOBS[k.name] || capital(words(k.name));
  const use = (v) => {
    setup.params[k.name] = v;
    bench.desk.go("lab");
  };
  const at = (v) => ((v - low) / (top - low || 1)) * 100;
  const bar = (t) =>
    h("button", { class: "choice", type: "button", on: { click: () => use(t.value) }, style: { display: "grid", "grid-template-columns": "74px minmax(0, 1fr) 54px", gap: "12px", "align-items": "center" } },
      h("b", { text: knobText(k, t.value) }),
      h("span", { class: "split" }, h("span", { class: "track" }, h("i", { class: t.sharpe < 0 ? "short" : null, style: { left: `${at(Math.min(0, t.sharpe))}%`, width: `${Math.abs(at(t.sharpe) - at(0))}%` } }), h("i", { style: { left: `${at(r.luck)}%`, width: "2px", "min-width": "2px", top: "-4px", bottom: "-4px", background: "var(--wait)" } }))),
      h("span", { class: "num", text: num(t.sharpe) }));
  bench.put(
    sheet({ title, say: `${values.length} values, on the part you can see` },
      fitted(h("div"), (width) => variants({ start: r.from, end: r.to, tried: r.tried.filter((t) => !t.error).map((t) => ({ ...t, chosen: t === best, curve: t.curve.map((v) => v - 1) })) }, { width, height: 270, name: (t) => `${title} ${knobText(k, t.value)}`, format: (x) => change(x, (v) => pct(v, 1)), day: fullDay }))),
    sheet({ title: "Sharpe ratio of each", say: "choose one to run it" },
      h("div", { class: "in stack" }, h("div", { class: "choices" }, ran.map(bar)),
        h("p", { class: "soft" }, h("span", { class: "wait", text: "The mark" }), ` is what the best of ${num(Math.max(r.count.tried, ran.length), 0)} worthless variants would show by luck alone. `, best.sharpe > r.luck ? "The best one here is above it." : "Even the best one here is not above it."))),
    judging(bench, r, { vary: k.name, values }),
  );
  if (window.matchMedia("(max-width: 1180px)").matches) bench.rest.scrollIntoView({ behavior: "smooth", block: "start" }); // there is the answer
}

// ---------------------------------------------------------------- the judge
function judging(bench, r, grid = {}) {
  const place = h("div", { class: "in stack" });
  const tried = r.count.tried;
  const last = r.held_back ? r.held_back.to : r.to || r.days.at(-1);
  const old = daysOf(last, new Date().toISOString().slice(0, 10)) > 15 ? h("p", { class: "wait", text: `These prices end on ${fullDay(last)}. On prices more than a fortnight old it can pass with doubts at best: add newer ones first.` }) : null;
  const rest = () => place.replaceChildren(h("p", { class: "soft", text: `${num(tried, 0)} ${tried === 1 ? "variant" : "variants"} of ${words(r.strategy)} tried on these prices so far, and each one counts against it. The judge runs them all on all of the data, held back part included, and says whether ${grid.vary ? "the best of these values" : "this one"} is more than luck.` }), ...(old ? [old] : []), h("div", {}, button("Have it judged", start, { cls: "main", mark: icon("strategies") })));
  const follow = async () => {
    const j = await get("lab/judging").catch(() => null);
    if (!bench.desk.alive() || !place.isConnected) return;
    if (!j || j.state === "running") {
      place.replaceChildren(h("p", { class: "busy", text: `Judging ${words(j?.about || r.strategy)}. It can take a minute or two; you may go on.` }));
      window.setTimeout(follow, 1500);
    } else if (j.state === "failed") place.replaceChildren(h("p", { class: "down", text: capital(j.why) }), h("div", {}, button("Try again", start)));
    else {
      const [said, cls] = { PASS: ["Passed", "up"], WARN: ["Passed with doubts", "wait"], FAIL: ["Not good enough", "down"] }[j.verdict];
      place.replaceChildren(h("p", { class: `outcome ${cls}` }, h("b", { text: said })), h("ul", { class: "soft" }, (j.reasons || []).map((x) => h("li", { text: x }))), h("div", {}, button("Read the certificate", () => bench.desk.go("strategies"), { cls: "main" })));
    }
  };
  const start = async () => {
    const ok = await bench.desk.guarded(() => post("lab/judge", { ...setup, ...grid }, ACTION));
    if (ok) follow();
  };
  rest();
  return sheet({ title: "Is it any good?" }, place);
}
