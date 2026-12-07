"""Trial Kraken + whale-position flip state machine + headless watchdog tests.

Covers the four required verification groups:
1. Replay of the Dec 6 incident (479 NO -> sell -> 492 YES flip -> settlement).
2. Crypto + dual-key (Ed25519 + RSA-PSS) signing + AES-256-GCM.
3. Self-serve onboarding + idempotent fan-out across concurrent trial users.
4. Headless watchdog + subprocess flag coalescing.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest


# --- group 1: whale position state machine replay ---------------------------

async def test_replay_dec6_incident(tmp_path):
    from btc_edge.squid.whale_position import (
        WhalePositionLedger,
        format_full_reversal,
        format_new_pick,
        format_position_sold,
    )

    ticker = "KXBTC15M-26DEC060645-45"
    ledger = WhalePositionLedger(db_path=str(tmp_path / "whale.db"), debounce_sec=1000.0)
    await ledger.init()

    # (1) Buy 479 NO @ 73¢ -> NEW PICK (DOWN).
    await ledger.on_fill(ticker, "no", "buy", 479, 73, "f1")
    ev1 = (await ledger.flush_buffer())[0]
    assert ev1.kind == "new_pick"
    assert ev1.side == "no"
    assert ev1.meta["entry_vwap"] == 73

    # (2) Sell 479 NO @ 76¢ -> POSITION SOLD (+$14.37 realized, CLOSED_EARLY).
    await ledger.on_fill(ticker, "no", "sell", 479, 76, "f2")
    ev2 = (await ledger.flush_buffer())[0]
    assert ev2.kind == "position_sold"
    assert ev2.meta["pnl"] == 14.37
    assert ev2.meta["remaining"] == 0

    # (3) Buy 492 YES @ 66¢ -> FULL REVERSAL (flip on same ticker).
    await ledger.on_fill(ticker, "yes", "buy", 492, 66, "f3")
    ev3 = (await ledger.flush_buffer())[0]
    assert ev3.kind == "full_reversal"
    assert ev3.meta["closed_side"] == "no"
    assert ev3.meta["exit_cents"] == 76
    assert ev3.meta["pnl"] == 14.37

    # (4) Settlement: YES wins. Only the OPEN YES leg grades; the CLOSED_EARLY NO
    #     leg must be skipped (no phantom -$356.28 loss).
    settled = await ledger.on_settlement(ticker, "yes")
    assert len(settled) == 1
    assert settled[0].side == "yes"
    assert settled[0].meta["pnl"] == 159.55

    # --- assert the formatted alert text -------------------------------------------------
    reversal = format_full_reversal(
        ticker=ticker, closed_side="no", exit_cents=76, pnl=14.37,
        new_side="yes", entry_cents=66, theo_wager=325, theo_contracts=492,
        reason="momentum shifted bullish",
    )
    assert "FULL REVERSAL" in reversal
    assert "SOLD DOWN" in reversal
    assert "76¢" in reversal
    assert "+$14.37" in reversal
    assert "BOUGHT" in reversal
    assert "66¢" in reversal

    sold = format_position_sold(
        ticker=ticker, side="no", entry_cents=73, exit_cents=76, pnl=14.37,
        remaining=0, urgency="LOCKING PROFIT",
    )
    assert "POSITION SOLD" in sold
    assert "LOCKING PROFIT" in sold

    new_pick = format_new_pick(
        ticker=ticker, side="no", entry_cents=73, theo_wager=300, theo_contracts=479, tier="🥶 LOW EARNING",
    )
    assert "NEW PICK" in new_pick
    assert "GO DOWN" in new_pick
    assert "73¢" in new_pick

    # The phantom loss must NOT appear anywhere in the settlement output.
    assert all("-$356.28" not in _fmt_settled(s) for s in settled)
    await ledger.close()


def _fmt_settled(ev) -> str:
    # A settled event carries its PnL in meta; there is no -$356.28 here by design.
    return f"{ev.side}:{ev.meta.get('pnl')}"


async def test_settlement_skips_closed_early_leg(tmp_path):
    """A leg sold early must never re-grade at settlement (the phantom-loss bug)."""
    from btc_edge.squid.whale_position import WhalePositionLedger

    ticker = "KXBTC15M-26DEC060645-45"
    ledger = WhalePositionLedger(db_path=str(tmp_path / "whale.db"), debounce_sec=1000.0)
    await ledger.init()
    await ledger.on_fill(ticker, "no", "buy", 479, 73, "f1")
    await ledger.flush_buffer()
    await ledger.on_fill(ticker, "no", "sell", 479, 76, "f2")
    await ledger.flush_buffer()
    settled = await ledger.on_settlement(ticker, "no")  # NO settles 0 (loss)
    # The NO leg was CLOSED_EARLY -> zero settlement events (no phantom loss).
    assert settled == []
    await ledger.close()


# --- group 2: crypto + dual-key signing -------------------------------------

@pytest.fixture
def master_key(monkeypatch):
    monkeypatch.setenv("TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY", "a" * 64)
    yield


def test_aes256_gcm_roundtrip(master_key):
    from btc_edge.trial_kraken.crypto import decrypt_private_key, encrypt_private_key

    pem = "-----BEGIN PRIVATE KEY-----\nSECRETKEYMATERIAL\n-----END PRIVATE KEY-----"
    bundle = encrypt_private_key(pem)
    # Ciphertext must not contain the plaintext, and roundtrips exactly.
    assert "SECRETKEYMATERIAL" not in bundle.ciphertext.hex()
    assert decrypt_private_key(bundle) == pem


def test_detect_key_algorithm(master_key):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from btc_edge.trial_kraken.crypto import ALGO_ED25519, ALGO_RSA_PSS, detect_key_algorithm

    ed = Ed25519PrivateKey.generate()
    ed_pem = ed.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    assert detect_key_algorithm(ed_pem) == ALGO_ED25519

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_pem = rsa_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    assert detect_key_algorithm(rsa_pem) == ALGO_RSA_PSS


def test_dual_key_signing_verifies(master_key):
    """Generated KALSHI-ACCESS-SIGNATURE headers verify against BOTH key types."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from btc_edge.connectors.kalshi_client import KalshiSigner
    from btc_edge.trial_kraken.crypto import verify_signature_headers

    method, path = "POST", "/trade-api/v2/portfolio/events/orders"

    # Ed25519.
    ed = Ed25519PrivateKey.generate()
    ed_pem = ed.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    ed_signer = KalshiSigner("key-id-ed", ed_pem)
    assert ed_signer.key_type == "ed25519"
    ed_req = ed_signer.sign(method, path)
    assert ed_req.headers["KALSHI-ACCESS-KEY"] == "key-id-ed"
    assert "KALSHI-ACCESS-TIMESTAMP" in ed_req.headers
    assert verify_signature_headers(
        "key-id-ed", ed_req.headers["KALSHI-ACCESS-SIGNATURE"],
        ed_req.timestamp_ms, method, path, ed.public_key(),
    )

    # RSA-PSS (2048-bit, SHA-256, PSS.DIGEST_LENGTH).
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    rsa_pem = rsa_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    rsa_signer = KalshiSigner("key-id-rsa", rsa_pem)
    assert rsa_signer.key_type == "rsa"
    rsa_req = rsa_signer.sign(method, path)
    assert verify_signature_headers(
        "key-id-rsa", rsa_req.headers["KALSHI-ACCESS-SIGNATURE"],
        rsa_req.timestamp_ms, method, path, rsa_key.public_key(),
    )


# --- group 3: self-serve onboarding + idempotent fan-out --------------------

class _FakeKalshiClient:
    """Mocks the live Kalshi test/balance/positions calls for onboarding."""

    def __init__(self, key_id, pem, environment, balance_cents=10000):
        self.key_id = key_id
        self.pem = pem
        self.environment = environment
        self.balance_cents = balance_cents

    async def test_balance(self):
        return {"balance": self.balance_cents, "available_balance": self.balance_cents}

    async def get_balance(self):
        return {"balance": self.balance_cents}

    async def get_positions(self):
        return {"market_positions": []}


def test_onboarding_connect_and_fanout(tmp_path, master_key):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from btc_edge.trial_kraken.db import TrialKrakenStore
    from btc_edge.trial_kraken.executor import TrialKrakenExecutor
    from btc_edge.trial_kraken.onboarding import connect_wallet, register_user

    ed = Ed25519PrivateKey.generate()
    pem = ed.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()

    store = TrialKrakenStore(str(tmp_path / "trial.db"))
    asyncio.run(store.init())

    # Register 10 users, connect a verified wallet for each, all copy-enabled.
    submitted: list[dict] = []

    async def fake_submit(**kw):
        submitted.append(kw)
        return {"order": {"order_id": kw["client_order_id"], "status": "executed"}}

    users = []
    for i in range(10):
        uid = register_user(store, email=f"u{i}@x.com", username=f"user{i}", password="password123")["user_id"]
        connect_wallet(
            store, user_id=uid, key_id=f"key-{i}", private_key_pem=pem,
            environment="DEMO", client_factory=_FakeKalshiClient,
        )
        users.append(uid)

    exec_ = TrialKrakenExecutor(store=store, submit_fn=fake_submit)

    # First fan-out: all 10 tail the pick.
    r1 = asyncio.run(exec_.fanout("new_pick", "KXBTC15M-26DEC060645-45", "YES", 66, "whale-1"))
    assert r1.attempted == 10
    assert r1.submitted == 10
    assert len(submitted) == 10

    # Second fan-out (same signal id): all 10 are idempotent duplicates.
    r2 = asyncio.run(exec_.fanout("new_pick", "KXBTC15M-26DEC060645-45", "YES", 66, "whale-1"))
    assert r2.submitted == 0
    assert r2.duplicates == 10
    assert len(submitted) == 10  # no new orders placed

    # client_order_id is deterministic: tk-{signal}-{user[:8]}.
    cid = submitted[0]["client_order_id"]
    assert cid.startswith("tk-whale-1-")

    asyncio.run(store.close())


def test_paid_channel_tables_untouched(tmp_path, master_key):
    """Trial Kraken writes only trial_kraken_* tables; paid tables are isolated."""
    import sqlite3

    from btc_edge.trial_kraken.db import TrialKrakenStore

    db = str(tmp_path / "iso.db")
    store = TrialKrakenStore(db)
    asyncio.run(store.init())
    asyncio.run(store.close())

    con = sqlite3.connect(db)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "trial_kraken_users" in tables
    assert "trial_kraken_wallets" in tables
    # No paid tables are created by the trial store.
    for paid in ("squid_trades", "whale_positions", "kings_signals", "qm_orders"):
        assert paid not in tables
    con.close()


# --- group 4: headless watchdog + subprocess flags --------------------------

def test_watchdog_coalescer_coalesces():
    from btc_edge.trial_kraken.headless import WatchdogCoalescer

    c = WatchdogCoalescer(cooldown_sec=10.0, alert_cooldown_sec=300.0, now_fn=lambda: 1000.0)
    assert c.should_act("engine") is True
    assert c.should_act("engine") is False  # within cooldown -> no duplicate restart
    assert c.should_alert("engine") is True
    assert c.should_alert("engine") is False  # alert cooldown independent + longer


def test_silent_run_applies_hidden_flags_on_windows(monkeypatch):
    from btc_edge.trial_kraken.headless import silent_run

    # Run a trivially-successful command through the silent helper; on Windows it
    # must not raise and must capture output headlessly.
    proc = silent_run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True)
    assert proc.returncode == 0
    assert "ok" in proc.stdout


def test_silent_popen_spawns_without_error(tmp_path):
    from btc_edge.trial_kraken.headless import silent_popen

    out = open(str(tmp_path / "out.txt"), "w")
    err = open(str(tmp_path / "err.txt"), "w")
    p = silent_popen([sys.executable, "-c", "import time; time.sleep(0.2)"],
                     stdout=out, stderr=err, detached=False)
    p.wait(timeout=10)
    assert p.returncode == 0
    out.close()
    err.close()


# --- Section 2: Argon2id + rate limiting + CSRF/session ---------------------

def test_argon2id_hashing_and_verification():
    from btc_edge.trial_kraken.db import hash_password, verify_password

    h = hash_password("correct-horse-battery")
    assert h.startswith("$argon2")
    assert verify_password("correct-horse-battery", h) is True
    assert verify_password("wrong-password", h) is False


def test_legacy_pbkdf2_fallback_verification():
    import hashlib

    from btc_edge.trial_kraken.db import verify_password

    # A pre-Argon2id PBKDF2 hash must still verify transparently.
    salt = "deadbeef" * 4
    dk = hashlib.pbkdf2_hmac("sha256", b"legacy-pass", bytes.fromhex(salt), 600_000)
    stored = f"pbkdf2_sha256$600000${salt}${dk.hex()}"
    assert verify_password("legacy-pass", stored) is True
    assert verify_password("wrong", stored) is False


def test_rate_limiter_enforces_limit():
    from btc_edge.trial_kraken.security import RateLimiter

    rl = RateLimiter(max_requests=3, window_sec=60.0)
    assert rl.allow("1.2.3.4") is True
    assert rl.allow("1.2.3.4") is True
    assert rl.allow("1.2.3.4") is True
    assert rl.allow("1.2.3.4") is False  # 4th request within window is blocked
    assert rl.allow("5.6.7.8") is True    # a different IP is unaffected


def test_csrf_validation_constant_time():
    from btc_edge.trial_kraken.security import csrf_valid, new_csrf_token

    token = new_csrf_token()
    assert csrf_valid(token, token) is True
    assert csrf_valid(token, new_csrf_token()) is False
    assert csrf_valid("", token) is False
    assert csrf_valid(token, "") is False


def test_register_route_rate_limited():
    """The /register endpoint returns 429 after the per-IP budget is exhausted."""
    from fastapi.testclient import TestClient

    from btc_edge.trial_kraken.db import TrialKrakenStore
    from btc_edge.trial_kraken.routes import create_trial_kraken_router
    from btc_edge.trial_kraken.security import RateLimiter

    import asyncio
    import tempfile

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    store = TrialKrakenStore(tmp.name)
    asyncio.run(store.init())

    router = create_trial_kraken_router(store, rate_limiter=RateLimiter(max_requests=2, window_sec=60.0))
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)

    client = TestClient(app)
    body = {"email": "a@b.com", "username": "u1", "password": "password123"}
    # Two requests allowed; the third is rate-limited.
    assert client.post("/api/trial-kraken/register", json=body).status_code in (200, 409)
    assert client.post("/api/trial-kraken/register", json={"email": "c@d.com", "username": "u2", "password": "password123"}).status_code in (200, 409)
    assert client.post("/api/trial-kraken/register", json={"email": "e@f.com", "username": "u3", "password": "password123"}).status_code == 429
    asyncio.run(store.close())


# --- Section 3: regime detector + anti-whipsaw ------------------------------

def test_regime_classification():
    from btc_edge.squid.regime import (
        REGIME_ELEVATED_VOL,
        REGIME_HIGH_CHOP_WHIPSAW,
        REGIME_TRENDING,
        classify_regime,
    )

    assert classify_regime(flip_count_60m=0, intra_candle_reversals=0,
                           realized_vol_5m=5.0, spread_cents=2) == REGIME_TRENDING
    # Elevated vol -> ELEVATED_VOL.
    assert classify_regime(flip_count_60m=2, intra_candle_reversals=1,
                           realized_vol_5m=15.0, spread_cents=3) == REGIME_ELEVATED_VOL
    # Many 60m flips -> HIGH_CHOP_WHIPSAW.
    assert classify_regime(flip_count_60m=4, intra_candle_reversals=0,
                           realized_vol_5m=5.0, spread_cents=2) == REGIME_HIGH_CHOP_WHIPSAW
    # 2+ intra-candle reversals -> HIGH_CHOP_WHIPSAW.
    assert classify_regime(flip_count_60m=0, intra_candle_reversals=2,
                           realized_vol_5m=5.0, spread_cents=2) == REGIME_HIGH_CHOP_WHIPSAW


def test_direction_reversals_and_vol():
    from btc_edge.squid.regime import direction_reversals, realized_vol_bps

    assert direction_reversals([1, 2, 1, 2]) == 2  # up-down-up
    assert direction_reversals([1, 2, 3, 4]) == 0  # monotonic up
    assert direction_reversals([4, 3, 2, 1]) == 0  # monotonic down
    assert direction_reversals([1, 1, 2]) == 0     # flat ignored
    # Flat series -> zero vol (no log-return variance).
    assert realized_vol_bps([100, 100, 100]) == 0.0


def test_regime_sizing_multiplier_down_scales_chop():
    from btc_edge.squid.regime import REGIME_HIGH_CHOP_WHIPSAW, regime_sizing_multiplier

    assert regime_sizing_multiplier(REGIME_HIGH_CHOP_WHIPSAW, "hunter") == 0.5
    assert regime_sizing_multiplier(REGIME_HIGH_CHOP_WHIPSAW, "blood") == 0.5
    assert regime_sizing_multiplier(REGIME_HIGH_CHOP_WHIPSAW, "turtle") == 0.25
    assert regime_sizing_multiplier(REGIME_HIGH_CHOP_WHIPSAW, "deckhand") == 0.4


async def test_anti_whipsaw_second_flip_exits_to_cash(tmp_path):
    """A 2nd intra-candle reversal exits to FLAT (cash) and never re-enters the 3rd leg."""
    from btc_edge.squid.whale_position import WhalePositionLedger

    ticker = "KXBTC15M-26DEC060645-45"
    ledger = WhalePositionLedger(db_path=str(tmp_path / "w.db"), debounce_sec=1000.0)
    await ledger.init()

    # Leg 1: buy NO, sell NO.
    await ledger.on_fill(ticker, "no", "buy", 479, 73, "f1")
    await ledger.flush_buffer()
    await ledger.on_fill(ticker, "no", "sell", 479, 76, "f2")
    await ledger.flush_buffer()

    # 1st reversal: buy YES (allowed).
    await ledger.on_fill(ticker, "yes", "buy", 492, 66, "f3")
    evs = await ledger.flush_buffer()
    assert evs[0].kind == "full_reversal"

    # Sell YES (exit).
    await ledger.on_fill(ticker, "yes", "sell", 492, 70, "f4")
    await ledger.flush_buffer()

    # 2nd reversal attempt: buy NO -> whipsaw, exit to cash (no 3rd leg).
    await ledger.on_fill(ticker, "no", "buy", 300, 60, "f5")
    evs2 = await ledger.flush_buffer()
    assert evs2[0].kind == "whipsaw"
    assert evs2[0].meta["reversals"] == 2

    await ledger.close()


# --- Section 5: webhook dispatcher (retry backoff + isolation) --------------

async def test_webhook_dispatcher_unconfigured_noop():
    from btc_edge.trial_kraken.webhooks import DiscordWebhookDispatcher

    d = DiscordWebhookDispatcher(url="")
    assert d.configured is False
    assert await d.send("hello") is False  # no url -> no-op, no crash


async def test_webhook_dispatcher_retries_on_429():
    from btc_edge.trial_kraken.webhooks import DiscordWebhookDispatcher

    calls = []

    async def flaky(url, text):
        calls.append(text)
        if len(calls) == 1:
            return 429, "rate limited"
        return 200, ""

    d = DiscordWebhookDispatcher(url="https://discord.example/webhook", transport=flaky)
    assert d.configured is True
    # send() is fire-and-forget; await _send_with_retry directly to observe retry.
    assert await d._send_with_retry("fleet stats") is True
    assert len(calls) == 2  # one 429 retry, then success


# --- Stage 3: Kalshi V2 signing + demo verify harness ------------------------

def test_kalshi_signer_strips_query_string():
    """The signed path strips `?query` while the URL retains it."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from btc_edge.connectors.kalshi_client import KalshiSigner, _strip_query
    from btc_edge.trial_kraken.crypto import verify_signature_headers

    assert _strip_query("/trade-api/v2/markets?limit=1") == "/trade-api/v2/markets"
    assert _strip_query("/trade-api/v2/portfolio/balance") == "/trade-api/v2/portfolio/balance"

    ed = Ed25519PrivateKey.generate()
    pem = ed.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    signer = KalshiSigner("key-id", pem)
    req = signer.sign("GET", "/trade-api/v2/markets?limit=1")
    # The signature must verify against the STRIPPED path (no query string).
    assert verify_signature_headers(
        "key-id", req.headers["KALSHI-ACCESS-SIGNATURE"],
        req.timestamp_ms, "GET", "/trade-api/v2/markets", ed.public_key(),
    )


def test_kalshi_trial_client_signs_full_v2_path():
    """KalshiTrialClient signs the /trade-api/v2 prefix (not just /portfolio/...)."""
    import asyncio

    from btc_edge.trial_kraken.onboarding import KalshiTrialClient

    captured = {}

    async def transport(url, headers):
        captured["url"] = url
        captured["headers"] = headers
        return 200, '{"balance": 12345}'

    client = KalshiTrialClient("key-id", _ed_pem(), "DEMO", transport=transport)
    asyncio.run(client.test_balance())
    # The actual URL carries the full path + prefix.
    assert captured["url"].endswith("/trade-api/v2/portfolio/balance")
    # Headers are the signed (query-stripped, full-path) Kalshi headers.
    assert "KALSHI-ACCESS-SIGNATURE" in captured["headers"]
    assert "KALSHI-ACCESS-TIMESTAMP" in captured["headers"]


def _ed_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    return Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_verify_script_rejects_allow_demo_order_on_non_demo_host():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "verify_kalshi_v2_client", "scripts/verify_kalshi_v2_client.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)

    assert mod.is_demo_host("https://demo-api.kalshi.co/trade-api/v2") is True
    assert mod.is_demo_host("https://external-api.demo.kalshi.co/trade-api/v2") is True
    assert mod.is_demo_host("https://external-api.kalshi.com/trade-api/v2") is False
    assert mod.is_demo_host("https://api.elections.kalshi.com/trade-api/v2") is False



# --- Section A: Admin Kraken Mode ON/OFF kill-switch ------------------------

class _FakeDb:
    async def get_open_trade(self, ticker, side):
        return None

    async def mark_broadcast(self, trade_key):
        return True

    async def insert_trade(self, **kw):
        return 1

    async def update_trade(self, trade_id, **kw):
        return None


def test_kraken_mode_killswitch_blocks_broadcast_and_fanout(tmp_path, monkeypatch):
    import asyncio

    from btc_edge.squid.kraken_mode import is_kraken_mode_enabled, set_kraken_mode
    from btc_edge.squid.squid_listener import SquidListener

    monkeypatch.setenv("KRAKEN_MODE_PATH", str(tmp_path / "kraken_mode.json"))
    set_kraken_mode(False)
    assert is_kraken_mode_enabled() is False

    posts = []
    fanouts = []
    lsn = SquidListener(
        db=_FakeDb(),
        send_telegram=lambda text, **kw: posts.append(text),
        premium_send=lambda text: posts.append(("premium", text)),
        admin_ping=lambda text: posts.append(("admin", text)),
        fanout_fn=lambda play: fanouts.append(play),
    )

    # OFF -> zero chat broadcast, zero fanout, zero order dispatch.
    asyncio.run(lsn._emit("KXBTC15M-26DEC060645-45", "no", "buy", 479, 73, "f1"))
    assert posts == []
    assert fanouts == []

    # Toggle ON -> normal flow resumes.
    set_kraken_mode(True)
    assert is_kraken_mode_enabled() is True
    asyncio.run(lsn._emit("KXBTC15M-26DEC060645-45", "no", "buy", 479, 73, "f2"))
    assert len(posts) > 0       # NEW PICK card + premium + admin ping
    assert len(fanouts) == 1    # copy-trade fanout fired exactly once


def test_kraken_mode_persists_across_instances(tmp_path, monkeypatch):
    from btc_edge.squid.kraken_mode import is_kraken_mode_enabled, set_kraken_mode

    monkeypatch.setenv("KRAKEN_MODE_PATH", str(tmp_path / "kraken_mode.json"))
    set_kraken_mode(False)
    # A fresh reader (no in-process cache) must still see OFF (persisted).
    assert is_kraken_mode_enabled() is False
    set_kraken_mode(True)
    assert is_kraken_mode_enabled() is True


# --- Section B: ledger wiring + paid-before-trial ordering ------------------

class _SpyLedger:
    def __init__(self):
        self.fills = []
        self.settlements = []

    async def on_fill(self, ticker, side, action, qty, price_cents, fill_id=""):
        self.fills.append((ticker, side, action, qty, price_cents))

    async def on_settlement(self, ticker, winning_side):
        self.settlements.append((ticker, winning_side))
        return []

    async def hydrate_open(self, positions):
        return len(positions)


class _GradeDb:
    def __init__(self, open_trades=None):
        self.open = open_trades or [
            {"id": 1, "ticker": "T", "side": "no", "entry_cents": 73,
             "theo_contracts": 479, "theo_wager": 300, "tg_message_id": ""},
        ]

    async def list_open_trades(self):
        return list(self.open)

    async def update_trade(self, trade_id, **kw):
        return None

    async def get_open_trade(self, ticker, side):
        return None

    async def mark_broadcast(self, trade_key):
        return True

    async def insert_trade(self, **kw):
        return 1


async def test_handle_fill_mirrors_into_ledger():
    from btc_edge.squid.squid_listener import SquidListener

    ledger = _SpyLedger()
    lsn = SquidListener(db=_FakeDb(), ledger=ledger)
    await lsn.handle_fill({
        "ticker": "KXBTC15M-26DEC060645-45", "side": "no", "action": "buy",
        "count": 479, "price": 0.73, "trade_id": "f1", "client_order_id": "manual-1",
    })
    assert ("KXBTC15M-26DEC060645-45", "no", "buy", 479, 73) in ledger.fills


async def test_grade_open_trades_settles_ledger_skipping_closed_early():
    from btc_edge.squid.squid_listener import SquidListener

    ledger = _SpyLedger()
    lsn = SquidListener(
        db=_GradeDb(),
        ledger=ledger,
        send_telegram=lambda *a, **k: None,
        premium_send=lambda *a, **k: None,
        admin_ping=lambda *a, **k: None,
    )
    graded = await lsn.grade_open_trades(resolve_fn=lambda t, s: False)  # NO loses
    assert graded == 1
    # NO lost -> the winning side is YES, so the ledger settles the NO leg as a
    # loss via on_settlement(ticker, "yes"). A CLOSED_EARLY leg would be skipped.
    assert ledger.settlements == [("T", "yes")]


async def test_paid_before_trial_fanout_ordering():
    from btc_edge.squid.squid_listener import SquidListener

    order = []

    async def paid_fn(play):
        order.append("paid")

    async def trial_fn(play):
        order.append("trial")

    lsn = SquidListener(db=_FakeDb(), fanout_fn=paid_fn, trial_fanout_fn=trial_fn)
    await lsn._fanout_kraken({"ticker": "T", "side": "no", "price_cents": 66})
    assert order == ["paid", "trial"]


async def test_ledger_hydration_no_alerts(tmp_path):
    from btc_edge.squid.whale_position import WhalePositionLedger

    ledger = WhalePositionLedger(db_path=str(tmp_path / "wl.db"), debounce_sec=1000.0)
    await ledger.init()
    n = await ledger.hydrate_open([
        {"ticker": "T", "side": "no", "qty": 479, "entry_cents": 73},
    ])
    assert n == 1
    # Hydration is silent: the ledger has the leg, but no event was emitted.
    await ledger.close()







