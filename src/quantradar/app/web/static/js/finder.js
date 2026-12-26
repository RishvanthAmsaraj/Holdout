// The finder: press "/" or Ctrl K anywhere, type a few letters of a symbol, a page or something to do, press Enter.

import { h } from "./dom.js";
import { icon } from "./icons.js";

const dialog = document.getElementById("finder");
const input = document.getElementById("finder-input");
const list = document.getElementById("finder-list");
let entries = [];
let found = [];
let at = 0;

/** `find()` gives what there is: [{ name, note, group, mark, go }]. */
export function initFinder(find) {
  const open = async () => {
    if (document.querySelector("dialog[open]")) return;
    input.value = "";
    at = 0;
    dialog.showModal();
    draw();
    entries = await find();
    draw();
  };
  for (const id of ["find-btn", "dock-find"]) document.getElementById(id).addEventListener("click", open);
  document.addEventListener("keydown", (e) => {
    const chord = e.key.toLowerCase() === "k" && (e.ctrlKey || e.metaKey);
    const slash = e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.target.closest("input, select, textarea");
    if (!chord && !slash) return;
    e.preventDefault();
    open();
  });
  input.addEventListener("input", () => {
    at = 0;
    draw();
  });
  input.addEventListener("keydown", (e) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (step) {
      e.preventDefault();
      at = Math.max(0, Math.min(at + step, found.length - 1));
      draw();
    } else if (e.key === "Enter") {
      e.preventDefault();
      choose(found[at]);
    }
  });
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog) dialog.close();
  });
}

function choose(entry) {
  if (!entry) return;
  dialog.close();
  entry.go();
}

/** 0 for a name that starts so, 1 for a word of it that does, 2 for letters inside it, 9 for none. */
function rank(entry, typed) {
  const name = entry.name.toLowerCase();
  if (name.startsWith(typed)) return 0;
  if (name.split(/\s+/).some((w) => w.startsWith(typed))) return 1;
  return name.includes(typed) || (typed.length > 2 && entry.note.toLowerCase().includes(typed)) ? 2 : 9;
}

function draw() {
  const typed = input.value.trim().toLowerCase();
  found = entries
    .map((e, i) => ({ ...e, i, rank: rank(e, typed) }))
    .filter((e) => e.rank < 9)
    .sort((a, b) => (typed ? a.rank - b.rank : 0) || a.i - b.i)
    .slice(0, 40);
  let group = null;
  const rows = [];
  found.forEach((e, i) => {
    if (!typed && e.group !== group) rows.push(h("li", { class: "group", role: "presentation", text: (group = e.group) }));
    rows.push(h("li", { id: `found-${i}`, role: "option", "aria-selected": String(i === at), on: { click: () => choose(e) } }, icon(e.mark), e.name, h("span", { text: e.note })));
  });
  list.replaceChildren(...rows);
  if (!found.length && entries.length) list.append(h("li", { class: "group", text: `Nothing here is called “${input.value}”.` }));
  input.setAttribute("aria-activedescendant", found.length ? `found-${at}` : "");
  document.getElementById(`found-${at}`)?.scrollIntoView({ block: "nearest" });
}
