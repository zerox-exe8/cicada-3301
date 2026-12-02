from __future__ import annotations

import datetime
import re
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from aiohttp.test_utils import TestClient, TestServer

from src.cogs.antinuke._helpers import dispatch_antinuke_log, resolve_audit_perpetrator
from src.cogs.antinuke.chat_defense import TRUSTED_TECH_DOMAINS, URL_REGEX
from src.cogs.developer.reload import ReloadCog
from src.cogs.meeting.meeting import MeetingAudioSink
from src.cogs.music._models import Track
from src.cogs.music._player import GuildPlayer
from src.cogs.utility.afk import AFKCog, AFKData
from src.cogs.utility.giveaway import Giveaways
from src.core.bot import KyroBot
from src.core.config import Config
from src.core.server import HealthServer
from src.database.postgres import PostgresDatabase
from src.managers.giveaway_manager import GiveawayManager
from src.managers.premium_manager import PremiumManager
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
async def test_premium_manager_atomic_claim_and_lifetime_preserve() -> None:
    db = MagicMock()
    db.fetch_one = AsyncMock(
        side_effect=[
            {"key": "KYRO-1", "duration_days": 30, "target_type": "GUILD", "is_used": False},
            None,  # simulate lost race on UPDATE ... WHERE is_used = FALSE
        ]
    )
    db.execute = AsyncMock()
    mgr = PremiumManager(db)

    res = await mgr.redeem_key("KYRO-1", target_id=123, redeemer_id=456, target_type="guild")
    assert res["success"] is False

    # Now simulate winning claim on an existing Lifetime guild
    db2 = MagicMock()
    db2.fetch_one = AsyncMock(
        side_effect=[
            {"key": "KYRO-2", "duration_days": 30, "target_type": "guild", "is_used": False},
            {"key": "KYRO-2"},
        ]
    )
    db2.execute = AsyncMock()
    mgr2 = PremiumManager(db2)
    mgr2._guild_cache[123] = {"tier": "pro", "expires_at": None}

    res2 = await mgr2.redeem_key("KYRO-2", target_id=123, redeemer_id=456, target_type="guild")
    assert res2["success"] is True
    assert res2["expires_at"] is None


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
