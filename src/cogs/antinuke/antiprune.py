from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from src.cogs.antinuke._helpers import dispatch_antinuke_log, execute_punishment, resolve_audit_perpetrator

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Antinuke.AntiPrune")


class AntiPruneCog(commands.Cog):
    """Anti-Prune protection: Intercepts server member prune raids."""

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self._recent_prunes: dict[tuple[int, int], float] = {}

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Intercept member prune raid."""
        guild = member.guild
        if not self.bot.antinuke_mgr.is_module_enabled(guild.id, "prune"):
            return

        perpetrator = await resolve_audit_perpetrator(
            guild, discord.AuditLogAction.member_prune, max_age_seconds=10.0, use_cache=False
        )

        if not perpetrator:
            return

        if self.bot.antinuke_mgr.is_immune(guild, perpetrator.id, "prune"):
            return

        now_mono = time.monotonic()
        prune_key = (guild.id, perpetrator.id)
        if now_mono - self._recent_prunes.get(prune_key, 0.0) < 15.0:
            return
        self._recent_prunes[prune_key] = now_mono
        if len(self._recent_prunes) > 500:
            self._recent_prunes = {
                k: ts for k, ts in self._recent_prunes.items() if now_mono - ts < 60.0
            }

        punish_res = await execute_punishment(
            self.bot, guild, perpetrator, "Anti-Prune", "Triggered unauthorized member prune"
        )

        await dispatch_antinuke_log(
            self.bot,
            guild,
            "Anti-Prune",
            perpetrator,
            punish_res,
            "Prune Stopped",
            extra="Unauthorized prune attack detected",
        )


async def setup(bot: KyroBot) -> None:
    """Load AntiPruneCog."""
    await bot.add_cog(AntiPruneCog(bot))
