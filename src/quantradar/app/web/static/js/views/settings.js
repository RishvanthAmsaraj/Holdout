// Settings: how it looks, the prices that are stored, the keys, and where trading itself is set.

import { get } from "../api.js";
import { button, h, picks, sheet, table } from "../dom.js";
import { capital, fullDay, num, span } from "../format.js";
import { icon } from "../icons.js";
import { addSymbols } from "./markets.js";

const KEYS = [["/ or Ctrl K", "Find a symbol, a page or something to do"], ["Up and down", "Go through a list, one row after the other"], ["Enter", "Open what is chosen"], ["Escape", "Close what is open"]];

export async function render(root, desk) {
  desk.title("Settings", "How it looks here. What it may trade is set in your configuration.");
  const [data, risk] = await Promise.all([desk.guarded(() => get("data")), desk.guarded(() => get("risk"))]);
  if (!data || !risk || !desk.alive()) return null;
  const option = (name, about, key, choices) => h("div", { class: "option" }, h("div", {}, h("b", { text: name }), h("small", { text: about })), picks(choices, desk.look(key), (v) => desk.look(key, v), name));
  const list = table([
    { label: "Symbol", value: (d) => [h("b", { text: d.symbol }), h("small", { class: "phone", text: `${fullDay(d.first)} to ${fullDay(d.last)}` })], sort: (d) => d.symbol },
    { label: "Days", value: (d) => num(d.bars, 0), num: true, slim: true, sort: (d) => d.bars },
    { label: "From", value: (d) => fullDay(d.first), num: true, slim: true, sort: (d) => d.first },
    { label: "To", value: (d) => fullDay(d.last), num: true, slim: true, sort: (d) => d.last },
    { label: "Sent by", value: (d) => [d.source, h("small", { class: old(d, data) > 4 ? "wait" : null, text: old(d, data) > 4 ? `${span(old(d, data) * 86400)} old` : "up to date" })], num: true },
  ], { key: (d) => `${d.symbol} ${d.timeframe}`, label: "Stored prices" });
  list.add(data.stored);
  root.replaceChildren(
    h("div", { class: "grid" },
      h("div", { class: "c6 stack" },
        sheet({ title: "Look" }, h("div", { class: "in" },
          option("Theme", "New York follows the exchange: light by day, dark by night.", "theme", [["dark", "Dark"], ["light", "Light"], ["window", "New York"]]),
          option("Glass", "Frosted hides what passes beneath it.", "glass", [["clear", "Clear"], ["solid", "Frosted"]]),
          option("Gains and losses", "Blue and orange are easier to tell apart for some eyes.", "colours", [["usual", "Green, red"], ["safe", "Blue, orange"]]))),
        sheet({ title: "Keys" }, h("div", { class: "in" }, h("dl", { class: "facts" }, KEYS.map(([k, what]) => [h("dt", {}, h("kbd", { text: k })), h("dd", { text: what })]))))),
      h("div", { class: "c6 stack" },
        sheet({ title: "Stored prices", say: `${num(data.stored.length, 0)} series`, tools: button("Add", () => addSymbols(desk), { cls: "plain small", mark: icon("plus") }) }, data.stored.length ? list.el : h("p", { class: "empty", text: "None yet." })),
        sheet({ title: "Trading" }, h("div", { class: "in stack" },
          h("p", { text: `${capital(String(risk.mode).toLowerCase())} mode. It is set in the configuration file, and nothing on this page can change it.` }),
          h("p", { class: "soft", text: "This screen reads, tests strategies, and can halt trading. It never places, approves or resumes an order." })))),
    ),
  );
  return null;
}

const old = (d, data) => (new Date(data.as_of) - new Date(d.last)) / 86400000;
