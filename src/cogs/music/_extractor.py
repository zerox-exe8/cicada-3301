"""
Kyro Discord Bot - Unblocked Native Stream Extractor & Search Engine
Ultra-fast, high-fidelity audio pipeline powered by:
- Tier 1: JioSaavn 320kbps HD Audio Engine (0% Cloud Block, 100M+ Worldwide Tracks)
- Tier 2: JioSaavn Autocomplete & Detailed Lookup Cascade
- Tier 3: YouTube Metadata Resolver & Direct Stream Fallback
- Spotify & YouTube URL Auto-Bridging
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import os
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional

import aiohttp
import pyDes
import yt_dlp

from src.cogs.music._models import PlaylistResult, PlaylistTrackItem, Track
from src.cogs.music._query_utils import (
    _CACHE_TTL,
    _CANONICAL_CACHE,
    _CANONICAL_CACHE_TTL,
    _MAX_CANONICAL_CACHE_SIZE,
    _MAX_SEARCH_CACHE_SIZE,
    _SEARCH_CACHE,
    _SHORT_URL_CACHE,
    _SHORT_URL_CACHE_TTL,
    AUDIO_FORMAT_PREFIX_PATTERN,
    AUDIO_FORMAT_TAGS,
    CONVERSATIONAL_PREFIX_PATTERN,
    CONVERSATIONAL_SUFFIX_PATTERN,
    METADATA_NOISE_PATTERN,
    OFFICIAL_AUDIO_DESCRIPTORS,
    OFFICIAL_MUSIC_LABELS,
    PHONETIC_TYPO_MAP,
    SPOTIFY_SHORT_DOMAINS,
    UNWANTED_VERSION_KEYWORDS,
    YOUTUBE_URL_REGEX,
    _set_canonical_cache,
    _set_search_cache,
    clean_track_title,
    is_playlist_url,
    normalize_unicode_text,
    parse_and_clean_query,
    pick_best_playable,
    score_candidate,
)

logger = logging.getLogger("Kyro.Music.Extractor")

__all__ = [
    "AUDIO_FORMAT_PREFIX_PATTERN",
    "AUDIO_FORMAT_TAGS",
    "CONVERSATIONAL_PREFIX_PATTERN",
    "CONVERSATIONAL_SUFFIX_PATTERN",
    "METADATA_NOISE_PATTERN",
    "NativeExtractor",
    "OFFICIAL_AUDIO_DESCRIPTORS",
    "OFFICIAL_MUSIC_LABELS",
    "PHONETIC_TYPO_MAP",
    "SPOTIFY_SHORT_DOMAINS",
    "UNWANTED_VERSION_KEYWORDS",
    "YOUTUBE_URL_REGEX",
    "_CACHE_TTL",
    "_CANONICAL_CACHE",
    "_CANONICAL_CACHE_TTL",
    "_MAX_CANONICAL_CACHE_SIZE",
    "_MAX_SEARCH_CACHE_SIZE",
    "_SEARCH_CACHE",
    "_SHORT_URL_CACHE",
    "_SHORT_URL_CACHE_TTL",
    "_set_canonical_cache",
    "_set_search_cache",
    "clean_track_title",
    "is_playlist_url",
    "normalize_unicode_text",
    "parse_and_clean_query",
    "pick_best_playable",
    "score_candidate",
]

# DES decryption cipher for JioSaavn 320kbps encrypted media streams
_SAAVN_DES_CIPHER = pyDes.des(
    b"38346591",
    pyDes.ECB,
    b"\0\0\0\0\0\0\0\0",
    pad=None,
    padmode=pyDes.PAD_PKCS5,
)

# yt-dlp configuration for YouTube fallback
YDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "extract_flat": False,
    "skip_download": True,
    "socket_timeout": 6,
    "source_address": "0.0.0.0",
    "youtube_include_dash_manifest": False,
    "ignoreerrors": True,
    "extractor_args": {
        "youtube": {
            "player_client": ["android"],
        }
    },
}


class NativeExtractor:
    """Multi-Tier Cloud Unblocked Music Search Engine & Stream Extractor."""

    @classmethod
    async def _search_lavalink_source(
        cls,
        query_str: str,
        source: Any,
        *,
        requester: str,
        is_autoplay: bool,
        raw_q: str,
        url_override: Optional[str] = None,
        thumb_override: Optional[str] = None,
        fallback_artist: str = "Artist",
        is_music_catalog: bool = True,
        timeout: float = 4.5,
    ) -> Optional[Track]:
        """Search a single Lavalink/NodeLink source cleanly and construct a Track via shared scoring."""
        import wavelink

        if not query_str:
            return None
        active_node = None
        try:
            from src.core.lavalink import is_node_rate_limited
            active_node = wavelink.Pool.get_node()
            if is_node_rate_limited(active_node):
                raise wavelink.InvalidNodeException("Active Lavalink node is HTTP 429 rate-limited.")
        except wavelink.InvalidNodeException as rl_err:
            if "429" in str(rl_err):
                raise
            active_node = None
        except Exception:
            active_node = None

        try:
            results = await asyncio.wait_for(
                wavelink.Playable.search(query_str, source=source),
                timeout=timeout,
            )
        except wavelink.InvalidNodeException:
            raise
        except (wavelink.NodeException, wavelink.LavalinkException) as node_err:
            if getattr(node_err, "status", None) == 429:
                from src.core.lavalink import mark_node_rate_limited
                mark_node_rate_limited(active_node, cooldown_seconds=60.0)
                logger.warning(f"Lavalink node returned HTTP 429 during ({source}); tripping 60s cooldown.")
                raise wavelink.InvalidNodeException("HTTP 429 rate-limited") from node_err
            logger.debug(f"Lavalink search notice ({source}) for '{query_str}': {node_err}")
            return None
        except Exception as e:
            logger.debug(f"Lavalink search notice ({source}) for '{query_str}': {e}")
            return None

        if not results:
            return None
        candidates = results if isinstance(results, list) else getattr(results, "tracks", [results])
        top = pick_best_playable(list(candidates), query_str, is_music_catalog=is_music_catalog)
        if not top:
            return None

        ident = getattr(top, "identifier", None)
        thumb = (
            getattr(top, "artwork", None)
            or thumb_override
            or (f"https://i.ytimg.com/vi/{ident}/hqdefault.jpg" if ident and "youtu" in str(getattr(top, "uri", "") or "") else None)
        )
        trk = Track(
            title=getattr(top, "title", None) or query_str,
            author=getattr(top, "author", None) or fallback_artist,
            url=url_override or getattr(top, "uri", None) or raw_q,
            stream_url="",
            duration=int((getattr(top, "length", 0) or 0) / 1000),
            thumbnail=thumb,
            requester=requester,
            is_autoplay=is_autoplay,
            query=raw_q,
        )
        trk._playable = top
        return trk

    @classmethod
    async def extract(
        cls,
        query: str,
        requester: str = "DJ / AutoPlay",
        is_autoplay: bool = False,
        skip_lavalink: bool = False,
    ) -> Optional[Track]:
        """Extract a playable Track via multi-platform cascade (YouTubeMusic -> Deezer -> YouTube -> SoundCloud -> Spotify/Apple -> JioSaavn)."""
        raw_q = query.strip()
        if not raw_q:
            return None

        if raw_q.startswith("<") and raw_q.endswith(">"):
            raw_q = raw_q[1:-1].strip()

        cache_key = raw_q.lower()
        now = time.time()
        if cache_key in _SEARCH_CACHE:
            cached_time, cached_track = _SEARCH_CACHE[cache_key]
            if now - cached_time < _CACHE_TTL:
                cached_res = Track(
                    title=cached_track.title,
                    author=cached_track.author,
                    url=cached_track.url,
                    stream_url=cached_track.stream_url,
                    duration=cached_track.duration,
                    thumbnail=cached_track.thumbnail,
                    requester=requester,
                    is_autoplay=is_autoplay,
                    query=cached_track.query,
                )
                cached_res._playable = getattr(cached_track, "_playable", None)
                return cached_res

        import wavelink

        search_target = raw_q
        yt_match = YOUTUBE_URL_REGEX.search(raw_q)
        orig_yt_url = None
        orig_yt_thumb = None
        if yt_match:
            video_id = yt_match.group(1)
            orig_yt_url = f"https://www.youtube.com/watch?v={video_id}"
            orig_yt_thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
            # Fetch title immediately via oEmbed in parallel with ytsearch:{video_id}
            yt_title_task = asyncio.create_task(cls._fetch_youtube_title(orig_yt_url))
            try:
                results = await asyncio.wait_for(wavelink.Playable.search(f"ytsearch:{video_id}"), timeout=3.0)
                if results:
                    candidates = results if isinstance(results, list) else results.tracks
                    top = next(
                        (c for c in candidates if getattr(c, "identifier", None) == video_id or video_id in (c.uri or "")),
                        None,
                    )
                    if top:
                        yt_title_task.cancel()
                        trk = Track(
                            title=top.title or "Unknown Track",
                            author=top.author or "Unknown Artist",
                            url=orig_yt_url,
                            stream_url="",
                            duration=int((top.length or 0) / 1000),
                            thumbnail=top.artwork or orig_yt_thumb,
                            requester=requester,
                            is_autoplay=is_autoplay,
                            query=raw_q,
                        )
                        trk._playable = top
                        _set_search_cache(cache_key, (now, trk))
                        return trk
            except Exception as e:
                logger.debug(f"Direct YouTube ID resolution notice ({video_id}): {e}")

            try:
                yt_title = await asyncio.wait_for(yt_title_task, timeout=3.0)
                if yt_title:
                    search_target = yt_title
            except Exception as e:
                yt_title_task.cancel()
                logger.debug(f"YouTube title fetch notice: {e}")

        # Spotify / Apple Music / Deezer URL Handling (LavaSrc direct first, then title bridge)
        is_spotify = any(sp in raw_q.lower() for sp in ("spotify.com/", "spotify.link/", "spotify:track:", "spotify.app.link/", "spoti.fi/"))
        is_apple_or_deezer = any(dom in raw_q.lower() for dom in ("music.apple.com/", "deezer.com/"))
        orig_platform_url = None

        if is_spotify or is_apple_or_deezer:
            url_to_try = raw_q
            if url_to_try.startswith("spotify:track:"):
                url_to_try = f"https://open.spotify.com/track/{url_to_try.split(':')[-1]}"
            orig_platform_url = url_to_try
            try:
                direct_res = await asyncio.wait_for(wavelink.Playable.search(url_to_try), timeout=4.5)
                if direct_res and not isinstance(direct_res, wavelink.Playlist):
                    top = direct_res[0] if isinstance(direct_res, list) else direct_res.tracks[0]
                    trk = Track(
                        title=top.title or "Unknown Track",
                        author=top.author or "Artist",
                        url=orig_platform_url,
                        stream_url="",
                        duration=int((top.length or 0) / 1000),
                        thumbnail=top.artwork,
                        requester=requester,
                        is_autoplay=is_autoplay,
                        query=raw_q,
                    )
                    trk._playable = top
                    _set_search_cache(cache_key, (now, trk))
                    return trk
            except Exception as e:
                logger.debug(f"Direct platform LavaSrc search notice: {e}")

            if is_spotify:
                try:
                    spotify_title = await asyncio.wait_for(cls._fetch_spotify_title(url_to_try), timeout=5.0)
                    if spotify_title:
                        search_target = spotify_title
                except Exception as e:
                    logger.debug(f"Spotify metadata fetch notice: {e}")

        is_direct_url = bool(orig_yt_url or is_spotify or is_apple_or_deezer or raw_q.startswith(("http://", "https://")))
        if not is_direct_url:
            canonical_q = await cls._resolve_canonical_query(raw_q)
            if canonical_q and canonical_q.lower() != raw_q.lower():
                search_target = canonical_q

        cleaned_query = parse_and_clean_query(search_target)
        url_override = orig_platform_url or orig_yt_url

        # Primary-vs-JioSaavn fast race (zero extra Lavalink load, immune to Lavalink 429/timeouts):
        # - For non-YouTube URL queries, start single-call JioSaavn (~175-315ms, 320kbps MP4/AAC)
        #   at t=0ms in parallel with the single primary Lavalink search (YouTubeMusic).
        # - If YouTubeMusic succeeds quickly, return it immediately (and attach stream_url if ready).
        # - If YouTubeMusic hangs past grace once JioSaavn is ready, or fails/429s, stop stalling
        #   and fall back immediately without firing multi-source bursts that trigger HTTP 429.
        primary_src = (cleaned_query, wavelink.TrackSource.YouTubeMusic, True, "Artist")
        fallback_batches: list[list[tuple[str, Any, bool, str]]] = [
            [
                (cleaned_query, "dzsearch", True, "Artist"),
            ],
            [
                (cleaned_query, wavelink.TrackSource.YouTube, True, "Artist"),
                (cleaned_query, wavelink.TrackSource.SoundCloud, False, "SoundCloud Artist"),
                (cleaned_query, "spsearch", True, "Artist"),
                (cleaned_query, "amsearch", True, "Artist"),
            ],
        ]
        if search_target.lower() != cleaned_query.lower():
            fallback_batches[1].append((search_target, wavelink.TrackSource.YouTube, False, "Artist"))

        saavn_q = search_target or cleaned_query or raw_q
        saavn_task: Optional[asyncio.Task[Optional[Track]]] = None
        if not orig_yt_url and saavn_q:
            saavn_task = asyncio.create_task(
                asyncio.wait_for(
                    cls._extract_jiosaavn(saavn_q, requester=requester, is_autoplay=is_autoplay),
                    timeout=3.5,
                )
            )

        async def _finish_with_saavn(trk: Track, *, lavalink_down: bool) -> Track:
            if not lavalink_down and trk.stream_url:
                try:
                    p_res = await asyncio.wait_for(wavelink.Playable.search(trk.stream_url), timeout=2.5)
                    if p_res:
                        trk._playable = p_res[0] if isinstance(p_res, list) else p_res.tracks[0]
                    else:
                        trk._search_exhausted = True
                except Exception as p_err:
                    trk._search_exhausted = True
                    logger.debug(f"Direct stream URL playable search notice: {p_err}")
            elif lavalink_down:
                trk._search_exhausted = True
            _set_search_cache(cache_key, (now, trk))
            return trk

        lavalink_offline = bool(skip_lavalink)
        if not lavalink_offline:
            try:
                from src.core.lavalink import is_node_rate_limited
                if is_node_rate_limited(wavelink.Pool.get_node()):
                    lavalink_offline = True
            except Exception as rl_check_err:
                logger.debug(f"Rate-limit check notice: {rl_check_err}")
        saavn_ready_trk: Optional[Track] = None
        primary_missed_fast = False
        try:
            if lavalink_offline:
                # Direct mode or HTTP 429 cooldown: return JioSaavn immediately (~160-250ms)
                if saavn_task is not None:
                    try:
                        saavn_ready_trk = await saavn_task
                    except Exception as s_err:
                        logger.debug(f"JioSaavn direct fast-path notice: {s_err}")
                    if saavn_ready_trk and saavn_ready_trk.stream_url:
                        return await _finish_with_saavn(saavn_ready_trk, lavalink_down=True)
                return None

            primary_task = asyncio.create_task(
                cls._search_lavalink_source(
                    primary_src[0],
                    primary_src[1],
                    requester=requester,
                    is_autoplay=is_autoplay,
                    raw_q=raw_q,
                    url_override=url_override,
                    thumb_override=orig_yt_thumb,
                    fallback_artist=primary_src[3],
                    is_music_catalog=primary_src[2],
                    timeout=2.0,
                )
            )
            pending_init: set[asyncio.Task[Any]] = {primary_task}
            if saavn_task is not None:
                pending_init.add(saavn_task)
            grace_deadline: Optional[float] = None

            try:
                while pending_init:
                    wait_to: Optional[float] = None
                    if grace_deadline is not None:
                        wait_to = max(0.0, grace_deadline - time.monotonic())
                        if wait_to <= 0.0:
                            break
                    done_init, pending_init = await asyncio.wait(
                        pending_init,
                        timeout=wait_to,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done_init:
                        break
                    if primary_task in done_init:
                        try:
                            primary_trk = primary_task.result()
                        except wavelink.InvalidNodeException:
                            lavalink_offline = True
                            primary_trk = None
                            logger.debug("No connected Lavalink node; skipping remaining Lavalink search sources.")
                        except Exception as pri_err:
                            primary_trk = None
                            logger.debug(f"Primary search notice: {pri_err}")
                        if primary_trk:
                            if saavn_task is not None and saavn_task.done() and not saavn_task.cancelled():
                                try:
                                    s_done = saavn_task.result()
                                    if s_done and s_done.stream_url and not primary_trk.stream_url:
                                        primary_trk.stream_url = s_done.stream_url
                                except Exception as saavn_res_err:
                                    logger.debug(f"JioSaavn attach notice: {saavn_res_err}")
                            _set_search_cache(cache_key, (now, primary_trk))
                            return primary_trk
                        # Primary finished empty/errored: don't keep waiting if JioSaavn already won
                        primary_missed_fast = True
                        if lavalink_offline or saavn_ready_trk is not None:
                            break
                        break
                    if saavn_task is not None and saavn_task in done_init:
                        try:
                            saavn_ready_trk = saavn_task.result()
                        except Exception as s_err:
                            logger.debug(f"JioSaavn parallel search notice: {s_err}")
                            saavn_ready_trk = None
                        if saavn_ready_trk and saavn_ready_trk.stream_url:
                            # Short grace so fast Lavalink nodes attach _playable without extra HTTP hop
                            grace_deadline = time.monotonic() + 0.5
            finally:
                if not primary_task.done():
                    primary_task.cancel()
                    await asyncio.gather(primary_task, return_exceptions=True)

            # If JioSaavn already finished while primary Lavalink search hung past grace,
            # return immediately instead of hammering more slow/429 fallback searches.
            if saavn_ready_trk is not None and saavn_ready_trk.stream_url and not primary_missed_fast:
                return await _finish_with_saavn(saavn_ready_trk, lavalink_down=lavalink_offline)

            # If primary missed cleanly (NOT InvalidNodeException), race Batch 1 (dzsearch) against JioSaavn.
            # On healthy nodes dzsearch answers in ~450-610ms; if JioSaavn already finished or node 429s,
            # fallback returns immediately without hitting 4 more failing sources.
            if not lavalink_offline:
                for batch in fallback_batches:
                    if saavn_ready_trk is not None and saavn_ready_trk.stream_url and batch is fallback_batches[1]:
                        return await _finish_with_saavn(saavn_ready_trk, lavalink_down=False)
                    race_tasks: list[asyncio.Task[Any]] = [
                        asyncio.create_task(
                            cls._search_lavalink_source(
                                q_str,
                                src,
                                requester=requester,
                                is_autoplay=is_autoplay,
                                raw_q=raw_q,
                                url_override=url_override,
                                thumb_override=orig_yt_thumb,
                                fallback_artist=fb_artist,
                                is_music_catalog=is_cat,
                                timeout=2.5,
                            )
                        )
                        for q_str, src, is_cat, fb_artist in batch
                    ]
                    pending: set[asyncio.Task[Any]] = set(race_tasks)
                    if saavn_task is not None and not saavn_task.done():
                        pending.add(saavn_task)
                    try:
                        while pending:
                            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                            winner: Optional[Track] = None
                            for t in done:
                                if saavn_task is not None and t is saavn_task:
                                    try:
                                        saavn_ready_trk = t.result()
                                    except Exception:
                                        saavn_ready_trk = None
                                    continue
                                try:
                                    res = t.result()
                                except wavelink.InvalidNodeException:
                                    lavalink_offline = True
                                    continue
                                except Exception as race_err:
                                    logger.debug(f"Parallel fallback search notice: {race_err}")
                                    continue
                                if res is not None and winner is None:
                                    winner = res
                            if winner is not None:
                                _set_search_cache(cache_key, (now, winner))
                                return winner
                            if lavalink_offline:
                                break
                            # If JioSaavn finished while the fallback returned empty/error, stop burning time
                            if saavn_ready_trk is not None and saavn_ready_trk.stream_url and not any(
                                t in pending for t in race_tasks
                            ):
                                return await _finish_with_saavn(saavn_ready_trk, lavalink_down=False)
                    finally:
                        for p_task in pending:
                            if p_task is not saavn_task:
                                p_task.cancel()
                        to_gather = [p_task for p_task in pending if p_task is not saavn_task]
                        if to_gather:
                            await asyncio.gather(*to_gather, return_exceptions=True)

                    if saavn_ready_trk is not None and saavn_ready_trk.stream_url:
                        return await _finish_with_saavn(saavn_ready_trk, lavalink_down=lavalink_offline)

            # Final Emergency Fallback: wait for in-flight JioSaavn task if still running
            if saavn_ready_trk is None and saavn_task is not None:
                try:
                    saavn_ready_trk = await saavn_task
                except Exception as e:
                    logger.debug(f"JioSaavn fallback search notice: {e}")

            if saavn_ready_trk and saavn_ready_trk.stream_url:
                return await _finish_with_saavn(saavn_ready_trk, lavalink_down=lavalink_offline)
        finally:
            if saavn_task is not None and not saavn_task.done():
                saavn_task.cancel()
                await asyncio.gather(saavn_task, return_exceptions=True)

        return None


    @classmethod
    def _build_saavn_track(
        cls,
        song: Dict[str, Any],
        requester: str,
        is_autoplay: bool,
        query: str,
    ) -> Optional[Track]:
        """Convert a JioSaavn song payload to a playable Track."""
        more_info = song.get("more_info", {})
        has_320 = str(more_info.get("320kbps", "")).lower() == "true"
        enc_url = more_info.get("encrypted_media_url")
        if not enc_url:
            return None
        dec_stream = cls._decrypt_saavn_url(enc_url, has_320kbps=has_320)
        if not dec_stream:
            return None

        title = clean_track_title(song.get("title") or song.get("song") or query)
        raw_art = more_info.get("artistMap", {}).get("primary_artists", [])
        if raw_art:
            author = ", ".join([a.get("name", "") for a in raw_art if a.get("name")])
        else:
            author = song.get("subtitle") or "Official Artist"

        raw_image = song.get("image") or ""
        thumbnail = (
            raw_image.replace("150x150", "500x500").replace("50x50", "500x500")
            if raw_image
            else "https://cdn.discordapp.com/embed/avatars/0.png"
        )
        duration = int(more_info.get("duration") or song.get("duration") or 0)
        webpage = song.get("perma_url") or "https://www.jiosaavn.com"

        return Track(
            title=title,
            author=author,
            url=webpage,
            stream_url=dec_stream,
            duration=duration,
            thumbnail=thumbnail,
            requester=requester,
            is_autoplay=is_autoplay,
        )

    _SAAVN_SESSION: Optional[aiohttp.ClientSession] = None
    _SAAVN_SESSION_LOOP: Optional[asyncio.AbstractEventLoop] = None

    @classmethod
    def _get_saavn_session(cls) -> aiohttp.ClientSession:
        """Return a reusable keep-alive aiohttp session for JioSaavn (avoids repeat TCP+TLS overhead)."""
        loop = asyncio.get_running_loop()
        if (
            cls._SAAVN_SESSION is None
            or cls._SAAVN_SESSION.closed
            or cls._SAAVN_SESSION_LOOP is not loop
        ):
            cls._SAAVN_SESSION = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3.5))
            cls._SAAVN_SESSION_LOOP = loop
        return cls._SAAVN_SESSION

    @classmethod
    async def _extract_jiosaavn(
        cls,
        query: str,
        requester: str,
        is_autoplay: bool,
    ) -> Optional[Track]:
        """Fetch and decrypt 320kbps stream URL from JioSaavn via single-call search first (~175-315ms)."""
        if not query:
            return None

        encoded_q = urllib.parse.quote(query)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
            "X-Forwarded-For": "103.240.233.1",
            "CF-Connecting-IP": "103.240.233.1",
            "Client-IP": "103.240.233.1",
            "Cookie": "geo=IN; cc=in; L=hindi%2Cenglish",
        }
        has_user_keyword = any(kw in query.lower() for kw in UNWANTED_VERSION_KEYWORDS)
        min_sc = 0.0 if has_user_keyword else 30.0

        try:
            session = cls._get_saavn_session()

            # ── Step 1 (FASTEST): Single-call search.getResults (returns encrypted_media_url directly!) ──
            search_url = (
                f"https://www.jiosaavn.com/api.php?"
                f"__call=search.getResults&_format=json&p=1&n=10&q={encoded_q}"
                f"&_marker=0&api_version=4&ctx=web6dot0&cc=in"
            )
            async with session.get(search_url, headers=headers, timeout=aiohttp.ClientTimeout(total=3.0)) as s_resp:
                if s_resp.status == 200:
                    s_data = await s_resp.json(content_type=None)
                    results = s_data.get("results", [])
                    if results:
                        scored_res = []
                        for idx, song in enumerate(results):
                            s_title = html.unescape(song.get("title") or song.get("song") or "")
                            s_sub = html.unescape(song.get("subtitle") or "")
                            m_info = song.get("more_info", {})
                            dur = int(m_info.get("duration") or song.get("duration") or 0)
                            sc = score_candidate(s_title, s_sub, query, duration=dur, rank=idx)
                            scored_res.append((sc, song))

                        scored_res.sort(key=lambda x: x[0], reverse=True)
                        for sc, song in scored_res:
                            if sc < min_sc:
                                continue
                            trk = cls._build_saavn_track(song, requester, is_autoplay, query)
                            if trk:
                                return trk

            # ── Step 2 (Fallback): Autocomplete Popularity Index + song.getDetails ──
            auto_url = (
                f"https://www.jiosaavn.com/api.php?"
                f"__call=autocomplete.get&_format=json&_marker=0&cc=in&includeMetaTags=1&query={encoded_q}"
            )
            async with session.get(auto_url, headers=headers, timeout=aiohttp.ClientTimeout(total=3.0)) as resp1:
                if resp1.status == 200:
                    data1 = await resp1.json(content_type=None)
                    songs1 = data1.get("songs", {}).get("data", [])
                    if songs1:
                        scored1 = []
                        for idx, s in enumerate(songs1):
                            s_dur = int(s.get("duration") or s.get("more_info", {}).get("duration") or 0)
                            sc = score_candidate(
                                html.unescape(s.get("title") or ""),
                                html.unescape(s.get("description") or ""),
                                query,
                                duration=s_dur,
                                rank=idx,
                            )
                            scored1.append((sc, s))

                        scored1.sort(key=lambda x: x[0], reverse=True)
                        for sc, cand in scored1:
                            if sc < min_sc:
                                continue
                            pid = cand.get("id")
                            if not pid:
                                continue
                            det_url = (
                                f"https://www.jiosaavn.com/api.php?"
                                f"__call=song.getDetails&cc=in&_marker=0%3F_marker%3D0&_format=json&pids={pid}"
                            )
                            async with session.get(det_url, headers=headers, timeout=aiohttp.ClientTimeout(total=3.0)) as det_resp:
                                if det_resp.status == 200:
                                    det_data = await det_resp.json(content_type=None)
                                    sinfo = det_data.get(pid, {})
                                    enc_url = sinfo.get("encrypted_media_url")
                                    if enc_url:
                                        has_320 = str(sinfo.get("320kbps", "")).lower() == "true"
                                        dec_stream = cls._decrypt_saavn_url(enc_url, has_320kbps=has_320)
                                        if dec_stream:
                                            title = clean_track_title(sinfo.get("song") or cand.get("title") or query)
                                            author = sinfo.get("primary_artists") or cand.get("description") or "Official Artist"
                                            raw_image = sinfo.get("image") or cand.get("image") or ""
                                            thumbnail = (
                                                raw_image.replace("150x150", "500x500").replace("50x50", "500x500")
                                                if raw_image
                                                else "https://cdn.discordapp.com/embed/avatars/0.png"
                                            )
                                            duration = int(sinfo.get("duration") or 0)
                                            webpage = sinfo.get("perma_url") or cand.get("url") or "https://www.jiosaavn.com"

                                            return Track(
                                                title=title,
                                                author=author,
                                                url=webpage,
                                                stream_url=dec_stream,
                                                duration=duration,
                                                thumbnail=thumbnail,
                                                requester=requester,
                                                is_autoplay=is_autoplay,
                                            )
        except Exception as e:
            logger.debug(f"JioSaavn search notice for '{query}': {e}")

        # Step 3: Relaxed modifier fallback ONLY if user did not specify explicit version keywords
        has_user_keyword = any(kw in query.lower() for kw in UNWANTED_VERSION_KEYWORDS)
        if not has_user_keyword:
            relaxed = re.sub(
                r"\b(?:8d(?:\s*audio)?|3d(?:\s*audio)?|16d|spatial\s*audio|lofi|lo-fi|slowed(?:\s*\+\s*reverb)?|reverb|mashup|sad|status|version|acoustic|unplugged|bass boosted|dholki mix|remix|full song|song|track|use headphones?)\b",
                "",
                query,
                flags=re.IGNORECASE,
            )
            relaxed = re.sub(r"\s+", " ", relaxed).strip()
            if relaxed and relaxed.lower() != query.lower():
                relaxed_track = await cls._extract_jiosaavn(relaxed, requester, is_autoplay)
                if relaxed_track:
                    return relaxed_track

        return None

    @staticmethod
    def _decrypt_saavn_url(encrypted_url: str, has_320kbps: bool = True) -> Optional[str]:
        """Decrypt JioSaavn media stream URL with reliable bitrate fallback."""
        try:
            enc_bytes = base64.b64decode(encrypted_url.strip())
            dec_bytes = _SAAVN_DES_CIPHER.decrypt(enc_bytes)
            url = dec_bytes.decode("utf-8").strip()
            if has_320kbps:
                return url.replace("_96.mp4", "_320.mp4").replace("_160.mp4", "_320.mp4")
            else:
                return url.replace("_96.mp4", "_160.mp4")
        except Exception:
            return None

    _SC_CLIENT_ID: Optional[str] = "pJaCCaoD8RMOSFmlbrbYQuyvkjP1fiES"
    _SC_CID_EXPIRE: float = 0.0

    @classmethod
    def invalidate_sc_client_id(cls, dead_id: Optional[str] = None) -> None:
        """Immediately invalidate dead SoundCloud Client ID and trigger refresh."""
        if dead_id is None or cls._SC_CLIENT_ID == dead_id:
            cls._SC_CLIENT_ID = None
            cls._SC_CID_EXPIRE = 0.0

    @classmethod
    async def _get_sc_client_id(cls, session: aiohttp.ClientSession, force: bool = False) -> str:
        """Fetch or refresh dynamic SoundCloud Client ID using reversed asset bundle inspection."""
        now = time.time()
        if not force and cls._SC_CLIENT_ID and now < cls._SC_CID_EXPIRE:
            return cls._SC_CLIENT_ID

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        }
        try:
            async with session.get("https://soundcloud.com", headers=headers, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                if resp.status == 200:
                    text = await resp.text()
                    script_urls = re.findall(r'<script[^>]+src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"', text)
                    # Check scripts in reverse order (asset bundles with client_id are always at the end)
                    for s_url in reversed(script_urls[-5:]):
                        try:
                            async with session.get(s_url, headers=headers, timeout=aiohttp.ClientTimeout(total=3)) as s_resp:
                                if s_resp.status == 200:
                                    s_text = await s_resp.text()
                                    m = re.search(r'client_id[:=]"?([a-zA-Z0-9]{32})"?', s_text)
                                    if m:
                                        cls._SC_CLIENT_ID = m.group(1)
                                        cls._SC_CID_EXPIRE = now + 86400.0
                                        return cls._SC_CLIENT_ID
                        except Exception:
                            continue
        except Exception as sc_err:
            logger.debug(f"SoundCloud client id discovery notice: {sc_err}")

        # Valid active fallback ID pool
        cls._SC_CLIENT_ID = "pJaCCaoD8RMOSFmlbrbYQuyvkjP1fiES"
        cls._SC_CID_EXPIRE = now + 3600.0
        return cls._SC_CLIENT_ID

    @classmethod
    async def _extract_soundcloud(
        cls,
        query: str,
        requester: str,
        is_autoplay: bool,
    ) -> Optional[Track]:
        """Search and extract direct audio stream from SoundCloud Worldwide catalog with multi-candidate resilience."""
        if not query:
            return None

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
        }

        try:
            async with aiohttp.ClientSession() as session:
                for attempt in range(2):
                    cid = await cls._get_sc_client_id(session, force=(attempt > 0))
                    encoded_q = urllib.parse.quote(query)

                    candidates_to_try = []
                    if "soundcloud.com/" in query:
                        resolve_url = f"https://api-v2.soundcloud.com/resolve?url={encoded_q}&client_id={cid}"
                        async with session.get(resolve_url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                            if resp.status == 401:
                                cls.invalidate_sc_client_id(cid)
                                continue
                            if resp.status == 200:
                                data = await resp.json()
                                if data.get("media"):
                                    candidates_to_try = [data]
                    else:
                        search_url = f"https://api-v2.soundcloud.com/search/tracks?q={encoded_q}&client_id={cid}&limit=10"
                        async with session.get(search_url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                            if resp.status == 401:
                                cls.invalidate_sc_client_id(cid)
                                continue
                            if resp.status != 200:
                                return None
                            data = await resp.json()
                            collection = data.get("collection", [])
                            if not collection:
                                return None

                            scored = []
                            for idx, it in enumerate(collection):
                                it_title = it.get("title") or ""
                                it_user = it.get("user", {}).get("username") or ""
                                it_dur = int((it.get("duration") or 0) / 1000)
                                sc = score_candidate(it_title, it_user, query, duration=it_dur, rank=idx)
                                scored.append((sc, it))

                            scored.sort(key=lambda x: x[0], reverse=True)
                            has_user_keyword = any(kw in query.lower() for kw in UNWANTED_VERSION_KEYWORDS)

                            for sc, candidate in scored:
                                if sc < 0 and not has_user_keyword:
                                    continue
                                candidates_to_try.append(candidate)

                            # If all were filtered out, still try the raw collection
                            if not candidates_to_try:
                                candidates_to_try = collection[:3]

                    # Loop through top candidates to extract a valid playable stream
                    for item in candidates_to_try[:4]:
                        raw_item_title = item.get("title") or query
                        title = clean_track_title(raw_item_title)
                        author = item.get("user", {}).get("username") or "SoundCloud Artist"
                        duration = int((item.get("duration") or 0) / 1000)

                        # Skip 30-second preview snippets (SoundCloud Go+ previews) if a longer track might exist
                        if duration <= 35 and len(candidates_to_try) > 1 and duration > 0:
                            # Check if next candidates have normal duration
                            longer_exists = any(int((c.get("duration") or 0)/1000) > 45 for c in candidates_to_try)
                            if longer_exists:
                                continue

                        thumbnail = item.get("artwork_url") or item.get("user", {}).get("avatar_url") or "https://cdn.discordapp.com/embed/avatars/0.png"
                        thumbnail = thumbnail.replace("-large", "-t500x500")
                        permalink = item.get("permalink_url") or "https://soundcloud.com"

                        media = item.get("media", {}).get("transcodings", [])
                        # Prioritize progressive, then HLS
                        sorted_transcodings = sorted(
                            media,
                            key=lambda x: 0 if x.get("format", {}).get("protocol") == "progressive" else 1
                        )

                        for t in sorted_transcodings:
                            ep = t.get("url")
                            if not ep:
                                continue
                            try:
                                async with session.get(f"{ep}?client_id={cid}", headers=headers, timeout=aiohttp.ClientTimeout(total=4)) as s_resp:
                                    if s_resp.status == 401:
                                        cls.invalidate_sc_client_id(cid)
                                        break
                                    if s_resp.status == 200:
                                        s_data = await s_resp.json()
                                        final_stream_url = s_data.get("url")
                                        if final_stream_url:
                                            return Track(
                                                title=title,
                                                author=author,
                                                url=permalink,
                                                stream_url=final_stream_url,
                                                duration=duration,
                                                thumbnail=thumbnail,
                                                requester=requester,
                                                is_autoplay=is_autoplay,
                                            )
                            except Exception:
                                continue

        except Exception as e:
            logger.debug("SoundCloud extract notice for '%s': %s", query, e)

        return None

    _SPOTIFY_TOKEN: Optional[str] = None
    _SPOTIFY_TOKEN_EXPIRES: float = 0.0

    @classmethod
    async def _get_spotify_token(cls, session: aiohttp.ClientSession) -> Optional[str]:
        """Obtain or refresh an official Spotify Web API OAuth token using Client Credentials."""
        cid = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
        secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
        if not cid or not secret:
            return None

        now = time.time()
        if cls._SPOTIFY_TOKEN and now < cls._SPOTIFY_TOKEN_EXPIRES - 60:
            return cls._SPOTIFY_TOKEN

        auth_str = f"{cid}:{secret}"
        b64_auth = base64.b64encode(auth_str.encode()).decode()
        headers = {
            "Authorization": f"Basic {b64_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {"grant_type": "client_credentials"}
        try:
            async with session.post(
                "https://accounts.spotify.com/api/token",
                headers=headers,
                data=data,
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    cls._SPOTIFY_TOKEN = payload.get("access_token")
                    cls._SPOTIFY_TOKEN_EXPIRES = now + float(payload.get("expires_in", 3600))
                    return cls._SPOTIFY_TOKEN
        except Exception as e:
            logger.debug(f"Spotify token request error: {e}")
        return None

    @classmethod
    async def resolve_short_url(cls, raw_url: str) -> str:
        """Unshorten mobile share links (spotify.link, spoti.fi, spotify.app.link) to canonical URLs."""
        clean = (raw_url or "").strip()
        if not clean or not any(dom in clean.lower() for dom in SPOTIFY_SHORT_DOMAINS):
            return clean

        now = time.time()
        cached = _SHORT_URL_CACHE.get(clean)
        if cached and now - cached[0] < _SHORT_URL_CACHE_TTL:
            return cached[1]

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
        }
        try:
            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.get(clean, allow_redirects=True, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    resolved = str(resp.url)
                    if resolved and resolved != clean:
                        if len(_SHORT_URL_CACHE) >= 500:
                            _SHORT_URL_CACHE.pop(next(iter(_SHORT_URL_CACHE)), None)
                        _SHORT_URL_CACHE[clean] = (now, resolved)
                        return resolved
        except Exception as e:
            logger.debug(f"Spotify short link redirect resolve notice: {e}")
        return clean

    @classmethod
    async def _fetch_spotify_title(cls, spotify_url: str) -> Optional[str]:
        """
        Extract track title and artist name from Spotify track URL.
        Uses official Spotify Web API if SPOTIFY_CLIENT_ID & SECRET configured in .env,
        with HTML scraper and oEmbed fallback.
        """
        # Follow short share redirects (spotify.link, spoti.fi, spotify.app.link) to canonical open.spotify.com URL
        spotify_url = await cls.resolve_short_url(spotify_url)

        track_m = re.search(r"spotify\.com/(?:intl-[a-zA-Z\-]+/)?track/([a-zA-Z0-9]+)", spotify_url)

        try:
            async with aiohttp.ClientSession() as session:
                # Tier 0: Official Spotify Web API (Ultra-fast, 100% accurate)
                if track_m:
                    sp_token = await cls._get_spotify_token(session)
                    if sp_token:
                        sp_api_url = f"https://api.spotify.com/v1/tracks/{track_m.group(1)}"
                        sp_headers = {"Authorization": f"Bearer {sp_token}"}
                        async with session.get(sp_api_url, headers=sp_headers, timeout=aiohttp.ClientTimeout(total=5)) as sp_resp:
                            if sp_resp.status == 200:
                                sp_data = await sp_resp.json()
                                t_name = sp_data.get("name") or ""
                                artists = ", ".join(a.get("name", "") for a in sp_data.get("artists", []) if a.get("name"))
                                if t_name and artists:
                                    return normalize_unicode_text(f"{t_name} {artists}")
                                elif t_name:
                                    return normalize_unicode_text(t_name)

                # Primary Fallback: Scrape Spotify HTML using Discordbot UA for full Title + Artist
                headers = {
                    "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                }
                async with session.get(
                    spotify_url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=5),
                    allow_redirects=True,
                ) as resp:
                    if resp.status == 200:
                        text = await resp.text()

                        # Pattern 1: <title>Title - song and lyrics by Artist | Spotify</title>
                        t_match = re.search(
                            r"<title>(.*?)\s*-\s*song (?:and|&amp;|&) lyrics by (.*?)\s*\|\s*Spotify</title>",
                            text,
                            re.IGNORECASE,
                        )
                        if t_match:
                            song_title = html.unescape(t_match.group(1)).strip()
                            song_artist = html.unescape(t_match.group(2)).strip()
                            if song_title and song_artist:
                                return normalize_unicode_text(f"{song_title} {song_artist}")

                        # Pattern 2: OpenGraph tags
                        og_title_m = re.search(r'<meta property="og:title" content="(.*?)"', text)
                        og_desc_m = re.search(r'<meta property="og:description" content="(.*?)"', text)
                        if og_title_m:
                            song_title = html.unescape(og_title_m.group(1)).strip()
                            song_artist = ""
                            if og_desc_m:
                                desc = html.unescape(og_desc_m.group(1)).strip()
                                parts = [p.strip() for p in re.split(r"[·•\-]", desc) if p.strip()]
                                if parts:
                                    song_artist = parts[0]
                            if song_title and song_artist and "spotify" not in song_artist.lower():
                                return normalize_unicode_text(f"{song_title} {song_artist}")
                            elif song_title and "spotify" not in song_title.lower():
                                return normalize_unicode_text(song_title)

                # Secondary Fallback: Spotify oEmbed API
                oembed_url = f"https://open.spotify.com/oembed?url={spotify_url}"
                async with session.get(oembed_url, timeout=aiohttp.ClientTimeout(total=4)) as o_resp:
                    if o_resp.status == 200:
                        text = await o_resp.text()
                        data = json.loads(text)
                        title = data.get("title", "")
                        return normalize_unicode_text(title.strip()) if title else None
        except Exception as e:
            logger.debug(f"Spotify metadata fetch error: {e}")
        return None

    @staticmethod
    def _parse_youtube_title(raw_title: str) -> str:
        """
        Intelligently parse YouTube video titles (especially Indian label titles)
        formatted like:
        'Tum Se Hi - Lyrical Video | Ankit Tiwari | Alia Bhatt | Adity Roy Kapur | Sanjay Dutt | Sadak 2'
        Extracts the clean song name and the primary singer/artist into an optimal search query.
        """
        if not raw_title:
            return ""
        clean = normalize_unicode_text(html.unescape(raw_title)).strip()
        chunks = [c.strip() for c in re.split(r"[|•]", clean) if c.strip()]
        if len(chunks) > 1:
            c0 = METADATA_NOISE_PATTERN.sub("", chunks[0])
            c0 = re.sub(r"[\(\[\{].*?[\)\]\}]", "", c0)
            c0 = re.sub(r"[\s\-:~]+$", "", c0).strip()

            chosen_artist = ""
            for c in chunks[1:]:
                c_clean = METADATA_NOISE_PATTERN.sub("", c).strip()
                c_clean = re.sub(r"[\(\[\{].*?[\)\]\}]", "", c_clean).strip()
                low = c_clean.lower()
                if not c_clean or any(tag in low for tag in [
                    "official", "video", "audio", "lyric", "gaana", "sony", "t-series",
                    "times music", "zeemusic", "tips", "speed records", "record", "records"
                ]):
                    continue
                chosen_artist = c_clean
                break

            if chosen_artist:
                return f"{c0} {chosen_artist}".strip()
            return c0.strip()

        cleaned = METADATA_NOISE_PATTERN.sub("", clean)
        cleaned = re.sub(r"[\(\[\{].*?[\)\]\}]", "", cleaned)
        cleaned = re.sub(r"[\s\-:~]+$", "", cleaned).strip()
        return cleaned

    @classmethod
    async def _resolve_canonical_query(cls, query: str) -> str:
        """Safe query pass-through without destructive web scraping."""
        return query.strip() if query else ""

    @staticmethod
    async def _fetch_youtube_title(youtube_url: str) -> Optional[str]:
        """Extract title and artist metadata from YouTube URL without streaming chunk blocks."""
        # official YouTube oEmbed protocol (Super fast, 100% unblocked on Cloud/Render)
        try:
            oembed_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(youtube_url)}&format=json"
            async with aiohttp.ClientSession() as session:
                async with session.get(oembed_url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status == 200:
                        text = await resp.text()
                        data = json.loads(text)
                        title = data.get("title") or ""
                        author = data.get("author_name") or ""
                        if title:
                            title = normalize_unicode_text(html.unescape(title))
                            if "- topic" in author.lower():
                                artist = re.sub(r"\s*-\s*Topic$", "", author, flags=re.IGNORECASE).strip()
                                if artist and artist.lower() not in title.lower():
                                    return f"{title.strip()} {artist}"
                            return title.strip()
        except Exception as e:
            logger.debug(f"YouTube oEmbed fetch error: {e}")

        # hTML scrape fallback for title tag
        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "en-US,en;q=0.9",
            }
            async with aiohttp.ClientSession() as session:
                async with session.get(youtube_url, headers=headers, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status == 200:
                        html_text = await resp.text()
                        m = re.search(r"<title>(.*?)</title>", html_text)
                        if m:
                            t = html.unescape(m.group(1))
                            t = re.sub(r"\s*-\s*YouTube$", "", t, flags=re.IGNORECASE).strip()
                            t = normalize_unicode_text(t)
                            if t:
                                return t
        except Exception as e:
            logger.debug(f"YouTube HTML scrape error: {e}")

        # fallback to flat yt-dlp extract
        try:
            def _get_title():
                opts = {
                    "quiet": True,
                    "no_warnings": True,
                    "extract_flat": True,
                    "socket_timeout": 8,
                    "extractor_args": {"youtube": {"player_client": ["android", "ios"]}},
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(youtube_url, download=False)
                    if info:
                        raw_t = info.get("title")
                        return normalize_unicode_text(raw_t) if raw_t else None
                return None

            return await asyncio.to_thread(_get_title)
        except Exception as e:
            logger.debug(f"YouTube title extract error: {e}")
        return None

    @classmethod
    async def extract_playlist(
        cls,
        url: str,
        requester: str = "DJ / AutoPlay",
    ) -> Optional[PlaylistResult]:
        """Unified playlist extraction for Spotify, YouTube, and SoundCloud."""
        clean_u = url.strip()
        if clean_u.startswith("<") and clean_u.endswith(">"):
            clean_u = clean_u[1:-1].strip()

        # spotify Playlist or Album (Do not fallback to yt-dlp to avoid DRM errors)
        if any(sp in clean_u.lower() for sp in ("spotify.com/", "spotify.link/", "spoti.fi/", "spotify.app.link/")):
            return await cls._extract_spotify_playlist(clean_u, requester=requester)

        # youTube Playlist
        if any(d in clean_u for d in ("youtube.com/", "youtu.be/", "music.youtube.com/")):
            pl_res = await asyncio.to_thread(cls._sync_extract_youtube_playlist, clean_u, requester)
            if pl_res and pl_res.tracks:
                return pl_res
            # Lavalink Fallback for YouTube Playlist
            try:
                import wavelink
                node_res = await asyncio.wait_for(wavelink.Playable.search(clean_u), timeout=8.0)
                if isinstance(node_res, wavelink.Playlist) and node_res.tracks:
                    pl_tracks = [
                        PlaylistTrackItem(
                            title=clean_track_title(p.title),
                            author=p.author or "YouTube",
                            query=f"{clean_track_title(p.title)} {p.author or ''}".strip(),
                            duration=int((p.length or 0) / 1000),
                            url=p.uri,
                        )
                        for p in node_res.tracks
                    ]
                    return PlaylistResult(
                        title=clean_track_title(node_res.name or "YouTube Playlist"),
                        author="YouTube",
                        url=clean_u,
                        tracks=pl_tracks,
                        thumbnail=node_res.tracks[0].artwork if node_res.tracks else None,
                        requester=requester,
                    )
            except Exception as e:
                logger.debug(f"Lavalink YouTube playlist fallback notice: {e}")
            return None

        # soundCloud / Generic Fallback via yt-dlp
        return await asyncio.to_thread(cls._sync_extract_youtube_playlist, clean_u, requester)

    @classmethod
    async def _extract_spotify_playlist(
        cls,
        url: str,
        requester: str = "DJ / AutoPlay",
    ) -> Optional[PlaylistResult]:
        """Extract tracks from a Spotify playlist or album using Official Web API (with pagination), spotifyscraper, and Embed fallback."""
        url = await cls.resolve_short_url(url)

        m = re.search(r"spotify\.com/(?:intl-[a-zA-Z\-]+/)?(playlist|album)/([a-zA-Z0-9]+)", url)
        if not m:
            return None
        entity_type, entity_id = m.group(1), m.group(2)
        embed_url = f"https://open.spotify.com/embed/{entity_type}/{entity_id}"

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

        def _append_api_items(raw_items: list[dict[str, Any]], out_tracks: List[PlaylistTrackItem]) -> None:
            for it in raw_items:
                trk = it.get("track") if entity_type == "playlist" else it
                if not trk or not trk.get("name"):
                    continue
                t_title = trk.get("name", "").strip()
                t_author = ", ".join(a.get("name", "") for a in trk.get("artists", []) if a.get("name"))
                dur_ms = int(trk.get("duration_ms") or 0)
                dur_sec = max(0, dur_ms // 1000)
                t_id = trk.get("id")
                t_url = f"https://open.spotify.com/track/{t_id}" if t_id else None
                q_str = f"{t_title} {t_author}".strip() if t_author else t_title
                out_tracks.append(PlaylistTrackItem(
                    title=t_title,
                    author=t_author or "Spotify Artist",
                    query=q_str,
                    duration=dur_sec,
                    url=t_url,
                ))

        # Tier 0: Official Spotify Web API with pagination (up to 500 tracks)
        try:
            async with aiohttp.ClientSession() as session:
                sp_token = await cls._get_spotify_token(session)
                if sp_token:
                    sp_api_url = f"https://api.spotify.com/v1/{entity_type}s/{entity_id}"
                    sp_headers = {"Authorization": f"Bearer {sp_token}"}
                    async with session.get(sp_api_url, headers=sp_headers, timeout=aiohttp.ClientTimeout(total=8)) as sp_resp:
                        if sp_resp.status == 200:
                            sp_data = await sp_resp.json()
                            pl_title = sp_data.get("name") or "Spotify Playlist"
                            pl_author = (
                                sp_data.get("owner", {}).get("display_name")
                                if entity_type == "playlist"
                                else ", ".join(a.get("name", "") for a in sp_data.get("artists", []))
                            )
                            images = sp_data.get("images") or []
                            thumbnail = images[0].get("url") if images else None

                            tracks_page = sp_data.get("tracks") or {}
                            tracks: List[PlaylistTrackItem] = []
                            _append_api_items(tracks_page.get("items") or [], tracks)

                            next_url = tracks_page.get("next")
                            max_pages = 5  # Cap at ~500 tracks to avoid multi-minute timeouts
                            page_idx = 0
                            while next_url and page_idx < max_pages and len(tracks) < 500:
                                page_idx += 1
                                try:
                                    async with session.get(
                                        next_url, headers=sp_headers, timeout=aiohttp.ClientTimeout(total=6)
                                    ) as pg_resp:
                                        if pg_resp.status != 200:
                                            break
                                        pg_data = await pg_resp.json()
                                        _append_api_items(pg_data.get("items") or [], tracks)
                                        next_url = pg_data.get("next")
                                except Exception:
                                    break

                            if tracks:
                                return PlaylistResult(
                                    title=clean_track_title(pl_title),
                                    author=pl_author or "Spotify",
                                    url=url,
                                    tracks=tracks[:500],
                                    thumbnail=thumbnail,
                                    requester=requester,
                                )
        except Exception as e:
            logger.debug(f"Spotify API playlist extraction notice: {e}")

        # Tier 1: spotifyscraper (Public scraper fallback when API keys unset or blocked)
        try:
            from spotify_scraper import SpotifyClient
            def _scrape_sync():
                with SpotifyClient() as client:
                    if entity_type == "album":
                        alb = client.get_album(url)
                        items = alb.tracks
                        t_name = alb.name
                        t_author = ", ".join(a.name for a in alb.artists)
                    else:
                        pl = client.get_playlist(url)
                        items = [it.track for it in pl.tracks]
                        t_name = pl.name
                        t_author = "Spotify"
                    res_tracks = []
                    for t in items:
                        t_title = t.name
                        t_art = ", ".join(a.name for a in t.artists) if hasattr(t, "artists") else ""
                        q_str = f"{t_title} {t_art}".strip() if t_art else t_title
                        res_tracks.append(PlaylistTrackItem(
                            title=t_title,
                            author=t_art or "Spotify Artist",
                            query=q_str,
                            duration=int(getattr(t, "duration_ms", 0) // 1000) if hasattr(t, "duration_ms") else 180,
                            url=getattr(t, "url", None),
                        ))
                    return t_name, t_author, res_tracks

            res = await asyncio.to_thread(_scrape_sync)
            if res and res[2]:
                pl_title, pl_author, tracks = res
                return PlaylistResult(
                    title=clean_track_title(pl_title),
                    author=pl_author,
                    url=url,
                    tracks=tracks,
                    thumbnail=None,
                    requester=requester,
                )
        except Exception as e:
            logger.debug(f"spotifyscraper extraction notice: {e}")

        # Tier 2: Spotify Embed HTML (__NEXT_DATA__) fallback
        try:
            html_text: Optional[str] = None
            async with aiohttp.ClientSession() as session:
                async with session.get(embed_url, headers=headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        html_text = await resp.text()

            if not html_text:
                return None

            next_data = re.search(r'<script\s+id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.DOTALL)
            if not next_data:
                return None

            data = json.loads(next_data.group(1))
            props = data.get("props", {}).get("pageProps", {})
            state = props.get("state", {}).get("data", {})
            entity = state.get("entity", {})
            if not entity:
                return None

            pl_title = entity.get("title") or entity.get("name") or "Spotify Playlist"
            pl_author = entity.get("subtitle") or "Spotify"
            raw_track_list = entity.get("trackList", [])
            if not raw_track_list:
                return None

            tracks: List[PlaylistTrackItem] = []
            for item in raw_track_list:
                if not item:
                    continue
                t_title = (item.get("title") or "").strip()
                t_author = (item.get("subtitle") or "").strip().replace("\xa0", " ")
                if not t_title:
                    continue

                duration_ms = int(item.get("duration") or 0)
                dur_sec = max(0, duration_ms // 1000)
                t_uri = item.get("uri") or ""
                t_url = f"https://open.spotify.com/track/{t_uri.split(':')[-1]}" if t_uri.startswith("spotify:track:") else None

                query_str = f"{t_title} {t_author}".strip() if t_author else t_title
                tracks.append(PlaylistTrackItem(
                    title=t_title,
                    author=t_author or "Spotify Artist",
                    query=query_str,
                    duration=dur_sec,
                    url=t_url,
                ))

            if not tracks:
                return None

            cover_art = entity.get("coverArt", {}).get("sources", [])
            thumbnail = cover_art[0].get("url") if cover_art else None

            return PlaylistResult(
                title=clean_track_title(pl_title),
                author=pl_author,
                url=url,
                tracks=tracks,
                thumbnail=thumbnail,
                requester=requester,
            )
        except Exception as e:
            logger.error(f"Spotify playlist extraction error: {e}")
            return None

    @classmethod
    def _sync_extract_youtube_playlist(
        cls,
        url: str,
        requester: str = "DJ / AutoPlay",
    ) -> Optional[PlaylistResult]:
        """Synchronous yt-dlp flat playlist extraction."""
        m = re.search(r"[?&]list=([a-zA-Z0-9_-]+)", url)
        list_id = m.group(1) if m else ""

        # YouTube Mixes (RD...), Radio playlists, or URLs with a specific watch?v= video:
        # DO NOT rewrite to /playlist?list= because YouTube blocks them with 'This playlist type is unviewable'.
        # Keep the original full URL intact!
        if list_id.startswith("RD") or "v=" in url or "/watch" in url:
            target_url = url
        elif list_id:
            target_url = f"https://www.youtube.com/playlist?list={list_id}"
        else:
            target_url = url

        ydl_opts = {
            "quiet": True,
            "extract_flat": True,
            "skip_download": True,
            "ignoreerrors": True,
            "playlistend": 50 if list_id.upper().startswith(("RD", "UL", "PU")) else 200,
            "socket_timeout": 12,
            "source_address": "0.0.0.0",
            "extractor_args": {
                "youtube": {
                    "player_client": ["android", "ios"],
                }
            },
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                if not info:
                    return None

                # Follow pointer if yt-dlp returned a playlist redirect URL
                if info.get("_type") == "url" and info.get("url"):
                    info = ydl.extract_info(info["url"], download=False)
                    if not info:
                        return None

                pl_title = info.get("title") or "YouTube Playlist"
                pl_author = info.get("uploader") or info.get("channel") or "YouTube"
                entries = info.get("entries") or []
                if not entries:
                    return None

                # Titles that indicate unavailable/deleted/private videos
                _SKIP_TITLES = {"[deleted video]", "[private video]", "[unavailable]"}

                tracks: List[PlaylistTrackItem] = []
                for e in entries:
                    if not e:
                        continue
                    v_id = e.get("id") or e.get("url")
                    v_title = e.get("title") or "Unknown Video"
                    v_author = e.get("uploader") or e.get("channel") or "YouTube Artist"
                    v_dur = int(e.get("duration") or 0)

                    if not v_id:
                        continue

                    # Skip deleted/private/unavailable videos — they cause consecutive failures
                    if v_title.strip().lower() in _SKIP_TITLES:
                        logger.debug(f"Skipping unavailable YouTube playlist entry: {v_title!r}")
                        continue

                    if str(v_id).startswith("http"):
                        v_url = str(v_id)
                    else:
                        v_url = f"https://www.youtube.com/watch?v={v_id}"

                    cl_title = clean_track_title(v_title)
                    tracks.append(PlaylistTrackItem(
                        title=cl_title,
                        author=v_author,
                        query=f"{cl_title} {v_author}".strip() or cl_title,
                        duration=v_dur,
                        url=v_url,
                    ))

                if not tracks:
                    return None

                thumbnails = info.get("thumbnails") or []
                thumb_url = thumbnails[-1].get("url") if thumbnails else None

                return PlaylistResult(
                    title=clean_track_title(pl_title),
                    author=pl_author,
                    url=url,
                    tracks=tracks,
                    thumbnail=thumb_url,
                    requester=requester,
                )
        except Exception as e:
            logger.error(f"YouTube playlist extraction error: {e}")
            return None
