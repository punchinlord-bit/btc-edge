"""Verification suite for the STATIC third Kalshi execution wallet (Wallet 3).

This module locks down the three things that can silently break the
``shipmate`` lane without any test failing elsewhere:

1. **Ed25519 auth material.** ``.env`` carries the shipmate PEM as ONE line with
   literal ``\\n`` escapes. ``_normalize_pem_text`` must rebuild loadable PEM for
   BOTH single-line and multi-line material, and the signer must auto-detect
   Ed25519 (64-byte signature) vs RSA-PSS (256-byte signature) without ever
   applying RSA padding to an Ed25519 key.

2. **Three-wallet fan-out.** ``DualKalshiExecutor._execute_whale_signal_locked``
   must transmit ADMIN first, then fire PARTNER + SHIPMATE concurrently under
   ONE ``asyncio.gather(..., return_exceptions=True)``. A shipmate failure must
   be fault-isolated: the ADMIN and PARTNER legs keep their real statuses.

3. **@l1lmanss authorization + ``/shipmate`` command routing.** The third wallet
   is gated exactly like the partner lane (private DM + pinned user id + admin),
   and ``/shipmate`` dispatches to the shipmate panel — never to the partner
   panel — while a stranger is refused.

Nothing here is mocked "of the code under test": the PEM path uses the real
``KalshiSigner``, the fan-out drives the real ``_execute_whale_signal_locked``
body, and the routing test exercises the real ``_handle_command`` dispatcher.
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import pytest

from btc_edge.connectors.kalshi_client import KalshiSigner, _normalize_pem_text
from btc_edge.kings_picks.dual_executor import (
    ADMIN_ACCOUNT_KEY,
    PARTNER_ACCOUNT_KEY,
    SHIPMATE_ACCOUNT_KEY,
    DualKalshiExecutor,
    PartnerConfig,
    ShipmateConfig,
)
from btc_edge.kings_picks.longshot_arbiter import (
    DECISION_AUTO_STANDARD,
    ArbiterVerdict,
)
from btc_edge.kings_picks.shipmate_state import ShipmateState, ShipmateStateStore
from btc_edge.kings_picks.signal_parser import parse_kings_signal

# A real ``#knigts-calls`` whale call (direction header, exact contract ticker,
# whale entry cap, Kalshi deep link). Reused from the production parser fixtures.
WHALE_CALL = (
    "# ⬇️ No · $75,700\n"
    "Market `KXBTCD-26NOV0812-T75699.99`\n"
    "Entry **63.6¢**\n"
    "[↗️ Open on Kalshi](https://kalshi.com/markets/kxbtcd/kxbtcd-26nov0812-t75699)\n"
)
TICKER = "KXBTCD-26NOV0812-T75699.99"


# --- auth material builders ---------------------------------------------------


def _ed25519_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _rsa_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()


def _as_env_single_line(pem: str) -> str:
    """Render a PEM the way ``.env`` stores it: one line, literal ``\\n`` escapes."""
    return pem.strip().replace("\n", "\\n")


def _as_space_collapsed(pem: str) -> str:
    """Render a PEM the way a Telegram/Windows paste often arrives: one line."""
    lines = [ln.strip() for ln in pem.strip().splitlines() if ln.strip()]
    return " ".join(lines)


# --- 1) Ed25519 auth material -------------------------------------------------


@pytest.mark.parametrize("make_key", [_ed25519_pem, _rsa_pem])
def test_normalize_pem_handles_env_single_line(make_key):
    """A single-line ``.env`` PEM (literal ``\\n``) must load AND sign."""
    original = make_key()
    single_line = _as_env_single_line(original)

    rebuilt = _normalize_pem_text(single_line)
    assert rebuilt.count("\n") >= 3, "normalization did not re-wrap the PEM body"
    assert rebuilt.startswith("-----BEGIN ")
    assert "\\n" not in rebuilt

    signer = KalshiSigner("unit-test-key-id", single_line)
    signed = signer.sign("GET", "/trade-api/v2/portfolio/balance")
    assert signed.headers["KALSHI-ACCESS-KEY"] == "unit-test-key-id"
    assert signed.headers["KALSHI-ACCESS-TIMESTAMP"].isdigit()
    # Round-trip the signature so a silently-broken key can never pass.
    raw_sig = base64.b64decode(signed.headers["KALSHI-ACCESS-SIGNATURE"], validate=True)
    if signer.key_type == "ed25519":
        assert len(raw_sig) == 64, f"Ed25519 signature must be 64 bytes, got {len(raw_sig)}"
    else:
        assert len(raw_sig) == 256, f"RSA-2048 signature must be 256 bytes, got {len(raw_sig)}"


@pytest.mark.parametrize("make_key", [_ed25519_pem, _rsa_pem])
def test_normalize_pem_handles_space_collapsed(make_key):
    """A space-collapsed PEM must normalize to the same loadable key material."""
    original = make_key()
    collapsed = _as_space_collapsed(original)
    assert "\n" not in collapsed

    rebuilt = _normalize_pem_text(collapsed)
    from cryptography.hazmat.primitives import serialization

    assert serialization.load_pem_private_key(rebuilt.encode(), password=None) is not None

    signer = KalshiSigner("k", collapsed)
    signed = signer.sign("POST", "/trade-api/v2/portfolio/orders")
    assert signed.headers["KALSHI-ACCESS-SIGNATURE"]


def test_ed25519_signer_never_uses_rsa_padding():
    """The signer must AUTO-DETECT Ed25519 — no padding/hash on the Ed25519 path."""
    signer = KalshiSigner("k", _as_env_single_line(_ed25519_pem()))
    assert signer.key_type == "ed25519"
    signed = signer.sign("GET", "/trade-api/v2/portfolio/balance?limit=5")
    # A query string must be stripped before signing, so the same path signs twice.
    other = signer.sign("GET", "/trade-api/v2/portfolio/balance")
    sig_a = base64.b64decode(signed.headers["KALSHI-ACCESS-SIGNATURE"])
    sig_b = base64.b64decode(other.headers["KALSHI-ACCESS-SIGNATURE"])
    assert len(sig_a) == len(sig_b) == 64


def test_multiline_pem_round_trips_unchanged():
    """A well-formed multi-line PEM must survive normalization byte-identical."""
    from cryptography.hazmat.primitives import serialization as s

    original = _ed25519_pem()
    rebuilt = _normalize_pem_text(original)

    key_a = s.load_pem_private_key(original.encode(), password=None)
    key_b = s.load_pem_private_key(rebuilt.encode(), password=None)
    raw_a = key_a.private_bytes(
        encoding=s.Encoding.Raw,
        format=s.PrivateFormat.Raw,
        encryption_algorithm=s.NoEncryption(),
    )
    raw_b = key_b.private_bytes(
        encoding=s.Encoding.Raw,
        format=s.PrivateFormat.Raw,
        encryption_algorithm=s.NoEncryption(),
    )
    assert raw_a == raw_b


# --- 2) three-wallet fan-out --------------------------------------------------


class _FakeLane:
    """A mirror-wallet executor double that records its own call timeline."""

    def __init__(
        self,
        label: str,
        timeline: list[str],
        *,
        delay: float = 0.02,
        status: str = "filled",
        filled: int = 4,
        exc: BaseException | None = None,
    ) -> None:
        self.label = label
        self.timeline = timeline
        self.delay = delay
        self.status = status
        self.filled = filled
        self.exc = exc
        self.calls: list[dict[str, Any]] = []
        # Lowercase lane tag keeps the timeline readable (``partner:start``).
        self.tag = label.lower()

    async def execute_dunecalls_signal(self, signal: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        self.timeline.append(f"{self.tag}:start")
        await asyncio.sleep(self.delay)
        if self.exc is not None:
            self.timeline.append(f"{self.tag}:raise")
            raise self.exc
        self.timeline.append(f"{self.tag}:end")
        return {
            "status": self.status,
            "filled": self.filled,
            "contracts": self.filled,
            "ticker": kwargs.get("ticker"),
            "side": str(getattr(signal, "side", "no")),
            "price": kwargs.get("price"),
            "account": self.label,
        }


class _EmptyFanout:
    """Tier-3 fan-out result double (the dynamic pool is covered elsewhere)."""

    outcomes: list[Any] = []
    filled_total = 0
    errors = 0

    def summary_line(self) -> str:
        return "🚢 Shipmates: none"


def _install_fanout_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    import btc_edge.kings_picks.shipmate_executor as shipmate_exec_mod

    async def _noop_fanout(*args: Any, **kwargs: Any) -> _EmptyFanout:
        return _EmptyFanout()

    monkeypatch.setattr(shipmate_exec_mod, "fanout_shipmates", _noop_fanout)


def _build_executor(
    monkeypatch: pytest.MonkeyPatch,
    timeline: list[str],
    *,
    partner: _FakeLane,
    shipmate: _FakeLane,
) -> DualKalshiExecutor:
    """A real ``DualKalshiExecutor`` with both mirror lanes replaced by doubles."""
    executor = DualKalshiExecutor(
        primary_client=None,
        partner_config=PartnerConfig(enabled=True, alloc_pct=0.10),
        partner_client=None,
        wallet_config_store=None,
        score_store=None,
        grader_store=None,
        shipmate_config=ShipmateConfig(enabled=True, alloc_pct=0.10),
        shipmate_client=None,
    )

    async def _fake_plan_order(
        signal: Any, *, alloc_pct: float | None = None
    ) -> dict[str, Any]:
        return {
            "status": "planned",
            "ticker": TICKER,
            "side": "no",
            "price": 0.63,
            "contracts": 5,
            "tier": "STANDARD",
            "equity_usd": 40.0,
            "cash_usd": 40.0,
            "_client": None,
        }

    async def _fake_submit_primary(plan: dict[str, Any]) -> dict[str, Any]:
        timeline.append("primary:end")
        return {
            "status": "filled",
            "filled": 5,
            "contracts": 5,
            "ticker": plan.get("ticker"),
            "side": plan.get("side"),
            "price": plan.get("price"),
            "account": ADMIN_ACCOUNT_KEY,
        }

    def _verdict(*_args: Any, **_kwargs: Any) -> ArbiterVerdict:
        return ArbiterVerdict(family="STANDARD", decision=DECISION_AUTO_STANDARD)

    monkeypatch.setattr(executor.primary_executor, "_plan_order", _fake_plan_order)
    monkeypatch.setattr(executor, "_submit_primary", _fake_submit_primary)
    monkeypatch.setattr(executor, "_arbitrate", _verdict)
    monkeypatch.setattr(executor, "_get_partner_executor", lambda: partner)
    monkeypatch.setattr(executor, "_get_shipmate_executor", lambda: shipmate)
    _install_fanout_stub(monkeypatch)
    return executor


def _run_fanout(executor: DualKalshiExecutor) -> dict[str, Any]:
    signal = parse_kings_signal(WHALE_CALL)
    assert signal is not None, "production parser failed on a real whale call"
    return asyncio.run(executor._execute_whale_signal_locked(signal))


def test_three_wallet_fanout_all_succeed(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADMIN fills first, then PARTNER + SHIPMATE fire CONCURRENTLY and fill."""
    timeline: list[str] = []
    partner = _FakeLane(PARTNER_ACCOUNT_KEY, timeline, filled=4)
    shipmate = _FakeLane(SHIPMATE_ACCOUNT_KEY, timeline, filled=3)
    executor = _build_executor(monkeypatch, timeline, partner=partner, shipmate=shipmate)

    result = _run_fanout(executor)

    # --- every lane produced a real fill -----------------------------------
    assert result["primary"]["status"] == "filled", result["primary"]
    assert result["primary"]["filled"] == 5
    assert result["partner"]["status"] == "filled", result["partner"]
    assert result["partner"]["filled"] == 4
    assert result["shipmate"]["status"] == "filled", result["shipmate"]
    assert result["shipmate"]["filled"] == 3

    # --- each lane received the SAME resolved contract ---------------------
    assert partner.calls[0]["ticker"] == TICKER
    assert shipmate.calls[0]["ticker"] == TICKER
    assert partner.calls[0]["price"] == shipmate.calls[0]["price"] == 0.63
    assert partner.calls[0]["hard_max_price_cents"] == shipmate.calls[0]["hard_max_price_cents"]

    # --- PRIMARY-FIRST sequencing ------------------------------------------
    assert timeline.index("primary:end") < timeline.index("partner:start")
    assert timeline.index("primary:end") < timeline.index("shipmate:start")

    # --- PARTNER and SHIPMATE overlapped (one gather, not two awaits) -------
    assert "shipmate:start" in timeline[: timeline.index("partner:end")], (
        f"mirror lanes did not run concurrently: {timeline}"
    )


def test_shipmate_failure_is_fault_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising SHIPMATE lane must not change the ADMIN or PARTNER result."""
    timeline: list[str] = []
    partner = _FakeLane(PARTNER_ACCOUNT_KEY, timeline, filled=4)
    shipmate = _FakeLane(
        SHIPMATE_ACCOUNT_KEY, timeline, exc=RuntimeError("shipmate 401 unauthorized")
    )
    executor = _build_executor(monkeypatch, timeline, partner=partner, shipmate=shipmate)

    result = _run_fanout(executor)

    # ADMIN and PARTNER keep their REAL statuses.
    assert result["primary"]["status"] == "filled"
    assert result["primary"]["filled"] == 5
    assert result["partner"]["status"] == "filled"
    assert result["partner"]["filled"] == 4

    # The shipmate exception is contained as a diagnosable error dict.
    assert result["shipmate"]["status"] == "error"
    assert result["shipmate"]["reason"] == "fault_isolated"
    assert "401" in result["shipmate"]["error"]


def test_shipmate_disabled_does_not_block_partner(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the shipmate lane OFF, PARTNER still fires and shipmate is explicit."""
    timeline: list[str] = []
    partner = _FakeLane(PARTNER_ACCOUNT_KEY, timeline, filled=4)
    executor = _build_executor(
        monkeypatch, timeline, partner=partner, shipmate=_FakeLane("unused", timeline)
    )
    monkeypatch.setattr(executor, "_get_shipmate_executor", lambda: None)

    result = _run_fanout(executor)

    assert result["partner"]["status"] == "filled"
    assert result["shipmate"]["status"] == "disabled"
    assert result["shipmate"]["reason"] == "shipmate_not_configured"


# --- 3) @l1lmanss authorization + command routing -----------------------------


class _StubStateStore:
    """Isolated shipmate state so no test touches ``data/shipmate_state.json``."""

    def __init__(self, state: ShipmateState) -> None:
        self._state = state
        self.pinned: list[tuple[int, int]] = []

    def get(self) -> ShipmateState:
        return self._state

    def update(self, **kwargs: Any) -> ShipmateState:
        """Apply ``kwargs`` to the in-memory state (mirrors the real store)."""
        from dataclasses import replace

        self._state = replace(self._state, **kwargs)
        return self._state

    def pin_identity(self, user_id: int, chat_id: int) -> bool:
        if self._state.user_id is not None and self._state.user_id != user_id:
            return False
        if self._state.chat_id is not None and self._state.chat_id != chat_id:
            return False
        self._state.user_id, self._state.chat_id = user_id, chat_id
        self.pinned.append((user_id, chat_id))
        return True


def _install_state(monkeypatch: pytest.MonkeyPatch, **overrides: Any) -> _StubStateStore:
    import btc_edge.kings_picks.shipmate_state as shipmate_state_mod

    state = ShipmateState(**overrides)
    store = _StubStateStore(state)
    monkeypatch.setattr(shipmate_state_mod, "get_shipmate_state_store", lambda: store)
    return store


def _install_empty_vault(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Tier-3 member is registered, so only the STATIC lane can authorize."""
    import btc_edge.shipmate_vault as vault_mod

    class _EmptyRegistry:
        def get(self, _telegram_id: int) -> None:
            return None

    monkeypatch.setattr(vault_mod, "get_shipmate_registry", lambda: _EmptyRegistry())


def _new_agent() -> Any:
    """A bare agent (no sockets, no queue) with only the auth surface wired."""
    from btc_edge.ml.ollama_telegram_agent import AutonomousDeskAgent

    agent = AutonomousDeskAgent.__new__(AutonomousDeskAgent)
    agent.admin_user_id = "8462870321"
    return agent


def _dm(user_id: int, username: str | None) -> dict[str, Any]:
    """A private DM from ``user_id`` (chat id == user id, as Telegram sends)."""
    frm: dict[str, Any] = {"id": user_id}
    if username is not None:
        frm["username"] = username
    return {"from": frm, "chat": {"id": user_id, "type": "private"}, "text": "/shipmate"}


def test_shipmate_dm_authorized_for_l1lmanss(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    msg = _dm(555000111, "l1lmanss")
    assert agent._is_shipmate_static_msg(msg) is True
    assert agent._is_shipmate_msg(msg) is True
    assert agent._authorized_identity(555000111, "l1lmanss", 555000111).is_shipmate


def test_shipmate_dm_rejected_for_stranger(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    msg = _dm(999000222, "not_the_shipmate")
    assert agent._is_shipmate_static_msg(msg) is False
    assert agent._is_shipmate_msg(msg) is False
    assert agent._authorized_identity(999000222, "not_the_shipmate", 999000222).is_stranger


def test_shipmate_dm_rejected_for_group_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    msg = {
        "from": {"id": 555000111, "username": "l1lmanss"},
        "chat": {"id": -1004487238478, "type": "supergroup"},
        "text": "/shipmate",
    }
    assert agent._is_shipmate_static_msg(msg) is False


def test_pinned_shipmate_id_rejects_impersonator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Once pinned, a different Telegram id claiming the handle must be refused."""
    _install_state(monkeypatch, user_id=555000111, chat_id=555000111)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    assert agent._is_shipmate_static_msg(_dm(555000111, "l1lmanss")) is True
    assert agent._is_shipmate_static_msg(_dm(777000333, "l1lmanss")) is False


def test_shipmate_command_routes_to_shipmate_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """``/shipmate`` from @l1lmanss must open the SHIPMATE panel."""
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    calls: list[str] = []

    async def _fake_panel(msg: Any = None) -> None:
        calls.append("shipmate_panel")

    async def _partner_panel(msg: Any = None) -> None:  # pragma: no cover - guard
        calls.append("partner_panel")

    monkeypatch.setattr(agent, "_shipmate_panel", _fake_panel)
    monkeypatch.setattr(agent, "_partner_panel", _partner_panel)

    asyncio.run(agent._handle_command("/shipmate", _dm(555000111, "l1lmanss")))

    assert calls == ["shipmate_panel"], calls


def test_shipmate_command_denied_for_stranger(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    calls: list[str] = []

    async def _fake_panel(msg: Any = None) -> None:  # pragma: no cover - guard
        calls.append("shipmate_panel")

    monkeypatch.setattr(agent, "_shipmate_panel", _fake_panel)

    asyncio.run(agent._handle_command("/shipmate", _dm(999000222, "stranger")))
    assert calls == [], "a stranger must never open the shipmate panel"


def test_partner_cannot_open_shipmate_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """A partner tap/command must never reach Wallet 3."""
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    calls: list[str] = []

    async def _fake_panel(msg: Any = None) -> None:  # pragma: no cover - guard
        calls.append("shipmate_panel")

    monkeypatch.setattr(agent, "_shipmate_panel", _fake_panel)

    asyncio.run(agent._handle_command("/shipmate", _dm(444000555, "knowthyself777")))
    assert calls == [], "the PARTNER must never open the SHIPMATE panel"


def test_account_balance_routes_shipmate_to_its_own_client(monkeypatch: pytest.MonkeyPatch):
    """Regression: the wallet panel's balance lookup for ``SHIPMATE`` must use the
    shipmate's OWN Kalshi client — never the admin's primary executor (the bug that
    made @l1lmanss's console show the admin's balance)."""
    import btc_edge.kings_picks.wallet_panel as wp

    class _FakeAdmin:
        async def get_balance(self):
            raise AssertionError("admin client must not be used for SHIPMATE")

    async def _fake_shipmate_balance(client):
        return 123.45, 0.0

    monkeypatch.setattr(
        "btc_edge.kings_picks.shipmate_wallet.build_shipmate_client",
        lambda: object(),
    )
    monkeypatch.setattr(
        "btc_edge.kings_picks.shipmate_wallet.shipmate_fetch_balance",
        _fake_shipmate_balance,
    )
    # The admin executor must never be reached for SHIPMATE.
    monkeypatch.setattr(
        "btc_edge.kings_picks.executor.KalshiExecutor",
        lambda *a, **k: _FakeAdmin(),
    )

    assert asyncio.run(wp.account_balance("SHIPMATE")) == 123.45


def test_account_balance_routes_kaidonno_to_its_own_client(monkeypatch: pytest.MonkeyPatch):
    """Regression: ``KAIDONNO`` balance must use its own client, not the admin's."""
    import btc_edge.kings_picks.wallet_panel as wp

    class _FakeAdmin:
        async def get_balance(self):
            raise AssertionError("admin client must not be used for KAIDONNO")

    async def _fake_kaidonno_balance(client):
        return 77.70, 0.0

    monkeypatch.setattr(
        "btc_edge.kings_picks.kaidonno_wallet.build_kaidonno_client",
        lambda: object(),
    )
    monkeypatch.setattr(
        "btc_edge.kings_picks.kaidonno_wallet.kaidonno_fetch_balance",
        _fake_kaidonno_balance,
    )
    monkeypatch.setattr(
        "btc_edge.kings_picks.executor.KalshiExecutor",
        lambda *a, **k: _FakeAdmin(),
    )

    assert asyncio.run(wp.account_balance("KAIDONNO")) == 77.70



def test_admin_can_inspect_shipmate_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_state(monkeypatch)
    _install_empty_vault(monkeypatch)
    agent = _new_agent()

    calls: list[str] = []

    async def _fake_panel(msg: Any = None) -> None:
        calls.append("shipmate_panel")

    monkeypatch.setattr(agent, "_shipmate_panel", _fake_panel)

    asyncio.run(agent._handle_command("/shipmate", _dm(8462870321, "admin")))
    assert calls == ["shipmate_panel"]


# --- 4) control-panel callback prefix isolation -------------------------------


def test_shipmate_callback_prefix_is_distinct() -> None:
    from btc_edge.kings_picks.partner_control_panel import P_CALLBACK_PREFIX
    from btc_edge.kings_picks.shipmate_control_panel import S_CALLBACK_PREFIX

    assert S_CALLBACK_PREFIX == "s_ctl:"
    assert S_CALLBACK_PREFIX != P_CALLBACK_PREFIX
    assert not S_CALLBACK_PREFIX.startswith(P_CALLBACK_PREFIX)
    assert not P_CALLBACK_PREFIX.startswith(S_CALLBACK_PREFIX)


def test_shipmate_callback_toggle_updates_only_shipmate_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from btc_edge.kings_picks.shipmate_control_panel import handle_shipmate_callback

    store = _install_state(monkeypatch, enabled=True)

    result = asyncio.run(
        handle_shipmate_callback(
            "s_ctl:toggle:0", 555000111, "l1lmanss", "555000111", None, store=store
        )
    )
    assert "OFF" in result
    assert store.get().enabled is False


def test_shipmate_callback_rejects_non_shipmate(monkeypatch: pytest.MonkeyPatch) -> None:
    from btc_edge.kings_picks.shipmate_control_panel import handle_shipmate_callback

    store = _install_state(monkeypatch, enabled=True)

    result = asyncio.run(
        handle_shipmate_callback(
            "s_ctl:toggle:0", 999000222, "stranger", "999000222", None, store=store
        )
    )
    assert "Access denied" in result
    assert store.get().enabled is True, "a stranger must never mutate shipmate state"


# --- 5) wallet keys + state stay isolated -------------------------------------


def test_account_keys_are_distinct() -> None:
    assert len({ADMIN_ACCOUNT_KEY, PARTNER_ACCOUNT_KEY, SHIPMATE_ACCOUNT_KEY}) == 3
    assert SHIPMATE_ACCOUNT_KEY == "SHIPMATE"


def test_shipmate_state_file_is_separate(tmp_path: Path) -> None:
    """The static shipmate state must never share the partner state file."""
    from btc_edge.kings_picks.partner_state import PARTNER_STATE_PATH
    from btc_edge.kings_picks.shipmate_state import SHIPMATE_STATE_PATH

    assert SHIPMATE_STATE_PATH != PARTNER_STATE_PATH
    assert "shipmate" in str(SHIPMATE_STATE_PATH).lower()
    assert "partner" not in str(SHIPMATE_STATE_PATH).lower()

    # A real store round-trips through its own JSON file.
    path = tmp_path / "shipmate_state.json"
    store = ShipmateStateStore(path)
    assert store.get().enabled is True
    updated = store.update(enabled=False, normal_alloc_pct=0.40)
    assert updated.enabled is False
    assert updated.normal_alloc_pct == 0.40
    reloaded = ShipmateStateStore(path).get()
    assert reloaded.enabled is False
    assert reloaded.normal_alloc_pct == 0.40


# --- 6) STATIC lane only: the dynamic Tier-3 pool must never touch Wallet 3 ----


def _install_tier3_vault(
    monkeypatch: pytest.MonkeyPatch, telegram_id: int = 555000222
) -> None:
    """Register a DYNAMIC Tier-3 member in ``shipmate_vault``.

    ``_is_shipmate_msg`` accepts this member (it owns the ``/sync`` surface) but
    ``_is_shipmate_static_msg`` must refuse it — Wallet 3 belongs to ``.env``.
    """
    import btc_edge.shipmate_vault as vault_mod

    class _Registry:
        def get(self, uid: int) -> Any:
            return {"telegram_id": uid} if int(uid) == telegram_id else None

    monkeypatch.setattr(vault_mod, "get_shipmate_registry", lambda: _Registry())


def _tier3_dm(text: str = "/shipmate") -> dict[str, Any]:
    msg = _dm(555000222, "tier3_member")
    msg["text"] = text
    return msg


def test_tier3_member_is_dynamic_but_not_static(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_state(monkeypatch)
    _install_tier3_vault(monkeypatch)
    agent = _new_agent()

    msg = _tier3_dm()
    assert agent._is_shipmate_msg(msg) is True, "a Tier-3 member must keep /sync"
    assert agent._is_shipmate_static_msg(msg) is False, (
        "a Tier-3 member must never reach the STATIC Wallet 3 lane"
    )


def test_tier3_member_cannot_open_shipmate_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_state(monkeypatch)
    _install_tier3_vault(monkeypatch)
    agent = _new_agent()

    calls: list[str] = []

    async def _fake_panel(msg: Any = None) -> None:  # pragma: no cover - guard
        calls.append("shipmate_panel")

    monkeypatch.setattr(agent, "_shipmate_panel", _fake_panel)

    asyncio.run(agent._handle_command("/shipmate", _tier3_dm()))

    assert calls == [], "a Tier-3 member must never open the STATIC Wallet 3 panel"


def test_tier3_member_cannot_toggle_static_shipmate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_state(monkeypatch, enabled=True)
    _install_tier3_vault(monkeypatch)
    agent = _new_agent()

    writes: list[bool] = []

    async def _fake_toggle(enabled: bool, msg: Any = None) -> None:  # pragma: no cover
        writes.append(enabled)

    monkeypatch.setattr(agent, "_shipmate_toggle", _fake_toggle)

    asyncio.run(agent._handle_command("/shipmate_off", _tier3_dm("/shipmate_off")))

    assert writes == [], "a Tier-3 member must never toggle the STATIC Wallet 3"


def test_tier3_member_cannot_press_shipmate_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_state(monkeypatch, enabled=True)
    _install_tier3_vault(monkeypatch)
    agent = _new_agent()

    sent: list[str] = []

    async def _fake_dispatch(text: str, **kwargs: Any) -> None:  # pragma: no cover
        sent.append(text)

    agent._dispatch_telegram = _fake_dispatch

    cbq = {
        "from": {"id": 555000222, "username": "tier3_member"},
        "message": {"chat": {"id": 555000222, "type": "private"}},
    }
    asyncio.run(agent._handle_shipmate_callback(cbq, "s_ctl:toggle:0"))

    assert sent == [], "a Tier-3 member must never drive the STATIC Wallet 3 panel"
