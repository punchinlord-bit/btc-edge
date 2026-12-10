// Backend access. The dashboard API key is entered by the user and stored in
// this browser only (same localStorage slot as the main dashboard). Nothing is
// hard-coded, and no exchange credential ever reaches the browser.

const KEY_SLOT = "btcApiKey";
let BASE = ""; // "" = same origin as the page; set for a standalone embed

export function setBase(url) { BASE = (url || "").replace(/\/+$/, ""); }

export function getKey() {
  try { return localStorage.getItem(KEY_SLOT) || ""; } catch { return ""; }
}
export function setKey(k) {
  try { localStorage.setItem(KEY_SLOT, k); } catch { /* storage unavailable */ }
}

export class AuthError extends Error {}

export async function getJSON(path, params = {}, timeoutMs = 8000) {
  const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== null));
  const url = BASE + (q.toString() ? `${path}?${q}` : path);
  const headers = { Accept: "application/json" };
  const key = getKey();
  if (key) headers["X-API-Key"] = key;
  const r = await fetch(url, { headers, cache: "no-store", signal: AbortSignal.timeout(timeoutMs) });
  if (r.status === 401) throw new AuthError("unauthorized");
  if (!r.ok) throw new Error(`${path} → HTTP ${r.status}`);
  return r.json();
}

// Streaming client with exponential backoff + jitter. Calls handlers.onMessage
// for each frame and handlers.onState("open"|"closed"|"reconnecting").
export class TerminalStream {
  constructor(handlers) {
    this.h = handlers;
    this.attempt = 0;
    this.ws = null;
    this.closedByUser = false;
    this.lastSub = null;
  }
  url() {
    const origin = BASE ? new URL(BASE) : location;
    const proto = origin.protocol === "https:" ? "wss:" : "ws:";
    const key = getKey();
    return `${proto}//${origin.host}/ws/dead-reckoning${key ? `?key=${encodeURIComponent(key)}` : ""}`;
  }
  connect() {
    this.closedByUser = false;
    let ws;
    try { ws = new WebSocket(this.url()); } catch { this.retry(); return; }
    this.ws = ws;
    ws.onopen = () => {
      this.attempt = 0;
      this.h.onState("open");
      if (this.lastSub) ws.send(JSON.stringify(this.lastSub));
    };
    ws.onmessage = ev => {
      let msg; try { msg = JSON.parse(ev.data); } catch { return; }
      this.h.onMessage(msg);
    };
    ws.onclose = ev => {
      this.ws = null;
      if (ev.code === 1008) { this.h.onState("unauthorized"); return; }
      if (!this.closedByUser) this.retry();
    };
    ws.onerror = () => { /* onclose follows */ };
  }
  retry() {
    this.h.onState("reconnecting");
    const delay = Math.random() * Math.min(30_000, 1000 * 2 ** this.attempt++);
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.connect(), delay);
  }
  subscribe(sub) {
    this.lastSub = { op: "subscribe", ...sub };
    if (this.ws && this.ws.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(this.lastSub));
  }
  get open() { return !!this.ws && this.ws.readyState === WebSocket.OPEN; }
  close() { this.closedByUser = true; clearTimeout(this.timer); this.ws?.close(); }
}
