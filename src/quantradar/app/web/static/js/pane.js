// The pane: what is selected, read in full. It stands at the right of a wide screen; on a phone it comes up from below
// and is pulled down again.

import { h } from "./dom.js";

const root = document.documentElement;
const pane = document.getElementById("pane");
const page = document.getElementById("page");
const scrim = document.getElementById("scrim");
const grab = document.getElementById("grab");
const phone = window.matchMedia("(max-width: 860px)");
const narrow = window.matchMedia("(max-width: 1359px)");
let came = null; // where the focus was before it opened
let gone = null; // what to do when it closes

export const isOpen = () => pane.classList.contains("open");

/** Show `nodes`; `closed()` is called when the reader is done with them. */
export function show(nodes, { closed = null } = {}) {
  page.replaceChildren(...[nodes].flat(Infinity).filter((n) => n instanceof Node));
  page.scrollTop = 0;
  if (!isOpen()) came = document.activeElement;
  gone = closed;
  pane.style.removeProperty("translate");
  pane.classList.add("open");
  root.classList.add("reading");
  scrim.hidden = !narrow.matches;
  if (phone.matches) page.focus({ preventScroll: true });
}

export function close() {
  if (!isOpen()) return;
  pane.style.removeProperty("translate");
  pane.style.removeProperty("transition");
  pane.classList.remove("open");
  root.classList.remove("reading");
  scrim.hidden = true;
  gone?.();
  gone = null;
  if (came && came.isConnected) came.focus({ preventScroll: true });
}

export const blank = (text) => show([h("p", { class: "soft", text })]);

document.getElementById("pane-close").addEventListener("click", close);
scrim.addEventListener("click", close);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !document.querySelector("dialog[open]")) close();
});
narrow.addEventListener("change", close);

// pulled down by the finger: it follows, and closes when it was pulled far or fast
grab.addEventListener("pointerdown", (e) => {
  const [from, at] = [e.clientY, e.timeStamp];
  grab.setPointerCapture(e.pointerId);
  pane.style.setProperty("transition", "none");
  const move = (m) => pane.style.setProperty("translate", `0 ${Math.max(0, m.clientY - from)}px`);
  const end = (u) => {
    grab.removeEventListener("pointermove", move);
    pane.style.removeProperty("transition");
    const [far, speed] = [u.clientY - from, (u.clientY - from) / Math.max(1, u.timeStamp - at)];
    if (far > 140 || speed > 0.6) close();
    else pane.style.removeProperty("translate");
  };
  grab.addEventListener("pointermove", move);
  grab.addEventListener("pointerup", end, { once: true });
  grab.addEventListener("pointercancel", end, { once: true });
});
