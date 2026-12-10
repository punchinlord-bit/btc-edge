/*
 * THE BLACK PEARL — Battle for the Caribbean
 * battle-scene.js — cinematic renderer + lightweight battle choreography.
 *
 * The scene is purely visual. It receives a market snapshot (level, territory,
 * phase, stale flag, official settlement) and events from market-engine.js and
 * turns them into coordinated shipboard combat. It never reads or writes any
 * trading state. If it stutters, the financial chart (separate canvas + loop)
 * is unaffected.
 */
(function () {
  'use strict';
  var A = window.PearlArt;
  var TAU = Math.PI * 2, clamp = A.clamp, lerp = A.lerp;
  var BULW = A.BULW;

  var QUALITY = {
    LOW: { fps: 30, dpr: 1.0, chars: 12, smoke: 50, sparks: 40, waves: 9, clouds: false, lightning: false, fires: 1 },
    MEDIUM: { fps: 45, dpr: 1.25, chars: 16, smoke: 90, sparks: 70, waves: 13, clouds: true, lightning: false, fires: 2 },
    HIGH: { fps: 60, dpr: 1.5, chars: 20, smoke: 140, sparks: 100, waves: 16, clouds: true, lightning: true, fires: 3 },
    CINEMATIC: { fps: 60, dpr: 2.0, chars: 24, smoke: 220, sparks: 140, waves: 22, clouds: true, lightning: true, fires: 3 }
  };
  var QORDER = ['LOW', 'MEDIUM', 'HIGH', 'CINEMATIC'];

  // Rosters, in order of inclusion as quality rises (6 → 12 per side).
  var ROSTER = {
    P: [['captain', 'cutlass', 'pistol'], ['mate', 'axe', 'pistol'], ['sword', 'cutlass', null], ['musket', 'musket', null],
      ['gunner', 'rammer', null], ['sword', 'cutlass', null], ['pistol', 'pistol', 'cutlass'], ['carrier', 'none', null],
      ['boarder', 'cutlass', null], ['musket', 'musket', null], ['guard', 'pike', null], ['repair', 'hammer', null]],
    N: [['captain', 'sword', null], ['officer', 'sword', 'pistol'], ['marine', 'musket', null], ['marine', 'musket', null],
      ['gunner', 'rammer', null], ['sailor', 'cutlass', null], ['marine', 'musket', null], ['carrier', 'none', null],
      ['sailor', 'cutlass', null], ['marine', 'musket', null], ['sailor', 'pike', null], ['repair', 'hammer', null]]
  };
  var MELEE = { sword: 1, mate: 1, boarder: 1, guard: 1, sailor: 1 };
  var RANGED = { musket: 1, marine: 1, pistol: 1 };

  var LANES = [0.18, -0.42, 0.55, -0.12, 0.78, -0.68];

  function rnd(a, b) { return a + Math.random() * (b - a); }
  function easeIO(t) { return t < 0.5 ? 2 * t * t : 1 - Math.pow(-2 * t + 2, 2) / 2; }
  function sgn(v) { return v > 0 ? 1 : (v < 0 ? -1 : 0); }

  function Pool(n, make) { this.a = []; this.i = 0; for (var k = 0; k < n; k++) { var o = make(); o.on = false; this.a.push(o); } }
  Pool.prototype.get = function () {
    var a = this.a, n = a.length, k;
    for (k = 0; k < n; k++) { var j = (this.i + k) % n; if (!a[j].on) { this.i = j + 1; a[j].on = true; return a[j]; } }
    var o = a[this.i % n]; this.i++; o.on = true; return o;       // recycle the oldest
  };
  Pool.prototype.count = function () { var c = 0; for (var k = 0; k < this.a.length; k++) if (this.a[k].on) c++; return c; };

  function newPose() { return { lean: 0, head: 0, crouch: 0, dx: 0, rot: 0, sway: 0, sh: [0.2, 0.1], el: [0.3, 0.3], hip: [0.1, -0.1], kn: [0.1, 0.1], wr: [0, 0] }; }

  /* ================================================================ */
  function BattleScene(canvas) {
    this.cv = canvas;
    this.ctx = canvas.getContext('2d', { alpha: false });
    this.W = 10; this.H = 10; this.dpr = 1; this.S = 1; this.ox = 0; this.oy = 0;
    this.qName = 'HIGH'; this.Q = QUALITY.HIGH;
    this.ships = { P: new A.Ship('P'), N: new A.Ship('N') };
    this.art = { P: new A.ShipArt(this.ships.P), N: new A.ShipArt(this.ships.N) };
    this.sails = { P: new A.SailSet(this.ships.P), N: new A.SailSet(this.ships.N) };
    this.t = 0; this.last = 0; this.running = false; this.visible = true;
    this.market = { level: 0, territory: 0, phase: 'MIDDLE', stale: false, noStrike: true, settled: null };
    this.front = 0; this.frontX = 500;
    this.intensity = 0.6;
    this.approach = 1; this.withdraw = 0;
    this.rallyBoost = { P: 0, N: 0 };
    this.flagHoist = { P: 0, N: 0 };
    this.lightning = 0; this.nextLightning = 12;
    this.nextGrenade = 15; this.nextVolley = { P: 8, N: 10 };
    this.downCount = { P: 0, N: 0 };
    this.settleFx = null;
    this.stats = { fps: 0, frameMs: 0, drawn: 0, particles: 0, quality: 'HIGH' };
    this._fpsN = 0; this._fpsT = 0; this._costAcc = 0; this._costN = 0; this.auto = true; this._autoT = 0;
    this._buildWorld();
    this._buildRoster();
    this._buildPools();
    this._o = [0, 0]; this._o2 = [0, 0];
    var self = this;
    this._loop = function (ts) { self._frame(ts); };
  }

  BattleScene.prototype._buildWorld = function () {
    var P = this.ships.P, N = this.ships.N;
    this.cannons = [
      { side: 'P', ship: P, u: 0.58, z: 0.5, dir: 1, recoil: 0, state: 'load', prog: 0.5, cool: 2, gunner: null },
      { side: 'P', ship: P, u: 0.70, z: -0.45, dir: 1, recoil: 0, state: 'load', prog: 0.2, cool: 4, gunner: null },
      { side: 'N', ship: N, u: 0.58, z: 0.5, dir: -1, recoil: 0, state: 'load', prog: 0.6, cool: 3, gunner: null },
      { side: 'N', ship: N, u: 0.70, z: -0.45, dir: -1, recoil: 0, state: 'load', prog: 0.3, cool: 5, gunner: null }
    ];
    this.props = [];
    var addProp = function (ship, u, z, type) { this.props.push({ ship: ship, u: u, z: z, type: type, x: ship.x(u) }); }.bind(this);
    addProp(P, 0.53, 0.62, 'barrel'); addProp(P, 0.64, 0.66, 'shot'); addProp(P, 0.36, 0.55, 'crate'); addProp(P, 0.39, -0.55, 'barrel');
    addProp(P, 0.28, -0.6, 'crate'); addProp(P, 0.86, 0.3, 'crate'); addProp(P, 0.73, 0.2, 'shot');
    addProp(N, 0.53, 0.62, 'barrel'); addProp(N, 0.64, 0.66, 'shot'); addProp(N, 0.36, 0.55, 'crate'); addProp(N, 0.39, -0.55, 'barrel');
    addProp(N, 0.30, 0.25, 'crate'); addProp(N, 0.86, -0.25, 'barrel'); addProp(N, 0.74, 0.18, 'shot');
    this.lanterns = [
      { ship: P, u: 0.02, z: 0.75, y: 16, ghost: true }, { ship: P, u: 0.02, z: -0.75, y: 16, ghost: true },
      { ship: P, u: 0.47, z: 0.0, y: 34, ghost: true }, { ship: P, u: 0.9, z: 0.1, y: 22, ghost: true },
      { ship: N, u: 0.02, z: 0.75, y: 16 }, { ship: N, u: 0.02, z: -0.75, y: 16 },
      { ship: N, u: 0.47, z: 0.0, y: 34 }, { ship: N, u: 0.9, z: -0.1, y: 22 }
    ];
    // preset damage decal + fire spots (deterministic so damage is reversible/consistent)
    var r = A.mulberry32(42), i, sp;
    this.decals = { P: [], N: [] }; this.fireSpots = { P: [], N: [] };
    ['P', 'N'].forEach(function (k) {
      var s = this.ships[k];
      for (i = 0; i < 9; i++) { sp = 0.2 + r() * 0.65; this.decals[k].push({ u: sp, f: 0.15 + r() * 0.5, r: 3 + r() * 4, hole: r() < 0.45, rot: r() * 3 }); }
      this.fireSpots[k] = [{ u: 0.66, z: 0.62 }, { u: 0.33, z: -0.6 }, { u: 0.8, z: -0.2 }];
    }, this);
  };

  BattleScene.prototype._buildRoster = function () {
    var self = this;
    this.chars = [];
    ['P', 'N'].forEach(function (fac) {
      ROSTER[fac].forEach(function (r, i) {
        var c = {
          id: fac + i, idx: i, fac: fac, role: r[0], weapon: r[1], baseWeapon: r[1], off: r[2],
          app: A.appearance(fac, r[0] === 'captain' && fac === 'N' ? 'captain' : r[0], (fac === 'P' ? 1000 : 5000) + i * 77),
          x: 0, z: 0, tx: 0, tz: 0, face: fac === 'P' ? 1 : -1, ph: Math.random() * TAU, spd: 0,
          act: null, actT: 0, actDur: 0, cool: rnd(0.5, 3), pose: newPose(), tp: newPose(), sx: 0, sy: 0, tip: [0, 0], wtip: [0, 0],
          down: false, fsm: 'idle', layer: fac, active: false, cyc: 'idle', cycT: rnd(0, 2), target: null, swing: null, carry: null,
          aimTilt: 0, slotKind: '', task: null, celebrate: false
        };
        if (fac === 'N' && r[0] === 'captain') c.app = A.appearance('N', 'captain', 5000);
        self.chars.push(c);
      });
    });
    this._applyCount();
    this._muster(true);
  };

  BattleScene.prototype._applyCount = function () {
    var per = this.Q.chars / 2;
    for (var i = 0; i < this.chars.length; i++) {
      var c = this.chars[i], was = c.active;
      c.active = c.idx < per;
      if (c.active && !was) { this._placeAtMuster(c); }
    }
  };

  BattleScene.prototype._placeAtMuster = function (c) {
    var s = this.ships[c.fac];
    var u = c.role === 'captain' ? 0.1 : 0.3 + (c.idx % 6) * 0.08;
    c.x = s.x(u); c.z = LANES[c.idx % LANES.length] * 0.8; c.tx = c.x; c.tz = c.z;
  };

  BattleScene.prototype._muster = function (place) {
    for (var i = 0; i < this.chars.length; i++) { if (place) this._placeAtMuster(this.chars[i]); this.chars[i].act = null; this.chars[i].down = false; }
  };

  BattleScene.prototype._buildPools = function () {
    var q = QUALITY.CINEMATIC;
    this.smoke = new Pool(q.smoke, function () { return { x: 0, y: 0, vx: 0, vy: 0, r: 0, gr: 0, life: 0, max: 1, a: 0.5, tex: 0 }; });
    this.sparks = new Pool(q.sparks, function () { return { x: 0, y: 0, vx: 0, vy: 0, life: 0, max: 1, hot: 1 }; });
    this.debris = new Pool(70, function () { return { x: 0, y: 0, vx: 0, vy: 0, rot: 0, vr: 0, life: 0, max: 1, w: 2, h: 1, floor: 999 }; });
    this.drops = new Pool(80, function () { return { x: 0, y: 0, vx: 0, vy: 0, life: 0, max: 1 }; });
    this.rings = new Pool(16, function () { return { x: 0, y: 0, r: 0, life: 0, max: 1 }; });
    this.lights = new Pool(20, function () { return { x: 0, y: 0, r: 0, life: 0, max: 1, k: 'warm', a: 1 }; });
    this.projs = new Pool(14, function () { return { kind: 'ball', x0: 0, y0: 0, x1: 0, y1: 0, t: 0, dur: 1, arc: 0, hit: null, side: 'P', x: 0, y: 0, fuse: 0 }; });
    this.tracers = new Pool(16, function () { return { x0: 0, y0: 0, x1: 0, y1: 0, life: 0, max: 0.08 }; });
  };

  /* ---------------- sizing / quality ---------------- */
  BattleScene.prototype.resize = function (cssW, cssH) {
    cssW = Math.max(50, Math.floor(cssW)); cssH = Math.max(50, Math.floor(cssH));
    var dpr = Math.min(window.devicePixelRatio || 1, this.Q.dpr);
    if (cssW === this.W && cssH === this.H && dpr === this.dpr && this._built) return;
    this.W = cssW; this.H = cssH; this.dpr = dpr;
    this.cv.width = Math.round(cssW * dpr); this.cv.height = Math.round(cssH * dpr);
    this.cv.style.width = cssW + 'px'; this.cv.style.height = cssH + 'px';
    this.S = Math.min(cssW / 1000, cssH / 300);
    this.ox = (cssW - 1000 * this.S) / 2;
    this.oy = cssH - 342 * this.S;
    this._buildCaches();
    this._built = true;
  };
  BattleScene.prototype._buildCaches = function () {
    var ppu = this.S * this.dpr, w = this.cv.width, h = this.cv.height;
    this.art.P.build(ppu); this.art.N.build(ppu);
    this.sails.P.build(ppu); this.sails.N.build(ppu);
    var horizonPx = (150 * this.S + this.oy) * this.dpr;
    this.horizonPx = horizonPx;
    this.moon = { x: (500 * this.S + this.ox) * this.dpr, y: Math.max(22 * this.dpr, (52 * this.S + this.oy) * this.dpr), r: 17 * this.S * this.dpr };
    this.skyC = A.buildSky(w, Math.ceil(horizonPx) + 2, horizonPx, this.moon.x, this.moon.y, this.moon.r);
    this._paintHorizon(this.skyC.getContext('2d'));
    this.cloudC = A.buildClouds(w * 2, Math.ceil(horizonPx * 0.95), 9);
    var ps = Math.max(32, Math.round(56 * ppu));
    this.puffs = [A.puff(ps, 3, [178, 176, 170]), A.puff(ps, 8, [150, 150, 148]), A.puff(ps, 13, [205, 200, 190])];
    this.darkPuff = A.puff(ps, 21, [60, 58, 56]);
    var gs = 128;
    this.glows = { warm: A.glow(gs, '255,170,80'), hot: A.glow(gs, '255,232,190'), teal: A.glow(gs, '70,230,205'), red: A.glow(gs, '255,70,45'), moon: A.glow(gs, '170,210,230') };
    var fw = Math.max(16, Math.round(30 * ppu)), fh = Math.max(10, Math.round(20 * ppu));
    this.flags = { pearl: A.flagTexture('pearl', fw, fh), navy: A.flagTexture('navy', fw, fh) };
    // vignette
    var v = A.mkCanvas(w, h), vg = v.getContext('2d');
    var gr = vg.createRadialGradient(w / 2, h * 0.55, Math.min(w, h) * 0.35, w / 2, h * 0.55, Math.max(w, h) * 0.75);
    gr.addColorStop(0, 'rgba(0,0,0,0)'); gr.addColorStop(1, 'rgba(0,0,0,0.55)');
    vg.fillStyle = gr; vg.fillRect(0, 0, w, h);
    this.vignette = v;
    // sea base
    var sc = A.mkCanvas(1, Math.max(2, h - horizonPx | 0)), sg = sc.getContext('2d'), sgr = sg.createLinearGradient(0, 0, 0, sc.height);
    sgr.addColorStop(0, '#16303e'); sgr.addColorStop(0.18, '#0d2230'); sgr.addColorStop(1, '#030b12');
    sg.fillStyle = sgr; sg.fillRect(0, 0, 1, sc.height);
    this.seaC = sc;
  };
  BattleScene.prototype._paintHorizon = function (g) {
    // distant island fortress and a far frigate silhouette (depth cues)
    var S = this.S * this.dpr, ox = this.ox * this.dpr, oy = this.oy * this.dpr, hy = this.horizonPx;
    g.save(); g.setTransform(S, 0, 0, S, ox, oy);
    var hY = 150;
    g.fillStyle = '#0a141c';
    g.beginPath(); g.moveTo(-200, hY); g.quadraticCurveTo(-60, hY - 26, 60, hY - 14); g.quadraticCurveTo(120, hY - 22, 175, hY); g.closePath(); g.fill();
    g.fillRect(70, hY - 22, 14, 9); g.fillRect(66, hY - 24, 4, 3); g.fillRect(78, hY - 24, 4, 3);
    g.fillStyle = 'rgba(255,190,110,0.6)'; g.fillRect(74, hY - 18, 1.3, 1.3);
    // far frigate
    g.fillStyle = '#0c1720';
    g.beginPath(); g.moveTo(1040, hY - 1); g.lineTo(1100, hY - 1); g.lineTo(1094, hY - 5); g.lineTo(1046, hY - 5); g.closePath(); g.fill();
    g.fillRect(1058, hY - 30, 1, 25); g.fillRect(1074, hY - 34, 1, 29); g.fillRect(1088, hY - 26, 1, 21);
    g.fillStyle = 'rgba(30,48,60,0.8)'; g.fillRect(1052, hY - 26, 12, 9); g.fillRect(1068, hY - 30, 13, 11); g.fillRect(1083, hY - 23, 10, 8);
    g.restore();
  };
  BattleScene.prototype.setQuality = function (name, auto) {
    if (!QUALITY[name]) return;
    if (auto !== undefined) this.auto = !!auto;
    if (name === this.qName && this._built) return;
    this.qName = name; this.Q = QUALITY[name]; this.stats.quality = name;
    this._applyCount();
    this._built = false;
    this.resize(this.W, this.H);
  };

  /* ---------------- market input ---------------- */
  BattleScene.prototype.setMarket = function (m) {
    this.market = m;
    var lv = m.level || 0;
    var ph = m.phase;
    var base = 0.5 + 0.14 * Math.abs(lv);
    if (ph === 'FINAL3') base += 0.18;
    if (ph === 'FINAL1' || ph === 'FINAL15') base += 0.32;
    if (ph === 'CLOSED' || m.stale) base = 0.3;
    if (m.noStrike) base = 0.4;
    this.intensityTarget = clamp(base, 0.2, 1.2);
  };

  BattleScene.prototype.newBattle = function (fromStart) {
    this.approach = fromStart ? 0 : 1;
    this.withdraw = 0; this.front = 0; this.frontX = 500;
    this.ships.P.damage = this.ships.N.damage = 0.08;
    this.ships.P.dmgShown = this.ships.N.dmgShown = 0.08;
    this.flagHoist.P = this.flagHoist.N = 0;
    this.settleFx = null;
    var i;
    for (i = 0; i < this.chars.length; i++) { var c = this.chars[i]; c.act = null; c.down = false; c.celebrate = false; c.swing = null; this._placeAtMuster(c); }
    this.downCount.P = this.downCount.N = 0;
    for (i = 0; i < this.smoke.a.length; i++) this.smoke.a[i].on = false;
    for (i = 0; i < this.projs.a.length; i++) this.projs.a[i].on = false;
    for (i = 0; i < this.cannons.length; i++) { this.cannons[i].state = 'load'; this.cannons[i].prog = Math.random() * 0.5; this.cannons[i].recoil = 0; }
    this._commandAll(1.6);
  };

  BattleScene.prototype.event = function (ev) {
    var self = this;
    if (!ev) return;
    if (ev.type === 'state') {
      var side = ev.to > ev.from ? 'P' : 'N';
      if (ev.to === 0) return;
      var mag = Math.abs(ev.to);
      this._command(side);
      this._volley(side, mag >= 2 ? 1 : 0.6);
      if ((side === 'P' && ev.to > 0) || (side === 'N' && ev.to < 0)) this._board(side);
      if (mag >= 2) setTimeout(function () { self._board(side); }, 900);
    } else if (ev.type === 'cross') {
      this._command('P'); this._command('N');
      this._flash(this.frontX, 190, 120, ev.to === 'P' ? 'teal' : 'red', 0.35);
    } else if (ev.type === 'rally') {
      this._rally(ev.side);
    } else if (ev.type === 'phase') {
      if (ev.phase === 'FINAL3' || ev.phase === 'FINAL1') { this._rally('P', true); this._rally('N', true); }
    } else if (ev.type === 'settled') {
      this.settleFx = { result: ev.result, t: 0 };
      for (var i = 0; i < this.chars.length; i++) { var c = this.chars[i]; if (c.down) { c.act = { type: 'recover', t: 0, dur: 0.8 }; c.down = false; } }
      this.downCount.P = this.downCount.N = 0;
    }
  };

  /* ---------------- choreography helpers ---------------- */
  BattleScene.prototype._actives = function (fac, test) {
    var out = [];
    for (var i = 0; i < this.chars.length; i++) { var c = this.chars[i]; if (c.active && c.fac === fac && (!test || test(c))) out.push(c); }
    return out;
  };
  BattleScene.prototype._busy = function (c) { return c.down || c.swing || (c.act && c.act.type !== 'idle'); };
  BattleScene.prototype._setAct = function (c, type, dur, extra) {
    c.act = { type: type, t: 0, dur: dur };
    if (extra) for (var k in extra) c.act[k] = extra[k];
  };
  BattleScene.prototype._command = function (side) {
    var leaders = this._actives(side, function (c) { return c.role === 'captain' || c.role === 'officer' || c.role === 'mate'; });
    for (var i = 0; i < leaders.length; i++) if (!this._busy(leaders[i])) this._setAct(leaders[i], 'command', 1.3);
  };
  BattleScene.prototype._commandAll = function () { this._command('P'); this._command('N'); };
  BattleScene.prototype._rally = function (side, mild) {
    this.rallyBoost[side] = mild ? 3 : 7;
    var fx = this.frontX, list = this._actives(side), n = 0;
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (c.down) { c.act = { type: 'recover', t: 0, dur: 0.7 }; c.down = false; this.downCount[side] = Math.max(0, this.downCount[side] - 1); continue; }
      if (!this._busy(c) && Math.abs(c.x - fx) < 240 && n < 6) { this._setAct(c, 'rally', 0.9 + Math.random() * 0.3); n++; }
    }
    this._command(side);
    if (!mild) this._volley(side, 0.8);
  };
  BattleScene.prototype._volley = function (side, prob) {
    var k = 0;
    for (var i = 0; i < this.cannons.length; i++) {
      var cn = this.cannons[i];
      if (cn.side !== side || !cn.gunner) continue;
      if (Math.random() > prob) continue;
      if (cn.state === 'load' && cn.prog > 0.4) { cn.state = 'ready'; cn.prog = 1; }
      if (cn.state === 'ready') { cn.fireAt = this.t + 0.25 + k * 0.4; k++; }
    }
    // muskets: Navy fires a disciplined volley, pirates fire raggedly
    var rs = this._actives(side, function (c) { return RANGED[c.role] && !c.down && !c.swing; });
    for (i = 0; i < rs.length; i++) {
      var c = rs[i];
      if (c.cyc === 'aim' || c.cyc === 'ready') { c.cyc = 'aim'; c.cycT = side === 'N' ? 0.3 + Math.random() * 0.12 : Math.random() * 0.9; }
    }
  };
  BattleScene.prototype._board = function (side) {
    if (this.approach < 0.98 || this.settleFx) return;
    var cands = this._actives(side, function (c) { return (c.role === 'boarder' || c.role === 'sword' || c.role === 'sailor') && !c.down && !c.swing; });
    if (!cands.length) return;
    var c = cands[(Math.random() * cands.length) | 0];
    var ownShip = this.ships[side];
    // rope hangs from the fore yard's near arm of the boarder's own ship
    var ye = A.yardEnds(ownShip, 2, A.SAILS[0][0] * ownShip.mastScale[2], A.SAILS[0][2] * ownShip.mastScale[2], [0, 0, 0, 0]);
    var dir = side === 'P' ? 1 : -1;
    var land = clamp(this.frontX + dir * rnd(26, 46), 60, 940);
    if ((side === 'P' && land < 545) || (side === 'N' && land > 455)) land = side === 'P' ? 548 : 452;
    c.swing = { t: 0, dur: 1.5, px: ye[0] + ownShip.dx, py: ye[1], x0: c.x, z0: c.z, x1: land, z1: rnd(-0.3, 0.4), L: 0 };
    c.act = null;
  };

  /* ---------------- walkable deck ---------------- */
  BattleScene.prototype._deckY = function (x) {
    var P = this.ships.P, N = this.ships.N;
    if (x <= 458) return P.deck(clamp(P.u(x), 0, 1));
    if (x >= 542) return N.deck(clamp(N.u(x), 0, 1));
    var yP = P.deck(P.u(458)), yN = N.deck(N.u(542)), plank = Math.max(yP, yN) + BULW;
    if (x < 470) return lerp(yP, plank, (x - 458) / 12);
    if (x > 530) return lerp(plank, yN, (x - 530) / 12);
    return plank + Math.sin((x - 470) / 60 * Math.PI) * -1.5;
  };
  BattleScene.prototype._zLimit = function (x) {
    if (x > 462 && x < 538) return [0.02, 0.4];
    var s = x < 500 ? this.ships.P : this.ships.N, w = s.w(clamp(s.u(x), 0, 1)) - 0.2;
    return [-Math.max(0.05, w), Math.max(0.05, w)];
  };
  BattleScene.prototype._layerOf = function (x) { return x < 462 ? 'P' : (x > 538 ? 'N' : 'B'); };
  BattleScene.prototype._bridged = function () { return this.approach >= 0.98 && !(this.settleFx && this.settleFx.result === 'no' && this.settleFx.t > 3); };
  BattleScene.prototype._clampX = function (c, x) {
    var lo = 40, hi = 960;
    if (!this._bridged()) { if (c.fac === 'P' || c.x < 500) hi = 450; else lo = 550; }
    return clamp(x, lo, hi);
  };

  /* ---------------- slot assignment (the "director") ---------------- */
  BattleScene.prototype._assign = function () {
    var fx = this.frontX, lv = this.market.level || 0, sf = this.settleFx;
    var self = this, bridged = this._bridged();
    ['P', 'N'].forEach(function (fac) {
      var d = fac === 'P' ? -1 : 1;           // direction from the front back toward own side
      var list = self._actives(fac), melee = [], ranged = [], i, c, k;
      for (i = 0; i < list.length; i++) {
        c = list[i]; if (c.swing) continue;
        if (MELEE[c.role]) melee.push(c); else if (RANGED[c.role]) ranged.push(c);
      }
      var won = sf && ((sf.result === 'yes' && fac === 'P') || (sf.result === 'no' && fac === 'N'));
      var lost = sf && !won;
      var engaged = bridged && !sf;
      var meleeFront = engaged ? fx : (fac === 'P' ? Math.min(fx - 40, 430) : Math.max(fx + 40, 570));
      if (!bridged && !sf) meleeFront = fac === 'P' ? 420 : 580;
      // melee lanes
      for (k = 0; k < melee.length; k++) {
        c = melee[k];
        var lane = k % 4, row = Math.floor(k / 4);
        var tx = meleeFront + d * (15 + row * 42 + (lane >= 2 ? 7 : 0));
        var tz = LANES[lane];
        if (lost) { tx = fac === 'P' ? rnd(70, 150) : rnd(870, 940); tz = LANES[k % 6] * 0.9; }
        if (won) { tx = fac === 'P' ? clamp(fx - 20 - k * 22, 380, 640) : clamp(fx + 20 + k * 22, 360, 640); }
        c.slotKind = 'melee'; c.tx = tx; c.tz = tz;
      }
      // ranged: pirates loose & individual, marines in a disciplined rank
      for (k = 0; k < ranged.length; k++) {
        c = ranged[k];
        var rx, rz;
        if (fac === 'N' && c.role === 'marine') {
          var rank = Math.floor(k / 3), file = k % 3;
          rx = fx + 88 + rank * 30; rz = [-0.55, 0.05, 0.6][file];
          if (lv <= -2 && engaged) rx = fx + 70 + rank * 28;
        } else {
          rx = fx + d * (84 + k * 34 + (k % 2) * 10); rz = [0.62, -0.58, 0.2, -0.2][k % 4];
        }
        // marksmen keep firing from the bow/bridge rather than all crossing over
        if (fac === 'P') rx = Math.min(rx, 610 - k * 22); else rx = Math.max(rx, 390 + k * 22);
        if (!bridged && !sf) rx = fac === 'P' ? 330 - k * 30 : 670 + k * 30;
        if (lost) { rx = fac === 'P' ? rnd(60, 170) : rnd(860, 950); }
        c.slotKind = 'ranged'; c.tx = rx; c.tz = rz;
        // snap behind nearby cover (barrels / crates) on own deck
        var best = null, bd = 30;
        for (i = 0; i < self.props.length; i++) {
          var pr = self.props[i];
          if (pr.type === 'shot' || pr.ship.side !== fac) continue;
          var dd = Math.abs(pr.x - rx);
          if (dd < bd) { bd = dd; best = pr; }
        }
        c.cover = best ? { x: best.x + d * 9, z: best.z } : null;
        if (c.cover && !lost && !won && engaged) { c.tx = c.cover.x; c.tz = c.cover.z; }
      }
      // command group
      for (i = 0; i < list.length; i++) {
        c = list[i]; if (c.swing) continue;
        if (c.role === 'captain') {
          if (fac === 'P') {
            c.tx = lv >= 2 && engaged ? fx - 38 : (lv === 1 && engaged ? fx - 100 : Math.max(80, Math.min(fx - 130, 160)));
            if (won) c.tx = clamp(fx - 40, 300, 560);
            if (lost) c.tx = 105;
          } else {
            c.tx = lv <= -2 && engaged ? fx + 95 : 925;
            if (won) c.tx = clamp(fx + 60, 470, 700);
            if (lost) c.tx = 930;
          }
          c.tz = 0.05; c.slotKind = 'command';
        } else if (c.role === 'officer') {
          c.tx = fx + 112; c.tz = -0.35; c.slotKind = 'command';
          if (won) c.tx = clamp(fx + 30, 440, 640);
          if (lost) c.tx = 900;
        } else if (c.role === 'guard') {
          var cap = self._actives(fac, function (q) { return q.role === 'captain'; })[0];
          if (cap) { c.tx = cap.tx + d * 14; c.tz = cap.tz + 0.45; }
          c.slotKind = 'guard';
        } else if (c.role === 'gunner') {
          var cn = null;
          for (k = 0; k < self.cannons.length; k++) if (self.cannons[k].side === fac && (!self.cannons[k].gunner || self.cannons[k].gunner === c)) { cn = self.cannons[k]; break; }
          if (cn) {
            var cx = cn.ship.x(cn.u), owned = fac === 'P' ? cx < fx - 18 : cx > fx + 18;
            if (owned && !lost) { cn.gunner = c; c.tx = cx - cn.dir * 13; c.tz = cn.z + 0.08; c.slotKind = 'gun'; c.gun = cn; }
            else { if (cn.gunner === c) cn.gunner = null; c.gun = null; c.tx = fac === 'P' ? Math.min(fx - 90, 300) : Math.max(fx + 90, 700); c.tz = -0.2; c.slotKind = 'fall'; }
          }
        } else if (c.role === 'carrier') {
          self._carrierTask(c, fac, fx);
        } else if (c.role === 'repair') {
          var s = self.ships[fac];
          if (s.damage > 0.16 && !won) {
            var ru = fac === 'P' ? clamp(s.u(fx - 90), 0.2, 0.6) : clamp(s.u(fx + 90), 0.2, 0.6);
            c.tx = s.x(ru); c.tz = 0.62; c.slotKind = 'repair';
          } else { c.tx = s.x(0.4); c.tz = -0.5; c.slotKind = 'idle'; }
          if (lost) { c.tx = fac === 'P' ? 120 : 900; }
        }
      }
    });
  };
  BattleScene.prototype._carrierTask = function (c, fac, fx) {
    var s = this.ships[fac], hatchX = s.x(0.44);
    if (!c.task) c.task = { leg: 'fetch' };
    var gun = null, k;
    for (k = 0; k < this.cannons.length; k++) if (this.cannons[k].side === fac && this.cannons[k].gunner) { gun = this.cannons[k]; break; }
    if (!gun) { c.tx = hatchX; c.tz = 0.3; c.carry = null; c.slotKind = 'idle'; return; }
    var gx = gun.ship.x(gun.u) - gun.dir * 20;
    if (c.task.leg === 'fetch') { c.tx = hatchX; c.tz = 0.28; c.carry = null; if (Math.abs(c.x - hatchX) < 5) { c.task.leg = 'deliver'; c.carry = fac === 'P' ? 'barrel' : 'crate'; } }
    else { c.tx = gx; c.tz = gun.z - 0.2; if (Math.abs(c.x - gx) < 5) { c.task.leg = 'fetch'; c.carry = null; if (gun.state === 'load') gun.prog = Math.min(1, gun.prog + 0.35); } }
    c.slotKind = 'carry';
  };

  /* ---------------- per-frame simulation ---------------- */
  BattleScene.prototype._update = function (dt) {
    var m = this.market, t = this.t, i, c;
    this.intensity += ((this.intensityTarget || 0.5) - this.intensity) * Math.min(1, dt * 0.6);
    // approach at contract open
    if (this.approach < 1) this.approach = Math.min(1, this.approach + dt / 16);
    var ap = easeIO(this.approach);
    // front line eases toward the market territory (bounded speed → gradual, reversible)
    var targetF = this.approach < 0.98 ? 0 : (m.territory || 0);
    if (m.stale || m.noStrike) targetF = this.front;           // hold ground: no market-driven pushes
    var maxStep = dt * 0.055;
    this.front += clamp(targetF - this.front, -maxStep, maxStep);
    var F = this.front;
    this.frontX = F >= 0 ? lerp(500, 880, F) : lerp(500, 120, -F);
    // ships: gentle sea motion independent of price
    var P = this.ships.P, N = this.ships.N;
    var wd = this.settleFx && this.settleFx.result === 'no' ? Math.min(1, this.settleFx.t / 6) : 0;
    P.dx = -70 * (1 - ap) - 24 * easeIO(wd); N.dx = 70 * (1 - ap);
    P.bob = Math.sin(t * 0.8) * 1.6 + Math.sin(t * 1.9) * 0.5; N.bob = Math.sin(t * 0.72 + 1.3) * 1.5 + Math.sin(t * 2.1) * 0.4;
    P.roll = Math.sin(t * 0.6) * 0.006; N.roll = Math.sin(t * 0.55 + 2) * 0.006;
    // damage (reversible, bounded — the Pearl is never destroyed)
    var dmgP = 0.1 + 0.62 * Math.max(0, -F), dmgN = 0.1 + 0.62 * Math.max(0, F);
    if (this.settleFx) { if (this.settleFx.result === 'yes') dmgN = Math.max(dmgN, 0.6); else dmgP = Math.max(dmgP, 0.55); }
    P.damage += clamp(dmgP - P.damage, -dt * 0.02, dt * 0.03); N.damage += clamp(dmgN - N.damage, -dt * 0.02, dt * 0.03);
    P.dmgShown += (P.damage - P.dmgShown) * Math.min(1, dt * 2); N.dmgShown += (N.damage - N.dmgShown) * Math.min(1, dt * 2);
    this.rallyBoost.P = Math.max(0, this.rallyBoost.P - dt); this.rallyBoost.N = Math.max(0, this.rallyBoost.N - dt);
    if (this.settleFx) {
      this.settleFx.t += dt;
      var win = this.settleFx.result === 'yes' ? 'P' : 'N';
      this.flagHoist[win] = Math.min(1, this.flagHoist[win] + dt / 4);
    }
    // director
    this._assignT = (this._assignT || 0) - dt;
    if (this._assignT <= 0) { this._assign(); this._assignT = 0.25; }
    // characters
    for (i = 0; i < this.chars.length; i++) { c = this.chars[i]; if (c.active) this._updChar(c, dt); }
    this._separate();
    this._duels(dt);
    this._cannonsUpd(dt);
    this._grenades(dt);
    this._fxUpd(dt);
    // periodic officer commands + Navy volleys
    var engaged = this._bridged() && !this.settleFx && !m.stale;
    if (engaged || this.approach < 1) {
      this.nextVolley.N -= dt; this.nextVolley.P -= dt;
      if (this.nextVolley.N <= 0) { this._command('N'); this._volley('N', 0.35 + 0.3 * Math.max(0, -F)); this.nextVolley.N = rnd(11, 18) / (0.6 + this.intensity); }
      if (this.nextVolley.P <= 0) { this._command('P'); this._volley('P', 0.35 + 0.3 * Math.max(0, F)); this.nextVolley.P = rnd(10, 17) / (0.6 + this.intensity); }
    }
    // lightning (atmosphere only)
    if (this.Q.lightning) {
      this.nextLightning -= dt;
      if (this.nextLightning <= 0) { this.lightning = 0.9; this.boltX = rnd(0.1, 0.9); this.nextLightning = rnd(14, 38); }
    }
    this.lightning = Math.max(0, this.lightning - dt * 3.2);
    // ambient battle haze drifting across the decks
    if (!this.settleFx && Math.random() < dt * (0.6 + this.intensity * 1.2) * (this.Q.smoke / 140)) {
      this._smoke(rnd(150, 850), rnd(170, 215), rnd(14, 26), 0.10 + Math.random() * 0.08, 7, -1, 6 + Math.random() * 6);
    }
  };

  BattleScene.prototype._updChar = function (c, dt) {
    var t = this.t;
    // rope swing: overrides everything else
    if (c.swing) {
      var sw = c.swing; sw.t += dt;
      var u = clamp(sw.t / sw.dur, 0, 1), e = easeIO(u);
      if (u >= 1) { c.x = sw.x1; c.z = sw.z1; c.tx = c.x; c.tz = c.z; c.swing = null; this._setAct(c, 'attack', 0.55, { variant: 'overhead' }); return; }
      c.x = lerp(sw.x0, sw.x1, e); c.z = lerp(sw.z0, sw.z1, e);
      return;
    }
    // action timer
    if (c.act) {
      c.act.t += dt;
      if (c.act.t >= c.act.dur) {
        if (c.act.type === 'fall') { c.act = { type: 'recover', t: 0, dur: 0.9 }; c.down = false; this.downCount[c.fac] = Math.max(0, this.downCount[c.fac] - 1); }
        else c.act = null;
      }
    }
    if (c.down) return;
    // movement (blocked while performing rooted actions)
    var rooted = c.act && (c.act.type === 'attack' || c.act.type === 'block' || c.act.type === 'parry' || c.act.type === 'fall' || c.act.type === 'throw' || c.act.type === 'recover');
    var tx = this._clampX(c, c.tx), dx = tx - c.x, dz = c.tz - c.z;
    var dist = Math.sqrt(dx * dx + dz * dz * 676);
    var spd = 0;
    if (!rooted && dist > 1.2) {
      var run = dist > 34 || (this.settleFx && c.slotKind !== 'melee');
      var vmax = run ? 44 : 20;
      if (c.carry) vmax *= 0.75;
      spd = Math.min(vmax, dist * 3);
      c.x += dx / dist * spd * dt;
      c.z += (dz * 26) / dist * spd * dt / 26;
    }
    var lim = this._zLimit(c.x);
    c.z = clamp(c.z, lim[0], lim[1]);
    c.x = this._clampX(c, c.x);
    c.spd = spd;
    c.ph += dt * (spd > 30 ? 11 : 7.5) * (spd > 1 ? 1 : 0);
    // facing: toward the enemy unless running a long way back
    var enemyDir = c.fac === 'P' ? 1 : -1;
    if (spd > 30 && sgn(dx) === -enemyDir && dist > 60) c.face = -enemyDir; else c.face = enemyDir;
    if (this.settleFx && c.celebrate) c.face = enemyDir;
    // role cycles
    var engaged = this._bridged() && !this.settleFx;
    if (RANGED[c.role]) this._rangedCycle(c, dt, dist);
    if (this.settleFx && !c.act) {
      var won = (this.settleFx.result === 'yes') === (c.fac === 'P');
      if (won && dist < 6 && Math.random() < dt * 0.8) this._setAct(c, 'celebrate', rnd(1.2, 2.2));
    }
    c.cool -= dt;
    // idle crew busy-work + leaders' periodic commands
    if (!c.act && (c.role === 'captain' || c.role === 'officer') && c.cool <= 0) { this._setAct(c, 'command', 1.2); c.cool = rnd(5, 10); }
    if (c.role === 'gunner' && c.gun && dist < 4 && !c.act) {
      var cn = c.gun;
      if (cn.state === 'load') this._setAct(c, 'ram', 1.1);
    }
    c.weapon = c.baseWeapon;
    if (c.role === 'gunner') c.weapon = c.act && c.act.type === 'ram' ? 'rammer' : (c.gun && c.gun.state === 'ready' ? 'linstock' : 'cutlass');
    if (c.role === 'repair') c.weapon = c.slotKind === 'repair' && dist < 4 ? 'hammer' : 'cutlass';
    if (c.role === 'carrier') c.weapon = 'none';
    void engaged;
  };

  BattleScene.prototype._rangedCycle = function (c, dt, dist) {
    var m = this.market;
    var canFire = !m.stale && !this.settleFx && dist < 10 && !c.act;
    if (c.role === 'pistol') {
      c.cycT -= dt;
      if (canFire && c.cycT <= 0) {
        var tg = this._pickTarget(c, 160);
        if (tg) { this._setAct(c, 'pistol', 0.5); this._shot(c, tg, 0.4); }
        c.cycT = rnd(5, 9) / (0.6 + this.intensity);
      }
      return;
    }
    c.cycT -= dt;
    if (c.cyc === 'idle' || c.cyc === 'ready') { if (canFire) { c.cyc = 'aim'; c.cycT = rnd(0.9, 1.6); } return; }
    if (c.cyc === 'aim') {
      if (!canFire && !c.act) { c.cyc = 'ready'; return; }
      if (c.cycT <= 0) {
        var target = this._pickTarget(c, 320);
        c.cyc = 'fire'; c.cycT = 0.22;
        if (target) this._shot(c, target, c.role === 'marine' ? 0.22 : 0.26);
      }
    } else if (c.cyc === 'fire') {
      if (c.cycT <= 0) { c.cyc = 'reload'; c.cycT = rnd(3.2, 4.8) / (0.7 + this.intensity * 0.5); }
    } else if (c.cyc === 'reload') {
      if (c.cycT <= 0) c.cyc = 'ready';
    }
  };
  BattleScene.prototype._pickTarget = function (c, range) {
    var best = null, bd = 1e9, efac = c.fac === 'P' ? 'N' : 'P';
    for (var i = 0; i < this.chars.length; i++) {
      var o = this.chars[i];
      if (!o.active || o.fac !== efac || o.down || o.swing) continue;
      var d = Math.abs(o.x - c.x) + Math.random() * 60;
      if (d < range && d < bd) { bd = d; best = o; }
    }
    return best;
  };
  BattleScene.prototype._shot = function (c, tg, reactP) {
    var self = this;
    // flash/smoke are spawned from the drawn muzzle position next frame
    c.pendingShot = { tg: tg, at: this.t + 0.02 };
    if (Math.random() < reactP && !tg.act && !tg.down) {
      setTimeout(function () {
        if (!tg.act && !tg.down && !self.settleFx) self._setAct(tg, Math.random() < 0.8 ? 'duck' : 'stagger', Math.random() < 0.8 ? 0.5 : 0.6);
      }, 120);
    }
  };

  // keep allies from stacking on top of each other
  BattleScene.prototype._separate = function () {
    var cs = this.chars, i, j;
    for (i = 0; i < cs.length; i++) {
      var a = cs[i]; if (!a.active || a.swing) continue;
      for (j = i + 1; j < cs.length; j++) {
        var b = cs[j]; if (!b.active || b.swing || a.fac !== b.fac) continue;
        var dx = b.x - a.x, dz = (b.z - a.z) * 26, d2 = dx * dx + dz * dz;
        if (d2 < 144 && d2 > 0.0001) {
          var d = Math.sqrt(d2), push = (12 - d) * 0.25, nx = dx / d, nz = dz / d;
          if (!a.act) { a.x -= nx * push; a.z -= nz * push / 26; }
          if (!b.act) { b.x += nx * push; b.z += nz * push / 26; }
        }
      }
    }
  };

  // melee pairing + exchange choreography
  BattleScene.prototype._duels = function (dt) {
    if (!this._bridged() || this.settleFx) return;
    var m = this.market;
    var mP = this._actives('P', function (c) { return MELEE[c.role] || c.role === 'captain'; }).filter(function (c) { return c.slotKind === 'melee' || (c.role === 'captain' && (m.level || 0) >= 2); });
    var mN = this._actives('N', function (c) { return MELEE[c.role]; }).filter(function (c) { return c.slotKind === 'melee'; });
    var F = this.front, i, j;
    this._pairs = this._pairs || {};
    for (i = 0; i < mP.length; i++) {
      var p = mP[i];
      if (p.down || p.swing) continue;
      var best = null, bd = 40;
      for (j = 0; j < mN.length; j++) {
        var n = mN[j];
        if (n.down || n.swing) continue;
        var d = Math.abs(n.x - p.x) + Math.abs(n.z - p.z) * 26;
        if (d < bd && n.x > p.x - 4) { bd = d; best = n; }
      }
      if (!best) continue;
      var key = p.id + best.id, pr = this._pairs[key] || (this._pairs[key] = { next: this.t + rnd(0.2, 0.9) });
      p.foe = best; best.foe = p;
      if (this.t < pr.next || p.act || best.act) continue;
      if (m.stale) { pr.next = this.t + rnd(1.2, 2.2); continue; }
      var pPearl = clamp(0.5 + 0.34 * F + (this.rallyBoost.P > 0 ? 0.15 : 0) - (this.rallyBoost.N > 0 ? 0.15 : 0), 0.12, 0.88);
      var att = Math.random() < pPearl ? p : best, def = att === p ? best : p;
      var r = Math.random(), variant = r < 0.55 ? 'slash' : (r < 0.8 ? 'thrust' : 'overhead');
      this._setAct(att, 'attack', 0.56, { variant: variant, foe: def, resolved: false });
      // defender outcome decided now so the reaction starts before impact
      var attAdv = att.fac === 'P' ? F : -F;
      var blockP = clamp(0.74 - 0.28 * Math.max(0, attAdv), 0.38, 0.9);
      var o = Math.random(), outcome;
      if (o < blockP) outcome = Math.random() < 0.65 ? 'block' : 'parry';
      else {
        var limit = Math.max(1, Math.floor(this._actives(def.fac).length * 0.3));
        var fallP = 0.1 + 0.3 * Math.max(0, attAdv);
        outcome = (Math.random() < fallP && this.downCount[def.fac] < limit) ? 'fall' : 'stagger';
      }
      att.act.outcome = outcome;
      if (outcome === 'block' || outcome === 'parry') this._setAct(def, outcome, 0.5, { delay: 0.12 });
      pr.next = this.t + rnd(0.6, 1.35);
    }
    // resolve impacts
    var all = this.chars;
    for (i = 0; i < all.length; i++) {
      var c = all[i];
      if (!c.active || !c.act || c.act.type !== 'attack' || c.act.resolved) continue;
      if (c.act.t < 0.25) continue;
      c.act.resolved = true;
      var foe = c.act.foe; if (!foe) continue;
      var oc = c.act.outcome;
      if (oc === 'block' || oc === 'parry') {
        this._sparks(c.wtip[0], c.wtip[1], oc === 'parry' ? 9 : 6);
        this._flash(c.wtip[0], c.wtip[1], 22, 'hot', 0.35);
        if (oc === 'parry') c.x -= c.face * 3;
      } else if (oc === 'stagger') {
        if (!foe.down) { foe.act = { type: 'stagger', t: 0, dur: 0.6 }; foe.x -= foe.face * 7; }
      } else if (oc === 'fall') {
        if (!foe.down) { foe.act = { type: 'fall', t: 0, dur: rnd(2.2, 3.6) }; foe.down = true; this.downCount[foe.fac]++; foe.x -= foe.face * 5; }
      }
    }
  };

  BattleScene.prototype._cannonsUpd = function (dt) {
    var m = this.market, F = this.front, i;
    for (i = 0; i < this.cannons.length; i++) {
      var cn = this.cannons[i];
      cn.recoil = Math.max(0, cn.recoil - dt * (cn.recoil > 6 ? 18 : 6));
      if (!cn.gunner || !cn.gunner.active) { cn.gunner = null; continue; }
      var g = cn.gunner, gx = cn.ship.x(cn.u) - cn.dir * 13;
      if (Math.abs(g.x - gx) > 6) continue;
      if (cn.state === 'load') {
        if (g.act && g.act.type === 'ram') cn.prog += dt * 0.32;
        if (cn.prog >= 1) { cn.state = 'ready'; cn.wait = rnd(0.5, 3); }
      } else if (cn.state === 'ready') {
        if (m.stale || this.settleFx || m.noStrike) continue;
        var adv = cn.side === 'P' ? F : -F;
        cn.wait -= dt * (0.5 + this.intensity * 0.7 + Math.max(0, adv) * 0.8);
        var go = cn.wait <= 0 || (cn.fireAt && this.t >= cn.fireAt);
        if (go && !g.act) { this._setAct(g, 'linstock', 0.45); cn.state = 'firing'; cn.fireIn = 0.35; cn.fireAt = 0; }
      } else if (cn.state === 'firing') {
        cn.fireIn -= dt;
        if (cn.fireIn <= 0) { this._fireCannon(cn); cn.state = 'load'; cn.prog = 0; }
      }
    }
  };
  BattleScene.prototype._fireCannon = function (cn) {
    var o = this._o, s = cn.ship;
    A.proj(s.x(cn.u), cn.z, s.deck(cn.u), o);
    var mx = o[0] + s.dx + cn.dir * 15, my = o[1] + s.bob - 5.6;
    cn.recoil = 10;
    this._flash(mx, my, 110, 'hot', 1.0);
    this._flash(mx, my, 60, 'warm', 0.9);
    for (var k = 0; k < 7; k++) this._smoke(mx + cn.dir * k * 5, my - k * 0.6, 7 + k * 2.6, 0.36 - k * 0.03, 18 * cn.dir * (1 - k / 8), -4, 3.4 + k * 0.4);
    this._sparks(mx, my, 6);
    // projectile toward the enemy ship
    var es = cn.side === 'P' ? this.ships.N : this.ships.P, r = Math.random(), tu, x1, y1, kind;
    if (r < 0.48) { kind = 'hull'; tu = rnd(0.3, 0.75); A.proj(es.x(tu), es.w(tu), rnd(-14, 4), o); }
    else if (r < 0.72) { kind = 'rig'; tu = es.masts[(Math.random() * 3) | 0]; A.proj(es.x(tu) + rnd(-30, 30), rnd(-0.6, 0.6), rnd(60, 130), o); }
    else if (r < 0.88) { kind = 'deck'; tu = rnd(0.3, 0.8); A.proj(es.x(tu), rnd(-0.5, 0.5), es.deck(tu) + 2, o); }
    else { kind = 'miss'; o[0] = es.x(rnd(0.2, 0.8)) + rnd(-40, 40); o[1] = rnd(300, 330); }
    x1 = o[0] + es.dx; y1 = o[1] + es.bob;
    var p = this.projs.get();
    p.kind = 'ball'; p.x0 = mx; p.y0 = my; p.x1 = x1; p.y1 = y1; p.t = 0; p.dur = rnd(0.45, 0.7); p.arc = rnd(10, 26); p.hit = kind; p.side = cn.side; p.ship = es;
  };

  BattleScene.prototype._grenades = function (dt) {
    if (!this._bridged() || this.settleFx || this.market.stale) return;
    var ph = this.market.phase;
    this.nextGrenade -= dt * (ph === 'FINAL1' || ph === 'FINAL15' ? 2 : 1) * (0.6 + this.intensity * 0.6);
    if (this.nextGrenade > 0) return;
    this.nextGrenade = rnd(16, 32);
    var F = this.front, side = Math.random() < 0.5 + F * 0.35 ? 'P' : 'N';
    var fx = this.frontX;
    var cands = this._actives(side, function (c) { return (c.role === 'mate' || c.role === 'sailor' || c.role === 'sword') && !c.act && !c.down && !c.swing && Math.abs(c.x - fx) < 90; });
    if (!cands.length) return;
    var c = cands[(Math.random() * cands.length) | 0];
    var dir = side === 'P' ? 1 : -1, tx = fx + dir * rnd(30, 60), tz = rnd(-0.4, 0.5);
    this._setAct(c, 'throw', 0.75, { gx: tx, gz: tz, thrown: false });
  };

  /* ---------------- effects ---------------- */
  BattleScene.prototype._smoke = function (x, y, r, a, vx, vy, life, dark) {
    if (this.smoke.count() >= this.Q.smoke) return;
    var s = this.smoke.get();
    s.x = x; s.y = y; s.r = r; s.gr = r * 0.35 + 3; s.a = a; s.vx = vx + 7; s.vy = vy; s.life = 0; s.max = life; s.tex = (Math.random() * 3) | 0; s.dark = !!dark;
    s.rot = Math.random() * TAU;
  };
  BattleScene.prototype._sparks = function (x, y, n) {
    for (var i = 0; i < n; i++) {
      var s = this.sparks.get(), a = Math.random() * TAU, v = rnd(30, 95);
      s.x = x; s.y = y; s.vx = Math.cos(a) * v; s.vy = Math.sin(a) * v - 20; s.life = 0; s.max = rnd(0.15, 0.35);
    }
  };
  BattleScene.prototype._flash = function (x, y, r, k, a) {
    var l = this.lights.get();
    l.x = x; l.y = y; l.r = r; l.k = k; l.a = a; l.life = 0; l.max = r > 80 ? 0.32 : 0.18;
  };
  BattleScene.prototype._splinters = function (x, y, n, floor) {
    for (var i = 0; i < n; i++) {
      var d = this.debris.get(), a = -Math.PI / 2 + rnd(-1.3, 1.3), v = rnd(30, 90);
      d.x = x; d.y = y; d.vx = Math.cos(a) * v; d.vy = Math.sin(a) * v; d.rot = Math.random() * TAU; d.vr = rnd(-14, 14);
      d.life = 0; d.max = rnd(0.8, 1.5); d.w = rnd(1.5, 4); d.h = rnd(0.6, 1.2); d.floor = floor || 330;
    }
  };
  BattleScene.prototype._splash = function (x, y, big) {
    var n = big ? 16 : 7;
    for (var i = 0; i < n; i++) {
      var d = this.drops.get();
      d.x = x + rnd(-3, 3); d.y = y; d.vx = rnd(-14, 14); d.vy = -rnd(40, big ? 110 : 60); d.life = 0; d.max = rnd(0.6, 1.1);
    }
    var r = this.rings.get(); r.x = x; r.y = y; r.r = 2; r.life = 0; r.max = 1.2;
  };
  BattleScene.prototype._explode = function (x, y, side) {
    this._flash(x, y, 120, 'hot', 1.0); this._flash(x, y, 70, 'warm', 0.8);
    for (var k = 0; k < 9; k++) { var a = k / 9 * TAU; this._smoke(x + Math.cos(a) * 5, y + Math.sin(a) * 2 - 4, 8, 0.5, Math.cos(a) * 14, -6 + Math.sin(a) * 3, 3 + Math.random() * 1.5, k % 3 === 0); }
    this._sparks(x, y, 14); this._splinters(x, y, 8, y + 6);
    // nearby enemies are knocked back (non-graphic)
    for (var i = 0; i < this.chars.length; i++) {
      var c = this.chars[i];
      if (!c.active || c.fac === side || c.down || c.swing) continue;
      var dx = c.wsx - x, dy = c.wsy - y, d = Math.sqrt(dx * dx + dy * dy * 4);
      var limit = Math.max(1, Math.floor(this._actives(c.fac).length * 0.3));
      if (d < 14 && this.downCount[c.fac] < limit) { c.act = { type: 'fall', t: 0, dur: rnd(2.2, 3.4) }; c.down = true; this.downCount[c.fac]++; }
      else if (d < 30) { c.act = { type: 'stagger', t: 0, dur: 0.6 }; c.x += sgn(dx || 1) * 5; }
    }
  };

  BattleScene.prototype._fxUpd = function (dt) {
    var i, a, wind = 9;
    a = this.smoke.a;
    for (i = 0; i < a.length; i++) { var s = a[i]; if (!s.on) continue; s.life += dt; if (s.life >= s.max) { s.on = false; continue; } s.x += (s.vx) * dt; s.y += s.vy * dt; s.vx += (wind - s.vx) * dt * 0.4; s.vy += (-3 - s.vy) * dt * 0.3; s.r += s.gr * dt; }
    a = this.sparks.a;
    for (i = 0; i < a.length; i++) { var p = a[i]; if (!p.on) continue; p.life += dt; if (p.life >= p.max) { p.on = false; continue; } p.x += p.vx * dt; p.y += p.vy * dt; p.vy += 220 * dt; }
    a = this.debris.a;
    for (i = 0; i < a.length; i++) {
      var d = a[i]; if (!d.on) continue; d.life += dt; if (d.life >= d.max) { d.on = false; continue; }
      d.x += d.vx * dt; d.y += d.vy * dt; d.vy += 200 * dt; d.rot += d.vr * dt;
      if (d.y > d.floor) { d.y = d.floor; d.vy *= -0.3; d.vx *= 0.5; d.vr *= 0.5; if (d.floor > 290 && Math.random() < 0.3) { this._splash(d.x, d.y, false); d.on = false; } }
    }
    a = this.drops.a;
    for (i = 0; i < a.length; i++) { var q = a[i]; if (!q.on) continue; q.life += dt; if (q.life >= q.max) { q.on = false; continue; } q.x += q.vx * dt; q.y += q.vy * dt; q.vy += 160 * dt; }
    a = this.rings.a;
    for (i = 0; i < a.length; i++) { var r = a[i]; if (!r.on) continue; r.life += dt; if (r.life >= r.max) { r.on = false; continue; } r.r += dt * 26; }
    a = this.lights.a;
    for (i = 0; i < a.length; i++) { var l = a[i]; if (!l.on) continue; l.life += dt; if (l.life >= l.max) l.on = false; }
    a = this.tracers.a;
    for (i = 0; i < a.length; i++) { var tr = a[i]; if (!tr.on) continue; tr.life += dt; if (tr.life >= tr.max) tr.on = false; }
    a = this.projs.a;
    for (i = 0; i < a.length; i++) {
      var pj = a[i]; if (!pj.on) continue;
      pj.t += dt;
      var u = Math.min(1, pj.t / pj.dur);
      pj.x = lerp(pj.x0, pj.x1, u); pj.y = lerp(pj.y0, pj.y1, u) - Math.sin(u * Math.PI) * pj.arc;
      if (pj.kind === 'grenade') {
        if (Math.random() < 0.7) this._sparkTrail(pj.x, pj.y);
        if (u >= 1) {
          pj.fuse += dt;
          if (pj.fuse > 0.55) { pj.on = false; this._explode(pj.x1, pj.y1, pj.side); }
        }
        continue;
      }
      if (u >= 1) {
        pj.on = false;
        if (pj.hit === 'miss') { this._splash(pj.x1, pj.y1, true); this._smoke(pj.x1, pj.y1 - 4, 8, 0.25, 0, -8, 1.6); }
        else {
          this._flash(pj.x1, pj.y1, 50, 'warm', 0.7);
          this._splinters(pj.x1, pj.y1, pj.hit === 'rig' ? 6 : 12, pj.hit === 'hull' ? 330 : pj.y1 + 8);
          this._smoke(pj.x1, pj.y1 - 3, 9, 0.38, 6, -6, 2.6, true);
          this._sparks(pj.x1, pj.y1, 4);
          pj.ship.damage = Math.min(pj.ship.damage + 0.012, 0.8);
          if (pj.hit === 'deck') {
            for (var k = 0; k < this.chars.length; k++) {
              var ch = this.chars[k];
              if (ch.active && !ch.act && !ch.down && Math.abs(ch.wsx - pj.x1) < 22 && Math.abs(ch.wsy - pj.y1) < 14) ch.act = { type: 'stagger', t: 0, dur: 0.55 };
            }
          }
        }
      }
    }
  };
  BattleScene.prototype._sparkTrail = function (x, y) {
    var s = this.sparks.get(); s.x = x; s.y = y; s.vx = rnd(-15, 15); s.vy = rnd(-25, 0); s.life = 0; s.max = 0.18;
  };

  /* ================================================================ */
  /* POSES                                                            */
  /* ================================================================ */
  function setBase(T) {
    T.lean = 0.06; T.head = 0; T.crouch = 0; T.dx = 0; T.rot = 0; T.sway = 0;
    T.sh[0] = 0.25; T.sh[1] = 0.15; T.el[0] = 0.35; T.el[1] = 0.3; T.hip[0] = 0.12; T.hip[1] = -0.1; T.kn[0] = 0.12; T.kn[1] = 0.08; T.wr[0] = 0; T.wr[1] = 0;
  }
  function legsWalk(T, ph, amp) {
    T.hip[0] = Math.sin(ph) * amp; T.hip[1] = Math.sin(ph + Math.PI) * amp;
    T.kn[0] = 0.1 + Math.max(0, Math.cos(ph)) * amp * 1.5; T.kn[1] = 0.1 + Math.max(0, Math.cos(ph + Math.PI)) * amp * 1.5;
    T.crouch = Math.abs(Math.cos(ph)) * 0.9;
  }
  function stance(T) { T.hip[0] = 0.34; T.kn[0] = 0.28; T.hip[1] = -0.3; T.kn[1] = 0.22; T.crouch = 1.6; }
  function guardArms(T, weapon, b) {
    if (weapon === 'musket') { T.sh[0] = 0.95; T.el[0] = 1.5; T.sh[1] = 0.3; T.el[1] = 0.7; return; }
    if (weapon === 'pike') { T.sh[0] = 1.1; T.el[0] = 0.5; T.sh[1] = 0.9; T.el[1] = 0.6; T.wr[0] = 0.25; return; }
    if (weapon === 'none' || !weapon) { T.sh[0] = 0.3 + b; T.el[0] = 0.4; T.sh[1] = 0.2; T.el[1] = 0.4; return; }
    T.sh[0] = 1.0 + b; T.el[0] = 0.75; T.wr[0] = -0.45; T.sh[1] = 0.55; T.el[1] = 0.95;
  }

  BattleScene.prototype._pose = function (c, t) {
    var T = c.tp, act = c.act, b = Math.sin(t * 2.1 + c.ph) * 0.03, w = c.weapon;
    setBase(T);
    var moving = c.spd > 1.5;
    if (c.swing) {
      var sw = c.swing, u = clamp(sw.t / sw.dur, 0, 1);
      T.sh[0] = 3.05; T.el[0] = 0.05; T.sh[1] = 2.3; T.el[1] = 0.6; T.hip[0] = 0.95; T.kn[0] = 1.3; T.hip[1] = 0.6; T.kn[1] = 1.0;
      T.rot = (0.9 - u * 1.8) * 0.5; T.lean = 0.1; return 30;
    }
    if (c.down || (act && act.type === 'fall')) {
      var fu = act ? clamp(act.t / 0.35, 0, 1) : 1;
      T.crouch = 12 * fu; T.hip[0] = 1.45 * fu; T.hip[1] = 1.35 * fu; T.kn[0] = 0.25; T.kn[1] = 0.4; T.lean = -0.5 * fu;
      T.sh[0] = -0.4; T.el[0] = 0.2; T.sh[1] = -0.6; T.el[1] = 0.1; return 12;
    }
    if (!act) {
      if (moving) {
        var amp = c.spd > 30 ? 0.72 : 0.48;
        legsWalk(T, c.ph * (c.face === sgn(c.tx - c.x) || Math.abs(c.tx - c.x) < 2 ? 1 : -1), amp);
        T.lean = c.spd > 30 ? 0.2 : 0.08;
        guardArms(T, w, 0);
        if (w === 'none' || !w) { T.sh[0] = 0.3 - Math.sin(c.ph) * 0.5; T.sh[1] = 0.3 + Math.sin(c.ph) * 0.5; }
        else T.sh[1] = 0.3 + Math.sin(c.ph) * 0.45;
        if (c.carry) { T.sh[0] = 0.95; T.el[0] = 1.15; T.sh[1] = 0.95; T.el[1] = 1.15; }
        T.sway = Math.sin(c.ph) * 0.8;
        return 16;
      }
      // standing behaviours by role / cycle
      if (RANGED[c.role] && c.role !== 'pistol') {
        var kneel = c.cover && Math.abs(c.x - c.cover.x) < 6;
        if (kneel) { T.crouch = 7; T.hip[0] = 1.35; T.kn[0] = 1.4; T.hip[1] = 0.15; T.kn[1] = 1.7; }
        else stance(T);
        if (c.cyc === 'aim' || c.cyc === 'fire') {
          T.sh[0] = 1.38; T.el[0] = 0.28; T.sh[1] = 1.15; T.el[1] = 1.85; T.lean = 0.14; T.head = 0.1;
          if (c.cyc === 'fire') { T.lean = -0.06; T.dx = -1.6; }
        } else if (c.cyc === 'reload') {
          T.sh[1] = 0.45; T.el[1] = 0.6; T.sh[0] = 2.55 + Math.sin(t * 9 + c.ph) * 0.3; T.el[0] = 0.35; T.lean = 0.02;
        } else guardArms(T, w, b);
        return 22;
      }
      if (c.slotKind === 'repair' && w === 'hammer') {
        T.crouch = 8; T.hip[0] = 1.45; T.kn[0] = 1.5; T.hip[1] = 0.1; T.kn[1] = 1.6; T.lean = 0.4;
        T.sh[0] = 1.5 + Math.sin(t * 9 + c.ph) * 0.6; T.el[0] = 0.7; T.sh[1] = 1.0; T.el[1] = 0.5; return 18;
      }
      if (c.role === 'gunner' && c.gun && c.gun.state === 'ready') { stance(T); T.sh[0] = 0.75; T.el[0] = 0.2; T.sh[1] = 0.2; T.el[1] = 0.5; T.lean = 0.05; return 14; }
      if (c.role === 'captain' || c.role === 'officer') {
        if (c.fac === 'N' && c.role === 'captain') { T.sh[0] = -0.2; T.el[0] = 1.3; T.sh[1] = -0.25; T.el[1] = 1.4; T.lean = -0.04; T.hip[0] = 0.1; T.hip[1] = -0.08; return 10; }
        stance(T); guardArms(T, w, b); return 14;
      }
      if (c.role === 'carrier') { T.sh[0] = 0.25; T.sh[1] = 0.2; return 12; }
      stance(T); guardArms(T, w, b); T.lean = 0.12 + b; return 14;
    }
    // actions
    var u = clamp(act.t / act.dur, 0, 1), s, k = 24;
    switch (act.type) {
      case 'attack':
        stance(T);
        if (act.variant === 'thrust') {
          if (u < 0.4) { s = u / 0.4; T.sh[0] = lerp(1.0, 0.6, s); T.el[0] = lerp(0.75, 1.7, s); T.lean = lerp(0.1, -0.05, s); }
          else if (u < 0.58) { s = (u - 0.4) / 0.18; T.sh[0] = lerp(0.6, 1.55, s); T.el[0] = lerp(1.7, 0.02, s); T.wr[0] = 0; T.lean = lerp(-0.05, 0.36, s); T.hip[0] = lerp(0.34, 0.9, s); T.kn[0] = 0.6; T.dx = 5 * s; }
          else { T.sh[0] = 1.5; T.el[0] = 0.1; T.lean = 0.3; T.hip[0] = 0.8; T.kn[0] = 0.55; T.dx = 5 * (1 - (u - 0.58) / 0.42); }
        } else {
          var hi = act.variant === 'overhead' ? 3.35 : 3.0, lo = act.variant === 'overhead' ? 1.0 : 0.6;
          if (u < 0.4) { s = u / 0.4; T.sh[0] = lerp(1.0, hi, s); T.el[0] = lerp(0.75, 0.5, s); T.wr[0] = lerp(-0.45, -1.1, s); T.lean = lerp(0.1, -0.08, s); T.sh[1] = 0.9; }
          else if (u < 0.56) { s = (u - 0.4) / 0.16; T.sh[0] = lerp(hi, lo, s); T.el[0] = lerp(0.5, 0.1, s); T.wr[0] = lerp(-1.1, 0.35, s); T.lean = lerp(-0.08, 0.32, s); T.hip[0] = lerp(0.34, 0.75, s); T.kn[0] = 0.5; T.dx = 3.5 * s; T.sh[1] = 0.2; }
          else { s = (u - 0.56) / 0.44; T.sh[0] = lerp(lo, 1.0, s); T.el[0] = lerp(0.1, 0.75, s); T.wr[0] = lerp(0.35, -0.45, s); T.lean = lerp(0.32, 0.1, s); T.dx = 3.5 * (1 - s); }
        }
        k = 34; break;
      case 'block':
        stance(T);
        if (act.t < (act.delay || 0)) { guardArms(T, w, 0); break; }
        T.sh[0] = 2.1; T.el[0] = 1.05; T.wr[0] = -1.55; T.lean = -0.1; T.crouch = 2.6; T.sh[1] = 1.2; T.el[1] = 1.0; k = 32; break;
      case 'parry':
        stance(T);
        if (act.t < (act.delay || 0)) { guardArms(T, w, 0); break; }
        T.sh[0] = 1.35; T.el[0] = 0.55; T.wr[0] = -1.9; T.lean = -0.04; T.dx = -1; k = 34; break;
      case 'stagger':
        T.lean = -0.36; T.sh[0] = 1.9; T.el[0] = 0.4; T.sh[1] = 1.6; T.el[1] = 0.3; T.hip[0] = -0.15; T.hip[1] = -0.5; T.kn[0] = 0.3; T.kn[1] = 0.5; T.dx = -2 * Math.sin(u * Math.PI); k = 26; break;
      case 'duck':
        T.crouch = 7; T.lean = 0.4; T.hip[0] = 1.0; T.kn[0] = 1.5; T.hip[1] = 0.2; T.kn[1] = 1.2; guardArms(T, w, 0); k = 26; break;
      case 'recover':
        stance(T); guardArms(T, w, 0); T.lean = 0.2; T.crouch = 4 * (1 - u); k = 8; break;
      case 'command':
        stance(T); T.sh[0] = 2.15 + Math.sin(t * 6) * 0.15 * (1 - u); T.el[0] = 0.05; T.wr[0] = -0.1; T.sh[1] = 0.1; T.el[1] = 1.4; T.lean = 0.02; T.head = -0.1; k = 16; break;
      case 'rally':
        T.sh[0] = 3.0 + Math.sin(t * 7) * 0.1; T.el[0] = 0.02; T.wr[0] = -0.2; T.sh[1] = 0.9; T.el[1] = 0.6; T.crouch = Math.abs(Math.sin(t * 8)) * 1.6; T.lean = -0.05; T.head = -0.2; k = 18; break;
      case 'celebrate':
        T.sh[0] = 2.9; T.el[0] = 0.15; T.sh[1] = 2.6; T.el[1] = 0.25; T.wr[0] = -0.3; T.crouch = Math.abs(Math.sin(t * 7 + c.ph)) * 2.2; T.lean = -0.1; T.head = -0.25; k = 14; break;
      case 'throw':
        stance(T);
        if (u < 0.55) { s = u / 0.55; T.sh[0] = lerp(1.0, 3.6, s); T.el[0] = 0.5; T.lean = lerp(0.1, -0.18, s); T.sh[1] = 1.4; }
        else if (u < 0.75) { s = (u - 0.55) / 0.2; T.sh[0] = lerp(3.6, 1.2, s); T.el[0] = 0.15; T.lean = lerp(-0.18, 0.34, s); T.hip[0] = 0.72; T.kn[0] = 0.5; }
        else { T.sh[0] = 1.1; T.el[0] = 0.4; T.lean = 0.25; }
        k = 30; break;
      case 'pistol':
        stance(T); T.sh[0] = 1.55; T.el[0] = 0.04; T.sh[1] = 0.3; T.el[1] = 0.6; T.lean = 0.04; if (u > 0.5) { T.sh[0] = 1.75; T.dx = -0.8; } k = 30; break;
      case 'ram':
        T.crouch = 4; T.lean = 0.45; T.sh[0] = 1.45; T.el[0] = 0.25; T.sh[1] = 1.3; T.el[1] = 0.55; T.hip[0] = 0.55; T.kn[0] = 0.5; T.hip[1] = -0.35; T.kn[1] = 0.25; T.dx = 2.2 * Math.sin(t * 6); k = 18; break;
      case 'linstock':
        stance(T); T.sh[0] = 1.0; T.el[0] = 0.15; T.lean = 0.18; T.sh[1] = 0.6; T.el[1] = 0.9; if (u > 0.75) { T.lean = -0.1; T.dx = -2; } k = 20; break;
      default:
        stance(T); guardArms(T, w, b);
    }
    return k;
  };

  function blendPose(P, T, k) {
    P.lean += (T.lean - P.lean) * k; P.head += (T.head - P.head) * k; P.crouch += (T.crouch - P.crouch) * k;
    P.dx += (T.dx - P.dx) * k; P.rot += (T.rot - P.rot) * k; P.sway += (T.sway - P.sway) * k;
    for (var i = 0; i < 2; i++) {
      P.sh[i] += (T.sh[i] - P.sh[i]) * k; P.el[i] += (T.el[i] - P.el[i]) * k; P.hip[i] += (T.hip[i] - P.hip[i]) * k;
      P.kn[i] += (T.kn[i] - P.kn[i]) * k; P.wr[i] += (T.wr[i] - P.wr[i]) * k;
    }
  }

  /* ================================================================ */
  /* RENDER                                                           */
  /* ================================================================ */
  BattleScene.prototype._shipXform = function (g, s) {
    var pivX = (s.stern + s.bow) / 2, pivY = 290;
    g.translate(s.dx, s.bob);
    g.translate(pivX, pivY); g.rotate(s.roll); g.translate(-pivX, -pivY);
  };
  BattleScene.prototype._design = function (g) {
    var k = this.S * this.dpr;
    g.setTransform(k, 0, 0, k, this.ox * this.dpr, this.oy * this.dpr);
  };

  BattleScene.prototype._render = function (dt) {
    var g = this.ctx, t = this.t, W = this.cv.width, H = this.cv.height, i;
    var F = this.front, m = this.market;
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.globalCompositeOperation = 'source-over'; g.globalAlpha = 1;
    // sky
    g.drawImage(this.skyC, 0, 0);
    if (this.Q.clouds) {
      var cw = this.cloudC.width, off = (t * 4 * this.dpr) % cw;
      g.globalAlpha = 0.9;
      g.drawImage(this.cloudC, -off, 0); g.drawImage(this.cloudC, cw - off, 0);
      if (this.lightning > 0) {
        g.globalCompositeOperation = 'lighter'; g.globalAlpha = this.lightning * 0.5 * (Math.sin(t * 60) > -0.3 ? 1 : 0.3);
        g.drawImage(this.cloudC, -off, 0); g.drawImage(this.cloudC, cw - off, 0);
        this._bolt(g);
        g.globalCompositeOperation = 'source-over';
      }
      g.globalAlpha = 1;
    }
    // sea
    var hz = this.horizonPx;
    g.drawImage(this.seaC, 0, hz, W, H - hz);
    this._design(g);
    this._waves(g, t, 0, 0.55);
    // ships, back to front: Navy, Pearl, then the bridge
    this._drawShip(g, 'N', t);
    this._drawShip(g, 'P', t);
    this._drawBridge(g, t);
    // projectiles, tracers, debris, sparks, smoke
    this._drawFx(g, t);
    // foreground waves + hull foam
    this._foam(g, t);
    this._waves(g, t, 0.55, 1.0);
    // lighting pass
    this._lighting(g, t, F, m);
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.globalCompositeOperation = 'source-over'; g.globalAlpha = 1;
    g.drawImage(this.vignette, 0, 0);
    if (m.stale) { g.fillStyle = 'rgba(10,14,20,0.35)'; g.fillRect(0, 0, W, H); }
  };

  BattleScene.prototype._bolt = function (g) {
    var W = this.cv.width, x = this.boltX * W, y = 0, hz = this.horizonPx * 0.9;
    g.strokeStyle = 'rgba(190,255,245,0.85)'; g.lineWidth = 1.2 * this.dpr;
    g.beginPath(); g.moveTo(x, y);
    var r = A.mulberry32((this.boltX * 1e6) | 0);
    while (y < hz) { x += (r() - 0.5) * 18 * this.dpr; y += (6 + r() * 12) * this.dpr; g.lineTo(x, y); }
    g.stroke();
  };

  BattleScene.prototype._waves = function (g, t, d0, d1) {
    var rows = this.Q.waves, x0 = -this.ox / this.S - 20, x1 = (this.W - this.ox) / this.S + 20;
    var hy = 150, by = 342 + 10, moonX = 500, i, k;
    for (i = 0; i < rows; i++) {
      var d = (i + 0.5) / rows;
      var y = hy + (by - hy) * Math.pow(d, 1.55);
      // split by depth on screen: rows above the hulls' waterline go behind the ships
      var front = y >= 306;
      if ((d0 === 0 && front) || (d0 > 0 && !front)) continue;
      var amp = 0.4 + d * 3.4, step = 26 - d * 14, sp = 0.4 + d * 1.2, kf = 0.035 / (0.4 + d);
      g.beginPath();
      var first = true;
      for (var x = x0; x <= x1; x += step) {
        var yy = y + amp * (Math.sin(x * kf + t * sp + i * 1.7) * 0.65 + Math.sin(x * kf * 2.3 - t * sp * 1.3 + i) * 0.35);
        if (first) { g.moveTo(x, yy); first = false; } else g.lineTo(x, yy);
      }
      g.lineTo(x1, y + 40); g.lineTo(x0, y + 40); g.closePath();
      g.fillStyle = 'rgba(4,14,22,' + (front ? 0.42 + d * 0.3 : 0.18 + d * 0.22) + ')'; g.fill();
      // moonlit crest highlight (brightest under the moon)
      var cg = g.createLinearGradient(x0, 0, x1, 0), mx = clamp((moonX - x0) / (x1 - x0), 0.01, 0.99);
      cg.addColorStop(0, 'rgba(120,160,180,' + (0.05 + d * 0.06) + ')');
      cg.addColorStop(Math.max(0, mx - 0.12), 'rgba(140,180,195,' + (0.08 + d * 0.08) + ')');
      cg.addColorStop(mx, 'rgba(225,240,245,' + (0.35 + d * 0.15) + ')');
      cg.addColorStop(Math.min(1, mx + 0.12), 'rgba(140,180,195,' + (0.08 + d * 0.08) + ')');
      cg.addColorStop(1, 'rgba(120,160,180,' + (0.05 + d * 0.06) + ')');
      g.strokeStyle = cg; g.lineWidth = 0.5 + d * 0.9;
      g.beginPath(); first = true;
      for (x = x0; x <= x1; x += step) {
        yy = y + amp * (Math.sin(x * kf + t * sp + i * 1.7) * 0.65 + Math.sin(x * kf * 2.3 - t * sp * 1.3 + i) * 0.35);
        if (first) { g.moveTo(x, yy); first = false; } else g.lineTo(x, yy);
      }
      g.stroke();
    }
    // shimmering moon path
    if (d0 === 0) {
      g.globalCompositeOperation = 'lighter';
      var r = A.mulberry32((t * 8) | 0);
      for (k = 0; k < 26; k++) {
        var dd = r(), yy2 = hy + 4 + (by - hy) * Math.pow(dd, 1.4), wv = 3 + dd * 22;
        g.fillStyle = 'rgba(200,225,235,' + (0.08 + r() * 0.16) + ')';
        g.fillRect(moonX + (r() - 0.5) * (12 + dd * 70) - wv / 2, yy2, wv, 0.6 + dd);
      }
      g.globalCompositeOperation = 'source-over';
    }
  };

  BattleScene.prototype._foam = function (g, t) {
    var o = this._o, k, s, i;
    for (k = 0; k < 2; k++) {
      s = k ? this.ships.N : this.ships.P;
      g.save(); this._shipXform(g, s);
      g.strokeStyle = 'rgba(200,220,225,0.22)'; g.lineWidth = 0.9;
      for (i = 0; i < 26; i++) {
        var u = i / 26 + 0.01;
        A.proj(s.x(u), s.w(u) * 1.07, -s.freeboard(u), o);
        var w = 4 + Math.sin(t * 3 + i * 1.3) * 2;
        g.beginPath(); g.moveTo(o[0] - w, o[1] + 1.5 + Math.sin(t * 2 + i) * 0.6); g.quadraticCurveTo(o[0], o[1] + 0.4, o[0] + w, o[1] + 1.5 + Math.cos(t * 2 + i) * 0.6); g.stroke();
      }
      // bow wash
      A.proj(s.x(0.98), s.w(0.98), -s.freeboard(0.98), o);
      g.fillStyle = 'rgba(210,230,235,0.18)';
      g.beginPath(); g.ellipse(o[0] + s.dir * 6, o[1] + 2, 14, 3, 0, 0, TAU); g.fill();
      g.restore();
    }
  };

  BattleScene.prototype._drawShip = function (g, side, t) {
    var s = this.ships[side], art = this.art[side], o = this._o, i, k;
    g.save(); this._shipXform(g, s);
    art.draw(g, 'back');
    // decals on the deck (scorch) when damaged
    var nd = Math.floor(s.dmgShown * 8);
    for (i = 0; i < nd && i < this.decals[side].length; i++) {
      var dc = this.decals[side][i];
      A.proj(s.x(dc.u), (dc.f - 0.4) * 1.6, s.deck(dc.u), o);
      g.fillStyle = 'rgba(0,0,0,0.35)'; g.beginPath(); g.ellipse(o[0], o[1], dc.r * 1.2, dc.r * 0.45, 0, 0, TAU); g.fill();
    }
    art.draw(g, 'rig');
    this.sails[side].draw(g, t, s.dmgShown, 1);
    // flags
    var fl = this.flags[side === 'P' ? 'pearl' : 'navy'];
    A.proj(s.x(0.005), 0, s.deck(0) + 6, o);
    var fx = o[0] - s.dir * 6, fy = o[1] - 52;
    if (side === 'P') A.drawFlag(g, fl, fx, fy, 22, 14, t, 1, 1);
    else { var mb = [0, 0]; A.proj(s.x(s.masts[0]), 0, s.deck(s.masts[0]), mb); A.drawFlag(g, fl, mb[0], mb[1] - 300 * s.mastScale[0] - 10 + 60, 22, 14, t, 1, 1); }
    // victory colours hoisted up the mainmast
    var hoist = this.flagHoist[side];
    if (hoist > 0) {
      var mb2 = [0, 0]; A.proj(s.x(s.masts[1]), 0, s.deck(s.masts[1]), mb2);
      var hy = lerp(mb2[1] - 60, mb2[1] - 250, easeIO(hoist));
      A.drawFlag(g, fl, mb2[0], hy, 34, 22, t * 1.1, 1.2, 1);
    }
    // pennant on the Navy main topmast
    if (side === 'N') {
      var mb3 = [0, 0]; A.proj(s.x(s.masts[1]), 0, s.deck(s.masts[1]), mb3);
      g.strokeStyle = '#b02020'; g.lineWidth = 1.4; g.beginPath(); g.moveTo(mb3[0], mb3[1] - 250);
      for (k = 1; k <= 8; k++) g.lineTo(mb3[0] + k * 6, mb3[1] - 250 + Math.sin(t * 5 - k * 0.8) * k * 0.6);
      g.stroke();
    }
    // sortable deck objects: props, cannons, lanterns' posts, characters on this deck
    var list = this._sortList || (this._sortList = []);
    list.length = 0;
    for (i = 0; i < this.props.length; i++) if (this.props[i].ship === s) list.push({ z: this.props[i].z, x: this.props[i].x, kind: 'prop', o: this.props[i] });
    for (i = 0; i < this.cannons.length; i++) if (this.cannons[i].ship === s) list.push({ z: this.cannons[i].z, x: s.x(this.cannons[i].u), kind: 'gun', o: this.cannons[i] });
    for (i = 0; i < this.chars.length; i++) { var c = this.chars[i]; if (c.active && !c.swing && this._layerOf(c.x) === side) list.push({ z: c.z, x: c.x, kind: 'char', o: c }); }
    list.sort(function (a, b) { return a.z - b.z || a.x - b.x; });
    for (i = 0; i < list.length; i++) this._drawItem(g, list[i], s, t);
    // fires on deck when heavily damaged
    var nf = Math.min(this.Q.fires, Math.max(0, Math.floor((s.dmgShown - 0.38) * 7)));
    for (i = 0; i < nf; i++) { var fs = this.fireSpots[side][i]; A.proj(s.x(fs.u), fs.z, s.deck(fs.u), o); this._fire(g, o[0], o[1], t, i, s); }
    art.draw(g, 'front');
    // hull damage: holes + scorch
    for (i = 0; i < nd && i < this.decals[side].length; i++) {
      var d2 = this.decals[side][i];
      A.proj(s.x(d2.u), s.w(d2.u) * 1.05, lerp(s.deck(d2.u) + BULW, -s.freeboard(d2.u), d2.f), o);
      var sg = g.createRadialGradient(o[0], o[1], 0, o[0], o[1], d2.r * 2.2);
      sg.addColorStop(0, 'rgba(0,0,0,0.75)'); sg.addColorStop(1, 'rgba(0,0,0,0)');
      g.fillStyle = sg; g.beginPath(); g.arc(o[0], o[1], d2.r * 2.2, 0, TAU); g.fill();
      if (d2.hole) {
        g.fillStyle = '#050403'; g.beginPath();
        for (k = 0; k < 7; k++) { var a = k / 7 * TAU + d2.rot, rr = d2.r * (0.5 + (k % 2) * 0.35); if (!k) g.moveTo(o[0] + Math.cos(a) * rr, o[1] + Math.sin(a) * rr * 0.8); else g.lineTo(o[0] + Math.cos(a) * rr, o[1] + Math.sin(a) * rr * 0.8); }
        g.closePath(); g.fill();
        g.strokeStyle = 'rgba(160,120,80,0.6)'; g.lineWidth = 0.5; g.stroke();
      }
    }
    // lanterns (in front of the hull where they hang on the near rail)
    for (i = 0; i < this.lanterns.length; i++) {
      var L = this.lanterns[i]; if (L.ship !== s) continue;
      A.proj(s.x(L.u), L.z, s.deck(L.u) + L.y, o);
      L.sx = o[0] + s.dx; L.sy = o[1] + s.bob;
      L.fl = A.drawLantern(g, o[0], o[1], t, i, L.ghost);
    }
    g.restore();
  };

  BattleScene.prototype._drawItem = function (g, it, s, t) {
    var o = this._o, x, y;
    if (it.kind === 'prop') {
      var p = it.o; A.proj(p.x, p.z, s.deck(s.u(p.x)), o);
      if (p.type === 'barrel') A.drawBarrel(g, o[0], o[1], 1, s.side === 'P');
      else if (p.type === 'crate') A.drawCrate(g, o[0], o[1], 0.9);
      else A.drawShotPile(g, o[0], o[1]);
    } else if (it.kind === 'gun') {
      var cn = it.o; A.proj(s.x(cn.u), cn.z, s.deck(cn.u), o);
      A.drawCannon(g, cn, o);
    } else {
      var c = it.o;
      var k = this._pose(c, t);
      blendPose(c.pose, c.tp, Math.min(1, k * this._dt));
      A.proj(c.x, c.z, this._deckY(c.x), o);
      c.sx = o[0]; c.sy = o[1];
      c.match = 0.5 + 0.5 * Math.sin(t * 20 + c.ph);
      A.drawCharacter(g, c, t);
      c.wtip[0] = c.tip[0] + s.dx; c.wtip[1] = c.tip[1] + s.bob;
      c.wsx = c.sx + s.dx; c.wsy = c.sy + s.bob - 18;
      this._afterDraw(c);
    }
    void x; void y;
  };

  // muzzle effects + grenade release happen at the drawn weapon position
  BattleScene.prototype._afterDraw = function (c) {
    if (c.pendingShot && this.t >= c.pendingShot.at) {
      var tg = c.pendingShot.tg; c.pendingShot = null;
      var mx = c.wtip[0], my = c.wtip[1];
      this._flash(mx, my, c.weapon === 'pistol' ? 26 : 38, 'hot', 0.85);
      this._smoke(mx + c.face * 2, my, 4, 0.42, c.face * 16, -3, 2.4);
      this._smoke(mx + c.face * 6, my - 1, 3, 0.3, c.face * 22, -4, 1.8);
      var s = this.sparks.get(); s.x = mx; s.y = my; s.vx = c.face * 120; s.vy = -10; s.life = 0; s.max = 0.08;
      if (tg && tg.wsx) { var tr = this.tracers.get(); tr.x0 = mx; tr.y0 = my; tr.x1 = tg.wsx + rnd(-4, 4); tr.y1 = tg.wsy + rnd(-6, 4); tr.life = 0; tr.max = 0.07; }
    }
    if (c.act && c.act.type === 'throw' && !c.act.thrown && c.act.t > c.act.dur * 0.62) {
      c.act.thrown = true;
      var p = this.projs.get(), o = this._o;
      A.proj(c.act.gx, c.act.gz, this._deckY(c.act.gx), o);
      var es = this._layerOf(c.act.gx) === 'N' ? this.ships.N : this.ships.P;
      p.kind = 'grenade'; p.x0 = c.wtip[0]; p.y0 = c.wtip[1]; p.x1 = o[0] + es.dx; p.y1 = o[1] + es.bob; p.t = 0; p.dur = 0.75; p.arc = 30; p.fuse = 0; p.side = c.fac;
    }
  };

  BattleScene.prototype._fire = function (g, x, y, t, i, s) {
    var k, h = 9 + Math.sin(t * 9 + i) * 2;
    g.globalCompositeOperation = 'lighter';
    for (k = 0; k < 3; k++) {
      var w = 5 - k * 1.3, hh = h * (1 - k * 0.22), sw = Math.sin(t * 12 + k * 2 + i) * 1.4;
      g.fillStyle = k === 0 ? 'rgba(255,90,20,0.55)' : (k === 1 ? 'rgba(255,160,40,0.6)' : 'rgba(255,230,140,0.7)');
      g.beginPath(); g.moveTo(x - w, y); g.quadraticCurveTo(x - w * 0.6 + sw, y - hh * 0.6, x + sw * 1.5, y - hh); g.quadraticCurveTo(x + w * 0.6 + sw, y - hh * 0.5, x + w, y); g.closePath(); g.fill();
    }
    g.globalCompositeOperation = 'source-over';
    if (Math.random() < 0.08) this._smoke(x + s.dx, y + s.bob - h, 5, 0.3, 4, -10, 3, true);
    this._fireLights = this._fireLights || [];
    this._fireLights.push(x + s.dx, y + s.bob - 4);
  };

  BattleScene.prototype._drawBridge = function (g, t) {
    var P = this.ships.P, N = this.ships.N, o = this._o, o2 = this._o2, i;
    var bridged = this._bridged();
    var bdx = (P.dx + N.dx) / 2, bb = (P.bob + N.bob) / 2;
    g.save(); g.translate(bdx, bb);
    if (bridged) {
      // grappling lines (catenaries) with iron hooks
      for (i = 0; i < 3; i++) {
        var zz = -0.5 + i * 0.45;
        A.proj(452 + P.dx - bdx, zz * 0.6, P.deck(P.u(452)) + BULW, o); A.proj(548 + N.dx - bdx, zz * 0.6, N.deck(N.u(548)) + BULW, o2);
        g.strokeStyle = 'rgba(20,15,10,0.9)'; g.lineWidth = 0.7;
        g.beginPath(); g.moveTo(o[0], o[1]); g.quadraticCurveTo((o[0] + o2[0]) / 2, Math.max(o[1], o2[1]) + 10, o2[0], o2[1]); g.stroke();
        g.strokeStyle = '#2a2a2c'; g.lineWidth = 0.9; g.beginPath(); g.arc(o2[0], o2[1] + 1.4, 1.6, Math.PI, TAU * 0.95); g.stroke();
      }
      // boarding plank
      var y0 = this._deckY(470), y1 = this._deckY(530);
      A.proj(466, 0.06, y0, o); A.proj(534, 0.06, y1, o2);
      var o3 = [0, 0], o4 = [0, 0]; A.proj(466, 0.38, y0, o3); A.proj(534, 0.38, y1, o4);
      g.fillStyle = '#4a3828';
      g.beginPath(); g.moveTo(o[0], o[1]); g.quadraticCurveTo(500, (o[1] + o2[1]) / 2 + 1.5, o2[0], o2[1]); g.lineTo(o4[0], o4[1]); g.quadraticCurveTo(500, (o3[1] + o4[1]) / 2 + 1.5, o3[0], o3[1]); g.closePath(); g.fill();
      g.strokeStyle = '#1a120a'; g.lineWidth = 0.6; g.stroke();
      g.fillStyle = '#2e2216'; g.beginPath(); g.moveTo(o3[0], o3[1]); g.quadraticCurveTo(500, (o3[1] + o4[1]) / 2 + 1.5, o4[0], o4[1]); g.lineTo(o4[0], o4[1] + 2); g.quadraticCurveTo(500, (o3[1] + o4[1]) / 2 + 3.5, o3[0], o3[1] + 2); g.closePath(); g.fill();
      g.strokeStyle = 'rgba(0,0,0,0.5)'; g.lineWidth = 0.4;
      for (i = 1; i < 8; i++) { var f = i / 8; g.beginPath(); g.moveTo(lerp(o[0], o2[0], f), lerp(o[1], o2[1], f) + Math.sin(f * Math.PI) * 0.8); g.lineTo(lerp(o3[0], o4[0], f), lerp(o3[1], o4[1], f) + Math.sin(f * Math.PI) * 0.8); g.stroke(); }
    }
    // characters on the bridge
    var list = [];
    for (i = 0; i < this.chars.length; i++) { var c = this.chars[i]; if (c.active && !c.swing && this._layerOf(c.x) === 'B') list.push(c); }
    list.sort(function (a, b) { return a.z - b.z; });
    var fake = { dx: bdx, bob: bb, side: 'B' };
    for (i = 0; i < list.length; i++) this._drawItem(g, { kind: 'char', o: list[i] }, fake, t);
    g.restore();
    // boarding ropes from both fore yards; swingers ride them
    for (var k = 0; k < 2; k++) {
      var s = k ? N : P, fac = k ? 'N' : 'P';
      var ye = A.yardEnds(s, 2, A.SAILS[0][0] * s.mastScale[2], A.SAILS[0][2] * s.mastScale[2], [0, 0, 0, 0]);
      var px = ye[0] + s.dx, py = ye[1] + s.bob;
      var sw = null;
      for (i = 0; i < this.chars.length; i++) if (this.chars[i].active && this.chars[i].swing && this.chars[i].fac === fac) { sw = this.chars[i]; break; }
      g.strokeStyle = 'rgba(25,18,12,0.95)'; g.lineWidth = 0.7;
      if (sw) {
        var S0 = sw.swing, u = clamp(S0.t / S0.dur, 0, 1), e = easeIO(u);
        var gx = lerp(S0.x0, S0.x1, e), gz = lerp(S0.z0, S0.z1, e), gy = this._deckY(gx);
        A.proj(gx, gz, gy, o);
        var lift = Math.sin(u * Math.PI) * 26;
        var fx = o[0], fy = o[1] - lift;
        var hx = fx, hy = fy - 30;
        g.beginPath(); g.moveTo(px, py); g.lineTo(hx, hy); g.stroke();
        sw.sx = fx; sw.sy = fy;
        var kk = this._pose(sw, t); blendPose(sw.pose, sw.tp, Math.min(1, kk * this._dt));
        sw.pose.rot = Math.atan2(hx - px, py - hy) * 0.6 * sw.face;
        A.drawCharacter(g, sw, t);
        sw.wtip[0] = sw.tip[0]; sw.wtip[1] = sw.tip[1]; sw.wsx = fx; sw.wsy = fy - 18;
      } else {
        A.proj(s.x(0.62), 0.55, s.deck(0.62) + BULW, o);
        var sway = Math.sin(t * 1.3 + k) * 3;
        g.beginPath(); g.moveTo(px, py); g.quadraticCurveTo(px + sway, (py + o[1] + s.bob) / 2, o[0] + s.dx + sway, o[1] + s.bob); g.stroke();
      }
    }
  };

  BattleScene.prototype._drawFx = function (g, t) {
    var i, a;
    // tracers
    a = this.tracers.a; g.lineWidth = 0.6;
    for (i = 0; i < a.length; i++) { var tr = a[i]; if (!tr.on) continue; g.strokeStyle = 'rgba(255,230,170,' + (0.7 * (1 - tr.life / tr.max)) + ')'; g.beginPath(); g.moveTo(tr.x0, tr.y0); g.lineTo(lerp(tr.x0, tr.x1, 0.6), lerp(tr.y0, tr.y1, 0.6)); g.stroke(); }
    // projectiles
    a = this.projs.a;
    for (i = 0; i < a.length; i++) {
      var p = a[i]; if (!p.on) continue;
      if (p.kind === 'ball') {
        g.strokeStyle = 'rgba(200,200,200,0.18)'; g.lineWidth = 1.6;
        var u = Math.max(0, p.t / p.dur - 0.08), bx = lerp(p.x0, p.x1, u), by = lerp(p.y0, p.y1, u) - Math.sin(u * Math.PI) * p.arc;
        g.beginPath(); g.moveTo(bx, by); g.lineTo(p.x, p.y); g.stroke();
        g.fillStyle = '#0c0c0d'; g.beginPath(); g.arc(p.x, p.y, 2.1, 0, TAU); g.fill();
        g.fillStyle = 'rgba(255,255,255,0.3)'; g.fillRect(p.x - 1, p.y - 1.2, 0.8, 0.8);
      } else {
        g.fillStyle = '#111'; g.beginPath(); g.arc(p.x, p.y, 1.8, 0, TAU); g.fill();
        g.fillStyle = 'rgba(255,190,90,0.95)'; g.fillRect(p.x + 1, p.y - 2.6, 1, 1);
      }
    }
    // debris (splinters)
    a = this.debris.a; g.fillStyle = '#6b4c30';
    for (i = 0; i < a.length; i++) { var d = a[i]; if (!d.on) continue; g.save(); g.translate(d.x, d.y); g.rotate(d.rot); g.globalAlpha = 1 - d.life / d.max * 0.5; g.fillRect(-d.w / 2, -d.h / 2, d.w, d.h); g.restore(); }
    g.globalAlpha = 1;
    // water drops + rings
    a = this.drops.a; g.fillStyle = 'rgba(210,230,240,0.75)';
    for (i = 0; i < a.length; i++) { var q = a[i]; if (!q.on) continue; g.fillRect(q.x, q.y, 1.1, 1.6); }
    a = this.rings.a;
    for (i = 0; i < a.length; i++) { var r = a[i]; if (!r.on) continue; g.strokeStyle = 'rgba(210,230,240,' + (0.5 * (1 - r.life / r.max)) + ')'; g.lineWidth = 0.7; g.beginPath(); g.ellipse(r.x, r.y, r.r, r.r * 0.25, 0, 0, TAU); g.stroke(); }
    // smoke (black powder; lit from above by the moon)
    a = this.smoke.a;
    var clear = this.settleFx ? Math.max(0.15, 1 - this.settleFx.t / 5) : 1;
    for (i = 0; i < a.length; i++) {
      var s = a[i]; if (!s.on) continue;
      var lf = s.life / s.max, al = s.a * (lf < 0.1 ? lf / 0.1 : 1 - (lf - 0.1) / 0.9) * clear;
      if (al <= 0.01) continue;
      g.globalAlpha = al;
      var tex = s.dark ? this.darkPuff : this.puffs[s.tex];
      g.drawImage(tex, s.x - s.r, s.y - s.r, s.r * 2, s.r * 2);
    }
    g.globalAlpha = 1;
    // sparks (additive)
    g.globalCompositeOperation = 'lighter';
    a = this.sparks.a;
    for (i = 0; i < a.length; i++) {
      var sp = a[i]; if (!sp.on) continue;
      var k = 1 - sp.life / sp.max;
      g.strokeStyle = 'rgba(255,' + (180 + 70 * k | 0) + ',' + (90 + 120 * k | 0) + ',' + k + ')'; g.lineWidth = 0.7;
      g.beginPath(); g.moveTo(sp.x, sp.y); g.lineTo(sp.x - sp.vx * 0.02, sp.y - sp.vy * 0.02); g.stroke();
    }
    g.globalCompositeOperation = 'source-over';
  };

  BattleScene.prototype._lighting = function (g, t, F, m) {
    var i, a, W = this.cv.width, H = this.cv.height;
    // colour grade (multiply): cool moonlight, warming/teal-ing with the battle
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.globalCompositeOperation = 'multiply';
    var pe = Math.max(0, F), ne = Math.max(0, -F);
    var r = 176 + 26 * ne - 8 * pe, gg = 188 + 12 * pe - 6 * ne, b = 206 + 8 * pe - 20 * ne;
    if (this.settleFx) { if (this.settleFx.result === 'yes') { r += 14; gg += 18; b += 6; } else { r += 18; gg += 2; b -= 8; } }
    g.fillStyle = 'rgb(' + (r | 0) + ',' + (gg | 0) + ',' + (b | 0) + ')';
    g.fillRect(0, 0, W, H);
    // additive lights in design space
    g.globalCompositeOperation = 'lighter';
    this._design(g);
    var gl = this.glows, self = this;
    function light(tex, x, y, rad, al) { if (al <= 0.005) return; g.globalAlpha = Math.min(1, al); g.drawImage(tex, x - rad, y - rad, rad * 2, rad * 2); }
    function reflect(tex, x, y, rad, al) {           // streak on the water below a light
      if (al <= 0.01 || y > 300) return;
      var wy = 300 + (300 - y) * 0.15;
      g.globalAlpha = Math.min(1, al * 0.45); g.drawImage(tex, x - rad * 0.28, wy - rad * 0.2, rad * 0.56, rad * 1.4);
    }
    // moon
    light(gl.moon, 500, 52, 130, 0.16);
    // lanterns: Pearl warm with ghostly teal halo (brighter when the Pearl leads); Navy warm brass
    for (i = 0; i < this.lanterns.length; i++) {
      var L = this.lanterns[i]; if (L.sx === undefined) continue;
      var fl = L.fl || 1, isP = L.ship.side === 'P';
      var boost = isP ? 0.75 + 0.5 * pe : 0.75 + 0.5 * ne;
      light(gl.warm, L.sx, L.sy, 40, 0.32 * fl * boost);
      if (isP) light(gl.teal, L.sx, L.sy, 70, (0.08 + 0.12 * pe) * fl);
      reflect(gl.warm, L.sx, L.sy, 40, 0.5 * fl * boost);
    }
    // cabin windows
    light(gl.warm, this.ships.P.x(0.06) + this.ships.P.dx - 6, 238, 30, 0.22);
    light(gl.warm, this.ships.N.x(0.06) + this.ships.N.dx + 6, 238, 30, 0.22);
    // faction ambience
    light(gl.teal, 250 + this.ships.P.dx, 230, 260, 0.04 + 0.1 * pe);
    light(gl.red, 750 + this.ships.N.dx, 230, 260, 0.03 + 0.08 * ne);
    if (this.settleFx && this.settleFx.result === 'yes') { light(gl.teal, 300, 200, 320, 0.12); light(gl.warm, 300, 200, 220, 0.12); }
    if (this.settleFx && this.settleFx.result === 'no') { light(gl.warm, 700, 200, 240, 0.12); light(gl.red, 700, 200, 300, 0.08); }
    // fires
    var fls = this._fireLights || [];
    for (i = 0; i < fls.length; i += 2) { light(gl.warm, fls[i], fls[i + 1], 48, 0.45 + Math.random() * 0.15); reflect(gl.warm, fls[i], fls[i + 1], 48, 0.4); }
    this._fireLights = [];
    // transient flashes (cannon fire illuminates nearby characters and timber)
    a = this.lights.a;
    for (i = 0; i < a.length; i++) {
      var l = a[i]; if (!l.on) continue;
      var k = 1 - l.life / l.max, al = l.a * k * k;
      var tex = gl[l.k] || gl.warm;
      light(tex, l.x, l.y, l.r, al);
      reflect(tex, l.x, l.y, l.r, al);
    }
    if (this.lightning > 0) { g.setTransform(1, 0, 0, 1, 0, 0); g.globalAlpha = this.lightning * 0.08; g.fillStyle = '#9fe8e0'; g.fillRect(0, 0, W, H); }
    g.globalAlpha = 1;
    g.globalCompositeOperation = 'source-over';
    void self;
  };

  /* ================================================================ */
  /* LOOP                                                             */
  /* ================================================================ */
  BattleScene.prototype.start = function () { if (this.running) return; this.running = true; this.last = 0; requestAnimationFrame(this._loop); };
  BattleScene.prototype.stop = function () { this.running = false; };
  BattleScene.prototype._frame = function (ts) {
    if (!this.running) return;
    requestAnimationFrame(this._loop);
    if (!this.visible) { this.last = 0; return; }
    var minDt = 1000 / this.Q.fps - 1.5;
    if (this.last && ts - this.last < minDt) return;
    var dt = this.last ? Math.min(0.05, (ts - this.last) / 1000) : 1 / 60;
    this.last = ts;
    var t0 = performance.now();
    this._dt = dt; this.t += dt;
    this._update(dt);
    this._render(dt);
    var cost = performance.now() - t0;
    // stats + adaptive quality
    this._fpsN++; this._fpsT += dt; this._costAcc += cost; this._costN++;
    if (this._fpsT >= 1) {
      this.stats.fps = Math.round(this._fpsN / this._fpsT);
      this.stats.frameMs = +(this._costAcc / this._costN).toFixed(2);
      this.stats.particles = this.smoke.count() + this.sparks.count() + this.debris.count();
      this.stats.drawn = this.Q.chars;
      if (this.auto) this._adapt();
      this._fpsN = 0; this._fpsT = 0; this._costAcc = 0; this._costN = 0;
    }
  };
  BattleScene.prototype._adapt = function () {
    var budget = 1000 / this.Q.fps, i = QORDER.indexOf(this.qName);
    // judge by our own CPU cost per frame: fps alone is capped by vsync/background throttling
    var slow = this.stats.frameMs > budget * 0.45 || (this.stats.fps < this.Q.fps * 0.5 && this.stats.frameMs > budget * 0.3);
    var fast = this.stats.frameMs < budget * 0.15;
    this._autoT = slow ? Math.min(0, this._autoT) - 1 : (fast ? Math.max(0, this._autoT) + 1 : 0);
    if (this._autoT <= -3 && i > 0) { this.setQuality(QORDER[i - 1]); this._autoT = 0; }
    else if (this._autoT >= 10 && i < QORDER.length - 2) { this.setQuality(QORDER[i + 1]); this._autoT = 0; }
  };
  BattleScene.prototype.destroy = function () {
    this.running = false;
    this.art.P.cache = this.art.N.cache = null; this.skyC = this.cloudC = null;
    this.cv.width = this.cv.height = 1;
  };

  window.PearlBattleScene = { BattleScene: BattleScene, QUALITY: QUALITY, QORDER: QORDER };
})();
