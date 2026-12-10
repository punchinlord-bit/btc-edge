// node --test tests/dead_reckoning/js/guides.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { bookCautions, moveOver, rangeToClose, strikeFlips, surges, windowLevels } from "../../../src/btc_edge/web/static/js/dead-reckoning/guides.js";

const mk = (closes, t0 = 1000, iv = 15) => closes.map((c, i) => ({ time: t0 + i * iv, open: i ? closes[i - 1] : c, high: Math.max(c, i ? closes[i - 1] : c) + 0.5, low: Math.min(c, i ? closes[i - 1] : c) - 0.5, close: c }));

test("window levels use only in-window bars", () => {
  const bars = mk([100, 90, 110, 105, 101, 103]);
  const lv = windowLevels(bars, bars[3].time);
  assert.equal(lv.support, 100.5);
  assert.equal(lv.resistance, 110.5);
  assert.equal(lv.inWindow, true);
});
test("surge flags a bar > k × prior ATR, not ordinary bars", () => {
  const closes = Array.from({ length: 30 }, (_, i) => 100 + (i % 2));
  closes.push(130);
  const s = surges(mk(closes));
  assert.equal(s.length, 1); assert.equal(s[0].dir, 1); assert.ok(s[0].ratio >= 3);
});
test("strike flips count sign changes inside the window only", () => {
  const bars = mk([99, 101, 102, 98, 97, 103]);
  const f = strikeFlips(bars, 100, bars[1].time, bars[5].time);
  assert.deepEqual(f.map(x => x.to), [-1, 1]);
});
test("range to close scales with sqrt(time) and needs data", () => {
  const bars = mk(Array.from({ length: 80 }, (_, i) => 100 + Math.sin(i)));
  const a = rangeToClose(bars, 15, 60), b = rangeToClose(bars, 15, 240);
  assert.ok(Math.abs(b.sigma / a.sigma - 2) < 1e-9);
  assert.equal(rangeToClose(bars.slice(0, 10), 15, 60), null);
  assert.equal(rangeToClose(bars, 15, 0), null);
});
test("moveOver measures net move across the lookback", () => {
  const bars = mk([100, 101, 103, 106]);
  assert.equal(moveOver(bars, 30), 106 - 100); // from the open of the first bar in range
});
test("book cautions: wide spread, thin top, gap, closed market silent", () => {
  const c = { phase: "OPEN", spread: "0.06" };
  const book = { yesBids: [["0.40", "10"]], yesAsksImplied: [["0.46", "300"], ["0.52", "50"]] };
  const keys = bookCautions(c, book).map(x => x.key).sort();
  assert.deepEqual(keys, ["gap", "spread", "thin"]);
  assert.deepEqual(bookCautions({ ...c, phase: "CLOSED" }, book), []);
});
