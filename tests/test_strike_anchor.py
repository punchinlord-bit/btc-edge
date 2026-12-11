"""Deterministic tests for exact, immutable strike-anchor resolution.

Covers the reported failure (an anchor of ``47592.13`` when the true window-open
price was ``47575.74``) plus the full failure matrix: late/jittered ticks,
out-of-order ticks, feed gaps at ``t0``, restart mid-window, and duplicate/replay
events.
"""

from __future__ import annotations

from btc_edge.features.indicators import time_weighted_average
from btc_edge.features.strike_anchor import (
    AnchorSource,
    ResolutionMode,
    StrikeAnchorResolver,
    StrikeAnchorStore,
    price_at_t0,
    window_id_for,
)

#: a real 15m boundary (1800000000 / 900 == 2000000 exactly)
T0 = 1_800_000_000.0
TRUE_START = 47575.74     # price printed AT t0
REPORTED_ANCHOR = 47592.13  # what the graph showed


def _path(ts: float) -> float:
    """BTC path: flat at TRUE_START to t0, then a steady rise for 40s, then flat.

    Chosen so that a 60s TWAP evaluated 75s *after* t0 (i.e. a late rollover
    detection) reproduces the reported 47592.13, while the true t0 print is
    47575.74.
    """
    offset = ts - T0
    if offset <= 0:
        return TRUE_START
    return TRUE_START + 0.4711 * min(offset, 40.0)


def _ticks(start: float, end: float, step: float = 1.0) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    ts = start
    while ts <= end + 1e-9:
        out.append((ts, round(_path(ts), 2)))
        ts += step
    return out


# --------------------------------------------------------------------------- #
# The reported case: 47575.74 (true open) vs 47592.13 (what the graph drew)
# --------------------------------------------------------------------------- #
def test_reported_offset_case_old_mechanism_reproduces_the_drift():
    """Documents the bug: a late-detected 60s TWAP straddles/ignores t0."""
    ticks = _ticks(T0 - 70, T0 + 90)

    # OLD behaviour: trailing 60s TWAP evaluated at the (late) detection instant.
    old_anchor = time_weighted_average(ticks, 60.0, T0 + 75)
    assert old_anchor is not None
    # It lands on the reported graph value ...
    assert abs(old_anchor - REPORTED_ANCHOR) < 1.0, old_anchor
    # ... and is materially wrong versus the true open print.
    assert old_anchor - TRUE_START > 10.0


def test_reported_offset_case_new_mechanism_is_exact():
    """The fix: resolve the print AT t0, so the anchor is exactly 47575.74."""
    ticks = _ticks(T0 - 70, T0 + 90)
    price, ts, source, samples, mode = price_at_t0(ticks, T0)

    assert price == TRUE_START
    assert source is AnchorSource.EXACT_TICK
    assert mode is ResolutionMode.LOCKED
    assert ts == T0
    assert samples == len(ticks)
    # and it is NOT the drifted value
    assert price != REPORTED_ANCHOR


# --------------------------------------------------------------------------- #
# price_at_t0: exact / jitter / late / out-of-order / gap
# --------------------------------------------------------------------------- #
def test_sub_epsilon_tick_counts_as_the_exact_open():
    """A tick 0.3s from t0 is within epsilon -> it IS the open print (1s cadence)."""
    ticks = [(T0 - 0.3, 47575.74), (T0 + 2.0, 47580.0)]
    price, ts, source, _n, mode = price_at_t0(ticks, T0)
    assert price == 47575.74
    assert ts == T0 - 0.3
    assert source is AnchorSource.EXACT_TICK
    assert mode is ResolutionMode.LOCKED


def test_prior_tick_used_when_no_print_within_epsilon():
    """Clock skew beyond epsilon: fall back to the last print at/just before t0."""
    ticks = [(T0 - 2.0, 47575.74), (T0 + 2.0, 47580.0)]
    price, ts, source, _n, mode = price_at_t0(ticks, T0)
    assert price == 47575.74
    assert ts == T0 - 2.0
    assert source is AnchorSource.PRIOR_TICK
    assert mode is ResolutionMode.LOCKED


def test_late_tick_after_t0_used_when_no_prior():
    """A brief feed gap at t0 falls forward to the first print after it."""
    ticks = [(T0 + 1.2, 47576.10), (T0 + 2.2, 47576.90)]
    price, ts, source, _n, mode = price_at_t0(ticks, T0)
    assert price == 47576.10
    assert ts == T0 + 1.2
    assert source is AnchorSource.NEAREST_TICK
    assert mode is ResolutionMode.LOCKED


def test_out_of_order_ticks_are_sorted_before_selection():
    """Ticks arriving out of order must not change which print is 'at t0'."""
    ordered = [(T0 - 1.0, 1.0), (T0, TRUE_START), (T0 + 1.0, 47592.13)]
    shuffled = [(T0 + 1.0, 47592.13), (T0, TRUE_START), (T0 - 1.0, 1.0)]
    assert price_at_t0(ordered, T0)[:3] == price_at_t0(shuffled, T0)[:3]
    assert price_at_t0(shuffled, T0)[0] == TRUE_START


def test_gap_at_t0_beyond_tolerance_is_not_usable():
    """No tick near t0 -> STALE/PENDING; the caller must not draw a strike."""
    ticks = [(T0 - 120.0, 47000.0), (T0 + 120.0, 48000.0)]
    price, ts, _src, _n, mode = price_at_t0(ticks, T0)
    assert price is not None          # reported for diagnostics
    assert ts is not None
    assert mode in (ResolutionMode.STALE, ResolutionMode.PENDING)


def test_empty_ticks_pending():
    assert price_at_t0([], T0) == (None, None, None, 0, ResolutionMode.PENDING)


def test_junk_prices_are_ignored():
    """None / 0 / negative / NaN / non-numeric prices never become the anchor."""
    ticks = [
        (T0, None),            # type: ignore[list-item]
        (T0, 0.0),
        (T0, -5.0),
        (T0, float("nan")),
        (T0, "oops"),          # type: ignore[list-item]
        (T0, TRUE_START),
    ]
    price, _ts, source, _n, mode = price_at_t0(ticks, T0)  # type: ignore[arg-type]
    assert price == TRUE_START
    assert source is AnchorSource.EXACT_TICK
    assert mode is ResolutionMode.LOCKED


def test_exact_epsilon_prefers_closest_print():
    """Two prints within epsilon -> the one nearest t0 wins (deterministic)."""
    ticks = [(T0 - 0.4, 47570.00), (T0 + 0.2, TRUE_START)]
    price, ts, _src, _n, _mode = price_at_t0(ticks, T0)
    assert price == TRUE_START
    assert ts == T0 + 0.2


# --------------------------------------------------------------------------- #
# Resolver: provenance, locking, and idempotency
# --------------------------------------------------------------------------- #
def _resolver(store=None, now=0.0) -> StrikeAnchorResolver:
    return StrikeAnchorResolver(store=store, now_fn=lambda: now)


def test_window_id_is_stable_and_series_scoped():
    assert window_id_for("KXBTC15M", T0) == "KXBTC15M:1800000000"
    assert window_id_for("kxbtc15m", T0) == "KXBTC15M:1800000000"
    assert window_id_for("KXETH15M", T0) != window_id_for("KXBTC15M", T0)


def test_resolver_requires_floor_strike_without_fallback():
    """Without floor_strike the resolver returns PENDING — never a tick/spot anchor."""
    r = _resolver()
    anchor = r.resolve(t0=T0, ticks=_ticks(T0 - 70, T0 + 90), spot=REPORTED_ANCHOR,
                       now=T0 + 90)
    assert anchor.anchor_price is None
    assert anchor.resolution_mode is ResolutionMode.PENDING
    assert anchor.is_locked is False
    assert anchor.usable is False
    assert anchor.window_id == "KXBTC15M:1800000000"
    payload = anchor.as_payload()
    for key in ("window_id", "anchor_price", "anchor_ts", "source",
                "resolution_mode", "locked", "usable", "t0"):
        assert key in payload
    assert payload["anchor_price"] is None
    assert payload["usable"] is False


def test_lock_is_immutable_against_late_ticks():
    """Once locked by floor_strike, a later (drifting) tick can never move the strike."""
    r = _resolver()
    first = r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0)
    assert first.anchor_price == TRUE_START

    # 90s later a different floor arrives with drifted ticks — re-resolving must NOT change it.
    later = r.resolve(t0=T0, kalshi_floor=REPORTED_ANCHOR, ticks=_ticks(T0 - 70, T0 + 90),
                      now=T0 + 90)
    assert later.anchor_price == TRUE_START
    assert later is first or later.anchor_price == first.anchor_price
    assert later.anchor_ts == T0


def test_duplicate_and_replay_events_are_idempotent():
    store = StrikeAnchorStore(":memory:")
    r = _resolver(store=store)
    a = r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0 + 5)
    b = r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0 + 5)   # exact replay
    c = r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0 + 5)   # duplicate delivery
    assert a.anchor_price == b.anchor_price == c.anchor_price == TRUE_START
    assert store.count() == 1                        # one row per window
    store.close()


def test_restart_mid_window_reuses_persisted_lock(tmp_path):
    """A process restart must NOT recompute the anchor from the restart instant."""
    path = str(tmp_path / "anchors.db")
    store1 = StrikeAnchorStore(path)
    r1 = _resolver(store=store1)
    original = r1.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0)
    assert original.anchor_price == TRUE_START
    store1.close()

    # ---- process restart: fresh resolver, empty in-memory history ----
    store2 = StrikeAnchorStore(path)
    r2 = _resolver(store=store2, now=T0 + 600)
    # mid-window restart: a different floor arrives, the persisted lock must win.
    recovered = r2.resolve(t0=T0, kalshi_floor=REPORTED_ANCHOR, now=T0 + 600)
    assert recovered.anchor_price == TRUE_START      # persisted lock wins
    assert recovered.anchor_ts == T0
    assert recovered.is_locked is True
    store2.close()


def test_no_cross_window_carryover():
    """A new window with no data must never inherit the previous window's price."""
    r = _resolver()
    r.resolve(t0=T0, ticks=_ticks(T0 - 5, T0), now=T0)
    next_t0 = T0 + 900
    pending = r.resolve(t0=next_t0, ticks=[], spot=None, now=next_t0 + 5)
    assert pending.window_id == window_id_for("KXBTC15M", next_t0)
    assert pending.window_id != window_id_for("KXBTC15M", T0)
    assert pending.anchor_price is None or pending.usable is False
    assert pending.is_locked is False


def test_pending_never_resolves_from_a_tick_or_spot():
    """A missing floor_strike stays PENDING even when ticks/spot arrive later."""
    r = _resolver()
    pending = r.resolve(t0=T0, ticks=[], spot=None, now=T0)
    assert pending.usable is False and pending.is_locked is False

    still_pending = r.resolve(t0=T0, ticks=[(T0 + 0.4, TRUE_START)], now=T0 + 1)
    assert still_pending.usable is False
    assert still_pending.anchor_price is None
    assert still_pending.is_locked is False


def test_kalshi_floor_is_authoritative_and_wins():
    r = _resolver()
    anchor = r.resolve(t0=T0, ticks=[(T0, 99999.0)], kalshi_floor=47575.74, now=T0)
    assert anchor.anchor_price == 47575.74
    assert anchor.source is AnchorSource.KALSHI_FLOOR
    assert anchor.resolution_mode is ResolutionMode.AUTHORITATIVE
    assert anchor.usable is True


def test_spot_is_never_a_strike_fallback():
    """Live spot (near or far from the open) is NEVER used as the strike."""
    near = _resolver(now=T0 + 2).resolve(t0=T0, ticks=[], spot=47580.0, spot_ts=T0 + 2)
    assert near.usable is False
    assert near.resolution_mode is ResolutionMode.PENDING

    far = _resolver(now=T0 + 600).resolve(t0=T0, ticks=[], spot=REPORTED_ANCHOR,
                                          spot_ts=T0 + 600)
    assert far.usable is False
    assert far.is_locked is False


def test_store_is_insert_or_ignore_immutable():
    store = StrikeAnchorStore(":memory:")
    r = _resolver(store=store)
    first = r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0)
    assert store.put(first) is False            # already present -> not overwritten
    row = store.get(first.window_id)
    assert row is not None and row.anchor_price == TRUE_START
    store.close()


def test_resolver_stats_track_lock_reuse():
    r = _resolver()
    r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0)
    r.resolve(t0=T0, kalshi_floor=TRUE_START, now=T0 + 5)
    stats = r.stats()
    assert stats["resolutions"] == 1        # only the first call did work
    assert stats["lock_hits"] == 1
    assert stats["locks"] == 1


# --------------------------------------------------------------------------- #
# Payload integration: the chart must render the anchor, not the forecast origin
# --------------------------------------------------------------------------- #
def _state(**kw):
    from types import SimpleNamespace

    base = dict(
        kalshi_market={}, open_strike=None, open_strike_anchor=None,
        model_prob={}, deepseek_prob=None, price_history=[], swarm={},
        btc_price=None, feed_updated_at=0.0, regime="UNKNOWN",
        news_sentiment=0.0, mode="live",
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_publisher_emits_locked_anchor_and_provenance():
    """The anchor is emitted with full provenance but is NEVER used as the strike.

    Zero-fallback contract: without a Kalshi ``floor_strike`` the window is PENDING,
    even though a tick-derived anchor exists. The anchor is diagnostic provenance only.
    """
    from btc_edge.dashboard.state_publisher import build_payload

    r = _resolver()
    anchor = r.resolve(t0=T0, ticks=_ticks(T0 - 5, T0 + 20), now=T0 + 20)
    payload = build_payload(_state(
        open_strike=anchor.anchor_price,
        open_strike_anchor=anchor.as_payload(),
        kalshi_market={"open_time": T0, "close_time": T0 + 900},
        btc_price=REPORTED_ANCHOR,
        price_history=_ticks(T0 - 5, T0 + 20),
    ))
    assert payload["strike"] is None                # no floor -> never the tick/spot anchor
    assert payload["strike_source"] == "none"
    assert payload["window_status"] == "pending"
    assert payload["strike_anchor"]["window_id"] == anchor.window_id
    assert payload["strike_anchor"]["locked"] is False
    assert payload["strike_anchor"]["anchor_price"] is None


def test_publisher_prefers_kalshi_floor_over_engine_anchor():
    from btc_edge.dashboard.state_publisher import build_payload

    r = _resolver()
    anchor = r.resolve(t0=T0, ticks=[(T0, TRUE_START)], now=T0)
    payload = build_payload(_state(
        open_strike_anchor=anchor.as_payload(),
        kalshi_market={"floor_strike": 47000.0, "open_time": T0, "close_time": T0 + 900},
    ))
    assert payload["strike"] == 47000.0
    assert payload["strike_source"] == "kalshi_floor"


def test_publisher_forecast_origin_is_labelled_and_not_the_strike():
    """The former ``anchor_price`` in the fan is the forecast ORIGIN, not the strike."""
    from btc_edge.dashboard.state_publisher import build_payload

    r = _resolver()
    anchor = r.resolve(t0=T0, ticks=_ticks(T0 - 5, T0), now=T0)
    history = _ticks(T0 - 5, T0 + 60)          # price has since moved up
    payload = build_payload(_state(
        open_strike_anchor=anchor.as_payload(),
        kalshi_market={"open_time": T0, "close_time": T0 + 900},
        btc_price=REPORTED_ANCHOR,
        price_history=history,
        model_prob={"kalshi": 0.6},
    ))
    fan = payload["forecast_fan"]
    assert fan is not None
    assert fan["anchor_kind"] == "forecast_origin"
    assert fan["origin_price"] == payload["candles"][-1]["p"]
    # the two anchors are now distinguishable and are NOT the same number
    assert payload["strike"] is None  # no floor -> no strike (never the tick anchor)
    assert fan["origin_price"] != payload["strike"]


def test_publisher_does_not_publish_an_unusable_anchor_as_strike():
    from btc_edge.dashboard.state_publisher import build_payload

    r = _resolver(now=T0 + 600)
    pending = r.resolve(t0=T0, ticks=[], spot=None, now=T0 + 600)
    payload = build_payload(_state(
        open_strike=None,
        open_strike_anchor=pending.as_payload(),
        kalshi_market={"open_time": T0, "close_time": T0 + 900},
    ))
    assert payload["strike"] is None
    assert payload["strike_source"] == "none"
    assert payload["window_status"] == "pending"
    assert payload["strike_anchor"]["usable"] is False


# --------------------------------------------------------------------------- #
# Wiring: TradingLoop._anchor_window_open publishes the locked anchor
# --------------------------------------------------------------------------- #
def _loop_stub(now: float):
    """A minimally-bound TradingLoop shim exposing the two methods under test."""
    from types import SimpleNamespace

    from btc_edge.execution.trading_loop import TradingLoop

    class _Stub:
        _strike_resolver = TradingLoop._strike_resolver
        _anchor_window_open = TradingLoop._anchor_window_open

        def __init__(self) -> None:
            self.state = SimpleNamespace(
                open_strike="sentinel", open_strike_anchor=None, kalshi_market={}
            )
            self._anchor_resolver = StrikeAnchorResolver(now_fn=lambda: now)

    return _Stub()


def test_loop_hook_clears_strike_without_floor_strike():
    """No floor_strike -> open_strike is None even when ticks/spot are present."""
    stub = _loop_stub(now=T0 + 5)
    stub._anchor_window_open(T0, _ticks(T0 - 5, T0 + 5), 47575.74, T0 + 5)

    assert stub.state.open_strike is None
    meta = stub.state.open_strike_anchor
    assert meta["window_id"] == "KXBTC15M:1800000000"
    assert meta["resolution_mode"] == "pending"
    assert meta["locked"] is False and meta["usable"] is False


def test_loop_hook_clears_strike_when_unresolvable():
    """No ticks and no fresh spot -> open_strike is cleared, not left stale."""
    stub = _loop_stub(now=T0 + 600)
    stub.state.open_strike = 12345.0  # a stale value from a previous window
    stub._anchor_window_open(T0, [], None, T0 + 600)

    assert stub.state.open_strike is None                       # not carried over
    assert stub.state.open_strike_anchor["usable"] is False
    assert stub.state.open_strike_anchor["locked"] is False


def test_loop_hook_prefers_venue_floor_strike():
    stub = _loop_stub(now=T0)
    stub.state.kalshi_market = {"floor_strike": 47575.74}
    stub._anchor_window_open(T0, [(T0, 99999.0)], 99999.0, T0)

    assert stub.state.open_strike == 47575.74
    assert stub.state.open_strike_anchor["source"] == "kalshi_floor"
    assert stub.state.open_strike_anchor["resolution_mode"] == "authoritative"
