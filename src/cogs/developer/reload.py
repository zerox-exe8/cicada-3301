from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from discord.ext import commands

from src.core.context import CustomContext
from src.managers.permission_manager import is_developer, is_owner
from src.utils.containers import KyroContainer, send_container_response

if TYPE_CHECKING:
    from src.core.bot import KyroBot

logger = logging.getLogger("Kyro.Developer.Reload")


class ReloadCog(commands.Cog, name="Developer-Reload"):
    """Live module hot-reloading and git sync."""
    category: str = "Developer"

    def __init__(self, bot: KyroBot) -> None:
        self.bot = bot
        self.root_dir = Path(__file__).resolve().parent.parent.parent.parent
        self.cogs_dir = self.root_dir / "src" / "cogs"

    def _discover_all_cogs(self) -> list[str]:
        """Discover all valid cog module strings from disk."""
        modules = []
        for file in self.cogs_dir.rglob("*.py"):
            if any(part.startswith("_") for part in file.relative_to(self.cogs_dir).parts):
                continue
            rel = file.relative_to(self.root_dir)
            mod = ".".join(rel.with_suffix("").parts)
            modules.append(mod)
        return modules

    async def _reload_or_load(self, ext: str) -> None:
        """Reload extension if already loaded, otherwise load it."""
        if ext in self.bot.extensions:
            await self.bot.reload_extension(ext)
        else:
            await self.bot.load_extension(ext)

    @commands.command(name="pull", aliases=["update"])
    @is_owner()
    async def git_pull(self, ctx: CustomContext) -> None:
        """
        Pull latest code from git remote using fast-forward only and hot-reload all changed cogs.
        Usage:
          ?pull
        """
        t_start = time.perf_counter()
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "git", "-C", str(self.root_dir), "pull", "--ff-only",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
            out_str = stdout.decode("utf-8", errors="replace").strip()
            err_str = stderr.decode("utf-8", errors="replace").strip()
            git_output = out_str or err_str or "No output from git"
        except asyncio.TimeoutError:
            if proc:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception as kill_err:
                    logger.debug(f"Git proc kill notice: {kill_err}")
            await ctx.send_error("Git pull timed out after 30s. Process terminated.")
            return
        except Exception as e:
            if proc:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception as kill_err:
                    logger.debug(f"Git proc kill notice: {kill_err}")
            await ctx.send_error(f"Git pull failed: `{e}`")
            return

        # Differential cog discovery: only reload cogs whose source files actually changed
        diff_exts: set[str] = set()
        try:
            diff_proc = await asyncio.create_subprocess_exec(
                "git", "-C", str(self.root_dir), "diff", "HEAD@{1}", "HEAD", "--name-only",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            diff_out, _ = await asyncio.wait_for(diff_proc.communicate(), timeout=5.0)
            changed_lines = diff_out.decode("utf-8", errors="replace").splitlines()
            for line in changed_lines:
                clean = line.strip().replace("\\", "/")
                if not clean.endswith(".py") or "src/cogs" not in clean:
                    continue
                p = Path(clean)
                rel = p.relative_to(Path("src/cogs"))
                cog_folder = rel.parts[0] if len(rel.parts) > 1 else ""
                if cog_folder:
                    folder_path = self.cogs_dir / cog_folder
                    for f in folder_path.rglob("*.py"):
                        if any(part.startswith("_") for part in f.relative_to(self.cogs_dir).parts):
                            continue
                        f_rel = f.relative_to(self.root_dir)
                        diff_exts.add(".".join(f_rel.with_suffix("").parts))
                else:
                    if not p.name.startswith("_"):
                        f_rel = p.relative_to(self.root_dir)
                        diff_exts.add(".".join(f_rel.with_suffix("").parts))
        except Exception:
            diff_exts = set()

        if diff_exts:
            target_exts = list(diff_exts)
        else:
            target_exts = self._discover_all_cogs()
            # If full reload, protect music if players are actively streaming
            music_cog = self.bot.get_cog("Music")
            if music_cog and hasattr(music_cog, "controller"):
                has_active = any(getattr(p, "playing", False) for p in music_cog.controller.players.values())
                if has_active and "src.cogs.music.music" in target_exts:
                    target_exts.remove("src.cogs.music.music")

        self_ext = "src.cogs.developer.reload"
        if self_ext in target_exts:
            target_exts.remove(self_ext)
            target_exts.append(self_ext)

        reloaded = []
        failed = []
        for ext in target_exts:
            try:
                await self._reload_or_load(ext)
                reloaded.append(ext.split(".")[-1])
            except Exception as e:
                failed.append(f"{ext.split('.')[-1]}: {e}")

        t_dur = (time.perf_counter() - t_start) * 1000

        info = [
            f"git:      {git_output.splitlines()[-1] if git_output.splitlines() else git_output}",
            f"reloaded: {len(reloaded)} cogs",
            f"failed:   {len(failed)}",
        ]
        if failed:
            info.append("errors:")
            for f in failed[:3]:
                info.append(f"  - {f}")

        container = KyroContainer(accent_color=None)
        container.add_section(content="```yaml\n" + "\n".join(info) + "\n```")
        container.add_separator(divider=True)
        container.add_text(f"-# {t_dur:.1f}ms • pull & reload")
        await send_container_response(ctx, container)

    @commands.command(name="reload", aliases=["rl", "re"])
    @is_developer()
    async def reload_module(self, ctx: CustomContext, *, module_name: Optional[str] = None) -> None:
        """
        Hot-reload cogs without restarting the bot.
        Usage:
          ?reload           -> Reloads all cogs on disk
          ?reload music     -> Reloads the music module
          ?reload general   -> Reloads all general category cogs
        """
        t_start = time.perf_counter()
        try:
            target = (module_name or "").strip().lower()

            if target in ("pull", "git"):
                if not await self.bot.is_owner(ctx.author):
                    await ctx.send_error("Permission Denied", "Only the bot owner can pull updates from Git.")
                    return
                await self.git_pull(ctx)
                return

            if not target or target in ("all", "*", "everything"):
                all_exts = self._discover_all_cogs()
                self_ext = "src.cogs.developer.reload"
                if self_ext in all_exts:
                    all_exts.remove(self_ext)
                    all_exts.append(self_ext)

                reloaded = []
                failed = []

                reloaded_exts: list[str] = []
                for ext in all_exts:
                    try:
                        await self._reload_or_load(ext)
                        reloaded.append(ext.split(".")[-1])
                        reloaded_exts.append(ext)
                    except Exception as e:
                        failed.append(f"{ext.split('.')[-1]}: {e}")

                t_dur = (time.perf_counter() - t_start) * 1000

                # summarize cogs by category
                cats: dict[str, int] = {}
                for ext in reloaded_exts:
                    parts = ext.split(".")
                    cat = parts[2].title() if len(parts) > 2 else "Core"
                    cats[cat] = cats.get(cat, 0) + 1
                cat_summary = ", ".join(f"{k} ({v})" for k, v in sorted(cats.items()))

                if not failed:
                    matrix = [
                        "================ [ EXTENSION HOT-RELOAD ] ================",
                        "STATE         SYNCED (100% Operational)",
                        f"LATENCY       {t_dur:.1f}ms",
                        f"EXTENSIONS    {len(reloaded)} / {len(all_exts)} cogs live (0 faults)",
                        f"CATEGORIES    {cat_summary}",
                        "=========================================================",
                    ]
                else:
                    matrix = [
                        "================ [ EXTENSION HOT-RELOAD ] ================",
                        f"STATE         PARTIAL ({len(failed)} Faults)",
                        f"LATENCY       {t_dur:.1f}ms",
                        f"RELOADED      {len(reloaded)} / {len(all_exts)} cogs live",
                        "FAULTS:",
                    ]
                    for f in failed[:5]:
                        matrix.append(f"  - {f}")
                    matrix.append("=========================================================")

                container = KyroContainer(accent_color=None)
                container.add_section(content="```yaml\n" + "\n".join(matrix) + "\n```")
                container.add_separator(divider=True)
                container.add_text(f"-# hot-reload synchronized • {len(reloaded)} cogs fresh")
                await send_container_response(ctx, container)
                return

            # specific cog or category target
            discovered = self._discover_all_cogs()
            matching_exts = []
            for ext in discovered:
                if ext.lower().endswith(f".{target}") or ext.lower().endswith(f"._{target}"):
                    matching_exts.append(ext)
                elif f".{target}." in ext.lower():
                    matching_exts.append(ext)
                elif ext.lower() == target:
                    matching_exts.append(ext)

            if not matching_exts:
                available = sorted({e.split(".")[-1] for e in discovered})
                container = KyroContainer(accent_color=None)
                container.add_section(content=f"```yaml\nerror: module '{target}' not found\navailable: [{', '.join(available[:15])}...]\n```")
                container.add_separator(divider=True)
                container.add_text("-# use ?reload to reload all cogs")
                await send_container_response(ctx, container)
                return

            reloaded = []
            failed = []
            for ext in matching_exts:
                try:
                    await self._reload_or_load(ext)
                    reloaded.append(ext.split(".")[-1])
                except Exception as e:
                    failed.append(f"{ext.split('.')[-1]}: {e}")

            t_dur = (time.perf_counter() - t_start) * 1000
            info = [
                f"reloaded: {', '.join(reloaded) if reloaded else 'none'}",
                f"failed:   {len(failed)}",
            ]
            if failed:
                info.append("errors:")
                for f in failed[:3]:
                    info.append(f"  - {f}")

            container = KyroContainer(accent_color=None)
            container.add_section(content="```yaml\n" + "\n".join(info) + "\n```")
            container.add_separator(divider=True)
            container.add_text(f"-# {t_dur:.1f}ms")
            await send_container_response(ctx, container)

        except Exception as e:
            await ctx.send_error(f"Reload error: `{e}`")


async def setup(bot: KyroBot) -> None:
    await bot.add_cog(ReloadCog(bot))


