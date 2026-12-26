// Radar: how the markets stand, and the ideas the radar has written down, newest first and as they arrive. Their texts come
// from the internet and from models: they are shown as text, marked as such, and never as instructions.

import { followRadar, get } from "../api.js";
import { button, command, facts, h, heading, picks, sheet, table } from "../dom.js";
import { capital, num, price, span, when, words } from "../format.js";
import * as pane from "../pane.js";

const meter = (x) => h("span", { class: "meter" }, h("span", { class: "track" }, h("i", { style: { width: `${Math.round(x * 100)}%` } })), num(x, 2));
const view = (s) => (s.direction === "neutral" ? "No view" : capital(s.direction));

/** An idea in a short list. */
export const ideaRow = [
  { label: "Symbol", value: (s) => [h("b", { text: s.symbol }), h("small", { text: view(s) })] },
  { label: "Why", value: (s) => s.external_text?.thesis || "", fill: true, slim: true },
  { label: "Conviction", value: (s) => meter(s.conviction), num: true },
];

const COLUMNS = [
  { label: "Symbol", value: (s) => [h("b", { text: s.symbol }), h("small", { class: "phone", text: `${view(s)}, ${when(s.known_at)}` })], sort: (s) => s.symbol },
  { label: "View", value: (s) => h("span", { class: s.direction === "neutral" ? "soft" : null, text: view(s) }), slim: true, sort: (s) => s.direction },
  { label: "Conviction", value: (s) => meter(s.conviction), sort: (s) => s.conviction },
  { label: "Why", value: (s) => s.external_text?.thesis || "", fill: true, slim: true },
  { label: "Written by", value: (s) => words(s.synthesizer), slim: true },
  { label: "Known since", value: (s) => when(s.known_at), num: true, slim: true, sort: (s) => s.known_at },
];

export async function openIdea(desk, id, { closed = null } = {}) {
  const whole = await desk.guarded(() => get(`radar/signals/${encodeURIComponent(id)}`));
  if (whole && desk.alive()) pane.show(idea(whole, desk), { closed });
}

export async function render(root, desk) {
  desk.title("Radar", "What it reads in the news, the prices and the filings. An idea is not an order.");
  let direction = "";
  let cursor = null;
  let list = null;
  const regimes = h("div", { class: "regimes" });
  const state = h("span", { text: "connecting" });
  const place = h("div");
  const more = h("button", { class: "more", type: "button", text: "Show older ideas", hidden: true });
  const which = picks([["", "All"], ["long", "Long"], ["short", "Short"], ["neutral", "No view"]], direction, (d) => ((direction = d), load(true)), "Which ideas");
  root.replaceChildren(h("div", { class: "stack" }, sheet({ label: "How the markets stand" }, regimes), sheet({ title: "Ideas", say: state, tools: which }, place, more)));

  const load = async (reset) => {
    if (reset) {
      cursor = null;
      list = table(COLUMNS, { key: (s) => s.signal_id, open: (s) => openIdea(desk, s.signal_id, { closed: () => list.release() }), label: "Ideas" });
      place.replaceChildren(list.el);
    }
    const page = await desk.guarded(() => get("radar/signals", { direction, limit: 50, cursor }));
    if (!page || !desk.alive()) return;
    list.add(page.signals);
    cursor = page.next_cursor;
    more.hidden = !cursor;
    if (!list.size()) place.replaceChildren(h("p", { class: "empty" }, "The radar has written nothing down that fits. It sweeps every few minutes while it runs: ", command("quantradar radar run")));
  };
  more.addEventListener("click", () => load(false));

  const read = await Promise.all(["equity", "crypto"].map((a) => desk.guarded(() => get("radar/regime", { asset_class: a }))));
  if (!desk.alive()) return null;
  regimes.replaceChildren(...read.map((r, i) => regime(["US stocks", "Crypto"][i], r)));
  await load(true);
  if (!desk.alive()) return null;
  desk.onLeave(
    followRadar(
      (msg) => {
        if (msg.type !== "signals" || msg.snapshot || direction || !list) return;
        for (const tr of list.add(msg.signals || [], { first: true })) tr.classList.add("fresh");
      },
      (s) => {
        state.textContent = { live: "new ones appear as they come in", connecting: "connecting" }[s] || s.replace("closed: ", "not live, ");
      },
    ),
  );
  return null; // it follows the radar by itself
}

function regime(name, r) {
  if (!r) return h("div", {}, h("p", { class: "soft", text: name }));
  const why = [r.explanation].flat().filter(Boolean).join("; ");
  return h("div", {}, h("p", { class: "soft", text: name }), h("strong", { text: capital(words(r.regime || "unknown")) }), h("p", { class: "soft", text: capital(why) }));
}

function idea(s, desk) {
  const text = s.external_text || {};
  const parts = Object.entries(s.attribution || {}).sort((a, b) => Math.abs(b[1]) - Math.abs(a[1]));
  const most = Math.max(...parts.map(([, v]) => Math.abs(v)), 0.0001);
  const levels = s.levels || {};
  const from = s.provenance || {};
  return [
    h("h1", { text: s.direction === "neutral" ? `No view on ${s.symbol}` : `${capital(s.direction)} ${s.symbol}` }),
    h("p", { class: "outcome", text: s.direction === "neutral" ? "The evidence does not point either way." : `Conviction ${num(s.conviction, 2)} of 1` }),
    text.thesis ? h("div", { class: "outside" }, h("p", { class: "wait", text: "Outside text, not checked" }), h("p", { text: text.thesis })) : null,
    s.injection_flags?.length ? h("p", { class: "note down", text: "This text tried to give instructions. It was flagged and had no effect." }) : null,
    button(`Open ${s.symbol}`, () => desk.go("markets", s.symbol), { cls: "plain small" }),
    levels.entry || levels.stop || levels.target ? [heading("Levels"), facts([["Target", price(levels.target)], ["Entry", price(levels.entry)], ["Stop", price(levels.stop)]])] : null,
    parts.length
      ? [
          heading("What it is made of", "against, for"),
          h("ul", { class: "parts" }, parts.map(([name, v]) => {
            const w = (Math.abs(v) / most) * 50;
            return h("li", {}, capital(words(name)), h("span", { class: "axis" }, h("i", { class: v < 0 ? "neg" : null, style: { width: `${w}%`, left: v < 0 ? `${50 - w}%` : "50%" } })), h("span", { class: "num", text: num(v, 3) }));
          })),
        ]
      : null,
    heading("Where it comes from"),
    facts([
      ["Written by", words(s.synthesizer)],
      from.model ? ["Model", from.model] : null,
      ["Sources", (from.collectors || []).map(words).join(", ") || "none named"],
      from.content_items ? ["Items read", num(from.content_items, 0)] : null,
      ["Known since", when(s.known_at)],
      ["Age", span(s.age_s)],
    ]),
    h("p", { class: "note", text: "Only a strategy can turn an idea into an order, and that order meets the risk engine like any other." }),
  ];
}
