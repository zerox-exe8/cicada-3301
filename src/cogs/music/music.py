from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from src.cogs.music._agent import MusicAgent
from src.cogs.music._analytics import MusicAnalytics
from src.cogs.music._commands.autoplay import execute_autoplay
from src.cogs.music._commands.controls import (
    execute_clear,
    execute_jump,
    execute_loop,
    execute_remove,
    execute_shuffle,
    execute_stay,
    execute_volume,
)
from src.cogs.music._commands.nowplaying import execute_nowplaying
from src.cogs.music._commands.pause import execute_pause, execute_resume
from src.cogs.music._commands.play import execute_play
from src.cogs.music._commands.playlist import handle_like, handle_playlist, handle_unlike
from src.cogs.music._commands.queue import execute_queue
from src.cogs.music._commands.skip import execute_skip
from src.cogs.music._commands.stop import execute_stop
from src.cogs.music._controller import MusicController
from src.cogs.music._views import MusicControlView
from src.core.context import CustomContext
from src.utils.containers import KyroContainer, send_container_response
from src.utils.tasks import create_tracked_task

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Music")


class Music(commands.Cog):
    """High-Performance Native Discord Audio & Studio Music Engine."""
    category: str = "Music"

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        # Preserve active controller and players across hot-reloads
        if hasattr(bot, "_music_controller") and bot._music_controller:
            self.controller = bot._music_controller
        else:
            self.controller = MusicController(bot)
            bot._music_controller = self.controller

        self.analytics = MusicAnalytics(bot)
        self.agent = MusicAgent(bot, self)
        bot._music_agent = self.agent
        # Per-node sliding timestamps of recent track failures for auto-rotation
        self._node_error_strikes: dict[str, list[float]] = {}
        # Register persistent view for button interactions
        self.bot.add_view(MusicControlView(bot, None))

    async def cog_check(self, ctx: commands.Context) -> bool:
        """Enforce guild-only execution for all music commands."""
        if not ctx.guild:
            raise commands.NoPrivateMessage("Music commands cannot be used in private messages or DMs.")
        return True

    async def _connect_lavalink(self) -> None:
        """Wait for bot login and connect to Lavalink node."""
        while not self.bot.is_ready():
            await asyncio.sleep(1)
        from src.core.lavalink import connect_lavalink_node
        try:
            node = await connect_lavalink_node(self.bot)
            if node:
                logger.info(f"Connected to Lavalink Node at {node.uri} (status={node.status})")
                create_tracked_task(self._restore_music_sessions(), name="music_restore_sessions")
            else:
                logger.warning("Lavalink connection skipped: music streaming is inactive.")
        except Exception as e:
            logger.warning(f"Failed to connect to Lavalink node: {e}")

    async def persist_all_sessions(self) -> None:
        """Persist all active guild playback queues before graceful bot shutdown."""
        if not self.controller or not getattr(self.controller, "players", None):
            return
        tasks_list = [
            player.persist_session()
            for player in list(self.controller.players.values())
            if hasattr(player, "persist_session")
        ]
        if tasks_list:
            await asyncio.gather(*tasks_list, return_exceptions=True)

    async def _restore_music_sessions(self) -> None:
        """Restore recently interrupted music queues after a bot restart when listeners are still present."""
        while not self.bot.is_ready():
            await asyncio.sleep(1)

        db = getattr(self.bot, "db", None)
        if not db or not getattr(db, "pool", None):
            return

        try:
            rows = await db.fetch_all(
                """
                SELECT guild_id, voice_channel_id, home_channel_id,
                       current_track_json, queue_json, position_ms,
                       volume, loop_mode, is_paused
                FROM guild_music_sessions
                WHERE updated_at >= NOW() - INTERVAL '20 minutes';
                """
            )
            await db.execute(
                "DELETE FROM guild_music_sessions WHERE updated_at < NOW() - INTERVAL '20 minutes';"
            )
        except Exception as e:
            logger.debug(f"Music session restore query notice: {e}")
            return

        if not rows:
            return

        from src.cogs.music._models import Track
        restored = 0
        for row in rows:
            guild_id = int(row["guild_id"])
            try:
                guild = self.bot.get_guild(guild_id)
                vc_id = row["voice_channel_id"]
                if not guild or not vc_id:
                    await db.execute("DELETE FROM guild_music_sessions WHERE guild_id = $1;", guild_id)
                    continue

                vc_ch = guild.get_channel(int(vc_id))
                if not vc_ch:
                    await db.execute("DELETE FROM guild_music_sessions WHERE guild_id = $1;", guild_id)
                    continue

                human_listeners = [m for m in getattr(vc_ch, "members", []) if not m.bot]
                is_247 = guild_id in getattr(self.controller, "_247_cache", set())
                if not human_listeners and not is_247:
                    await db.execute("DELETE FROM guild_music_sessions WHERE guild_id = $1;", guild_id)
                    continue

                player = self.controller.get_or_create_player(guild)
                if player.is_playing or player.current or player.queue:
                    continue

                home_id = row["home_channel_id"]
                if home_id:
                    player.home_channel = guild.get_channel(int(home_id))
                player.volume = float(row["volume"] or 1.0)
                player.loop_mode = str(row["loop_mode"] or "off")

                raw_q = json.loads(row["queue_json"] or "[]")
                restored_queue = [Track.from_dict(item) for item in raw_q if isinstance(item, dict)]
                if restored_queue:
                    await player.add_tracks(restored_queue)

                raw_curr = row["current_track_json"]
                if raw_curr:
                    curr_data = json.loads(raw_curr)
                    if isinstance(curr_data, dict):
                        curr_track = Track.from_dict(curr_data)
                        await player.connect_voice(vc_ch)
                        pos_ms = max(0, int(row["position_ms"] or 0))
                        await player.play_track(
                            curr_track,
                            notify_on_failure=False,
                            start_ms=pos_ms,
                            paused=bool(row["is_paused"]),
                        )
                        restored += 1
            except Exception as row_err:
                logger.debug(f"Guild {guild_id}: session restore skipped: {row_err}")

        if restored:
            logger.info(f"Music: Restored {restored} active playback session(s) after restart.")

    async def _load_247_cache(self) -> None:
        """Load persistent 24/7 guild state from database."""
        while not self.bot.is_ready():
            await asyncio.sleep(1)
        if hasattr(self.bot, "db") and self.bot.db:
            try:
                rows = await self.bot.db.fetch_all("SELECT guild_id FROM guild_music_247 WHERE is_247 = TRUE;")
                self.controller._247_cache = {int(r["guild_id"]) for r in rows}
                logger.info(f"Loaded {len(self.controller._247_cache)} 24/7 music guild(s) into memory.")
            except Exception as e:
                logger.debug(f"Notice loading 24/7 music state: {e}")

    async def cog_load(self) -> None:
        """Schedule Lavalink connection upon bot readiness if not already connected."""
        import wavelink
        has_nodes = False
        try:
            # `Pool.nodes` is the public accessor. The internal mapping is name
            # mangled (`_Pool__nodes`), so the previous `Pool._nodes` check never
            # matched and a duplicate node was created on every cog load.
            for node in wavelink.Pool.nodes.values():
                if node.status == wavelink.NodeStatus.CONNECTED:
                    has_nodes = True
                    break
        except Exception as node_err:
            logger.debug(f"Check existing nodes notice: {node_err}")

        if not has_nodes:
            create_tracked_task(self._connect_lavalink(), name="music_connect_lavalink")
        create_tracked_task(self._load_247_cache(), name="music_load_247_cache")

    async def cog_unload(self) -> None:
        """Close Lavalink node pool only on bot shutdown, preserving active streams during hot-reload."""
        if hasattr(self, "agent") and self.agent:
            self.agent.cog_unload()
        if getattr(self.bot, "_is_shutting_down", False):
            import wavelink
            try:
                await wavelink.Pool.close()
            except Exception as close_err:
                logger.debug(f"Pool close notice: {close_err}")

    @commands.Cog.listener()
    async def on_wavelink_track_start(self, payload: Any) -> None:
        """Invoked when Lavalink successfully begins streaming audio to Discord VC."""
        player_obj = getattr(payload, "player", None)
        title = None
        if player_obj and player_obj.guild:
            player = self.controller.get_player(player_obj.guild.id)
            if player and player.current:
                title = player.current.title
        if not title or title.lower() in ("unknown", "unknown title"):
            track = getattr(payload, "track", None)
            title = getattr(track, "title", "Unknown")
        logger.info(f"Lavalink started streaming: '{title}'")

    @commands.Cog.listener()
    async def on_wavelink_track_exception(self, payload: Any) -> None:
        """Invoked when Lavalink encounters an exception during audio playback."""
        track = getattr(payload, "track", None)
        title = getattr(track, "title", "Unknown")
        exception = getattr(payload, "exception", None)
        logger.error(f"Lavalink Track Exception for '{title}': {exception}")
        player_obj = getattr(payload, "player", None)
        guild_id = player_obj.guild.id if player_obj and player_obj.guild else None
        if hasattr(self.bot, "sentinel") and self.bot.sentinel:
            from src.sentinel.models import IncidentSeverity, SubsystemType
            self.bot.sentinel.record_incident(
                SubsystemType.MUSIC,
                IncidentSeverity.WARNING,
                "Lavalink Track Exception",
                f"Track '{title}': {exception}",
                action_taken="Lavalink emitted TrackEndEvent to advance or recover queue",
                resolved=True,
                guild_id=guild_id,
            )
        # Note: Do NOT call player.on_track_end here! Lavalink emits TrackEndEvent(reason='loadFailed')
        # immediately following TrackExceptionEvent, which handles recovery without race conditions.
        node = getattr(player_obj, "node", None) if player_obj else None
        node_uri = str(getattr(node, "uri", "") or "").rstrip("/")
        if node_uri and hasattr(self, "_node_error_strikes"):
            now = time.monotonic()
            strikes = [t for t in self._node_error_strikes.get(node_uri, []) if now - t < 45.0]
            strikes.append(now)
            self._node_error_strikes[node_uri] = strikes
            if len(strikes) >= 3:
                from src.core.lavalink import candidates, is_node_in_cooldown, report_node_failure
                if any(not is_node_in_cooldown(u) and u.rstrip("/") != node_uri for u, _ in candidates()):
                    self._node_error_strikes[node_uri] = []
                    report_node_failure(node_uri)
                    logger.warning(f"Lavalink node {node_uri} hit 3 stream exceptions in 45s; rotating node.")
                    if hasattr(self, "agent") and self.agent:
                        create_tracked_task(self.agent.heal_node(force=True), name="music_rotate_node")

    @commands.Cog.listener()
    async def on_wavelink_track_stuck(self, payload: Any) -> None:
        """Invoked when Lavalink player is stuck."""
        track = getattr(payload, "track", None)
        title = getattr(track, "title", "Unknown")
        logger.warning(f"Lavalink Track Stuck for '{title}'")
        player_obj = getattr(payload, "player", None)
        guild_id = player_obj.guild.id if player_obj and player_obj.guild else None
        if hasattr(self.bot, "sentinel") and self.bot.sentinel:
            from src.sentinel.models import IncidentSeverity, SubsystemType
            self.bot.sentinel.record_incident(
                SubsystemType.MUSIC,
                IncidentSeverity.WARNING,
                "Lavalink Track Stuck",
                f"Playback buffer stalled for '{title}'",
                action_taken="Force terminated stuck track to unblock queue",
                resolved=True,
                guild_id=guild_id,
            )
        # Note: Do NOT call player.on_track_end here; Lavalink emits TrackEndEvent to conclude stuck playback.

    @commands.Cog.listener()
    async def on_wavelink_node_ready(self, payload: Any) -> None:
        """Resync active players cleanly whenever Lavalink opens a fresh un-resumed session."""
        resumed = bool(getattr(payload, "resumed", False))
        session_id = getattr(payload, "session_id", "unknown")
        node = getattr(payload, "node", None)
        node_id = getattr(node, "identifier", "default")
        logger.info(f"Lavalink node ready ({node_id}, resumed={resumed}, session={session_id})")
        if not resumed and hasattr(self, "agent") and self.agent:
            create_tracked_task(
                self.agent.resync_players_after_node_reset(),
                name="music_resync_node_ready",
            )

    @commands.Cog.listener()
    async def on_wavelink_node_closed(self, node: Any, disconnected: Any) -> None:
        """Invoked when Lavalink node drops connection; ignore stale closed nodes."""
        node_id = getattr(node, "identifier", "default")
        logger.warning(f"Lavalink node closed: {node_id}")
        import wavelink
        try:
            active_node = wavelink.Pool.get_node()
            if active_node is not node and active_node.status == wavelink.NodeStatus.CONNECTED:
                logger.debug(f"Ignoring close event from stale node {node_id}; active node is healthy.")
                return
        except Exception as pool_err:
            logger.debug(f"Pool active node check notice: {pool_err}")
        if hasattr(self, "agent") and self.agent:
            create_tracked_task(self.agent.heal_node(force=False), name="music_heal_node")

    @commands.Cog.listener()
    async def on_wavelink_websocket_closed(self, payload: Any) -> None:
        """Recover transparently when Discord drops the voice websocket without kicking the bot."""
        player_obj = getattr(payload, "player", None)
        guild = getattr(player_obj, "guild", None) if player_obj else None
        if not guild:
            return

        code = int(getattr(payload, "code", 0) or 0)
        # Code 4014 = Bot was explicitly disconnected/kicked from the voice channel.
        if code == 4014:
            return

        player = self.controller.get_player(guild.id)
        if not player:
            return
        if getattr(player, "_is_connecting", False):
            return
        if time.monotonic() < getattr(player, "_disconnect_expected_until", 0.0):
            return

        me_voice = getattr(getattr(guild, "me", None), "voice", None)
        vc_ch = getattr(me_voice, "channel", None) if me_voice else None
        if vc_ch is None:
            return

        if player.current is not None or getattr(player, "is_247", False) or player.queue:
            # Close codes 4017 (Discord DAVE E2EE required), 4016, 4006 indicate the current
            # Lavalink node cannot sustain the encrypted voice session; rotate nodes instead of looping.
            dave_or_voice_fault = code in (4017, 4016, 4006)
            if dave_or_voice_fault:
                from src.core.lavalink import report_node_failure
                report_node_failure(getattr(player_obj, "node", None))
            logger.warning(
                f"Guild {guild.id}: Discord voice socket closed (code={code}) while still in #{vc_ch.name}; "
                f"scheduling auto-resync (rotate_node={dave_or_voice_fault})."
            )
            create_tracked_task(
                player.resync_active_session(
                    reason=f"Discord voice socket {code}",
                    session_expired=dave_or_voice_fault,
                    target_channel=vc_ch,
                ),
                name=f"music_ws_close_heal_{guild.id}",
            )

    @commands.Cog.listener()
    async def on_wavelink_track_end(self, payload: Any) -> None:
        """Handle track completion: loop modes, queue popping, and smart autoplay."""
        player_obj = getattr(payload, "player", None)
        if not player_obj or not player_obj.guild:
            return
        reason = getattr(payload, "reason", "finished")
        reason_str = str(reason).lower()
        if reason_str in ("replaced", "cleanup", "clean_up", "stopped"):
            return
        player = self.controller.get_player(player_obj.guild.id)
        if player and hasattr(player, "on_track_end"):
            ended_track = getattr(payload, "track", None)
            await player.on_track_end(reason=reason_str, ended_track=ended_track)

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Handle voice channel disconnects, empty VC timeouts, and 24/7 pause/resume."""
        # ignore state updates where channel did not change (mute/unmute/deafen/stream)
        if before.channel == after.channel:
            return

        # bot itself was disconnected from voice
        if member.id == self.bot.user.id and after.channel is None:
            # 1. Stale event protection: Check if bot is ACTUALLY still in a voice channel right now
            current_vc = member.guild.me.voice
            if current_vc and current_vc.channel is not None:
                logger.debug(
                    f"Guild {member.guild.id}: ignoring stale voice disconnect event "
                    f"(bot is actively in #{current_vc.channel.name})."
                )
                return

            player = self.controller.get_player(member.guild.id)
            if player:
                # 2. Connection attempt currently in flight: ignore any disconnect event from prior cleanup
                if getattr(player, "_is_connecting", False):
                    logger.debug(
                        f"Guild {member.guild.id}: ignoring disconnect event because connection is currently in flight."
                    )
                    return

                # 3. A null voice state is ALSO the delayed answer to a disconnect Kyro
                # initiated itself (reconnect / stop / self-heal). Discord can deliver
                # multiple null packets. Keep the window valid until monotonic timestamp
                # elapses WITHOUT resetting it to 0.0, so trailing duplicate packets are swallowed.
                if time.monotonic() < getattr(player, "_disconnect_expected_until", 0.0):
                    logger.debug(
                        f"Guild {member.guild.id}: ignoring self-initiated voice disconnect event."
                    )
                    return

                player.cancel_empty_vc_timer(auto_resume=False)
                # Only announce disconnect if not already announced by empty timer or user command
                if not getattr(player, "_disconnect_announced", False):
                    if player.home_channel and before.channel:
                        try:
                            container = KyroContainer(accent_color=None)
                            container.add_section(
                                content=(
                                    "**Voice Disconnected**\n"
                                    f"> Kyro has disconnected from {before.channel.mention}."
                                )
                            )
                            await send_container_response(player.home_channel, container)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as send_err:
                            logger.debug(f"Disconnect notice send notice: {send_err}")
                player._disconnect_announced = False
                player._was_paused_for_empty_vc = False
                # A self-heal disconnect (MusicAgent) must NOT wipe the playlist —
                # otherwise one transient error invalidates the whole music session.
                if getattr(player, "preserve_queue_on_disconnect", False):
                    player.preserve_queue_on_disconnect = False
                    player.current = None
                    logger.info(
                        f"Guild {member.guild.id}: Self-heal voice disconnect — "
                        f"queue preserved ({len(player.queue)} track(s))."
                    )
                else:
                    player.queue.clear()
                    player.current = None
                if player.voice_client:
                    try:
                        player.voice_client.cleanup()
                    except Exception as vc_err:
                        logger.debug(f"Voice client cleanup notice: {vc_err}")
                player.voice_client = None
            return

        # bot itself was moved INTO a voice channel (added by a user, no ?join used)
        if member.id == self.bot.user.id and after.channel is not None:
            guild = after.channel.guild

            # Meeting Safety: Never hijack voice or auto-connect music if a Meeting is active or connecting
            meeting_cog = self.bot.get_cog("Meeting")
            if meeting_cog and (
                guild.id in getattr(meeting_cog, "_sessions", {})
                or guild.id in getattr(meeting_cog, "_connecting_guilds", set())
            ):
                return

            player = self.controller.get_player(guild.id)
            # If Kyro is ALREADY connecting via connect_voice, DO NOT launch auto_connect!
            if player and (getattr(player, "_is_connecting", False) or player._connect_lock.locked()):
                logger.debug(
                    f"Guild {guild.id}: Bot joined {after.channel.name} via explicit connect_voice, skipping auto-connect."
                )
                return

            vc = guild.voice_client
            is_connected = False
            if vc is not None:
                if hasattr(vc, "is_connected"):
                    is_connected = vc.is_connected()
                else:
                    is_connected = getattr(vc, "connected", False)

            if not is_connected:
                # discord.py only opens a voice connection when connect() is called,
                # so a bot that gets dragged into a channel would otherwise sit there
                # silently forever. Establish the connection ourselves.
                create_tracked_task(self._auto_connect_voice(after.channel), name="music_auto_connect_voice")
            return

        # non-bot member joined or moved into bot's voice channel
        if after.channel and not member.bot:
            player = self.controller.get_player(after.channel.guild.id)
            if player and player.voice_client and player.voice_client.channel == after.channel:
                was_auto_paused = player._was_paused_for_empty_vc
                # Cancel pending empty VC disconnect timer and auto-resume if it was paused for empty VC
                player.cancel_empty_vc_timer(auto_resume=True)
                if was_auto_paused and not player.is_paused:
                    if player.home_channel:
                        try:
                            container = KyroContainer(accent_color=None)
                            container.add_section(
                                content=(
                                    "**Playback Resumed**\n"
                                    f"> Listener joined {after.channel.mention}. Resuming music playback."
                                )
                            )
                            await send_container_response(player.home_channel, container)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as send_err:
                            logger.debug(f"Playback resumed notice send notice: {send_err}")
                    await player.update_controller_message(force=True)

        # non-bot member left or moved out of bot's voice channel
        if before.channel and not member.bot:
            player = self.controller.get_player(before.channel.guild.id)
            if player and player.voice_client and player.voice_client.channel == before.channel:
                human_listeners = [m for m in before.channel.members if not m.bot]
                if len(human_listeners) == 0:
                    was_auto_paused = False
                    # Auto-pause playback if currently playing (never steal manual pause state)
                    if player.is_playing:
                        player.pause()
                        was_auto_paused = True
                        await player.update_controller_message(force=True)

                    # Check 24/7 mode
                    if getattr(player, "is_247", False):
                        player._was_paused_for_empty_vc = was_auto_paused
                        logger.info(f"Voice channel #{before.channel.name} empty, but 24/7 active. Paused and staying connected.")
                        return

                    # 24/7 is OFF: start 2-minute countdown timer silently (no spam in chat)
                    logger.info(f"Voice channel #{before.channel.name} empty. Starting 2-minute disconnect countdown.")
                    player.cancel_empty_vc_timer(auto_resume=False)
                    player._was_paused_for_empty_vc = was_auto_paused

                    player._empty_vc_task = asyncio.create_task(
                        self._empty_vc_timeout_worker(player, before.channel, timeout=120)
                    )

    async def _auto_connect_voice(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        """Connect to a voice channel the bot was added to without a ?join command."""
        guild = channel.guild

        # Meeting Safety: Do not connect music if a Meeting is active or in-flight
        meeting_cog = self.bot.get_cog("Meeting")
        if meeting_cog and (
            guild.id in getattr(meeting_cog, "_sessions", {})
            or guild.id in getattr(meeting_cog, "_connecting_guilds", set())
        ):
            logger.debug(f"Guild {guild.id}: Skipping auto_connect_voice because Meeting is active/connecting.")
            return

        try:
            player = self.controller.get_or_create_player(guild)
            if getattr(player, "_is_connecting", False) or player._connect_lock.locked():
                return
            if player.voice_client and getattr(player.voice_client, "connected", False):
                return
            player.cancel_empty_vc_timer(auto_resume=False)
            await player.connect_voice(channel)
            logger.info(
                f"Guild {guild.id}: Kyro joined {channel.name} (added by a user)."
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(
                f"Guild {guild.id}: auto-connect to {getattr(channel, 'name', '?')} failed: "
                f"{type(e).__name__}: {e}"
            )

    async def _empty_vc_timeout_worker(
        self, player: Any, channel: discord.VoiceChannel, timeout: int = 120
    ) -> None:
        """Disconnects player silently after specified inactivity timeout if channel remains empty."""
        try:
            await asyncio.sleep(timeout)
            if not player.voice_client or player.voice_client.channel != channel:
                return

            human_listeners = [m for m in channel.members if not m.bot]
            if len(human_listeners) > 0:
                return

            if getattr(player, "is_247", False):
                return

            logger.info(f"Empty VC timer expired for #{channel.name} in guild {player.guild.id}. Disconnecting silently.")
            player._disconnect_announced = True
            await player.stop()
        except asyncio.CancelledError:
            logger.debug("Empty VC timer cancelled normally.")
        except Exception as e:
            logger.error(f"Empty VC timeout worker error: {e}", exc_info=True)

    # ==========================================
    # Prefix & Slash Commands
    # ==========================================

    @staticmethod
    async def _defer_interaction(ctx: CustomContext) -> None:
        """Immediately acknowledge slash interactions to prevent Discord's 3-second 10062 timeout."""
        if ctx.interaction and not ctx.interaction.response.is_done():
            try:
                await ctx.interaction.response.defer()
            except (discord.NotFound, discord.HTTPException) as defer_err:
                logger.debug(f"Command defer notice: {defer_err}")

    async def _playlist_name_autocomplete(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Fast TTL-cached playlist name suggestions for /playlist slash command."""
        try:
            cache = getattr(self, "_pl_ac_cache", None)
            if cache is None:
                cache = {}
                self._pl_ac_cache = cache

            uid = interaction.user.id
            now = time.monotonic()
            cached = cache.get(uid)
            if cached and now - cached[0] < 60.0:
                names = cached[1]
            else:
                db = getattr(self.bot, "db", None)
                if not db or not getattr(db, "pool", None):
                    return []
                rows = await asyncio.wait_for(
                    db.fetch_all(
                        "SELECT playlist_name FROM user_playlists WHERE user_id = $1 ORDER BY created_at DESC LIMIT 25;",
                        uid,
                    ),
                    timeout=1.5,
                )
                names = [str(r["playlist_name"]) for r in rows if r.get("playlist_name")]
                if len(cache) >= 500:
                    cache.pop(next(iter(cache)), None)
                cache[uid] = (now, names)

            q_low = (current or "").strip().lower()
            matched = [n for n in names if not q_low or q_low in n.lower()]
            return [app_commands.Choice(name=n[:100], value=n[:100]) for n in matched[:25]]
        except Exception:
            return []

    @commands.hybrid_command(
        name="join",
        aliases=["connect", "j"],
        description="Connect Kyro to your current voice channel.",
    )
    async def join(self, ctx: CustomContext) -> None:
        """Connect to voice channel with smart moving support."""
        await self._defer_interaction(ctx)
        if not ctx.guild or not isinstance(ctx.author, discord.Member) or not ctx.author.voice or not ctx.author.voice.channel:
            container = KyroContainer(accent_color=None)
            container.add_text("**You must be in a voice channel to use this command.**")
            await send_container_response(ctx, container)
            return

        target_channel = ctx.author.voice.channel

        # Mutual exclusion: check if Voice Meeting Intelligence is actively recording
        meeting_cog = self.bot.get_cog("Meeting")
        if meeting_cog and (
            ctx.guild.id in getattr(meeting_cog, "_sessions", {})
            or ctx.guild.id in getattr(meeting_cog, "_connecting_guilds", set())
        ):
            container = KyroContainer(accent_color=None)
            container.add_section(
                content=(
                    "**Voice Session Conflict**\n"
                    "> An active Voice Meeting session is currently recording in this server.\n"
                    "> Please stop the meeting with `,meeting stop` before connecting music."
                )
            )
            await send_container_response(ctx, container)
            return

        player = self.controller.get_or_create_player(ctx.guild)
        player.home_channel = ctx.channel

        bot_vc = ctx.guild.me.voice.channel if ctx.guild.me.voice else None
        if bot_vc:
            if bot_vc.id == target_channel.id:
                container = KyroContainer(accent_color=None)
                container.add_text(f"**Already connected to** {target_channel.mention}.")
                await send_container_response(ctx, container)
                return

            current_listeners = [m for m in bot_vc.members if not m.bot]
            # Only block moving if actively playing AND has active human listeners
            if player.is_playing and len(current_listeners) > 0:
                container = KyroContainer(accent_color=None)
                container.add_section(
                    content=(
                        "**Voice Channel Conflict**\n"
                        f"> I am currently streaming music for {len(current_listeners)} listener(s) in {bot_vc.mention}.\n"
                        "> Please join that channel or stop playback first."
                    )
                )
                await send_container_response(ctx, container)
                return

        try:
            player.cancel_empty_vc_timer(auto_resume=False)
            await player.connect_voice(target_channel)
            container = KyroContainer(accent_color=None)
            container.add_section(
                content=(
                    "**Voice Channel Connected**\n"
                    f"> Connected to {target_channel.mention}. Ready to play music!"
                )
            )
            await send_container_response(ctx, container)
        except Exception as e:
            container = KyroContainer(accent_color=None)
            container.add_text(f"**Failed to connect to voice channel:** `{e}`")
            await send_container_response(ctx, container)

    @commands.hybrid_command(
        name="play",
        aliases=["p"],
        description="Play high-fidelity music tracks directly in your voice channel.",
    )
    @app_commands.describe(query="Song title, artist name, Spotify or YouTube URL")
    async def play(self, ctx: CustomContext, *, query: Optional[str] = None) -> None:
        """Play high-fidelity music tracks in your voice channel."""
        await self._defer_interaction(ctx)
        await execute_play(self, ctx, query)

    @commands.hybrid_command(
        name="autoplay",
        aliases=["ap"],
        description="Toggle Smart Autoplay to play continuous radio based on played songs.",
    )
    @app_commands.describe(state="Action: on, off, or toggle")
    @app_commands.choices(
        state=[
            app_commands.Choice(name="On", value="on"),
            app_commands.Choice(name="Off", value="off"),
            app_commands.Choice(name="Toggle", value="toggle"),
        ]
    )
    async def autoplay(self, ctx: CustomContext, state: Optional[str] = "") -> None:
        """Toggle Autoplay mode."""
        await execute_autoplay(self, ctx, state or "")

    @commands.hybrid_command(
        name="pause",
        description="Pause the currently playing music stream.",
    )
    async def pause(self, ctx: CustomContext) -> None:
        """Pause playback."""
        await execute_pause(self, ctx)

    @commands.hybrid_command(
        name="resume",
        aliases=["unpause"],
        description="Resume paused music stream.",
    )
    async def resume(self, ctx: CustomContext) -> None:
        """Resume playback."""
        await execute_resume(self, ctx)

    @commands.hybrid_command(
        name="skip",
        aliases=["s", "next"],
        description="Skip the current track to the next song in queue.",
    )
    async def skip(self, ctx: CustomContext) -> None:
        """Skip currently playing track."""
        await self._defer_interaction(ctx)
        await execute_skip(self, ctx)

    @commands.hybrid_command(
        name="stop",
        description="Stop playback, clear queue, and disconnect from voice.",
    )
    async def stop(self, ctx: CustomContext) -> None:
        """Stop music, clear queue and leave voice."""
        await self._defer_interaction(ctx)
        await execute_stop(self, ctx)

    @commands.hybrid_command(
        name="disconnect",
        aliases=["dc"],
        description="Disconnect Kyro from voice, clear queue, and stop music playback.",
    )
    async def disconnect(self, ctx: CustomContext) -> None:
        """Disconnect Kyro from voice, clear queue, and stop music playback."""
        await self._defer_interaction(ctx)
        await execute_stop(self, ctx)

    @commands.hybrid_command(
        name="queue",
        aliases=["q"],
        description="Display the upcoming server music playlist or clear it.",
    )
    @app_commands.describe(page="Queue page number (e.g. 1) or 'clear' to empty upcoming tracks")
    async def queue(self, ctx: CustomContext, page: Optional[str] = "1") -> None:
        """Show current song queue or clear it with 'queue clear'."""
        await execute_queue(self, ctx, page or "1")

    @commands.hybrid_command(
        name="nowplaying",
        aliases=["now", "playing"],
        description="Display the currently playing song with interactive controls.",
    )
    async def nowplaying(self, ctx: CustomContext) -> None:
        """Show currently playing song details."""
        await execute_nowplaying(self, ctx)

    @commands.hybrid_command(
        name="loop",
        description="Toggle loop mode between off, track, and entire queue.",
    )
    @app_commands.describe(mode="Loop mode: off, track, or queue")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="Off", value="off"),
            app_commands.Choice(name="Track", value="track"),
            app_commands.Choice(name="Queue", value="queue"),
        ]
    )
    async def loop(self, ctx: CustomContext, mode: Optional[str] = None) -> None:
        """Toggle loop mode."""
        await execute_loop(self, ctx, mode)

    @commands.hybrid_command(
        name="shuffle",
        description="Randomize the order of upcoming songs in queue.",
    )
    async def shuffle(self, ctx: CustomContext) -> None:
        """Shuffle queue."""
        await execute_shuffle(self, ctx)

    @commands.hybrid_command(
        name="clear",
        aliases=["clearqueue", "cq", "queueclear", "qc"],
        description="Clear all upcoming tracks from the queue.",
    )
    async def clear(self, ctx: CustomContext) -> None:
        """Clear queue."""
        await execute_clear(self, ctx)

    @commands.hybrid_command(
        name="volume",
        aliases=["vol"],
        description="Adjust playback volume (0 to 150 percent).",
    )
    @app_commands.describe(volume="Volume percentage from 0 to 150")
    async def volume(self, ctx: CustomContext, volume: int = 100) -> None:
        """Adjust playback volume."""
        await execute_volume(self, ctx, volume)

    @commands.hybrid_command(
        name="like",
        aliases=["fav", "favorite"],
        description="Save the currently playing song into your personal Favorites playlist.",
    )
    async def like(self, ctx: CustomContext) -> None:
        """Save current song to Favorites playlist."""
        await self._defer_interaction(ctx)
        await handle_like(ctx, self)

    @commands.hybrid_command(
        name="unlike",
        aliases=["unfav", "dislike"],
        description="Remove a song from your personal Favorites playlist by title or playing track.",
    )
    @app_commands.describe(query="Optional song title or track number to remove from Favorites")
    async def unlike(self, ctx: CustomContext, *, query: Optional[str] = None) -> None:
        """Remove a song from Favorites playlist."""
        await self._defer_interaction(ctx)
        await handle_unlike(ctx, self, query=query)

    @commands.hybrid_command(
        name="playlist",
        aliases=["pl"],
        description="Manage, play, view, and save custom song playlists.",
    )
    @app_commands.describe(
        action="Action: create, add, play, shuffle, view, removetrack, export, delete, list",
        name="Playlist name (or external playlist URL when playing)",
        query="Optional song title or URL (if adding/importing a song or playlist)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="List / Hub", value="list"),
            app_commands.Choice(name="Play", value="play"),
            app_commands.Choice(name="Shuffle Play", value="shuffle"),
            app_commands.Choice(name="Create", value="create"),
            app_commands.Choice(name="Add Song / Import URL", value="add"),
            app_commands.Choice(name="View Songs", value="view"),
            app_commands.Choice(name="Remove Track", value="removetrack"),
            app_commands.Choice(name="Export", value="export"),
            app_commands.Choice(name="Delete", value="delete"),
        ]
    )
    @app_commands.autocomplete(name=_playlist_name_autocomplete)
    async def playlist(
        self,
        ctx: CustomContext,
        action: Optional[str] = None,
        name: Optional[str] = None,
        *,
        query: Optional[str] = None,
    ) -> None:
        """Manage custom user playlists."""
        await self._defer_interaction(ctx)
        if hasattr(self, "_pl_ac_cache") and action in ("create", "delete", "add", "import"):
            self._pl_ac_cache.pop(ctx.author.id, None)
        await handle_playlist(ctx, self, action, name, query=query)

    @commands.hybrid_command(
        name="remove",
        description="Remove a specific track from the upcoming queue by its number.",
    )
    @app_commands.describe(index="Track number to remove from the queue")
    async def remove(self, ctx: CustomContext, index: int) -> None:
        """Remove a track from queue."""
        await execute_remove(self, ctx, index)

    @commands.hybrid_command(
        name="jump",
        aliases=["skipto"],
        description="Skip directly to a specific track number in the queue.",
    )
    @app_commands.describe(index="Track number to skip directly to")
    async def jump(self, ctx: CustomContext, index: int) -> None:
        """Skip directly to a track in queue."""
        await self._defer_interaction(ctx)
        await execute_jump(self, ctx, index)

    @commands.hybrid_command(
        name="247",
        aliases=["stay"],
        description="Toggle 24/7 mode to keep Kyro connected in voice even when empty.",
    )
    @commands.has_permissions(manage_guild=True)
    async def stay_247(self, ctx: CustomContext) -> None:
        """Toggle 24/7 voice stay mode."""
        await self._defer_interaction(ctx)
        await execute_stay(self, ctx)

    # ── Universal Music Cog Error Shield ──

    async def cog_command_error(self, ctx: CustomContext, error: Exception) -> None:
        """Universal shield for all prefix & hybrid music commands across all servers."""
        orig_err = getattr(error, "original", error)
        # Skip standard checks/cooldowns so global error handler formats them normally
        if isinstance(orig_err, (commands.CommandOnCooldown, commands.MissingPermissions, commands.MissingRequiredArgument, commands.CheckFailure)):
            raise error
        # User input errors are NOT subsystem faults — let the global handler
        # render the proper usage message instead of a maintenance card.
        if isinstance(orig_err, commands.UserInputError):
            raise error

        handled = False
        if hasattr(self, "agent") and self.agent:
            handled = await self.agent.handle_command_error(ctx, orig_err)
        if handled:
            try:
                setattr(ctx, "_handled_by_cog", True)
                setattr(orig_err, "_handled_by_cog", True)
            except (AttributeError, TypeError) as mark_err:
                logger.debug(f"Could not mark handled command context: {mark_err}")
            return
        raise error

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """Universal shield for all slash music commands across all servers."""
        orig_err = getattr(error, "original", error)
        if isinstance(orig_err, (app_commands.CommandOnCooldown, app_commands.MissingPermissions, app_commands.CheckFailure)):
            raise error
        # Bad/missing parameter input is not a subsystem fault.
        if isinstance(orig_err, (app_commands.TransformerError, app_commands.MissingRole, app_commands.MissingAnyRole)):
            raise error

        handled = False
        if hasattr(self, "agent") and self.agent:
            handled = await self.agent.handle_command_error(interaction, orig_err)
        if handled:
            try:
                setattr(interaction, "_handled_by_cog", True)
                setattr(orig_err, "_handled_by_cog", True)
            except (AttributeError, TypeError) as mark_err:
                logger.debug(f"Could not mark handled interaction: {mark_err}")
            return
        raise error


async def setup(bot: KyroBot) -> None:
    """Load the Music Cog into KyroBot."""
    await bot.add_cog(Music(bot))
