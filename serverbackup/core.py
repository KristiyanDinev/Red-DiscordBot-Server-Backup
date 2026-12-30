"""Red cog: commands, permission checks, confirmation and private delivery."""

from __future__ import annotations

import asyncio
import io
import logging
import re
from typing import Any

import discord
from redbot.core import app_commands, commands
from redbot.core.bot import Red

from .backup import (
    BackupValidationError,
    GuildBackup,
    GuildRestorer,
    RestoreSummary,
    build_preview,
    export_guild,
    load_backup,
    serialize_backup,
)

log = logging.getLogger("red.serverbackup")

MAX_UPLOAD_BYTES = 30 * 1024 * 1024
BOT_NEEDS_ADMIN = (
    "I need the **Administrator** permission to restore. Without it Discord won't let me "
    "reproduce permission overwrites faithfully."
)
NOT_ALLOWED = "Only the server owner or an Administrator can use this."


def is_owner_or_admin(member: discord.Member) -> bool:
    """Stricter than Red's checks: bot owners and Permissions-cog rules don't count."""
    return member.id == member.guild.owner_id or member.guild_permissions.administrator


async def send_private(
    user: discord.abc.User,
    interaction: discord.Interaction | None,
    content: str,
    attachment: tuple[str, bytes] | None = None,
) -> str | None:
    """Send ephemerally while the interaction lives, otherwise by DM.

    ``ctx.send`` is not used because it falls back to a public channel message
    once an interaction expires. Returns "ephemeral", "dm" or None.
    """

    def extra() -> dict[str, Any]:
        kwargs: dict[str, Any] = {"allowed_mentions": discord.AllowedMentions.none()}
        if attachment:  # a discord.File can only be sent once, so build one per try
            kwargs["file"] = discord.File(io.BytesIO(attachment[1]), filename=attachment[0])
        return kwargs

    if interaction is not None and not interaction.is_expired():
        try:
            await interaction.followup.send(content[:2000], ephemeral=True, **extra())
            return "ephemeral"
        except discord.HTTPException:
            log.warning("Ephemeral reply failed; trying DM", exc_info=True)
    try:
        await user.send(content[:2000], **extra())
        return "dm"
    except discord.HTTPException:
        return None


class ConfirmView(discord.ui.View):
    def __init__(self, cog: ServerBackup, ctx: commands.Context, backup: GuildBackup) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.ctx = ctx
        self.backup = backup
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message("This isn't your restore.", ephemeral=True)
        return False

    def close(self) -> None:
        self.stop()
        self.cog.views.discard(self)

    @discord.ui.button(label="Confirm restore", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.is_finished():
            return
        self.close()  # before awaiting, so a double click cannot start two runs
        await interaction.response.edit_message(view=None)
        await self.cog.run_restore(self.ctx, self.backup, interaction)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.close()
        await interaction.response.edit_message(content="Restore cancelled.", view=None)

    async def on_timeout(self) -> None:
        self.cog.views.discard(self)
        if self.message:
            try:
                await self.message.edit(content="Confirmation expired. Nothing changed.", view=None)
            except discord.HTTPException:
                pass


class ServerBackup(commands.Cog):
    """Back up and restore a server's roles, channels and settings."""

    __version__ = "1.0.0"
    restore_delay = 0.7  # seconds between writes

    def __init__(self, bot: Red) -> None:
        super().__init__()
        self.bot = bot
        self.views: set[ConfirmView] = set()
        self._running: dict[int, GuildRestorer | None] = {}
        self._unloading = False

    async def cog_unload(self) -> None:
        self._unloading = True
        for view in list(self.views):
            view.close()
        for restorer in self._running.values():
            if restorer:
                restorer.stop()

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        """This cog stores no user data."""

    def format_help_for_context(self, ctx: commands.Context) -> str:
        return f"{super().format_help_for_context(ctx)}\n\nVersion: {self.__version__}"

    @commands.hybrid_command(name="backup-create")
    @commands.guild_only()
    @commands.guildowner_or_permissions(administrator=True)
    @commands.cooldown(1, 30, commands.BucketType.guild)
    @app_commands.default_permissions(administrator=True)
    async def backup_create(self, ctx: commands.Context) -> None:
        """Export this server's structure as a JSON file."""
        guild = ctx.guild
        assert guild is not None
        if not is_owner_or_admin(ctx.author):
            await ctx.send(NOT_ALLOWED, ephemeral=True)
            return
        await ctx.defer(ephemeral=True)

        limit = (
            guild.filesize_limit if ctx.interaction else discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES
        )
        try:
            data, backup = serialize_backup(await export_guild(guild), limit)
        except ValueError as exc:
            log.exception("Export failed for guild %s", guild.id)
            await ctx.send(f"Backup failed: {str(exc)[:1500]}", ephemeral=True)
            return

        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", guild.name).strip("-")[:40] or "server"
        filename = f"backup-{slug}-{backup.metadata.exported_at:%Y%m%d-%H%M%S}.json"
        sent = await send_private(
            ctx.author,
            ctx.interaction,
            f"✅ {len(backup.roles)} roles, {len(backup.categories)} categories, "
            f"{len(backup.channels)} channels. Keep this file private: it lists private "
            "channel names and permissions.",
            (filename, data),
        )
        if sent is None:
            await ctx.send("I couldn't DM you. Enable DMs from this server, or use the slash command.")
        elif ctx.interaction is None:
            await ctx.send("I sent the backup to your DMs.")

    @commands.hybrid_command(name="backup-restore")
    @commands.guild_only()
    @commands.guildowner_or_permissions(administrator=True)
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        attachment="JSON file made by backup-create",
        confirm="True = skip the button (it still appears for Community downgrades)",
    )
    async def backup_restore(
        self, ctx: commands.Context, attachment: discord.Attachment, confirm: bool = False
    ) -> None:
        """Restore server structure from a backup file."""
        guild = ctx.guild
        assert guild is not None
        if not is_owner_or_admin(ctx.author):
            await ctx.send(NOT_ALLOWED, ephemeral=True)
            return
        await ctx.defer(ephemeral=True)

        if attachment.size > MAX_UPLOAD_BYTES:
            await ctx.send("That file is too large.", ephemeral=True)
            return
        try:
            backup = await asyncio.to_thread(load_backup, await attachment.read())
        except BackupValidationError as exc:
            await ctx.send(f"❌ Invalid backup: {str(exc)[:1500]}", ephemeral=True)
            return

        me = await guild.fetch_member(guild.me.id)
        if not me.guild_permissions.administrator:
            await ctx.send(BOT_NEEDS_ADMIN, ephemeral=True)
            return

        preview = build_preview(backup, guild, ctx.author)[:1900]
        quiet = discord.AllowedMentions.none()
        downgrade = backup.metadata.is_community and "COMMUNITY" not in guild.features
        if confirm and not downgrade:
            await ctx.send(preview, ephemeral=True, allowed_mentions=quiet)
            await self.run_restore(ctx, backup, ctx.interaction)
            return

        view = ConfirmView(self, ctx, backup)
        self.views.add(view)
        view.message = await ctx.send(preview, view=view, ephemeral=True, allowed_mentions=quiet)

    async def run_restore(
        self,
        ctx: commands.Context,
        backup: GuildBackup,
        interaction: discord.Interaction | None,
    ) -> None:
        """Re-check permissions, take the per-server lock and restore."""
        guild = ctx.guild
        assert guild is not None

        async def tell(message: str) -> None:
            if interaction is None:  # prefix command: nothing sensitive in these notes
                await ctx.send(message)
            else:
                await send_private(ctx.author, interaction, message)

        if guild.id in self._running:
            await tell("A restore is already running here.")
            return
        self._running[guild.id] = None  # no await between the check and this line
        try:
            me = await guild.fetch_member(guild.me.id)
            invoker = await guild.fetch_member(ctx.author.id)
            if not is_owner_or_admin(invoker):
                await tell("You are no longer an Administrator.")
                return
            if not me.guild_permissions.administrator:
                await tell(BOT_NEEDS_ADMIN)
                return

            await tell(
                "⏳ Restoring. This can take several minutes. The report will reach you "
                "here or by DM."
            )
            if self._unloading:
                return
            restorer = GuildRestorer(guild, backup, me=me, invoker=invoker)
            restorer.pacer.delay = self.restore_delay
            self._running[guild.id] = restorer
            try:
                await restorer.run()
            except Exception:
                log.exception("Restore crashed in guild %s", guild.id)
                restorer.summary.failed.append("Stopped on an unexpected error; see the bot logs.")
            await self._report(ctx, interaction, restorer.summary)
        except discord.HTTPException:
            log.exception("Could not start or report a restore in guild %s", guild.id)
        finally:
            self._running.pop(guild.id, None)

    async def _report(
        self,
        ctx: commands.Context,
        interaction: discord.Interaction | None,
        summary: RestoreSummary,
    ) -> None:
        assert ctx.guild is not None
        name = discord.utils.escape_markdown(ctx.guild.name)
        content = f"**Restore finished for {name}**\n{summary.counts()}"
        if summary.failed:
            content += "\nFirst failures:\n" + "\n".join(f"- {f[:200]}" for f in summary.failed[:5])
        report = ("restore-report.txt", summary.report().encode("utf-8"))
        sent = await send_private(ctx.author, interaction, content, report)
        if sent == "ephemeral":
            return
        if sent is None:
            log.warning("Could not deliver restore report:\n%s", summary.report())
        note = "Full report sent by DM." if sent else "I couldn't DM you; see the bot logs."
        try:  # counts only: this message is visible to the channel
            await ctx.channel.send(f"Restore finished. {summary.counts()}. {note}")
        except discord.HTTPException:
            pass
