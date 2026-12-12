"""Telegram wallet personalization menus + dual-account live scorecards.

The whale channel exposes ONE interactive surface: per-account wallet
personalization. It edits the ``wallet_configs`` row (locked reserve, tier
allocations, base unit, bot on/off) and renders the ``whale_score_ledger``
scorecard. Both are whale-scope content — they are allowed in ``-1004487238478``
by :func:`btc_edge.telegram_routing.guard_outbound_chat`.

Access control lives in :mod:`btc_edge.kings_picks.rbac`:

* ADMIN -> every wallet
* a member -> their OWN wallet only
"""

from __future__ import annotations

import logging
from typing import Any

from btc_edge.kings_picks import rbac
from btc_edge.kings_picks import quartermaster_ui
from btc_edge.kings_picks.wallet_store import (
    ACCOUNT_KEYS,
    ADMIN_ACCOUNT_KEY,
    KAIDONNO_ACCOUNT_KEY,
    KRAKEN_BOUNDS_PRESETS,
    SHIPMATE_ACCOUNT_KEY,
    SHARK_HOURLY_SCALE_CHOICES,
    SHARK_SCALE_CHOICES,
    WalletConfig,
    _coerce_shark_hourly_scale,
    _coerce_shark_scale,
    dual_scorecard_text,
    get_wallet_config_store,
    get_whale_score_store,
)

logger = logging.getLogger(__name__)
_security_log = logging.getLogger("btc_edge.security")

WALLET_CALLBACK_PREFIX = "w_cfg:"
# 🦈 SHARK BOT buttons ride their own namespace so the poller can route them
# without ever confusing a Shark tap with a Whale-Watch tap. Payload shapes:
#   ``s_cfg:main:ADMIN:on``       master 15m engine ON/OFF
#   ``s_cfg:hourly:ADMIN:off``    independent Shark 1H engine ON/OFF
#   ``s_cfg:scale:ADMIN:25``      15m allocation/scaling percentage
#   ``s_cfg:h1scale:ADMIN:10``    🦈 Shark 1H TRIAL sub-scale percentage
SHARK_CALLBACK_PREFIX = "s_cfg:"
# 🐙 KRAKEN callbacks ride their OWN namespace so a Kraken tap can never collide
# with a Whale-Watch or Shark tap. Payload shape:
#   ``kraken:toggle_hourly_outside_wallet:ADMIN`` — flip the 1H "run outside the
#   wallet" switch for one account.
KRAKEN_CALLBACK_PREFIX = "kraken:"


def _fmt_pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:.0f}%"
    except (TypeError, ValueError):
        return "n/a"


def _parse_pct(raw: Any) -> float | None:
    """Normalise '40', '40%', '0.40' to a 0..1 fraction (None when invalid)."""
    if raw is None:
        return None
    try:
        value = float(str(raw).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None
    if value > 1.0:
        value /= 100.0
    if value < 0.0:
        return None
    return value


def _account_keys_for(identity: rbac.Identity) -> tuple[str, ...]:
    """Wallets ``identity`` is allowed to personalize."""
    return tuple(k for k in ACCOUNT_KEYS if rbac.can_personalize_wallet(identity, k))


async def _account_balance(account_key: str) -> float | None:
    """Live equity for ``account_key`` (None when unavailable/offline)."""
    try:
        # SHIPMATE (Wallet 3) resolves its OWN Kalshi balance — never the admin's.
        if account_key == SHIPMATE_ACCOUNT_KEY:
            from btc_edge.kings_picks.shipmate_wallet import (
                build_shipmate_client,
                shipmate_fetch_balance,
            )

            client = build_shipmate_client()
            if client is None:
                return None
            equity, _cash = await shipmate_fetch_balance(client)
            return float(equity)
        # KAIDONNO (Wallet 4) resolves its OWN Kalshi balance — never the admin's.
        if account_key == KAIDONNO_ACCOUNT_KEY:
            from btc_edge.kings_picks.kaidonno_wallet import (
                build_kaidonno_client,
                kaidonno_fetch_balance,
            )

            client = build_kaidonno_client()
            if client is None:
                return None
            equity, _cash = await kaidonno_fetch_balance(client)
            return float(equity)
        # Full-tier tenant accounts (``USER_<id>``) resolve their OWN balance from
        # the encrypted tenant vault, never from the admin's primary client.
        if str(account_key or "").strip().upper().startswith("USER_"):
            from btc_edge.kings_picks.skubycx_wallet import (
                build_tenant_client,
                skubycx_fetch_balance,
            )

            uid = str(account_key).strip().upper().split("_", 1)[1]
            if not uid.isdigit():
                return None
            client = build_tenant_client(int(uid))
            if client is None:
                return None
            equity, _cash = await skubycx_fetch_balance(client)
            return float(equity)
        # ADMIN (and any unknown key) -> the primary operator client.
        from btc_edge.kings_picks.executor import KalshiExecutor, fetch_equity

        executor = KalshiExecutor()
        client = executor._ensure_client()
        if client is None:
            return None
        equity, _cash = await fetch_equity(client)
        return float(equity)
    except Exception as exc:  # noqa: BLE001 - a menu must always render
        logger.warning("wallet balance lookup failed for %s: %s", account_key, exc)
        return None


def build_wallet_text(
    cfg: WalletConfig, *, balance_usd: float | None = None, extra_keys: tuple[str, ...] = ()
) -> str:
    """Render the personalization block for one wallet."""
    state = "ON 🟢" if cfg.bot_enabled else "OFF 🔴"
    if balance_usd is None:
        balance_line = "💰 Live Balance: (tap Refresh)"
        tradable_line = "• Tradable after lock: (unknown)"
    else:
        bankroll_cents = max(0, int(round(float(balance_usd) * 100)))
        peak = max(cfg.high_water_bankroll_cents, bankroll_cents)
        locked = max(
            round(bankroll_cents * cfg.locked_reserve_pct),
            round(peak * cfg.locked_reserve_pct),
        )
        locked = min(locked, bankroll_cents)
        tradable = max(0, bankroll_cents - locked)
        balance_line = f"💰 Live Balance: ${balance_usd:,.2f}"
        tradable_line = (
            f"• Locked reserve: ${locked / 100:,.2f} ({_fmt_pct(cfg.locked_reserve_pct)})\n"
            f"• Tradable after lock: ${tradable / 100:,.2f}"
        )
    lines = [
        f"🐋 Whale personalization — {cfg.account_key}",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"🤖 Auto-trading: {state}",
        balance_line,
        tradable_line,
        "",
        f"🔒 Locked reserve: {_fmt_pct(cfg.locked_reserve_pct)}",
        f"📊 Normal / Bomb alloc: {_fmt_pct(cfg.standard_alloc_pct)}",
        f"🧪 Experimental alloc: {_fmt_pct(cfg.experimental_alloc_pct)}",
        f"🎯 Base unit (per 100% call): {_fmt_pct(cfg.base_unit_pct)}",
        (
            "🕒 Whale 1H (Hourly) Calls: "
            + ("🟢 ON" if cfg.whale_hourly_enabled else "🔴 OFF (15m only)")
        ),
        # 🦈 SHARK BOT — shown next to Whale Watch so BOTH engines are always
        # visible. Shark 1H is INDEPENDENT of the whale 1H lane above.
        "🦈 Shark Bot (15m Engine): "
        + ("🟢 ON" if cfg.shark_bot_enabled else "🔴 OFF"),
        "🦈 Shark 1H Engine: "
        + ("🟢 ON" if cfg.shark_hourly_enabled else "🔴 OFF"),
        f"🦈 Shark Scale (15m): {_coerce_shark_scale(cfg.shark_scale_pct)}%",
        # 🦈 SHARK 1H TRIAL SUB-SCALE — its OWN percentage dial, deliberately
        # separate from the 15m Shark Scale above so the brand-new 1H lane can be
        # run at a tiny size while it calibrates and scaled up from Telegram.
        "🦈 Shark 1H Scale (trial): "
        f"{_coerce_shark_hourly_scale(cfg.shark_hourly_scale_pct)}%",
        # ⚓ QUARTERMASTER — execution guard. Defaults OFF per wallet.
        quartermaster_ui.build_quartermaster_plain_text(cfg.account_key),
    ]
    if extra_keys:
        lines.append(f"🗂 Wallets you can edit: {', '.join(extra_keys)}")
    return "\n".join(lines)


def build_shark_text(cfg: WalletConfig) -> str:
    """🦈 SHARK BOT status block — our OWN algo engine, separate from Whale Watch.

    Rendered under the Whale-Watch personalization block so the operator always
    sees BOTH engines and can never confuse a Shark tap with a Whale tap.
    """
    main_state = "🟢 ON" if cfg.shark_bot_enabled else "🔴 OFF"
    hourly_state = "🟢 ON" if cfg.shark_hourly_enabled else "🔴 OFF"
    scale = _coerce_shark_scale(cfg.shark_scale_pct)
    # The 1H lane runs its OWN trial percentage so it can be scaled to Telegram
    # incrementally without dragging the 15m engine's sizing with it.
    hourly_scale = _coerce_shark_hourly_scale(cfg.shark_hourly_scale_pct)
    return "\n".join(
        [
            "━━━━━━━━━━━━━━━━━━━━━━",
            "🦈 SHARK BOT (our own algo engine)",
            f"🦈 15m Engine: {main_state}",
            f"🦈 1H Engine: {hourly_state}",
            f"🦈 Scale (15m): {scale}% of standard sizing",
            f"🦈 1H Scale (trial): {hourly_scale}% of 1H base stake",
        ]
    )


def shark_button_rows(account_key: str) -> list[list[dict[str, str]]]:
    """The four 🦈 Shark Bot button rows for ``account_key``.

    Row 1 flips the 15m engine, row 2 flips the independent 1H engine, row 3
    sets the 15m Shark Scale and row 4 sets the 🦈 1H TRIAL SUB-SCALE. The 1H
    row exists so the brand-new hourly lane can be scaled up incrementally from
    Telegram (5% -> 10% -> 25% -> 50% -> 100%) while it is still in trial.

    Every label shows the CURRENT state and every payload carries the OPPOSITE
    action, so one tap flips it. Widest payload is ``s_cfg:h1scale:SHIPMATE:100``
    at 27 bytes — comfortably under Telegram's 64-byte ceiling.
    """
    key = str(account_key or ADMIN_ACCOUNT_KEY).strip().upper()
    cfg = get_wallet_config_store().get_or_create(key)
    scale = _coerce_shark_scale(cfg.shark_scale_pct)
    hourly_scale = _coerce_shark_hourly_scale(cfg.shark_hourly_scale_pct)
    prefix = SHARK_CALLBACK_PREFIX
    rows: list[list[dict[str, str]]] = [
        # Row 1 — master switch for the 15-minute regular Shark engine.
        [
            _btn(
                "🦈 Shark Bot (15m Engine): 🟢 ON"
                if cfg.shark_bot_enabled
                else "🦈 Shark Bot (15m Engine): 🔴 OFF",
                f"{prefix}main:{key}:" + ("off" if cfg.shark_bot_enabled else "on"),
            )
        ],
        # Row 2 — the INDEPENDENT Shark 1H lane (never tied to whale_hourly).
        [
            _btn(
                "🦈 Shark 1H Engine: 🟢 ON"
                if cfg.shark_hourly_enabled
                else "🦈 Shark 1H Engine: 🔴 OFF",
                f"{prefix}hourly:{key}:" + ("off" if cfg.shark_hourly_enabled else "on"),
            )
        ],
        # Row 3 — the four 15m scaling steps. The active step is marked with a dot.
        [
            _btn(
                f"{'• ' if scale == pct else ''}🦈 {pct}%",
                f"{prefix}scale:{key}:{pct}",
            )
            for pct in SHARK_SCALE_CHOICES
        ],
        # Row 4 — the 🦈 1H TRIAL SUB-SCALE. Five finer steps because the hourly
        # lane is brand-new: it starts at 10% and steps up as the model earns
        # room. Its OWN namespace (``h1scale``) so a 1H tap can never be
        # mistaken for the 15m ``scale`` tap above.
        [
            _btn(
                f"{'• ' if hourly_scale == pct else ''}🦈 1H {pct}%",
                f"{prefix}h1scale:{key}:{pct}",
            )
            for pct in SHARK_HOURLY_SCALE_CHOICES
        ],
    ]
    return rows


def _btn(text: str, callback_data: str) -> dict[str, str]:
    """One inline button. ``callback_data`` must stay under 64 bytes."""
    payload = str(callback_data)
    if len(payload.encode("utf-8")) > 64:  # Telegram hard limit
        payload = payload.encode("utf-8")[:64].decode("utf-8", "ignore")
    return {"text": text, "callback_data": payload}


def build_wallet_panel(
    account_key: str,
    *,
    balance_usd: float | None = None,
    identity: rbac.Identity | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build the personalization message + inline keyboard for ``account_key``."""
    key = str(account_key or ADMIN_ACCOUNT_KEY).strip().upper()
    cfg = get_wallet_config_store().get_or_create(key)
    allowed = _account_keys_for(identity) if identity is not None else ACCOUNT_KEYS
    text = build_wallet_text(cfg, balance_usd=balance_usd, extra_keys=allowed)
    rows: list[list[dict[str, str]]] = [
        [
            {"text": "🟢 TURN AUTO ON", "callback_data": f"{WALLET_CALLBACK_PREFIX}on:{key}"},
            {"text": "🔴 TURN AUTO OFF", "callback_data": f"{WALLET_CALLBACK_PREFIX}off:{key}"},
        ],
        # 🚀 ONE-TAP 100% REBUILD MODE — unlocks the vault, opens the full base
        # unit and points every Regular Whale Call at 100% of available cash.
        # Kept on its own row so it can never be tapped by accident next to a
        # 25% button. Payload is 17 bytes: ``w_cfg:rebuild:ADMIN``.
        [
            {
                "text": "🚀 100% Whale Rebuild Mode (Use 100% Cash)",
                "callback_data": f"{WALLET_CALLBACK_PREFIX}rebuild:{key}",
            }
        ],
        # 🕒 WHALE 1H CALLS — persistent hourly-lane toggle on its OWN row so it
        # can never be mis-tapped next to a sizing button. Payload is 19 bytes:
        # ``w_cfg:hourly:ADMIN:on``. Default is OFF (15m KXBTC15M only).
        [
            {
                "text": (
                    "🕒 Whale 1H Calls: 🟢 ON"
                    if get_wallet_config_store().get_or_create(key).whale_hourly_enabled
                    else "🕒 Whale 1H Calls: 🔴 OFF"
                ),
                "callback_data": f"{WALLET_CALLBACK_PREFIX}hourly:{key}:"
                + (
                    "off"
                    if get_wallet_config_store().get_or_create(key).whale_hourly_enabled
                    else "on"
                ),
            }
        ],
        # 🦈 SHARK BOT — our OWN algo engine. Three dedicated rows (15m master,
        # independent 1H lane, four scaling steps) so Shark controls never sit
        # adjacent to a Whale-Watch sizing button. Both lanes default OFF.
        *shark_button_rows(key),
        # ⚓ QUARTERMASTER — execution guard. Master switch always visible; the
        # four sub-toggles render once the master is ON. Defaults OFF per wallet.
        *quartermaster_ui.quartermaster_button_rows(key),
        [
            {"text": "Lock 0%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lock:{key}:0"},
            {"text": "25%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lock:{key}:25"},
            {"text": "40%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lock:{key}:40"},
            {"text": "50%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lock:{key}:50"},
        ],
        [
            {"text": "Std 25%", "callback_data": f"{WALLET_CALLBACK_PREFIX}std:{key}:25"},
            {"text": "50%", "callback_data": f"{WALLET_CALLBACK_PREFIX}std:{key}:50"},
            {"text": "75%", "callback_data": f"{WALLET_CALLBACK_PREFIX}std:{key}:75"},
            {"text": "💎 100%", "callback_data": f"{WALLET_CALLBACK_PREFIX}std:{key}:100"},
        ],
        [
            {"text": "Exp 10%", "callback_data": f"{WALLET_CALLBACK_PREFIX}exp:{key}:10"},
            {"text": "25%", "callback_data": f"{WALLET_CALLBACK_PREFIX}exp:{key}:25"},
            {"text": "50%", "callback_data": f"{WALLET_CALLBACK_PREFIX}exp:{key}:50"},
        ],
        [
            {"text": "Unit 5%", "callback_data": f"{WALLET_CALLBACK_PREFIX}unit:{key}:5"},
            {"text": "10%", "callback_data": f"{WALLET_CALLBACK_PREFIX}unit:{key}:10"},
            {"text": "20%", "callback_data": f"{WALLET_CALLBACK_PREFIX}unit:{key}:20"},
        ],
        # Longshot (<=35c) scaling. 0% means "manual only" — the sub-5ms shield
        # still evaluates the call, it just never auto-fires.
        [
            {"text": "🎯 Lng 10%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lng:{key}:10"},
            {"text": "15%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lng:{key}:15"},
            {"text": "25%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lng:{key}:25"},
            {"text": "🛡️ 0%", "callback_data": f"{WALLET_CALLBACK_PREFIX}lng:{key}:0"},
        ],
    ]
    if len(allowed) > 1:
        switcher = [
            {
                "text": f"➡️ {other}",
                "callback_data": f"{WALLET_CALLBACK_PREFIX}sel:{other}",
            }
            for other in allowed
            if other != key
        ]
        if switcher:
            rows.append(switcher)
    rows.append(
        [
            {"text": "🔄 Refresh", "callback_data": f"{WALLET_CALLBACK_PREFIX}refresh:{key}"},
            {"text": "♻️ Reset", "callback_data": f"{WALLET_CALLBACK_PREFIX}reset:{key}"},
            {"text": "🏆 Scorecard", "callback_data": f"{WALLET_CALLBACK_PREFIX}score:{key}"},
        ]
    )
    return text, {"inline_keyboard": rows}


def build_wallet_scorecard_text(account_key: str | None = None) -> str:
    """Whale-channel safe live scorecard (both accounts when ``account_key`` is None)."""
    if account_key:
        return get_whale_score_store().live_scorecard_text(account_key)
    return dual_scorecard_text()


_ON_WORDS = frozenset({"on", "true", "1", "enable", "enabled", "arm", "armed", "start"})
_OFF_WORDS = frozenset({"off", "false", "0", "disable", "disabled", "disarm", "stop"})
#: Read-only or risk-reducing wallet controls: never blocked on one's own account.
_PROTECTIVE_WALLET_ACTIONS = frozenset({"off", "refresh", "sync", "score", "sel", "grader"})
#: Controls that switch NEW entries on: need an ACTIVE membership.
_ACTIVATING_WALLET_ACTIONS = frozenset({"on", "rebuild", "reset"})
#: ``action -> WalletConfig flag`` for the on/off lane toggles.
_WALLET_TOGGLE_FLAGS = {"hourly": "whale_hourly_enabled", "kraken": "kraken_enabled"}
_SHARK_TOGGLE_FLAGS = {"main": "shark_bot_enabled", "hourly": "shark_hourly_enabled"}


def _toggle_class(flag: str, value: Any, account_key: str) -> str:
    """Turning a lane OFF is protective; turning it ON is activating."""
    from btc_edge.accounts.access_control import CLASS_ACTIVATE, CLASS_PROTECTIVE

    want = str(value or "").strip().lower()
    if want in _OFF_WORDS:
        return CLASS_PROTECTIVE
    if want in _ON_WORDS:
        return CLASS_ACTIVATE
    try:  # a plain toggle: the CURRENT state decides the direction
        cfg = get_wallet_config_store().get(account_key)
        currently_on = bool(getattr(cfg, flag, False)) if cfg is not None else False
    except Exception:  # noqa: BLE001 - unknown state is treated as arming (fail closed)
        currently_on = False
    return CLASS_PROTECTIVE if currently_on else CLASS_ACTIVATE


def _wallet_action_class(action: str, value: Any, account_key: str) -> str:
    from btc_edge.accounts.access_control import (
        CLASS_ACTIVATE,
        CLASS_CONFIGURE,
        CLASS_PROTECTIVE,
    )

    if action in _PROTECTIVE_WALLET_ACTIONS:
        return CLASS_PROTECTIVE
    if action in _ACTIVATING_WALLET_ACTIONS:
        return CLASS_ACTIVATE
    if action in _WALLET_TOGGLE_FLAGS:
        return _toggle_class(_WALLET_TOGGLE_FLAGS[action], value, account_key)
    return CLASS_CONFIGURE


def _shark_action_class(action: str, value: Any, account_key: str) -> str:
    from btc_edge.accounts.access_control import CLASS_CONFIGURE

    if action in _SHARK_TOGGLE_FLAGS:
        return _toggle_class(_SHARK_TOGGLE_FLAGS[action], value, account_key)
    return CLASS_CONFIGURE


def _deny(
    identity: rbac.Identity, account_key: str, action_class: str | None = None
) -> str | None:
    """Return the denial text when ``identity`` may not run this control.

    Scope comes from ``rbac`` (identity derived from the authenticated Telegram
    ``from.id``). For non-admins the unified tenant tree then gates by tier and
    lifecycle: a signals-only tier gets the upgrade prompt, a paused/expired/
    revoked member keeps protective controls only. Fails closed.
    """
    if identity.is_stranger:
        return "❌ Access denied."
    if not rbac.can_use_whale(identity):
        return "❌ Whale access required."
    if not rbac.can_personalize_wallet(identity, account_key):
        _security_log.warning(
            "SECURITY cross-tenant wallet request denied: caller=%s role=%s target=%s",
            _mask_id(identity.user_id), identity.role, account_key or "-",
        )
        return rbac.wallet_denial_text(account_key)
    if action_class is None or identity.is_admin:
        return None
    from btc_edge.accounts.access_control import AccessDenied, authorize_account_action

    try:
        authorize_account_action(account_key, action_class)
    except AccessDenied as exc:
        logger.info("wallet control blocked for %s (%s): %s", account_key, action_class, exc.reason)
        return exc.user_message
    return None


def _mask_id(uid: Any) -> str:
    return f"…{str(uid)[-3:]}" if uid else "anonymous"


def _apply_wallet_action(
    action: str, account_key: str, value: str | None
) -> str:
    """Mutate the wallet config for one button press. Returns the receipt text."""
    store = get_wallet_config_store()
    if action == "on":
        cfg = store.set_bot_enabled(account_key, True)
        return wallet_scope_text(f"✅ {account_key}: AUTO-TRADING ON 🟢\n{cfg.summary()}")
    if action == "off":
        cfg = store.set_bot_enabled(account_key, False)
        return wallet_scope_text(f"✅ {account_key}: AUTO-TRADING OFF 🔴\n{cfg.summary()}")
    if action == "reset":
        cfg = store.reset(account_key)
        return wallet_scope_text(
            f"♻️ {account_key}: personalization reset to defaults\n{cfg.summary()}"
        )
    if action == "hourly":
        # 🕒 WHALE 1H CALLS — the persistent hourly-lane toggle. ``value`` may be
        # ``on``/``off`` (explicit) or absent (plain toggle). OFF is the default:
        # the whale lane snipes 15-minute KXBTC15M calls only until armed.
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "enable", "enabled", "arm", "armed"}:
            cfg = store.set_whale_hourly_enabled(account_key, True)
            headline = "✅ WHALE 1H CALLS ARMED 🟢"
        elif want in {"off", "false", "0", "disable", "disabled", "disarm"}:
            cfg = store.set_whale_hourly_enabled(account_key, False)
            headline = "⏸️ WHALE 1H CALLS DISARMED 🔴"
        else:
            cfg = store.toggle_whale_hourly_enabled(account_key)
            headline = (
                "✅ WHALE 1H CALLS ARMED 🟢"
                if cfg.whale_hourly_enabled
                else "⏸️ WHALE 1H CALLS DISARMED 🔴"
            )
        return wallet_scope_text(
            f"{headline}\n"
            f"{account_key}: 🕒 1H lane {'ON' if cfg.whale_hourly_enabled else 'OFF'} — "
            "hourly KXBTCD Whale Calls are "
            f"{'live-fired' if cfg.whale_hourly_enabled else 'skipped (15m KXBTC15M only)'}.\n"
            f"{cfg.summary()}"
        )
    if action == "kraken":
        # 🐙 KRAKEN (rebranded Squid) — the manual-trade mirror ON/OFF. OFF by
        # default. ``value`` is on/off (explicit) or absent (plain toggle).
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "enable", "enabled", "arm", "armed"}:
            cfg = store.set_kraken_enabled(account_key, True)
            headline = "✅ KRAKEN MIRROR ARMED 🟢"
        elif want in {"off", "false", "0", "disable", "disabled", "disarm"}:
            cfg = store.set_kraken_enabled(account_key, False)
            headline = "⏸️ KRAKEN MIRROR DISARMED 🔴"
        else:
            cfg = store.toggle_kraken_enabled(account_key)
            headline = (
                "✅ KRAKEN MIRROR ARMED 🟢"
                if cfg.kraken_enabled
                else "⏸️ KRAKEN MIRROR DISARMED 🔴"
            )
        return wallet_scope_text(
            f"{headline}\n"
            f"{account_key}: 🐙 Kraken {'ON' if cfg.kraken_enabled else 'OFF'} — "
            f"${cfg.kraken_wager_floor_usd:.0f}-${cfg.kraken_wager_ceiling_usd:.0f} wagers, "
            f"{_fmt_pct(cfg.kraken_alloc_pct)} slice.\n"
            f"{cfg.summary()}"
        )
    if action == "kraken_alloc":
        # 🐙 KRAKEN COPY % — the % of this wallet's bankroll to wager per Kraken play.
        pct = _parse_pct(value)
        if pct is None:
            return f"❌ kraken_alloc: invalid percentage {value!r}"
        cfg = store.set_kraken_alloc_pct(account_key, pct)
        return wallet_scope_text(
            f"✅ {account_key}: 🐙 Kraken copy wager → {_fmt_pct(pct)} of bankroll\n"
            f"{cfg.summary()}"
        )
    if action == "kraken_bounds":
        # 🐙 KRAKEN wager-bounds PRESETS. ``value`` is the preset key
        # (conservative/standard/aggressive). Unknown presets are rejected, and
        # ``set_kraken_wager_bounds`` re-validates floor <= ceiling before write.
        key = str(value or "").strip().lower()
        preset = KRAKEN_BOUNDS_PRESETS.get(key)
        if preset is None:
            choices = ", ".join(KRAKEN_BOUNDS_PRESETS)
            return f"❌ Unknown Kraken bounds preset {value!r} (choose: {choices})"
        floor, ceiling = preset
        try:
            cfg = store.set_kraken_wager_bounds(account_key, floor, ceiling)
        except ValueError as exc:
            return f"❌ {exc}"
        label = {
            "conservative": "CONSERVATIVE ($150–$300)",
            "standard": "STANDARD ($150–$500)",
            "aggressive": "AGGRESSIVE ($300–$500)",
        }.get(key, key)
        return wallet_scope_text(
            f"✅ {account_key}: 🐙 Kraken bounds → {label}\n"
            f"${cfg.kraken_wager_floor_usd:.0f}-${cfg.kraken_wager_ceiling_usd:.0f} per wager.\n"
            f"{cfg.summary()}"
        )
    if action == "rebuild":
        # 🚀 ONE-TAP 100% REBUILD MODE. Unlocks the vault AND opens the full base
        # unit so every Regular 50-60c Whale Call compounds the ENTIRE available
        # cash. Only the whale lane spends this money (the automated Hourly lane
        # hard-pauses while this is on), so nothing competes for the bankroll.
        cfg = store.update(
            account_key,
            locked_reserve_pct=0.0,
            base_unit_pct=1.0,
            standard_alloc_pct=1.0,
            bot_enabled=True,
        )
        return wallet_scope_text(
            "🚀 100% WHALE REBUILD MODE ARMED\n"
            f"✅ {account_key}: lock 0% · base unit 100% · Regular 100%\n"
            "🐋 Every Regular Whale Call now compounds 100% of available cash.\n"
            "⏸ Hourly BTC sniper is hard-paused while this is active.\n"
            f"{cfg.summary()}"
        )
    if action in {"lock", "std", "exp", "lng", "unit"}:
        pct = _parse_pct(value)
        if pct is None:
            return f"❌ {action}: invalid percentage {value!r}"
        field = {
            "lock": "locked_reserve_pct",
            "std": "standard_alloc_pct",
            "exp": "experimental_alloc_pct",
            "lng": "longshot_alloc_pct",
            "unit": "base_unit_pct",
        }[action]
        cfg = store.update(account_key, **{field: pct})
        label = {
            "lock": "Locked reserve",
            "std": "Regular (50-60c) allocation",
            "exp": "Experimental allocation",
            "lng": "Longshot (<=35c) allocation",
            "unit": "Base unit",
        }[action]
        return wallet_scope_text(
            f"✅ {account_key}: {label} → {_fmt_pct(pct)}\n{cfg.summary()}"
        )
    # 🕒 1H WHALE LANE SCALING — a SEPARATE dial from the 15m ``std`` band. Hourly
    # calls arrive in back-to-back bursts (often with a 15m call at the same time)
    # and are held ~4x longer, so they are sized on their own percentage. ``0``
    # disables the override so hourly falls back to the 15m tier band.
    if action in {"h1alloc", "whale_1h_alloc"}:
        pct = _parse_pct(value)
        if pct is None:
            return f"❌ {action}: invalid percentage {value!r}"
        cfg = store.update(account_key, whale_1h_alloc_pct=pct)
        note = (
            "override DISABLED — hourly calls fall back to the 15m band"
            if pct <= 0
            else (
                f"hourly calls now sized at {_fmt_pct(pct)} "
                f"(15m Regular band stays {_fmt_pct(cfg.standard_alloc_pct)})"
            )
        )
        return wallet_scope_text(
            f"✅ {account_key}: 🕒 1H Whale allocation → {_fmt_pct(pct)}\n"
            f"{note}\n{cfg.summary()}"
        )
    if action == "grader":
        # The 3-family Whale Grader showcase, requested from the DM console.
        try:
            from btc_edge.kings_picks.whale_grader import (
                format_showcase_only,
                get_grader_store,
            )

            store_grader = get_grader_store()
            stats, overall = store_grader.showcase_stats()
            return format_showcase_only(family_stats=stats, overall=overall)
        except Exception as exc:  # noqa: BLE001 - a menu must always render
            logger.warning("grader showcase render failed: %s", exc)
            return wallet_scope_text("🏆 Whale Grader: no graded calls yet.")
    return "❌ Unknown wallet action"


def _apply_shark_action(action: str, account_key: str, value: str | None) -> str:
    """Mutate the 🦈 Shark Bot config for one button press. Returns the receipt.

    ``action`` is one of ``main`` (15m master), ``hourly`` (independent 1H lane),
    ``scale`` (the 15m allocation percentage) or ``h1scale`` (the 🦈 1H TRIAL
    SUB-SCALE percentage). ``value`` may be ``on``/``off`` (explicit) or absent
    (plain toggle) for the two lanes, and a percentage for the scale actions.
    """
    store = get_wallet_config_store()
    if action == "main":
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "enable", "enabled", "arm", "armed", "start"}:
            cfg = store.set_shark_bot_enabled(account_key, True)
            headline = "✅ SHARK BOT 15m ENGINE ARMED 🟢"
        elif want in {"off", "false", "0", "disable", "disabled", "disarm", "stop"}:
            cfg = store.set_shark_bot_enabled(account_key, False)
            headline = "⏸️ SHARK BOT 15m ENGINE DISARMED 🔴"
        else:
            cfg = store.toggle_shark_bot_enabled(account_key)
            headline = (
                "✅ SHARK BOT 15m ENGINE ARMED 🟢"
                if cfg.shark_bot_enabled
                else "⏸️ SHARK BOT 15m ENGINE DISARMED 🔴"
            )
        return wallet_scope_text(
            f"{headline}\n"
            f"{account_key}: 🦈 15m engine {'ON' if cfg.shark_bot_enabled else 'OFF'} — "
            "our own 15-minute signal lane is "
            f"{'live-firing' if cfg.shark_bot_enabled else 'standing down'}.\n"
            f"{cfg.summary()}"
        )
    if action == "hourly":
        # 🦈 SHARK 1H ENGINE — INDEPENDENT of ``whale_hourly_enabled``. Arming or
        # disarming this lane must never touch the Whale-Watch 1H lane.
        want = str(value or "").strip().lower()
        if want in {"on", "true", "1", "enable", "enabled", "arm", "armed", "start"}:
            cfg = store.set_shark_hourly_enabled(account_key, True)
            headline = "✅ SHARK 1H ENGINE ARMED 🟢"
        elif want in {"off", "false", "0", "disable", "disabled", "disarm", "stop"}:
            cfg = store.set_shark_hourly_enabled(account_key, False)
            headline = "⏸️ SHARK 1H ENGINE DISARMED 🔴"
        else:
            cfg = store.toggle_shark_hourly_enabled(account_key)
            headline = (
                "✅ SHARK 1H ENGINE ARMED 🟢"
                if cfg.shark_hourly_enabled
                else "⏸️ SHARK 1H ENGINE DISARMED 🔴"
            )
        return wallet_scope_text(
            f"{headline}\n"
            f"{account_key}: 🦈 1H engine {'ON' if cfg.shark_hourly_enabled else 'OFF'} — "
            "Shark 1H contracts are "
            f"{'live-fired' if cfg.shark_hourly_enabled else 'skipped'} "
            "(independent of the 🕒 Whale 1H lane).\n"
            f"{cfg.summary()}"
        )
    if action == "scale":
        pct = _coerce_shark_scale(value)
        cfg = store.set_shark_scale_pct(account_key, pct)
        return wallet_scope_text(
            f"✅ SHARK SCALE → {cfg.shark_scale_pct}%\n"
            f"{account_key}: 🦈 standard position sizing is now scaled to "
            f"{cfg.shark_scale_pct}% when the Shark Bot is armed.\n"
            f"{cfg.summary()}"
        )
    if action == "h1scale":
        # 🦈 SHARK 1H TRIAL SUB-SCALE — the dedicated percentage dial for the
        # brand-new hourly lane. It only ever touches ``shark_hourly_scale_pct``,
        # so scaling the 1H lane up from Telegram can never move the 15m engine's
        # ``shark_scale_pct`` (and vice versa).
        pct = _coerce_shark_hourly_scale(value)
        cfg = store.set_shark_hourly_scale_pct(account_key, pct)
        note = (
            "full 1H base stake"
            if cfg.shark_hourly_scale_pct >= 100
            else "of the 1H base stake"
        )
        return wallet_scope_text(
            f"✅ SHARK 1H SCALE → {cfg.shark_hourly_scale_pct}%\n"
            f"{account_key}: 🦈 1-hour lane sizing is now {cfg.shark_hourly_scale_pct}% "
            f"({note}). The 15m Shark Scale stays at "
            f"{_coerce_shark_scale(cfg.shark_scale_pct)}%.\n"
            f"{cfg.summary()}"
        )
    return "❌ Unknown shark action"


async def handle_shark_callback(
    callback_data: str,
    user_id: Any,
    username: Any = None,
    chat_id: Any = None,
) -> str:
    """Handle a 🦈 Shark Bot button press. Returns the receipt text."""
    if not str(callback_data or "").startswith(SHARK_CALLBACK_PREFIX):
        return "❌ Invalid shark callback data"
    identity = rbac.classify_identity(user_id, username, chat_id)
    action_blob = str(callback_data)[len(SHARK_CALLBACK_PREFIX):]
    pieces = action_blob.split(":")
    action = pieces[0].strip().lower() if pieces else ""
    account_key = str(pieces[1] if len(pieces) > 1 else "").strip().upper()
    value = pieces[2] if len(pieces) > 2 else None
    if not account_key:
        return "❌ Missing account"
    denial = _deny(identity, account_key, _shark_action_class(action, value, account_key))
    if denial:
        logger.warning(
            "shark callback denied: user=%r action=%r account=%r",
            user_id, action, account_key,
        )
        return denial
    return _apply_shark_action(action, account_key, value)


def callback_shark_account(callback_data: Any) -> str:
    """Recover the account key from ``s_cfg:<action>:<ACCOUNT>[:<val>]``."""
    text = str(callback_data or "")
    if not text.startswith(SHARK_CALLBACK_PREFIX):
        return ""
    pieces = text[len(SHARK_CALLBACK_PREFIX):].split(":")
    if len(pieces) >= 2:
        return str(pieces[1]).strip().upper()
    return ""


async def handle_kraken_callback(
    callback_data: str,
    user_id: Any,
    username: Any = None,
    chat_id: Any = None,
) -> str:
    """Handle a 🐙 Kraken button press (``kraken:<action>:<ACCOUNT>``).

    Kept in its own namespace so a Kraken tap can never collide with a Whale or
    Shark callback. Currently supports ``toggle_hourly_outside_wallet``.
    """
    if not str(callback_data or "").startswith(KRAKEN_CALLBACK_PREFIX):
        return "❌ Invalid kraken callback data"
    identity = rbac.classify_identity(user_id, username, chat_id)
    blob = str(callback_data)[len(KRAKEN_CALLBACK_PREFIX):]
    pieces = blob.split(":")
    action = pieces[0].strip().lower() if pieces else ""
    account_key = str(pieces[1] if len(pieces) > 1 else "").strip().upper()
    if not account_key:
        return "❌ Missing account"
    from btc_edge.accounts.access_control import CLASS_CONFIGURE

    denial = _deny(identity, account_key, CLASS_CONFIGURE)
    if denial:
        logger.warning(
            "kraken callback denied: user=%r action=%r account=%r",
            user_id, action, account_key,
        )
        return denial

    store = get_wallet_config_store()
    if action == "toggle_hourly_outside_wallet":
        cfg = store.toggle_kraken_hourly_outside_wallet(account_key)
        state = "🟢 ON" if cfg.kraken_hourly_outside_wallet else "🔴 OFF"
        note = (
            "Hourly Kraken copies now size OUTSIDE the locked-reserve budget."
            if cfg.kraken_hourly_outside_wallet
            else "Hourly Kraken copies size inside the wallet budget."
        )
        return wallet_scope_text(
            f"✅ {account_key}: 🐙 Kraken 1H 'run outside the wallet' → {state}\n{note}\n"
            f"{cfg.summary()}"
        )
    return "❌ Unknown kraken action"


async def handle_wallet_callback(
    callback_data: str,
    user_id: Any,
    username: Any = None,
    chat_id: Any = None,
) -> str:
    """Handle a wallet personalization button press. Returns the receipt text."""
    if not str(callback_data or "").startswith(WALLET_CALLBACK_PREFIX):
        return "❌ Invalid callback data"
    identity = rbac.classify_identity(user_id, username, chat_id)
    action_blob = str(callback_data)[len(WALLET_CALLBACK_PREFIX):]
    pieces = action_blob.split(":")
    action = pieces[0].strip().lower() if pieces else ""
    if action == "sel":
        account_key = str(pieces[1] if len(pieces) > 1 else "").strip().upper()
        denial = _deny(identity, account_key, _wallet_action_class("sel", None, account_key))
        if denial:
            return denial
        return f"↪️ Switched to {account_key}. Send /wallet {account_key} to open it."
    account_key = str(pieces[1] if len(pieces) > 1 else "").strip().upper()
    value = pieces[2] if len(pieces) > 2 else None
    if not account_key:
        return "❌ Missing account"
    denial = _deny(identity, account_key, _wallet_action_class(action, value, account_key))
    if denial:
        logger.warning(
            "wallet callback denied: user=%r action=%r account=%r", user_id, action, account_key
        )
        return denial
    if action in {"refresh", "sync"}:
        cfg = store_get(account_key)
        balance = await _account_balance(account_key)
        return build_wallet_text(cfg, balance_usd=balance, extra_keys=_account_keys_for(identity))
    if action == "score":
        return build_wallet_scorecard_text(account_key)
    return _apply_wallet_action(action, account_key, value)


def store_get(account_key: str) -> WalletConfig:
    """Return the (auto-created) wallet config row for ``account_key``."""
    return get_wallet_config_store().get_or_create(account_key)


def wallet_command_target(identity: rbac.Identity, raw: Any = None) -> str | None:
    """Resolve the wallet account a ``/wallet*`` command should target."""
    allowed = _account_keys_for(identity)
    if not allowed:
        return None
    requested = str(raw or "").strip().upper()
    if requested in allowed:
        return requested
    return allowed[0]


def wallet_help_text(identity: rbac.Identity) -> str:
    """Usage block for the wallet personalization commands."""
    allowed = _account_keys_for(identity)
    if not allowed:
        return "❌ Access denied."
    lines = [
        "🐋 Whale personalization",
        f"🗂 Wallets you can edit: {', '.join(allowed)}",
        "",
        "/wallet [ACCOUNT] — open the personalization menu",
        "/wallet_lock <pct> — locked reserve %",
        "/wallet_std <pct> — Normal / Bomb allocation %",
        "/wallet_exp <pct> — Experimental allocation %",
        "/wallet_unit <pct> — base unit % per 100%-scaled call",
        "/scorecard [ACCOUNT] — live settlement scorecard",
        "",
        "🦈 SHARK BOT (our own algo engine — separate from Whale Watch)",
        "/shark on|off — master switch for the 15m Shark engine",
        "/shark_1h on|off — independent Shark 1H engine",
        "/shark_scale <10|25|50|100> — 15m allocation/scaling percentage",
        "/shark_1h_scale <5|10|25|50|100> — 🦈 1H TRIAL sub-scale percentage",
    ]
    return "\n".join(lines)


def set_wallet_field(
    identity: rbac.Identity, account_key: str, field: str, raw: Any
) -> str:
    """Apply a ``/wallet_*`` command to ``account_key`` (permission-checked)."""
    from btc_edge.accounts.access_control import CLASS_CONFIGURE

    denial = _deny(identity, account_key, CLASS_CONFIGURE)
    if denial:
        return denial
    pct = _parse_pct(raw)
    if pct is None:
        return f"usage: {field} <pct 0-95>"
    store = get_wallet_config_store()
    try:
        cfg = store.update(account_key, **{field: pct})
    except Exception as exc:  # noqa: BLE001
        logger.warning("wallet update failed (%s.%s): %s", account_key, field, exc)
        return "❌ wallet update failed"
    return wallet_scope_text(f"✅ {account_key}: {cfg.summary()}")


def wallet_scope_text(text: Any) -> str:
    """Make sure a wallet receipt/menu renders inside the whale channel.

    :func:`btc_edge.telegram_routing.guard_outbound_chat` only lets whale-scope
    text into ``-1004487238478`` — wallet personalization menus and scorecards.
    Receipts produced by ``set_wallet_field`` / ``_apply_wallet_action`` start
    with a bare ``✅ ADMIN: ...`` summary that carries no whale marker, so it
    would be silently rerouted to the Admin DM. Prefixing the block with the
    canonical ``Whale personalization`` marker keeps it in the group without
    ever exposing Standard-System diagnostics.
    """
    body = str(text or "").strip()
    lowered = body.casefold()
    if "whale personalization" in lowered or "whale scorecard" in lowered:
        return body
    return "🐋 Whale personalization\n" + body


async def account_balance(account_key: str) -> float | None:
    """Public alias of :func:`_account_balance` (live equity for ``account_key``)."""
    return await _account_balance(account_key)


def callback_account(callback_data: Any) -> str:
    """Recover the account key encoded in a ``w_cfg:<action>:<ACCOUNT>[:<val>]`` payload."""
    text = str(callback_data or "")
    if not text.startswith(WALLET_CALLBACK_PREFIX):
        return ""
    pieces = text[len(WALLET_CALLBACK_PREFIX):].split(":")
    if len(pieces) >= 2:
        return str(pieces[1]).strip().upper()
    return ""


__all__ = [
    "KRAKEN_CALLBACK_PREFIX",
    "SHARK_CALLBACK_PREFIX",
    "WALLET_CALLBACK_PREFIX",
    "account_balance",
    "build_shark_text",
    "build_wallet_panel",
    "build_wallet_scorecard_text",
    "build_wallet_text",
    "callback_account",
    "callback_shark_account",
    "handle_kraken_callback",
    "handle_shark_callback",
    "handle_wallet_callback",
    "set_wallet_field",
    "shark_button_rows",
    "store_get",
    "wallet_command_target",
    "wallet_help_text",
    "wallet_scope_text",
]
