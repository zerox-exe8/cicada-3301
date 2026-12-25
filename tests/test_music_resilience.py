from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from src.cogs.music._direct_voice import (
    DirectVoiceAdapter,
    extract_direct_track,
    resolve_direct_stream_url,
)
from src.cogs.music._extractor import NativeExtractor, is_playlist_url, pick_best_playable
from src.cogs.music._models import Track
from src.cogs.music._player import GuildPlayer
from src.cogs.music.music import Music
from src.core import lavalink as ll


def _fake_playable(title: str, author: str, uri: str, length_ms: int = 210_000, ident: str = "id1") -> SimpleNamespace:
    return SimpleNamespace(title=title, author=author, uri=uri, length=length_ms, artwork=None, identifier=ident)


def test_pick_best_playable_and_apple_deezer_playlist_detection() -> None:
    cands = [
        _fake_playable("Kesariya - Cover Version", "Random Singer", "https://ex/1"),
        _fake_playable("Kesariya", "Pritam, Arijit Singh", "https://ex/2"),
    ]
    picked = pick_best_playable(cands, "kesariya brahmastra", is_music_catalog=True)
    assert picked is cands[1]

    # Completely unrelated track is still rejected
    bad = [_fake_playable("Random Metal Song", "Unknown Band", "https://ex/3")]
    assert pick_best_playable(bad, "kesariya brahmastra", is_music_catalog=True) is None

    assert is_playlist_url("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") is True
    assert is_playlist_url("https://www.deezer.com/en/playlist/123456") is True
    assert is_playlist_url("https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd41148aaacabb233eb5eb") is True


@pytest.mark.asyncio
async def test_lavalink_parallel_ranking_prefers_dave_multisource_and_skips_dead() -> None:
    ll._node_cooldowns.clear()
    fake_cands = [
        ("http://dead-node.local:2334", "pw1"),
        ("http://weak-node.local:4333", "pw2"),
        ("http://dave-node.local:80", "pw3"),
    ]

    async def fake_score(uri: str, _pw: str, timeout: float = 4.5):
        if "dead-node" in uri:
            return False, 0, 9999.0, "websocket handshake timed out"
        if "weak-node" in uri:
            return True, 130, 800.0, "ready"
        return True, 240, 220.0, "ready"

    connected_uris: list[str] = []

    async def fake_pool_connect(nodes, client=None):
        n = nodes[0]
        connected_uris.append(n.uri)
        n._status = SimpleNamespace(name="CONNECTED")

    fake_connected_node = MagicMock()
    fake_connected_node.uri = "http://dave-node.local:80"
    fake_connected_node.status = ll.wavelink.NodeStatus.CONNECTED

    with (
        patch.object(ll, "candidates", return_value=fake_cands),
        patch.object(ll, "_score_node_capabilities", side_effect=fake_score),
        patch.object(ll, "check_websocket", new=AsyncMock(return_value=(True, "ok"))),
        patch.object(ll, "create_lavalink_node", return_value=fake_connected_node),
        patch.object(ll.wavelink.Pool, "connect", new=AsyncMock(side_effect=fake_pool_connect)),
        patch.object(ll, "probe_node", new=AsyncMock(return_value=True)),
    ):
        chosen = await ll.connect_lavalink_node(allow_discovery=False)

    assert chosen is fake_connected_node
    assert connected_uris == ["http://dave-node.local:80"]
    assert ll.is_node_in_cooldown("http://dead-node.local:2334") is True

    ll.report_node_failure(fake_connected_node, cooldown_seconds=30.0)
    assert ll.is_node_in_cooldown("http://dave-node.local:80") is True
    ll._node_cooldowns.clear()


@pytest.mark.asyncio
async def test_native_extractor_cascades_to_deezer_when_youtube_fails() -> None:
    from src.cogs.music._query_utils import _SEARCH_CACHE
    _SEARCH_CACHE.clear()

    deezer_track = _fake_playable("Die With A Smile", "Lady Gaga, Bruno Mars", "https://www.deezer.com/track/99")

    async def fake_search(query_str: str, *, source=None, node=None):
        if source == "dzsearch":
            return [deezer_track]
        return []

    with (
        patch("wavelink.Playable.search", new=AsyncMock(side_effect=fake_search)),
        patch.object(NativeExtractor, "_resolve_canonical_query", new=AsyncMock(return_value="Die With A Smile Lady Gaga")),
    ):
        trk = await NativeExtractor.extract("Die With A Smile Lady Gaga", requester="Tester")

    assert trk is not None
    assert trk.title == "Die With A Smile"
    assert trk._playable is deezer_track


@pytest.mark.asyncio
async def test_dave_4017_and_track_exception_rotate_node() -> None:
    bot = MagicMock()
    bot.custom_emojis = None
    bot._music_controller = None
    bot.wait_until_ready = AsyncMock()
    bot.add_view = MagicMock()
    cog = Music(bot)
    cog.agent.cog_unload()

    player = GuildPlayer(bot, MagicMock(id=555))
    player.current = Track(title="Song", author="Artist", url="https://ex/song")
    player.resync_active_session = AsyncMock(return_value=True)
    cog.controller.players[555] = player

    mock_node = SimpleNamespace(uri="http://old-non-dave.local:2333")
    payload = SimpleNamespace(
        player=SimpleNamespace(guild=SimpleNamespace(id=555, me=SimpleNamespace(voice=SimpleNamespace(channel=SimpleNamespace(id=77, name="vc")))), node=mock_node),
        code=4017,
    )

    with (
        patch("src.core.lavalink.report_node_failure") as mock_report,
        patch("src.cogs.music.music.create_tracked_task") as mock_task,
    ):
        await cog.on_wavelink_websocket_closed(payload)

    mock_report.assert_called_once_with(mock_node)
    mock_task.assert_called_once()
    coro = mock_task.call_args.args[0]
    await coro
    player.resync_active_session.assert_awaited_once()
    assert player.resync_active_session.call_args.kwargs["session_expired"] is True

    # 3 rapid track exceptions trigger node rotation when another candidate exists
    cog.agent.heal_node = AsyncMock(return_value=(True, "rotated"))
    exc_payload = SimpleNamespace(
        track=SimpleNamespace(title="Song"),
        exception="403 Forbidden",
        player=SimpleNamespace(guild=SimpleNamespace(id=555), node=mock_node),
    )
    with (
        patch("src.core.lavalink.candidates", return_value=[("http://old-non-dave.local:2333", "p1"), ("http://backup.local:80", "p2")]),
        patch("src.core.lavalink.is_node_in_cooldown", return_value=False),
        patch("src.core.lavalink.report_node_failure") as mock_rot_report,
        patch("src.cogs.music.music.create_tracked_task") as mock_rot_task,
    ):
        for _ in range(3):
            await cog.on_wavelink_track_exception(exc_payload)

    mock_rot_report.assert_called_with("http://old-non-dave.local:2333")
    assert mock_rot_task.call_count == 1
    await mock_rot_task.call_args.args[0]


@pytest.mark.asyncio
async def test_direct_dave_failsafe_adapter_playback_and_connect() -> None:
    with (
        patch("src.cogs.music._direct_voice._extract_ytdlp_info", new=AsyncMock(return_value={
            "title": "Fallback Song",
            "uploader": "Fallback Artist",
            "webpage_url": "https://example.com/watch?v=1",
            "url": "https://cdn.example.com/audio.opus",
            "duration": 185,
            "thumbnail": "https://cdn.example.com/thumb.jpg",
        })),
    ):
        trk = await extract_direct_track("Fallback Song", requester="Tester")
    assert trk is not None
    assert trk.stream_url == "https://cdn.example.com/audio.opus"
    assert await resolve_direct_stream_url(trk) == "https://cdn.example.com/audio.opus"

    # Connect voice falls back to DirectVoiceAdapter when all Lavalink nodes return None
    bot = MagicMock()
    bot.get_cog.return_value = None
    guild = MagicMock()
    guild.id = 808
    guild.voice_client = None
    guild.me = SimpleNamespace(voice=None)

    vc_mock = MagicMock(spec=discord.VoiceClient)
    vc_mock.is_connected.return_value = True
    vc_mock.is_playing.return_value = False
    vc_mock.is_paused.return_value = False
    vc_mock.channel = SimpleNamespace(id=909, name="General")

    channel = MagicMock()
    channel.id = 909
    channel.name = "General"
    channel.user_limit = 0
    channel.permissions_for.return_value = SimpleNamespace(connect=True, move_members=True)
    channel.connect = AsyncMock(return_value=vc_mock)

    player = GuildPlayer(bot, guild)
    with (
        patch("wavelink.Pool.get_node", return_value=None),
        patch("src.cogs.music._player.close_pool_nodes", new=AsyncMock()),
        patch("src.cogs.music._player.connect_lavalink_node", new=AsyncMock(return_value=None)),
    ):
        await player.connect_voice(channel)

    assert isinstance(player.voice_client, DirectVoiceAdapter)
    guild.voice_client = vc_mock
    assert player.is_connected is True

    with (
        patch("discord.FFmpegOpusAudio", return_value=MagicMock()),
        patch.object(player, "send_now_playing_card", new=AsyncMock()),
    ):
        ok = await player.play_track(trk)

    assert ok is True
    vc_mock.play.assert_called_once()
    vc_mock.is_playing.return_value = True
    await player.voice_client.pause(True)
    vc_mock.pause.assert_called_once()
    await player.voice_client.skip()
    await player.voice_client.disconnect()
    vc_mock.disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_extractor_skips_lavalink_cascade_immediately_when_no_node() -> None:
    import wavelink

    from src.cogs.music._query_utils import _SEARCH_CACHE

    _SEARCH_CACHE.clear()
    saavn_track = Track(
        title="Kesariya",
        author="Arijit Singh",
        url="https://www.jiosaavn.com/song/kesariya",
        stream_url="https://aac.saavncdn.com/test.mp4",
        duration=268,
    )
    search_mock = AsyncMock(side_effect=wavelink.InvalidNodeException("No nodes connected"))

    with (
        patch("wavelink.Playable.search", new=search_mock),
        patch.object(NativeExtractor, "_resolve_canonical_query", new=AsyncMock(return_value="kesariya")),
        patch.object(NativeExtractor, "_extract_jiosaavn", new=AsyncMock(return_value=saavn_track)),
    ):
        trk = await NativeExtractor.extract("kesariya", requester="Tester")

    assert trk is not None
    assert trk.stream_url == "https://aac.saavncdn.com/test.mp4"
    # Should bail on the very first InvalidNodeException instead of hammering all 6 sources
    assert search_mock.await_count == 1


@pytest.mark.asyncio
async def test_sentinel_and_music_agent_suppress_false_dm_when_direct_dave_ready() -> None:
    from src.cogs.music._agent import MusicAgent
    from src.core.lavalink import LavalinkUnavailable
    from src.sentinel.agent import KyroSentinel
    from src.sentinel.models import IncidentSeverity

    bot = MagicMock()
    bot.is_ready.return_value = True
    bot.get_cog.return_value = None
    bot.db = None

    agent = MusicAgent(bot, MagicMock())
    with (
        patch("wavelink.Pool.get_node", side_effect=Exception("empty")),
        patch("src.cogs.music._direct_voice.is_direct_engine_available", return_value=True),
    ):
        ok, msg = await agent.audio_engine_status()
    assert ok is True
    assert "Direct DAVE Engine ready" in msg

    sentinel = KyroSentinel(bot)
    sentinel._dispatch_developer_alert = AsyncMock()
    sentinel.heal_lavalink = AsyncMock(side_effect=LavalinkUnavailable("No reachable Lavalink node available."))

    with patch("src.cogs.music._direct_voice.is_direct_engine_available", return_value=True):
        await sentinel._trigger_lavalink_reconnect(reason="No node found in Wavelink Pool")

    inc = sentinel.incidents[-1]
    assert inc.resolved is True
    assert inc.severity == IncidentSeverity.WARNING
    assert inc.title == "Lavalink Standby (Direct DAVE Active)"
    sentinel._dispatch_developer_alert.assert_not_awaited()

    # If Direct DAVE Engine is also missing, alert MUST fire as CRITICAL + unresolved
    with patch("src.cogs.music._direct_voice.is_direct_engine_available", return_value=False):
        await sentinel._trigger_lavalink_reconnect(reason="No node found in Wavelink Pool")

    crit_inc = sentinel.incidents[-1]
    assert crit_inc.resolved is False
    assert crit_inc.severity == IncidentSeverity.CRITICAL
    assert crit_inc.title == "Lavalink Node Unreachable"


@pytest.mark.asyncio
async def test_native_extractor_parallel_fallback_beats_slow_source() -> None:
    import asyncio
    import time

    from src.cogs.music._query_utils import _SEARCH_CACHE

    _SEARCH_CACHE.clear()
    fast_track = _fake_playable("Tum Hi Ho", "Arijit Singh", "https://www.deezer.com/track/42")

    async def fake_search(query_str: str, *, source=None, node=None):
        if source == ll.wavelink.TrackSource.YouTubeMusic:
            return []
        if source == "dzsearch":
            await asyncio.sleep(0.02)
            return [fast_track]
        # Other fallback sources hang longer than test budget
        await asyncio.sleep(2.5)
        return []

    t0 = time.monotonic()
    with (
        patch("wavelink.Playable.search", new=AsyncMock(side_effect=fake_search)),
        patch.object(NativeExtractor, "_resolve_canonical_query", new=AsyncMock(return_value="Tum Hi Ho")),
    ):
        trk = await NativeExtractor.extract("Tum Hi Ho", requester="Tester")
    elapsed = time.monotonic() - t0

    assert trk is not None
    assert trk.title == "Tum Hi Ho"
    assert trk._playable is fast_track
    # Parallel race must return immediately and cancel slow sources instead of waiting 2.5s+
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_lavalink_skips_redundant_ws_check_after_parallel_score() -> None:
    ll._node_cooldowns.clear()
    fake_cands = [
        ("http://node-a.local:2333", "pw1"),
        ("http://node-b.local:2333", "pw2"),
    ]

    async def fake_score(uri: str, _pw: str, timeout: float = 8.0):
        if "node-a" in uri:
            return True, 200, 100.0, "ready"
        return True, 120, 400.0, "ready"

    async def fake_pool_connect(nodes, client=None):
        nodes[0]._status = SimpleNamespace(name="CONNECTED")

    fake_node = MagicMock()
    fake_node.uri = "http://node-a.local:2333"
    fake_node.status = ll.wavelink.NodeStatus.CONNECTED
    ws_check_mock = AsyncMock(return_value=(True, "ok"))

    with (
        patch.object(ll, "candidates", return_value=fake_cands),
        patch.object(ll, "_score_node_capabilities", side_effect=fake_score),
        patch.object(ll, "check_websocket", new=ws_check_mock),
        patch.object(ll, "create_lavalink_node", return_value=fake_node),
        patch.object(ll.wavelink.Pool, "connect", new=AsyncMock(side_effect=fake_pool_connect)),
        patch.object(ll, "probe_node", new=AsyncMock(return_value=True)),
    ):
        chosen = await ll.connect_lavalink_node(allow_discovery=False)

    assert chosen is fake_node
    ws_check_mock.assert_not_awaited()
    ll._node_cooldowns.clear()


@pytest.mark.asyncio
async def test_execute_play_does_not_block_on_analytics_db_write() -> None:
    import asyncio

    from src.cogs.music._commands.play import execute_play

    events: list[str] = []
    db_gate = asyncio.Event()

    async def slow_record_play(**_kwargs):
        events.append("analytics_start")
        await db_gate.wait()
        events.append("analytics_done")

    async def fast_play_track(track, message_to_edit=None):
        events.append("play_track_called")
        db_gate.set()
        return True

    fake_track = Track(title="Fast Song", author="Artist", url="https://ex/fast", duration=180)
    fake_player = MagicMock()
    fake_player.is_connected = True
    fake_player.is_playing = False
    fake_player.is_paused = False
    fake_player.voice_client = MagicMock(channel=SimpleNamespace(id=10))
    fake_player.play_track = AsyncMock(side_effect=fast_play_track)
    fake_player.cancel_empty_vc_timer = MagicMock()

    cog = MagicMock()
    cog.bot.get_cog.return_value = None
    cog.controller.get_or_create_player.return_value = fake_player
    cog.analytics.record_play = AsyncMock(side_effect=slow_record_play)

    vc_ch = SimpleNamespace(id=10)
    author = MagicMock(spec=discord.Member)
    author.id = 123
    author.display_name = "Tester"
    author.voice = SimpleNamespace(channel=vc_ch)
    fake_player.voice_client.channel = vc_ch

    ctx = MagicMock()
    ctx.interaction = None
    ctx.guild = MagicMock(id=456)
    ctx.guild.me = MagicMock(voice=SimpleNamespace(channel=vc_ch))
    ctx.author = author
    ctx.channel = MagicMock()
    ctx.typing = MagicMock(return_value=asyncio.sleep(0))

    with (
        patch("src.cogs.music._commands.play.send_container_response", new=AsyncMock(return_value=MagicMock())),
        patch("src.cogs.music._commands.play.NativeExtractor.extract", new=AsyncMock(return_value=fake_track)),
    ):
        await execute_play(cog, ctx, "Fast Song")

    assert "play_track_called" in events
    fake_player.play_track.assert_awaited_once()


@pytest.mark.asyncio
async def test_lavalink_race_fastest_nodes_does_not_wait_for_dead_node() -> None:
    import asyncio
    import time

    async def fake_score(uri: str, _pw: str, timeout: float = 4.5):
        if "fast" in uri:
            await asyncio.sleep(0.02)
            return True, 240, 20.0, "ready"
        # Dead/slow node hangs far past the grace window
        await asyncio.sleep(2.5)
        return False, 0, 9999.0, "timeout"

    t0 = time.monotonic()
    with patch.object(ll, "_score_node_capabilities", side_effect=fake_score):
        alive, _ = await ll._race_fastest_nodes(
            [("http://dead.local:2333", "pw"), ("http://fast.local:2333", "pw")],
            timeout=4.0,
            grace_seconds=0.1,
        )
    elapsed = time.monotonic() - t0

    assert len(alive) == 1
    assert alive[0][2][0] == "http://fast.local:2333"
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_probe_node_ttl_cache_avoids_redundant_rest_calls() -> None:
    ll._node_probe_ok_until.clear()
    fake_resp = MagicMock()
    fake_resp.status = 200
    fake_resp.read = AsyncMock(return_value=b"")
    fake_resp.__aenter__ = AsyncMock(return_value=fake_resp)
    fake_resp.__aexit__ = AsyncMock(return_value=False)

    fake_session = MagicMock()
    fake_session.closed = False
    fake_session.get = MagicMock(return_value=fake_resp)

    fake_node = MagicMock()
    fake_node.uri = "http://cached-node.local:2333"
    fake_node.session_id = "sess1"
    fake_node._session = fake_session
    fake_node.headers = {}

    assert await ll.probe_node(fake_node) is True
    assert await ll.probe_node(fake_node) is True
    # Second call within TTL must use cache (1 network call total)
    assert fake_session.get.call_count == 1
    # force_fresh bypasses cache
    assert await ll.probe_node(fake_node, force_fresh=True) is True
    assert fake_session.get.call_count == 2
    ll._node_probe_ok_until.clear()


@pytest.mark.asyncio
async def test_native_extractor_jiosaavn_cuts_off_hung_lavalink_search() -> None:
    import asyncio
    import time

    from src.cogs.music._query_utils import _SEARCH_CACHE

    _SEARCH_CACHE.clear()
    saavn_track = Track(
        title="Kesariya",
        author="Arijit Singh",
        url="https://www.jiosaavn.com/song/kesariya",
        stream_url="https://aac.saavncdn.com/kesariya_320.mp4",
        duration=268,
    )

    async def slow_lavalink(query_str: str, *, source=None, node=None):
        if source == ll.wavelink.TrackSource.YouTubeMusic:
            await asyncio.sleep(5.0)
            return []
        # Stream URL resolution succeeds quickly
        if str(query_str).startswith("http"):
            return [_fake_playable("Kesariya", "Arijit Singh", str(query_str))]
        await asyncio.sleep(5.0)
        return []

    async def fast_saavn(q: str, requester: str, is_autoplay: bool):
        await asyncio.sleep(0.05)
        return saavn_track

    t0 = time.monotonic()
    with (
        patch("wavelink.Playable.search", new=AsyncMock(side_effect=slow_lavalink)),
        patch.object(NativeExtractor, "_resolve_canonical_query", new=AsyncMock(return_value="kesariya")),
        patch.object(NativeExtractor, "_extract_jiosaavn", new=AsyncMock(side_effect=fast_saavn)),
    ):
        trk = await NativeExtractor.extract("kesariya", requester="Tester")
    elapsed = time.monotonic() - t0

    assert trk is not None
    assert trk.stream_url == "https://aac.saavncdn.com/kesariya_320.mp4"
    # Must cut off hung 5s Lavalink search right after grace window (~1.0s), NOT wait 5s-12s!
    assert elapsed < 1.6


@pytest.mark.asyncio
async def test_native_extractor_trips_429_circuit_breaker_and_returns_jiosaavn() -> None:
    import wavelink

    from src.cogs.music._query_utils import _SEARCH_CACHE

    _SEARCH_CACHE.clear()
    ll._node_rate_limited_until.clear()
    ll._node_cooldowns.clear()

    fake_node = SimpleNamespace(uri="http://rl-node.local:80")
    saavn_track = Track(
        title="Satranga",
        author="Arijit Singh",
        url="https://www.jiosaavn.com/song/satranga",
        stream_url="https://aac.saavncdn.com/satranga_320.mp4",
        duration=271,
    )
    search_mock = AsyncMock(side_effect=wavelink.NodeException(status=429))

    with (
        patch("wavelink.Pool.get_node", return_value=fake_node),
        patch("wavelink.Playable.search", new=search_mock),
        patch.object(NativeExtractor, "_resolve_canonical_query", new=AsyncMock(return_value="satranga")),
        patch.object(NativeExtractor, "_extract_jiosaavn", new=AsyncMock(return_value=saavn_track)),
    ):
        trk1 = await NativeExtractor.extract("satranga", requester="Tester")
        assert trk1 is not None
        assert trk1.stream_url == "https://aac.saavncdn.com/satranga_320.mp4"
        assert ll.is_node_rate_limited(fake_node) is True
        first_calls = search_mock.await_count
        assert first_calls == 1

        # Second search while 429 cooldown is active must NOT touch Lavalink at all!
        _SEARCH_CACHE.clear()
        trk2 = await NativeExtractor.extract("satranga", requester="Tester")
        assert trk2 is not None
        assert search_mock.await_count == first_calls

    ll._node_rate_limited_until.clear()
    ll._node_cooldowns.clear()
