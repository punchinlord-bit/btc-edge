/*
 * THE BLACK PEARL — Battle for the Caribbean
 * main.js — wiring: feed → engine → (scene | chart | HUD).
 * Two independent loops: the cinematic scene (rAF, frame-capped, suspended when
 * hidden) and the financial loop (timer, 4 Hz: engine, chart, header/footer).
 * READ-ONLY: there is no code path from this panel to any trading system.
 */
(function () {
  'use strict';
  var E = window.PearlBattleEngine, Q = new URLSearchParams(location.search);
  var SIM = Q.get('sim') === '1';
  var $ = function (id) { return document.getElementById(id); };
  var el = {
    ref: $('hRef'), refSrc: $('hRefSrc'), strike: $('hStrike'), sBadge: $('hStrikeBadge'), dist: $('hDist'), clock: $('hClock'), clockV: $('hClockV'),
    ticker: $('hTicker'), feed: $('hFeed'), banner: $('banner'), stand: $('stand'), settle: $('settle'), toast: $('toast'), warn: $('warn'),
    simTag: $('simTag'), perf: $('perf'), yes: $('fYes'), no: $('fNo'), cbChip: $('fCb'), adv: $('fAdv'), terr: $('fTerr'),
    proxyWrap: $('fProxyWrap'), proxy: $('fProxy'), stage: $('stage'), chartbox: $('chartbox')
  };
  var fmt2 = function (p) { return p.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }); };
  var money = function (p) { return '$' + fmt2(p); };
  var signed = function (d) { return (d >= 0 ? '+$' : '−$') + fmt2(Math.abs(d)); };
  function setText(n, s) { if (n && n.textContent !== s) n.textContent = s; }
  function setCls(n, c) { if (n && n.className !== c) n.className = c; }

  var engine = new E.BattleEngine();
  var chart = new window.PearlPriceChart($('chart'));
  var scene = new window.PearlBattleScene.BattleScene($('scene'));
  var lastPrice = NaN, lastEngine = NaN, lastEngineAt = 0;

  var feed = SIM
    ? new window.PearlFeed.SimFeed({ onPrice: onPrice })
    : new window.PearlFeed.Feed({ onPrice: onPrice, onEngine: onEngine });

  function onPrice(t, p) { lastPrice = p; engine.observe(t, p); chart.addPrimary(t, p); }
  function onEngine(t, p) { lastEngine = p; lastEngineAt = performance.now(); chart.addSecondary(t, p); }

  if (SIM) { el.simTag.style.display = 'block'; chart.labels.pri = 'SIM PRICE'; }
  if (Q.get('perf') === '1') el.perf.style.display = 'block';

  /* ---------------- layout ---------------- */
  function layout() {
    scene.resize(el.stage.clientWidth, el.stage.clientHeight);
    chart.resize(el.chartbox.clientWidth, el.chartbox.clientHeight);
  }
  var ro = new ResizeObserver(function () { layout(); });
  ro.observe(el.stage); ro.observe(el.chartbox);

  /* ---------------- quality ---------------- */
  var qPref = (Q.get('q') || (function () { try { return localStorage.getItem('pearlBattle.quality'); } catch (e) { return null; } })() || 'AUTO').toUpperCase();
  function applyQuality(q) {
    var btns = document.querySelectorAll('.q button');
    for (var i = 0; i < btns.length; i++) btns[i].className = btns[i].getAttribute('data-q') === q ? 'on' : '';
    if (q === 'AUTO') { scene.auto = true; if (!scene._built) scene.setQuality('HIGH', true); }
    else scene.setQuality(q, false);
    try { localStorage.setItem('pearlBattle.quality', q); } catch (e) { }
    qPref = q;
  }
  document.querySelector('.q').addEventListener('click', function (e) {
    var q = e.target && e.target.getAttribute && e.target.getAttribute('data-q');
    if (q) { applyQuality(q); layout(); }
  });

  /* ---------------- visibility (suspend rendering when hidden) ---------------- */
  var onScreen = true;
  function vis() { scene.visible = onScreen && !document.hidden; }
  document.addEventListener('visibilitychange', vis);
  if ('IntersectionObserver' in window) {
    new IntersectionObserver(function (es) { onScreen = es[0].isIntersecting; vis(); }, { threshold: 0.01 }).observe(el.stage);
  }

  /* ---------------- contract / settlement state ---------------- */
  var cur = null;            // { key, ticker, windowStart, windowEnd, strike, official, source, warning }
  var settledShown = null, toastTimer = 0;

  function resolveContract(now) {
    if (SIM) return feed.contract();
    var T = feed.telem, K = feed.kalshi;
    var telem = { strike: T.strike, ticker: T.ticker, windowStart: T.windowStart, windowEnd: T.windowEnd, status: T.status, stale: T.stale, source: T.source };
    var r = E.resolveStrike(now, telem, K);
    // the official close time, from the same sources the other panels use
    if (!r.windowEnd) {
      if (!T.stale && T.windowEnd > now) { r.windowStart = T.windowStart; r.windowEnd = T.windowEnd; r.ticker = r.ticker || T.ticker; }
      else if (K && !K.stale && K.windowEnd > now) { r.windowStart = K.windowStart; r.windowEnd = K.windowEnd; r.ticker = r.ticker || K.ticker; }
      else if (cur && cur.windowEnd) { r.windowStart = cur.windowStart; r.windowEnd = cur.windowEnd; r.ticker = r.ticker || cur.ticker; r.closedHold = true; }
    }
    return r;
  }

  function onSettled(ticker, result) {
    var label = result === 'yes' ? 'BLACK PEARL VICTORY' : 'ROYAL NAVY VICTORY';
    if (cur && cur.ticker === ticker) {
      if (engine.settle(result)) settledShown = { ticker: ticker, result: result, at: performance.now() };
    } else {
      // previous contract settled after the next battle began → compact notice only
      el.toast.innerHTML = 'PREVIOUS BATTLE · ' + shortTicker(ticker) + '<br><b class="' + (result === 'yes' ? 'pos' : 'neg') + '">' + label + '</b> · ' + (SIM ? 'simulated result' : 'official Kalshi ' + result.toUpperCase());
      el.toast.style.display = 'block';
      clearTimeout(toastTimer); toastTimer = setTimeout(function () { el.toast.style.display = 'none'; }, 12000);
    }
  }
  function shortTicker(t) { if (!t) return '—'; if (SIM) return String(t); var p = String(t).split('-'); return p.length > 1 ? p.slice(1).join('-') : t; }

  /* ---------------- financial loop (independent of the scene) ---------------- */
  var lastSnap = null;
  function tick() {
    var now = feed.now();
    var c = resolveContract(now);
    var key = c.ticker || (c.windowEnd ? 'W' + c.windowEnd : null);
    if (key && (!cur || cur.key !== key) && !(c.closedHold)) {
      if (cur && cur.ticker && !engine.settled) feed.watchSettlement(cur.ticker, onSettled);
      var fromStart = c.windowStart > 0 && now - c.windowStart < 25;
      cur = { key: key, ticker: c.ticker, windowStart: c.windowStart, windowEnd: c.windowEnd };
      engine.reset(cur); scene.newBattle(fromStart); settledShown = null;
      el.settle.style.display = 'none';
      if (!SIM && feed.history) chart.seedSecondary(feed.history.filter(function (h) { return +h.t >= c.windowStart - 5; }));
    }
    if (cur) { cur.strike = c.strike; cur.official = c.official; cur.source = c.source; cur.warning = c.warning; }
    var windowEnd = cur ? cur.windowEnd : NaN;
    // reference price: Coinbase proxy if live, else the engine's reference
    var cbLive = !feed.cbStale();
    var engLive = lastEngine > 0 && performance.now() - lastEngineAt < 6000;
    var ref = cbLive ? lastPrice : (engLive ? lastEngine : NaN);
    var stale = !(ref > 0);
    var strike = cur && cur.strike > 0 ? cur.strike : NaN;
    var snap = engine.update(now, { price: ref, strike: strike, windowEnd: windowEnd, stale: stale });
    var evs = engine.drain();
    for (var i = 0; i < evs.length; i++) scene.event(evs[i]);
    scene.setMarket(snap);
    lastSnap = snap;
    if (cur && snap.phase === 'CLOSED' && cur.ticker && !engine.settled) feed.watchSettlement(cur.ticker, onSettled);
    // chart
    if (cur) chart.setWindow(cur.windowStart, cur.windowEnd, strike, !!(cur.official));
    chart.draw(now, { minHalf: Math.max(25, (snap.sigma1 || 2) * Math.sqrt(120)), waitText: c.warning || 'AWAITING OFFICIAL KALSHI CONTRACT' });
    hud(now, snap, c, ref, cbLive, engLive);
  }

  function hud(now, s, c, ref, cbLive, engLive) {
    // header
    setText(el.ref, ref > 0 ? money(ref) : '—');
    setText(el.refSrc, SIM ? 'SIM' : (cbLive ? 'COINBASE·PROXY' : (engLive ? 'ENGINE REF' : 'REF')));
    var st = cur && cur.strike > 0 ? cur.strike : NaN;
    setText(el.strike, st > 0 ? money(st) : '—');
    if (st > 0) {
      setText(el.sBadge, SIM ? 'SIM' : (cur.official ? '✓ KALSHI' : 'UNOFFICIAL'));
      setCls(el.sBadge, 'badge ' + (SIM ? 'mid' : (cur.official ? 'ok' : 'bad')));
      el.sBadge.title = cur.source || '';
    } else { setText(el.sBadge, 'AWAITING'); setCls(el.sBadge, 'badge mid'); }
    if (s.distance === s.distance && ref > 0 && st > 0) { setText(el.dist, signed(s.distance)); setCls(el.dist, s.distance >= 0 ? 'pos' : 'neg'); }
    else { setText(el.dist, '—'); setCls(el.dist, ''); }
    var rem = s.remS;
    if (rem > 0) {
      var m = Math.floor(rem / 60), sec = Math.floor(rem % 60);
      setText(el.clockV, m + ':' + String(sec).padStart(2, '0'));
      setCls(el.clock, 'kv' + (rem <= 60 ? ' crit' : ''));
    } else { setText(el.clockV, cur ? 'CLOSED' : '--:--'); setCls(el.clock, 'kv crit'); }
    setText(el.ticker, cur && cur.ticker ? shortTicker(cur.ticker) : (SIM ? 'SIM' : '—'));
    var feedTxt, feedCls;
    if (SIM) { feedTxt = 'SIMULATION'; feedCls = 'badge mid'; }
    else if (s.stale) { feedTxt = 'FEED STALE'; feedCls = 'badge bad'; }
    else if (feed.telem.stale && !(feed.kalshi && !feed.kalshi.stale)) { feedTxt = 'KALSHI STALE'; feedCls = 'badge bad'; }
    else { feedTxt = 'LIVE'; feedCls = 'badge ok'; }
    setText(el.feed, feedTxt); setCls(el.feed, feedCls);
    // banner (state)
    var settled = engine.settled;
    if (settled) {
      setText(el.banner, settled === 'yes' ? 'THE PEARL HOLDS THE SEAS' : 'THE CROWN HOLDS THE WATERS'); setCls(el.banner, 'ov ' + (settled === 'yes' ? 'P' : 'N'));
    } else if (s.noStrike) { el.banner.innerHTML = 'AWAITING OFFICIAL STRIKE'; setCls(el.banner, 'ov'); }
    else {
      var lbl = s.state.label, side = s.state.side;
      if (s.phase === 'CLOSED') lbl = 'AWAITING OFFICIAL SETTLEMENT';
      el.banner.innerHTML = lbl + (s.distance === s.distance && s.phase !== 'CLOSED' && side ? '<small>' + signed(s.distance) + ' vs strike</small>' : '');
      setCls(el.banner, 'ov ' + (s.phase === 'CLOSED' ? '' : side));
    }
    el.stand.style.display = (s.phase === 'FINAL15' && !settled) ? 'block' : 'none';
    // settlement banner
    if (settled) {
      el.settle.innerHTML = (settled === 'yes' ? 'BLACK PEARL VICTORY' : 'ROYAL NAVY VICTORY') + '<small>Official Kalshi result: ' + settled.toUpperCase() + (SIM ? ' (simulated)' : '') + ' · ' + shortTicker(cur && cur.ticker) + '</small>';
      setCls(el.settle, 'ov ' + (settled === 'yes' ? 'P' : 'N')); el.settle.style.display = 'block';
    } else if (s.phase === 'CLOSED' && cur) {
      el.settle.innerHTML = 'AWAITING OFFICIAL SETTLEMENT<small>Kalshi settles on the CF Benchmarks BRTI 60-second average' + (feed.settleAvail ? '' : ' · settlement lookup unavailable on this host') + '</small>';
      setCls(el.settle, 'ov'); el.settle.style.display = 'block';
    } else el.settle.style.display = 'none';
    // warnings (never obscure the chart: they live in the scene)
    var warn = '', amber = false;
    if (s.stale) warn = 'FEED STALE — BATTLE HELD · NO NEW MARKET-DRIVEN ATTACKS';
    else if (cur && cur.warning) { warn = cur.warning; amber = !!cur.strike; }
    else if (!SIM && !cbLive && engLive) { warn = 'COINBASE OFFLINE — USING ENGINE REFERENCE'; amber = true; }
    if (warn) { setText(el.warn, warn); setCls(el.warn, 'ov' + (amber ? ' amber' : '')); el.warn.style.display = 'block'; }
    else el.warn.style.display = 'none';
    // footer
    var qt = cur && cur.strike > 0 ? feed.quotesFor(cur.strike, cur.ticker) : { yes: NaN, no: NaN };
    setText(el.yes, qt.yes === qt.yes ? Math.round(qt.yes) + '¢' : '—'); setText(el.no, qt.no === qt.no ? Math.round(qt.no) + '¢' : '—');
    if (SIM) { setText(el.cbChip, 'SIM FEED'); setCls(el.cbChip, 'badge mid'); }
    else { setText(el.cbChip, cbLive ? 'COINBASE LIVE' : (feed.cb.status === 'open' ? 'COINBASE SILENT' : 'COINBASE ' + feed.cb.status.toUpperCase())); setCls(el.cbChip, 'badge ' + (cbLive ? 'ok' : 'bad')); }
    var advTxt = settled ? (settled === 'yes' ? 'PEARL VICTORY' : 'NAVY VICTORY') : (s.noStrike ? '—' : s.state.label.replace('THE ', ''));
    setText(el.adv, advTxt); setCls(el.adv, s.state.side === 'P' ? 'pos' : (s.state.side === 'N' ? 'neg' : ''));
    setText(el.terr, E.territoryPct(scene.front) + '% PEARL');
    // Coinbase proxy of the settlement-minute average (labelled — never BRTI)
    if (cur && cur.windowEnd && now >= cur.windowEnd - 60 && cur.strike > 0) {
      var pts = chart.pri.filter(function (p) { return p.t >= cur.windowEnd - 60 && p.t < cur.windowEnd; });
      if (pts.length) {
        var avg = pts.reduce(function (a, b) { return a + b.p; }, 0) / pts.length;
        setText(el.proxy, money(avg) + ' (' + signed(avg - cur.strike) + ')'); setCls(el.proxy, avg >= cur.strike ? 'pos' : 'neg');
        el.proxyWrap.style.display = '';
      }
    } else el.proxyWrap.style.display = 'none';
    if (el.perf.style.display === 'block') {
      var stt = scene.stats;
      setText(el.perf, stt.quality + (scene.auto ? ' (auto)' : '') + ' · ' + stt.fps + ' fps · ' + stt.frameMs + ' ms/frame · ' + stt.drawn + ' crew · ' + stt.particles + ' fx');
    }
  }

  /* ---------------- boot ---------------- */
  layout();
  applyQuality(qPref);
  layout();
  feed.start();
  scene.start();
  vis();
  var finIv = setInterval(tick, 250);
  tick();

  window.addEventListener('pagehide', function () {
    clearInterval(finIv); feed.destroy(); scene.destroy(); ro.disconnect();
  });
  // test / diagnostics hook (read-only)
  window.__pearlBattle = { scene: scene, engine: engine, chart: chart, feed: feed, snap: function () { return lastSnap; }, contract: function () { return cur; } };
})();
