"""Verify the partner control surface (offline; no network, no orders).

Covers:
  1. Access control (partner username with/without ``@``, admin id, strangers).
  2. Persisted state updates (toggle, allocations, clamping) round-trip to disk.
  3. Panel rendering from the ``PartnerState`` dataclass (regression: the panel
     used to call ``state.get(...)`` on a dataclass and crash).
  4. Panel button routing for toggle / allocation / refresh.
  5. Execution receipts for filled + disabled outcomes.

Run::

    python scripts/verify_partner_controls.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from btc_edge.kings_picks import partner_state as ps  # noqa: E402
from btc_edge.kings_picks.partner_control_panel import (  # noqa: E402
    ADMIN_USER_ID,
    P_CALLBACK_PREFIX,
    build_partner_execution_receipt,
    build_partner_panel_message,
    handle_partner_callback,
    is_partner_user,
)

PASS, FAIL = "PASS", "FAIL"
failures = 0
TMP_STATE = Path("data/_verify_partner_state.json")


def check(cond: bool, label: str) -> None:
    global failures
    if cond:
        print(f"{PASS} {label}")
    else:
        failures += 1
        print(f"{FAIL} {label}")


async def _noop_send(_text: str, **_kwargs) -> None:
    return None


async def main() -> int:
    # 1. access control
    check(is_partner_user(ADMIN_USER_ID, None), "admin user id allowed")
    check(is_partner_user(1, "knowthyself777"), "partner username (no @) allowed")
    check(is_partner_user(1, "@knowthyself777"), "partner username (with @) allowed")
    check(not is_partner_user(999, "randomuser"), "stranger denied")
    check(not is_partner_user(None, None), "anonymous denied")

    # 2. state round-trip (isolated temp file so real partner state is untouched)
    store = ps.PartnerStateStore(path=TMP_STATE)
    try:
        store.update(enabled=True, normal_alloc_pct=0.50, experimental_alloc_pct=0.25)
        state = store.update(normal_alloc_pct=0.40)
        check(abs(state.normal_alloc_pct - 0.40) < 1e-9, "normal allocation persisted")
        check(store.update(enabled=False).enabled is False, "master toggle persisted off")
        check(store.update(experimental_alloc_pct=5.0).experimental_alloc_pct == 1.0,
              "allocation clamped to 100%")
        state = store.update(enabled=True, normal_alloc_pct=0.50, experimental_alloc_pct=0.25)

        # 3. panel renders from the dataclass
        text, keyboard = build_partner_panel_message(state, balance_usd=50.76)
        check("Partner Control Panel" in text, "panel renders")
        check("$50.76" in text, "panel shows the live balance")
        check("50%" in text and "25%" in text, "panel shows both allocations")
        rows = keyboard.get("inline_keyboard", [])
        check(len(rows) >= 4, f"panel keyboard has {len(rows)} rows")
        flat = [b["callback_data"] for row in rows for b in row]
        check(all(d.startswith(P_CALLBACK_PREFIX) for d in flat),
              "all buttons use the p_ctl prefix")

        # dict form must still work (back-compat)
        text2, _ = build_partner_panel_message(
            {
                "enabled": True,
                "normal_alloc_pct": 0.10,
                "experimental_alloc_pct": 0.20,
                "max_bet_usd": 100.0,
            },
            balance_usd=1.0,
        )
        check("10%" in text2 and "20%" in text2, "panel accepts mapping state")

        # 4. callback routing (against the isolated store)
        res = await handle_partner_callback(
            f"{P_CALLBACK_PREFIX}toggle:0", ADMIN_USER_ID, None, "1", _noop_send, store=store
        )
        check(res.startswith("✅") and store.get().enabled is False, "toggle OFF via button")
        res = await handle_partner_callback(
            f"{P_CALLBACK_PREFIX}toggle:1", ADMIN_USER_ID, None, "1", _noop_send, store=store
        )
        check(res.startswith("✅") and store.get().enabled is True, "toggle ON via button")
        await handle_partner_callback(
            f"{P_CALLBACK_PREFIX}norm:0.35", ADMIN_USER_ID, None, "1", _noop_send, store=store
        )
        check(abs(store.get().normal_alloc_pct - 0.35) < 1e-9, "set normal alloc via button")
        await handle_partner_callback(
            f"{P_CALLBACK_PREFIX}exp:+0.05", ADMIN_USER_ID, None, "1", _noop_send, store=store
        )
        check(
            abs(store.get().experimental_alloc_pct - 0.30) < 1e-9,
            "increment exp alloc via button",
        )
        res = await handle_partner_callback(
            f"{P_CALLBACK_PREFIX}toggle:1", 999, "stranger", "1", _noop_send, store=store
        )
        check("denied" in res.lower(), "stranger callback denied")

        # 5. receipts
        receipt = build_partner_execution_receipt(
            {
                "status": "filled",
                "tier": "EXPERIMENTAL",
                "contracts": 5,
                "wager_usd": 2.50,
                "price": 0.50,
                "ticker": "KXBTCD-26NOV0817-T75000",
                "alloc_pct": 0.25,
            }
        )
        check("Confirmed" in receipt and "Experimental" in receipt, "filled receipt renders")
        disabled = build_partner_execution_receipt(
            {"status": "disabled", "manual_link": "https://kalshi.com/markets/kxbtc15m/abc"}
        )
        check("skipped" in disabled.lower(), "disabled receipt explains OFF state")
    finally:
        TMP_STATE.unlink(missing_ok=True)

    print("\nRESULT:", "partner controls OK" if failures == 0 else f"{failures} check(s) failed")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
