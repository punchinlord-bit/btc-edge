"""Configuration loader for BTC-Edge.

Combines a declarative YAML file (``config/config.yaml``) with environment
variables (``.env``) using Pydantic v2 + pydantic-settings. The resulting
:class:`Settings` object is the single source of truth consumed by every module.

Paper mode has been removed; live routing is gated behind
``ALLOW_LIVE_TRADING == "TRUE"`` (see :meth:`Settings.live_trading_allowed`).
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CONFIG_PATH = Path("config/config.yaml")

# Flipped once ``.env`` has been merged into ``os.environ`` by this module.
_DOTENV_MERGED = False


def _load_dotenv_once() -> None:
    """Merge ``.env`` into ``os.environ`` so flat keys reach ``os.getenv``.

    ``scripts/run_engine.py`` already calls ``load_dotenv()`` before importing
    the package; this guarded call makes the ``Settings.llm`` default factory work
    in probes, the desktop app and one-off scripts too.

    ``override=True`` is deliberate: ``.env`` is the source of truth, so a stale
    placeholder in the process env (e.g. ``TELEGRAM_BOT_TOKEN=y``) can never shadow
    the real value and silently break live Telegram calls.
    """
    global _DOTENV_MERGED
    if _DOTENV_MERGED:
        return
    _DOTENV_MERGED = True
    try:
        from dotenv import load_dotenv

        load_dotenv(override=True)
    except Exception:  # noqa: BLE001 - optional dependency / unreadable .env
        pass


class TradingConfig(BaseModel):
    mode: Literal["live"] = "live"
    base_currency: str = "USD"
    bankroll: float = 20.0
    max_daily_loss_pct: float = 5.0
    # Per-trade cap: max risk on any single order, as % of the (live) bankroll.
    # Raised from 2% to 15% so a small account can actually grow: on a tiny
    # balance the venue minimum (5 shares Polymarket / 1 contract Kalshi) is the
    # real floor, and the *exposure* cap below is what stops the bot stacking
    # orders into the whole bankroll.
    quarter_kelly_cap_pct: float = 15.0
    # Total open notional (per venue) may never exceed this % of the live
    # balance. This is the "don't burn the bankroll" guard: it stops the bot
    # from piling multiple minimum-size orders on top of each other between
    # balance polls.
    max_exposure_pct: float = 35.0
    # Polymarket is more volatile (wider 5-share min relative to a small
    # account, thinner liquidity), so it gets a TIGHTER per-trade cap and a
    # LOWER total-exposure cap than Kalshi. This keeps the PM leg from
    # "drunk-betting" the bankroll while Kalshi trades at full efficiency.
    polymarket_cap_pct: float = 1.0
    polymarket_exposure_pct: float = 20.0
    min_ev_threshold: float = 0.02
    # Don't open a new position on a side that has ALREADY moved this window.
    # ``window_delta_pct`` is in percent; e.g. 0.1 means "skip up-bets once BTC is
    # already +0.1% since open" (chasing). 0 disables the guard.
    chase_guard_pct: float = 0.1
    # Longshot guard: never buy the FAR side once BTC has already run this % the other
    # way (e.g. "up" at ~1c when BTC is down $150+ = ~0.19% on a $77k BTC). Blocks the
    # "guaranteed-not-win" late lottery ticket with no opposing order flow.
    longshot_guard_pct: float = 0.15
    # Seconds at the start of a window to stay flat (let information develop).
    entry_warmup_seconds: float = 60.0
    # Auto-sell (take profit) when a position's mark-to-market gain reaches this
    # percent above entry, then let the strategies re-enter if there's still edge.
    take_profit_pct: float = 85.0
    # Near-certain all-in: when the late-scalp fires at 93-97c AND the model is
    # >=97% confident (a genuine near-certainty in the final seconds), size up to
    # this % of the live balance instead of the conservative Kelly cap. Deliberately
    # NOT 100% — a single tail loss must never wipe the bankroll.
    certainty_all_in_pct: float = 50.0
    # Polymarket-specific hard price ceiling (a 0..1 fraction). Lower than Kalshi's
    # 0.72 so the PM leg only enters when the contract is genuinely cheap (value),
    # never "throwing in 70-90c" on its first bid of a window.
    polymarket_max_contract_price: float = 0.60
    # LLM veto gates (local Ollama 7B + remote DeepSeek grader). When True every BUY
    # must clear both; when False they are skipped entirely so the fast deterministic
    # gates (risk +4.5% net edge, swarm, time-decay, chase) decide alone. Set False for
    # the fastest autonomous flow (the LLM gates were holding every signal for hours).
    llm_gates: bool = True
    # Operator-pickable aggressiveness (switched live from the dashboard). Values:
    # "conservative" (20c floor, +4.5% edge), "moderate" (10c, +3%), "aggressive"
    # (3c, +2%). The two numbers below are the LIVE values and are updated by the
    # dashboard when the operator switches preset.
    aggressiveness: str = "moderate"
    min_contract_price: float = 0.10
    min_net_edge: float = 0.045
    # Maker entry engine (post-only + TTL + spot invalidation) to kill the taker fee.
    maker_entries: bool = True
    maker_entry_ttl_ms: float = 4000.0    # cancel a resting maker entry after this long
    maker_spot_abort_pct: float = 0.05    # cancel if BTC spot moves >0.05% against us
    maker_take_profit_ticks: float = 0.12  # resting maker sell at entry +12c (fee-free)
    maker_stop_ticks: float = 0.11         # hard stop at entry -11c (max loss ~-$0.45)

    @field_validator(
        "polymarket_max_contract_price",
    )
    @classmethod
    def _fraction(cls, v: float) -> float:
        if not 0.0 < v < 1.0:
            raise ValueError("must be between 0 and 1")
        return v

    @field_validator(
        "bankroll",
        "max_daily_loss_pct",
        "quarter_kelly_cap_pct",
        "max_exposure_pct",
        "polymarket_cap_pct",
        "polymarket_exposure_pct",
        "chase_guard_pct",
        "longshot_guard_pct",
        "entry_warmup_seconds",
    )
    @classmethod
    def _positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("must be positive")
        return v


class BaselineConfig(BaseModel):
    """Baseline 15m engine risk caps (distinct from the whale lane)."""

    # Hard price ceiling for the baseline engine: never buy above this fraction.
    max_contract_price: float = 0.72


class WhaleConfig(BaseModel):
    """Kings Picks / whale lane risk caps (distinct from the baseline engine)."""

    # Hard price ceiling for the whale lane: never buy a binary above this.
    max_contract_price: float = 0.90


class PolymarketConfig(BaseModel):
    gamma_api_url: str = "https://gamma-api.polymarket.com"
    min_order_shares: float = 5.0
    taker_fee_scale: float = 0.07
    maker_fee: float = 0.0
    timeframes: list[int] = Field(default_factory=lambda: [300, 900])


class KalshiConfig(BaseModel):
    base_url: str = "https://external-api.kalshi.com/trade-api/v2"
    demo_base_url: str = "https://external-api.demo.kalshi.co/trade-api/v2"
    ws_url: str = "wss://external-feeds.kalshi.com/trade-api/v2/external-feeds"
    rate_limit_balance_per_sec: float = 1.0
    market_ticker: str = "KXBTC15M"
    use_demo: bool = True

    @property
    def active_base_url(self) -> str:
        return self.demo_base_url if self.use_demo else self.base_url


class CoinbaseConfig(BaseModel):
    ws_url: str = "wss://ws-feed.exchange.coinbase.com"
    rolling_window_seconds: int = 60


class BybitConfig(BaseModel):
    ws_url: str = "wss://stream.bybit.com/v5/public/linear"
    symbol: str = "BTCUSDT"


class DeribitConfig(BaseModel):
    rest_url: str = "https://www.deribit.com/api/v2"
    index: str = "btc_usd"


class ConnectorsConfig(BaseModel):
    coinbase: CoinbaseConfig = Field(default_factory=CoinbaseConfig)
    bybit: BybitConfig = Field(default_factory=BybitConfig)
    deribit: DeribitConfig = Field(default_factory=DeribitConfig)


class FeaturesConfig(BaseModel):
    window_delta_weight: float = 6.0
    regime_lookback_seconds: int = 300
    book_imbalance_levels: int = 3
    vol_rv_iv_threshold: float = 1.0
    funding_zscore_threshold: float = 2.0


class StrategyConfig(BaseModel):
    enabled: bool = True


class LateScalpConfig(StrategyConfig):
    min_time_remaining: int = 10
    max_time_remaining: int = 120
    min_prob: float = 0.93
    max_prob: float = 0.98
    min_window_delta_pct: float = 0.05


class MarketMakerConfig(StrategyConfig):
    min_time_remaining: int = 120
    levels: int = 3
    min_spread: float = 0.02
    refresh_seconds: int = 15
    spot_move_pct: float = 0.03
    min_edge: float = 0.02  # directional edge (model prob vs market mid) to enter


class CrowdFollowConfig(StrategyConfig):
    min_time_remaining: int = 180
    max_time_remaining: int = 300
    min_contract_price: float = 0.60


class CrowdFadeConfig(StrategyConfig):
    """Shadow-only inverse of crowd_follow (never routes to live)."""

    enabled: bool = False
    shadow_only: bool = True
    min_time_remaining: int = 180
    max_time_remaining: int = 300
    min_contract_price: float = 0.60


class IvMispricingConfig(StrategyConfig):
    min_divergence: float = 0.02


class AltcoinGuardConfig(BaseModel):
    """ETH/SOL (KXETH15M / KXSOL15M) calibration + entry-guard parameters.

    Two halves: (1) the log-odds (logit) shrinkage the ``_build_context`` applies
    to the BTC-trained ensemble on thin altcoin books, and (2) the time-regime
    price/conviction floors enforced by ``altcoin_entry_guard``. All values are
    safe hot-reload defaults.
    """

    # --- _build_context log-odds shrinkage ---
    w_base: float = 0.50  # structural book-anchor weight (higher than BTC)
    time_decay_start_sec: float = 240.0  # start ramping w_book below this
    time_decay_max_penalty: float = 0.35  # max extra w_book at ~60s remaining
    velocity_relief: float = 0.20  # w_book reduction on a real BTC lead-lag impulse
    velocity_threshold_bps: float = 12.0  # BTC 15s velocity needed for relief
    velocity_relief_min_remaining_sec: float = 180.0  # only before this much left
    # --- Unified 4-asset entry guard (BTC, ETH, SOL, XRP) ---
    # The SAME boundaries are applied to every asset lane; there is no BTC exception.
    min_prob: float = 0.55  # directional conviction floor on every entry
    min_edge: float = 0.05  # fee-adjusted edge floor (net of Kalshi V2 fee drag)
    early_min_entry_price: float = 0.30  # lower bound of the accepted price band
    max_entry_price: float = 0.80  # upper bound of the accepted price band
    max_edge: float = 0.35  # cap model-vs-book divergence (anti-overconfidence)
    late_window_sec: float = 90.0  # final 90s = late window
    late_min_prob: float = 0.65  # late window needs stronger conviction
    fee_rate: float = 0.07  # Kalshi V2 taker fee coefficient: rate * p * (1 - p)
    # --- Auto-tuner governed fields (see btc_edge.brain.auto_tuner) ---
    # ``confluence_boost``/``confluence_penalty`` scale the wager when the Whale
    # call and the in-house brain AGREE vs DISAGREE. ``block_negative_ev_above_frozen``
    # is off by default: the tuner turns it on only when the historical 70c+ tier
    # is measured as fee-negative.
    confluence_boost: float = 1.00
    confluence_penalty: float = 1.00
    frozen_price_floor: float = 0.70
    block_negative_ev_above_frozen: bool = False
    # --- Legacy aliases (kept so older config.yaml files still validate) ---
    late_threshold_sec: float = 90.0  # mirror of late_window_sec
    late_min_entry_price: float = 0.30  # mirror of early_min_entry_price
    final_threshold_sec: float = 90.0  # mirror of late_window_sec
    final_min_entry_price: float = 0.30
    final_min_prob: float = 0.65


class StrategiesConfig(BaseModel):
    late_scalp: LateScalpConfig = Field(default_factory=LateScalpConfig)
    market_maker: MarketMakerConfig = Field(default_factory=MarketMakerConfig)
    crowd_follow: CrowdFollowConfig = Field(default_factory=CrowdFollowConfig)
    crowd_fade: CrowdFadeConfig = Field(default_factory=CrowdFadeConfig)
    iv_mispricing: IvMispricingConfig = Field(default_factory=IvMispricingConfig)


class HourlyConfig(BaseModel):
    """Isolated hourly sniper lane: EST-window-gated Kalshi hourly BTC lane.

    Paper-first by design: even with ``enabled=True``, no live order routes unless
    ``trading.mode == "live"`` AND ``ALLOW_LIVE_TRADING == "TRUE"`` (enforced by the
    shared router, never re-implemented here).
    """

    enabled: bool = True
    target_hours_est: list[int] = Field(default_factory=lambda: [15, 17])  # 3 PM, 5 PM
    max_stake_usd: float = 0.40
    max_daily_drawdown_usd: float = 25.0
    min_edge: float = 0.70
    entry_window_minutes: int = 30
    force_flat_minutes_before_close: int = 10


class MlConfig(BaseModel):
    trailing_window: int = 200
    lgbm_num_leaves: int = 31
    lgbm_learning_rate: float = 0.05


class NewsConfig(BaseModel):
    enabled: bool = True
    refresh_seconds: int = 300
    min_relevance: float = 0.15
    max_items_per_source: int = 20
    sentiment_backend: str = "lexicon"  # lexicon | transformer
    window: int = 200
    min_signals: int = 5
    downgrade_threshold: float = 0.45
    disable_threshold: float = 0.35
    promote_threshold: float = 0.55


class DatabaseConfig(BaseModel):
    path: str = "data/btc_edge.db"


class AIConfig(BaseModel):
    enabled: bool = True
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"


class TelegramConfig(BaseModel):
    enabled: bool = False


class SafetyConfig(BaseModel):
    trade_only_keys: bool = True  # hard-block any withdrawal path (must stay True)
    kill_switch_file: str = "data/kill_switch.json"


class WebConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000


class LoggingConfig(BaseModel):
    level: str = "INFO"


class CalibrationConfig(BaseModel):
    """Shark-bot calibrated-edge engine knobs (logit-space shrinkage + gates)."""

    w_base: float = 0.50          # baseline book-anchor weight in logit space
    tail_book_weight: float = 0.85  # book weight as the book mid moves to the tails
    confirmation_ticks: int = 2   # consecutive qualifying ticks before firing
    require_spot_momentum: bool = True  # require spot delta to agree with the side
    shadow_rollout_windows: int = 100  # min shadow windows before auto-promotion
    # Tail-calibration gate: OFF by default. When True, apply the fitted OOS
    # calibrator (temperature / Platt) to the model probability before edge
    # gating. Toggle ONLY after reviewing scripts/fit_shark_calibration.py.
    tail_calibrator_enabled: bool = False
    # Fitted OOS Platt coefficients (from scripts/fit_shark_calibration.py):
    # calibrated = sigmoid(a * logit(p) + b). Loaded from config, never hardcoded
    # at the call site.
    tail_calibrator_a: float = 0.406
    tail_calibrator_b: float = -0.057


class PerAssetEdgeConfig(BaseModel):
    """Per-asset calibrated-edge thresholds (BTC / ETH / SOL / XRP / GLD)."""

    min_calibrated_edge: float = 0.04
    min_logit_edge: float = 0.20
    min_edge: float = 0.04  # unshrunk net-edge floor for the unified entry guard (Gate #2)
    longshot_floor: float = 0.10
    max_entry_price: float = 0.85
    max_spread: float = 0.04


class StrategyGuardsConfig(BaseModel):
    """Per-strategy run mode + auto-demotion kill-switch thresholds.

    ``mode`` is one of ``live`` | ``shadow`` | ``disabled``. A live strategy is
    auto-demoted to ``shadow`` (never killed outright) when its rolling 50-window
    Brier score trails ``book_mid`` by more than ``max_brier_vs_book_delta`` OR
    its drawdown (R-multiples) falls below ``max_drawdown_r``, provided it has at
    least ``min_resolved_windows`` settled windows.
    """

    shark_core: str = "live"
    cross_venue: str = "shadow"
    option_iv: str = "shadow"
    crowd_follow: str = "shadow"
    post_only_maker: str = "shadow"
    min_resolved_windows: int = 50
    max_drawdown_r: float = -3.0
    max_brier_vs_book_delta: float = 0.0


class OllamaConfig(BaseModel):
    """Local Ollama execution-gate settings (endpoint, model, inference knobs)."""

    endpoint: str = "http://127.0.0.1:11434/api/chat"
    model: str = "qwen2.5-coder:7b-instruct-q4_K_M"
    num_ctx: int = 512
    num_predict: int = 3
    temperature: float = 0.0
    num_gpu: int = 99  # 99 = offload every layer to GPU (fits a 6GB card for 7B q4)
    # "-1" = keep the model resident forever; "0" = unload after each request;
    # or a duration string like "5m"/"30s".
    keep_alive: str = "-1"
    timeout_seconds: float = 2.0  # hard cap per verdict (7B needs ~0.7-2.0s)


class OpenRouterConfig(BaseModel):
    """OpenRouter primary LLM provider (OpenAI-compatible ``/chat/completions``).

    ``api_key`` has NO default on purpose: an empty key disables the remote
    primary so the engine runs on the local Ollama fallback alone. The value is
    read from ``OPENROUTER_API_KEY`` (env/.env) — never committed to YAML.
    """

    primary_provider: str = "openrouter"
    api_key: str = ""
    base_url: str = "https://openrouter.ai/api/v1"
    primary_model: str = "deepseek/deepseek-chat-v3-0324"
    fast_model: str = "qwen/qwen-2.5-coder-32b-instruct"
    timeout_ms: int = 2200  # 2.2s hard cap for the primary leg
    app_name: str = "BTC-Edge"
    site_url: str = ""

    @classmethod
    def from_env(cls) -> OpenRouterConfig:
        """Build from the flat ``OPENROUTER_*`` / ``LLM_PRIMARY_PROVIDER`` keys."""
        _load_dotenv_once()

        def s(name: str, default: str) -> str:
            raw = os.getenv(name)
            return raw.strip() if raw and raw.strip() else default

        def i(name: str, default: int) -> int:
            raw = os.getenv(name)
            if not raw or not raw.strip():
                return default
            try:
                return int(float(raw.strip()))
            except (TypeError, ValueError):
                return default

        return cls(
            primary_provider=s("LLM_PRIMARY_PROVIDER", "openrouter"),
            api_key=s("OPENROUTER_API_KEY", ""),
            base_url=s("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
            primary_model=s(
                "OPENROUTER_PRIMARY_MODEL", "deepseek/deepseek-chat-v3-0324"
            ),
            fast_model=s(
                "OPENROUTER_FAST_MODEL", "qwen/qwen-2.5-coder-32b-instruct"
            ),
            timeout_ms=i("OPENROUTER_TIMEOUT_MS", 2200),
            app_name=s("OPENROUTER_APP_NAME", "BTC-Edge"),
            site_url=s("OPENROUTER_SITE_URL", ""),
        )


class LLMConfig(BaseModel):
    """LLM provider policy: OpenRouter primary -> local Ollama hot fallback.

    ``ollama_fallback_enabled`` keeps the local 7B model as the automatic
    fallback whenever OpenRouter times out, rate-limits or runs out of credits.
    """

    openrouter: OpenRouterConfig = Field(default_factory=OpenRouterConfig)
    ollama_fallback_enabled: bool = True
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5-coder:7b"

    @classmethod
    def from_env(cls) -> LLMConfig:
        """Build from ``OPENROUTER_*`` / ``OLLAMA_*`` flat env keys."""
        _load_dotenv_once()

        def s(name: str, default: str) -> str:
            raw = os.getenv(name)
            return raw.strip() if raw and raw.strip() else default

        def b(name: str, default: bool) -> bool:
            raw = os.getenv(name)
            if not raw or not raw.strip():
                return default
            return raw.strip().lower() in {"1", "true", "yes", "on", "y"}

        return cls(
            openrouter=OpenRouterConfig.from_env(),
            ollama_fallback_enabled=b("OLLAMA_FALLBACK_ENABLED", True),
            ollama_base_url=s("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
            ollama_model=s("OLLAMA_MODEL", "qwen2.5-coder:7b"),
        )


class Settings(BaseSettings):
    """Top-level settings: YAML file + environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    trading: TradingConfig = Field(default_factory=TradingConfig)
    baseline: BaselineConfig = Field(default_factory=BaselineConfig)
    whale: WhaleConfig = Field(default_factory=WhaleConfig)
    polymarket: PolymarketConfig = Field(default_factory=PolymarketConfig)
    kalshi: KalshiConfig = Field(default_factory=KalshiConfig)
    connectors: ConnectorsConfig = Field(default_factory=ConnectorsConfig)
    features: FeaturesConfig = Field(default_factory=FeaturesConfig)
    strategies: StrategiesConfig = Field(default_factory=StrategiesConfig)
    hourly: HourlyConfig = Field(default_factory=HourlyConfig)
    altcoin_guard: AltcoinGuardConfig = Field(default_factory=AltcoinGuardConfig)
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)
    per_asset_edge: dict[str, PerAssetEdgeConfig] = Field(default_factory=dict)
    strategy_guards: StrategyGuardsConfig = Field(default_factory=StrategyGuardsConfig)
    ml: MlConfig = Field(default_factory=MlConfig)
    news: NewsConfig = Field(default_factory=NewsConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    # LLM provider policy: OpenRouter primary -> local Ollama hot fallback.
    llm: LLMConfig = Field(default_factory=LLMConfig.from_env)

    # Environment-only overrides (also read from .env).
    allow_live_trading: bool = Field(default=False, alias="ALLOW_LIVE_TRADING")
    ai_api_key: str = Field(default="", alias="AI_API_KEY")
    dashboard_api_key: str = Field(default="", alias="DASHBOARD_API_KEY")
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")
    kalshi_api_key_id: str = Field(default="", alias="KALSHI_API_KEY_ID")
    kalshi_private_key: str = Field(default="", alias="KALSHI_PRIVATE_KEY")
    kalshi_access_key_id: str = Field(default="", alias="KALSHI_ACCESS_KEY_ID")
    kalshi_access_key: str = Field(default="", alias="KALSHI_ACCESS_KEY")
    kalshi_use_demo: bool | None = Field(default=None, alias="KALSHI_USE_DEMO")
    polymarket_wallet: str = Field(default="", alias="POLYMARKET_WALLET")
    polymarket_private_key: str = Field(default="", alias="POLYMARKET_PRIVATE_KEY")
    config_path: Path = Field(default=DEFAULT_CONFIG_PATH, alias="BTC_EDGE_CONFIG_PATH")

    # "Gusto" recovery mode (keyword-gated aggressive Polymarket betting).
    # ``gusto_mode_keyword`` is the secret word an operator must type to arm it;
    # empty means the mode can never be armed. It auto-disarms after
    # ``gusto_mode_timeout_seconds`` so it can never leak indefinitely.
    gusto_mode_keyword: str = Field(default="", alias="GUSTO_MODE_KEYWORD")
    gusto_mode_timeout_seconds: int = Field(default=900, alias="GUSTO_MODE_TIMEOUT_SECONDS")
    # Kalshi Partner Account (@knowthyself777) configuration
    kalshi_partner_enabled: bool = Field(default=False, alias="KALSHI_PARTNER_ENABLED")
    kalshi_partner_api_key_id: str = Field(default="", alias="KALSHI_PARTNER_API_KEY_ID")
    kalshi_partner_private_key: str = Field(default="", alias="KALSHI_PARTNER_PRIVATE_KEY")
    kalshi_partner_alloc_pct: float = Field(default=0.10, alias="KALSHI_PARTNER_ALLOC_PCT")
    # Kalshi SHIPMATE Account (3rd execution wallet, @l1lmanss). 1:1 feature
    # parity with the PARTNER lane: its own credentials, sizing state, ledger
    # rows, settlement grading and Telegram controls. The key type is detected
    # from the PEM by ``KalshiSigner`` (Ed25519 PKCS#8 or legacy RSA-PSS).
    kalshi_shipmate_enabled: bool = Field(default=False, alias="KALSHI_SHIPMATE_ENABLED")
    kalshi_shipmate_api_key_id: str = Field(default="", alias="KALSHI_SHIPMATE_API_KEY_ID")
    kalshi_shipmate_private_key: str = Field(default="", alias="KALSHI_SHIPMATE_PRIVATE_KEY")
    kalshi_shipmate_alloc_pct: float = Field(default=0.10, alias="KALSHI_SHIPMATE_ALLOC_PCT")
    # Kalshi KAIDONNO Account (4th execution wallet, @kaidonno). 1:1 feature
    # parity with the PARTNER lane: its own credentials, sizing state, ledger
    # rows, settlement grading and Telegram controls. The key type is detected
    # from the PEM by ``KalshiSigner`` (Ed25519 PKCS#8 or legacy RSA-PSS).
    kalshi_kaidonno_enabled: bool = Field(default=False, alias="KALSHI_KAIDONNO_ENABLED")
    kalshi_kaidonno_api_key_id: str = Field(default="", alias="KALSHI_KAIDONNO_API_KEY_ID")
    kalshi_kaidonno_private_key: str = Field(default="", alias="KALSHI_KAIDONNO_PRIVATE_KEY")
    kalshi_kaidonno_alloc_pct: float = Field(default=0.10, alias="KALSHI_KAIDONNO_ALLOC_PCT")

    # Whale/Knight EXIT-LANE POLICY (see ``dual_executor.whale_exit_always_full``):
    #   WHALE_EXIT_ALWAYS_FULL = true  -> "Partly closed" still liquidates 100%.
    #   WHALE_EXIT_ALWAYS_FULL = false -> "Partly closed" sells 50% (rounded up).
    #   WHALE_FLIP_AUTO_ENTRY = false (default) -> a flip/switch only SELLS the old
    #       position; it never auto-opens the opposite side. Set true to place the
    #       opposite-side entry AFTER a successful flip exit (guarded in the listener).
    whale_exit_always_full: bool = Field(default=True, alias="WHALE_EXIT_ALWAYS_FULL")
    whale_flip_auto_entry: bool = Field(default=False, alias="WHALE_FLIP_AUTO_ENTRY")

    # Reverse-SSH tunnel supervisor (Vultr relay -> local Discord bridge). Runs
    # INSIDE the engine as a background task, replacing the desktop console
    # launcher. ``TUNNEL_ENABLED=false`` disables it (e.g. when running the tunnel
    # as a dedicated OS service instead).
    tunnel_enabled: bool = Field(default=True, alias="TUNNEL_ENABLED")
    tunnel_host: str = Field(default="216.128.145.39", alias="TUNNEL_HOST")
    tunnel_user: str = Field(default="rdpuser", alias="TUNNEL_USER")
    tunnel_remote_port: int = Field(default=4555, alias="TUNNEL_REMOTE_PORT")
    tunnel_local_port: int = Field(default=4555, alias="TUNNEL_LOCAL_PORT")
    tunnel_key_path: str = Field(default="~/.ssh/id_ed25519", alias="TUNNEL_KEY_PATH")

    # Lead-lagational mode.
    #   OFF    -> engine disabled (no tick feeding / evaluation).
    #   SHADOW -> engine runs, edge stored for observation, NEVER alters live logic.
    #   ACTIVE -> engine runs + edge may influence the risk gate (only when
    #             ``lead_lag_confidence_scaling`` is also True).
    lead_lag_mode: str = Field(default="SHADOW", alias="LEAD_LAG_MODE")
    lead_lag_min_net_edge_bps: float = Field(default=5.0, alias="LEAD_LAG_MIN_NET_EDGE_BPS")
    lead_lag_confidence_scaling: bool = Field(default=False, alias="LEAD_LAG_CONFIDENCE_SCALING")

    # Rocket chart account-telemetry strip (``Bal:`` / ``W/L:`` / ``Net:``).
    # DISABLED by default so the mini-app never renders wallet balance, win-rate
    # or (simulated) net PnL in the live price-vs-strike panel. Set
    # ``SHOW_ROCKET_ACCOUNT_TELEMETRY=true`` to restore them.
    show_rocket_account_telemetry: bool = Field(default=False, alias="SHOW_ROCKET_ACCOUNT_TELEMETRY")

    @field_validator("lead_lag_mode", mode="before")
    @classmethod
    def _validate_lead_lag_mode(cls, v: object) -> object:
        if isinstance(v, str):
            v = v.strip().upper()
            if v in {"OFF", "SHADOW", "ACTIVE"}:
                return v
            return "SHADOW"  # fail-safe default
        return "SHADOW"

    @field_validator("lead_lag_min_net_edge_bps", mode="before")
    @classmethod
    def _coerce_lead_lag_edge(cls, v: object) -> object:
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                return 5.0
        return v

    @field_validator("allow_live_trading", "kalshi_use_demo", "lead_lag_confidence_scaling", "show_rocket_account_telemetry", mode="before")
    @classmethod
    def _coerce_bool(cls, v: object) -> object:
        if isinstance(v, str):
            return v.strip().lower() in {"true", "1", "yes", "on"}
        return v

    def live_trading_allowed(self) -> bool:
        """Single live gate: ALLOW_LIVE_TRADING == 'TRUE' (paper mode removed)."""
        return os.getenv("ALLOW_LIVE_TRADING") == "TRUE"

    @property
    def db_path(self) -> Path:
        return Path(self.database.path)

    def asset_edge(self, asset: str) -> PerAssetEdgeConfig:
        """Resolve the per-asset calibrated-edge config (falls back to defaults)."""
        key = (asset or "BTC").strip().upper()
        return self.per_asset_edge.get(key) or PerAssetEdgeConfig()


def _load_yaml(path: Path) -> dict:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid config YAML at {path}: expected a mapping")
    return data


def load_settings(config_path: Path | str | None = None) -> Settings:
    """Load settings from YAML (and .env), merging env overrides.

    ``config_path`` defaults to ``config/config.yaml`` relative to the current
    working directory, or the ``BTC_EDGE_CONFIG_PATH`` environment variable.
    """
    path = Path(config_path) if config_path else Path(
        os.getenv("BTC_EDGE_CONFIG_PATH", str(DEFAULT_CONFIG_PATH))
    )
    yaml_data = _load_yaml(path) if path.exists() else {}

    kalshi_env = os.getenv("KALSHI_USE_DEMO")
    if kalshi_env is not None:
        yaml_data.setdefault("kalshi", {})["use_demo"] = (
            kalshi_env.strip().lower() in {"true", "1", "yes", "on"}
        )

    settings = Settings(_env_file=os.getenv("BTC_EDGE_ENV_FILE", ".env"), **yaml_data)
    settings.config_path = path
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide cached settings instance."""
    return load_settings()


def is_live_allowed(settings: Settings | None = None) -> bool:
    """Convenience wrapper for the live gate."""
    settings = settings or get_settings()
    return settings.live_trading_allowed()
