"""Trial Kraken FastAPI routes + minimal self-serve web UI.

Isolated from the paid channel: a dedicated APIRouter with its own store. All
endpoints are async and fault-closed; the private key is never returned.
"""

# ruff: noqa: E501  — embedded HTML/CSS/JS strings in the web UI legitimately exceed 110 cols.
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from btc_edge.trial_kraken.db import TrialKrakenStore
from btc_edge.trial_kraken.headless import silent_mode_enabled
from btc_edge.trial_kraken.onboarding import (
    authenticate,
    connect_wallet,
    register_user,
    sync_wallet,
)
from btc_edge.trial_kraken.security import (
    RateLimiter,
    SessionStore,
    csrf_valid,
    new_csrf_token,
)


class RegisterBody(BaseModel):
    email: str
    username: str
    password: str


class LoginBody(BaseModel):
    email: str
    password: str


class ConnectWalletBody(BaseModel):
    user_id: str
    key_id: str
    private_key_pem: str
    environment: str = "DEMO"


class SyncBody(BaseModel):
    user_id: str


class SettingsBody(BaseModel):
    user_id: str
    copy_enabled: bool | None = None
    allocation_mode: str | None = None
    fixed_wager_cents: int | None = None
    balance_percent: float | None = None
    max_slippage_cents: int | None = None
    auto_exit_on_whale_sell: bool | None = None
    auto_flip_on_whale_reversal: bool | None = None


def create_trial_kraken_router(
    store: TrialKrakenStore,
    *,
    rate_limiter: RateLimiter | None = None,
    sessions: SessionStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/trial-kraken", tags=["trial-kraken"])
    limiter = rate_limiter or RateLimiter(max_requests=10, window_sec=60.0)
    sess = sessions or SessionStore()

    def _client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            return fwd.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def _check_rate(request: Request, key: str) -> None:
        if not limiter.allow(f"{_client_ip(request)}:{key}"):
            raise HTTPException(status_code=429, detail="rate limit exceeded")

    def _require_csrf(request: Request) -> None:
        cookie = request.cookies.get("tk_csrf", "")
        header = request.headers.get("x-csrf-token", "")
        if not csrf_valid(header, cookie):
            raise HTTPException(status_code=403, detail="missing/invalid CSRF token")

    def _require_session(request: Request) -> str:
        token = request.cookies.get("tk_session", "")
        user_id = sess.get(token) if token else None
        if user_id is None:
            raise HTTPException(status_code=401, detail="not authenticated")
        return user_id

    @router.get("/health")
    async def health() -> dict[str, Any]:
        """DB connectivity + encryption key validity + silent watchdog status."""
        try:
            await store.get_user_by_id("00000000-0000-0000-0000-000000000000")
            db_ok = True
        except Exception:  # noqa: BLE001
            db_ok = False
        enc_ok = bool(os.getenv("TRIAL_KRAKEN_MASTER_ENCRYPTION_KEY", "").strip())
        return {
            "db": "ok" if db_ok else "error",
            "encryption_key": "set" if enc_ok else "MISSING",
            "watchdog_silent": silent_mode_enabled(),
            "kalshi_api": "https://external-api.kalshi.com/trade-api/v2",
        }

    @router.post("/register")
    async def register(body: RegisterBody, request: Request) -> JSONResponse:
        _check_rate(request, "register")
        try:
            result = register_user(store, email=body.email, username=body.username, password=body.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=409, detail=f"email/username taken: {exc}") from exc
        return JSONResponse(result)

    @router.post("/login")
    async def login(body: LoginBody, request: Request, response: Response) -> JSONResponse:
        _check_rate(request, "login")
        user = authenticate(store, email=body.email, password=body.password)
        if user is None:
            raise HTTPException(status_code=401, detail="invalid credentials")
        session_token = sess.create(user["id"])
        csrf_token = new_csrf_token()
        secure = os.getenv("TRIAL_KRAKEN_SECURE_COOKIES", "0").strip().lower() in ("1", "true", "yes")
        # Strict session cookie security: HttpOnly + SameSite=Lax + Secure (HTTPS).
        response.set_cookie("tk_session", session_token, httponly=True, samesite="lax",
                            secure=secure, max_age=3600)
        # CSRF double-submit cookie (NOT HttpOnly so the JS front-end can read it).
        response.set_cookie("tk_csrf", csrf_token, httponly=False, samesite="lax",
                            secure=secure, max_age=3600)
        return JSONResponse({"user_id": user["id"], "username": user["username"],
                             "trial_status": user["trial_status"], "csrf_token": csrf_token})

    @router.post("/wallet/connect")
    async def wallet_connect(body: ConnectWalletBody, request: Request) -> JSONResponse:
        _check_rate(request, "wallet_connect")
        _require_csrf(request)
        _require_session(request)
        try:
            result = connect_wallet(
                store, user_id=body.user_id, key_id=body.key_id,
                private_key_pem=body.private_key_pem, environment=body.environment,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(result)

    @router.post("/wallet/sync")
    async def wallet_sync(body: SyncBody, request: Request) -> JSONResponse:
        _require_csrf(request)
        _require_session(request)
        return JSONResponse(sync_wallet(store, user_id=body.user_id))

    @router.patch("/settings")
    async def settings(body: SettingsBody, request: Request) -> JSONResponse:
        _require_csrf(request)
        _require_session(request)
        fields = {k: v for k, v in body.model_dump(exclude={"user_id"}).items() if v is not None}
        if fields:
            await store.update_risk_config(body.user_id, **fields)
        cfg = await store.get_risk_config(body.user_id)
        return JSONResponse({"user_id": body.user_id, "config": cfg})

    return router


def trial_kraken_web_ui() -> dict[str, HTMLResponse]:
    """Minimal responsive self-serve onboarding pages (register/login/dashboard)."""
    register = HTMLResponse(_page("Trial Kraken — Register", """
    <h1>⚔️ Trial Kraken</h1>
    <p>Self-serve whale copy-trading (7-day trial).</p>
    <form onsubmit="return submitReg(event)">
      <input id="email" placeholder="Email" type="email" required/>
      <input id="username" placeholder="Username" required/>
      <input id="password" placeholder="Password" type="password" minlength="8" required/>
      <button type="submit">Start Trial</button>
    </form>
    <pre id="out"></pre>
    <script>
    async function submitReg(e){e.preventDefault();
      const r=await fetch('/api/trial-kraken/register',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({email:email.value,username:username.value,password:password.value})});
      out.textContent=JSON.stringify(await r.json(),null,2);}
    </script>
    """))
    login = HTMLResponse(_page("Trial Kraken — Login", """
    <h1>⚔️ Trial Kraken — Login</h1>
    <p>Connect your Kalshi API key to start copy-trading.</p>
    <form onsubmit="return submitLogin(event)">
      <input id="email" placeholder="Email" required/>
      <input id="password" placeholder="Password" type="password" required/>
      <button type="submit">Login</button>
    </form>
    <pre id="out"></pre>
    <script>
    async function submitLogin(e){e.preventDefault();
      const r=await fetch('/api/trial-kraken/login',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({email:email.value,password:password.value})});
      out.textContent=JSON.stringify(await r.json(),null,2);}
    </script>
    """))
    dashboard = HTMLResponse(_page("Trial Kraken — Dashboard", """
    <h1>📊 Trial Kraken Dashboard</h1>
    <p>Link your wallet, set your wager, and tail the whale — isolated from the paid channel.</p>
    <form onsubmit="return submitWallet(event)">
      <input id="uid" placeholder="User ID" required/>
      <input id="keyid" placeholder="Kalshi Key ID" required/>
      <textarea id="pem" placeholder="Paste private key PEM" required></textarea>
      <select id="env"><option value="DEMO">Demo</option><option value="PROD">Production</option></select>
      <button type="submit">Connect Wallet</button>
    </form>
    <pre id="out"></pre>
    <script>
    async function submitWallet(e){e.preventDefault();
      const r=await fetch('/api/trial-kraken/wallet/connect',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({user_id:uid.value,key_id:keyid.value,private_key_pem:pem.value,environment:env.value})});
      out.textContent=JSON.stringify(await r.json(),null,2);}
    </script>
    """))
    return {"register": register, "login": login, "dashboard": dashboard}


_CSS = """
body{font-family:system-ui,sans-serif;max-width:560px;margin:2rem auto;
padding:1rem;background:#0b1020;color:#e6e8ee}
input,textarea,select{width:100%;margin:.4rem 0;padding:.6rem;box-sizing:border-box;
background:#161c2e;color:#e6e8ee;border:1px solid #2a3450;border-radius:6px}
button{width:100%;padding:.7rem;background:#22c55e;color:#04120a;border:0;
border-radius:6px;font-weight:700;cursor:pointer}
pre{white-space:pre-wrap;background:#111827;padding:.8rem;border-radius:6px;font-size:.8rem}
""".strip()


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html><html><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{title}</title><style>
{_CSS}
</style></head><body>{body}</body></html>"""


__all__ = ["create_trial_kraken_router", "trial_kraken_web_ui"]


