"""
Kyro Discord Bot - Advanced Dual Embed & Card Builder
Top Container: Real-time Live Preview Card.
Bottom Container: 5-Step Control Dashboard with full editing capabilities.
Includes Discohook/JSON/HTML raw import, dynamic variable engine, FAQ dropdowns, and button rows.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from src.core.context import CustomContext
from src.utils.containers import (
    KyroContainer,
    build_container_payload,
    edit_container_response,
    send_container_response,
)

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.EmbedBuilder")


# ─── Dynamic Variable Parser ──────────────────────────────────────────────────
from src.cogs.utility._embed_draft import (
    ContainerDraft,
    apply_placeholders,
    clean_description_markdown,
    convert_html_to_markdown,
    format_title_line,
    parse_markdown_link,
)

__all__ = [
    "ContainerDraft",
    "EmbedBuilder",
    "EmbedBuilderView",
    "apply_placeholders",
    "clean_description_markdown",
    "convert_html_to_markdown",
    "format_title_line",
    "parse_markdown_link",
]


from src.cogs.utility._embed_modals import (
    AddButtonModal,
    AddFieldModal,
    AddModuleModal,
    ButtonManagementPicker,
    ContentModal,
    FieldManagementPicker,
    ModuleManagementPicker,
    RawImportModal,
    SaveModal,
    VisualsModal,
)

__all__ += [
    "AddButtonModal",
    "AddFieldModal",
    "AddModuleModal",
    "ButtonManagementPicker",
    "ContentModal",
    "FieldManagementPicker",
    "ModuleManagementPicker",
    "RawImportModal",
    "SaveModal",
    "VisualsModal",
]

# ─── Dual-Container View (Builder Dashboard) ──────────────────────────────────

class EmbedBuilderView(discord.ui.View):
    """5-Step builder control view."""
    active_views: dict[int, EmbedBuilderView] = {}

    SLIDES = [
        ("content", "Step 1: Content & Theme", "Title, Author, Description, Accent Color"),
        ("visuals", "Step 2: Images & Footer", "Thumbnail, Banner Image, Footer Text/Icon, Timestamp"),
        ("fields", "Step 3: Custom Fields", "Add, edit, or remove structured fields (up to 25)"),
        ("interactive", "Step 4: Buttons & Modules", "Interactive link buttons and FAQ dropdown sub-pages"),
        ("dispatch", "Step 5: Dispatch & Raw", "Send to channel, Test in DM, Raw JSON import"),
    ]

    def __init__(
        self,
        bot: KyroBot,
        author: discord.User | discord.Member,
        draft: ContainerDraft | None = None,
        template_name: str | None = None,
    ) -> None:
        super().__init__(timeout=900)
        self.bot: KyroBot = bot
        self.author: discord.User | discord.Member = author
        self.draft: ContainerDraft = draft or ContainerDraft()
        self.template_name: str | None = template_name
        self.current_slide_idx: int = 0  # 0 to 4
        self.preview_module_id: str | None = None
        self.message_id: int | None = None
        self.channel_id: int | None = None
        self.guild_id: int | None = getattr(author, "guild", None).id if getattr(author, "guild", None) else None
        self._setup_dynamic_buttons()

    async def on_timeout(self) -> None:
        """Release reference from active_views map when builder session expires."""
        if self.message_id:
            EmbedBuilderView.active_views.pop(self.message_id, None)

    def _setup_dynamic_buttons(self) -> None:
        self._sync_controls()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.message:
            self.message_id = interaction.message.id
            self.channel_id = interaction.channel_id
        if interaction.guild_id:
            self.guild_id = interaction.guild_id
        if interaction.user.id != self.author.id:
            c = KyroContainer()
            c.add_section(
                content=f"**Access Denied**\n> Only {self.author.mention} can control this embed builder session."
            )
            await send_container_response(interaction, c, ephemeral=True)
            return False
        return True

    def get_dual_containers(
        self,
        guild: discord.Guild | None,
        channel: discord.abc.GuildChannel | discord.Thread | discord.abc.Messageable | None,
    ) -> list[KyroContainer]:
        avatar_url = str(self.bot.user.display_avatar.url) if self.bot and self.bot.user else ""

        # Top Container: Live Preview Card
        top_container = self.draft.to_container(
            active_module_id=self.preview_module_id,
            user=self.author,
            guild=guild,
            channel=channel,
            bot=self.bot,
            default_avatar=avatar_url,
            include_controls=False,
        )

        # Bottom Container: 5-Step Control Console
        bottom_container = KyroContainer(accent_color=None)
        slide_key, slide_title, slide_desc = self.SLIDES[self.current_slide_idx]

        bottom_container.add_section(
            content=(
                f"**Embed Builder Dashboard** • {slide_title}\n"
                f"> {slide_desc}"
            )
        )
        bottom_container.add_separator(divider=True)

        if slide_key == "content":
            t_disp = f"`{self.draft.title}`" if self.draft.title else "*None*"
            a_disp = f"`{self.draft.author_name}`" if self.draft.author_name else "*None*"
            d_disp = f"`{len(self.draft.description or '')} chars`" if self.draft.description else "*None*"
            c_disp = f"`{self.draft.accent_hex}`" if self.draft.accent_hex else "*Dark (Default)*"
            bottom_container.add_text(
                f"**Title:** {t_disp} • **Author:** {a_disp}\n"
                f"**Description:** {d_disp} • **Color:** {c_disp}"
            )
        elif slide_key == "visuals":
            top_img_disp = "Set" if self.draft.top_image_url else "None"
            btm_img_disp = "Set" if self.draft.image_url else "None"
            th_disp = "Set" if self.draft.thumbnail_url else "None"
            ft_disp = "Set" if self.draft.footer_text else "None"
            div_disp = "Enabled" if self.draft.divider_line else "Disabled"
            bottom_container.add_text(
                f"**Top Banner:** `{top_img_disp}` • **Bottom Banner:** `{btm_img_disp}`\n"
                f"**Thumbnail:** `{th_disp}` • **Footer:** `{ft_disp}` • **Divider:** `{div_disp}`"
            )
        elif slide_key == "fields":
            count = len(self.draft.fields)
            if count == 0:
                bottom_container.add_text("**Fields (0/25):** No custom fields added.")
            else:
                names = [f"`#{i+1}: {f.get('name', '')[:16]}`" for i, f in enumerate(self.draft.fields[:6])]
                extra_txt = f" *(+{count - 6} more)*" if count > 6 else ""
                bottom_container.add_text(f"**Fields ({count}/25):** " + " , ".join(names) + extra_txt)
        elif slide_key == "interactive":
            m_count = len(self.draft.modules)
            b_count = len(self.draft.buttons)
            cur_view = "Main Overview"
            if self.preview_module_id and self.preview_module_id.startswith("mod_"):
                try:
                    idx = int(self.preview_module_id.replace("mod_", ""))
                    if 0 <= idx < len(self.draft.modules):
                        cur_view = self.draft.modules[idx].get("label", f"Page {idx+1}")
                except (ValueError, IndexError) as idx_err:
                    logger.debug(f"Module index notice: {idx_err}")

            b_names = [f"`{b.get('label', 'Link')}`" for b in self.draft.buttons[:5]]
            b_str = " , ".join(b_names) if b_names else "*None*"

            bottom_container.add_text(
                f"**Viewing:** `{cur_view}`\n"
                f"**Dropdown Modules ({m_count}/25):** {m_count} Sub-pages configured\n"
                f"**Link Buttons ({b_count}/5):** {b_str}"
            )
        elif slide_key == "dispatch":
            tmpl_name = f"`{self.template_name}`" if self.template_name else "*Unsaved*"
            bottom_container.add_text(
                f"**Template Name:** {tmpl_name}\n"
                "Use the buttons below to dispatch this card to a server channel or test in DM."
            )

        bottom_container.add_separator(divider=True)
        bottom_container.add_text(
            f"-# Step {self.current_slide_idx + 1}/5 • Session for {self.author.display_name}!"
        )
        return [top_container, bottom_container]

    def _sync_controls(self) -> None:
        slide_key, _, _ = self.SLIDES[self.current_slide_idx]

        for item in self.children:
            if isinstance(item, discord.ui.Select) and item.custom_id == "select_slide":
                for opt in item.options:
                    opt.default = (opt.value == slide_key)
            elif isinstance(item, discord.ui.Button):
                if item.custom_id == "btn_action_1":
                    if slide_key == "content":
                        item.label = "Edit Content"
                        item.disabled = False
                    elif slide_key == "visuals":
                        item.label = "Edit Visuals"
                        item.disabled = False
                    elif slide_key == "fields":
                        item.label = "Add Field"
                        item.disabled = (len(self.draft.fields) >= 25)
                    elif slide_key == "interactive":
                        item.label = "Add Module"
                        item.disabled = (len(self.draft.modules) >= 25)
                    elif slide_key == "dispatch":
                        item.label = "Send Channel"
                        item.disabled = False
                elif item.custom_id == "btn_action_2":
                    if slide_key == "content":
                        item.label = "Clear Text"
                        item.disabled = False
                    elif slide_key == "visuals":
                        item.label = "Toggle Line"
                        item.disabled = False
                    elif slide_key == "fields":
                        item.label = "Manage Fields"
                        item.disabled = (len(self.draft.fields) == 0)
                    elif slide_key == "interactive":
                        item.label = "Manage Modules"
                        item.disabled = (len(self.draft.modules) == 0)
                    elif slide_key == "dispatch":
                        item.label = "Test DM"
                        item.disabled = False
                elif item.custom_id == "btn_action_3":
                    if slide_key == "content":
                        item.label = "Reset All"
                        item.disabled = False
                    elif slide_key == "visuals":
                        item.label = "Clear Visuals"
                        item.disabled = False
                    elif slide_key == "fields":
                        item.label = "Clear Fields"
                        item.disabled = (len(self.draft.fields) == 0)
                    elif slide_key == "interactive":
                        item.label = "Add Button"
                        item.disabled = (len(self.draft.buttons) >= 5)
                    elif slide_key == "dispatch":
                        item.label = "Raw JSON"
                        item.disabled = False
                elif item.custom_id == "btn_send":
                    if slide_key == "interactive":
                        item.label = "Manage Buttons"
                        item.disabled = (len(self.draft.buttons) == 0)
                    elif slide_key == "dispatch":
                        item.label = "Save Template"
                        item.disabled = False
                    else:
                        item.label = "Send Embed"
                        item.disabled = False

    async def update_view(self, interaction: discord.Interaction) -> None:
        """Update the dual-container message and auto-save changes."""
        self._sync_controls()

        # Determine if interaction is ephemeral or modal from an ephemeral picker
        is_ephemeral = bool(
            interaction.message and self.message_id and interaction.message.id != self.message_id
        ) or bool(
            interaction.message and hasattr(interaction.message, "flags") and interaction.message.flags.ephemeral
        )

        if not is_ephemeral and interaction.message and not self.message_id:
            self.message_id = interaction.message.id
            self.channel_id = interaction.channel_id
        if interaction.guild_id and not self.guild_id:
            self.guild_id = interaction.guild_id
        if self.message_id:
            EmbedBuilderView.active_views[self.message_id] = self

        if self.template_name and (interaction.guild_id or self.guild_id):
            try:
                gid = interaction.guild_id or self.guild_id or 0
                await self.bot.embed_mgr.save_template(
                    guild_id=gid,
                    name=self.template_name,
                    payload=self.draft.to_dict(),
                    created_by=self.author.id,
                )
            except Exception as e:
                logger.error(f"Failed to auto-save template '{self.template_name}': {e}")

        guild = self.bot.get_guild(self.guild_id) if self.guild_id else (interaction.guild or getattr(self.author, "guild", None))
        channel = self.bot.get_channel(self.channel_id) if self.channel_id else interaction.channel
        containers = self.get_dual_containers(guild, channel)

        updated_via_interaction = False
        if not is_ephemeral and not interaction.response.is_done():
            try:
                await edit_container_response(interaction, containers, view=self)
                updated_via_interaction = True
            except Exception as err:
                logger.warning(f"edit_container_response in update_view: {err}")

        if not updated_via_interaction:
            if not interaction.response.is_done():
                try:
                    await interaction.response.defer()
                except (discord.NotFound, discord.HTTPException) as defer_err:
                    logger.debug(f"Interaction defer notice: {defer_err}")

            if self.channel_id and self.message_id:
                try:
                    payload = build_container_payload(containers, view=self, is_edit=True)
                    await self.bot.http.request(
                        discord.http.Route("PATCH", f"/channels/{self.channel_id}/messages/{self.message_id}"),
                        json=payload,
                    )
                except Exception as patch_err:
                    logger.error(f"Direct channel PATCH failed for message {self.message_id}: {patch_err}")

    async def update_view_channel_patch(self) -> None:
        """Directly sync state to DB and PATCH the main builder message."""
        self._sync_controls()
        if self.template_name:
            try:
                gid = self.guild_id or (self.author.guild.id if hasattr(self.author, "guild") and self.author.guild else 0)
                if gid:
                    await self.bot.embed_mgr.save_template(
                        guild_id=gid,
                        name=self.template_name,
                        payload=self.draft.to_dict(),
                        created_by=self.author.id,
                    )
            except Exception as e:
                logger.error(f"Failed to auto-save template '{self.template_name}': {e}")

        guild = self.bot.get_guild(self.guild_id) if self.guild_id else (self.author.guild if hasattr(self.author, "guild") else None)
        channel = self.bot.get_channel(self.channel_id) if self.channel_id else None
        containers = self.get_dual_containers(guild, channel)

        if self.channel_id and self.message_id:
            try:
                payload = build_container_payload(containers, view=self, is_edit=True)
                await self.bot.http.request(
                    discord.http.Route("PATCH", f"/channels/{self.channel_id}/messages/{self.message_id}"),
                    json=payload,
                )
            except Exception as patch_err:
                logger.error(f"Failed to patch main builder message {self.message_id}: {patch_err}")

    # ─── Dropdown: Direct Slide Selector ──────────────────────────────────────

    @discord.ui.select(
        placeholder="Jump to a step...",
        custom_id="select_slide",
        options=[
            discord.SelectOption(label="Step 1: Content & Theme", value="content", description="Title, Author, Description, Color"),
            discord.SelectOption(label="Step 2: Images & Footer", value="visuals", description="Thumbnail, Banner, Footer Text & Icon, Timestamp"),
            discord.SelectOption(label="Step 3: Custom Fields", value="fields", description="Add, edit, or remove structured sections"),
            discord.SelectOption(label="Step 4: Buttons & Modules", value="interactive", description="Manage link buttons and interactive dropdown modules"),
            discord.SelectOption(label="Step 5: Dispatch & Raw", value="dispatch", description="Send to channel, Save template, Raw JSON import"),
        ],
        row=0,
    )
    async def select_slide(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        val = select.values[0]
        for idx, (k, _, _) in enumerate(self.SLIDES):
            if k == val:
                self.current_slide_idx = idx
                break
        await self.update_view(interaction)

    # ─── Action Buttons (Row 1) ──────────────────────────────────────────────

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.secondary, custom_id="btn_action_1", row=1)
    async def btn_action_1(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        slide_key, _, _ = self.SLIDES[self.current_slide_idx]

        if slide_key == "content":
            await interaction.response.send_modal(ContentModal(self))
        elif slide_key == "visuals":
            await interaction.response.send_modal(VisualsModal(self))
        elif slide_key == "fields":
            if len(self.draft.fields) >= 25:
                c = KyroContainer()
                c.add_section(content="**Limit Reached**\n> Maximum 25 fields allowed.")
                await send_container_response(interaction, c, ephemeral=True)
                return
            await interaction.response.send_modal(AddFieldModal(self))
        elif slide_key == "interactive":
            if len(self.draft.modules) >= 25:
                c = KyroContainer()
                c.add_section(content="**Limit Reached**\n> Maximum 25 dropdown modules allowed.")
                await send_container_response(interaction, c, ephemeral=True)
                return
            await interaction.response.send_modal(AddModuleModal(self))
        elif slide_key == "dispatch":
            await self._open_send_picker(interaction)

    @discord.ui.button(label="Action 2", style=discord.ButtonStyle.secondary, custom_id="btn_action_2", row=1)
    async def btn_action_2(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        slide_key, _, _ = self.SLIDES[self.current_slide_idx]

        if slide_key == "content":
            self.draft.title = None
            self.draft.author_name = None
            self.draft.description = None
            self.draft.accent_hex = None
            await self.update_view(interaction)
        elif slide_key == "visuals":
            self.draft.divider_line = not self.draft.divider_line
            await self.update_view(interaction)
        elif slide_key == "fields":
            if not self.draft.fields:
                await interaction.response.send_modal(AddFieldModal(self))
            else:
                c = KyroContainer()
                c.add_section(content="**Field Management**\n> Select a field to edit or delete:")
                await send_container_response(
                    interaction,
                    c,
                    view=FieldManagementPicker(self),
                    ephemeral=True,
                )
        elif slide_key == "interactive":
            if not self.draft.modules:
                await interaction.response.send_modal(AddModuleModal(self))
            else:
                c = KyroContainer()
                c.add_section(content="**Module Management**\n> Select a module to edit or delete:")
                await send_container_response(
                    interaction,
                    c,
                    view=ModuleManagementPicker(self),
                    ephemeral=True,
                )
        elif slide_key == "dispatch":
            await self._send_test_dm(interaction)

    @discord.ui.button(label="Action 3", style=discord.ButtonStyle.secondary, custom_id="btn_action_3", row=1)
    async def btn_action_3(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        slide_key, _, _ = self.SLIDES[self.current_slide_idx]

        if slide_key == "content":
            self.draft = ContainerDraft()
            await self.update_view(interaction)
        elif slide_key == "visuals":
            self.draft.thumbnail_url = None
            self.draft.image_url = None
            self.draft.footer_text = None
            await self.update_view(interaction)
        elif slide_key == "fields":
            self.draft.fields.clear()
            await self.update_view(interaction)
        elif slide_key == "interactive":
            if len(self.draft.buttons) >= 5:
                c = KyroContainer()
                c.add_section(content="**Limit Reached**\n> Maximum 5 buttons allowed.")
                await send_container_response(interaction, c, ephemeral=True)
                return
            await interaction.response.send_modal(AddButtonModal(self))
        elif slide_key == "dispatch":
            await interaction.response.send_modal(RawImportModal(self))

    @discord.ui.button(label="Send Embed", style=discord.ButtonStyle.secondary, custom_id="btn_send", row=1)
    async def btn_send(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        slide_key, _, _ = self.SLIDES[self.current_slide_idx]
        if slide_key == "interactive":
            if not self.draft.buttons:
                await interaction.response.send_modal(AddButtonModal(self))
            else:
                c = KyroContainer()
                c.add_section(content="**Button Management**\n> Select a button to edit or delete:")
                await send_container_response(
                    interaction,
                    c,
                    view=ButtonManagementPicker(self),
                    ephemeral=True,
                )
        elif slide_key == "dispatch":
            await interaction.response.send_modal(SaveModal(self))
        else:
            await self._open_send_picker(interaction)

    async def _send_test_dm(self, interaction: discord.Interaction) -> None:
        """Dispatch a live test copy of the embed container directly to user DM."""
        container = self.draft.to_container(
            user=self.author,
            guild=interaction.guild,
            bot=self.bot,
        )
        try:
            dm_channel = self.author.dm_channel or await self.author.create_dm()
            await send_container_response(dm_channel, container)
            c = KyroContainer()
            c.add_section(content="**DM Dispatched**\n> Test embed dispatched to your DMs!")
            await send_container_response(interaction, c, ephemeral=True)
        except discord.Forbidden:
            c = KyroContainer()
            c.add_section(content="**DM Failed**\n> Could not send DM. Please enable DMs from server members.")
            await send_container_response(interaction, c, ephemeral=True)
        except Exception as e:
            c = KyroContainer()
            c.add_section(content=f"**DM Failed**\n> Failed to send DM: `{e}`")
            await send_container_response(interaction, c, ephemeral=True)

    async def _open_send_picker(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if not guild:
            c = KyroContainer()
            c.add_section(content="**Environment Error**\n> Cannot send in direct messages.")
            await send_container_response(interaction, c, ephemeral=True)
            return

        def _can_user_post(ch: discord.TextChannel, member: discord.User | discord.Member) -> bool:
            bot_perms = ch.permissions_for(guild.me)
            if not bot_perms.send_messages:
                return False
            if isinstance(member, discord.Member):
                u_perms = ch.permissions_for(member)
                return bool(u_perms.view_channel and u_perms.send_messages)
            return True

        text_channels = [c for c in guild.text_channels if _can_user_post(c, interaction.user)][:25]
        if not text_channels:
            c = KyroContainer()
            c.add_section(content="**Channel Error**\n> No accessible text channels where both you and the bot can send messages.")
            await send_container_response(interaction, c, ephemeral=True)
            return

        select_options = [
            discord.SelectOption(
                label=f"#{c.name}"[:100],
                value=str(c.id),
                description=f"Send embed to #{c.name}"[:100],
            )
            for c in text_channels
        ]

        class ChannelPicker(discord.ui.View):
            def __init__(self, parent_view: EmbedBuilderView) -> None:
                super().__init__(timeout=60)
                self.parent_view = parent_view

            @discord.ui.select(placeholder="Select target channel...", options=select_options)
            async def select_channel(self, inter: discord.Interaction, sel: discord.ui.Select) -> None:
                ch_id = int(sel.values[0])
                target_ch = inter.guild.get_channel(ch_id) if inter.guild else None
                if not target_ch or not isinstance(target_ch, discord.TextChannel):
                    c = KyroContainer()
                    c.add_section(content="**Channel Error**\n> Target channel not found.")
                    await send_container_response(inter, c, ephemeral=True)
                    return
                if isinstance(inter.user, discord.Member):
                    up = target_ch.permissions_for(inter.user)
                    if not up.view_channel or not up.send_messages:
                        c = KyroContainer()
                        c.add_section(content="**Permission Denied**\n> You lack `View Channel` or `Send Messages` in that channel.")
                        await send_container_response(inter, c, ephemeral=True)
                        return

                container = self.parent_view.draft.to_container(
                    user=self.parent_view.author,
                    guild=inter.guild,
                    channel=target_ch,
                    bot=self.parent_view.bot,
                )
                try:
                    target_msg = await send_container_response(target_ch, container)
                    msg_id = None
                    if isinstance(target_msg, dict) and "id" in target_msg:
                        msg_id = int(target_msg["id"])
                    elif hasattr(target_msg, "id"):
                        msg_id = int(target_msg.id)

                    if msg_id:
                        await self.parent_view.bot.embed_mgr.record_interactive_card(
                            guild_id=inter.guild_id or 0,
                            message_id=msg_id,
                            template_name=self.parent_view.template_name,
                            payload=self.parent_view.draft.to_dict(),
                        )
                    c = KyroContainer()
                    c.add_section(content=f"**Card Posted**\n> Card successfully posted to {target_ch.mention}.")
                    await send_container_response(inter, c, ephemeral=True)
                except Exception as e:
                    logger.error(f"Failed to post container card: {e}", exc_info=e)
                    c = KyroContainer()
                    c.add_section(content=f"**Dispatch Error**\n> Failed to post card: `{e}`")
                    await send_container_response(inter, c, ephemeral=True)

        c = KyroContainer()
        c.add_section(content="**Dispatch Card**\n> Select target channel to post card:")
        await send_container_response(interaction, c, view=ChannelPicker(self), ephemeral=True)


# ─── Cog Implementation ──────────────────────────────────────────────────────

class EmbedBuilder(commands.Cog):
    """Full-featured Discord Components V2 Embed & Container Builder."""
    category: str = "Welcomer"

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Handle persistent interactive card dropdown module switching and hub template picker."""
        if not interaction.data:
            return
        custom_id = interaction.data.get("custom_id")
        if custom_id not in ("card_module_select", "hub_select_template"):
            return

        guild = interaction.guild
        message = interaction.message
        if not guild or not message:
            return

        selected_vals = interaction.data.get("values", [])
        if not selected_vals:
            return

        selected_id = selected_vals[0]

        # Handle Hub Template Selection Dropdown
        if custom_id == "hub_select_template":
            template_name = selected_id
            data = await self.bot.embed_mgr.get_template(interaction.guild_id or 0, template_name)
            if not data:
                c = KyroContainer()
                c.add_section(content=f"**Template Error**\n> Embed '{template_name}' not found.")
                await send_container_response(interaction, c, ephemeral=True)
                return

            draft = ContainerDraft.from_dict(data)
            view = EmbedBuilderView(self.bot, interaction.user, draft=draft, template_name=template_name)
            containers = view.get_dual_containers(interaction.guild, interaction.channel)
            msg_data = await send_container_response(interaction, containers, view=view)
            msg_id = None
            if isinstance(msg_data, dict) and "id" in msg_data:
                msg_id = int(msg_data["id"])
            elif hasattr(msg_data, "id"):
                msg_id = int(msg_data.id)
            if msg_id:
                view.message_id = msg_id
                view.channel_id = interaction.channel_id
                EmbedBuilderView.active_views[msg_id] = view
            return

        # Case 1: Inside active EmbedBuilderView session (Live Preview Dropdown clicked)
        if message.id in EmbedBuilderView.active_views:
            active_view = EmbedBuilderView.active_views[message.id]
            if interaction.user.id != active_view.author.id:
                c = KyroContainer()
                c.add_section(content="**Access Denied**\n> Only the builder author can test the preview.")
                await send_container_response(interaction, c, ephemeral=True)
                return
            active_view.preview_module_id = selected_id
            await active_view.update_view(interaction)
            return

        # Case 2: On a posted channel card from database
        card_data = await self.bot.embed_mgr.get_interactive_card(guild.id, message.id)
        if card_data:
            draft = ContainerDraft.from_dict(card_data)
            avatar_url = str(self.bot.user.display_avatar.url) if self.bot and self.bot.user else ""
            new_container = draft.to_container(
                active_module_id=selected_id,
                user=interaction.user,
                guild=guild,
                channel=interaction.channel,
                bot=self.bot,
                default_avatar=avatar_url,
            )

            await edit_container_response(interaction, new_container)
        else:
            if not interaction.response.is_done():
                await interaction.response.defer()

    @commands.hybrid_group(
        name="embed",
        aliases=["embedbuilder", "container", "card"],
        description="Design, customize, preview, save, edit, and post Components V2 container cards.",
        fallback="hub",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_group(self, ctx: CustomContext) -> None:
        """Launch the embed manager dashboard."""
        prefix = self.bot.guild_mgr.get_prefix(ctx.guild.id)
        templates = await self.bot.embed_mgr.list_templates(ctx.guild.id)
        hub_container = KyroContainer(accent_color=None)
        hub_container.add_section(
            content=(
                "**Server Embed Manager**\n"
                f"> Manage, design, and dispatch custom container cards for **{ctx.guild.name}**.\n"
                f"> All embeds are saved and managed by their unique **Name**."
            )
        )
        hub_container.add_separator(divider=True)

        if templates:
            t_lines = [f"`{t.get('embed_name')}`" for t in templates[:25]]
            hub_container.add_text(
                f"**Saved Embeds ({len(templates)}):** " + " , ".join(t_lines)
            )
        else:
            hub_container.add_text(
                "**Saved Embeds:** `None`"
            )

        hub_container.add_separator(divider=True)
        hub_container.add_text(
            f"`{prefix}embed create <name>` , `{prefix}embed edit <name>`\n"
            f"`{prefix}embed show <name>` , `{prefix}embed delete <name>`\n"
            f"`{prefix}embed send #channel <name>` , `{prefix}embed list`"
        )
        hub_container.add_separator(divider=True)
        hub_container.add_text(f"-# Requested by {ctx.author.display_name}")

        await send_container_response(ctx, hub_container)

    @embed_group.command(
        name="create",
        description="Create a new named embed. Usage: ?embed create <name>",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_create(self, ctx: CustomContext, *, name: str) -> None:
        """Create a new named embed."""
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", name.lower())
        if not clean_name:
            await ctx.send_warning("Please provide a valid embed name (letters, numbers, hyphens). Example: `?embed create rules`")
            return

        existing = await self.bot.embed_mgr.get_template(ctx.guild.id, clean_name)
        draft = ContainerDraft.from_dict(existing) if existing else ContainerDraft()

        # Save initial template record
        await self.bot.embed_mgr.save_template(
            guild_id=ctx.guild.id,
            name=clean_name,
            payload=draft.to_dict(),
            created_by=ctx.author.id,
        )

        view = EmbedBuilderView(self.bot, ctx.author, draft=draft, template_name=clean_name)
        containers = view.get_dual_containers(ctx.guild, ctx.channel)
        msg_data = await send_container_response(ctx, containers, view=view)
        msg_id = None
        if isinstance(msg_data, dict) and "id" in msg_data:
            msg_id = int(msg_data["id"])
        elif hasattr(msg_data, "id"):
            msg_id = int(msg_data.id)
        if msg_id:
            view.message_id = msg_id
            view.channel_id = ctx.channel.id
            EmbedBuilderView.active_views[msg_id] = view

    @embed_group.command(
        name="edit",
        description="Edit an existing named embed. Usage: ?embed edit <name>",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_edit_template(self, ctx: CustomContext, *, name: str) -> None:
        """Open the builder to edit a saved template."""
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", name.lower())
        template_data = await self.bot.embed_mgr.get_template(ctx.guild.id, clean_name)
        if not template_data:
            await ctx.send_error(f"Embed template `{clean_name}` not found. Create it using `?embed create {clean_name}`.")
            return

        draft = ContainerDraft.from_dict(template_data)
        view = EmbedBuilderView(self.bot, ctx.author, draft=draft, template_name=clean_name)
        containers = view.get_dual_containers(ctx.guild, ctx.channel)
        msg_data = await send_container_response(ctx, containers, view=view)
        msg_id = None
        if isinstance(msg_data, dict) and "id" in msg_data:
            msg_id = int(msg_data["id"])
        elif hasattr(msg_data, "id"):
            msg_id = int(msg_data.id)
        if msg_id:
            view.message_id = msg_id
            view.channel_id = ctx.channel.id
            EmbedBuilderView.active_views[msg_id] = view

    @embed_group.command(
        name="show",
        aliases=["view", "preview"],
        description="Preview a saved embed card. Usage: ?embed show <name>",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_show(self, ctx: CustomContext, *, name: str) -> None:
        """View a live preview of a saved embed template."""
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", name.lower())
        template_data = await self.bot.embed_mgr.get_template(ctx.guild.id, clean_name)
        if not template_data:
            await ctx.send_error(f"Embed template `{clean_name}` not found.")
            return

        draft = ContainerDraft.from_dict(template_data)
        avatar_url = str(self.bot.user.display_avatar.url) if self.bot and self.bot.user else ""
        container = draft.to_container(
            user=ctx.author,
            guild=ctx.guild,
            channel=ctx.channel,
            bot=self.bot,
            default_avatar=avatar_url,
        )
        msg_data = await send_container_response(ctx, container)
        msg_id = None
        if isinstance(msg_data, dict) and "id" in msg_data:
            msg_id = int(msg_data["id"])
        elif hasattr(msg_data, "id"):
            msg_id = int(msg_data.id)

        if msg_id:
            await self.bot.embed_mgr.record_interactive_card(
                guild_id=ctx.guild.id,
                message_id=msg_id,
                template_name=clean_name,
                payload=draft.to_dict(),
            )

    @embed_group.command(
        name="send",
        aliases=["post"],
        description="Send a saved template to a channel. Usage: ?embed send [#channel] <name>",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_send(
        self, ctx: CustomContext, target_or_name: str, template_name: str | None = None
    ) -> None:
        """Send a saved template to a channel."""
        target_channel: discord.abc.Messageable = ctx.channel
        actual_name = target_or_name

        if template_name is not None:
            channel_converter = commands.TextChannelConverter()
            try:
                target_channel = await channel_converter.convert(ctx, target_or_name)
            except Exception:
                found = None
                clean_id = re.sub(r"[<#>]", "", target_or_name)
                if clean_id.isdigit() and ctx.guild:
                    found = ctx.guild.get_channel(int(clean_id))
                if not found and ctx.guild:
                    found = discord.utils.get(ctx.guild.text_channels, name=target_or_name)
                if found:
                    target_channel = found
                else:
                    await ctx.send_error(f"Channel '{target_or_name}' not found.")
                    return
            actual_name = template_name

        if isinstance(target_channel, discord.abc.GuildChannel) and isinstance(ctx.author, discord.Member):
            ap = target_channel.permissions_for(ctx.author)
            if not ap.view_channel or not ap.send_messages:
                await ctx.send_error(f"You lack `View Channel` or `Send Messages` permission in {target_channel.mention}.")
                return

        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", actual_name.lower())
        template_data = await self.bot.embed_mgr.get_template(ctx.guild.id, clean_name)
        if not template_data:
            await ctx.send_error(f"Saved template '{clean_name}' not found.")
            return

        draft = ContainerDraft.from_dict(template_data)
        avatar_url = str(self.bot.user.display_avatar.url) if self.bot and self.bot.user else ""
        container = draft.to_container(
            user=ctx.author,
            guild=ctx.guild,
            channel=target_channel,
            bot=self.bot,
            default_avatar=avatar_url,
        )
        try:
            target_msg = await send_container_response(target_channel, container)
            msg_id = None
            if isinstance(target_msg, dict) and "id" in target_msg:
                msg_id = int(target_msg["id"])
            elif hasattr(target_msg, "id"):
                msg_id = int(target_msg.id)

            if msg_id:
                await self.bot.embed_mgr.record_interactive_card(
                    guild_id=ctx.guild.id,
                    message_id=msg_id,
                    template_name=clean_name,
                    payload=draft.to_dict(),
                )

            ch_mention = getattr(target_channel, "mention", f"#{target_channel}")
            resp_container = KyroContainer(accent_color=None)
            resp_container.add_section(
                content=(
                    "**Card Dispatched**\n"
                    f"> Saved embed `{clean_name}` posted to {ch_mention}."
                )
            )
            resp_container.add_separator(divider=True)
            resp_container.add_text(f"-# Requested by {ctx.author.display_name}")
            await send_container_response(ctx, resp_container)
        except Exception as e:
            logger.error(f"Failed to post embed template '{clean_name}': {e}", exc_info=e)
            await ctx.send_error(f"Failed to post card: {e}")

    @embed_group.command(
        name="delete",
        aliases=["remove"],
        description="Delete a saved template. Usage: ?embed delete <name>",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_delete(self, ctx: CustomContext, *, name: str) -> None:
        """Delete a saved template."""
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", name.lower())
        success = await self.bot.embed_mgr.delete_template(ctx.guild.id, clean_name)
        container = KyroContainer(accent_color=None)
        if success:
            container.add_section(
                content=(
                    "**Embed Deleted**\n"
                    f"> Embed template `{clean_name}` has been removed from this server."
                )
            )
        else:
            container.add_section(
                content=(
                    "**Embed Not Found**\n"
                    f"> Could not find or delete template `{clean_name}`."
                )
            )
        container.add_separator(divider=True)
        container.add_text(f"-# Requested by {ctx.author.display_name}")
        await send_container_response(ctx, container)

    @embed_group.command(
        name="list",
        aliases=["all", "templates"],
        description="List all saved embeds in this server. Usage: ?embed list",
    )
    @commands.has_permissions(manage_messages=True)
    async def embed_list(self, ctx: CustomContext) -> None:
        """List all saved templates."""
        templates = await self.bot.embed_mgr.list_templates(ctx.guild.id)
        prefix = self.bot.guild_mgr.get_prefix(ctx.guild.id)
        if not templates:
            container = KyroContainer(accent_color=None)
            container.add_section(
                content=(
                    "**Saved Embed Templates**\n"
                    f"> No saved embeds found in this server. Create one using `{prefix}embed create <name>`."
                )
            )
            container.add_separator(divider=True)
            container.add_text(f"-# Requested by {ctx.author.display_name}")
            await send_container_response(ctx, container)
            return

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=(
                "**Saved Embed Templates**\n"
                f"> Listing `{len(templates)}` saved embed template(s) in this server."
            )
        )
        container.add_separator(divider=True)

        lines = []
        for t in templates:
            t_name = t.get("embed_name", "unknown")
            created_at = str(t.get("created_at", ""))[:10]
            lines.append(f"`{t_name}` (Created {created_at}) — `{prefix}embed edit {t_name}`")

        container.add_text("\n".join(lines))
        container.add_separator(divider=True)
        container.add_text(f"-# Requested by {ctx.author.display_name}")
        await send_container_response(ctx, container)


async def setup(bot: KyroBot) -> None:
    await bot.add_cog(EmbedBuilder(bot))
