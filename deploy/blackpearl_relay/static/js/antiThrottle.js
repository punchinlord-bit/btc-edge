// AntiThrottle — keep a dashboard live 24/7 even when the tab is hidden,
// occluded, or captured by a Discord screen-share.
//
// Browsers throttle `setTimeout`/`setInterval` AND pause `requestAnimationFrame`
// on backgrounded/occluded tabs, so a "covered" dashboard freezes. A dedicated
// Web Worker owns its own event loop and is NOT subject to that main-thread
// throttling, so a 300ms Worker tick keeps driving state polling, keep-alives
// and forced canvas redraws. On resume we SNAP (never replay queued deltas).

// The Worker body is built from an inline Blob so no extra network file is needed
// and a strict CSP only has to allow blob: workers. Kept tiny on purpose.
const WORKER_SRC =
  "var id=null;self.onmessage=function(e){var d=e.data||{};" +
  "if(d.type==='start'){if(id)clearInterval(id);" +
  "var ms=Math.max(250,Math.min(500,d.intervalMs||300));" +
  "id=setInterval(function(){self.postMessage(1)},ms);}" +
  "else if(d.type==='stop'){if(id){clearInterval(id);id=null}}};";

//: Stable, low-frequency Worker tick (250-500ms) — under Chromium's 1s "intensive
//: throttling" threshold for timers, so the Worker keeps firing in the background.
export const ANTI_TICK_MS = 300;
//: rAF is considered STALLED once no frame has run for this long.
export const STALL_MS = 600;

//: Kiosk/stream mode: ?kiosk=1 → hard-anonymous (never attach token / initData).
export const KIOSK = new URLSearchParams(location.search).get("kiosk") === "1";

export function queryFlag(name, dflt) {
  const v = new URLSearchParams(location.search).get(name);
  return v === null ? dflt : v;
}

export class AntiThrottle {
  constructor({ intervalMs = ANTI_TICK_MS } = {}) {
    this.intervalMs = intervalMs;
    this.subs = new Set();
    this.worker = null;
    this.fallback = 0;
    this.running = false;
    this.lastRaf = (typeof performance !== "undefined" ? performance.now() : 0);
    this.hidden = document.hidden === true;
    this.stalled = false;
    this._onMsg = () => this.tick(false);
    this._onVis = () => {
      const resumed = !document.hidden && this.hidden;
      this.hidden = document.hidden === true;
      this.markRaf();               // snap anchor: the next frame starts clean
      this.tick(resumed);
    };
  }

  //: Called from the host's rAF loop so we know the main thread is actually painting.
  markRaf() { this.lastRaf = performance.now(); this.stalled = false; }

  //: Subscribe to ticks. fn receives { hidden, stalled, drive, resumed, now }.
  subscribe(fn) { this.subs.add(fn); return () => this.subs.delete(fn); }

  get shouldDrive() { return this.hidden || this.stalled; }

  tick(resumed = false) {
    const now = performance.now();
    this.hidden = document.hidden === true;
    this.stalled = !this.hidden && (now - this.lastRaf) > STALL_MS;
    const state = { hidden: this.hidden, stalled: this.stalled, drive: this.hidden || this.stalled, resumed, now };
    for (const fn of this.subs) { try { fn(state); } catch (e) { /* never let one host kill the others */ } }
  }

  start() {
    if (this.running) return this;
    this.running = true;
    document.addEventListener("visibilitychange", this._onVis);
    try {
      const url = URL.createObjectURL(new Blob([WORKER_SRC], { type: "text/javascript" }));
      this.worker = new Worker(url);
      this.worker.onmessage = this._onMsg;
      this.worker.postMessage({ type: "start", intervalMs: this.intervalMs });
      URL.revokeObjectURL(url);
    } catch (e) {
      // Blob workers blocked (strict CSP / file://): degrade to a main-thread timer.
      this.fallback = setInterval(this._onMsg, this.intervalMs);
    }
    return this;
  }

  stop() {
    if (!this.running) return;
    this.running = false;
    document.removeEventListener("visibilitychange", this._onVis);
    if (this.worker) {
      try { this.worker.postMessage({ type: "stop" }); this.worker.terminate(); } catch (e) { /* ignore */ }
      this.worker = null;
    }
    if (this.fallback) { clearInterval(this.fallback); this.fallback = 0; }
  }
}

//: Drop any auth material from an outgoing params object in kiosk mode so the
//: relay can only ever return the redacted, anonymous telemetry (anonStats={}).
export function stripAuth(params) {
  if (KIOSK) { delete params.token; delete params.initData; delete params.init_data; }
  return params;
}
