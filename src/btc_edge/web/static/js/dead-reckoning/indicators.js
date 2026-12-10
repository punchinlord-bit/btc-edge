// THE SHIP'S INSTRUMENTS — pure indicator math over candles of ONE identified source.
// Candles: [{time, open, high, low, close, volume|null}] with numeric fields.
// Every function returns [{time, value}] aligned to input times (warm-up omitted).

export function ema(candles, n) {
  const out = [];
  if (candles.length < n) return out;
  let e = 0;
  for (let i = 0; i < n; i++) e += candles[i].close;
  e /= n;
  out.push({ time: candles[n - 1].time, value: e });
  const k = 2 / (n + 1);
  for (let i = n; i < candles.length; i++) {
    e = candles[i].close * k + e * (1 - k);
    out.push({ time: candles[i].time, value: e });
  }
  return out;
}

export function sma(values, n) {
  const out = new Array(values.length).fill(null);
  let s = 0;
  for (let i = 0; i < values.length; i++) {
    s += values[i];
    if (i >= n) s -= values[i - n];
    if (i >= n - 1) out[i] = s / n;
  }
  return out;
}

export function bollinger(candles, n = 20, mult = 2) {
  const closes = candles.map(c => c.close);
  const mid = sma(closes, n);
  const upper = [], lower = [], middle = [];
  for (let i = n - 1; i < closes.length; i++) {
    let v = 0;
    for (let j = i - n + 1; j <= i; j++) v += (closes[j] - mid[i]) ** 2;
    const sd = Math.sqrt(v / n);
    const t = candles[i].time;
    middle.push({ time: t, value: mid[i] });
    upper.push({ time: t, value: mid[i] + mult * sd });
    lower.push({ time: t, value: mid[i] - mult * sd });
  }
  return { upper, middle, lower };
}

// Wilder RSI.
export function rsi(candles, n = 14) {
  const out = [];
  if (candles.length <= n) return out;
  let gain = 0, loss = 0;
  for (let i = 1; i <= n; i++) {
    const d = candles[i].close - candles[i - 1].close;
    if (d >= 0) gain += d; else loss -= d;
  }
  gain /= n; loss /= n;
  const val = () => (loss === 0 ? (gain === 0 ? 50 : 100) : 100 - 100 / (1 + gain / loss));
  out.push({ time: candles[n].time, value: val() });
  for (let i = n + 1; i < candles.length; i++) {
    const d = candles[i].close - candles[i - 1].close;
    gain = (gain * (n - 1) + Math.max(d, 0)) / n;
    loss = (loss * (n - 1) + Math.max(-d, 0)) / n;
    out.push({ time: candles[i].time, value: val() });
  }
  return out;
}

// Wilder ATR (true range uses the previous close).
export function atr(candles, n = 14) {
  const out = [];
  if (candles.length <= n) return out;
  const tr = i => {
    const c = candles[i], p = candles[i - 1];
    return Math.max(c.high - c.low, Math.abs(c.high - p.close), Math.abs(c.low - p.close));
  };
  let a = 0;
  for (let i = 1; i <= n; i++) a += tr(i);
  a /= n;
  out.push({ time: candles[n].time, value: a });
  for (let i = n + 1; i < candles.length; i++) {
    a = (a * (n - 1) + tr(i)) / n;
    out.push({ time: candles[i].time, value: a });
  }
  return out;
}

// Anchored VWAP from `anchorTime` (e.g. the active contract's open), using the
// typical price. Returns [] when any candle in range has no real volume —
// a volume-weighted indicator is never computed from volume-less benchmark data.
export function vwap(candles, anchorTime) {
  const out = [];
  let pv = 0, vol = 0;
  for (const c of candles) {
    if (c.time < anchorTime) continue;
    if (c.volume == null || !Number.isFinite(c.volume)) return [];
    const tp = (c.high + c.low + c.close) / 3;
    pv += tp * c.volume; vol += c.volume;
    if (vol > 0) out.push({ time: c.time, value: pv / vol });
  }
  return out;
}

// Rate of change over n bars, in percent.
export function momentum(candles, n = 10) {
  const out = [];
  for (let i = n; i < candles.length; i++) {
    const p = candles[i - n].close;
    if (p) out.push({ time: candles[i].time, value: (candles[i].close / p - 1) * 100 });
  }
  return out;
}
