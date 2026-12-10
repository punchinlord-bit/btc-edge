// Run: node --test deploy/blackpearl_relay/tests_js/
// Unit tests for the read-only battle engine (no DOM, no network, no trading).
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const E = require('../static/js/naval-battle/market-engine.js');

const STRIKE = 48836.10;
const T0 = 1_796_860_800; // a :00 boundary
const END = T0 + 900;

function warm(eng, startT, n, jitter) {
  // n seconds of a gentle random walk around the strike to establish realised vol
  let p = STRIKE;
  for (let i = 0; i < n; i++) { p += (i % 2 ? 1 : -1) * jitter; eng.observe(startT + i, p); }
  return startT + n;
}

test('phases follow the official close time', () => {
  assert.equal(E.phaseFor(899), 'OPENING');
  assert.equal(E.phaseFor(500), 'MIDDLE');
  assert.equal(E.phaseFor(120), 'FINAL3');
  assert.equal(E.phaseFor(30), 'FINAL1');
  assert.equal(E.phaseFor(10), 'FINAL15');
  assert.equal(E.phaseFor(0), 'CLOSED');
  assert.equal(E.phaseFor(NaN), 'CLOSED');
});

test('near the strike the battle is contested and a few cents never flips sides', () => {
  const eng = new E.BattleEngine();
  let t = warm(eng, T0 - 200, 200, 3);
  for (let i = 0; i < 30; i++) {
    const px = STRIKE + (i % 2 ? 0.04 : -0.04);
    eng.observe(t + i, px);
    const s = eng.update(t + i, { price: px, strike: STRIKE, windowEnd: END });
    assert.equal(s.state.key, 'CONTESTED');
  }
  assert.equal(eng.drain().filter(e => e.type === 'cross').length, 0);
});

test('advantage, dominance, hysteresis and minimum dwell', () => {
  const eng = new E.BattleEngine();
  let t = warm(eng, T0, 200, 3);           // sigma1 ≈ $3/√s
  const sigmaH = eng.sigma1() * Math.sqrt(300);
  let s = eng.update(t, { price: STRIKE + 0.5 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s.state.key, 'PEARL_ADV');
  assert.ok(s.distance > 0);
  // jump straight to dominance territory: must dwell >= 4s before escalating
  s = eng.update(t + 1, { price: STRIKE + 2 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s.state.key, 'PEARL_ADV');
  s = eng.update(t + 5, { price: STRIKE + 2 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s.state.key, 'PEARL_DOM');
  // hysteresis: dipping just under domIn keeps dominance
  s = eng.update(t + 6, { price: STRIKE + 1.0 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s.state.key, 'PEARL_DOM');
  s = eng.update(t + 7, { price: STRIKE + 0.5 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s.state.key, 'PEARL_ADV');
  assert.ok(s.territory > 0.25 && s.territory < 0.5);
});

test('a state never favours the side that is below/above the strike', () => {
  const eng = new E.BattleEngine();
  let t = warm(eng, T0, 200, 3);
  const sigmaH = eng.sigma1() * Math.sqrt(300);
  eng.update(t, { price: STRIKE + 0.6 * sigmaH, strike: STRIKE, windowEnd: END });
  const s = eng.update(t + 0.5, { price: STRIKE - 0.1 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s.state.key, 'CONTESTED');
  const s2 = eng.update(t + 1, { price: STRIKE - 0.6 * sigmaH, strike: STRIKE, windowEnd: END });
  assert.equal(s2.state.key, 'NAVY_ADV');
  assert.ok(s2.distance < 0);
  assert.ok(eng.drain().some(e => e.type === 'cross' && e.to === 'N'));
});

test('stale feed freezes market-driven events', () => {
  const eng = new E.BattleEngine();
  let t = warm(eng, T0, 200, 3);
  eng.drain();
  const sigmaH = eng.sigma1() * Math.sqrt(300);
  const s = eng.update(t, { price: STRIKE + 3 * sigmaH, strike: STRIKE, windowEnd: END, stale: true });
  assert.equal(s.state.key, 'CONTESTED');
  assert.equal(s.stale, true);
  assert.equal(eng.drain().length, 0);
});

test('no victory before official settlement; settlement is one-shot', () => {
  const eng = new E.BattleEngine();
  let t = warm(eng, T0, 200, 3);
  const s = eng.update(END + 5, { price: STRIKE + 500, strike: STRIKE, windowEnd: END });
  assert.equal(s.phase, 'CLOSED');
  assert.equal(s.settled, null);
  assert.equal(eng.settle('maybe'), false);
  assert.equal(eng.settle('yes'), true);
  assert.equal(eng.settle('no'), false);
  assert.equal(eng.update(END + 6, { price: STRIKE - 500, strike: STRIKE, windowEnd: END }).settled, 'yes');
});

test('reset on rollover clears battle state but keeps realised vol', () => {
  const eng = new E.BattleEngine();
  warm(eng, T0, 200, 3);
  const vol = eng.sigma1();
  eng.level = 2; eng.settle('yes');
  eng.reset({ ticker: 'NEXT' });
  assert.equal(eng.level, 0);
  assert.equal(eng.settled, null);
  assert.equal(eng.sigma1(), vol);
});

test('missing strike yields no battle state', () => {
  const eng = new E.BattleEngine();
  const s = eng.update(T0 + 10, { price: 48850, strike: NaN, windowEnd: END });
  assert.equal(s.noStrike, true);
  assert.ok(Number.isNaN(s.distance));
});

test('reversal momentum emits a single rally (cooldown + dedupe)', () => {
  const eng = new E.BattleEngine();
  let t = T0, p = STRIKE;
  for (let i = 0; i < 120; i++) { p -= 2; eng.observe(t++, p); eng.update(t, { price: p, strike: STRIKE, windowEnd: END }); }
  eng.drain();
  for (let i = 0; i < 60; i++) { p += 6; eng.observe(t++, p); eng.update(t, { price: p, strike: STRIKE, windowEnd: END }); }
  const rallies = eng.drain().filter(e => e.type === 'rally');
  assert.equal(rallies.length, 1);
  assert.equal(rallies[0].side, 'P');
});

test('zones and territory are cinematic, reversible, and labelled as such', () => {
  assert.equal(E.zoneControl(0)[3].owner, 'C');
  assert.equal(E.zoneControl(0.7)[4].owner, 'P');
  assert.equal(E.zoneControl(-0.7)[2].owner, 'N');
  assert.equal(E.territoryPct(0), 50);
  assert.equal(E.territoryPct(1), 100);
});

// ---- strike verification -------------------------------------------------
const now = T0 + 100;
const K = { ticker: 'KXBTC15M-26DEC100015-15', strikes: [STRIKE], windowStart: T0, windowEnd: END, stale: false };
const TL = { strike: STRIKE, ticker: K.ticker, windowStart: T0, windowEnd: END, status: 'active', stale: false, source: 'kalshi_floor' };

test('strike: Kalshi API + engine agree → official', () => {
  const r = E.resolveStrike(now, TL, K);
  assert.equal(r.official, true); assert.equal(r.strike, STRIKE); assert.equal(r.warning, '');
});
test('strike: engine on previous contract never wins', () => {
  const r = E.resolveStrike(now, { ...TL, ticker: 'OLD', strike: 48000 }, K);
  assert.equal(r.strike, STRIKE); assert.match(r.warning, /DIFFERENT CONTRACT/);
});
test('strike: stale telemetry and no Kalshi lookup → no strike (no silent reuse)', () => {
  const r = E.resolveStrike(now, { ...TL, stale: true }, null);
  assert.equal(r.strike, null); assert.equal(r.official, false); assert.match(r.warning, /STALE/);
});
test('strike: engine TWAP without Kalshi confirmation is flagged unofficial', () => {
  const r = E.resolveStrike(now, { ...TL, ticker: null, source: 'engine_twap' }, null);
  assert.equal(r.official, false); assert.match(r.warning, /UNOFFICIAL/);
});
test('strike: Kalshi window already closed is not used', () => {
  const r = E.resolveStrike(END + 1, null, K);
  assert.equal(r.strike, null);
});
