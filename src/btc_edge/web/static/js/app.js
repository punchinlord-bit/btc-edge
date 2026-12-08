import { DataAdapter } from "./dataAdapter.js";
import { BlackPearlChart, EMAS, ema } from "./blackPearlChart.js";

const $ = id => document.getElementById(id);
const set = (id, v) => $(id).textContent = v;
const money = v => Number.isFinite(v) ? "$" + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "N/A";
const compact = v => Number.isFinite(v) ? Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 2 }).format(v) : "N/A";
const pct = (v, d = 2) => Number.isFinite(v) ? `${v.toFixed(d)}%` : "N/A";
const feed = (id, good, label) => { const el = $(id), i = document.createElement("i"); i.className = "feed-dot"; i.style.background = good ? "#37d6b1" : "#d6a957"; el.replaceChildren(i, label); };

const adapter = new DataAdapter({ pollMs: 5000 });
const chart = new BlackPearlChart($("priceChart"), { tooltip: $("chartTooltip") });
let state = null;

function render(s) {
  state = s;
  const { candles, summary, telemetry: t, mode, ok } = s, demo = mode === "demo", live = mode === "live";
  const all = live && ok.summary && ok.telemetry && t.rocketConnected && t.kalshiConnected;
  const label = demo ? "DEMO" : live ? "LIVE" : "STALE";
  document.body.classList.toggle("not-live", !live);
  set("liveLabel", label); set("spotMode", "● " + label); set("spotName", `${s.symbol} SPOT`);
  const price = summary.price ?? candles.at(-1).close;
  set("spotPrice", money(price));
  const first = candles.at(-21) ?? candles[0];
  const recent = (candles.at(-1).close / first.close - 1) * 100;
  const change = summary.change24h ?? recent;
  set("spotDelta", `${change >= 0 ? "▲ +" : "▼ "}${change.toFixed(2)}% ${summary.change24h === null ? "recent candles" : "24h"}${summary.price === null ? " · last close" : ""}`);
  $("spotDelta").className = "metric-foot " + (change >= 0 ? "positive" : "negative");
  set("high24", money(summary.high24h)); set("low24", money(summary.low24h)); set("volume24", compact(summary.volume24h));
  for (const id of ["highFoot", "lowFoot"]) set(id, demo ? "Demo value" : ok.summary ? "From summary feed" : "Not supplied");
  const sent = Number.isFinite(t.sentiment) ? Math.max(0, Math.min(100, t.sentiment)) : null;
  $("sentimentFill").style.width = (sent ?? 0) + "%";
  set("sentimentValue", sent === null ? "N/A" : `${Math.round(sent)} / 100`);
  set("sentimentLabel", sent === null ? "UNAVAILABLE" : sent >= 60 ? "BULLISH" : sent <= 40 ? "BEARISH" : "NEUTRAL");
  set("sentimentFoot", demo ? "Demo value" : sent === null ? "No engine sentiment" : "Engine telemetry");
  $("systemLight").classList.toggle("offline", !all);
  set("signalStatus", all ? "ALL SYSTEMS ONLINE" : demo ? "DEMO MODE" : live ? "PARTIAL" : "FEED STALE");
  set("signalFoot", all ? "All feeds reporting" : demo ? "No backend candles" : "Check feed status");
  set("connectionHeadline", all ? "ALL FEEDS CONNECTED" : demo ? "DEMO DATA — NOT LIVE" : live ? "CANDLES LIVE · SOME FEEDS MISSING" : "STALE — LAST KNOWN DATA");
  set("candleFeedState", demo ? "● DEMO DATA" : live ? "● LIVE CANDLES" : "● STALE CANDLES");
  $("candleFeedState").style.color = live ? "#5dd7b8" : "#e3b95f";
  set("latencyValue", Number.isFinite(t.latency) ? `PING ${Math.round(t.latency)}ms` : "PING —");
  set("blockNumber", t.blockNumber ?? "—");
  set("chartTitle", `${s.symbol} / USD — ${s.timeframe.toUpperCase()} CANDLESTICKS`);
  set("chartStatus", `${candles.length} candles · ${label} · scroll to zoom, drag to pan · times in UTC`);
  set("chartLastUpdated", s.updatedAt ? `LAST UPDATE ${new Date(s.updatedAt).toISOString().slice(11, 19)} UTC` : "NO LIVE UPDATE");
  const closes = candles.map(c => c.close);
  set("emaValues", EMAS.map(([n]) => `${n}: ${money(ema(closes, n).at(-1))}`).join(" · "));
  chart.setData(candles, t, demo);
  const moves = candles.slice(-21).map((c, i, a) => i ? c.close / a[i - 1].close - 1 : null).slice(1);
  const rms = moves.length ? Math.sqrt(moves.reduce((a, m) => a + m * m, 0) / moves.length) * 100 : null;
  set("insightTrend", t.trend ?? (recent >= 0 ? "UP (calc)" : "DOWN (calc)"));
  set("insightMomentum", Number.isFinite(t.momentum) ? pct(t.momentum, 3) : pct(recent, 3) + " (calc)");
  set("insightVolatility", Number.isFinite(t.volatility) ? pct(t.volatility) : pct(rms) + " (calc)");
  set("insightLiquidity", t.liquidity ?? "N/A");
  set("levelResistance", money(t.resistance)); set("levelStrike", money(t.strike)); set("levelSupport", money(t.support)); set("levelEntry", money(t.entry));
  set("rangeHigh", money(t.predictionHigh)); set("rangeLow", money(t.predictionLow));
  set("rangeProbability", pct(t.probabilityUp, 1)); set("rangeHorizon", t.horizon ?? "N/A");
  const conf = Number.isFinite(t.confidence) && t.confidence >= 0 && t.confidence <= 100 ? t.confidence : null;
  const verdict = t.verdict ?? "AWAITING MODEL";
  const sigStale = t.stale === true;
  const confText = sigStale || conf === null ? "—%" : `${Math.round(conf)}%`;
  set("gaugePercent", confText);
  $("gaugeArc").style.strokeDasharray = `${sigStale || conf === null ? 0 : conf} 100`;
  $("gaugeArc").style.stroke = verdict === "DOWN" ? "#f0788c" : verdict === "UP" ? "#38d4b1" : "#8b93a0";
  set("signalVerdict", sigStale ? "STALE — HOLD" : verdict);
  set("signalDetail", demo ? "Sample value, not a signal"
    : sigStale ? "Engine feed stale — no live edge"
    : conf === null ? "No model probability"
    : `${t.confidenceBasis || "bounded evidence"} · ${Math.round(conf)}%`);
  feed("feedSpot", live && ok.summary, demo ? "DEMO" : ok.summary ? label : "MISSING");
  feed("feedKalshi", live && t.kalshiConnected, demo ? "DEMO" : t.kalshiConnected ? "CONNECTED" : "NOT REPORTED");
  feed("feedRocket", live && t.rocketConnected, demo ? "DEMO" : t.rocketConnected ? "CONNECTED" : "NOT REPORTED");
  set("footerMode", demo ? "DEMO MODE" : live ? "LIVE CANDLES" : "STALE DATA");
}
function reload(tf) {
  chart.clear(); state = null; set("liveLabel", "CONNECTING"); document.body.classList.add("not-live");
  for (const id of ["spotPrice", "high24", "low24", "volume24", "levelResistance", "levelStrike", "levelSupport", "levelEntry", "rangeHigh", "rangeLow"]) set(id, "—");
  adapter.setMarket($("symbolSelect").value, tf);
}
$("symbolSelect").addEventListener("change", () => reload(adapter.timeframe));
document.querySelectorAll(".tf-btn").forEach(btn => btn.addEventListener("click", () => {
  document.querySelectorAll(".tf-btn").forEach(b => b.classList.toggle("active", b === btn));
  reload(btn.dataset.timeframe);
}));
$("resetZoom").onclick = () => chart.reset();
$("zoomIn").onclick = () => chart.zoom(.8);
$("zoomOut").onclick = () => chart.zoom(1.25);
for (const [id, key] of [["toggleForecast", "forecast"], ["toggleVolume", "volume"], ["toggleCross", "cross"]]) $(id).onclick = e => {
  const on = e.currentTarget.classList.toggle("active"); e.currentTarget.setAttribute("aria-pressed", on); chart.set(key, on);
};
if (!document.fullscreenEnabled) $("fullscreen").remove();
else $("fullscreen").onclick = () => document.fullscreenElement ? document.exitFullscreen() : document.querySelector(".chart-panel").requestFullscreen();
adapter.addEventListener("update", e => render(e.detail));
setInterval(() => {
  set("utcClock", new Date().toISOString().slice(11, 19) + " UTC");
  set("feedAge", state?.updatedAt ? `${Math.round((Date.now() - state.updatedAt) / 1000)}s` : "N/A");
}, 1000);
document.body.classList.add("not-live");

// Shark/overall personality control now lives in its own dedicated view.
adapter.start();
