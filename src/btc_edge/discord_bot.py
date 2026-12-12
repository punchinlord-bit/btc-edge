"""The Black Pearl interactive Discord bot (``discord.py`` 2.x).

Slash commands are synced directly to Guild ``DISCORD_GUILD_ID`` for instant
availability. Every command that touches SQLite/APIs calls
``await interaction.response.defer(ephemeral=True)`` FIRST to stay under
Discord's 3-second interaction deadline, and all VIP control responses are
``ephemeral=True`` (private to the caller).

Links a Discord account to the EXISTING Telegram wallet via a 6-digit one-time
code (``/link-telegram`` here, ``/link <code>`` on Telegram), then drives the
SAME wallet row the Telegram bot uses (``WalletConfigStore``) — no forked state.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from btc_edge.discord_links import DiscordLinkStore
from btc_edge.discord_mirror import DiscordMirror
from btc_edge.kings_picks.wallet_store import (
    MAX_BASE_UNIT_PCT,
    MIN_BASE_UNIT_PCT,
    WalletConfigStore,
)

logger = logging.getLogger(__name__)

ROLE_CAPTAIN = "Captain"
ROLE_QUARTERMASTER = "Quartermaster"
ROLE_VIP = "Black Pearl VIP"
ROLE_DECKHAND = "Deckhand"
ROLE_DUNE = "Dune Bettor"
# Paid tiers (blackpearlbtc.com). Signals Crew sees calls but gets no wallet controls.
ROLE_SIGNALS_CREW = "\u2693 Signals Crew"
ROLE_FULL_AUTOMATION = "\u2694\ufe0f Full Automation"
ROLE_LIFETIME_QM = "\U0001f451 Lifetime Quartermaster"
# Roles that unlock the VIP wallet-automation commands (legacy VIP kept during transition).
AUTOMATION_ROLES: tuple[str, ...] = (
    ROLE_VIP,
    ROLE_FULL_AUTOMATION,
    ROLE_LIFETIME_QM,
    ROLE_CAPTAIN,
    ROLE_QUARTERMASTER,
)

VERIFY_VIEW_ID = "blackpearl:board-ship"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except (TypeError, ValueError):
        return default


class BoardShipView(discord.ui.View):
    """Persistent "Board the Ship" button that grants the Deckhand role."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="⚓ Board the Ship",
        style=discord.ButtonStyle.primary,
        custom_id=VERIFY_VIEW_ID,
    )
    async def board(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send("This button only works inside the server.", ephemeral=True)
            return
        role = discord.utils.get(guild.roles, name=ROLE_DECKHAND)
        if role is None:
            await interaction.followup.send("Deckhand role not found — contact the Captain.", ephemeral=True)
            return
        member = interaction.user
        if isinstance(member, discord.Member) and role not in member.roles:
            try:
                await member.add_roles(role)
            except discord.Forbidden:
                await interaction.followup.send("I lack permission to grant the role.", ephemeral=True)
                return
        await interaction.followup.send("⚓ Welcome aboard, Deckhand!", ephemeral=True)


def _has_role(member: discord.Member, *names: str) -> bool:
    return any(discord.utils.get(member.roles, name=n) is not None for n in names)



class BlackPearlBot(commands.Bot):
    """Discord bot wiring Telegram account-linking + VIP wallet controls."""

    def __init__(
        self,
        *,
        guild_id: int,
        link_store: DiscordLinkStore | None = None,
        wallet_store: WalletConfigStore | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)
        self.guild_id = guild_id
        self.link_store = link_store or DiscordLinkStore()
        self.wallet_store = wallet_store or WalletConfigStore()
        # Telegram->Discord mirror worker (runs as a background task, never blocks
        # the bot or the trading event loop).
        self.mirror = DiscordMirror()

    async def setup_hook(self) -> None:
        self.add_view(BoardShipView())
        self.tree.copy_global_to(guild=discord.Object(id=self.guild_id))
        await self.tree.sync(guild=discord.Object(id=self.guild_id))
        logger.info("discord bot: slash commands synced to guild %s", self.guild_id)
        # Start the non-blocking mirror worker alongside the bot.
        await self.mirror.start()
        logger.info("discord bot: telegram mirror worker started (configured=%s)", self.mirror.configured)

    async def close(self) -> None:
        await self.mirror.stop()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("discord bot: logged in as %s (guild %s)", self.user, self.guild_id)
        await self._post_verify_button()

    async def _post_verify_button(self) -> None:
        """Post the persistent 'Board the Ship' button once (idempotent)."""
        from pathlib import Path

        state_file = Path("data/discord_verify_message_id.txt")
        channel = discord.utils.get(
            self.get_all_channels(), name="verify-deckhand", type=discord.ChannelType.text
        )
        if not isinstance(channel, discord.TextChannel):
            logger.warning("discord bot: #verify-deckhand channel not found")
            return
        existing_id = None
        if state_file.exists():
            try:
                existing_id = int(state_file.read_text(encoding="utf-8").strip())
            except (ValueError, OSError):
                existing_id = None
        if existing_id is not None:
            try:
                if await channel.fetch_message(existing_id) is not None:
                    return  # already posted — never duplicate
            except Exception:  # noqa: BLE001 - a stale id falls through to repost
                existing_id = None
        content = (
            "⚓ **Welcome aboard, sailor!**\n\n"
            "Tap the button below to verify and earn your **Deckhand** role — then "
            "climb up to the Crow's Nest and the Captain's Quarters."
        )
        msg = await channel.send(content, view=BoardShipView())
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(str(msg.id), encoding="utf-8")
        logger.info("discord bot: posted verify button in #verify-deckhand (msg %s)", msg.id)

    async def _require_vip(self, interaction: discord.Interaction) -> int | None:
        """Require VIP role + a verified Telegram link; returns telegram_user_id."""
        if not isinstance(interaction.user, discord.Member):
            return None
        if not _has_role(interaction.user, *AUTOMATION_ROLES):
            await interaction.followup.send(
                "Full Automation, Lifetime Quartermaster or Black Pearl VIP role required.", ephemeral=True
            )
            return None
        row = self.link_store.get_by_discord(str(interaction.user.id))
        if not row or not row.get("telegram_user_id"):
            await interaction.followup.send(
                "Link your Telegram first with `/link-telegram`, then run "
                "`/link <code>` in the Telegram bot.",
                ephemeral=True,
            )
            return None
        return int(row["telegram_user_id"])

    async def _wallet_for(self, telegram_user_id: int) -> Any | None:
        return self.wallet_store.by_telegram_user(telegram_user_id)

    # -- account linking ------------------------------------------------------
    @app_commands.command(name="link-telegram", description="Link your Telegram wallet")  # type: ignore[type-var]
    async def link_telegram(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        code = self.link_store.create_link(str(interaction.user.id))
        await interaction.followup.send(
            f"Your one-time link code is **`{code}`** (expires in 10 minutes).\n\n"
            "DM our Telegram bot: `/link {code}` to bind this Discord account to "
            "your Telegram wallet.",
            ephemeral=True,
        )

    # -- VIP wallet controls --------------------------------------------------
    @app_commands.command(name="wallet-status", description="Show your wallet sizing, pause state and regime")  # type: ignore[type-var]
    async def wallet_status(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        tg_id = await self._require_vip(interaction)
        if tg_id is None:
            return
        cfg = await self._wallet_for(tg_id)
        if cfg is None:
            await interaction.followup.send(
                "No wallet row is bound to your Telegram account yet — DM the "
                "Telegram bot any message to create it, then re-link.",
                ephemeral=True,
            )
            return
        from btc_edge.squid.kraken_mode import is_kraken_mode_enabled
        from btc_edge.squid.rough_seas import is_rough_seas_active

        embed = discord.Embed(
            title="🛡️ Wallet Status",
            color=discord.Color.green() if cfg.bot_enabled else discord.Color.red(),
        )
        embed.add_field(name="Account", value=cfg.account_key or "—", inline=True)
        embed.add_field(name="Auto-bot", value="🟢 ON" if cfg.bot_enabled else "🔴 PAUSED", inline=True)
        embed.add_field(name="Locked vault", value=f"{cfg.locked_reserve_pct * 100:.0f}%", inline=True)
        embed.add_field(name="Standard alloc", value=f"{cfg.standard_alloc_pct * 100:.0f}%", inline=True)
        embed.add_field(name="Base unit", value=f"{cfg.base_unit_pct * 100:.0f}%", inline=True)
        regime = "🌊 ROUGH SEAS" if is_rough_seas_active() else "calm"
        embed.add_field(name="Market regime", value=regime, inline=True)
        embed.add_field(name="Kraken mode", value="ON" if is_kraken_mode_enabled() else "OFF", inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="set-sizing", description="Set your base sizing % (1-100)")  # type: ignore[type-var]
    async def set_sizing(self, interaction: discord.Interaction, amount: int) -> None:
        await interaction.response.defer(ephemeral=True)
        tg_id = await self._require_vip(interaction)
        if tg_id is None:
            return
        if not (1 <= amount <= 100):
            await interaction.followup.send("Sizing must be between 1 and 100 percent.", ephemeral=True)
            return
        cfg = await self._wallet_for(tg_id)
        if cfg is None:
            await interaction.followup.send("No wallet bound — DM the Telegram bot first.", ephemeral=True)
            return
        frac = amount / 100.0
        frac = max(MIN_BASE_UNIT_PCT, min(MAX_BASE_UNIT_PCT, frac))
        self.wallet_store.update(cfg.account_key, base_unit_pct=frac)
        await interaction.followup.send(f"✅ Base sizing set to {amount}%.", ephemeral=True)
        await self._telemetry(f"{interaction.user} set sizing to {amount}% for {cfg.account_key}")


    @app_commands.command(name="pause-wallet", description="Pause your auto-trading wallet")  # type: ignore[type-var]
    async def pause_wallet(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        tg_id = await self._require_vip(interaction)
        if tg_id is None:
            return
        cfg = await self._wallet_for(tg_id)
        if cfg is None:
            await interaction.followup.send("No wallet bound — DM the Telegram bot first.", ephemeral=True)
            return
        self.wallet_store.set_bot_enabled(cfg.account_key, False)
        await interaction.followup.send("⏸️ Wallet paused.", ephemeral=True)
        await self._telemetry(f"{interaction.user} paused wallet {cfg.account_key}")

    @app_commands.command(name="resume-wallet", description="Resume your auto-trading wallet")  # type: ignore[type-var]
    async def resume_wallet(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        tg_id = await self._require_vip(interaction)
        if tg_id is None:
            return
        cfg = await self._wallet_for(tg_id)
        if cfg is None:
            await interaction.followup.send("No wallet bound — DM the Telegram bot first.", ephemeral=True)
            return
        self.wallet_store.set_bot_enabled(cfg.account_key, True)
        await interaction.followup.send("▶️ Wallet resumed.", ephemeral=True)
        await self._telemetry(f"{interaction.user} resumed wallet {cfg.account_key}")

    # -- admin ----------------------------------------------------------------
    @app_commands.command(name="create-invite", description="Create a permanent invite link (admin)")  # type: ignore[type-var]
    async def create_invite(self, interaction: discord.Interaction, label: str) -> None:
        await interaction.response.defer(ephemeral=True)
        if not isinstance(interaction.user, discord.Member) or not _has_role(
            interaction.user, ROLE_CAPTAIN, ROLE_QUARTERMASTER
        ):
            await interaction.followup.send("Admin only.", ephemeral=True)
            return
        guild = interaction.guild
        if guild is None:
            return
        welcome = discord.utils.get(guild.text_channels, name="welcome-aboard")
        if welcome is None:
            await interaction.followup.send("#welcome-aboard not found.", ephemeral=True)
            return
        invite = await welcome.create_invite(max_age=0, max_uses=0, reason=f"create-invite {label}")
        await interaction.followup.send(f"🔗 {label}: {invite.url}", ephemeral=True)
        await self._telemetry(f"invite created by {interaction.user}: {label} -> {invite.url}")

    async def _telemetry(self, message: str) -> None:
        from btc_edge.discord_publisher import WEBHOOK_ADMIN_TELEMETRY, get_publisher

        pub = get_publisher()
        pub.publish_embed(WEBHOOK_ADMIN_TELEMETRY, title="🤖 Bot Telemetry", description=str(message))

    async def on_member_join(self, member: discord.Member) -> None:
        from btc_edge.discord_publisher import WEBHOOK_ADMIN_TELEMETRY, get_publisher

        pub = get_publisher()
        pub.publish_embed(
            WEBHOOK_ADMIN_TELEMETRY,
            title="🚪 Member Joined",
            description=f"{member} joined.",
            fields=[{"name": "id", "value": str(member.id), "inline": True}],
        )


def _load_dotenv() -> None:
    """Load ``.env`` into ``os.environ`` (existing env vars win)."""
    from pathlib import Path

    env_path = Path(".env")
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            os.environ[k] = v          # .env wins: never let a stale placeholder shadow it


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    _load_dotenv()
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    guild_id = _env_int("DISCORD_GUILD_ID", 1579198784179536097)
    if not token:
        raise SystemExit("DISCORD_BOT_TOKEN not set")
    bot = BlackPearlBot(guild_id=guild_id)
    bot.run(token)


if __name__ == "__main__":
    main()

