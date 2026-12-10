/*
 * THE BLACK PEARL — Battle for the Caribbean
 * price-chart.js — the compact, ACCURATE financial strip under the battle.
 *
 * Independent canvas + independent update loop: it keeps updating even if the
 * cinematic renderer is suspended or struggling. Raw observations only — no
 * smoothing, no interpolation across gaps, no autoscale bounce: the vertical scale
 * is centred on the official strike and only ever EXPANDS within a contract.
 */
(function () {
  'use strict';
  var MAXPTS = 3600;

  function PriceChart(canvas) {
    this.cv = canvas; this.g = canvas.getContext('2d');
    this.W = 10; this.H = 10; this.dpr = 1;
    this.win = null;          // { start, end, strike, official }
    this.pri = [];            // primary: Coinbase proxy {t,p}
    this.sec = [];            // secondary: engine reference {t,p}
    this.half = 0; this.halfShown = 0;
    this.labels = { pri: 'COINBASE (PROXY)', sec: 'ENGINE REF' };
  }
  PriceChart.prototype.resize = function (w, h) {
    var dpr = Math.min(window.devicePixelRatio || 1, 2);
    w = Math.max(40, Math.floor(w)); h = Math.max(30, Math.floor(h));
    if (w === this.W && h === this.H && dpr === this.dpr) return;
    this.W = w; this.H = h; this.dpr = dpr;
    this.cv.width = Math.round(w * dpr); this.cv.height = Math.round(h * dpr);
    this.cv.style.width = w + 'px'; this.cv.style.height = h + 'px';
  };
  PriceChart.prototype.setWindow = function (start, end, strike, official) {
    var same = this.win && this.win.start === start && this.win.end === end;
    if (!same) { this.pri = this.pri.filter(function (p) { return p.t >= start - 5; }); this.sec = this.sec.filter(function (p) { return p.t >= start - 5; }); this.half = 0; this.halfShown = 0; }
    if (this.win && this.win.strike !== strike) { this.half = 0; }
    this.win = { start: start, end: end, strike: strike, official: official };
  };
  function push(arr, t, p) {
    if (!(p > 0) || !(t > 0)) return;
    var n = arr.length;
    if (n && t - arr[n - 1].t < 0.25) { arr[n - 1].p = p; arr[n - 1].t = t; return; }   // ≤4 Hz, latest value kept exactly
    arr.push({ t: t, p: p });
    if (arr.length > MAXPTS) arr.splice(0, arr.length - MAXPTS);
  }
  PriceChart.prototype.addPrimary = function (t, p) { push(this.pri, t, p); };
  PriceChart.prototype.addSecondary = function (t, p) { push(this.sec, t, p); };
  PriceChart.prototype.seedSecondary = function (rows) {
    for (var i = 0; i < rows.length; i++) push(this.sec, +rows[i].t, +rows[i].p);
    this.sec.sort(function (a, b) { return a.t - b.t; });
  };

  function fmt(p) { return p.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function niceStep(range) {
    var raw = range / 3, mag = Math.pow(10, Math.floor(Math.log10(raw))), n = raw / mag;
    return (n < 1.5 ? 1 : n < 3 ? 2 : n < 7 ? 5 : 10) * mag;
  }

  PriceChart.prototype.draw = function (now, opts) {
    var g = this.g, dpr = this.dpr, W = this.W, H = this.H;
    opts = opts || {};
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    var bg = g.createLinearGradient(0, 0, 0, H);
    bg.addColorStop(0, '#081019'); bg.addColorStop(1, '#05090e');
    g.fillStyle = bg; g.fillRect(0, 0, W, H);
    g.strokeStyle = 'rgba(178,138,75,0.35)'; g.lineWidth = 1; g.beginPath(); g.moveTo(0, 0.5); g.lineTo(W, 0.5); g.stroke();
    var gut = Math.min(92, Math.max(70, W * 0.1)), L = 8, R = W - gut, T = 8, B = H - 15;
    var win = this.win;
    g.font = '600 10px "IBM Plex Mono", ui-monospace, monospace';
    g.textBaseline = 'middle';
    if (!win || !(win.end > win.start)) {
      g.fillStyle = 'rgba(220,210,190,0.7)'; g.textAlign = 'center';
      g.fillText(opts.waitText || 'AWAITING OFFICIAL KALSHI CONTRACT', (L + R) / 2, (T + B) / 2);
      return;
    }
    var strike = win.strike, hasStrike = strike > 0;
    var pts = this.pri, sec = this.sec, i;
    var last = pts.length ? pts[pts.length - 1].p : (sec.length ? sec[sec.length - 1].p : NaN);
    var center = hasStrike ? strike : (last > 0 ? last : NaN);
    if (!(center > 0)) {
      g.fillStyle = 'rgba(220,210,190,0.7)'; g.textAlign = 'center';
      g.fillText(opts.waitText || 'AWAITING PRICE', (L + R) / 2, (T + B) / 2);
      return;
    }
    // stable strike-centred scale: half-range only expands within a contract
    var dev = 0;
    for (i = 0; i < pts.length; i++) if (pts[i].t >= win.start) dev = Math.max(dev, Math.abs(pts[i].p - center));
    for (i = 0; i < sec.length; i++) if (sec[i].t >= win.start) dev = Math.max(dev, Math.abs(sec[i].p - center));
    var want = Math.max(opts.minHalf || 25, dev * 1.22);
    if (want > this.half) this.half = want;
    if (!this.halfShown) this.halfShown = this.half;
    this.halfShown += (this.half - this.halfShown) * 0.25;        // controlled expansion, never clips (see clamp below)
    var half = Math.max(this.halfShown, dev * 1.02);
    var x = function (t) { return L + (t - win.start) / (win.end - win.start) * (R - L); };
    var y = function (p) { return (T + B) / 2 - (p - center) / half * (B - T) / 2; };
    // above / below strike tint
    var ys = y(center);
    g.fillStyle = 'rgba(60,200,190,0.045)'; g.fillRect(L, T, R - L, ys - T);
    g.fillStyle = 'rgba(200,45,50,0.05)'; g.fillRect(L, ys, R - L, B - ys);
    // settlement-average minute (Kalshi averages 60s of CF Benchmarks BRTI before close)
    var x60 = x(win.end - 60);
    g.fillStyle = 'rgba(231,189,112,0.07)'; g.fillRect(x60, T, R - x60, B - T);
    g.fillStyle = 'rgba(231,189,112,0.55)'; g.font = '600 8px "IBM Plex Mono", monospace'; g.textAlign = 'right';
    g.fillText('SETTLE AVG MIN', R - 3, T + 6);
    // horizontal grid (minimal)
    var step = niceStep(half * 2), p0 = Math.ceil((center - half) / step) * step;
    g.font = '500 9px "IBM Plex Mono", monospace'; g.textAlign = 'left';
    for (var p = p0; p <= center + half; p += step) {
      var gy = y(p); if (gy < T + 4 || gy > B - 4) continue;
      g.strokeStyle = 'rgba(160,180,200,0.07)'; g.lineWidth = 1; g.beginPath(); g.moveTo(L, Math.round(gy) + 0.5); g.lineTo(R, Math.round(gy) + 0.5); g.stroke();
      if (Math.abs(gy - ys) > 10) { g.fillStyle = 'rgba(170,185,200,0.55)'; g.fillText(fmt(p), R + 6, gy); }
    }
    // time axis: minute ticks, labels every 5 min (local time, like the other panels)
    g.textAlign = 'center'; g.font = '500 9px "IBM Plex Mono", monospace';
    for (var m = 0; m <= 15; m++) {
      var tt = win.start + m * 60, tx = Math.round(x(tt)) + 0.5;
      g.strokeStyle = m % 5 === 0 ? 'rgba(160,180,200,0.14)' : 'rgba(160,180,200,0.05)';
      g.beginPath(); g.moveTo(tx, T); g.lineTo(tx, B); g.stroke();
      if (m % 5 === 0) {
        var d = new Date(tt * 1000), hh = d.getHours() % 12 || 12, mm = String(d.getMinutes()).padStart(2, '0');
        g.fillStyle = 'rgba(170,185,200,0.6)'; g.fillText(hh + ':' + mm, Math.min(Math.max(tx, L + 14), R - 14), B + 8);
      }
    }
    // now cursor
    if (now >= win.start && now <= win.end) {
      var nx = Math.round(x(now)) + 0.5;
      g.strokeStyle = 'rgba(231,189,112,0.35)'; g.setLineDash([2, 3]); g.beginPath(); g.moveTo(nx, T); g.lineTo(nx, B); g.stroke(); g.setLineDash([]);
    }
    // strike line
    if (hasStrike) {
      g.strokeStyle = win.official ? '#e7bd70' : 'rgba(231,189,112,0.75)'; g.lineWidth = 1.4;
      if (!win.official) g.setLineDash([5, 4]);
      g.beginPath(); g.moveTo(L, Math.round(ys) + 0.5); g.lineTo(R, Math.round(ys) + 0.5); g.stroke(); g.setLineDash([]);
    }
    // series (break across gaps > 10 s — no invented values)
    var self = this;
    function series(arr, col, w, dash, outline) {
      if (arr.length < 1) return;
      g.lineJoin = 'round'; g.lineCap = 'round';
      var pass = outline ? [['rgba(3,6,10,0.9)', w + 2.2], [col, w]] : [[col, w]];
      for (var k = 0; k < pass.length; k++) {
        g.strokeStyle = pass[k][0]; g.lineWidth = pass[k][1]; g.setLineDash(dash || []);
        g.beginPath(); var pen = false, prevT = 0;
        for (var j = 0; j < arr.length; j++) {
          var q = arr[j]; if (q.t < win.start - 1 || q.t > win.end + 30) { pen = false; continue; }
          var px = x(Math.min(q.t, win.end + 30)), py = y(q.p);
          if (!pen || q.t - prevT > 10) g.moveTo(px, py); else g.lineTo(px, py);
          pen = true; prevT = q.t;
        }
        g.stroke(); g.setLineDash([]);
      }
      void self;
    }
    series(sec, 'rgba(240,170,80,0.75)', 1, [3, 2], false);
    series(pts, '#eaf6ff', 1.6, null, true);
    // labels in the right gutter (never covered by anything)
    g.textAlign = 'left'; g.font = '700 9.5px "IBM Plex Mono", monospace';
    function tag(py, text, fill, ink) {
      py = Math.max(T + 6, Math.min(B - 6, py));
      var w = g.measureText(text).width + 8;
      g.fillStyle = fill; g.fillRect(R + 2, py - 7, Math.min(w, gut - 3), 14);
      g.fillStyle = ink; g.fillText(text, R + 6, py + 0.5);
      return py;
    }
    var sy = hasStrike ? tag(ys, fmt(strike), win.official ? '#e7bd70' : '#8a6c3c', '#120d06') : null;
    if (last > 0) {
      var ly = y(last), above = hasStrike ? last >= strike : true;
      if (sy !== null && Math.abs(ly - sy) < 15) ly = ly < sy ? sy - 15 : sy + 15;
      tag(ly, fmt(last), above ? '#2fc4b2' : '#d6454b', '#04110f');
      // current price marker
      var lastPt = pts.length ? pts[pts.length - 1] : sec[sec.length - 1];
      var lx = lastPt ? x(Math.min(lastPt.t, win.end + 30)) : R;
      g.fillStyle = above ? '#2fc4b2' : '#d6454b';
      g.beginPath(); g.arc(Math.min(lx, R), y(last), 3, 0, Math.PI * 2); g.fill();
      g.strokeStyle = '#eaf6ff'; g.lineWidth = 1; g.stroke();
    }
    // legend (top-left, inside plot)
    g.font = '600 8.5px "IBM Plex Mono", monospace'; g.textAlign = 'left';
    var lgx = L + 4, lgy = T + 6;
    g.fillStyle = '#eaf6ff'; g.fillRect(lgx, lgy - 1, 10, 2); g.fillText(this.labels.pri, lgx + 14, lgy);
    var lw = g.measureText(this.labels.pri).width + 26;
    if (sec.length) { g.fillStyle = 'rgba(240,170,80,0.85)'; g.fillRect(lgx + lw, lgy - 1, 10, 2); g.fillText(this.labels.sec, lgx + lw + 14, lgy); lw += g.measureText(this.labels.sec).width + 26; }
    if (hasStrike) { g.fillStyle = '#e7bd70'; g.fillRect(lgx + lw, lgy - 1, 10, 2); g.fillText(win.official ? 'KALSHI STRIKE' : 'STRIKE (UNOFFICIAL)', lgx + lw + 14, lgy); }
  };

  window.PearlPriceChart = PriceChart;
})();
