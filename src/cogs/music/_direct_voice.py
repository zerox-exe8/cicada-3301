"""
Kyro Discord Bot - Native Discord DAVE Voice Failsafe Engine
Uses discord.py 2.7.1 + davey 0.1.6 (mandatory 2026 DAVE E2EE) + FFmpegOpusAudio
as an automatic emergency backup whenever all external Lavalink/NodeLink nodes
are unreachable or blocked.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
import urllib.parse
from typing import Any, Optional

import aiohttp
import discord
import yt_dlp

from src.cogs.music._models import Track

logger = logging.getLogger("Kyro.Music.DirectVoice")


def resolve_ffmpeg_executable() -> str:
    """Locate system ffmpeg or fall back to imageio-ffmpeg's bundled binary."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return str(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        return "ffmpeg"


def is_direct_engine_available() -> bool:
    """Return True if discord.py DAVE E2EE voice transport and an FFmpeg binary are available."""
    try:
        import discord.voice_client as _dvc
        if not getattr(_dvc, "has_nacl", False) or not getattr(_dvc, "has_dave", False):
            return False
    except Exception:
        return False

    if shutil.which("ffmpeg"):
        return True
    try:
        import imageio_ffmpeg
        return bool(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        return False


async def _fetch_audius_stream(query: str) -> Optional[dict[str, Any]]:
    """Query Audius open decentralized catalog as an unblocked stream backup."""
    q = (query or "").strip()
    if not q:
        return None
    url = f"https://api.audius.co/v1/tracks/search?query={urllib.parse.quote(q)}&app_name=kyro"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4.0)) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json(content_type=None)
                items = payload.get("data") or []
                if not items or not isinstance(items, list):
                    return None
                top = items[0]
                tid = top.get("id")
                if not tid:
                    return None
                user = top.get("user") or {}
                artwork = (top.get("artwork") or {}).get("480x480")
                return {
                    "title": str(top.get("title") or q),
                    "author": str(user.get("name") or "Audius Artist"),
                    "url": f"https://audius.co{top.get('permalink') or ''}" if top.get("permalink") else url,
                    "stream_url": f"https://api.audius.co/v1/tracks/{tid}/stream?app_name=kyro",
                    "duration": int(top.get("duration") or 0),
                    "thumbnail": artwork,
                }
    except Exception as e:
        logger.debug(f"Audius search notice: {e}")
    return None


async def _extract_ytdlp_info(query_or_url: str, *, timeout: float = 3.5) -> Optional[dict[str, Any]]:
    """Extract metadata and direct audio stream URL via yt-dlp without downloading."""
    raw = (query_or_url or "").strip()
    if not raw:
        return None
    # Note: scsearch1 fails on yt-dlp 2025.9.26 with "No suitable extractor (Soundcloud)".
    targets = [raw] if raw.startswith(("http://", "https://")) else [f"ytsearch1:{raw}"]

    opts = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 3,
        "ignoreerrors": True,
        "source_address": "0.0.0.0",
    }

    def _run_one(target: str) -> Optional[dict[str, Any]]:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=False)
            if not info:
                return None
            if "entries" in info and isinstance(info["entries"], list):
                entries = [e for e in info["entries"] if e]
                if not entries:
                    return None
                info = entries[0]
            if not info.get("url"):
                return None
            return info

    for target in targets:
        try:
            res = await asyncio.wait_for(asyncio.to_thread(_run_one, target), timeout=timeout)
            if res and res.get("url"):
                return res
        except Exception as e:
            logger.debug(f"yt-dlp direct extract notice for '{target}': {e}")
    return None


async def _race_ytdlp_and_saavn(
    ydl_target: Optional[str],
    saavn_query: str,
    *,
    requester: str,
) -> tuple[Optional[dict[str, Any]], Optional[Track]]:
    """Race yt-dlp and JioSaavn concurrently; return first valid result and cancel the other."""
    from src.cogs.music._extractor import NativeExtractor

    saavn_task = asyncio.create_task(
        NativeExtractor._extract_jiosaavn(saavn_query, requester=requester, is_autoplay=False)
    )
    ydl_task = asyncio.create_task(_extract_ytdlp_info(ydl_target)) if ydl_target else None
    pending: set[asyncio.Task[Any]] = {t for t in (ydl_task, saavn_task) if t is not None}
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if ydl_task is not None and ydl_task in done:
                try:
                    ydl_info = ydl_task.result()
                except Exception:
                    ydl_info = None
                if ydl_info and ydl_info.get("url"):
                    return ydl_info, None
            if saavn_task in done:
                try:
                    saavn_trk = saavn_task.result()
                except Exception:
                    saavn_trk = None
                if saavn_trk and saavn_trk.stream_url:
                    return None, saavn_trk
    finally:
        for p_task in pending:
            p_task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    return None, None


def _dedupe_stream_candidates(track: Track) -> list[str]:
    """Build deduplicated non-DRM search/URL candidates for direct fallback extraction."""
    seen: set[str] = set()
    candidates: list[str] = []
    for raw in (track.url, track.query, f"{track.title} {track.author}".strip()):
        cand = (raw or "").strip()
        if not cand or cand.lower() in seen:
            continue
        if any(sp in cand.lower() for sp in ("spotify.com/", "music.apple.com/", "deezer.com/")):
            continue
        seen.add(cand.lower())
        candidates.append(cand)
    return candidates


async def extract_direct_track(query: str, *, requester: str = "DJ / AutoPlay") -> Optional[Track]:
    """Resolve a playable Track completely without Lavalink via parallel yt-dlp + JioSaavn -> Audius."""
    clean_q = (query or "").strip()
    if not clean_q:
        return None

    lookup_q = clean_q
    if any(sp in clean_q.lower() for sp in ("spotify.com/", "spotify.link/", "spoti.fi/", "spotify:track:")):
        from src.cogs.music._extractor import NativeExtractor
        sp_title = await NativeExtractor._fetch_spotify_title(clean_q)
        if sp_title:
            lookup_q = sp_title

    ydl_info, saavn_trk = await _race_ytdlp_and_saavn(lookup_q, lookup_q, requester=requester)
    if ydl_info:
        return Track(
            title=str(ydl_info.get("title") or lookup_q),
            author=str(ydl_info.get("uploader") or ydl_info.get("artist") or "Artist"),
            url=str(ydl_info.get("webpage_url") or clean_q),
            stream_url=str(ydl_info["url"]),
            duration=int(ydl_info.get("duration") or 0),
            thumbnail=ydl_info.get("thumbnail"),
            requester=requester,
            query=clean_q,
        )
    if saavn_trk:
        saavn_trk.query = clean_q
        return saavn_trk

    audius = await _fetch_audius_stream(lookup_q)
    if audius and audius.get("stream_url"):
        return Track(
            title=audius["title"],
            author=audius["author"],
            url=audius["url"],
            stream_url=audius["stream_url"],
            duration=audius["duration"],
            thumbnail=audius["thumbnail"],
            requester=requester,
            query=clean_q,
        )

    return None


async def resolve_direct_stream_url(track: Track) -> Optional[str]:
    """Obtain a direct playable HTTP audio stream URL for an existing Track."""
    if track.stream_url and track.stream_url.startswith(("http://", "https://")):
        return track.stream_url

    candidates = _dedupe_stream_candidates(track)
    search_q = track.query or f"{track.title} {track.author}".strip()

    ydl_info, saavn_trk = await _race_ytdlp_and_saavn(
        candidates[0] if candidates else None,
        search_q,
        requester=track.requester,
    )
    if ydl_info:
        track.stream_url = str(ydl_info["url"])
        return track.stream_url
    if saavn_trk:
        track.stream_url = saavn_trk.stream_url
        return track.stream_url

    for cand in candidates[1:]:
        info = await _extract_ytdlp_info(cand)
        if info and info.get("url"):
            track.stream_url = str(info["url"])
            return track.stream_url

    audius = await _fetch_audius_stream(search_q)
    if audius and audius.get("stream_url"):
        track.stream_url = audius["stream_url"]
        return track.stream_url

    return None


class DirectVoiceAdapter:
    """Adapter presenting a Wavelink-compatible surface backed by discord.py + davey + FFmpeg."""

    def __init__(self, vc: discord.VoiceClient, *, bot: Any, guild_player: Any) -> None:
        self._vc = vc
        self._bot = bot
        self._guild_player = guild_player
        self._volume: int = 100
        self._started_at: Optional[float] = None
        self._base_ms: int = 0
        self._track_duration_ms: int = 0
        self._suppress_after: bool = False

    @property
    def connected(self) -> bool:
        return bool(self._vc and self._vc.is_connected())

    @property
    def playing(self) -> bool:
        return bool(self._vc and self._vc.is_playing())

    @property
    def paused(self) -> bool:
        return bool(self._vc and self._vc.is_paused())

    @property
    def channel(self) -> Any:
        return getattr(self._vc, "channel", None)

    @property
    def guild(self) -> Any:
        return getattr(self._vc, "guild", None)

    @property
    def position(self) -> int:
        if self._started_at is not None and self.playing and not self.paused:
            return self._base_ms + int((time.monotonic() - self._started_at) * 1000)
        return self._base_ms

    async def play(
        self,
        track_or_url: Any,
        *,
        start: int = 0,
        volume: int = 100,
        paused: bool = False,
    ) -> None:
        stream_url = track_or_url if isinstance(track_or_url, str) else getattr(track_or_url, "stream_url", "")
        if not stream_url and isinstance(track_or_url, Track):
            stream_url = await resolve_direct_stream_url(track_or_url) or ""
        if not stream_url:
            raise RuntimeError("Direct stream fallback could not extract a playable audio URL.")

        self._volume = max(0, min(150, int(volume)))
        self._base_ms = max(0, int(start))
        self._track_duration_ms = max(0, int(getattr(track_or_url, "duration", 0) or 0) * 1000)
        self._started_at = None if paused else time.monotonic()

        vol_scale = max(0.0, min(1.5, self._volume / 100.0))
        before_opts = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        if self._base_ms > 0:
            before_opts = f"-ss {self._base_ms / 1000.0:.2f} {before_opts}"

        opts = f'-vn -af "volume={vol_scale:.2f}"' if abs(vol_scale - 1.0) > 0.02 else "-vn"
        source = discord.FFmpegOpusAudio(
            stream_url,
            executable=resolve_ffmpeg_executable(),
            before_options=before_opts,
            options=opts,
        )

        if self._vc.is_playing() or self._vc.is_paused():
            self._suppress_after = True
            self._vc.stop()

        self._suppress_after = False

        def _after_cb(err: Optional[Exception]) -> None:
            if self._suppress_after:
                self._suppress_after = False
                return
            played_ms = self.position
            premature_eof = (
                err is None
                and self._track_duration_ms >= 20_000
                and played_ms < 2_500
            )
            reason = "loadFailed" if (err or premature_eof) else "finished"
            loop = getattr(self._bot, "loop", None)
            if loop and not loop.is_closed() and self._guild_player:
                loop.call_soon_threadsafe(
                    asyncio.create_task,
                    self._guild_player.on_track_end(reason=reason),
                )

        self._vc.play(source, after=_after_cb)
        if paused:
            self._vc.pause()

    async def pause(self, state: bool) -> None:
        if state and self._vc.is_playing():
            self._base_ms = self.position
            self._started_at = None
            self._vc.pause()
        elif not state and self._vc.is_paused():
            self._started_at = time.monotonic()
            self._vc.resume()

    async def skip(self, *, force: bool = True) -> None:
        self._suppress_after = True
        if self._vc and (self._vc.is_playing() or self._vc.is_paused()):
            self._vc.stop()

    async def set_volume(self, volume: int) -> None:
        self._volume = max(0, min(150, int(volume)))

    async def move_to(self, channel: discord.VoiceChannel | discord.StageChannel) -> None:
        if self._vc:
            await self._vc.move_to(channel)

    async def disconnect(self, *, force: bool = True) -> None:
        self._suppress_after = True
        if self._vc:
            if self._vc.is_playing() or self._vc.is_paused():
                self._vc.stop()
            await self._vc.disconnect(force=force)

    def cleanup(self) -> None:
        if self._vc:
            self._vc.cleanup()


async def connect_direct_voice(
    channel: discord.VoiceChannel | discord.StageChannel,
    *,
    bot: Any,
    guild_player: Any,
    timeout: float = 10.0,
) -> DirectVoiceAdapter:
    """Connect native discord.py VoiceClient (with davey DAVE E2EE) as external-node failsafe."""
    vc = await channel.connect(timeout=timeout, self_deaf=True, cls=discord.VoiceClient)
    return DirectVoiceAdapter(vc, bot=bot, guild_player=guild_player)
