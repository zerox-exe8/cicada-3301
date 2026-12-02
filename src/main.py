from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

# Ensure project root is in sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

# Ensure static FFmpeg binaries are registered on PATH
try:
    import static_ffmpeg
    static_ffmpeg.add_paths()
except Exception as ffmpeg_err:
    # static_ffmpeg is optional when system ffmpeg is installed
    logging.getLogger("Kyro.Boot").debug(f"static_ffmpeg notice: {ffmpeg_err}")

import discord
import discord.opus

from src.core.bot import KyroBot
from src.core.config import Config
from src.core.server import HealthServer
from src.utils.logger import setup_logger

logger = setup_logger("Kyro")

# Ensure Opus library is loaded across Windows, Linux, and Cloud Hosting
if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
    try:
        os.add_dll_directory(str(BASE_DIR))
    except Exception as dll_err:
        logger.debug(f"add_dll_directory notice: {dll_err}")

if not discord.opus.is_loaded():
    possible_opus_paths = [
        str(BASE_DIR / "opus.dll"),
        str(BASE_DIR / "libopus.so.0"),
        str(BASE_DIR / "libopus.so"),
        "/usr/lib/x86_64-linux-gnu/libopus.so.0",
        "/usr/lib/x86_64-linux-gnu/libopus.so",
        "/usr/lib/libopus.so.0",
        "/usr/lib64/libopus.so.0",
        "/usr/local/lib/libopus.so.0",
        "opus.dll",
        "libopus.so.0",
        "libopus.so",
        "libopus-0.dll",
    ]
    import ctypes.util
    opus_lib = ctypes.util.find_library("opus")
    if opus_lib:
        possible_opus_paths.insert(0, opus_lib)

    for target in possible_opus_paths:
        try:
            discord.opus.load_opus(target)
            if discord.opus.is_loaded():
                logger.info(f"Loaded Opus library from: {target}")
                break
        except Exception as e:
            logger.debug(f"Notice loading {target}: {e}")

    if discord.opus.is_loaded():
        logger.info("Discord Opus voice engine is fully loaded & active.")
    else:
        logger.warning("Discord Opus library could not be loaded automatically.")

active_bot: KyroBot | None = None


def get_current_bot() -> KyroBot | None:
    return active_bot


async def run_bot_loop() -> int:
    """Run bot with smart exponential backoff for Cloudflare / Discord 429 rate limits."""
    global active_bot

    try:
        Config.validate()
    except ValueError as e:
        logger.critical(f"Configuration error: {e}")
        return 1

    delay = 15.0

    while True:
        try:
            bot = KyroBot()
            active_bot = bot
            logger.info(f"Connecting {Config.BOT_NAME} in [{Config.ENVIRONMENT.upper()}] mode to Discord Gateway...")
            async with bot:
                await bot.start(Config.TOKEN)
            delay = 15.0
            await asyncio.sleep(5)
        except discord.HTTPException as e:
            if e.status == 429:
                retry_after = getattr(e, "retry_after", None)
                response_text = getattr(e, "text", str(e))
                if retry_after is None and hasattr(e, "response") and e.response is not None:
                    retry_header = getattr(e.response, "headers", {}).get("Retry-After")
                    if retry_header:
                        try:
                            retry_after = float(retry_header)
                        except ValueError as v_err:
                            logger.debug(f"Retry-After parse notice: {v_err}")

                # Detect Cloudflare IP ban (HTML page returned instead of JSON)
                is_cloudflare_block = (
                    "<!doctype" in response_text.lower()
                    or "cloudflare" in response_text.lower()
                    or "access denied" in response_text.lower()
                )

                if is_cloudflare_block:
                    wait_time = 900.0  # 15 minutes — let Cloudflare IP ban expire
                    logger.warning(
                        f"Cloudflare IP block detected on Render shared IP. "
                        f"Cooling down for {wait_time/60:.0f} minutes before reconnecting..."
                    )
                else:
                    wait_time = max(retry_after if retry_after else delay, 45.0)
                    logger.warning(
                        f"Discord Gateway Rate Limit (429) active: {response_text}. "
                        f"Cooling down for {wait_time:.0f}s before reconnecting to allow Discord rate-limit window to reset..."
                    )

                await asyncio.sleep(wait_time)
                delay = min(max(delay * 2.0, wait_time), 900.0)
            else:
                logger.error(f"Discord HTTP Exception ({e.status}): {e}. Retrying in 15s...")
                await asyncio.sleep(15)
        except discord.LoginFailure as e:
            logger.critical(f"FATAL: Discord Login Failure (Invalid Token): {e}")
            return 1
        except (asyncio.CancelledError, KeyboardInterrupt):
            logger.info("Bot execution cancelled.")
            return 0
        except Exception as e:
            logger.error(f"Connection glitch: {e}. Retrying in 10s...", exc_info=e)
            await asyncio.sleep(10)
        finally:
            active_bot = None
    return 0


async def main() -> int:
    """Launch 24/7 Web Server and resilient bot loop."""
    # start Web Server first so Render Port Scan passes immediately (<1s)
    server = HealthServer(bot_getter=get_current_bot)
    await server.start()

    # run bot loop
    try:
        return await run_bot_loop()
    finally:
        await server.stop()


if __name__ == "__main__":
    exit_code = 0
    try:
        exit_code = asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot execution interrupted by user.")
    sys.exit(exit_code)
