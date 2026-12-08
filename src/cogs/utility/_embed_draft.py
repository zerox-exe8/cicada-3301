"""
Kyro Discord Bot - Embed Builder Data Model and Placeholder Helpers
Extracted from embed_builder.py to keep the Cog lean and maintainable.
"""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING, Any

import discord

from src.utils.containers import KyroContainer

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.EmbedBuilder")


def apply_placeholders(
    text: str | None,
    user: discord.Member | discord.User | None,
    guild: discord.Guild | None,
    channel: discord.abc.GuildChannel | discord.Thread | discord.abc.Messageable | None = None,
    bot: KyroBot | None = None,
) -> str:
    """Replace comprehensive dynamic template variables in text."""
    if not text:
        return ""

    now = discord.utils.utcnow()
    replacements: dict[str, str] = {
        # Timestamps
        "{timestamp}": f"<t:{int(now.timestamp())}:f>",
        "{timestamp.short_datetime}": f"<t:{int(now.timestamp())}:f>",
        "{timestamp.long_datetime}": f"<t:{int(now.timestamp())}:F>",
        "{timestamp.short_date}": f"<t:{int(now.timestamp())}:d>",
        "{timestamp.long_date}": f"<t:{int(now.timestamp())}:D>",
        "{timestamp.short_time}": f"<t:{int(now.timestamp())}:t>",
        "{timestamp.long_time}": f"<t:{int(now.timestamp())}:T>",
        "{timestamp.relative}": f"<t:{int(now.timestamp())}:R>",
        "{relative_time}": f"<t:{int(now.timestamp())}:R>",
        "{date}": now.strftime("%Y-%m-%d"),
        "{time}": now.strftime("%H:%M:%S UTC"),
        "{unix}": str(int(now.timestamp())),
    }

    if user:
        u_mention = user.mention
        created_ts = int(user.created_at.timestamp())
        replacements.update({
            "@{user.mention}": u_mention,
            "@{member.mention}": u_mention,
            "<@{user.mention}>": u_mention,
            "<@{member.mention}>": u_mention,
            "<@{user.id}>": u_mention,
            "<@{member.id}>": u_mention,
            "@{user.id}": u_mention,
            "@{member.id}": u_mention,
            "<@{user}>": u_mention,
            "<@{member}>": u_mention,
            "@{user}": u_mention,
            "@{member}": u_mention,
            "@{mention}": u_mention,
            "{user.mention}": u_mention,
            "{member.mention}": u_mention,
            "{user_mention}": u_mention,
            "{member_mention}": u_mention,
            "{user}": u_mention,
            "{member}": u_mention,
            "{mention}": u_mention,
            "{user.name}": user.name,
            "{user.display_name}": user.display_name,
            "{user.id}": str(user.id),
            "{avatar}": str(user.display_avatar.url),
            "{user.avatar}": str(user.display_avatar.url),
            "{user.avatar_url}": str(user.display_avatar.url),
            "{user.default_avatar_url}": str(user.default_avatar.url),
            "{user.created_at}": user.created_at.strftime("%Y-%m-%d"),
            "{user.created_at_timestamp}": f"<t:{created_ts}:R>",
            "{user.bot}": str(user.bot),
        })
        if isinstance(user, discord.Member):
            joined_ts = int(user.joined_at.timestamp()) if user.joined_at else 0
            replacements.update({
                "{user.joined_at}": user.joined_at.strftime("%Y-%m-%d") if user.joined_at else "N/A",
                "{user.joined_at_timestamp}": f"<t:{joined_ts}:R>" if joined_ts else "N/A",
                "{user.top_role}": user.top_role.name if user.top_role else "None",
                "{user.top_role_mention}": user.top_role.mention if user.top_role else "None",
                "{user.roles_count}": str(len(user.roles) - 1),
                "{user.color}": str(user.color),
            })

    if guild:
        guild_created_ts = int(guild.created_at.timestamp())
        m_cnt = guild.member_count or 0
        m_fmt = f"{m_cnt:,}"
        n = m_cnt
        if 11 <= (n % 100) <= 13:
            sfx = "th"
        else:
            sfx = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        ord_val = f"{n:,}{sfx}"

        replacements.update({
            "{server}": guild.name,
            "{server.name}": guild.name,
            "{server.id}": str(guild.id),
            "{count}": m_fmt,
            "{member_count}": m_fmt,
            "{members}": m_fmt,
            "{count.ordinal}": ord_val,
            "{server.members}": str(m_cnt),
            "{server.member_count}": str(m_cnt),
            "{server.icon}": str(guild.icon.url) if guild.icon else "",
            "{server.icon_url}": str(guild.icon.url) if guild.icon else "",
            "{server.banner}": str(guild.banner.url) if guild.banner else "",
            "{server.banner_url}": str(guild.banner.url) if guild.banner else "",
            "{server.splash}": str(guild.splash.url) if guild.splash else "",
            "{server.splash_url}": str(guild.splash.url) if guild.splash else "",
            "{server.owner_id}": str(guild.owner_id),
            "{server.created_at}": guild.created_at.strftime("%Y-%m-%d"),
            "{server.created_at_timestamp}": f"<t:{guild_created_ts}:R>",
            "{server.boost_count}": str(guild.premium_subscription_count or 0),
            "{server.boosts}": str(guild.premium_subscription_count or 0),
            "{server.boost_tier}": str(guild.premium_tier),
            "{server.tier}": str(guild.premium_tier),
            "{server.roles_count}": str(len(guild.roles)),
            "{server.channels_count}": str(len(guild.channels)),
        })
        if guild.owner:
            replacements.update({
                "{server.owner}": guild.owner.display_name,
                "{server.owner.name}": guild.owner.name,
                "{server.owner.mention}": guild.owner.mention,
            })

    if channel:
        replacements.update({
            "{channel}": getattr(channel, "mention", f"#{channel}"),
            "{channel.name}": getattr(channel, "name", str(channel)),
            "{channel.id}": str(getattr(channel, "id", 0)),
            "{channel.mention}": getattr(channel, "mention", f"#{channel}"),
            "{channel.topic}": getattr(channel, "topic", "") or "",
        })

    if bot and bot.user:
        replacements.update({
            "{bot}": bot.user.mention,
            "{bot.name}": bot.user.name,
            "{bot.id}": str(bot.user.id),
            "{bot.avatar}": str(bot.user.display_avatar.url),
            "{bot.avatar_url}": str(bot.user.display_avatar.url),
            "{bot.prefix}": bot.guild_mgr.get_prefix(guild.id if guild else None) if hasattr(bot, "guild_mgr") else "?",
            "{bot.ping}": f"{round(bot.latency * 1000)}ms" if bot.latency else "0ms",
            "{bot.latency}": f"{round(bot.latency * 1000)}ms" if bot.latency else "0ms",
            "{bot.guilds_count}": str(len(bot.guilds)),
        })

    result = text
    for key, val in replacements.items():
        result = result.replace(key, str(val))

    if user:
        result = re.sub(r"(?i)(?<!<)@(?:user|member)\b", user.mention, result)
        result = re.sub(r"@+<@!?(\d+)>", r"<@\1>", result)
        result = re.sub(r"<+@*<@!?(\d+)>*>", r"<@\1>", result)

    return result


def convert_html_to_markdown(text: str) -> str:
    """Convert basic HTML tags to Discord Markdown format."""
    if not text:
        return ""
    t = text
    t = re.sub(r"<blockquote>(.*?)</blockquote>", r"> \1\n", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<(?:b|strong)>(.*?)</(?:b|strong)>", r"**\1**", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<(?:i|em)>(.*?)</(?:i|em)>", r"*\1*", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<u>(.*?)</u>", r"__\1__", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<(?:s|strike|del)>(.*?)</(?:s|strike|del)>", r"~~\1~~", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r'<a\s+href=["\'](.*?)["\']>(.*?)</a>', r"[\2](\1)", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<code>(.*?)</code>", r"`\1`", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.IGNORECASE)
    t = re.sub(r"<p>(.*?)</p>", r"\1\n", t, flags=re.IGNORECASE | re.DOTALL)
    return t


def clean_description_markdown(text: str) -> str:
    """Ensure Discord blockquote (>) and markdown syntax renders properly."""
    if not text:
        return ""
    lines = text.split("\n")
    fixed_lines = []
    for line in lines:
        # If user wrote '>text' without space, convert to '> text' so Discord recognizes blockquote
        if re.match(r"^>([^\s>].*)$", line):
            fixed_lines.append(f"> {line[1:]}")
        else:
            fixed_lines.append(line)
    return "\n".join(fixed_lines)


def parse_markdown_link(text: str | None) -> tuple[str | None, str | None]:
    """Extract [Label](url) into (Label, URL)."""
    if not text:
        return None, None
    m = re.match(r"^\[(.*?)\]\((https?://[^\s]+)\)$", text.strip())
    if m:
        return m.group(1), m.group(2)
    return text.strip(), None


def format_title_line(text: str, url: str | None = None) -> str:
    """Format title text preserving blockquotes, headers, and custom markdown without unwanted bolding."""
    if not text:
        return ""
    if url and url.startswith("http"):
        return f"**[{text}]({url})**"
    stripped = text.strip()
    if stripped.startswith(("#", ">", "-#", "*", "_", "`")):
        return text
    return f"**{text}**"


# ─── Data Model ───────────────────────────────────────────────────────────────

class ContainerDraft:
    """Modular data model for custom Components V2 container cards."""

    def __init__(self) -> None:
        self.author_name: str | None = None
        self.author_icon_url: str | None = None
        self.author_url: str | None = None

        self.title: str | None = "Kyro Custom Card"
        self.title_url: str | None = None

        self.description: str | None = "This is your live Components V2 preview. Edit options below to customize."

        self.fields: list[dict[str, str]] = []  # [{"name": "...", "value": "..."}]

        self.top_image_url: str | None = None
        self.thumbnail_url: str | None = None
        self.image_url: str | None = None

        self.footer_text: str | None = None
        self.footer_icon_url: str | None = None
        self.divider_line: bool = True
        self.timestamp: bool = False

        self.accent_hex: str | None = None
        self.buttons: list[dict[str, str]] = []  # [{"label": "...", "url": "..."}]
        self.modules: list[dict[str, Any]] = []  # [{"id": "mod_0", "label": "...", "description": "...", "page_title": "...", "content": "..."}]

    def get_accent_int(self) -> int | None:
        if not self.accent_hex or self.accent_hex.strip().lower() in ["none", "dark", "default"]:
            return None
        clean = self.accent_hex.strip().lstrip("#")
        try:
            return int(clean, 16)
        except ValueError:
            return None

    def to_container(
        self,
        active_module_id: str | None = None,
        user: discord.Member | discord.User | None = None,
        guild: discord.Guild | None = None,
        channel: discord.abc.GuildChannel | discord.Thread | discord.abc.Messageable | None = None,
        bot: KyroBot | None = None,
        default_avatar: str | None = None,
        include_controls: bool = True,
    ) -> KyroContainer:
        """Convert draft into a Discord Components V2 KyroContainer with dynamic module page support."""
        container = KyroContainer(accent_color=self.get_accent_int())

        def parse(t: str | None) -> str:
            if not t:
                return ""
            return apply_placeholders(t, user=user, guild=guild, channel=channel, bot=bot)

        # Check for active module page
        active_mod: dict[str, Any] | None = None
        if active_module_id and active_module_id not in ["home", "mod_home"]:
            for idx, m in enumerate(self.modules):
                if m.get("id") == active_module_id or f"mod_{idx}" == active_module_id or m.get("label") == active_module_id:
                    active_mod = m
                    break

        if active_mod:
            # ─── ACTIVE MODULE SUB-PAGE VIEW (Clean Standalone) ───────────────
            page_title = active_mod.get("page_title") or active_mod.get("label") or "Page"
            page_title_parsed = parse(page_title)
            formatted_title = format_title_line(page_title_parsed)
            page_content_parsed = clean_description_markdown(parse(active_mod.get("content", "")))

            # Thumbnail for module if set, else fallback to global thumbnail
            mod_thumb = active_mod.get("thumbnail_url") or self.thumbnail_url or self.author_icon_url
            mod_thumb_parsed = parse(mod_thumb)
            accessory_dict = None
            if mod_thumb_parsed and mod_thumb_parsed.startswith("http"):
                accessory_dict = {
                    "type": 11,
                    "media": {"url": mod_thumb_parsed},
                }

            if self.divider_line:
                container.add_section(content=formatted_title, accessory=accessory_dict)
                if page_content_parsed:
                    container.add_separator(divider=True)
                    container.add_text(page_content_parsed)
            else:
                combined = f"{formatted_title}\n{page_content_parsed}" if page_content_parsed else formatted_title
                container.add_section(content=combined, accessory=accessory_dict)

        else:
            # ─── BASE OVERVIEW VIEW ──────────────────────────────────────────
            # top Header Banner Image (If set, placed at the VERY TOP of the card)
            top_banner_url = parse(self.top_image_url)
            if top_banner_url and top_banner_url.startswith("http"):
                container.components.append({
                    "type": 12,
                    "items": [{"media": {"url": top_banner_url}}],
                })
                if self.divider_line:
                    container.add_separator(divider=True)

            author_raw = parse(self.author_name)
            author_text, author_url_extracted = parse_markdown_link(author_raw)
            final_author_url = self.author_url or author_url_extracted

            title_raw = parse(self.title)
            title_text, title_url_extracted = parse_markdown_link(title_raw)
            final_title_url = self.title_url or title_url_extracted

            desc_text = clean_description_markdown(parse(self.description))

            thumb_url = parse(self.thumbnail_url or self.author_icon_url)
            accessory_dict = None
            if thumb_url and thumb_url.startswith("http"):
                accessory_dict = {
                    "type": 11,
                    "media": {"url": thumb_url},
                }

            top_lines = []
            if author_text and title_text:
                if final_author_url and final_author_url.startswith("http"):
                    top_lines.append(f"-# **[{author_text}]({final_author_url})**")
                else:
                    top_lines.append(f"-# **{author_text}**" if not author_text.startswith(("#", ">", "-#", "*", "_", "`")) else author_text)
                top_lines.append(format_title_line(title_text, final_title_url))
            elif author_text:
                if final_author_url and final_author_url.startswith("http"):
                    top_lines.append(f"**[{author_text}]({final_author_url})**")
                else:
                    top_lines.append(f"**{author_text}**" if not author_text.startswith(("#", ">", "-#", "*", "_", "`")) else author_text)
            elif title_text:
                top_lines.append(format_title_line(title_text, final_title_url))

            if top_lines:
                top_header_content = "\n".join(top_lines)
                container.add_section(content=top_header_content, accessory=accessory_dict)
            elif accessory_dict:
                container.add_section(content="\u200b", accessory=accessory_dict)

            if desc_text:
                if container.components and self.divider_line:
                    container.add_separator(divider=True)
                container.add_text(desc_text)

            # Custom Fields (Only on Main Overview)
            if self.fields:
                field_lines = []
                for f in self.fields:
                    f_name = parse(f.get("name", ""))
                    f_val = parse(f.get("value", ""))
                    if f_name and f_val:
                        field_lines.append(f"**{f_name}**\n{f_val}")
                    elif f_name:
                        field_lines.append(f"**{f_name}**")
                    elif f_val:
                        field_lines.append(f_val)

                if field_lines:
                    if container.components and self.divider_line:
                        container.add_separator(divider=True)
                    container.add_text("\n\n".join(field_lines))

            # Large Banner Image (Only on Main Overview)
            banner_url = parse(self.image_url)
            if banner_url and banner_url.startswith("http"):
                if container.components and self.divider_line:
                    container.add_separator(divider=True)
                container.components.append({
                    "type": 12,
                    "items": [{"media": {"url": banner_url}}],
                })

        # Footer Subtext (Only on Main Overview, NOT on Module Sub-Pages)
        if not active_mod:
            footer_raw = parse(self.footer_text)
            footer_parts = []
            if footer_raw:
                footer_parts.append(footer_raw)
            if self.timestamp:
                import datetime
                now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                footer_parts.append(now_str)

            if footer_parts:
                if container.components and self.divider_line:
                    container.add_separator(divider=True)
                container.add_text(f"-# {' • '.join(footer_parts)}")

        # ─── SHARED CONTROLS (Modules Dropdown & Buttons at the bottom) ─────

        # Dropdown Module Switcher (Always inside the card container)
        if self.modules:
            select_opts = [
                {
                    "label": "Main Overview",
                    "value": "mod_home",
                    "description": "Return to original card overview",
                    "default": (active_mod is None),
                }
            ]
            for idx, mod in enumerate(self.modules[:24]):
                mod_id = mod.get("id", f"mod_{idx}")
                is_selected = (active_mod is not None and active_mod.get("id") == mod_id)
                select_opts.append({
                    "label": parse(mod.get("label", f"Page {idx + 1}"))[:100],
                    "value": mod_id,
                    "description": parse(mod.get("description", ""))[:100] if mod.get("description") else None,
                    "default": is_selected,
                })
            container.add_action_row([
                {
                    "type": 3,
                    "custom_id": "card_module_select",
                    "placeholder": "Select a module / page...",
                    "options": select_opts,
                }
            ])

        # Link Buttons Row (Always at the very bottom of the card)
        if self.buttons:
            btn_comps = []
            for b in self.buttons[:5]:
                btn_comps.append({
                    "type": 2,
                    "style": 5,  # Link URL Button
                    "label": parse(b.get("label", "Link")),
                    "url": parse(b.get("url", "https://discord.com")),
                })
            container.add_action_row(btn_comps)

        if not container.components:
            container.add_text("*Empty card preview. Use the controls below to add content.*")

        container._fallback_embed = self.to_embed(
            active_module_id=active_module_id,
            user=user,
            guild=guild,
            channel=channel,
            bot=bot,
            default_avatar=default_avatar,
        )

        return container

    def to_embed(
        self,
        active_module_id: str | None = None,
        user: discord.Member | discord.User | None = None,
        guild: discord.Guild | None = None,
        channel: discord.abc.GuildChannel | discord.Thread | discord.abc.Messageable | None = None,
        bot: KyroBot | None = None,
        default_avatar: str | None = None,
    ) -> discord.Embed:
        """Convert draft into a standard rich discord.Embed with full formatting."""
        def parse(t: str | None) -> str:
            if not t:
                return ""
            return apply_placeholders(t, user=user, guild=guild, channel=channel, bot=bot)

        active_mod: dict[str, Any] | None = None
        if active_module_id and active_module_id not in ["home", "mod_home"]:
            for idx, m in enumerate(self.modules):
                if m.get("id") == active_module_id or f"mod_{idx}" == active_module_id or m.get("label") == active_module_id:
                    active_mod = m
                    break

        accent = self.get_accent_int()
        embed = discord.Embed(color=accent if accent is not None else None)

        if active_mod:
            page_title = active_mod.get("page_title") or active_mod.get("label") or "Page"
            embed.title = parse(page_title)
            embed.description = clean_description_markdown(parse(active_mod.get("content", "")))
        else:
            author_raw = parse(self.author_name)
            author_text, author_url_extracted = parse_markdown_link(author_raw)
            final_author_url = self.author_url or author_url_extracted
            author_icon = parse(self.author_icon_url)
            if author_text:
                embed.set_author(
                    name=author_text,
                    url=final_author_url if (final_author_url and final_author_url.startswith("http")) else None,
                    icon_url=author_icon if (author_icon and author_icon.startswith("http")) else None,
                )

            title_raw = parse(self.title)
            title_text, title_url_extracted = parse_markdown_link(title_raw)
            final_title_url = self.title_url or title_url_extracted
            if title_text:
                embed.title = title_text
                if final_title_url and final_title_url.startswith("http"):
                    embed.url = final_title_url

            embed.description = clean_description_markdown(parse(self.description))

            if self.fields:
                for f in self.fields:
                    fn = parse(f.get("name", ""))
                    fv = parse(f.get("value", ""))
                    if fn and fv:
                        embed.add_field(name=fn, value=fv, inline=False)

            banner_url = parse(self.image_url)
            if banner_url and banner_url.startswith("http"):
                embed.set_image(url=banner_url)

        thumb_url = parse(self.thumbnail_url or self.author_icon_url)
        if thumb_url and thumb_url.startswith("http"):
            embed.set_thumbnail(url=thumb_url)

        footer_raw = parse(self.footer_text)
        footer_icon = parse(self.footer_icon_url)
        if footer_raw:
            embed.set_footer(
                text=footer_raw,
                icon_url=footer_icon if (footer_icon and footer_icon.startswith("http")) else None,
            )
        if self.timestamp:
            import datetime
            embed.timestamp = datetime.datetime.now(datetime.timezone.utc)

        return embed

    def to_dict(self) -> dict[str, Any]:
        return {
            "author_name": self.author_name,
            "author_icon_url": self.author_icon_url,
            "author_url": self.author_url,
            "title": self.title,
            "title_url": self.title_url,
            "description": self.description,
            "fields": self.fields,
            "top_image_url": self.top_image_url,
            "thumbnail_url": self.thumbnail_url,
            "image_url": self.image_url,
            "footer_text": self.footer_text,
            "footer_icon_url": self.footer_icon_url,
            "divider_line": self.divider_line,
            "timestamp": self.timestamp,
            "accent_hex": self.accent_hex,
            "buttons": self.buttons,
            "modules": self.modules,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ContainerDraft:
        draft = cls()
        draft.author_name = data.get("author_name")
        draft.author_icon_url = data.get("author_icon_url")
        draft.author_url = data.get("author_url")
        draft.title = data.get("title")
        draft.title_url = data.get("title_url")
        draft.description = data.get("description")
        draft.fields = data.get("fields", [])
        draft.top_image_url = data.get("top_image_url") or data.get("top_banner_url")
        draft.thumbnail_url = data.get("thumbnail_url")
        draft.image_url = data.get("image_url") or data.get("banner_url") or data.get("bottom_image_url")
        draft.footer_text = data.get("footer_text")
        draft.footer_icon_url = data.get("footer_icon_url")
        draft.divider_line = data.get("divider_line", True)
        draft.timestamp = bool(data.get("timestamp", False))
        draft.accent_hex = data.get("accent_hex")
        draft.buttons = data.get("buttons", [])
        draft.modules = data.get("modules") or data.get("faq_options") or []
        return draft

    @classmethod
    def from_raw_payload(cls, raw: str) -> ContainerDraft:
        """Parse raw JSON (Discohook, standard Discord Embed, or internal dict) and HTML."""
        cleaned = raw.strip()
        draft = cls()

        try:
            parsed_json = json.loads(cleaned)
            if isinstance(parsed_json, dict):
                # Check for Discohook / Standard Embed format: {"embeds": [{...}]}
                if "embeds" in parsed_json and isinstance(parsed_json["embeds"], list) and parsed_json["embeds"]:
                    emb = parsed_json["embeds"][0]
                    draft.title = emb.get("title")
                    draft.description = convert_html_to_markdown(emb.get("description", ""))
                    draft.title_url = emb.get("url")
                    if "author" in emb:
                        draft.author_name = emb["author"].get("name")
                        draft.author_icon_url = emb["author"].get("icon_url")
                        draft.author_url = emb["author"].get("url")
                    if "thumbnail" in emb:
                        draft.thumbnail_url = emb["thumbnail"].get("url")
                    if "image" in emb:
                        draft.image_url = emb["image"].get("url")
                    if "top_image" in emb:
                        draft.top_image_url = emb["top_image"].get("url")
                    if "footer" in emb:
                        draft.footer_text = emb["footer"].get("text")
                        draft.footer_icon_url = emb["footer"].get("icon_url")
                    if "color" in emb:
                        draft.accent_hex = f"#{emb['color']:06x}"
                    if "fields" in emb and isinstance(emb["fields"], list):
                        draft.fields = [{"name": f.get("name", ""), "value": convert_html_to_markdown(f.get("value", ""))} for f in emb["fields"]]
                    return draft

                if "title" in parsed_json or "description" in parsed_json or "fields" in parsed_json or "modules" in parsed_json:
                    return cls.from_dict(parsed_json)
        except Exception as parse_err:
            logger.debug(f"JSON draft parse notice: {parse_err}")

        # Plain text / HTML fallback
        draft.description = convert_html_to_markdown(cleaned)
        return draft


