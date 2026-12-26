// DOM helpers. Everything is built with createElement and textContent: no HTML string is ever parsed, so text from the
// radar (which comes from the internet) can only ever be shown as text.

const SVG = "http://www.w3.org/2000/svg";

/**
 * Build an element. `attrs` keys: `class`, `text`, `dataset` (object), `on` (event -> handler), `style` (property ->
 * value, set one by one, which the content policy allows); any other key is set as an attribute. Children may be nodes,
 * strings (as text), arrays, null, undefined or false.
 */
export function h(tag, attrs = {}, ...children) {
  return fill(document.createElement(tag), attrs, children);
}

export function svg(tag, attrs = {}, ...children) {
  return fill(document.createElementNS(SVG, tag), attrs, children);
}

function fill(el, attrs, children) {
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.setAttribute("class", value);
    else if (key === "text") el.textContent = String(value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key === "style") for (const [name, v] of Object.entries(value)) el.style.setProperty(name, v);
    else if (key === "on") for (const [event, fn] of Object.entries(value)) el.addEventListener(event, fn);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false || child === "") continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

/** A sheet to read from: `title`, what is said beside it, what stands at its right, and what it holds. */
export function sheet({ title, say, tools, cls = "", label }, ...children) {
  const top = title || tools ? h("header", {}, title ? h("h2", { text: title }) : null, say ? h("span", { class: "soft" }, say) : null, tools ? h("div", { class: "last" }, tools) : null) : null;
  return h("section", { class: `sheet ${cls}`.trim(), "aria-label": label || title }, top, ...children);
}

/**
 * A table whose rows open. `columns`: { label, value: row => node or text, num (a figure, to the right), slim (left out
 * on a phone), clip (takes the room that is left there), fill (does so everywhere), sort: row => number or text }.
 * `open(row)` shows a row in full. The result has `el`, `add(rows, { first })`, `select(key)`, `first()` and `size()`;
 * arrow keys move from row to row, and a click on a heading sorts what is there.
 */
export function table(columns, { key, open, label }) {
  const body = h("tbody");
  const known = new Map();
  let current = null;
  const kind = (c) => [c.num && "num", c.slim && "slim", c.fill && "fill", c.clip && "clip"].filter(Boolean).join(" ") || null;

  const select = (k, { quietly = false } = {}) => {
    const next = known.get(k);
    if (!next) return false;
    release();
    current = next;
    next.tr.classList.add("chosen");
    next.tr.tabIndex = 0;
    next.tr.setAttribute("aria-selected", "true");
    if (!quietly) open(next.row);
    return true;
  };
  const release = () => {
    if (!current) return;
    current.tr.classList.remove("chosen");
    current.tr.removeAttribute("aria-selected");
    current = null;
  };
  const build = (row) => {
    const tr = h(
      "tr",
      open ? { tabindex: known.size ? "-1" : "0", on: { click: () => select(key(row)) } } : {},
      columns.map((c) => h("td", { class: kind(c) }, c.value(row))),
    );
    known.set(key(row), { row, tr });
    return tr;
  };
  if (open) {
    body.addEventListener("keydown", (e) => {
      const step = { ArrowDown: "nextElementSibling", ArrowUp: "previousElementSibling" }[e.key];
      const row = e.target.closest("tr");
      if (!row || (!step && e.key !== "Enter")) return;
      e.preventDefault();
      (step ? row[step] || row : row).click();
      if (step && row[step]) row[step].focus();
    });
  }
  const sortBy = (c, th) => {
    const down = th.getAttribute("aria-sort") !== "descending";
    for (const other of th.parentNode.children) other.removeAttribute("aria-sort");
    th.setAttribute("aria-sort", down ? "descending" : "ascending");
    const rows = [...known.values()].map((k) => [c.sort(k.row), k.tr]);
    const order = (a, b) => (a === b ? 0 : a === null || a === undefined ? 1 : b === null || b === undefined ? -1 : (a < b ? 1 : -1) * (down ? 1 : -1));
    body.append(...rows.sort((a, b) => order(a[0], b[0])).map(([, tr]) => tr));
  };
  const head = columns.map((c) => {
    const th = h("th", { class: kind(c), scope: "col" }, c.sort ? h("button", { type: "button", text: c.label }) : c.label);
    if (c.sort) th.firstChild.addEventListener("click", () => sortBy(c, th));
    return th;
  });
  return {
    el: h("table", { class: "list", "aria-label": label }, h("thead", {}, h("tr", {}, head)), body),
    add: (rows, { first = false } = {}) => {
      const fresh = rows.filter((r) => !known.has(key(r))).map(build);
      if (first) body.prepend(...fresh);
      else body.append(...fresh);
      return fresh;
    },
    select,
    release,
    first: () => known.values().next().value?.row,
    size: () => known.size,
  };
}

/** The drop of a segmented control or the dock: `move()` runs it to what is chosen. */
export function dropFor(host) {
  const drop = h("span", { class: "drop still", "aria-hidden": "true" });
  host.prepend(drop);
  const move = () => {
    const on = host.querySelector('[aria-pressed="true"], [aria-current="page"]');
    drop.hidden = !on;
    if (!on || !on.offsetWidth) return;
    host.style.setProperty("--drop-x", `${on.offsetLeft}px`);
    host.style.setProperty("--drop-w", `${on.offsetWidth}px`);
    window.requestAnimationFrame(() => drop.classList.remove("still"));
  };
  new ResizeObserver(move).observe(host);
  return { drop, move };
}

/** One of a few. `options`: [value, label]. `glass`: it floats over something. */
export function picks(options, chosen, onPick, label, { glass = false } = {}) {
  const buttons = options.map(([value, text]) =>
    h("button", {
      type: "button",
      text,
      "aria-pressed": String(value === chosen),
      on: {
        click: (e) => {
          for (const b of buttons) b.setAttribute("aria-pressed", String(b === e.currentTarget));
          move();
          onPick(value);
        },
      },
    }),
  );
  const host = h("div", { class: `seg${glass ? " glass lens" : ""}`, role: "group", "aria-label": label }, buttons);
  const { move } = dropFor(host);
  return host;
}

/** Something that is on or off. */
export function chip(text, on, onTurn, attrs = {}) {
  const el = h("button", { class: "chip", type: "button", "aria-pressed": String(on), ...attrs }, text);
  el.addEventListener("click", () => {
    const next = el.getAttribute("aria-pressed") !== "true";
    el.setAttribute("aria-pressed", String(next));
    onTurn(next);
  });
  return el;
}

export const button = (text, onClick, { cls = "plain", mark = null, ...attrs } = {}) => h("button", { class: `btn ${cls}`, type: "button", ...attrs, on: { click: onClick } }, mark, text);

/** A command for the terminal: a click copies it. */
export function command(text) {
  const el = h("button", { class: "command", type: "button", title: "Copy it" }, h("code", { text }));
  el.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(text);
      el.dataset.said = "Copied";
      window.setTimeout(() => delete el.dataset.said, 1400);
    } catch {
      window.getSelection()?.selectAllChildren(el); // no clipboard here: it is selected, to copy by hand
    }
  });
  return el;
}

/** Pairs of a name and a value: a list, or with `sum` a row of figures. */
export function facts(pairs, cls = "facts") {
  const parts = pairs.filter((p) => p && p[1] !== undefined).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]);
  return h("dl", { class: cls }, cls === "sum" ? parts.map((p) => h("div", {}, p)) : parts);
}

export function heading(text, aside) {
  return h("h2", {}, text, aside ? h("span", {}, aside) : null);
}

/** Save `rows` (objects) as a spreadsheet's text file. A cell that a spreadsheet would run is kept as text. */
export function saveTable(name, rows) {
  const columns = [...new Set(rows.flatMap((r) => Object.keys(r)))];
  const cell = (v) => {
    const text = v === null || v === undefined ? "" : String(v);
    const safe = typeof v === "string" && /^[=+\-@\t\r]/.test(text) ? `'${text}` : text;
    return /[",\n\r]/.test(safe) ? `"${safe.replaceAll('"', '""')}"` : safe;
  };
  const text = [columns.join(","), ...rows.map((r) => columns.map((c) => cell(r[c])).join(","))].join("\r\n");
  saveFile(`${name}.csv`, new Blob([text], { type: "text/csv" }));
}

export function saveFile(name, blob) {
  const url = URL.createObjectURL(blob);
  h("a", { href: url, download: name }).click();
  window.setTimeout(() => URL.revokeObjectURL(url), 5000);
}
