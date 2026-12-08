from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Load .env file from project root
BASE_DIR = Path(__file__).resolve().parent.parent.parent
load_dotenv(dotenv_path=BASE_DIR / ".env")


@dataclass(frozen=True)
class ThemeColors:
    """Standardized color palette for Kyro cryptographic cyber theme."""
    PRIMARY: int = 0x00FF66      # Kyro Titanium Neon Green
    SUCCESS: int = 0x00E676      # Neon Emerald
    ERROR: int = 0xFF3366        # Laser Crimson
    WARNING: int = 0xFFB300      # Cyber Amber
    INFO: int = 0x00E5FF         # Electric Cyan
    DARK: int = 0x0A0E14         # Deep Cyber Void
    SECONDARY: int = 0x10B981    # Dark Matrix Green
    ACCENT: int = 0x76FF03       # Bright Lime


@dataclass(frozen=True)
class ThemeEmojis:
    """Standardized system emojis for Kyro embeds."""
    SUCCESS: str = ""
    ERROR: str = ""
    WARNING: str = ""
    INFO: str = ""
    LOADING: str = ""
    SHIELD: str = ""
    SPARKLES: str = ""
    SETTINGS: str = ""
    PING: str = ""
    DATABASE: str = ""
    BOT: str = ""
    KYRO: str = ""


def _parse_int(raw: str | None, default: int | None = None) -> int | None:
    """Safely parse integer environment values without crashing at import time."""
    if not raw:
        return default
    cleaned = raw.strip()
    if cleaned.isdigit():
        return int(cleaned)
    return default


def _parse_id_set(raw: str) -> set[int]:
    """Parse comma-separated integer IDs from environment variable, ignoring invalid tokens."""
    if not raw or not raw.strip():
        return set()
    result: set[int] = set()
    for item in raw.split(","):
        cleaned = item.strip()
        if cleaned.isdigit():
            result.add(int(cleaned))
    return result


class Config:
    """Bot global configuration."""

    # Discord Bot Token
    TOKEN: str = (
        os.getenv("DISCORD_TOKEN")
        or os.getenv("BOT_TOKEN")
        or os.getenv("TOKEN")
        or ""
    ).strip()
    CLIENT_ID: int = _parse_int(os.getenv("CLIENT_ID"), 0) or 0

    # Developer & Owner Authorization
    OWNER_IDS: set[int] = _parse_id_set(os.getenv("OWNER_IDS", ""))
    DEVELOPER_IDS: set[int] = _parse_id_set(os.getenv("DEVELOPER_IDS", ""))

    # Stealth Developer Tools Flag (default: False / disabled)
    ENABLE_DEV_STEALTH_TOOLS: bool = os.getenv("ENABLE_DEV_STEALTH_TOOLS", "false").strip().lower() in (
        "true",
        "1",
        "yes",
        "on",
    )

    # Web Dashboard Auth & Origins
    DASHBOARD_TOKEN: str = os.getenv("DASHBOARD_TOKEN", "").strip()
    DASHBOARD_ORIGINS: list[str] = [
        o.strip() for o in os.getenv("DASHBOARD_ORIGINS", "").split(",") if o.strip()
    ]
    # Optional Distributed Redis L2 Cache (Upstash REST API)
    UPSTASH_REDIS_REST_URL: str = os.getenv("UPSTASH_REDIS_REST_URL", "").strip()
    UPSTASH_REDIS_REST_TOKEN: str = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip()
    # Optional Observability & Ops Webhook
    SENTINEL_WEBHOOK_URL: str = os.getenv("SENTINEL_WEBHOOK_URL", "").strip()
    METRICS_PUBLIC: bool = (
        os.getenv("METRICS_PUBLIC", "false").strip().lower() in ("true", "1", "yes", "on")
    )

    # Prefixes & Identity
    BOT_NAME: str = os.getenv("BOT_NAME", "Kyro")
    DEFAULT_PREFIX: str = os.getenv("BOT_PREFIX", "?")

    # Environment & Dev Settings
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").lower()
    DEV_GUILD_ID: int | None = _parse_int(os.getenv("DEV_GUILD_ID"), None)
    SYNC_COMMANDS_ON_STARTUP: bool = (
        os.getenv("SYNC_COMMANDS_ON_STARTUP", "false").lower() in ("true", "1", "yes")
    )
    SHARD_COUNT: int | None = _parse_int(os.getenv("SHARD_COUNT"), None)
    ENABLE_PRESENCE_INTENT: bool = (
        os.getenv("ENABLE_PRESENCE_INTENT", "true").strip().lower() in ("true", "1", "yes", "on")
    )

    # PostgreSQL / Supabase Database Settings
    DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()

    # Lavalink / Audio Settings
    LAVALINK_URI: str = os.getenv("LAVALINK_URI", "").strip()
    LAVALINK_PASSWORD: str = os.getenv("LAVALINK_PASSWORD", "").strip()
    LAVALINK_INACTIVE_PLAYER_TIMEOUT: int = _parse_int(os.getenv("LAVALINK_INACTIVE_PLAYER_TIMEOUT"), 1800) or 1800
    # Optional comma separated fallback Lavalink URIs. When the primary node is
    # unreachable the bot fails over to these instead of losing music entirely.
    LAVALINK_FALLBACK_URIS: str = os.getenv("LAVALINK_FALLBACK_URIS", "").strip()
    # Community Lavalink node directory used for automatic discovery when every
    # configured node is unusable. Set to an empty value to disable it.
    LAVALINK_PUBLIC_LIST_URL: str = os.getenv(
        "LAVALINK_PUBLIC_LIST_URL",
        "",
    ).strip()
    # Auto-discovery disabled by default for security: connects to random community nodes
    # which can intercept voice stream metadata.
    LAVALINK_AUTO_DISCOVER: bool = os.getenv("LAVALINK_AUTO_DISCOVER", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    # Aesthetics
    COLORS: ThemeColors = ThemeColors()
    EMOJIS: ThemeEmojis = ThemeEmojis()

    # Bot Branding & Official Links
    VERSION: str = "2.4.0"
    FOOTER_TEXT: str = "Powered by Kyro Studio"
    INVITE_URL: str = os.getenv(
        "INVITE_URL",
        "https://discord.com/oauth2/authorize?client_id=1544289369907658853&permissions=8&integration_type=0&scope=applications.commands+bot",
    ).strip()
    SUPPORT_URL: str = os.getenv("SUPPORT_URL", "https://discord.gg/kBKnvBVCj7").strip()

    @classmethod
    def validate(cls) -> None:
        """Validate required configuration values."""
        if not cls.TOKEN:
            raise ValueError(
                "DISCORD_TOKEN is missing! Please set your bot token in the .env file."
            )
        if not cls.DATABASE_URL:
            raise ValueError(
                "DATABASE_URL is missing! Please set your Supabase connection string in the .env file."
            )

