from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Optional

import aiohttp
import wavelink
from discord.ext import commands

from src.cogs.music._commands.controls import check_voice_channel
from src.core.lavalink import LavalinkUnavailable, err_text
from src.utils.containers import KyroContainer, send_container_response

if TYPE_CHECKING:
    from src.cogs.music.music import Music

logger = logging.getLogger("Kyro.Music.Skip")


async def execute_skip(cog: Music, ctx: commands.Context) -> None:
    allowed, err = check_voice_channel(ctx)
    if not allowed:
        container = KyroContainer(accent_color=None)
        container.add_text(f"**{err}**")
        await send_container_response(ctx, container, ephemeral=True)
        return

    player = cog.controller.get_player(ctx.guild.id)
    if not player or not player.is_connected or not player.current:
        container = KyroContainer(accent_color=None)
        container.add_text("**Nothing is currently playing to skip.**")
        await send_container_response(ctx, container, ephemeral=True)
        return

    e_reg = getattr(cog.bot, "custom_emojis", None)
    skip_e = e_reg.get("skip", "") if e_reg else ""
    prefix = f"{skip_e} " if skip_e else ""

    old_title = player.current.title
    skip_err: Optional[str] = None
    try:
        skipped_ok = await player.skip()
    except (
        asyncio.TimeoutError,
        TimeoutError,
        wavelink.WavelinkException,
        aiohttp.ClientError,
        LavalinkUnavailable,
        Exception,
    ) as exc:
        skipped_ok = False
        skip_err = err_text(exc)
        logger.warning(f"Guild {ctx.guild.id}: skip failed during playback transition: {skip_err}")

    if skipped_ok is False:
        detail = skip_err or getattr(player, "_last_play_error", None) or "Lavalink player update timed out."
        err_container = KyroContainer(accent_color=None)
        err_container.add_text(
            f"{prefix}**Skipped:** `{old_title}` *(audio node warning)*\n"
            f"> Could not start the next track (`{detail}`). Please try again in a moment."
        )
        await send_container_response(ctx, err_container, ephemeral=bool(getattr(ctx, "interaction", None)))
        return

    container = KyroContainer(accent_color=None)
    container.add_text(f"{prefix}**Skipped:** `{old_title}`")
    await send_container_response(ctx, container)
