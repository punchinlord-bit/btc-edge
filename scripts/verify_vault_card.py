"""Dry-run trace: un-squished DUNECALLS VAULT card, payout tiers and URLs.

Proves three production fixes with zero network:

1. **Payout-tier grading** — ``p >= 0.70`` 🥶 Low Earning, ``0.40 <= p < 0.70``
   💰 High Earning, ``p < 0.40`` 🎲 Risky / Longshot (dollars AND cents input).
2. **The URL series-slug bug** — a ``KXBTCD`` hourly ticker links under
   ``/markets/kxbtcd/``, never the hardcoded ``/markets/kxbtc15m/``.
3. **The un-squished layout** — one fact per line, through the real opsec
   firewall (``sanitize_outbound_text(brand=True)`` + ``html_safe_text``).

Usage::

    .venv\\Scripts\\python.exe scripts/verify_vault_card.py
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

# The card carries emoji; a cp1252 console would crash on print without this.
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from btc_edge.kings_picks.links import (  # noqa: E402
    TIER_BADGE_HIGH,
    TIER_BADGE_LOW,
    TIER_BADGE_RISKY,
    dunecalls_vault_card,
    kalshi_link,
    kalshi_market_link,
    kalshi_series_slug,
    payout_tier_badge,
    signal_summary,
)
from btc_edge.kings_picks.opsec_formatter import (  # noqa: E402
    html_safe_text,
    sanitize_outbound_text,
)
from btc_edge.kings_picks.signal_parser import KingsSignal  # noqa: E402

HOURLY = "KXBTCD-26NOV1323-T66899.99"
QUARTER = "KXBTC15M-26NOV132000-T95000"

checks: list[tuple[bool, str]] = []


def check(ok: bool, label: str) -> None:
    checks.append((bool(ok), label))


def main() -> int:
    # ---------------- 1. payout-tier grading -------------------------------
    check(payout_tier_badge(0.70) == TIER_BADGE_LOW, "0.70 -> Low Earning")
    check(payout_tier_badge(0.90) == TIER_BADGE_LOW, "0.90 -> Low Earning")
    check(payout_tier_badge(0.99) == TIER_BADGE_LOW, "0.99 -> Low Earning")
    check(payout_tier_badge(70) == TIER_BADGE_LOW, "70 (cents input) -> Low Earning")
    check(payout_tier_badge(0.40) == TIER_BADGE_HIGH, "0.40 -> High Earning (boundary)")
    check(payout_tier_badge(0.69) == TIER_BADGE_HIGH, "0.69 -> High Earning")
    check(payout_tier_badge(0.52) == TIER_BADGE_HIGH, "0.52 -> High Earning")
    check(payout_tier_badge(0.39) == TIER_BADGE_RISKY, "0.39 -> Risky / Longshot")
    check(payout_tier_badge(0.10) == TIER_BADGE_RISKY, "0.10 -> Risky / Longshot")
    check(payout_tier_badge(None) == "—", "missing price -> —")
    check(payout_tier_badge("junk") == "—", "junk price -> —")
    check("<b>" in TIER_BADGE_LOW, "badge uses Telegram HTML bold (not ** markdown)")

    # ---------------- 2. the URL series-slug fix ---------------------------
    check(kalshi_series_slug(HOURLY) == "kxbtcd", "KXBTCD -> series slug kxbtcd")
    check(kalshi_series_slug(QUARTER) == "kxbtc15m", "KXBTC15M -> series slug kxbtc15m")
    link_hourly = kalshi_market_link(HOURLY)
    link_quarter = kalshi_market_link(QUARTER)
    print("=== KALSHI DEEP LINKS ===")
    print(f"hourly  : {link_hourly}")
    print(f"15m     : {link_quarter}")
    print()
    check(
        link_hourly == f"https://kalshi.com/markets/kxbtcd/{HOURLY.lower()}",
        "hourly link = /markets/kxbtcd/<ticker>",
    )
    check("kxbtc15m" not in link_hourly, "hourly link no longer hardcodes kxbtc15m")
    check(
        link_quarter.startswith("https://kalshi.com/markets/kxbtc15m/"),
        "15m link keeps its own kxbtc15m series",
    )
    check(kalshi_market_link("") != "", "empty ticker falls back to the terminal link")

    # ---------------- 3. the un-squished vault card ------------------------
    signal = KingsSignal(
        asset="BTC",
        contract_type="60m",
        side="yes",
        strike_price=66899.99,
        max_entry_price=0.52,
        ticker=HOURLY,
        raw_text="BTC hourly YES above 66,899.99 max 52c",
        call_tier="STANDARD",
    )
    card = dunecalls_vault_card(
        signal,
        HOURLY,
        spot=95432.10,
        status_line="⏸️ 1H WHALE LANE OFF — NOT auto-traded, no order placed.",
    )
    print("=== VAULT CARD BODY (pre-brand) ===")
    print(card)
    print()
    lines = card.splitlines()
    check(len(lines) >= 9, "card is multi-line (un-squished)")
    check(lines[0] == "━━━━━━━━━━━━━━━━━━━━━━", "card starts with the rule")
    check("🎯 Signal: YES | Strike $66,899.99 (Max 52¢)" in card, "signal line")
    check(f"🏷️ Tier: {TIER_BADGE_HIGH}" in card, "tier line (52¢ = High Earning)")
    check(f"📈 Market: <code>{HOURLY}</code>" in card, "market line is code-wrapped")
    check("💵 BTC Spot: $95,432.10" in card, "spot line")
    check(f"🔗 {link_hourly}" in card, "correct deep link on its own line")
    check("1H WHALE LANE OFF" in card, "status line present")
    check(card.rstrip().endswith("open this exact contract."), "footer line last")

    # ---------------- 4. full outbound round trip --------------------------
    final = html_safe_text(sanitize_outbound_text(card, brand=True))
    print("=== FINAL OUTBOUND CARD (brand + firewall) ===")
    print(final)
    print()
    check(final.startswith("🐋 DUNECALLS VAULT\n"), "brand line prepended")
    check(final.splitlines()[1] == "━━━━━━━━━━━━━━━━━━━━━━", "rule directly under the brand")
    check("<b>High Earning</b>" in final, "HTML bold survives the firewall")
    check(f"<code>{HOURLY}</code>" in final, "code tag survives the firewall")
    check(link_hourly in final, "URL survives the firewall")
    check("**" not in final, "no leftover Discord ** markdown")
    check("`" not in final, "no leftover Discord backticks")
    check(final.count("🐋 DUNECALLS VAULT") == 1, "brand appears exactly once")

    # ---------------- 5. signal_summary is un-squished too -----------------
    summary = signal_summary(signal, HOURLY, 95432.10)
    print("=== SIGNAL SUMMARY (un-squished) ===")
    print(summary)
    print()
    check(summary.count("\n") >= 5, "summary is multi-line")
    check("(Max 52¢)" in summary, "summary shows the max entry in cents")
    check("95,432" in summary, "summary keeps the comma-formatted spot")
    check(f"🔗 {link_hourly}" in summary, "summary uses the corrected link")
    check(" | KXBTCD" not in summary, "old pipe-squished line is gone")

    # ---------------- 6. the whale's EMBEDDED url is repaired --------------
    # The whale routinely posts an hourly contract under the WRONG series
    # (``/markets/kxbtc15m/kxbtcd-…``), which 404s. It must be rewritten.
    bad_url = f"https://kalshi.com/markets/kxbtc15m/{HOURLY.lower()}"
    bad_signal = KingsSignal(
        asset="BTC",
        contract_type="60m",
        side="yes",
        strike_price=66899.99,
        max_entry_price=0.52,
        ticker=HOURLY,
        url=bad_url,
        raw_text="BTC hourly YES above 66,899.99 max 52c",
    )
    repaired_card = dunecalls_vault_card(bad_signal, HOURLY, spot=95432.10)
    print("=== EMBEDDED-URL SERIES REPAIR ===")
    print(f"posted  : {bad_url}")
    print(f"emitted : {kalshi_link(bad_signal, HOURLY)}")
    print()
    check(kalshi_link(bad_signal, HOURLY) == link_hourly, "wrong-series URL repaired")
    check(link_hourly in repaired_card, "repaired link is what the card prints")
    check(
        f"markets/kxbtc15m/{HOURLY.lower()}" not in repaired_card,
        "no /kxbtc15m/<kxbtcd-ticker> URL survives",
    )
    good_signal = KingsSignal(
        asset="BTC",
        contract_type="15m",
        side="yes",
        strike_price=95000.0,
        max_entry_price=0.55,
        ticker=QUARTER,
        url=link_quarter,
        raw_text="BTC 15m YES above 95,000 max 55c",
    )
    check(
        kalshi_link(good_signal, QUARTER) == link_quarter,
        "an already-correct embedded URL is left untouched",
    )
    other_signal = KingsSignal(ticker=HOURLY, url="https://example.com/somewhere")
    check(
        kalshi_link(other_signal, HOURLY) == "https://example.com/somewhere",
        "a non-Kalshi URL is passed through verbatim",
    )

    print("=== CHECKS ===")
    for ok, label in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    all_ok = all(ok for ok, _ in checks)
    print("\n" + ("VAULT_CARD_OK" if all_ok else "VAULT_CARD_FAILED"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

