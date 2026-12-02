"""
Kyro Discord Bot - Dynamic Application Emoji Registry
Automatically caches all uploaded Discord Application Emojis and provides
easy resolution for in-text mentions and Discord UI dropdown options.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import discord

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Emojis")


class EmojiRegistry:
    """Central registry mapping emoji names to discord.Emoji objects."""

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self._emojis: dict[str, discord.Emoji] = {}

    async def load(self) -> None:
        """Fetch all application emojis from Discord API and cache them."""
        try:
            if not self.bot.application_id:
                try:
                    app_info = await self.bot.application_info()
                    self.bot.application_id = app_info.id
                except Exception as app_err:
                    logger.debug(f"application_info fetch notice: {app_err}")
            if self.bot.application_id:
                emojis = await self.bot.fetch_application_emojis()
                self._emojis = {e.name.lower(): e for e in emojis}
                logger.info(f"Successfully cached {len(self._emojis)} custom Application Emoji(s).")

                # Auto-sync icons_Download if not yet uploaded
                if "icons_download" not in self._emojis:
                    from pathlib import Path
                    dl_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "icons_Download.png"
                    if dl_path.exists() and len(self._emojis) < 50:
                        try:
                            with open(dl_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="icons_download", image=data)
                            self._emojis["icons_download"] = new_e
                            logger.info("Auto-uploaded icons_Download to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload icons_Download: {e}")

                # Auto-sync white_line if not yet uploaded
                if "white_line" not in self._emojis and len(self._emojis) < 50:
                    from pathlib import Path
                    wl_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "white_line.png"
                    if wl_path.exists():
                        try:
                            with open(wl_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="white_line", image=data)
                            self._emojis["white_line"] = new_e
                            logger.info("Auto-uploaded white_line to application emojis.")
                        except Exception as e:
                            logger.warning(f"Could not auto-upload white_line: {e}")

                # Auto-sync switch on/off emojis if not yet uploaded
                from pathlib import Path
                emoji2_dir = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji2"
                for sw_name in ("icon_switch_on", "icon_switch_off"):
                    if sw_name not in self._emojis and len(self._emojis) < 50:
                        sw_file = emoji2_dir / f"{sw_name}.png"
                        if sw_file.exists():
                            try:
                                with open(sw_file, "rb") as f:
                                    data = f.read()
                                new_e = await self.bot.create_application_emoji(name=sw_name, image=data)
                                self._emojis[sw_name] = new_e
                                logger.info(f"Auto-uploaded {sw_name} to application emojis.")
                            except Exception as e:
                                logger.debug(f"Could not auto-upload {sw_name}: {e}")

                # Auto-sync media emoji from assets/emoji
                if "media" not in self._emojis and len(self._emojis) < 50:
                    media_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "media.png"
                    if media_path.exists():
                        try:
                            with open(media_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="media", image=data)
                            self._emojis["media"] = new_e
                            logger.info("Auto-uploaded media to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload media emoji: {e}")

                # Auto-sync giveaway emoji from assets/emoji
                if "giveaway" not in self._emojis and len(self._emojis) < 50:
                    gw_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "GiveAway.png"
                    if gw_path.exists():
                        try:
                            with open(gw_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="giveaway", image=data)
                            self._emojis["giveaway"] = new_e
                            logger.info("Auto-uploaded giveaway to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload giveaway emoji: {e}")

                # Auto-sync discord_giveaway emoji from assets/emoji
                if "discord_giveaway" not in self._emojis and len(self._emojis) < 50:
                    dg_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "discord_giveaway.png"
                    if dg_path.exists():
                        try:
                            with open(dg_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="discord_giveaway", image=data)
                            self._emojis["discord_giveaway"] = new_e
                            logger.info("Auto-uploaded discord_giveaway to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload discord_giveaway emoji: {e}")

                # Auto-sync s_giveaway emoji from assets/emoji
                if "s_giveaway" not in self._emojis and len(self._emojis) < 50:
                    sg_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "S_Giveaway.png"
                    if sg_path.exists():
                        try:
                            with open(sg_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="s_giveaway", image=data)
                            self._emojis["s_giveaway"] = new_e
                            logger.info("Auto-uploaded s_giveaway to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload s_giveaway emoji: {e}")

                # Auto-sync gpp_winner emoji from assets/emoji
                if "gpp_winner" not in self._emojis and len(self._emojis) < 50:
                    win_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "GPp_Winner.png"
                    if win_path.exists():
                        try:
                            with open(win_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="gpp_winner", image=data)
                            self._emojis["gpp_winner"] = new_e
                            self._emojis["gpp_winner.png"] = new_e
                            logger.info("Auto-uploaded gpp_winner to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload gpp_winner emoji: {e}")

                # Auto-sync heart_dot emoji from assets/emoji
                if "heart_dot" not in self._emojis and len(self._emojis) < 50:
                    hd_path = Path(__file__).resolve().parent.parent.parent / "assets" / "emoji" / "heart_dot.png"
                    if hd_path.exists():
                        try:
                            with open(hd_path, "rb") as f:
                                data = f.read()
                            new_e = await self.bot.create_application_emoji(name="heart_dot", image=data)
                            self._emojis["heart_dot"] = new_e
                            logger.info("Auto-uploaded heart_dot to application emojis.")
                        except Exception as e:
                            logger.debug(f"Could not auto-upload heart_dot emoji: {e}")

                # Auto-sync music control emojis from assets/music
                music_dir = Path(__file__).resolve().parent.parent.parent / "assets" / "music"
                for m_name, file_stem in [
                    ("paused", "Paused"),
                    ("skip", "skip"),
                    ("volume_down", "volume_down"),
                    ("volume_up", "volume_up"),
                    ("icons_stop_button", "icons_stop_button"),
                    ("icons_loop", "icons_loop"),
                    ("queue", "queue"),
                ]:
                    if m_name not in self._emojis and len(self._emojis) < 50:
                        m_file = music_dir / f"{file_stem}.png"
                        if m_file.exists():
                            try:
                                with open(m_file, "rb") as f:
                                    data = f.read()
                                new_e = await self.bot.create_application_emoji(name=m_name, image=data)
                                self._emojis[m_name] = new_e
                                logger.info(f"Auto-uploaded {m_name} to application emojis.")
                            except Exception as e:
                                logger.debug(f"Could not auto-upload {m_name}: {e}")
        except Exception as e:
            logger.warning(f"Failed to fetch application emojis: {e}")

    async def sync_from_assets(self) -> tuple[int, int]:
        """
        Scan assets/emoji and assets/emoji2 and upload any missing application emojis to Discord.
        Returns (uploaded_count, total_cached).
        """
        import re
        from pathlib import Path

        try:
            if not self.bot.application_id:
                app_info = await self.bot.application_info()
                self.bot.application_id = app_info.id
        except Exception as e:
            logger.debug(f"Could not resolve application info: {e}")

        await self.load()
        uploaded = 0

        asset_dirs = [
            Path(__file__).resolve().parent.parent.parent / "assets" / "music",
            Path(__file__).resolve().parent.parent.parent / "assets" / "emoji",
            Path(__file__).resolve().parent.parent.parent / "assets" / "emoji2",
        ]

        for adir in asset_dirs:
            if not adir.exists():
                continue
            for pattern in ("*.png", "*.gif"):
                for img_file in sorted(adir.glob(pattern)):
                    # Discord application emoji hard limit is 50 for non-partner bots
                    if len(self._emojis) >= 50:
                        logger.info(f"Application emoji capacity reached ({len(self._emojis)} emojis cached). Stopping sync.")
                        return uploaded, len(self._emojis)

                    raw_name = img_file.stem.lower()
                    clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", raw_name)
                    clean_name = clean_name.strip("_")[:32]
                    if len(clean_name) < 2:
                        continue

                    is_gif = img_file.suffix.lower() == ".gif"
                    existing = self._emojis.get(clean_name) or self._emojis.get(raw_name)

                    if existing and is_gif and not getattr(existing, "animated", False):
                        try:
                            await existing.delete()
                            logger.info(f"Replacing static emoji {clean_name} with animated GIF.")
                            self._emojis.pop(clean_name, None)
                            self._emojis.pop(raw_name, None)
                            existing = None
                            await asyncio.sleep(1.0)
                        except Exception as e:
                            logger.debug(f"Could not delete static emoji {clean_name}: {e}")

                    if not existing:
                        try:
                            with open(img_file, "rb") as f:
                                img_data = f.read()
                            new_emoji = await self.bot.create_application_emoji(
                                name=clean_name,
                                image=img_data,
                            )
                            self._emojis[clean_name] = new_emoji
                            self._emojis[raw_name] = new_emoji
                            uploaded += 1
                            logger.info(f"Uploaded application emoji: {clean_name} (animated={getattr(new_emoji, 'animated', False)})")
                            await asyncio.sleep(1.5)  # Throttle to prevent Discord 429 rate limits
                        except discord.HTTPException as e:
                            if e.status == 429:
                                logger.warning(f"Rate limited by Discord while uploading emoji {clean_name}. Aborting sync.")
                                return uploaded, len(self._emojis)
                            elif getattr(e, "code", 0) in (30007, 50035) or "maximum" in str(e).lower():
                                logger.warning("Maximum application emojis reached. Aborting sync.")
                                return uploaded, len(self._emojis)
                            else:
                                logger.debug(f"Could not upload emoji {clean_name}: {e}")
                        except Exception as e:
                            logger.debug(f"Could not upload emoji {clean_name}: {e}")

        return uploaded, len(self._emojis)

    def get(self, name: str, fallback: str = "") -> str:
        """
        Get custom emoji string (e.g. '<:icon_bot:123456789>') by name.
        If not found, returns the provided fallback.
        """
        name_clean = name.lower().strip(":")
        emoji = self._emojis.get(name_clean)
        if not emoji and hasattr(self.bot, "emojis"):
            emoji = discord.utils.get(self.bot.emojis, name=name_clean)

        # Smart alias fallbacks for arrow, music, and common icons
        if not emoji:
            alias_map = {
                "white_line": ["whiteline", "line", "icon_line"],
                "white_arrow": ["icons_rightarrow", "tts_right_arrow", "icons_arrow"],
                "tts_right_arrow": ["icons_rightarrow", "icons_arrow"],
                "icons_arrow": ["icons_rightarrow", "heart_dot", "icon_arrow_left"],
                "icons_rightarrow": ["icons_arrow", "heart_dot"],
                "icon_arrow_left": ["icons_leftarrow"],
                "icons_leftarrow": ["icon_arrow_left"],
                "heart_dot": ["icons_heart", "heart"],
                "icons_heart": ["heart_dot", "heart"],
                "heart": ["heart_dot", "icons_heart"],
                "ticket_nox": ["icon_ticket", "ticket_support"],
                "icon_ticket": ["ticket_nox", "ticket_support", "ticket"],
                "icons_locked": ["icon_lock", "icon_locked"],
                "icon_lock": ["icons_locked", "icon_locked"],
                "icons_staff": ["icon_mod", "icon_moderation", "icon_support", "icons_supportteam"],
                "icon_moderation": ["icon_mod", "icons_staff", "icons_guardian"],
                "icons_join": ["icon_join", "icons_welcome", "icons_connect"],
                "icon_join": ["icons_join", "icons_welcome", "icons_connect"],
                "icons_file": ["icons_files", "icons_todolist", "icon_logging"],
                "icons_files": ["icons_file", "icons_todolist", "icon_logging"],
                "icons_image": ["icon_image", "icons_file"],
                "icon_image": ["icons_image", "icons_file"],
                "icons_delete": ["icon_delete", "icon_clear", "icons_wrong"],
                "icon_delete": ["icons_delete", "icon_clear", "icon_x"],
                "icons_download": ["icons_download", "icons_Download", "download", "icon_download"],
                "download": ["icons_download", "icons_Download", "icon_download"],
                # Music Emojis
                "music": ["icon_music", "music_playing", "music_music"],
                "icon_music": ["music", "music_playing", "music_music"],
                "paused": ["icons_pause", "icon_pause"],
                "icons_pause": ["paused", "icon_pause"],
                "skip": ["icons_rightarrow", "icon_arrow_left", "icons_arrow"],
                "queue": ["icons_list", "icon_playlist", "icons_todolist"],
                "icons_stop_button": ["stop", "icon_stop", "icon_delete", "icon_x"],
                "stop": ["icons_stop_button", "icon_stop", "icon_delete", "icon_x"],
                "icons_loop": ["ub_refresh_icon", "icons_update"],
                "loop": ["icons_loop", "ub_refresh_icon"],
                "icons_shuffle": ["icons_magicwand", "icons_splash"],
                "switch_on": ["icon_switch_on"],
                "switch_off": ["icon_switch_off"],
                "icon_switch_on": ["switch_on"],
                "icon_switch_off": ["switch_off"],
                "voldown": ["volume_down", "vol_down"],
                "volume_down": ["voldown", "vol_down"],
                "volup": ["volume_up", "vol_up"],
                "volume_up": ["volup", "vol_up", "volume_down"],
                "room_icon_mute": ["volume_down", "icons_micmute"],
                # System Features
                "media": ["icon_media", "icons_image", "icons_file"],
                "giveaway": ["s_giveaway", "discord_giveaway", "icons_gift"],
                "discord_giveaway": ["s_giveaway", "giveaway", "icons_gift"],
                "s_giveaway": ["discord_giveaway", "giveaway", "icons_gift"],
                "gpp_winner": ["winner", "s_giveaway", "discord_giveaway", "icons_gift"],
                "winner": ["gpp_winner", "s_giveaway", "discord_giveaway", "icons_gift"],
            }
            for alias in alias_map.get(name_clean, []):
                emoji = self._emojis.get(alias)
                if not emoji and hasattr(self.bot, "emojis"):
                    emoji = discord.utils.get(self.bot.emojis, name=alias)
                if emoji:
                    break

        if emoji:
            return str(emoji)
        return fallback

    def get_emoji_obj(self, name: str) -> discord.Emoji | discord.PartialEmoji | str | None:
        """
        Get a discord.Emoji or discord.PartialEmoji object for UI buttons or components.
        """
        name_clean = name.lower().strip(":")
        emoji = self._emojis.get(name_clean)
        if not emoji and hasattr(self.bot, "emojis"):
            emoji = discord.utils.get(self.bot.emojis, name=name_clean)

        if not emoji:
            alias_map = {
                "white_line": ["whiteline", "line", "icon_line"],
                "white_arrow": ["icons_rightarrow", "tts_right_arrow", "icons_arrow"],
                "tts_right_arrow": ["icons_rightarrow", "icons_arrow"],
                "icons_arrow": ["icons_rightarrow", "heart_dot"],
                "icons_rightarrow": ["icons_arrow", "heart_dot"],
                "icon_arrow_left": ["icons_leftarrow"],
                "icons_leftarrow": ["icon_arrow_left"],
                "heart_dot": ["icons_heart", "heart"],
                "icons_heart": ["heart_dot", "heart"],
                "heart": ["heart_dot", "icons_heart"],
                "ticket_nox": ["icon_ticket", "ticket_support"],
                "icon_ticket": ["ticket_nox", "ticket_support", "ticket"],
                "icons_locked": ["icon_lock", "icon_locked"],
                "icon_lock": ["icons_locked", "icon_locked"],
                "icons_staff": ["icon_mod", "icon_moderation", "icon_support", "icons_supportteam"],
                "icon_moderation": ["icon_mod", "icons_staff", "icons_guardian"],
                "icons_join": ["icon_join", "icons_welcome", "icons_connect"],
                "icon_join": ["icons_join", "icons_welcome", "icons_connect"],
                "icons_file": ["icons_files", "icons_todolist", "icon_logging"],
                "icons_files": ["icons_file", "icons_todolist", "icon_logging"],
                "icons_image": ["icon_image", "icons_file"],
                "icon_image": ["icons_image", "icons_file"],
                "icons_delete": ["icon_delete", "icon_clear", "icons_wrong"],
                "icon_delete": ["icons_delete", "icon_clear", "icon_x"],
                "icons_download": ["icons_download", "icons_Download", "download", "icon_download"],
                "download": ["icons_download", "icons_Download", "icon_download"],
                # Music Emojis
                "music": ["icon_music", "music_playing", "music_music"],
                "icon_music": ["music", "music_playing", "music_music"],
                "paused": ["icons_pause", "icon_pause"],
                "icons_pause": ["paused", "icon_pause"],
                "skip": ["icons_rightarrow", "icon_arrow_left", "icons_arrow"],
                "queue": ["icons_list", "icon_playlist", "icons_todolist"],
                "icons_stop_button": ["stop", "icon_stop", "icon_delete", "icon_x"],
                "stop": ["icons_stop_button", "icon_stop", "icon_delete", "icon_x"],
                "icons_loop": ["ub_refresh_icon", "icons_update"],
                "loop": ["icons_loop", "ub_refresh_icon"],
                "icons_shuffle": ["icons_magicwand", "icons_splash"],
                "switch_on": ["icon_switch_on"],
                "switch_off": ["icon_switch_off"],
                "icon_switch_on": ["switch_on"],
                "icon_switch_off": ["switch_off"],
                "voldown": ["volume_down", "vol_down"],
                "volume_down": ["voldown", "vol_down"],
                "volup": ["volume_up", "vol_up"],
                "volume_up": ["volup", "vol_up", "volume_down"],
                "room_icon_mute": ["volume_down", "icons_micmute"],
                # System Features
                "media": ["icon_media", "icons_image", "icons_file"],
                "giveaway": ["s_giveaway", "discord_giveaway", "icons_gift"],
                "discord_giveaway": ["s_giveaway", "giveaway", "icons_gift"],
                "s_giveaway": ["discord_giveaway", "giveaway", "icons_gift"],
                "gpp_winner": ["winner", "s_giveaway", "discord_giveaway", "icons_gift"],
                "winner": ["gpp_winner", "s_giveaway", "discord_giveaway", "icons_gift"],
            }
            for alias in alias_map.get(name_clean, []):
                emoji = self._emojis.get(alias)
                if not emoji and hasattr(self.bot, "emojis"):
                    emoji = discord.utils.get(self.bot.emojis, name=alias)
                if emoji:
                    break

        return emoji

    def get_select_emoji(self, name: str, fallback_unicode: str | None = None) -> dict[str, Any] | None:
        """
        Get emoji dictionary structure suitable for Discord Select Menu options and components.
        Custom emoji requires {'id': str, 'name': str}.
        """
        name_clean = name.lower().strip(":")
        emoji = self._emojis.get(name_clean)
        if not emoji and hasattr(self.bot, "emojis"):
            emoji = discord.utils.get(self.bot.emojis, name=name_clean)

        if not emoji:
            alias_map = {
                "ticket_nox": ["icon_ticket", "ticket_support"],
                "icon_ticket": ["ticket_nox", "ticket_support", "ticket"],
                "icons_locked": ["icon_lock", "icon_locked"],
                "icon_lock": ["icons_locked", "icon_locked"],
                "icons_staff": ["icon_mod", "icon_moderation", "icon_support", "icons_supportteam"],
                "icon_moderation": ["icon_mod", "icons_staff", "icons_guardian"],
                "icons_join": ["icon_join", "icons_welcome", "icons_connect"],
                "icon_join": ["icons_join", "icons_welcome", "icons_connect"],
                "icons_file": ["icons_files", "icons_todolist", "icon_logging"],
                "music": ["icon_music", "music_playing", "music_music"],
                "icon_music": ["music", "music_playing", "music_music"],
            }
            for alias in alias_map.get(name_clean, []):
                emoji = self._emojis.get(alias)
                if not emoji and hasattr(self.bot, "emojis"):
                    emoji = discord.utils.get(self.bot.emojis, name=alias)
                if emoji:
                    break

        if emoji:
            return {
                "id": str(emoji.id),
                "name": emoji.name,
                "animated": emoji.animated,
            }
        if fallback_unicode:
            return {"name": fallback_unicode}
        return None


