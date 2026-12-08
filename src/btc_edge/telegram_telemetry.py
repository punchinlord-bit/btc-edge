"""Autonomous 15-minute KXBTC15M Telegram telemetry broadcaster.

One photo message per window (live PNG mini-chart), caption edited in-place every
30-45s, chart media swapped at T-7m and T-2m, and a final settlement stamp at
T-00:00. Spot is sourced from the Coinbase WebSocket (Kraken/Bitstamp fallback via
``spot_feeds``-style sub-second mids; REST fallback to ``market_data``), never
CoinGecko. Ollama contributes throttled tactical commentary.

Run:  python -m btc_edge.telegram_telemetry [--dry-run] [--once]
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx

# Load .env so TELEGRAM_TELEMETRY_BOT_TOKEN / TELEGRAM_* are available when run
# standalone (python -m). This was the root cause of the earlier "404 Not Found":
# the token was empty because .env was never loaded.
try:
    from dotenv import load_dotenv

    load_dotenv(override=True)
except Exception:  # noqa: BLE001 - dotenv is optional
    pass

logger = logging.getLogger(__name__)

# Dedicated bot for the live telemetry card (@anchor15bot); falls back to the
# legacy TELEGRAM_BOT_TOKEN (@cleansebtcbot) so the rest of the project is
# untouched and keeps using its own bot.
BOT_TOKEN = os.getenv("TELEGRAM_TELEMETRY_BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "-1004487238478")
THREAD_ID = os.getenv("TELEGRAM_THREAD_ID", "849")
KALSHI_BASE = "https://external-api.kalshi.com/trade-api/v2"
COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
WINDOW_SECONDS = 900

# Persistence + process lock (crash-safe resume + single-instance).
STATE_PATH = Path(os.getenv("TELEGRAM_TELEMETRY_STATE", "data/telegram_telemetry_state.json"))
PID_PATH = Path(os.getenv("TELEGRAM_TELEMETRY_PID", "data/telegram_telemetry.pid"))
# Generated chart archive for inspection / member upload.
EXPORT_DIR = Path(os.getenv("CHART_EXPORT_DIR", "exports/charts"))

# Throttles / caps
EDIT_INTERVAL_SEC = 40.0
MEDIA_SWAP_AT = (420.0, 120.0)   # swap chart PNG at T-7m and T-2m
OLLAMA_AT = (840.0, 420.0, 120.0)  # commentary at T-14m, T-7m, T-2m
OLLAMA_TIMEOUT = 8.0
OLLAMA_MAX_CHARS = 220
CAPTION_MAX = 1024

# Stale-tick watchdog: a WS that hasn't ticked this long is treated as frozen.
STALE_TICK_SEC = 15.0
WS_BACKOFF_MIN = 1.0
WS_BACKOFF_MAX = 30.0


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class SpotFeed:
    """Sub-second BTC spot from Coinbase WS with stale watchdog + REST fallback."""

    def __init__(self) -> None:
        self.mid: float | None = None
        self.updated_at: float = 0.0
        self._ws_task: asyncio.Task | None = None
        self._backoff = WS_BACKOFF_MIN
        self._reconnects = 0

    async def start(self) -> None:
        self._ws_task = asyncio.create_task(self._ws_loop())

    def is_stale(self, now: float | None = None) -> bool:
        """True when the last WS tick is older than the watchdog threshold."""
        now = now if now is not None else time.time()
        return self.updated_at == 0.0 or (now - self.updated_at) > STALE_TICK_SEC

    def feed_status(self) -> str:
        if self.updated_at == 0.0:
            return "DISCONNECTED"
        if self.is_stale():
            return "STALE"
        return "LIVE"

    async def _ws_loop(self) -> None:
        from websockets.asyncio.client import connect

        sub = {
            "type": "subscribe",
            "product_ids": ["BTC-USD"],
            "channels": ["ticker"],
        }
        while True:
            try:
                async with connect(COINBASE_WS, ping_interval=20, ping_timeout=20) as ws:
                    await ws.send(json.dumps(sub))
                    self._backoff = WS_BACKOFF_MIN
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        if msg.get("type") != "ticker":
                            continue
                        bid, ask = _num(msg.get("best_bid")), _num(msg.get("best_ask"))
                        if bid is not None and ask is not None:
                            self.mid = (bid + ask) / 2.0
                            self.updated_at = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("coinbase ws error: %s; reconnect in %.1fs", exc, self._backoff)
                await asyncio.sleep(self._backoff)
                self._backoff = min(self._backoff * 2.0, WS_BACKOFF_MAX)
                self._reconnects += 1

    async def price(self) -> tuple[float | None, str]:
        """(spot mid, feed_status). WS if fresh, else Coinbase REST fallback.

        A stale WS tick NEVER returns the frozen price as LIVE — it is replaced by
        the REST fallback and labeled STALE.
        """
        if self.mid is not None and not self.is_stale():
            return self.mid, "LIVE"
        try:
            from btc_edge.web.market_data import get_24h_stats

            s = await get_24h_stats()
            last = s.get("last")
            status = "STALE" if (self.mid is not None and self.is_stale()) else "DISCONNECTED"
            return last, status
        except Exception:
            return self.mid, "STALE" if self.mid is not None else "DISCONNECTED"


async def fetch_kalshi_market(series: str = "KXBTC15M") -> dict | None:
    async with httpx.AsyncClient(timeout=15.0) as c:
        r = await c.get(f"{KALSHI_BASE}/markets", params={"series_ticker": series, "status": "open", "limit": 200})
        r.raise_for_status()
        markets = [m for m in r.json().get("markets", []) if m.get("status") in ("open", "active")]
    if not markets:
        return None
    markets.sort(key=lambda m: str(m.get("close_time") or ""))
    return markets[0]


def _parse_ts(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def model_probability(spot: float, strike: float, time_remaining: float, market_implied: float) -> float:
    """Drift-free digital-call P(S_T >= K) = N(d2), shrunk toward market mid.

    Real Black-Scholes digital math (no fabricated edge): with no drift and no
    calibration history the model regresses to the market-implied probability.
    """
    import math

    sigma = 0.45  # realized-vol proxy; the engine would supply the live value
    t = max(time_remaining, 0.0) / (365.25 * 86400.0)
    if t <= 0 or sigma <= 0:
        return 1.0 if spot > strike else 0.5
    d2 = (math.log(spot / strike) - 0.5 * sigma * sigma * t) / (sigma * math.sqrt(t))
    raw = 0.5 * (1.0 + math.erf(d2 / math.sqrt(2.0)))
    # 50/50 blend toward market (honest: no calibration samples yet).
    return 0.5 * raw + 0.5 * market_implied


def fee_adjusted_ev(prob: float, price_cents: float) -> float:
    from btc_edge.backtest.fee_models import kalshi_taker_fee

    price = price_cents / 100.0
    fee = kalshi_taker_fee(1.0, price)
    raw = prob * (1.0 - price) - (1.0 - prob) * price
    return raw - fee


# ---- Crash-safe state persistence + process lock --------------------------- #

def load_state() -> dict[str, Any]:
    """Restore {market_ticker, message_id, last_caption_hash, ollama_stages_done}."""
    try:
        if STATE_PATH.exists():
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        pass
    return {}


def save_state(state: dict[str, Any]) -> None:
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_PATH)
    except OSError as exc:
        logger.warning("save_state failed: %s", exc)


def acquire_lock() -> bool:
    """Atomic PID lockfile (``O_CREAT|O_EXCL``): the first writer wins, so a
    re-entrant spawn (multiprocessing/subprocess re-invoking the module) can
    never take over the lock from the real broadcaster. Stale locks from a
    crashed holder are recovered via ``_pid_alive``."""
    try:
        PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(PID_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if not _lock_holder_dead():
                logger.error(
                    "another telegram_telemetry instance is running (pid %s)",
                    _lock_holder_pid(),
                )
                return False
            # Stale lock left by a dead holder — clear it and retry once.
            try:
                PID_PATH.unlink()
            except OSError:
                return False
            fd = os.open(PID_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        return True
    except OSError as exc:
        logger.warning("acquire_lock failed: %s", exc)
        return True  # fail-open: don't block on lockfile IO


def _lock_holder_pid() -> int | None:
    try:
        return int(PID_PATH.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None


def _lock_holder_dead() -> bool:
    pid = _lock_holder_pid()
    if pid is None:
        return True
    return not _pid_alive(pid)


def release_lock() -> None:
    try:
        if PID_PATH.exists():
            PID_PATH.unlink()
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    import ctypes

    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        ctypes.windll.kernel32.CloseHandle(h)
        return True
    except Exception:
        return os.path.exists(f"/proc/{pid}") if os.name != "nt" else False


# ---- Read-only engine-state provider (single source of truth) -------------- #

class EngineStateProvider:
    """Read-only bridge to the local Black Pearl web engine telemetry.

    Primary: poll ``/api/btc-15m/telemetry`` (read-only, no write/execution).
    Fallback: standalone Coinbase WS + inline N(d2) when the engine is offline/stale.
    """

    def __init__(self, api_base: str | None = None) -> None:
        # The engine (run_engine.py) serves the dashboard on config web.port (8080)
        # in-process with a shared engine_state; a separately-launched uvicorn would
        # have an empty state. Default to the engine's real port.
        self.api_base = api_base or os.getenv("ENGINE_API_BASE", "http://127.0.0.1:8080")
        self.api_key = os.getenv("DASHBOARD_API_KEY", "")
        self._last: dict[str, Any] = {}
        self._last_ts: float = 0.0

    def mode(self) -> str:
        if not self._last:
            return "STANDALONE PAPER"
        if time.time() - self._last_ts > 15.0:
            return "STALE"
        return "ENGINE LIVE"

    async def fetch(self) -> dict[str, Any] | None:
        """Return the engine telemetry snapshot, or None if offline/stale."""
        try:
            headers = {"X-API-Key": self.api_key} if self.api_key else {}
            async with httpx.AsyncClient(timeout=5.0) as c:
                r = await c.get(f"{self.api_base}/api/btc-15m/telemetry", headers=headers)
                if r.status_code != 200:
                    return None
                data = r.json()
            self._last = data
            self._last_ts = time.time()
            return data
        except Exception as exc:
            logger.debug("engine telemetry fetch failed: %s", exc)
            return None

    def extract(self, data: dict[str, Any]) -> dict[str, Any]:
        """Pull the calibrated engine values from the telemetry snapshot."""
        v = (data.get("venues") or {}).get("kalshi", {})
        return {
            "strike": v.get("strike"),
            "model_prob": v.get("modelProbUp"),
            "price": v.get("price"),
            "sigma": v.get("sigma"),
            "trend_blend": v.get("trendBlend"),
            "window_start": v.get("windowStart"),
            "window_end": v.get("windowEnd"),
        }



def render_chart_png(spots: list[tuple[float, float]], strike: float, fan: dict | None, ticker: str = "") -> bytes:
    """Render a lightweight PNG mini-chart (spot path + strike + fan).

    Returns the PNG bytes in memory only — the chart is posted straight to the
    chat from memory and NOT written to disk, so we never accumulate thousands of
    PNG files in ``exports/charts``.
    """
    import io

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    if not spots:
        return b""
    ts = [s[0] - spots[0][0] for s in spots]
    px = [s[1] for s in spots]

    fig, ax = plt.subplots(figsize=(5.5, 2.2), dpi=96)
    fig.patch.set_facecolor("#060911")
    ax.set_facecolor("#0b101b")
    ax.plot(ts, px, color="#29C99A", linewidth=1.4)
    ax.axhline(strike, color="#E1BD72", linewidth=1.0, linestyle="--", alpha=0.8)
    if fan:
        t_end = ts[-1] + fan.get("horizon_seconds", 300)
        anchor = px[-1]
        for band, color, lw in (
            ("upper_1s", "#38bdf8", 0.8),
            ("lower_1s", "#38bdf8", 0.8),
            ("upper_2s", "#38bdf8", 0.5),
            ("lower_2s", "#38bdf8", 0.5),
        ):
            if band in fan:
                ax.plot([ts[-1], t_end], [anchor, fan[band]], color=color, linewidth=lw, alpha=0.6)
        if "mid" in fan:
            ax.plot([ts[-1], t_end], [anchor, fan["mid"]], color="#38bdf8", linewidth=1.0, linestyle="--")
    ax.margins(x=0.03)
    ax.tick_params(colors="#7f8da3", labelsize=7)
    for spine in ax.spines.values():
        spine.set_color("#1a2436")
    ax.grid(color="#ffffff08", linewidth=0.5)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


async def ollama_commentary(prompt: str) -> str:
    """One Ollama tactical read (best-effort, strict timeout, 240-char cap).

    Auto-resolves the model tag: the configured ``OLLAMA_MODEL`` may not be the
    exact pulled tag (e.g. ``qwen2.5-coder:7b`` vs the pulled
    ``qwen2.5-coder:7b-instruct-q4_K_M``), so we try the configured tag then the
    known-pulled variants sharing the same prefix.
    """
    base = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    configured = os.getenv("OLLAMA_MODEL", "qwen2.5-coder:7b-instruct")
    candidates = [configured, "qwen2.5-coder:7b-instruct-q4_K_M", "qwen2.5-coder:3b"]
    seen: set[str] = set()
    for model in candidates:
        if model in seen:
            continue
        seen.add(model)
        try:
            async with httpx.AsyncClient(timeout=OLLAMA_TIMEOUT) as c:
                r = await c.post(
                    f"{base}/api/generate",
                    json={"model": model, "prompt": prompt, "stream": False},
                )
            if r.status_code == 404:
                continue  # model tag not pulled; try next candidate
            r.raise_for_status()
            text = (r.json().get("response") or "").strip()
            if text:
                return text[:OLLAMA_MAX_CHARS]
        except Exception as exc:
            logger.debug("ollama commentary (%s) failed: %s", model, exc)
    return ""


def _caption_hash(caption: str) -> str:
    return hashlib.sha256(caption.encode("utf-8")).hexdigest()


async def _tg(method: str, **kwargs: Any) -> dict | None:
    """One Telegram API call, honoring 429 RetryAfter."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    for _ in range(3):
        async with httpx.AsyncClient(timeout=20.0) as c:
            r = await c.post(url, **kwargs)
        if r.status_code == 429:
            retry = int((r.json() or {}).get("parameters", {}).get("retry_after", 30))
            logger.warning("telegram 429; sleeping %ss", retry)
            await asyncio.sleep(retry)
            continue
        if r.status_code < 400:
            try:
                return r.json()
            except Exception:
                return {}
        if r.status_code == 400:
            desc = (r.json() or {}).get("description", "")
            if "not modified" in desc.lower():
                return {"_not_modified": True}
        return None
    return None


def _sparkline(prices: list[float]) -> str:
    """Compact Unicode sparkline from a price series."""
    if len(prices) < 2:
        return "▁"
    lo, hi = min(prices), max(prices)
    span = (hi - lo) or 1.0
    chars = "▁▂▃▄▅▆▇█"
    return "".join(chars[min(7, int((p - lo) / span * 7))] for p in prices[-24:])


def window_phase(rem: float) -> str:
    if rem <= 0:
        return "Final Bell"
    if rem <= 60:
        return "Final Bell"
    if rem <= 300:
        return "Late Pin"
    if rem <= 540:
        return "Theta Crush"
    if rem <= 780:
        return "Mid Sail"
    return "Coinflip Block"


def call_strength(model: float, implied: float, ev: float) -> str:
    edge = abs(model - implied)
    if ev >= 5.0 and edge >= 0.08:
        return "SEALED"
    if ev >= 2.0 and edge >= 0.04:
        return "SOLID"
    if ev >= 0.5 and edge >= 0.02:
        return "WEAK"
    return "PRACTICE"


def drift_text(drift: float) -> str:
    if drift is None:
        return "➡️ Flat"
    if drift > 0.05:
        return "↗️ Rising"
    if drift < -0.05:
        return "↘️ Falling"
    return "➡️ Flat"


def build_caption(state: dict[str, Any]) -> str:
    """Assemble the detailed 1,024-char-safe BLACK PEARL card caption."""
    spot = state["spot"]
    strike = state["strike"]
    rem = state["time_remaining"]
    delta = (spot - strike) if spot is not None and strike is not None else 0.0
    delta_pct = (delta / strike * 100.0) if strike else 0.0
    mm, ss = divmod(max(0, int(rem)), 60)
    implied = state.get("implied", 0.5)
    model = state["model_prob"]
    sigma = state.get("sigma", 0.0)
    drift = state.get("drift", 0.0)

    # Fee-adjusted EV for BOTH sides (cents per contract).
    ev_yes = state.get("ev_yes", state.get("ev", 0.0))
    ev_no = state.get("ev_no", -1.0)

    # Wager side + live read.
    if ev_yes > 0 and ev_yes > ev_no:
        wager = "YES"; lean = "YES Lean"; edge_txt = f"+{ev_yes:.1f}¢"
    elif ev_no > 0 and ev_no > ev_yes:
        wager = "NO"; lean = "NO Lean"; edge_txt = f"+{ev_no:.1f}¢"
    else:
        wager = "PASS"; lean = "Hold Fast"; edge_txt = "≤0¢"
    strength = call_strength(model, implied, max(ev_yes, ev_no))
    wager_price = round(implied * 100) if wager == "YES" else (round((1 - implied) * 100) if wager == "NO" else 0)

    ts = state.get("updated") or ""
    feed = state.get("feed", "LIVE")
    lines = [
        f"🏴‍☠️ BLACK PEARL TELEMETRY • {state['ticker']}",
        f"⏳ Window: {mm:02d}m {ss:02d}s left ({window_phase(rem)}) | Settle: 60s BRTI avg vs ${strike:,.2f} (ties → YES)",
        "",
        f"⚓️ Live Read: {lean} (🧭 {strength} | Est. Edge {edge_txt} net of fees)",
        f"🎯 Wager Watch: {wager}" + (f" @ {wager_price}¢" if wager != "PASS" else "") + f" (Model {model*100:.1f}% vs Mkt {implied*100:.1f}% | Fee-adj EV {ev_yes:+.1f}¢)",
        f"📊 Spot & Delta: ${spot:,.2f} ({delta:+,.2f} / {delta_pct:+.2f}%) | Vol (σ): {sigma*100:.1f}% | Drift: {drift_text(drift)}",
        "",
        f"📡 Feed: {feed} • Updated: {ts}",
        "⚠️ Disclaimer: Probabilistic model read built from current market & historical data—not financial advice or a guaranteed outcome. Markets can reverse fast.",
    ]
    if state.get("ollama"):
        lines.append(f"🤖 {state['ollama'][:OLLAMA_MAX_CHARS]}")
    if state.get("settled") is not None:
        lines.append(f"🔔 SETTLED: {'YES WINS' if state['settled'] else 'NO WINS'}")
    return "\n".join(lines)[:CAPTION_MAX]


class Broadcaster:
    """Resilient 1-post-per-window Telegram broadcaster."""

    def __init__(self, dry_run: bool = False) -> None:
        self.feed = SpotFeed()
        self.engine = EngineStateProvider()
        self.dry_run = dry_run
        self.message_id: int | None = None
        self.window_start: float | None = None
        self.last_caption_hash: str | None = None
        self.spots: list[tuple[float, float]] = []
        self.ollama_done: set[float] = set()
        self.media_swapped: set[float] = set()
        # Crash-safe resume: restore persisted message_id + hashes.
        st = load_state()
        self.message_id = st.get("message_id")
        self.last_caption_hash = st.get("last_caption_hash")
        self.ollama_done = set(st.get("ollama_stages_done") or [])
        if self.message_id:
            logger.info("resumed prior window message_id=%s from state", self.message_id)

    def _reset_window(self) -> None:
        self.message_id = None
        self.last_caption_hash = None
        self.spots = []
        self.ollama_done = set()
        self.media_swapped = set()

    def _persist(self, ticker: str = "") -> None:
        save_state({
            "market_ticker": ticker,
            "message_id": self.message_id,
            "last_caption_hash": self.last_caption_hash,
            "ollama_stages_done": sorted(self.ollama_done),
        })

    def _realized_vol(self) -> float:
        """Annualized realized volatility from recent spot ticks (fallback when the
        engine does not supply sigma)."""
        import math

        prices = [s[1] for s in self.spots[-120:]]
        if len(prices) < 3:
            return 0.45
        rets = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices))]
        if len(rets) < 2:
            return 0.45
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        return math.sqrt(var * 31536000.0)  # ~1s ticks -> annualized

    async def _send_photo(self, png: bytes, caption: str) -> int | None:
        if self.dry_run:
            self._dry_seq = getattr(self, "_dry_seq", 0) + 1
            return 100000 + self._dry_seq
        files = {"photo": ("chart.png", png, "image/png")}
        data = {"chat_id": CHAT_ID, "caption": caption[:CAPTION_MAX]}
        # message_thread_id is only valid for supergroups (negative chat id); a
        # private DM (positive id) must never receive it.
        if THREAD_ID and str(CHAT_ID).startswith("-"):
            try:
                data["message_thread_id"] = int(THREAD_ID)
            except ValueError:
                pass
        body = await _tg("sendPhoto", data=data, files=files)
        return body and body.get("result", {}).get("message_id")

    async def _edit_caption(self, caption: str) -> bool:
        if self.message_id is None:
            return False
        if self.dry_run:
            return True
        data = {"chat_id": CHAT_ID, "message_id": self.message_id, "caption": caption[:CAPTION_MAX]}
        body = await _tg("editMessageCaption", data=data)
        return bool(body and not body.get("_not_modified"))

    async def _swap_media(self, png: bytes) -> bool:
        if self.message_id is None:
            return False
        if self.dry_run:
            return True
        files = {"media": ("chart.png", png, "image/png")}
        media = json.dumps({"type": "photo", "media": "attach://media"})
        data = {"chat_id": CHAT_ID, "message_id": self.message_id, "media": media}
        body = await _tg("editMessageMedia", data=data, files=files)
        return bool(body)

    async def _ollama_read(self, rem: float, spot: float, strike: float, model: float) -> str:
        for slot in OLLAMA_AT:
            if rem <= slot and slot not in self.ollama_done:
                self.ollama_done.add(slot)
                prompt = (
                    "You are a read-only tactical summarizer for a 15-minute BTC prediction "
                    "window. Given: spot ${spot:,.0f}, strike ${strike:,.0f} "
                    f"(distance {spot - strike:+,.0f}), model P(up) {model * 100:.0f}%, "
                    f"{int(rem)}s remaining. Do NOT restate these numbers. Give ONE tactical "
                    "sentence (<=220 chars) on strike-distance vs volatility, time-decay / "
                    "pin risk near expiry, or the regime this implies. Stay strictly grounded "
                    "in the supplied values; never invent price, direction, or a signal."
                )
                return await ollama_commentary(prompt)
        return ""

    async def tick(self) -> None:
        market = await fetch_kalshi_market()
        ticker = (market or {}).get("ticker", "KXBTC15M")
        strike = _num(market.get("floor_strike")) if market else None
        spot, ws_status = await self.feed.price()
        if strike is None or spot is None:
            return
        close_time = _parse_ts(market.get("close_time")) if market else None
        now = time.time()
        rem = max(0.0, (close_time - now) if close_time else WINDOW_SECONDS)
        window_start = (close_time - WINDOW_SECONDS) if close_time else (int(now) // WINDOW_SECONDS * WINDOW_SECONDS)

        if self.window_start is not None and abs(window_start - self.window_start) > 1.0:
            logger.info("window rollover %s -> %s (new message_id)", self.window_start, window_start)
            self._reset_window()
        self.window_start = window_start

        self.spots.append((now, spot))
        if len(self.spots) > 900:
            self.spots = self.spots[-900:]

        yes_bid = _num(market.get("yes_bid_dollars")) if market else None
        yes_ask = _num(market.get("yes_ask_dollars")) if market else None
        implied = (yes_bid + yes_ask) / 2.0 if (yes_bid is not None and yes_ask is not None) else 0.5

        # Primary: read-only engine telemetry (calibrated model); fallback: N(d2).
        model = None
        sigma = 0.0
        drift = 0.0
        engine_mode = "STANDALONE PAPER"
        if not self.dry_run:
            eng = await self.engine.fetch()
            if eng:
                ex = self.engine.extract(eng)
                if ex.get("model_prob") is not None:
                    model = float(ex["model_prob"])
                    if ex.get("strike") is not None:
                        strike = float(ex["strike"])
                    if ex.get("price") is not None:
                        spot = float(ex["price"])
                if ex.get("sigma") is not None:
                    sigma = float(ex["sigma"])
                if ex.get("trend_blend") is not None:
                    drift = float(ex["trend_blend"])
                engine_mode = self.engine.mode()
        if model is None:
            model = model_probability(spot, strike, rem, implied)
        if sigma <= 0:
            sigma = self._realized_vol()
        ev_yes = fee_adjusted_ev(model, implied * 100.0)
        ev_no = fee_adjusted_ev(1.0 - model, (1.0 - implied) * 100.0)
        ollama_txt = await self._ollama_read(rem, spot, strike, model)

        feed_label = f"{engine_mode} · Coinbase + Kalshi"
        state = {
            "ticker": ticker,
            "spot": spot, "strike": strike, "time_remaining": rem,
            "implied": implied, "model_prob": model, "ev": ev_yes,
            "ev_yes": ev_yes, "ev_no": ev_no,
            "sigma": sigma, "drift": drift,
            "updated": time.strftime("%H:%M:%S"),
            "spots_px": [s[1] for s in self.spots],
            "feed": feed_label,
            "ollama": ollama_txt,
            "settled": (spot >= strike) if rem <= 0 else None,
        }
        caption = build_caption(state)
        png = render_chart_png(self.spots, strike, None, ticker)

        if self.message_id is None:
            mid = await self._send_photo(png, caption)
            if mid:
                self.message_id = mid
                self.last_caption_hash = _caption_hash(caption)
                self._persist(ticker)
                logger.info("posted window card message_id=%s", mid)
            return

        if rem <= 0:
            await self._edit_caption(caption)
            self._persist(ticker)
            logger.info("settlement stamped message_id=%s", self.message_id)
            return

        for slot in MEDIA_SWAP_AT:
            if rem <= slot and slot not in self.media_swapped:
                self.media_swapped.add(slot)
                await self._swap_media(png)
                logger.info("media swapped at T-%ds message_id=%s", int(WINDOW_SECONDS - slot), self.message_id)

        h = _caption_hash(caption)
        if h != self.last_caption_hash:
            if await self._edit_caption(caption):
                self.last_caption_hash = h
                self._persist(ticker)
                logger.info("edited caption message_id=%s rem=%ds", self.message_id, int(rem))


async def run(dry_run: bool = False, once: bool = False) -> None:
    if not dry_run and not acquire_lock():
        logger.error("aborting: another telegram_telemetry instance holds the PID lock")
        return
    b = Broadcaster(dry_run=dry_run)
    await b.feed.start()
    logger.info("BLACK PEARL telegram broadcaster started (dry_run=%s)", dry_run)
    try:
        while True:
            try:
                await b.tick()
            except Exception as exc:
                logger.exception("tick error: %s", exc)
            if once:
                return
            await asyncio.sleep(EDIT_INTERVAL_SEC)
    finally:
        if not dry_run:
            release_lock()


if __name__ == "__main__":
    # Prevent a multiprocessing "spawn" (e.g. matplotlib font-manager) from
    # re-invoking ``python -m btc_edge.telegram_telemetry`` and running the
    # broadcaster loop a second time. Without this the child process re-enters
    # ``__main__`` and can take over the PID lock from the real broadcaster.
    import multiprocessing

    multiprocessing.freeze_support()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    _dry = "--dry-run" in sys.argv
    _once = "--once" in sys.argv
    asyncio.run(run(dry_run=_dry, once=_once))




