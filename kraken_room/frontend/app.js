/* Kraken frontend — native WHEP WebRTC player + WebSocket chat + prediction voting. */

const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) { tg.ready(); tg.expand(); }

const initData = (tg && tg.initData) || "";

const $ = (id) => document.getElementById(id);
const video = $("video");
const waitingOverlay = $("waiting-overlay");
const unmuteBtn = $("unmute-btn");
const streamStatus = $("stream-status");
const chatLog = $("chat-log");
const chatForm = $("chat-form");
const chatInput = $("chat-input");
const viewerCount = $("viewer-count");
const predActive = $("prediction-active");
const predEmpty = $("prediction-empty");
const predTitle = $("prediction-title");
const predStatus = $("prediction-status");
const meterUp = $("meter-up");
const meterDown = $("meter-down");
const countUp = $("count-up");
const countDown = $("count-down");
const voteUp = $("vote-up");
const voteDown = $("vote-down");
const hostControls = $("host-controls");
const hostLock = $("host-lock");
const hostSettleUp = $("host-settle-up");
const hostSettleDown = $("host-settle-down");
const hostCustom = $("host-custom");
const fullscreenBtn = $("fullscreen-btn");

let isAdmin = false;
let currentPrediction = null;
let myVote = null;
let socket = null;
let chatSentAt = 0;

/* ------------------------------------------------------------------ */
/* WebRTC WHEP player                                                   */
/* ------------------------------------------------------------------ */
function setStatus(live) {
  streamStatus.textContent = live ? "LIVE" : "OFFLINE";
  streamStatus.className = "pill " + (live ? "live" : "offline");
}
function showWaiting() { waitingOverlay.style.display = "flex"; }
function hideWaiting() { waitingOverlay.style.display = "none"; }

async function startStream() {
  const cfg = await fetch("/api/config").then((r) => r.json());
  if (!cfg.whep_url) throw new Error("no whep url");

  const pc = new RTCPeerConnection({ iceServers: [] });
  pc.addTransceiver("video", { direction: "recvonly" });
  pc.addTransceiver("audio", { direction: "recvonly" });
  pc.ontrack = (e) => {
    video.srcObject = e.streams[0];
    setStatus(true);
    hideWaiting();
    unmuteBtn.style.display = "block";
  };
  pc.onconnectionstatechange = () => {
    if (pc.connectionState === "failed" || pc.connectionState === "disconnected") {
      setStatus(false);
      showWaiting();
    }
  };

  const offer = await pc.createOffer();
  await pc.setLocalDescription(offer);
  const resp = await fetch(cfg.whep_url, {
    method: "POST",
    headers: { "Content-Type": "application/sdp" },
    body: offer.sdp,
  });
  if (resp.status !== 201) throw new Error("whep " + resp.status);
  const answerSdp = await resp.text();
  await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });
}

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

async function connectWithRetry() {
  let backoff = 3000;
  // eslint-disable-next-line no-constant-condition
  while (true) {
    try {
      await startStream();
      break;
    } catch (e) {
      setStatus(false);
      showWaiting();
      await sleep(backoff);
      backoff = Math.min(backoff * 1.5, 10000);
    }
  }
}

unmuteBtn.addEventListener("click", () => {
  video.muted = false;
  video.play().catch(() => {});
  unmuteBtn.style.display = "none";
});

fullscreenBtn.addEventListener("click", () => {
  const el = document.documentElement;
  if (!document.fullscreenElement) el.requestFullscreen().catch(() => {});
  else document.exitFullscreen().catch(() => {});
});

/* ------------------------------------------------------------------ */
/* WebSocket chat + prediction                                          */
/* ------------------------------------------------------------------ */
function wsUrl() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}/ws/room?init_data=${encodeURIComponent(initData)}`;
}

function connectSocket() {
  socket = new WebSocket(wsUrl());
  socket.onmessage = (e) => handleMessage(JSON.parse(e.data));
  socket.onclose = () => { setTimeout(connectSocket, 2000); };
}

function handleMessage(msg) {
  switch (msg.type) {
    case "init_state":
      isAdmin = !!msg.is_admin;
      renderMessages(msg.messages);
      if (msg.prediction) setPrediction(msg.prediction);
      updateViewer(msg.viewer_count);
      if (isAdmin) hostControls.hidden = false;
      break;
    case "chat_message":
      appendMessage(msg);
      break;
    case "message_deleted": {
      const el = document.querySelector(`[data-id="${msg.id}"]`);
      if (el) el.remove();
      break;
    }
    case "prediction_update":
      setPrediction(msg.prediction);
      break;
    case "prediction_settled":
      if (currentPrediction && currentPrediction.id === msg.prediction_id) {
        setPrediction({ ...currentPrediction, status: "SETTLED", winning_side: msg.winning_side });
      }
      break;
    case "viewer_count":
      updateViewer(msg.viewers);
      break;
    case "ping":
      if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "pong" }));
      break;
  }
}

function updateViewer(n) { viewerCount.textContent = `${n} 👁`; }

function renderMessages(messages) {
  chatLog.innerHTML = "";
  (messages || []).forEach(appendMessage);
}

function appendMessage(m) {
  const div = document.createElement("div");
  div.className = "msg" + (m.is_admin ? " admin-msg" : "");
  div.dataset.id = m.id;
  const who = document.createElement("span");
  who.className = "who" + (m.is_admin ? " admin" : "");
  who.textContent = (m.is_admin ? "👑 " : "") + (m.username || m.user_id) + ":";
  const body = document.createElement("span");
  body.className = "body";
  body.textContent = m.body;
  div.appendChild(who);
  div.appendChild(body);
  if (isAdmin) {
    const del = document.createElement("button");
    del.className = "del";
    del.textContent = "✕";
    del.onclick = () => send({ type: "admin_delete_msg", message_id: m.id });
    div.appendChild(del);
  }
  chatLog.appendChild(div);
  chatLog.scrollTop = chatLog.scrollHeight;
}

function send(obj) {
  if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(obj));
}

chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const body = chatInput.value.trim();
  if (!body) return;
  const now = Date.now();
  if (now - chatSentAt < 1500) return; // client mirror of the 1.5s rate limit
  chatSentAt = now;
  send({ type: "chat", body });
  chatInput.value = "";
});

function setPrediction(p) {
  currentPrediction = p;
  myVote = p.my_vote || null;
  predEmpty.hidden = true;
  predActive.hidden = false;
  predTitle.textContent = `${p.asset} — ${p.title}`;
  const total = (p.up_count || 0) + (p.down_count || 0);
  const upPct = total ? Math.round((p.up_count / total) * 100) : 0;
  const downPct = total ? 100 - upPct : 0;
  meterUp.style.width = upPct + "%";
  meterDown.style.width = downPct + "%";
  countUp.textContent = `UP ${p.up_count} (${upPct}%)`;
  countDown.textContent = `DOWN ${p.down_count} (${downPct}%)`;
  voteUp.className = "vote-btn up" + (myVote === "UP" ? " selected" : "");
  voteDown.className = "vote-btn down" + (myVote === "DOWN" ? " selected" : "");
  if (p.status === "OPEN") predStatus.textContent = "OPEN";
  else if (p.status === "LOCKED") predStatus.textContent = "LOCKED";
  else predStatus.textContent = "SETTLED " + (p.winning_side || "");
}

voteUp.addEventListener("click", () => {
  if (!currentPrediction || currentPrediction.status !== "OPEN") return;
  send({ type: "vote", prediction_id: currentPrediction.id, side: "UP" });
});
voteDown.addEventListener("click", () => {
  if (!currentPrediction || currentPrediction.status !== "OPEN") return;
  send({ type: "vote", prediction_id: currentPrediction.id, side: "DOWN" });
});

/* Host controls */
document.querySelectorAll("#host-quick button[data-pred]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const asset = btn.dataset.pred.split(" ")[0];
    send({ type: "admin_create_prediction", title: "Next Candle", asset });
  });
});
hostCustom.addEventListener("click", () => {
  const title = prompt("Prediction title", "BTC 15m Next Candle");
  if (title) send({ type: "admin_create_prediction", title, asset: "BTC" });
});
hostLock.addEventListener("click", () => {
  if (currentPrediction) send({ type: "admin_lock_prediction", prediction_id: currentPrediction.id });
});
hostSettleUp.addEventListener("click", () => {
  if (currentPrediction) send({ type: "admin_settle_prediction", prediction_id: currentPrediction.id, winning_side: "UP" });
});
hostSettleDown.addEventListener("click", () => {
  if (currentPrediction) send({ type: "admin_settle_prediction", prediction_id: currentPrediction.id, winning_side: "DOWN" });
});

/* Boot */
connectSocket();
connectWithRetry();

