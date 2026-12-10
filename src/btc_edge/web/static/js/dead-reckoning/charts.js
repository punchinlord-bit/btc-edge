// Chart layer on TradingView Lightweight Charts v4.2 (vendored, global LightweightCharts).
// Three synchronized charts: BTC price (main), instrument pane (RSI/ATR/MOM), and
// the Kalshi contract price chart (separate cents axis — never shares the BTC axis).

import * as ind from "./indicators.js";
import { TZ } from "./format.js";

const LWC = window.LightweightCharts;
export const PAL = {
  bg: "#070B10", bg2: "#0B121A", panel: "#101922", gold: "#C5A46D", brass: "#80663D", teal: "#36D6B5",
  bull: "#24C99A", bear: "#E35B62", text: "#E7E9E8", text2: "#8C9BA8", grid: "#1A2732", warn: "#FFB454",
  silver: "#8FB3C9",
};

const fmtCache = {};
function timeFmt(tz, withSeconds) {
  const k = tz + withSeconds;
  return (fmtCache[k] ||= new Intl.DateTimeFormat("en-US", {
    timeZone: tz, hour12: false, hour: "2-digit", minute: "2-digit", ...(withSeconds ? { second: "2-digit" } : {}),
  }));
}
const dayFmt = {};
function dateFmt(tz) {
  return (dayFmt[tz] ||= new Intl.DateTimeFormat("en-US", { timeZone: tz, month: "short", day: "2-digit" }));
}

function baseOptions(tz) {
  return {
    autoSize: true,
    layout: { background: { type: "solid", color: PAL.bg }, textColor: PAL.text2, fontSize: 11,
      fontFamily: "'IBM Plex Mono', ui-monospace, SFMono-Regular, Menlo, monospace" },
    grid: { vertLines: { color: PAL.grid }, horzLines: { color: PAL.grid } },
    rightPriceScale: { borderColor: PAL.grid, scaleMargins: { top: 0.08, bottom: 0.08 } },
    timeScale: { borderColor: PAL.grid, timeVisible: true, secondsVisible: true, rightOffset: 4,
      tickMarkFormatter: (t, type) => (type <= 2 ? dateFmt(tz).format(t * 1000) : timeFmt(tz, type === 4).format(t * 1000)) },
    localization: { timeFormatter: t => `${dateFmt(tz).format(t * 1000)} ${timeFmt(tz, true).format(t * 1000)}`,
      priceFormatter: p => p.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) },
    crosshair: { mode: LWC.CrosshairMode.Normal,
      vertLine: { color: "rgba(197,164,109,.45)", width: 1, style: LWC.LineStyle.Dashed, labelBackgroundColor: PAL.brass },
      horzLine: { color: "rgba(197,164,109,.45)", width: 1, style: LWC.LineStyle.Dashed, labelBackgroundColor: PAL.brass } },
    handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
    handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: true },
  };
}

export const toBar = c => ({ time: c.time, open: +c.open, high: +c.high, low: +c.low, close: +c.close,
  volume: c.volume == null ? null : +c.volume, partial: !!c.partial });

// --------------------------------------------------------------------------------
export class PriceChart {
  constructor(el, overlayEl, legendEl, { tz = TZ.UTC } = {}) {
    this.el = el; this.overlay = overlayEl; this.legend = legendEl; this.tz = tz;
    this.chart = LWC.createChart(el, baseOptions(tz));
    this.mode = "candles";
    this.interval = 15;
    this.bars = []; this.byTime = new Map(); this.gaps = [];
    this.source = "BRTI"; this.hasVolume = false;
    this.indicators = new Set();
    this.indSeries = {};
    this.strikeSeries = new Map();
    this.contract = null; this.history = []; this.showHistory = true;
    this.overlayOn = true; this.cbBars = [];
    this.candle = this.chart.addCandlestickSeries({ upColor: PAL.bull, downColor: PAL.bear, wickUpColor: PAL.bull,
      wickDownColor: PAL.bear, borderVisible: false, priceLineColor: PAL.gold, priceLineStyle: LWC.LineStyle.Dotted });
    this.line = this.chart.addLineSeries({ color: PAL.teal, lineWidth: 2, visible: false, priceLineColor: PAL.gold,
      priceLineStyle: LWC.LineStyle.Dotted });
    this.cb = this.chart.addLineSeries({ color: "rgba(143,179,201,.75)", lineWidth: 1, priceLineVisible: false,
      lastValueVisible: true, title: "COINBASE", crosshairMarkerVisible: false });
    this.anchor = this.chart.addLineSeries({ visible: false, priceLineVisible: false, lastValueVisible: false });
    this.vol = this.chart.addHistogramSeries({ priceScaleId: "vol", priceFormat: { type: "volume" },
      lastValueVisible: false, priceLineVisible: false, visible: false });
    this.chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    this.dirty = false;
    this.chart.timeScale().subscribeVisibleTimeRangeChange(() => this.drawOverlay());
    this.chart.subscribeCrosshairMove(p => this.onCrosshair(p));
    new ResizeObserver(() => this.drawOverlay()).observe(el);
    this.crosshairListeners = [];
    this.rangeListeners = [];
    this.chart.timeScale().subscribeVisibleTimeRangeChange(r => this.rangeListeners.forEach(f => f(r)));
  }

  get main() { return this.mode === "candles" ? this.candle : this.line; }

  setTimezone(tz) { this.tz = tz; this.chart.applyOptions({ timeScale: baseOptions(tz).timeScale, localization: baseOptions(tz).localization }); }

  setMode(mode) {
    this.mode = mode;
    this.candle.applyOptions({ visible: mode === "candles" });
    this.line.applyOptions({ visible: mode === "line" });
    this.render();
  }

  setData({ candles, gaps, interval, source, hasVolume }) {
    this.interval = interval; this.source = source; this.hasVolume = hasVolume;
    this.bars = candles.map(toBar);
    this.byTime = new Map(this.bars.map(b => [b.time, b]));
    this.gaps = gaps || [];
    this.render(true);
  }

  setOverlay(candles) { this.cbBars = candles.map(toBar); this.renderOverlaySeries(); }
  setOverlayVisible(on) { this.overlayOn = on; this.cb.applyOptions({ visible: on && this.source !== "COINBASE" }); }

  upsertBars(list, isOverlay = false) {
    if (isOverlay) {
      const m = new Map(this.cbBars.map(b => [b.time, b]));
      for (const c of list) m.set(c.time, toBar(c));
      const lastT = this.cbBars.at(-1)?.time ?? -1;
      this.cbBars = [...m.values()].sort((a, b) => a.time - b.time);
      const late = list.some(c => c.time < lastT);
      if (late) this.renderOverlaySeries();
      else for (const c of list) this.cb.update({ time: c.time, value: +c.close });
      return;
    }
    const lastT = this.bars.at(-1)?.time ?? -1;
    let late = false;
    for (const c of list) {
      const b = toBar(c);
      if (b.time < lastT) late = true;
      this.byTime.set(b.time, b);
    }
    this.bars = [...this.byTime.values()].sort((a, b) => a.time - b.time);
    if (late) { this.dirty = true; return; } // out-of-order: full redraw on next flush
    for (const c of list) {
      const b = this.byTime.get(c.time);
      this.candle.update(this.candleItem(b));
      this.line.update({ time: b.time, value: b.close });
      if (this.hasVolume && b.volume != null) this.vol.update(this.volItem(b));
    }
    this.renderIndicators();
    this.updateLegend(this.bars.at(-1));
  }

  flush() { if (this.dirty) { this.dirty = false; this.render(); } }

  candleItem(b) {
    // A partial first bucket (joined mid-interval) is drawn hollow-ish so it is not
    // mistaken for a complete candle.
    return b.partial ? { ...b, color: "rgba(140,155,168,.35)", wickColor: "rgba(140,155,168,.6)" } : b;
  }
  volItem(b) { return { time: b.time, value: b.volume, color: b.close >= b.open ? "rgba(36,201,154,.35)" : "rgba(227,91,98,.35)" }; }

  withGaps(items) {
    // Insert whitespace for every missing bucket so gaps are visible as gaps.
    if (!this.gaps.length) return items;
    const ws = [];
    for (const [a, b] of this.gaps) {
      const n = Math.min(400, Math.floor((b - a) / this.interval) + 1);
      for (let i = 0; i < n; i++) ws.push({ time: a + i * this.interval });
    }
    return [...items, ...ws].sort((x, y) => x.time - y.time);
  }

  render(fit = false) {
    const items = this.bars.map(b => this.candleItem(b));
    this.candle.setData(this.withGaps(items));
    this.line.setData(this.withGaps(this.bars.map(b => ({ time: b.time, value: b.close }))));
    this.vol.applyOptions({ visible: this.indicators.has("volume") && this.hasVolume });
    this.vol.setData(this.hasVolume ? this.bars.filter(b => b.volume != null).map(b => this.volItem(b)) : []);
    this.renderOverlaySeries();
    this.renderContractGeometry();
    this.renderIndicators();
    if (fit) this.focusContract();
    this.updateLegend(this.bars.at(-1));
    this.drawOverlay();
  }

  renderOverlaySeries() {
    const show = this.overlayOn && this.source !== "COINBASE";
    this.cb.applyOptions({ visible: show });
    this.cb.setData(show ? this.cbBars.map(b => ({ time: b.time, value: b.close })) : []);
  }

  // ---- contract window geometry -------------------------------------------------
  setContract(contract, history) {
    const changed = (contract?.ticker !== this.contract?.ticker) || (contract?.strike !== this.contract?.strike);
    this.contract = contract; this.history = history || [];
    if (changed) this.renderContractGeometry();
    this.drawOverlay();
  }

  renderContractGeometry() {
    const iv = this.interval, c = this.contract;
    // Anchor whitespace on the candle grid through the active window's close so the
    // remaining contract time is laid out to scale on the (index-based) time axis.
    const anchor = [];
    if (c?.openTs && c?.closeTs) {
      const o = Math.floor(c.openTs / 1000), cl = Math.floor(c.closeTs / 1000);
      const start = Math.max(o - 60, (this.bars[0]?.time ?? o));
      for (let t = Math.ceil(start / iv) * iv; t <= cl && anchor.length < 400; t += iv) anchor.push({ time: t });
    }
    this.anchor.setData(anchor);
    const wanted = new Map();
    const list = [...(this.showHistory ? this.history.slice(0, 6) : []), ...(c ? [c] : [])];
    for (const k of list) if (k?.strike && k.openTs && k.closeTs) wanted.set(k.ticker, k);
    for (const [t, s] of this.strikeSeries) if (!wanted.has(t)) { this.chart.removeSeries(s); this.strikeSeries.delete(t); }
    for (const [t, k] of wanted) {
      const active = c && t === c.ticker;
      let s = this.strikeSeries.get(t);
      if (!s) {
        s = this.chart.addLineSeries({ priceLineVisible: false, crosshairMarkerVisible: false, lineWidth: active ? 2 : 1,
          lastValueVisible: active, title: active ? "PRICE TO BEAT" : "",
          color: active ? PAL.gold : "rgba(197,164,109,.35)", lineStyle: active ? LWC.LineStyle.Solid : LWC.LineStyle.Dashed });
        this.strikeSeries.set(t, s);
      } else {
        s.applyOptions({ lineWidth: active ? 2 : 1, lastValueVisible: active, title: active ? "PRICE TO BEAT" : "",
          color: active ? PAL.gold : "rgba(197,164,109,.35)", lineStyle: active ? LWC.LineStyle.Solid : LWC.LineStyle.Dashed });
      }
      const o = Math.ceil(k.openTs / 1000 / iv) * iv;
      const e = Math.floor((k.closeTs / 1000 - (active ? 0 : 1)) / iv) * iv;
      const v = +k.strike;
      s.setData(e > o ? [{ time: o, value: v }, { time: e, value: v }] : [{ time: o, value: v }]);
    }
  }

  focusContract() {
    const c = this.contract;
    if (!c?.openTs || !this.bars.length) { this.chart.timeScale().fitContent(); return; }
    const from = Math.floor(c.openTs / 1000) - 5 * 60, to = Math.floor(c.closeTs / 1000) + this.interval;
    try { this.chart.timeScale().setVisibleRange({ from, to }); } catch { this.chart.timeScale().fitContent(); }
  }

  focusRange(fromS, toS) {
    try { this.chart.timeScale().setVisibleRange({ from: fromS, to: toS }); } catch { /* range outside data */ }
  }

  // Window shading drawn in an HTML layer over the plot (never behind candles as art).
  drawOverlay() {
    const ov = this.overlay; if (!ov) return;
    const ts = this.chart.timeScale();
    const width = this.el.clientWidth - this.chart.priceScale("right").width();
    const height = this.el.clientHeight - ts.height();
    ov.style.width = `${Math.max(0, width)}px`; ov.style.height = `${Math.max(0, height)}px`;
    const x = t => ts.timeToCoordinate(t);
    const parts = [];
    const span = (a, b, cls, label) => {
      const xa = x(a), xb = x(b);
      if (xa === null && xb === null) return;
      const l = Math.max(0, Math.min(width, xa ?? 0)), r = Math.max(0, Math.min(width, xb ?? width));
      if (r - l < 1) return;
      parts.push(`<div class="dr-span ${cls}" style="left:${l}px;width:${r - l}px">${label ? `<span>${label}</span>` : ""}</div>`);
    };
    const line = (t, cls, label) => {
      const xt = x(t); if (xt === null || xt < 0 || xt > width) return;
      parts.push(`<div class="dr-vline ${cls}" style="left:${xt}px">${label ? `<span>${label}</span>` : ""}</div>`);
    };
    const iv = this.interval;
    const grid = t => Math.round(t / iv) * iv;
    if (this.showHistory) for (const k of this.history.slice(0, 8)) if (k.openTs) line(grid(k.openTs / 1000), "hist", "");
    const c = this.contract;
    if (c?.openTs && c?.closeTs) {
      const o = c.openTs / 1000, cl = c.closeTs / 1000;
      span(grid(o), grid(cl), "active", "");
      if (iv <= 60) {
        span(grid(o - 60), grid(o), "strikeavg", "STRIKE AVG 60s");
        span(grid(cl - 60), grid(cl), "final", "SETTLEMENT AVG 60s");
      }
      line(grid(o), "open", "OPEN");
      line(grid(cl), "close", "CLOSE");
    }
    const g = this.guideRange, last = this.bars.at(-1);
    if (g && last) {
      const x0 = x(last.time), x1 = x(Math.floor(g.closeTs / 1000 / iv) * iv);
      const yHi = this.main.priceToCoordinate(g.hi), yLo = this.main.priceToCoordinate(g.lo);
      if (x0 !== null && yHi !== null && yLo !== null) {
        const l = Math.max(0, x0), r = Math.min(width, x1 ?? width);
        if (r - l > 2) parts.push(`<div class="dr-range" style="left:${l}px;width:${r - l}px;top:${Math.min(yHi, yLo)}px;height:${Math.abs(yLo - yHi)}px"><span>1σ RANGE TO CLOSE</span></div>`);
      }
    }
    ov.innerHTML = parts.join("");
  }

  // ---- flow guides (levels, markers, range-to-close) ------------------------------
  setGuides({ lines = [], markers = [], range = null, closeTs = null }) {
    const key = JSON.stringify(lines);
    if (key !== this._guideKey) {
      this._guideKey = key;
      for (const pl of this._priceLines || []) { try { pl.s.removePriceLine(pl.l); } catch { /* removed */ } }
      this._priceLines = [];
      for (const s of [this.candle, this.line]) {
        for (const g of lines) {
          this._priceLines.push({ s, l: s.createPriceLine({ price: g.price, color: g.color, lineWidth: g.width,
            lineStyle: g.style, axisLabelVisible: g.axis, title: g.title }) });
        }
      }
    }
    const mkey = JSON.stringify(markers);
    if (mkey !== this._markerKey) {
      this._markerKey = mkey;
      const times = new Set(this.bars.map(b => b.time));
      const ok = markers.filter(m => times.has(m.time));
      this.candle.setMarkers(ok); this.line.setMarkers(ok);
    }
    this.guideRange = range && closeTs ? { ...range, closeTs } : null;
    this.drawOverlay();
  }

  // ---- indicators ---------------------------------------------------------------
  setIndicators(set) { this.indicators = new Set(set); this.render(); }

  renderIndicators() {
    const defs = {
      ema9: () => ind.ema(this.bars, 9), ema21: () => ind.ema(this.bars, 21), ema50: () => ind.ema(this.bars, 50),
      vwap: () => (this.hasVolume ? ind.vwap(this.bars, Math.floor((this.contract?.openTs || 0) / 1000)) : []),
    };
    const colors = { ema9: "#5BA8D8", ema21: "#E7E9E8", ema50: "#B08ED8", vwap: PAL.warn };
    for (const [k, fn] of Object.entries(defs)) {
      const on = this.indicators.has(k);
      if (on && !this.indSeries[k]) this.indSeries[k] = this.chart.addLineSeries({ color: colors[k], lineWidth: 1,
        priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false, title: k.toUpperCase() });
      if (this.indSeries[k]) {
        this.indSeries[k].applyOptions({ visible: on });
        this.indSeries[k].setData(on ? fn() : []);
      }
    }
    const bbOn = this.indicators.has("bb");
    if (bbOn && !this.indSeries.bbU) {
      for (const k of ["bbU", "bbM", "bbL"]) this.indSeries[k] = this.chart.addLineSeries({ color: k === "bbM" ? "rgba(197,164,109,.5)" : "rgba(197,164,109,.3)",
        lineWidth: 1, lineStyle: k === "bbM" ? LWC.LineStyle.Dotted : LWC.LineStyle.Solid, priceLineVisible: false,
        lastValueVisible: false, crosshairMarkerVisible: false });
    }
    if (this.indSeries.bbU) {
      const bb = bbOn ? ind.bollinger(this.bars, 20, 2) : { upper: [], middle: [], lower: [] };
      this.indSeries.bbU.setData(bb.upper); this.indSeries.bbM.setData(bb.middle); this.indSeries.bbL.setData(bb.lower);
    }
    this.vol.applyOptions({ visible: this.indicators.has("volume") && this.hasVolume });
  }

  // ---- crosshair / legend -------------------------------------------------------
  onCrosshair(p) {
    let bar = null;
    if (p && p.time !== undefined) bar = this.byTime.get(p.time) || null;
    this.updateLegend(bar || this.bars.at(-1), !!bar);
    this.crosshairListeners.forEach(f => f(p));
  }

  updateLegend(b, hover = false) {
    if (!this.legend) return;
    if (!b) { this.legend.innerHTML = `<span class="dr-legend-src">${this.source}</span> <span class="muted">no observations yet</span>`; return; }
    const f = v => v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const chg = b.close - b.open;
    const cls = chg > 0 ? "up" : chg < 0 ? "down" : "";
    const src = this.source === "BRTI" ? "BRTI · OFFICIAL" : "COINBASE · PROXY";
    this.legend.innerHTML = `<span class="dr-legend-src">${src}</span>`
      + `<span>O <b>${f(b.open)}</b></span><span>H <b>${f(b.high)}</b></span><span>L <b>${f(b.low)}</b></span>`
      + `<span>C <b class="${cls}">${f(b.close)}</b></span>`
      + (b.volume != null ? `<span>V <b>${b.volume.toFixed(4)}</b></span>` : "")
      + (b.partial ? `<span class="warn">PARTIAL BUCKET</span>` : "")
      + (hover ? `<span class="muted">${timeFmt(this.tz, true).format(b.time * 1000)}</span>` : "");
  }

  resetView() { this.chart.priceScale("right").applyOptions({ autoScale: true }); this.focusContract(); }
  autoScale() { this.chart.priceScale("right").applyOptions({ autoScale: true }); }
}

// --------------------------------------------------------------------------------
export class InstrumentPane {
  constructor(el, { tz = TZ.UTC } = {}) {
    this.el = el;
    this.chart = LWC.createChart(el, { ...baseOptions(tz), timeScale: { ...baseOptions(tz).timeScale, visible: false },
      rightPriceScale: { borderColor: PAL.grid, scaleMargins: { top: 0.15, bottom: 0.1 } } });
    this.series = this.chart.addLineSeries({ color: PAL.teal, lineWidth: 1, priceLineVisible: false });
    this.kind = null;
  }
  setTimezone(tz) { this.chart.applyOptions({ localization: baseOptions(tz).localization }); }
  set(kind, bars, anchorTimes) {
    this.kind = kind;
    const data = kind === "rsi" ? ind.rsi(bars, 14) : kind === "atr" ? ind.atr(bars, 14) : kind === "mom" ? ind.momentum(bars, 10) : [];
    const title = { rsi: "RSI 14", atr: "ATR 14 ($)", mom: "MOMENTUM 10 (%)" }[kind] || "";
    this.series.applyOptions({ title, priceFormat: kind === "rsi" ? { type: "price", precision: 1, minMove: 0.1 } : { type: "price", precision: 2, minMove: 0.01 } });
    const times = new Set(data.map(d => d.time));
    const ws = (anchorTimes || []).filter(t => !times.has(t)).map(t => ({ time: t }));
    this.series.setData([...data, ...ws].sort((a, b) => a.time - b.time));
    if (kind === "rsi") {
      this.series.createPriceLine?.({ price: 70, color: "rgba(227,91,98,.4)", lineStyle: LWC.LineStyle.Dotted, axisLabelVisible: false });
      this.series.createPriceLine?.({ price: 30, color: "rgba(36,201,154,.4)", lineStyle: LWC.LineStyle.Dotted, axisLabelVisible: false });
    }
  }
}

// --------------------------------------------------------------------------------
export class ContractChart {
  constructor(el, { tz = TZ.UTC } = {}) {
    this.el = el; this.tz = tz;
    const opts = baseOptions(tz);
    opts.localization.priceFormatter = p => `${p.toFixed(1)}¢`;
    this.chart = LWC.createChart(el, opts);
    const mk = (o) => this.chart.addLineSeries({ priceLineVisible: false, crosshairMarkerVisible: false, lineWidth: 1, ...o });
    this.s = {
      yesMid: mk({ color: PAL.teal, lineWidth: 2, title: "YES MID", lastValueVisible: true, crosshairMarkerVisible: true }),
      yesBid: mk({ color: "rgba(54,214,181,.45)", lineStyle: LWC.LineStyle.Dotted, title: "" , lastValueVisible: false }),
      yesAsk: mk({ color: "rgba(54,214,181,.45)", lineStyle: LWC.LineStyle.Dotted, title: "", lastValueVisible: false }),
      noMid: mk({ color: "rgba(227,91,98,.8)", title: "NO MID", lastValueVisible: true, visible: false }),
      last: mk({ color: PAL.gold, lineType: LWC.LineType.WithSteps, title: "LAST", lastValueVisible: true }),
    };
    this.vol = this.chart.addHistogramSeries({ priceScaleId: "cvol", priceFormat: { type: "volume" }, lastValueVisible: false,
      priceLineVisible: false, color: "rgba(197,164,109,.35)" });
    this.chart.priceScale("cvol").applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
    this.points = []; this.ticker = null; this.flags = { spread: true, no: false, volume: true };
  }
  setTimezone(tz) { this.tz = tz; const o = baseOptions(tz); o.localization.priceFormatter = p => `${p.toFixed(1)}¢`; this.chart.applyOptions({ timeScale: o.timeScale, localization: o.localization }); }

  static norm(points) {
    // One point per second (last wins), dollars → cents, explicit nulls kept out.
    const m = new Map();
    for (const p of points) m.set(Math.floor(p.t / 1000), p);
    return [...m.entries()].sort((a, b) => a[0] - b[0]).map(([time, p]) => ({ time, p }));
  }
  setData(ticker, points) { this.ticker = ticker; this.points = ContractChart.norm(points); this.render(); }
  append(ticker, points) {
    if (ticker !== this.ticker) return;
    const merged = ContractChart.norm([...this.points.map(x => x.p), ...points]);
    const lastT = this.points.at(-1)?.time ?? -1;
    this.points = merged;
    if (merged.some(x => x.time < lastT)) { this.render(); return; }
    for (const x of merged.filter(x => x.time > lastT)) this.updatePoint(x);
  }
  series(key, x) {
    const v = x.p[key];
    return v == null ? { time: x.time } : { time: x.time, value: +v * 100 };
  }
  noMid(x) {
    const b = x.p.noBid, a = x.p.noAsk;
    return b == null || a == null ? { time: x.time } : { time: x.time, value: (+b + +a) * 50 };
  }
  volDelta(i) {
    const cur = this.points[i]?.p.volume, prev = this.points[i - 1]?.p.volume;
    if (cur == null || prev == null) return { time: this.points[i].time };
    return { time: this.points[i].time, value: Math.max(0, +cur - +prev) };
  }
  render() {
    const P = this.points;
    this.s.yesMid.setData(P.map(x => this.series("mid", x)));
    this.s.yesBid.setData(this.flags.spread ? P.map(x => this.series("yesBid", x)) : []);
    this.s.yesAsk.setData(this.flags.spread ? P.map(x => this.series("yesAsk", x)) : []);
    this.s.noMid.applyOptions({ visible: this.flags.no });
    this.s.noMid.setData(this.flags.no ? P.map(x => this.noMid(x)) : []);
    this.s.last.setData(P.map(x => this.series("last", x)));
    this.vol.setData(this.flags.volume ? P.map((_, i) => this.volDelta(i)) : []);
    const r = this.master?.timeScale().getVisibleRange();
    if (r) { try { this.chart.timeScale().setVisibleRange(r); } catch { this.chart.timeScale().fitContent(); } }
    else if (P.length) this.chart.timeScale().fitContent();
  }
  updatePoint(x) {
    const i = this.points.indexOf(x);
    this.s.yesMid.update(this.series("mid", x));
    if (this.flags.spread) { this.s.yesBid.update(this.series("yesBid", x)); this.s.yesAsk.update(this.series("yesAsk", x)); }
    if (this.flags.no) this.s.noMid.update(this.noMid(x));
    this.s.last.update(this.series("last", x));
    if (this.flags.volume && i > 0) this.vol.update(this.volDelta(i));
  }
  setFlags(f) { Object.assign(this.flags, f); this.render(); }
  nearest(time) {
    const P = this.points; let lo = 0, hi = P.length - 1, best = null;
    while (lo <= hi) { const m = (lo + hi) >> 1; if (P[m].time <= time) { best = P[m]; lo = m + 1; } else hi = m - 1; }
    return best;
  }
}

// Keep visible time ranges and crosshairs aligned between charts, without loops.
export function syncCharts(price, contract, pane) {
  let lock = false;
  const follow = (src, targets) => src.timeScale().subscribeVisibleTimeRangeChange(r => {
    if (lock || !r) return; lock = true;
    for (const t of targets) { try { t.timeScale().setVisibleRange(r); } catch { /* no data in range */ } }
    lock = false;
  });
  // The BTC chart is the master clock: it drives the contract chart and the
  // instrument pane. The contract chart never drives the BTC chart (its own
  // fitContent would otherwise pull the active-window view back to "now").
  follow(price.chart, [contract.chart, pane.chart]);
  contract.master = price.chart;
  price.crosshairListeners.push(p => {
    if (!p || p.time === undefined) { contract.chart.clearCrosshairPosition?.(); return; }
    const n = contract.nearest(p.time);
    if (n && n.p.mid != null) contract.chart.setCrosshairPosition?.(+n.p.mid * 100, n.time, contract.s.yesMid);
  });
}
