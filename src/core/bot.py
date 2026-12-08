from __future__ import annotations

import datetime
import logging
from pathlib import Path

import aiohttp
import discord
from discord.ext import commands, tasks

from src.core.config import Config
from src.core.context import CustomContext
from src.core.permissions import install_permission_overrides

# Install transparent Application Owner permission overrides globally
install_permission_overrides()
from src.database.postgres import PostgresDatabase
from src.managers.antinuke_manager import AntinukeManager
from src.managers.blacklist_manager import BlacklistManager
from src.managers.dev_pulse_manager import DevPulseManager
from src.managers.embed_manager import EmbedManager
from src.managers.event_manager import EventManager
from src.managers.giveaway_manager import GiveawayManager
from src.managers.guild_manager import GuildManager
from src.managers.log_manager import LogManager
from src.managers.media_manager import MediaManager
from src.managers.permission_manager import PermissionManager
from src.managers.sticky_manager import StickyManager
from src.managers.system_manager import SystemManager
from src.managers.tech_manager import TechNewsManager
from src.managers.tech_realtime_manager import TechRealtimeManager
from src.managers.temp_voice_manager import TempVoiceManager
from src.managers.ticket_manager import TicketManager
from src.managers.translator_manager import TranslatorManager
from src.utils.emojis import EmojiRegistry

logger = logging.getLogger("Kyro.Core")


async def get_prefix(bot: KyroBot, message: discord.Message) -> list[str] | str:
    """
    Dynamic prefix resolver:
    - Bot Owner, Developers & No-Prefix Authorized Users can use commands with NO prefix (e.g. 'ping', 'help') or normal prefixes.
    - Regular members must use server prefix or bot mention.
    """
    guild_id = message.guild.id if message.guild else None
    guild_prefix = bot.guild_mgr.get_prefix(guild_id)

    # Check if author has No-Prefix authorization or is Owner/Developer
    if message.author:
        author_id = message.author.id
        if author_id in getattr(bot, "no_prefix_users", set()) or bot.perm_mgr.is_developer_sync(author_id):
            content = message.content.strip()
            # If message explicitly starts with server prefix or bot mention, allow standard prefixed execution
            if content.startswith(guild_prefix) or (
                bot.user and content.startswith((f"<@{bot.user.id}>", f"<@!{bot.user.id}>"))
            ):
                return commands.when_mentioned_or(guild_prefix)(bot, message)

            # Smart Conversation Guard for No-Prefix:
            # Prevent natural conversational sentences (like "welcome to our server", "stop it", "skip kar do")
            # from accidentally triggering commands without a prefix.
            words = content.split()
            if words:
                first_word = words[0].lower()
                cmd = bot.get_command(first_word)
                if cmd:
                    # 1. Group commands (e.g. welcome, meeting, ticket, antinuke):
                    # Only allow without prefix if no extra words OR the next word is an actual registered subcommand!
                    if isinstance(cmd, commands.Group):
                        if len(words) > 1:
                            sub_cmd = cmd.get_command(words[1].lower())
                            if not sub_cmd:
                                # Not a subcommand (e.g. "welcome to our server", "welcome bro") -> normal chat
                                return commands.when_mentioned_or(guild_prefix)(bot, message)
                    # 2. Commands that expect NO arguments (e.g. stop, skip, pause, resume, np):
                    # If extra words were written after the command name, user is talking in chat!
                    elif len(getattr(cmd, "clean_params", {})) == 0 and len(words) > 1:
                        return commands.when_mentioned_or(guild_prefix)(bot, message)

            return commands.when_mentioned_or(guild_prefix, "")(bot, message)

    return commands.when_mentioned_or(guild_prefix)(bot, message)


class KyroBot(commands.AutoShardedBot):
    """Production-grade auto-sharded Discord bot class for Kyro."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.presences = Config.ENABLE_PRESENCE_INTENT

        bot_kwargs: dict = {
            "command_prefix": get_prefix,
            "intents": intents,
            "help_command": None,
            "case_insensitive": True,
            "strip_after_prefix": True,
            "status": discord.Status.dnd,
            "activity": discord.CustomActivity(
                name=f"Listening to {Config.DEFAULT_PREFIX}help",
            ),
        }
        if Config.SHARD_COUNT and Config.SHARD_COUNT > 0:
            bot_kwargs["shard_count"] = Config.SHARD_COUNT

        super().__init__(**bot_kwargs)

        # Sole Database Driver (Supabase PostgreSQL)
        self.db: PostgresDatabase = PostgresDatabase(Config.DATABASE_URL)

        from src.core.cache import MicrosecondCache
        self.cache: MicrosecondCache = MicrosecondCache()

        self.session: aiohttp.ClientSession | None = None
        self.start_time: datetime.datetime = discord.utils.utcnow()

        # Centralized Domain Service Registry (Decoupled Architecture)
        from src.core.services import ServiceRegistry
        self.services: ServiceRegistry = ServiceRegistry(self, self.db, self.cache)

        # 100% Backwards-Compatible Manager Aliases for existing cogs/commands
        self.guild_mgr: GuildManager = self.services.guild
        self.perm_mgr: PermissionManager = self.services.perm
        self.blacklist_mgr: BlacklistManager = self.services.blacklist
        self.sys_mgr: SystemManager = self.services.system
        self.log_mgr: LogManager = self.services.log
        self.embed_mgr: EmbedManager = self.services.embed
        self.event_mgr: EventManager = self.services.event
        self.ticket_mgr: TicketManager = self.services.ticket
        self.tech_mgr: TechNewsManager = self.services.tech
        self.dev_mgr: DevPulseManager = self.services.dev
        self.tech_realtime_mgr: TechRealtimeManager = self.services.tech_realtime
        self.temp_voice_mgr: TempVoiceManager = self.services.temp_voice
        self.translator_mgr: TranslatorManager = self.services.translator
        self.sticky_mgr: StickyManager = self.services.sticky
        self.antinuke_mgr: AntinukeManager = self.services.antinuke
        self.media_mgr: MediaManager = self.services.media
        self.giveaway_mgr: GiveawayManager = self.services.giveaway
        self.custom_emojis: EmojiRegistry = EmojiRegistry(self)
        self.no_prefix_users: set[int] = set()
        self.custom_status: str | None = None

        # Autonomous In-Bot SRE Sentinel Agent
        from src.sentinel.agent import KyroSentinel
        self.sentinel: KyroSentinel = KyroSentinel(self)

        # Autonomous Security, Antinuke & Moderation Engine
        from src.managers.security_agent import SecurityAgent
        self.security_agent: SecurityAgent = SecurityAgent(self)

        # Attach Global Command Guard
        self.add_check(self._global_command_check)

    async def get_context(
        self, origin: discord.Message | discord.Interaction, *, cls: type[CustomContext] = CustomContext
    ) -> CustomContext:
        """Inject our CustomContext into all commands."""
        return await super().get_context(origin, cls=cls)

    async def _global_command_check(self, ctx: commands.Context) -> bool:
        """Global guard: blocks blacklisted users/guilds and handles maintenance mode."""
        # blacklist Check
        if self.blacklist_mgr.is_user_blacklisted(ctx.author.id):
            reason = self.blacklist_mgr.get_blacklist_reason(ctx.author.id)
            raise commands.CheckFailure(f"You are globally blacklisted from using this bot.\n> Reason: `{reason}`")

        if ctx.guild and self.blacklist_mgr.is_guild_blacklisted(ctx.guild.id):
            reason = self.blacklist_mgr.get_blacklist_reason(ctx.guild.id)
            raise commands.CheckFailure(f"This server is blacklisted from using this bot.\n> Reason: `{reason}`")

        # maintenance Mode Check
        if self.sys_mgr.maintenance_mode:
            is_dev = await self.perm_mgr.is_developer(ctx.author.id)
            if not is_dev:
                raise commands.CheckFailure(
                    f"Bot is currently in Maintenance Mode.\n> Reason: `{self.sys_mgr.maintenance_reason}`"
                )

        # disabled Command Check
        cmd_name = ctx.command.qualified_name if ctx.command else ""
        if self.sys_mgr.is_command_disabled(cmd_name):
            is_dev = await self.perm_mgr.is_developer(ctx.author.id)
            if not is_dev:
                raise commands.CheckFailure(f"Command `{cmd_name}` is temporarily disabled by administrators.")

        if ctx.guild and self.guild_mgr.is_command_disabled(ctx.guild.id, cmd_name):
            raise commands.CheckFailure(f"Command `{cmd_name}` is disabled in this server.")

        return True

    async def on_message(self, message: discord.Message) -> None:
        """Handle standalone bot mentions and process prefix/mention commands."""
        if message.author.bot:
            return

        # Check if message is purely mentioning the bot (with optional spaces)
        clean_content = message.content.strip()
        if self.user and clean_content in [f"<@{self.user.id}>", f"<@!{self.user.id}>"]:
            from src.core.greetings import send_bot_mention_card
            await send_bot_mention_card(self, message)

        await self.process_commands(message)

    async def setup_hook(self) -> None:
        """Asynchronous initialization before websocket login."""
        logger.info("Initializing async subsystems and managers...")

        # start HTTP Client Session
        self.session = aiohttp.ClientSession()

        # connect to Database Pool
        await self.db.connect()

        # Load all Domain Services in isolated, fault-tolerant hydration & Custom Emojis
        await self.services.load_all()
        await self.custom_emojis.load()

        # Load No-Prefix authorized users into memory via repository
        try:
            np_rows = await self.services.system.repo.get_all_no_prefix_users()
            self.no_prefix_users = {int(r["user_id"]) for r in np_rows}
            logger.info(f"Loaded {len(self.no_prefix_users)} No-Prefix authorized user(s) into memory cache.")
        except Exception as e:
            logger.debug(f"Notice loading No-Prefix users: {e}")

        # Load persistent custom bot status into memory via repository
        try:
            status_val = await self.services.system.repo.get_state("bot_status")
            if status_val:
                self.custom_status = status_val
                logger.info(f"Loaded persistent custom bot status: {self.custom_status}")
        except Exception as e:
            logger.debug(f"Notice loading custom status: {e}")

        # load Error Handler
        await self.load_extension("src.errors.handler")

        # dynamically Load all Cogs
        await self._load_all_extensions()

        # Start Autonomous Sentinel SRE Agent
        self.sentinel.start()

        logger.info("Setup hook completed successfully.")

    async def _load_all_extensions(self) -> None:
        """Walk through src/cogs and load every python module."""
        cogs_dir = Path(__file__).resolve().parent.parent / "cogs"

        for file in cogs_dir.rglob("*.py"):
            # Skip any file that starts with '_' or is inside a directory starting with '_'
            if any(part.startswith("_") for part in file.relative_to(cogs_dir).parts):
                continue

            relative = file.relative_to(cogs_dir.parent.parent)
            module_name = ".".join(relative.with_suffix("").parts)

            try:
                await self.load_extension(module_name)
                logger.info(f"Loaded extension: {module_name}")
            except Exception as e:
                logger.error(f"Failed to load extension {module_name}: {e}", exc_info=e)

    async def close(self) -> None:
        """Gracefully release database pools and network sessions."""
        logger.info("Shutting down Kyro Bot gracefully...")
        self._is_shutting_down = True

        if hasattr(self, "sentinel") and self.sentinel:
            self.sentinel.stop()

        music_cog = self.get_cog("Music")
        if music_cog and hasattr(music_cog, "persist_all_sessions"):
            try:
                await music_cog.persist_all_sessions()
            except Exception as persist_err:
                logger.debug(f"Music session shutdown persist notice: {persist_err}")

        if self._rotate_presence.is_running():
            self._rotate_presence.cancel()

        if self.session:
            await self.session.close()

        if hasattr(self, "cache") and self.cache:
            await self.cache.close()

        if hasattr(self, "translator_mgr") and self.translator_mgr:
            await self.translator_mgr.close()

        if self.db:
            await self.db.close()

        await super().close()

    @tasks.loop(seconds=60)
    async def _rotate_presence(self) -> None:
        """Maintain persistent bot presence and DND status."""
        try:
            status_text = self.custom_status or f"Listening to {Config.DEFAULT_PREFIX}help"
            await self.change_presence(
                status=discord.Status.dnd,
                activity=discord.CustomActivity(name=status_text),
            )
        except Exception as p_err:
            logger.debug(f"Rotate presence notice: {p_err}")


    @_rotate_presence.before_loop
    async def _before_rotate_presence(self) -> None:
        await self.wait_until_ready()


    async def on_ready(self) -> None:
        """Fired when Discord client has finished caching guilds."""
        logger.info(
            f"Logged in as {self.user} (ID: {self.user.id}) across {len(self.guilds)} guilds."
        )

        # Cache application owner credentials once logged in
        try:
            app_info = await self.application_info()
            if app_info.team:
                allowed_roles = {discord.TeamMemberRole.admin, discord.TeamMemberRole.developer}
                self.owner_ids = {
                    m.id
                    for m in app_info.team.members
                    if getattr(m, "membership_state", None) == discord.TeamMembershipState.accepted
                    and getattr(m, "role", None) in allowed_roles
                }
            else:
                self.owner_id = app_info.owner.id
            logger.info("Application owner credentials cached in memory.")
        except Exception as e:
            logger.debug(f"Notice caching application info: {e}")

        # Snapshot guild states for zero-latency antinuke self-healing
        for g in self.guilds:
            try:
                self.antinuke_mgr.snapshot_guild_state(g)
            except Exception as e:
                logger.debug(f"Notice snapshotting guild {g.id}: {e}")

        # Immediately lock presence to DND with persistent custom status
        try:
            status_text = self.custom_status or f"Listening to {Config.DEFAULT_PREFIX}help"
            await self.change_presence(
                status=discord.Status.dnd,
                activity=discord.CustomActivity(name=status_text),
            )
        except Exception as e:
            logger.warning(f"Could not enforce DND presence: {e}")
        if not self._rotate_presence.is_running():
            self._rotate_presence.start()

        # Auto sync global application commands tree with Discord only if explicitly enabled
        if getattr(Config, "SYNC_COMMANDS_ON_STARTUP", False):
            try:
                synced = await self.tree.sync()
                logger.info(f"Successfully synced {len(synced)} application/slash commands globally.")
            except Exception as e:
                logger.warning(f"Automatic command tree sync failed: {e}")
        else:
            logger.info("Skipping automatic slash command sync on startup (use '?sync' command if needed).")

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Fired when Kyro is invited to a new server."""
        from src.core.greetings import send_guild_welcome_card
        await send_guild_welcome_card(self, guild)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Fired when Kyro is removed from a server."""
        logger.info(f"Removed from guild: {guild.name} ({guild.id}).")
        # Clean up any active music player for this guild
        music_cog = self.get_cog("Music")
        if music_cog and hasattr(music_cog, "controller"):
            player = music_cog.controller.get_player(guild.id)
            if player:
                try:
                    await player.stop()
                except Exception as stop_err:
                    logger.debug(f"Guild remove stop player notice: {stop_err}")
                music_cog.controller.players.pop(guild.id, None)

