(function () {
  var cv = document.getElementById('sea');
  var ctx = cv.getContext('2d');
  var $ = function (id) { return document.getElementById(id); };
  var calm = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
  var TAU = Math.PI * 2;
  var TOP = 26, BOT = 34, NS = 7, N = 150, TICK = 0.2;

  var W = 0, H = 0, dpr = 1, sc = 1, left = 14, right = 0, headX = 0, gut = 150, pw = 0;
  var step = 500, base = 0, strikes = [], lo = 0, hi = 1;
  var hist = [], cur = 0, target = 0, lastPush = 0, f = 0, paused = false;
  var t = 0, last = performance.now();
  var angle = 0, shake = 0, flash = 0, nextBolt = 5, nextSlam = 4, nextCannon = 1.4, hudT = 0;
  var shipX = 0, shipY = 0, sx = 0;
  var slam = { i: -1, u: 0, hit: false };
  var flashT = [0, 0, 0, 0, 0, 0, 0];
  var portFlash = [0, 0, 0, 0], sparkCD = [0, 0, 0, 0];
  var PORTS = [-48, -18, 12, 42];
  var parts = [], balls = [], tips = [], clouds = [], rain = [], bolt = [];
  var KIOSK = (new URLSearchParams(location.search)).get('kiosk') === '1';
  var liveSpot = 0, spotConnected = false, strikeConnected = false, stepDefault = 100;

  function lerp(a, b, u) { return a + (b - a) * u; }
  function rnd(a, b) { return a + Math.random() * (b - a); }
  function eo(u) { return 1 - Math.pow(1 - u, 3); }
  function sm(u) { return u * u * (3 - 2 * u); }
  function gauss() { var u = 1 - Math.random(), v = Math.random(); return Math.sqrt(-2 * Math.log(u)) * Math.cos(TAU * v); }
  function erf(x) {
    var s = x < 0 ? -1 : 1; x = Math.abs(x);
    var u = 1 / (1 + 0.3275911 * x);
    var y = 1 - (((((1.061405429 * u - 1.453152027) * u) + 1.421413741) * u - 0.284496736) * u + 0.254829592) * u * Math.exp(-x * x);
    return s * y;
  }
  function yesCents(k) {
    var z = (cur - k) / (step * 0.9);
    var p = 0.5 * (1 + erf(z / Math.SQRT2));
    return Math.round(Math.min(99, Math.max(1, p * 100)));
  }
  function fmt(n) {
    if (step < 5) return '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return '$' + Math.round(n).toLocaleString('en-US');
  }
  function yS(p) { return TOP + (hi - p) / (hi - lo) * (H - TOP - BOT); }

  function resize() {
    var rect = cv.parentElement.getBoundingClientRect();
    W = Math.max(300, Math.floor(rect.width));
    H = Math.max(220, Math.floor(rect.height));
    dpr = Math.min(2, window.devicePixelRatio || 1);
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    cv.style.width = W + 'px';
    cv.style.height = H + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    sc = Math.min(1, Math.max(0.5, W / 950));
    gut = W < 620 ? 92 : 150;
    left = 14; right = W - gut; pw = right - left; headX = left + pw * 0.56;
    clouds = [];
    for (var i = 0; i < 7; i++) clouds.push({ x: rnd(0, W), y: rnd(8, H * 0.28), w: rnd(120, 260), h: rnd(18, 38), v: rnd(4, 10) });
    rain = [];
    for (var j = 0; j < 90; j++) rain.push({ x: rnd(0, W), y: rnd(0, H), l: rnd(8, 16), v: rnd(420, 640) });
    if (W < 1050 || KIOSK) { try { showInfo(false); } catch (e) {} }
  }

  function setup() {
    var s = 97250 + Math.round(gauss() * 120);
    step = 500; base = Math.round(s / step) * step;
    strikes = [];
    for (var i = 0; i < NS; i++) strikes.push(base + (i - 3) * step);
    lo = strikes[0] - step * 0.9; hi = strikes[NS - 1] + step * 0.9;
    var p = s; hist = [];
    for (var k = 0; k < N; k++) { p += (Math.random() - 0.5) * step * 0.07 + (base - p) * 0.02; hist.push(p); }
    var d = s - hist[N - 1];
    for (var m = 0; m < N; m++) hist[m] = Math.min(hi - step * 0.35, Math.max(lo + step * 0.35, hist[m] + d));
    cur = target = hist[N - 1];
    t = 0; lastPush = 0; f = 0; slam = { i: -1, u: 0, hit: false };
    parts = []; balls = []; nextSlam = 4; nextCannon = 1.4;
    hud();
  }

  function pushPoint() {
    if (spotConnected && liveSpot > 0) {
      target = liveSpot; hist.push(liveSpot); hist.shift();
      return;
    }
    var vol = step * 0.07, drift = Math.sin(t * 0.09) * step * 0.03;
    var p = target + (base - target) * 0.015 + drift + gauss() * vol;
    p = Math.min(hi - step * 0.35, Math.max(lo + step * 0.35, p));
    target = p; hist.push(p); hist.shift();
  }

  function lineY(x) {
    var dx = (headX - left) / (N - 1);
    var newX = headX - f * dx;
    if (x >= headX) return yS(cur);
    if (x > newX) return yS(lerp(hist[N - 1], cur, (x - newX) / Math.max(1e-6, headX - newX)));
    var idx = (N - 1) - ((headX - x) / dx - f);
    if (idx <= 0) return yS(hist[0]);
    var i0 = Math.floor(idx), u = idx - i0;
    return yS(lerp(hist[i0], hist[Math.min(N - 1, i0 + 1)], u));
  }
  function wave(x) { return (Math.sin(x * 0.035 + t * 2.1) * 2.6 + Math.sin(x * 0.083 - t * 1.4) * 1.4) * (0.6 + 0.4 * sc); }
  function surfY(x) { return lineY(x) + wave(x); }

  function toWorld(lx, ly) {
    var c = Math.cos(angle), s = Math.sin(angle);
    return { x: shipX + sx + sc * (lx * c - ly * s), y: shipY + sc * (lx * s + ly * c) };
  }
  function addPart(x, y, vx, vy, life, size, col, g, grow, a) {
    if (parts.length > 420) return;
    parts.push({ x: x, y: y, vx: vx, vy: vy, life: life, max: life, size: size, col: col, g: g || 0, grow: grow || 0, a: a == null ? 1 : a });
  }

  function pairState(k) {
    var cyc = ((t + k * 2.3) % 9) / 9;
    var ga = cyc < 0.1 ? cyc / 0.1 : (cyc > 0.85 ? (1 - cyc) / 0.15 : 1);
    var col = cyc > 0.85 ? (cyc - 0.85) / 0.15 : 0;
    return { cyc: cyc, ga: ga, col: col };
  }
  var PAIR_X = [-48, -17, 14, 45];

  function startSlam(i) {
    if (slam.i >= 0) return;
    slam = { i: i, u: 0, hit: false };
  }
  function nearestIdx() {
    var b = 0, bd = 1e18;
    for (var i = 0; i < NS; i++) { var d = Math.abs(cur - strikes[i]); if (d < bd) { bd = d; b = i; } }
    return b;
  }
  function impact() {
    shake = 1; flash = Math.max(flash, 0.35);
    var p = toWorld(34, -14), i;
    for (i = 0; i < 22; i++) addPart(p.x, p.y, rnd(-120, 170), rnd(-210, -30), rnd(0.5, 1.1), rnd(1.6, 3) * sc, '#8a5c34', 460);
    for (i = 0; i < 18; i++) addPart(p.x, p.y + 6, rnd(-140, 140), rnd(-170, -40), rnd(0.5, 0.9), rnd(2, 4) * sc, '#d8fbf6', 420);
    if (!spotConnected) target = Math.max(lo + step * 0.35, target - step * 0.28);
  }
  function applyStrike(strike) {
    if (!(strike > 0)) return;
    strikeConnected = true;
    base = strike; step = stepDefault;
    strikes = [];
    for (var i = 0; i < NS; i++) strikes.push(base + (i - 3) * step);
    lo = strikes[0] - step * 0.9; hi = strikes[NS - 1] + step * 0.9;
    if (!spotConnected && (cur <= 0 || cur < lo || cur > hi)) {
      cur = target = base; hist = []; for (var k = 0; k < N; k++) hist.push(base);
    }
  }
  function connectSpot() {
    try {
      var ws = new WebSocket('wss://ws-feed.exchange.coinbase.com');
      ws.onopen = function () { ws.send(JSON.stringify({ type: 'subscribe', product_ids: ['BTC-USD'], channels: ['ticker'] })); };
      ws.onmessage = function (e) {
        try {
          var m = JSON.parse(e.data);
          if (m && m.type === 'ticker' && m.product_id === 'BTC-USD') {
            var p = parseFloat(m.price);
            if (isFinite(p) && p > 0) {
              if (!spotConnected) { cur = p; hist = []; for (var k = 0; k < N; k++) hist.push(p); }
              liveSpot = p; spotConnected = true; target = p;
            }
          }
        } catch (x) {}
      };
      ws.onclose = function () { spotConnected = false; setTimeout(connectSpot, 3000); };
      ws.onerror = function () { spotConnected = false; };
    } catch (e) { /* ignore */ }
  }
  function fetchStrike() {
    try {
      fetch('/api/btc-15m/telemetry', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
        var ws = d && d.window_status, s = parseFloat(d && d.strike_price);
        var okStrike = isFinite(s) && s > 0 && ws !== 'stale';
        if (okStrike) applyStrike(s);
        else if (liveSpot > 0) applyStrike(Math.round(liveSpot / stepDefault) * stepDefault);
      }).catch(function () {});
    } catch (e) { /* ignore */ }
    setTimeout(fetchStrike, 5000);
  }
  function fireCannon() {
    var k = (Math.random() * 4) | 0; portFlash[k] = 1;
    var m = toWorld(PORTS[k] + 15, -8), i;
    addPart(m.x, m.y, 0, 0, 0.12, 12 * sc, '#ffc063', 0, 1.2);
    for (i = 0; i < 7; i++) addPart(m.x, m.y, rnd(10, 60), rnd(-40, -5), rnd(0.8, 1.5), rnd(4, 8) * sc, '#b9c3c6', -10, 1.8, 0.5);
    var tg = (Math.random() * NS) | 0, tp = tips[tg];
    if (!tp) return;
    balls.push({ x0: m.x, y0: m.y, x1: tp.x, y1: tp.y, u: 0, dur: rnd(0.5, 0.75), tg: tg });
  }

  function update(dt) {
    t += dt;
    while (t - lastPush >= TICK) { lastPush += TICK; pushPoint(); }
    f = (t - lastPush) / TICK;
    cur += (target - cur) * Math.min(1, dt * 8);
    var y1 = lineY(headX - 60), y2 = yS(cur);
    var ang = Math.max(-0.38, Math.min(0.38, Math.atan2(y2 - y1, 60) * 0.9)) + Math.sin(t * 1.7) * 0.03;
    angle += (ang - angle) * Math.min(1, dt * 6);
    shake = Math.max(0, shake - dt * 2.2);
    sx = (Math.random() - 0.5) * shake * 8 * sc;
    shipX = headX; shipY = lineY(headX) + wave(headX);
    if (Math.random() < dt * 26) {
      var wp = toWorld(rnd(-100, 110), rnd(-130, -20));
      addPart(wp.x, wp.y, rnd(-10, 10), rnd(-40, -14), rnd(1, 2), rnd(3, 7) * sc, '#8ff7e6', 0, 1.6, 0.22);
    }

    nextSlam -= dt;
    if (nextSlam <= 0 && slam.i < 0) {
      var n0 = nearestIdx(), pick = Math.max(0, Math.min(NS - 1, n0 + ((Math.random() * 3) | 0) - 1));
      startSlam(pick); nextSlam = rnd(7, 11);
    }
    if (slam.i >= 0) {
      slam.u += dt / 1.0;
      if (!slam.hit && slam.u >= 0.53) { slam.hit = true; impact(); }
      if (slam.u >= 1) slam.i = -1;
    }
    nextCannon -= dt;
    if (nextCannon <= 0) { fireCannon(); nextCannon = rnd(1.2, 2.8); }
    for (var i = 0; i < 4; i++) {
      portFlash[i] = Math.max(0, portFlash[i] - dt * 3);
      sparkCD[i] -= dt;
      var ps = pairState(i);
      if (Math.sin(t * 5 + i * 1.7) > 0.96 && sparkCD[i] <= 0 && ps.ga > 0.8 && ps.col === 0) {
        var w = toWorld(PAIR_X[i], -44);
        for (var s = 0; s < 6; s++) addPart(w.x, w.y, rnd(-70, 70), rnd(-90, -10), rnd(0.2, 0.45), rnd(1, 1.8) * sc, '#ffe08a', 260);
        sparkCD[i] = 0.35;
      }
    }
    for (var k = 0; k < NS; k++) flashT[k] = Math.max(0, flashT[k] - dt * 2.2);
    for (var b = balls.length - 1; b >= 0; b--) {
      var ba = balls[b]; ba.u += dt / ba.dur;
      if (ba.u >= 1) {
        flashT[ba.tg] = 1;
        for (var q = 0; q < 12; q++) addPart(ba.x1, ba.y1, rnd(-90, 90), rnd(-110, 30), rnd(0.4, 0.8), rnd(1.5, 3) * sc, '#86f0a8', 300);
        balls.splice(b, 1);
      } else if (Math.random() < 0.6) {
        var bx = lerp(ba.x0, ba.x1, ba.u), by = lerp(ba.y0, ba.y1, ba.u) - Math.sin(Math.PI * ba.u) * 40 * sc;
        addPart(bx, by, 0, 0, 0.3, 2.6 * sc, '#c9d2d4', 0, 1.2, 0.5);
      }
    }
    for (var p = parts.length - 1; p >= 0; p--) {
      var a = parts[p]; a.life -= dt;
      if (a.life <= 0) { parts.splice(p, 1); continue; }
      a.x += a.vx * dt; a.y += a.vy * dt; a.vy += a.g * dt;
    }
    if (!calm) {
      for (var r = 0; r < rain.length; r++) {
        var d = rain[r]; d.y += d.v * dt; d.x += d.v * 0.22 * dt;
        if (d.y > H) { d.y = -10; d.x = rnd(-40, W); }
      }
      nextBolt -= dt;
      if (nextBolt <= 0) {
        flash = 1; nextBolt = rnd(7, 13);
        bolt = []; var bx0 = rnd(W * 0.25, W * 0.8), by0 = 0;
        while (by0 < H * 0.42) { bolt.push([bx0, by0]); bx0 += rnd(-18, 18); by0 += rnd(14, 30); }
      }
    }
    flash = Math.max(0, flash - dt * 2.4);
    for (var c = 0; c < clouds.length; c++) { clouds[c].x += clouds[c].v * dt; if (clouds[c].x > W + 220) clouds[c].x = -240; }
    hudT -= dt; if (hudT <= 0) { hud(); hudT = 0.25; }
  }

  function hud() {
    var held = 0;
    for (var i = 0; i < NS; i++) if (cur > strikes[i]) held++;
    $('hSpot').textContent = 'Coinbase ' + fmt(cur);
    $('hHeld').textContent = held + ' of ' + NS + ' strikes held';
  }

  /* ---------- drawing ---------- */
  function drawSky() {
    var g = ctx.createLinearGradient(0, 0, 0, H);
    g.addColorStop(0, '#09141d'); g.addColorStop(1, '#0c2029');
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
    var mx = W * 0.2, my = 62;
    var h = ctx.createRadialGradient(mx, my, 6, mx, my, 90);
    h.addColorStop(0, 'rgba(190,235,230,.28)'); h.addColorStop(1, 'rgba(190,235,230,0)');
    ctx.fillStyle = h; ctx.fillRect(mx - 90, my - 90, 180, 180);
    ctx.fillStyle = 'rgba(214,240,236,.88)'; ctx.beginPath(); ctx.arc(mx, my, 20, 0, TAU); ctx.fill();
    ctx.fillStyle = 'rgba(8,16,24,.55)';
    for (var i = 0; i < clouds.length; i++) {
      var c = clouds[i]; ctx.beginPath(); ctx.ellipse(c.x, c.y, c.w, c.h, 0, 0, TAU); ctx.fill();
    }
    if (flash > 0.45 && bolt.length > 1) {
      ctx.strokeStyle = 'rgba(235,248,255,' + Math.min(1, flash) + ')'; ctx.lineWidth = 2.2;
      ctx.beginPath(); ctx.moveTo(bolt[0][0], bolt[0][1]);
      for (var j = 1; j < bolt.length; j++) ctx.lineTo(bolt[j][0], bolt[j][1]);
      ctx.stroke();
    }
  }

  function drawSea() {
    var x;
    ctx.beginPath(); ctx.moveTo(0, H);
    for (x = 0; x <= W; x += 5) ctx.lineTo(x, surfY(x));
    ctx.lineTo(W, surfY(W)); ctx.lineTo(W, H); ctx.closePath();
    var g = ctx.createLinearGradient(0, TOP, 0, H);
    g.addColorStop(0, 'rgba(20,78,88,.94)'); g.addColorStop(1, 'rgba(4,15,22,.99)');
    ctx.fillStyle = g; ctx.fill();
    ctx.lineWidth = 1;
    for (var k = 1; k <= 3; k++) {
      ctx.strokeStyle = 'rgba(159,232,220,' + (0.09 - k * 0.02) + ')';
      ctx.beginPath();
      for (x = 0; x <= W; x += 8) {
        var y = surfY(x) + k * 44 + Math.sin(x * 0.02 + t * (0.8 + k * 0.2) + k) * 5;
        if (x === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.stroke();
    }
  }

  function drawStrikeLines() {
    for (var i = 0; i < NS; i++) {
      var y = yS(strikes[i]), col = cur > strikes[i] ? '111,227,178' : '231,92,76';
      ctx.setLineDash([6, 6]); ctx.lineWidth = 1; ctx.strokeStyle = 'rgba(' + col + ',.55)';
      ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(right + 4, y); ctx.stroke(); ctx.setLineDash([]);
    }
  }

  function drawPriceLine() {
    var x, cy = yS(cur);
    ctx.save();
    ctx.lineJoin = 'round'; ctx.lineCap = 'round';
    ctx.strokeStyle = 'rgba(3,8,12,.85)'; ctx.lineWidth = 6.5;
    ctx.beginPath();
    for (x = 0; x <= headX; x += 4) { var y0 = surfY(x); if (x === 0) ctx.moveTo(x, y0); else ctx.lineTo(x, y0); }
    ctx.stroke();
    ctx.strokeStyle = '#b4fff2'; ctx.lineWidth = 3; ctx.shadowColor = 'rgba(159,232,220,.9)'; ctx.shadowBlur = 10;
    ctx.beginPath();
    for (x = 0; x <= headX; x += 4) { var y1 = surfY(x); if (x === 0) ctx.moveTo(x, y1); else ctx.lineTo(x, y1); }
    ctx.stroke();
    ctx.restore();
    ctx.font = '500 10px IBM Plex Mono, monospace'; ctx.fillStyle = 'rgba(200,230,230,.6)'; ctx.textAlign = 'left';
    ctx.fillText('5 MIN OF SPOT', left + 2, H - 12);
    ctx.setLineDash([2, 5]); ctx.strokeStyle = 'rgba(159,232,220,.6)'; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(headX, cy); ctx.lineTo(right, cy); ctx.stroke(); ctx.setLineDash([]);
  }

  function drawGutter() {
    var fs = W < 620 ? 11 : 12.5, i;
    ctx.fillStyle = 'rgba(4,9,13,.95)'; ctx.fillRect(right + 4, 0, W - right - 4, H);
    ctx.strokeStyle = 'rgba(159,232,220,.22)'; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(right + 4.5, 0); ctx.lineTo(right + 4.5, H); ctx.stroke();
    ctx.textAlign = 'left';
    ctx.font = '600 10px IBM Plex Mono, monospace'; ctx.fillStyle = 'rgba(217,164,65,.95)';
    ctx.fillText('KALSHI STRIKES', right + 10, 14);
    for (i = 0; i < NS; i++) {
      var k = strikes[i], y = yS(k), col = cur > k ? '111,227,178' : '231,92,76';
      ctx.strokeStyle = 'rgba(' + col + ',.7)'; ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(right + 4, y); ctx.lineTo(right + 9, y); ctx.stroke();
      ctx.font = '600 ' + fs + 'px IBM Plex Mono, monospace'; ctx.fillStyle = '#e6f0ee';
      ctx.fillText(fmt(k), right + 12, y - 2);
      ctx.font = '500 ' + (fs - 1) + 'px IBM Plex Mono, monospace'; ctx.fillStyle = 'rgb(' + col + ')';
      ctx.fillText('YES ' + yesCents(k) + '\u00a2', right + 12, y + fs);
    }
    var cy = yS(cur), label = 'CB ' + fmt(cur), tw;
    ctx.font = '600 11px IBM Plex Mono, monospace'; tw = ctx.measureText(label).width + 14;
    ctx.fillStyle = '#9fe8dc'; ctx.fillRect(right - tw, cy - 9, tw, 18);
    ctx.beginPath(); ctx.moveTo(right, cy - 9); ctx.lineTo(right + 8, cy); ctx.lineTo(right, cy + 9); ctx.closePath(); ctx.fill();
    ctx.fillStyle = '#06131a'; ctx.textAlign = 'center'; ctx.fillText(label, right - tw / 2, cy + 4); ctx.textAlign = 'left';
  }

  function drawKraken() {
    var kx = right - 70 * sc, ky = H - 30 * sc, i;
    ctx.save();
    var g = ctx.createRadialGradient(kx, ky - 20 * sc, 8, kx, ky - 20 * sc, 130 * sc);
    g.addColorStop(0, 'rgba(120,255,170,.2)'); g.addColorStop(1, 'rgba(120,255,170,0)');
    ctx.fillStyle = g; ctx.fillRect(kx - 140 * sc, ky - 160 * sc, 280 * sc, 260 * sc);
    ctx.beginPath(); ctx.ellipse(kx, ky - 10 * sc, 80 * sc, 62 * sc, 0, 0, TAU);
    var m = ctx.createLinearGradient(0, ky - 72 * sc, 0, ky + 52 * sc);
    m.addColorStop(0, '#3d2560'); m.addColorStop(1, '#130a20');
    ctx.fillStyle = m; ctx.fill(); ctx.lineWidth = 2; ctx.strokeStyle = '#0b0614'; ctx.stroke();
    ctx.fillStyle = 'rgba(159,232,220,.45)';
    for (i = 0; i < 9; i++) { ctx.beginPath(); ctx.arc(kx + Math.cos(i * 2.1) * 52 * sc, ky - 40 * sc + Math.sin(i * 3.7) * 14 * sc, 1.8 * sc, 0, TAU); ctx.fill(); }
    var blink = Math.sin(t * 0.7) > 0.97 ? 0.15 : 1;
    for (var s = -1; s <= 1; s += 2) {
      var ex = kx + s * 26 * sc, ey = ky - 16 * sc;
      ctx.save();
      ctx.shadowColor = '#c8ff6a'; ctx.shadowBlur = 14;
      ctx.fillStyle = '#d6ff7a'; ctx.beginPath(); ctx.ellipse(ex, ey, 12 * sc, 12 * sc * blink, 0, 0, TAU); ctx.fill();
      ctx.restore();
      ctx.fillStyle = '#08040c'; ctx.beginPath(); ctx.ellipse(ex, ey, 3 * sc, 10 * sc * blink, 0, 0, TAU); ctx.fill();
      ctx.strokeStyle = '#0b0614'; ctx.lineWidth = 3.5 * sc;
      ctx.beginPath(); ctx.moveTo(ex + s * 15 * sc, ey - 17 * sc); ctx.lineTo(ex - s * 12 * sc, ey - 7 * sc); ctx.stroke();
    }
    ctx.restore();
  }

  function drawTentacle(i) {
    var kx = right - 95 * sc, ky = H - 30 * sc;
    var bx = kx + (i - 3) * 17 * sc, by = ky - 26 * sc;
    var ty = yS(strikes[i]);
    var tx = headX + sc * (138 + 30 * (i % 3)) + Math.sin(t * 1.1 + i) * 6 * sc;
    var tyy = ty + Math.cos(t * 1.3 + i * 2) * 4 * sc;
    var px = tx, py = tyy, wob = 1;
    if (slam.i === i) {
      var wp = { x: tx + 34 * sc, y: tyy - 84 * sc }, hp = toWorld(34, -14), u = slam.u; wob = 0.4;
      if (u < 0.4) { var r1 = eo(u / 0.4); px = lerp(tx, wp.x, r1); py = lerp(tyy, wp.y, r1); }
      else if (u < 0.55) { var r2 = Math.pow((u - 0.4) / 0.15, 2); px = lerp(wp.x, hp.x, r2); py = lerp(wp.y, hp.y, r2); }
      else { var r3 = sm((u - 0.55) / 0.45); px = lerp(hp.x, tx, r3); py = lerp(hp.y, tyy, r3); }
    }
    tips[i] = { x: px, y: py };
    var sway = Math.sin(t * 1.2 + i) * 10 * sc;
    var c1x = bx + 24 * sc + sway, c1y = by - (by - py) * 0.7;
    var c2x = px + 70 * sc + sway * 0.5, c2y = py - 26 * sc;
    var M = 26, pts = [], s;
    for (s = 0; s <= M; s++) {
      var u2 = s / M, mt = 1 - u2;
      var x = mt * mt * mt * bx + 3 * mt * mt * u2 * c1x + 3 * mt * u2 * u2 * c2x + u2 * u2 * u2 * px;
      var y = mt * mt * mt * by + 3 * mt * mt * u2 * c1y + 3 * mt * u2 * u2 * c2y + u2 * u2 * u2 * py;
      var dxv = 3 * mt * mt * (c1x - bx) + 6 * mt * u2 * (c2x - c1x) + 3 * u2 * u2 * (px - c2x);
      var dyv = 3 * mt * mt * (c1y - by) + 6 * mt * u2 * (c2y - c1y) + 3 * u2 * u2 * (py - c2y);
      var L = Math.hypot(dxv, dyv) || 1, nx = -dyv / L, ny = dxv / L;
      var off = Math.sin(t * 2 + u2 * 6 + i * 1.7) * (3 + 11 * u2) * sc * wob;
      pts.push({ x: x + nx * off, y: y + ny * off, nx: nx, ny: ny, r: (2 + 11 * Math.pow(1 - u2, 1.3)) * sc });
    }
    var fl = flashT[i], p, q;
    ctx.lineCap = 'round';
    for (s = 0; s < M; s++) {
      p = pts[s]; q = pts[s + 1];
      ctx.globalAlpha = p.y > surfY(p.x) + 4 ? 0.72 : 1;
      ctx.strokeStyle = '#0b0614'; ctx.lineWidth = p.r * 2 + 3;
      ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(q.x, q.y); ctx.stroke();
    }
    for (s = 0; s < M; s++) {
      p = pts[s]; q = pts[s + 1];
      ctx.globalAlpha = p.y > surfY(p.x) + 4 ? 0.72 : 1;
      ctx.strokeStyle = 'rgb(' + Math.round(62 + fl * 120) + ',' + Math.round(38 + fl * 190) + ',' + Math.round(94 + fl * 40) + ')';
      ctx.lineWidth = p.r * 2;
      ctx.beginPath(); ctx.moveTo(p.x, p.y); ctx.lineTo(q.x, q.y); ctx.stroke();
      ctx.strokeStyle = 'rgba(160,120,220,.32)'; ctx.lineWidth = p.r * 0.7;
      ctx.beginPath(); ctx.moveTo(p.x - p.nx * p.r * 0.35, p.y - p.ny * p.r * 0.35); ctx.lineTo(q.x - q.nx * q.r * 0.35, q.y - q.ny * q.r * 0.35); ctx.stroke();
    }
    ctx.fillStyle = 'rgba(159,232,220,.75)';
    for (s = 3; s < M; s += 2) {
      p = pts[s]; ctx.globalAlpha = 0.85;
      ctx.beginPath(); ctx.arc(p.x + p.nx * p.r * 0.5, p.y + p.ny * p.r * 0.5, Math.max(0.8, p.r * 0.3), 0, TAU); ctx.fill();
    }
    ctx.globalAlpha = 1;
    var col = cur > strikes[i] ? '111,227,178' : '231,92,76';
    var gr = ctx.createRadialGradient(px, py, 0, px, py, 16 * sc);
    gr.addColorStop(0, 'rgba(' + col + ',.9)'); gr.addColorStop(1, 'rgba(' + col + ',0)');
    ctx.fillStyle = gr; ctx.beginPath(); ctx.arc(px, py, 16 * sc, 0, TAU); ctx.fill();
  }

  /* kind 'p' is a cursed skeleton crewman of the Pearl, kind 'g' is a translucent ghost boarder */
  function figure(x, y, dir, ph, kind, o) {
    o = o || {};
    var ghost = kind === 'g';
    var bone = ghost ? '#c4f6fa' : '#d8d3bb';
    ctx.save(); ctx.translate(x, y); ctx.scale(dir, 1);
    if (o.rot) ctx.rotate(o.rot);
    ctx.globalAlpha = o.alpha == null ? 1 : o.alpha;
    ctx.shadowColor = ghost ? 'rgba(143,217,230,.9)' : 'rgba(110,255,190,.75)';
    ctx.shadowBlur = ghost ? 7 : 5;
    ctx.lineCap = 'round';
    var run = Math.sin(t * 6 + ph);
    if (!ghost && o.coat) {
      ctx.fillStyle = o.coat; ctx.beginPath();
      ctx.moveTo(-2, -21); ctx.lineTo(-10 + Math.sin(t * 3 + ph) * 2.5, -6); ctx.lineTo(3, -11); ctx.closePath(); ctx.fill();
    }
    ctx.strokeStyle = bone; ctx.lineWidth = ghost ? 3 : 2.1;
    ctx.beginPath(); ctx.moveTo(0, -12); ctx.lineTo(-3 + run * 2, 0); ctx.moveTo(0, -12); ctx.lineTo(4 - run * 2, 0); ctx.stroke();
    ctx.lineWidth = ghost ? 4.4 : 2;
    ctx.beginPath(); ctx.moveTo(0, -12); ctx.lineTo(0, -22); ctx.stroke();
    if (ghost) {
      ctx.lineWidth = 1; ctx.strokeStyle = 'rgba(10,30,40,.7)';
      for (var r = 0; r < 3; r++) { ctx.beginPath(); ctx.moveTo(-2, -15 - r * 2.4); ctx.lineTo(2, -15 - r * 2.4); ctx.stroke(); }
    } else {
      ctx.lineWidth = 1.2;
      for (var q = 0; q < 3; q++) { ctx.beginPath(); ctx.moveTo(-3.4, -14.5 - q * 2.6); ctx.lineTo(3.4, -14.5 - q * 2.6); ctx.stroke(); }
    }
    ctx.shadowBlur = 0;
    if (ghost) {
      ctx.fillStyle = '#eefcfd'; ctx.beginPath(); ctx.arc(0, -27, 4.3, 0, TAU); ctx.fill();
      ctx.fillStyle = '#0a1a22';
      ctx.beginPath(); ctx.arc(1.8, -27.5, 1.1, 0, TAU); ctx.fill();
      ctx.beginPath(); ctx.arc(-0.9, -27.5, 0.9, 0, TAU); ctx.fill();
    } else {
      ctx.fillStyle = '#efead6'; ctx.beginPath(); ctx.arc(0, -27, 4.4, 0, TAU); ctx.fill();
      ctx.fillRect(-2.4, -24.2, 4.8, 2.6);
      ctx.fillStyle = '#0a1410';
      ctx.beginPath(); ctx.arc(1.9, -27.6, 1.35, 0, TAU); ctx.fill();
      ctx.beginPath(); ctx.arc(-1.1, -27.6, 1.2, 0, TAU); ctx.fill();
      ctx.fillStyle = '#86ffc4';
      ctx.beginPath(); ctx.arc(1.9, -27.6, 0.55, 0, TAU); ctx.fill();
      ctx.beginPath(); ctx.arc(-1.1, -27.6, 0.5, 0, TAU); ctx.fill();
    }
    if (o.hat) {
      ctx.fillStyle = '#0c0809'; ctx.beginPath(); ctx.moveTo(-8.5, -29.5); ctx.lineTo(0, -39); ctx.lineTo(8.5, -29.5); ctx.closePath(); ctx.fill();
    }
    ctx.shadowColor = ghost ? 'rgba(143,217,230,.9)' : 'rgba(110,255,190,.75)';
    ctx.shadowBlur = ghost ? 7 : 5;
    var sw = o.sword != null ? o.sword : (-0.9 + Math.sin(t * 5 + ph) * 1.0);
    var hx = Math.cos(sw) * 8, hy = -20 + Math.sin(sw) * 8;
    ctx.strokeStyle = bone; ctx.lineWidth = ghost ? 2.6 : 1.9;
    ctx.beginPath(); ctx.moveTo(0, -20); ctx.lineTo(hx, hy); ctx.stroke();
    ctx.strokeStyle = ghost ? '#bff3ff' : '#e3ecf0'; ctx.lineWidth = 1.8;
    ctx.beginPath(); ctx.moveTo(hx, hy); ctx.lineTo(hx + Math.cos(sw) * 17, hy + Math.sin(sw) * 17); ctx.stroke();
    ctx.strokeStyle = '#d9a441'; ctx.lineWidth = 1.6;
    ctx.beginPath(); ctx.moveTo(hx - Math.sin(sw) * 3, hy + Math.cos(sw) * 3); ctx.lineTo(hx + Math.sin(sw) * 3, hy - Math.cos(sw) * 3); ctx.stroke();
    ctx.strokeStyle = bone; ctx.lineWidth = ghost ? 2.4 : 1.8;
    ctx.beginPath(); ctx.moveTo(0, -20); ctx.lineTo(-5, -15 + Math.sin(t * 5 + ph + 1) * 2); ctx.stroke();
    ctx.restore();
  }

  function sail(x, yt, yb, w, k) {
    var b = 9 + Math.sin(t * 1.5 + k) * 3, n = 9, j;
    ctx.beginPath(); ctx.moveTo(x - w, yt); ctx.lineTo(x + w, yt);
    ctx.quadraticCurveTo(x + w + b, (yt + yb) / 2, x + w, yb);
    for (j = 1; j <= n; j++) {
      var jx = x + w - (2 * w) * j / n;
      var jy = yb + ((j % 2) ? (10 + ((j * 7 + k * 3) % 9)) : -3) + Math.sin(t * 3 + j + k) * 2.5;
      ctx.lineTo(jx, jy);
    }
    ctx.quadraticCurveTo(x - w + b, (yt + yb) / 2, x - w, yt); ctx.closePath();
    var g = ctx.createLinearGradient(0, yt, 0, yb + 14);
    g.addColorStop(0, 'rgba(4,6,9,.96)'); g.addColorStop(1, 'rgba(8,26,30,.68)');
    ctx.save();
    ctx.fillStyle = g; ctx.shadowColor = 'rgba(110,255,220,.55)'; ctx.shadowBlur = 10; ctx.fill();
    ctx.restore();
    ctx.strokeStyle = 'rgba(143,235,225,.4)'; ctx.lineWidth = 1.2; ctx.stroke();
    ctx.strokeStyle = 'rgba(143,235,225,.2)'; ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x - w * 0.5, yt + 8); ctx.lineTo(x - w * 0.3 + b * 0.3, yt + (yb - yt) * 0.55);
    ctx.moveTo(x + w * 0.1, yt + 14); ctx.lineTo(x + w * 0.3 + b * 0.3, yb - 6);
    ctx.moveTo(x + w * 0.5, yt + 5); ctx.lineTo(x + w * 0.38 + b * 0.3, yt + (yb - yt) * 0.4);
    ctx.stroke();
    ctx.strokeStyle = '#150e0a'; ctx.lineWidth = 3;
    ctx.beginPath(); ctx.moveTo(x - w - 4, yt); ctx.lineTo(x + w + 4, yt); ctx.stroke();
  }

  function lantern(x, y, ph) {
    var fl = 0.75 + Math.sin(t * 7 + ph) * 0.15 + Math.sin(t * 13 + ph * 2) * 0.1;
    var g = ctx.createRadialGradient(x, y, 1, x, y, 28);
    g.addColorStop(0, 'rgba(150,255,210,' + (0.6 * fl) + ')'); g.addColorStop(1, 'rgba(150,255,210,0)');
    ctx.fillStyle = g; ctx.fillRect(x - 28, y - 28, 56, 56);
    ctx.strokeStyle = '#150e0a'; ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(x, y - 8); ctx.lineTo(x, y - 3); ctx.stroke();
    ctx.fillStyle = 'rgba(215,255,238,' + fl + ')'; ctx.fillRect(x - 2.2, y - 3, 4.4, 6.5);
  }

  function drawShip() {
    var pulse = 0.5 + 0.5 * Math.sin(t * 1.6), i, k, j;
    ctx.save();
    ctx.translate(shipX + sx, shipY); ctx.rotate(angle); ctx.scale(sc, sc);
    var ag = ctx.createRadialGradient(0, -70, 20, 0, -70, 240);
    ag.addColorStop(0, 'rgba(110,255,210,' + (0.17 + pulse * 0.07) + ')'); ag.addColorStop(1, 'rgba(110,255,210,0)');
    ctx.fillStyle = ag; ctx.fillRect(-280, -320, 560, 440);
    ctx.globalAlpha = 0.9 + Math.sin(t * 3.1) * 0.05 + (Math.sin(t * 0.9) > 0.985 ? -0.25 : 0);

    var masts = [{ x: -52, top: -138, w: 26 }, { x: 2, top: -172, w: 28 }, { x: 54, top: -132, w: 26 }];
    ctx.lineCap = 'round';
    ctx.strokeStyle = 'rgba(150,235,225,.28)'; ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(-52, -138); ctx.lineTo(-100, -38); ctx.moveTo(2, -172); ctx.lineTo(-100, -38);
    ctx.moveTo(2, -172); ctx.lineTo(118, -34); ctx.moveTo(54, -132); ctx.lineTo(112, -34);
    ctx.stroke();
    ctx.strokeStyle = '#150e0a'; ctx.lineWidth = 4;
    for (i = 0; i < 3; i++) { ctx.beginPath(); ctx.moveTo(masts[i].x, -24); ctx.lineTo(masts[i].x, masts[i].top); ctx.stroke(); }
    ctx.beginPath(); ctx.moveTo(158, -54); ctx.lineTo(122, -36);
    ctx.lineTo(56, -126 + Math.sin(t * 2) * 2); ctx.closePath();
    ctx.fillStyle = 'rgba(4,6,9,.92)'; ctx.fill(); ctx.strokeStyle = 'rgba(143,235,225,.35)'; ctx.lineWidth = 1; ctx.stroke();
    for (i = 0; i < 3; i++) {
      sail(masts[i].x, masts[i].top + 40, -52, masts[i].w, i);
      sail(masts[i].x, masts[i].top + 4, masts[i].top + 36, masts[i].w - 6, i + 3);
    }

    ctx.beginPath(); ctx.moveTo(-108, -38); ctx.lineTo(-80, -38); ctx.lineTo(-70, -24); ctx.lineTo(60, -24); ctx.lineTo(120, -34);
    ctx.quadraticCurveTo(76, 22, 0, 22); ctx.quadraticCurveTo(-74, 22, -102, 6); ctx.quadraticCurveTo(-112, -10, -108, -38); ctx.closePath();
    var hg = ctx.createLinearGradient(0, -38, 0, 22); hg.addColorStop(0, '#1b1310'); hg.addColorStop(1, '#040203');
    ctx.fillStyle = hg; ctx.fill();
    ctx.save();
    ctx.strokeStyle = 'rgba(120,255,214,.6)'; ctx.lineWidth = 1.4; ctx.shadowColor = 'rgba(120,255,214,.9)'; ctx.shadowBlur = 12; ctx.stroke();
    ctx.restore();
    ctx.strokeStyle = '#9a7b3c'; ctx.lineWidth = 1.8;
    ctx.beginPath(); ctx.moveTo(-108, -38); ctx.lineTo(-80, -38); ctx.lineTo(-70, -24); ctx.lineTo(60, -24); ctx.lineTo(120, -34); ctx.stroke();
    ctx.strokeStyle = 'rgba(120,255,214,.13)'; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(-104, -14); ctx.quadraticCurveTo(0, 6, 112, -26); ctx.moveTo(-100, -2); ctx.quadraticCurveTo(0, 16, 90, -12); ctx.moveTo(-90, 10); ctx.quadraticCurveTo(0, 20, 60, 8); ctx.stroke();
    ctx.strokeStyle = '#150e0a'; ctx.lineWidth = 3;
    ctx.beginPath(); ctx.moveTo(120, -34); ctx.lineTo(158, -54); ctx.stroke();
    ctx.fillStyle = 'rgba(130,255,200,.85)';
    for (k = 0; k < 3; k++) ctx.fillRect(-102 + k * 8, -33, 5, 6);
    for (k = 0; k < 4; k++) {
      var gx = PORTS[k], pf = portFlash[k];
      ctx.fillStyle = '#050303'; ctx.fillRect(gx - 5, -12, 10, 8);
      if (pf > 0.05) {
        ctx.fillStyle = 'rgba(255,170,60,' + pf + ')'; ctx.fillRect(gx - 5, -12, 10, 8);
        ctx.fillStyle = '#16120f'; ctx.fillRect(gx, -9, 14, 4);
      }
    }

    lantern(-104, -48, 0); lantern(2, -146, 1.7); lantern(112, -46, 3.1);

    for (k = 0; k < 4; k++) {
      var ps = pairState(k), cx = PAIR_X[k];
      figure(cx - 11, -24, 1, k * 1.7, 'p', { hat: k % 2 === 0 });
      var drop = ps.cyc < 0.1 ? -(1 - ps.cyc / 0.1) * 12 : 0;
      figure(cx + 11, -24 + drop, -1, k * 1.7, 'g', { alpha: ps.ga, rot: -ps.col * 1.25 });
    }
    ctx.fillStyle = '#2a1b11'; ctx.fillRect(-6, -124, 16, 6);
    figure(2, -124, 1, 2, 'p', { sword: -1.1 + Math.sin(t * 2) * 0.4 });
    figure(-95, -38, 1, 0, 'p', { hat: true, coat: '#4d1713', sword: -0.5 + Math.sin(t * 1.2) * 0.12 });

    ctx.strokeStyle = '#150e0a'; ctx.lineWidth = 2; ctx.beginPath(); ctx.moveTo(2, -172); ctx.lineTo(2, -194); ctx.stroke();
    ctx.fillStyle = '#030304'; ctx.beginPath(); ctx.moveTo(2, -194);
    for (j = 0; j <= 6; j++) ctx.lineTo(2 + j * 7, -194 + Math.sin(t * 4 - j) * 2.5);
    for (j = 6; j >= 0; j--) ctx.lineTo(2 + j * 7, -174 + Math.sin(t * 4 - j) * 2.5);
    ctx.closePath(); ctx.fill();
    var fy = -184 + Math.sin(t * 4 - 3) * 2.5;
    ctx.fillStyle = '#e8f4f2'; ctx.beginPath(); ctx.arc(23, fy - 1, 4, 0, TAU); ctx.fill();
    ctx.fillRect(21, fy + 1.6, 4, 2.4);
    ctx.fillStyle = '#030304';
    ctx.beginPath(); ctx.arc(21.7, fy - 1.4, 1, 0, TAU); ctx.fill();
    ctx.beginPath(); ctx.arc(24.3, fy - 1.4, 1, 0, TAU); ctx.fill();
    ctx.strokeStyle = '#e8f4f2'; ctx.lineWidth = 1.3;
    ctx.beginPath(); ctx.moveTo(17, fy + 4); ctx.lineTo(29, fy + 9); ctx.moveTo(29, fy + 4); ctx.lineTo(17, fy + 9); ctx.stroke();

    for (i = 0; i < 7; i++) {
      var ox = Math.cos(t * 0.8 + i * 1.1) * 150, oy = -90 + Math.sin(t * 1.1 + i * 2) * 60;
      var og = ctx.createRadialGradient(ox, oy, 0, ox, oy, 9);
      og.addColorStop(0, 'rgba(190,255,235,.85)'); og.addColorStop(1, 'rgba(190,255,235,0)');
      ctx.fillStyle = og; ctx.beginPath(); ctx.arc(ox, oy, 9, 0, TAU); ctx.fill();
    }
    ctx.restore();
  }

  function frontWater() {
    var x0 = shipX - 130 * sc, x1 = shipX + 150 * sc, x, m;
    var g = ctx.createLinearGradient(x0, 0, x1, 0);
    g.addColorStop(0, 'rgba(16,64,74,0)'); g.addColorStop(0.2, 'rgba(16,64,74,.6)'); g.addColorStop(0.8, 'rgba(16,64,74,.6)'); g.addColorStop(1, 'rgba(16,64,74,0)');
    ctx.beginPath(); ctx.moveTo(x0, H);
    for (x = x0; x <= x1; x += 5) ctx.lineTo(x, surfY(x) + 2);
    ctx.lineTo(x1, H); ctx.closePath(); ctx.fillStyle = g; ctx.fill();
    ctx.strokeStyle = 'rgba(200,248,242,.5)'; ctx.lineWidth = 1.5; ctx.beginPath();
    for (x = shipX - 70 * sc; x <= shipX + 125 * sc; x += 5) { var y = surfY(x) + 2; if (x === shipX - 70 * sc) ctx.moveTo(x, y); else ctx.lineTo(x, y); }
    ctx.stroke();
    for (m = 0; m < 6; m++) {
      var fx = shipX + Math.sin(t * 0.3 + m * 1.9) * 150 * sc + (m - 2.5) * 55 * sc;
      var fy = surfY(fx) + (m % 2) * 7 * sc - 4 * sc;
      var fg = ctx.createRadialGradient(fx, fy, 2, fx, fy, 78 * sc);
      fg.addColorStop(0, 'rgba(150,245,230,.24)'); fg.addColorStop(1, 'rgba(150,245,230,0)');
      ctx.fillStyle = fg; ctx.fillRect(fx - 80 * sc, fy - 60 * sc, 160 * sc, 120 * sc);
    }
  }

  function drawFx() {
    var i, b, p;
    for (i = 0; i < balls.length; i++) {
      b = balls[i];
      var bx = lerp(b.x0, b.x1, b.u), by = lerp(b.y0, b.y1, b.u) - Math.sin(Math.PI * b.u) * 40 * sc;
      ctx.fillStyle = '#0a0a0c'; ctx.beginPath(); ctx.arc(bx, by, 3.2 * sc, 0, TAU); ctx.fill();
    }
    for (i = 0; i < parts.length; i++) {
      p = parts[i];
      ctx.globalAlpha = Math.max(0, p.life / p.max) * p.a;
      ctx.fillStyle = p.col;
      ctx.beginPath(); ctx.arc(p.x, p.y, p.size * (1 + (1 - p.life / p.max) * p.grow), 0, TAU); ctx.fill();
    }
    ctx.globalAlpha = 1;
    if (!calm) {
      ctx.strokeStyle = 'rgba(170,205,215,.18)'; ctx.lineWidth = 1; ctx.beginPath();
      for (i = 0; i < rain.length; i++) { var d = rain[i]; ctx.moveTo(d.x, d.y); ctx.lineTo(d.x - d.l * 0.22, d.y - d.l); }
      ctx.stroke();
    }
    if (flash > 0.02) { ctx.fillStyle = 'rgba(190,225,255,' + (flash * 0.16) + ')'; ctx.fillRect(0, 0, W, H); }
  }

  function draw() {
    ctx.clearRect(0, 0, W, H);
    drawSky(); drawSea(); drawStrikeLines();
    ctx.save(); ctx.beginPath(); ctx.rect(0, 0, right + 4, H); ctx.clip();
    drawKraken();
    var i;
    for (i = 0; i < NS; i++) if (i !== slam.i) drawTentacle(i);
    drawPriceLine();
    drawShip(); frontWater();
    if (slam.i >= 0) drawTentacle(slam.i);
    ctx.restore();
    drawFx();
    drawGutter();
  }

  function drawErr(e) {
    try {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.fillStyle = 'rgba(5,8,12,.92)'; ctx.fillRect(0, 0, W || 300, H || 200);
      ctx.fillStyle = '#f06a83'; ctx.font = '12px IBM Plex Mono, monospace';
      ctx.fillText('RENDER ERR: ' + (e && e.message ? e.message : e), 12, 22);
    } catch (x) {}
  }
  function frame(now) {
    var dt = Math.min(0.05, (now - last) / 1000); last = now;
    if (paused) dt = 0;
    if (calm) dt *= 0.4;
    try { update(dt); draw(); } catch (e) { drawErr(e); }
    requestAnimationFrame(frame);
  }

  $('resetBtn').addEventListener('click', setup);
  $('slamBtn').addEventListener('click', function () { startSlam(nearestIdx()); });
  $('fireBtn').addEventListener('click', function () { fireCannon(); setTimeout(fireCannon, 160); setTimeout(fireCannon, 340); });
  $('pauseBtn').addEventListener('click', function () { paused = !paused; this.textContent = paused ? 'Resume' : 'Pause'; });
  var tog = $('tog'), hudBody = $('hudBody');
  function showInfo(open) {
    hudBody.hidden = !open;
    tog.textContent = open ? 'Hide' : 'Info';
    tog.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  tog.addEventListener('click', function () { showInfo(hudBody.hidden); });
  if (window.innerWidth < 620) showInfo(false);
  window.addEventListener('resize', resize);
  if (window.ResizeObserver) new ResizeObserver(resize).observe(cv.parentElement);

  resize(); setup();
  connectSpot(); fetchStrike();
  requestAnimationFrame(frame);
})();
