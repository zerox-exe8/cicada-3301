"""
Kyro Discord Bot - Lavalink Guild Audio Player
Streamlined, zero-lag, zero-stutter audio streaming powered by NexCloud Lavalink v4.
Offloads all heavy audio processing, buffering, and encoding from Render/PC to the Lavalink node.
Maintains full compatibility with Kyro Components V2 interactive cards and commands.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import TYPE_CHECKING, Any, List, Optional, Set

import aiohttp
import discord
import wavelink

from src.cogs.music._autoplay import NativeSmartAutoplay
from src.cogs.music._direct_voice import (
    DirectVoiceAdapter,
    connect_direct_voice,
    extract_direct_track,
    resolve_direct_stream_url,
)
from src.cogs.music._models import Track
from src.cogs.music._query_utils import pick_best_playable
from src.cogs.music._views import MusicControlView
from src.cogs.music._wavelink_player import KyroPlayer
from src.core.lavalink import (
    LAVALINK_OP_TIMEOUT,
    LAVALINK_PLAY_TIMEOUT,
    LAVALINK_RESOLVE_TIMEOUT,
    LAVALINK_VOICE_CONNECT_TIMEOUT,
    LavalinkUnavailable,
    close_pool_nodes,
    connect_lavalink_node,
    err_text,
    is_lavalink_404,
    is_session_expired_404,
    probe_node,
    report_node_failure,
)
from src.utils.containers import KyroContainer, edit_container_response, send_container_response
from src.utils.tasks import create_tracked_task

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Music.Player")


def shorten_artist(artist: str, max_len: int = 30) -> str:
    """Safely truncate artist string for embeds."""
    if not artist:
        return "Unknown"
    return artist if len(artist) <= max_len else artist[:max_len - 3] + "..."


class GuildPlayer:
    """
    High-Performance Lavalink Guild Player for Kyro Bot.
    Replaces local FFmpeg subprocesses with dedicated Lavalink node streaming.
    """

    def __init__(self, bot: KyroBot, guild: discord.Guild) -> None:
        self.bot = bot
        self.guild = guild
        self.voice_client: Optional[wavelink.Player] = None

        # Playback state
        self.queue: List[Track] = []
        self.current: Optional[Track] = None
        self.volume: float = 1.0  # Normalized (1.0 = 100%)
        self.loop_mode: str = "off"  # "off", "track", "queue"
        self.smart_autoplay: bool = False
        self.autoplay_history: Set[str] = set()
        self._autoplay_last_artist: str = ""
        self._autoplay_same_artist_count: int = 0
        self.is_247: bool = False
        self._is_paused: bool = False
        self._was_paused_for_empty_vc: bool = False

        # UI & Communication
        self.home_channel: Optional[discord.TextChannel | discord.Thread] = None
        self.controller_message: Optional[discord.Message] = None
        self._disconnect_announced: bool = False
        self._empty_vc_task: Optional[asyncio.Task] = None
        self._advance_lock: asyncio.Lock = asyncio.Lock()
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        self._queue_lock: asyncio.Lock = asyncio.Lock()
        self._last_advance_time: float = 0.0
        self._last_manual_advance: float = 0.0
        self._advance_gen: int = 0
        self._is_prefetching: bool = False
        # Set by the MusicAgent before a self-heal disconnect so the queue survives.
        self.preserve_queue_on_disconnect: bool = False
        # Monotonic deadline until which a VOICE_STATE_UPDATE(channel=None) is treated as
        # the delayed answer to a disconnect Kyro initiated itself (reconnect / stop /
        # self-heal) instead of an external disconnect that must end the session.
        self._disconnect_expected_until: float = 0.0
        # Guard flag indicating that a connect_voice operation is currently in flight
        self._is_connecting: bool = False
        # Guard flag indicating that track recovery is in flight
        self._is_recovering: bool = False
        self._last_play_error: Optional[str] = None
        # Playback position tracking for seamless same-second auto-heal resume
        self._playback_started_at: Optional[float] = None
        self._playback_offset_ms: int = 0
        self._self_healing_session: bool = False
        self._heal_session_lock: asyncio.Lock = asyncio.Lock()

    # ── State Properties ──

    def _active_vc(self) -> Any:
        """Return DirectVoiceAdapter when active for guild.voice_client, else raw guild.voice_client."""
        raw_vc = getattr(self.guild, "voice_client", None)
        if isinstance(self.voice_client, DirectVoiceAdapter) and raw_vc is self.voice_client._vc:
            return self.voice_client
        return raw_vc

    @property
    def is_connected(self) -> bool:
        """Check if connected to a valid Discord voice channel."""
        vc = self._active_vc()
        return vc is not None and bool(getattr(vc, "connected", False))

    @property
    def is_playing(self) -> bool:
        """Check if actively playing audio."""
        vc = self._active_vc()
        if not vc or not getattr(vc, "connected", False):
            return False
        if self.is_paused or getattr(vc, "paused", False):
            return False
        if not getattr(vc, "playing", False):
            return False
        return self.current is not None

    @property
    def is_paused(self) -> bool:
        """Check if playback is currently paused."""
        if getattr(self, "_is_paused", False):
            return True
        vc = self._active_vc()
        if vc and isinstance(vc, (wavelink.Player, DirectVoiceAdapter)):
            return bool(getattr(vc, "paused", False))
        return False

    # ── Thread-Safe Queue Operations ──

    async def add_track(self, track: Track) -> None:
        """Thread-safely append a single track to the queue."""
        async with self._queue_lock:
            self.queue.append(track)
        create_tracked_task(self._prefetch_next_track(), name="player_prefetch_single")
        self._schedule_persist()

    async def add_tracks(self, tracks: list[Track]) -> None:
        """Thread-safely append multiple tracks to the queue."""
        async with self._queue_lock:
            self.queue.extend(tracks)
        create_tracked_task(self._prefetch_next_track(), name="player_prefetch_batch")
        self._schedule_persist()

    async def pop_next_track(self) -> Optional[Track]:
        """Thread-safely pop the next track from the front of the queue."""
        async with self._queue_lock:
            if self.queue:
                return self.queue.pop(0)
            return None

    async def clear_queue(self) -> int:
        """Thread-safely clear all tracks from the queue and return count."""
        async with self._queue_lock:
            cnt = len(self.queue)
            self.queue.clear()
            return cnt

    async def remove_track_at(self, index: int) -> Optional[Track]:
        """Thread-safely remove a track at index (0-based) from queue."""
        async with self._queue_lock:
            if 0 <= index < len(self.queue):
                return self.queue.pop(index)
            return None

    async def shuffle_queue(self) -> int:
        """Thread-safely shuffle the upcoming queue."""
        async with self._queue_lock:
            random.shuffle(self.queue)
            return len(self.queue)

    # ── Voice Connection ──

    async def connect_voice(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        """Connect or move to the specified voice channel using Wavelink with race-condition locking."""
        async with self._connect_lock:
            self._is_connecting = True
            try:
                # Check if this guild has an active or in-flight Voice Meeting session
                meeting_cog = self.bot.get_cog("Meeting")
                if meeting_cog and (
                    self.guild.id in getattr(meeting_cog, "_sessions", {})
                    or self.guild.id in getattr(meeting_cog, "_connecting_guilds", set())
                ):
                    raise RuntimeError(
                        f"Cannot connect music player: Guild {self.guild.id} is currently running an active Voice Meeting."
                    )

                # 1. Pre-flight permission and capacity verification
                me = self.guild.me
                perms = channel.permissions_for(me)
                if not perms.connect:
                    raise RuntimeError(f"Kyro lacks 'Connect' permission to join {channel.name}.")
                if channel.user_limit and channel.user_limit > 0:
                    if len(channel.members) >= channel.user_limit and not perms.move_members:
                        raise RuntimeError(f"Voice channel {channel.name} is full ({len(channel.members)}/{channel.user_limit} members).")

                vc = self.guild.voice_client
                me_voice = self.guild.me.voice if self.guild.me else None
                bot_in_target_channel = bool(
                    me_voice is not None
                    and me_voice.channel is not None
                    and me_voice.channel.id == channel.id
                )

                # Case 1: Already fully connected to target channel (Wavelink or Direct DAVE Adapter)
                active_vc = self._active_vc()
                if active_vc and isinstance(active_vc, (wavelink.Player, DirectVoiceAdapter)) and active_vc.connected:
                    if active_vc.channel and active_vc.channel.id == channel.id:
                        self.voice_client = active_vc
                        return
                    if active_vc.channel and active_vc.channel.id != channel.id:
                        try:
                            await asyncio.wait_for(
                                active_vc.move_to(channel),
                                timeout=LAVALINK_OP_TIMEOUT,
                            )
                            self.voice_client = active_vc
                            return
                        except Exception as e:
                            logger.warning(
                                f"Guild {self.guild.id}: move_to {channel.name} failed: "
                                f"{type(e).__name__}: {e}"
                            )

                # Case 2: Bot is already physically in the target channel on Discord Gateway,
                # re-sync with Lavalink directly without disconnecting from Discord!
                if bot_in_target_channel and vc and isinstance(vc, wavelink.Player):
                    logger.info(
                        f"Guild {self.guild.id}: Bot already in #{channel.name}, syncing voice state with Lavalink..."
                    )
                    try:
                        if vc.node and hasattr(vc.node, "_players"):
                            vc.node._players[self.guild.id] = vc
                        if hasattr(vc, "_dispatch_voice_update"):
                            await vc._dispatch_voice_update()
                        if getattr(vc, "connected", False):
                            self.voice_client = vc
                            return
                    except Exception as sync_err:
                        logger.warning(f"Guild {self.guild.id}: In-place voice sync failed: {sync_err}")

                # If connected to an invalid, disconnected, or non-wavelink player, clean it up first
                if vc:
                    # Never disconnect an active Meeting VoiceRecvClient!
                    if meeting_cog and (
                        self.guild.id in getattr(meeting_cog, "_sessions", {})
                        or self.guild.id in getattr(meeting_cog, "_connecting_guilds", set())
                    ):
                        return

                    # Only perform gateway disconnect if the player is actively connected on Discord
                    if getattr(vc, "connected", False):
                        self._disconnect_expected_until = time.monotonic() + 4.0
                        try:
                            await asyncio.wait_for(
                                vc.disconnect(force=True),
                                timeout=1.5,
                            )
                        except (discord.ClientException, asyncio.TimeoutError, OSError) as e:
                            logger.debug(f"Disconnect cleanup notice: {e}")
                        await asyncio.sleep(0.15)
                    try:
                        vc.cleanup()
                    except Exception as e:
                        logger.debug(f"VC cleanup notice: {e}")
                    self.voice_client = None

                # Purge lingering voice client cache so next handshake starts clean
                try:
                    self.bot._connection._remove_voice_client(self.guild.id)
                except Exception as e:
                    logger.debug(f"Voice cache purge notice: {e}")

                # Force Discord Gateway to clear old session if registered in a channel
                if self.guild.me and self.guild.me.voice and self.guild.me.voice.channel:
                    try:
                        self._disconnect_expected_until = time.monotonic() + 4.0
                        await self.guild.change_voice_state(channel=None)
                        await asyncio.sleep(0.35)
                    except Exception as e:
                        logger.debug(f"Voice state reset notice: {e}")

                # Ensure Wavelink node is alive and connected before connecting player
                node = None
                try:
                    node = wavelink.Pool.get_node()
                except Exception as e:
                    logger.debug(f"Node retrieval notice: {e}")

                just_connected_node = False
                if not node or node.status != wavelink.NodeStatus.CONNECTED:
                    logger.info("Wavelink node disconnected or missing. Re-establishing connection...")
                    try:
                        await close_pool_nodes()
                        node = await connect_lavalink_node(self.bot)
                        just_connected_node = node is not None
                    except Exception as e:
                        logger.error(f"On-demand Lavalink node connect error: {err_text(e)}")

                # ── Node REST + Session health probe ──
                # Even when `node.status == CONNECTED`, a node restart or idle timeout
                # invalidates its `session_id` (`/v4/sessions/{id}/players` returns 404).
                # Skip when connect_lavalink_node() just verified the node seconds ago.
                if node is not None and not just_connected_node:
                    if not await self._probe_lavalink_node(node, timeout=2.0):
                        logger.warning(
                            f"Guild {self.guild.id}: Lavalink REST/session unhealthy, "
                            "re-establishing the node before connecting."
                        )
                        agent = getattr(self.bot, "_music_agent", None)
                        if agent is not None:
                            try:
                                await agent.heal_node(force=True)
                            except Exception as heal_err:
                                logger.error(f"Guild {self.guild.id}: Lavalink node heal failed: {heal_err}")
                        try:
                            node = wavelink.Pool.get_node()
                        except Exception:
                            node = None

                # If no external Lavalink/NodeLink node is reachable, switch seamlessly to
                # built-in discord.py + davey DAVE failsafe so playback continues uninterrupted.
                if node is None:
                    logger.warning(
                        f"Guild {self.guild.id}: All external Lavalink nodes unavailable; activating direct DAVE failsafe."
                    )
                    self.voice_client = await connect_direct_voice(
                        channel,
                        bot=self.bot,
                        guild_player=self,
                        timeout=LAVALINK_VOICE_CONNECT_TIMEOUT,
                    )
                    return

                # Connect as hardened KyroPlayer with fast retry on temporary Discord gateway blip
                last_error: Optional[BaseException] = None
                for attempt in range(2):
                    try:
                        self.voice_client = await channel.connect(
                            cls=KyroPlayer,
                            self_deaf=True,
                            timeout=LAVALINK_VOICE_CONNECT_TIMEOUT,
                        )
                        if self.voice_client:
                            self.voice_client.autoplay = wavelink.AutoPlayMode.disabled
                        last_error = None
                        break
                    except Exception as e:
                        last_error = e
                        logger.warning(
                            f"Guild {self.guild.id}: Voice connect attempt {attempt + 1}/2 failed "
                            f"({type(e).__name__}: {e}), refreshing voice state..."
                        )
                        stale_vc = self.guild.voice_client
                        if stale_vc:
                            self._disconnect_expected_until = time.monotonic() + 4.0
                            if getattr(stale_vc, "connected", False):
                                try:
                                    await asyncio.wait_for(
                                        stale_vc.disconnect(force=True),
                                        timeout=1.5,
                                    )
                                except (discord.ClientException, asyncio.TimeoutError, OSError) as e:
                                    logger.debug(f"Stale VC disconnect notice: {e}")
                            try:
                                stale_vc.cleanup()
                            except Exception as e:
                                logger.debug(f"Stale VC cleanup notice: {e}")
                        try:
                            self.bot._connection._remove_voice_client(self.guild.id)
                        except Exception as e:
                            logger.debug(f"Voice client removal notice: {e}")
                        self.voice_client = None

                        # Force Discord Gateway to clear old session if registered in a channel
                        if self.guild.me and self.guild.me.voice and self.guild.me.voice.channel:
                            try:
                                self._disconnect_expected_until = time.monotonic() + 4.0
                                await self.guild.change_voice_state(channel=None)
                                await asyncio.sleep(0.35)
                            except Exception as e:
                                logger.debug(f"Gateway voice clear notice: {e}")

                        # After first failure, heal node only if unresponsive and pause 0.2s before second attempt
                        if attempt == 0:
                            agent = getattr(self.bot, "_music_agent", None)
                            if agent is not None:
                                try:
                                    await agent.heal_node(force=False)
                                except Exception as heal_err:
                                    logger.error(f"Guild {self.guild.id}: Lavalink node heal failed: {heal_err}")
                            await asyncio.sleep(0.2)

                if last_error is not None:
                    logger.error(f"Guild {self.guild.id}: Wavelink connect error: {last_error}")
                    if hasattr(self.bot, "sentinel") and self.bot.sentinel:
                        from src.sentinel.models import IncidentSeverity, SubsystemType
                        self.bot.sentinel.record_incident(
                            SubsystemType.VOICE,
                            IncidentSeverity.WARNING,
                            "Voice Gateway Connect Failure",
                            f"Failed connecting to channel {channel.name} ({channel.id}): "
                            f"{type(last_error).__name__}: {last_error}",
                            action_taken="Attempting direct DAVE failsafe (queue preserved)",
                            resolved=True,
                            guild_id=self.guild.id,
                        )
                    # Failsafe: if Lavalink voice handshake keeps failing, fall back to native DAVE voice
                    try:
                        self.voice_client = await connect_direct_voice(
                            channel,
                            bot=self.bot,
                            guild_player=self,
                            timeout=LAVALINK_VOICE_CONNECT_TIMEOUT,
                        )
                        return
                    except Exception as direct_err:
                        logger.error(f"Guild {self.guild.id}: Direct DAVE failsafe also failed: {direct_err}")
                    raise last_error
            finally:
                self._is_connecting = False

    async def _probe_lavalink_node(self, node: Any, timeout: float = 4.0) -> bool:
        """
        Verify the Lavalink node REST API is actually responsive.

        The websocket can be alive while the REST API is slow or unreachable -
        and the Wavelink voice handshake only completes after a successful REST
        call, so a dead REST API silently turns into a voice connect timeout.
        """
        return await probe_node(node, timeout=timeout)

    # ── Playback Engine ──

    # ── Position & Self-Healing Helpers ──

    def current_position_ms(self) -> int:
        """Return approximate current track position in milliseconds for seamless resume."""
        vc = self.voice_client or getattr(self.guild, "voice_client", None)
        if vc is not None:
            raw_pos = getattr(vc, "position", None)
            if isinstance(raw_pos, (int, float)) and not isinstance(raw_pos, bool) and raw_pos > 0:
                return max(0, int(raw_pos))
        pos_ms = int(getattr(self, "_playback_offset_ms", 0) or 0)
        started_at = getattr(self, "_playback_started_at", None)
        if not getattr(self, "_is_paused", False) and started_at is not None:
            pos_ms += int(max(0.0, time.monotonic() - started_at) * 1000)
        return max(0, pos_ms)

    async def resync_active_session(
        self,
        *,
        reason: str = "Lavalink 404 recovery",
        session_expired: bool = False,
        target_channel: Optional[Any] = None,
    ) -> bool:
        """
        Silently rebuild this guild's Lavalink player/session after a 404 or socket drop,
        preserving queue, volume, paused state, and exact track position without user errors.
        """
        if getattr(self, "_self_healing_session", False):
            return False

        async with self._heal_session_lock:
            self._self_healing_session = True
            try:
                me_voice = getattr(getattr(self.guild, "me", None), "voice", None)
                channel = target_channel or (getattr(me_voice, "channel", None) if me_voice else None)
                if channel is None:
                    vc_existing = self.voice_client or getattr(self.guild, "voice_client", None)
                    channel = getattr(vc_existing, "channel", None) if vc_existing else None

                if channel is None:
                    logger.debug(f"Guild {self.guild.id}: Skipping 404 resync ({reason}); bot not in VC.")
                    return False

                resume_track = self.current
                resume_pos_ms = self.current_position_ms() if resume_track else 0
                was_paused = bool(self.is_paused)
                if resume_track and resume_track.duration > 0:
                    max_ms = max(0, (int(resume_track.duration) * 1000) - 2000)
                    resume_pos_ms = min(resume_pos_ms, max_ms)

                logger.warning(
                    f"Guild {self.guild.id}: Auto-healing Lavalink session ({reason}, "
                    f"session_expired={session_expired}, pos_ms={resume_pos_ms})..."
                )

                self.preserve_queue_on_disconnect = True
                if session_expired:
                    agent = getattr(self.bot, "_music_agent", None)
                    if agent is not None:
                        await agent.heal_node(force=True)

                await self.connect_voice(channel)
                if not self.voice_client or not self.voice_client.connected:
                    return False

                # Idle or 24/7 with no track playing: connection itself is now healed
                if not resume_track:
                    return True

                started = await self.play_track(
                    resume_track,
                    message_to_edit=self.controller_message,
                    notify_on_failure=False,
                    start_ms=resume_pos_ms,
                    paused=was_paused,
                )
                return started
            except Exception as heal_err:
                logger.warning(
                    f"Guild {self.guild.id}: Auto-heal session resync failed ({reason}): {err_text(heal_err)}"
                )
                return False
            finally:
                self._self_healing_session = False

    async def _dispatch_play_with_recovery(
        self,
        playable: Any,
        vol_int: int,
        *,
        start_ms: int = 0,
        paused: bool = False,
    ) -> None:
        """
        Dispatch ``voice_client.play`` with a strict timeout and automatic recovery
        when Lavalink returns HTTP 404 (Player Not Found or Session Expired).
        """
        try:
            # Bounded: this call talks to the Lavalink REST API (_update_player).
            # Without a bound it could block for the session's 300s default timeout
            # and freeze the command (and any lock it holds) for five minutes.
            await asyncio.wait_for(
                self.voice_client.play(
                    playable,
                    start=max(0, int(start_ms)),
                    volume=vol_int,
                    paused=paused,
                ),
                timeout=LAVALINK_PLAY_TIMEOUT,
            )
        except wavelink.LavalinkException as first_err:
            me_voice = getattr(getattr(self.guild, "me", None), "voice", None)
            target_ch = getattr(me_voice, "channel", None) if me_voice else None
            if not is_lavalink_404(first_err) or not target_ch:
                raise

            session_expired = is_session_expired_404(first_err)
            logger.warning(
                f"Guild {self.guild.id}: Lavalink 404 during _update_player "
                f"({err_text(first_err)}, session_expired={session_expired}); attempting auto-heal."
            )
            if session_expired:
                agent = getattr(self.bot, "_music_agent", None)
                if agent is not None:
                    await agent.heal_node(force=True)

            await self.connect_voice(target_ch)
            if not self.voice_client or not self.voice_client.connected:
                raise first_err
            await asyncio.wait_for(
                self.voice_client.play(
                    playable,
                    start=max(0, int(start_ms)),
                    volume=vol_int,
                    paused=paused,
                ),
                timeout=LAVALINK_PLAY_TIMEOUT,
            )

    async def play_track(
        self,
        track: Track,
        message_to_edit: Optional[discord.Message] = None,
        *,
        notify_on_failure: bool = True,
        start_ms: int = 0,
        paused: bool = False,
    ) -> bool:
        """Stream a track via the dedicated Lavalink node with 0% stutter."""
        self._last_play_error = None
        # 1. Verify voice connection or attempt fast recovery
        if not self.voice_client or not self.voice_client.connected:
            vc = self.guild.voice_client
            if vc and isinstance(vc, wavelink.Player) and vc.connected:
                self.voice_client = vc

        if not self.voice_client or not self.voice_client.connected:
            target_ch = getattr(self.guild.me.voice, "channel", None)
            if target_ch:
                try:
                    await self.connect_voice(target_ch)
                except Exception as conn_err:
                    logger.debug(f"Connect voice fallback notice: {conn_err}")

        if not self.voice_client or not self.voice_client.connected:
            self._last_play_error = "Voice client is not connected."
            logger.warning(f"Guild {self.guild.id}: Cannot play, voice client not connected.")
            if notify_on_failure and message_to_edit and isinstance(message_to_edit, discord.Message):
                err_c = KyroContainer(accent_color=None)
                err_c.add_text("**Voice Disconnected**\n> Kyro is not connected to a voice channel. Please join a voice channel and use `?play` to start.")
                try:
                    await edit_container_response(message_to_edit, err_c)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException) as edit_err:
                    logger.debug(f"Edit message error notice: {edit_err}")
            return False

        # 2. Direct DAVE Failsafe Mode vs Lavalink Playable Resolution
        is_direct_mode = isinstance(self.voice_client, DirectVoiceAdapter)
        if not is_direct_mode and not getattr(track, "_playable", None) and track.stream_url:
            from src.core.lavalink import is_node_rate_limited
            vc_node = getattr(self.voice_client, "node", None)
            if vc_node is not None and is_node_rate_limited(vc_node):
                target_ch = getattr(self.voice_client, "channel", None) or getattr(self.guild.me.voice, "channel", None)
                if target_ch is not None:
                    logger.warning(
                        f"Guild {self.guild.id}: Active Lavalink node is HTTP 429 rate-limited; "
                        "switching to Direct DAVE stream for instant playback."
                    )
                    self._disconnect_expected_until = time.monotonic() + 4.0
                    try:
                        await asyncio.wait_for(self.voice_client.disconnect(force=True), timeout=1.5)
                    except Exception as disc_err:
                        logger.debug(f"429 failover disconnect notice: {disc_err}")
                    try:
                        self.voice_client = await connect_direct_voice(
                            target_ch,
                            bot=self.bot,
                            guild_player=self,
                            timeout=LAVALINK_VOICE_CONNECT_TIMEOUT,
                        )
                        is_direct_mode = True
                    except Exception as dir_err:
                        logger.warning(f"Guild {self.guild.id}: Direct DAVE 429 failover failed: {dir_err}")

        if is_direct_mode:
            if not track.stream_url:
                await resolve_direct_stream_url(track)
            playable = track if track.stream_url else None
        else:
            playable = getattr(track, "_playable", None)
            if not playable:
                try:
                    playable = await self._resolve_playable(track)
                except Exception as e:
                    logger.error(f"Error resolving playable for '{track.title}': {e}")
                    playable = None

        if not playable:
            logger.warning(f"Guild {self.guild.id}: Lavalink could not resolve playable for '{track.title}'. Skipping to next track.")
            next_t = await self.pop_next_track()
            if next_t:
                return await self.play_track(
                    next_t,
                    message_to_edit=message_to_edit,
                    notify_on_failure=notify_on_failure,
                )
            self._last_play_error = "The audio source could not be loaded."
            self.current = None
            if notify_on_failure:
                if message_to_edit and isinstance(message_to_edit, discord.Message):
                    err_c = KyroContainer(accent_color=None)
                    err_c.add_text(f"**Failed to Stream Track:** `{track.title}`\n> The audio source could not be loaded. Please try another song.")
                    try:
                        await edit_container_response(message_to_edit, err_c)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as edit_err:
                        logger.debug(f"Edit stream error notice: {edit_err}")
                else:
                    await self.send_queue_ended_card()
            self.schedule_empty_vc_timer()
            return False

        self.current = track
        self.autoplay_history.add(track.title.lower())
        norm_artist = (track.author or "").split(",")[0].strip().lower()
        if norm_artist and norm_artist == self._autoplay_last_artist:
            self._autoplay_same_artist_count += 1
        else:
            self._autoplay_last_artist = norm_artist
            self._autoplay_same_artist_count = 1 if norm_artist else 0
        self._was_paused_for_empty_vc = False
        self._is_paused = bool(paused)
        self._playback_offset_ms = max(0, int(start_ms))
        self._playback_started_at = None if paused else time.monotonic()
        self.cancel_empty_vc_timer(auto_resume=False)

        # 3. Start playback on Lavalink node with volume
        vol_int = int(self.volume * 100)
        try:
            await self._dispatch_play_with_recovery(
                playable,
                vol_int,
                start_ms=start_ms,
                paused=paused,
            )
        except (
            asyncio.TimeoutError,
            TimeoutError,
            wavelink.WavelinkException,
            aiohttp.ClientError,
            LavalinkUnavailable,
            Exception,
        ) as play_err:
            err_msg = err_text(play_err)
            self._last_play_error = err_msg
            self.current = None
            self._is_paused = False
            self._playback_offset_ms = 0
            self._playback_started_at = None
            logger.error(f"Guild {self.guild.id}: voice_client.play error for '{track.title}': {err_msg}")
            if notify_on_failure:
                err_c = KyroContainer(accent_color=None)
                err_c.add_text(f"**Failed to Stream Track:** `{track.title}`\n> Playback dispatch error: `{err_msg}`")
                if message_to_edit and isinstance(message_to_edit, discord.Message):
                    try:
                        await edit_container_response(message_to_edit, err_c)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as edit_err:
                        logger.debug(f"Edit message play error notice: {edit_err}")
                elif self.home_channel:
                    try:
                        await send_container_response(self.home_channel, err_c)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as send_err:
                        logger.debug(f"Home channel play error notice: {send_err}")
            if not self.queue:
                self.schedule_empty_vc_timer()
            return False

        # 4. Send or edit sleek Now Playing card with buttons
        await self.send_now_playing_card(track, message_to_edit=message_to_edit)
        create_tracked_task(self._prefetch_next_track(), name="player_prefetch_playing")
        self._schedule_persist()
        return True

    def _schedule_persist(self) -> None:
        """Schedule non-blocking session persistence when PostgreSQL pool is active."""
        db = getattr(self.bot, "db", None)
        if db and getattr(db, "pool", None):
            create_tracked_task(self.persist_session(), name="player_persist_session")

    def to_session_snapshot(self) -> Optional[dict[str, Any]]:
        """Build a JSON-serializable snapshot of active playback and queue for restart recovery."""
        if not self.current and not self.queue:
            return None
        vc = self.voice_client or getattr(self.guild, "voice_client", None)
        me_voice = getattr(getattr(self.guild, "me", None), "voice", None)
        vc_ch = getattr(vc, "channel", None) or getattr(me_voice, "channel", None)
        home_id = getattr(self.home_channel, "id", None) if self.home_channel else None
        return {
            "guild_id": self.guild.id,
            "voice_channel_id": getattr(vc_ch, "id", None),
            "home_channel_id": home_id,
            "current": self.current.to_dict() if self.current else None,
            "queue": [t.to_dict() for t in self.queue[:100]],
            "position_ms": self.current_position_ms() if self.current else 0,
            "volume": float(self.volume),
            "loop_mode": self.loop_mode,
            "is_paused": bool(self.is_paused),
        }

    async def persist_session(self) -> None:
        """Save or clear this guild's music session snapshot in PostgreSQL."""
        db = getattr(self.bot, "db", None)
        if not db or not getattr(db, "pool", None):
            return
        try:
            snap = self.to_session_snapshot()
            if snap is None:
                await db.execute(
                    "DELETE FROM guild_music_sessions WHERE guild_id = $1;",
                    self.guild.id,
                )
                return

            await db.execute(
                """
                INSERT INTO guild_music_sessions (
                    guild_id, voice_channel_id, home_channel_id,
                    current_track_json, queue_json, position_ms,
                    volume, loop_mode, is_paused, updated_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, CURRENT_TIMESTAMP)
                ON CONFLICT (guild_id) DO UPDATE SET
                    voice_channel_id = EXCLUDED.voice_channel_id,
                    home_channel_id = EXCLUDED.home_channel_id,
                    current_track_json = EXCLUDED.current_track_json,
                    queue_json = EXCLUDED.queue_json,
                    position_ms = EXCLUDED.position_ms,
                    volume = EXCLUDED.volume,
                    loop_mode = EXCLUDED.loop_mode,
                    is_paused = EXCLUDED.is_paused,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                snap["guild_id"],
                snap["voice_channel_id"],
                snap["home_channel_id"],
                json.dumps(snap["current"]) if snap["current"] else None,
                json.dumps(snap["queue"]),
                int(snap["position_ms"]),
                float(snap["volume"]),
                str(snap["loop_mode"]),
                bool(snap["is_paused"]),
            )
        except Exception as e:
            logger.debug(f"Guild {self.guild.id}: session persist notice: {e}")

    # Domains that are NOT direct audio streams — Lavalink can't play their page URLs
    _NON_STREAM_DOMAINS = (
        "spotify.com",
        "open.spotify.com",
        "music.youtube.com",
        "youtube.com/watch",
        "youtu.be",
    )

    def _is_direct_stream_url(self, url: str) -> bool:
        """Return True only if url is a raw audio stream Lavalink can play via HTTP."""
        if not url or not url.startswith(("http://", "https://")):
            return False
        u_low = url.lower()
        if any(domain in u_low for domain in ("googlevideo.com", "saavncdn.com", "jiosaavn.com", "akamai")):
            return True
        if any(ext in u_low for ext in (".mp4", ".m4a", ".mp3", ".webm", ".opus", ".aac", "videoplayback")):
            return True
        return False

    async def _prefetch_next_track(self) -> None:
        """Background pre-resolver: resolves upcoming track's Playable before current track ends."""
        if getattr(self, "_is_prefetching", False):
            return
        self._is_prefetching = True
        try:
            target_track: Optional[Track] = None
            async with self._queue_lock:
                for t in self.queue[:2]:
                    if not getattr(t, "_playable", None):
                        target_track = t
                        break
            if target_track:
                p = await self._resolve_playable(target_track)
                if p:
                    target_track._playable = p
                    logger.debug(f"Pre-fetched playable for upcoming track '{target_track.title}'")
        except Exception as e:
            logger.debug(f"Background prefetch notice: {e}")
        finally:
            self._is_prefetching = False

    async def _resolve_playable(self, track: Track) -> Optional[wavelink.Playable]:
        """Resolve a Lavalink Playable for a track with a hard overall deadline.

        The inner cascade can try up to five strategies twice each, so without an
        overall budget a single unresolvable track could keep the caller waiting
        for well over a minute. The whole resolution is capped here instead.
        """
        try:
            return await asyncio.wait_for(
                self._resolve_playable_cascade(track),
                timeout=LAVALINK_RESOLVE_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning(
                f"Guild {self.guild.id}: playable resolution timed out after "
                f"{LAVALINK_RESOLVE_TIMEOUT:.0f}s for '{track.title}'."
            )
            return None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(
                f"Guild {self.guild.id}: playable resolution failed for '{track.title}': "
                f"{type(e).__name__}: {e}"
            )
            return None

    async def _resolve_playable_cascade(self, track: Track) -> Optional[wavelink.Playable]:
        """Resolve Lavalink Playable via attached playable, direct YouTube/Spotify URL, or resilient search cascade.

        Each search strategy is retried once on TimeoutError with a short backoff.
        Timeouts are set to 10s to survive transient Lavalink / YouTube 429 slowness.
        """
        # ── Priority 1: Attached Playable (already resolved) ──
        playable = getattr(track, "_playable", None)
        if playable:
            return playable

        # Prevent a second 20-25s search cascade when execute_play already exhausted Lavalink
        # (e.g., loadtracks(stream_url) timed out or hit HTTP 429).
        if getattr(track, "_search_exhausted", False):
            stream_url = track.stream_url or ""
            if stream_url.startswith(("http://", "https://")):
                try:
                    results = await asyncio.wait_for(wavelink.Playable.search(stream_url), timeout=3.0)
                    if results:
                        p = results[0] if isinstance(results, list) else results.tracks[0]
                        track._playable = p
                        return p
                except Exception as e:
                    logger.debug(f"Single-shot exhausted stream_url resolve notice: {e}")
            return None

        # ── Priority 1.5: Direct Stream URL Resolution (JioSaavn Akamai MP4/AAC / HTTP Stream) ──
        stream_url = track.stream_url or ""
        if stream_url.startswith(("http://", "https://")):
            try:
                results = await asyncio.wait_for(wavelink.Playable.search(stream_url), timeout=4.0)
                if results:
                    p = results[0] if isinstance(results, list) else results.tracks[0]
                    track._playable = p
                    return p
            except Exception as e:
                logger.debug(f"Direct stream_url resolution error for '{track.title}': {e}")

        # ── Priority 2: Direct URL Resolution (for YouTube/SoundCloud/Direct URLs) ──
        url = track.url or ""
        if url.startswith(("http://", "https://")) and not any(sp in url for sp in ("spotify.com", "spoti.fi")):
            try:
                results = await asyncio.wait_for(wavelink.Playable.search(url), timeout=5.0)
                if results:
                    p = results[0] if isinstance(results, list) else results.tracks[0]
                    track._playable = p
                    return p
            except Exception as e:
                logger.debug(f"Direct URL resolution error for '{url}': {e}")

            # If direct URL lookup failed on Lavalink and it is a YouTube URL, search exact video ID
            from src.cogs.music._extractor import YOUTUBE_URL_REGEX
            yt_m = YOUTUBE_URL_REGEX.search(url)
            if yt_m:
                video_id = yt_m.group(1)
                try:
                    results = await asyncio.wait_for(wavelink.Playable.search(f"ytsearch:{video_id}"), timeout=5.0)
                    if results:
                        candidates = results if isinstance(results, list) else results.tracks
                        for cand in candidates:
                            if getattr(cand, "identifier", None) == video_id or video_id in (cand.uri or ""):
                                track._playable = cand
                                return cand
                except Exception as e:
                    logger.debug(f"Video ID YouTube resolution error for '{url}': {e}")

        # ── Priority 3: High-Speed YouTube Music Search (~0.8s) ──
        from src.cogs.music._extractor import OFFICIAL_MUSIC_LABELS, clean_track_title
        clean_title = clean_track_title(track.title) if track.title else ""
        author_low = (track.author or "").strip().lower()
        is_generic_or_label = (
            not author_low
            or "spotify" in author_low
            or "unknown" in author_low
            or author_low in ("artist", "youtube", "soundcloud artist", "official artist")
            or any(lbl in author_low for lbl in OFFICIAL_MUSIC_LABELS)
        )
        raw_author = "" if is_generic_or_label else track.author

        # Clean title of video junk like (Official Video), [Music Video], etc. so YouTube Music matches the exact song
        import re
        pure_title = re.sub(r"\(.*?(?:official|video|audio|remix|lyrics|hd|4k|feat|ft).*?\)|\[.*?(?:official|video|audio|remix|lyrics|hd|4k|feat|ft).*?\]", "", clean_title, flags=re.IGNORECASE).strip()
        pure_title = pure_title or clean_title

        full_query = f"{pure_title} {raw_author}".strip() or track.query or track.title or ""

        def _pick_best(cands: list[Any], q_str: str, *, is_catalog: bool) -> Optional[Any]:
            return pick_best_playable(cands, q_str, is_music_catalog=is_catalog)

        search_target = pure_title or clean_title or full_query
        lavalink_offline = False

        # Try YouTube Music first (fastest primary catalog)
        if full_query:
            try:
                results = await asyncio.wait_for(
                    wavelink.Playable.search(full_query, source=wavelink.TrackSource.YouTubeMusic),
                    timeout=3.5,
                )
                if results:
                    cands = results if isinstance(results, list) else results.tracks
                    p = _pick_best(list(cands), full_query, is_catalog=True)
                    if p:
                        track._playable = p
                        return p
            except wavelink.InvalidNodeException:
                lavalink_offline = True
            except Exception as e:
                logger.debug(f"Resolve primary notice (YouTubeMusic) for '{full_query}': {e}")

        # Rate-limit-safe fast batches to avoid triggering HTTP 429 on public Lavalink nodes
        if not lavalink_offline and search_target:
            fallback_batches: list[list[tuple[str, Any, bool]]] = [
                [
                    (search_target, "dzsearch", True),
                ],
                [
                    (search_target, wavelink.TrackSource.YouTube, True),
                    (search_target, wavelink.TrackSource.SoundCloud, False),
                    (search_target, "spsearch", True),
                    (search_target, "amsearch", True),
                ],
            ]

            async def _try_catalog(q_str: str, src: Any, is_cat: bool) -> Optional[wavelink.Playable]:
                try:
                    res = await asyncio.wait_for(
                        wavelink.Playable.search(q_str, source=src),
                        timeout=3.0,
                    )
                    if res:
                        cands = res if isinstance(res, list) else res.tracks
                        return _pick_best(list(cands), q_str, is_catalog=is_cat)
                except wavelink.InvalidNodeException:
                    raise
                except Exception as e:
                    logger.debug(f"Resolve cascade notice ({src}) for '{q_str}': {e}")
                return None

            for batch in fallback_batches:
                if lavalink_offline:
                    break
                race_tasks = [
                    asyncio.create_task(_try_catalog(q_str, src, is_cat))
                    for q_str, src, is_cat in batch
                ]
                pending: set[asyncio.Task[Optional[wavelink.Playable]]] = set(race_tasks)
                try:
                    while pending:
                        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        winner_p: Optional[wavelink.Playable] = None
                        for t in done:
                            try:
                                cand_p = t.result()
                            except wavelink.InvalidNodeException:
                                lavalink_offline = True
                                continue
                            except Exception as race_err:
                                logger.debug(f"Resolve race notice: {race_err}")
                                continue
                            if cand_p is not None and winner_p is None:
                                winner_p = cand_p
                        if winner_p is not None:
                            track._playable = winner_p
                            return winner_p
                        if lavalink_offline:
                            break
                finally:
                    for p_task in pending:
                        p_task.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)

        # ── Final Direct Stream Fallback: JioSaavn Akamai CDN Stream ──
        try:
            from src.cogs.music._extractor import NativeExtractor
            saavn_target = pure_title or clean_title or full_query or track.title
            saavn_trk = await asyncio.wait_for(
                NativeExtractor._extract_jiosaavn(saavn_target, requester=track.requester, is_autoplay=track.is_autoplay),
                timeout=5.0,
            )
            if saavn_trk and saavn_trk.stream_url:
                results = await asyncio.wait_for(wavelink.Playable.search(saavn_trk.stream_url), timeout=5.0)
                if results:
                    p = results[0] if isinstance(results, list) else results.tracks[0]
                    track._playable = p
                    track.stream_url = saavn_trk.stream_url
                    if not track.thumbnail:
                        track.thumbnail = saavn_trk.thumbnail
                    return p
        except Exception as e:
            logger.debug(f"JioSaavn playable fallback notice for '{track.title}': {e}")

        logger.warning(f"All resolution strategies exhausted for '{track.title}'")
        return None


    # ── Controls ──

    @staticmethod
    async def _bounded_node_call(coro: Any, timeout: float = LAVALINK_OP_TIMEOUT) -> None:
        """
        Run a Lavalink REST call with a hard deadline.

        Wavelink's aiohttp session uses the library default timeout of 300s, so a
        single unreachable node can keep a background task alive for five minutes.
        """
        try:
            await asyncio.wait_for(coro, timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"Bounded Lavalink call failed: {type(e).__name__}: {e}")

    async def _run_control_with_404_heal(self, action: str, coro: Any) -> None:
        """
        Execute a Lavalink control REST call (pause, resume, volume) under a strict deadline.
        If Lavalink responds 404 (Player/Session lost), transparently resync the session
        and resume the active track at its current timestamp.
        """
        try:
            await asyncio.wait_for(coro, timeout=LAVALINK_OP_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if is_lavalink_404(e) or isinstance(e, wavelink.NodeException):
                logger.warning(
                    f"Guild {self.guild.id}: Control '{action}' hit Lavalink fault ({err_text(e)}); auto-healing..."
                )
                await self.resync_active_session(
                    reason=f"{action} fault",
                    session_expired=is_session_expired_404(e) or isinstance(e, wavelink.NodeException),
                )
            else:
                logger.debug(f"Bounded Lavalink '{action}' call failed: {type(e).__name__}: {e}")

    def pause(self) -> bool:
        """Pause playback."""
        if self.voice_client and self.current and not self.is_paused:
            self._playback_offset_ms = self.current_position_ms()
            self._playback_started_at = None
            self._is_paused = True
            try:
                self.voice_client._paused = True
            except (AttributeError, TypeError) as attr_err:
                logger.debug(f"Voice client internal paused attr notice: {attr_err}")
            create_tracked_task(
                self._run_control_with_404_heal("pause", self.voice_client.pause(True)),
                name="player_pause_node",
            )
            return True
        return False

    def resume(self) -> bool:
        """Resume playback."""
        if self.voice_client and (self.is_paused or getattr(self.voice_client, "paused", False)):
            self._is_paused = False
            self._playback_started_at = time.monotonic()
            try:
                self.voice_client._paused = False
            except (AttributeError, TypeError) as attr_err:
                logger.debug(f"Voice client internal paused attr notice: {attr_err}")
            create_tracked_task(
                self._run_control_with_404_heal("resume", self.voice_client.pause(False)),
                name="player_resume_node",
            )
            self._was_paused_for_empty_vc = False
            return True
        return False

    @staticmethod
    async def _safe_delete_message(msg: discord.Message) -> None:
        try:
            await msg.delete()
        except (discord.NotFound, discord.Forbidden):
            # Best-effort cleanup: message already deleted or missing Manage Messages permission
            pass
        except Exception as e:
            logger.debug(f"Failed to safe-delete message: {e}")

    async def skip(self) -> bool:
        """
        Skip the currently playing track.
        Directly pops the next queued track and plays it via Lavalink's native replacement.
        Returns True if the skip/advance completed cleanly, False on bounded fallback.
        """
        self._last_play_error = None
        if self.loop_mode == "track":
            self.loop_mode = "off"

        target = await self.pop_next_track()
        if target is not None:
            try:
                started = await self.play_track(target, notify_on_failure=False)
            except (
                asyncio.TimeoutError,
                TimeoutError,
                wavelink.WavelinkException,
                aiohttp.ClientError,
                LavalinkUnavailable,
                Exception,
            ) as skip_err:
                self._last_play_error = err_text(skip_err)
                logger.warning(
                    f"Guild {self.guild.id}: skip failed starting '{target.title}': {self._last_play_error}"
                )
                started = False

            if not started:
                self.current = None
                if self.voice_client:
                    try:
                        await asyncio.wait_for(
                            self.voice_client.skip(force=True),
                            timeout=LAVALINK_OP_TIMEOUT,
                        )
                    except Exception as stop_err:
                        logger.debug(f"Guild {self.guild.id}: fallback voice skip notice: {stop_err}")
                if not self.queue:
                    self.schedule_empty_vc_timer()
                return False
            return True

        self.current = None
        if self.voice_client:
            try:
                await asyncio.wait_for(
                    self.voice_client.skip(force=True),
                    timeout=LAVALINK_OP_TIMEOUT,
                )
            except Exception as e:
                logger.debug(f"Guild {self.guild.id}: voice skip notice: {e}")
        await self.send_queue_ended_card()
        self.schedule_empty_vc_timer()
        return True


    async def stop(self) -> None:
        """Stop playback and disconnect."""
        self.cancel_empty_vc_timer(auto_resume=False)
        async with self._queue_lock:
            self.queue.clear()
        self.current = None
        self.autoplay_history.clear()
        self._autoplay_last_artist = ""
        self._autoplay_same_artist_count = 0
        self._was_paused_for_empty_vc = False
        self._is_paused = False
        self._playback_offset_ms = 0
        self._playback_started_at = None

        if self.voice_client:
            # Mark this as a self-initiated disconnect so the matching
            # VOICE_STATE_UPDATE(channel=None) does not run the teardown twice.
            self._disconnect_expected_until = time.monotonic() + 5.0
            try:
                # Bounded: an unreachable node must not hang ?stop for minutes.
                await asyncio.wait_for(
                    self.voice_client.disconnect(force=True),
                    timeout=LAVALINK_OP_TIMEOUT,
                )
            except Exception as e:
                logger.warning(
                    f"Guild {self.guild.id}: voice disconnect failed: {type(e).__name__}: {e}"
                )
            try:
                self.voice_client.cleanup()
            except Exception as cl_err:
                logger.debug(f"Guild {self.guild.id}: voice cleanup notice: {cl_err}")
            self.voice_client = None

        # Clear reference without deleting card from chat
        self.controller_message = None
        self._schedule_persist()

    def set_volume(self, volume_percent: int) -> int:
        """Adjust volume (0 - 150%)."""
        clamped = max(0, min(150, volume_percent))
        self.volume = clamped / 100.0
        if self.voice_client:
            create_tracked_task(
                self._run_control_with_404_heal("volume", self.voice_client.set_volume(clamped)),
                name="player_set_volume",
            )
        return clamped

    def set_loop_mode(self, mode: Optional[str] = None) -> str:
        """
        Cycle loop mode or set specific mode ('off', 'track', 'queue').
        Accepts: 'off', 'track', 'queue', 'song', 'all', 'toggle', or None.
        """
        modes = ["off", "track", "queue"]
        m_str = (mode or "").strip().lower()

        if m_str in ("track", "song", "single", "1"):
            self.loop_mode = "track"
        elif m_str in ("queue", "all", "q"):
            self.loop_mode = "queue"
        elif m_str in ("off", "none", "disable", "stop", "0"):
            self.loop_mode = "off"
        else:
            cur_idx = modes.index(self.loop_mode) if self.loop_mode in modes else 0
            self.loop_mode = modes[(cur_idx + 1) % len(modes)]

        return self.loop_mode

    # ── Track End & Autoplay Transition ──

    async def on_track_end(
        self,
        reason: Optional[str] = None,
        *,
        manual: bool = False,
        expected_gen: Optional[int] = None,
        ended_track: Optional[Any] = None,
    ) -> None:
        """
        Invoked when Lavalink finishes playing a track.

        `manual=True` is used by explicit user actions (skip/jump) which must
        ALWAYS advance, while event driven advances are debounced so a duplicate
        `TrackEndEvent` cannot skip two tracks at once.
        """
        reason_str = str(reason).lower() if reason else "finished"
        if reason_str in ("replaced", "cleanup", "clean_up", "stopped"):
            return

        # Stale track check: if a specific ended track was passed, ensure it matches current track
        if ended_track and self.current:
            cur_p = getattr(self.current, "_playable", None)
            ended_id = getattr(ended_track, "identifier", None)
            cur_id = getattr(cur_p, "identifier", None) if cur_p else None
            if ended_id and cur_id and ended_id != cur_id:
                logger.debug(
                    f"Guild {self.guild.id}: Debouncing TrackEnd for stale track {ended_id} (current is {cur_id})"
                )
                return

        if getattr(self, "_is_recovering", False):
            logger.debug(f"Guild {self.guild.id}: Recovery in progress, debouncing TrackEnd event.")
            return

        if reason_str in ("loadfailed", "load_failed"):
            logger.warning(f"Guild {self.guild.id}: Lavalink reported track loadFailed.")
            curr = self.current
            if curr and not getattr(curr, "_load_failed_retried", False):
                curr._load_failed_retried = True
                self._is_recovering = True
                try:
                    from src.cogs.music._extractor import NativeExtractor
                    if curr.query and not curr.query.startswith(("http://", "https://")):
                        query_target = curr.query
                    else:
                        query_target = f"{curr.title} {curr.author}".strip()
                    if curr.url and any(yt in curr.url for yt in ("youtube.com/", "youtu.be/")) and (
                        "unknown" in query_target.lower() or not query_target
                    ):
                        try:
                            yt_t = await asyncio.wait_for(NativeExtractor._fetch_youtube_title(curr.url), timeout=3.0)
                            if yt_t:
                                query_target = yt_t
                        except Exception as yt_err:
                            logger.debug(f"YouTube title lookup notice: {yt_err}")

                    logger.info(f"Guild {self.guild.id}: Running multi-source unblocked recovery for '{curr.title}'...")

                    # Try unblocked non-YouTube catalogs directly first (no YouTube re-loop!)
                    # Try multi-source Lavalink recovery when connected to a Wavelink node
                    if not isinstance(self.voice_client, DirectVoiceAdapter):
                        for src_label, src_prefix in (
                            ("Deezer", "dzsearch"),
                            ("SoundCloud", wavelink.TrackSource.SoundCloud),
                            ("Spotify", "spsearch"),
                        ):
                            try:
                                alt_res = await asyncio.wait_for(
                                    wavelink.Playable.search(query_target, source=src_prefix),
                                    timeout=4.5,
                                )
                                if alt_res:
                                    alt_cands = alt_res if isinstance(alt_res, list) else alt_res.tracks
                                    top_alt = pick_best_playable(list(alt_cands), query_target, is_music_catalog=(src_label != "SoundCloud"))
                                    if top_alt and self.voice_client and getattr(self.voice_client, "connected", False):
                                        rec_trk = Track(
                                            title=getattr(top_alt, "title", None) or curr.title,
                                            author=getattr(top_alt, "author", None) or curr.author,
                                            url=getattr(top_alt, "uri", None) or curr.url,
                                            stream_url="",
                                            duration=int((getattr(top_alt, "length", 0) or 0) / 1000),
                                            thumbnail=getattr(top_alt, "artwork", None) or curr.thumbnail,
                                            requester=curr.requester,
                                            requester_id=curr.requester_id,
                                            is_autoplay=curr.is_autoplay,
                                            query=curr.query,
                                        )
                                        rec_trk._playable = top_alt
                                        rec_trk._load_failed_retried = True
                                        self.current = rec_trk
                                        await self.send_now_playing_card(rec_trk, message_to_edit=self.controller_message)
                                        await asyncio.wait_for(
                                            self.voice_client.play(top_alt, volume=int(self.volume * 100), paused=False),
                                            timeout=LAVALINK_PLAY_TIMEOUT,
                                        )
                                        logger.info(f"Guild {self.guild.id}: Recovered '{curr.title}' via {src_label}.")
                                        return
                            except wavelink.InvalidNodeException:
                                break
                            except Exception as alt_err:
                                logger.debug(f"Guild {self.guild.id}: {src_label} recovery notice: {alt_err}")

                        # Fallback to direct JioSaavn Akamai CDN stream on Lavalink
                        fallback_trk = await asyncio.wait_for(
                            NativeExtractor._extract_jiosaavn(query_target, requester=curr.requester, is_autoplay=curr.is_autoplay),
                            timeout=4.5,
                        )
                        if fallback_trk and fallback_trk.stream_url and self.voice_client and getattr(self.voice_client, "connected", False):
                            try:
                                saavn_res = await asyncio.wait_for(wavelink.Playable.search(fallback_trk.stream_url), timeout=4.5)
                                p = (saavn_res[0] if isinstance(saavn_res, list) else saavn_res.tracks[0]) if saavn_res else None
                            except Exception:
                                p = None
                            if p:
                                fallback_trk._playable = p
                                fallback_trk._load_failed_retried = True
                                fallback_trk.requester_id = curr.requester_id
                                self.current = fallback_trk
                                await self.send_now_playing_card(fallback_trk, message_to_edit=self.controller_message)
                                await asyncio.wait_for(
                                    self.voice_client.play(p, volume=int(self.volume * 100), paused=False),
                                    timeout=LAVALINK_PLAY_TIMEOUT,
                                )
                                logger.info(f"Guild {self.guild.id}: Recovered '{curr.title}' via JioSaavn stream.")
                                return

                    # Final failsafe: cool down faulty node and try native direct stream extraction if on VC
                    if self.voice_client and getattr(self.voice_client, "node", None):
                        report_node_failure(self.voice_client.node, cooldown_seconds=45.0)
                    direct_trk = await extract_direct_track(query_target, requester=curr.requester)
                    if direct_trk and direct_trk.stream_url and self.guild.me and self.guild.me.voice and self.guild.me.voice.channel:
                        target_ch = self.guild.me.voice.channel
                        if isinstance(self.voice_client, wavelink.Player):
                            self._disconnect_expected_until = time.monotonic() + 4.0
                            try:
                                await asyncio.wait_for(self.voice_client.disconnect(force=True), timeout=1.5)
                            except Exception as disc_err:
                                logger.debug(f"Disconnect before direct DAVE switch notice: {disc_err}")
                            self.voice_client = await connect_direct_voice(
                                target_ch,
                                bot=self.bot,
                                guild_player=self,
                                timeout=LAVALINK_VOICE_CONNECT_TIMEOUT,
                            )
                        if isinstance(self.voice_client, DirectVoiceAdapter):
                            direct_trk._load_failed_retried = True
                            direct_trk.requester_id = curr.requester_id
                            self.current = direct_trk
                            await self.send_now_playing_card(direct_trk, message_to_edit=self.controller_message)
                            await self.voice_client.play(direct_trk, volume=int(self.volume * 100), paused=False)
                            logger.info(f"Guild {self.guild.id}: Recovered '{curr.title}' via native DAVE direct failsafe.")
                            return
                except Exception as rec_err:
                    logger.debug(f"Guild {self.guild.id}: Stream recovery notice: {rec_err}")
                finally:
                    self._is_recovering = False

            next_track = await self.pop_next_track()
            if next_track:
                await self.play_track(next_track)
            else:
                self.current = None
                await self.send_queue_ended_card()
                self.schedule_empty_vc_timer()
            return

        async with self._advance_lock:
            now = time.time()

            if manual:
                # A TrackEnd event already advanced the queue for this skip.
                if expected_gen is not None and self._advance_gen != expected_gen:
                    logger.debug(
                        f"Guild {self.guild.id}: skip advance skipped, "
                        "queue was already advanced by a TrackEnd event."
                    )
                    return
            else:
                # Debounce duplicate TrackEnd events (Lavalink emits one per skip).
                if now - self._last_advance_time < 0.8:
                    logger.debug(f"Guild {self.guild.id}: Duplicate on_track_end call debounced")
                    return
                # A locally advanced skip may still be followed by the node's own
                # TrackEnd event — ignore it within a short window to avoid double-skip.
                # Window reduced to 1.5s (was 2.0s) so rapid legitimate user skips
                # are not incorrectly blocked.
                if self._last_manual_advance and (now - self._last_manual_advance) < 1.5:
                    logger.debug(
                        f"Guild {self.guild.id}: Redundant TrackEnd event after a manually "
                        "advanced skip ignored (within 1.5s window)"
                    )
                    self._last_advance_time = now
                    return

            self._last_advance_time = now
            self._advance_gen += 1
            if manual:
                self._last_manual_advance = now

            # ── Critical section: only in-memory state decisions ──
            # The lock must NOT be held while a track is resolved or dispatched:
            # both talk to the Lavalink node and can take many seconds. Holding it
            # here meant one slow advance blocked every later ?skip / ?jump /
            # track-end for the whole duration.
            if self.loop_mode == "track" and self.current:
                target: Optional[Track] = self.current
            else:
                if self.loop_mode == "queue" and self.current:
                    await self.add_track(self.current)
                target = await self.pop_next_track()

        # ── Slow work happens OUTSIDE the advance lock ──
        if target is not None:
            await self.play_track(target)
            return

        if self.smart_autoplay and self.current:
            # Smart Autoplay AI recommendation
            try:
                rec = await NativeSmartAutoplay.get_next_recommendation(
                    self.current,
                    self.autoplay_history,
                    self.bot.db,
                    consecutive_same_artist=self._autoplay_same_artist_count,
                )
                if rec:
                    rec.requester = "⚡ Smart Autoplay"
                    await self.play_track(rec)
                else:
                    self.current = None
                    await self.send_queue_ended_card()
                    self.schedule_empty_vc_timer()
            except Exception as e:
                logger.error(f"Guild {self.guild.id}: Smart autoplay error: {e}", exc_info=True)
                self.current = None
                await self.send_queue_ended_card()
                self.schedule_empty_vc_timer()
        else:
            self.current = None
            await self.send_queue_ended_card()
            self.schedule_empty_vc_timer()

    # ── Components V2 Controller Card ──

    def build_now_playing_container(self, track: Track) -> KyroContainer:
        """Construct the Components V2 Now Playing card matching custom layout."""
        e_reg = getattr(self.bot, "custom_emojis", None)
        heart_e = ""
        if e_reg:
            heart_e = (
                e_reg.get("heart_dot", "")
                or e_reg.get("icons_heart", "")
                or e_reg.get("heart", "")
            )

        container = KyroContainer(accent_color=None)

        # 1. Title: Now Playing (ZERO emoji on title)
        container.add_text("## Now Playing")

        # 2. 1 Divider line directly beneath Now Playing
        container.add_separator(divider=True)

        # 3. Song, Artist, and Duration with heart emoji in front (NO normal/unicode emojis, no source)
        safe_title = track.title.replace("[", "(").replace("]", ")")
        song_display = f"[{safe_title}]({track.url})" if track.url else safe_title
        artist_display = track.author or "Unknown Artist"
        duration_display = track.formatted_duration or "00:00"

        dot_prefix = f"> {heart_e} " if heart_e else "> "

        body_lines = [
            f"{dot_prefix}**Song:** {song_display}",
            f"{dot_prefix}**Artist:** `{artist_display}`",
            f"{dot_prefix}**Duration:** `{duration_display}`",
        ]

        container.add_section(content="\n".join(body_lines))

        # Resolve thumbnail (fallback to YouTube thumbnail if missing)
        thumb = track.thumbnail
        if not thumb and track.url and ("youtube.com" in track.url or "youtu.be" in track.url):
            import re
            m = re.search(r"(?:v=|\/|youtu\.be\/)([0-9A-Za-z_-]{11})", track.url)
            if m:
                thumb = f"https://i.ytimg.com/vi/{m.group(1)}/hqdefault.jpg"
                track.thumbnail = thumb

        if thumb:
            container.add_thumbnail(thumb)

        # 4. Divider line before footer
        container.add_separator(divider=True)

        # 5. Footer: Requested by ONLY
        container.add_text(f"-# Requested by: {track.requester}")

        # 6. Divider line after footer before action row buttons
        container.add_separator(divider=True)
        return container

    async def send_now_playing_card(self, track: Track, message_to_edit: Optional[discord.Message] = None) -> None:
        """Post or edit the interactive Now Playing card in home channel."""
        if not self.home_channel:
            return

        container = self.build_now_playing_container(track)
        view = MusicControlView(self.bot, player=self, track_url=track.url)

        # 1. If message_to_edit is provided, edit it directly (e.g. replacing 'Searching...' card)
        if message_to_edit and isinstance(message_to_edit, discord.Message):
            try:
                await edit_container_response(message_to_edit, container, view=view, content=None)
                self.controller_message = message_to_edit
                return
            except Exception as edit_err:
                logger.debug(f"Failed to edit message into controller: {edit_err}")

        # 2. Clean up any existing controller card to prevent duplicate cards in chat (in background)
        if self.controller_message and isinstance(self.controller_message, discord.Message):
            old_msg = self.controller_message
            self.controller_message = None
            create_tracked_task(self._safe_delete_message(old_msg), name="player_safe_delete_controller")

        # 3. Post a fresh Now Playing card
        try:
            msg = await send_container_response(
                self.home_channel, container, view=view, content=None
            )
            if isinstance(msg, discord.Message):
                self.controller_message = msg
        except Exception as e:
            logger.debug(f"Failed to send now playing card: {e}")

    async def update_controller_message(self, force: bool = False) -> None:
        """Refresh active controller card."""
        if not self.controller_message or not self.current:
            return

        container = self.build_now_playing_container(self.current)
        view = MusicControlView(self.bot, player=self, track_url=self.current.url)
        try:
            await edit_container_response(self.controller_message, container, view=view, content=None)
        except Exception as e:
            logger.debug(f"Failed to edit controller message: {e}")

    async def send_queue_ended_card(self) -> None:
        """Post or edit the Queue Ended card in home channel."""
        # Safety guard: Never send queue ended card if audio is actively playing, queue is not empty, or recovery is in flight!
        if getattr(self, "_is_recovering", False):
            return
        vc = self.guild.voice_client
        if vc and getattr(vc, "connected", False) and getattr(vc, "playing", False):
            return
        if self.current is not None or self.queue:
            return
        if not self.home_channel:
            return

        e_reg = getattr(self.bot, "custom_emojis", None)
        dot = e_reg.get("heart_dot", "") if hasattr(e_reg, "get") else ""
        bullet = f"{dot} " if dot else "> "

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=(
                f"# **Queue Concluded**\n"
                f"{bullet}All queued songs have finished playing.\n"
                f"> Add more tracks using `?play <song>` or enable autoplay with `?autoplay on`!"
            )
        )
        container.add_separator(divider=True)
        container.add_text("-# Disconnecting in 3 minutes if no new songs are added.")
        container.add_separator(divider=True)

        if self.controller_message and isinstance(self.controller_message, discord.Message):
            try:
                await edit_container_response(
                    self.controller_message,
                    container,
                    view=None,
                    content=None,
                )
                self.controller_message = None
                return
            except Exception as edit_err:
                logger.debug(f"Failed to edit controller message to queue-ended card: {edit_err}")

        try:
            await send_container_response(
                self.home_channel,
                container,
                content=None,
            )
        except Exception as send_err:
            logger.debug(f"Failed to send queue-ended card to home channel: {send_err}")

    # ── Inactivity Timers ──

    def cancel_empty_vc_timer(self, auto_resume: bool = False) -> None:
        """Cancel idle disconnect timer and optionally auto-resume playback paused for empty VC."""
        if self._empty_vc_task and not self._empty_vc_task.done():
            self._empty_vc_task.cancel()
            self._empty_vc_task = None
        if auto_resume and getattr(self, "_was_paused_for_empty_vc", False):
            self.resume()
            self._was_paused_for_empty_vc = False

    def schedule_empty_vc_timer(self) -> None:
        """Schedule disconnect after 3 minutes of idle queue."""
        if getattr(self, "is_247", False):
            return
        self.cancel_empty_vc_timer()
        self._empty_vc_task = asyncio.create_task(self._empty_vc_timeout(180))

    async def _empty_vc_timeout(self, seconds: int) -> None:
        try:
            await asyncio.sleep(seconds)
            if getattr(self, "is_247", False):
                return
            if not self.is_playing and not self.queue:
                logger.info(f"Guild {self.guild.id}: Idle timeout reached, disconnecting silently.")
                await self.stop()
        except asyncio.CancelledError:
            logger.debug("Idle timeout task cancelled normally.")
