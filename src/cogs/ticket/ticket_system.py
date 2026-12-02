"""
Kyro Discord Bot - Advanced Ticket System & Interactive Slide Dashboard
Seamlessly integrates with Embed Builder for custom visual panels and manages private ticket channels,
roles, permission overrides, live claiming, and HTML transcript logging.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
from typing import Any

import discord
from discord.ext import commands

from src.cogs.utility.embed_builder import ContainerDraft
from src.core.bot import KyroBot
from src.core.context import CustomContext
from src.utils.containers import (
    KyroContainer,
    build_container_payload,
    edit_container_response,
    send_container_response,
)
from src.utils.transcript import generate_html_transcript

logger = logging.getLogger("Kyro.Cogs.Ticket")


# ─── INSIDE-TICKET CONTROLS VIEW ──────────────────────────────────────────────

class TicketCloseConfirmModal(discord.ui.Modal, title="Close Ticket"):
    reason_input = discord.ui.TextInput(
        label="Closing Reason (Optional)",
        placeholder="e.g. Issue resolved, inactive, answered",
        required=False,
        max_length=250,
    )

    def __init__(self, cog: TicketSystem, ticket_data: dict[str, Any]) -> None:
        super().__init__()
        self.cog = cog
        self.ticket_data = ticket_data

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = str(self.reason_input.value).strip() or "No reason provided."
        await self.cog.execute_ticket_close(interaction, self.ticket_data, reason=reason)


class TicketInsideControlsView(discord.ui.View):
    """Persistent controls attached inside the private ticket channel."""

    def __init__(self, cog: TicketSystem) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        e_reg = getattr(cog.bot, "custom_emojis", None)
        if e_reg:
            lock_em = e_reg.get_emoji_obj("icons_locked") or e_reg.get_emoji_obj("icon_lock")
            if lock_em:
                self.btn_close.emoji = lock_em

            staff_em = e_reg.get_emoji_obj("icons_staff") or e_reg.get_emoji_obj("icon_mod")
            if staff_em:
                self.btn_claim.emoji = staff_em

            file_em = e_reg.get_emoji_obj("icons_file") or e_reg.get_emoji_obj("icons_files")
            if file_em:
                self.btn_transcript.emoji = file_em

    @discord.ui.button(
        label="Close Ticket",
        style=discord.ButtonStyle.danger,
        custom_id="ticket_ctrl_close",
        row=0,
    )
    async def btn_close(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        ticket = await self.cog.bot.ticket_mgr.get_ticket(interaction.channel_id)
        if not ticket:
            container = KyroContainer()
            container.add_section(content="**Ticket Error**\n> This channel is not registered as an active ticket.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        # Open close confirmation modal
        await interaction.response.send_modal(TicketCloseConfirmModal(self.cog, ticket))

    @discord.ui.button(
        label="Claim Ticket",
        style=discord.ButtonStyle.secondary,
        custom_id="ticket_ctrl_claim",
        row=0,
    )
    async def btn_claim(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        ticket = await self.cog.bot.ticket_mgr.get_ticket(interaction.channel_id)
        if not ticket:
            container = KyroContainer()
            container.add_section(content="**Ticket Error**\n> This channel is not registered as an active ticket.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        # Check if staff permissions or panel support role
        panel = await self.cog.bot.ticket_mgr.get_panel_by_id(ticket.get("panel_id", 0))
        is_staff = interaction.user.guild_permissions.manage_channels or interaction.user.guild_permissions.administrator
        if panel and panel.get("support_role_id"):
            s_role = interaction.guild.get_role(panel["support_role_id"]) if interaction.guild else None
            if s_role and s_role in getattr(interaction.user, "roles", []):
                is_staff = True

        if not is_staff:
            container = KyroContainer()
            container.add_section(content="**Permission Denied**\n> Only staff members can claim tickets.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        claimed_by = ticket.get("claimed_by")
        if claimed_by and claimed_by == interaction.user.id:
            container = KyroContainer()
            container.add_section(content="**Ticket Notice**\n> You have already claimed this ticket.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        if claimed_by and claimed_by != interaction.user.id:
            container = KyroContainer()
            container.add_section(content=f"**Ticket Already Claimed**\n> This ticket is already claimed by <@{claimed_by}>.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        success = await self.cog.bot.ticket_mgr.claim_ticket(interaction.channel_id, interaction.user.id)
        if not success:
            fresh_ticket = await self.cog.bot.ticket_mgr.get_ticket(interaction.channel_id)
            c_by = fresh_ticket.get("claimed_by") if fresh_ticket else None
            container = KyroContainer()
            container.add_section(
                content=f"**Ticket Already Claimed**\n> This ticket was already claimed by <@{c_by}>."
                if c_by
                else "**Ticket Claim Error**\n> Could not claim ticket at this time."
            )
            await send_container_response(interaction, container, ephemeral=True)
            return

        claim_card = KyroContainer()
        claim_card.add_section(
            content=f"**Ticket Claimed**\n> This ticket has been claimed by {interaction.user.mention}."
        )
        await send_container_response(interaction, claim_card)

    @discord.ui.button(
        label="Save Transcript",
        style=discord.ButtonStyle.secondary,
        custom_id="ticket_ctrl_transcript",
        row=0,
    )
    async def btn_transcript(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            container = KyroContainer()
            container.add_section(content="**Transcript Error**\n> Transcripts are only supported in text channels.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        ticket = await self.cog.bot.ticket_mgr.get_ticket(interaction.channel_id)
        file = await generate_html_transcript(interaction.channel, ticket, bot=self.cog.bot)
        t_card = KyroContainer()
        t_card.add_section(content="**Ticket Transcript**\n> Here is the live HTML transcript for this ticket:")
        await send_container_response(
            interaction,
            t_card,
            file=file,
            ephemeral=True,
        )


# ─── SLIDE-BASED TICKET DASHBOARD SETUP WIZARD ───────────────────────────────

class TicketSetupWizard(discord.ui.View):
    """
    Slide-Based Wizard for ?ticket setup:
    Slide 1: Embed Select Template + Continue >
    Slide 2: Support Role & Target Category + < Back + Continue >
    Slide 3: Log Channel & Naming Format + < Back + Continue >
    Slide 4: Target Channel & Deploy Panel Action
    """

    SLIDES = [
        ("embed", "Step 1: Select Embed Template", "Choose a saved embed from the Embed Builder to use as the visual card for your ticket panel."),
        ("roles", "Step 2: Support Role & Category", "Select the support role allowed to manage tickets and the category where private channels are created."),
        ("logs", "Step 3: Logs & Settings", "Configure where transcripts and audit logs are sent, and set your ticket naming convention."),
        ("deploy", "Step 4: Target Channel & Deploy", "Choose which text channel to post this ticket panel to and deploy it live."),
    ]

    def __init__(
        self,
        cog: TicketSystem,
        author: discord.User | discord.Member,
        templates: list[dict[str, Any]] | None = None,
        initial_embed: str | None = None,
    ) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.bot = cog.bot
        self.author = author
        self.templates: list[dict[str, Any]] = templates or []
        self.current_slide_idx: int = 0

        # Wizard State
        self.selected_embed: str | None = initial_embed
        self.selected_role_id: int | None = None
        self.selected_category_id: int | None = None
        self.selected_log_channel_id: int | None = None
        self.selected_target_channel_id: int | None = None
        self.naming_format: str = "ticket-{count}"
        self.button_label: str = "Create Ticket"

        self._build_components_for_slide()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            container = KyroContainer()
            container.add_section(
                content=f"**Access Denied**\n> Only {self.author.mention} can control this setup wizard session."
            )
            await send_container_response(interaction, container, ephemeral=True)
            return False
        return True

    def _build_components_for_slide(self) -> None:
        """Rebuild view items dynamically according to current slide index."""
        self.clear_items()
        slide_key, _, _ = self.SLIDES[self.current_slide_idx]

        if slide_key == "embed":
            # Slide 1: Embed Select Menu
            options = []
            if self.templates:
                for t in self.templates[:25]:
                    name = t.get("embed_name", "unknown")
                    options.append(discord.SelectOption(
                        label=name,
                        value=name,
                        description=f"Use '{name}' as the ticket panel embed"[:100],
                        default=(self.selected_embed == name),
                    ))
            if not options:
                options.append(discord.SelectOption(
                    label="Default Support Embed",
                    value="__default__",
                    description="Standard clean ticket support embed card",
                    default=True,
                ))
                if not self.selected_embed:
                    self.selected_embed = "__default__"

            select = discord.ui.Select(
                placeholder="Select an embed template...",
                options=options,
                custom_id="wiz_select_embed",
                row=0,
            )
            select.callback = self._on_embed_selected
            self.add_item(select)

            # Back button (disabled on Slide 1 for consistent layout)
            btn_back_disabled = discord.ui.Button(
                label="Back",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_back_dis",
                disabled=True,
                row=1,
            )
            self.add_item(btn_back_disabled)

            # Continue button on right
            btn_continue = discord.ui.Button(
                label="Continue",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_continue",
                disabled=(self.selected_embed is None),
                row=1,
            )
            btn_continue.callback = self._on_continue_clicked
            self.add_item(btn_continue)

        elif slide_key == "roles":
            # Slide 2: Role Select & Category Select
            role_select = discord.ui.RoleSelect(
                placeholder="Select a Support Staff Role (Optional)...",
                custom_id="wiz_select_role",
                min_values=0,
                max_values=1,
                row=0,
            )
            role_select.callback = self._on_role_selected
            self.add_item(role_select)

            cat_select = discord.ui.ChannelSelect(
                placeholder="Select a Category for Ticket Channels (Optional)...",
                channel_types=[discord.ChannelType.category],
                custom_id="wiz_select_cat",
                min_values=0,
                max_values=1,
                row=1,
            )
            cat_select.callback = self._on_category_selected
            self.add_item(cat_select)

            btn_back = discord.ui.Button(
                label="Back",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_back",
                row=2,
            )
            btn_back.callback = self._on_back_clicked
            self.add_item(btn_back)

            btn_continue = discord.ui.Button(
                label="Continue",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_continue",
                row=2,
            )
            btn_continue.callback = self._on_continue_clicked
            self.add_item(btn_continue)

        elif slide_key == "logs":
            # Slide 3: Log Channel Select
            log_select = discord.ui.ChannelSelect(
                placeholder="Select a Log Channel for Transcripts (Optional)...",
                channel_types=[discord.ChannelType.text],
                custom_id="wiz_select_log",
                min_values=0,
                max_values=1,
                row=0,
            )
            log_select.callback = self._on_log_channel_selected
            self.add_item(log_select)

            # Naming style toggle
            btn_name = discord.ui.Button(
                label=f"Naming: {self.naming_format}",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_naming",
                row=1,
            )
            btn_name.callback = self._on_toggle_naming
            self.add_item(btn_name)

            btn_back = discord.ui.Button(
                label="Back",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_back",
                row=2,
            )
            btn_back.callback = self._on_back_clicked
            self.add_item(btn_back)

            btn_continue = discord.ui.Button(
                label="Continue",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_continue",
                row=2,
            )
            btn_continue.callback = self._on_continue_clicked
            self.add_item(btn_continue)

        elif slide_key == "deploy":
            # Slide 4: Target Channel & Deploy Action
            target_select = discord.ui.ChannelSelect(
                placeholder="Select Target Channel to post panel...",
                channel_types=[discord.ChannelType.text],
                custom_id="wiz_select_target",
                min_values=1,
                max_values=1,
                row=0,
            )
            target_select.callback = self._on_target_selected
            self.add_item(target_select)

            btn_back = discord.ui.Button(
                label="Back",
                style=discord.ButtonStyle.secondary,
                custom_id="wiz_btn_back",
                row=1,
            )
            btn_back.callback = self._on_back_clicked
            self.add_item(btn_back)

            btn_deploy = discord.ui.Button(
                label="Deploy Panel",
                style=discord.ButtonStyle.success,
                custom_id="wiz_btn_deploy",
                disabled=(self.selected_target_channel_id is None),
                row=1,
            )
            btn_deploy.callback = self._on_deploy_clicked
            self.add_item(btn_deploy)

    def get_dashboard_container(self, guild: discord.Guild | None) -> KyroContainer:
        """Render the single sleek Components V2 Ticket Dashboard Container."""
        container = KyroContainer(accent_color=None)
        slide_key, slide_title, slide_desc = self.SLIDES[self.current_slide_idx]
        arrow = self.bot.custom_emojis.get("icons_rightarrow", self.bot.custom_emojis.get("icons_arrow", "›"))

        container.add_section(
            content=(
                "**Ticket Dashboard**\n"
                f"> **{slide_title}**\n"
                f"> {slide_desc}"
            )
        )
        container.add_separator(divider=True)

        e_disp = f"`{self.selected_embed}`" if self.selected_embed and self.selected_embed != "__default__" else "`Default Template`"
        r_disp = f"<@&{self.selected_role_id}>" if self.selected_role_id else "`Administrators (Default)`"
        c_disp = f"<#{self.selected_category_id}>" if self.selected_category_id else "`Auto-Create 'Tickets'`"
        l_disp = f"<#{self.selected_log_channel_id}>" if self.selected_log_channel_id else "`None (Direct DM)`"
        t_disp = f"<#{self.selected_target_channel_id}>" if self.selected_target_channel_id else "`Not Selected`"

        container.add_text(
            f"{arrow} **Selected Embed:** {e_disp}\n"
            f"{arrow} **Support Role:** {r_disp}\n"
            f"{arrow} **Target Category:** {c_disp}\n"
            f"{arrow} **Log Channel:** {l_disp}\n"
            f"{arrow} **Naming Format:** `{self.naming_format}`\n"
            f"{arrow} **Deploy Target:** {t_disp}"
        )
        container.add_separator(divider=True)
        container.add_text(f"-# Step {self.current_slide_idx + 1}/4 • Setup Session for {self.author.display_name}")

        return container

    async def _on_embed_selected(self, interaction: discord.Interaction) -> None:
        select: discord.ui.Select = interaction.data.get("values", [])  # type: ignore
        if select:
            self.selected_embed = select[0]
        self._build_components_for_slide()
        await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_role_selected(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values", [])
        self.selected_role_id = int(values[0]) if values else None
        self._build_components_for_slide()
        await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_category_selected(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values", [])
        self.selected_category_id = int(values[0]) if values else None
        self._build_components_for_slide()
        await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_log_channel_selected(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values", [])
        self.selected_log_channel_id = int(values[0]) if values else None
        self._build_components_for_slide()
        await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_target_selected(self, interaction: discord.Interaction) -> None:
        values = interaction.data.get("values", [])
        self.selected_target_channel_id = int(values[0]) if values else None
        self._build_components_for_slide()
        await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_toggle_naming(self, interaction: discord.Interaction) -> None:
        if self.naming_format == "ticket-{count}":
            self.naming_format = "support-{user}"
        elif self.naming_format == "support-{user}":
            self.naming_format = "ticket-{user}"
        else:
            self.naming_format = "ticket-{count}"
        self._build_components_for_slide()
        await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_continue_clicked(self, interaction: discord.Interaction) -> None:
        if self.current_slide_idx < len(self.SLIDES) - 1:
            self.current_slide_idx += 1
            self._build_components_for_slide()
            await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_back_clicked(self, interaction: discord.Interaction) -> None:
        if self.current_slide_idx > 0:
            self.current_slide_idx -= 1
            self._build_components_for_slide()
            await edit_container_response(interaction, self.get_dashboard_container(interaction.guild), view=self)

    async def _on_deploy_clicked(self, interaction: discord.Interaction) -> None:
        if not self.selected_target_channel_id or not interaction.guild:
            container = KyroContainer()
            container.add_section(content="**Deployment Error**\n> Please select a target channel to deploy.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        target_channel = interaction.guild.get_channel(self.selected_target_channel_id)
        if not isinstance(target_channel, discord.TextChannel):
            container = KyroContainer()
            container.add_section(content="**Channel Error**\n> Invalid target text channel.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        await interaction.response.defer()

        panel_name = self.selected_embed or "support"
        if panel_name == "__default__":
            panel_name = "support"

        # Generate panel container from template or clean default
        draft = ContainerDraft()
        if self.selected_embed and self.selected_embed != "__default__":
            tmpl = await self.bot.embed_mgr.get_template(interaction.guild.id, self.selected_embed)
            if tmpl:
                draft = ContainerDraft.from_dict(tmpl)
        else:
            draft.title = "Support & Inquiries"
            draft.description = "Click the button below to create a private support ticket with our staff team."
            draft.accent_hex = "5865F2"

        panel_container = draft.to_container(
            user=interaction.user,
            guild=interaction.guild,
            channel=target_channel,
            bot=self.bot,
        )

        # Create database panel entry to get panel_id
        temp_row = await self.bot.ticket_mgr.create_panel(
            guild_id=interaction.guild.id,
            panel_name=panel_name,
            embed_name=self.selected_embed or "support",
            channel_id=target_channel.id,
            message_id=0,
            category_id=self.selected_category_id,
            support_role_id=self.selected_role_id,
            log_channel_id=self.selected_log_channel_id,
            naming_format=self.naming_format,
            button_label=self.button_label,
            created_by=interaction.user.id,
        )
        panel_id = temp_row.get("id", 1)

        # Attach interactive persistent button inside panel container (Secondary Default Gray + Custom ticket_nox Emoji)
        ticket_emoji = (
            self.bot.custom_emojis.get_select_emoji("ticket_nox")
            or self.bot.custom_emojis.get_select_emoji("ticket_support")
            or self.bot.custom_emojis.get_select_emoji("icon_ticket")
        )
        btn_action_row: dict[str, Any] = {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 2,  # Secondary (Default Gray)
                    "label": self.button_label or "Create Ticket",
                    "custom_id": f"ticket_open_{panel_id}",
                }
            ],
        }
        if ticket_emoji:
            btn_action_row["components"][0]["emoji"] = ticket_emoji

        panel_container.components.append(btn_action_row)

        msg_data = await send_container_response(target_channel, panel_container)
        msg_id = 0
        if isinstance(msg_data, dict) and "id" in msg_data:
            msg_id = int(msg_data["id"])
        elif hasattr(msg_data, "id"):
            msg_id = int(msg_data.id)

        # Update message_id in database, or rollback orphan DB panel row if dispatch failed
        if msg_id:
            await self.bot.ticket_mgr.create_panel(
                guild_id=interaction.guild.id,
                panel_name=panel_name,
                embed_name=self.selected_embed or "support",
                channel_id=target_channel.id,
                message_id=msg_id,
                category_id=self.selected_category_id,
                support_role_id=self.selected_role_id,
                log_channel_id=self.selected_log_channel_id,
                naming_format=self.naming_format,
                button_label=self.button_label,
                created_by=interaction.user.id,
            )
        else:
            await self.bot.ticket_mgr.delete_panel(interaction.guild.id, panel_name)
            err_card = KyroContainer(accent_color=15548997)
            err_card.add_section(
                content="**Panel Deploy Failed**\n> Could not post panel message in target channel; database record was rolled back."
            )
            await edit_container_response(interaction, err_card, view=None)
            return

        # Success confirmation on dashboard
        arrow = self.bot.custom_emojis.get("icons_rightarrow", self.bot.custom_emojis.get("icons_arrow", "›"))
        conf_container = KyroContainer(accent_color=5763719)  # Green
        conf_container.add_section(
            content=(
                "**Ticket Panel Deployed Successfully**\n"
                f"> Panel **{panel_name}** is now live in {target_channel.mention}.\n\n"
                f"{arrow} **Category:** {f'<#{self.selected_category_id}>' if self.selected_category_id else '`Auto-Create`'}\n"
                f"{arrow} **Support Role:** {f'<@&{self.selected_role_id}>' if self.selected_role_id else '`Administrators`'}\n"
                f"{arrow} **Logs Channel:** {f'<#{self.selected_log_channel_id}>' if self.selected_log_channel_id else '`None`'}"
            )
        )
        conf_container.add_separator(divider=True)
        conf_container.add_text(f"-# Configured by {interaction.user.display_name}")

        self.clear_items()
        await edit_container_response(interaction, conf_container, view=self)


# ─── MAIN TICKET SYSTEM COG ───────────────────────────────────────────────────

class TicketSystem(commands.Cog):
    """Enterprise Ticket System with Components V2 container panels and slide setup wizard."""
    category: str = "Ticket"

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self._open_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._closing_channels: set[int] = set()
        # Register persistent inside-ticket view
        self.bot.add_view(TicketInsideControlsView(self))

    # ─── PERSISTENT BUTTON INTERACTION LISTENER ───────────────────────────────

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """Handle ticket panel create button clicks globally across all guilds."""
        if interaction.type != discord.InteractionType.component:
            return

        custom_id = interaction.data.get("custom_id", "")
        if not custom_id.startswith("ticket_open_"):
            return

        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return

        try:
            panel_id = int(custom_id.replace("ticket_open_", ""))
        except ValueError:
            return

        panel = await self.bot.ticket_mgr.get_panel_by_id(panel_id)
        if not panel:
            container = KyroContainer()
            container.add_section(content="**Configuration Error**\n> This ticket panel configuration was not found.")
            await send_container_response(interaction, container, ephemeral=True)
            return

        lock_key = (interaction.guild.id, interaction.user.id)
        if lock_key not in self._open_locks:
            self._open_locks[lock_key] = asyncio.Lock()

        async with self._open_locks[lock_key]:
            # Check existing active ticket for user (Max 1 active ticket per panel/guild)
            existing = await self.bot.ticket_mgr.get_active_ticket_for_user(interaction.guild.id, interaction.user.id, panel_id=panel_id)
            if existing:
                ch_id = existing.get("channel_id")
                ch_obj = interaction.guild.get_channel(ch_id) if ch_id else None
                if ch_obj:
                    container = KyroContainer()
                    container.add_section(
                        content=f"**Ticket Limit Reached**\n> You already have an open ticket in {ch_obj.mention}."
                    )
                    await send_container_response(interaction, container, ephemeral=True)
                    return
                else:
                    # Ghost ticket (channel was deleted from Discord), auto-close in database
                    if ch_id:
                        await self.bot.ticket_mgr.close_ticket(ch_id, self.bot.user.id if self.bot.user else 0)

            await interaction.response.defer(ephemeral=True)
            await self._create_ticket_channel(interaction, panel, panel_id)

    async def _create_ticket_channel(
        self,
        interaction: discord.Interaction,
        panel: dict[str, Any],
        panel_id: int,
    ) -> None:

        # Increment sequential ticket number
        ticket_num = await self.bot.ticket_mgr.get_next_ticket_number(interaction.guild.id)
        ticket_str = f"{ticket_num:04d}"

        # Resolve channel name
        naming = panel.get("naming_format", "ticket-{count}")
        clean_user = re.sub(r"[^a-zA-Z0-9_-]", "", interaction.user.name.lower()) or "user"
        channel_name = naming.replace("{count}", ticket_str).replace("{user}", clean_user)

        # Resolve or auto-create target category
        cat_id = panel.get("category_id")
        category: discord.CategoryChannel | None = None
        if cat_id:
            cat_obj = interaction.guild.get_channel(cat_id)
            if isinstance(cat_obj, discord.CategoryChannel):
                category = cat_obj

        if not category:
            category = discord.utils.get(interaction.guild.categories, name="Tickets")
            if not category:
                try:
                    category = await interaction.guild.create_category(
                        name="Tickets",
                        reason="Kyro Support Tickets Category",
                    )
                except Exception as cat_err:
                    logger.warning(f"Could not auto-create Tickets category (fallback to root): {cat_err}")
                    category = None

        # Safely resolve bot member
        bot_member = interaction.guild.me
        if not bot_member and self.bot.user:
            bot_member = interaction.guild.get_member(self.bot.user.id)

        # Construct permission overrides
        overrides: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
            interaction.guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                attach_files=True,
                embed_links=True,
                read_message_history=True,
            ),
        }

        if bot_member:
            overrides[bot_member] = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                manage_messages=True,
                attach_files=True,
                embed_links=True,
                read_message_history=True,
            )

        support_role_id = panel.get("support_role_id")
        if support_role_id:
            s_role = interaction.guild.get_role(support_role_id)
            if s_role:
                overrides[s_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    manage_messages=True,
                    attach_files=True,
                    embed_links=True,
                    read_message_history=True,
                )

        # Create private ticket text channel (with root fallback if category fails)
        try:
            ticket_channel = await interaction.guild.create_text_channel(
                name=channel_name,
                category=category,
                overwrites=overrides,
                topic=f"Ticket #{ticket_str} | Creator: {interaction.user} (ID: {interaction.user.id})",
                reason=f"Ticket created by {interaction.user}",
            )
        except Exception as create_err:
            logger.warning(f"Failed to create channel under category '{category}', attempting root creation fallback: {create_err}")
            try:
                ticket_channel = await interaction.guild.create_text_channel(
                    name=channel_name,
                    overwrites=overrides,
                    topic=f"Ticket #{ticket_str} | Creator: {interaction.user} (ID: {interaction.user.id})",
                    reason=f"Ticket created by {interaction.user}",
                )
            except Exception as final_err:
                logger.error(f"Final ticket channel creation failed: {final_err}", exc_info=final_err)
                err_card = KyroContainer()
                err_card.add_section(
                    content=f"**Creation Failed**\n> Failed to create ticket channel: `{final_err}`.\n> Please ensure the bot has **Manage Channels** permission."
                )
                await send_container_response(
                    interaction,
                    err_card,
                    ephemeral=True,
                )
                return

        # Record ticket in database
        await self.bot.ticket_mgr.create_ticket(
            guild_id=interaction.guild.id,
            panel_id=panel_id,
            channel_id=ticket_channel.id,
            user_id=interaction.user.id,
            ticket_number=ticket_num,
        )

        # Send welcome card in ticket channel
        arrow = self.bot.custom_emojis.get("icons_rightarrow", "›")
        welcome_container = KyroContainer(accent_color=None)  # Sleek Dark Mode Default
        welcome_container.add_section(
            content=(
                f"**Ticket #{ticket_str} • {interaction.user.display_name}**\n"
                f"> Welcome to your private support ticket, {interaction.user.mention}.\n"
                f"> Please describe your inquiry in detail. Our staff team will assist you shortly."
            )
        )
        welcome_container.add_separator(divider=True)
        welcome_container.add_text(
            f"{arrow} **Ticket ID:** `#{ticket_str}`\n"
            f"{arrow} **Panel:** `{panel.get('panel_name', 'Support')}`\n"
            f"{arrow} **Status:** `Open` • **Claimed:** *Unclaimed*"
        )
        welcome_container.add_separator(divider=True)
        welcome_container.add_text("-# Use the buttons below to manage this ticket.")

        ticket_allowed_mentions = (
            discord.AllowedMentions(users=True, roles=[discord.Object(id=support_role_id)])
            if support_role_id
            else discord.AllowedMentions(users=True)
        )
        await send_container_response(
            ticket_channel,
            welcome_container,
            view=TicketInsideControlsView(self),
            content=f"{interaction.user.mention} {f'<@&{support_role_id}>' if support_role_id else ''}",
            allowed_mentions=ticket_allowed_mentions,
        )

        # Log ticket creation in log channel if configured
        log_channel_id = panel.get("log_channel_id")
        if log_channel_id:
            log_ch = interaction.guild.get_channel(log_channel_id)
            if isinstance(log_ch, discord.TextChannel):
                log_c = KyroContainer(accent_color=5763719)  # Green
                log_c.add_section(
                    content=(
                        f"**Ticket Opened • #{ticket_str}**\n"
                        f"> User: {interaction.user.mention} `「{interaction.user.id}」`\n"
                        f"> Channel: {ticket_channel.mention}\n"
                        f"> Panel: `{panel.get('panel_name')}`"
                    )
                )
                await send_container_response(log_ch, log_c)

        # Ephemeral confirmation to user
        created_card = KyroContainer()
        created_card.add_section(
            content=f"**Ticket Created**\n> Your support ticket is ready: {ticket_channel.mention}"
        )
        await send_container_response(
            interaction,
            created_card,
            ephemeral=True,
        )

    # ─── TICKET CLOSE EXECUTION ───────────────────────────────────────────────

    async def execute_ticket_close(
        self,
        interaction_or_ctx: discord.Interaction | CustomContext,
        ticket_data: dict[str, Any],
        reason: str = "Issue resolved",
    ) -> None:
        """Generate transcript, notify logs/user, and safely close the ticket channel."""
        guild = interaction_or_ctx.guild
        channel = interaction_or_ctx.channel
        closer = interaction_or_ctx.user if isinstance(interaction_or_ctx, discord.Interaction) else interaction_or_ctx.author

        if not guild or not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        if channel.id in self._closing_channels:
            return
        self._closing_channels.add(channel.id)
        try:
            await self._finalize_ticket_close(interaction_or_ctx, guild, channel, closer, ticket_data, reason)
        finally:
            self._closing_channels.discard(channel.id)

    async def _finalize_ticket_close(
        self,
        interaction_or_ctx: discord.Interaction | CustomContext,
        guild: discord.Guild,
        channel: discord.TextChannel | discord.Thread,
        closer: discord.Member | discord.User,
        ticket_data: dict[str, Any],
        reason: str,
    ) -> None:

        closing_card = KyroContainer(accent_color=15548997)
        closing_card.add_section(
            content="**Closing Ticket**\n> Generating transcript, channel will be deleted in 5 seconds..."
        )
        await send_container_response(interaction_or_ctx, closing_card)

        ticket_num = ticket_data.get("ticket_number", channel.id)
        panel = await self.bot.ticket_mgr.get_panel_by_id(ticket_data.get("panel_id", 0))

        # Generate HTML transcript
        transcript_file = await generate_html_transcript(channel, ticket_data, bot=self.bot)

        # Send transcript to ticket owner DM
        user_id = ticket_data.get("user_id")
        if user_id:
            try:
                user = guild.get_member(user_id) or await self.bot.fetch_user(user_id)
                if user:
                    t_num_int = int(ticket_num) if str(ticket_num).isdigit() else 1
                    dm_container = KyroContainer(accent_color=15548997)  # Red
                    dm_container.add_section(
                        content=(
                            f"**Ticket #{t_num_int:04d} Closed**\n"
                            f"> Server: **{guild.name}**\n"
                            f"> Closed By: **{closer.display_name}**\n"
                            f"> Reason: `{reason}`"
                        )
                    )
                    await send_container_response(user, dm_container, file=transcript_file)
            except Exception as dm_e:
                logger.debug(f"Could not DM user close transcript: {dm_e}")

        # Send transcript to log channel if configured
        log_channel_id = panel.get("log_channel_id") if panel else None
        if log_channel_id:
            log_ch = guild.get_channel(log_channel_id)
            if isinstance(log_ch, discord.TextChannel):
                try:
                    # Re-generate transcript stream for log channel
                    t_file_2 = await generate_html_transcript(channel, ticket_data, bot=self.bot)
                    t_num_int = int(ticket_num) if str(ticket_num).isdigit() else 1
                    log_c = KyroContainer(accent_color=15548997)  # Red
                    log_c.add_section(
                        content=(
                            f"**Ticket Closed • #{t_num_int:04d}**\n"
                            f"> Channel: `#{channel.name}`\n"
                            f"> Creator: <@{user_id}> `「{user_id}」`\n"
                            f"> Closed By: {closer.mention} `「{closer.id}」`\n"
                            f"> Reason: `{reason}`"
                        )
                    )
                    await send_container_response(log_ch, log_c, file=t_file_2)
                except Exception as log_err:
                    logger.warning(f"Could not send close log: {log_err}")

        # Update database record
        await self.bot.ticket_mgr.close_ticket(channel.id, closer.id)

        # Delete channel after short countdown
        await asyncio.sleep(5)
        try:
            await channel.delete(reason=f"Ticket closed by {closer.name}: {reason}")
        except Exception as del_err:
            logger.error(f"Failed to delete closed ticket channel {channel.id}: {del_err}")

    # ─── TICKET COMMANDS ──────────────────────────────────────────────────────

    @commands.hybrid_group(
        name="ticket",
        aliases=["tickets", "ticketpanel"],
        description="Enterprise Ticket System management commands and interactive setup wizard.",
        fallback="hub",
    )
    @commands.guild_only()
    async def ticket_group(self, ctx: CustomContext) -> None:
        """Ticket Hub Overview & Commands Guide."""
        if not ctx.guild:
            await ctx.send_error("Ticket commands can only be used inside a server.")
            return
        prefix = self.bot.guild_mgr.get_prefix(ctx.guild.id)
        panels = await self.bot.ticket_mgr.list_panels(ctx.guild.id)

        hub_container = KyroContainer(accent_color=None)
        hub_container.add_section(
            content=(
                "**Ticket System Hub**\n"
                f"> Manage, deploy, and configure custom ticket panels for **{ctx.guild.name}**.\n"
                f"> Integrated with the **Embed Builder** for custom visual cards."
            )
        )
        hub_container.add_separator(divider=True)

        if panels:
            p_names = [f"`{p.get('panel_name')}`" for p in panels[:25]]
            hub_container.add_text(
                f"**Configured Panels ({len(panels)}):** " + " , ".join(p_names)
            )
        else:
            hub_container.add_text(
                "**Configured Panels:** `None`"
            )

        hub_container.add_separator(divider=True)
        hub_container.add_text(
            f"`{prefix}ticket setup` , `{prefix}ticket list`\n"
            f"`{prefix}ticket close` , `{prefix}ticket claim`\n"
            f"`{prefix}ticket add <@user>` , `{prefix}ticket remove <@user>`\n"
            f"`{prefix}ticket transcript` , `{prefix}ticket delete <name>`"
        )
        hub_container.add_separator(divider=True)
        hub_container.add_text(f"-# Requested by {ctx.author.display_name}")

        await send_container_response(ctx, hub_container)

    @ticket_group.command(
        name="setup",
        description="Launch the interactive Slide Dashboard to configure and deploy a ticket panel.",
    )
    @commands.has_permissions(manage_guild=True)
    async def ticket_setup(self, ctx: CustomContext, embed_name: str | None = None) -> None:
        """Launch the 4-step Slide Wizard."""
        templates = await self.bot.embed_mgr.list_templates(ctx.guild.id)
        wizard = TicketSetupWizard(self, ctx.author, templates=templates, initial_embed=embed_name)
        dashboard_container = wizard.get_dashboard_container(ctx.guild)
        await send_container_response(ctx, dashboard_container, view=wizard)

    @ticket_group.command(
        name="close",
        description="Close the active ticket channel with optional reason.",
    )
    @commands.has_permissions(manage_messages=True)
    async def ticket_close_cmd(self, ctx: CustomContext, *, reason: str = "Issue resolved") -> None:
        """Command to close active ticket channel."""
        ticket = await self.bot.ticket_mgr.get_ticket(ctx.channel.id)
        if not ticket:
            await ctx.send_error("This channel is not an active ticket channel.")
            return
        await self.execute_ticket_close(ctx, ticket, reason=reason)

    @ticket_group.command(
        name="claim",
        description="Claim the current active ticket.",
    )
    @commands.has_permissions(manage_messages=True)
    async def ticket_claim_cmd(self, ctx: CustomContext) -> None:
        """Command to claim active ticket."""
        ticket = await self.bot.ticket_mgr.get_ticket(ctx.channel.id)
        if not ticket:
            await ctx.send_error("This channel is not an active ticket channel.")
            return

        claimed_by = ticket.get("claimed_by")
        if claimed_by and claimed_by == ctx.author.id:
            await ctx.send_warning("You have already claimed this ticket.")
            return

        claimed = await self.bot.ticket_mgr.claim_ticket(ctx.channel.id, ctx.author.id)
        if not claimed:
            await ctx.send_warning("This ticket is already claimed or closed.")
            return
        c = KyroContainer()
        c.add_section(content=f"**Ticket Claimed**\n> {ctx.author.mention} is now handling this ticket.")
        await send_container_response(ctx, c)

    @ticket_group.command(
        name="add",
        description="Add a member to the current ticket channel.",
    )
    @commands.has_permissions(manage_messages=True)
    async def ticket_add_user(self, ctx: CustomContext, member: discord.Member) -> None:
        """Add user to ticket channel."""
        ticket = await self.bot.ticket_mgr.get_ticket(ctx.channel.id)
        if not ticket or not isinstance(ctx.channel, discord.TextChannel):
            await ctx.send_error("This channel is not an active ticket channel.")
            return

        await ctx.channel.set_permissions(
            member,
            read_messages=True,
            send_messages=True,
            attach_files=True,
            embed_links=True,
            read_message_history=True,
            reason=f"Added to ticket by {ctx.author}",
        )
        await ctx.send_success(f"Added {member.mention} to this ticket.", title="Member Added")

    @ticket_group.command(
        name="remove",
        description="Remove a member from the current ticket channel.",
    )
    @commands.has_permissions(manage_messages=True)
    async def ticket_remove_user(self, ctx: CustomContext, member: discord.Member) -> None:
        """Remove user from ticket channel."""
        ticket = await self.bot.ticket_mgr.get_ticket(ctx.channel.id)
        if not ticket or not isinstance(ctx.channel, discord.TextChannel):
            await ctx.send_error("This channel is not an active ticket channel.")
            return

        if member.id == ticket.get("user_id"):
            await ctx.send_error("You cannot remove the ticket creator from their own ticket.")
            return

        await ctx.channel.set_permissions(member, overwrite=None, reason=f"Removed from ticket by {ctx.author}")
        await ctx.send_success(f"Removed {member.mention} from this ticket.", title="Member Removed")

    @ticket_group.command(
        name="transcript",
        description="Generate and download the HTML transcript of this ticket channel.",
    )
    @commands.has_permissions(manage_messages=True)
    async def ticket_transcript_cmd(self, ctx: CustomContext) -> None:
        """Generate and send transcript."""
        if not isinstance(ctx.channel, (discord.TextChannel, discord.Thread)):
            await ctx.send_error("Transcripts are only supported in text channels.")
            return

        ticket = await self.bot.ticket_mgr.get_ticket(ctx.channel.id)
        file = await generate_html_transcript(ctx.channel, ticket, bot=self.bot)
        t_card = KyroContainer()
        t_card.add_section(content="**Ticket Transcript**\n> Here is the generated HTML transcript for this ticket channel.")
        await send_container_response(ctx, t_card, file=file)

    @ticket_group.command(
        name="list",
        description="List all active ticket panels configured in this server.",
    )
    @commands.has_permissions(manage_guild=True)
    async def ticket_list_panels(self, ctx: CustomContext) -> None:
        """List configured panels."""
        panels = await self.bot.ticket_mgr.list_panels(ctx.guild.id)
        if not panels:
            await ctx.send_warning("No ticket panels configured yet. Use `?ticket setup` to create one.")
            return

        container = KyroContainer(accent_color=None)
        container.add_section(
            content=f"**Configured Ticket Panels ({len(panels)})**\n> Server: **{ctx.guild.name}**"
        )
        container.add_separator(divider=True)

        lines = []
        for i, p in enumerate(panels[:15], 1):
            ch_m = f"<#{p.get('channel_id')}>"
            cat_m = f"<#{p.get('category_id')}>" if p.get("category_id") else "*Auto*"
            lines.append(f"**{i}. {p.get('panel_name')}** • Channel: {ch_m} • Category: {cat_m}")

        container.add_text("\n".join(lines))
        container.add_separator(divider=True)
        container.add_text(f"-# Requested by {ctx.author.display_name}")

        await send_container_response(ctx, container)

    @ticket_group.command(
        name="delete",
        description="Delete a configured ticket panel. Usage: ?ticket delete <panel_name>",
    )
    @commands.has_permissions(manage_guild=True)
    async def ticket_delete_panel(self, ctx: CustomContext, panel_name: str) -> None:
        """Delete a ticket panel."""
        clean_name = panel_name.lower().strip()
        existing = await self.bot.ticket_mgr.get_panel(ctx.guild.id, clean_name)
        if not existing:
            await ctx.send_error(f"Panel `{clean_name}` not found. Use `?ticket list` to see configured panels.")
            return

        # Attempt to delete deployed message if possible
        ch_id = existing.get("channel_id")
        msg_id = existing.get("message_id")
        if ch_id and msg_id:
            try:
                ch = ctx.guild.get_channel(ch_id)
                if isinstance(ch, discord.TextChannel):
                    msg = await ch.fetch_message(msg_id)
                    await msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as del_err:
                logger.debug(f"Old panel message delete notice: {del_err}")

        await self.bot.ticket_mgr.delete_panel(ctx.guild.id, clean_name)
        await ctx.send_success(f"Ticket panel `{clean_name}` has been deleted.", title="Panel Deleted")


async def setup(bot: KyroBot) -> None:
    await bot.add_cog(TicketSystem(bot))
