const C = { up: "#29d1b1", down: "#ef7188", grid: "#96a5b11f", axis: "#8996a3", cyan: "#45d7ed" };
const money = v => Number.isFinite(v) ? "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
export const EMAS = [[9, "#55aeea"], [21, "#e4e7e9"], [50, "#b47be9"]];
// Seeded with the simple average of the first n closes; alpha = 2/(n+1).
export function ema(closes, n) {
  const out = Array(closes.length).fill(null);
  if (closes.length < n) return out;
  let e = closes.slice(0, n).reduce((a, b) => a + b, 0) / n; out[n - 1] = e;
  for (let i = n; i < closes.length; i++) out[i] = e += (closes[i] - e) * 2 / (n + 1);
  return out;
}
export class BlackPearlChart {
  constructor(canvas, { tooltip, antiThrottle }) {
    Object.assign(this, { canvas, tooltip, ctx: canvas.getContext("2d"), data: [], t: {}, demo: false, count: 90, offset: 0, hover: null, drag: null, forecast: true, volume: true, cross: true });
    // Anti-throttle: when the tab is hidden/occluded (e.g. captured by a Discord
    // screen share) requestAnimationFrame can stop, so repaint from the Worker
    // tick instead. The host passes the shared AntiThrottle instance.
    if (antiThrottle) this.unsub = antiThrottle.subscribe(s => { if (s.drive) this.draw(); });
    new ResizeObserver(() => this.draw()).observe(canvas);
    canvas.tabIndex = 0;
    canvas.addEventListener("pointerdown", e => { canvas.setPointerCapture(e.pointerId); this.drag = { x: e.clientX, offset: this.offset }; this.point(e); });
    canvas.addEventListener("pointermove", e => {
      if (this.drag && this.view) { this.offset = this.drag.offset + Math.round((e.clientX - this.drag.x) / this.view.step); }
      this.point(e);
    });
    for (const n of ["pointerup", "pointercancel"]) canvas.addEventListener(n, () => this.drag = null);
    canvas.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") { this.hover = null; this.draw(); } });
    canvas.addEventListener("wheel", e => { e.preventDefault(); this.zoom(e.deltaY < 0 ? .85 : 1.18); }, { passive: false });
    canvas.addEventListener("keydown", e => {
      const a = { ArrowLeft: () => this.pan(5), ArrowRight: () => this.pan(-5), "+": () => this.zoom(.85), "-": () => this.zoom(1.18), Home: () => this.reset() }[e.key];
      if (a) { e.preventDefault(); a(); }
    });
  }
  setData(data, t, demo) {
    if (this.offset > 0 && this.data.length) this.offset += data.filter(c => c.time > this.data.at(-1).time).length;
    Object.assign(this, { data, t, demo }); this.draw();
  }
  clear() { this.data = []; this.t = {}; this.reset(); }
  zoom(k) { this.count = Math.round(Math.max(20, Math.min(300, this.count * k))); this.draw(); }
  pan(n) { this.offset += n; this.draw(); }
  reset() { this.count = 90; this.offset = 0; this.hover = null; this.draw(); }
  set(key, value) { this[key] = value; this.draw(); }
  point(e) {
    const r = this.canvas.getBoundingClientRect(); this.mx = e.clientX - r.left; this.my = e.clientY - r.top;
    if (this.view) { const i = this.view.start + Math.floor((this.mx - 4) / this.view.step); this.hover = i >= this.view.start && i < this.view.end ? i : null; }
    this.draw();
  }
  draw() {
    const { canvas: cv, ctx: g, data, t } = this, w = cv.clientWidth, h = cv.clientHeight, d = window.devicePixelRatio || 1;
    cv.width = w * d; cv.height = h * d; g.setTransform(d, 0, 0, d, 0, 0);
    this.view = null; this.tooltip.hidden = true;
    if (!data.length) { g.fillStyle = C.axis; g.font = "12px monospace"; g.fillText("Loading market data…", 20, 60); return; }
    const count = Math.min(this.count, data.length);
    this.offset = Math.max(0, Math.min(this.offset, data.length - count));
    const end = data.length - this.offset, start = end - count, slice = data.slice(start, end);
    const cone = this.forecast && this.offset === 0 && t.predictionHigh > t.predictionLow && t.predictionLow > 0;
    const PW = w - 84, top = 42, bottom = 18, VH = this.volume ? Math.round(h * .18) : 0, PH = h - top - bottom - VH;
    const step = (PW - 4) / (count + (cone ? Math.max(8, count * .18) : 2)), x = i => 4 + (i - start + .5) * step;
    const levels = [["TARGET", t.target, "#3bd3ae"], ["ENTRY", t.entry, "#e6b95e"], ["SUPPORT", t.support, C.down]].filter(l => l[1] > 0);
    const values = slice.flatMap(c => [c.high, c.low]).concat(levels.map(l => l[1]), cone ? [t.predictionHigh, t.predictionLow] : []);
    let lo = Math.min(...values), hi = Math.max(...values); const pad = (hi - lo) * .07 || hi * .001; lo -= pad; hi += pad;
    const y = v => top + (hi - v) / (hi - lo) * PH;
    this.view = { start, end, step };
    const line = (a, b, c, e, color, dash = []) => { g.strokeStyle = color; g.setLineDash(dash); g.beginPath(); g.moveTo(a, b); g.lineTo(c, e); g.stroke(); g.setLineDash([]); };
    g.font = "10px 'IBM Plex Mono',monospace"; g.lineWidth = 1;
    for (let i = 0; i <= 5; i++) { const v = hi - (hi - lo) * i / 5; line(0, y(v), PW, y(v), C.grid); g.fillStyle = C.axis; g.fillText(money(v), PW + 6, y(v) + 3); }
    const every = Math.ceil(100 / step), daily = data.length > 1 && data[1].time - data[0].time >= 14400000;
    slice.forEach((c, i) => { if ((start + i) % every) return; const X = x(start + i), s = new Date(c.time).toISOString(); line(X, top, X, top + PH + VH, C.grid); g.fillStyle = C.axis; g.fillText(daily ? s.slice(5, 10) : s.slice(11, 16), Math.max(2, X - 15), h - 4); });
    const bw = Math.max(1, step * .66), vmax = Math.max(1e-9, ...slice.map(c => c.volume || 0));
    slice.forEach((c, i) => {
      const X = x(start + i), color = c.close >= c.open ? C.up : C.down;
      line(X, y(c.high), X, y(c.low), color); g.fillStyle = color;
      g.fillRect(X - bw / 2, y(Math.max(c.open, c.close)), bw, Math.max(1, Math.abs(y(c.open) - y(c.close))));
      if (this.volume && c.volume !== null) { const vh = c.volume / vmax * (VH - 12); g.globalAlpha = .7; g.fillRect(X - bw / 2, top + PH + VH - vh, bw, vh); g.globalAlpha = 1; }
    });
    if (this.volume) { line(0, top + PH + 4, PW, top + PH + 4, "#8f713f66"); g.fillStyle = C.axis; g.fillText("VOLUME", 6, top + PH + 15); }
    const closes = data.map(c => c.close);
    g.save(); g.beginPath(); g.rect(0, top, PW, PH); g.clip();
    for (const [n, color] of EMAS) { const v = ema(closes, n); g.strokeStyle = color; g.lineWidth = 1.5; g.beginPath(); let on = false; for (let i = start; i < end; i++) { if (v[i] === null) continue; on ? g.lineTo(x(i), y(v[i])) : g.moveTo(x(i), y(v[i])); on = true; } g.stroke(); }
    g.lineWidth = 1; g.restore();
    if (cone) { // Shape is a visual interpolation from the last close to the supplied bounds.
      const ax = x(end - 1), ay = y(slice.at(-1).close), fx = PW - 3, mx = ax + (fx - ax) * .35;
      g.beginPath(); g.moveTo(ax, ay); g.quadraticCurveTo(mx, y(t.predictionHigh), fx, y(t.predictionHigh)); g.lineTo(fx, y(t.predictionLow)); g.quadraticCurveTo(mx, y(t.predictionLow), ax, ay);
      g.fillStyle = "#45d7ed26"; g.fill(); g.strokeStyle = C.cyan; g.shadowColor = C.cyan; g.shadowBlur = 9; g.stroke(); g.shadowBlur = 0;
      g.fillStyle = C.cyan; g.textAlign = "right"; g.fillText(this.demo ? "DEMO RANGE" : "MODEL RANGE", PW - 4, top - 4); g.textAlign = "left";
    }
    for (const [label, v, color] of levels) { line(0, y(v), PW, y(v), color, [6, 5]); const s = `${label} ${money(v)}`, tw = g.measureText(s).width; g.fillStyle = "#080e16dd"; g.fillRect(6, y(v) - 13, tw + 8, 12); g.fillStyle = color; g.fillText(s, 10, y(v) - 4); }
    const last = data.at(-1), ly = y(last.close);
    if (ly >= top && ly <= top + PH) { const color = last.close >= last.open ? C.up : C.down; line(0, ly, PW, ly, color, [2, 3]); g.fillStyle = color; g.fillRect(PW + 1, ly - 8, 83, 16); g.fillStyle = "#050b12"; g.fillText(money(last.close), PW + 6, ly + 3); }
    if (this.demo) { g.fillStyle = "#e3b95f55"; g.font = `bold ${Math.min(34, w / 15)}px Cinzel,serif`; g.textAlign = "center"; g.fillText("DEMO DATA — NOT LIVE", PW / 2, top + PH / 2); g.textAlign = "left"; }
    if (this.cross && this.hover !== null && this.hover >= start && this.hover < end) {
      const c = data[this.hover], X = x(this.hover);
      line(X, top, X, top + PH + VH, "#e1d0aa88", [3, 4]); if (this.my > top && this.my < top + PH) line(0, this.my, PW, this.my, "#e1d0aa88", [3, 4]);
      const tip = this.tooltip; tip.hidden = false;
      tip.innerHTML = `<b>${new Date(c.time).toISOString().slice(0, 16).replace("T", " ")} UTC</b>${this.demo ? " (DEMO)" : ""}<br>O ${money(c.open)} H ${money(c.high)}<br>L ${money(c.low)} C ${money(c.close)}<br>VOL ${c.volume === null ? "—" : c.volume.toFixed(2)}` + EMAS.map(([n, color]) => `<br><span style="color:${color}">EMA ${n} ${money(ema(closes, n)[this.hover])}</span>`).join("");
      tip.style.left = (this.mx > w / 2 ? 8 : Math.max(8, w - 235)) + "px"; tip.style.top = "42px";
    }
  }
}
