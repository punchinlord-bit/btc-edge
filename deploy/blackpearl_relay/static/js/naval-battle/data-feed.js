/*
 * THE BLACK PEARL — Battle for the Caribbean
 * data-feed.js — READ-ONLY market inputs for the battle panel.
 *
 * Reuses the dashboard's existing sources; adds no new upstream connections:
 *   • Coinbase BTC-USD public WebSocket (ticker + heartbeat) — replaces the one
 *     the old radar in this same quadrant opened, so the net socket count is unchanged.
 *   • Relay telemetry (/ws/telemetry with the parent's auth, or /api/btc-15m/telemetry
 *     polled every second in kiosk mode) — authoritative Kalshi window + engine strike.
 *   • /api/kraken-strikes?series=KXBTC15M — the relay's cached read of Kalshi's public
 *     API (already used by the Kraken panel) to verify the official strike + YES/NO quotes.
 *   • /api/kalshi-settlement?ticker=… — official result after close (relay, read-only).
 * Nothing here can place or modify an order.
 */
(function () {
  'use strict';

  function Conn(url, onOpen, onMsg) {
    this.url = url; this.onOpen = onOpen; this.onMsg = onMsg;
    this.ws = null; this.attempt = 0; this.timer = 0; this.status = 'closed'; this.dead = false; this.gotMsg = false;
  }
  Conn.prototype.connect = function () {
    var self = this, ws;
    if (this.dead) return;
    this.timer = 0;
    try { ws = new WebSocket(this.url); } catch (e) { this.status = 'closed'; this.schedule(); return; }
    this.ws = ws; this.status = 'connecting'; this.gotMsg = false;
    ws.onopen = function () { if (self.ws !== ws) return; self.status = 'open'; if (self.onOpen) self.onOpen(ws); };
    ws.onmessage = function (ev) { if (self.ws !== ws) return; if (!self.gotMsg) { self.gotMsg = true; self.attempt = 0; } self.onMsg(ev.data); };
    ws.onerror = function () { };
    ws.onclose = function () { if (self.ws !== ws) return; self.ws = null; self.status = 'closed'; self.schedule(); };
  };
  Conn.prototype.schedule = function () {
    if (this.timer || this.dead) return;
    var self = this, d = Math.min(20000, 600 * Math.pow(2, Math.min(this.attempt, 6))) * (0.8 + Math.random() * 0.4);
    this.attempt++;
    this.timer = setTimeout(function () { self.connect(); }, d);
  };
  Conn.prototype.kick = function () { var w = this.ws; this.ws = null; this.status = 'closed'; if (w) { try { w.close(); } catch (e) { } } this.schedule(); };
  Conn.prototype.destroy = function () {
    this.dead = true; if (this.timer) clearTimeout(this.timer); this.timer = 0;
    var w = this.ws; this.ws = null; this.status = 'closed';
    if (w) { try { w.onopen = w.onmessage = w.onerror = w.onclose = null; w.close(); } catch (e) { } }
  };

  function num(v) { var n = +v; return isFinite(n) ? n : NaN; }

  function Feed(opts) {
    var Q = new URLSearchParams(location.search);
    this.kiosk = Q.get('kiosk') === '1';
    this.auth = (function () {
      var t = Q.get('token'); if (t) return 'token=' + encodeURIComponent(t);
      var id = Q.get('initData') || Q.get('init_data'); if (id) return 'initData=' + encodeURIComponent(id);
      var k = null; try { k = localStorage.getItem('btcApiKey'); } catch (e) { }
      return k ? 'key=' + encodeURIComponent(k) : '';
    })();
    this.onPrice = opts.onPrice || function () { };
    this.onEngine = opts.onEngine || function () { };
    this.cb = { price: NaN, at: 0, status: 'closed', err: '' };
    this.telem = { strike: NaN, ticker: null, windowStart: NaN, windowEnd: NaN, status: '', stale: true, source: '', spot: NaN, pUp: NaN, at: 0, mode: 'none', minimal: false };
    this.kalshi = null; this.kalshiAvail = true; this.kalshiAt = 0;
    this.quotes = { yes: NaN, no: NaN };
    this.clockOff = 0;
    this.settle = {}; this.settleAvail = true;
    this.timers = [];
    this.historySeeded = false;
  }
  Feed.prototype.now = function () { return (Date.now() + this.clockOff) / 1000; };

  Feed.prototype.start = function () {
    var self = this;
    // Coinbase spot (secondary live reference — labelled PROXY, never BRTI)
    this.cbConn = new Conn('wss://ws-feed.exchange.coinbase.com', function (ws) {
      ws.send(JSON.stringify({ type: 'subscribe', product_ids: ['BTC-USD'], channels: ['ticker', 'heartbeat'] }));
    }, function (data) { self._cbMsg(data); });
    this.cbConn.connect();
    // Telemetry
    if (this.kiosk) this._pollTelem(true);
    else {
      var base = (location.protocol === 'https:' ? 'wss://' : 'ws://') + (location.host || 'localhost:8000');
      this.tlConn = new Conn(base + '/ws/telemetry' + (this.auth ? '?' + this.auth : ''), null, function (d) { self._telemMsg(d, 'ws'); });
      this.tlConn.connect();
      // if the socket never yields frames (auth/key mismatch on a local engine), fall back to HTTP
      this.timers.push(setTimeout(function () { if (!self.tlConn.gotMsg) self._pollTelem(false); }, 6000));
    }
    this._pollKalshi();
    this.timers.push(setInterval(function () { self._watch(); }, 500));
    this._seedHistory();
  };

  Feed.prototype._watch = function () {
    var now = performance.now();
    if (this.cbConn && this.cbConn.status === 'open' && now - this.cb.at > 5000) this.cbConn.kick();
    this.cb.status = this.cbConn ? this.cbConn.status : 'closed';
    if (this.telem.at && now - this.telem.at > 6000) this.telem.stale = true;
  };
  Feed.prototype.cbStale = function () { return !(this.cb.price > 0) || performance.now() - this.cb.at > 3000; };

  Feed.prototype._cbMsg = function (data) {
    var m; try { m = JSON.parse(data); } catch (e) { return; }
    var now = performance.now();
    if (m.type === 'heartbeat') { this.cb.at = now; return; }
    if (m.type === 'ticker') { var p = num(m.price); if (p > 0) { this.cb.price = p; this.cb.at = now; this.onPrice(this.now(), p, 'coinbase'); } return; }
    if (m.type === 'error') this.cb.err = String(m.message || m.reason || 'error').slice(0, 40);
    if (m.type === 'subscriptions') this.cb.at = now;
  };

  Feed.prototype._pollTelem = function (kiosk) {
    var self = this;
    if (this._telemPolling) return;
    this._telemPolling = true;
    this.telem.mode = kiosk ? 'http-public' : 'http';
    var url = '/api/btc-15m/telemetry' + (!kiosk && this.auth ? '?' + this.auth : '');
    var tick = function () {
      fetch(url, { cache: 'no-store', credentials: 'same-origin' })
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (j) { if (j) self._telemMsg(j, 'http'); })
        .catch(function () { });
    };
    tick();
    // FIX vs. the old radar: poll every second while visible (it polled only once
    // in kiosk mode, so the strike went stale after 6 s and fell back to AUTO).
    this.timers.push(setInterval(tick, 1000));
  };

  Feed.prototype._telemMsg = function (data, via) {
    var m = data;
    if (typeof data === 'string') { try { m = JSON.parse(data); } catch (e) { return; } }
    if (!m || typeof m !== 'object') return;
    var T = this.telem, now = performance.now();
    if (via === 'ws') T.mode = 'ws';
    var st = num(m.server_time_ms != null ? m.server_time_ms : m.serverTimeMs);
    if (st > 0) this.clockOff = st - Date.now();
    T.at = now;
    var hasMeta = ('window_status' in m) || ('age_ms' in m) || ('window_end' in m);
    T.minimal = !hasMeta;            // local engine's compact frame (no window metadata)
    var age = num(m.age_ms);
    T.stale = m.stale === true || (hasMeta && (!(age >= 0) || age > 6000));
    T.status = String(m.window_status || (hasMeta ? '' : 'active'));
    T.ticker = m.market_ticker ? String(m.market_ticker) : null;
    var ws = num(m.window_start), we = num(m.window_end);
    T.windowStart = ws > 0 ? ws : NaN; T.windowEnd = we > 0 ? we : NaN;
    var k = num(m.strike != null ? m.strike : m.strike_price);
    T.strike = k > 0 ? k : NaN;
    T.source = String(m.strike_source || (hasMeta ? '' : 'engine'));
    var sp = num(m.spot != null ? m.spot : m.current_price);
    if (sp > 0) { T.spot = sp; this.onEngine(this.now(), sp); }
    var pu = num(m.p_up != null ? m.p_up : m.model_prob_up); if (pu >= 0 && pu <= 1) T.pUp = pu;
    if (Array.isArray(m.priceHistory) && !this.historySeeded && m.priceHistory.length) { this.historySeeded = true; this.history = m.priceHistory; }
  };

  Feed.prototype._seedHistory = function () {
    // one public read to backfill the engine reference line for the window in progress
    var self = this;
    fetch('/api/btc-15m/telemetry' + (!this.kiosk && this.auth ? '?' + this.auth : ''), { cache: 'no-store' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { if (j && Array.isArray(j.priceHistory)) { self.history = j.priceHistory; self.historySeeded = true; } })
      .catch(function () { });
  };

  Feed.prototype._pollKalshi = function () {
    var self = this;
    var tick = function () {
      if (!self.kalshiAvail && Date.now() - self.kalshiAt < 60000) return;
      fetch('/api/kraken-strikes?series=KXBTC15M', { cache: 'no-store' })
        .then(function (r) {
          if (r.status === 404) { self.kalshiAvail = false; self.kalshiAt = Date.now(); return null; }
          return r.ok ? r.json() : null;
        })
        .then(function (j) { if (j) self._kalshiMsg(j); })
        .catch(function () { if (self.kalshi) self.kalshi.stale = true; });
    };
    tick();
    this.timers.push(setInterval(tick, 5000));
  };
  Feed.prototype._kalshiMsg = function (j) {
    this.kalshiAvail = true;
    var strikes = (j.strikes || []).map(function (r) { return num(r.strike); }).filter(function (v) { return v > 0; });
    this.kalshi = {
      ticker: j.window_ticker || null, strikes: strikes, rows: j.strikes || [],
      windowStart: num(j.window_start_ts), windowEnd: num(j.window_close_ts), stale: !!j.stale, reason: j.stale_reason || ''
    };
  };
  // YES/NO mid quotes for a given official strike (cents)
  Feed.prototype.quotesFor = function (strike, ticker) {
    var k = this.kalshi, out = { yes: NaN, no: NaN };
    if (!k || k.stale || !(strike > 0) || (ticker && k.ticker && ticker !== k.ticker)) return out;
    for (var i = 0; i < k.rows.length; i++) {
      var r = k.rows[i];
      if (Math.abs(num(r.strike) - strike) < 0.011 && r.live_quotes) {
        var y = num(r.yes_price), n = num(r.no_price);
        out.yes = y > 1 ? y : y * 100; out.no = n > 1 ? n : n * 100;
      }
    }
    return out;
  };

  // official settlement for a ticker → cb(result 'yes'|'no')
  Feed.prototype.watchSettlement = function (ticker, cb) {
    var self = this;
    if (!ticker || this.settle[ticker]) return;
    var rec = this.settle[ticker] = { ticker: ticker, result: null, tries: 0, cb: cb };
    var tick = function () {
      if (rec.result || !self.settleAvail || rec.tries > 360) { clearInterval(rec.iv); return; }
      rec.tries++;
      fetch('/api/kalshi-settlement?ticker=' + encodeURIComponent(ticker), { cache: 'no-store' })
        .then(function (r) { if (r.status === 404) { self.settleAvail = false; return null; } return r.ok ? r.json() : null; })
        .then(function (j) {
          if (!j || rec.result) return;
          if (j.official === true && (j.result === 'yes' || j.result === 'no') && j.ticker === ticker) { rec.result = j.result; clearInterval(rec.iv); cb(ticker, j.result); }
        })
        .catch(function () { });
    };
    rec.iv = setInterval(tick, 3000); tick();
  };

  Feed.prototype.destroy = function () {
    if (this.cbConn) this.cbConn.destroy();
    if (this.tlConn) this.tlConn.destroy();
    this.timers.forEach(function (t) { clearInterval(t); clearTimeout(t); });
    for (var k in this.settle) clearInterval(this.settle[k].iv);
  };

  /* ================================================================ */
  /* DEVELOPMENT SIMULATION (?sim=1) — clearly labelled, never live     */
  /* ================================================================ */
  function SimFeed(opts) {
    var Q = new URLSearchParams(location.search);
    this.speed = Math.max(1, Math.min(60, +Q.get('speed') || 1));
    this.onPrice = opts.onPrice; this.onEngine = opts.onEngine || function () { };
    this.t0 = Date.now() / 1000; this.real0 = performance.now();
    // start mid-window unless ?simopen=1
    this.offset = Q.get('simopen') === '1' ? -2 : 300;
    this.price = 48850; this.drift = 0; this.regimeT = 0; this.strikes = {};
    this.scenario = Q.get('scenario') || '';   // bull | bear | swing (dev testing only)
    this.rng = 0x9e3779b9;
    this.kiosk = false; this.cb = { price: NaN, status: 'sim' }; this.telem = { stale: false, mode: 'sim' };
    this.quotes = { yes: NaN, no: NaN }; this.kalshiAvail = true; this.settleAvail = true; this.settle = {};
    this.timers = [];
    this.hist = [];
  }
  SimFeed.prototype.r = function () { var x = this.rng; x ^= x << 13; x ^= x >>> 17; x ^= x << 5; this.rng = x >>> 0; return this.rng / 4294967296; };
  SimFeed.prototype.now = function () { return this.t0 + this.offset + (performance.now() - this.real0) / 1000 * this.speed; };
  SimFeed.prototype.windowOf = function (t) { var s = Math.floor(t / 900) * 900; return { start: s, end: s + 900, ticker: 'SIM-KXBTC15M-' + s }; };
  SimFeed.prototype.start = function () {
    var self = this, lastT = this.now();
    var step = function () {
      var t = self.now(), dt = Math.min(5, t - lastT); lastT = t;
      self.regimeT -= dt;
      if (self.regimeT <= 0) { self.drift = (self.r() - 0.5) * 2.2; self.regimeT = 40 + self.r() * 80; }
      if (self.scenario === 'bull') self.drift = 1.6;
      if (self.scenario === 'bear') self.drift = -1.6;
      if (self.scenario === 'swing') self.drift = Math.sin(t / 120) * 2.4;
      var n = Math.max(1, Math.round(dt / 0.25));
      for (var i = 0; i < n; i++) { self.price += self.drift * 0.25 * 0.6 + (self.r() - 0.5) * 3.6; }
      var w = self.windowOf(t);
      if (!self.strikes[w.start]) self.strikes[w.start] = +self.price.toFixed(2);
      self.cb.price = self.price;
      self.hist.push({ t: t, p: self.price }); if (self.hist.length > 4000) self.hist.shift();
      self.onPrice(t, self.price, 'sim');
    };
    this.timers.push(setInterval(step, 250));
    step();
  };
  SimFeed.prototype.cbStale = function () { return false; };
  SimFeed.prototype.contract = function () {
    var t = this.now(), w = this.windowOf(t);
    return { strike: this.strikes[w.start] || NaN, official: true, source: 'DEVELOPMENT SIMULATION', ticker: w.ticker, windowStart: w.start, windowEnd: w.end, warning: '' };
  };
  SimFeed.prototype.quotesFor = function (strike) {
    if (!(strike > 0)) return { yes: NaN, no: NaN };
    var z = (this.price - strike) / 40, p = 1 / (1 + Math.exp(-z * 1.7));
    return { yes: Math.round(p * 100), no: Math.round((1 - p) * 100) };
  };
  SimFeed.prototype.watchSettlement = function (ticker, cb) {
    // simulated "official" result a few seconds after close, from the sim's own 60s average
    var self = this, start = +ticker.split('-').pop(), end = start + 900;
    if (this.settle[ticker]) return; this.settle[ticker] = true;
    var iv = setInterval(function () {
      if (self.now() < end + 4) return;
      clearInterval(iv);
      var s = self.strikes[start], pts = self.hist.filter(function (h) { return h.t >= end - 60 && h.t < end; });
      var avg = pts.length ? pts.reduce(function (a, b) { return a + b.p; }, 0) / pts.length : self.price;
      cb(ticker, avg >= s ? 'yes' : 'no');
    }, 250);
    this.timers.push(iv);
  };
  SimFeed.prototype.destroy = function () { this.timers.forEach(function (t) { clearInterval(t); }); };

  window.PearlFeed = { Feed: Feed, SimFeed: SimFeed };
})();
