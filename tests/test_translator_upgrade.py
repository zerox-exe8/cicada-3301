from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

from src.cogs.utility.translator import (
    LanguageSelect,
    TranslationInteractiveView,
    Translator,
    _extract_message_text,
)
from src.managers.translator_manager import (
    LANGUAGE_NAMES,
    TranslatorManager,
    chunk_text,
    mask_discord_tokens,
    resolve_language_code,
    suggest_default_target,
    unmask_discord_tokens,
)


def _mock_db() -> MagicMock:
    db = MagicMock()
    db.fetch_all = AsyncMock(return_value=[])
    db.execute = AsyncMock(return_value=None)
    return db


def test_language_resolution_and_smart_default() -> None:
    assert resolve_language_code("hl") == "hinglish"
    assert resolve_language_code("Hinglish") == "hinglish"
    assert resolve_language_code("hindi") == "hi"
    assert resolve_language_code("JP") == "ja"
    assert resolve_language_code("unknown_language_xyz") is None

    assert suggest_default_target("नमस्ते भाई कैसे हो") == "en"
    assert suggest_default_target("bhai kal match dekhne chalega kya") == "en"
    assert suggest_default_target("Hello everyone, good morning!") == "hi"
    assert suggest_default_target("Hello everyone", server_default="es") == "es"


def test_discord_token_masking_and_chunking() -> None:
    src = "Hey <@123456> check <#987654> <:fire:111> and `pip install kyro` at https://kyro.gg/docs?a=1"
    masked, tokens = mask_discord_tokens(src)
    assert "<@123456>" not in masked
    assert "<#987654>" not in masked
    assert "https://kyro.gg" not in masked
    # Simulate translator introducing spaces inside placeholder brackets
    spaced = masked.replace("[[K0]]", "[[ K0 ]]")
    assert unmask_discord_tokens(spaced, tokens) == src

    long_msg = ("word " * 400).strip()
    parts = chunk_text(long_msg, max_len=900)
    assert len(parts) >= 2
    assert all(len(p) <= 900 for p in parts)


@pytest.mark.asyncio
async def test_translator_manager_non_ai_chain_and_channel_controls() -> None:
    mgr = TranslatorManager(_mock_db())

    # Disable channel toggle test
    assert mgr.is_translator_allowed(10, 200) is True
    disabled_now = await mgr.toggle_disabled_channel(10, 200)
    assert disabled_now is True
    assert mgr.is_translator_allowed(10, 200) is False
    assert mgr.is_translator_allowed(10, 201) is True
    assert await mgr.toggle_disabled_channel(10, 200) is False
    assert mgr.is_translator_allowed(10, 200) is True

    # Tier 1 non-AI (`clients5_single`) + L1 LRU cache hit (no Gemini called)
    c5_single = AsyncMock(return_value=("Hello world", "hi"))
    gem_mock = AsyncMock(return_value=("ShouldNotRun", "hi"))
    with (
        patch.object(mgr, "_translate_with_clients5_single", c5_single),
        patch.object(mgr, "_translate_with_gemini", gem_mock),
    ):
        r1 = await mgr.translate("नमस्ते दुनिया", "en")
        r2 = await mgr.translate("नमस्ते दुनिया", "en")
    assert r1 == ("Hello world", "hi")
    assert r2 == ("Hello world", "hi")
    assert c5_single.await_count == 1
    assert gem_mock.await_count == 0
    assert mgr.get_cached("नमस्ते दुनिया", "en") == ("Hello world", "hi")

    # Full non-AI fallback chain: clients5_single fails -> clients5_compact fails -> gtx fails -> MyMemory succeeds (0 AI!)
    with (
        patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False),
        patch.object(mgr, "_translate_with_clients5_single", AsyncMock(return_value=None)),
        patch.object(mgr, "_translate_with_clients5_compact", AsyncMock(return_value=None)),
        patch.object(mgr, "_translate_with_gtx", AsyncMock(return_value=None)),
        patch.object(mgr, "_translate_with_mymemory", AsyncMock(return_value=("Hola mundo", "en"))) as mm_mock,
    ):
        r_chain = await mgr.translate("Hello world", "es")
    assert r_chain == ("Hola mundo", "en")
    assert mm_mock.await_count == 1

    # Hinglish works purely via non-AI `clients5_single(want_romanized=True)` without calling Gemini
    c5_rm = AsyncMock(return_value=("bhai sab badhiya hai", "en"))
    gem_hinglish = AsyncMock(return_value=("AI fallback", "en"))
    with (
        patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False),
        patch.object(mgr, "_translate_with_clients5_single", c5_rm),
        patch.object(mgr, "_translate_with_gemini", gem_hinglish),
    ):
        rh = await mgr.translate("Everything is great brother", "hinglish")
    assert rh == ("bhai sab badhiya hai", "en")
    assert c5_rm.await_count == 1
    assert c5_rm.call_args.kwargs.get("want_romanized") is True
    assert gem_hinglish.await_count == 0

    await mgr.close()


@pytest.mark.asyncio
async def test_translator_cog_registration_prefix_reply_and_dropdown_switch() -> None:
    intents = discord.Intents.default()
    intents.message_content = True
    bot = commands.Bot(command_prefix="?", intents=intents)
    bot.translator_mgr = TranslatorManager(_mock_db())
    bot.translator_mgr.translate = AsyncMock(return_value=("Hola mundo", "en"))  # type: ignore[method-assign]
    bot.guild_mgr = SimpleNamespace(get_prefix=lambda _gid: "?", is_command_disabled=lambda _g, _c: False)
    bot.sys_mgr = SimpleNamespace(maintenance_mode=False, is_command_disabled=lambda _c: False)
    bot.blacklist_mgr = SimpleNamespace(is_user_blacklisted=lambda _u: False, is_guild_blacklisted=lambda _g: False)
    bot.custom_emojis = None

    cog = Translator(bot)
    await bot.add_cog(cog)

    prefix_cmd = cog.get_commands()
    assert any(c.name == "translate" and "tl" in c.aliases for c in prefix_cmd)
    slash_names = {cmd.name for cmd in bot.tree.get_commands()}
    assert {"translate", "tl", "translator-settings", "Translate Message"}.issubset(slash_names)

    # Standalone `?tl es Hello world` creates public interactive card with 22-language dropdown
    ctx = MagicMock()
    ctx.guild = SimpleNamespace(id=1)
    ctx.channel = SimpleNamespace(id=2)
    ctx.author = SimpleNamespace(id=3, display_name="Vishu", mention="<@3>")
    ctx.message = SimpleNamespace(id=99, jump_url="https://discord.com/channels/1/2/99", reference=None)

    with patch("src.cogs.utility.translator.send_container_response", new=AsyncMock()) as mock_send:
        await cog.translate_prefix.callback(cog, ctx, text="es Hello world")

    assert mock_send.await_count == 1
    assert mock_send.call_args.kwargs["ephemeral"] is False
    view: TranslationInteractiveView = mock_send.call_args.kwargs["view"]
    assert isinstance(view, TranslationInteractiveView)
    select = next(item for item in view.children if isinstance(item, LanguageSelect))
    assert len(select.options) == len(LANGUAGE_NAMES) == 22

    # Other user (id=888) CANNOT hijack requester's (id=3) dropdown
    select._values = ["hi"]
    stranger_inter = MagicMock()
    stranger_inter.guild = SimpleNamespace(id=1)
    stranger_inter.channel_id = 2
    stranger_inter.user = SimpleNamespace(id=888, display_name="OtherUser")
    stranger_inter.response = MagicMock()
    stranger_inter.response.send_message = AsyncMock()
    with patch("src.cogs.utility.translator.edit_container_response", new=AsyncMock()) as mock_blocked_edit:
        await select.callback(stranger_inter)

    stranger_inter.response.send_message.assert_awaited_once()
    assert stranger_inter.response.send_message.call_args.kwargs["ephemeral"] is True
    assert mock_blocked_edit.await_count == 0
    assert view.current_lang == "es"

    # Requester (id=3) switches language cleanly (uncached -> defers + edits)
    bot.translator_mgr.translate = AsyncMock(return_value=("नमस्ते दुनिया", "en"))  # type: ignore[method-assign]
    inter = MagicMock()
    inter.guild = SimpleNamespace(id=1)
    inter.channel_id = 2
    inter.user = SimpleNamespace(id=3, display_name="Vishu")
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    with patch("src.cogs.utility.translator.edit_container_response", new=AsyncMock()) as mock_edit:
        await select.callback(inter)

    inter.response.defer.assert_awaited_once()
    assert mock_edit.await_count == 1
    assert view.current_lang == "hi"
    assert view.current_translation == "नमस्ते दुनिया"

    # L1 cache hit skips defer() for single-step instant switch
    bot.translator_mgr.get_cached = MagicMock(return_value=("Hola mundo", "en"))  # type: ignore[method-assign]
    select._values = ["es"]
    cached_inter = MagicMock()
    cached_inter.guild = SimpleNamespace(id=1)
    cached_inter.channel_id = 2
    cached_inter.user = SimpleNamespace(id=3, display_name="Vishu")
    cached_inter.response = MagicMock()
    cached_inter.response.defer = AsyncMock()
    with patch("src.cogs.utility.translator.edit_container_response", new=AsyncMock()) as mock_cached_edit:
        await select.callback(cached_inter)

    cached_inter.response.defer.assert_not_awaited()
    assert mock_cached_edit.await_count == 1
    assert view.current_lang == "es"
    bot.translator_mgr.get_cached = MagicMock(return_value=None)  # type: ignore[method-assign]

    # Embed-only message extraction fallback
    embed_msg = SimpleNamespace(
        clean_content="",
        embeds=[SimpleNamespace(title="Server Update", description="Maintenance finished")],
    )
    assert "Server Update" in _extract_message_text(embed_msg)
    assert "Maintenance finished" in _extract_message_text(embed_msg)

    # Plain prefixless `tl` on reply works without double-triggering
    target_msg = SimpleNamespace(
        id=500,
        clean_content="Bonjour tout le monde",
        author=SimpleNamespace(id=77, mention="<@77>"),
        jump_url="https://discord.com/channels/1/2/500",
    )
    reply_msg = MagicMock()
    reply_msg.author = SimpleNamespace(id=44, bot=False, display_name="Caller")
    reply_msg.guild = SimpleNamespace(id=1)
    reply_msg.channel = SimpleNamespace(id=2, fetch_message=AsyncMock(return_value=target_msg))
    reply_msg.content = "tl hinglish"
    reply_msg.reference = SimpleNamespace(message_id=500, resolved=None)

    with (
        patch.object(bot, "get_context", new=AsyncMock(return_value=SimpleNamespace(valid=False))),
        patch("src.cogs.utility.translator.send_container_response", new=AsyncMock()) as mock_reply_send,
    ):
        await cog.on_reply_tl_message(reply_msg)

    assert mock_reply_send.await_count == 1
    assert mock_reply_send.call_args.kwargs["reference"] is target_msg
    reply_view = mock_reply_send.call_args.kwargs["view"]
    assert reply_view.current_lang == "hinglish"
    reply_view.stop()

    # Non-reply plain "tl" in chat must NOT fire
    non_reply = MagicMock()
    non_reply.author = SimpleNamespace(id=44, bot=False)
    non_reply.guild = SimpleNamespace(id=1)
    non_reply.reference = None
    non_reply.content = "tl"
    with patch("src.cogs.utility.translator.send_container_response", new=AsyncMock()) as mock_non_reply:
        await cog.on_reply_tl_message(non_reply)
    assert mock_non_reply.await_count == 0

    # Blacklisted user is blocked uniformly
    bot.blacklist_mgr = SimpleNamespace(is_user_blacklisted=lambda uid: uid == 44, is_guild_blacklisted=lambda _g: False)
    assert cog._check_translator_access(44, 1, 2) is not None

    view.stop()
    await bot.translator_mgr.close()
    await bot.close()
