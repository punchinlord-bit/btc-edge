"""Deterministic verification for the Angel Whale forensic + shadow engine.

Run::

    python verify_angel_whale.py

This suite proves SIX things against the real, unmodified historical tape:

1. **Regex accuracy** — 100% of the published call rows parse with zero failures.
   The tape is kept as RAW TEXT in ``angel_whale_mock.LEDGER_TAPE`` precisely so
   a regex regression fails loudly here instead of silently drifting from the
   provider's own wording.
2. **Regime fidelity** — the five regimes the parser derives from raw text match
   the reference analyzer's per-regime win/loss counts and net P&L to the cent.
3. **Regime D ``FLIP_OVERRIDE``** — a same-window directional reversal preempts
   the leg it is reversing instead of being blocked by it, and the preempted leg
   cannot release the new owner's lease.
4. **Regime E 40% firewall** — a 4-leg hourly sweep is admitted, a 5th leg is
   refused, and the summed allocation can never exceed 40% of bankroll.
5. **Regime C longshot gate** — a 5-30c tail the standard guard rejects is
   admitted under the 15% allocation cap and blocked when slippage is too wide.
6. **Shadow bankroll** — replaying the tape under three sizing rules produces a
   non-ruined equity curve, and regime-aware sizing beats flat 60% compounding on
   both final balance and max drawdown.

Every string assertion is OPSEC-checked so the provider's brand name can never
appear in the digest that reaches Telegram.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile

from btc_edge.execution.exposure_lock import (
    MAX_SWEEP_LEGS,
    REGIME_LEASE_FLIP,
    REGIME_LEASE_STANDARD,
    REGIME_LEASE_SWEEP,
    SWEEP_FIREWALL_PCT,
    StateCoordinator,
    event_prefix_of,
)
from btc_edge.strategies.altcoin_gate import (
    LONGSHOT_MAX_ALLOC_PCT,
    REGIME_GUARD_FLIP,
    REGIME_GUARD_LONGSHOT,
    REGIME_GUARD_SWEEP,
    SWEEP_MAX_ALLOC_PCT,
    altcoin_entry_guard,
    normalize_guard_regime,
)
from whale_watch.angel_whale_mock import (
    LEDGER_TAPE,
    OPSEC_FORBIDDEN,
    REGIME_A_GRIND,
    REGIME_B_LATE_LOCK,
    REGIME_C_LONGSHOT,
    REGIME_D_FLIP,
    REGIME_E_HOURLY_SWEEP,
    SIM_MODE_COMPOUND,
    SIM_MODE_FLAT,
    SIM_MODE_REGIME,
    TAG_EXPERIMENTAL_LONGSHOT,
    TAG_LONGSHOT,
    TAG_REGULAR,
    AngelWhaleStore,
    build_angel_audit_report,
    parse_any,
    simulate_bankroll_curve,
)

# --- reference expectations --------------------------------------------------
# These numbers come from the provider's own settled ledger, summed by hand and
# cross-checked against an independent analyzer. They are the contract this suite
# defends: if the parser drifts by a single cent, this file fails.
REQUIRED_HISTORICAL_CALLS = 58
EXPECTED_TAPE_ROWS = 75
EXPECTED_TOTAL_PNL = 166393.56

# regime -> (wins, losses, flats, net_pnl)
EXPECTED_REGIMES: dict[str, tuple[int, int, int, float]] = {
    REGIME_A_GRIND: (25, 6, 0, 28924.00),
    REGIME_B_LATE_LOCK: (14, 6, 0, -11261.63),
    REGIME_C_LONGSHOT: (4, 2, 0, 100330.90),
    REGIME_D_FLIP: (5, 5, 6, 44285.25),
    REGIME_E_HOURLY_SWEEP: (6, 2, 0, 4115.04),
}

# Spot checks straight from the tape: the parser must reproduce every field.
# (raw row, direction, entry_low, entry_high, exit_cents, regime, tags)
SPOT_CHECKS: tuple[tuple[str, str, float, float, float, str, tuple[str, ...]], ...] = (
    (
        "10/30 09:46 DOWN KXBTC15M-26NOV300946-00 63¢ Fills: 14 14 min before close "
        "Settled 100¢ Net P&L: +$566.63",
        "DOWN", 63.0, 63.0, 100.0, REGIME_A_GRIND, (TAG_REGULAR,),
    ),
    (
        "10/30 19:31 DOWN KXBTC15M-26NOV301931-00 22¢ 🎯 LONGSHOT Fills: 20 91 s before "
        "close Settled 0¢ Net P&L: -$887.85",
        "DOWN", 22.0, 22.0, 0.0, REGIME_C_LONGSHOT, (TAG_LONGSHOT,),
    ),
    (
        "10/30 20:31a UP KXBTC15M-26NOV302031-00 66¢ FLIP Fills: 20 13 min before close "
        "Sold 53.5¢ Net P&L: -$283.23",
        "UP", 66.0, 66.0, 53.5, REGIME_D_FLIP, (TAG_REGULAR,),
    ),
    (
        "11/04 20:16b DOWN KXBTC15M-26NOV042016-00 35-40¢ FLIP Fills: 20 4 min before "
        "close Settled 100¢ Net P&L: +$13,140.47",
        "DOWN", 35.0, 40.0, 100.0, REGIME_D_FLIP, (TAG_REGULAR,),
    ),
    (
        "11/05 11:01b DOWN KXBTCD-26NOV0811-T94000 70-75¢ Fills: 20 14 min before close "
        "Settled 100¢ Net P&L: +$637.68",
        "DOWN", 70.0, 75.0, 100.0, REGIME_E_HOURLY_SWEEP, (TAG_REGULAR,),
    ),
    (
        "11/06 10:16b UP KXBTC15M-26NOV061016-00 5-10¢ FLIP 🧪 🎯 EXPERIMENTAL LONGSHOT "
        "Fills: 20 3 min before close Settled 100¢ Net P&L: +$31,819.26",
        "UP", 5.0, 10.0, 100.0, REGIME_D_FLIP,
        # ``parse_tags`` canonicalises the two-emoji stamp into ONE combined tag;
        # that is the deliberate representation, not a parse miss.
        (TAG_EXPERIMENTAL_LONGSHOT,),
    ),
)


def _money(value: float) -> str:
    sign = "-" if value < 0 else "+"
    return f"{sign}${abs(value):,.2f}"


def _temp_db(name: str) -> str:
    """Return a clean temp sqlite path, removing any stale WAL siblings."""
    path = os.path.join(tempfile.gettempdir(), name)
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path + suffix)
    return path


def main() -> int:  # noqa: C901 - one linear narrative, not nested logic
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    checks: list[tuple[str, bool]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok))
        suffix = f"  ({detail})" if detail else ""
        print(f"  [{'ok' if ok else 'FAIL'}] {name}{suffix}")

    print("=== ANGEL WHALE FORENSIC + SHADOW ENGINE VERIFICATION ===\n")

    # ---------------------------------------------------------------- section 1
    print("1) REGEX ACCURACY - 100% of the published tape must parse")
    parsed = []
    failures = []
    for index, raw in enumerate(LEDGER_TAPE):
        call = parse_any(raw)
        if call is None:
            failures.append((index, raw))
        else:
            parsed.append(call)
    record(
        "every tape row parses",
        not failures,
        f"{len(parsed)}/{len(LEDGER_TAPE)} parsed"
        + (f", {len(failures)} failed" if failures else ""),
    )
    record(
        "regex accuracy is exactly 100%",
        len(parsed) == len(LEDGER_TAPE) and len(LEDGER_TAPE) > 0,
        f"{len(parsed) / max(1, len(LEDGER_TAPE)) * 100:.2f}%",
    )
    record(
        "tape covers the 58-call historical baseline",
        len(parsed) >= REQUIRED_HISTORICAL_CALLS,
        f"{len(parsed)} calls >= {REQUIRED_HISTORICAL_CALLS}",
    )
    record(
        "tape row count matches the ledger",
        len(LEDGER_TAPE) == EXPECTED_TAPE_ROWS,
        f"{len(LEDGER_TAPE)} rows",
    )
    record(
        "no row parsed without a ticker",
        all(c.ticker for c in parsed),
        "every call carries a Kalshi ticker",
    )
    record(
        "no row parsed without an entry price",
        all(c.entry_min_cents > 0 for c in parsed),
        "every call carries an entry band",
    )
    record(
        "no row parsed without a settlement/exit price",
        all(c.exit_cents is not None for c in parsed),
        "every call carries an outcome price",
    )

    # ---------------------------------------------------------------- section 2
    print("\n2) FIELD-LEVEL SPOT CHECKS - the parser must reproduce every field")
    by_raw = {c.raw_text: c for c in parsed}
    for raw, direction, low, high, exit_c, regime, tags in SPOT_CHECKS:
        call = by_raw.get(raw)
        if call is None:
            record(f"row found: {raw[:28]}...", False, "row missing from the tape")
            continue
        label = f"{call.timestamp} {direction}"
        ok = (
            call.direction == direction
            and abs(call.entry_min_cents - low) < 1e-9
            and abs(call.entry_max_cents - high) < 1e-9
            and call.exit_cents is not None
            and abs(float(call.exit_cents) - exit_c) < 1e-9
            and call.regime == regime
            and tuple(call.tags) == tags
        )
        record(
            f"{label} -> {direction} {low:g}-{high:g}c exit {exit_c:g}c {regime}",
            ok,
            "" if ok else f"got {call.direction} {call.entry_min_cents:g}-"
            f"{call.entry_max_cents:g}c exit {call.exit_cents} {call.regime} {call.tags}",
        )

    # ---------------------------------------------------------------- section 3
    print("\n3) REGIME + P&L FIDELITY - parsed from raw text, no hard-coded table")
    buckets: dict[str, dict[str, float]] = {}
    total_pnl = 0.0
    for call in parsed:
        bucket = buckets.setdefault(
            call.regime, {"w": 0, "l": 0, "f": 0, "pnl": 0.0}
        )
        pnl = float(call.net_pnl_dollars or 0.0)
        # Same W/L criterion as the reference analyzer: sign of realized P&L.
        if pnl > 0:
            bucket["w"] += 1
        else:
            bucket["l"] += 1
        if call.outcome == "FLAT":
            bucket["f"] += 1
        bucket["pnl"] += pnl
        total_pnl += pnl

    for regime, (exp_w, exp_l, exp_f, exp_pnl) in EXPECTED_REGIMES.items():
        got = buckets.get(regime)
        if got is None:
            record(f"{regime} present", False, "regime missing from the parse")
            continue
        ok = (
            int(got["w"]) == exp_w
            and int(got["l"]) == exp_l
            and int(got["f"]) == exp_f
            and abs(got["pnl"] - exp_pnl) < 0.01
        )
        record(
            f"{regime}: {exp_w}W/{exp_l}L/{exp_f}F {_money(exp_pnl)}",
            ok,
            f"got {int(got['w'])}W/{int(got['l'])}L/{int(got['f'])}F "
            f"{_money(got['pnl'])}",
        )

    record(
        "total net P&L matches the ledger to the cent",
        abs(total_pnl - EXPECTED_TOTAL_PNL) < 0.01,
        f"{_money(total_pnl)} vs {_money(EXPECTED_TOTAL_PNL)}",
    )
    record(
        "no regime fell outside the five known buckets",
        set(buckets) <= set(EXPECTED_REGIMES),
        f"{sorted(buckets)}",
    )

    # ---------------------------------------------------------------- section 4
    print("\n4) SQLITE INGEST - idempotent replay into a real database")
    db_path = _temp_db("_verify_angel.db")
    store = AngelWhaleStore(db_path)
    record("schema bootstraps both tables",
           set(store.table_names()) >= {"angel_whale_signals", "angel_divergence_audit"},
           f"{sorted(store.table_names())}")

    first = store.ingest_tape(LEDGER_TAPE)
    record("first ingest writes every row", first["new"] == EXPECTED_TAPE_ROWS,
           f"{first}")
    second = store.ingest_tape(LEDGER_TAPE)
    record(
        "replay is idempotent (0 new, all updates)",
        second["new"] == 0 and second["updated"] == EXPECTED_TAPE_ROWS,
        f"{second}",
    )
    record("stored signal count is stable",
           len(store.list_signals(limit=EXPECTED_TAPE_ROWS + 10)) == EXPECTED_TAPE_ROWS)

    stats = store.regime_stats()
    all_match = True
    for regime, (exp_w, exp_l, _exp_f, exp_pnl) in EXPECTED_REGIMES.items():
        row = stats.get(regime)
        if row is None or int(row["wins"]) != exp_w or abs(
            float(row["net_pnl"]) - exp_pnl
        ) > 0.01:
            all_match = False
    record("stored regime_stats agree with the parse", all_match)

    # The DB-level numbers must equal the in-memory parse.
    db_total = sum(float(row["net_pnl"]) for row in stats.values())
    record("stored total P&L equals the in-memory total",
           abs(db_total - total_pnl) < 0.01, f"{_money(db_total)}")

    # ---------------------------------------------------------------- section 5
    print("\n5) REGIME D - FLIP_OVERRIDE lease transition")
    coord = StateCoordinator(_temp_db("_verify_angel_locks.db"))
    acct = "kalshi-primary"

    # The tape's canonical flip: 10/30 21:16a UP -> 21:16b DOWN in ONE window.
    flip_prefix = event_prefix_of("KXBTC15M-26NOV302116-00")
    leg1 = coord.try_acquire_event_lock(acct, flip_prefix, ttl_sec=3600)
    record("original leg takes the window", leg1 is not None)
    record(
        "a sibling strike is refused under STANDARD",
        coord.try_acquire_event_lock(acct, flip_prefix, ttl_sec=3600) is None,
    )
    state = coord.event_lease_state(acct, flip_prefix)
    record(
        "lease records STANDARD / 1 leg",
        state["regime"] == REGIME_LEASE_STANDARD and state["legs"] == 1,
        f"{state['regime']} / {state['legs']} legs",
    )

    flip_leg = coord.try_acquire_event_lock(
        acct, flip_prefix, ttl_sec=3600, regime=REGIME_LEASE_FLIP, leg_alloc_pct=0.25
    )
    record("FLIP_OVERRIDE preempts the held window", flip_leg is not None)
    state = coord.event_lease_state(acct, flip_prefix)
    record("lease switches to FLIP_OVERRIDE", state["regime"] == REGIME_LEASE_FLIP,
           f"{state['regime']}")
    record("flip resets the leg counter to 1", state["legs"] == 1, f"{state['legs']}")
    record("flip owner is the reversal leg", state["owner"] == flip_leg)
    record("flip records 25% allocation",
           abs(float(state["alloc_pct"]) - 0.25) < 1e-9,
           f"{float(state['alloc_pct']):.0%}")
    record(
        "the preempted leg cannot release the reversal's lease",
        coord.release_event_lock(acct, flip_prefix, leg1) is False,
    )
    record("the reversal releases its own lease",
           coord.release_event_lock(acct, flip_prefix, flip_leg) is True)
    record("window is free once the reversal closes",
           coord.event_lease_state(acct, flip_prefix)["held"] is False)

    # ---------------------------------------------------------------- section 6
    print("\n6) REGIME E - 40% firewall on a 4-leg hourly sweep")
    # The tape's 11/05 11:01 ladder: T94000 + T93000 + T92000 in ONE hour.
    sweep_prefix = event_prefix_of("KXBTCD-26NOV0811-T94000")
    record("all three strikes collapse to one event window",
           sweep_prefix == "KXBTCD-26NOV0811", sweep_prefix)

    sweep_tokens: list[str | None] = []
    for leg in range(MAX_SWEEP_LEGS):
        token = coord.try_acquire_event_lock(
            acct, sweep_prefix, ttl_sec=3600,
            regime=REGIME_LEASE_SWEEP, leg_alloc_pct=0.10,
        )
        sweep_tokens.append(token)
        record(f"sweep leg {leg + 1}/{MAX_SWEEP_LEGS} admitted", token is not None)

    state = coord.event_lease_state(acct, sweep_prefix)
    record("sweep records 4 legs", state["legs"] == MAX_SWEEP_LEGS, f"{state['legs']}")
    record("sweep allocation is exactly 40%",
           abs(float(state["alloc_pct"]) - SWEEP_FIREWALL_PCT) < 1e-9,
           f"{float(state['alloc_pct']):.0%}")
    record("sweep regime tag is SWEEP", state["regime"] == REGIME_LEASE_SWEEP)
    record(
        "5th leg is refused by the max-legs ceiling",
        coord.try_acquire_event_lock(
            acct, sweep_prefix, ttl_sec=3600,
            regime=REGIME_LEASE_SWEEP, leg_alloc_pct=0.10,
        )
        is None,
    )
    # Releasing one leg must free only that leg's 10%, never the whole window.
    record("one sweep leg releases cleanly",
           coord.release_event_lock(acct, sweep_prefix, sweep_tokens[0]) is True)
    state = coord.event_lease_state(acct, sweep_prefix)
    record("window stays held after 1 of 4 legs closes", state["held"] is True)
    record("legs fall to 3", state["legs"] == 3, f"{state['legs']}")
    record("allocation falls back to 30%",
           abs(float(state["alloc_pct"]) - 0.30) < 1e-9,
           f"{float(state['alloc_pct']):.0%}")

    # A 15%-per-leg ladder must be stopped by the firewall before leg 4.
    fw_prefix = event_prefix_of("KXBTCD-26NOV0823-T89000")
    admitted = 0
    for _ in range(MAX_SWEEP_LEGS):
        token = coord.try_acquire_event_lock(
            acct, fw_prefix, ttl_sec=3600,
            regime=REGIME_LEASE_SWEEP, leg_alloc_pct=0.15,
        )
        if token is None:
            break
        admitted += 1
    record("15%-per-leg ladder stops at the 40% firewall", admitted == 2, f"{admitted} legs")
    fw_state = coord.event_lease_state(acct, fw_prefix)
    record(
        "firewall allocation never exceeds 40%",
        float(fw_state["alloc_pct"]) <= SWEEP_FIREWALL_PCT + 1e-9,
        f"{float(fw_state['alloc_pct']):.0%}",
    )
    # Cross-regime hijack protection.
    record("STANDARD lease cannot hijack a live sweep",
           coord.try_acquire_event_lock(acct, sweep_prefix, ttl_sec=3600) is None)
    single_prefix = event_prefix_of("KXBTCD-26NOV0818-T91000")
    single_tok = coord.try_acquire_event_lock(acct, single_prefix, ttl_sec=3600)
    record("single leg takes its window", single_tok is not None)
    record(
        "SWEEP cannot hijack a live single-leg window",
        coord.try_acquire_event_lock(
            acct, single_prefix, ttl_sec=3600,
            regime=REGIME_LEASE_SWEEP, leg_alloc_pct=0.10,
        )
        is None,
    )

    # ---------------------------------------------------------------- section 7
    print("\n7) REGIME C - longshot bypass + 15% cap + slippage guard")
    record(
        "regime aliases normalise",
        normalize_guard_regime("REGIME_C_LONGSHOT") == REGIME_GUARD_LONGSHOT
        and normalize_guard_regime("D") == REGIME_GUARD_FLIP
        and normalize_guard_regime("E") == REGIME_GUARD_SWEEP
        and normalize_guard_regime("") == "STANDARD",
    )

    # The tape's 11/02 10:46 longshot entered at 14.7c - the standard 0.30 price
    # floor rejects it outright.
    ok_std, why_std = altcoin_entry_guard("UP", 0.147, 0.55, 120.0)
    record("standard guard rejects the 14.7c tail", not ok_std, why_std)

    audit: dict[str, object] = {}
    ok_c, why_c = altcoin_entry_guard(
        "UP", 0.147, 0.55, 120.0,
        regime=REGIME_GUARD_LONGSHOT, slippage_cents=1.2, audit=audit,
    )
    record("Regime C admits the 14.7c tail", ok_c, why_c)
    record(
        "Regime C caps allocation at 15%",
        abs(float(audit.get("alloc_cap_pct", 0)) - LONGSHOT_MAX_ALLOC_PCT) < 1e-9,
        f"{float(audit.get('alloc_cap_pct', 0)):.0%}",
    )
    record("Regime C audit records the pass", audit.get("blocked") is False)

    ok_slip, why_slip = altcoin_entry_guard(
        "UP", 0.147, 0.55, 120.0, regime=REGIME_GUARD_LONGSHOT, slippage_cents=4.5,
    )
    record("Regime C blocks 4.5c slippage", not ok_slip, why_slip)
    ok_slip_ok, _ = altcoin_entry_guard(
        "UP", 0.147, 0.55, 120.0, regime=REGIME_GUARD_LONGSHOT, slippage_cents=2.5,
    )
    record("Regime C admits 2.5c slippage", ok_slip_ok)
    # The slippage gate must not leak into the default lane.
    ok_std_slip, _ = altcoin_entry_guard("UP", 0.55, 0.65, 300.0, slippage_cents=9.0)
    record("slippage gate does not leak into STANDARD", ok_std_slip)

    # Regime E guard-level firewall (independent of the lease).
    ok_e_ok, _ = altcoin_entry_guard(
        "DOWN", 0.72, 0.80, 840.0, regime=REGIME_GUARD_SWEEP, sweep_alloc_pct=0.30,
    )
    ok_e_no, why_e = altcoin_entry_guard(
        "DOWN", 0.72, 0.80, 840.0, regime=REGIME_GUARD_SWEEP, sweep_alloc_pct=0.45,
    )
    record("Regime E admits a 30% cumulative ladder", ok_e_ok)
    record("Regime E blocks a 45% cumulative ladder", not ok_e_no, why_e)
    record(
        "guard firewall constant is 40%",
        abs(SWEEP_MAX_ALLOC_PCT - 0.40) < 1e-9,
        f"{SWEEP_MAX_ALLOC_PCT:.0%}",
    )

    # ---------------------------------------------------------------- section 8
    print("\n8) SHADOW BANKROLL - replay the tape under three sizing rules")
    sims = {}
    for mode in (SIM_MODE_COMPOUND, SIM_MODE_FLAT, SIM_MODE_REGIME):
        result = simulate_bankroll_curve(100.0, 0.60, mode)
        sims[mode] = result
        record(
            f"{mode} replay completes without ruin",
            not result.ruined and result.trades == EXPECTED_TAPE_ROWS,
            f"final {_money(result.final_balance)} / peak "
            f"{_money(result.peak_balance)} / DD {result.max_drawdown_pct:.2f}% / "
            f"{result.trades} trades",
        )
        record(
            f"{mode} equity curve length matches the trade count",
            len(result.equity_curve) == result.trades + 1,
            f"{len(result.equity_curve)} points",
        )

    regime_sim = sims[SIM_MODE_REGIME]
    compound_sim = sims[SIM_MODE_COMPOUND]
    record(
        "regime-aware sizing beats raw 60% compounding on final balance",
        regime_sim.final_balance > compound_sim.final_balance,
        f"{_money(regime_sim.final_balance)} vs {_money(compound_sim.final_balance)}",
    )
    record(
        "regime-aware sizing cuts max drawdown vs raw compounding",
        regime_sim.max_drawdown_pct < compound_sim.max_drawdown_pct,
        f"{regime_sim.max_drawdown_pct:.2f}% vs {compound_sim.max_drawdown_pct:.2f}%",
    )
    record(
        "all three modes win the same number of calls",
        len({s.wins for s in sims.values()}) == 1,
        f"{regime_sim.wins}W/{regime_sim.losses}L",
    )

    # ---------------------------------------------------------------- section 9
    print("\n9) OPSEC - the Telegram digest must not leak the provider brand")
    report = build_angel_audit_report(store)
    leaks = [token for token in OPSEC_FORBIDDEN if token.lower() in report.lower()]
    record("report builds from the stored tape", bool(report.strip()))
    record("no forbidden brand token in the digest", not leaks, f"{leaks}")
    record(
        "digest fits inside one Telegram message",
        len(report) < 4000,
        f"{len(report)} chars",
    )
    record(
        "digest names all five regimes",
        all(marker in report for marker in ("A ·", "B ·", "C ·", "D ·", "E ·")),
    )

    # --------------------------------------------------------------- section 10
    print("\n10) /angel_audit WIRING - admin-only, scaler-independent")
    from btc_edge.kings_picks import rbac

    record(
        "/angel_audit classifies as standard scope",
        rbac.command_scope("/angel_audit") == "standard",
    )
    record(
        "admin may run /angel_audit",
        rbac.allows_command(
            rbac.classify_identity(rbac.ADMIN_USER_ID, None, "8462870321"),
            "/angel_audit",
        )
        is True,
    )
    record(
        "partner may not run /angel_audit",
        rbac.allows_command(
            rbac.classify_identity(111, rbac.PARTNER_USERNAME, "555"),
            "/angel_audit",
        )
        is False,
    )
    record(
        "stranger may not run /angel_audit",
        rbac.allows_command(
            rbac.classify_identity(999, "rando", "777"), "/angel_audit"
        )
        is False,
    )

    agent_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "src", "btc_edge", "ml", "ollama_telegram_agent.py",
    )
    with open(agent_path, encoding="utf-8") as handle:
        agent_src = handle.read()
    record("/angel_audit is in SENSITIVE_COMMANDS", '"/angel_audit",' in agent_src)
    record("handler is defined", "async def _handle_angel_audit" in agent_src)
    record(
        "dispatch runs before the wallet-scaler guard",
        agent_src.index('if cmd == "/angel_audit":')
        < agent_src.index("scaler = self.wallet_scaler"),
    )
    record(
        "handler refuses to publish into the whale group",
        "angel_audit ignored in whale group" in agent_src,
    )

    # ------------------------------------------------------------------ verdict
    print()
    failed = [name for name, ok in checks if not ok]
    if failed:
        print(f"FAILED ({len(failed)}/{len(checks)}): {', '.join(failed)}")
        return 1
    print(
        f"VERIFICATION OK ({len(checks)} checks): 100% of the {len(LEDGER_TAPE)}-row "
        f"tape parses, all five regimes match the reference analyzer to the cent "
        f"({_money(total_pnl)}), Regime D FLIP_OVERRIDE preempts its own window, "
        f"the Regime E sweep is firewall-capped at 40%, Regime C longshots are "
        f"admitted under a 15% cap with a slippage guard, and the shadow bankroll "
        f"survives all three sizing rules."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
