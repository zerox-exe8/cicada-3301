from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from src.cogs.antinuke._helpers import (
    dispatch_antinuke_log,
    execute_punishment,
    resolve_audit_perpetrator,
    restore_vanity,
)

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Antinuke.AntiVanity")


class AntiVanityCog(commands.Cog):
    """Anti-Vanity protection: Defends server vanity URL from hijack and tampering."""

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self._recent_restores: dict[int, float] = {}

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        """Detect and restore hijacked Vanity URL."""
        if not self.bot.antinuke_mgr.is_module_enabled(after.id, "vanity"):
            return

        if not before.vanity_url_code or before.vanity_url_code == after.vanity_url_code:
            return

        if time.monotonic() - self._recent_restores.get(after.id, 0.0) < 4.0:
            return

        perpetrator = await resolve_audit_perpetrator(
            after, discord.AuditLogAction.guild_update, max_age_seconds=10.0, use_cache=False
        )

        if not perpetrator:
            return

        if self.bot.antinuke_mgr.is_immune(after, perpetrator.id, "vanity"):
            return

        # Restore vanity code
        self._recent_restores[after.id] = time.monotonic()
        restored = await restore_vanity(self.bot, after, before.vanity_url_code)

        # Punish attacker
        punish_res = await execute_punishment(
            self.bot,
            after,
            perpetrator,
            "Anti-Vanity",
            f"Changed vanity from {before.vanity_url_code} to {after.vanity_url_code}",
        )

        recovery_msg = f"Vanity Restored to '{before.vanity_url_code}'" if restored else "Vanity Revert Failed"

        await dispatch_antinuke_log(
            self.bot,
            after,
            "Anti-Vanity",
            perpetrator,
            punish_res,
            recovery_msg,
            extra=f"Original: `{before.vanity_url_code}` • Changed to: `{after.vanity_url_code}`",
        )


async def setup(bot: KyroBot) -> None:
    """Load AntiVanityCog."""
    await bot.add_cog(AntiVanityCog(bot))
