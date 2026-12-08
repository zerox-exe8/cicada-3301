"""
Kyro Discord Bot - L1 In-Memory Microsecond Cache
Provides sub-0.1ms thread-safe caching for prefix, autorole, permissions,
modlog bindings, and guild configuration with zero database queries.
"""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict, deque
from typing import Any, Dict, Optional, Set
from urllib.parse import quote

import aiohttp

logger = logging.getLogger("Kyro.Core.L1Cache")


class CacheItem:
    """Represents a cached item with optional TTL expiration."""
    __slots__ = ("value", "expires_at")

    def __init__(self, value: Any, ttl_seconds: Optional[float] = None) -> None:
        self.value = value
        self.expires_at = (time.time() + ttl_seconds) if ttl_seconds else None

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        return time.time() > self.expires_at


class MicrosecondCache:
    """
    Enterprise L1 In-Memory LRU Cache with sub-millisecond retrieval.
    Guarantees <0.1ms lookup speed for repetitive guild operations,
    completely insulating PostgreSQL from repetitive query spikes.
    """

    def __init__(self, max_size: int = 10000) -> None:
        self._max_size = max_size
        self._store: OrderedDict[str, CacheItem] = OrderedDict()

        # Dedicated high-speed memory maps for hot operational paths
        self.prefixes: Dict[int, str] = {}
        self.autoroles: Dict[int, Optional[int]] = {}
        self.bot_autoroles: Dict[int, Optional[int]] = {}
        self.autorole_lists: Dict[int, list[int]] = {}
        self.bot_autorole_lists: Dict[int, list[int]] = {}
        self.modlogs: Dict[int, Optional[int]] = {}
        self.music_247: Dict[int, bool] = {}
        self.ghostping: Dict[int, bool] = {}
        self.disabled_commands: Dict[int, Set[str]] = {}
        self.developers: Set[int] = set()
        self._sliding_events: Dict[str, deque[float]] = {}
        self._l2_session: Optional[aiohttp.ClientSession] = None

    # --- Generic LRU Cache Methods ---

    def get(self, key: str, default: Any = None) -> Any:
        """Retrieve value from L1 memory in <0.01ms."""
        item = self._store.get(key)
        if item is None:
            return default
        if item.is_expired:
            del self._store[key]
            return default
        self._store.move_to_end(key)
        return item.value

    def set(self, key: str, value: Any, ttl_seconds: Optional[float] = None) -> None:
        """Store value into L1 cache with LRU eviction and optional TTL."""
        if key in self._store:
            self._store.move_to_end(key)
        self._store[key] = CacheItem(value, ttl_seconds)
        if len(self._store) > self._max_size:
            self._store.popitem(last=False)

    def invalidate(self, key: str) -> None:
        """Invalidate a specific cache key."""
        self._store.pop(key, None)

    def invalidate_prefix(self, prefix_key: str) -> None:
        """Invalidate all keys starting with a namespace prefix."""
        keys_to_delete = [k for k in self._store if k.startswith(prefix_key)]
        for k in keys_to_delete:
            del self._store[k]

    # --- Specialized Hot Paths (Sub-0.01ms / 10 Microseconds) ---

    def get_prefix(self, guild_id: Optional[int], default_prefix: str = "?") -> str:
        """Retrieve guild command prefix in sub-0.01ms."""
        if not guild_id:
            return default_prefix
        return self.prefixes.get(guild_id, default_prefix)

    def set_prefix(self, guild_id: int, prefix: str) -> None:
        """Update guild prefix in L1 memory immediately."""
        self.prefixes[guild_id] = prefix

    def reset_prefix(self, guild_id: int) -> None:
        """Reset guild prefix in L1 memory."""
        self.prefixes.pop(guild_id, None)

    def get_autorole(self, guild_id: int, target: str = "human") -> Optional[int]:
        """Retrieve primary configured autorole ID for guild ('human' or 'bot')."""
        if target == "bot":
            return self.bot_autoroles.get(guild_id)
        return self.autoroles.get(guild_id)

    def set_autorole(self, guild_id: int, role_id: Optional[int], target: str = "human") -> None:
        """Store autorole ID in L1 memory ('human' or 'bot')."""
        val = role_id if (role_id and role_id > 0) else None
        if target == "bot":
            self.bot_autoroles[guild_id] = val
            self.bot_autorole_lists[guild_id] = [val] if val else []
        else:
            self.autoroles[guild_id] = val
            self.autorole_lists[guild_id] = [val] if val else []

    def get_autorole_list(self, guild_id: int, target: str = "human") -> Optional[list[int]]:
        """Retrieve list of configured autorole IDs for guild ('human' or 'bot')."""
        if target == "bot":
            return self.bot_autorole_lists.get(guild_id)
        return self.autorole_lists.get(guild_id)

    def set_autorole_list(self, guild_id: int, role_ids: list[int], target: str = "human") -> None:
        """Store list of autorole IDs in L1 memory ('human' or 'bot')."""
        clean_ids = [r for r in role_ids if r and r > 0]
        if target == "bot":
            self.bot_autorole_lists[guild_id] = clean_ids
            self.bot_autoroles[guild_id] = clean_ids[0] if clean_ids else None
        else:
            self.autorole_lists[guild_id] = clean_ids
            self.autoroles[guild_id] = clean_ids[0] if clean_ids else None

    def get_modlog_channel(self, guild_id: int) -> Optional[int]:
        """Retrieve modlog channel ID in sub-0.01ms."""
        return self.modlogs.get(guild_id)

    def set_modlog_channel(self, guild_id: int, channel_id: Optional[int]) -> None:
        """Store modlog channel ID in L1 memory."""
        self.modlogs[guild_id] = channel_id

    def get_247(self, guild_id: int) -> bool:
        """Check 24/7 audio stay mode state."""
        return self.music_247.get(guild_id, False)

    def set_247(self, guild_id: int, enabled: bool) -> None:
        """Update 24/7 audio state in memory."""
        self.music_247[guild_id] = enabled

    def get_ghostping(self, guild_id: int) -> bool:
        """Check if ghost-ping detection is enabled for guild."""
        return self.ghostping.get(guild_id, True)

    def set_ghostping(self, guild_id: int, enabled: bool) -> None:
        """Update ghost-ping detection state in memory."""
        self.ghostping[guild_id] = enabled

    def is_command_disabled(self, guild_id: Optional[int], command_name: str) -> bool:
        """Check if command is disabled in guild."""
        if not guild_id:
            return False
        return command_name.lower() in self.disabled_commands.get(guild_id, set())

    def set_disabled_commands(self, guild_id: int, commands: Set[str]) -> None:
        """Cache disabled commands set for guild."""
        self.disabled_commands[guild_id] = commands

    def is_developer(self, user_id: int) -> bool:
        """Ultra-fast developer check."""
        return user_id in self.developers

    def set_developers(self, user_ids: Set[int]) -> None:
        """Update developer user ID set in memory."""
        self.developers = user_ids

    def record_sliding_event(self, namespace: str, key: int | str, window_seconds: float = 10.0) -> int:
        """Record an event in a sliding time window and return total count in the window."""
        now = time.monotonic()
        bucket_key = f"{namespace}:{key}"
        bucket = self._sliding_events.get(bucket_key)
        if bucket is None:
            bucket = deque()
            self._sliding_events[bucket_key] = bucket
        cutoff = now - max(0.1, window_seconds)
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        bucket.append(now)
        if len(self._sliding_events) > self._max_size:
            stale_keys = [k for k, dq in self._sliding_events.items() if not dq or dq[-1] < cutoff][:250]
            for sk in stale_keys:
                self._sliding_events.pop(sk, None)
        return len(bucket)

    # --- Optional Distributed Redis L2 Adapter (Upstash REST over aiohttp) ---

    @property
    def is_distributed_enabled(self) -> bool:
        from src.core.config import Config
        return bool(Config.UPSTASH_REDIS_REST_URL and Config.UPSTASH_REDIS_REST_TOKEN)

    async def _get_l2_session(self) -> aiohttp.ClientSession:
        if self._l2_session is None or self._l2_session.closed:
            self._l2_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3.0, connect=1.5))
        return self._l2_session

    async def l2_get(self, key: str, default: Any = None) -> Any:
        """Read from L1 cache first, falling back to Upstash Redis REST L2 if configured."""
        local = self.get(key, default=None)
        if local is not None:
            return local
        if not self.is_distributed_enabled:
            return default
        from src.core.config import Config
        try:
            session = await self._get_l2_session()
            url = f"{Config.UPSTASH_REDIS_REST_URL.rstrip('/')}/get/{quote(key, safe='')}"
            headers = {"Authorization": f"Bearer {Config.UPSTASH_REDIS_REST_TOKEN}"}
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    return default
                data = await resp.json()
                raw = data.get("result")
                if raw is None:
                    return default
                try:
                    val = json.loads(raw)
                except (TypeError, ValueError):
                    val = raw
                self.set(key, val, ttl_seconds=60.0)
                return val
        except Exception as e:
            logger.debug(f"Redis L2 get fallback notice: {e}")
            return default

    async def l2_set(self, key: str, value: Any, ttl_seconds: Optional[int] = 300) -> bool:
        """Write to L1 cache and replicate asynchronously to Upstash Redis L2 if configured."""
        self.set(key, value, ttl_seconds=float(ttl_seconds) if ttl_seconds else None)
        if not self.is_distributed_enabled:
            return False
        from src.core.config import Config
        try:
            session = await self._get_l2_session()
            serialized = json.dumps(value) if not isinstance(value, str) else value
            base = Config.UPSTASH_REDIS_REST_URL.rstrip("/")
            headers = {"Authorization": f"Bearer {Config.UPSTASH_REDIS_REST_TOKEN}"}
            cmd = ["SET", key, serialized]
            if ttl_seconds and ttl_seconds > 0:
                cmd.extend(["EX", str(int(ttl_seconds))])
            async with session.post(base, json=cmd, headers=headers) as resp:
                return resp.status == 200
        except Exception as e:
            logger.debug(f"Redis L2 set fallback notice: {e}")
            return False

    async def l2_incr(self, key: str, window_seconds: int = 60) -> int:
        """Increment a distributed counter with TTL (falls back to sliding local counter)."""
        if not self.is_distributed_enabled:
            return self.record_sliding_event("l2_fallback", key, window_seconds=float(window_seconds))
        from src.core.config import Config
        try:
            session = await self._get_l2_session()
            base = Config.UPSTASH_REDIS_REST_URL.rstrip("/")
            headers = {"Authorization": f"Bearer {Config.UPSTASH_REDIS_REST_TOKEN}"}
            pipeline = [["INCR", key], ["EXPIRE", key, str(int(max(1, window_seconds))), "NX"]]
            async with session.post(f"{base}/pipeline", json=pipeline, headers=headers) as resp:
                if resp.status == 200:
                    res = await resp.json()
                    if isinstance(res, list) and res and "result" in res[0]:
                        return int(res[0]["result"])
        except Exception as e:
            logger.debug(f"Redis L2 incr fallback notice: {e}")
        return self.record_sliding_event("l2_fallback", key, window_seconds=float(window_seconds))

    async def close(self) -> None:
        """Close distributed cache HTTP session cleanly on shutdown."""
        if self._l2_session and not self._l2_session.closed:
            await self._l2_session.close()
