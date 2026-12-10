// FLOW GUIDES & CAUTIONS — every level and alert here is derived from real,
// identified data already on screen (candles of the displayed source, the official
// strike, the Kalshi book and quotes). Nothing is a trading recommendation.

// ---------------------------------------------------------------- pure detection
const sd = a => { const m = a.reduce((s, x) => s + x, 0) / a.length; return Math.sqrt(a.reduce((s, x) => s + (x - m) ** 2, 0) / Math.max(1, a.length - 1)); };

// Support / resistance for the active window: lowest low / highest high since the
// contract opened (falls back to the last 20 bars before any in-window bar exists).
export function windowLevels(bars, openTime) {
  let inWin = bars.filter(b => b.time >= openTime);
  if (!inWin.length) inWin = bars.slice(-20);
  if (!inWin.length) return null;
  let lo = inWin[0], hi = inWin[0];
  for (const b of inWin) { if (b.low < lo.low) lo = b; if (b.high > hi.high) hi = b; }
  return { support: lo.low, supportTime: lo.time, resistance: hi.high, resistanceTime: hi.time, inWindow: bars.some(b => b.time >= openTime) };
}

// Explosive moves: a bar whose true range exceeds k × the ATR of the bars before it.
export function surges(bars, { k = 3, n = 14, lookback = 200 } = {}) {
  const out = [];
  const start = Math.max(n + 1, bars.length - lookback);
  for (let i = start; i < bars.length; i++) {
    let atr = 0;
    for (let j = i - n; j < i; j++) {
      const c = bars[j], p = bars[j - 1];
      atr += Math.max(c.high - c.low, Math.abs(c.high - p.close), Math.abs(c.low - p.close));
    }
    atr /= n;
    const b = bars[i], p = bars[i - 1];
    const tr = Math.max(b.high - b.low, Math.abs(b.high - p.close), Math.abs(b.low - p.close));
    if (atr > 0 && tr >= k * atr) out.push({ time: b.time, dir: b.close >= p.close ? 1 : -1, move: b.close - p.close, range: tr, ratio: tr / atr });
  }
  return out;
}

// Strike flips: closes crossing the official strike inside the contract window.
export function strikeFlips(bars, strike, openTime, closeTime) {
  const out = [];
  let side = 0;
  for (const b of bars) {
    if (b.time < openTime || b.time > closeTime) continue;
    const s = b.close > strike ? 1 : b.close < strike ? -1 : 0;
    if (s !== 0 && side !== 0 && s !== side) out.push({ time: b.time, to: s, price: b.close });
    if (s !== 0) side = s;
  }
  return out;
}

// 1σ expected range to close from realized volatility of the displayed bars
// (log returns, last 60 bars). A statistical range, not a prediction.
export function rangeToClose(bars, intervalS, secondsLeft) {
  if (bars.length < 21 || secondsLeft <= 0) return null;
  const r = [];
  for (let i = Math.max(1, bars.length - 60); i < bars.length; i++) r.push(Math.log(bars[i].close / bars[i - 1].close));
  const s = sd(r);
  if (!Number.isFinite(s) || s === 0) return null;
  const last = bars.at(-1).close;
  const sigma = last * s * Math.sqrt(secondsLeft / intervalS);
  return { mid: last, sigma, hi: last + sigma, lo: last - sigma, samples: r.length };
}

// Net move over the last `seconds` of bars.
export function moveOver(bars, seconds) {
  if (!bars.length) return null;
  const end = bars.at(-1), cut = end.time - seconds;
  const first = bars.find(b => b.time >= cut);
  if (!first || first === end && bars.length < 2) return null;
  return end.close - first.open;
}

// Slippage cautions from the visible Kalshi book. Thresholds are deliberately
// conservative and shown in the alert text so the reason is never hidden.
export function bookCautions(contract, book, { wideSpreadC = 4, thinTop = 25, gapC = 3 } = {}) {
  const out = [];
  if (!contract || contract.phase !== "OPEN") return out;
  const spreadC = contract.spread != null ? +contract.spread * 100 : null;
  if (spreadC != null && spreadC >= wideSpreadC) out.push({ key: "spread", level: "caution", title: "SLIPPAGE RISK · WIDE SPREAD", detail: `YES spread ${spreadC.toFixed(1)}¢ (≥ ${wideSpreadC}¢)` });
  if (book?.yesBids?.length && book?.yesAsksImplied?.length) {
    const bidSz = +book.yesBids[0][1], askSz = +book.yesAsksImplied[0][1];
    const thin = Math.min(bidSz, askSz);
    if (thin < thinTop) out.push({ key: "thin", level: "caution", title: "SLIPPAGE RISK · THIN TOP OF BOOK", detail: `best ${bidSz < askSz ? "bid" : "ask"} size ${thin.toFixed(0)} contracts (< ${thinTop})` });
    const asks = book.yesAsksImplied.map(x => +x[0] * 100);
    if (asks.length > 1 && asks[1] - asks[0] >= gapC) out.push({ key: "gap", level: "caution", title: "SLIPPAGE RISK · BOOK GAP", detail: `next YES ask ${(asks[1] - asks[0]).toFixed(1)}¢ above best` });
  } else if (book) out.push({ key: "empty", level: "alert", title: "SLIPPAGE RISK · ONE-SIDED BOOK", detail: "no resting liquidity on one side" });
  return out;
}

// ---------------------------------------------------------------- UI
const fmt$ = v => (v < 0 ? "−$" : "+$") + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const px = v => "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export class Guides {
  constructor(chart, { flowEl, toastEl, entryBtn, levelsBtn, alertsBtn, storageKey = "deadReckoningGuides.v1" }) {
    Object.assign(this, { chart, flowEl, toastEl, entryBtn, levelsBtn, alertsBtn, storageKey });
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(storageKey) || "{}"); } catch { /* ignore */ }
    this.prefs = { levels: true, alerts: true, entries: {}, ...saved };
    this.cool = new Map();
    this.lastSide = null; this.lastMidSide = null; this.lastSurge = 0; this.flipsSeen = new Set();
    this.arming = false;
    this.bindButtons();
    chart.chart.subscribeClick(p => this.onChartClick(p));
  }
  save() { try { localStorage.setItem(this.storageKey, JSON.stringify(this.prefs)); } catch { /* ignore */ } }

  bindButtons() {
    const tog = (btn, key) => {
      if (!btn) return;
      const sync = () => btn.setAttribute("aria-pressed", String(!!this.prefs[key]));
      btn.addEventListener("click", () => { this.prefs[key] = !this.prefs[key]; this.save(); sync(); this.refresh(); });
      sync();
    };
    tog(this.levelsBtn, "levels"); tog(this.alertsBtn, "alerts");
    if (this.entryBtn) this.entryBtn.addEventListener("click", () => {
      const t = this.ticker;
      if (this.arming) this.arming = false;
      else if (t && this.prefs.entries[t] != null) { delete this.prefs.entries[t]; this.save(); this.refresh(); }
      else this.arming = true;
      this.syncEntryBtn();
    });
  }
  syncEntryBtn() {
    if (!this.entryBtn) return;
    const has = this.ticker && this.prefs.entries[this.ticker] != null;
    this.entryBtn.textContent = this.arming ? "CLICK CHART…" : has ? "CLEAR ENTRY" : "SET ENTRY";
    this.entryBtn.setAttribute("aria-pressed", String(this.arming || !!has));
    this.chart.el.style.cursor = this.arming ? "crosshair" : "";
  }
  onChartClick(p) {
    if (!this.arming || !p?.point || !this.ticker) return;
    const price = this.chart.main.coordinateToPrice(p.point.y);
    if (price == null) return;
    this.prefs.entries[this.ticker] = Math.round(price * 100) / 100;
    const keys = Object.keys(this.prefs.entries); if (keys.length > 50) delete this.prefs.entries[keys[0]];
    this.arming = false; this.save(); this.syncEntryBtn(); this.refresh();
  }

  // Call on every snapshot / candle update.
  update({ contract, book, distance, nowMs, bars = this.chart.bars, quotes = [] }) {
    this.contract = contract; this.book = book; this.distance = distance; this.nowMs = nowMs; this.quotes = quotes;
    if (contract?.ticker !== this.ticker) { this.ticker = contract?.ticker; this.lastSide = null; this.lastMidSide = null; this.flipsSeen.clear(); this.syncEntryBtn(); }
    this.bars = bars;
    this.refresh();
  }

  refresh() {
    const ch = this.chart, c = this.contract, bars = this.bars || [];
    const lines = [];
    const marks = [];
    let lv = null, rtc = null, flips = [];
    if (c?.openTs && bars.length) {
      const o = Math.floor(c.openTs / 1000), cl = Math.floor(c.closeTs / 1000);
      lv = windowLevels(bars, o);
      if (c.strike) flips = strikeFlips(bars, +c.strike, o, cl);
      const left = (c.closeTs - this.nowMs) / 1000;
      if (c.phase === "OPEN") rtc = rangeToClose(bars, ch.interval, left);
    }
    const entry = this.ticker != null ? this.prefs.entries[this.ticker] : null;
    if (this.prefs.levels) {
      if (c?.strike) lines.push({ price: +c.strike, title: "TARGET", color: "#C5A46D", style: 0, width: 1, axis: false }); // strike series already labels the axis
      if (entry != null) lines.push({ price: entry, title: "ENTRY", color: "#36D6B5", style: 2, width: 1, axis: true });
      if (lv) {
        lines.push({ price: lv.support, title: "SUPPORT", color: "rgba(227,91,98,.75)", style: 1, width: 1, axis: true });
        lines.push({ price: lv.resistance, title: "RESISTANCE", color: "rgba(140,155,168,.75)", style: 1, width: 1, axis: true });
      }
      for (const s of surges(bars)) marks.push({ time: s.time, position: s.dir > 0 ? "belowBar" : "aboveBar", shape: s.dir > 0 ? "arrowUp" : "arrowDown", color: "#FFB454", text: `${s.ratio.toFixed(1)}× ATR` });
      for (const f of flips) marks.push({ time: f.time, position: "inBar", shape: "circle", color: "#C5A46D", text: "" });
    }
    ch.setGuides({ lines, markers: marks.sort((a, b) => a.time - b.time), range: this.prefs.levels ? rtc : null, closeTs: c?.closeTs });
    this.renderFlow(lv, rtc, flips, entry);
    this.detect(flips, rtc);
  }

  renderFlow(lv, rtc, flips, entry) {
    if (!this.flowEl) return;
    const bars = this.bars || [], c = this.contract, b = this.book;
    const m1 = moveOver(bars, 60), m5 = moveOver(bars, 300);
    const last = bars.at(-1)?.close;
    const chip = (label, value, cls = "") => `<span class="fg ${cls}"><i>${label}</i><b>${value}</b></span>`;
    const dir = v => (v == null ? "" : v > 0 ? "up" : v < 0 ? "down" : "");
    const arrow = v => (v == null ? "—" : `${v > 0 ? "▲" : v < 0 ? "▼" : "■"} ${fmt$(v)}`);
    const parts = [
      chip("FLOW 1M", arrow(m1), dir(m1)),
      chip("FLOW 5M", arrow(m5), dir(m5)),
    ];
    if (b?.imbalance5 != null) { const i = +b.imbalance5 * 100; parts.push(chip("BOOK PRESSURE", `${i >= 0 ? "YES" : "NO"} ${Math.abs(i).toFixed(0)}%`, i > 0 ? "up" : i < 0 ? "down" : "")); }
    if (lv && last != null) parts.push(chip("SUPPORT / RESIST.", `${px(lv.support)} · ${px(lv.resistance)}`));
    if (entry != null && last != null) parts.push(chip("VS ENTRY", fmt$(last - entry), dir(last - entry)));
    if (rtc) parts.push(chip("RANGE TO CLOSE (1σ)", `±${px(rtc.sigma).slice(1)}`, "muted"));
    if (c?.strike) parts.push(chip("STRIKE FLIPS", String(flips.length), flips.length >= 3 ? "warn" : ""));
    if (c?.spread != null) { const s = +c.spread * 100; parts.push(chip("SPREAD", `${s.toFixed(1)}¢`, s >= 4 ? "warn" : "")); }
    this.flowEl.innerHTML = parts.join("");
  }

  // Edge-triggered cautions (fire once per event, with cooldown per kind).
  detect(flips, rtc) {
    if (!this.prefs.alerts) return;
    const now = this.nowMs, c = this.contract, d = this.distance;
    // strike flip (live reference vs strike)
    if (d?.side) {
      const side = d.side.startsWith("ABOVE") ? 1 : d.side.startsWith("BELOW") ? -1 : 0;
      if (this.lastSide && side && side !== this.lastSide) this.push({ key: "flip", level: "alert", title: `STRIKE FLIP · NOW ${d.side}`, detail: `${d.referenceSource} ${fmt$(+d.value)} vs target${d.basis === "PROXY" ? " (proxy)" : ""}` }, 10_000);
      if (side) this.lastSide = side;
    }
    // market flip (YES mid crosses 50¢)
    const mid = c?.mid != null ? +c.mid : null;
    if (mid != null) {
      const ms = mid > 0.5 ? 1 : mid < 0.5 ? -1 : 0;
      if (this.lastMidSide && ms && ms !== this.lastMidSide) this.push({ key: "mflip", level: "caution", title: "MARKET FLIP · YES MID CROSSED 50¢", detail: `now ${(mid * 100).toFixed(1)}¢` }, 15_000);
      if (ms) this.lastMidSide = ms;
    }
    // explosive move on the newest bar
    const s = surges(this.bars || [], { lookback: 2 }).at(-1);
    if (s && s.time > this.lastSurge) {
      this.lastSurge = s.time;
      this.push({ key: "surge", level: "alert", title: `EXPLOSIVE MOVE ${s.dir > 0 ? "▲" : "▼"} ${fmt$(s.move)}`, detail: `bar range ${s.ratio.toFixed(1)}× ATR(14) on ${this.chart.interval}s candles` }, 0);
    }
    // slippage cautions
    for (const x of bookCautions(c, this.book)) this.push(x, 60_000);
    // settlement window
    if (c?.phase === "OPEN") {
      const left = c.closeTs - now;
      if (left <= 60_000 && left > 0) this.push({ key: "final", level: "info", title: "SETTLEMENT AVERAGE WINDOW OPEN", detail: "final 60 s of BRTI are being averaged" }, 900_000);
    }
    if (rtc && c?.strike && d) {
      const z = Math.abs(+d.value) / rtc.sigma;
      if (z < 0.25 && (c.closeTs - now) < 180_000) this.push({ key: "knife", level: "caution", title: "KNIFE-EDGE · PRICE AT TARGET", detail: `distance ${fmt$(+d.value)} is ${z.toFixed(2)}σ of range to close` }, 120_000);
    }
  }

  push(a, cooldownMs) {
    const k = `${this.ticker}|${a.key}`, now = Date.now();
    if (cooldownMs > 0 && now - (this.cool.get(k) || 0) < cooldownMs) return;
    this.cool.set(k, now);
    if (!this.toastEl) return;
    const el = document.createElement("div");
    el.className = `dr-toast ${a.level}`;
    el.setAttribute("role", "status");
    const time = new Date().toLocaleTimeString("en-US", { hour12: false });
    el.innerHTML = `<b></b><span></span><em>${time}</em><button type="button" aria-label="Dismiss">×</button>`;
    el.querySelector("b").textContent = a.title; el.querySelector("span").textContent = a.detail;
    el.querySelector("button").onclick = () => el.remove();
    this.toastEl.prepend(el);
    while (this.toastEl.children.length > 4) this.toastEl.lastChild.remove();
    setTimeout(() => el.classList.add("fade"), a.level === "alert" ? 12_000 : 8_000);
    setTimeout(() => el.remove(), a.level === "alert" ? 12_600 : 8_600);
  }
}
