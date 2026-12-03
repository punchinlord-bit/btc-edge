"""Central Telegram routing for the BTC-Edge engine.

Single source of truth for the broadcast destination and operator identity:

* ``TELEGRAM_GROUP_CHAT_ID = -1004487238478`` — the ``btc15`` supergroup is the
  default output channel for flow-window graphs, win banners, and KingsPicks
  alerts.
* ``TELEGRAM_ADMIN_USER_ID = 8462870321`` — the authorized operator.

Both are read from environment (``TELEGRAM_CHAT_ID`` / ``TELEGRAM_ADMIN_ID``)
with hardcoded fallbacks so startup never fails if ``.env`` keys are missing.

Also hosts the supergroup auto-migration helper: when Telegram upgrades a group
to a ``-100...`` supergroup, an HTTP 400 with ``parameters.migrate_to_chat_id``
is returned; this module captures the new id, persists it to a small SQLite
store (WAL mode), and lets the caller retry the failed payload once.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import struct
import threading
import wave
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_GROUP_CHAT_ID = -1004487238478
DEFAULT_ADMIN_USER_ID = 8462870321


# --- Whale-channel scope lock ------------------------------------------------
# The protected group is WHALE-ONLY. Three message families may be emitted there:
#   1. An official THE BLACK PEARL alert carrying a real Kalshi market link (below).
#   2. A live settlement scorecard ("WHALE SCORECARD ...").
#   3. A wallet personalization menu ("Whale personalization ...").
# Anything matching a Standard-System marker (sniper / engine diagnostics) is
# always rerouted to the Admin DM, even if it also mentions a whale keyword.
WHALE_SCOPE_MARKERS: tuple[str, ...] = (
    "whale scorecard",
    "live scorecard",
    "whale personalization",
    "wallet personalization",
    "wallet menu",
    "wallet settings",
)

STANDARD_SCOPE_LEAK_MARKERS: tuple[str, ...] = (
    "kings",
    "sniper",
    "15m",
    "15-minute",
    "1h-sniper",
    "hourly",
    "engine",
    "diagnostic",
    "kill switch",
    "model_prob",
    "w_book",
    "regime",
    "alt guard",
    "net_edge",
    "wallet scaler",
    "narrator",
)


# Leak markers that are ALSO legitimate vocabulary inside a whale wallet menu.
# A wallet panel really does read "🦈 Shark 1H Engine" and "Shark Scale (15m)",
# so vetoing the whole panel on those words silently rerouted a genuine
# whale-scope card to the admin DM. They remain leak markers for any text that
# is NOT an explicit whale-scope card.
WHALE_MENU_VOCABULARY: frozenset[str] = frozenset(
    {"15m", "15-minute", "hourly", "engine"}
)


def whale_scope_allowed(text: Any) -> bool:
    """True when ``text`` belongs in the whale channel (scorecard / wallet menu).

    ``THE BLACK PEARL`` alerts are NOT judged here — they are validated by
    :func:`guard_outbound_chat` against the real Kalshi market link.
    """
    lowered = str(text or "").casefold()
    if not lowered.strip():
        return False
    if "kings" in lowered:
        return False
    is_whale_menu = any(marker in lowered for marker in WHALE_SCOPE_MARKERS)
    for marker in STANDARD_SCOPE_LEAK_MARKERS:
        if marker not in lowered:
            continue
        if is_whale_menu and marker in WHALE_MENU_VOCABULARY:
            continue
        return False
    return is_whale_menu


# A King's pick / whale call names its Kalshi contract in the "Market KXBTC15M-…"
# form (the raw Discord message and the summary card both render it that way) and
# carries the raw phrasing ("Open on Kalshi", "the King's …"). Requiring the
# "Market" context (rather than a bare "KXBTC15M" mention) is what keeps a genuine
# pick in the group while a diagnostic like "15-minute KXBTC15M calls only" stays
# off it.
_KING_MARKET_RE = re.compile(r"\bmarket[\s:]*`?KX[A-Z0-9]{2,}", re.IGNORECASE)

# Raw-Discord phrasing the King's pick card uses (the formatted card scrubs these
# to THE BLACK PEARL, but an un-branded relay still carries them).
_KING_PICK_PHRASE_MARKERS: tuple[str, ...] = (
    "open on kalshi",
    "king's fill",
    "the king's",
    "king's entry",
)


def king_pick_allowed(text: Any) -> bool:
    """True when ``text`` is a King's pick / whale call (belongs in the group).

    Recognizes the "Market KXBTC15M…" contract form and the raw Discord phrasing
    ("Open on Kalshi", "the King's …"). This is what lets a tunnel signal reach
    the group even before it is rebuilt into a full THE BLACK PEARL card.
    """
    blob = str(text or "")
    if _KING_MARKET_RE.search(blob):
        return True
    lowered = blob.casefold()
    return any(marker in lowered for marker in _KING_PICK_PHRASE_MARKERS)


def guard_outbound_chat(chat_id: Any, text: str, *, admin_id: Any = DEFAULT_ADMIN_USER_ID) -> str:
    """Prevent non-THE BLACK PEARL text from reaching the protected main group.

    This guard applies only to callers that use it; it does not intercept arbitrary
    independent Telegram clients. Require an explicit brand and a real HTTPS market
    link and reject legacy branding before allowing group delivery.
    """
    import re
    from urllib.parse import urlsplit

    destination = str(chat_id)
    if destination != str(DEFAULT_GROUP_CHAT_ID):
        return destination
    lowered = text.casefold()
    urls = re.findall(r"https://[^\s<>\])]+", text)
    valid_url = any(
        (urlsplit(url).hostname or "").lower() in {"kalshi.com", "www.kalshi.com"}
        and urlsplit(url).path.startswith("/markets/")
        for url in urls
    )
    if "black pearl" in lowered and "kings" not in lowered and valid_url:
        return destination
    # King's picks / whale calls (raw or partial) always belong in the group —
    # never bounce them to the DM. Recognized by their "Market KXBTC…" contract
    # line or raw phrasing, which narrator/diagnostic chatter never carries.
    if king_pick_allowed(text):
        return destination
    # The ONE consolidated hourly recap is PERSONAL-BOT ONLY: it is delivered to
    # the admin DM by ``TradingLoop._maybe_send_hourly_digest``. There is
    # deliberately NO "hourly recap" allow-list here — if the card ever reaches the
    # group it trips the "engine"/"hourly" leak markers below and is bounced back
    # to the DM, which is exactly where it belongs.
    # Live settlement scorecards + wallet personalization menus are in scope.
    if whale_scope_allowed(text):
        return destination
    return str(admin_id)

TELEGRAM_CONFIG_DB = "data/telegram_routing.db"


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def group_chat_id() -> int:
    """Resolve the broadcast group id (env override -> hardcoded fallback)."""
    raw = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    v = _to_int(raw)
    return v if v is not None else DEFAULT_GROUP_CHAT_ID


def admin_user_id() -> int:
    """Resolve the authorized operator id (env override -> hardcoded fallback)."""
    raw = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
    v = _to_int(raw)
    return v if v is not None else DEFAULT_ADMIN_USER_ID


def is_admin(user_id: Any) -> bool:
    """True if ``user_id`` is the authorized operator."""
    return _to_int(user_id) == admin_user_id()


def extract_migrate_chat_id(resp: Any) -> int | None:
    """Return ``parameters.migrate_to_chat_id`` from a Telegram error response.

    ``resp`` may be an ``httpx.Response`` (whose body carries the JSON error) or
    an already-parsed ``dict``. Returns the new ``-100...`` supergroup id, or
    ``None`` when the response is not a group-upgrade error.
    """
    data: dict[str, Any] | None = None
    if hasattr(resp, "json"):
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            data = None
    elif isinstance(resp, dict):
        data = resp
    if not isinstance(data, dict):
        return None
    params = data.get("parameters")
    if not isinstance(params, dict):
        return None
    return _to_int(params.get("migrate_to_chat_id"))


class TelegramRoutingStore:
    """Persist the runtime chat/admin ids so a migration survives restart."""

    def __init__(self, path: str | Path = TELEGRAM_CONFIG_DB) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = self._open()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS telegram_routing ("
            " key TEXT PRIMARY KEY, value TEXT NOT NULL )"
        )
        conn.commit()
        return conn

    def get(self, key: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM telegram_routing WHERE key = ?", (key,)
            ).fetchone()
        return _to_int(row[0]) if row else None

    def set(self, key: str, value: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO telegram_routing (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(int(value))),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def chat_id(self, fallback: int | None = None) -> int:
        stored = self.get("chat_id")
        if stored is not None:
            return stored
        return fallback if fallback is not None else group_chat_id()

    def set_chat_id(self, value: int) -> None:
        self.set("chat_id", value)

    def admin_id(self, fallback: int | None = None) -> int:
        stored = self.get("admin_id")
        if stored is not None:
            return stored
        return fallback if fallback is not None else admin_user_id()

    def set_admin_id(self, value: int) -> None:
        self.set("admin_id", value)


def apply_migration(resp: Any, store: TelegramRoutingStore) -> int | None:
    """Detect a group-upgrade migration and persist the new supergroup id.

    Returns the new id if a migration was applied (caller should retry once),
    else ``None``.
    """
    migrated = extract_migrate_chat_id(resp)
    if migrated is None:
        return None
    logger.info("Telegram supergroup migration: chat_id -> %s", migrated)
    store.set_chat_id(migrated)
    return migrated

# ---------------------------------------------------------------------------
# Dropped-bomb media resolution + zero-dependency WAV synthesis
# ---------------------------------------------------------------------------

BOMB_MEDIA_CANDIDATES = [
    "assets/dropped_bomb.mp3",
    "assets/dropped_bomb.ogg",
    "assets/dropped_bomb.gif",
]
SYNTH_WAV_PATH = "assets/dropped_bomb.wav"

_SAMPLE_RATE = 22_050  # Hz
_DURATION = 1.5  # seconds


def resolve_bomb_media() -> dict[str, Any]:
    """Find the dropped-bomb media, preferring env-provided file_id/URL.

    Order: ``DROP_BOMB_FILE_ID`` -> ``DROP_BOMB_MEDIA_URL`` -> local mp3/ogg/gif
    -> synthesized ``assets/dropped_bomb.wav`` (always available). Returns a dict
    describing the resolved media (never raises).
    """
    file_id = os.getenv("DROP_BOMB_FILE_ID", "").strip()
    if file_id:
        return {"kind": "file_id", "value": file_id}

    media_url = os.getenv("DROP_BOMB_MEDIA_URL", "").strip()
    if media_url:
        return {"kind": "url", "value": media_url}

    for candidate in BOMB_MEDIA_CANDIDATES:
        p = Path(candidate)
        if p.is_file():
            if candidate.endswith(".gif"):
                return {"kind": "animation", "path": str(p)}
            return {"kind": "audio", "path": str(p)}

    wav_path = ensure_synth_bomb_wav()
    return {"kind": "audio", "path": wav_path}


def _whistle_sample(t: int, rate: int) -> float:
    """A 900ms ascending 'falling bomb' whistle (500 Hz -> 1800 Hz)."""
    dur = int(rate * 0.9)
    if t >= dur:
        return 0.0
    frac = t / dur
    phase = 2.0 * math.pi * (500.0 * frac + 650.0 * frac * frac) * (dur / rate)
    return 0.5 * math.sin(phase)


def _explosion_sample(t: int, rate: int) -> float:
    """A 600ms low-frequency rumble burst with an exponential decay."""
    start = int(rate * 0.9)
    idx = t - start
    if idx < 0 or idx >= int(rate * 0.6):
        return 0.0
    frac = idx / (rate * 0.6)
    envelope = math.exp(-frac * 6.0)
    noise = (math.sin(2.0 * math.pi * 60.0 * idx / rate)
             + 0.5 * math.sin(2.0 * math.pi * 120.0 * idx / rate)
             + 0.25 * math.sin(2.0 * math.pi * 240.0 * idx / rate))
    return 0.9 * envelope * noise


def synthesize_dropped_bomb_wav(path: str | Path = SYNTH_WAV_PATH) -> str:
    """Generate a 1.5s whistle-to-explosion ``.wav`` using only ``wave`` + ``math``.

    Returns the absolute path of the generated file. Idempotent (existing file is
    reused) and never raises.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and target.stat().st_size > 0:
        return str(target.resolve())

    total = int(_SAMPLE_RATE * _DURATION)
    frames = bytearray()
    for t in range(total):
        sample = _whistle_sample(t, _SAMPLE_RATE) + _explosion_sample(t, _SAMPLE_RATE)
        sample = max(-1.0, min(1.0, sample))
        frames += struct.pack("<h", int(sample * 32767))

    with wave.open(str(target), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)  # 16-bit
        wav.setframerate(_SAMPLE_RATE)
        wav.writeframes(bytes(frames))

    logger.info("Synthesized dropped-bomb wav: %s", target)
    return str(target.resolve())


def ensure_synth_bomb_wav(path: str | Path = SYNTH_WAV_PATH) -> str:
    """Guarantee the synthesized wav exists (idempotent convenience wrapper)."""
    return synthesize_dropped_bomb_wav(path)

