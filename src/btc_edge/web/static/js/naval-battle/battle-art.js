/*
 * THE BLACK PEARL — Battle for the Caribbean
 * battle-art.js — original procedural artwork for the cinematic battle panel.
 *
 * Everything here is drawn in a 1000 × 380 "design space" and rasterised into
 * cached offscreen canvases at the panel's real resolution (rebuilt on resize):
 * hulls, decks, rigging, sails, flags, sprites. Characters are articulated 2D
 * rigs (pelvis / spine / head / 2×[upper arm, forearm, hand] / 2×[thigh, shin, foot])
 * dressed per faction, role and individual variation.
 *
 * No third-party or copyrighted artwork is used. All shapes are original.
 */
(function () {
  'use strict';
  var TAU = Math.PI * 2;
  var CX = 500, BASEY = 232, BEAMY = 30, PK = 0.022, BULW = 13, CHAR_K = 1.32;

  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }
  function lerp(a, b, t) { return a + (b - a) * t; }
  function mulberry32(a) {
    return function () {
      a |= 0; a = (a + 0x6D2B79F5) | 0;
      var t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }
  function shade(hex, k) {             // multiply an #rrggbb colour by k (k>1 lightens towards white)
    var n = parseInt(hex.slice(1), 16), r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
    if (k <= 1) { r *= k; g *= k; b *= k; }
    else { var t = k - 1; r += (255 - r) * t; g += (255 - g) * t; b += (255 - b) * t; }
    return 'rgb(' + (r | 0) + ',' + (g | 0) + ',' + (b | 0) + ')';
  }
  function mkCanvas(w, h) {
    var c = document.createElement('canvas');
    c.width = Math.max(1, Math.ceil(w)); c.height = Math.max(1, Math.ceil(h));
    return c;
  }

  /* ================================================================ */
  /* SHIP GEOMETRY (shared by art + choreography)                      */
  /* ================================================================ */
  function Ship(side) {
    this.side = side;                         // 'P' Black Pearl | 'N' Royal Navy
    this.stern = side === 'P' ? 28 : 972;
    this.bow = side === 'P' ? 470 : 530;
    this.dir = side === 'P' ? 1 : -1;
    this.len = Math.abs(this.bow - this.stern);
    this.masts = [0.17, 0.47, 0.75];
    this.mastScale = [0.72, 1.0, 0.86];
    // runtime (animated by the scene)
    this.dx = 0; this.bob = 0; this.roll = 0; this.damage = 0; this.dmgShown = 0;
  }
  Ship.prototype.x = function (u) { return this.stern + (this.bow - this.stern) * u; };
  Ship.prototype.u = function (x) { return (x - this.stern) / (this.bow - this.stern); };
  Ship.prototype.w = function (u) {              // half-beam profile (1 = midships)
    if (u < 0.1) return 0.8 + 2.0 * u;
    if (u < 0.66) return 1.0;
    return Math.max(0.12, 1.0 - 0.88 * Math.pow((u - 0.66) / 0.34, 1.65));
  };
  Ship.prototype.deck = function (u) {           // deck height above main-deck datum
    var sheer = 10 * Math.pow(u - 0.48, 2);
    if (u < 0.215) return 14 + sheer;
    if (u < 0.245) return lerp(14, 0, (u - 0.215) / 0.03) + sheer;   // quarterdeck stairs
    if (u < 0.815) return sheer;
    if (u < 0.84) return lerp(0, 7, (u - 0.815) / 0.025) + sheer;    // forecastle step
    return 7 + sheer + (u - 0.84) * 14;
  };
  Ship.prototype.freeboard = function (u) {
    var f = 44;
    if (u < 0.16) f += (0.16 - u) * 70;
    if (u > 0.82) f += (u - 0.82) * 55;
    return f;
  };
  // project ship-local (x, z, y) → design space; z in half-beam units (+ = near the viewer)
  function proj(x, z, y, out) {
    out[0] = x + (x - CX) * PK * z;
    out[1] = BASEY + z * BEAMY - y;
    return out;
  }

  /* ================================================================ */
  /* WOOD / TEXTURE HELPERS                                            */
  /* ================================================================ */
  function grainPattern(ctx, base, dark, light, seed, w, h) {
    var c = mkCanvas(w, h), g = c.getContext('2d'), r = mulberry32(seed), i;
    g.fillStyle = base; g.fillRect(0, 0, w, h);
    for (i = 0; i < h; i += 3) {
      g.fillStyle = r() < 0.5 ? dark : light;
      g.globalAlpha = 0.10 + r() * 0.18;
      g.fillRect(0, i, w, 1 + (r() * 2 | 0));
    }
    g.globalAlpha = 1;
    for (i = 0; i < w * h / 90; i++) {
      g.fillStyle = r() < 0.6 ? dark : light;
      g.globalAlpha = 0.08 + r() * 0.12;
      g.fillRect(r() * w, r() * h, 2 + r() * 14, 1);
    }
    g.globalAlpha = 1;
    return ctx.createPattern(c, 'repeat');
  }

  /* ================================================================ */
  /* SHIP CACHE: back (deck, far bulwark), rig (masts, yards, rigging),  */
  /* front (hull side, near rail, near shrouds). Rebuilt on resize.     */
  /* ================================================================ */
  var PAL = {
    P: { hull: '#16130f', hullHi: '#2c2720', plank: '#0d0b09', wale: '#0a0908', trim: '#9c7a42', trim2: '#5d4a2a',
      deck: '#3a3026', deckDark: '#231c15', deckLight: '#54473a', inner: '#2a221a', port: '#0b0f10', portGlow: 'rgba(60,220,200,',
      upper: '#18140f', mast: '#211a13', rope: '#1b150f' },
    N: { hull: '#4a3121', hullHi: '#6b4a32', plank: '#2e1e13', wale: '#1c140d', trim: '#c9a24f', trim2: '#7d6226',
      deck: '#6a5641', deckDark: '#463626', deckLight: '#86705a', inner: '#7d2a22', port: '#2a0d0b', portGlow: 'rgba(255,150,80,',
      upper: '#1d2c4a', mast: '#3b2a1b', rope: '#2a2016' }
  };

  function hullPath(g, s, near) {              // closed hull-side outline (near side)
    var o = [0, 0], u, steps = 48, i;
    g.beginPath();
    for (i = 0; i <= steps; i++) {
      u = i / steps;
      proj(s.x(u), s.w(u), s.deck(u) + BULW + (u < 0.05 ? 6 : 0), o);
      if (i === 0) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]);
    }
    // bow stem curve down to the waterline
    for (i = steps; i >= 0; i--) {
      u = i / steps;
      // raked stem at the bow and an overhanging counter at the stern
      var rake = u > 0.8 ? Math.pow((u - 0.8) / 0.2, 1.4) * 34 : 0, counter = u < 0.1 ? (0.1 - u) / 0.1 * 16 : 0;
      var fb = s.freeboard(u) * (u > 0.8 ? 1 - Math.pow((u - 0.8) / 0.2, 2) * 0.55 : 1) * (u < 0.06 ? 0.75 + u * 4 : 1);
      proj(s.x(u) - s.dir * rake + s.dir * counter, s.w(u) * 1.07, -fb, o);
      g.lineTo(o[0], o[1] + 5);              // just below the waterline (the sea covers the rest)
    }
    g.closePath();
  }

  function deckPoly(g, s, u0, u1, yOff) {
    var o = [0, 0], i, n = 18, u;
    g.beginPath();
    for (i = 0; i <= n; i++) { u = lerp(u0, u1, i / n); proj(s.x(u), -s.w(u), s.deck(u) + (yOff || 0), o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    for (i = n; i >= 0; i--) { u = lerp(u0, u1, i / n); proj(s.x(u), s.w(u), s.deck(u) + (yOff || 0), o); g.lineTo(o[0], o[1]); }
    g.closePath();
  }

  function drawDeck(g, s, P, r) {
    var o = [0, 0], o2 = [0, 0], i, k, u, z;
    var deckPat = grainPattern(g, P.deck, P.deckDark, P.deckLight, s.side === 'P' ? 11 : 23, 160, 90);
    var sections = [[0, 0.215], [0.245, 0.815], [0.84, 1]];
    // main deck first (lowest), then raised decks
    var order = [1, 0, 2];
    for (k = 0; k < 3; k++) {
      var sec = sections[order[k]];
      deckPoly(g, s, sec[0], sec[1]);
      g.fillStyle = deckPat; g.fill();
      // plank seams (longitudinal)
      g.save(); deckPoly(g, s, sec[0], sec[1]); g.clip();
      g.strokeStyle = 'rgba(0,0,0,0.45)'; g.lineWidth = 0.45;
      for (z = -1; z <= 1.001; z += 0.125) {
        g.beginPath();
        for (i = 0; i <= 16; i++) { u = lerp(sec[0], sec[1], i / 16); proj(s.x(u), z * s.w(u), s.deck(u), o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
        g.stroke();
      }
      // butt joints + nail heads + scuffs
      for (i = 0; i < 140; i++) {
        u = lerp(sec[0], sec[1], r()); z = (Math.floor(r() * 16) - 8 + 0.5) / 8;
        proj(s.x(u), z * s.w(u), s.deck(u), o);
        g.fillStyle = 'rgba(0,0,0,0.35)'; g.fillRect(o[0], o[1] - 1.2, 0.5, 2.4);
        if (r() < 0.4) { g.fillStyle = 'rgba(255,240,210,0.07)'; g.fillRect(o[0] + 2, o[1] - 0.5, 6 + r() * 10, 1); }
      }
      // ambient occlusion along the bulwarks, wear in the walkway
      var gr = g.createLinearGradient(0, BASEY - BEAMY - 16, 0, BASEY + BEAMY);
      gr.addColorStop(0, 'rgba(0,0,0,0.55)'); gr.addColorStop(0.28, 'rgba(0,0,0,0.05)');
      gr.addColorStop(0.62, 'rgba(255,235,200,0.05)'); gr.addColorStop(1, 'rgba(0,0,0,0.35)');
      g.fillStyle = gr; g.fillRect(s.x(sec[0]) - 40, 150, Math.abs(s.x(sec[1]) - s.x(sec[0])) * s.dir + 80, 140);
      g.fillRect(Math.min(s.x(sec[0]), s.x(sec[1])) - 40, 150, Math.abs(s.x(sec[1]) - s.x(sec[0])) + 80, 140);
      g.restore();
    }
    // vertical faces of raised decks (bulkheads facing the bow → toward the viewer's centre)
    face(g, s, 0.215, 0.245, P, true);
    face(g, s, 0.815, 0.84, P, false);
    // hatches & gratings
    grating(g, s, 0.44, 0.1, 0.06, 0.38);
    grating(g, s, 0.62, -0.22, 0.045, 0.3);
    // capstan
    proj(s.x(0.55), -0.45, s.deck(0.55), o);
    g.fillStyle = '#1a140e'; g.beginPath(); g.ellipse(o[0], o[1], 5, 2.2, 0, 0, TAU); g.fill();
    g.fillStyle = s.side === 'P' ? '#3a2f24' : '#6b5238'; g.fillRect(o[0] - 3.2, o[1] - 7, 6.4, 7);
    g.beginPath(); g.ellipse(o[0], o[1] - 7, 3.2, 1.4, 0, 0, TAU); g.fill();
    // ship's wheel on the quarterdeck
    proj(s.x(0.1), 0, s.deck(0.1), o);
    g.strokeStyle = s.side === 'P' ? '#5a4630' : '#7a5a34'; g.lineWidth = 1.2;
    g.beginPath(); g.moveTo(o[0], o[1]); g.lineTo(o[0], o[1] - 9); g.stroke();
    g.beginPath(); g.ellipse(o[0], o[1] - 12, 2.2, 6, 0, 0, TAU); g.stroke();
    g.lineWidth = 0.6;
    for (k = 0; k < 8; k++) { var a = k / 8 * TAU; g.beginPath(); g.moveTo(o[0], o[1] - 12); g.lineTo(o[0] + Math.cos(a) * 3, o[1] - 12 + Math.sin(a) * 8); g.stroke(); }
    g.fillStyle = P.trim; g.beginPath(); g.arc(o[0], o[1] - 12, 0.9, 0, TAU); g.fill();
    // far bulwark (inner face visible above the far deck edge)
    g.beginPath();
    for (i = 0; i <= 48; i++) { u = i / 48; proj(s.x(u), -s.w(u), s.deck(u), o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    for (i = 48; i >= 0; i--) { u = i / 48; proj(s.x(u), -s.w(u), s.deck(u) + BULW + (u < 0.05 ? 6 : 0), o); g.lineTo(o[0], o[1]); }
    g.closePath();
    g.fillStyle = P.inner; g.fill();
    g.save(); g.clip();
    g.strokeStyle = 'rgba(0,0,0,0.35)'; g.lineWidth = 0.5;
    for (k = 1; k < 4; k++) {
      g.beginPath();
      for (i = 0; i <= 48; i++) { u = i / 48; proj(s.x(u), -s.w(u), s.deck(u) + BULW * k / 4, o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
      g.stroke();
    }
    for (i = 0; i <= 24; i++) {                     // stanchions
      u = i / 24; proj(s.x(u), -s.w(u), s.deck(u), o); proj(s.x(u), -s.w(u), s.deck(u) + BULW, o2);
      g.strokeStyle = 'rgba(0,0,0,0.5)'; g.lineWidth = 1; g.beginPath(); g.moveTo(o[0], o[1]); g.lineTo(o2[0], o2[1]); g.stroke();
    }
    g.restore();
    railCap(g, s, -1, P);
  }

  function face(g, s, u0, u1, P, cabin) {
    // the step between two deck levels, seen from the bow side
    var o = [0, 0], a = [0, 0], b = [0, 0], c = [0, 0], d = [0, 0];
    var hiU = s.dir > 0 ? u0 : u1, loU = s.dir > 0 ? u1 : u0;
    if (!cabin) { hiU = u1; loU = u0; }
    var xh = s.x(cabin ? u0 + 0.004 : u1 - 0.004);
    var yLo = s.deck(cabin ? u1 : u0), yHi = s.deck(cabin ? u0 : u1);
    var wz = s.w(cabin ? u0 : u1);
    proj(xh, -wz, yLo, a); proj(xh, wz, yLo, b); proj(xh, wz, yHi, c); proj(xh, -wz, yHi, d);
    g.beginPath(); g.moveTo(a[0], a[1]); g.lineTo(b[0], b[1]); g.lineTo(c[0], c[1]); g.lineTo(d[0], d[1]); g.closePath();
    g.fillStyle = s.side === 'P' ? '#1d1813' : '#3e2a1b'; g.fill();
    g.strokeStyle = P.trim2; g.lineWidth = 0.6; g.stroke();
    if (cabin) {
      // captain's quarters: bulkhead door + lit windows
      var t, i;
      for (i = 0; i < 3; i++) {
        t = 0.18 + i * 0.3;
        var wx = lerp(d[0], c[0], t), wy = lerp(d[1], c[1], t) + 3;
        if (i === 1) {          // door
          g.fillStyle = s.side === 'P' ? '#0e0b08' : '#26170e'; g.fillRect(wx - 2.2, wy - 0.5, 4.4, Math.max(6, yHi - yLo - 2));
          g.fillStyle = P.trim; g.fillRect(wx + 1.1, wy + 5, 0.8, 0.8);
        } else {
          g.fillStyle = s.side === 'P' ? 'rgba(255,196,110,0.85)' : 'rgba(255,190,120,0.9)';
          g.fillRect(wx - 2, wy + 1, 4, 3.2);
          g.strokeStyle = P.trim2; g.lineWidth = 0.5; g.strokeRect(wx - 2, wy + 1, 4, 3.2);
          g.beginPath(); g.moveTo(wx, wy + 1); g.lineTo(wx, wy + 4.2); g.stroke();
        }
      }
      // stairs up to the quarterdeck (near side)
      var st = [0, 0], st2 = [0, 0], n = 5;
      for (i = 0; i < n; i++) {
        var f = i / n;
        proj(xh + s.dir * (8 - f * 8), 0.55, yLo + (yHi - yLo) * f, st);
        proj(xh + s.dir * (8 - f * 8), 0.85, yLo + (yHi - yLo) * f, st2);
        g.strokeStyle = s.side === 'P' ? '#4a3c2c' : '#8a6a46'; g.lineWidth = 1.1;
        g.beginPath(); g.moveTo(st[0], st[1]); g.lineTo(st2[0], st2[1]); g.stroke();
      }
    }
    // balustrade along the top edge
    var p1 = [0, 0], p2 = [0, 0], k;
    g.strokeStyle = P.trim2; g.lineWidth = 0.6;
    for (k = 0; k <= 8; k++) {
      var zz = lerp(-wz, wz, k / 8);
      proj(xh, zz, yHi, p1); proj(xh, zz, yHi + 5, p2);
      g.beginPath(); g.moveTo(p1[0], p1[1]); g.lineTo(p2[0], p2[1]); g.stroke();
    }
    proj(xh, -wz, yHi + 5, p1); proj(xh, wz, yHi + 5, p2);
    g.strokeStyle = P.trim; g.lineWidth = 0.9; g.beginPath(); g.moveTo(p1[0], p1[1]); g.lineTo(p2[0], p2[1]); g.stroke();
  }

  function grating(g, s, u, z, du, dz) {
    var o = [0, 0], a = [0, 0], b = [0, 0], c = [0, 0], d = [0, 0], i;
    var y = s.deck(u);
    proj(s.x(u - du), z - dz, y + 0.6, a); proj(s.x(u + du), z - dz, y + 0.6, b);
    proj(s.x(u + du), z + dz, y + 0.6, c); proj(s.x(u - du), z + dz, y + 0.6, d);
    g.beginPath(); g.moveTo(a[0], a[1]); g.lineTo(b[0], b[1]); g.lineTo(c[0], c[1]); g.lineTo(d[0], d[1]); g.closePath();
    g.fillStyle = 'rgba(14,10,7,0.78)'; g.fill();
    g.strokeStyle = s.side === 'P' ? '#4b3d2e' : '#8a6e50'; g.lineWidth = 0.9; g.stroke();
    g.lineWidth = 0.35;
    for (i = 1; i < 8; i++) {
      var t = i / 8;
      g.beginPath(); g.moveTo(lerp(a[0], b[0], t), lerp(a[1], b[1], t)); g.lineTo(lerp(d[0], c[0], t), lerp(d[1], c[1], t)); g.stroke();
      if (i < 4) { var t2 = i / 4; g.beginPath(); g.moveTo(lerp(a[0], d[0], t2), lerp(a[1], d[1], t2)); g.lineTo(lerp(b[0], c[0], t2), lerp(b[1], c[1], t2)); g.stroke(); }
    }
    proj(s.x(u), z, y, o);
  }

  function railCap(g, s, side, P) {
    var o = [0, 0], i, u;
    g.beginPath();
    for (i = 0; i <= 48; i++) { u = i / 48; proj(s.x(u), side * s.w(u), s.deck(u) + BULW + (u < 0.05 ? 6 : 0), o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    g.strokeStyle = side > 0 ? P.trim2 : 'rgba(0,0,0,0.6)'; g.lineWidth = 1.6; g.stroke();
    g.strokeStyle = side > 0 ? 'rgba(255,230,170,0.22)' : 'rgba(255,230,170,0.08)'; g.lineWidth = 0.5; g.stroke();
  }

  function drawHull(g, s, P, r) {
    var o = [0, 0], o2 = [0, 0], i, k, u;
    var hullPat = grainPattern(g, P.hull, P.plank, P.hullHi, s.side === 'P' ? 7 : 31, 200, 80);
    hullPath(g, s); g.fillStyle = hullPat; g.fill();
    g.save(); hullPath(g, s); g.clip();
    // strakes (planks follow the sheer)
    g.lineWidth = 0.55;
    for (k = 0; k < 22; k++) {
      var f = k / 22;
      g.strokeStyle = 'rgba(0,0,0,' + (0.35 + (k % 3) * 0.08) + ')';
      g.beginPath();
      for (i = 0; i <= 40; i++) {
        u = i / 40;
        var top = s.deck(u) + BULW, bot = -s.freeboard(u) - 30;
        proj(s.x(u), s.w(u) * lerp(1, 1.07, f), lerp(top, bot, f), o);
        if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]);
      }
      g.stroke();
    }
    // wales: heavy dark bands with a lit top edge
    [0.30, 0.52].forEach(function (f) {
      g.beginPath();
      for (i = 0; i <= 40; i++) { u = i / 40; proj(s.x(u), s.w(u) * 1.03, lerp(s.deck(u) + BULW, -s.freeboard(u), f), o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
      g.strokeStyle = P.wale; g.lineWidth = 3.2; g.stroke();
      g.strokeStyle = s.side === 'P' ? 'rgba(80,220,200,0.12)' : 'rgba(255,220,160,0.16)'; g.lineWidth = 0.6;
      g.save(); g.translate(0, -1.4); g.stroke(); g.restore();
    });
    // upper works band (Navy: blue frieze with gold; Pearl: blackened with antique gold line)
    g.beginPath();
    for (i = 0; i <= 40; i++) { u = i / 40; proj(s.x(u), s.w(u), s.deck(u) + BULW, o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    for (i = 40; i >= 0; i--) { u = i / 40; proj(s.x(u), s.w(u) * 1.01, s.deck(u) + 1, o); g.lineTo(o[0], o[1]); }
    g.closePath(); g.fillStyle = P.upper; g.fill();
    g.beginPath();
    for (i = 0; i <= 40; i++) { u = i / 40; proj(s.x(u), s.w(u) * 1.01, s.deck(u) + 1, o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    g.strokeStyle = P.trim; g.lineWidth = 0.9; g.stroke();
    // weathering: salt streaks / scorch / barnacle line near the waterline
    for (i = 0; i < 90; i++) {
      u = r(); proj(s.x(u), s.w(u) * 1.04, lerp(s.deck(u), -s.freeboard(u), r()), o);
      g.fillStyle = r() < 0.5 ? 'rgba(220,230,225,0.05)' : 'rgba(0,0,0,0.18)';
      g.fillRect(o[0], o[1], 0.8, 3 + r() * 9);
    }
    var gr = g.createLinearGradient(0, BASEY, 0, BASEY + 80);
    gr.addColorStop(0, 'rgba(255,240,210,0.06)'); gr.addColorStop(0.45, 'rgba(0,0,0,0.08)'); gr.addColorStop(1, 'rgba(0,0,0,0.65)');
    g.fillStyle = gr; g.fillRect(0, BASEY - 20, 1000, 120);
    g.restore();
    // gun ports on the main-deck band
    for (i = 0; i < 7; i++) {
      u = 0.26 + i * 0.075;
      if (u > 0.78) break;
      var top = s.deck(u) + BULW, bot = -s.freeboard(u);
      proj(s.x(u), s.w(u) * 1.04, lerp(top, bot, 0.41), o);
      g.fillStyle = P.port; g.fillRect(o[0] - 3.2, o[1] - 2.6, 6.4, 5.4);
      g.fillStyle = s.side === 'P' ? 'rgba(70,230,205,0.30)' : 'rgba(170,40,30,0.9)';
      g.fillRect(o[0] - 3.2, o[1] - 2.6, 6.4, 1);           // lid underside / ghost glow
      g.strokeStyle = s.side === 'P' ? '#2a231b' : '#c9a24f'; g.lineWidth = 0.5; g.strokeRect(o[0] - 3.2, o[1] - 2.6, 6.4, 5.4);
      // raised port lid
      g.fillStyle = s.side === 'P' ? '#14110d' : '#8e2a20';
      g.beginPath(); g.moveTo(o[0] - 3.4, o[1] - 2.8); g.lineTo(o[0] + 3.4, o[1] - 2.8); g.lineTo(o[0] + 3.0, o[1] - 7.5); g.lineTo(o[0] - 3.0, o[1] - 7.5); g.closePath(); g.fill();
      // gun muzzle
      g.fillStyle = '#0a0a0b'; g.beginPath(); g.ellipse(o[0], o[1] + 0.4, 1.9, 1.7, 0, 0, TAU); g.fill();
      g.strokeStyle = 'rgba(200,200,200,0.25)'; g.lineWidth = 0.4; g.stroke();
    }
    // quarter gallery (captain's quarters, stern) with warm windows
    var qu = 0.06;
    proj(s.x(qu), s.w(qu) * 1.05, s.deck(qu) - 6, o);
    var gx = o[0], gy = o[1];
    g.fillStyle = s.side === 'P' ? '#100d0a' : '#2b3c5e';
    g.beginPath(); g.moveTo(gx - 13, gy - 8); g.lineTo(gx + 13, gy - 8); g.lineTo(gx + 10, gy + 10); g.quadraticCurveTo(gx, gy + 16, gx - 10, gy + 10); g.closePath(); g.fill();
    g.strokeStyle = P.trim; g.lineWidth = 0.8; g.stroke();
    for (i = 0; i < 4; i++) {
      var wx = gx - 9 + i * 5.2;
      g.fillStyle = s.side === 'P' ? 'rgba(255,190,105,0.95)' : 'rgba(255,205,130,0.95)';
      g.fillRect(wx, gy - 5, 3.6, 5.6);
      g.strokeStyle = P.trim2; g.lineWidth = 0.45; g.strokeRect(wx, gy - 5, 3.6, 5.6);
      g.beginPath(); g.moveTo(wx + 1.8, gy - 5); g.lineTo(wx + 1.8, gy + 0.6); g.stroke();
    }
    g.fillStyle = P.trim; g.fillRect(gx - 12, gy + 2.5, 24, 1);
    // stern carving / figurehead hint at the bow
    proj(s.x(0.995), s.w(0.995), s.deck(0.995) + 4, o);
    g.fillStyle = s.side === 'P' ? '#26201a' : '#d1aa55';
    g.beginPath(); g.ellipse(o[0] + s.dir * 4, o[1] + 6, 2.4, 4.5, s.dir * 0.5, 0, TAU); g.fill();
    // near rail with stanchions & cap
    for (i = 0; i <= 30; i++) {
      u = i / 30; proj(s.x(u), s.w(u), s.deck(u) + BULW, o); proj(s.x(u), s.w(u), s.deck(u) + BULW - 3, o2);
      g.strokeStyle = 'rgba(0,0,0,0.5)'; g.lineWidth = 0.6; g.beginPath(); g.moveTo(o[0], o[1]); g.lineTo(o2[0], o2[1]); g.stroke();
    }
    railCap(g, s, 1, P);
    g.beginPath();
    for (i = 0; i <= 40; i++) { u = i / 40; proj(s.x(u), s.w(u) * 1.07, -s.freeboard(u) + 3, o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    g.strokeStyle = s.side === 'P' ? 'rgba(70,230,205,0.22)' : 'rgba(255,210,150,0.10)'; g.lineWidth = 1.2; g.stroke();
    g.beginPath();
    for (i = 0; i <= 40; i++) { u = i / 40; proj(s.x(u), s.w(u), s.deck(u) + BULW + (u < 0.05 ? 6 : 0) + 0.8, o); if (!i) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
    g.strokeStyle = 'rgba(200,225,235,0.35)'; g.lineWidth = 0.6; g.stroke();
    // hammock nettings / barricade along part of the near rail (period cover)
    g.fillStyle = s.side === 'P' ? 'rgba(60,52,44,0.9)' : 'rgba(170,160,140,0.9)';
    for (i = 0; i < 2; i++) {
      var u0 = i ? 0.55 : 0.3, u1 = u0 + 0.12;
      g.beginPath();
      for (k = 0; k <= 8; k++) { u = lerp(u0, u1, k / 8); proj(s.x(u), s.w(u), s.deck(u) + BULW + 3.2 + Math.sin(k * 1.7) * 0.6, o); if (!k) g.moveTo(o[0], o[1]); else g.lineTo(o[0], o[1]); }
      for (k = 8; k >= 0; k--) { u = lerp(u0, u1, k / 8); proj(s.x(u), s.w(u), s.deck(u) + BULW, o); g.lineTo(o[0], o[1]); }
      g.closePath(); g.fill();
      g.strokeStyle = 'rgba(0,0,0,0.4)'; g.lineWidth = 0.4; g.stroke();
    }
  }

  // Masts, yards, standing rigging. `front` selects near-side shrouds only.
  function mastBase(s, i, o) { var u = s.masts[i]; return proj(s.x(u), 0, s.deck(u), o); }
  function yardEnds(s, i, h, half, out) {
    // braced yard: near end toward the stern, far end toward the bow
    var u = s.masts[i], x = s.x(u), y = s.deck(u) + h;
    var bx = half * 0.82, bz = half * 0.57 / 26;
    var a = proj(x - s.dir * bx, bz, y, [0, 0]), b = proj(x + s.dir * bx, -bz, y, [0, 0]);
    out[0] = a[0]; out[1] = a[1]; out[2] = b[0]; out[3] = b[1];
    return out;
  }
  var SAILS = [ // [height of yard above deck, sail drop, yard half-length]
    [126, 56, 52], [188, 50, 39], [244, 42, 30]
  ];

  function drawRig(g, s, P, front) {
    var o = [0, 0], o2 = [0, 0], i, k, j, ye = [0, 0, 0, 0];
    for (i = 0; i < 3; i++) {
      var sc = s.mastScale[i], u = s.masts[i];
      mastBase(s, i, o);
      if (!front) {
        // mast
        var top = o[1] - 420 * sc;
        var mg = g.createLinearGradient(o[0] - 3, 0, o[0] + 3, 0);
        mg.addColorStop(0, shade(P.mast.replace('#', '#'), 1.35)); mg.addColorStop(0.5, P.mast); mg.addColorStop(1, '#070504');
        g.fillStyle = mg;
        g.beginPath(); g.moveTo(o[0] - 3 * sc, o[1]); g.lineTo(o[0] + 3 * sc, o[1]); g.lineTo(o[0] + 1.4, top); g.lineTo(o[0] - 1.4, top); g.closePath(); g.fill();
        // fighting tops
        for (k = 0; k < 2; k++) {
          var ty = o[1] - (k ? SAILS[1][0] + 6 : SAILS[0][0] + 6) * sc;
          g.fillStyle = '#120e0a'; g.beginPath(); g.ellipse(o[0], ty, 9 * sc, 2.6 * sc, 0, 0, TAU); g.fill();
          g.strokeStyle = P.trim2; g.lineWidth = 0.5; g.stroke();
        }
        // mast bands
        g.fillStyle = '#0a0806';
        for (k = 1; k < 6; k++) g.fillRect(o[0] - 3 * sc, o[1] - k * 22 * sc, 6 * sc, 1.2);
        // yards
        for (k = 0; k < 3; k++) {
          yardEnds(s, i, SAILS[k][0] * sc, SAILS[k][2] * sc, ye);
          g.strokeStyle = '#0d0a07'; g.lineWidth = 2.4 - k * 0.5;
          g.beginPath(); g.moveTo(ye[0], ye[1]); g.lineTo(ye[2], ye[3]); g.stroke();
          g.strokeStyle = 'rgba(200,190,170,0.18)'; g.lineWidth = 0.5;
          g.beginPath(); g.moveTo(ye[0], ye[1] - 0.8); g.lineTo(ye[2], ye[3] - 0.8); g.stroke();
          if (k === 0) {   // course clewed up for battle: furled canvas bundle with gaskets
            var bc = s.side === 'P' ? '#2a2a2e' : '#8f887a', q;
            g.lineCap = 'round';
            g.strokeStyle = 'rgba(0,0,0,0.45)'; g.lineWidth = 5.4 * sc;
            g.beginPath(); g.moveTo(lerp(ye[0], ye[2], 0.06), lerp(ye[1], ye[3], 0.06) + 3.4); g.lineTo(lerp(ye[0], ye[2], 0.94), lerp(ye[1], ye[3], 0.94) + 3.4); g.stroke();
            g.strokeStyle = bc; g.lineWidth = 4.4 * sc;
            g.beginPath(); g.moveTo(lerp(ye[0], ye[2], 0.06), lerp(ye[1], ye[3], 0.06) + 2.6); g.quadraticCurveTo((ye[0] + ye[2]) / 2, (ye[1] + ye[3]) / 2 + 4.2, lerp(ye[0], ye[2], 0.94), lerp(ye[1], ye[3], 0.94) + 2.6); g.stroke();
            g.strokeStyle = 'rgba(255,250,235,0.12)'; g.lineWidth = 1;
            g.beginPath(); g.moveTo(lerp(ye[0], ye[2], 0.08), lerp(ye[1], ye[3], 0.08) + 1.4); g.quadraticCurveTo((ye[0] + ye[2]) / 2, (ye[1] + ye[3]) / 2 + 2.8, lerp(ye[0], ye[2], 0.92), lerp(ye[1], ye[3], 0.92) + 1.4); g.stroke();
            g.strokeStyle = 'rgba(12,10,8,0.85)'; g.lineWidth = 0.6;
            for (q = 1; q < 8; q++) { var f1 = q / 8, gx = lerp(ye[0], ye[2], f1), gy = lerp(ye[1], ye[3], f1); g.beginPath(); g.moveTo(gx - 0.8, gy); g.lineTo(gx + 0.8, gy + 5.2); g.stroke(); }
          }
          // lifts from mast to yard arms
          g.strokeStyle = 'rgba(20,16,12,0.8)'; g.lineWidth = 0.35;
          g.beginPath(); g.moveTo(o[0], o[1] - (SAILS[k][0] + 34) * sc); g.lineTo(ye[0], ye[1]); g.moveTo(o[0], o[1] - (SAILS[k][0] + 34) * sc); g.lineTo(ye[2], ye[3]); g.stroke();
        }
        // stays to the next mast forward / bowsprit
        g.strokeStyle = 'rgba(12,10,8,0.85)'; g.lineWidth = 0.5;
        if (i < 2) {
          mastBase(s, i + 1, o2);
          g.beginPath(); g.moveTo(o[0], o[1] - 150 * sc); g.lineTo(o2[0], o2[1] - 30); g.stroke();
          g.beginPath(); g.moveTo(o[0], o[1] - 220 * sc); g.lineTo(o2[0], o2[1] - 110); g.stroke();
        } else {
          proj(s.x(1.18), 0, s.deck(1) + 52, o2);
          g.beginPath(); g.moveTo(o[0], o[1] - 150 * sc); g.lineTo(o2[0], o2[1]); g.stroke();
          g.beginPath(); g.moveTo(o[0], o[1] - 230 * sc); g.lineTo(o2[0], o2[1]); g.stroke();
        }
      }
      // shrouds with ratlines
      var side = front ? 1 : -1;
      var anchors = [];
      for (k = -2; k <= 2; k++) {
        var uu = u + k * 0.012;
        proj(s.x(uu), side * s.w(uu) * 1.02, s.deck(uu) + BULW, o2);
        anchors.push([o2[0], o2[1]]);
      }
      var topY = o[1] - (SAILS[0][0] + 4) * sc, topX = o[0];
      g.strokeStyle = front ? 'rgba(10,8,6,0.95)' : 'rgba(10,8,6,0.7)'; g.lineWidth = front ? 0.6 : 0.45;
      for (k = 0; k < anchors.length; k++) { g.beginPath(); g.moveTo(topX, topY); g.lineTo(anchors[k][0], anchors[k][1]); g.stroke(); }
      g.lineWidth = 0.3; g.strokeStyle = front ? 'rgba(10,8,6,0.85)' : 'rgba(10,8,6,0.55)';
      for (j = 1; j < 14; j++) {
        var t = j / 14;
        g.beginPath();
        g.moveTo(lerp(topX, anchors[0][0], t), lerp(topY, anchors[0][1], t));
        g.lineTo(lerp(topX, anchors[4][0], t), lerp(topY, anchors[4][1], t));
        g.stroke();
      }
      // deadeyes on the channel
      if (front) {
        g.fillStyle = '#0c0907';
        for (k = 0; k < anchors.length; k++) { g.beginPath(); g.arc(anchors[k][0], anchors[k][1] + 1.5, 0.9, 0, TAU); g.fill(); }
        g.fillStyle = s.side === 'P' ? '#1a1612' : '#3c2a1c';
        g.fillRect(anchors[0][0] - 1, anchors[0][1] + 1, anchors[4][0] - anchors[0][0] + 2, 2);
      }
    }
    if (!front) {
      // bowsprit + jib boom
      proj(s.x(0.96), 0, s.deck(0.96) + 8, o);
      proj(s.x(1.2), 0, s.deck(1) + 56, o2);
      g.strokeStyle = s.side === 'P' ? '#17120d' : '#3a2a1b'; g.lineWidth = 3;
      g.beginPath(); g.moveTo(o[0], o[1]); g.lineTo(o2[0], o2[1]); g.stroke();
      g.strokeStyle = 'rgba(220,210,190,0.15)'; g.lineWidth = 0.6; g.stroke();
      // stern ensign staff
      proj(s.x(0.005), 0, s.deck(0) + 6, o);
      g.strokeStyle = '#1a140e'; g.lineWidth = 1.2;
      g.beginPath(); g.moveTo(o[0], o[1]); g.lineTo(o[0] - s.dir * 6, o[1] - 52); g.stroke();
    }
  }

  function ShipArt(ship) { this.s = ship; this.cache = null; }
  ShipArt.prototype.bbox = function () {
    var x0 = Math.min(this.s.stern, this.s.bow) - 70, x1 = Math.max(this.s.stern, this.s.bow) + 120;
    if (this.s.side === 'N') { x0 -= 50; x1 -= 50; }
    return { x: x0, y: -260, w: x1 - x0, h: 600 };
  };
  ShipArt.prototype.build = function (pxPerUnit) {
    var bb = this.bbox(), s = this.s, P = PAL[s.side];
    var mk = function () {
      var c = mkCanvas(bb.w * pxPerUnit, bb.h * pxPerUnit), g = c.getContext('2d');
      g.setTransform(pxPerUnit, 0, 0, pxPerUnit, -bb.x * pxPerUnit, -bb.y * pxPerUnit);
      g.lineJoin = 'round'; g.lineCap = 'round';
      return { c: c, g: g };
    };
    var back = mk(), rig = mk(), front = mk();
    drawDeck(back.g, s, P, mulberry32(s.side === 'P' ? 101 : 202));
    drawRig(rig.g, s, P, false);
    drawHull(front.g, s, P, mulberry32(s.side === 'P' ? 303 : 404));
    drawRig(front.g, s, P, true);
    this.cache = { back: back.c, rig: rig.c, front: front.c, bb: bb, ppu: pxPerUnit };
  };
  ShipArt.prototype.draw = function (ctx, layer) {
    var c = this.cache; if (!c) return;
    ctx.drawImage(c[layer], c.bb.x, c.bb.y, c.bb.w, c.bb.h);
  };

  /* ================================================================ */
  /* SAILS — pre-rendered cloth textures, affinely mapped each frame    */
  /* ================================================================ */
  function sailTexture(side, w, h, seed, damaged) {
    var c = mkCanvas(w, h), g = c.getContext('2d'), r = mulberry32(seed), i, x, y;
    var pearl = side === 'P';
    g.save();
    // outline: head bent to the yard (narrower), foot spread on the yard below with a roach
    g.beginPath(); g.moveTo(w * 0.08, 0); g.lineTo(w * 0.92, 0);
    g.quadraticCurveTo(w * 0.985, h * 0.45, w, h * 0.84);
    var n = pearl ? 16 : 6;
    for (i = n; i >= 0; i--) {
      x = w * (i / n);
      y = h * (0.84 + 0.13 * Math.sin(Math.PI * i / n));
      if (pearl) y -= r() * h * (damaged ? 0.24 : 0.12) * (i % 2 ? 1 : 0.4);
      g.lineTo(x, y);
    }
    g.quadraticCurveTo(w * 0.015, h * 0.45, w * 0.08, 0); g.closePath();
    g.clip();
    var base = g.createLinearGradient(0, 0, w, h);
    if (pearl) { base.addColorStop(0, '#2a2a2b'); base.addColorStop(0.5, '#1a1a1b'); base.addColorStop(1, '#101012'); }
    else { base.addColorStop(0, '#bdb39a'); base.addColorStop(0.55, '#9f977f'); base.addColorStop(1, '#6f6857'); }
    g.fillStyle = base; g.fillRect(0, 0, w, h);
    // billow: lit belly + shadowed edges
    var bel = g.createRadialGradient(w * 0.4, h * 0.5, 2, w * 0.5, h * 0.5, w * 0.62);
    bel.addColorStop(0, pearl ? 'rgba(130,170,170,0.22)' : 'rgba(255,250,235,0.34)'); bel.addColorStop(0.6, 'rgba(0,0,0,0.05)'); bel.addColorStop(1, 'rgba(0,0,0,0.5)');
    g.fillStyle = bel; g.fillRect(0, 0, w, h);
    // horizontal fold shadows where the cloth bellies between the yards
    var fold = g.createLinearGradient(0, 0, 0, h);
    fold.addColorStop(0, 'rgba(0,0,0,0.35)'); fold.addColorStop(0.12, 'rgba(0,0,0,0)'); fold.addColorStop(0.55, 'rgba(255,255,255,0.04)'); fold.addColorStop(0.85, 'rgba(0,0,0,0.12)'); fold.addColorStop(1, 'rgba(0,0,0,0.3)');
    g.fillStyle = fold; g.fillRect(0, 0, w, h);
    // vertical cloths (seams) + reef bands
    g.strokeStyle = pearl ? 'rgba(0,0,0,0.45)' : 'rgba(90,80,60,0.45)'; g.lineWidth = Math.max(0.6, w / 140);
    for (i = 1; i < 9; i++) { x = w * i / 9; g.beginPath(); g.moveTo(x, 0); g.quadraticCurveTo(x + w * 0.015, h * 0.5, x, h); g.stroke(); }
    g.strokeStyle = pearl ? 'rgba(80,70,60,0.5)' : 'rgba(120,105,80,0.55)';
    for (i = 1; i < 3; i++) { y = h * i * 0.17; g.beginPath(); g.moveTo(0, y); g.quadraticCurveTo(w / 2, y + h * 0.04, w, y); g.stroke(); }
    // stains, patches
    for (i = 0; i < 18; i++) {
      g.fillStyle = pearl ? 'rgba(60,90,90,' + (0.05 + r() * 0.08) + ')' : 'rgba(80,60,40,' + (0.04 + r() * 0.08) + ')';
      g.beginPath(); g.ellipse(r() * w, r() * h, w * (0.02 + r() * 0.06), h * (0.02 + r() * 0.08), r() * 3, 0, TAU); g.fill();
    }
    // holes / tears (shot damage); the Pearl is always a little tattered
    var holes = (pearl ? 4 : 0) + (damaged ? 7 : 0);
    g.globalCompositeOperation = 'destination-out';
    for (i = 0; i < holes; i++) {
      x = w * (0.1 + r() * 0.8); y = h * (0.15 + r() * 0.65);
      var rr = w * (0.015 + r() * (damaged ? 0.05 : 0.03));
      g.beginPath();
      for (var k = 0; k < 9; k++) { var a = k / 9 * TAU, q = rr * (0.6 + r() * 0.7); if (!k) g.moveTo(x + Math.cos(a) * q, y + Math.sin(a) * q); else g.lineTo(x + Math.cos(a) * q, y + Math.sin(a) * q); }
      g.closePath(); g.fill();
      if (damaged && r() < 0.5) { g.fillRect(x - rr * 0.2, y, rr * 0.4, h * 0.25 * r()); }
    }
    g.globalCompositeOperation = 'source-over';
    g.restore();
    // bolt-rope edge
    g.strokeStyle = pearl ? 'rgba(10,10,10,0.9)' : 'rgba(70,60,45,0.8)'; g.lineWidth = Math.max(1, w / 90);
    g.beginPath(); g.moveTo(w * 0.08, 0); g.lineTo(w * 0.92, 0); g.stroke();
    return c;
  }

  function SailSet(ship) { this.s = ship; this.tex = null; }
  SailSet.prototype.build = function (ppu) {
    var s = this.s, i, k, seed = s.side === 'P' ? 900 : 1900;
    this.tex = [];
    for (i = 0; i < 3; i++) {
      for (k = 0; k < 3; k++) {
        var sc = s.mastScale[i], wU = SAILS[k][2] * 2 * sc, hU = SAILS[k][1] * sc;
        var w = Math.max(8, wU * ppu * 0.9), h = Math.max(6, hU * ppu * 0.9);
        this.tex.push({
          mast: i, tier: k, intact: sailTexture(s.side, w, h, seed + i * 10 + k, false),
          damaged: sailTexture(s.side, w, h, seed + 500 + i * 10 + k, true),
          threshold: 0.22 + ((i * 3 + k) * 0.137) % 0.7
        });
      }
    }
  };
  SailSet.prototype.draw = function (ctx, t, dmg, wind) {
    if (!this.tex) return;
    var s = this.s, ye = [0, 0, 0, 0], i;
    for (i = 0; i < this.tex.length; i++) {
      var sp = this.tex[i], sc = s.mastScale[sp.mast];
      if (sp.tier === 0) continue;
      yardEnds(s, sp.mast, SAILS[sp.tier][0] * sc, SAILS[sp.tier][2] * sc, ye);
      var drop = SAILS[sp.tier][1] * sc;
      var tex = dmg > sp.threshold ? sp.damaged : sp.intact;
      var bil = 1 + 0.035 * Math.sin(t * 1.3 + i * 1.7) * wind;
      // affine map: texture x → along the yard, texture y → down (with a little billow skew)
      var ax = (ye[2] - ye[0]) / tex.width, ay = (ye[3] - ye[1]) / tex.width;
      var skew = s.dir * 0.06 * Math.sin(t * 0.9 + i);
      var cx = skew * drop / tex.height, cy = drop * bil / tex.height;
      ctx.save();
      ctx.transform(ax, ay, cx, cy, ye[0], ye[1] + 1.5);
      ctx.drawImage(tex, 0, 0);
      ctx.restore();
    }
  };

  /* ================================================================ */
  /* FLAGS — original designs, waved by slicing the texture             */
  /* ================================================================ */
  function flagTexture(kind, w, h) {
    var c = mkCanvas(w, h), g = c.getContext('2d');
    if (kind === 'pearl') {
      g.fillStyle = '#0b0b0c'; g.fillRect(0, 0, w, h);
      var cx = w * 0.5, cy = h * 0.44, sc = h / 40;
      // crossed cutlasses
      g.strokeStyle = '#d9d2bf'; g.lineWidth = 2.2 * sc; g.lineCap = 'round';
      g.beginPath(); g.moveTo(cx - 14 * sc, cy + 14 * sc); g.quadraticCurveTo(cx, cy + 2 * sc, cx + 14 * sc, cy - 12 * sc); g.stroke();
      g.beginPath(); g.moveTo(cx + 14 * sc, cy + 14 * sc); g.quadraticCurveTo(cx, cy + 2 * sc, cx - 14 * sc, cy - 12 * sc); g.stroke();
      g.fillStyle = '#b08a48';
      g.fillRect(cx - 16 * sc, cy + 12 * sc, 5 * sc, 2.4 * sc); g.fillRect(cx + 11 * sc, cy + 12 * sc, 5 * sc, 2.4 * sc);
      // skull
      g.fillStyle = '#e6dfcc';
      g.beginPath(); g.ellipse(cx, cy - 2 * sc, 8 * sc, 8.5 * sc, 0, 0, TAU); g.fill();
      g.fillRect(cx - 4.5 * sc, cy + 4 * sc, 9 * sc, 5 * sc);
      g.fillStyle = '#0b0b0c';
      g.beginPath(); g.ellipse(cx - 3.2 * sc, cy - 2 * sc, 2.3 * sc, 2.6 * sc, 0.2, 0, TAU); g.fill();
      g.beginPath(); g.ellipse(cx + 3.2 * sc, cy - 2 * sc, 2.3 * sc, 2.6 * sc, -0.2, 0, TAU); g.fill();
      g.beginPath(); g.moveTo(cx, cy + 1 * sc); g.lineTo(cx - 1.2 * sc, cy + 3.4 * sc); g.lineTo(cx + 1.2 * sc, cy + 3.4 * sc); g.fill();
      g.fillRect(cx - 3 * sc, cy + 6.5 * sc, 0.8 * sc, 2.5 * sc); g.fillRect(cx - 0.4 * sc, cy + 6.5 * sc, 0.8 * sc, 2.5 * sc); g.fillRect(cx + 2.2 * sc, cy + 6.5 * sc, 0.8 * sc, 2.5 * sc);
      g.fillStyle = 'rgba(80,230,210,0.55)';
      g.beginPath(); g.arc(cx - 3.2 * sc, cy - 2 * sc, 0.8 * sc, 0, TAU); g.arc(cx + 3.2 * sc, cy - 2 * sc, 0.8 * sc, 0, TAU); g.fill();
      // ragged fly edge
      g.globalCompositeOperation = 'destination-out';
      var r = mulberry32(77);
      for (var i = 0; i < 9; i++) { g.beginPath(); g.moveTo(w, i * h / 9); g.lineTo(w - (3 + r() * 7) * sc, (i + 0.5) * h / 9); g.lineTo(w, (i + 1) * h / 9); g.fill(); }
      g.globalCompositeOperation = 'source-over';
    } else {
      // Red Ensign with the pre-1801 Union (St George + St Andrew)
      g.fillStyle = '#a01c1c'; g.fillRect(0, 0, w, h);
      var cw = w * 0.45, ch = h * 0.5;
      g.fillStyle = '#16235a'; g.fillRect(0, 0, cw, ch);
      g.save(); g.beginPath(); g.rect(0, 0, cw, ch); g.clip();
      g.strokeStyle = '#f2efe6'; g.lineWidth = ch * 0.2;
      g.beginPath(); g.moveTo(0, 0); g.lineTo(cw, ch); g.moveTo(cw, 0); g.lineTo(0, ch); g.stroke();
      g.fillStyle = '#f2efe6'; g.fillRect(cw * 0.4, 0, cw * 0.2, ch); g.fillRect(0, ch * 0.33, cw, ch * 0.34);
      g.fillStyle = '#c8202a'; g.fillRect(cw * 0.45, 0, cw * 0.1, ch); g.fillRect(0, ch * 0.4, cw, ch * 0.2);
      g.restore();
    }
    // cloth shading
    var sh = g.createLinearGradient(0, 0, w, 0);
    sh.addColorStop(0, 'rgba(0,0,0,0.25)'); sh.addColorStop(0.5, 'rgba(255,255,255,0.05)'); sh.addColorStop(1, 'rgba(0,0,0,0.3)');
    g.globalCompositeOperation = 'source-atop'; g.fillStyle = sh; g.fillRect(0, 0, w, h); g.globalCompositeOperation = 'source-over';
    return c;
  }
  function drawFlag(ctx, tex, x, y, w, h, t, amp, dirSign) {
    var n = 10, i, sw = tex.width / n, dw = w / n;
    for (i = 0; i < n; i++) {
      var f = i / n, ph = t * 6 - f * 5.5;
      var oy = Math.sin(ph) * amp * f * h * 0.18;
      var sq = 1 - 0.08 * Math.cos(ph) * f;
      ctx.drawImage(tex, i * sw, 0, sw + 0.6, tex.height, x + dirSign * i * dw - (dirSign < 0 ? dw : 0), y + oy + h * (1 - sq) / 2, dw + 0.5, h * sq);
    }
  }

  /* ================================================================ */
  /* SKY, CLOUDS, SPRITES                                              */
  /* ================================================================ */
  function buildSky(w, h, horizonY, moonX, moonY, moonR) {
    var c = mkCanvas(w, h), g = c.getContext('2d'), r = mulberry32(5), i;
    var gr = g.createLinearGradient(0, 0, 0, horizonY);
    gr.addColorStop(0, '#03070c'); gr.addColorStop(0.55, '#0a1622'); gr.addColorStop(1, '#1a2d3a');
    g.fillStyle = gr; g.fillRect(0, 0, w, horizonY + 2);
    for (i = 0; i < 140; i++) {
      g.fillStyle = 'rgba(220,235,255,' + (0.15 + r() * 0.5) + ')';
      g.fillRect(r() * w, r() * horizonY * 0.75, r() < 0.1 ? 1.4 : 0.8, r() < 0.1 ? 1.4 : 0.8);
    }
    // moon halo
    var hg = g.createRadialGradient(moonX, moonY, moonR * 0.5, moonX, moonY, moonR * 7);
    hg.addColorStop(0, 'rgba(190,225,235,0.35)'); hg.addColorStop(0.4, 'rgba(90,160,180,0.10)'); hg.addColorStop(1, 'rgba(0,0,0,0)');
    g.fillStyle = hg; g.fillRect(0, 0, w, horizonY);
    // moon disc with maria
    var mg = g.createRadialGradient(moonX - moonR * 0.3, moonY - moonR * 0.3, moonR * 0.2, moonX, moonY, moonR);
    mg.addColorStop(0, '#f4f1e6'); mg.addColorStop(1, '#bdbdb2');
    g.fillStyle = mg; g.beginPath(); g.arc(moonX, moonY, moonR, 0, TAU); g.fill();
    g.fillStyle = 'rgba(120,125,120,0.35)';
    for (i = 0; i < 7; i++) { g.beginPath(); g.arc(moonX + (r() - 0.5) * moonR * 1.2, moonY + (r() - 0.5) * moonR * 1.2, moonR * (0.1 + r() * 0.2), 0, TAU); g.fill(); }
    // distant horizon glow
    var hz = g.createLinearGradient(0, horizonY - 30, 0, horizonY);
    hz.addColorStop(0, 'rgba(60,120,130,0)'); hz.addColorStop(1, 'rgba(60,120,130,0.18)');
    g.fillStyle = hz; g.fillRect(0, horizonY - 30, w, 30);
    return c;
  }
  function buildClouds(w, h, seed) {
    var c = mkCanvas(w, h), g = c.getContext('2d'), r = mulberry32(seed), i, k;
    for (i = 0; i < 22; i++) {
      var cx = r() * w, cy = h * (0.15 + r() * 0.6), sz = h * (0.12 + r() * 0.22);
      for (k = 0; k < 9; k++) {
        var x = cx + (r() - 0.5) * sz * 3, y = cy + (r() - 0.5) * sz * 0.6, rr = sz * (0.4 + r() * 0.7);
        var gr = g.createRadialGradient(x, y - rr * 0.3, rr * 0.1, x, y, rr);
        gr.addColorStop(0, 'rgba(70,95,110,0.42)'); gr.addColorStop(0.6, 'rgba(25,40,52,0.38)'); gr.addColorStop(1, 'rgba(10,18,26,0)');
        g.fillStyle = gr; g.beginPath(); g.arc(x, y, rr, 0, TAU); g.fill();
      }
    }
    return c;
  }
  function puff(size, seed, tone) {
    var c = mkCanvas(size, size), g = c.getContext('2d'), r = mulberry32(seed), i;
    for (i = 0; i < 26; i++) {
      var ang = r() * Math.PI * 2, dist = size * 0.2 * Math.sqrt(r());
      var x = size * 0.5 + Math.cos(ang) * dist, y = size * 0.5 + Math.sin(ang) * dist * 0.8, rr = size * (0.1 + r() * 0.2);
      var gr = g.createRadialGradient(x, y - rr * 0.25, 0, x, y, rr);
      gr.addColorStop(0, 'rgba(' + tone[0] + ',' + tone[1] + ',' + tone[2] + ',0.34)');
      gr.addColorStop(0.7, 'rgba(' + (tone[0] * 0.7 | 0) + ',' + (tone[1] * 0.7 | 0) + ',' + (tone[2] * 0.7 | 0) + ',0.25)');
      gr.addColorStop(1, 'rgba(0,0,0,0)');
      g.fillStyle = gr; g.beginPath(); g.arc(x, y, rr, 0, TAU); g.fill();
    }
    return c;
  }
  function glow(size, rgb) {
    var c = mkCanvas(size, size), g = c.getContext('2d');
    var gr = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    gr.addColorStop(0, 'rgba(' + rgb + ',1)'); gr.addColorStop(0.25, 'rgba(' + rgb + ',0.45)');
    gr.addColorStop(0.6, 'rgba(' + rgb + ',0.12)'); gr.addColorStop(1, 'rgba(' + rgb + ',0)');
    g.fillStyle = gr; g.fillRect(0, 0, size, size);
    return c;
  }

  /* ================================================================ */
  /* CHARACTERS                                                        */
  /* ================================================================ */
  var PIRATE = {
    coat: ['#2a221c', '#3b2c20', '#4a3626', '#2e2026', '#22201e', '#3a2a22'],
    waist: ['#5a1a22', '#4a1820', '#2e2620', '#3d2a14'],
    shirt: ['#e0d4b4', '#cbbd9c', '#e8dfc8', '#bfae8c'],
    sash: ['#6b1c24', '#7a5a2a', '#1f4d4a', '#3a1a3a', '#5a1a22'],
    band: ['#7a1f25', '#5d1a1d', '#1e4a48', '#2a2a2a', '#6b4a1f'],
    trou: ['#2a241e', '#3a3026', '#4a3b2c', '#26221f'],
    boot: ['#1a120c', '#2a1c12', '#140e0a'],
    hair: ['#120e0b', '#2a1e14', '#4a3a2a', '#6a5a4a', '#1a1410'],
    skin: ['#c99a76', '#a8754f', '#8a5a3c', '#6b4430', '#d8ae8a', '#b98762']
  };
  var NAVY = { skin: ['#e0b896', '#d2a684', '#c99a76', '#b98762', '#e6c2a0'], hair: ['#3a2a1c', '#6a4a2a', '#2a1e14', '#8a7a62', '#d8d2c4'] };

  function appearance(faction, role, seed) {
    var r = mulberry32(seed), pick = function (a) { return a[(r() * a.length) | 0]; }, A;
    if (faction === 'P') {
      A = {
        coat: pick(PIRATE.coat), waist: pick(PIRATE.waist), shirt: pick(PIRATE.shirt), sash: pick(PIRATE.sash),
        trou: pick(PIRATE.trou), boot: pick(PIRATE.boot), hair: pick(PIRATE.hair), skin: pick(PIRATE.skin),
        hat: r() < 0.45 ? 'tricorn' : (r() < 0.75 ? 'bandana' : 'none'), hatCol: '#14110e', band: pick(PIRATE.band),
        trim: r() < 0.5 ? '#9c7a42' : '#6a5230', belts: r() < 0.7 ? 'baldric' : 'none', longCoat: r() < 0.65,
        beard: r() < 0.6, braids: r() < 0.35, ghost: r() < 0.3, earring: r() < 0.5, legs: 'boots', facing: null,
        scale: 0.95 + r() * 0.11, bulk: 0.92 + r() * 0.2
      };
      if (role === 'captain') { A.coat = '#191613'; A.waist = '#5a1a22'; A.hat = 'tricorn'; A.longCoat = true; A.trim = '#b8914f'; A.feather = true; A.scale = 1.06; A.beard = true; A.ghost = true; A.belts = 'baldric'; }
      if (role === 'mate') { A.coat = '#2b2119'; A.hat = 'bandana'; A.band = '#5d1a1d'; A.longCoat = true; A.scale = 1.05; A.bulk = 1.15; A.beard = true; }
      if (role === 'gunner' || role === 'carrier' || role === 'repair' || role === 'rigger') { A.longCoat = false; A.hat = r() < 0.7 ? 'bandana' : 'none'; }
    } else {
      A = { skin: pick(NAVY.skin), hair: pick(NAVY.hair), scale: 0.97 + r() * 0.07, bulk: 0.95 + r() * 0.1, beard: false, ghost: false };
      if (role === 'officer' || role === 'captain') {
        A.coat = '#16223e'; A.waist = '#e3dccb'; A.shirt = '#efeadc'; A.trou = '#e3dccb'; A.legs = 'stockings'; A.boot = '#0c0c0c';
        A.hat = 'tricorn'; A.hatCol = '#0d0d10'; A.trim = '#c9a24f'; A.lace = '#c9a24f'; A.longCoat = true; A.belts = 'sword';
        A.facing = '#e8e2d2'; A.wig = true;
        if (role === 'captain') { A.scale = 1.06; A.epaulet = true; }
      } else if (role === 'marine') {
        A.coat = '#9e1d1d'; A.waist = '#ddd5c0'; A.shirt = '#ece6d6'; A.trou = '#ddd5c0'; A.legs = 'gaiters'; A.boot = '#0f0f0f';
        A.hat = 'tricorn'; A.hatCol = '#101012'; A.trim = '#efe9da'; A.lace = '#efe9da'; A.longCoat = true; A.belts = 'cross';
        A.facing = '#1b2a4a';
      } else {          // ordinary sailor
        A.coat = '#1f2c48'; A.waist = r() < 0.5 ? '#8a1f1f' : '#ddd5c0'; A.shirt = r() < 0.5 ? '#9aa7b8' : '#d9d2c2';
        A.trou = r() < 0.5 ? '#d6d0c0' : '#bfb7a3'; A.stripe = r() < 0.4; A.legs = 'trousers'; A.boot = '#151515';
        A.hat = r() < 0.6 ? 'round' : 'kerchief'; A.hatCol = '#141414'; A.band = '#7a1f25'; A.trim = '#c9a24f';
        A.longCoat = false; A.belts = 'none';
      }
    }
    A.dk = {};   // darker variants for the far-side limbs
    ['coat', 'trou', 'boot', 'shirt', 'skin', 'waist'].forEach(function (k) { if (A[k]) A.dk[k] = shade(A[k], 0.72); });
    return A;
  }

  // tapered limb with rounded joints and a lit edge
  function limb(g, x1, y1, x2, y2, w1, w2, col, hi) {
    var dx = x2 - x1, dy = y2 - y1, L = Math.sqrt(dx * dx + dy * dy) || 0.001, nx = -dy / L, ny = dx / L;
    g.fillStyle = col;
    g.beginPath();
    g.moveTo(x1 + nx * w1, y1 + ny * w1); g.lineTo(x2 + nx * w2, y2 + ny * w2);
    g.arc(x2, y2, w2, Math.atan2(ny, nx), Math.atan2(-ny, -nx), false);
    g.lineTo(x1 - nx * w1, y1 - ny * w1);
    g.arc(x1, y1, w1, Math.atan2(-ny, -nx), Math.atan2(ny, nx), false);
    g.closePath(); g.fill();
    if (hi) {
      g.strokeStyle = hi; g.lineWidth = 0.45;
      g.beginPath(); g.moveTo(x1 - nx * w1 * 0.8, y1 - ny * w1 * 0.8); g.lineTo(x2 - nx * w2 * 0.8, y2 - ny * w2 * 0.8); g.stroke();
    }
  }
  function sinD(a) { return Math.sin(a); }
  function cosD(a) { return Math.cos(a); }

  // Weapon drawing in hand-local space (x along the grip direction).
  function drawWeapon(g, type, hx, hy, ang, A, extra) {
    g.save(); g.translate(hx, hy); g.rotate(ang);
    switch (type) {
      case 'cutlass': case 'sword':
        g.fillStyle = type === 'sword' ? '#c9a24f' : '#3a2a1a'; g.fillRect(-1.6, -0.55, 3, 1.1);
        g.strokeStyle = type === 'sword' ? '#d9b45c' : '#8c6c3a'; g.lineWidth = 0.6;
        g.beginPath(); g.arc(1.6, 0, 1.8, -1.4, 1.4); g.stroke();
        g.fillStyle = '#c8d0d6';
        g.beginPath(); g.moveTo(1.6, -0.7);
        if (type === 'cutlass') { g.quadraticCurveTo(7, -1.6, 13, -0.6); g.lineTo(12.4, 0.5); g.quadraticCurveTo(7, -0.2, 1.6, 0.6); }
        else { g.lineTo(14.5, -0.15); g.lineTo(14.5, 0.15); g.lineTo(1.6, 0.5); }
        g.closePath(); g.fill();
        g.strokeStyle = 'rgba(255,255,255,0.6)'; g.lineWidth = 0.3; g.beginPath(); g.moveTo(2, -0.5); g.lineTo(type === 'cutlass' ? 11 : 13.5, type === 'cutlass' ? -1 : -0.1); g.stroke();
        break;
      case 'axe':
        g.fillStyle = '#4a3220'; g.fillRect(-2, -0.55, 11, 1.1);
        g.fillStyle = '#9aa2a8'; g.beginPath(); g.moveTo(7, -0.5); g.lineTo(9.5, -3.2); g.lineTo(10.5, 2.6); g.lineTo(7.5, 0.6); g.closePath(); g.fill();
        break;
      case 'pike':
        g.fillStyle = '#5a3e26'; g.fillRect(-10, -0.5, 30, 1);
        g.fillStyle = '#aab2b8'; g.beginPath(); g.moveTo(20, -1.2); g.lineTo(25, 0); g.lineTo(20, 1.2); g.closePath(); g.fill();
        break;
      case 'pistol':
        g.fillStyle = '#4a2e1a'; g.beginPath(); g.moveTo(-1, 1.6); g.lineTo(0.6, -0.6); g.lineTo(6, -0.7); g.lineTo(6, 0.3); g.lineTo(1.6, 0.6); g.lineTo(0.8, 2.2); g.closePath(); g.fill();
        g.fillStyle = '#2b2f33'; g.fillRect(1.8, -1.1, 4.6, 0.8);
        g.fillStyle = '#b8914f'; g.fillRect(0.4, -0.8, 1, 0.6);
        break;
      case 'linstock':
        g.fillStyle = '#4a3220'; g.fillRect(-3, -0.4, 14, 0.8);
        g.fillStyle = '#ff9a3a'; g.beginPath(); g.arc(11.3, 0, 0.7 + (extra || 0) * 0.4, 0, TAU); g.fill();
        break;
      case 'rammer':
        g.fillStyle = '#5a3e26'; g.fillRect(-12, -0.45, 26, 0.9);
        g.fillStyle = '#2a2420'; g.fillRect(13, -1.3, 3, 2.6);
        break;
      case 'hammer':
        g.fillStyle = '#4a3220'; g.fillRect(-1, -0.4, 6, 0.8);
        g.fillStyle = '#5a5f64'; g.fillRect(4.6, -1.6, 1.6, 3.2);
        break;
      case 'grenade':
        g.fillStyle = '#121212'; g.beginPath(); g.arc(1.6, 0, 1.8, 0, TAU); g.fill();
        g.fillStyle = '#ffb24a'; g.fillRect(2.8, -2.4, 0.8, 0.8);
        break;
      case 'crate':
        g.rotate(-ang);
        g.fillStyle = '#5a422a'; g.fillRect(-1, -5, 8, 6);
        g.strokeStyle = '#2a1e12'; g.lineWidth = 0.5; g.strokeRect(-1, -5, 8, 6);
        g.beginPath(); g.moveTo(-1, -5); g.lineTo(7, 1); g.stroke();
        break;
      case 'barrel':
        g.rotate(-ang);
        g.fillStyle = '#3e2a1a'; g.beginPath(); g.ellipse(3, -2.5, 3.6, 4.2, 0, 0, TAU); g.fill();
        g.strokeStyle = '#1a1a1a'; g.lineWidth = 0.6; g.beginPath(); g.moveTo(-0.5, -4.5); g.lineTo(6.5, -4.5); g.moveTo(-0.5, -0.5); g.lineTo(6.5, -0.5); g.stroke();
        break;
    }
    g.restore();
  }
  function drawMusket(g, bx, by, fx, fy, bayonet) {
    var dx = fx - bx, dy = fy - by, L = Math.sqrt(dx * dx + dy * dy) || 1, a = Math.atan2(dy, dx);
    g.save(); g.translate(bx, by); g.rotate(a);
    var len = 27;
    g.fillStyle = '#4e321c';
    g.beginPath(); g.moveTo(-3, -1.3); g.lineTo(4, -0.9); g.lineTo(len * 0.78, -0.6); g.lineTo(len * 0.78, 0.6); g.lineTo(4, 1.2); g.lineTo(-3, 2.2); g.closePath(); g.fill();
    g.fillStyle = '#3a3f45'; g.fillRect(4, -1.15, len - 4, 0.75);
    g.fillStyle = '#b8914f'; g.fillRect(3, -0.8, 1.6, 1.1); g.fillRect(len * 0.5, -0.65, 0.6, 1.2);
    g.strokeStyle = 'rgba(255,255,255,0.25)'; g.lineWidth = 0.25; g.beginPath(); g.moveTo(5, -1.1); g.lineTo(len, -1.1); g.stroke();
    if (bayonet) { g.fillStyle = '#c0c8ce'; g.beginPath(); g.moveTo(len, -1.0); g.lineTo(len + 7, -0.8); g.lineTo(len, -0.2); g.closePath(); g.fill(); }
    g.restore();
    return a;
  }

  function hat(g, A, hx, hy, lean, f) {
    g.save(); g.translate(hx, hy); g.rotate(lean * 0.6);
    if (A.hat === 'tricorn') {
      g.fillStyle = A.hatCol || '#14110e';
      g.beginPath(); g.moveTo(-5.6, -0.6); g.quadraticCurveTo(-2, -2.2, 0.5, -1.4); g.quadraticCurveTo(3.4, -2.4, 5.4, -0.4);
      g.lineTo(3.8, -2.6); g.quadraticCurveTo(0.5, -6.6, -3.6, -2.8); g.closePath(); g.fill();
      g.beginPath(); g.ellipse(-0.2, -3.2, 3.4, 2.2, 0, Math.PI, TAU); g.fill();
      if (A.lace) { g.strokeStyle = A.lace; g.lineWidth = 0.5; g.beginPath(); g.moveTo(-5.6, -0.6); g.quadraticCurveTo(-2, -2.2, 0.5, -1.4); g.quadraticCurveTo(3.4, -2.4, 5.4, -0.4); g.stroke(); }
      else { g.strokeStyle = 'rgba(180,150,100,0.35)'; g.lineWidth = 0.35; g.beginPath(); g.moveTo(-5.6, -0.6); g.quadraticCurveTo(-2, -2.2, 0.5, -1.4); g.stroke(); }
      if (A.feather) { g.strokeStyle = '#6b1c24'; g.lineWidth = 1.1; g.beginPath(); g.moveTo(-1, -4.6); g.quadraticCurveTo(-5, -8, -8, -5.5); g.stroke(); }
    } else if (A.hat === 'bandana' || A.hat === 'kerchief') {
      g.fillStyle = A.band;
      g.beginPath(); g.ellipse(0, -1.6, 3.7, 2.7, 0, Math.PI * 0.95, TAU * 1.02); g.fill();
      g.beginPath(); g.moveTo(-3.2, -1.2); g.quadraticCurveTo(-6, 0, -6.4, 2.4); g.lineTo(-5, 2); g.quadraticCurveTo(-4.4, 0.5, -2.6, -0.2); g.fill();
    } else if (A.hat === 'round') {
      g.fillStyle = A.hatCol; g.fillRect(-2.8, -5, 5.6, 3.2); g.fillRect(-4.6, -2, 9.2, 0.9);
      g.fillStyle = '#e8e2d2'; g.fillRect(-2.8, -2.6, 5.6, 0.5);
    }
    g.restore();
  }

  /**
   * Draw one articulated combatant. ctx is in design space (ship transform applied).
   * c: { sx, sy, face (+1/-1), app, pose, weapon, off, lit } — pose angles in radians.
   * Writes c.tip (world-space weapon tip / muzzle) for effects.
   */
  function drawCharacter(g, c, t) {
    var A = c.app, P = c.pose, f = c.face, s = A.scale * CHAR_K;
    var tip = c.tip || (c.tip = [0, 0]);
    g.save();
    g.translate(c.sx, c.sy);
    // contact shadow
    g.fillStyle = 'rgba(0,0,0,0.38)';
    g.beginPath(); g.ellipse(0, 0.3, 8 * s * (1 - P.crouch * 0.01), 2.1 * s, 0, 0, TAU); g.fill();
    if (P.rot) g.rotate(P.rot * f);
    g.scale(f * s, s);
    var bulk = A.bulk || 1;
    var pelvisY = -19 + P.crouch, px = P.dx || 0;
    var lean = P.lean;
    // joints
    var hipN = [px + 1.0, pelvisY], hipF = [px - 0.9, pelvisY - 0.3];
    var kN = [hipN[0] + sinD(P.hip[0]) * 9.6, hipN[1] + cosD(P.hip[0]) * 9.6];
    var aN = [kN[0] + sinD(P.hip[0] - P.kn[0]) * 9.4, kN[1] + cosD(P.hip[0] - P.kn[0]) * 9.4];
    var kF = [hipF[0] + sinD(P.hip[1]) * 9.6, hipF[1] + cosD(P.hip[1]) * 9.6];
    var aF = [kF[0] + sinD(P.hip[1] - P.kn[1]) * 9.4, kF[1] + cosD(P.hip[1] - P.kn[1]) * 9.4];
    var chest = [px + sinD(lean) * 13, pelvisY - cosD(lean) * 13];
    var neck = [chest[0] + sinD(lean) * 1.6, chest[1] - cosD(lean) * 1.6];
    var headC = [neck[0] + sinD(lean + P.head) * 3.4, neck[1] - cosD(lean + P.head) * 3.4];
    var shN = [chest[0] + 0.9, chest[1] + 1.3], shF = [chest[0] - 1.3, chest[1] + 1.0];
    var a0 = P.sh[0] + lean, a1 = P.sh[1] + lean;
    var eN = [shN[0] + sinD(a0) * 7.2, shN[1] + cosD(a0) * 7.2];
    var hN = [eN[0] + sinD(a0 + P.el[0]) * 6.6, eN[1] + cosD(a0 + P.el[0]) * 6.6];
    var eF = [shF[0] + sinD(a1) * 7.2, shF[1] + cosD(a1) * 7.2];
    var hF = [eF[0] + sinD(a1 + P.el[1]) * 6.6, eF[1] + cosD(a1 + P.el[1]) * 6.6];
    var dk = A.dk;
    var legCol = function (far, lower) {
      if (!lower) return far ? dk.trou : A.trou;
      if (A.legs === 'boots') return far ? shade(A.boot, 0.8) : A.boot;
      if (A.legs === 'gaiters') return far ? '#0a0a0a' : '#151515';
      if (A.legs === 'stockings') return far ? '#bdb6a6' : '#e8e2d4';
      return far ? dk.trou : A.trou;
    };
    var footCol = A.legs === 'boots' ? '#0d0907' : '#0a0a0a';

    // --- far arm + off-hand item
    limb(g, shF[0], shF[1], eF[0], eF[1], 1.5 * bulk, 1.3 * bulk, dk.coat || dk.shirt, null);
    limb(g, eF[0], eF[1], hF[0], hF[1], 1.3 * bulk, 1.0, A.longCoat || A.coat ? (dk.coat || dk.shirt) : dk.shirt, null);
    g.fillStyle = dk.skin; g.beginPath(); g.arc(hF[0], hF[1], 1.05, 0, TAU); g.fill();
    if (c.off && c.weapon !== 'musket') drawWeapon(g, c.off, hF[0], hF[1], Math.atan2(cosD(a1 + P.el[1]), sinD(a1 + P.el[1])) + (P.wr ? P.wr[1] : 0), A, 0);
    // --- far leg
    limb(g, hipF[0], hipF[1], kF[0], kF[1], 2.0 * bulk, 1.6, legCol(true, false), null);
    limb(g, kF[0], kF[1], aF[0], aF[1], A.legs === 'boots' ? 1.75 : 1.4, 1.25, legCol(true, true), null);
    limb(g, aF[0], aF[1], aF[0] + 3.4 * cosD(P.hip[1] - P.kn[1] - 0.15), aF[1] + 0.2, 1.1, 0.9, footCol, null);
    // --- coat tails behind
    if (A.longCoat) {
      var sway = (P.sway || 0);
      g.fillStyle = dk.coat;
      g.beginPath(); g.moveTo(px - 2.6, pelvisY - 1); g.lineTo(px + 0.5, pelvisY - 1);
      g.lineTo(px - 0.4 + sinD(P.hip[1]) * 6 - sway, pelvisY + 12); g.lineTo(px - 4.6 + sinD(P.hip[1]) * 4 - sway * 1.4, pelvisY + 11.5); g.closePath(); g.fill();
    }
    // --- near leg
    limb(g, hipN[0], hipN[1], kN[0], kN[1], 2.1 * bulk, 1.7, legCol(false, false), 'rgba(255,240,220,0.18)');
    if (A.stripe) { g.strokeStyle = 'rgba(30,40,80,0.5)'; g.lineWidth = 0.4; g.beginPath(); g.moveTo(hipN[0], hipN[1]); g.lineTo(kN[0], kN[1]); g.stroke(); }
    limb(g, kN[0], kN[1], aN[0], aN[1], A.legs === 'boots' ? 1.85 : 1.45, 1.3, legCol(false, true), 'rgba(255,240,220,0.15)');
    if (A.legs === 'boots') { g.fillStyle = A.boot; g.beginPath(); g.ellipse(kN[0] + 0.3, kN[1] + 0.6, 2.3, 1.2, 0, 0, TAU); g.fill(); }
    limb(g, aN[0], aN[1], aN[0] + 3.6 * cosD(P.hip[0] - P.kn[0] - 0.15), aN[1] + 0.2, 1.15, 0.95, footCol, null);
    // --- torso
    var tw = 3.6 * bulk, ww = 3.0 * bulk;
    var ca = Math.cos(lean), sa = Math.sin(lean);
    var p1 = [px - ww * ca, pelvisY - ww * sa], p2 = [px + ww * ca, pelvisY + ww * sa];
    var p3 = [chest[0] + tw * ca, chest[1] + tw * sa], p4 = [chest[0] - tw * ca, chest[1] - tw * sa];
    g.fillStyle = A.coat || A.shirt;
    g.beginPath(); g.moveTo(p1[0], p1[1] + 1.5); g.lineTo(p2[0], p2[1] + 1.5); g.lineTo(p3[0], p3[1]); g.lineTo(p4[0], p4[1]); g.closePath(); g.fill();
    // front panel: waistcoat / shirt / facings
    g.fillStyle = A.waist || A.shirt;
    g.beginPath(); g.moveTo(lerp(p1[0], p2[0], 0.55), lerp(p1[1], p2[1], 0.55) + 0.8); g.lineTo(p2[0], p2[1] + 0.8);
    g.lineTo(lerp(p4[0], p3[0], 0.85), lerp(p4[1], p3[1], 0.85)); g.lineTo(lerp(p4[0], p3[0], 0.5), lerp(p4[1], p3[1], 0.5)); g.closePath(); g.fill();
    if (A.facing) {  // lapels
      g.fillStyle = A.facing;
      g.beginPath(); g.moveTo(lerp(p4[0], p3[0], 0.55), lerp(p4[1], p3[1], 0.55)); g.lineTo(lerp(p4[0], p3[0], 0.95), lerp(p4[1], p3[1], 0.95));
      g.lineTo(lerp(p1[0], p2[0], 0.95), lerp(p1[1], p2[1], 0.95) - 4); g.closePath(); g.fill();
    }
    if (A.shirt && !A.facing) { g.fillStyle = A.shirt; g.beginPath(); g.moveTo(lerp(p4[0], p3[0], 0.6), lerp(p4[1], p3[1], 0.6)); g.lineTo(lerp(p4[0], p3[0], 0.95), lerp(p4[1], p3[1], 0.95)); g.lineTo(lerp(p4[0], p3[0], 0.8) - sa * 3, lerp(p4[1], p3[1], 0.8) + ca * 3); g.closePath(); g.fill(); }
    // buttons
    if (A.trim) {
      g.fillStyle = A.trim;
      for (var b = 0; b < 4; b++) { var bt = 0.2 + b * 0.2; g.fillRect(lerp(lerp(p2[0], p3[0], bt), lerp(p1[0], p4[0], bt), 0.12) - 0.3, lerp(lerp(p2[1], p3[1], bt), lerp(p1[1], p4[1], bt), 0.12) - 0.3, 0.6, 0.6); }
    }
    // torso shading (moonlit from the left/top)
    g.fillStyle = 'rgba(0,0,0,0.22)';
    g.beginPath(); g.moveTo(lerp(p1[0], p2[0], 0.65), lerp(p1[1], p2[1], 0.65) + 1.5); g.lineTo(p2[0], p2[1] + 1.5); g.lineTo(p3[0], p3[1]); g.lineTo(lerp(p4[0], p3[0], 0.7), lerp(p4[1], p3[1], 0.7)); g.closePath(); g.fill();
    // belts: cross-belts, baldric, sash
    if (A.belts === 'cross') {
      g.strokeStyle = '#efe9da'; g.lineWidth = 0.9;
      g.beginPath(); g.moveTo(p4[0] + 0.5, p4[1] + 0.5); g.lineTo(lerp(p1[0], p2[0], 0.9), lerp(p1[1], p2[1], 0.9)); g.moveTo(p3[0] - 0.5, p3[1] + 0.5); g.lineTo(lerp(p1[0], p2[0], 0.1), lerp(p1[1], p2[1], 0.1)); g.stroke();
      g.fillStyle = '#c9a24f'; g.fillRect(lerp(chest[0], px, 0.45) - 0.5, lerp(chest[1], pelvisY, 0.45) - 0.5, 1, 1);
    } else if (A.belts === 'baldric' || A.belts === 'sword') {
      g.strokeStyle = A.belts === 'sword' ? '#e3dccb' : '#3a2616'; g.lineWidth = 0.9;
      g.beginPath(); g.moveTo(p3[0] - 0.3, p3[1] + 0.3); g.lineTo(lerp(p1[0], p2[0], 0.1), lerp(p1[1], p2[1], 0.1) + 1); g.stroke();
      g.fillStyle = '#b8914f'; g.fillRect(lerp(chest[0], px, 0.5) - 0.6, lerp(chest[1], pelvisY, 0.5) - 0.5, 1.2, 1);
    }
    if (A.sash) { g.strokeStyle = A.sash; g.lineWidth = 1.5; g.beginPath(); g.moveTo(p1[0], p1[1] + 0.6); g.lineTo(p2[0], p2[1] + 0.6); g.stroke(); }
    // near coat skirt
    if (A.longCoat) {
      g.fillStyle = A.coat;
      g.beginPath(); g.moveTo(px - 1.0, pelvisY - 1); g.lineTo(p2[0] + 0.4, pelvisY);
      g.lineTo(px + 2.4 + sinD(P.hip[0]) * 6.5, pelvisY + 11); g.lineTo(px - 1.4 + sinD(P.hip[0]) * 3.5 - (P.sway || 0), pelvisY + 12); g.closePath(); g.fill();
      if (A.lace) { g.strokeStyle = A.lace; g.lineWidth = 0.4; g.stroke(); }
    }
    // --- head
    g.fillStyle = A.skin;
    g.beginPath(); g.ellipse(headC[0], headC[1], 2.6, 3.1, lean + P.head, 0, TAU); g.fill();
    g.fillStyle = 'rgba(0,0,0,0.32)'; g.beginPath(); g.ellipse(headC[0] - 0.7, headC[1] + 0.5, 1.7, 2.6, lean + P.head, 0, TAU); g.fill();
    g.fillStyle = 'rgba(0,0,0,0.22)'; g.fillRect(headC[0] + 0.6, headC[1] + 1.6, 1.8, 0.6);
    // nose / brow / eye hint (facing +x)
    g.fillStyle = A.skin; g.beginPath(); g.moveTo(headC[0] + 2.6, headC[1] - 0.6); g.lineTo(headC[0] + 3.5, headC[1] + 0.6); g.lineTo(headC[0] + 2.5, headC[1] + 0.9); g.fill();
    g.fillStyle = A.ghost ? 'rgba(90,240,220,0.95)' : '#0d0a08'; g.fillRect(headC[0] + 1.3, headC[1] - 0.7, 0.8, 0.6);
    if (A.wig) { g.fillStyle = '#e4ded0'; g.beginPath(); g.ellipse(headC[0] - 1.6, headC[1] - 0.4, 1.8, 2.8, 0, 0, TAU); g.fill(); g.fillRect(headC[0] - 3.2, headC[1] + 1.4, 1.2, 2.2); }
    else { g.fillStyle = A.hair; g.beginPath(); g.ellipse(headC[0] - 1.4, headC[1] - 0.6, 2.2, 2.9, 0, 0, TAU); g.fill(); }
    if (A.braids) { g.strokeStyle = A.hair; g.lineWidth = 0.7; g.beginPath(); g.moveTo(headC[0] - 2, headC[1]); g.quadraticCurveTo(headC[0] - 3.5, headC[1] + 4, headC[0] - 2.6, headC[1] + 7); g.moveTo(headC[0] - 1.2, headC[1] + 0.6); g.quadraticCurveTo(headC[0] - 2.4, headC[1] + 4, headC[0] - 1.4, headC[1] + 6.5); g.stroke(); g.fillStyle = '#b8914f'; g.fillRect(headC[0] - 2.9, headC[1] + 5, 0.8, 0.8); }
    if (A.beard) { g.fillStyle = A.hair; g.beginPath(); g.ellipse(headC[0] + 1.4, headC[1] + 2.0, 1.8, 1.7, 0.3, 0, TAU); g.fill(); }
    if (A.earring) { g.fillStyle = '#d6b060'; g.fillRect(headC[0] - 0.2, headC[1] + 1.2, 0.6, 0.6); }
    hat(g, A, headC[0], headC[1] - 1.4, lean + P.head, f);
    g.strokeStyle = 'rgba(190,220,235,0.35)'; g.lineWidth = 0.5;
    g.beginPath(); g.moveTo(p4[0], p4[1]); g.lineTo(lerp(p4[0], p1[0], 0.7), lerp(p4[1], p1[1], 0.7) + 1); g.stroke();
    if (A.epaulet) { g.fillStyle = '#d9b45c'; g.beginPath(); g.ellipse(shN[0], shN[1] - 0.4, 1.8, 0.8, lean, 0, TAU); g.fill(); }

    // --- two-handed musket (between body and near arm)
    var tipLocal = null;
    if (c.weapon === 'musket') {
      var bx = hF[0], by = hF[1];
      var mang = drawMusket(g, bx - (hN[0] - bx) * 0.35, by - (hN[1] - by) * 0.35, hN[0], hN[1], A.belts === 'cross');
      var ml = 27 + (A.belts === 'cross' ? 7 : 0);
      var mbx = bx - (hN[0] - bx) * 0.35, mby = by - (hN[1] - by) * 0.35;
      tipLocal = [mbx + Math.cos(mang) * ml, mby + Math.sin(mang) * ml];
    }
    // --- near arm + weapon
    limb(g, shN[0], shN[1], eN[0], eN[1], 1.6 * bulk, 1.35 * bulk, A.coat || A.shirt, 'rgba(255,240,220,0.18)');
    limb(g, eN[0], eN[1], hN[0], hN[1], 1.35 * bulk, 1.05, A.coat || A.shirt, 'rgba(255,240,220,0.14)');
    if (A.coat && A.trim) { g.fillStyle = A.facing || A.trim; g.beginPath(); g.arc(lerp(eN[0], hN[0], 0.8), lerp(eN[1], hN[1], 0.8), 1.2, 0, TAU); g.fill(); }
    g.fillStyle = A.skin; g.beginPath(); g.arc(hN[0], hN[1], 1.1, 0, TAU); g.fill();
    if (c.weapon && c.weapon !== 'musket' && c.weapon !== 'none') {
      // forearm direction (angles measured "from straight down") → canvas angle
      var wa = Math.atan2(cosD(a0 + P.el[0]), sinD(a0 + P.el[0])) + (P.wr ? P.wr[0] : 0);
      drawWeapon(g, c.weapon, hN[0], hN[1], wa, A, c.match || 0);
      var wl = c.weapon === 'cutlass' ? 12.8 : c.weapon === 'sword' ? 14.5 : c.weapon === 'pistol' ? 6.4 : c.weapon === 'pike' ? 25 : c.weapon === 'axe' ? 10 : c.weapon === 'linstock' ? 11.3 : c.weapon === 'rammer' ? 15 : 4;
      tipLocal = [hN[0] + Math.cos(wa) * wl, hN[1] + Math.sin(wa) * wl];
    }
    if (c.carry) drawWeapon(g, c.carry, lerp(hN[0], hF[0], 0.5), lerp(hN[1], hF[1], 0.5), 0, A, 0);
    g.restore();
    // world-space tip for effects
    if (!tipLocal) tipLocal = [hN[0], hN[1]];
    var rx = tipLocal[0] * f * s, ry = tipLocal[1] * s;
    if (P.rot) { var cr = Math.cos(P.rot * f), sr = Math.sin(P.rot * f), tx = rx * cr - ry * sr; ry = rx * sr + ry * cr; rx = tx; }
    tip[0] = c.sx + rx; tip[1] = c.sy + ry;
    c.headY = c.sy + (headC[1]) * s;
  }

  /* ================================================================ */
  /* PROPS: cannons, barrels, crates, lanterns                         */
  /* ================================================================ */
  function drawCannon(g, cn, o) {
    // carriage on deck; barrel points along +dir (toward the enemy), recoil slides it back
    var d = cn.dir, rec = cn.recoil || 0;
    var x = o[0] - d * rec, y = o[1];
    g.save(); g.translate(x, y);
    g.fillStyle = 'rgba(0,0,0,0.35)'; g.beginPath(); g.ellipse(0, 1, 10, 2.6, 0, 0, TAU); g.fill();
    // carriage
    g.fillStyle = cn.side === 'P' ? '#2a1f16' : '#6a3a24';
    g.beginPath(); g.moveTo(-7 * d, 0); g.lineTo(6 * d, 0); g.lineTo(5 * d, -5); g.lineTo(-6 * d, -4); g.closePath(); g.fill();
    g.fillStyle = '#0d0b09';
    g.beginPath(); g.arc(-4.5 * d, 0, 2.1, 0, TAU); g.arc(4 * d, 0, 2.1, 0, TAU); g.fill();
    g.strokeStyle = '#5a5048'; g.lineWidth = 0.4; g.beginPath(); g.arc(-4.5 * d, 0, 2.1, 0, TAU); g.stroke(); g.beginPath(); g.arc(4 * d, 0, 2.1, 0, TAU); g.stroke();
    // barrel
    var bg = g.createLinearGradient(0, -9, 0, -3);
    bg.addColorStop(0, '#5c6166'); bg.addColorStop(0.45, '#2a2d30'); bg.addColorStop(1, '#0d0e0f');
    g.fillStyle = bg;
    g.beginPath(); g.moveTo(-8 * d, -7.8); g.lineTo(14 * d, -6.9); g.lineTo(14 * d, -4.3); g.lineTo(-8 * d, -3.6); g.closePath(); g.fill();
    g.beginPath(); g.ellipse(-8.4 * d, -5.7, 1.6, 2.3, 0, 0, TAU); g.fill();
    g.fillStyle = '#121314'; g.fillRect(13 * d - (d < 0 ? 1.6 : 0), -7.4, 1.6, 3.6);
    g.fillStyle = '#b8914f'; g.fillRect(2 * d - 0.4, -7.6, 0.8, 4); g.fillRect(-4 * d - 0.4, -7.8, 0.8, 4.2);
    g.restore();
    cn.mx = x + 15 * d; cn.my = y - 5.6;
  }
  function drawBarrel(g, x, y, sc, pearl) {
    g.fillStyle = 'rgba(0,0,0,0.35)'; g.beginPath(); g.ellipse(x, y + 0.5, 4.6 * sc, 1.6 * sc, 0, 0, TAU); g.fill();
    var bg = g.createLinearGradient(x - 4 * sc, 0, x + 4 * sc, 0);
    bg.addColorStop(0, '#5a3e26'); bg.addColorStop(0.5, '#3a2818'); bg.addColorStop(1, '#1a120a');
    g.fillStyle = bg;
    g.beginPath(); g.moveTo(x - 3.6 * sc, y); g.quadraticCurveTo(x - 4.6 * sc, y - 5 * sc, x - 3.6 * sc, y - 10 * sc); g.lineTo(x + 3.6 * sc, y - 10 * sc); g.quadraticCurveTo(x + 4.6 * sc, y - 5 * sc, x + 3.6 * sc, y); g.closePath(); g.fill();
    g.fillStyle = '#2a1e14'; g.beginPath(); g.ellipse(x, y - 10 * sc, 3.6 * sc, 1.2 * sc, 0, 0, TAU); g.fill();
    g.strokeStyle = pearl ? 'rgba(70,200,185,0.5)' : '#1a1a1a'; g.lineWidth = 0.6;
    g.beginPath(); g.moveTo(x - 4.1 * sc, y - 2.5 * sc); g.lineTo(x + 4.1 * sc, y - 2.5 * sc); g.moveTo(x - 4.1 * sc, y - 7.5 * sc); g.lineTo(x + 4.1 * sc, y - 7.5 * sc); g.stroke();
  }
  function drawCrate(g, x, y, sc) {
    g.fillStyle = 'rgba(0,0,0,0.35)'; g.beginPath(); g.ellipse(x, y + 0.5, 6 * sc, 1.6 * sc, 0, 0, TAU); g.fill();
    g.fillStyle = '#5a422a'; g.fillRect(x - 5 * sc, y - 8 * sc, 10 * sc, 8 * sc);
    g.fillStyle = '#6e5234'; g.beginPath(); g.moveTo(x - 5 * sc, y - 8 * sc); g.lineTo(x - 2 * sc, y - 10.5 * sc); g.lineTo(x + 8 * sc, y - 10.5 * sc); g.lineTo(x + 5 * sc, y - 8 * sc); g.closePath(); g.fill();
    g.fillStyle = '#3a2a1a'; g.beginPath(); g.moveTo(x + 5 * sc, y - 8 * sc); g.lineTo(x + 8 * sc, y - 10.5 * sc); g.lineTo(x + 8 * sc, y - 2.5 * sc); g.lineTo(x + 5 * sc, y); g.closePath(); g.fill();
    g.strokeStyle = '#2a1e12'; g.lineWidth = 0.5; g.strokeRect(x - 5 * sc, y - 8 * sc, 10 * sc, 8 * sc);
    g.beginPath(); g.moveTo(x - 5 * sc, y - 8 * sc); g.lineTo(x + 5 * sc, y); g.stroke();
  }
  function drawShotPile(g, x, y) {
    g.fillStyle = '#101112';
    var pts = [[-3, 0], [0, 0], [3, 0], [-1.5, -2.4], [1.5, -2.4], [0, -4.8]];
    for (var i = 0; i < pts.length; i++) { g.beginPath(); g.arc(x + pts[i][0], y + pts[i][1] - 1.4, 1.5, 0, TAU); g.fill(); }
    g.fillStyle = 'rgba(200,210,220,0.25)';
    for (i = 0; i < pts.length; i++) g.fillRect(x + pts[i][0] - 0.7, y + pts[i][1] - 2.4, 0.6, 0.6);
  }
  function drawLantern(g, x, y, t, k, ghost) {
    var fl = 0.85 + 0.15 * Math.sin(t * 17 + k * 3.1) * Math.sin(t * 7.3 + k);
    g.strokeStyle = '#1a140e'; g.lineWidth = 0.6; g.beginPath(); g.moveTo(x, y - 6); g.lineTo(x, y - 4); g.stroke();
    g.fillStyle = '#1d1710'; g.fillRect(x - 2.2, y - 4.2, 4.4, 1.2); g.fillRect(x - 2.2, y + 2.4, 4.4, 1.2);
    g.fillStyle = 'rgba(255,' + (190 + 40 * fl | 0) + ',110,' + (0.75 + 0.25 * fl) + ')';
    g.fillRect(x - 1.8, y - 3, 3.6, 5.4);
    if (ghost) { g.fillStyle = 'rgba(90,240,220,0.25)'; g.fillRect(x - 1.8, y - 3, 3.6, 5.4); }
    g.strokeStyle = '#2a2016'; g.lineWidth = 0.4; g.strokeRect(x - 1.8, y - 3, 3.6, 5.4);
    g.beginPath(); g.moveTo(x, y - 3); g.lineTo(x, y + 2.4); g.stroke();
    return fl;
  }

  window.PearlArt = {
    TAU: TAU, CX: CX, BASEY: BASEY, BEAMY: BEAMY, PK: PK, BULW: BULW,
    CHAR_K: CHAR_K, Ship: Ship, ShipArt: ShipArt, SailSet: SailSet, proj: proj, SAILS: SAILS, yardEnds: yardEnds,
    flagTexture: flagTexture, drawFlag: drawFlag, buildSky: buildSky, buildClouds: buildClouds,
    puff: puff, glow: glow, appearance: appearance, drawCharacter: drawCharacter, drawCannon: drawCannon,
    drawBarrel: drawBarrel, drawCrate: drawCrate, drawShotPile: drawShotPile, drawLantern: drawLantern,
    drawWeapon: drawWeapon, mulberry32: mulberry32, clamp: clamp, lerp: lerp, shade: shade, mkCanvas: mkCanvas
  };
})();
