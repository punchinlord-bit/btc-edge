"""Tier-role gating for the Discord VIP wallet-automation commands."""

from types import SimpleNamespace

import pytest

discord_bot = pytest.importorskip("btc_edge.discord_bot")


def _member(*role_names: str) -> SimpleNamespace:
    return SimpleNamespace(roles=[SimpleNamespace(name=n) for n in role_names])


@pytest.mark.parametrize(
    "role",
    [discord_bot.ROLE_FULL_AUTOMATION, discord_bot.ROLE_LIFETIME_QM, discord_bot.ROLE_VIP],
)
def test_automation_tiers_unlock_wallet_commands(role: str) -> None:
    assert discord_bot._has_role(_member("@everyone", role), *discord_bot.AUTOMATION_ROLES)


@pytest.mark.parametrize(
    "roles",
    [
        (discord_bot.ROLE_SIGNALS_CREW,),
        (discord_bot.ROLE_DECKHAND,),
        ("\U0001f988 Black Pearl Crew",),
        (),
    ],
)
def test_signals_and_free_roles_do_not_unlock_wallet_commands(roles: tuple[str, ...]) -> None:
    assert not discord_bot._has_role(_member("@everyone", *roles), *discord_bot.AUTOMATION_ROLES)


def test_tier_role_names_match_site_branding() -> None:
    assert discord_bot.ROLE_SIGNALS_CREW == "⚓ Signals Crew"
    assert discord_bot.ROLE_FULL_AUTOMATION == "⚔️ Full Automation"
    assert discord_bot.ROLE_LIFETIME_QM == "\U0001f451 Lifetime Quartermaster"
