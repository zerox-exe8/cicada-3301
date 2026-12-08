"""
Kyro Discord Bot - Embed Builder UI Modals & Picker Views
Extracted from embed_builder.py for clean modularity.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import discord

from src.cogs.utility._embed_draft import ContainerDraft
from src.utils.containers import KyroContainer, send_container_response

if TYPE_CHECKING:
    from src.cogs.utility.embed_builder import EmbedBuilderView

class ContentModal(discord.ui.Modal, title="Step 1: Content & Theme"):
    def __init__(self, view: EmbedBuilderView) -> None:
        super().__init__()
        self.view_ref = view

        self.title_input = discord.ui.TextInput(
            label="Title",
            placeholder="Card title headline or [Title](https://...)",
            default=self.view_ref.draft.title or "",
            max_length=256,
            required=False,
        )
        self.author_input = discord.ui.TextInput(
            label="Author Name",
            placeholder="Author name or [Author Name](https://...)",
            default=self.view_ref.draft.author_name or "",
            max_length=256,
            required=False,
        )
        self.author_icon_input = discord.ui.TextInput(
            label="Author Icon / Avatar URL",
            placeholder="https://.../icon.png or {user.avatar}",
            default=self.view_ref.draft.author_icon_url or "",
            max_length=500,
            required=False,
        )
        self.desc_input = discord.ui.TextInput(
            label="Description",
            style=discord.TextStyle.paragraph,
            placeholder="Main description text, [rules](url), {user}, {server}...",
            default=self.view_ref.draft.description or "",
            max_length=4000,
            required=False,
        )
        self.accent_input = discord.ui.TextInput(
            label="Accent Color",
            placeholder="#00FF66, #5865F2, or 'none'",
            default=self.view_ref.draft.accent_hex or "none",
            max_length=20,
            required=False,
        )

        self.add_item(self.title_input)
        self.add_item(self.author_input)
        self.add_item(self.author_icon_input)
        self.add_item(self.desc_input)
        self.add_item(self.accent_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        t = str(self.title_input.value).strip()
        a = str(self.author_input.value).strip()
        ai = str(self.author_icon_input.value).strip()
        d = str(self.desc_input.value).strip()
        ac = str(self.accent_input.value).strip()

        self.view_ref.draft.title = t if t else None
        self.view_ref.draft.author_name = a if a else None
        self.view_ref.draft.author_icon_url = ai if ai else None
        self.view_ref.draft.description = d if d else None
        self.view_ref.draft.accent_hex = None if ac.lower() in ["none", "dark", "default", ""] else ac

        await self.view_ref.update_view(interaction)


class VisualsModal(discord.ui.Modal, title="Step 2: Images & Footer"):
    def __init__(self, view: EmbedBuilderView) -> None:
        super().__init__()
        self.view_ref = view

        self.top_banner_input = discord.ui.TextInput(
            label="Top Banner URL (Header Image)",
            placeholder="https://example.com/header.png or {server.banner_url}",
            default=self.view_ref.draft.top_image_url or "",
            required=False,
        )
        self.bottom_banner_input = discord.ui.TextInput(
            label="Bottom Banner URL (Image)",
            placeholder="https://example.com/banner.png or empty to remove",
            default=self.view_ref.draft.image_url or "",
            required=False,
        )
        self.thumb_input = discord.ui.TextInput(
            label="Thumbnail URL (Top-Right Icon)",
            placeholder="https://example.com/thumb.png or {user.avatar_url}",
            default=self.view_ref.draft.thumbnail_url or "",
            required=False,
        )
        self.footer_input = discord.ui.TextInput(
            label="Footer Subtext",
            placeholder="Footer text or {server.name}...",
            default=self.view_ref.draft.footer_text or "",
            max_length=1000,
            required=False,
        )
        self.footer_icon_input = discord.ui.TextInput(
            label="Footer Icon URL",
            placeholder="https://example.com/footer_icon.png or empty",
            default=self.view_ref.draft.footer_icon_url or "",
            required=False,
        )

        self.add_item(self.top_banner_input)
        self.add_item(self.bottom_banner_input)
        self.add_item(self.thumb_input)
        self.add_item(self.footer_input)
        self.add_item(self.footer_icon_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        top_bn = str(self.top_banner_input.value).strip()
        btm_bn = str(self.bottom_banner_input.value).strip()
        th = str(self.thumb_input.value).strip()
        ft = str(self.footer_input.value).strip()
        fi = str(self.footer_icon_input.value).strip()

        self.view_ref.draft.top_image_url = top_bn if top_bn.startswith("http") or "{" in top_bn else None
        self.view_ref.draft.image_url = btm_bn if btm_bn.startswith("http") or "{" in btm_bn else None
        self.view_ref.draft.thumbnail_url = th if th.startswith("http") or "{" in th else None
        self.view_ref.draft.footer_text = ft if ft else None
        self.view_ref.draft.footer_icon_url = fi if fi.startswith("http") or "{" in fi else None

        await self.view_ref.update_view(interaction)


class AddFieldModal(discord.ui.Modal):
    def __init__(self, view: EmbedBuilderView, edit_idx: int | None = None) -> None:
        title = f"Edit Field #{edit_idx + 1}" if edit_idx is not None else "Add Custom Field"
        super().__init__(title=title)
        self.view_ref = view
        self.edit_idx = edit_idx

        existing: dict[str, Any] = {}
        if edit_idx is not None and 0 <= edit_idx < len(self.view_ref.draft.fields):
            existing = self.view_ref.draft.fields[edit_idx]

        self.name_input = discord.ui.TextInput(
            label="Field Name",
            placeholder="Section name or header...",
            default=existing.get("name", ""),
            max_length=256,
            required=True,
        )
        self.value_input = discord.ui.TextInput(
            label="Field Value",
            style=discord.TextStyle.paragraph,
            placeholder="Field description, details, or [links](url)...",
            default=existing.get("value", ""),
            max_length=1024,
            required=True,
        )

        self.add_item(self.name_input)
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        n = str(self.name_input.value).strip()
        v = str(self.value_input.value).strip()
        if n and v:
            if self.edit_idx is not None and 0 <= self.edit_idx < len(self.view_ref.draft.fields):
                self.view_ref.draft.fields[self.edit_idx] = {"name": n, "value": v}
            else:
                self.view_ref.draft.fields.append({"name": n, "value": v})
        await self.view_ref.update_view(interaction)


class AddButtonModal(discord.ui.Modal):
    def __init__(self, view: EmbedBuilderView, edit_idx: int | None = None) -> None:
        title = f"Edit Button #{edit_idx + 1}" if edit_idx is not None else "Add Link Button"
        super().__init__(title=title)
        self.view_ref = view
        self.edit_idx = edit_idx

        existing: dict[str, Any] = {}
        if edit_idx is not None and 0 <= edit_idx < len(self.view_ref.draft.buttons):
            existing = self.view_ref.draft.buttons[edit_idx]

        self.label_input = discord.ui.TextInput(
            label="Button Label",
            placeholder="Visit Website, Join Server, Rules...",
            default=existing.get("label", ""),
            max_length=80,
            required=True,
        )
        self.url_input = discord.ui.TextInput(
            label="Destination URL",
            placeholder="https://example.com or discord.gg/...",
            default=existing.get("url", ""),
            max_length=512,
            required=True,
        )

        self.add_item(self.label_input)
        self.add_item(self.url_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        label = str(self.label_input.value).strip() or "Link"
        url = str(self.url_input.value).strip()
        if url:
            if not url.startswith("http://") and not url.startswith("https://") and not url.startswith("discord://"):
                url = f"https://{url}"
            if self.edit_idx is not None and 0 <= self.edit_idx < len(self.view_ref.draft.buttons):
                self.view_ref.draft.buttons[self.edit_idx] = {"label": label, "url": url}
            else:
                self.view_ref.draft.buttons.append({"label": label, "url": url})
        await self.view_ref.update_view(interaction)


class AddModuleModal(discord.ui.Modal):
    def __init__(self, view: EmbedBuilderView, edit_idx: int | None = None) -> None:
        title = f"Edit Module #{edit_idx + 1}" if edit_idx is not None else "Add Dropdown Module"
        super().__init__(title=title)
        self.view_ref = view
        self.edit_idx = edit_idx

        existing: dict[str, Any] = {}
        if edit_idx is not None and 0 <= edit_idx < len(self.view_ref.draft.modules):
            existing = self.view_ref.draft.modules[edit_idx]

        self.label_input = discord.ui.TextInput(
            label="Module Name (Label)",
            placeholder="Server Rules, VIP Perks, Payment...",
            default=existing.get("label", ""),
            max_length=100,
            required=True,
        )
        self.desc_input = discord.ui.TextInput(
            label="Subtitle Description (Optional)",
            placeholder="Brief note shown in dropdown list...",
            default=existing.get("description", "") or "",
            max_length=100,
            required=False,
        )
        self.page_title_input = discord.ui.TextInput(
            label="Page Card Title (Optional)",
            placeholder="Headline on card when open (defaults to label)...",
            default=existing.get("page_title", "") or "",
            max_length=100,
            required=False,
        )
        self.content_input = discord.ui.TextInput(
            label="Page Content (Description)",
            style=discord.TextStyle.paragraph,
            placeholder="Full markdown text to display on card when selected...",
            default=existing.get("content", ""),
            max_length=2000,
            required=True,
        )

        self.add_item(self.label_input)
        self.add_item(self.desc_input)
        self.add_item(self.page_title_input)
        self.add_item(self.content_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        label = str(self.label_input.value).strip()
        desc = str(self.desc_input.value).strip()
        page_title = str(self.page_title_input.value).strip()
        content = str(self.content_input.value).strip()
        if label and content:
            mod_id = f"mod_{self.edit_idx}" if self.edit_idx is not None else f"mod_{len(self.view_ref.draft.modules)}"
            mod_data = {
                "id": mod_id,
                "label": label,
                "description": desc if desc else None,
                "page_title": page_title if page_title else None,
                "content": content,
            }
            if self.edit_idx is not None and 0 <= self.edit_idx < len(self.view_ref.draft.modules):
                self.view_ref.draft.modules[self.edit_idx] = mod_data
                self.view_ref.preview_module_id = mod_id
            else:
                self.view_ref.draft.modules.append(mod_data)
                self.view_ref.preview_module_id = mod_id
        await self.view_ref.update_view(interaction)


class ModuleManagementPicker(discord.ui.View):
    """Ephemeral picker to Add, Edit, or Delete dropdown modules."""
    def __init__(self, parent_view: EmbedBuilderView) -> None:
        super().__init__(timeout=60)
        self.parent_view = parent_view

        options = []
        if len(self.parent_view.draft.modules) < 25:
            options.append(discord.SelectOption(
                label="Add New Module",
                value="action_add",
                description="Create a new dropdown page option",
            ))

        for i, mod in enumerate(self.parent_view.draft.modules):
            options.append(discord.SelectOption(
                label=f"Edit #{i+1}: {mod.get('label', 'Module')}"[:100],
                value=f"edit_{i}",
                description=f"Modify #{i+1} {mod.get('label', '')}"[:100],
            ))

        for i, mod in enumerate(self.parent_view.draft.modules):
            options.append(discord.SelectOption(
                label=f"Delete #{i+1}: {mod.get('label', 'Module')}"[:100],
                value=f"delete_{i}",
                description=f"Remove module #{i+1} permanently"[:100],
            ))

        if len(self.parent_view.draft.modules) > 1:
            options.append(discord.SelectOption(
                label="Clear All Modules",
                value="action_clear_all",
                description="Delete all dropdown modules",
            ))

        select = discord.ui.Select(
            placeholder="Select a module to edit or delete...",
            options=options[:25],
        )
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction) -> None:
        select: discord.ui.Select = self.children[0]  # type: ignore
        val = select.values[0]

        if val == "action_add":
            await interaction.response.send_modal(AddModuleModal(self.parent_view))
        elif val.startswith("edit_"):
            idx = int(val.replace("edit_", ""))
            await interaction.response.send_modal(AddModuleModal(self.parent_view, edit_idx=idx))
        elif val.startswith("delete_"):
            idx = int(val.replace("delete_", ""))
            if 0 <= idx < len(self.parent_view.draft.modules):
                self.parent_view.draft.modules.pop(idx)
                for new_i, m in enumerate(self.parent_view.draft.modules):
                    m["id"] = f"mod_{new_i}"
                if self.parent_view.preview_module_id == f"mod_{idx}":
                    self.parent_view.preview_module_id = None
                if not interaction.response.is_done():
                    await interaction.response.edit_message(content=f"Module #{idx+1} deleted.", view=None)
                await self.parent_view.update_view_channel_patch()
        elif val == "action_clear_all":
            self.parent_view.draft.modules.clear()
            self.parent_view.preview_module_id = None
            if not interaction.response.is_done():
                await interaction.response.edit_message(content="All modules cleared.", view=None)
            await self.parent_view.update_view_channel_patch()


class ButtonManagementPicker(discord.ui.View):
    """Ephemeral picker to Add, Edit, or Delete link buttons."""
    def __init__(self, parent_view: EmbedBuilderView) -> None:
        super().__init__(timeout=60)
        self.parent_view = parent_view

        options = []
        if len(self.parent_view.draft.buttons) < 5:
            options.append(discord.SelectOption(
                label="Add New Button",
                value="action_add",
                description="Create a new link button",
            ))

        for i, btn in enumerate(self.parent_view.draft.buttons):
            options.append(discord.SelectOption(
                label=f"Edit #{i+1}: {btn.get('label', 'Link')}"[:100],
                value=f"edit_{i}",
                description=f"Modify #{i+1} URL/Label"[:100],
            ))

        for i, btn in enumerate(self.parent_view.draft.buttons):
            options.append(discord.SelectOption(
                label=f"Delete #{i+1}: {btn.get('label', 'Link')}"[:100],
                value=f"delete_{i}",
                description=f"Remove button #{i+1}"[:100],
            ))

        if len(self.parent_view.draft.buttons) > 1:
            options.append(discord.SelectOption(
                label="Clear All Buttons",
                value="action_clear_all",
                description="Remove all buttons",
            ))

        select = discord.ui.Select(
            placeholder="Select a button to edit or delete...",
            options=options[:25],
        )
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction) -> None:
        select: discord.ui.Select = self.children[0]  # type: ignore
        val = select.values[0]

        if val == "action_add":
            await interaction.response.send_modal(AddButtonModal(self.parent_view))
        elif val.startswith("edit_"):
            idx = int(val.replace("edit_", ""))
            await interaction.response.send_modal(AddButtonModal(self.parent_view, edit_idx=idx))
        elif val.startswith("delete_"):
            idx = int(val.replace("delete_", ""))
            if 0 <= idx < len(self.parent_view.draft.buttons):
                self.parent_view.draft.buttons.pop(idx)
                if not interaction.response.is_done():
                    await interaction.response.edit_message(content=f"Button #{idx+1} deleted.", view=None)
                await self.parent_view.update_view_channel_patch()
        elif val == "action_clear_all":
            self.parent_view.draft.buttons.clear()
            if not interaction.response.is_done():
                await interaction.response.edit_message(content="All buttons removed.", view=None)
            await self.parent_view.update_view_channel_patch()


class FieldManagementPicker(discord.ui.View):
    """Ephemeral picker to Add, Edit, or Delete custom fields."""
    def __init__(self, parent_view: EmbedBuilderView) -> None:
        super().__init__(timeout=60)
        self.parent_view = parent_view

        options = []
        if len(self.parent_view.draft.fields) < 25:
            options.append(discord.SelectOption(
                label="Add New Field",
                value="action_add",
                description="Add another structured section",
            ))

        for i, fld in enumerate(self.parent_view.draft.fields):
            options.append(discord.SelectOption(
                label=f"Edit #{i+1}: {fld.get('name', 'Field')}"[:100],
                value=f"edit_{i}",
                description=f"Modify field #{i+1}"[:100],
            ))

        for i, fld in enumerate(self.parent_view.draft.fields):
            options.append(discord.SelectOption(
                label=f"Delete #{i+1}: {fld.get('name', 'Field')}"[:100],
                value=f"delete_{i}",
                description=f"Remove field #{i+1}"[:100],
            ))

        if len(self.parent_view.draft.fields) > 1:
            options.append(discord.SelectOption(
                label="Clear All Fields",
                value="action_clear_all",
                description="Delete all fields",
            ))

        select = discord.ui.Select(
            placeholder="Select a field to edit or delete...",
            options=options[:25],
        )
        select.callback = self.on_select
        self.add_item(select)

    async def on_select(self, interaction: discord.Interaction) -> None:
        select: discord.ui.Select = self.children[0]  # type: ignore
        val = select.values[0]

        if val == "action_add":
            await interaction.response.send_modal(AddFieldModal(self.parent_view))
        elif val.startswith("edit_"):
            idx = int(val.replace("edit_", ""))
            await interaction.response.send_modal(AddFieldModal(self.parent_view, edit_idx=idx))
        elif val.startswith("delete_"):
            idx = int(val.replace("delete_", ""))
            if 0 <= idx < len(self.parent_view.draft.fields):
                self.parent_view.draft.fields.pop(idx)
                if not interaction.response.is_done():
                    await interaction.response.edit_message(content=f"Field #{idx+1} deleted.", view=None)
                await self.parent_view.update_view_channel_patch()
        elif val == "action_clear_all":
            self.parent_view.draft.fields.clear()
            if not interaction.response.is_done():
                await interaction.response.edit_message(content="All fields cleared.", view=None)
            await self.parent_view.update_view_channel_patch()


class SaveModal(discord.ui.Modal, title="Save Template"):
    def __init__(self, view: EmbedBuilderView) -> None:
        super().__init__()
        self.view_ref = view

        self.name_input = discord.ui.TextInput(
            label="Template Name",
            placeholder="welcome, rules, faq, announcement...",
            default=self.view_ref.template_name or "",
            max_length=32,
            required=True,
        )
        self.add_item(self.name_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        name = str(self.name_input.value).strip().lower()
        clean_name = re.sub(r"[^a-zA-Z0-9_-]", "", name)
        if not clean_name:
            c = KyroContainer()
            c.add_section(content="**Template Error**\n> Please provide a valid template name (alphanumeric and hyphens only).")
            await send_container_response(interaction, c, ephemeral=True)
            return

        if not interaction.guild_id:
            c = KyroContainer()
            c.add_section(content="**Location Error**\n> Templates can only be saved inside a server.")
            await send_container_response(interaction, c, ephemeral=True)
            return

        self.view_ref.template_name = clean_name
        success = await self.view_ref.bot.embed_mgr.save_template(
            guild_id=interaction.guild_id,
            name=clean_name,
            payload=self.view_ref.draft.to_dict(),
            created_by=interaction.user.id,
        )
        if success:
            await self.view_ref.update_view(interaction)
        else:
            c = KyroContainer()
            c.add_section(content=f"**Save Error**\n> Failed to save template `{clean_name}`.")
            await send_container_response(interaction, c, ephemeral=True)


class RawImportModal(discord.ui.Modal, title="Raw JSON / HTML Import"):
    def __init__(self, view: EmbedBuilderView) -> None:
        super().__init__()
        self.view_ref = view
        raw_json = json.dumps(self.view_ref.draft.to_dict(), indent=2)
        if len(raw_json) > 3900:
            raw_json = json.dumps(self.view_ref.draft.to_dict())

        self.raw_input = discord.ui.TextInput(
            label="Payload / Code",
            style=discord.TextStyle.paragraph,
            placeholder="Paste Discohook JSON, raw embed JSON, or HTML text...",
            default=raw_json[:3950],
            max_length=4000,
            required=False,
        )
        self.add_item(self.raw_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = str(self.raw_input.value).strip()
        if not raw:
            c = KyroContainer()
            c.add_section(content="**Import Error**\n> No content provided.")
            await send_container_response(interaction, c, ephemeral=True)
            return

        try:
            self.view_ref.draft = ContainerDraft.from_raw_payload(raw)
            await self.view_ref.update_view(interaction)
        except Exception as e:
            c = KyroContainer()
            c.add_section(content=f"**Import Error**\n> Failed to parse payload: `{e}`")
            await send_container_response(interaction, c, ephemeral=True)


