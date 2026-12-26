// The API client: bearer token (kept in this tab only), JSON requests, and the radar WebSocket.

import { saveFile } from "./dom.js";

const TOKEN_KEY = "holdout.token";
let token = null;

try {
  token = window.sessionStorage.getItem(TOKEN_KEY);
} catch {
  token = null; // storage can be unavailable (privacy settings); the token then lives in memory only
}

export function hasToken() {
  return Boolean(token);
}

export function setToken(value) {
  token = value || null;
  try {
    if (token) window.sessionStorage.setItem(TOKEN_KEY, token);
    else window.sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    /* memory only */
  }
}

export class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
    this.status = status;
  }
}

function headers(extra = {}) {
  const out = { Accept: "application/json", ...extra };
  if (token) out.Authorization = `Bearer ${token}`;
  return out;
}

async function parse(response) {
  const text = await response.text();
  let body = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = text;
  }
  if (!response.ok) throw new ApiError(response.status, (body && body.detail) || response.statusText);
  return body;
}

const open = new Set(); // what is on its way: a browser keeps six connections to a server

/** `first`: drop everything else that is on its way, so that this does not wait for a connection. */
async function send(url, options, first = false) {
  const on = new AbortController();
  if (first) open.forEach((other) => other.abort());
  open.add(on);
  try {
    return await parse(await fetch(url, { ...options, credentials: "omit", cache: "no-store", signal: on.signal }));
  } finally {
    open.delete(on);
  }
}

/** GET /api/<path> with query parameters (arrays repeat the key; null/undefined/"" are left out). */
export async function get(path, params = {}) {
  const url = new URL(`/api/${path}`, window.location.origin);
  for (const [key, value] of Object.entries(params)) {
    for (const v of Array.isArray(value) ? value : [value]) {
      if (v !== null && v !== undefined && v !== "") url.searchParams.append(key, String(v));
    }
  }
  return send(url, { headers: headers() });
}

/** Save what /api/<path> answers as a file: a link could not send the token. */
export async function download(path, name) {
  const response = await fetch(`/api/${path}`, { headers: headers({ Accept: "*/*" }), credentials: "omit", cache: "no-store" });
  if (!response.ok) await parse(response);
  saveFile(name, await response.blob());
}

/** POST JSON to /api/<path>. */
export async function post(path, body, extraHeaders = {}, { first = false } = {}) {
  return send(`/api/${path}`, { method: "POST", headers: headers({ "Content-Type": "application/json", ...extraHeaders }), body: JSON.stringify(body) }, first);
}

/**
 * Follow /ws/radar. `onSignals(message)` gets each batch; `onState(state)` gets "live", "connecting" or
 * "closed: <why>". Reconnects with back-off; returns a function that stops it.
 */
export function followRadar(onSignals, onState) {
  let socket = null;
  let stopped = false;
  let delay = 1000;
  let timer = null;

  const connect = () => {
    if (stopped) return;
    onState("connecting");
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    socket = new WebSocket(`${scheme}://${window.location.host}/ws/radar`);
    socket.addEventListener("open", () => {
      if (token) socket.send(JSON.stringify({ token }));
    });
    socket.addEventListener("message", (event) => {
      delay = 1000;
      onState("live");
      try {
        onSignals(JSON.parse(event.data));
      } catch {
        /* a frame that is not JSON is ignored */
      }
    });
    socket.addEventListener("close", (event) => {
      if (stopped) return;
      onState(event.code === 1008 ? "closed: refused (token?)" : "closed: reconnecting");
      if (event.code === 1008) return; // policy violation: retrying would not help until the token changes
      timer = window.setTimeout(connect, delay);
      delay = Math.min(delay * 2, 30000);
    });
  };

  connect();
  return () => {
    stopped = true;
    if (timer) window.clearTimeout(timer);
    if (socket) socket.close();
  };
}
