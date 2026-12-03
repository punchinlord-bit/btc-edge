"""Deterministic tests for the Kalshi Gold edge verification (Section 1).

Two things are under test:

1. **The quant primitives** (``btc_edge.gold.gold_quant``) -- mechanics, tick
   regime, the exact Kalshi fee model, theta vs serial decomposition, the
   variance-ratio / runs / Hurst statistics and the lead-lag cross-correlation.
2. **The verdict logic** (``evaluate_gold_edge``) -- specifically that it
   distinguishes a real continuation edge from noise and from mean reversion,
   and that costs (exact fees + tick-aware slippage) can veto a real edge.

Every test is deterministic: the synthetic generator is fixed-seed and no test
touches the network, the clock, or the live exchange.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pytest

PROJ_ROOT = Path(__file__).resolve().parents[1]
if str(PROJ_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT / "src"))

from btc_edge.gold.gold_quant import (  # noqa: E402
    GOLD_15M_MECHANICS,
    GOLD_HOURLY_MECHANICS,
    GOLD_SERIES_15M,
    GOLD_SERIES_HOURLY,
    GOLD_SETTLEMENT_SOURCE,
    KillCriteria,
    _fisher_exact_two_sided,
    bachelier_digital,
    bachelier_profile,
    bachelier_z,
    binary_markov,
    binary_theta,
    binom_tail_p,
    decompose_theta_vs_serial,
    diff_proportions_ci,
    evaluate_gold_edge,
    gold_tick_for,
    holm_adjust,
    hurst_exponent,
    kalshi_fee_exact,
    kalshi_fee_legacy,
    lead_lag_corr,
    log_returns,
    markov_report,
    net_ev,
    realized_sigma,
    runs_test,
    variance_ratio,
    wilson_interval,
    wilson_lower_bound,
)
from btc_edge.gold.gold_shadow import (  # noqa: E402
    GOLD_CALLBACK_PREFIX,
    GoldShadowLedger,
    GoldShadowTrainer,
)

_SCRIPT = PROJ_ROOT / "scripts" / "verify_gold_edge.py"
_spec = importlib.util.spec_from_file_location("verify_gold_edge", _SCRIPT)
assert _spec is not None and _spec.loader is not None
vge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vge)


def _ar1(n: int, phi: float, *, seed: int = 7, sigma: float = 0.001) -> np.ndarray:
    """Fixed-seed AR(1) return series: phi>0 momentum, phi<0 mean reversion."""
    rng = np.random.default_rng(seed)
    shocks = rng.normal(0.0, sigma, size=n)
    out = np.zeros(n)
    for i in range(1, n):
        out[i] = phi * out[i - 1] + shocks[i]
    return out


# --- market mechanics ---------------------------------------------------------


def test_mechanics_for_selects_the_certified_series():
    assert vge.mechanics_for(GOLD_SERIES_15M) is GOLD_15M_MECHANICS
    assert vge.mechanics_for(f"{GOLD_SERIES_HOURLY}-26NOV1015-T4011.99") is GOLD_HOURLY_MECHANICS
    # Unknown tickers must fall back to the 15m contract, never raise.
    assert vge.mechanics_for("") is GOLD_15M_MECHANICS


def test_settlement_source_is_pyth_gold_not_a_futures_benchmark():
    """The rules name Pyth GOLD, so GC=F / XAUUSD are basis risk, not the asset."""
    assert GOLD_15M_MECHANICS.settlement_source == GOLD_SETTLEMENT_SOURCE
    assert GOLD_15M_MECHANICS.settlement_source == "Pyth GOLD"


def test_relative_vs_fixed_strike_drives_theta():
    """The 15m contract is RELATIVE (no theta); the hourly is a fixed-strike digital."""
    assert GOLD_15M_MECHANICS.relative_strike is True
    assert GOLD_15M_MECHANICS.theta_applies is False
    assert GOLD_HOURLY_MECHANICS.relative_strike is False
    assert GOLD_HOURLY_MECHANICS.theta_applies is True


def test_gold_tick_regime_is_not_flat():
    """Slippage must be charged in the tick that actually applies."""
    assert gold_tick_for(0.05) == 0.001
    assert gold_tick_for(0.95) == 0.001
    assert gold_tick_for(0.50) == 0.01
    # Boundary: 0.10 and 0.90 belong to the WIDE body.
    assert gold_tick_for(0.10) == 0.01
    assert gold_tick_for(0.90) == 0.01
    assert gold_tick_for(0.0999) == 0.001
    assert gold_tick_for(0.9001) == 0.001


# --- exact fee model ----------------------------------------------------------


def test_fee_exact_matches_the_documented_worked_example():
    """docs.kalshi.com worked example: p=0.055 -> trade 0.003639 + rounding -> 0.005."""
    assert kalshi_fee_exact(0.055, 1.0) == pytest.approx(0.005, abs=1e-9)


def test_fee_legacy_overstates_the_tail_and_agrees_in_the_body():
    """The legacy cent-ceiling model is 2x the documented fee on a cheap contract."""
    assert kalshi_fee_legacy(0.055, 1.0) == pytest.approx(0.01, abs=1e-9)
    assert kalshi_fee_exact(0.055, 1.0) == pytest.approx(0.005, abs=1e-9)
    # In the 0.50 body both models agree, which is why the bug hid for so long.
    assert kalshi_fee_exact(0.50, 1.0) == pytest.approx(0.02, abs=1e-9)
    assert kalshi_fee_legacy(0.50, 1.0) == pytest.approx(0.02, abs=1e-9)


def test_fee_exact_is_adversarial_safe():
    """Degenerate inputs must return a finite, non-negative fee (never NaN/inf)."""
    for price in (-1.0, 0.0, 1.0, 2.0, float("nan"), float("inf")):
        fee = kalshi_fee_exact(price, 1.0)
        assert np.isfinite(fee)
        assert fee >= 0.0
    assert kalshi_fee_exact(0.5, 0.0) == 0.0


def test_net_ev_charges_the_applicable_tick_and_the_fee():
    """Gross 0.06 at 0.50: fee 0.02 + one 1c tick of slippage = 0.03 net."""
    assert net_ev(win_prob=0.56, entry_price=0.50) == pytest.approx(0.03, abs=1e-9)
    # A maker pays no fee but still eats a tick.
    assert net_ev(win_prob=0.56, entry_price=0.50, is_maker=True) == pytest.approx(0.05, abs=1e-9)
    # In the tail the tick is 0.001 and the fee is the exact 0.005 (not the legacy
    # 0.01): gross 0.505 - 0.005 - 0.001 = 0.499. Using the legacy fee model here
    # would report 0.494 and understate the edge by a full cent.
    assert net_ev(win_prob=0.56, entry_price=0.055) == pytest.approx(0.499, abs=1e-9)


# --- theta vs serial decomposition -------------------------------------------


def test_binary_theta_is_zero_for_a_relative_contract():
    """A relative (strike == previous close) binary cannot decay."""
    assert binary_theta(moneyness=0.0, sigma=0.2, tau_hours=0.25, relative=True) == 0.0


def test_binary_theta_is_nonzero_for_a_fixed_strike_digital():
    """A 1-sigma moneyness on a short-dated digital does decay."""
    theta = binary_theta(moneyness=0.001, sigma=0.2, tau_hours=0.25, relative=False)
    assert theta != 0.0
    assert np.isfinite(theta)


def test_binary_theta_is_adversarial_safe():
    for sigma in (0.0, -1.0, float("nan"), float("inf")):
        assert binary_theta(moneyness=0.01, sigma=sigma, tau_hours=0.25) == 0.0
    assert binary_theta(moneyness=0.01, sigma=0.2, tau_hours=0.0) == 0.0
    assert binary_theta(moneyness=float("nan"), sigma=0.2, tau_hours=0.25) == 0.0


def test_decomposition_attributes_relative_contract_drift_to_serial_not_theta():
    """For a relative contract theta is 0, so the note must say so explicitly."""
    dec = decompose_theta_vs_serial(_ar1(2000, 0.3))
    assert dec.theta_per_hour == 0.0
    assert "RELATIVE" in dec.decomposition_note
    assert dec.n_obs == 2000


def test_decomposition_marks_fixed_strike_theta_as_netted_out():
    dec = decompose_theta_vs_serial(_ar1(2000, 0.0), moneyness=0.002, tau_hours=1.0)
    assert "FIXED-strike" in dec.decomposition_note


# --- serial-correlation statistics -------------------------------------------


def test_variance_ratio_separates_momentum_reversion_and_noise():
    """VR is the load-bearing test: >1 momentum, <1 mean reversion, ~1 noise."""
    mom = variance_ratio(_ar1(4000, 0.35))
    rev = variance_ratio(_ar1(4000, -0.35))
    rw = variance_ratio(_ar1(4000, 0.0))
    assert mom is not None and rev is not None and rw is not None
    assert mom.vr > 1.2 and mom.z > 5.0
    assert rev.vr < 0.8 and rev.z < -5.0
    assert 0.9 < rw.vr < 1.1
    assert abs(rw.z) < 3.0


def test_variance_ratio_is_adversarial_safe():
    assert variance_ratio(np.zeros(500)) is None          # zero variance
    assert variance_ratio([0.01, 0.02]) is None           # too short
    assert variance_ratio(_ar1(500, 0.2), q=1) is None    # invalid horizon
    assert variance_ratio(np.full(300, np.nan)) is None   # all-NaN


def test_runs_test_detects_clustering_versus_alternation():
    """Fewer runs than chance = clustering (corroborates 'downs continue')."""
    clustered = np.array([0.0] * 60 + [1.0] * 60, dtype=float)
    alternating = np.array([0.0, 1.0] * 60, dtype=float)
    r_cl = runs_test(clustered)
    r_al = runs_test(alternating)
    assert r_cl is not None and r_al is not None
    assert r_cl.z < 0  # clustered
    assert r_al.z > 0  # alternating
    assert runs_test([0.0] * 50) is None  # degenerate single-sign sequence


def test_hurst_is_unbiased_on_a_random_walk_and_directionally_correct():
    """Variogram H: ~0.5 for a walk, >0.5 momentum, <0.5 mean reversion."""
    rw = hurst_exponent(_ar1(4000, 0.0))
    mom = hurst_exponent(_ar1(4000, 0.35))
    rev = hurst_exponent(_ar1(4000, -0.35))
    assert rw is not None and mom is not None and rev is not None
    assert 0.45 < rw < 0.55
    assert mom > rw
    assert rev < rw
    assert hurst_exponent(_ar1(30, 0.2)) is None  # too short


def test_lead_lag_detects_a_planted_one_bar_lead():
    """A follower built as leader[t-1] must be found at lag +1."""
    rng = np.random.default_rng(11)
    leader = rng.normal(0.0, 0.01, 400)
    follower = np.concatenate(([leader[0]], leader[:-1]))
    ll = lead_lag_corr(leader, follower, max_lag=4)
    assert ll is not None
    assert ll.best_lag == 1
    assert ll.best_corr > 0.99


def test_lead_lag_returns_none_on_short_or_flat_series():
    assert lead_lag_corr([0.1] * 5, [0.2] * 5, max_lag=4) is None
    assert lead_lag_corr(np.ones(400), np.ones(400), max_lag=4) is None


def test_log_returns_drops_nonpositive_and_nonfinite_prices():
    out = log_returns([100.0, 0.0, -5.0, float("nan"), 110.0])
    assert out.size == 1
    assert out[0] == pytest.approx(np.log(1.1), abs=1e-12)
    assert log_returns([100.0]).size == 0


# --- synthetic generator + conditional probability ---------------------------


def test_synthetic_path_is_byte_deterministic_for_a_fixed_seed():
    a = vge.build_synthetic_path(200, phi=0.3, seed=42)
    b = vge.build_synthetic_path(200, phi=0.3, seed=42)
    c = vge.build_synthetic_path(200, phi=0.3, seed=43)
    assert a == b
    assert a != c


def test_conditional_down_probability_known_answer():
    """A strictly descending path must give P(down|down) == 1.0."""
    descending = [100.0 - i for i in range(50)]
    out = vge.conditional_down_probability(descending)
    assert out["p_down_given_down"] == 1.0
    assert out["continuation"] == 1.0
    assert vge.conditional_down_probability([100.0, 101.0])["p_down_given_down"] == 0.5


# --- verdict logic / kill criteria -------------------------------------------


def _verdict(phi: float, **kw):
    prices = vge.build_synthetic_path(2000, phi=phi)
    return vge.analyse(series=GOLD_SERIES_15M, prices=prices, **kw)["verdict"]


def test_momentum_series_is_deployable_end_to_end():
    """The hypothesis case: real positive serial correlation + edge clears costs."""
    verdict = _verdict(0.30)
    assert verdict["deployable"] is True
    assert verdict["breaches"] == []
    assert verdict["net_ev_per_contract"] > 0.0
    assert verdict["reason"] == "PASS"


def test_random_walk_aborts_because_there_is_no_structure():
    """A fair coin must NOT be deployed: no serial correlation, no edge."""
    verdict = _verdict(0.0)
    assert verdict["deployable"] is False
    assert any("no_serial_correlation" in b for b in verdict["breaches"])


def test_mean_reverting_series_aborts_on_wrong_sign():
    """Mean reversion is the OPPOSITE trade and must never ship as 'continuation'."""
    verdict = _verdict(-0.30)
    assert verdict["deployable"] is False
    assert any("serial_correlation_wrong_sign" in b for b in verdict["breaches"])


def test_insufficient_observations_aborts():
    prices = vge.build_synthetic_path(40, phi=0.3)
    verdict = vge.analyse(series=GOLD_SERIES_15M, prices=prices)["verdict"]
    assert verdict["deployable"] is False
    assert any("insufficient_observations" in b for b in verdict["breaches"])


def test_fee_drag_vetoes_a_thin_edge():
    """A real edge whose gross edge is barely above cost must be killed."""
    verdict = _verdict(0.30, win_prob=0.52, entry_price=0.50)
    assert verdict["deployable"] is False
    assert any("fee_drag_too_high" in b for b in verdict["breaches"])


def test_settlement_delay_vetoes_a_late_determination_lockup():
    verdict = _verdict(0.30, settlement_delay_hours=500.0)
    assert verdict["deployable"] is False
    assert any("settlement_delay_too_long" in b for b in verdict["breaches"])


def test_analyse_report_is_json_serialisable():
    prices = vge.build_synthetic_path(500, phi=0.3)
    report = vge.analyse(series=GOLD_SERIES_15M, prices=prices)
    blob = json.dumps(report, sort_keys=True)
    assert "verdict" in json.loads(blob)


def test_benchmark_csv_drives_the_lead_lag_test(tmp_path):
    rng = np.random.default_rng(3)
    leader = np.exp(np.cumsum(rng.normal(0, 0.001, 300))) * 2000.0
    follower = np.concatenate(([leader[0]], leader[:-1]))
    path = tmp_path / "gc.csv"
    rows = ["close"] + [f"{v:.6f}" for v in leader]
    path.write_text("\n".join(rows), encoding="utf-8")
    loaded = vge.load_benchmark_csv(path)
    assert len(loaded) == 300
    report = vge.analyse(series=GOLD_SERIES_15M, prices=list(follower), benchmark=loaded)
    assert report["verdict"]["lead_lag"] is not None


# --- CLI ----------------------------------------------------------------------


def test_cli_exit_codes_track_the_verdict(capsys):
    """Exit 0 = deployable, exit 2 = kill-criteria breached."""
    assert vge.main(["--phi", "0.30", "--n", "1500"]) == 0
    capsys.readouterr()
    assert vge.main(["--phi", "0.00", "--n", "1500"]) == 2
    capsys.readouterr()


def test_cli_json_flag_emits_parseable_json(capsys):
    assert vge.main(["--phi", "0.30", "--n", "1500", "--json"]) in (0, 2)
    payload = json.loads(capsys.readouterr().out)
    assert payload["series"] == GOLD_SERIES_15M
    assert "verdict" in payload


def test_cli_live_falls_back_to_synthetic_when_the_exchange_is_unreachable(
    monkeypatch, capsys
):
    """A dead exchange must degrade to the synthetic path, never crash the audit."""
    import urllib.error

    def _boom(*_a, **_k):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(vge, "fetch_settlement_path", _boom)
    rc = vge.main(["--source", "live", "--phi", "0.30", "--n", "1200"])
    captured = capsys.readouterr()
    assert "falling back to synthetic" in captured.err
    assert rc in (0, 2)


def test_cli_shadow_records_nothing_unless_armed(tmp_path, capsys):
    ledger = tmp_path / "l.jsonl"
    rc = vge.main(["--phi", "0.30", "--n", "1200", "--shadow",
                   "--shadow-ledger", str(ledger)])
    out = capsys.readouterr().out
    assert "disarmed" in out
    assert not ledger.exists()
    assert rc in (0, 2)


def test_cli_shadow_arm_records_a_paper_call(tmp_path, capsys):
    ledger = tmp_path / "l.jsonl"
    state = tmp_path / "s.json"
    vge.main(["--phi", "0.30", "--n", "1200", "--shadow-arm",
              "--shadow-ledger", str(ledger), "--shadow-state", str(state)])
    capsys.readouterr()
    assert ledger.exists()
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["series"] == GOLD_SERIES_15M
    assert rows[0]["side"] == "no"
    assert json.loads(state.read_text(encoding="utf-8"))["enabled"] is True


# --- shadow training (never trades) ------------------------------------------


def test_shadow_records_nothing_while_disarmed(tmp_path):
    trainer = GoldShadowTrainer(
        ledger_path=tmp_path / "l.jsonl", state_path=tmp_path / "s.json"
    )
    assert trainer.enabled is False
    assert (
        trainer.record(
            ticker="T",
            series=GOLD_SERIES_15M,
            side="no",
            entry_price=0.5,
            model_prob=0.6,
            market_prob=0.5,
        )
        is None
    )
    assert trainer.score().n == 0


def test_shadow_arm_record_grade_score_roundtrip(tmp_path):
    trainer = GoldShadowTrainer(
        ledger_path=tmp_path / "l.jsonl", state_path=tmp_path / "s.json"
    )
    trainer.arm(on=True)
    assert trainer.enabled is True
    call = trainer.record(
        ticker="KXGOLD15M-X",
        series=GOLD_SERIES_15M,
        side="no",
        entry_price=0.55,
        model_prob=0.62,
        market_prob=0.55,
        call_id="c1",
    )
    assert call is not None and call.call_id == "c1"
    assert trainer.grade("c1", 1.0) is True
    score = trainer.score()
    assert score.n == 1 and score.graded == 1 and score.hit_rate == 1.0
    # A second grade for an unknown id must be a no-op, not an append.
    assert trainer.grade("nope", 0.0) is False


def test_shadow_ledger_is_last_write_wins_and_survives_a_corrupt_tail(tmp_path):
    ledger = GoldShadowLedger(tmp_path / "l.jsonl")
    trainer = GoldShadowTrainer(
        ledger_path=tmp_path / "l.jsonl", state_path=tmp_path / "s.json"
    )
    trainer.arm(on=True)
    trainer.record(
        ticker="T",
        series=GOLD_SERIES_15M,
        side="no",
        entry_price=0.5,
        model_prob=0.6,
        market_prob=0.5,
        call_id="dup",
    )
    trainer.grade("dup", 1.0)
    with ledger.path.open("a", encoding="utf-8") as fh:
        fh.write('{"broken": ')  # torn tail row from a killed process
    loaded = ledger.load()
    assert len(loaded) == 1
    assert loaded[0].outcome == 1.0


def test_shadow_callback_passthrough_and_arm(tmp_path):
    trainer = GoldShadowTrainer(
        ledger_path=tmp_path / "l.jsonl", state_path=tmp_path / "s.json"
    )
    # A foreign console payload must pass straight through untouched.
    assert trainer.handle_callback("w_cfg:on:ADMIN") == ("", False)
    assert trainer.handle_callback("garbage") == ("", False)
    assert trainer.handle_callback(f"{GOLD_CALLBACK_PREFIX}on") == ("arm", True)
    assert trainer.enabled is True
    assert trainer.handle_callback(f"{GOLD_CALLBACK_PREFIX}off") == ("disarm", True)
    assert trainer.enabled is False
    assert trainer.handle_callback(f"{GOLD_CALLBACK_PREFIX}score") == ("score", True)


def test_shadow_button_payloads_fit_the_telegram_limit(tmp_path):
    """Telegram rejects callback_data >= 64 BYTES; every button must fit."""
    trainer = GoldShadowTrainer(
        ledger_path=tmp_path / "l.jsonl", state_path=tmp_path / "s.json"
    )
    for row in trainer.arm_button()["inline_keyboard"]:
        for button in row:
            assert len(button["callback_data"].encode("utf-8")) < 64
            assert button["callback_data"].startswith(GOLD_CALLBACK_PREFIX)


def test_shadow_calibration_is_identity_until_enough_graded_calls(tmp_path):
    trainer = GoldShadowTrainer(
        ledger_path=tmp_path / "l.jsonl", state_path=tmp_path / "s.json"
    )
    trainer.arm(on=True)
    for i in range(5):
        trainer.record(
            ticker=f"T{i}",
            series=GOLD_SERIES_15M,
            side="no",
            entry_price=0.5,
            model_prob=0.60,
            market_prob=0.5,
            call_id=f"c{i}",
        )
        trainer.grade(f"c{i}", 1.0)
    # Fewer than the calibration floor -> the raw probability passes through.
    assert trainer.calibrate(0.60) == pytest.approx(0.60, abs=1e-12)
    assert trainer.score().calibrated is False


def test_fit_platt_is_deterministic():
    from btc_edge.gold.gold_shadow import fit_platt

    probs = [0.6, 0.4, 0.7, 0.3, 0.55, 0.45] * 8
    outs = [1.0, 0.0, 1.0, 0.0, 1.0, 0.0] * 8
    assert fit_platt(probs, outs) == fit_platt(probs, outs)
    assert fit_platt([], []) == (1.0, 0.0)
    assert fit_platt([0.5], [1.0, 0.0]) == (1.0, 0.0)  # length mismatch


def test_kill_criteria_defaults_are_the_documented_ones():
    crit = KillCriteria()
    assert crit.min_observations == 200
    assert crit.min_vr_z == pytest.approx(1.96)
    assert crit.max_hurst == pytest.approx(0.65)
    assert crit.min_hurst == pytest.approx(0.35)
    assert crit.max_fee_drag_pct == pytest.approx(35.0)
    assert crit.max_settlement_delay_hours == pytest.approx(168.0)


def test_evaluate_gold_edge_exposes_a_reason_property():
    """The raw verdict object must summarise PASS / breach reasons for the operator."""
    returns = _ar1(2000, 0.35)
    ok = evaluate_gold_edge(
        series=GOLD_SERIES_15M,
        returns=returns,
        win_prob=0.60,
        entry_price=0.50,
        settlement_delay_hours=5.0,
    )
    assert ok.deployable is True
    assert ok.reason == "PASS"
    assert ok.breaches == ()

    bad = evaluate_gold_edge(
        series=GOLD_SERIES_15M,
        returns=returns,
        win_prob=0.60,
        entry_price=0.50,
        settlement_delay_hours=999.0,
    )
    assert bad.deployable is False
    assert "settlement_delay_too_long" in bad.reason


def test_http_json_refuses_non_approved_origins(monkeypatch):
    """SSRF guard: only the pinned HTTPS exchange origin may ever be fetched."""
    for hostile_base in (
        "http://api.elections.kalshi.com/trade-api/v2",  # downgraded to HTTP
        "https://api.elections.kalshi.com.evil.test/v2",  # look-alike domain
        "file:///etc/passwd",  # local file read
    ):
        monkeypatch.setattr(vge, "KALSHI_PUBLIC_BASE", hostile_base)
        with pytest.raises(ValueError, match="refusing non-approved URL"):
            vge._http_json("/markets")


# --- Section 1 additions: binary Markov gate + driftless Bachelier pricer -------


def test_fisher_exact_two_sided_matches_the_empirical_section1_table():
    """The live KXGOLD15M transition table must reproduce the Section 1 p-value."""
    assert _fisher_exact_two_sided(1133, 1079, 1079, 1030) == pytest.approx(0.9757, abs=2e-3)


def test_fisher_exact_two_sided_is_transpose_symmetric():
    """Swapping rows and columns must not change a two-sided p-value."""
    assert _fisher_exact_two_sided(3, 12, 15, 40) == pytest.approx(
        _fisher_exact_two_sided(3, 15, 12, 40)
    )


def test_fisher_exact_two_sided_extremes():
    """A balanced table is uninformative (p=1); a separated table is decisive."""
    assert _fisher_exact_two_sided(1, 1, 1, 1) == pytest.approx(1.0)
    assert _fisher_exact_two_sided(50, 1, 1, 50) < 1e-12


def test_binary_markov_separates_momentum_noise_and_mean_reversion():
    """The gate must fire on momentum, stay quiet on noise, and flag alternation."""
    momentum = binary_markov(_ar1(2000, 0.35))
    assert momentum is not None
    assert momentum.continuation is True
    assert momentum.edge > 0.20
    assert momentum.fisher_p < 1e-6

    noise = binary_markov(_ar1(2000, 0.0))
    assert noise is not None
    assert noise.fisher_p > 0.05  # no detectable state memory

    mean_rev = binary_markov(_ar1(2000, -0.35))
    assert mean_rev is not None
    assert mean_rev.continuation is False
    assert mean_rev.edge < -0.20


def test_binary_markov_returns_none_on_degenerate_series():
    """With no down (or no up) state the 2x2 table is undefined, not zero."""
    assert binary_markov(np.full(50, 0.5)) is None
    assert binary_markov(np.full(50, -0.5)) is None
    assert binary_markov(np.zeros(4)) is None  # too short


def test_binary_markov_excludes_flat_windows_from_the_state_machine():
    """A flat window is not a state; it must be dropped, not counted as 'up'."""
    nonzero = np.array([0.1, -0.1] * 30)
    interleaved = np.array([0.1, 0.0, -0.1, 0.0] * 30)
    a = binary_markov(nonzero)
    b = binary_markov(interleaved)
    assert a is not None and b is not None
    assert a.table == b.table  # the flat windows changed nothing
    assert a.table == (0, 29, 30, 0)


def test_bachelier_digital_is_exactly_half_at_the_money_for_every_tau():
    """ATM value is 0.50 at any tau -- this is NOT a theta model."""
    for tau in (0.25, 0.05, 0.001):
        assert bachelier_digital(
            spot=4000.0, strike=4000.0, sigma=5.0, tau_hours=tau
        ) == pytest.approx(0.5)
        assert bachelier_z(spot=4000.0, strike=4000.0, sigma=5.0, tau_hours=tau) == 0.0


def test_bachelier_digital_sign_and_convergence():
    """In the money -> >0.5 and converges to 1 as tau shrinks; OTM -> <0.5."""
    rich = bachelier_digital(spot=4020.0, strike=4000.0, sigma=5.0, tau_hours=0.25)
    poor = bachelier_digital(spot=3980.0, strike=4000.0, sigma=5.0, tau_hours=0.25)
    assert rich > 0.5 > poor
    assert rich == pytest.approx(1.0 - poor)  # symmetry
    collapsing = bachelier_digital(spot=4020.0, strike=4000.0, sigma=5.0, tau_hours=1e-6)
    assert collapsing > 0.999


def test_bachelier_z_equals_spot_distance_over_sigma_sqrt_tau():
    """z must equal the closed form exactly."""
    assert bachelier_z(
        spot=4010.0, strike=4000.0, sigma=4.0, tau_hours=0.25
    ) == pytest.approx(10.0 / (4.0 * 0.5))


def test_bachelier_profile_atm_is_flat_and_itm_converges():
    """The ATM row is pinned at 0.50; an in-the-money row climbs toward 1."""
    flat = bachelier_profile(spot=4000.0, strike=4000.0, sigma=5.0, tau_hours=0.25)
    assert all(p.fair_value == pytest.approx(0.5) for p in flat)
    itm = bachelier_profile(spot=4002.0, strike=4000.0, sigma=5.0, tau_hours=0.25)
    assert itm[-1].fair_value > itm[0].fair_value


def test_realized_sigma_is_expressed_per_sqrt_hour():
    """sigma is per sqrt(hour), so a 1h bar implies exactly half a 15m bar."""
    returns = _ar1(4000, 0.0, sigma=0.01)
    quarter = realized_sigma(returns, bar_hours=0.25)
    hourly = realized_sigma(returns, bar_hours=1.0)
    assert quarter == pytest.approx(2.0 * hourly)


def test_evaluate_gold_edge_breaches_when_markov_persistence_is_below_breakeven():
    """A statistically real continuation edge is vetoed if it cannot pay the fee."""
    returns = _ar1(2000, 0.35)  # P(D|D)=0.6546, but entry 0.70 -> breakeven ~0.73
    verdict = evaluate_gold_edge(
        series=GOLD_SERIES_15M,
        returns=returns,
        win_prob=0.80,
        entry_price=0.70,
        settlement_delay_hours=5.0,
    )
    assert verdict.deployable is False
    assert "markov_below_breakeven" in verdict.reason


def test_evaluate_gold_edge_markov_gate_blocks_pure_noise():
    """With no state memory the lane must abort even at a high headline win_prob."""
    verdict = evaluate_gold_edge(
        series=GOLD_SERIES_15M,
        returns=_ar1(2000, 0.0),
        win_prob=0.60,
        entry_price=0.50,
        settlement_delay_hours=5.0,
    )
    assert verdict.deployable is False
    assert "markov_dependence_insignificant" in verdict.reason
    assert verdict.markov is not None


# --- Section 2 additions: separated dependence/economics reporting ---------------


def test_wilson_interval_brackets_the_point_estimate():
    """A Wilson interval must contain phat and narrow as n grows."""
    lo, hi = wilson_interval(512, 1000)
    assert lo < 0.512 < hi
    lo2, hi2 = wilson_interval(5120, 10000)
    assert (hi2 - lo2) < (hi - lo)  # 10x the data, tighter interval
    assert wilson_interval(0, 0) == (0.0, 1.0)


def test_wilson_lower_bound_is_below_the_point_estimate():
    """The one-sided lower bound is strictly below phat whenever n is finite."""
    for k, n in ((512, 1000), (1133, 2212), (1, 20)):
        lb = wilson_lower_bound(k, n)
        assert lb < k / n
        assert lb >= 0.0


def test_binom_tail_p_is_exact_at_the_boundary():
    """P(X>=n|p0) == p0**n and P(X>=0|p0) == 1."""
    assert binom_tail_p(0, 10, 0.5) == pytest.approx(1.0)
    assert binom_tail_p(10, 10, 0.5) == pytest.approx(0.5**10, rel=1e-9)
    assert binom_tail_p(5, 4, 0.5) == 0.0
    # symmetric at p0=0.5 for the median split
    assert binom_tail_p(6, 10, 0.5) == pytest.approx(0.376953125, rel=1e-9)


def test_binom_tail_p_flags_a_win_rate_above_breakeven():
    """A 55% win rate over 2000 bets must clear a 0.52 breakeven decisively."""
    assert binom_tail_p(1100, 2000, 0.52) < 0.05   # 55% clears 52%
    assert binom_tail_p(1024, 2000, 0.52) > 0.40   # 51.2% does not


def test_diff_proportions_ci_contains_zero_for_the_real_table():
    """The real KXGOLD15M table's P(D|D)-P(D|U) interval must straddle zero."""
    lo, hi = diff_proportions_ci(1133, 2212, 1079, 2109)
    assert lo < 0.0 < hi, (lo, hi)
    # and the interval must be tight enough to exclude a large effect
    assert hi < 0.06 and lo > -0.06


def test_holm_adjust_is_monotone_and_bounded():
    """Holm must never lower a p-value below its raw value or exceed 1."""
    raw = [0.001, 0.02, 0.04, 0.5]
    adj = holm_adjust(raw)
    assert all(0.0 <= a <= 1.0 for a in adj)
    assert all(a >= r for a, r in zip(adj, raw, strict=True))
    assert adj[0] == pytest.approx(0.004)  # smallest * 4, step-down


def test_markov_report_separates_the_two_questions():
    """dependence_p and economics_p must be different numbers for the real table."""
    mk = binary_markov(_ar1(2000, 0.0))
    assert mk is not None
    rep = markov_report(mk, breakeven=0.53)
    assert rep.dependence_p == pytest.approx(mk.fisher_p)
    # the economics question is "does the win rate clear 0.53?", a different tail
    assert rep.economics_p != rep.dependence_p
    assert 0.0 <= rep.economics_p <= 1.0
    assert rep.unconditional_down_ci[0] <= rep.unconditional_down <= rep.unconditional_down_ci[1]


def test_markov_gate_rejects_a_point_estimate_that_clears_breakeven():
    """The core reporting fix: a point estimate above breakeven must NOT pass when
    its 95% lower bound sits below breakeven."""
    noise = _ar1(2000, 0.0)
    mk = binary_markov(noise)
    assert mk is not None
    rep = markov_report(mk, breakeven=0.53)
    assert rep.win_rate > 0.53       # point estimate clears the bar
    assert rep.win_rate_lb95 < 0.53  # ...but the lower bound does not
    verdict = evaluate_gold_edge(
        series=GOLD_SERIES_15M,
        returns=noise,
        win_prob=0.60,
        entry_price=0.50,
        settlement_delay_hours=5.0,
    )
    assert verdict.deployable is False
    assert "markov_below_breakeven" in verdict.reason
    assert verdict.markov_report is not None


def test_verdict_reports_raw_and_holm_adjusted_p_values():
    """Every gate's raw p-value must be reported alongside its Holm adjustment."""
    verdict = evaluate_gold_edge(
        series=GOLD_SERIES_15M,
        returns=_ar1(2000, 0.0),
        win_prob=0.60,
        entry_price=0.50,
        settlement_delay_hours=5.0,
    )
    raw = dict(verdict.gate_p_raw)
    adj = dict(verdict.gate_p_adjusted)
    assert set(raw) == set(adj)
    assert "markov_dependence" in raw and "markov_economics" in raw
    for k in raw:
        assert adj[k] >= raw[k] - 1e-12

