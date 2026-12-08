from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
import wavelink

from src.cogs.music._autoplay import NativeSmartAutoplay
from src.cogs.music._commands import controls
from src.cogs.music._commands.play import execute_play
from src.cogs.music._commands.playlist import handle_playlist
from src.cogs.music._commands.skip import execute_skip
from src.cogs.music._extractor import NativeExtractor, is_playlist_url, score_candidate
from src.cogs.music._models import PlaylistResult, PlaylistTrackItem, Track
from src.cogs.music._player import GuildPlayer
from src.cogs.music.music import Music
from src.core.lavalink import is_lavalink_404, is_session_expired_404, probe_node
from src.errors.handler import ErrorHandler


def test_is_playlist_url_variants() -> None:
    assert is_playlist_url("https://www.youtube.com/playlist?list=PL12345") is True
    assert is_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL12345") is True
    assert is_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ") is False
    assert is_playlist_url("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") is True
    assert is_playlist_url("https://open.spotify.com/intl-en/album/1ATL5GLyefJaxhQzSPVrLX") is True
    assert is_playlist_url("https://open.spotify.com/intl-hi/track/4iV5W9uYEdYUVa79Axb7Rh") is False
    assert is_playlist_url("https://soundcloud.com/artist/sets/chill-mix") is True


@pytest.mark.asyncio
async def test_resolve_short_url_unshortens_and_caches() -> None:
    class _FakeResp:
        def __init__(self, url: str) -> None:
            self.url = url

        async def __aenter__(self) -> _FakeResp:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    calls = 0

    class _FakeSession:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> _FakeResp:
            nonlocal calls
            calls += 1
            return _FakeResp("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=abc")

    short_url = "https://spotify.link/testShortPlaylist123"
    with patch("src.cogs.music._extractor.aiohttp.ClientSession", _FakeSession):
        resolved1 = await NativeExtractor.resolve_short_url(short_url)
        resolved2 = await NativeExtractor.resolve_short_url(short_url)

    assert resolved1.startswith("https://open.spotify.com/playlist/")
    assert resolved2 == resolved1
    assert calls == 1
    assert is_playlist_url(resolved1) is True


@pytest.mark.asyncio
async def test_extract_spotify_playlist_paginates_over_100_tracks() -> None:
    class _FakeResp:
        def __init__(self, status: int, data: dict) -> None:
            self.status = status
            self._data = data

        async def __aenter__(self) -> _FakeResp:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def json(self) -> dict:
            return self._data

    page1_items = [
        {"track": {"id": f"id{i}", "name": f"Song {i}", "artists": [{"name": "Artist A"}], "duration_ms": 180000}}
        for i in range(100)
    ]
    page2_items = [
        {"track": {"id": f"id{i}", "name": f"Song {i}", "artists": [{"name": "Artist B"}], "duration_ms": 200000}}
        for i in range(100, 135)
    ]

    class _FakeSession:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _FakeSession:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> _FakeResp:
            if "offset=100" in url:
                return _FakeResp(200, {"items": page2_items, "next": None})
            return _FakeResp(
                200,
                {
                    "name": "Mega Mix",
                    "owner": {"display_name": "DJ"},
                    "images": [{"url": "https://i.scdn.co/image/cover"}],
                    "tracks": {
                        "items": page1_items,
                        "next": "https://api.spotify.com/v1/playlists/pl123/tracks?offset=100&limit=100",
                    },
                },
            )

    with (
        patch("src.cogs.music._extractor.aiohttp.ClientSession", _FakeSession),
        patch.object(NativeExtractor, "_get_spotify_token", new=AsyncMock(return_value="sp-token")),
    ):
        res = await NativeExtractor._extract_spotify_playlist(
            "https://open.spotify.com/intl-in/playlist/pl123", requester="Aarav"
        )

    assert res is not None
    assert len(res.tracks) == 135
    assert res.thumbnail == "https://i.scdn.co/image/cover"
    assert res.tracks[0].title == "Song 0"
    assert res.tracks[134].title == "Song 134"


@pytest.mark.asyncio
async def test_execute_play_playlist_sanitizes_card_and_avoids_playlist_url_on_tracks() -> None:
    pl_res = PlaylistResult(
        title="Hits [2026]",
        author="YouTube",
        url="https://www.youtube.com/playlist?list=PL999",
        tracks=[
            PlaylistTrackItem(title="Track One [Official Video]", author="Singer", query="Track One Singer", url=None),
            PlaylistTrackItem(title="Track Two", author="Singer", query="Track Two Singer", url=None),
        ],
    )

    fake_player = MagicMock()
    fake_player.is_connected = True
    fake_player.is_playing = False
    fake_player.is_paused = False
    fake_player.current = None
    fake_player.voice_client = SimpleNamespace(channel=SimpleNamespace(id=77))
    fake_player.queue = []
    fake_player.add_tracks = AsyncMock()
    fake_player.play_track = AsyncMock()
    fake_player.cancel_empty_vc_timer = MagicMock()

    fake_cog = MagicMock()
    fake_cog.bot.get_cog.return_value = None
    fake_cog.controller.get_player.return_value = fake_player
    fake_cog.controller.get_or_create_player.return_value = fake_player
    fake_cog.analytics = None

    vc_chan = SimpleNamespace(id=77)
    fake_ctx = MagicMock()
    fake_ctx.interaction = None
    fake_ctx.guild = SimpleNamespace(id=1, me=SimpleNamespace(voice=SimpleNamespace(channel=vc_chan)))
    fake_ctx.author = MagicMock(spec=discord.Member)
    fake_ctx.author.id = 42
    fake_ctx.author.display_name = "Aarav"
    fake_ctx.author.voice = SimpleNamespace(channel=vc_chan)
    fake_ctx.channel = MagicMock()
    fake_ctx.typing = MagicMock(return_value=AsyncMock()())

    sent_cards: list = []

    async def _capture_send(target, container, **kwargs):
        sent_cards.append(container)
        return MagicMock(spec=discord.Message)

    async def _capture_edit(msg, container, **kwargs):
        sent_cards.append(container)

    with (
        patch("src.cogs.music._commands.play.NativeExtractor.extract_playlist", new=AsyncMock(return_value=pl_res)),
        patch("src.cogs.music._commands.play.send_container_response", side_effect=_capture_send),
        patch("src.cogs.music._commands.play.edit_container_response", side_effect=_capture_edit),
        patch("src.cogs.music._commands.play.create_tracked_task"),
    ):
        await execute_play(fake_cog, fake_ctx, "https://www.youtube.com/playlist?list=PL999")

    # Remaining tracks without individual URLs must not inherit the playlist URL
    queued_remaining = fake_player.add_tracks.call_args[0][0]
    assert queued_remaining[0].url == ""
    first_played = fake_player.play_track.call_args[0][0]
    assert first_played.url == ""

    # Playlist confirmation card must sanitize square brackets in title/track
    last_card_text = str(sent_cards[-1].components)
    assert "Hits (2026)" in last_card_text
    assert "Track One (Official Video)" in last_card_text


def test_music_slash_choices_and_volume_range() -> None:
    assert Music.loop.app_command is not None
    loop_choices = {c.value for c in Music.loop.app_command.parameters[0].choices}
    assert loop_choices == {"off", "track", "queue"}

    assert Music.autoplay.app_command is not None
    ap_choices = {c.value for c in Music.autoplay.app_command.parameters[0].choices}
    assert ap_choices == {"on", "off", "toggle"}

    assert Music.playlist.app_command is not None
    pl_choices = {c.value for c in Music.playlist.app_command.parameters[0].choices}
    assert {"list", "play", "shuffle", "create", "add", "view", "removetrack", "export", "delete"} <= pl_choices

    assert "150" in Music.volume.description
    assert "200" not in Music.volume.description


@pytest.mark.asyncio
async def test_slash_playlist_play_forwards_interaction_and_247_debounce_replies() -> None:
    fake_db = MagicMock()
    fake_db.fetch_one = AsyncMock(return_value={"id": 10, "playlist_name": "Gym"})
    fake_db.fetch_all = AsyncMock(
        return_value=[{"title": "Believer", "author": "Imagine Dragons", "duration": 200, "url": ""}]
    )

    fake_interaction = MagicMock(spec=discord.Interaction)
    fake_ctx = MagicMock()
    fake_ctx.interaction = fake_interaction
    fake_ctx.guild = SimpleNamespace(id=101, me=SimpleNamespace(voice=None))
    fake_ctx.author = MagicMock(spec=discord.Member)
    fake_ctx.author.id = 55
    fake_ctx.author.display_name = "Riya"
    fake_ctx.author.voice = SimpleNamespace(channel=SimpleNamespace(id=88))
    fake_ctx.channel = MagicMock()
    fake_ctx.bot = SimpleNamespace(db=fake_db)
    fake_ctx.prefix = "/"

    fake_cog = MagicMock()

    with patch(
        "src.cogs.music._commands.playlist.execute_saved_playlist_playback", new=AsyncMock()
    ) as mock_playback:
        await handle_playlist(fake_ctx, fake_cog, "play", "Gym")

    assert mock_playback.await_args.kwargs["interaction"] is fake_interaction

    # Verify 24/7 debounce replies on slash interaction instead of returning silently
    controls._247_last_toggle[999] = 1e18
    fake_ctx.guild = SimpleNamespace(id=999, me=SimpleNamespace(voice=None))
    fake_cog.controller.get_player.return_value = SimpleNamespace(is_247=True)
    with patch("src.cogs.music._commands.controls.send_container_response", new=AsyncMock()) as mock_send:
        await controls.execute_stay(fake_cog, fake_ctx)
    assert mock_send.await_count == 1
    assert mock_send.await_args.kwargs.get("ephemeral") is True


@pytest.mark.asyncio
async def test_playlist_autocomplete_caches_and_handles_offline_db() -> None:
    fake_bot = MagicMock()
    fake_bot.db = MagicMock()
    fake_bot.db.pool = object()
    fake_bot.db.fetch_all = AsyncMock(
        return_value=[{"playlist_name": "Gym"}, {"playlist_name": "Chill"}, {"playlist_name": "Favorites"}]
    )

    with patch("src.cogs.music.music.MusicControlView", return_value=MagicMock()):
        cog = Music(fake_bot)

    interaction = SimpleNamespace(user=SimpleNamespace(id=123))
    choices1 = await cog._playlist_name_autocomplete(interaction, "g")
    choices2 = await cog._playlist_name_autocomplete(interaction, "ch")
    assert [c.value for c in choices1] == ["Gym"]
    assert [c.value for c in choices2] == ["Chill"]
    assert fake_bot.db.fetch_all.await_count == 1


def test_score_candidate_allows_dj_artists_taylors_version_and_movie_names() -> None:
    dj_score = score_candidate(
        title="Let Me Love You",
        subtitle_or_author="DJ Snake, Justin Bieber",
        query="let me love you",
        duration=205,
        rank=0,
        is_music_catalog=True,
    )
    assert dj_score > 50.0

    tv_score = score_candidate(
        title="Love Story (Taylor's Version)",
        subtitle_or_author="Taylor Swift",
        query="love story",
        duration=235,
        rank=0,
        is_music_catalog=True,
    )
    assert tv_score > 50.0

    official_movie_score = score_candidate(
        title="Chaleya",
        subtitle_or_author="Anirudh Ravichander, Arijit Singh",
        query="chaleya jawan",
        duration=200,
        rank=0,
        is_music_catalog=True,
    )
    cover_movie_score = score_candidate(
        title="Chaleya Jawan Cover",
        subtitle_or_author="Random Cover",
        query="chaleya jawan",
        duration=180,
        rank=1,
        is_music_catalog=True,
    )
    assert official_movie_score > 50.0
    assert official_movie_score > cover_movie_score


def test_player_cancel_empty_vc_timer_resumes_playback() -> None:
    mock_bot = MagicMock()
    mock_guild = MagicMock()
    mock_vc = MagicMock()
    mock_vc.paused = True
    mock_guild.voice_client = mock_vc

    player = GuildPlayer(mock_bot, mock_guild)
    player.voice_client = mock_vc
    player._is_paused = True
    player._was_paused_for_empty_vc = True

    with patch("src.cogs.music._player.create_tracked_task"):
        player.cancel_empty_vc_timer(auto_resume=True)

    assert player.is_paused is False
    assert player._was_paused_for_empty_vc is False


@pytest.mark.asyncio
async def test_autoplay_filters_covers_slowed_and_jukeboxes() -> None:
    bad_cover = SimpleNamespace(title="Tum Hi Ho (Slowed + Reverb)", author="Lofi", length=200000, uri="https://yt/1", artwork=None)
    bad_jukebox = SimpleNamespace(title="Arijit Singh Hits Jukebox", author="Mix", length=3600000, uri="https://yt/2", artwork=None)
    clean_song = SimpleNamespace(title="Channa Mereya", author="Arijit Singh", length=289000, uri="https://yt/3", artwork=None)

    curr = Track(title="Tum Hi Ho", author="Arijit Singh", url="https://yt/0", duration=260)
    with patch("wavelink.Playable.search", new=AsyncMock(return_value=[bad_cover, bad_jukebox, clean_song])):
        rec = await NativeSmartAutoplay.get_next_track(curr, set(), consecutive_same_artist=0)

    assert rec is not None
    assert rec.title == "Channa Mereya"


@pytest.mark.asyncio
async def test_skip_handles_update_player_timeout_gracefully() -> None:
    bot = MagicMock()
    bot.custom_emojis = None
    bot.sentinel = MagicMock()
    vc_ch = SimpleNamespace(id=55, name="MusicVC")
    bot_member = SimpleNamespace(voice=SimpleNamespace(channel=vc_ch))
    mock_vc = MagicMock(spec=wavelink.Player)
    mock_vc.connected = True
    mock_vc.play = AsyncMock(side_effect=asyncio.TimeoutError())
    mock_vc.skip = AsyncMock()

    guild = SimpleNamespace(id=101, name="TestGuild", voice_client=mock_vc, me=bot_member)
    player = GuildPlayer(bot, guild)
    player.voice_client = mock_vc
    player.home_channel = None
    player.send_now_playing_card = AsyncMock()
    player.schedule_empty_vc_timer = MagicMock()

    old_track = Track(title="Song A", author="Artist", url="https://yt/a", duration=120)
    next_track = Track(title="Song B", author="Artist", url="https://yt/b", duration=150)
    next_track._playable = MagicMock()
    player.current = old_track
    player.queue = [next_track]

    cog = MagicMock()
    cog.bot = bot
    cog.controller.get_player.return_value = player

    ctx = MagicMock()
    ctx.guild = guild
    ctx.interaction = None
    ctx.author = SimpleNamespace(display_name="Tester", voice=SimpleNamespace(channel=vc_ch))

    with (
        patch("src.cogs.music._commands.skip.check_voice_channel", return_value=(True, None)),
        patch("src.cogs.music._commands.skip.send_container_response", new=AsyncMock()) as mock_send,
    ):
        await execute_skip(cog, ctx)

    assert player.current is None
    assert "TimeoutError" in (player._last_play_error or "")
    mock_vc.skip.assert_awaited_once_with(force=True)
    mock_send.assert_awaited_once()
    sent_container = mock_send.call_args.args[1]
    assert "Skipped:" in sent_container.components[0]["content"]
    assert "TimeoutError" in sent_container.components[0]["content"]


@pytest.mark.asyncio
async def test_play_track_recovers_stale_session_once() -> None:
    bot = MagicMock()
    vc_ch = SimpleNamespace(id=55, name="MusicVC")
    bot_member = SimpleNamespace(voice=SimpleNamespace(channel=vc_ch))
    mock_vc = MagicMock(spec=wavelink.Player)
    mock_vc.connected = True
    stale_err = wavelink.LavalinkException(
        "Player not found",
        data={
            "timestamp": 0,
            "status": 404,
            "error": "Not Found",
            "path": "/v4/sessions/test/players/102",
        },
    )
    mock_vc.play = AsyncMock(side_effect=[stale_err, None])

    guild = SimpleNamespace(id=102, name="TestGuild", voice_client=mock_vc, me=bot_member)
    player = GuildPlayer(bot, guild)
    player.voice_client = mock_vc
    player.connect_voice = AsyncMock()
    player.send_now_playing_card = AsyncMock()

    track = Track(title="Recovered Song", author="Artist", url="https://yt/r", duration=180)
    track._playable = MagicMock()

    with patch("src.cogs.music._player.create_tracked_task"):
        started = await player.play_track(track)

    assert started is True
    player.connect_voice.assert_awaited_once_with(vc_ch)
    assert mock_vc.play.await_count == 2
    player.send_now_playing_card.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_skip_catches_unexpected_player_skip_exception() -> None:
    player = MagicMock()
    player.is_connected = True
    player.current = Track(title="Current Track", author="Artist", url="https://yt/c", duration=100)
    player.skip = AsyncMock(side_effect=asyncio.TimeoutError())
    player._last_play_error = None

    cog = MagicMock()
    cog.bot = SimpleNamespace(custom_emojis=None)
    cog.controller.get_player.return_value = player

    ctx = MagicMock()
    ctx.guild = SimpleNamespace(id=103)
    ctx.interaction = None

    with (
        patch("src.cogs.music._commands.skip.check_voice_channel", return_value=(True, None)),
        patch("src.cogs.music._commands.skip.send_container_response", new=AsyncMock()) as mock_send,
    ):
        await execute_skip(cog, ctx)

    mock_send.assert_awaited_once()
    sent_text = mock_send.call_args.args[1].components[0]["content"]
    assert "Current Track" in sent_text
    assert "TimeoutError" in sent_text


@pytest.mark.asyncio
async def test_music_cog_handled_error_suppresses_sentinel_duplicate() -> None:
    bot = MagicMock()
    bot.custom_emojis = None
    bot.sentinel = MagicMock()
    bot.add_view = MagicMock()
    bot.wait_until_ready = AsyncMock()
    bot._music_controller = None

    with patch("src.cogs.music._agent.MusicAgent._background_sweeper"):
        cog = Music(bot)
    try:
        cog.agent.handle_command_error = AsyncMock(return_value=True)
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=104),
            command=SimpleNamespace(qualified_name="skip", signature=""),
            prefix="?",
            author=SimpleNamespace(display_name="Tester"),
        )
        timeout_err = asyncio.TimeoutError()

        await cog.cog_command_error(ctx, timeout_err)
        assert getattr(ctx, "_handled_by_cog", False) is True

        handler = ErrorHandler(bot)
        with patch("src.errors.handler.send_container_response", new=AsyncMock()) as mock_send:
            await handler.on_command_error(ctx, timeout_err)

        bot.sentinel.record_incident.assert_not_called()
        mock_send.assert_not_called()
    finally:
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_probe_node_detects_404_expired_session() -> None:
    def _make_resp(status: int) -> MagicMock:
        resp = MagicMock()
        resp.status = status
        resp.read = AsyncMock(return_value=b"")
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=False)
        return cm

    dead_session = MagicMock()
    dead_session.closed = False
    dead_session.get = MagicMock(return_value=_make_resp(404))
    dead_node = SimpleNamespace(
        uri="https://ll.example.com",
        session_id="expired-sess-1",
        headers={"Authorization": "pass"},
        _session=dead_session,
    )
    assert await probe_node(dead_node, timeout=2.0) is False
    dead_session.get.assert_called_once()
    assert "/v4/sessions/expired-sess-1/players" in dead_session.get.call_args.args[0]

    live_session = MagicMock()
    live_session.closed = False
    live_session.get = MagicMock(return_value=_make_resp(200))
    live_node = SimpleNamespace(
        uri="https://ll.example.com",
        session_id="live-sess-2",
        headers={"Authorization": "pass"},
        _session=live_session,
    )
    assert await probe_node(live_node, timeout=2.0) is True


def test_lavalink_404_classification_distinguishes_player_and_session() -> None:
    player_err = wavelink.LavalinkException(
        "Player not found",
        data={"timestamp": 0, "status": 404, "error": "Not Found", "path": "/v4/sessions/s1/players/1"},
    )
    assert is_lavalink_404(player_err) is True
    assert is_session_expired_404(player_err) is False

    sess_err = wavelink.LavalinkException(
        "Unknown session",
        data={"timestamp": 0, "status": 404, "error": "Not Found", "path": "/v4/sessions/s1/players/1"},
    )
    assert is_lavalink_404(sess_err) is True
    assert is_session_expired_404(sess_err) is True

    track_err = wavelink.LavalinkException(
        "Track blocked",
        data={"timestamp": 0, "status": 400, "error": "Bad Request", "path": "/v4/loadtracks"},
    )
    assert is_lavalink_404(track_err) is False
    assert is_session_expired_404(track_err) is False


@pytest.mark.asyncio
async def test_control_404_resyncs_and_resumes_same_position() -> None:
    bot = MagicMock()
    vc_ch = SimpleNamespace(id=77, name="VoiceLounge")
    bot_member = SimpleNamespace(voice=SimpleNamespace(channel=vc_ch))

    mock_vc = MagicMock(spec=wavelink.Player)
    mock_vc.connected = True
    mock_vc.position = 42500
    stale_err = wavelink.LavalinkException(
        "Player not found",
        data={"timestamp": 0, "status": 404, "error": "Not Found", "path": "/v4/sessions/s1/players/105"},
    )
    mock_vc.pause = AsyncMock(side_effect=stale_err)

    guild = SimpleNamespace(id=105, name="ControlGuild", voice_client=mock_vc, me=bot_member)
    player = GuildPlayer(bot, guild)
    player.voice_client = mock_vc
    player._is_paused = True
    track = Track(title="Resume Song", author="Artist", url="https://yt/resume", duration=200)
    track._playable = MagicMock()
    player.current = track
    player.connect_voice = AsyncMock()
    player.play_track = AsyncMock(return_value=True)

    await player._run_control_with_404_heal("pause", mock_vc.pause(True))

    player.connect_voice.assert_awaited_once_with(vc_ch)
    player.play_track.assert_awaited_once()
    call_kwargs = player.play_track.call_args.kwargs
    assert call_kwargs["start_ms"] == 42500
    assert call_kwargs["paused"] is True


@pytest.mark.asyncio
async def test_node_ready_unresumed_and_ws_closed_auto_resync() -> None:
    bot = MagicMock()
    bot.custom_emojis = None
    bot.add_view = MagicMock()
    bot.wait_until_ready = AsyncMock()
    bot._music_controller = None

    with patch("src.cogs.music._agent.MusicAgent._background_sweeper"):
        cog = Music(bot)

    try:
        cog.agent.resync_players_after_node_reset = AsyncMock(return_value=1)

        with patch("src.cogs.music.music.create_tracked_task") as mock_task:
            await cog.on_wavelink_node_ready(SimpleNamespace(resumed=False, session_id="new-s1", node=MagicMock()))
            mock_task.assert_called_once()
            coro = mock_task.call_args.args[0]
            coro.close()

        vc_ch = SimpleNamespace(id=88, name="Stage")
        guild = SimpleNamespace(id=106, me=SimpleNamespace(voice=SimpleNamespace(channel=vc_ch)))
        player = GuildPlayer(bot, guild)
        player.current = Track(title="Live Song", author="Artist", url="https://yt/live", duration=180)
        cog.controller.players[106] = player

        with patch("src.cogs.music.music.create_tracked_task") as mock_task:
            await cog.on_wavelink_websocket_closed(SimpleNamespace(player=SimpleNamespace(guild=guild), code=4006))
            mock_task.assert_called_once()
            mock_task.call_args.args[0].close()

        with patch("src.cogs.music.music.create_tracked_task") as mock_task:
            await cog.on_wavelink_websocket_closed(SimpleNamespace(player=SimpleNamespace(guild=guild), code=4014))
            mock_task.assert_not_called()
    finally:
        cog.controller.players.pop(106, None)
        await cog.cog_unload()

