from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from src.cogs.antinuke._helpers import dispatch_antinuke_log, execute_punishment, resolve_audit_perpetrator

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Antinuke.AntiServer")


class AntiServerCog(commands.Cog):
    """Anti-Server protection: Prevents unauthorized guild configuration and identity tampering."""

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self._recent_reverts: dict[int, float] = {}

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        """Detect and revert unauthorized server tampering."""
        if not self.bot.antinuke_mgr.is_module_enabled(after.id, "guild_update"):
            return

        if before.name == after.name and before.icon == after.icon and before.verification_level == after.verification_level:
            return

        if time.monotonic() - self._recent_reverts.get(after.id, 0.0) < 4.0:
            return

        perpetrator = await resolve_audit_perpetrator(
            after, discord.AuditLogAction.guild_update, max_age_seconds=10.0, use_cache=False
        )

        if not perpetrator:
            return

        if self.bot.antinuke_mgr.is_immune(after, perpetrator.id, "guild_update"):
            return

        changed_fields: list[str] = []
        # Revert server name if changed
        if before.name != after.name:
            try:
                self._recent_reverts[after.id] = time.monotonic()
                await after.edit(name=before.name, reason="Kyro Antinuke: Server Name Tamper Revert")
                changed_fields.append("Name Reverted")
            except (discord.Forbidden, discord.HTTPException) as edit_err:
                logger.debug(f"Server name tamper revert notice: {edit_err}")
                changed_fields.append("Name Changed (Revert Failed)")
        if before.icon != after.icon:
            changed_fields.append("Icon Modified")
        if before.verification_level != after.verification_level:
            try:
                self._recent_reverts[after.id] = time.monotonic()
                await after.edit(
                    verification_level=before.verification_level,
                    reason="Kyro Antinuke: Verification Level Tamper Revert",
                )
                changed_fields.append("Verification Level Reverted")
            except (discord.Forbidden, discord.HTTPException) as ver_err:
                logger.debug(f"Verification level revert notice: {ver_err}")
                changed_fields.append("Verification Level Modified")

        punish_res = await execute_punishment(
            self.bot, after, perpetrator, "Anti-Server", "Modified server configuration"
        )

        await dispatch_antinuke_log(
            self.bot,
            after,
            "Anti-Server",
            perpetrator,
            punish_res,
            ", ".join(changed_fields) if changed_fields else "Reverted Settings",
            extra=f"Server Name: `{before.name}`",
        )


async def setup(bot: KyroBot) -> None:
    """Load AntiServerCog."""
    await bot.add_cog(AntiServerCog(bot))
