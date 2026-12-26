// Glass that bends what lies behind it. Chromium takes an SVG filter as a backdrop: each pane gets a displacement map of
// its own size, worked out from how a ray enters a rounded edge of glass (Snell's law). Every other browser shows the
// frosted glass of the stylesheet, and so does anyone who asked for less transparency or fewer effects.

import { svg } from "./dom.js";

const THICK = 26; // of the glass, in pixels
const INDEX = 1.5; // how strongly glass bends light
const defs = document.getElementById("lenses");
const able = /\bChrome\/\d+/.test(navigator.userAgent) && !window.matchMedia("(prefers-reduced-transparency: reduce)").matches;
const maps = new Map(); // size and corners -> the picture of a lens, which panes of one size share
let made = 0;

/** How far a ray that enters `t` of the way from the edge to the flat part lands from where it would have. */
const height = (t) => (1 - (1 - t) ** 4) ** 0.25;
function bend(t, edge) {
  const e = 0.002;
  const slope = ((height(Math.min(1, t + e)) - height(Math.max(0, t - e))) / (2 * e)) * (THICK / edge);
  const enters = Math.atan(slope);
  return Math.tan(enters - Math.asin(Math.sin(enters) / INDEX)) * (height(t) * THICK + 6);
}

/** The lens of a pane: red says how far to look aside, green how far up or down; the middle grey is straight ahead. */
function lens(w, h, corner) {
  const key = `${w} ${h} ${corner}`;
  if (maps.has(key)) return maps.get(key);
  const edge = Math.max(8, Math.min(22, Math.min(w, h) / 2.6));
  const steps = Array.from({ length: 65 }, (_, i) => bend(Math.max(i / 64, 0.02), edge));
  const most = Math.max(...steps);
  const canvas = document.createElement("canvas");
  [canvas.width, canvas.height] = [w, h];
  const ctx = canvas.getContext("2d");
  const image = ctx.createImageData(w, h);
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const [px, py] = [x + 0.5 - w / 2, y + 0.5 - h / 2];
      const [qx, qy] = [Math.abs(px) - (w / 2 - corner), Math.abs(py) - (h / 2 - corner)];
      let [nx, ny, inside] = [0, 0, 0];
      if (qx > 0 && qy > 0) {
        const far = Math.hypot(qx, qy);
        [nx, ny, inside] = [(qx / far) * Math.sign(px), (qy / far) * Math.sign(py), corner - far];
      } else if (qx > qy) [nx, inside] = [Math.sign(px), w / 2 - Math.abs(px)];
      else [ny, inside] = [Math.sign(py), h / 2 - Math.abs(py)];
      const share = inside >= edge || inside < 0 ? 0 : steps[Math.round((inside / edge) * 64)] / most;
      const i = (y * w + x) * 4;
      image.data[i] = 128 - nx * share * 127;
      image.data[i + 1] = 128 - ny * share * 127;
      image.data[i + 2] = 128;
      image.data[i + 3] = 255;
    }
  }
  ctx.putImageData(image, 0, 0);
  const out = { url: canvas.toDataURL(), scale: most * 2 };
  maps.set(key, out);
  return out;
}

const fit = new ResizeObserver((seen) => {
  for (const { target } of seen) shape(target);
});

function shape(el) {
  const [w, h] = [el.offsetWidth, el.offsetHeight];
  if (!w || !h || w * h > 260000) return;
  const corner = Math.min(parseFloat(window.getComputedStyle(el).borderTopLeftRadius) || 0, w / 2, h / 2);
  const { url, scale } = lens(w, h, corner);
  const id = `lens-${++made}`;
  const blur = el.dataset.blur || "1.6";
  const filter = svg(
    "filter",
    { id, x: 0, y: 0, width: w, height: h, filterUnits: "userSpaceOnUse", primitiveUnits: "userSpaceOnUse", "color-interpolation-filters": "sRGB" },
    svg("feGaussianBlur", { in: "SourceGraphic", stdDeviation: blur, result: "soft" }),
    svg("feImage", { href: url, x: 0, y: 0, width: w, height: h, preserveAspectRatio: "none", result: "map" }),
    svg("feDisplacementMap", { in: "soft", in2: "map", scale, xChannelSelector: "R", yChannelSelector: "G", result: "bent" }),
    svg("feColorMatrix", { in: "bent", type: "saturate", values: "1.45" }),
  );
  document.getElementById(el.dataset.lens || "")?.remove();
  defs.append(filter);
  el.dataset.lens = id;
  el.style.setProperty("--lens", `url(#${id})`); // only now: a filter that is not there yet draws nothing at all
  el.classList.add("bent");
}

/** Make a lens of every `.lens` in `root`. */
export function cut(root = document) {
  if (!able) return;
  for (const el of root.querySelectorAll(".lens")) {
    if (el.dataset.cut) continue;
    el.dataset.cut = "yes";
    fit.observe(el);
  }
}

/** Forget the lenses of what is no longer on the page. */
export function sweep() {
  const used = new Set([...document.querySelectorAll("[data-lens]")].map((el) => el.dataset.lens));
  for (const filter of [...defs.children]) if (!used.has(filter.id)) filter.remove();
}

// The light on a pane follows the pointer that is over it.
document.addEventListener(
  "pointermove",
  (e) => {
    const pane = e.target instanceof Element ? e.target.closest(".glass") : null;
    if (!pane) return;
    const box = pane.getBoundingClientRect();
    pane.style.setProperty("--px", `${Math.round(e.clientX - box.left)}px`);
    pane.style.setProperty("--py", `${Math.round(e.clientY - box.top)}px`);
  },
  { passive: true },
);
