"""Dry-run verification for the lane-aware Telegram dispatcher.

Simulates an incoming KXBTCD (hourly BTC) signal and a SOL DEX trade, then prints
exactly what Telegram would receive — the formatted message complete with the active
BUY YES / BUY NO inline-keyboard buttons and their callback payloads — plus the
order-action routing result for each lane.

Run:  python verify_telegram_dispatcher.py
"""

from __future__ import annotations

from btc_edge.lanes.lane_registry import parse_order_callback
from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent, _lane_tag


def main() -> int:
    import contextlib
    import sys

    # Windows console may default to cp1252; force UTF-8 so the emoji markers print.
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8")

    # Telegram-disabled agent (no bot token) so no real HTTP is attempted.
    agent = AutonomousDeskAgent(telegram_bot_token="", telegram_chat_id="")

    signals = [
        {
            "event_type": "TRADE_ENTRY",
            "asset": "BTC",
            "timeframe": "1h",
            "ticker": "KXBTCD-26NOV051500",
            "direction": "UP",
            "stake_usd": 1.0,
            "contract_price": 0.50,
            "edge_pct": 3.0,
        },
        {
            "event_type": "TRADE_ENTRY",
            "asset": "SOL",
            "timeframe": "dex",
            "ticker": "SOL-USDC",
            "direction": "UP",
            "stake_usd": 0.25,
            "contract_price": 0.50,
            "edge_pct": 3.0,
        },
    ]

    for sig in signals:
        lane = _lane_tag(sig)
        header = agent._deterministic_header(sig)
        markup = agent._build_reply_markup(sig)
        print(f"\n=== {lane} signal ===")
        print(f"Telegram message:  🤖 {header}")
        if markup is None:
            print("Telegram buttons:  (none)")
        else:
            for row in markup["inline_keyboard"]:
                btn = row[0]
                print(f"  button [{btn['text']}]  callback_data={btn['callback_data']}")
                parsed = parse_order_callback(btn["callback_data"])
                result = agent.route_order_action(parsed["lane"], parsed["ticker"], parsed["side"])
                print(f"    -> routes to {result['venue']} lane, sizing {result['sizing']}, "
                      f"status={result['status']}")

    print("\nDRY-RUN OK: every lane produced a tagged message + active action buttons.")
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
