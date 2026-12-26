// The record: everything that happened, each entry sealed by the one before it.

import { get } from "../api.js";
import { button, h, heading, sheet, table } from "../dom.js";
import { capital, clock, day, num, words } from "../format.js";
import { icon } from "../icons.js";
import * as pane from "../pane.js";

const KIND = { "risk.evaluation": "Order checked", "order.transition": "Order moved on", "order.fill": "Fill", "radar.signal": "Idea", "killswitch.engaged": "Trading halted", "killswitch.cleared": "Trading started again" };
const kindOf = (r) => KIND[r.type] || capital(words(r.type.replaceAll(".", " ")));

const COLUMNS = [
  { label: "What", value: (r) => [h("b", { text: kindOf(r) }), h("small", { class: "phone", text: r.about })] },
  { label: "About", value: (r) => r.about, fill: true, slim: true },
  { label: "Written", value: (r) => [`${day(r.at)}, ${clock(r.at)}`, h("small", { text: `no. ${num(r.seq, 0)}` })], num: true },
  { label: "Fingerprint", value: (r) => h("span", { class: "hash", text: r.hash.slice(0, 12) }), num: true, slim: true },
];

export async function render(root, desk) {
  desk.title("Record", "Everything that happened, each entry sealed by the one before.");
  const page = await desk.guarded(() => get("audit", { limit: 100 }));
  if (!page || !desk.alive()) return null;
  const list = table(COLUMNS, { key: (r) => r.seq, open: (r) => pane.show(entry(r), { closed: () => list.release() }), label: "The record" });
  list.add(page.records);
  let next = page.next;
  const more = h("button", { class: "more", type: "button", text: "Show older entries", hidden: !next });
  more.addEventListener("click", async () => {
    const older = await desk.guarded(() => get("audit", { limit: 100, before: next }));
    if (!older) return;
    list.add(older.records);
    next = older.next;
    more.hidden = !next;
  });
  const said = h("span", { text: "Changing one letter anywhere would break every entry after it." });
  const check = button("Check the chain", async () => {
    check.disabled = true;
    said.textContent = "Checking every entry in both copies";
    const v = await desk.guarded(() => get("audit/verify"));
    check.disabled = false;
    if (!v) return;
    said.className = v.ok ? "up" : "down";
    said.textContent = v.ok ? `${num(v.records, 0)} entries, unbroken` : `The chain is broken: ${v.errors[0] || "unknown"}`;
  }, { cls: "main small", mark: icon("check") });
  root.replaceChildren(sheet({ title: "Entries", say: said, tools: check }, page.records.length ? list.el : h("p", { class: "empty", text: "Nothing has been recorded yet." }), more));
  return null;
}

function entry(r) {
  return [
    h("h1", { text: kindOf(r) }),
    h("p", { class: "outcome soft", text: `No. ${num(r.seq, 0)}, ${day(r.at)}, ${clock(r.at)}` }),
    r.about ? h("p", { class: "say", text: r.about }) : null,
    heading("Its fingerprint"),
    h("p", { class: "hash", text: r.hash }),
    heading("Made from", `no. ${num(r.seq - 1, 0)}`),
    h("p", { class: "hash", text: r.previous }),
    h("p", { class: "note", text: "Each fingerprint is worked out from the entry and the fingerprint before it." }),
  ];
}
