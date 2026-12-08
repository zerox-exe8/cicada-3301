from __future__ import annotations

import datetime
import re
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer
from discord.ext import commands

from src.cogs.antinuke._helpers import dispatch_antinuke_log, resolve_audit_perpetrator
from src.cogs.antinuke.chat_defense import TRUSTED_TECH_DOMAINS, URL_REGEX
from src.cogs.developer.reload import ReloadCog
from src.cogs.meeting._audio_sink import MeetingAudioSink as ExtractedAudioSink
from src.cogs.meeting.meeting import MeetingAudioSink, MeetingCog
from src.cogs.music._extractor import (
    YOUTUBE_URL_REGEX,
    NativeExtractor,
    parse_and_clean_query,
    score_candidate,
)
from src.cogs.music._models import Track
from src.cogs.music._player import GuildPlayer, KyroPlayer
from src.cogs.music._query_utils import score_candidate as ExtractedScoreCandidate
from src.cogs.music._wavelink_player import KyroPlayer as ExtractedKyroPlayer
from src.cogs.utility._embed_draft import ContainerDraft as ExtractedDraft
from src.cogs.utility._embed_modals import ContentModal as ExtractedContentModal
from src.cogs.utility.afk import AFKCog, AFKData
from src.cogs.utility.embed_builder import ContainerDraft, ContentModal, EmbedBuilderView
from src.cogs.utility.giveaway import Giveaways
from src.core.bot import KyroBot
from src.core.cache import MicrosecondCache
from src.core.config import Config
from src.core.lavalink import clear_node_cooldown, is_node_in_cooldown, mark_node_unhealthy
from src.core.server import HealthServer
from src.database.postgres import PostgresDatabase
from src.errors.handler import ErrorHandler
from src.managers.giveaway_manager import GiveawayManager
from src.sentinel.agent import KyroSentinel
from src.sentinel.models import Incident, IncidentSeverity, SubsystemType
from src.utils.containers import build_container_payload
from src.utils.image_tools import _is_public_url
from src.utils.placeholders import resolve_placeholders
from src.utils.transcript import generate_html_transcript


@pytest.mark.asyncio
async def test_reload_pull_requires_owner() -> None:
    bot = MagicMock()
    bot.is_owner = AsyncMock(return_value=False)
    cog = ReloadCog(bot)
    cog.git_pull = AsyncMock()

    ctx = MagicMock()
    ctx.author = SimpleNamespace(id=999999)
    ctx.send_error = AsyncMock()

    await cog.reload_module.callback(cog, ctx, module_name="pull")

    cog.git_pull.assert_not_awaited()
    ctx.send_error.assert_awaited_once()


@pytest.mark.asyncio
async def test_transcript_escapes_xss_in_guild_name_and_urls() -> None:
    guild = SimpleNamespace(name='<script>alert("xss")</script>')
    author = SimpleNamespace(
        id=42,
        bot=False,
        name='eviluser',
        display_name='User "evil"',
        display_avatar=SimpleNamespace(url='https://cdn.example.com/a.png" onerror="alert(1)'),
        roles=[],
    )
    att = SimpleNamespace(
        url='https://cdn.example.com/f.png" onclick="alert(1)',
        filename='<img src=x>',
        content_type="image/png",
    )
    msg = SimpleNamespace(
        author=author,
        content="Hello <b>world</b>",
        attachments=[att],
        embeds=[],
        created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
    )

    class _Channel:
        id = 123
        name = 'ticket-<script>'

        def __init__(self, g: SimpleNamespace) -> None:
            self.guild = g

        async def history(self, limit: int = 500, oldest_first: bool = True):
            yield msg

    ch = _Channel(guild)
    f = await generate_html_transcript(ch, ticket_data={"ticket_number": 7, "user_id": '1" onmouseover="x'})
    html_text = f.fp.read().decode("utf-8")

    assert "<script>alert" not in html_text
    assert 'onerror="alert(1)' not in html_text
    assert 'onclick="alert(1)' not in html_text
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_text


@pytest.mark.asyncio
async def test_server_auth_blocks_proxy_bypass_and_arbitrary_cors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Config, "DASHBOARD_TOKEN", "")
    monkeypatch.setattr(Config, "DASHBOARD_ORIGINS", [])
    monkeypatch.setattr(Config, "ENVIRONMENT", "development")

    srv = HealthServer(bot=MagicMock())
    async with TestClient(TestServer(srv.app)) as client:
        # Proxy header spoofing loopback should be rejected
        resp = await client.get(
            "/api/guilds",
            headers={"X-Forwarded-For": "8.8.8.8", "Origin": "https://evil.example"},
        )
        assert resp.status == 401
        assert resp.headers.get("Access-Control-Allow-Origin") is None
        assert resp.headers.get("Vary") == "Origin"

        # Allowed localhost origin in dev (direct loopback, no proxy header)
        resp_ok = await client.get(
            "/api/guilds",
            headers={"Origin": "http://localhost:3000"},
        )
        assert resp_ok.status == 200
        assert resp_ok.headers.get("Access-Control-Allow-Origin") == "http://localhost:3000"


@pytest.mark.asyncio
async def test_resolve_audit_perpetrator_skips_bot_self_and_cache_when_disabled() -> None:
    sec_agent = MagicMock()
    sec_agent.check_audit_cache = MagicMock(return_value=SimpleNamespace(id=777))
    client = SimpleNamespace(security_agent=sec_agent, user=SimpleNamespace(id=100))
    now = discord.utils.utcnow()

    bot_entry = SimpleNamespace(created_at=now, user=SimpleNamespace(id=100), target=None)
    attacker_entry = SimpleNamespace(created_at=now, user=SimpleNamespace(id=555), target=None)

    class _Guild:
        id = 1
        me = SimpleNamespace(id=100, guild_permissions=SimpleNamespace(view_audit_log=True))
        _state = SimpleNamespace(_get_client=lambda: client)

        async def audit_logs(self, action, limit: int = 8):
            yield bot_entry
            yield attacker_entry

    actor = await resolve_audit_perpetrator(
        _Guild(),
        discord.AuditLogAction.guild_update,
        max_age_seconds=10.0,
        retries=1,
        initial_delay=0.0,
        use_cache=False,
    )
    assert actor is not None
    assert actor.id == 555
    sec_agent.check_audit_cache.assert_not_called()
    sec_agent.store_audit_cache.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_antinuke_log_handles_none_offender() -> None:
    bot = MagicMock()
    bot.antinuke_mgr.get_log_channel = MagicMock(return_value=None)
    bot.antinuke_mgr.record_incident = AsyncMock()
    bot.antinuke_mgr.check_rapid_raid = MagicMock(return_value=False)
    bot.custom_emojis = {}

    guild = SimpleNamespace(id=1, name="Test", owner=None, owner_id=99)
    await dispatch_antinuke_log(bot, guild, "Anti-Everyone", None, "Permissions Disarmed", "Disarmed")
    bot.antinuke_mgr.record_incident.assert_awaited_once()
    assert bot.antinuke_mgr.record_incident.call_args.kwargs["perpetrator_id"] == 0


def test_postgres_convert_query_multiline_and_standard_quotes() -> None:
    db = PostgresDatabase("postgresql://user:<password>@localhost/db")
    q = db._convert_query(
        "INSERT OR IGNORE INTO\n  items (id, label)\nVALUES (?, 'hello\\');"
    )
    assert "INSERT INTO" in q
    assert "ON CONFLICT DO NOTHING;" in q
    assert "$1" in q


def test_placeholders_single_pass_no_nested_expansion() -> None:
    user = SimpleNamespace(
        id=10,
        name="{server.owner}",
        display_name="{server.owner}",
        mention="<@10>",
        display_avatar=SimpleNamespace(url="https://example.com/a.png"),
        created_at=datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc),
    )
    guild = SimpleNamespace(
        id=20,
        name="Kyro",
        member_count=5,
        owner=SimpleNamespace(mention="<@99>"),
        owner_id=99,
        premium_subscription_count=0,
        premium_tier=0,
        icon=None,
        banner=None,
    )
    out = resolve_placeholders("Hi {user.name}!", user=user, guild=guild)
    assert out == "Hi {server.owner}!"


@pytest.mark.asyncio
async def test_image_tools_rejects_private_ip_ssrf() -> None:
    assert await _is_public_url("http://127.0.0.1/secret") is False
    assert await _is_public_url("http://169.254.169.254/latest/meta-data/") is False
    assert await _is_public_url("file:///etc/passwd") is False


@pytest.mark.asyncio
async def test_giveaway_blocks_cross_guild_end_and_ended_toggle() -> None:
    db = MagicMock()
    db.fetch_one = AsyncMock(return_value={"is_ended": True})
    gm = GiveawayManager(db)
    ok, action, _ = await gm.toggle_participant(1, 42)
    assert ok is False
    assert action == "ended"

    bot = MagicMock()
    bot.giveaway_mgr = gm
    gm._active_giveaways[999] = {"id": 1, "guild_id": 200, "channel_id": 1, "message_id": 999}
    bot.db = MagicMock()
    bot.db.fetch_one = AsyncMock(return_value=None)
    bot.custom_emojis = MagicMock()
    bot.custom_emojis.get = MagicMock(return_value="•")
    bot.custom_emojis.get_emoji_obj = MagicMock(return_value=None)
    bot.guild_mgr.get_prefix = MagicMock(return_value="?")

    cog = Giveaways(bot)
    ctx = MagicMock()
    ctx.guild = SimpleNamespace(id=100)
    ctx.author = SimpleNamespace(display_name="Mod")
    ctx.message = None
    ctx.interaction = None

    with patch("src.cogs.utility.giveaway.send_container_response", new=AsyncMock()):
        cog.conclude_giveaway = AsyncMock()
        await cog.giveaway_end.callback(cog, ctx, message_id="999")
        cog.conclude_giveaway.assert_not_awaited()


@pytest.mark.asyncio
async def test_afk_handles_naive_datetime_and_preserves_notes_on_send_failure() -> None:
    bot = MagicMock()
    bot.user = SimpleNamespace(id=1)
    bot.custom_emojis = {}
    bot.db = MagicMock()
    bot.db.fetch_all = AsyncMock(return_value=[{"sender_name": "Bob", "note": "Pinged you"}])
    bot.db.execute = AsyncMock()

    cog = AFKCog(bot)
    cog._afk_cache[(42, 10)] = AFKData(
        user_id=42,
        guild_id=10,
        reason="Sleeping",
        created_at=datetime.datetime(2026, 1, 1, 12, 0, 0),  # offset-naive from DB
    )
    msg = MagicMock()
    msg.author = SimpleNamespace(id=42, bot=False, name="Alice", display_avatar=SimpleNamespace(url="https://x.com/a.png"))
    msg.guild = SimpleNamespace(id=10, me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_nicknames=False)))
    msg.channel = SimpleNamespace(id=55)
    msg.mentions = []
    msg.content = "back"

    with patch("src.cogs.utility.afk.send_container_response", new=AsyncMock(side_effect=RuntimeError("send failed"))):
        await cog.on_message(msg)

    # Notes must NOT be deleted when delivery failed
    delete_note_calls = [c for c in bot.db.execute.await_args_list if "user_afk_notes" in c.args[0]]
    assert delete_note_calls == []


def test_chat_defense_url_userinfo_bypass_rejected() -> None:
    from urllib.parse import urlparse

    for m in URL_REGEX.finditer("check https://github.com:80@evil.example/payload"):
        host = (urlparse(m.group(0)).hostname or "").lower()
        clean = host[4:] if host.startswith("www.") else host
        assert clean == "evil.example"
        assert clean not in TRUSTED_TECH_DOMAINS


def test_meeting_sink_has_lock_and_youtube_target_regex() -> None:
    sink = MeetingAudioSink()
    assert isinstance(sink._buffer_lock, type(threading.Lock()))

    yt_pattern = re.compile(
        r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/|live/)|youtu\.be/)([a-zA-Z0-9_-]{11})(?:[?&#/]|$)"
    )
    assert yt_pattern.search("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") is None
    m = yt_pattern.search("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123")
    assert m is not None and m.group(1) == "dQw4w9WgXcQ"


def test_player_initializes_empty_vc_flag_and_container_handles_empty_list() -> None:
    bot = MagicMock()
    guild = SimpleNamespace(id=1, name="Test", voice_client=None)
    p = GuildPlayer(bot, guild)
    assert p._was_paused_for_empty_vc is False

    payload = build_container_payload([])
    assert isinstance(payload["components"], list) and len(payload["components"]) == 1

    # Sanity check Track creation
    t = Track(title="Song [Remix]", author="Artist", url="https://example.com", stream_url="", duration=120)
    assert t.title == "Song [Remix]"

    # Sanity check KyroBot symbol imports cleanly
    assert hasattr(KyroBot, "close")


def test_kyro_bot_is_autosharded_and_config_flags_exist() -> None:
    assert issubclass(KyroBot, commands.AutoShardedBot)
    assert hasattr(Config, "SHARD_COUNT")
    assert isinstance(Config.ENABLE_PRESENCE_INTENT, bool)


@pytest.mark.asyncio
async def test_track_serialization_and_player_session_persistence() -> None:
    orig = Track(
        title="Kesariya [Official]",
        author="Arijit Singh",
        url="https://yt/1",
        stream_url="https://cdn/1.mp4",
        duration=268,
        thumbnail="https://img/1.jpg",
        requester="Tester",
        requester_id=99,
        is_autoplay=False,
        query="kesariya",
    )
    restored = Track.from_dict(orig.to_dict())
    assert restored == orig

    db = MagicMock()
    db.pool = object()
    db.execute = AsyncMock()

    bot = MagicMock()
    bot.db = db
    vc_ch = SimpleNamespace(id=501)
    vc = MagicMock()
    vc.channel = vc_ch
    vc.position = 31500
    guild = SimpleNamespace(
        id=808,
        name="SessionGuild",
        voice_client=vc,
        me=SimpleNamespace(voice=SimpleNamespace(channel=vc_ch)),
    )

    p = GuildPlayer(bot, guild)
    p.voice_client = vc
    p.home_channel = SimpleNamespace(id=601)
    p.current = orig
    p.queue = [Track(title="Next", author="Artist", url="https://yt/2", duration=180)]
    p.volume = 0.8
    p.loop_mode = "queue"

    snap = p.to_session_snapshot()
    assert snap is not None
    assert snap["guild_id"] == 808
    assert snap["voice_channel_id"] == 501
    assert snap["position_ms"] == 31500
    assert len(snap["queue"]) == 1

    await p.persist_session()
    assert "INSERT INTO guild_music_sessions" in db.execute.call_args.args[0]

    p.current = None
    p.queue = []
    await p.persist_session()
    assert "DELETE FROM guild_music_sessions" in db.execute.call_args_list[-1].args[0]


@pytest.mark.asyncio
async def test_sentinel_persists_and_hydrates_incidents() -> None:
    now = datetime.datetime.now(datetime.timezone.utc)
    db = MagicMock()
    db.pool = object()
    db.execute = AsyncMock()
    db.fetch_all = AsyncMock(
        return_value=[
            {
                "id": "INC-123456",
                "subsystem": "MUSIC",
                "severity": "WARNING",
                "title": "Lavalink 404",
                "details": "Player not found",
                "action_taken": "Auto-resynced",
                "resolved": True,
                "guild_id": 42,
                "ai_analysis": "Session expired",
                "created_at": now.replace(tzinfo=None),
            }
        ]
    )

    bot = MagicMock()
    bot.db = db
    bot.wait_until_ready = AsyncMock()
    sentinel = KyroSentinel(bot)

    inc = Incident(
        id="INC-999999",
        subsystem=SubsystemType.COMMAND,
        severity=IncidentSeverity.WARNING,
        title="Skip timeout",
        details="TimeoutError",
        guild_id=42,
    )
    await sentinel._persist_incident_to_db(inc)
    assert "INSERT INTO sentinel_incidents" in db.execute.call_args_list[0].args[0]

    await sentinel._hydrate_history_from_db()
    assert any(item.id == "INC-123456" for item in sentinel.incidents)


@pytest.mark.asyncio
async def test_error_handler_uses_consistent_english_fallback() -> None:
    bot = MagicMock()
    bot.custom_emojis = None
    bot.sentinel = MagicMock()
    bot.perm_mgr = SimpleNamespace(is_developer_sync=lambda _uid: False)

    handler = ErrorHandler(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=777),
        command=SimpleNamespace(qualified_name="sample", signature=""),
        prefix="?",
        author=SimpleNamespace(id=55, display_name="Member"),
    )

    with patch("src.errors.handler.send_container_response", new=AsyncMock()) as mock_send:
        await handler.on_command_error(ctx, RuntimeError("unexpected failure"))

    mock_send.assert_awaited_once()
    sent_card = mock_send.call_args.args[1]
    body = sent_card.components[0]["content"]
    assert "Command Temporarily Unavailable" in body
    assert "Yeh command" not in body


@pytest.mark.asyncio
async def test_distributed_cache_sliding_window_and_l2_fallback() -> None:
    cache = MicrosecondCache()
    assert cache.record_sliding_event("antinuke", 101, window_seconds=10.0) == 1
    assert cache.record_sliding_event("antinuke", 101, window_seconds=10.0) == 2

    # Without UPSTASH_REDIS_REST_URL, falls back seamlessly to L1 memory
    with patch.object(Config, "UPSTASH_REDIS_REST_URL", ""), patch.object(Config, "UPSTASH_REDIS_REST_TOKEN", ""):
        assert cache.is_distributed_enabled is False
        await cache.l2_set("k:test", {"v": 42}, ttl_seconds=60)
        assert await cache.l2_get("k:test") == {"v": 42}
        assert await cache.l2_incr("rate:u1", window_seconds=30) == 1
        assert await cache.l2_incr("rate:u1", window_seconds=30) == 2


def test_lavalink_node_cooldown_rotates_and_clears() -> None:
    uri = "https://unstable-node.example:443"
    clear_node_cooldown(uri)
    assert is_node_in_cooldown(uri) is False
    mark_node_unhealthy(uri, cooldown_seconds=30.0)
    assert is_node_in_cooldown(uri) is True
    clear_node_cooldown(uri)
    assert is_node_in_cooldown(uri) is False


@pytest.mark.asyncio
async def test_prometheus_metrics_endpoint_and_auth() -> None:
    bot = MagicMock()
    bot.guilds = [SimpleNamespace(id=1), SimpleNamespace(id=2)]
    bot.shard_count = 2
    bot.latency = 0.042
    bot.sentinel = SimpleNamespace(incidents=[MagicMock()])
    bot.cache = MicrosecondCache()
    bot.cache.set("sample", 1)
    bot.db = SimpleNamespace(pool=None)
    bot.get_cog.return_value = None

    server = HealthServer(bot=bot)
    req_remote = MagicMock()
    req_remote.path = "/metrics"
    req_remote.remote = "203.0.113.5"
    req_remote.headers = {}

    with patch.object(Config, "METRICS_PUBLIC", False):
        unauth = await server._handle_metrics(req_remote)
        assert unauth.status == 401

    req_api = MagicMock()
    req_api.path = "/api/metrics"
    resp = await server._handle_metrics(req_api)
    assert resp.status == 200
    assert "kyro_guilds_total 2" in resp.text
    assert "kyro_shards_total 2" in resp.text
    assert "kyro_sentinel_incidents_buffered 1" in resp.text


@pytest.mark.asyncio
async def test_error_handler_maintenance_and_permissions_english() -> None:
    from src.cogs.music._commands.skip import execute_skip

    bot = MagicMock()
    bot.custom_emojis = None
    bot.sentinel = MagicMock()
    bot.perm_mgr = SimpleNamespace(is_developer_sync=lambda _uid: False)

    handler = ErrorHandler(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=999),
        command=SimpleNamespace(qualified_name="sample", signature=""),
        prefix="?",
        author=SimpleNamespace(id=55, display_name="Member"),
    )
    with patch("src.errors.handler.send_container_response", new=AsyncMock()) as mock_send:
        await handler.on_command_error(ctx, RuntimeError("boom"))

    sent_card = mock_send.call_args.args[1]
    assert "Command Temporarily Unavailable" in sent_card.components[0]["content"]

    ctx_perm = SimpleNamespace(
        guild=SimpleNamespace(id=303),
        command=SimpleNamespace(qualified_name="ban", signature="<user>"),
        prefix="?",
        author=SimpleNamespace(id=55, display_name="Member"),
    )
    with patch("src.errors.handler.send_container_response", new=AsyncMock()) as mock_perm_send:
        await handler.on_command_error(ctx_perm, commands.MissingPermissions(["ban_members"]))

    body = mock_perm_send.call_args.args[1].components[0]["content"]
    assert "Permission Denied" in body

    cog = MagicMock()
    cog.bot = SimpleNamespace(custom_emojis=None)
    cog.controller.get_player.return_value = None
    ctx_skip = SimpleNamespace(guild=SimpleNamespace(id=304), interaction=None)
    with (
        patch("src.cogs.music._commands.skip.check_voice_channel", return_value=(True, None)),
        patch("src.cogs.music._commands.skip.send_container_response", new=AsyncMock()) as mock_skip_send,
    ):
        await execute_skip(cog, ctx_skip)

    assert "Nothing is currently playing to skip." in mock_skip_send.call_args.args[1].components[0]["content"]


def test_modularized_exports_preserved() -> None:
    assert MeetingAudioSink is ExtractedAudioSink
    assert ContainerDraft is ExtractedDraft
    assert ContentModal is ExtractedContentModal
    assert KyroPlayer is ExtractedKyroPlayer
    assert score_candidate is ExtractedScoreCandidate
    assert YOUTUBE_URL_REGEX is not None
    assert callable(parse_and_clean_query)
    assert hasattr(NativeExtractor, "extract")
    assert hasattr(MeetingCog, "cog_unload")
    assert hasattr(MeetingCog, "_is_phantom_speech")
    assert EmbedBuilderView is not None
