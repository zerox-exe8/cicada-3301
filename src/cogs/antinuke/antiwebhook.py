from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from src.cogs.antinuke._helpers import dispatch_antinuke_log, execute_punishment

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Antinuke.AntiWebhook")


class AntiWebhookCog(commands.Cog):
    """Anti-Webhook protection: Instant rogue webhook killer."""

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self._processed_entry_ids: dict[int, float] = {}

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.abc.GuildChannel) -> None:
        """Instant rogue webhook killer."""
        guild = channel.guild
        if not self.bot.antinuke_mgr.is_module_enabled(guild.id, "webhook_create"):
            return

        await asyncio.sleep(0.3)
        now_mono = time.monotonic()
        if len(self._processed_entry_ids) > 500:
            self._processed_entry_ids = {
                eid: ts for eid, ts in self._processed_entry_ids.items() if now_mono - ts < 60.0
            }

        try:
            now = discord.utils.utcnow()
            async for entry in guild.audit_logs(action=discord.AuditLogAction.webhook_create, limit=6):
                if (now - entry.created_at).total_seconds() > 10.0:
                    continue
                if entry.id in self._processed_entry_ids:
                    continue
                self._processed_entry_ids[entry.id] = now_mono

                perpetrator = entry.user
                if not perpetrator:
                    continue

                if self.bot.antinuke_mgr.is_immune(guild, perpetrator.id, "webhook_create"):
                    continue

                # Kill the webhook immediately
                target_webhook = entry.target
                killed = False
                if target_webhook and isinstance(target_webhook, discord.Webhook):
                    try:
                        await target_webhook.delete(reason="Kyro Antinuke: Instant Webhook Killer")
                        killed = True
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as del_err:
                        logger.debug(f"Target webhook delete notice: {del_err}")
                else:
                    try:
                        whs = await channel.webhooks()
                        for wh in whs:
                            if wh.user and wh.user.id == perpetrator.id:
                                await wh.delete(reason="Kyro Antinuke: Instant Webhook Killer")
                                killed = True
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as del_err:
                        logger.debug(f"Channel webhooks sweep notice: {del_err}")

                # Punish attacker
                punish_res = await execute_punishment(
                    self.bot, guild, perpetrator, "Anti-Webhook", f"Created rogue webhook in #{channel.name}"
                )

                mitigation = "Webhook Deleted" if killed else "Webhook Delete Failed"

                await dispatch_antinuke_log(
                    self.bot,
                    guild,
                    "Anti-Webhook",
                    perpetrator,
                    punish_res,
                    mitigation,
                    extra=f"Channel: `#{channel.name}` `「{channel.id}」`",
                )
                break
        except Exception as e:
            logger.debug(f"Notice handling webhook update: {e}")


async def setup(bot: KyroBot) -> None:
    """Load AntiWebhookCog."""
    await bot.add_cog(AntiWebhookCog(bot))
