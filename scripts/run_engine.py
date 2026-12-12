"""BTC-Edge live engine entry point.

Loads configuration, initializes the database, wires connectors (when API keys
are present), starts the safety watchdog + the news-intelligence loop, and serves
the FastAPI dashboard. Live-only: orders route to the exchange when
``ALLOW_LIVE_TRADING == "TRUE"`` (paper mode removed).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import sys
import time
from typing import Any

# --- Windows console hardening (UTF-8) -------------------------------------
# ``pythonw.exe`` — used by the Windows scheduled task so the engine has NO
# console — leaves ``sys.stdout``/``sys.stderr`` as None. Every ``print`` would
# then raise ``AttributeError`` and ``logging.basicConfig`` would fail on emit.
# Rebind them to the same append-only files the watchdog uses BEFORE anything
# writes, so a headless boot still leaves a complete evidence trail on disk.
# (A plain ``python.exe`` boot keeps its inherited handles and skips this.)
# ``buffering=1`` is line buffering: without it a kill loses the last buffered
# lines, which is exactly why the previous silent death left no traceback.
if sys.stdout is None:  # pragma: no cover - pythonw-only path
    sys.stdout = open(  # noqa: SIM115
        "server_out.txt", "a", encoding="utf-8", errors="replace", buffering=1
    )
if sys.stderr is None:  # pragma: no cover - pythonw-only path
    sys.stderr = open(  # noqa: SIM115
        "server_err.txt", "a", encoding="utf-8", errors="replace", buffering=1
    )

# The engine prints dozens of emoji status lines (the 🟢/🔴 wallet summaries,
# asset tags, whale cards, lane banners). On a cp1252 console a single ``print``
# of 🟢 raises ``UnicodeEncodeError: 'charmap' codec can't encode character
# '\U0001f7e2'``. That exception used to abort the ENTIRE KingsPicks startup
# block before ``DiscordKingsListener`` was constructed, silently killing the
# Discord→Telegram whale bridge (the "listener picked up no calls" outage).
# Force UTF-8 with ``errors="replace"`` so no emoji can ever take the engine down.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        with contextlib.suppress(Exception):  # hardening must never block startup
            _stream.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv

# ruff: noqa: E402  (load_dotenv must run before the btc_edge imports below)
# override=True: .env is the source of truth, so a stale placeholder in the process
# env (e.g. TELEGRAM_BOT_TOKEN=y) can never silently shadow the real value again.
load_dotenv(override=True)

from btc_edge.config import load_settings
from btc_edge.connectors.news_scraper import NewsScraper
from btc_edge.db.session import Database
from btc_edge.execution.killswitch import KillSwitch
from btc_edge.execution.trading_loop import TradingLoop
from btc_edge.features.sentiment_analyzer import SentimentAnalyzer
from btc_edge.ml.self_healing_filter import NewsIntelligence, SelfHealingFilter
from btc_edge.web.app import (
    _registry,
    app,
    engine_state,
    get_ops_monitor,
    set_ollama_gate,
    set_ops_probes,
    set_trading_loop,
)
from btc_edge.web.live_feed import LiveMarketFeed

#: Strong references to fire-and-forget tasks. ``asyncio`` only keeps a weak
#: reference to a scheduled task, so an un-referenced onboarding coroutine can be
#: garbage-collected mid-flight — which is exactly how a "the DM never arrived"
#: bug looks in production. Holding them here keeps the startup push alive.
_CONSOLE_TASKS: list[Any] = []

#: Module logger for the startup path. ``logger`` was referenced by the embedded
#: anchor15 collector branch (line ~953) but never defined — a latent NameError
#: that would fire the moment ``ANCHOR15_EMBEDDED_COLLECTOR`` was enabled.
logger = logging.getLogger("run_engine")


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx/httpcore log EVERY request at INFO, which ballooned server_err.txt
    # to ~700 MB and can wedge the event loop writing to a slow disk. Keep only
    # warnings so the trading loops stay visible without the transport spam.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # Low-volume, size-capped file log for Discord delivery only (boot bindings,
    # failures, dead-letters). pythonw has no console, so without this the
    # binding report would be invisible.
    try:
        from logging.handlers import RotatingFileHandler
        from pathlib import Path

        Path("logs").mkdir(exist_ok=True)
        fh = RotatingFileHandler("logs/discord_streams.log", maxBytes=2_000_000,
                                 backupCount=2, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        for name in ("btc_edge.discord_streams", "discord_streams", "btc_edge.discord_transport"):
            logging.getLogger(name).addHandler(fh)
    except Exception:  # noqa: BLE001 - logging setup must never stop the engine
        pass


def _install_crash_handlers(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Capture a full traceback on ANY fatal failure instead of dying silently.

    ``faulthandler`` dumps the stack on native faults (access violation /
    segfault / SIGFPE) and on SIGTERM — exactly the failures that otherwise kill
    the process with NO traceback (the "silent death" symptom). The
    ``excepthook`` / ``threading.excepthook`` / asyncio handler capture
    Python-level unhandled errors with full context. Every path writes a
    ``[CRASH:<kind>:<timestamp>]`` record to a dedicated, line-buffered file
    handle on ``server_err.txt`` and flushes immediately, so a hard kill cannot
    lose the evidence.
    """
    import faulthandler
    import signal
    import threading
    import traceback

    # A dedicated file handle (NOT ``sys.stderr``, which can be None under
    # pythonw or a buffered pipe). ``buffering=1`` is line buffering: each line
    # hits the OS on the newline, and every write is explicitly flushed below, so
    # a kill can never drop the final traceback — the exact reason earlier silent
    # deaths left nothing in the log.
    _crash_fh = None
    try:
        _crash_fh = open(  # noqa: SIM115 - kept open for the process lifetime
            "server_err.txt", "a", encoding="utf-8", errors="replace", buffering=1
        )
    except Exception:  # noqa: BLE001 - diagnostics must never block startup
        _crash_fh = None

    try:
        faulthandler.enable(file=_crash_fh or sys.stderr)
        faulthandler.register(signal.SIGTERM, all_threads=True)
    except Exception:  # noqa: BLE001 - diagnostics must never block startup
        pass

    def _log_crash(kind: str, msg: str) -> None:
        try:
            logging.getLogger("run_engine.crash").error("%s:\n%s", kind, msg)
            stamped = f"[CRASH:{kind}:{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
            sys.stderr.write(stamped)
            sys.stderr.flush()
            if _crash_fh is not None:
                _crash_fh.write(stamped)
                _crash_fh.flush()
        except Exception:  # noqa: BLE001 - a dead stderr must not mask the crash
            pass

    def _excepthook(exc_type: Any, exc: BaseException, tb: Any) -> None:
        _log_crash(
            "UNHANDLED", "".join(traceback.format_exception(exc_type, exc, tb))
        )

    def _threadexcepthook(args: Any) -> None:
        _log_crash(
            "THREAD",
            "".join(
                traceback.format_exception(
                    type(args.exc_value), args.exc_value, args.exc_traceback
                )
            ),
        )

    sys.excepthook = _excepthook
    threading.excepthook = _threadexcepthook

    if loop is not None:

        def _async_handler(_loop: Any, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            _log_crash("ASYNC", context.get("message") or repr(exc))

        loop.set_exception_handler(_async_handler)


async def _news_loop(settings, intelligence: NewsIntelligence) -> None:
    """Periodically fetch + score news and refresh the live dashboard state."""
    log = logging.getLogger("news_loop")
    refresh = max(10, settings.news.refresh_seconds)
    while True:
        try:
            items = await intelligence.scraper.fetch()
            signals = intelligence.analyze_items(items)
            aggregate = intelligence.filter.aggregate(
                [(s.source, s.sentiment, s.confidence) for s in signals]
            )
            engine_state.news_sentiment = aggregate
            engine_state.news_headlines = [
                {"source": i.source, "title": i.title} for i in items[:8]
            ]
            log.info("News loop: %d items, sentiment %+.3f", len(items), aggregate)
        except Exception as exc:  # noqa: BLE001 - the loop must never die
            log.warning("News loop error: %s", exc)
        await asyncio.sleep(refresh)


_last_brain_report_ts = 0.0


async def _portfolio_loop(settings, engine_state, kalshi_client, poly_client, brain=None) -> None:
    """Periodically refresh REAL portfolio data (balances, fills, settlements,
    positions) from Kalshi + Polymarket and publish it to the dashboard."""
    global _last_brain_report_ts
    from btc_edge.execution.portfolio_poller import poll_kalshi, poll_polymarket

    log = logging.getLogger("portfolio_loop")
    # Kalshi fills/settlements are keyed by the SPECIFIC 15m market ticker
    # (e.g. KXBTC15M-26NOV021500-00), not the series ticker "KXBTC15M", so
    # filtering by the series returns nothing and the W/L scorecard reads 0/0.
    # Fetch ALL fills/settlements (this account only trades KXBTC15M anyway).
    ticker = None
    interval = max(5, int(getattr(settings, "portfolio_poll_seconds", 10) or 10))
    while True:
        recent: list = []
        open_pos: list = []
        totals = {
            "total_trades": 0.0,
            "total_notional_usd": 0.0,
            "total_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
        }
        if kalshi_client is not None:
            try:
                k = await poll_kalshi(kalshi_client, ticker=ticker)
                engine_state.wallet_balances["kalshi"] = k.balance
                engine_state.venue_stats["kalshi"] = k.venue_stats
                engine_state.kalshi_auth_status = k.auth_status
                if brain is not None:
                    vs = k.venue_stats or {}
                    brain.upsert_rollup("kalshi", {
                        "balance_usd": k.balance,
                        "wins": vs.get("wins", 0),
                        "losses": vs.get("losses", 0),
                        "total_pnl_usd": vs.get("pnl_usd", 0.0),
                    })
                recent.extend(k.recent_trades)
                open_pos.extend(k.open_positions)
                for key in totals:
                    totals[key] += k.trade_totals.get(key, 0.0)
            except Exception as exc:  # noqa: BLE001 - the loop must never die
                log.warning("Kalshi portfolio poll error: %s", exc)
        if poly_client is not None:
            try:
                p = await poll_polymarket(poly_client)
                engine_state.wallet_balances["polymarket"] = p.balance
                engine_state.venue_stats["polymarket"] = p.venue_stats
                if brain is not None:
                    vs = p.venue_stats or {}
                    brain.upsert_rollup("polymarket", {
                        "balance_usd": p.balance,
                        "wins": vs.get("wins", 0),
                        "losses": vs.get("losses", 0),
                        "total_pnl_usd": vs.get("pnl_usd", 0.0),
                    })
                recent.extend(p.recent_trades)
                open_pos.extend(p.open_positions)
                for key in totals:
                    totals[key] += p.trade_totals.get(key, 0.0)
            except Exception as exc:  # noqa: BLE001 - the loop must never die
                log.warning("Polymarket portfolio poll error: %s", exc)

        if recent:
            recent.sort(key=lambda t: float(t.get("ts") or 0.0))
            engine_state.recent_trades = recent[-100:]
        if open_pos:
            engine_state.open_positions = open_pos[-50:]
        engine_state.trade_totals = totals
        # Periodic "brain report": surface the real W/L + P&L scorecard in the logs
        # (in addition to the dashboard) so the bot's record is always visible.
        if time.time() - _last_brain_report_ts >= 60.0:
            _last_brain_report_ts = time.time()
            parts = []
            for _v in ("kalshi", "polymarket"):
                _vs = engine_state.venue_stats.get(_v, {}) or {}
                _w = int(_vs.get("wins", 0) or 0)
                _l = int(_vs.get("losses", 0) or 0)
                _tot = _w + _l
                _wr = (_w / _tot) if _tot else 0.0
                parts.append(
                    f"{_v}: {_w}W/{_l}L ({_wr:.0%}) PnL=${_vs.get('pnl_usd', 0.0):+.2f}"
                )
            log.info("brain report: %s", "  |  ".join(parts))
        await asyncio.sleep(interval)


def _deepseek_snapshot(state) -> dict[str, Any]:
    """Build a compact live snapshot for the DeepSeek oracle from engine state."""
    from btc_edge.features.indicators import (
        option_implied_prob,
        time_weighted_average,
        window_delta_pct,
    )

    spot = state.btc_price
    if spot is None:
        return {}
    ref = time_weighted_average(state.price_history, 60.0, time.time()) or spot
    open_price = state.open_strike or spot
    remaining = max(0.0, float(state.window_countdowns.get("15m", 900.0)))
    implied = 0.5
    kal = state.kalshi_market or {}
    return {
        "btc_price": spot,
        "window_open_price": open_price,
        "window_delta_pct": window_delta_pct(ref, open_price),
        "option_implied_prob": option_implied_prob(ref, open_price, implied, remaining),
        "news_sentiment": float(state.news_sentiment or 0.0),
        "time_remaining": remaining,
        "regime": state.regime,
        "contract_price": float(kal.get("prob_up") or 0.5),
        "recent_prices": [p for _, p in state.price_history[-40:] if p is not None],
    }


async def _reconciler_loop(settings, engine_state, kalshi_client) -> None:
    """Reconcile Kalshi AI vs human vs shadow — LOCAL LOG ONLY (no Telegram).

    TELEGRAM SPAM PURGE: this loop used to push an ``🤖 AI so far:`` scoreboard to
    Telegram every ~15 minutes whenever the numbers moved. That mid-day chatter is
    now silenced and consolidated into ONE daily brain digest
    (``TradingLoop._maybe_send_daily_digest``). The reconciled metrics are still
    published to ``engine_state.attribution`` for the dashboard and logged here.
    """
    from btc_edge.execution.reconciler import (
        KalshiReconciler,
        ai_live_from_ledger,
        format_telegram,
        human_manual_from_file,
        realized_rr_from_ledger,
    )
    from btc_edge.ml.shadow_ledger import ShadowLedger
    from btc_edge.web.app import _alerter

    log = logging.getLogger("reconciler")
    reconciler = KalshiReconciler(kalshi_client) if kalshi_client else None
    shadow_ledger = ShadowLedger()
    interval = 60.0
    last_sent = 0.0
    last_signature: tuple | None = None
    # PERSISTENT settlement-scorecard dedup: a settled play must post AT MOST once,
    # even across engine restarts and 60s reconciler loops. ``INSERT OR IGNORE`` on
    # ``(ticker, side)`` in SQLite is the atomic exactly-once claim.
    from btc_edge.grader_scorecard import GraderScorecardDedup

    _scorecard_dedup = GraderScorecardDedup(path="data/grader_scorecard_dedup.db")
    while True:
        try:
            if reconciler is not None:
                shadow = shadow_ledger.state["metrics"].get("kalshi", {})
                ai_live = ai_live_from_ledger(venue="kalshi")
                human = human_manual_from_file()
                sb = await reconciler.reconcile(
                    ticker=settings.kalshi.market_ticker,
                    shadow_metrics=shadow,
                    ai_live_metrics=ai_live,
                    human_metrics=human,
                )
                engine_state.attribution = {
                    "ai_live": {"wins": sb.ai_live.wins, "losses": sb.ai_live.losses,
                                "pnl": sb.ai_live.pnl},
                    "ai_shadow": {"wins": sb.ai_shadow.wins, "losses": sb.ai_shadow.losses,
                                  "pnl": sb.ai_shadow.pnl},
                    "human_manual": {"wins": sb.human_manual.wins, "losses": sb.human_manual.losses,
                                     "pnl": sb.human_manual.pnl},
                }
                # --- TELEGRAM SPAM PURGE: mid-day ``🤖 AI so far:`` ------------
                # The reconciliation scoreboard is LOCAL LOG ONLY. It used to be
                # pushed to Telegram every ~15 minutes whenever the numbers moved,
                # which buried real Whale Calls under interim chatter. AI training
                # stats are now consolidated into ONE daily summary message (see
                # ``TradingLoop._maybe_send_daily_digest``), so nothing is lost —
                # it is simply reported once per 24h instead of all day long.
                signature = (
                    sb.ai_live.wins, sb.ai_live.losses, sb.ai_live.pnl,
                    sb.ai_shadow.wins, sb.ai_shadow.losses,
                    sb.human_manual.wins, sb.human_manual.losses,
                )
                if (
                    _alerter.enabled
                    and not engine_state.round_skipped
                    and (time.time() - last_sent >= 900.0)
                    and signature != last_signature
                    and (sb.ai_live.trades or sb.ai_shadow.trades or sb.human_manual.trades)
                ):
                    last_sent = time.time()
                    last_signature = signature
                    # Diagnostic line stays in the local log (never Telegram).
                    log.info(
                        "reconciler scoreboard [telegram suppressed]: %s",
                        format_telegram(sb),
                    )
                rr = realized_rr_from_ledger(venue="kalshi")
                engine_state.realized_rr = rr
                log.info(
                    "reconciler: AI %dW/%dL · Human %dW/%dL · Shadow %dW/%dL · RR %s",
                    sb.ai_live.wins, sb.ai_live.losses,
                    sb.human_manual.wins, sb.human_manual.losses,
                    sb.ai_shadow.wins, sb.ai_shadow.losses,
                    rr.get("rr_ratio") if rr.get("rr_ratio") is not None else "n/a",
                )
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("reconciler error: %s", exc)

        # Settlement scorecard dispatch: post a deduped win/loss card for each
        # finalized settlement matching an emitted group call.
        try:
            if reconciler is not None:
                from btc_edge.grader_scorecard import (
                    dispatch_settlement_scorecards,
                    normalize_settlements,
                )
                from btc_edge.kings_picks.personal_dm_console import send_message

                raw = await reconciler.fetch_settlements()
                normalized = normalize_settlements(raw)
                if normalized:
                    posted = await dispatch_settlement_scorecards(
                        settlements=normalized,
                        send=lambda chat_id, text: send_message(
                            chat_id, text, parse_mode="HTML"
                        ),
                        dedup=_scorecard_dedup,
                    )
                    if posted:
                        log.info("settlement scorecards posted: %s", posted)
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("settlement scorecard dispatch failed: %s", exc)

        await asyncio.sleep(interval)


async def _maker_sweeper_loop(kalshi_client, tracker) -> None:
    """Periodic resting-maker sweeper (cancel on expiry / flip / account-off).

    The near-expiry and signal-flip triggers require live market data that the
    order-placement path owns; this run_engine-level sweeper enforces the
    ACCOUNT-DISABLED trigger — any tracked resting order whose account's
    ``bot_enabled`` is OFF is cancelled. Cancel calls draw from the Write token
    bucket and an already-closed 404 is ignored (never stops the loop).
    """
    from btc_edge.execution.maker_sweeper import sweep_tracked_orders
    from btc_edge.kings_picks.account_guards import maker_sweep_decision
    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

    log = logging.getLogger("maker_sweeper")
    interval = 5.0
    # account lease id -> wallet-config account key
    account_map = {
        "kalshi-primary": "ADMIN",
        "kalshi-shipmate": "SHIPMATE",
        "kalshi-kaidonno": "KAIDONNO",
    }
    while True:
        try:
            if kalshi_client is None:
                await asyncio.sleep(interval)
                continue
            store = get_wallet_config_store()
            for account_id, wallet_key in account_map.items():
                try:
                    cfg = store.get(wallet_key)
                except Exception:  # noqa: BLE001
                    cfg = None
                bot_enabled = bool(cfg and cfg.bot_enabled)
                cancelled = await sweep_tracked_orders(
                    kalshi_client,
                    tracker=tracker,
                    account_id=account_id,
                    decide=lambda _t, _o: maker_sweep_decision(
                        time_to_expiry_sec=1_000_000_000,
                        signal_confident=True,
                        bot_enabled=bot_enabled,
                    ),
                )
                if cancelled:
                    log.info("maker sweeper: cancelled %d for %s", cancelled, account_id)
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("maker sweeper error: %s", exc)
        await asyncio.sleep(interval)


async def _reconcile_resting_on_startup(kalshi_client) -> None:
    """Cancel orphaned resting orders left behind by a prior crash/reboot."""
    from btc_edge.execution.maker_sweeper import reconcile_resting_orders

    log = logging.getLogger("maker_sweeper")
    try:
        cancelled = await reconcile_resting_orders(kalshi_client)
        log.info("startup reconcile: cancelled %d resting order(s)", cancelled)
    except Exception as exc:  # noqa: BLE001 - startup must never block
        log.warning("startup reconcile failed: %s", exc)


async def _deepseek_loop(settings, engine_state, oracle) -> None:
    """Periodically query DeepSeek for ``p_up`` and cache it into engine state."""
    log = logging.getLogger("deepseek_oracle")
    interval = 30.0
    while True:
        try:
            if oracle.configured:
                snap = _deepseek_snapshot(engine_state)
                if snap:
                    p = await oracle.query(snap)
                    if p is not None:
                        engine_state.deepseek_prob = p
                        engine_state.deepseek_reason = oracle.reason
                        log.info(
                            "Oracle p_up=%.3f conf=%.2f source=%s model=%s fallback=%s (%s)",
                            p,
                            oracle.latest_confidence or 0.0,
                            oracle.last_source or "?",
                            oracle.last_model or "-",
                            "yes" if oracle.last_fallback_used else "no",
                            oracle.reason,
                        )
        except Exception as exc:  # noqa: BLE001 - never kill the loop
            log.warning("DeepSeek loop error: %s", exc)
        await asyncio.sleep(interval)


def _seconds_until_next_utc_run(hour: int = 0, minute: int = 5) -> float:
    """Seconds until the next daily run time (default 00:05 UTC)."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


async def _nightly_analyzer_loop(settings, engine_state, registry) -> None:
    """Run the late-night analyzer once daily at 00:05 UTC.

    Reads the prior day's resolved windows, computes calibration + grid search,
    writes ``candidate_config.json``, and publishes a Telegram summary + dashboard
    card. The candidate file is always written for review; ``auto_apply`` is
    surfaced in the report (and honored only by an operator toggle).
    """
    import contextlib

    log = logging.getLogger("nightly_analyzer")
    while True:
        try:
            delay = _seconds_until_next_utc_run()
            log.info("Next nightly analysis in %.0f s (00:05 UTC)", delay)
            await asyncio.sleep(delay)

            from btc_edge.db.session import Database
            from btc_edge.ml.nightly_analyzer import report_text, run_nightly_analysis
            from btc_edge.web.app import _alerter

            db = Database(settings.db_path)
            try:
                base_config = dict(registry.champion.config) if registry.champion else {}
                report = run_nightly_analysis(
                    db.session(),
                    base_config=base_config,
                    market_key="btc_15m",
                    current_min_edge=settings.trading.min_ev_threshold,
                    current_entry_seconds=900.0 - settings.trading.entry_warmup_seconds,
                )
            finally:
                db.close()

            engine_state.nightly_analysis = report
            # TELEGRAM SPAM PURGE: the nightly analysis report is routine chatter —
            # local log only unless TELEGRAM_VERBOSE_BROADCAST is explicitly enabled.
            # The numbers still surface through the unified hourly recap.
            _verbose_ok = False
            with contextlib.suppress(Exception):
                from btc_edge.execution.broadcast_policy import (
                    verbose_broadcast_enabled as _vbe,
                )

                _verbose_ok = _vbe()
            if _alerter.enabled and _verbose_ok:
                with contextlib.suppress(Exception):
                    asyncio.create_task(_alerter.send(report_text(report)))
            else:
                log.info(
                    "nightly analysis (telegram suppressed): %s",
                    report_text(report).replace("\n", " | ")[:400],
                )
            log.info(
                "Nightly analysis complete: %d windows, auto_apply=%s",
                report.get("window_count", 0),
                report.get("auto_apply"),
            )
        except Exception as exc:  # noqa: BLE001 - the scheduler must never die
            log.warning("Nightly analyzer error: %s", exc)
            await asyncio.sleep(60.0)


async def _ollama_loop(gate, engine_state) -> None:
    """Pre-load the local Ollama 7B execution gate and keep it warm + visible.

    On startup this blocks until the model is resident (long timeout), then every
    ~15s it confirms the model is still loaded (re-warming after an Ollama restart)
    and mirrors the gate's live stats into ``engine_state.ollama_status`` so the
    dashboard's blinking indicator tracks it.
    """
    log = logging.getLogger("ollama_loop")
    if gate is None:
        engine_state.ollama_status["state"] = "disabled"
        engine_state.ollama_status["model"] = ""
        return
    engine_state.ollama_status["model"] = gate.model
    engine_state.ollama_status["state"] = "loading"
    # ``warmup`` first resolves the configured tag against /api/tags (OLLAMA_MODEL
    # documents qwen2.5-coder:7b, but the installed quantized tag may differ), so
    # re-read the model afterwards to keep the dashboard honest.
    ok = await gate.warmup()
    engine_state.ollama_status["model"] = gate.model
    engine_state.ollama_status["state"] = "ready" if ok else "offline"
    _llm = getattr(gate, "llm", None)
    _primary = bool(_llm is not None and getattr(_llm, "primary_enabled", False))
    if ok:
        print(
            f"Ollama 7B gate loaded and warm: {gate.model}"
            + (" (OpenRouter primary active; local model is the hot fallback)"
               if _primary else "")
        )
    else:
        print("Ollama 7B gate FAILED to load (falling back to Hold-safe gate)")
    while True:
        await asyncio.sleep(15.0)
        try:
            loaded = await gate.is_loaded()
            if not loaded:
                engine_state.ollama_status["state"] = "loading"
                await gate.warmup()
                loaded = await gate.is_loaded()
            engine_state.ollama_status["state"] = "ready" if loaded else "offline"
            s = gate.status()
            engine_state.ollama_status.update({
                "model": s.get("model", gate.model),
                "last_verdict": s.get("last_verdict", ""),
                "last_latency_ms": s.get("last_latency_ms", 0.0),
                "num_verdicts": s.get("num_verdicts", 0),
                "num_vetoes": s.get("num_vetoes", 0),
                "num_timeouts": s.get("num_timeouts", 0),
                # OpenRouter-primary routing: which engine actually answered, and
                # whether the remote primary is live for this gate.
                "last_provider": s.get("last_provider", ""),
                "primary_enabled": s.get("primary_enabled", False),
                "primary_model": s.get("primary_model", ""),
            })
        except Exception as exc:  # noqa: BLE001 - heartbeat must never die
            log.warning("Ollama heartbeat error: %s", exc)


async def _shadow_engine_loop(engine_state, ops) -> None:
    """Nonstop paper (shadow) trading on BOTH venues, graded every 15m round.

    Never reaches an exchange order endpoint — it only writes into the ops
    monitor's trade log with ``mode='shadow'``. Grades each venue's round on that
    venue's own settlement rule (spot vs the round's open strike).
    """
    from btc_edge.execution.ops_monitor import grade_round

    log = logging.getLogger("shadow_engine")
    interval = 15.0
    open_trades: dict[str, dict[str, Any]] = {}
    placed_window: dict[str, int] = {}
    graded = 0
    n = 0
    while True:
        try:
            now = time.time()
            ws = int(now) // 900 * 900
            for venue in ("kalshi", "polymarket"):
                # Rollover: grade the previous round's shadow trade.
                if venue in placed_window and placed_window[venue] != 0 and placed_window[venue] < ws:
                    strike = engine_state.open_strike
                    spot = (engine_state.spot_prices or {}).get(venue)
                    if strike is not None and spot is not None:
                        up = spot >= strike
                        t = open_trades.pop(venue, None)
                        if t is not None:
                            for g in grade_round([t], up):
                                ops.grade_trade(t["id"], g)
                            graded += 1
                    placed_window[venue] = ws
                # Place a fresh shadow trade once per round per venue.
                prob = engine_state.model_prob.get(venue)
                if prob is not None and venue not in open_trades:
                    side = "UP" if prob >= 0.5 else "DOWN"
                    cents = _shadow_ask_cents(engine_state, venue, side)
                    t = {
                        "id": f"shadow-{venue}-{ws}-{n}",
                        "venue": venue, "mode": "shadow", "side": side,
                        "qty": 1, "cents": cents, "bot": "shadow-champion",
                        "ts": now, "status": "open",
                    }
                    ops.record_trade(t)
                    open_trades[venue] = t
                    placed_window[venue] = ws
                    n += 1
                    log.info("shadow %s %s @ %sc", venue, side, cents)
            ops.beat("shadow-engine", {"progress": graded + n})
        except Exception as exc:  # noqa: BLE001 - the shadow loop must never die
            log.warning("shadow engine error: %s", exc)
        await asyncio.sleep(interval)


def _shadow_ask_cents(engine_state, venue: str, side: str) -> int:
    """Approximate the real best-ask for a side (cents), for honest shadow entry."""
    prob_up = 0.5
    if venue == "kalshi":
        kal = engine_state.kalshi_market or {}
        prob_up = float(kal.get("prob_up") or 0.5)
    else:
        pm = (engine_state.polymarket_markets or {}).get("15m") or {}
        prob_up = float(pm.get("prob_up") or pm.get("up") or 0.5)
    mid = prob_up if side == "UP" else (1.0 - prob_up)
    # 1-cent half-spread, clamped to the tradable 1..99 range.
    ask = mid + 0.01
    return max(1, min(99, round(ask * 100)))


async def _lane_loop(alerter, state) -> None:
    """SOL/XRP DEX learning lanes — sandboxed, dry-run-only, isolated from BTC.

    Arms the ``[SOL-DEX]`` and ``[XRP-DEX]`` learning lanes with their hardcoded
    $0.10-$0.40 per-trade band and max-slippage + RPC-timeout rails. It only
    health-checks each lane's RPC and emits a lane-tagged status via Telegram; it
    never broadcasts a real on-chain order (``live=False``) and can never touch the
    primary BTC core. Any failure self-disables only that lane.
    """
    from btc_edge.lanes import (
        DexLane,
        DexLaneConfig,
        LaneNotifier,
        LaneTag,
    )

    log = logging.getLogger("lane_loop")
    lanes = [
        DexLane(cfg=DexLaneConfig(
            asset="SOL", tag=LaneTag.SOL_DEX,
            rpc_url="https://api.mainnet-beta.solana.com",
        )),
        DexLane(cfg=DexLaneConfig(
            asset="XRP", tag=LaneTag.XRP_DEX,
            rpc_url="https://s1.ripple.com:51234",
        )),
    ]
    notifier = LaneNotifier(send=alerter.send)
    notifier.start()
    for lane in lanes:
        lane.register_into_state(state)
        # --- TELEGRAM SPAM PURGE: ``[SOL-DEX] INFO`` / ``[XRP-DEX] INFO`` ------
        # Lane-arming telemetry and the periodic sandbox health notices are routed
        # to the local Python log ONLY. The production Telegram feed is reserved
        # for real money events: BUY/SELL/WIN/LOSS and Whale Calls. ``notifier``
        # stays wired so a genuine lane WIN/LOSS/FILL still reaches Telegram —
        # only the routine INFO chatter is suppressed here.
        log.info(
            "%s learning lane armed (dry-run, $%.2f-$%.2f/trade) "
            "[telegram suppressed]",
            lane.tag, lane.sizing.min_stake, lane.sizing.max_stake,
        )

    while True:
        for lane in lanes:
            try:
                await lane.check_rpc()
                if not lane.enabled:
                    log.warning(
                        "%s RPC unreachable — lane self-disabled (sandboxed) "
                        "[telegram suppressed]",
                        lane.tag,
                    )
            except Exception as exc:  # noqa: BLE001 - a lane failure never kills the loop
                log.warning("%s lane check error: %s", lane.tag, exc)
        await asyncio.sleep(300.0)


async def _subscription_alert_loop() -> None:
    """Check paid-subscription expiries every 6 hours; alert admin + each tenant.

    De-duplicated inside :func:`check_subscription_alerts` (once per tenant per day),
    so this loop can run frequently without spamming. Never raises.
    """
    from btc_edge.kings_picks.personal_dm_console import check_subscription_alerts

    log = logging.getLogger("subscription_alert_loop")
    while True:
        try:
            report = await check_subscription_alerts()
            if report.get("expiring"):
                log.info("subscription alerts sent: %s", report)
        except Exception as exc:  # noqa: BLE001 - an alert loop must never die
            log.warning("subscription alert loop failed: %s", exc)
        await asyncio.sleep(6 * 3600)  # every 6 hours


async def _barbossa_sync_nudge_loop() -> None:
    """Hourly: Barbossa's friendly wallet-sync greeting to unsynced paid members.

    Only Tier 2 / Tier 3 automation members whose wallet is not verified are
    eligible; the per-tenant cooldown (one greeting per 36h), "Remind Me Later"
    snooze and DM reachability live in ``data/tenant_tree.db``, so a restart
    never re-greets anyone. Sends only 10:00-21:00 US/Eastern. Never raises.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from btc_edge.kings_picks.barbossa_sync import run_nudge_cycle

    log = logging.getLogger("barbossa_sync_nudge_loop")
    await asyncio.sleep(600.0)  # let the poller settle after a (re)start
    while True:
        try:
            hour = datetime.now(ZoneInfo("America/New_York")).hour
            if 10 <= hour < 21:
                report = await run_nudge_cycle()
                sent = {k: v for k, v in report.items() if v in ("sent", "dm_not_started")}
                if sent:
                    log.info("barbossa sync nudges: %s", sent)
        except Exception as exc:  # noqa: BLE001 - a nudge loop must never die
            log.warning("barbossa sync nudge loop failed: %s", type(exc).__name__)
        await asyncio.sleep(3600.0)


async def _whale_shark_brain_loop() -> None:
    """Daily Whale Shark vs Shark Bot brain update → the ADMIN's personal DM.

    Runs once daily at 00:10 UTC (after the nightly analyzer) and compares the
    two paper ledgers. Read-only — never mutates either ledger. Never raises.
    """
    from btc_edge.kings_picks.brain_update import format_brain_update
    from btc_edge.kings_picks.personal_dm_console import admin_chat_id, send_message

    log = logging.getLogger("whale_shark_brain")
    while True:
        try:
            await asyncio.sleep(_seconds_until_next_utc_run(hour=0, minute=10))
            target = admin_chat_id()
            if target:
                await send_message(target, format_brain_update(), parse_mode="HTML")
                log.info("whale shark brain update sent to admin DM")
            else:
                log.info("whale shark brain update deferred (no admin DM id yet)")
        except Exception as exc:  # noqa: BLE001 - a digest loop must never die
            log.warning("whale shark brain loop failed: %s", exc)
            await asyncio.sleep(3600)


def main() -> int:
    settings = load_settings()
    _setup_logging(settings.logging.level)

    # --- Component supervisor: auto-cancel + auto-respawn on a 45s heartbeat ---
    # The dual feed, the Discord bridge and the Telegram poller all run as BARE
    # ``create_task`` loops. A bare task is never watched: if its loop wedges (a
    # dead socket, a hung ``await``, a cancelled child) the task stays pending
    # forever while its heartbeat silently stops, so the engine keeps reporting
    # healthy while the lane is dead. This supervisor owns those lanes, cancels a
    # wedged lane and respawns it from its factory. Read-only: it never touches
    # orders, balances or risk — it only restarts a wedged loop.
    from btc_edge.execution.ops_monitor import ComponentSupervisor

    _sup_log = logging.getLogger("run_engine.supervisor")

    def _on_component_dead(name: str, reason: str) -> None:
        """Alert the operator when a supervised component dies (never raises)."""
        _sup_log.error("component %s DEAD — respawning (%s)", name, reason)
        try:
            from btc_edge.web.app import _alerter

            asyncio.create_task(
                _alerter.send(f"🛠️ BTC-Edge {name} went DEAD — respawned ({reason})")
            )
        except Exception as exc:  # noqa: BLE001 - an alert must never stop the supervisor
            _sup_log.debug("component-dead alert skipped: %s", exc)

    def _on_component_respawn(name: str, count: int) -> None:
        _sup_log.warning("component %s respawned (restart #%d)", name, count)

    _supervisor = ComponentSupervisor(
        monitor=get_ops_monitor(),
        dead_after=45.0,
        poll_seconds=5.0,
        on_dead=_on_component_dead,
        on_respawn=_on_component_respawn,
    )

    # Mirror live state + risk limits into the dashboard.
    engine_state.mode = settings.trading.mode
    killswitch = KillSwitch(settings.safety.kill_switch_file)
    engine_state.kill_switch = killswitch.is_armed()
    engine_state.risk = {
        "at_risk_usd": 0.0,
        "daily_loss_limit_usd": settings.trading.bankroll * settings.trading.max_daily_loss_pct / 100.0,
        "bankroll": settings.trading.bankroll,
    }

    # Initialize the SQLite database (signals, fills, settlements, rule grades).
    db = Database(settings.db_path)
    _ = db  # keep the handle alive for the process lifetime

    # Rehydrate the Champion/Challenger strategy registry from any prior run.
    try:
        from btc_edge.ml.strategy_registry import load_registry

        load_registry(db.session(), _registry)
    except Exception as exc:  # noqa: BLE001 - registry load is best-effort
        print(f"Strategy registry load skipped: {exc}")

    # Build the news-intelligence pipeline.
    scraper = NewsScraper(
        min_relevance=settings.news.min_relevance,
        max_items_per_source=settings.news.max_items_per_source,
    )
    analyzer = SentimentAnalyzer(backend=settings.news.sentiment_backend)
    filt = SelfHealingFilter(
        window=settings.news.window,
        min_signals=settings.news.min_signals,
        downgrade_threshold=settings.news.downgrade_threshold,
        disable_threshold=settings.news.disable_threshold,
        promote_threshold=settings.news.promote_threshold,
    )
    intelligence = NewsIntelligence(scraper, analyzer, filt)

    # Start the news loop as a background task alongside the web server.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _install_crash_handlers(loop)

    # 🦑 Squid DB init runs UP-FRONT — before ANY trading task is scheduled and
    # before the HTTP server accepts traffic — so a Squid init failure fails the
    # boot fast (CRITICAL traceback) and ``/api/health`` never reports "ok" with an
    # un-initialized store. ``_squid_db`` stays ``None`` when Squid is disabled.
    _squid_db = None
    if os.getenv("ENABLE_SQUID", "false").strip().lower() in ("1", "true", "yes", "on"):
        from btc_edge.squid import set_squid_db_status
        from btc_edge.squid.squid_db import SquidDB

        _squid_db = SquidDB("data/squid_trades.db")
        try:
            loop.run_until_complete(_squid_db.init())
            set_squid_db_status("ready")
            print("Kraken DB initialized (ready)")
        except Exception:  # noqa: BLE001 - fail fast with a full traceback
            set_squid_db_status("failed")
            logging.getLogger("run_engine").critical(
                "Kraken DB init failed — aborting boot", exc_info=True
            )
            return 1

    loop.create_task(_news_loop(settings, intelligence))

    # Start the live market feed (BTC price, Polymarket + Kalshi markets,
    # window countdowns) so the dashboard shows live, accurate data.
    feed = LiveMarketFeed(
        engine_state,
        gamma_base_url=settings.polymarket.gamma_api_url,
        kalshi_base_url=settings.kalshi.active_base_url,
        kalshi_ticker=settings.kalshi.market_ticker,
    )
    loop.create_task(feed.run())

    # Decoupled Telegram Mini App relay publisher. Fire-and-forget: mirrors the
    # engine state to the cloud relay every 1s on its own task under a 1.5s
    # timeout, so a slow relay can never delay local trade execution. Pass the
    # engine's event loop explicitly (it uses new_event_loop(), not asyncio.run()).
    from btc_edge.dashboard.state_publisher import start_publisher

    start_publisher(loop=loop)

    # Embedded @anchor15 collector (default OFF). The Black Pearl VPS runs the
    # standalone daemon (``collector_daemon``) instead; set
    # ANCHOR15_EMBEDDED_COLLECTOR=1 only to run it in-process on a single box, so a
    # Windows engine never duplicates the VPS daemon.
    if os.getenv("ANCHOR15_EMBEDDED_COLLECTOR", "0").strip().lower() in {"1", "true", "on", "yes"}:
        import argparse as _argparse

        from btc_edge.anchor15.collector_daemon import _scheduler as _anchor15_scheduler

        loop.create_task(
            _anchor15_scheduler(
                _argparse.Namespace(
                    once=False, dry_run=False, pulse_interval=15, digest_interval=90,
                    edition_interval=900, concurrency=8,
                )
            )
        )
        logger.info("embedded @anchor15 collector started")

    # Dual real-time spot feeds (free public WebSockets): Kalshi synthetic BRTI
    # vs Polymarket Chainlink — genuinely distinct per-venue prices + lead/lag.
    from btc_edge.connectors.spot_feeds import DualSpotFeed

    spot_feed = DualSpotFeed(engine_state)
    # SUPERVISED LANE: ``DualSpotFeed.run()`` is ONE task that beats both
    # ``kalshi-feed`` and ``polymarket-feed``, so it is registered as a single
    # lane with both heartbeat probes. A stale tick on EITHER venue cancels and
    # respawns the whole dual feed (a half-dead feed must not look healthy).
    _supervisor.register(
        "kalshi-feed",
        spot_feed.run,
        heartbeats=("kalshi-feed", "polymarket-feed"),
    )

    # Fast dual-quorum constituent feed: sub-second synthetic BRTI (races
    # Coinbase/Kraken/Bitstamp ahead of the 1Hz BRTI print) + anti-snipe reflex.
    from btc_edge.fast_quorum_feed import ConstituentQuorumFeed, set_quorum_feed

    quorum_feed = ConstituentQuorumFeed(engine_state)
    set_quorum_feed(quorum_feed)
    loop.create_task(quorum_feed.run())

    # Build live order-routing clients (only if API keys are present).
    from btc_edge.connectors.kalshi_client import KalshiClient, build_kalshi_signer_from_env
    from btc_edge.connectors.poly_client import PolymarketUSClient

    kalshi_client: Any | None = None
    signer = build_kalshi_signer_from_env()
    if signer is not None:
        kalshi_client = KalshiClient(signer=signer, base_url=settings.kalshi.active_base_url)

    poly_client: Any | None = None
    # Polymarket US (polymarket.us) authenticates with a Key ID + Secret Key from
    # polymarket.us/developer — NOT the EVM wallet used on polymarket.com.
    pm_key_id = os.getenv("POLYMARKET_API_KEY_ID")
    pm_secret = os.getenv("POLYMARKET_API_SECRET")
    if pm_key_id and pm_secret:
        poly_client = PolymarketUSClient(key_id=pm_key_id, secret_key=pm_secret)

    # Start the trading loop: strategies → router → paper/live settlement.
    from btc_edge.db.brain import BrainStore

    brain = BrainStore()
    # Hydrate the dashboard score from the persisted ledger so W/L + net P&L
    # survive a restart and display instantly (before the first API poll).
    for _venue in ("kalshi", "polymarket"):
        _r = brain.get_rollup(_venue)
        if _r:
            engine_state.venue_stats.setdefault(_venue, {}).update({
                "wins": int(_r.get("wins", 0)),
                "losses": int(_r.get("losses", 0)),
                "pnl_usd": float(_r.get("total_pnl_usd", 0.0)),
            })
    # Autonomous desk narrator: local Ollama (qwen2.5-coder:7b) + bidirectional
    # Telegram agent. Additive — it never blocks the OMS and never replaces the
    # deterministic 🎯/✅/❌ alerts (all round commentary flows through a dedup'd
    # non-blocking queue with a deterministic header + Ollama tactical explanation).
    from btc_edge.ml.ollama_telegram_agent import build_desk_agent

    desk_agent = build_desk_agent(settings, engine_state)
    trader = TradingLoop(
        engine_state, settings, feed,
        kalshi_client=kalshi_client, poly_client=poly_client,
        registry=_registry, brain=brain, agent=desk_agent,
    )
    # Expose the trader's session PnL + per-engine W/L streak to the narrator so a
    # "how's it going?" query is answered with real, current numbers.
    desk_agent.snapshot_fn = lambda: {
        "session_pnl_usd": trader._total_pnl,
        "engine_ledgers": dict(trader._engine_ledgers),
    }
    # Wire the windowed wallet scaler so /mode + /floor Telegram commands control it.
    desk_agent.wallet_scaler = trader.wallet_scaler
    loop.create_task(desk_agent.start())

    # Discord member streams (⚔️ primary-calls / 🐙 kraken-live-calls / 🏆
    # pnl-scorecards): non-blocking queue worker + watchdog + durable re-drive.
    # ``start()`` also GET-probes each webhook and logs the masked
    # ``stream -> channel_id -> webhook_id`` binding; it never blocks trading.
    async def _start_discord_streams() -> None:
        try:
            from btc_edge.discord_streams import get_stream_publisher

            report = await get_stream_publisher().start(verify=True)
            logging.getLogger("discord_streams").info(
                "discord streams online: %s",
                {k: (v.get("channel_id"), v.get("webhook_id"), v.get("status")) for k, v in report.items()},
            )
        except Exception as exc:  # noqa: BLE001 - Discord must never stop the engine
            logging.getLogger("discord_streams").warning("discord streams start failed: %s", exc)

    loop.create_task(_start_discord_streams())
    # SUPERVISED LANE: the Telegram long-poll. ``start()`` now only spawns the
    # queue worker — the poller lives in ``run_telegram_poller`` so the supervisor
    # can cancel a wedged ``getUpdates`` socket and respawn it.
    if desk_agent.bot_token and desk_agent.chat_id:
        _supervisor.register("telegram-poller", desk_agent.run_telegram_poller)
    loop.create_task(trader.run())

    # Register the live Ollama gate so the dashboard's model picker can switch it.
    set_ollama_gate(trader.ollama_gate)

    # Register the trader so the dashboard can switch the aggressiveness preset live.
    set_trading_loop(trader)

    # 🧠 Brain Advisor + Autonomous Supervisor: active intelligence feed + truthful
    # Admin Telegram reporting (Executive Pulse on boot + every 4h, plus a zero-fill
    # / settlement-stall watchdog checked every 60s). All reads are best-effort.
    from btc_edge.ml.brain_advisor import BrainAdvisor
    from btc_edge.monitoring.autonomous_supervisor import (
        AutonomousSupervisor,
        PULSE_INTERVAL_SEC,
    )

    _brain_advisor = BrainAdvisor()
    _autonomous_supervisor = AutonomousSupervisor(
        loop=trader,
        ledger=getattr(trader, "_shadow_ledger", None),
        advisor=_brain_advisor,
        alerter=getattr(trader, "_alerter", None),
    )

    async def _supervisor_loop() -> None:
        _alerter_obj = getattr(trader, "_alerter", None)
        await _autonomous_supervisor.send_pulse()
        _last_pulse = time.time()
        while True:
            await asyncio.sleep(60.0)
            try:
                alert = _autonomous_supervisor.zero_fill_alert()
                if alert and _alerter_obj is not None:
                    with contextlib.suppress(Exception):
                        await _alerter_obj.send_dm(alert)
                stall = _autonomous_supervisor.check_settlement_advancing()
                if stall and _alerter_obj is not None:
                    with contextlib.suppress(Exception):
                        await _alerter_obj.send_dm(stall)
                if time.time() - _last_pulse >= PULSE_INTERVAL_SEC:
                    await _autonomous_supervisor.send_pulse()
                    _last_pulse = time.time()
            except Exception as exc:  # noqa: BLE001 - the supervisor must never die
                logging.getLogger("autonomous_supervisor").warning(
                    "autonomous supervisor tick error: %s", exc
                )

    loop.create_task(_supervisor_loop())


    # Warm-start the Kalshi model on real settled windows (best-effort, async).
    loop.create_task(trader.seed_from_history())

    # Pre-load the local Ollama 7B execution gate + keep it warm, and mirror its
    # live status to the dashboard's blinking indicator.
    loop.create_task(_ollama_loop(trader.ollama_gate, engine_state))

    # Refresh REAL portfolio data (balances, fills, settlements, positions).
    loop.create_task(_portfolio_loop(settings, engine_state, kalshi_client, poly_client, brain))

    # Nightly late-night analyzer: once daily at 00:05 UTC, calibrate + grid-search.
    loop.create_task(_nightly_analyzer_loop(settings, engine_state, _registry))

    # DeepSeek oracle: an independent LLM voter blended into the ensemble's prob.
    from btc_edge.ml.deepseek_oracle import build_oracle

    deepseek = build_oracle(settings)
    if deepseek.configured:
        loop.create_task(_deepseek_loop(settings, engine_state, deepseek))
        _llm_cfg = getattr(deepseek.llm, "config", None) if deepseek.llm else None
        if _llm_cfg is not None:
            _provider = str(getattr(_llm_cfg, "primary_provider", "openrouter")).strip().lower()
            if _provider == "deepseek":
                _model = getattr(_llm_cfg, "deepseek_model", "deepseek-chat")
            else:
                _model = _llm_cfg.openrouter_primary_model
            print(
                f"Oracle LLM enabled — primary={_provider} ({_model}) "
                f"fallback={'Ollama:' + _llm_cfg.ollama_model if _llm_cfg.ollama_fallback_enabled else 'off'}"
            )
        else:
            print("DeepSeek oracle enabled (legacy AI_API_KEY transport)")
    else:
        print("DeepSeek oracle disabled (no LLM provider / AI_API_KEY)")

    # Kalshi reconciler: separate AI_LIVE / HUMAN_MANUAL / AI_SHADOW attribution.
    # LOCAL LOG ONLY — the old ~15-minute Telegram scoreboard push was purged and is
    # now folded into the ONE unified hourly recap (TradingLoop._maybe_send_hourly_digest).
    loop.create_task(_reconciler_loop(settings, engine_state, kalshi_client))

    # Resting-maker sweeper + startup orphan reconciliation. The sweeper cancels
    # tracked resting orders whose account was disabled; startup reconcile cancels
    # any orphaned resting orders left behind by a prior crash/reboot. The tracker
    # is the process-wide singleton so order placement (dual_executor) and this
    # sweeper observe the SAME resting orders.
    from btc_edge.kings_picks.account_guards import get_resting_maker_tracker

    _maker_tracker = get_resting_maker_tracker()
    loop.create_task(_maker_sweeper_loop(kalshi_client, _maker_tracker))
    if kalshi_client is not None:
        loop.create_task(_reconcile_resting_on_startup(kalshi_client))

    # Learning engine: counterfactual replay + 5-window regime forecaster + 12-hour
    # self-healing advisor. Runs as a throttled low-priority background task (CPU/IO
    # work is offloaded via ``asyncio.to_thread``) so it never blocks live order routing.
    from btc_edge.learning_engine import build_learning_engine
    from btc_edge.web.app import _alerter

    _learning_daemon = build_learning_engine(
        send_telegram=lambda msg: asyncio.create_task(_alerter.send(msg)),
    )[5]
    loop.create_task(_learning_daemon.run())

    # Command Deck: register the read-only readiness probes and start the nonstop
    # paper (shadow) trading engine, both supervised for liveness.
    from btc_edge.execution.ops_probes import build_probes

    set_ops_probes(build_probes(settings, engine_state, kalshi_client, poly_client))
    loop.create_task(_shadow_engine_loop(engine_state, get_ops_monitor()))

    # SOL/XRP DEX learning lanes: isolated, sandboxed, dry-run-only health monitor.
    loop.create_task(_lane_loop(_alerter, engine_state))

    # Paid-subscription expiry alerts: remind the admin + each tenant near renewal.
    loop.create_task(_subscription_alert_loop())
    loop.create_task(_barbossa_sync_nudge_loop())

    # 🦈 Whale Shark lane: start the isolated experimental-model runner (paper
    # mode) with a LIVE window source that joins the open KXBTC15M snapshot with
    # spot + whale features, plus the daily Whale Shark-vs-Shark Bot brain update.
    try:
        from btc_edge.lanes.whale_shark.runner import WhaleSharkRunner
        from btc_edge.lanes.whale_shark.window_source import build_window_source

        # Read-only Kalshi client (series lookup needs no API key), reusing the
        # authed client when one was built for order routing.
        _ws_kalshi = kalshi_client
        if _ws_kalshi is None:
            from btc_edge.connectors.kalshi_client import KalshiClient

            _ws_kalshi = KalshiClient(signer=None, base_url=settings.kalshi.active_base_url)

        _ws_source = build_window_source(
            kalshi_client=_ws_kalshi,
            spot_source=lambda: engine_state.btc_price,
            # Research placeholder edge (3c/contract) so the PAPER loop actually
            # sizes a position and accumulates live telemetry instead of
            # size-skipping on gross_edge_cents=0. The real edge is measured from
            # the paper fills, never from this placeholder. Paper-only.
            gross_edge_cents=3.0,
        )
        # Paper bankroll so the isolated lane actually SIZES a position instead of
        # skipping on a $0 balance. Uses the real ADMIN Kalshi equity when the
        # authed client is available, else a fixed paper bankroll.
        async def _ws_balance() -> float:
            try:
                from btc_edge.kings_picks.executor import fetch_equity

                equity, _cash = await fetch_equity(_ws_kalshi)
                if equity and float(equity) > 0:
                    return float(equity)
            except Exception:  # noqa: BLE001 - fall back to the paper bankroll
                pass
            return float(os.getenv("WHALE_SHARK_PAPER_BANKROLL", "1000"))

        # Freshness anchor = the freshest REAL-TIME source (quorum WS venues /
        # DualSpotFeed), not the REST dashboard stamp that starved the lane.
        from btc_edge.lanes.whale_shark.spot_anchor import QuorumSpotAnchor

        _whale_shark_runner = WhaleSharkRunner(
            kalshi_client=_ws_kalshi,
            coinbase_buffer=QuorumSpotAnchor(engine_state),
            window_source=_ws_source,
            wallet_balance_source=_ws_balance,
        )
        _whale_shark_runner.start_background()
        print("Whale Shark runner armed (paper-only, live KXBTC15M + spot + whale window source)")
    except Exception as _ws_exc:  # noqa: BLE001 - a lane must not break the engine
        print(f"Whale Shark runner skipped: {_ws_exc}")
    loop.create_task(_whale_shark_brain_loop())


    # KingsPicks Discord whale-follow bridge: 24/7 pinger + audit logger + executor.
    # Auto-arms (/kings_on) when live credentials already exist in the config; runs
    # in SHADOW / WATCH-ONLY mode until the operator sends /kings_on otherwise.
    try:
        from btc_edge.kings_picks import (
            KingsPicksConfig,
            WhaleAlphaLogger,
            set_kings_config,
        )
        from btc_edge.kings_picks.bridge_seen import SeenIdStore
        from btc_edge.kings_picks.discord_listener import DiscordKingsListener
        from btc_edge.kings_picks.dual_executor import DualKalshiExecutor
        from btc_edge.kings_picks.state import KINGS_PICKS_ACTIVE

        # Production wallet database: create + seed ``data/wallet_configs.db`` (WAL)
        # with every static account row on startup so the locked-bankroll math is
        # always armed and production is never missing the database. ADMIN seeds at
        # 0% lock / 100% standard / 50% experimental; members at 40% / 50% / 25%.
        from btc_edge.kings_picks.wallet_store import (
            ensure_wallet_configs,
            get_wallet_config_store,
            get_whale_score_store,
        )
        from btc_edge.kings_picks.whale_grader import get_grader_store
        from btc_edge.web.app import set_kings_picks

        _wallet_seed = ensure_wallet_configs()
        _wallet_store = get_wallet_config_store()
        _score_store = get_whale_score_store()
        # Whale Grader (WIN/LOSS/SHIELD_SAVED + the OFFICIAL VERDICT showcase). This
        # store MUST be wired into BOTH the executor (so it records every accepted
        # call) and the listener (so it grades pending tickers + posts the verdict
        # card). Leaving it None was the "no accurate W/L gauge" bug.
        _grader_store = get_grader_store()
        for _cfg in _wallet_seed:
            print(f"Wallet config seeded: {_cfg.summary()}")

        _kings_config = KingsPicksConfig()
        set_kings_config(_kings_config)
        # Dynamic Capital & Preemption Engine: /kings_on is the default armed state
        # now that Discord is connected — auto-arm when credentials are present.
        if _kings_config.has_credentials and not KINGS_PICKS_ACTIVE.active:
            KINGS_PICKS_ACTIVE.set_active(True)
            _kings_config.set("active", True)
        # Multi-wallet routing: the primary wallet always fires; every member that
        # the unified tenant tree marks eligible mirrors each whale call. Member
        # faults are isolated and can never block primary execution.
        # The dual executor MUST receive the shared SQLite stores, otherwise the
        # locked-bankroll math and the whale_score_ledger are silently no-ops in
        # production (the historical "alerts posted, zero orders" failure mode).
        _dual_executor = DualKalshiExecutor(
            primary_client=kalshi_client,
            wallet_config_store=_wallet_store,
            score_store=_score_store,
            grader_store=_grader_store,
        )
        # Static SHIPMATE lane (@l1lmanss). Fires CONCURRENTLY with every other
        # member lane, so an enabled wallet adds zero serial latency to execution.
        if _dual_executor.shipmate_config.enabled:
            _sm = _dual_executor._get_shipmate_executor()
            if _sm is not None:
                print(
                    "Shipmate lane ENABLED (alloc "
                    f"{_dual_executor.shipmate_config.alloc_pct:.0%} per bomb call)"
                )
            else:
                print("Shipmate lane enabled but credentials missing; lane inactive")
        else:
            print("Shipmate lane disabled (KALSHI_SHIPMATE_ENABLED not set)")
        # Quartermaster Sentinel: bankroll-protection + endgame cashout for the
        # allow-listed whale wallets (ADMIN + 1L1MAN). Reads each wallet's toggle
        # and fires anti-shakeout bailouts / profit-locks / last-30s sweeps against
        # their REAL open Kalshi positions. Dry-run by default (SENTINEL_DRY_RUN=true).
        async def _sentinel_spot() -> float | None:
            return engine_state.btc_price

        async def _sentinel_strike(ticker: str) -> dict[str, Any] | None:
            try:
                m = await kalshi_client.get_market(ticker)
            except Exception:  # noqa: BLE001
                return None
            if not isinstance(m, dict) or not m:
                return None
            stype = m.get("strike_type") or "greater"
            strike = m.get("floor_strike") if stype == "greater" else m.get("cap_strike")
            if strike is None:
                strike = m.get("floor_strike") or m.get("cap_strike")
            close_ts = (
                m.get("close_time") or m.get("expiration_time")
                or m.get("expected_expiration_time")
            )
            return {
                "strike": float(strike) if strike is not None else None,
                "strike_type": str(stype),
                "close_ts": close_ts,
            }

        from btc_edge.quartermaster import QuartermasterConfigStore, QuartermasterStateStore
        from btc_edge.quartermaster.coverage import make_sentinel_clients_fn
        from btc_edge.quartermaster.sentinel import QuartermasterSentinel, manual_non_crypto
        from btc_edge.web.app import _alerter

        _sentinel_clients: dict[str, Any] = {"ADMIN": kalshi_client}
        _shipmate_client = getattr(_dual_executor, "_shipmate_client", None)
        if _shipmate_client is not None:
            _sentinel_clients["SHIPMATE"] = _shipmate_client
        _sentinel = QuartermasterSentinel(
            config_store=QuartermasterConfigStore(),
            clients=_sentinel_clients,
            # Dynamic coverage: ADMIN + every QM-entitled, wallet-verified member in
            # data/tenant_tree.db (refreshed every 5 min; per-wallet qm_config opt-in).
            clients_fn=make_sentinel_clients_fn(kalshi_client, prebuilt=_sentinel_clients),
            # Manual-bet guard, lock 1 of 2 (lock 2 = owned-position check inside the
            # Sentinel): any non-crypto position (boxing, sports, ...) is manual.
            manual_owned_fn=manual_non_crypto,
            require_bot_owned=True,
            alerter=_alerter,
            spot_fn=_sentinel_spot,
            strike_fn=_sentinel_strike,
            spot_history_fn=lambda: list(engine_state.price_history or []),
            # Persist every executed exit into quartermaster.db so the Executive
            # Pulse reports real numbers (not n/a).
            state_store=QuartermasterStateStore(),
        )
        loop.create_task(_sentinel.run())
        print(f"Quartermaster Sentinel armed (dry-run={_sentinel.dry_run})")

        # ⚓ Quartermaster supervisor (supervisor.py): the per-wallet dip-stalk +
        # DeepSeek AI-validated King's-pick lane. Opt-in per wallet (master + sub
        # toggles). Wired into the Discord bridge below so every King's pick is ALSO
        # evaluated for armed wallets — with a cross-lane position check so it never
        # stacks a duplicate order on a ticker/side the whale/shark/kraken lanes
        # already own. Dry-run by default (no wallets have ``enabled=True`` until the
        # operator arms them from the Telegram Quartermaster panel).
        from btc_edge.quartermaster.ai_validator import DeepSeekValidator
        from btc_edge.quartermaster.models import SignalEvent
        from btc_edge.quartermaster.supervisor import Quartermaster

        async def _qm_book_source(ticker: str):
            """Fetch + parse the live book for ``ticker`` -> (book, updated_ms) | None."""
            try:
                payload = await kalshi_client.get_orderbook(ticker)
                from btc_edge.connectors.kalshi_client import parse_orderbook

                book = parse_orderbook(payload, ticker)
                return book, int(time.time() * 1000)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger("quartermaster").warning(
                    "book source failed for %s: %s", ticker, exc
                )
                return None

        async def _qm_position_check(ticker: str, side: str) -> int:
            """Held contracts on the ADMIN wallet for (ticker, side).

            This is the cross-lane duplicate guard: if the whale / shark / kraken
            lane already opened a position, the Quartermaster must not stack a
            second entry.
            """
            from btc_edge.quartermaster.sentinel import normalize_position

            try:
                data = await kalshi_client.get_positions(limit=200)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger("quartermaster").warning("position check failed: %s", exc)
                return 0
            rows = (data.get("market_positions") or data.get("positions") or []) if isinstance(data, dict) else []
            total = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if str(row.get("ticker") or "").strip().upper() != str(ticker).strip().upper():
                    continue
                pos = normalize_position(row)
                if pos is not None and pos.side == side:
                    total += pos.count
            return total

        def _qm_ai_validator() -> DeepSeekValidator | None:
            key = os.getenv("DEEPSEEK_API_KEY", "").strip()
            if not key:
                return None
            return DeepSeekValidator(api_key=key, timeout_ms=1500)

        def _qm_early_entry_gate():
            """Build the King early-entry DeepSeek gate (None when unconfigured).

            Gates EARLY King entries through a strict 3.5s DeepSeek scan; a
            PREMATURE_FADE (or any gate error) vetoes the copy-entry. Falls back to
            ``None`` (no interception) only when ``DEEPSEEK_API_KEY`` is absent.
            """
            from btc_edge.quartermaster.early_entry import build_gate_from_env

            gate = build_gate_from_env()
            return gate if gate.configured else None

        _qm_supervisor = Quartermaster(
            config_store=QuartermasterConfigStore(),
            state_store=QuartermasterStateStore(),
            kalshi_client=kalshi_client,
            book_source=_qm_book_source,
            ai_validator=_qm_ai_validator(),
            early_entry_gate=_qm_early_entry_gate(),
            position_check=_qm_position_check,
        )

        # The Quartermaster CONFIG store is SHARED with the Sentinel, so ADMIN /
        # SHIPMATE / etc. already carry ``enabled=True`` for the position guard.
        # Reusing that flag for the King's-pick entry lane would make the supervisor
        # stack a second order on top of the whale lane. The King's-pick intake is
        # therefore gated behind its OWN opt-in (default OFF) until the operator arms
        # it explicitly — the guardrails below (idempotency key + cross-lane position
        # check) keep it double-order-safe once armed.
        _qm_kings_intake = os.getenv("QUARTERMASTER_KINGS_INTAKE", "").strip().lower() in (
            "1", "true", "yes", "on",
        )

        def _kings_signal_to_event(signal: Any, ticker: str) -> SignalEvent:
            """Adapt a KingsSignal (Discord whale pick) into a Quartermaster SignalEvent."""
            side = "yes" if str(getattr(signal, "side", "yes")).lower() in ("yes", "up") else "no"
            tk = str(ticker or getattr(signal, "ticker", "") or "").strip().upper()
            ref_cents = 50
            mp = getattr(signal, "max_entry_price", None)
            if mp is not None:
                try:
                    p = float(mp)
                    ref_cents = max(1, min(99, int(round(p * 100))))
                except (TypeError, ValueError):
                    ref_cents = 50
            strike = getattr(signal, "strike_price", None)
            expires_ms = 0
            tcs = getattr(signal, "target_close_ts", None)
            if tcs:
                try:
                    expires_ms = int(float(tcs) * 1000)
                except (TypeError, ValueError):
                    expires_ms = 0
            ts = getattr(signal, "timestamp", time.time())
            signal_id = f"qm-kings:{tk}:{side}:{int(float(ts))}"
            return SignalEvent(
                signal_id=signal_id, received_at_ms=int(time.time() * 1000),
                ticker=tk, side=side, reference_price_cents=ref_cents,
                raw_note=str(getattr(signal, "raw_text", "") or ""),
                underlying_symbol=str(getattr(signal, "asset", "BTC") or "BTC").upper(),
                strike_price=float(strike) if strike is not None else None,
                contract_expires_at_ms=expires_ms,
            )

        print(
            "Quartermaster supervisor "
            + ("ARMED for King's-pick intake" if _qm_kings_intake else "armed (King's-pick intake OFF — set QUARTERMASTER_KINGS_INTAKE=true to arm)")
        )

        # 🦑 Squid: real-time manual Kalshi trade listener -> theoretical
        # $150/$300/$450 scaling -> Telegram topic 849 + Sparrow's Treasure Tally
        # grading. The DB was already initialized UP-FRONT (before the trading
        # loop); here we only wire the listener + settlement grader loop.
        if _squid_db is not None:
            from btc_edge.squid.squid_listener import SquidListener
            from btc_edge.squid.kraken_control import KrakenBroadcaster

            _squid_chat = os.getenv("SQUID_TG_CHAT_ID", "-1004487238478").strip()
            _squid_thread = os.getenv("SQUID_TG_THREAD_ID", "849").strip()

            async def _squid_send(text, *, chat_id="", thread_id="", reply_to=None):
                import httpx

                token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                if not token:
                    return None
                payload = {
                    "chat_id": chat_id or _squid_chat,
                    "text": text,
                    "disable_web_page_preview": True,
                }
                if thread_id:
                    payload["message_thread_id"] = int(thread_id)
                if reply_to:
                    payload["reply_to_message_id"] = int(reply_to)
                async with httpx.AsyncClient(timeout=15) as cli:
                    resp = await cli.post(
                        f"https://api.telegram.org/bot{token}/sendMessage", json=payload
                    )
                return resp.json()

            async def _kraken_admin_ping(text):
                import httpx

                token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                admin_id = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
                if not token or not admin_id:
                    return None
                payload = {
                    "chat_id": int(admin_id),
                    "text": text,
                    "disable_web_page_preview": True,
                }
                async with httpx.AsyncClient(timeout=15) as cli:
                    resp = await cli.post(
                        f"https://api.telegram.org/bot{token}/sendMessage", json=payload
                    )
                return resp.json()

            async def _kraken_send_dm(user_id, text):
                import httpx

                token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                if not token:
                    return None
                payload = {"chat_id": int(user_id), "text": text, "disable_web_page_preview": True}
                async with httpx.AsyncClient(timeout=15) as cli:
                    resp = await cli.post(
                        f"https://api.telegram.org/bot{token}/sendMessage", json=payload
                    )
                return resp.json()

            async def _kraken_balance(account):
                """Live equity for any copy-bot wallet (tenant OR static), else None."""
                key = str(account or "").strip().upper()
                if key.startswith("USER_"):
                    from btc_edge.execution.tenant_fanout import tenant_client, tenant_user_id

                    uid = tenant_user_id(account)
                    if uid is None:
                        return None
                    client, _reason = tenant_client(uid)
                    if client is None:
                        return None
                    bal = await client.get_balance()
                    return (bal.get("balance") or 0) / 100.0 if isinstance(bal, dict) else None
                if key == "SHIPMATE":
                    from btc_edge.kings_picks.shipmate_wallet import (
                        build_shipmate_client,
                        shipmate_fetch_balance,
                    )

                    client = build_shipmate_client()
                    if client is None:
                        return None
                    equity, _cash = await shipmate_fetch_balance(client)
                    return float(equity)
                if key == "KAIDONNO":
                    from btc_edge.kings_picks.kaidonno_wallet import (
                        build_kaidonno_client,
                        kaidonno_fetch_balance,
                    )

                    client = build_kaidonno_client()
                    if client is None:
                        return None
                    equity, _cash = await kaidonno_fetch_balance(client)
                    return float(equity)
                return None

            async def _kraken_submit(account, ticker, side, count, price, signal_id=""):
                """Route ONE Kraken copy to the right wallet's OWN client (fault-isolated)."""
                from btc_edge.execution.exposure_lock import (
                    LANE_KRAKEN,
                    acquire_directional_lease,
                    release_directional_lease_if_unfilled,
                )

                key = str(account or "").strip().upper()
                if key.startswith("USER_"):
                    from btc_edge.execution.tenant_fanout import tenant_submit

                    # tenant_submit applies the shared directional lease itself.
                    return await tenant_submit(
                        account, ticker, side, count, price,
                        signal_id=signal_id, owner_lane=LANE_KRAKEN,
                    )

                client = None
                if key == "SHIPMATE":
                    from btc_edge.kings_picks.shipmate_wallet import build_shipmate_client

                    client = build_shipmate_client()
                elif key == "KAIDONNO":
                    from btc_edge.kings_picks.kaidonno_wallet import build_kaidonno_client

                    client = build_kaidonno_client()
                if client is None:
                    return {"status": "skipped", "reason": "no_client", "account": account}

                # Shared cross-lane DIRECTIONAL lease (P1-8) on the static wallet:
                # Kraken never takes the opposite side of a Kings leg on this
                # wallet+ticker, nor stacks on another lane's same-side leg. A
                # refusal is a clean "skipped" row in the Kraken fan-out summary.
                dir_owner, dir_reason = acquire_directional_lease(
                    key, str(ticker), side, LANE_KRAKEN
                )
                if dir_owner is None:
                    return {"status": "skipped", "reason": dir_reason, "account": account}

                try:
                    resp = await client.submit_guaranteed_order(
                        ticker=str(ticker),
                        side="yes" if str(side).lower() in ("up", "yes") else "no",
                        action="buy",
                        count=int(count),
                        price=float(price),
                        maker_first=False,
                        client_order_id=f"kp-{signal_id}" if signal_id else None,
                        lane="whale",
                        bypass_exposure_cap=True,
                    )
                except Exception as exc:  # noqa: BLE001 - fault isolation per wallet
                    # Explicit 4xx only; a timeout / 5xx keeps the lease.
                    release_directional_lease_if_unfilled(key, str(ticker), dir_owner, exc=exc)
                    return {"status": "error", "reason": str(exc)[:160], "account": account}

                # Release the directional lease ONLY on a confirmed zero fill.
                release_directional_lease_if_unfilled(key, str(ticker), dir_owner, resp=resp)
                order = (resp.get("order") or resp) if isinstance(resp, dict) else {}
                status = str(order.get("status") or "").lower()
                filled = 0
                for k in ("filled_count", "filled_contracts", "yes_fill_count", "no_fill_count"):
                    try:
                        filled = int(order.get(k) or 0)
                    except (TypeError, ValueError):
                        continue
                    if filled:
                        break
                return {
                    "status": status or "placed",
                    "account": account,
                    "order_id": order.get("order_id"),
                    "filled_count": filled,
                }

            async def _kraken_fanout(play):
                from btc_edge.execution.tenant_fanout import (
                    get_tenant_fanout_store,
                    tenant_exit,
                    tenant_position,
                    tenant_submit,
                )
                from btc_edge.squid.kraken_fanout import fanout_kraken_play

                # SELL_AND_FLIP: when the listener linked an opposite-side re-entry
                # into a flip group, fan the verified two-step flip out to every
                # enabled tenant (Step A flatten via reduce-only IOC, then Step B).
                flip_gid = str(play.get("flip_group_id") or "")
                if play.get("intent") == "sell_and_flip" or flip_gid:
                    from btc_edge.squid.kraken_flip import fanout_sell_and_flip

                    from btc_edge.kings_picks.wallet_store import get_wallet_config_store

                    claim_store = get_tenant_fanout_store()
                    summary = await fanout_sell_and_flip(
                        play,
                        store=get_wallet_config_store(),
                        exit_fn=tenant_exit,
                        # Kraken lane + verified flip (Step A flattened first), so
                        # the shared directional lease replaces Kraken's OWN
                        # pre-flip leg but still refuses another lane's opposite leg.
                        open_fn=functools.partial(
                            tenant_submit, owner_lane="kraken", flip=True
                        ),
                        get_position=tenant_position,
                        get_balance=_kraken_balance,
                        seconds_to_settlement=lambda: None,
                        claim=claim_store.claim,
                        release=claim_store.release,
                    )
                    logging.getLogger("squid").info(
                        "kraken flip fanout: intent=%s results=%d for %s",
                        summary.get("intent"), len(summary.get("results", [])),
                        play.get("ticker"),
                    )
                    return summary

                summary = await fanout_kraken_play(
                    play,
                    submit=_kraken_submit,
                    send_dm=_kraken_send_dm,
                    get_balance=_kraken_balance,
                    notify_admin=_kraken_admin_ping,
                )
                logging.getLogger("squid").info(
                    "kraken fanout: attempted=%d succeeded=%d skipped=%d failed=%d for %s",
                    summary["attempted"], summary["succeeded"],
                    summary["skipped"], summary["failed"], play.get("ticker"),
                )
                return summary

            async def _squid_resolve(ticker, side):
                from btc_edge.kings_picks.wager_grader import resolve_market_result

                try:
                    market = await kalshi_client.get_market(ticker)
                except Exception:  # noqa: BLE001
                    return None
                winning = resolve_market_result(market)
                if winning is None:
                    return None
                return winning == side

            _squid = SquidListener(
                db=_squid_db,
                kalshi_client=kalshi_client,
                send_telegram=_squid_send,
                chat_id=_squid_chat,
                thread_id=_squid_thread,
                # Premium broadcast posts ONLY to @btcpearlblk. Topic 849 is already
                # covered by ``_post`` (``send_telegram``), so a dual-destination
                # broadcaster here would double-post topic 849 on every pick.
                premium_send=KrakenBroadcaster(destinations=[
                    {"chat_id": os.getenv("KRAKEN_CHANNEL", "@btcpearlblk"), "thread_id": ""},
                ]).broadcast,
                # Personal Admin confirmation DM on every detected manual pick.
                admin_ping=_kraken_admin_ping,
                # Kraken copy-trade fanout: auto-wager every paid user's copy-bot.
                fanout_fn=_kraken_fanout,
            )

            async def _squid_loop():
                while True:
                    try:
                        await _squid.grade_open_trades(_squid_resolve)
                    except Exception as exc:  # noqa: BLE001
                        logging.getLogger("squid").warning("kraken grade error: %s", exc)
                    await asyncio.sleep(60.0)

            # 🐙 KRAKEN FILL FEED — polls the ADMIN's personal Kalshi account for
            # NEW fills and feeds them into SquidListener.handle_fill. REST polling
            # (get_fills) is used for reliability; the ``squid_seen_fills`` table
            # dedups by ``trade_id`` so a re-poll or restart never double-broadcasts.
            # The FIRST poll only PRIMES the dedup table (marks pre-existing fills
            # as seen WITHOUT broadcasting), so engine start never re-broadcasts
            # history — only fills placed after startup are mirrored.
            async def _squid_fill_loop():
                from btc_edge.squid.squid_listener import normalize_kalshi_fill

                primed = False
                while True:
                    try:
                        data = await kalshi_client.get_fills(limit=100)
                        for raw in data.get("fills") or []:
                            fill_id = str(
                                raw.get("trade_id") or raw.get("fill_id") or raw.get("id") or ""
                            )
                            if not fill_id:
                                continue
                            is_new = await _squid_db.mark_seen(fill_id)
                            if not primed or not is_new:
                                continue  # priming, or already broadcast
                            await _squid.handle_fill(normalize_kalshi_fill(raw))
                        primed = True
                    except Exception as exc:  # noqa: BLE001 - a poll failure must not kill Kraken
                        logging.getLogger("squid").warning("kraken fill poll failed: %s", exc)
                    await asyncio.sleep(5.0)

            loop.create_task(_squid_loop())
            loop.create_task(_squid_fill_loop())
            print(f"Kraken armed (manual-trade mirror -> topic {_squid_thread} + @btcpearlblk)")
        _kings_listener = DiscordKingsListener(
            _kings_config,
            executor=_dual_executor,
            logger=WhaleAlphaLogger(),
            # Exact-id replay protection that survives a restart.  The age gate no
            # longer uses the listener start time as a floor (a 45s-old call must
            # survive a quick engine restart on a 15m contract), so this SQLite
            # claim is what stops a Firefox tab refresh from double-executing.
            seen_store=SeenIdStore(),
            send_telegram=_alerter.send,
            # POST-THEN-EDIT. ``edit_telegram`` lets the listener publish the whale
            # card the instant the call is parsed and then EDIT that same message
            # with the execution receipt once the order ladder finishes. Without
            # it the card could only be sent AFTER the ladder (25s maker rest +
            # up to 4 taker retries), which is the ~30s Discord->Telegram delay.
            # It also finally lets the Ollama tactical upgrade land in production.
            edit_telegram=_alerter.edit_message,
            kalshi_client=kalshi_client,
            get_spot=lambda: engine_state.btc_price,
            grader_store=_grader_store,
        )
        # SUPERVISED LANE: the Discord bridge. ``run()`` now releases port 4555 in a
        # ``finally`` so a cancelled-and-respawned bridge can re-bind cleanly.
        _supervisor.register("discord-bridge", _kings_listener.run)
        desk_agent.kings_listener = _kings_listener
        set_kings_picks(_kings_listener)
        # ⚓ Wire the Quartermaster supervisor into the King's-pick bridge so every
        # whale call is ALSO evaluated for armed wallets (opt-in + fault-isolated).
        # Gated behind QUARTERMASTER_KINGS_INTAKE so the shared Sentinel config can
        # never silently stack a second order on the whale lane.
        if _qm_kings_intake and "_qm_supervisor" in locals():
            _kings_listener.quartermaster = _qm_supervisor
            _kings_listener._qm_adapter = _kings_signal_to_event
            # The supervisor holds the ADMIN Kalshi client (single-client design), so
            # the intake routes ADMIN only. Override with a comma list to arm others.
            _kings_listener._qm_wallets = [
                w.strip() for w in os.getenv("QUARTERMASTER_KINGS_WALLETS", "ADMIN").split(",") if w.strip()
            ]
        mode = "ARMED (60% royal wager)" if _kings_config.active else "SHADOW / WATCH ONLY (until /kings_on)"
        print(f"KingsPicks Discord bridge armed — {mode}")

        # Proactive Personal Whale Control Center onboarding. The instant the
        # engine boots we (a) register the private-chat command menu, (b) push the
        # full HTML scaling console to the Admin DM and — when the Partner's
        # numeric id is already captured — to the Partner DM, and (c) post the
        # ``?start=whale_setup`` deep-link claim card to the whale group so an
        # uncaptured Partner can claim their console. Scheduled as a task so a
        # Telegram outage can never delay or block order routing.
        from btc_edge.kings_picks import personal_dm_console as _personal_console

        _console_task = loop.create_task(_personal_console.startup_onboard())
        _CONSOLE_TASKS.append(_console_task)  # keep a strong ref; never GC'd mid-flight
        print("Personal Whale Control Center onboarding scheduled (Admin DM + Partner DM + claim card)")

        # AUTONOMOUS MODEL IMPROVEMENT: the auto-tuner re-fits the execution
        # guard's parameters from the historical stores every 24h (or every 50
        # new settlements) and hot-applies them through data/tuned_params.json —
        # no restart and no operator in the loop. A strong ref is held for the
        # same reason as the console task: an un-referenced task can be GC'd.
        try:
            from btc_edge.brain.auto_tuner import auto_tuner_loop

            _tuner_task = loop.create_task(auto_tuner_loop(), name="auto-tuner")
            _CONSOLE_TASKS.append(_tuner_task)
            print("Auto-tuner armed (daily at 3am EST — admin-DM digest only)")
        except Exception as _tuner_exc:  # noqa: BLE001 - never block startup
            print(f"Auto-tuner not armed: {_tuner_exc}")
    except Exception as exc:  # noqa: BLE001 - the bridge must never block startup
        # This used to be a bare ``print`` to stdout, which is why a dead Discord
        # bridge went unnoticed: stdout is block-buffered and is lost entirely if
        # the process is killed, and the operator never saw the skip in the
        # durable log. Log at ERROR so an un-armed bridge is always visible in
        # server_err.txt, and make the message explicitly actionable.
        logging.getLogger("run_engine").error(
            "KingsPicks startup skipped — Discord whale bridge NOT armed "
            "(no Discord->Telegram calls will fire): %s",
            exc,
        )
        print(f"KingsPicks startup skipped: {exc}")

    # --- Multi-Asset Flow Scanner + KingsShadowBrain -------------------------
    # Feed live BTC/ETH/SOL spot + Kalshi BBO ticks every 1s, emit a 180s
    # mid-window 3-panel flow chart to Telegram, and wire the KingsShadowBrain
    # (Discord history grader + confluence booster) into the bridge + desk agent.
    try:
        _PROJ_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _PROJ_ROOT not in sys.path:
            sys.path.insert(0, _PROJ_ROOT)
        from multi_asset_scanner_and_brain import (
            KingsShadowBrain,
            MultiAssetMicrostructureScanner,
        )

        _flow_scanner = MultiAssetMicrostructureScanner(buffer_seconds=900)
        _kings_brain = KingsShadowBrain(db_path="data/kings_picks_audit.db")

        def _market_bbo(m: dict[str, Any]) -> tuple[int, int, float]:
            yes_bid = int(m.get("yes_bid") or 0)
            yes_ask = int(m.get("yes_ask") or 0)
            strike = float(m.get("floor_strike") or 0)
            return yes_bid, yes_ask, strike

        def _ingest(asset: str, spot: float | None, m: dict[str, Any], strike: float) -> None:
            if spot is None or spot <= 0:
                return
            yb, ya, fs = _market_bbo(m)
            if fs > 0:
                strike = fs
            _flow_scanner.ingest_tick(
                asset, time.time(), spot, strike,
                spot * 0.9999, 1.0, spot * 1.0001, 1.0,
                yb, ya, 10.0, 10.0,
            )

        async def _flow_feed_loop() -> None:
            while True:
                try:
                    _ingest("BTC", engine_state.btc_price, engine_state.kalshi_market or {},
                            engine_state.open_strike or engine_state.btc_price or 0)
                    _ingest("ETH", engine_state.eth_price, engine_state.kalshi_eth_market or {},
                            engine_state.eth_price or 0)
                    _ingest("SOL", engine_state.sol_price, engine_state.kalshi_sol_market or {},
                            engine_state.sol_price or 0)
                except Exception as exc:  # noqa: BLE001
                    logging.getLogger(__name__).debug("flow scanner feed error: %s", exc)
                await asyncio.sleep(1.0)

        async def _mid_window_heartbeat() -> None:
            """3-minute multi-asset flow sampler — LOCAL LOG ONLY.

            TELEGRAM SPAM PURGE: this used to render a PNG and upload a
            ``[ Photo ]`` ``🕐 MID-WINDOW MULTI-ASSET FLOW (BTC · ETH · SOL)``
            card every 180s, burying real Whale Calls in the feed. The chart is
            no longer rendered or uploaded at all — the same telemetry is emitted
            to the local Python log at DEBUG so nothing is lost for diagnostics.
            """
            from btc_edge.execution.gating import asset_tag

            while True:
                await asyncio.sleep(180.0)
                try:
                    lines = ["MID-WINDOW MULTI-ASSET FLOW (BTC · ETH · SOL)"]
                    for asset in ("BTC", "ETH", "SOL"):
                        tel = _flow_scanner.get_asset_window_telemetry(asset)
                        if tel.get("ready"):
                            lines.append(
                                f"{asset_tag(asset)}: Dist {tel['dist_to_strike_bps']:+.0f}bps | "
                                f"OFI {tel['weighted_ofi']:+.2f} | "
                                f"{tel['unique_metric_name']} {tel['unique_metric_val']:+.1f} | "
                                f"Edge {tel['net_edge_pct']:+.1f}%"
                            )
                    # Chart rendering intentionally DISABLED (no [ Photo ] uploads).
                    logging.getLogger(__name__).debug("\n".join(lines))
                except Exception as exc:  # noqa: BLE001
                    logging.getLogger(__name__).debug("mid-window heartbeat error: %s", exc)

        loop.create_task(_flow_feed_loop())
        loop.create_task(_mid_window_heartbeat())
        desk_agent.kings_brain = _kings_brain
        if "_kings_listener" in locals():
            _kings_listener.kings_brain = _kings_brain
        print(
            "Multi-Asset Flow Scanner + KingsShadowBrain armed "
            "(1s feed; 180s sampler is LOCAL LOG ONLY — no chart uploads)"
        )
    except Exception as exc:  # noqa: BLE001
        print(f"Flow scanner / brain startup skipped: {exc}")

    # Start the component watchdogs LAST, once every lane is registered. Each
    # watchdog spawns its lane and polls the heartbeat every 5s; a lane that has
    # not ticked for 45s is cancelled and respawned.
    loop.create_task(_supervisor.start())
    print(
        "Component supervisor armed — 45s heartbeat budget on "
        f"{', '.join(_supervisor.status()) or 'no lanes'}"
    )

    print("BTC-Edge engine starting (live-only)")
    print(f"Live trading allowed: {settings.live_trading_allowed()}")
    print(f"Trade-only keys enforced: {settings.safety.trade_only_keys}")

    # --- Reverse-SSH tunnel supervisor (built-in) --------------------------
    # Runs the Vultr relay -> local Discord bridge tunnel INSIDE the engine as a
    # background task, replacing the separate desktop console launcher. The child
    # ``ssh.exe`` is cleanly terminated on engine shutdown (see the finally block).
    _tunnel_sup = None
    if getattr(settings, "tunnel_enabled", True):
        try:
            from btc_edge.execution.tunnel_supervisor import (
                ReverseSshTunnelSupervisor,
                TunnelConfig,
                set_tunnel_supervisor,
            )
            from btc_edge.web.app import _alerter

            _tunnel_sup = ReverseSshTunnelSupervisor(
                config=TunnelConfig(
                    host=settings.tunnel_host,
                    user=settings.tunnel_user,
                    remote_port=settings.tunnel_remote_port,
                    local_port=settings.tunnel_local_port,
                    key_path=settings.tunnel_key_path,
                ),
                alerter=_alerter,
            )
            _tunnel_sup.start()
            set_tunnel_supervisor(_tunnel_sup)
            print(
                f"Reverse-SSH tunnel supervisor armed: "
                f"{_tunnel_sup.target()} -> {_tunnel_sup.local()}"
            )
        except Exception as _tun_exc:  # noqa: BLE001 - never block startup
            logging.getLogger("run_engine").error("Tunnel supervisor NOT armed: %s", _tun_exc)
            print(f"Tunnel supervisor not armed: {_tun_exc}")
    else:
        print("Reverse-SSH tunnel supervisor DISABLED (TUNNEL_ENABLED=false)")
        set_tunnel_supervisor(None)

    port = int(os.getenv("PORT", settings.web.port))
    print(f"Dashboard: http://{settings.web.host}:{port}")

    import uvicorn

    config = uvicorn.Config(app, host=settings.web.host, port=port, loop="asyncio")
    server = uvicorn.Server(config)
    try:
        loop.run_until_complete(server.serve())
    finally:
        # Cleanly tear down the child ssh.exe so the remote 4555 binding is
        # released and no orphaned tunnel survives the engine exit.
        if _tunnel_sup is not None:
            _tunnel_sup.shutdown()
    return 0


def _engine_lock_paths() -> tuple[str, str]:
    """Return ``(lock_path, meta_path)`` under ``data/`` (created if missing)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data_dir = os.path.join(root, "data")
    with contextlib.suppress(OSError):
        os.makedirs(data_dir, exist_ok=True)
    return os.path.join(data_dir, "engine.lock"), os.path.join(data_dir, "engine.lock.json")


def _acquire_single_instance_lock():
    """Cross-platform EXCLUSIVE OS file lock — the single-engine guard.

    Uses ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX to take a
    non-blocking exclusive lock on ``data/engine.lock``. The OS releases the lock
    the instant the holding process exits or crashes, so this is stale-file safe
    (no PID-recycling false positives) and it survives the ``virtualenv`` stub
    parent → base-python child re-exec, because only the child runs ``__main__``.

    On success it writes ``data/engine.lock.json`` with PID/timestamp/argv metadata
    for observability and returns the open fd (keep the reference for the process
    lifetime). Returns ``None`` when another engine already holds the lock.
    """
    import json

    lock_path, meta_path = _engine_lock_paths()
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    except OSError as exc:  # noqa: BLE001 - cannot even open the lock -> do not run blind
        print(f"engine.lock could not be opened ({exc}); refusing to start a second engine")
        return None
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    # We hold the exclusive lock — record who holds it (best-effort, never fatal).
    with contextlib.suppress(Exception), open(meta_path, "w", encoding="utf-8") as mf:
        json.dump(
            {"pid": os.getpid(), "started_at": time.time(), "argv": list(sys.argv), "cwd": os.getcwd()},
            mf,
        )
    logger.info("single-instance lock acquired (pid=%s, lock=%s)", os.getpid(), lock_path)
    return fd


def _release_single_instance_lock(fd: int | None) -> None:
    """Release the engine lock (best-effort; the OS also frees it on exit)."""
    if fd is None:
        return
    with contextlib.suppress(Exception):
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(Exception):
        os.close(fd)


if __name__ == "__main__":
    _install_crash_handlers()
    lock = _acquire_single_instance_lock()
    if lock is None:
        print("Another BTC-Edge engine is already running (data/engine.lock held). Exiting.")
        sys.exit(1)
    try:
        sys.exit(main())
    finally:
        _release_single_instance_lock(lock)

