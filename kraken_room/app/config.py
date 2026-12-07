"""Kraken configuration — Pydantic settings loaded from ``.env`` with safe defaults.

All secrets (``TELEGRAM_BOT_TOKEN``, ``WHIP_PUBLISH_TOKEN``) come from the
environment / ``.env`` and are NEVER exposed via the public API. ``DEV_BYPASS_AUTH``
defaults to ``false`` and must only be flipped in local development/testing.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE = ".env"


class KrakenSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
    )

    # FastAPI / WebSocket / Mini App UI port.
    kraken_port: int = 8895
    # Async SQLite (WAL) path for chat + predictions + votes + bans.
    kraken_db_path: str = "kraken_room/data/kraken_room.db"
    # Telegram bot token used to validate Mini App ``initData``.
    telegram_bot_token: str = ""
    # Comma-separated Telegram user IDs with Host/Mod powers.
    kraken_admin_ids: str = "8462870321"
    # Public WHEP playback URL served to viewers (never the WHIP token).
    whep_public_url: str = "https://blackpearl-live.duckdns.org/kraken-rtc/live/whep"
    # Secret token OBS presents to MediaMTX to publish (never served to clients).
    whip_publish_token: str = ""
    # Development bypass: allow a mock user without Telegram WebApp wrapper.
    dev_bypass_auth: bool = False

    @property
    def admin_ids(self) -> set[str]:
        """Parsed set of admin Telegram user IDs."""
        return {x.strip() for x in self.kraken_admin_ids.split(",") if x.strip()}

    def is_admin(self, user_id: str | int) -> bool:
        return str(user_id) in self.admin_ids


@lru_cache(maxsize=1)
def get_settings() -> KrakenSettings:
    """Process-wide cached settings instance."""
    return KrakenSettings()


settings = get_settings()

__all__ = ["KrakenSettings", "get_settings", "settings"]
