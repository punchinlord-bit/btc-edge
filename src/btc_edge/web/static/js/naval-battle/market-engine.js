/*
 * THE BLACK PEARL — Battle for the Caribbean
 * market-engine.js — pure, side-effect-free market → battle-state engine.
 *
 * READ-ONLY VISUALIZATION. Nothing in this file (or anywhere in the battle panel)
 * can place, cancel or modify an order. It only classifies the relationship between
 * a reference price and the official Kalshi strike so the cinematic layer can react.
 *
 * Works in the browser (window.PearlBattleEngine) and in Node (module.exports) so the
 * state machine is unit-tested without a DOM.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.PearlBattleEngine = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var WINDOW_S = 900;

  // Battle levels: -2 Crown dominance, -1 Royal Navy advantage, 0 contested,
  // +1 Black Pearl advantage, +2 Pearl dominance.
  var STATES = {
    '-2': { key: 'NAVY_DOM', label: 'THE CROWN COMMANDS THE WATERS', side: 'N' },
    '-1': { key: 'NAVY_ADV', label: 'ROYAL NAVY ADVANTAGE', side: 'N' },
    '0': { key: 'CONTESTED', label: 'CONTESTED WATERS', side: '' },
    '1': { key: 'PEARL_ADV', label: 'BLACK PEARL ADVANTAGE', side: 'P' },
    '2': { key: 'PEARL_DOM', label: 'THE PEARL COMMANDS THE SEAS', side: 'P' }
  };

  // Cinematic territory zones, left (Pearl stern) → right (Navy command deck).
  // `c` is the zone centre on the normalised front-line axis [-1, 1].
  var ZONES = [
    { id: 'pearl_stern', name: 'Pearl stern', c: -0.86 },
    { id: 'pearl_main', name: 'Pearl main deck', c: -0.55 },
    { id: 'pearl_bow', name: 'Pearl bow', c: -0.24 },
    { id: 'bridge', name: 'Boarding bridge', c: 0.0 },
    { id: 'navy_bow', name: 'Navy bow', c: 0.24 },
    { id: 'navy_main', name: 'Navy main deck', c: 0.55 },
    { id: 'navy_command', name: 'Navy command deck', c: 0.86 }
  ];

  var DEFAULTS = {
    advIn: 0.35, advOut: 0.20,      // |z| to enter / keep an ADVANTAGE state
    domIn: 1.25, domOut: 0.95,      // |z| to enter / keep a DOMINANCE state
    minEscalateS: 4.0,              // minimum dwell before escalating further
    crossCooldownS: 6.0,
    rallyCooldownS: 10.0,
    momentumArm: 0.6,               // |m| to arm / fire a reversal
    volWindowS: 300,                // realised-vol lookback (1s returns)
    horizonMinS: 30, horizonMaxS: 300
  };

  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }
  function sign(v) { return v > 0 ? 1 : (v < 0 ? -1 : 0); }

  function phaseFor(remS) {
    if (!(remS > 0)) return 'CLOSED';
    if (remS > WINDOW_S - 60) return 'OPENING';
    if (remS > 180) return 'MIDDLE';
    if (remS > 60) return 'FINAL3';
    if (remS > 15) return 'FINAL1';
    return 'FINAL15';
  }

  /**
   * Decide which strike (if any) is OFFICIAL for the active contract.
   * Never promotes an unverified number to "official".
   *  kalshi: { ticker, strikes:[n], windowStart, windowEnd, stale }  (direct Kalshi public API via relay)
   *  telem:  { strike, ticker, windowStart, windowEnd, status, stale, source } (engine push via relay)
   */
  function resolveStrike(now, telem, kalshi) {
    var inWin = function (o) {
      return o && o.windowStart > 0 && o.windowEnd > 0 && now >= o.windowStart && now < o.windowEnd;
    };
    var k = kalshi || null, t = telem || null;
    var kOK = !!(k && !k.stale && k.ticker && inWin(k) && k.strikes && k.strikes.length === 1 && k.strikes[0] > 0);
    var tOK = !!(t && !t.stale && t.status === 'active' && t.strike > 0 && (inWin(t) || !(t.windowEnd > 0)));
    var near = function (a, b) { return Math.abs(a - b) < 0.011; };
    var out = { strike: null, official: false, source: 'NONE', ticker: null, windowStart: null, windowEnd: null, warning: '' };
    function take(src, o, strike, official, warn) {
      out.strike = strike; out.official = official; out.source = src;
      out.ticker = o.ticker || null; out.windowStart = o.windowStart || null; out.windowEnd = o.windowEnd || null;
      out.warning = warn || '';
      return out;
    }
    if (kOK && tOK) {
      if (t.ticker && t.ticker !== k.ticker) return take('KALSHI API', k, k.strikes[0], true, 'ENGINE ON A DIFFERENT CONTRACT');
      if (!near(t.strike, k.strikes[0])) return take('KALSHI API', k, k.strikes[0], true, 'ENGINE STRIKE MISMATCH');
      return take('KALSHI API + ENGINE', k, k.strikes[0], true, '');
    }
    if (kOK) return take('KALSHI API', k, k.strikes[0], true, t && t.stale ? 'ENGINE TELEMETRY STALE' : '');
    if (tOK) {
      var confirmed = k && k.strikes && k.strikes.some(function (s) { return near(s, t.strike); });
      if (confirmed) return take('ENGINE (KALSHI-CONFIRMED)', t, t.strike, true, '');
      var src = String(t.source || '').toLowerCase();
      if (t.ticker && src.indexOf('twap') < 0) return take('ENGINE · KALSHI FLOOR', t, t.strike, true, '');
      return take('ENGINE ESTIMATE', t, t.strike, false, 'UNOFFICIAL STRIKE — NOT KALSHI-VERIFIED');
    }
    out.warning = (t && t.stale) ? 'ENGINE TELEMETRY STALE — AWAITING OFFICIAL STRIKE'
      : (k && k.stale) ? 'KALSHI LOOKUP STALE — AWAITING OFFICIAL STRIKE'
      : 'AWAITING OFFICIAL KALSHI STRIKE';
    return out;
  }

  function BattleEngine(opts) {
    this.cfg = {};
    var k;
    for (k in DEFAULTS) this.cfg[k] = DEFAULTS[k];
    if (opts) for (k in opts) this.cfg[k] = opts[k];
    // 1-second close series for realised volatility; survives contract rollover.
    this.secT = []; this.secP = [];
    this.emaF = NaN; this.emaS = NaN; this.lastEmaT = 0;
    this.lastPrice = NaN;
    this.reset(null);
  }

  BattleEngine.prototype.reset = function (contract) {
    this.contract = contract || null;   // { ticker, windowStart, windowEnd, strike }
    this.level = 0;
    this.levelSince = -1e9;
    this.lastCrossAt = -1e9;
    this.crossSide = 0;
    this.rallyAt = { P: -1e9, N: -1e9 };
    this.momArmed = 0;
    this.phase = 'OPENING';
    this.events = [];
    this.settled = null;                 // 'yes' | 'no' once Kalshi resolves THIS ticker
  };

  BattleEngine.prototype.observe = function (tS, price) {
    if (!(price > 0) || !(tS > 0)) return;
    this.lastPrice = price;
    var sec = Math.floor(tS);
    var n = this.secT.length;
    if (n && this.secT[n - 1] === sec) this.secP[n - 1] = price;
    else if (!n || sec > this.secT[n - 1]) { this.secT.push(sec); this.secP.push(price); }
    var cut = sec - this.cfg.volWindowS;
    var drop = 0;
    while (drop < this.secT.length && this.secT[drop] < cut) drop++;
    if (drop) { this.secT.splice(0, drop); this.secP.splice(0, drop); }
    // momentum EMAs (continuous-time)
    if (!(this.emaF > 0)) { this.emaF = price; this.emaS = price; this.lastEmaT = tS; return; }
    var dt = clamp(tS - this.lastEmaT, 0, 5); this.lastEmaT = tS;
    this.emaF += (price - this.emaF) * (1 - Math.exp(-dt / 8));
    this.emaS += (price - this.emaS) * (1 - Math.exp(-dt / 30));
  };

  // RMS of 1-second price changes (zero-mean), USD per sqrt(second).
  BattleEngine.prototype.sigma1 = function () {
    var p = this.secP, t = this.secT, s = 0, n = 0, i;
    for (i = 1; i < p.length; i++) {
      var gap = t[i] - t[i - 1];
      if (gap <= 0 || gap > 10) continue;
      var d = (p[i] - p[i - 1]) / Math.sqrt(gap);
      s += d * d; n++;
    }
    var ref = this.lastPrice > 0 ? this.lastPrice : 50000;
    var floor = ref * 0.00001, fallback = ref * 0.00005;
    if (n < 20) return Math.max(fallback, n ? Math.sqrt(s / n) : 0);
    return Math.max(floor, Math.sqrt(s / n));
  };

  BattleEngine.prototype.emit = function (ev) { this.events.push(ev); };
  BattleEngine.prototype.drain = function () { var e = this.events; this.events = []; return e; };

  /**
   * Advance the engine. `now` is the authoritative clock (epoch seconds).
   * input: { price, strike, windowEnd, stale }
   * Returns a snapshot; never mutates trading state (there is none here).
   */
  BattleEngine.prototype.update = function (now, input) {
    var c = this.cfg;
    var price = input.price, strike = input.strike;
    var remS = input.windowEnd > 0 ? (input.windowEnd - now) : NaN;
    var phase = phaseFor(remS);
    var snap = {
      now: now, price: price, strike: strike, remS: remS, phase: phase,
      distance: NaN, z: 0, sigma1: this.sigma1(), sigmaH: NaN, momentum: 0,
      level: this.level, state: STATES[String(this.level)], territory: 0,
      zones: null, stale: !!input.stale, noStrike: !(strike > 0), settled: this.settled
    };

    if (phase !== this.phase) {
      if (!input.stale) this.emit({ type: 'phase', phase: phase, from: this.phase });
      this.phase = phase;
    }

    if (!(strike > 0) || !(price > 0)) {
      snap.territory = 0;
      snap.zones = zoneControl(0);
      return snap;
    }

    var d = price - strike;
    var horizon = clamp(remS > 0 ? remS : c.horizonMinS, c.horizonMinS, c.horizonMaxS);
    var sigmaH = snap.sigma1 * Math.sqrt(horizon);
    var z = d / sigmaH;
    snap.distance = d; snap.z = z; snap.sigmaH = sigmaH;

    var m = 0;
    if (this.emaF > 0) m = (this.emaF - this.emaS) / (snap.sigma1 * Math.sqrt(15));
    snap.momentum = m;

    // Once the contract has closed (or the feed is stale) the battle FREEZES:
    // exact numbers keep updating, but no new market-driven attacks are generated.
    var frozen = input.stale || phase === 'CLOSED' || this.settled;
    if (!frozen) {
      var az = Math.abs(z), sz = sign(z), cur = this.level, curSide = sign(cur), next;
      if (az >= c.domIn) next = 2 * sz;
      else if (az >= c.advIn) next = sz;
      else next = 0;
      // hysteresis: hold the current level while we remain inside its exit band
      if (curSide && curSide === sz) {
        if (Math.abs(cur) === 2 && az >= c.domOut) next = cur;
        else if (Math.abs(cur) >= 1 && az >= c.advOut && Math.abs(next) < 1) next = sz;
      }
      // a state may never favour the side that is on the wrong side of the strike
      if (curSide && sz && curSide !== sz && Math.abs(next) < 1) next = 0;
      if (next !== cur) {
        var escalating = Math.abs(next) > Math.abs(cur) && sign(next) === curSide;
        var dwell = now - this.levelSince;
        if (!escalating || dwell >= c.minEscalateS || cur === 0) {
          this.emit({ type: 'state', from: cur, to: next, key: STATES[String(next)].key });
          this.level = next; this.levelSince = now;
        }
      }
      // strike crossing (restrained momentum transition), with a small dead-band
      var side = Math.abs(z) > 0.05 ? sz : 0;
      if (side && this.crossSide && side !== this.crossSide && now - this.lastCrossAt >= c.crossCooldownS) {
        this.emit({ type: 'cross', to: side > 0 ? 'P' : 'N' });
        this.lastCrossAt = now;
      }
      if (side) this.crossSide = side;
      // momentum reversal → the faction that was losing ground rallies
      if (Math.abs(m) >= c.momentumArm) {
        var ms = sign(m);
        if (this.momArmed && ms !== this.momArmed) {
          var who = ms > 0 ? 'P' : 'N';
          if (now - this.rallyAt[who] >= c.rallyCooldownS) {
            this.emit({ type: 'rally', side: who, momentum: m });
            this.rallyAt[who] = now;
          }
        }
        this.momArmed = ms;
      }
    }

    var lv = this.level, t;
    if (lv === 0) t = clamp(z * 0.25, -0.12, 0.12);
    else if (Math.abs(lv) === 1) t = sign(lv) * (0.30 + 0.15 * clamp((Math.abs(z) - c.advIn) / 0.9, 0, 1));
    else t = sign(lv) * (0.62 + 0.18 * clamp((Math.abs(z) - c.domIn) / 1.5, 0, 1));
    if (this.settled === 'yes') t = 0.85;
    if (this.settled === 'no') t = -0.85;
    snap.level = lv; snap.state = STATES[String(lv)]; snap.territory = t;
    snap.zones = zoneControl(t);
    return snap;
  };

  BattleEngine.prototype.settle = function (result) {
    if (result !== 'yes' && result !== 'no') return false;
    if (this.settled) return false;
    this.settled = result;
    this.emit({ type: 'settled', result: result });
    return true;
  };

  // Which faction holds each cinematic zone for a given front-line position.
  function zoneControl(front) {
    var out = [], i;
    for (i = 0; i < ZONES.length; i++) {
      var z = ZONES[i], d = front - z.c, owner;
      if (d > 0.09) owner = 'P'; else if (d < -0.09) owner = 'N'; else owner = 'C';
      out.push({ id: z.id, name: z.name, owner: owner });
    }
    return out;
  }

  // Cinematic territory share (NOT a probability): 0..100 % of deck length held by the Pearl.
  function territoryPct(front) { return Math.round(clamp((front + 1) / 2, 0, 1) * 100); }

  return {
    BattleEngine: BattleEngine, resolveStrike: resolveStrike, phaseFor: phaseFor,
    zoneControl: zoneControl, territoryPct: territoryPct, STATES: STATES, ZONES: ZONES,
    WINDOW_S: WINDOW_S, clamp: clamp
  };
});
