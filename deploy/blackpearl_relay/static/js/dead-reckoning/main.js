// THE BLACK PEARL — DEAD RECKONING TERMINAL (read-only). Wires data → charts → panels.
import { AuthError, TerminalStream, getJSON, getKey, setKey } from "./api.js";
import { ContractChart, InstrumentPane, PriceChart, syncCharts } from "./charts.js";
import * as F from "./format.js";
import { Guides } from "./guides.js";

const $ = id => document.getElementById(id);
const PREF_KEY = "deadReckoningPrefs.v1";
const DEFAULT_PREFS = { tf: 15, source: "auto", mode: "candles", overlay: true, indicators: [], pane: null, tz: "ET",
  history: true, spread: true, no: false, cvol: true, leadlag: false };

function loadPrefs() {
  try { return { ...DEFAULT_PREFS, ...JSON.parse(localStorage.getItem(PREF_KEY) || "{}") }; } catch { return { ...DEFAULT_PREFS }; }
}
function savePrefs() { try { localStorage.setItem(PREF_KEY, JSON.stringify(S.prefs)); } catch { /* ignore */ } }

const S = {
  prefs: loadPrefs(),
  snap: null,
  serverOffset: 0,           // server clock − browser clock (ms), from snapshot.serverTime
  activeTicker: null,
  viewing: null,             // historical contract being inspected (null = live)
  ledger: [],
  seqs: {},
  lastBarTime: {},
  transport: "CONNECTING",
  officialAvailable: null,
  contractPoints: [],
  loadingCandles: false,
};
const tz = () => F.TZ[S.prefs.tz] || F.TZ.UTC;
const effSource = () => (S.prefs.source === "auto" ? (S.officialAvailable ? "BRTI" : "COINBASE") : S.prefs.source);
const nowServer = () => Date.now() + S.serverOffset;

// ----------------------------------------------------------------------------- charts
const price = new PriceChart($("priceChart"), $("priceOverlay"), $("legend"), { tz: tz() });
const pane = new InstrumentPane($("instrPane"), { tz: tz() });
const cchart = new ContractChart($("contractChart"), { tz: tz() });
syncCharts(price, cchart, pane);
const guides = new Guides(price, { flowEl: $("flowBar"), toastEl: $("cautions"), entryBtn: $("entryBtn"),
  levelsBtn: $("levelsBtn"), alertsBtn: $("alertsBtn") });
function updateGuides() {
  const s = S.snap; if (!s) return;
  const c = viewContract();
  guides.update({ contract: c, book: S.viewing ? null : s.book, distance: S.viewing ? null : s.distance,
    nowMs: nowServer(), quotes: S.contractPoints });
}

// ----------------------------------------------------------------------------- data
async function loadCandles() {
  if (S.loadingCandles) return;
  S.loadingCandles = true;
  try {
    const src = effSource();
    const main = await getJSON("/api/dead-reckoning/candles", { source: src, interval: S.prefs.tf });
    S.seqs = { [src]: main.seq };
    price.setData({ candles: main.candles, gaps: main.gaps, interval: main.interval, source: main.source, hasVolume: main.hasVolume });
    S.lastBarTime[src] = main.candles.at(-1)?.time;
    if (S.prefs.overlay && src !== "COINBASE") {
      const ov = await getJSON("/api/dead-reckoning/candles", { source: "COINBASE", interval: S.prefs.tf });
      S.seqs.COINBASE = ov.seq;
      S.lastBarTime.COINBASE = ov.candles.at(-1)?.time;
      price.setOverlay(ov.candles);
    } else price.setOverlay([]);
    price.setOverlayVisible(S.prefs.overlay);
    updatePane();
    renderSourceNotes(main);
    updateGuides();
    subscribe();
  } catch (e) { handleErr(e); } finally { S.loadingCandles = false; }
}

async function loadContractPrices(ticker) {
  if (!ticker) return;
  try {
    const d = await getJSON("/api/dead-reckoning/contract-prices", { ticker });
    S.contractPoints = d.points;
    cchart.setData(ticker, d.points);
    $("contractNote").textContent = d.points.length
      ? `${ticker} · ${d.points.length} quotes recorded by this server (Kalshi REST, receipt time)`
      : `${ticker} · no quotes recorded for this contract on this server`;
    subscribe();
  } catch (e) { handleErr(e); }
}

async function loadLedger() {
  try { S.ledger = (await getJSON("/api/dead-reckoning/ledger")).contracts; renderLedger(); price.setContract(viewContract(), S.ledger); }
  catch (e) { handleErr(e); }
}

function subscribe() {
  const ticker = S.viewing?.ticker || S.activeTicker;
  stream.subscribe({ source: effSource(), interval: S.prefs.tf, overlay: S.prefs.overlay, ticker,
    seqs: S.seqs, quotesAfter: S.contractPoints.at(-1)?.t });
}

const stream = new TerminalStream({
  onState: st => {
    S.transport = st === "open" ? "WEBSOCKET" : st === "unauthorized" ? "UNAUTHORIZED" : "POLLING";
    if (st === "unauthorized") askKey();
    renderStatus();
  },
  onMessage: msg => {
    if (msg.type === "snapshot") onSnapshot(msg.data);
    else if (msg.type === "candles") {
      if (msg.interval !== S.prefs.tf) return;
      if (msg.source === effSource()) { price.upsertBars(msg.candles); S.lastBarTime[msg.source] = price.bars.at(-1)?.time; updatePane(); updateGuides(); }
      else if (msg.source === "COINBASE" && S.prefs.overlay) price.upsertBars(msg.candles, true);
    } else if (msg.type === "quotes") {
      S.contractPoints.push(...msg.points);
      if (S.contractPoints.length > 4000) S.contractPoints.splice(0, S.contractPoints.length - 4000);
      cchart.append(msg.ticker, msg.points);
      renderActivity();
    }
  },
});

// Fallback polling when the stream is down (REST, same auth).
let pollBusy = false;
async function poll() {
  if (stream.open || pollBusy) return;
  pollBusy = true;
  try {
    onSnapshot(await getJSON("/api/dead-reckoning/snapshot"));
    const src = effSource();
    const since = S.lastBarTime[src] ? S.lastBarTime[src] - S.prefs.tf : undefined;
    const d = await getJSON("/api/dead-reckoning/candles", { source: src, interval: S.prefs.tf, since });
    if (d.candles.length) { price.upsertBars(d.candles); S.lastBarTime[src] = price.bars.at(-1)?.time; }
    const t = S.viewing?.ticker || S.activeTicker;
    if (t && !S.viewing) {
      const q = await getJSON("/api/dead-reckoning/contract-prices", { ticker: t });
      const lastT = S.contractPoints.at(-1)?.t ?? 0;
      const fresh = q.points.filter(p => p.t > lastT);
      if (fresh.length) { S.contractPoints.push(...fresh); cchart.append(t, fresh); renderActivity(); }
    }
  } catch (e) { handleErr(e); } finally { pollBusy = false; }
}

function handleErr(e) {
  if (e instanceof AuthError) { askKey(); return; }
  console.warn("[dead-reckoning]", e.message || e);
}

// ----------------------------------------------------------------------------- snapshot
function viewContract() { return S.viewing || S.snap?.contract || null; }

function onSnapshot(snap) {
  S.snap = snap;
  S.serverOffset = snap.serverTime - Date.now();
  const wasOfficial = S.officialAvailable;
  S.officialAvailable = !!snap.official?.available;
  const ticker = snap.contract?.ticker || null;
  if (ticker !== S.activeTicker) {
    const prev = S.activeTicker;
    S.activeTicker = ticker;
    if (!S.viewing) { S.contractPoints = []; loadContractPrices(ticker); }
    if (prev) loadLedger(); // previous contract preserved in the log; next one takes the chart
  }
  if (!S.viewing) price.setContract(snap.contract, S.ledger);
  if (S.prefs.source === "auto" && wasOfficial !== null && wasOfficial !== S.officialAvailable) loadCandles();
  renderAll();
}

// ----------------------------------------------------------------------------- render
function renderAll() {
  updateGuides();
  renderHeader(); renderBanner(); renderRibbon(); renderCompass(); renderComparison(); renderStatus(); renderActivity();
}

function renderHeader() {
  const s = S.snap; const b = $("modeBadge");
  if (!s) return;
  const states = Object.values(s.feeds).map(f => f.state);
  let label = "LIVE", cls = "live";
  if (s.mode === "DEMO") { label = "DEMO · NOT LIVE"; cls = "demo"; }
  else if (states.some(x => x !== "LIVE")) {
    label = states.every(x => x === "UNAVAILABLE" || x === "STALE") ? "NO LIVE DATA" : "DEGRADED"; cls = "degraded";
  }
  b.textContent = label; b.className = `dr-badge ${cls}`;
  $("demoBanner").hidden = s.mode !== "DEMO";
}

function renderBanner() {
  const s = S.snap, el = $("benchBanner");
  if (!s) return;
  if (s.official?.available) { el.hidden = true; return; }
  el.hidden = false;
  el.innerHTML = `<b>OFFICIAL BENCHMARK UNAVAILABLE</b><span>${F.escapeHtml(s.official?.unavailableReason || `CF Benchmarks BRTI feed is ${s.official?.state || "not connected"}.`)}</span>`
    + `<span>Coinbase BTC-USD is shown as a separately labelled <b>PROXY</b>. It is not the Kalshi settlement value.</span>`;
}

function setText(id, v) { const el = $(id); if (el && el.textContent !== v) el.textContent = v; }

function renderRibbon() {
  const s = S.snap; if (!s) return;
  const c = viewContract();
  const off = s.official;
  if (off?.available && off.spot) {
    setText("refLabel", "REFERENCE PRICE · BRTI");
    setText("refValue", F.usd(off.spot.value));
    setText("refSub", `CF Benchmarks · ${F.clock(off.spot.eventTs, tz())} · age ${F.ms(off.spot.ageMs)}${off.state !== "LIVE" ? ` · ${off.state}` : ""}`);
    $("refCell").dataset.state = off.state.toLowerCase();
  } else if (s.coinbase?.last) {
    setText("refLabel", "PROXY PRICE · COINBASE");
    setText("refValue", F.usd(s.coinbase.last.value));
    setText("refSub", "NOT THE OFFICIAL SETTLEMENT REFERENCE");
    $("refCell").dataset.state = "proxy";
  } else { setText("refLabel", "REFERENCE PRICE"); setText("refValue", "—"); setText("refSub", "awaiting observations"); }

  setText("strikeValue", c?.strike ? F.usd(c.strike) : c ? "PENDING" : "—");
  setText("strikeSub", c ? `${c.ticker}${S.viewing ? " · HISTORICAL" : ""}` : "no active KXBTC15M contract");

  const d = S.viewing ? histDistance(c) : s.distance;
  const dc = $("distCell");
  if (d) {
    setText("distLabel", d.label || "DISTANCE");
    setText("distValue", F.usd(d.value, 2, true));
    const extra = d.finalMinuteAvgDistance != null ? ` · final-min avg ${F.usd(d.finalMinuteAvgDistance, 2, true)}`
      : d.avg60Distance != null ? ` · 60s avg ${F.usd(d.avg60Distance, 2, true)}` : "";
    setText("distSub", `${d.side}${d.basis === "PROXY" ? " · PROXY" : ""}${extra}`);
    dc.dataset.side = d.side.startsWith("ABOVE") ? "above" : d.side.startsWith("BELOW") ? "below" : "at";
  } else { setText("distLabel", "DISTANCE"); setText("distValue", "—"); setText("distSub", "needs strike + reference"); dc.dataset.side = ""; }

  const a = off?.finalMinuteAvg && !S.viewing ? off.finalMinuteAvg : off?.avg60;
  setText("avgLabel", off?.finalMinuteAvg && !S.viewing ? "SETTLEMENT AVG · RUNNING" : "BRTI 60s AVG");
  setText("avgValue", a ? F.usd(a.value) : "—");
  setText("avgSub", off?.finalMinuteAvg && !S.viewing ? `${off.finalMinuteAvg.windowSize}/60 ticks · final minute`
    : a ? `trailing 60s · ${a.windowSize ?? "?"} ticks` : off?.available ? "—" : "official benchmark unavailable");
  tickCountdown();
}

function histDistance(c) {
  if (!c?.strike || !c.expirationValue) return null;
  const v = (+c.expirationValue - +c.strike).toFixed(2);
  return { label: "EXPIRATION − STRIKE", value: v, side: +v > 0 ? "ABOVE STRIKE" : +v < 0 ? "BELOW STRIKE" : "AT STRIKE", basis: "OFFICIAL" };
}

function tickCountdown() {
  const c = viewContract(); const el = $("cdValue"), cell = $("cdCell");
  if (!c) { setText("cdValue", "--:--"); setText("cdSub", "—"); return; }
  const left = c.closeTs - nowServer();
  let phase = c.phase;
  if (left <= 0 && phase === "OPEN") phase = "CLOSED";
  if (left > 0 && phase === "OPEN") {
    setText("cdLabel", "TIME UNTIL CLOSE");
    el.textContent = F.countdown(left);
    cell.dataset.urgency = left < 15_000 ? "red" : left < 60_000 ? "amber" : left < 180_000 ? "bright" : "normal";
    setText("cdSub", `closes ${F.clock(c.closeTs, tz(), false)} ${F.tzAbbrev(c.closeTs, tz())} · official close time`);
  } else {
    setText("cdLabel", "CONTRACT STATUS");
    el.textContent = phase === "UPCOMING" ? F.countdown(c.openTs - nowServer()) : phase;
    cell.dataset.urgency = "closed";
    const out = c.officialOutcome ? ` · OFFICIAL RESULT ${c.officialOutcome}` : "";
    setText("cdSub", (phase === "UPCOMING" ? "until open" : `closed ${F.clock(c.closeTs, tz(), false)}`) + out);
  }
  setText("chartTicker", c.ticker);
  const chip = $("phaseChip"); chip.textContent = S.viewing ? `HISTORICAL · ${c.phase}` : phase;
  chip.dataset.phase = phase.split(" ")[0].toLowerCase();
}

// Compass dial geometry: 0–100¢ mapped onto a 270° arc.
const ARC0 = -135, ARC1 = 135;
const ang = cents => ARC0 + (ARC1 - ARC0) * Math.max(0, Math.min(100, cents)) / 100;
function polar(a, r) { const t = (a - 90) * Math.PI / 180; return [100 + r * Math.cos(t), 100 + r * Math.sin(t)]; }
function marker(id, cents, r1, r2) {
  const el = $(id); if (!el) return;
  if (cents == null || !Number.isFinite(cents)) { el.setAttribute("opacity", "0"); return; }
  const [x1, y1] = polar(ang(cents), r1), [x2, y2] = polar(ang(cents), r2);
  el.setAttribute("x1", x1); el.setAttribute("y1", y1); el.setAttribute("x2", x2); el.setAttribute("y2", y2);
  el.setAttribute("opacity", "1");
}

function renderCompass() {
  const s = S.snap; if (!s) return;
  const c = viewContract(); const live = !S.viewing;
  const mid = c?.mid != null ? +c.mid * 100 : null;
  marker("dialMid", mid, 58, 86); marker("dialBid", c?.yesBid != null ? +c.yesBid * 100 : null, 74, 86);
  marker("dialAsk", c?.yesAsk != null ? +c.yesAsk * 100 : null, 74, 86);
  marker("dialLast", c?.lastPrice != null ? +c.lastPrice * 100 : null, 88, 96);
  setText("dialValue", mid != null ? `${mid.toFixed(1)}¢` : "—");
  setText("dialCaption", live ? "YES MID · CONTRACT-IMPLIED" : "FINAL QUOTE · HISTORICAL");
  setText("qYesBid", F.cents(c?.yesBid)); setText("qYesAsk", F.cents(c?.yesAsk));
  setText("qNoBid", F.cents(c?.noBid)); setText("qNoAsk", F.cents(c?.noAsk));
  setText("qLast", F.cents(c?.lastPrice)); setText("qSpread", F.cents(c?.spread));
  setText("qYesBidSz", c?.yesBidSize != null ? `× ${F.qty(c.yesBidSize)}` : "");
  setText("qYesAskSz", c?.yesAskSize != null ? `× ${F.qty(c.yesAskSize)}` : "");
  setText("qVol", F.qty(c?.volume)); setText("qOi", F.qty(c?.openInterest));
  const book = live ? s.book : null;
  const rows = [];
  const bids = book?.yesBids || [], asks = book?.yesAsksImplied || [];
  for (let i = 0; i < 6; i++) {
    const b = bids[i], a = asks[i];
    rows.push(`<tr><td class="sz">${b ? F.qty(b[1]) : ""}</td><td class="bid">${b ? F.cents(b[0]) : ""}</td>`
      + `<td class="ask">${a ? F.cents(a[0]) : ""}</td><td class="sz">${a ? F.qty(a[1]) : ""}</td></tr>`);
  }
  $("bookBody").innerHTML = book ? rows.join("") : `<tr><td colspan="4" class="muted">${live ? "order book not yet received" : "live book not available for past contracts"}</td></tr>`;
  const imb = book?.imbalance5 != null ? +book.imbalance5 : null;
  const fill = $("imbFill");
  if (imb != null) {
    fill.style.left = imb >= 0 ? "50%" : `${50 + imb * 50}%`;
    fill.style.width = `${Math.abs(imb) * 50}%`;
    fill.dataset.side = imb >= 0 ? "yes" : "no";
    setText("imbText", `${imb >= 0 ? "+" : ""}${(imb * 100).toFixed(1)}% · YES depth ${F.qty(book.yesDepth5)} / NO depth ${F.qty(book.noDepth5)} (top 5)`);
  } else { fill.style.width = "0"; setText("imbText", "—"); }
  const d = live ? s.distance : histDistance(c);
  setText("cDist", d ? `${F.usd(d.value, 2, true)} · ${d.side}${d.basis === "PROXY" ? " (PROXY)" : ""}` : "—");
  setText("rulesText", s.settlementRule || "");
}

function renderActivity() {
  const P = S.contractPoints; const now = nowServer();
  if (!P.length) { setText("qActivity", "—"); return; }
  const recent = P.filter(p => p.t >= now - 60_000 && p.volume != null);
  const prior = [...P].reverse().find(p => p.t < now - 60_000 && p.volume != null);
  const base = prior ?? recent[0];
  const last = recent.at(-1);
  setText("qActivity", base && last ? `${F.qty(Math.max(0, +last.volume - +base.volume))} contracts / 60s` : "—");
}

function renderComparison() {
  const s = S.snap; if (!s) return;
  const cmp = s.comparison, off = s.official, cb = s.coinbase;
  setText("cmpOfficial", off?.spot ? F.usd(off.spot.value) : "UNAVAILABLE");
  setText("cmpOfficialTs", off?.spot ? `event ${F.clock(off.spot.eventTs, tz())} · recv ${F.clock(off.spot.receiptTs, tz())}` : off?.state || "—");
  setText("cmpCb", cb?.last ? F.usd(cb.last.value) : "—");
  setText("cmpCbTs", cb?.last ? `event ${F.clock(cb.last.eventTs, tz())} · recv ${F.clock(cb.last.receiptTs, tz())}` : "—");
  setText("cmpCbBook", cb?.bid ? `${F.usd(cb.bid)} / ${F.usd(cb.ask)} · spread ${F.usd(cb.spread)}` : "—");
  setText("cmpDiff", cmp?.absDiff != null ? F.usd(cmp.absDiff, 2, true) : "—");
  setText("cmpPct", cmp?.pctDiff != null ? F.pct(cmp.pctDiff, 4) : "—");
  setText("cmpSkew", cmp?.eventTimeSkewMs != null ? `event-time skew ${F.ms(cmp.eventTimeSkewMs)}` : "");
  setText("cmpAgeOff", off?.spot ? F.ms(off.spot.ageMs) : "—");
  setText("cmpAgeCb", cb?.last ? F.ms(cb.last.ageMs) : "—");
  setText("cmpVol", cb?.volume60s != null ? `${(+cb.volume60s).toFixed(4)} BTC / 60s` : "—");
}

function stateClass(st) { return (st || "unavailable").toLowerCase(); }
function renderStatus() {
  const s = S.snap;
  const chips = [];
  if (s) {
    for (const f of Object.values(s.feeds)) {
      chips.push(`<div class="dr-chip" data-state="${stateClass(f.state)}" title="${F.escapeHtml(f.lastError || f.unavailableReason || "")}">`
        + `<i></i><span>${F.escapeHtml(f.label)}</span><b>${f.state}</b><em>${f.ageMs != null ? F.ms(f.ageMs) : "—"}</em></div>`);
    }
    const ck = s.clock?.kalshi;
    chips.push(`<div class="dr-chip plain"><span>SERVER CLOCK vs KALSHI</span><b>${ck ? `${ck.offsetMs >= 0 ? "+" : ""}${F.ms(ck.offsetMs)}` : "—"}</b><em>±1 s (HTTP Date)</em></div>`);
    chips.push(`<div class="dr-chip plain"><span>MARKET</span><b>${s.contract ? s.contract.phase : "NO ACTIVE CONTRACT"}</b></div>`);
    chips.push(`<div class="dr-chip plain"><span>LAST UPDATE</span><b>${F.clock(s.serverTime, tz())}</b></div>`);
  }
  chips.push(`<div class="dr-chip plain" data-state="${S.transport === "WEBSOCKET" ? "live" : "delayed"}"><span>TRANSPORT</span><b>${S.transport}</b></div>`);
  $("statusStrip").innerHTML = chips.join("");
}

function renderLedger() {
  const rows = S.ledger.map(r => {
    const out = r.officialOutcome;
    const cls = out === "YES" ? "yes" : out === "NO" ? "no" : "pending";
    const sel = S.viewing?.ticker === r.ticker ? " selected" : "";
    return `<tr class="${sel}" data-ticker="${F.escapeHtml(r.ticker)}" tabindex="0">`
      + `<td>${F.dateTime(r.openTs, tz())}</td><td>${F.clock(r.closeTs, tz(), false)}</td>`
      + `<td class="num">${r.strike ? F.usd(r.strike) : "—"}</td>`
      + `<td class="num">${r.expirationValue ? F.usd(r.expirationValue) : "—"}</td>`
      + `<td class="num ${r.differenceFromStrike > 0 ? "up" : r.differenceFromStrike < 0 ? "down" : ""}">${r.differenceFromStrike != null ? F.usd(r.differenceFromStrike, 2, true) : "—"}</td>`
      + `<td><span class="dr-outcome ${cls}">${out || "—"}</span></td>`
      + `<td class="tick">${F.escapeHtml(r.ticker)}</td><td>${F.escapeHtml(r.phase)}</td></tr>`;
  });
  $("ledgerBody").innerHTML = rows.join("") || `<tr><td colspan="8" class="muted">No closed KXBTC15M contracts loaded yet.</td></tr>`;
}

function renderSourceNotes(main) {
  const src = main.source;
  setText("srcNote", src === "BRTI"
    ? "Candles: CF Benchmarks BRTI ticks (no volume — volume indicators use Coinbase only)"
    : "Candles: COINBASE BTC-USD trades — PROXY, not the official settlement reference");
  document.querySelectorAll("[data-needs-volume]").forEach(b => { b.disabled = !main.hasVolume; b.title = main.hasVolume ? "" : "Requires real trade volume — switch source to COINBASE"; });
}

// ----------------------------------------------------------------------------- lead / lag
async function loadLeadLag() {
  if (!S.prefs.leadlag) return;
  try {
    const [ev, rc] = await Promise.all([getJSON("/api/dead-reckoning/lead-lag", { basis: "event" }),
      getJSON("/api/dead-reckoning/lead-lag", { basis: "receipt" })]);
    const fmt = r => {
      const head = r.verdict === "MEASURED" ? `${r.leader} LEADS BY ${r.leadSeconds}s` : r.verdict;
      const rows = (r.byLag || []).map(x => `<tr><td>${x.lag}s</td><td>${x.coinbaseLeads.r != null ? x.coinbaseLeads.r.toFixed(3) : "—"}</td><td>${x.brtiLeads.r != null ? x.brtiLeads.r.toFixed(3) : "—"}</td></tr>`).join("");
      return `<div class="ll-head" data-verdict="${r.verdict.split(" ")[0].toLowerCase()}">${head}</div>`
        + `<div class="ll-meta">n=${r.samples} · lag-0 r=${r.lag0Correlation != null ? r.lag0Correlation.toFixed(3) : "—"}`
        + `${r.peakCi95 ? ` · peak 95% CI [${r.peakCi95[0].toFixed(3)}, ${r.peakCi95[1].toFixed(3)}]` : ""}`
        + ` · coverage ${r.coverage != null ? (r.coverage * 100).toFixed(0) + "%" : "—"} · window ${Math.round(r.windowS / 60)}m</div>`
        + (r.reason ? `<div class="ll-reason">${F.escapeHtml(r.reason)}</div>` : "")
        + `<table class="ll-table"><thead><tr><th>LAG</th><th>r · CB→BRTI</th><th>r · BRTI→CB</th></tr></thead><tbody>${rows}</tbody></table>`;
    };
    $("llEvent").innerHTML = fmt(ev); $("llReceipt").innerHTML = fmt(rc);
  } catch (e) { handleErr(e); }
}

// ----------------------------------------------------------------------------- controls
function updatePane() {
  const k = S.prefs.pane;
  $("paneWrap").hidden = !k;
  if (k) pane.set(k, price.bars, price.bars.map(b => b.time));
}

function bindSeg(id, key, onChange, cast = v => v) {
  const seg = $(id);
  const sync = () => seg.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(String(S.prefs[key]) === b.dataset.v)));
  seg.addEventListener("click", e => {
    const b = e.target.closest("button"); if (!b || b.disabled) return;
    S.prefs[key] = cast(b.dataset.v); savePrefs(); sync(); onChange();
  });
  sync();
}

bindSeg("tfSeg", "tf", () => loadCandles(), Number);
bindSeg("srcSeg", "source", () => loadCandles());
bindSeg("modeSeg", "mode", () => price.setMode(S.prefs.mode));
bindSeg("tzSeg", "tz", () => { const z = tz(); price.setTimezone(z); pane.setTimezone(z); cchart.setTimezone(z); renderAll(); renderLedger(); });

function bindToggle(id, key, onChange) {
  const b = $(id);
  const sync = () => b.setAttribute("aria-pressed", String(!!S.prefs[key]));
  b.addEventListener("click", () => { S.prefs[key] = !S.prefs[key]; savePrefs(); sync(); onChange(); });
  sync();
}
bindToggle("overlayBtn", "overlay", () => loadCandles());
bindToggle("historyBtn", "history", () => { price.showHistory = S.prefs.history; price.renderContractGeometry(); price.drawOverlay(); });
bindToggle("cSpreadBtn", "spread", () => cchart.setFlags({ spread: S.prefs.spread }));
bindToggle("cNoBtn", "no", () => cchart.setFlags({ no: S.prefs.no }));
bindToggle("cVolBtn", "cvol", () => cchart.setFlags({ volume: S.prefs.cvol }));
bindToggle("llBtn", "leadlag", () => { $("llBody").hidden = !S.prefs.leadlag; loadLeadLag(); });

document.querySelectorAll("#indMenu input[type=checkbox]").forEach(cb => {
  cb.checked = S.prefs.indicators.includes(cb.value);
  cb.addEventListener("change", () => {
    const set = new Set(S.prefs.indicators); cb.checked ? set.add(cb.value) : set.delete(cb.value);
    S.prefs.indicators = [...set]; savePrefs(); price.setIndicators(set);
  });
});
document.querySelectorAll("#indMenu input[type=radio]").forEach(r => {
  r.checked = (S.prefs.pane || "") === r.value;
  r.addEventListener("change", () => { S.prefs.pane = r.value || null; savePrefs(); updatePane(); });
});
$("resetBtn").addEventListener("click", () => price.resetView());
$("autoBtn").addEventListener("click", () => price.autoScale());
$("fsBtn").addEventListener("click", () => {
  const el = $("chartPanel");
  if (document.fullscreenElement) document.exitFullscreen?.(); else el.requestFullscreen?.().catch(() => el.classList.toggle("pseudo-fs"));
});
$("compassToggle").addEventListener("click", () => {
  const c = $("compass"); const open = c.classList.toggle("open");
  $("compassToggle").setAttribute("aria-expanded", String(open));
});

function selectHistorical(ticker) {
  const r = S.ledger.find(x => x.ticker === ticker);
  if (!r) return;
  S.viewing = r;
  price.setContract(r, S.ledger);
  price.focusRange(Math.floor(r.openTs / 1000) - 300, Math.floor(r.closeTs / 1000) + 120);
  S.contractPoints = [];
  loadContractPrices(ticker);
  $("liveReturn").hidden = false;
  setText("liveReturnText", `VIEWING ${ticker} — OFFICIAL OUTCOME ${r.officialOutcome || "PENDING"}`);
  renderLedger(); renderAll();
}
$("ledgerBody").addEventListener("click", e => { const tr = e.target.closest("tr[data-ticker]"); if (tr) selectHistorical(tr.dataset.ticker); });
$("ledgerBody").addEventListener("keydown", e => { if (e.key === "Enter") { const tr = e.target.closest("tr[data-ticker]"); if (tr) selectHistorical(tr.dataset.ticker); } });
$("liveReturnBtn").addEventListener("click", () => {
  S.viewing = null; $("liveReturn").hidden = true;
  price.setContract(S.snap?.contract, S.ledger); price.focusContract();
  S.contractPoints = []; loadContractPrices(S.activeTicker); renderLedger(); renderAll();
});

// ----------------------------------------------------------------------------- API key
function askKey() {
  const dlg = $("keyDialog");
  if (dlg.open) return;
  try { dlg.showModal(); } catch { dlg.setAttribute("open", ""); }
}
$("keyForm").addEventListener("submit", e => {
  e.preventDefault();
  setKey($("keyInput").value.trim());
  $("keyDialog").close?.();
  $("keyInput").value = "";
  stream.close(); stream.connect(); boot();
});

// ----------------------------------------------------------------------------- clocks / loops
function tickClocks() {
  const now = nowServer();
  setText("clkUtc", F.clock(now, F.TZ.UTC));
  setText("clkEt", F.clock(now, F.TZ.ET));
  setText("etLabel", F.tzAbbrev(now, F.TZ.ET));
  if (S.snap) tickCountdown();
}

async function boot() {
  try {
    onSnapshot(await getJSON("/api/dead-reckoning/snapshot"));
    await loadCandles();
    await loadLedger();
    if (S.activeTicker) await loadContractPrices(S.activeTicker);
    price.showHistory = S.prefs.history;
    price.setMode(S.prefs.mode);
    price.setIndicators(S.prefs.indicators);
    price.focusContract();
    $("llBody").hidden = !S.prefs.leadlag;
    loadLeadLag();
  } catch (e) { handleErr(e); }
}

setInterval(tickClocks, 250);
setInterval(poll, 1000);
setInterval(() => price.flush(), 1000);
setInterval(loadLedger, 30_000);
setInterval(loadLeadLag, 10_000);
setInterval(() => { if (!stream.open) renderStatus(); }, 2000);
tickClocks();
if (!getKey()) { /* dashboards with no DASHBOARD_API_KEY need none; the first 401 will prompt */ }
stream.connect();
boot();
