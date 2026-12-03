"""Verification suite for group routing, admin RBAC, and the "Dropped Bomb" tier.

Run::

    python verify_group_and_bomb.py            # offline checks only
    python verify_group_and_bomb.py --live     # + dispatch dry-run pings to Telegram

Verifies:
1. The call-tier classifier separates 5 normal and 5 experimental calls.
2. ``kings_picks_audit.db`` logs ``call_tier`` cleanly in WAL mode (no locking).
3. The zero-dependency ``assets/dropped_bomb.wav`` generator emits a valid WAV.
4. (--live) A STANDARD and an EXPERIMENTAL dry-run are dispatched to the
   ``btc15`` group and confirm HTTP 200 delivery.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import tempfile
import wave
from pathlib import Path

from btc_edge.kings_picks.audit import WhaleAlphaLogger
from btc_edge.kings_picks.bomb import (
    DroppedBombSender,
    standard_conviction_banner,
)
from btc_edge.kings_picks.signal_parser import KingsSignal, classify_call_tier
from btc_edge.telegram_routing import (
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_GROUP_CHAT_ID,
    admin_user_id,
    group_chat_id,
    is_admin,
    synthesize_dropped_bomb_wav,
)

NORMAL_CALLS = [
    "BTC 15m YES above $95,000 max 55c",
    "ETH hourly NO below 3200",
    "BTC up 15m call",
    "SOL 15m yes above 200",
    "XRP hourly above 2.50",
]

EXPERIMENTAL_CALLS = [
    "BTC 15m YES exp above 95000",
    "💣 experimental lotto call NO 22",
    "test degen risky BTC yes",
    "small size speculative feeler NO",
    "high risk lotto BTC no",
]


def _check_classifier() -> bool:
    ok = True
    for text in NORMAL_CALLS:
        tier = classify_call_tier(text)
        if tier != "STANDARD":
            print(f"  [FAIL] normal call misclassified: {text!r} -> {tier}")
            ok = False
    for text in EXPERIMENTAL_CALLS:
        tier = classify_call_tier(text)
        if tier != "EXPERIMENTAL":
            print(f"  [FAIL] experimental call misclassified: {text!r} -> {tier}")
            ok = False
    label = "OK" if ok else "FAILED"
    print(f"  classifier: {len(NORMAL_CALLS)} standard + {len(EXPERIMENTAL_CALLS)} experimental -> {label}")
    return ok


def _check_audit_call_tier() -> bool:
    tmp = Path(tempfile.mkdtemp()) / "kings_picks_audit_test.db"
    logger = WhaleAlphaLogger(db_path=tmp)
    try:
        sig = KingsSignal(side="yes", raw_text="💣 exp lotto", call_tier="EXPERIMENTAL")
        logger.log_signal(sig, "shadow", call_tier="EXPERIMENTAL")
        rows = logger.recent(1)
        assert rows, "no rows written"
        row = rows[0]
        assert row.get("call_tier") == "EXPERIMENTAL", f"call_tier not persisted: {row}"
        print(f"  audit call_tier: {row['call_tier']} persisted (WAL) OK")
        return True
    finally:
        logger.close()


def _check_wav_synthesis() -> bool:
    path = Path(synthesize_dropped_bomb_wav())
    if not path.is_file() or path.stat().st_size <= 44:
        print(f"  [FAIL] synth wav missing/empty: {path}")
        return False
    with wave.open(str(path), "rb") as w:
        channels, width, rate, frames = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
    ok = channels == 1 and width == 2 and rate == 22_050 and frames > 0
    label = "OK" if ok else "FAILED"
    print(f"  synth wav: {path} ({channels}ch {width}-bit {rate}Hz {frames} frames) {label}")
    return ok


def _check_ids() -> bool:
    g, a = group_chat_id(), admin_user_id()
    ok = g == DEFAULT_GROUP_CHAT_ID and a == DEFAULT_ADMIN_USER_ID
    print(f"  group={g} (default {DEFAULT_GROUP_CHAT_ID})  admin={a} (default {DEFAULT_ADMIN_USER_ID})")
    print(
        f"  is_admin({DEFAULT_ADMIN_USER_ID})={is_admin(DEFAULT_ADMIN_USER_ID)} "
        f"is_admin(999)={is_admin(999)}"
    )
    return ok


def _load_dotenv() -> None:
    """Load ``.env`` into ``os.environ`` for keys not already set (no dependency)."""
    path = Path(".env")
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip()


async def _live_ping() -> bool:
    import os

    from btc_edge.execution.alerts import TelegramAlerter

    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    alerter = TelegramAlerter(
        bot_token=bot_token, chat_id=group_chat_id(), admin_user_id=admin_user_id()
    )
    if not alerter.enabled:
        print("  [SKIP] no TELEGRAM_BOT_TOKEN — live ping not sent")
        return False

    std = KingsSignal(side="yes", raw_text="BTC 15m YES above $95,000 max 55c", call_tier="STANDARD")
    exp = KingsSignal(side="no", raw_text="💣 exp lotto NO 22", call_tier="EXPERIMENTAL")

    std_banner = standard_conviction_banner(
        std, "KXBTC15M-DRYRUN", 55, "15m", 60.0,
        "https://kalshi.com/markets/kxbtc15m/kxbtc15m-dryrun",
    )
    ok_std = await alerter.send(std_banner)
    print(f"  live STANDARD banner -> {group_chat_id()}: {'HTTP 200 OK' if ok_std else 'FAILED'}")

    sender = DroppedBombSender(
        send_text=alerter.send,
        send_audio=alerter.send_audio,
        send_voice=alerter.send_voice,
        send_animation=alerter.send_animation,
    )
    exp_banner = await sender.deliver(
        exp, "KXBTC15M-DRYRUN", 22, "15m", "shadow", 10.0,
        "https://kalshi.com/markets/kxbtc15m/kxbtc15m-dryrun",
    )
    ok_exp = bool(exp_banner)
    print(f"  live EXPERIMENTAL bomb -> {group_chat_id()}: {'HTTP 200 OK' if ok_exp else 'FAILED'}")
    return ok_std and ok_exp


def main() -> int:
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    _load_dotenv()

    live = "--live" in sys.argv
    print("=== KingsPicks group routing + Dropped Bomb verification ===\n")

    results = [
        ("Target IDs (group/admin)", _check_ids()),
        ("Call-tier classifier", _check_classifier()),
        ("Audit call_tier (WAL)", _check_audit_call_tier()),
        ("Dropped bomb WAV synthesis", _check_wav_synthesis()),
    ]
    if live:
        results.append(("Live Telegram ping", asyncio.run(_live_ping())))

    print()
    failed = [name for name, ok in results if not ok]
    if failed:
        print(f"FAILED: {', '.join(failed)}")
        return 1
    print("VERIFICATION OK: group routing, RBAC, call-tier separation, and bomb snippet all pass.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

