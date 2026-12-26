// The shell: places and their pages, what the desk is doing, how it looks, the token, the finder and the halt. Each page
// is a module in views/ that exports `render(root, desk)` and may return a function that refreshes it.

import { ApiError, get, setToken } from "./api.js";
import { dropFor, h } from "./dom.js";
import { initFinder } from "./finder.js";
import { capital, clock } from "./format.js";
import { cut, sweep } from "./glass.js";
import { icon } from "./icons.js";
import * as pane from "./pane.js";
import { daylight, newYork, paint, session } from "./sky.js";
import { render as calendar } from "./views/calendar.js";
import { render as home } from "./views/home.js";
import { render as journal } from "./views/journal.js";
import { render as lab } from "./views/lab.js";
import { addSymbols, render as markets } from "./views/markets.js";
import { render as orders } from "./views/orders.js";
import { render as radar } from "./views/radar.js";
import { render as record } from "./views/record.js";
import { initHalt, render as risk } from "./views/risk.js";
import { render as settings } from "./views/settings.js";
import { render as strategies } from "./views/strategies.js";

const PAGES = { home, markets, radar, lab, strategies, orders, risk, journal, calendar, record, settings };
const PLACES = [
  { name: "Home", mark: "home", pages: [["home", "Home", "home"]] },
  { name: "Markets", mark: "markets", pages: [["markets", "Prices", "markets"], ["radar", "Radar", "radar"]] },
  { name: "Research", mark: "research", pages: [["lab", "Lab", "research"], ["strategies", "Strategies", "strategies"]] },
  { name: "Trading", mark: "trading", pages: [["orders", "Orders", "trading"], ["risk", "Risk", "risk"]] },
  { name: "Journal", mark: "journal", pages: [["journal", "Trades", "journal"], ["calendar", "Calendar", "calendar"], ["record", "Record", "record"]] },
];
const LOOKS = { theme: ["dark", "light", "window"], colours: ["usual", "safe"], glass: ["clear", "solid"] };
const REFRESH_MS = 15000;
const root = document.documentElement;
const $ = (id) => document.getElementById(id);
const work = $("work");
const banner = $("banner");
let visit = null; // the page on screen: { name, arg, leave, refresh }, a new object each time one opens
let handed = {}; // what one page passes to the next
const last = {}; // the page each place was left on

// ---------------------------------------------------------------- how it looks
function remembered(key, otherwise) {
  try {
    return window.localStorage.getItem(`holdout.${key}`) || otherwise;
  } catch {
    return otherwise;
  }
}

/** Set `name` (a key of LOOKS) and remember it; without a value, what is set. */
function look(name, value) {
  if (value === undefined) return remembered(name, LOOKS[name][0]);
  try {
    window.localStorage.setItem(`holdout.${name}`, value);
  } catch {
    /* not remembered */
  }
  dress();
  show(); // the charts take their colours when they are drawn
}

let worn = null; // the theme that is on
function dress() {
  const theme = remembered("theme", "dark");
  worn = theme === "window" ? (daylight() ? "light" : "dark") : theme;
  root.dataset.theme = worn;
  root.dataset.colours = remembered("colours", "usual");
  root.dataset.glass = remembered("glass", "clear");
  paint(root.dataset.theme);
}

/** A grain finer than the eye resolves: without it a dark sky shows its steps. */
function grain() {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 160;
  const ctx = canvas.getContext("2d");
  const image = ctx.createImageData(160, 160);
  for (let i = 0; i < image.data.length; i += 4) {
    image.data[i] = image.data[i + 1] = image.data[i + 2] = Math.random() * 255;
    image.data[i + 3] = 13;
  }
  ctx.putImageData(image, 0, 0);
  root.style.setProperty("--grain", `url(${canvas.toDataURL()})`);
}

// ---------------------------------------------------------------- trouble
function say(message) {
  banner.textContent = message;
  banner.hidden = !message;
}

/** The result of `fn`, or null after telling the reader what went wrong. */
async function guarded(fn) {
  try {
    const result = await fn();
    say("");
    offered = false;
    return result;
  } catch (err) {
    if (err?.name === "AbortError") return null; // a halt took its place
    if (err instanceof ApiError && err.status === 401) askToken();
    else say(err instanceof ApiError ? `The server says: ${err.message}` : "The server cannot be reached. Is “quantradar app serve” still running?");
    return null;
  }
}

let offered = false; // a token was just given: asked again, it was not the right one
function askToken() {
  const dialog = $("token-dialog");
  $("token-wrong").hidden = !offered;
  if (!dialog.open) dialog.showModal();
}

function initToken() {
  const [dialog, input] = [$("token-dialog"), $("token-input")];
  dialog.addEventListener("close", () => {
    if (dialog.returnValue !== "ok" || input.value.length < 24) return;
    setToken(input.value);
    offered = true;
    input.value = "";
    show();
  });
}

// ---------------------------------------------------------------- what the desk is doing
async function status() {
  const r = await guarded(() => get("risk"));
  if (!r) return;
  const halted = Boolean(r.kill_switch?.engaged);
  root.classList.toggle("halted", halted);
  $("mode").textContent = halted ? "Trading is halted" : `${capital(String(r.mode).toLowerCase())} mode`;
  $("mode").className = halted || r.mode === "LIVE" ? "down" : "";
  $("halt-words").textContent = halted ? "Halted" : "Halt trading";
  const now = newYork();
  $("session").textContent = `New York ${now.time}, ${session(now)}`;
  $("session").title = "By the clock and the exchange's regular holidays";
  $("updated").textContent = `Updated ${clock(new Date().toISOString())}`;
}

// ---------------------------------------------------------------- places
const placeOf = (page) => PLACES.find((p) => p.pages.some(([id]) => id === page));

function drawPlaces() {
  $("places").append(
    ...PLACES.flatMap((p) => [
      p.pages.length > 1 ? h("h2", { text: p.name }) : null,
      ...p.pages.map(([id, name, mark]) => h("a", { href: `#${id}`, dataset: { page: id } }, icon(mark), name)),
    ]).filter(Boolean),
  );
  const dock = $("dock");
  dock.append(...PLACES.map((p) => h("a", { href: `#${p.pages[0][0]}`, draggable: "false" }, icon(p.mark), p.name)));
  const { drop, move } = dropFor(dock);
  const links = [...dock.querySelectorAll("a")];
  const arrive = (i) => {
    const place = PLACES[i];
    const here = placeOf(visit?.name) === place;
    const page = here ? place.pages[0][0] : last[place.name] || place.pages[0][0];
    if (window.location.hash === `#${page}`) window.scrollTo({ top: 0, behavior: "smooth" });
    else window.location.hash = page;
  };
  links.forEach((a, i) => a.addEventListener("click", (e) => (e.preventDefault(), arrive(i))));

  // the drop can be dragged along the dock, and lands on the nearest place
  let held = null;
  const nearest = (x) => links.reduce((best, a, i) => (Math.abs(a.offsetLeft + a.offsetWidth / 2 - x) < Math.abs(links[best].offsetLeft + links[best].offsetWidth / 2 - x) ? i : best), 0);
  const follow = (e) => {
    const x = e.clientX - dock.getBoundingClientRect().left;
    const width = links[0].offsetWidth;
    held = nearest(x);
    dock.style.setProperty("--drop-x", `${Math.max(4, Math.min(x - width / 2, dock.clientWidth - width - 4))}px`);
    dock.style.setProperty("--drop-w", `${width}px`);
  };
  dock.addEventListener("pointerdown", (e) => {
    if (e.button) return;
    dock.setPointerCapture(e.pointerId);
    drop.hidden = false;
    drop.classList.add("held-down");
    follow(e);
  });
  dock.addEventListener("pointermove", (e) => held !== null && follow(e));
  const release = (e) => {
    if (held === null) return;
    const i = held;
    held = null;
    drop.classList.remove("held-down");
    if (e.type === "pointerup") arrive(i);
    window.setTimeout(move, 30);
  };
  dock.addEventListener("pointerup", release);
  dock.addEventListener("pointercancel", release);
  return move;
}

let moveDock = () => {};
let moveSubs = () => {};

/** Mark where the reader is, on the side, in the dock and among the pages of the place. */
function mark(name) {
  const place = placeOf(name);
  if (place) last[place.name] = name;
  for (const a of $("places").querySelectorAll("a")) current(a, a.dataset.page === name);
  [...$("dock").querySelectorAll("a")].forEach((a, i) => current(a, PLACES[i] === place));
  current($("settings-btn"), name === "settings");
  const subs = $("subs");
  const pages = place && place.pages.length > 1 ? place.pages : [];
  subs.hidden = !pages.length;
  if (subs.dataset.place !== place?.name) {
    subs.dataset.place = place?.name || "";
    subs.replaceChildren(...pages.map(([id, label]) => h("a", { href: `#${id}`, text: label, dataset: { page: id } })));
    moveSubs = pages.length ? dropFor(subs).move : () => {};
  }
  for (const a of subs.querySelectorAll("a")) current(a, a.dataset.page === name);
  moveSubs();
  moveDock();
}
const current = (a, on) => (on ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"));

// ---------------------------------------------------------------- pages
/** Go to a page, with what it is about (`arg`, kept in the address) and what it is handed besides. */
function go(page, arg = "", what = {}) {
  handed = what;
  const hash = `#${page}${arg === "" ? "" : `/${encodeURIComponent(arg)}`}`;
  if (window.location.hash === hash) show();
  else window.location.hash = hash;
}

/** What a page gets besides its root. */
function deskFor(mine) {
  return {
    arg: mine.arg,
    go,
    guarded,
    look,
    alive: () => visit === mine, // an answer that comes after the reader has moved on draws over nothing
    onLeave: (fn) => {
      if (visit !== mine) fn();
      else mine.leaving.push(fn);
    },
    take: (key) => {
      const value = handed[key];
      delete handed[key];
      return value;
    },
    /** What stands over the page: its name, a line beside it, and on a phone the way back. */
    title: (name, line = "", { back = null, quiet = false } = {}) => {
      if (visit !== mine) return;
      $("title").classList.toggle("quiet", quiet); // the page has a larger thing to say than its name
      $("title").replaceChildren(
        ...[back ? h("button", { class: "back", type: "button", "aria-label": "Back", on: { click: back } }, icon("back")) : null, h("h1", { text: name }), line ? h("p", {}, line) : null].filter(Boolean),
      );
      document.title = `Holdout, ${name}`;
    },
    glass: () => cut(work),
  };
}

function show() {
  const [name, ...rest] = window.location.hash.slice(1).split("/");
  const page = PAGES[name] ? name : "home";
  for (const fn of visit?.leaving || []) fn();
  const mine = (visit = { name: page, arg: rest.length ? decodeURIComponent(rest.join("/")) : "", leaving: [], refresh: null });
  mark(page);
  pane.close();
  window.scrollTo(0, 0);
  PAGES[page](work, deskFor(mine))
    .then((refresh) => {
      if (visit !== mine) return;
      mine.refresh = refresh;
      cut(work);
      sweep();
    })
    .catch((err) => {
      if (visit === mine) work.replaceChildren(h("p", { class: "empty", text: `This page could not be drawn: ${err.message || err}` }));
    });
  status();
}

async function entries() {
  const pages = PLACES.flatMap((p) => p.pages.map(([id, name, mark_]) => ({ name, note: p.pages.length > 1 ? p.name : "", group: "Pages", mark: mark_, go: () => go(id) })));
  const halted = root.classList.contains("halted");
  const theme = root.dataset.theme === "dark" ? "light" : "dark";
  const acts = [
    { name: "Test a strategy", note: "Lab", group: "To do", mark: "run", go: () => go("lab") },
    { name: "Add symbols", note: "fetch their prices", group: "To do", mark: "plus", go: () => addSymbols(deskFor(visit)) },
    { name: "Rehearse an order", note: "what the risk engine would say", group: "To do", mark: "trading", go: () => go("orders", "", { rehearse: {} }) },
    halted ? null : { name: "Halt trading", note: "cancels open orders", group: "To do", mark: "halt", go: () => $("halt-btn").click() },
    { name: `Use the ${theme} theme`, note: "", group: "To do", mark: "settings", go: () => look("theme", theme) },
    { name: "Settings", note: "look, data, keys", group: "Pages", mark: "settings", go: () => go("settings") },
  ].filter(Boolean);
  const [market, tests] = await Promise.all([get("market/symbols").catch(() => ({ symbols: [] })), get("lab/strategies").catch(() => ({ strategies: [] }))]);
  return [
    ...acts.slice(0, -1),
    ...market.symbols.map((s) => ({ name: s.symbol, note: s.quantity ? "held" : "", group: "Symbols", mark: "markets", go: () => go("markets", s.symbol) })),
    ...tests.strategies.map((s) => ({ name: capital(s.id.replaceAll("_", " ")), note: "test it", group: "Strategies", mark: "research", go: () => go("lab", "", { strategy: s.id }) })),
    ...pages,
    acts.at(-1),
  ];
}

// ---------------------------------------------------------------- begin
grain();
dress();
new MutationObserver(() => root.dataset.theme === worn || dress()).observe(root, { attributeFilter: ["data-theme"] }); // a frame around it may set its own
moveDock = drawPlaces();
initToken();
initFinder(entries);
initHalt({
  guarded,
  done: (told) => go("risk", "", { told }), // the first thing to see is that it is halted, and what is left
});
for (const el of document.querySelectorAll("[data-close]")) el.addEventListener("click", () => el.closest("dialog").close(""));
cut();
window.addEventListener("hashchange", show);
window.addEventListener("scroll", () => root.classList.toggle("scrolled", window.scrollY > 12), { passive: true });
window.setInterval(dress, 60000);
window.setInterval(() => {
  if (document.hidden) return;
  status();
  visit?.refresh?.().catch(() => {}); // `status` has said it if the server is gone
}, REFRESH_MS);
show();
