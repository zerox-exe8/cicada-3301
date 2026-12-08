"""
Kyro Discord Bot - Hardened Wavelink 3 Player
Fixes bidirectional voice gateway handshake ordering, fast failure trapping,
and stale disconnect packet guarding for zero-hang voice connects.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import wavelink

logger = logging.getLogger("Kyro.Music.Player")


class KyroPlayer(wavelink.Player):
    """
    Hardened Wavelink 3 Player with Bidirectional Gateway Handshake Defense.

    Fixes three critical upstream flaws in Wavelink 3:
    1. Out-of-Order Handshake Stalls:
       Discord sends VOICE_STATE_UPDATE and VOICE_SERVER_UPDATE in non-deterministic order.
       Upstream Wavelink only calls `_dispatch_voice_update()` inside `on_voice_server_update`.
       If VOICE_SERVER_UPDATE arrives before VOICE_STATE_UPDATE, Wavelink drops the dispatch
       and hangs on `_connection_event.wait()` until timeout (20s).
       KyroPlayer intercepts `on_voice_state_update` to trigger the dispatch as soon as all
       credentials (sessionId, token, endpoint) are present.
    2. Fast Failure Trapping:
       Upstream Wavelink swallows Lavalink exceptions in `_dispatch_voice_update` and silently
       calls `self.disconnect()`, leaving `connect()` hanging until the timeout expires.
       KyroPlayer captures any transport error, stores it, and sets `_connection_event` so
       `connect()` raises the actual error immediately in <200ms instead of 20 seconds.
    3. Stale Disconnect Packet Guard:
       When reconnecting, Discord often emits a delayed `channel_id=None` packet from the
       prior session. Upstream Wavelink unconditionally destroys the player on `not channel_id`,
       killing the connection before the handshake completes. KyroPlayer drops stale null packets
       while connection is in flight.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._connect_error: Optional[Exception] = None
        self._dispatch_lock: asyncio.Lock = asyncio.Lock()

        # Pre-populate voice state from Discord guild member if already available
        guild = getattr(self, "guild", None)
        if not guild and hasattr(self, "channel") and self.channel:
            guild = getattr(self.channel, "guild", None)
        if guild and guild.me and guild.me.voice:
            sid = getattr(guild.me.voice, "session_id", None)
            if sid:
                self._voice_state["voice"]["session_id"] = sid
                ch = getattr(guild.me.voice, "channel", None) or getattr(self, "channel", None)
                if ch:
                    self._voice_state["channel_id"] = str(ch.id)

    async def on_voice_state_update(self, data: Any, /) -> None:
        channel_id = data.get("channel_id")
        # Guard: If channel_id is None and we are still connecting, do NOT let upstream destroy the player!
        if not channel_id and (not self._connected or not self._connection_event.is_set()):
            logger.debug(
                f"KyroPlayer guild {self.guild.id if self.guild else 'unknown'}: "
                "ignoring stale null channel_id during handshake."
            )
            return

        await super().on_voice_state_update(data)
        if not channel_id:
            return

        # Check if voice server credentials (token & endpoint) are already buffered
        v = self._voice_state.get("voice", {})
        if v.get("token") and v.get("endpoint") and v.get("session_id"):
            if not self._connected or not self._connection_event.is_set():
                await self._dispatch_voice_update()

    async def _dispatch_voice_update(self) -> None:
        async with self._dispatch_lock:
            if self._connected and self._connection_event.is_set():
                return
            assert self.guild is not None
            data = self._voice_state.get("voice", {})
            session_id = data.get("session_id")
            if not session_id and self.guild.me and self.guild.me.voice:
                session_id = getattr(self.guild.me.voice, "session_id", None)
                if session_id:
                    self._voice_state["voice"]["session_id"] = session_id

            token = data.get("token")
            endpoint = data.get("endpoint")
            channel_id = self._voice_state.get("channel_id") or (
                str(self.channel.id) if self.channel else None
            )

            if not session_id or not token or not endpoint:
                return

            request = {
                "voice": {
                    "sessionId": session_id,
                    "token": token,
                    "endpoint": endpoint,
                    "channelId": channel_id,
                }
            }

            try:
                await self.node._update_player(self.guild.id, data=request)
                self._connected = True
                self._connection_event.set()
            except Exception as exc:
                logger.error(
                    f"Guild {self.guild.id}: Lavalink _update_player failed ({type(exc).__name__}: {exc})"
                )
                self._connect_error = exc
                self._connection_event.set()

    async def connect(
        self,
        *,
        timeout: float = 4.0,
        reconnect: bool = True,
        self_deaf: bool = False,
        self_mute: bool = False,
    ) -> None:
        self._connect_error = None
        try:
            await super().connect(
                timeout=timeout,
                reconnect=reconnect,
                self_deaf=self_deaf,
                self_mute=self_mute,
            )
            if self._connect_error is not None:
                err = self._connect_error
                self._connect_error = None
                raise err
        except BaseException as exc:
            if self._guild:
                self.node._players.pop(self._guild.id, None)
            raise exc
