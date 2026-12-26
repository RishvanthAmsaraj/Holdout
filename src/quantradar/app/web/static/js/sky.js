// The sky behind the glass is New York's, by the exchange's clock: dawn before the open, day in the session, dusk after
// the close. The light on every pane comes from where the sun stands.

import { closing, holiday } from "./exchange.js";

const root = document.documentElement;

// minutes since midnight: four colours from the zenith down to the horizon, and the light
const DARK = [
  [0, "#04060d", "#080e1d", "#0e182d", "#182641", "#7d9be0", 0.16],
  [310, "#04060d", "#080e1d", "#101a31", "#1f2b4a", "#8fa4e6", 0.16],
  [400, "#070b18", "#111a35", "#2a2c50", "#6a4a60", "#ffb08a", 0.26],
  [480, "#091326", "#142746", "#2b4668", "#7d6a68", "#ffcf9c", 0.28],
  [570, "#08172e", "#103055", "#1d4d7a", "#3f7597", "#d7e9ff", 0.24],
  [780, "#081932", "#0f355e", "#1a5583", "#3d7fa3", "#e2f0ff", 0.24],
  [945, "#0a162c", "#183055", "#3c4a72", "#94694f", "#ffc07e", 0.32],
  [1050, "#080d1f", "#1b1a3a", "#47294c", "#8d483d", "#ff9560", 0.32],
  [1150, "#05080f", "#0c1229", "#1a2041", "#352f57", "#a99bf0", 0.18],
  [1260, "#04060d", "#080e1d", "#0e182d", "#182641", "#7d9be0", 0.16],
  [1440, "#04060d", "#080e1d", "#0e182d", "#182641", "#7d9be0", 0.16],
];
const LIGHT = [
  [0, "#b7c4dc", "#c9d3e6", "#dae1ee", "#e8ebf2", "#ffffff", 0.5],
  [330, "#b7c4dc", "#c9d3e6", "#dde2ee", "#eceaf0", "#ffffff", 0.5],
  [420, "#adc3e4", "#c9d5ec", "#ecd9d9", "#fbe0c9", "#fff1dd", 0.8],
  [570, "#9fc3ec", "#bdd7f4", "#d8e8f9", "#eff5fb", "#ffffff", 0.9],
  [780, "#97c0ee", "#b8d5f5", "#d5e7fa", "#eef5fc", "#ffffff", 0.95],
  [945, "#a9c1e6", "#ccd4ea", "#f0dcc8", "#fde0b4", "#fff0cf", 0.9],
  [1050, "#a3aeda", "#c5bbde", "#e9c2cb", "#f9c9ac", "#ffe3c9", 0.8],
  [1170, "#adb8d6", "#c3cade", "#d6d9e6", "#e4e2ea", "#ffffff", 0.5],
  [1440, "#b7c4dc", "#c9d3e6", "#dae1ee", "#e8ebf2", "#ffffff", 0.5],
];
const TWO = "2-digit";
const CLOCK = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", weekday: "short", year: "numeric", month: TWO, day: TWO, hour: TWO, minute: TWO, hourCycle: "h23" });

/** New York's time, and whether the exchange is in its session: `shut` is the holiday it keeps, `until` when it closes. */
export function newYork(at = new Date()) {
  const part = Object.fromEntries(CLOCK.formatToParts(at).map((p) => [p.type, p.value]));
  const minutes = Number(part.hour) * 60 + Number(part.minute);
  const weekend = ["Sat", "Sun"].includes(part.weekday);
  const day = `${part.year}-${part.month}-${part.day}`;
  const [shut, until] = [holiday(day), closing(day)];
  return { time: `${part.hour}:${part.minute}`, minutes, weekend, shut, until, open: !weekend && !shut && minutes >= 570 && minutes < until };
}

/** What the session is doing, in words. */
export function session(now = newYork()) {
  if (now.open) return now.until < 960 ? "open until 13:00" : "open";
  if (now.weekend) return "closed for the weekend";
  if (now.shut) return `closed for ${now.shut}`;
  return now.minutes < 570 ? "not open yet" : "closed";
}

const channels = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
const between = (a, b, t) => `rgb(${channels(a).map((c, i) => Math.round(c + (channels(b)[i] - c) * t)).join(" ")})`;

/** Paint the sky for `theme` ("dark" or "light") at the minute it is. */
export function paint(theme, minutes = newYork().minutes) {
  const times = theme === "light" ? LIGHT : DARK;
  const next = times.findIndex(([at]) => at > minutes);
  const [a, b] = [times[next - 1], times[next]];
  const t = (minutes - a[0]) / (b[0] - a[0]);
  for (let i = 1; i <= 4; i++) root.style.setProperty(`--sky-${i}`, between(a[i], b[i], t));
  root.style.setProperty("--light", between(a[5], b[5], t));
  root.style.setProperty("--shine", String(a[6] + (b[6] - a[6]) * t));
  // the sun crosses from the left at six to the right at eighteen, the moon the other half of the day
  const day = minutes >= 360 && minutes < 1080;
  const across = day ? (minutes - 360) / 720 : (((minutes + 360) % 1440) / 720);
  const [x, y] = [8 + across * 84, 78 - Math.sin(across * Math.PI) * 66];
  root.style.setProperty("--sun-x", `${x}%`);
  root.style.setProperty("--sun-y", `${y}%`);
  root.style.setProperty("--sun-from", `${Math.round((Math.atan2(50 - y, x - 50) * -180) / Math.PI + 90)}deg`);
}

/** Is it day enough in New York for the light theme? */
export const daylight = (now = newYork()) => now.minutes >= 420 && now.minutes < 1050;
