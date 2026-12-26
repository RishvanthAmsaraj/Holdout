// When New York's exchange is shut or closes early, by its standing rules. A day it decides on by itself, such as one of
// mourning, is not known here.

const DAY = 86400000;
const plain = (t) => new Date(t).toISOString().slice(0, 10);
const weekday = (t) => new Date(t).getUTCDay();

/** The nth weekday (Monday is 1) of a month, or the last one before the month `m` for n = 0. */
function nth(y, m, day, n) {
  const first = Date.UTC(y, m - 1, 1);
  return first + (((day - weekday(first) + 7) % 7) + (n - 1) * 7) * DAY;
}

/** Easter Sunday, by the Gregorian rule. */
function easter(y) {
  const [a, b, c] = [y % 19, Math.floor(y / 100), y % 100];
  const h = (19 * a + b - Math.floor(b / 4) - Math.floor((b - Math.floor((b + 8) / 25) + 1) / 3) + 15) % 30;
  const l = (32 + 2 * (b % 4) + 2 * Math.floor(c / 4) - h - (c % 4)) % 7;
  const n = h + l - 7 * Math.floor((a + 11 * h + 22 * l) / 451) + 114;
  return Date.UTC(y, Math.floor(n / 31) - 1, (n % 31) + 1);
}

function year(y) {
  const [shut, early] = [new Map(), new Set()];
  const dated = (name, m, d, evening = false) => {
    const [t, w] = [Date.UTC(y, m - 1, d), weekday(Date.UTC(y, m - 1, d))];
    if (w !== 6) shut.set(plain(w === 0 ? t + DAY : t), name);
    else if (m > 1) shut.set(plain(t - DAY), name); // but not the last day of a year, when the books are closed
    if (evening && w > 1 && w < 6) early.add(plain(t - DAY));
  };
  dated("New Year's Day", 1, 1);
  shut.set(plain(nth(y, 1, 1, 3)), "MLK Day");
  shut.set(plain(nth(y, 2, 1, 3)), "Washington's Birthday");
  shut.set(plain(easter(y) - 2 * DAY), "Good Friday");
  shut.set(plain(nth(y, 6, 1, 0)), "Memorial Day");
  dated("Juneteenth", 6, 19);
  dated("Independence Day", 7, 4, true);
  shut.set(plain(nth(y, 9, 1, 1)), "Labor Day");
  const thanks = nth(y, 11, 4, 4);
  shut.set(plain(thanks), "Thanksgiving");
  early.add(plain(thanks + DAY));
  dated("Christmas", 12, 25, true);
  return { shut, early };
}

const years = new Map();
const of = (day) => {
  const y = Number(day.slice(0, 4));
  if (!years.has(y)) years.set(y, year(y));
  return years.get(y);
};

/** What the exchange is shut for on a day like "2026-12-25", or null. */
export const holiday = (day) => of(day).shut.get(day) ?? null;

/** The minute of the day its session ends: 16:00, or 13:00 on the few short days. */
export const closing = (day) => (of(day).early.has(day) ? 780 : 960);
