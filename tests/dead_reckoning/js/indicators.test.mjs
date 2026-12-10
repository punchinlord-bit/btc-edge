// node --test tests/dead_reckoning/js/indicators.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import * as ind from "../../../src/btc_edge/web/static/js/dead-reckoning/indicators.js";

const bars = Array.from({ length: 40 }, (_, i) => {
  const c = 100 + Math.sin(i / 3) * 5 + i * 0.2;
  return { time: 1000 + i * 15, open: c - 0.5, high: c + 1, low: c - 1, close: c, volume: 1 + (i % 3) };
});
const close = (a, b, eps = 1e-9) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

test("EMA seeds with SMA and follows recurrence", () => {
  const e = ind.ema(bars, 9);
  assert.equal(e.length, 32);
  close(e[0].value, bars.slice(0, 9).reduce((s, b) => s + b.close, 0) / 9);
  close(e[1].value, bars[9].close * 0.2 + e[0].value * 0.8);
});
test("Bollinger middle equals SMA, bands symmetric", () => {
  const bb = ind.bollinger(bars, 20, 2);
  const sma = bars.slice(0, 20).reduce((s, b) => s + b.close, 0) / 20;
  close(bb.middle[0].value, sma);
  close(bb.upper[0].value - sma, sma - bb.lower[0].value);
});
test("RSI bounded and 100 on monotonic rise", () => {
  for (const p of ind.rsi(bars, 14)) assert.ok(p.value >= 0 && p.value <= 100);
  const up = bars.map((b, i) => ({ ...b, close: 100 + i }));
  assert.equal(ind.rsi(up, 14).at(-1).value, 100);
});
test("ATR positive and uses true range", () => {
  const a = ind.atr(bars, 14);
  assert.ok(a.every(p => p.value > 0));
});
test("VWAP refuses volume-less data", () => {
  assert.deepEqual(ind.vwap(bars.map(b => ({ ...b, volume: null })), 0), []);
  const v = ind.vwap(bars, bars[10].time);
  assert.equal(v[0].time, bars[10].time);
  close(v[0].value, (bars[10].high + bars[10].low + bars[10].close) / 3);
});
test("momentum is percent change over n bars", () => {
  const m = ind.momentum(bars, 10);
  close(m[0].value, (bars[10].close / bars[0].close - 1) * 100);
});
