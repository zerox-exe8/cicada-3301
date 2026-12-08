from __future__ import annotations

import logging
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from src.core.bot import KyroBot
from src.core.context import CustomContext
from src.managers.translator_manager import (
    FLAG_TO_LANG,
    LANGUAGE_FLAGS,
    LANGUAGE_NAMES,
    resolve_language_code,
    suggest_default_target,
)
from src.utils.containers import KyroContainer, edit_container_response, send_container_response

logger = logging.getLogger("Kyro.Cogs.Translator")


def _extract_message_text(message: discord.Message) -> str:
    """Extract clean text from message content or fallback to embedded text."""
    text = (getattr(message, "clean_content", None) or "").strip()
    if text:
        return text
    parts: list[str] = []
    for emb in getattr(message, "embeds", None) or []:
        if getattr(emb, "title", None):
            parts.append(str(emb.title).strip())
        if getattr(emb, "description", None):
            parts.append(str(emb.description).strip())
    return "\n".join(p for p in parts if p).strip()


def _format_quote_block(text: str, limit: int = 3300) -> str:
    """Format multiline text cleanly as a Discord blockquote."""
    clipped = (text or "").strip()[:limit]
    if not clipped:
        return "> *(empty)*"
    return "\n".join(f"> {line}" for line in clipped.splitlines())


def build_translation_container(
    *,
    translated_text: str,
    target_lang: str,
    detected_lang: str,
    source_author: Optional[discord.abc.User] = None,
    source_jump_url: Optional[str] = None,
    requester: Optional[discord.abc.User] = None,
    is_public: bool = True,
    e_reg: object = None,
) -> KyroContainer:
    """Construct a Kyro Components V2 translation card."""
    target_name = LANGUAGE_NAMES.get(target_lang, target_lang.upper())
    target_flag = LANGUAGE_FLAGS.get(target_lang, "🌐")
    detected_name = LANGUAGE_NAMES.get(detected_lang, detected_lang.upper())
    dot = e_reg.get("heart_dot", "•") if e_reg else "•"

    meta_parts = [f"{dot} **Detected:** `{detected_name}`"]
    if source_author is not None:
        meta_parts.append(f"**Author:** {source_author.mention}")
    if source_jump_url:
        meta_parts.append(f"[Original Message]({source_jump_url})")

    footer_note = "-# Switch language using the menu below"
    if requester is not None:
        footer_note += f" • Controlled by {requester.display_name}"
    elif is_public:
        footer_note += " • Public translation card"

    container = KyroContainer(accent_color=None)
    container.add_section(
        content=(
            f"### {target_flag} Translation • {target_name}\n"
            f"{_format_quote_block(translated_text)}"
        )
    )
    container.add_separator(divider=True)
    container.add_text(" | ".join(meta_parts))
    container.add_text(footer_note)
    return container


def _build_language_options(current_lang: str) -> list[discord.SelectOption]:
    """Build dropdown options for all supported target languages (<= 25 Discord limit)."""
    options: list[discord.SelectOption] = []
    for code, name in list(LANGUAGE_NAMES.items())[:25]:
        emoji = "💬" if code == "hinglish" else LANGUAGE_FLAGS.get(code)
        options.append(
            discord.SelectOption(
                label=name,
                value=code,
                emoji=emoji,
                default=(code == current_lang),
            )
        )
    return options


class LanguageSelect(discord.ui.Select):
    """Interactive language switcher embedded inside translation cards."""

    def __init__(self, current_lang: str) -> None:
        super().__init__(
            placeholder="Choose language to translate...",
            min_values=1,
            max_values=1,
            options=_build_language_options(current_lang),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view: Optional[TranslationInteractiveView] = self.view  # type: ignore[assignment]
        if view is None:
            return

        if view.requester is not None and interaction.user.id != view.requester.id:
            await interaction.response.send_message(
                f"Only <@{view.requester.id}> can switch languages on this card. "
                "Reply with `tl` or run `?tl` to get your own translator card!",
                ephemeral=True,
            )
            return

        selected_lang = self.values[0]
        if interaction.guild and not view.bot.translator_mgr.is_translator_allowed(
            interaction.guild.id, interaction.channel_id
        ):
            await interaction.response.send_message(
                "Translator is disabled in this server or channel.",
                ephemeral=True,
            )
            return

        cached = view.bot.translator_mgr.get_cached(view.source_text, selected_lang)
        if cached is not None:
            translated_text, detected_lang = cached
        else:
            await interaction.response.defer()
            translated_text, detected_lang = await view.bot.translator_mgr.translate(
                view.source_text,
                selected_lang,
            )
        view.current_lang = selected_lang
        view.current_translation = translated_text or view.source_text
        view.detected_lang = detected_lang

        for opt in self.options:
            opt.default = opt.value == selected_lang

        updated_card = view.build_card()
        await edit_container_response(interaction, updated_card, view=view)


class TranslationInteractiveView(discord.ui.View):
    """Live multi-language translation view usable by anyone in the channel."""

    def __init__(
        self,
        *,
        bot: KyroBot,
        source_text: str,
        current_lang: str,
        current_translation: str,
        detected_lang: str,
        source_author: Optional[discord.abc.User] = None,
        source_jump_url: Optional[str] = None,
        requester: Optional[discord.abc.User] = None,
        is_public: bool = True,
        allow_share: bool = False,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.source_text = source_text
        self.current_lang = current_lang
        self.current_translation = current_translation
        self.detected_lang = detected_lang
        self.source_author = source_author
        self.source_jump_url = source_jump_url
        self.requester = requester
        self.is_public = is_public

        self.add_item(LanguageSelect(current_lang))

        if allow_share:
            share_btn = discord.ui.Button(
                label="Share to Channel",
                style=discord.ButtonStyle.secondary,
                emoji="📢",
            )
            share_btn.callback = self._share_callback  # type: ignore[method-assign]
            self.add_item(share_btn)

        if is_public and requester is not None:
            close_btn = discord.ui.Button(
                label="Close",
                style=discord.ButtonStyle.secondary,
                emoji="🗑️",
            )
            close_btn.callback = self._close_callback  # type: ignore[method-assign]
            self.add_item(close_btn)

    def build_card(self) -> KyroContainer:
        return build_translation_container(
            translated_text=self.current_translation,
            target_lang=self.current_lang,
            detected_lang=self.detected_lang,
            source_author=self.source_author,
            source_jump_url=self.source_jump_url,
            requester=self.requester,
            is_public=self.is_public,
            e_reg=getattr(self.bot, "custom_emojis", None),
        )

    async def _share_callback(self, interaction: discord.Interaction) -> None:
        if not interaction.channel or not hasattr(interaction.channel, "send"):
            await interaction.response.send_message("Cannot share in this channel.", ephemeral=True)
            return
        if (
            interaction.guild
            and isinstance(interaction.user, discord.Member)
            and isinstance(interaction.channel, discord.abc.GuildChannel)
        ):
            perms = interaction.channel.permissions_for(interaction.user)
            if not perms.send_messages:
                await interaction.response.send_message(
                    "You lack `Send Messages` permission in this channel.",
                    ephemeral=True,
                )
                return

        public_view = TranslationInteractiveView(
            bot=self.bot,
            source_text=self.source_text,
            current_lang=self.current_lang,
            current_translation=self.current_translation,
            detected_lang=self.detected_lang,
            source_author=self.source_author,
            source_jump_url=self.source_jump_url,
            requester=interaction.user,
            is_public=True,
            allow_share=False,
        )
        try:
            await send_container_response(
                interaction.channel,
                public_view.build_card(),
                view=public_view,
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("Missing permissions to post in this channel.", ephemeral=True)
            return

        await interaction.response.send_message("Shared translation card to channel.", ephemeral=True)

    async def _close_callback(self, interaction: discord.Interaction) -> None:
        can_close = bool(self.requester and interaction.user.id == self.requester.id)
        if not can_close and interaction.guild and isinstance(interaction.user, discord.Member) and interaction.channel:
            perms = interaction.channel.permissions_for(interaction.user)
            can_close = bool(perms.manage_messages or perms.administrator)
        if not can_close:
            await interaction.response.send_message(
                "Only the requester or a moderator can close this translation card.",
                ephemeral=True,
            )
            return

        if interaction.message:
            try:
                await interaction.message.delete()
                return
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        await interaction.response.defer()


class ShareTranslationView(discord.ui.View):
    """Legacy-compatible share button view preserved for existing imports."""

    def __init__(self, original_author: discord.User | discord.Member, target_lang_name: str, translated_text: str) -> None:
        super().__init__(timeout=180)
        self.original_author = original_author
        self.target_lang_name = target_lang_name
        self.translated_text = translated_text

    @discord.ui.button(label="Share to Channel", style=discord.ButtonStyle.secondary, emoji="📢")
    async def share_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not interaction.channel or not hasattr(interaction.channel, "send"):
            await interaction.response.send_message("Cannot share in this channel.", ephemeral=True)
            return
        if interaction.guild and isinstance(interaction.user, discord.Member) and isinstance(interaction.channel, discord.abc.GuildChannel):
            perms = interaction.channel.permissions_for(interaction.user)
            if not perms.send_messages:
                await interaction.response.send_message("You lack `Send Messages` permission in this channel.", ephemeral=True)
                return

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=(
                f"### Translation ({self.target_lang_name})\n"
                f"{_format_quote_block(self.translated_text)}"
            )
        )
        container.add_separator(divider=True)
        container.add_field("Original Author", self.original_author.mention, inline=True)
        container.add_field("Shared By", interaction.user.mention, inline=True)

        try:
            await interaction.channel.send(embed=container.to_embed())
        except (discord.Forbidden, discord.HTTPException):
            await interaction.response.send_message("Missing permissions to post in this channel.", ephemeral=True)
            return
        button.disabled = True
        button.label = "Shared"
        await interaction.response.edit_message(view=self)


def _language_choices_autocomplete(current: str) -> list[app_commands.Choice[str]]:
    """Autocomplete callback listing all 22 supported languages cleanly."""
    query = current.strip().lower()
    matches: list[app_commands.Choice[str]] = []
    for code, name in LANGUAGE_NAMES.items():
        if not query or query in code.lower() or query in name.lower():
            flag = "💬" if code == "hinglish" else LANGUAGE_FLAGS.get(code, "")
            matches.append(app_commands.Choice(name=f"{flag} {name} ({code})".strip(), value=code))
    return matches[:25]


class Translator(commands.Cog):
    """Multilingual translation suite supporting ?tl/tl replies, standalone ?tl, /tl, context menu, and flag reactions."""

    category: str = "Moderation"

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self.ctx_menu = app_commands.ContextMenu(
            name="Translate Message",
            callback=self._context_menu_translate,
        )
        self.bot.tree.add_command(self.ctx_menu)

    async def cog_unload(self) -> None:
        self.bot.tree.remove_command(self.ctx_menu.name, type=self.ctx_menu.type)

    async def _language_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return _language_choices_autocomplete(current)

    async def _resolve_replied_message(self, message: discord.Message) -> Optional[discord.Message]:
        """Resolve or fetch the referenced message when a user replies with tl / ?tl."""
        ref = message.reference
        if not ref or not ref.message_id:
            return None
        if isinstance(ref.resolved, discord.Message):
            return ref.resolved
        if message.channel and hasattr(message.channel, "fetch_message"):
            try:
                return await message.channel.fetch_message(ref.message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return None

    async def _send_usage_card(self, target: commands.Context | discord.Message) -> None:
        prefix = "?"
        if getattr(target, "guild", None) and hasattr(self.bot, "guild_mgr"):
            prefix = self.bot.guild_mgr.get_prefix(target.guild.id)

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=(
                "### 🌐 Kyro Translator (`tl`)\n"
                "> Translate any message or text with an interactive language switcher."
            )
        )
        container.add_separator(divider=True)
        container.add_text(
            f"• **Reply Shortcut:** Reply to any message with `tl` or `{prefix}tl` (or `tl hi`, `tl hinglish`)\n"
            f"• **Standalone:** `{prefix}tl <text>` or `{prefix}tl <lang> <text>`\n"
            f"• **Slash:** `/tl text:<text> [language]` or `/translate`\n"
            f"• **Context Menu & Reactions:** Right-click -> `Apps -> Translate Message`, or react with a country flag!"
        )
        await send_container_response(target, container)

    async def _dispatch_translation_card(
        self,
        *,
        dispatch_target: commands.Context | discord.Interaction | discord.abc.Messageable,
        source_text: str,
        requested_lang: Optional[str],
        guild_id: Optional[int],
        source_author: Optional[discord.abc.User] = None,
        source_jump_url: Optional[str] = None,
        requester: Optional[discord.abc.User] = None,
        reference_msg: Optional[discord.Message] = None,
        ephemeral: bool = False,
        allow_share: bool = False,
    ) -> None:
        settings = self.bot.translator_mgr.get_settings(guild_id) if guild_id else {"default_lang": "en"}
        server_default = str(settings.get("default_lang") or "en")

        target_lang = resolve_language_code(requested_lang) if requested_lang else None
        if requested_lang and not target_lang:
            err_card = KyroContainer(accent_color=None)
            err_card.add_section(
                content=(
                    "**Unsupported Language**\n"
                    f"> Could not recognize `{requested_lang}`. Pick a language from the dropdown or try `en`, `hi`, `hinglish`, `es`, `fr`, `de`, `ja`, etc."
                )
            )
            await send_container_response(dispatch_target, err_card, ephemeral=True)
            return

        if not target_lang:
            target_lang = suggest_default_target(source_text, server_default=server_default)

        cached = self.bot.translator_mgr.get_cached(source_text, target_lang)
        if cached is not None:
            translated_text, detected_lang = cached
        else:
            typing_target = (
                getattr(dispatch_target, "channel", dispatch_target)
                if not isinstance(dispatch_target, discord.Interaction)
                else None
            )
            if isinstance(typing_target, discord.abc.Messageable):
                async with typing_target.typing():
                    translated_text, detected_lang = await self.bot.translator_mgr.translate(source_text, target_lang)
            else:
                translated_text, detected_lang = await self.bot.translator_mgr.translate(source_text, target_lang)
        view = TranslationInteractiveView(
            bot=self.bot,
            source_text=source_text,
            current_lang=target_lang,
            current_translation=translated_text or source_text,
            detected_lang=detected_lang,
            source_author=source_author,
            source_jump_url=source_jump_url,
            requester=requester,
            is_public=not ephemeral,
            allow_share=allow_share,
        )
        await send_container_response(
            dispatch_target,
            view.build_card(),
            view=view,
            ephemeral=ephemeral,
            reference=reference_msg,
        )

    def _parse_prefix_args(self, raw_args: str, is_reply: bool) -> tuple[Optional[str], str]:
        """Parse optional leading language code + inline text from prefix command arguments."""
        cleaned = (raw_args or "").strip()
        if not cleaned:
            return (None, "")

        parts = cleaned.split(maxsplit=1)
        first_lang = resolve_language_code(parts[0])
        if first_lang:
            remainder = parts[1].strip() if len(parts) > 1 else ""
            if is_reply and not remainder:
                return (first_lang, "")
            if remainder:
                return (first_lang, remainder)
            # Standalone single token matching a language word? Could be a single word like "hindi"; treat as auto text unless reply
            return (None, cleaned)
        return (None, cleaned)

    def _check_translator_access(
        self,
        user_id: int,
        guild_id: Optional[int],
        channel_id: Optional[int],
    ) -> Optional[str]:
        """Return a rejection reason if translation is blocked by maintenance, blacklist, or guild config."""
        if getattr(self.bot, "sys_mgr", None):
            if self.bot.sys_mgr.maintenance_mode:
                return "Bot is currently in Maintenance Mode."
            if self.bot.sys_mgr.is_command_disabled("translate"):
                return "Translator command is temporarily disabled."
        if guild_id and getattr(self.bot, "guild_mgr", None):
            if self.bot.guild_mgr.is_command_disabled(guild_id, "translate"):
                return "Translator command is disabled in this server."
        if getattr(self.bot, "blacklist_mgr", None):
            if self.bot.blacklist_mgr.is_user_blacklisted(user_id):
                return "You are globally blacklisted from using this bot."
            if guild_id and self.bot.blacklist_mgr.is_guild_blacklisted(guild_id):
                return "This server is blacklisted from using this bot."
        if guild_id and not self.bot.translator_mgr.is_translator_allowed(guild_id, channel_id):
            return "Translator is disabled in this server or channel."
        return None

    # ─── PREFIXLESS 'tl' REPLY TRIGGER ───────────────────────────────────────

    @commands.Cog.listener("on_message")
    async def on_reply_tl_message(self, message: discord.Message) -> None:
        """Allow anyone to reply to a message with plain 'tl' or 'tl <lang>' without prefix."""
        if message.author.bot or not message.guild:
            return
        if not message.reference or not message.reference.message_id:
            return

        content = message.content.strip()
        if not content:
            return

        parts = content.split()
        if len(parts) > 2 or parts[0].lower() != "tl":
            return

        target_lang_arg: Optional[str] = None
        if len(parts) == 2:
            resolved = resolve_language_code(parts[1])
            if not resolved:
                return
            target_lang_arg = resolved

        # Let standard prefix / no-prefix command pipeline handle it if valid command context
        ctx = await self.bot.get_context(message)
        if ctx.valid:
            return

        if self._check_translator_access(message.author.id, message.guild.id, message.channel.id):
            return

        target_msg = await self._resolve_replied_message(message)
        if not target_msg:
            return
        source_text = _extract_message_text(target_msg)
        if not source_text:
            return

        await self._dispatch_translation_card(
            dispatch_target=message.channel,
            source_text=source_text,
            requested_lang=target_lang_arg,
            guild_id=message.guild.id,
            source_author=target_msg.author,
            source_jump_url=target_msg.jump_url,
            requester=message.author,
            reference_msg=target_msg,
            ephemeral=False,
        )

    # ─── REACTION LISTENER ───────────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Translate message when a country flag reaction is attached."""
        if not payload.guild_id or (self.bot.user and payload.user_id == self.bot.user.id):
            return

        emoji_str = str(payload.emoji.name)
        target_lang = FLAG_TO_LANG.get(emoji_str)
        if not target_lang:
            return

        if not self.bot.translator_mgr.is_channel_enabled(payload.guild_id, payload.channel_id):
            return

        if self.bot.translator_mgr.is_debounce_active(payload.message_id, payload.user_id, target_lang):
            return

        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return

        channel = guild.get_channel(payload.channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            return

        try:
            message = await channel.fetch_message(payload.message_id)
        except (discord.NotFound, discord.Forbidden):
            return

        raw_text = message.clean_content.strip()
        if not raw_text:
            return

        user = guild.get_member(payload.user_id) or await self.bot.fetch_user(payload.user_id)
        if not user:
            return

        translated_text, detected_lang = await self.bot.translator_mgr.translate(raw_text, target_lang)
        if not translated_text or translated_text.lower() == raw_text.lower():
            return

        settings = self.bot.translator_mgr.get_settings(payload.guild_id)
        mode = settings.get("target_mode", "ephemeral")

        if mode == "public":
            view = TranslationInteractiveView(
                bot=self.bot,
                source_text=raw_text,
                current_lang=target_lang,
                current_translation=translated_text,
                detected_lang=detected_lang,
                source_author=message.author,
                source_jump_url=message.jump_url,
                requester=user,
                is_public=True,
            )
            await send_container_response(channel, view.build_card(), view=view, reference=message)
        else:
            dm_view = TranslationInteractiveView(
                bot=self.bot,
                source_text=raw_text,
                current_lang=target_lang,
                current_translation=translated_text,
                detected_lang=detected_lang,
                source_author=message.author,
                source_jump_url=message.jump_url,
                requester=user,
                is_public=False,
                allow_share=True,
            )
            try:
                await send_container_response(
                    user,
                    dm_view.build_card(),
                    view=dm_view,
                    content=f"**Translation for message in {channel.mention}:**",
                )
            except discord.Forbidden:
                await send_container_response(channel, dm_view.build_card(), view=dm_view, reference=message)

    # ─── CONTEXT MENU COMMAND ────────────────────────────────────────────────

    async def _context_menu_translate(self, interaction: discord.Interaction, message: discord.Message) -> None:
        """Right-click context menu: Translate message with interactive language dropdown."""
        blocked = self._check_translator_access(
            interaction.user.id,
            interaction.guild.id if interaction.guild else None,
            interaction.channel_id,
        )
        if blocked:
            await interaction.response.send_message(blocked, ephemeral=True)
            return

        text = _extract_message_text(message)
        if not text:
            await interaction.response.send_message("This message contains no readable text to translate.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        settings = self.bot.translator_mgr.get_settings(interaction.guild.id) if interaction.guild else {}
        default_lang = str(settings.get("default_lang") or "en")

        await self._dispatch_translation_card(
            dispatch_target=interaction,
            source_text=text,
            requested_lang=default_lang,
            guild_id=interaction.guild.id if interaction.guild else None,
            source_author=message.author,
            source_jump_url=message.jump_url,
            requester=interaction.user,
            ephemeral=True,
            allow_share=True,
        )

    # ─── HYBRID / PREFIX / SLASH COMMANDS ────────────────────────────────────

    @commands.command(
        name="translate",
        aliases=["tl"],
        description="Translate a replied message or inline text with a live language dropdown.",
    )
    async def translate_prefix(self, ctx: CustomContext, *, text: str = "") -> None:
        """Translate a replied message (?tl / ?tl hi) or standalone text (?tl <lang> <text>)."""
        blocked = self._check_translator_access(
            ctx.author.id,
            ctx.guild.id if ctx.guild else None,
            ctx.channel.id if ctx.channel else None,
        )
        if blocked:
            card = KyroContainer(accent_color=None)
            card.add_text(f"**{blocked}**")
            await send_container_response(ctx, card, ephemeral=True)
            return

        replied_msg = await self._resolve_replied_message(ctx.message) if ctx.message else None
        lang_arg, inline_text = self._parse_prefix_args(text, is_reply=replied_msg is not None)

        if inline_text:
            await self._dispatch_translation_card(
                dispatch_target=ctx,
                source_text=inline_text,
                requested_lang=lang_arg,
                guild_id=ctx.guild.id if ctx.guild else None,
                source_author=ctx.author,
                source_jump_url=ctx.message.jump_url if ctx.message else None,
                requester=ctx.author,
                reference_msg=ctx.message,
                ephemeral=False,
            )
            return

        if replied_msg:
            replied_text = _extract_message_text(replied_msg)
            if not replied_text:
                card = KyroContainer(accent_color=None)
                card.add_text("**That message has no readable text to translate.**")
                await send_container_response(ctx, card, ephemeral=True)
                return
            await self._dispatch_translation_card(
                dispatch_target=ctx,
                source_text=replied_text,
                requested_lang=lang_arg,
                guild_id=ctx.guild.id if ctx.guild else None,
                source_author=replied_msg.author,
                source_jump_url=replied_msg.jump_url,
                requester=ctx.author,
                reference_msg=replied_msg,
                ephemeral=False,
            )
            return

        await self._send_usage_card(ctx)

    async def _handle_slash_translate(
        self,
        interaction: discord.Interaction,
        text: str,
        language: Optional[str] = None,
        private: bool = False,
    ) -> None:
        """Shared handler for /translate and /tl slash commands."""
        blocked = self._check_translator_access(
            interaction.user.id,
            interaction.guild.id if interaction.guild else None,
            interaction.channel_id,
        )
        if blocked:
            await interaction.response.send_message(blocked, ephemeral=True)
            return

        clean = text.strip()
        if not clean:
            await interaction.response.send_message("Please provide text to translate.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=private)
        await self._dispatch_translation_card(
            dispatch_target=interaction,
            source_text=clean,
            requested_lang=language,
            guild_id=interaction.guild.id if interaction.guild else None,
            source_author=interaction.user,
            requester=interaction.user,
            ephemeral=private,
            allow_share=private,
        )

    @app_commands.command(name="translate", description="Translate text with an interactive 22-language switcher")
    @app_commands.describe(
        text="Text to translate",
        language="Target language (leave blank for smart auto-detect)",
        private="Show only to you (default: public for everyone)",
    )
    @app_commands.autocomplete(language=_language_autocomplete)
    async def translate_slash(
        self,
        interaction: discord.Interaction,
        text: str,
        language: Optional[str] = None,
        private: bool = False,
    ) -> None:
        await self._handle_slash_translate(interaction, text, language=language, private=private)

    @app_commands.command(name="tl", description="Quick shortcut: translate text with an interactive language switcher")
    @app_commands.describe(
        text="Text to translate",
        language="Target language (leave blank for smart auto-detect)",
        private="Show only to you (default: public for everyone)",
    )
    @app_commands.autocomplete(language=_language_autocomplete)
    async def tl_slash(
        self,
        interaction: discord.Interaction,
        text: str,
        language: Optional[str] = None,
        private: bool = False,
    ) -> None:
        await self._handle_slash_translate(interaction, text, language=language, private=private)

    @app_commands.command(name="translator-settings", description="Configure server translation settings")
    @app_commands.describe(
        enabled="Enable or disable the entire translation suite",
        reactions="Enable or disable flag reaction translations",
        delivery="How flag reaction translations are delivered",
        default_lang="Default target language for ?tl / tl replies",
        toggle_channel="Disable or re-enable translation in a specific channel",
    )
    @app_commands.choices(
        delivery=[
            app_commands.Choice(name="Private DM / Ephemeral", value="ephemeral"),
            app_commands.Choice(name="Public Channel Reply", value="public"),
        ]
    )
    @app_commands.autocomplete(default_lang=_language_autocomplete)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def translator_settings(
        self,
        interaction: discord.Interaction,
        enabled: Optional[bool] = None,
        reactions: Optional[bool] = None,
        delivery: Optional[app_commands.Choice[str]] = None,
        default_lang: Optional[str] = None,
        toggle_channel: Optional[discord.TextChannel] = None,
    ) -> None:
        """Admin configuration for server translation."""
        if not interaction.guild:
            return

        if default_lang and not resolve_language_code(default_lang):
            await interaction.response.send_message(
                f"Unsupported default language `{default_lang}`.",
                ephemeral=True,
            )
            return

        deliv_val = delivery.value if delivery else None
        await self.bot.translator_mgr.update_settings(
            guild_id=interaction.guild.id,
            is_enabled=enabled,
            reaction_enabled=reactions,
            target_mode=deliv_val,
            default_lang=default_lang,
        )
        if toggle_channel is not None:
            await self.bot.translator_mgr.toggle_disabled_channel(interaction.guild.id, toggle_channel.id)

        conf = self.bot.translator_mgr.get_settings(interaction.guild.id)
        def_name = LANGUAGE_NAMES.get(conf.get("default_lang", "en"), "English")
        disabled_count = len(conf.get("disabled_channels") or set())

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=(
                "### ⚙️ Translator Settings Updated\n"
                f"> Configuration for **{interaction.guild.name}** has been saved."
            )
        )
        container.add_separator(divider=True)
        container.add_text(
            f"• **Status:** `{'Enabled' if conf['is_enabled'] else 'Disabled'}`\n"
            f"• **Flag Reactions:** `{'Active' if conf['reaction_enabled'] else 'Inactive'}` ({conf['target_mode'].capitalize()})\n"
            f"• **Default Target:** `{def_name}` | **Blocked Channels:** `{disabled_count}`"
        )
        await send_container_response(interaction, container, ephemeral=True)


async def setup(bot: KyroBot) -> None:
    await bot.add_cog(Translator(bot))
