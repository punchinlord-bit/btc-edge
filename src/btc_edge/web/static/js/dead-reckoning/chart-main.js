// ACTIVE KALSHI BTC 15M CONTRACT — chart only (embeddable).
// URL options:  ?tf=15  &source=auto|BRTI|COINBASE  &tz=ET|UTC  &overlay=0|1  &bare=1 (hide toolbar)
//               &api=http://host:8080 (only when this file is hosted elsewhere)  &key=<DASHBOARD_API_KEY>
import { AuthError, TerminalStream, getJSON, setBase, setKey } from "./api.js";
import { PriceChart } from "./charts.js";
import * as F from "./format.js";
import { Guides } from "./guides.js";

const $ = id => document.getElementById(id);
const q = new URLSearchParams(location.search);
if (q.get("api")) setBase(q.get("api"));
if (q.get("key")) setKey(q.get("key"));
if (q.get("bare") === "1") document.body.classList.add("bare");

const S = {
  tf: [5, 15, 30, 60, 300, 900].includes(+q.get("tf")) ? +q.get("tf") : 15,
  source: ["auto", "BRTI", "COINBASE"].includes(q.get("source")) ? q.get("source") : "auto",
  tz: q.get("tz") === "UTC" ? "UTC" : "ET",
  overlay: q.get("overlay") !== "0",
  snap: null, official: null, ticker: null, seqs: {}, lastBar: null, offset: 0, busy: false,
};
const tz = () => F.TZ[S.tz];
const src = () => (S.source === "auto" ? (S.official ? "BRTI" : "COINBASE") : S.source);

const chart = new PriceChart($("priceChart"), $("priceOverlay"), $("legend"), { tz: tz() });
const guides = new Guides(chart, { flowEl: $("flowBar"), toastEl: $("cautions"), entryBtn: $("entryBtn"),
  levelsBtn: $("levelsBtn"), alertsBtn: $("alertsBtn") });
const updateGuides = () => S.snap && guides.update({ contract: S.snap.contract, book: S.snap.book,
  distance: S.snap.distance, nowMs: Date.now() + S.offset });

async function loadCandles() {
  if (S.busy) return; S.busy = true;
  try {
    const s = src();
    const m = await getJSON("/api/dead-reckoning/candles", { source: s, interval: S.tf });
    S.seqs = { [s]: m.seq };
    chart.setData({ candles: m.candles, gaps: m.gaps, interval: m.interval, source: m.source, hasVolume: m.hasVolume });
    S.lastBar = m.candles.at(-1)?.time;
    if (S.overlay && s !== "COINBASE") {
      const o = await getJSON("/api/dead-reckoning/candles", { source: "COINBASE", interval: S.tf });
      S.seqs.COINBASE = o.seq; chart.setOverlay(o.candles);
    } else chart.setOverlay([]);
    chart.setOverlayVisible(S.overlay);
    chart.focusContract();
    updateGuides();
    stream.subscribe({ source: s, interval: S.tf, overlay: S.overlay, seqs: S.seqs });
  } catch (e) { err(e); } finally { S.busy = false; }
}

function onSnap(snap) {
  S.snap = snap; S.offset = snap.serverTime - Date.now();
  const was = S.official; S.official = !!snap.official?.available;
  if (snap.contract?.ticker !== S.ticker) { S.ticker = snap.contract?.ticker; chart.setContract(snap.contract, []); chart.focusContract(); }
  else chart.setContract(snap.contract, []);
  if (S.source === "auto" && was !== null && was !== S.official) loadCandles();
  render();
  updateGuides();
}

function render() {
  const s = S.snap; if (!s) return;
  const c = s.contract, d = s.distance, off = s.official;
  $("tk").textContent = c?.ticker || "NO ACTIVE KXBTC15M CONTRACT";
  $("strike").textContent = c?.strike ? F.usd(c.strike) : "—";
  const ref = off?.available && off.spot ? off.spot.value : s.coinbase?.last?.value;
  $("ref").textContent = ref ? F.usd(ref) : "—";
  $("refLbl").textContent = off?.available ? "BRTI" : "COINBASE · PROXY";
  $("dist").textContent = d ? F.usd(d.value, 2, true) : "—";
  $("distBox").dataset.side = d ? (d.side.startsWith("ABOVE") ? "above" : d.side.startsWith("BELOW") ? "below" : "at") : "";
  $("distLbl").textContent = d ? `${d.side}${d.basis === "PROXY" ? " · PROXY" : ""}` : "DISTANCE";
  const states = Object.values(s.feeds).map(f => f.state);
  const badge = $("badge");
  badge.textContent = s.mode === "DEMO" ? "DEMO · NOT LIVE" : states.every(x => x === "LIVE") ? "LIVE" : "DEGRADED";
  badge.dataset.state = s.mode === "DEMO" ? "demo" : states.every(x => x === "LIVE") ? "live" : "degraded";
  $("warn").hidden = !!off?.available;
  tick();
}

function tick() {
  const c = S.snap?.contract, el = $("cd");
  if (!c) { el.textContent = "--:--"; return; }
  const left = c.closeTs - (Date.now() + S.offset);
  if (left > 0 && c.phase === "OPEN") {
    el.textContent = F.countdown(left);
    el.dataset.u = left < 15e3 ? "red" : left < 60e3 ? "amber" : left < 180e3 ? "bright" : "";
  } else { el.textContent = left <= 0 && c.phase === "OPEN" ? "CLOSED" : c.phase; el.dataset.u = "closed"; }
}

const stream = new TerminalStream({
  onState: st => { if (st === "unauthorized") askKey(); },
  onMessage: m => {
    if (m.type === "snapshot") onSnap(m.data);
    else if (m.type === "candles" && m.interval === S.tf) {
      if (m.source === src()) { chart.upsertBars(m.candles); S.lastBar = chart.bars.at(-1)?.time; updateGuides(); }
      else if (m.source === "COINBASE" && S.overlay) chart.upsertBars(m.candles, true);
    }
  },
});

let polling = false;
async function poll() {
  if (stream.open || polling) return; polling = true;
  try {
    onSnap(await getJSON("/api/dead-reckoning/snapshot"));
    const d = await getJSON("/api/dead-reckoning/candles", { source: src(), interval: S.tf, since: S.lastBar ? S.lastBar - S.tf : undefined });
    if (d.candles.length) { chart.upsertBars(d.candles); S.lastBar = chart.bars.at(-1)?.time; }
  } catch (e) { err(e); } finally { polling = false; }
}

function err(e) { if (e instanceof AuthError) askKey(); else console.warn("[dead-reckoning chart]", e.message || e); }
function askKey() {
  const k = prompt("Black Pearl dashboard access key (DASHBOARD_API_KEY):");
  if (k) { setKey(k.trim()); stream.close(); stream.connect(); boot(); }
}

// toolbar
const seg = (id, val, set) => {
  const el = $(id);
  const sync = () => el.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.v === String(val()))));
  el.addEventListener("click", e => { const b = e.target.closest("button"); if (b) { set(b.dataset.v); sync(); } });
  sync();
};
seg("tfSeg", () => S.tf, v => { S.tf = +v; loadCandles(); });
seg("srcSeg", () => S.source, v => { S.source = v; loadCandles(); });
$("resetBtn").onclick = () => chart.resetView();
$("fsBtn").onclick = () => (document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen?.());

async function boot() {
  try { onSnap(await getJSON("/api/dead-reckoning/snapshot")); await loadCandles(); } catch (e) { err(e); }
}
setInterval(tick, 250);
setInterval(poll, 1000);
setInterval(() => chart.flush(), 1000);
stream.connect();
boot();
