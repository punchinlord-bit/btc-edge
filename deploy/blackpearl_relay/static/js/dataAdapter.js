const ENDPOINTS = { candles: "/api/candles", summary: "/api/market-summary", telemetry: "/api/btc-15m/telemetry" };
export const TF_SECONDS = { "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400 };

import { KIOSK } from "./antiThrottle.js";

const pick = (...v) => v.find(x => x !== undefined && x !== null && x !== "") ?? null;
const num = v => v === null || v === undefined || v === "" || typeof v === "boolean" ? null : Number.isFinite(Number(v)) ? Number(v) : null;
const flag = v => v === true || v === 1 || v === "true" || v === "connected";
const toMs = v => { const n = Number(v); if (Number.isFinite(n)) return n > 1e12 ? n : n * 1000; return Date.parse(v); };

export function normalizeCandle(raw) {
  if (!raw) return null;
  const r = Array.isArray(raw) // Coinbase order: [time, low, high, open, close, volume]
    ? { time: raw[0], low: raw[1], high: raw[2], open: raw[3], close: raw[4], volume: raw[5] } : raw;
  const c = {
    time: toMs(pick(r.time, r.timestamp, r.t, r.start, r.openTime)),
    open: num(pick(r.open, r.o)), high: num(pick(r.high, r.h)), low: num(pick(r.low, r.l)),
    close: num(pick(r.close, r.c)), volume: num(pick(r.volume, r.v, r.baseVolume))
  };
  const ok = [c.time, c.open, c.high, c.low, c.close].every(Number.isFinite) && c.low > 0 &&
    c.high >= Math.max(c.open, c.close) && c.low <= Math.min(c.open, c.close);
  return ok ? c : null;
}
export function parseCandles(body) {
  const raw = body?.candles ?? body?.data?.candles ?? body?.data ?? body;
  if (!Array.isArray(raw)) return [];
  const map = new Map(); // duplicates: the later record wins
  for (const c of raw.map(normalizeCandle)) if (c) map.set(c.time, c);
  return [...map.values()].sort((a, b) => a.time - b.time);
}
export function normalizeSummary(body) {
  const d = body?.data ?? body?.summary ?? body ?? {};
  return {
    price: num(pick(d.price, d.spot, d.spotPrice, d.last, d.lastPrice)),
    change24h: num(pick(d.change24h, d.change_24h_pct, d.change_percent, d.priceChangePercent)),
    high24h: num(pick(d.high24h, d.high_24h)), low24h: num(pick(d.low24h, d.low_24h)),
    volume24h: num(pick(d.volume24h, d.volume_24h, d.volume_24h_usd))
  };
}
export function normalizeTelemetry(body) {
  const d = body?.data ?? body?.telemetry ?? body ?? {};
  const venue = d.venues?.kalshi ?? d.venue ?? {};
  const out = {};
  const numbers = {
    sentiment: ["sentiment", "sentiment_score", "marketSentiment"],
    probabilityUp: ["probabilityUp", "model_prob_up", "modelProbUp", "model_probability_up", "p_up"],
    confidence: ["confidence", "modelConfidence", "confidence_pct"], target: ["target", "targetPrice", "target_price"],
    entry: ["entry", "entryPrice", "entry_price"], support: ["support", "supportPrice"], resistance: ["resistance", "resistancePrice"],
    strike: ["strike", "strike_price", "strikePrice", "lineToBeat"], predictionHigh: ["predictionHigh", "rangeHigh"],
    predictionLow: ["predictionLow", "rangeLow"], momentum: ["momentum"], volatility: ["volatility", "sigma"], latency: ["latency", "ping"]
  };
  // The real backend nests per-venue fields under ``venues.kalshi`` (modelProbUp,
  // strike, price) and also exposes flat aliases (model_prob_up, strike_price).
  const src = { ...venue, ...d };
  for (const [key, names] of Object.entries(numbers)) out[key] = num(pick(...names.map(n => src[n])));
  // model_prob_up / modelProbUp arrive as a 0-1 probability; the UI wants percent.
  if (out.probabilityUp !== null && out.probabilityUp > 0 && out.probabilityUp <= 1) out.probabilityUp = out.probabilityUp * 100;
  const ageMs = num(pick(d.age_ms, d.ageMs));
  Object.assign(out, {
    horizon: d.horizon ?? null, verdict: d.verdict ?? d.signal ?? null, trend: d.trend ?? null, liquidity: d.liquidity ?? null,
    confidenceBasis: d.confidenceBasis ?? d.confidence_basis ?? null,
    stale: d.stale === true || (ageMs !== null && ageMs > 6000),
    ageMs,
    rocketConnected: flag(pick(d.rocketConnected, d.rocket_connected)) || out.probabilityUp !== null,
    kalshiConnected: flag(pick(d.kalshiConnected, d.kalshi_connected)) || flag(venue.armed) || ["ok", "active", "ready", "connected"].includes(d.kalshiAuthStatus),
    blockNumber: pick(d.blockNumber, d.block_number)
  });
  return out;
}

// Demo data: used only when real candles have never loaded for the selected series.
export function makeDemo(symbol, timeframe, count = 160) {
  const base = { BTC: 60000, ETH: 3000, SOL: 150 }[symbol] ?? 100;
  const step = TF_SECONDS[timeframe] * 1000, end = Math.floor(Date.now() / step) * step;
  let seed = symbol.charCodeAt(0) + TF_SECONDS[timeframe], prev = base;
  const rand = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const candles = Array.from({ length: count }, (_, i) => {
    const open = prev, close = open + base * (Math.sin(i / 11) * .0009 + (rand() - .5) * .0025);
    prev = close;
    return { time: end - (count - 1 - i) * step, open, close, high: Math.max(open, close) + base * rand() * .0008,
      low: Math.min(open, close) - base * rand() * .0008, volume: 20 + rand() * 180 };
  });
  const p = prev;
  return {
    candles,
    summary: { price: p, change24h: (p / base - 1) * 100, high24h: Math.max(...candles.map(c => c.high)), low24h: Math.min(...candles.map(c => c.low)), volume24h: candles.reduce((a, c) => a + c.volume, 0) },
    telemetry: { ...normalizeTelemetry({}), sentiment: 55, confidence: 50, probabilityUp: 50, verdict: "DEMO ONLY",
      target: p * 1.008, entry: p * .999, support: p * .992, resistance: p * 1.011, strike: p * 1.002,
      predictionHigh: p * 1.007, predictionLow: p * .993, horizon: timeframe, liquidity: "DEMO" }
  };
}

export class DataAdapter extends EventTarget {
  constructor({ pollMs = 5000 } = {}) {
    super(); this.pollMs = pollMs; this.gen = 0; this.timer = null; this.busy = -1;
    this.symbol = "BTC"; this.timeframe = "15m"; this.clear();
  }
  clear() { this.real = null; }
  async getJson(url, params) {
    // Relay auth: attach Telegram initData (Mini App) or the dev bypass token as a
    // query param — the relay validates initData via HMAC, so no API key is used.
    // KIOSK/stream mode is HARD-ANONYMOUS: never attach or forward either, so the
    // relay can only return the redacted telemetry (anonStats={}) — no balance leak.
    if (KIOSK) {
      delete params.token; delete params.initData; delete params.init_data;
    } else {
      const initData = (window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData) || "";
      const token = new URLSearchParams(location.search).get("token") || "";
      if (initData) params.initData = initData;
      if (token) params.token = token;
    }
    const res = await fetch(`${url}?${new URLSearchParams(params)}`, { headers: { Accept: "application/json" }, cache: "no-store", signal: AbortSignal.timeout(8000) });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }
  async refresh() {
    const gen = this.gen;
    if (this.busy === gen) return;
    this.busy = gen;
    const { symbol, timeframe } = this;
    const p = { symbol, market: symbol, timeframe, interval: timeframe, limit: "160" };
    const [c, s, t] = await Promise.allSettled([
      this.getJson(ENDPOINTS.candles, p), this.getJson(ENDPOINTS.summary, { symbol, market: symbol }),
      this.getJson(ENDPOINTS.telemetry, { symbol, market: symbol, timeframe })]);
    if (gen !== this.gen) return; // market changed while waiting: discard
    this.busy = -1;
    const candles = c.status === "fulfilled" ? parseCandles(c.value) : [];
    const fan = c.status === "fulfilled" ? c.value?.forecast_fan ?? null : null;
    if (candles.length) this.real = { candles, at: Date.now() };
    let state;
    if (this.real) {
      const summary = normalizeSummary(s.status === "fulfilled" ? s.value : {});
      const telemetry = normalizeTelemetry(t.status === "fulfilled" ? t.value : {});
      // The forecast cone lives on /api/candles → forecast_fan, not on telemetry.
      if (fan) {
        if (telemetry.predictionHigh === null && num(fan.upper_1s) !== null) telemetry.predictionHigh = num(fan.upper_1s);
        if (telemetry.predictionLow === null && num(fan.lower_1s) !== null) telemetry.predictionLow = num(fan.lower_1s);
        if (telemetry.strike === null && num(fan.anchor_price) !== null) telemetry.strike = num(fan.anchor_price);
      }
      const old = Date.now() - this.real.candles.at(-1).time > TF_SECONDS[timeframe] * 2000;
      state = { mode: !candles.length || old ? "stale" : "live", candles: this.real.candles, summary, telemetry, updatedAt: this.real.at,
        ok: { candles: candles.length > 0 && !old, summary: summary.price !== null, telemetry: t.status === "fulfilled" } };
    } else state = { mode: "demo", ...makeDemo(symbol, timeframe), updatedAt: null, ok: { candles: false, summary: false, telemetry: false } };
    this.dispatchEvent(new CustomEvent("update", { detail: { ...state, symbol, timeframe } }));
  }
  setMarket(symbol, timeframe = this.timeframe) { this.symbol = symbol; this.timeframe = timeframe; this.gen++; this.clear(); this.refresh(); }
  start() { this.stop(); this.refresh(); this.timer = setInterval(() => this.refresh(), this.pollMs); }
  stop() { clearInterval(this.timer); this.timer = null; }
}
