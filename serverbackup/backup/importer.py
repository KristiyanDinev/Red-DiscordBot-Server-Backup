"""Restore a :class:`PrimaryBackup` or :class:`MediaPartBackup` into a guild.

Rules:
* Roles and channels are merged non-destructively (never deleted); matches are
  updated only where they differ.
* Existing custom emojis, stickers, and matched forum/media tags are deleted
  and recreated from scratch on a primary restore (unless ``include_media=False``
  or the backup has no media/forum settings).
* Continuation media parts (parts 2..N of a split backup) never delete anything
  and skip items already present by name, so they are safe to re-run.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

import aiohttp
import discord

from .schema import (
    STICKER_FORMAT_TO_EXT,
    BackupArchive,
    Channel,
    DeferredForumEmoji,
    DeferredRoleIcon,
    EmojiItem,
    EmojiRef,
    GuildBackup,
    MediaPart,
    MediaPartBackup,
    PrimaryBackup,
    Role,
    StickerItem,
)

log = logging.getLogger("red.serverbackup.importer")
T = TypeVar("T")

REASON = "Server structure restore"
COMMUNITY_FALLBACK = {"news": "text", "stage_voice": "voice", "forum": "text", "media": "text"}
TOPIC_KINDS = {"text", "news", "forum", "media"}
SLOWMODE_KINDS = {"text", "voice", "stage_voice", "forum", "media"}
VOICE_KINDS = {"voice", "stage_voice"}
DANGEROUS_PERMISSIONS = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "ban_members",
    "kick_members",
    "mention_everyone",
)
RECOVERABLE = (
    discord.DiscordException,
    aiohttp.ClientError,
    asyncio.TimeoutError,
    OSError,
    ValueError,
    TypeError,
)


class Stalled(discord.DiscordException):
    """A request waited too long, almost always on a long rate limit."""


class RestoreStopped(Exception):
    """The cog is unloading, so no further writes may start."""


@dataclass
class RestoreSummary:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    next_step: str | None = None

    def counts(self) -> str:
        return (
            f"Created: {len(self.created)} | Updated: {len(self.updated)} | "
            f"Deleted: {len(self.deleted)} | Skipped: {len(self.skipped)} | "
            f"Failed: {len(self.failed)}"
        )

    def report(self) -> str:
        sections = [self.counts()]
        if self.next_step:
            sections.append(f"\nNEXT STEP\n- {self.next_step}")
        for title in ("failed", "deleted", "skipped", "updated", "created"):
            entries: list[str] = getattr(self, title)
            if entries:
                sections.append(f"\n{title.upper()}\n" + "\n".join(f"- {e}" for e in entries))
        return "\n".join(sections)


class Pacer:
    """Spaces out mutations and retries transient failures.

    discord.py already honours per-route rate limit headers, but Red sets no
    upper bound on how long it sleeps. This adds a steady gap between writes,
    backoff for errors that reach the caller, and a ceiling on each wait.
    """

    def __init__(self, delay: float = 0.7, attempts: int = 4, max_wait: float = 120.0) -> None:
        self.delay = delay
        self.attempts = attempts
        self.max_wait = max_wait
        self.stopped = False
        self.can_abort: Callable[[], bool] = lambda: True

    async def _bounded(self, factory: Callable[[], Awaitable[T]]) -> T:
        task = asyncio.ensure_future(factory())
        while True:
            done, _ = await asyncio.wait({task}, timeout=self.max_wait)
            if done:
                return task.result()
            if self.can_abort():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                raise Stalled(f"no answer in {self.max_wait:.0f}s (long rate limit); re-run later")

    async def call(self, factory: Callable[[], Awaitable[T]], *, idempotent: bool) -> T:
        """Run ``factory()``. Creates are retried only on 429, to avoid duplicates."""
        attempt = 0
        while True:
            attempt += 1
            await asyncio.sleep(self.delay)
            if self.stopped:
                raise RestoreStopped
            try:
                return await self._bounded(factory)
            except discord.RateLimited as exc:
                if attempt >= self.attempts or exc.retry_after > self.max_wait:
                    raise
                await asyncio.sleep(exc.retry_after)
            except discord.HTTPException as exc:
                transient = exc.status == 429 or (idempotent and exc.status >= 500)
                if not transient or attempt >= self.attempts:
                    raise
                await asyncio.sleep(2**attempt + random.random())
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                if not idempotent or attempt >= self.attempts:
                    raise
                await asyncio.sleep(2**attempt + random.random())


def describe_error(exc: BaseException) -> str:
    if isinstance(exc, discord.RateLimited):
        return f"rate limited; Discord asks to wait {exc.retry_after:.0f}s. Re-run later"
    if isinstance(exc, discord.HTTPException):
        hints = {
            30005: "server role limit reached",
            30008: "server emoji limit reached",
            30013: "server channel limit reached",
            30018: "animated emoji limit reached",
            30039: "server sticker limit reached",
            50013: "missing permissions or role hierarchy",
            50035: "invalid value or unsupported setting",
            50046: "unsupported sticker or image format",
            60003: "the bot owner's account needs 2FA enabled",
        }
        detail = hints.get(exc.code, " ".join((exc.text or "").split())[:200])
        return f"HTTP {exc.status} (code {exc.code}): {detail}"
    return f"{type(exc).__name__}: {exc}"[:250]


def match_roles(saved: list[Role], live: list[discord.Role]) -> dict[str, discord.Role]:
    """Map backup role refs to existing roles. Each live role is claimed once."""
    default = next(r for r in live if r.is_default())
    pools: dict[tuple[str, bool], list[discord.Role]] = {}
    for role in sorted(live, reverse=True):
        if not role.is_default():
            pools.setdefault((role.name, role.managed), []).append(role)

    matches: dict[str, discord.Role] = {}
    for item in sorted(saved, key=lambda r: r.position, reverse=True):
        if item.is_default:
            matches[item.ref] = default
        elif pool := pools.get((item.name, item.is_managed)):
            matches[item.ref] = pool.pop(0)
    return matches


def match_channels(
    saved: list[Channel],
    live: Sequence[discord.abc.GuildChannel],
    categories: dict[str, discord.abc.GuildChannel],
    *,
    allow_fallback: bool,
) -> dict[str, discord.abc.GuildChannel]:
    """Map backup channel refs to existing channels: exact types first, then downgrades."""
    matches: dict[str, discord.abc.GuildChannel] = {}
    claimed: set[int] = set()
    for use_fallback in (False, True) if allow_fallback else (False,):
        for item in sorted(saved, key=lambda c: c.position):
            kind = COMMUNITY_FALLBACK.get(item.type) if use_fallback else item.type
            if item.ref in matches or kind is None:
                continue
            if item.category_ref is not None and item.category_ref not in categories:
                continue  # its category is new, so the channel cannot exist inside it
            parent = categories[item.category_ref].id if item.category_ref else None
            for channel in live:
                if (
                    channel.id not in claimed
                    and channel.name == item.name
                    and channel.type.name == kind
                    and getattr(channel, "category_id", None) == parent
                ):
                    matches[item.ref] = channel
                    claimed.add(channel.id)
                    break
    return matches


def build_preview(
    archive: BackupArchive,
    guild: discord.Guild,
    invoker: discord.Member,
    *,
    include_media: bool = True,
) -> str:
    """Human-readable dry run shown before the user confirms. Mutates nothing."""
    if isinstance(archive, MediaPartBackup):
        return _build_media_part_preview(archive.part, guild, include_media=include_media)
    return _build_primary_preview(archive, guild, invoker, include_media=include_media)


def _build_media_part_preview(
    part: MediaPart, guild: discord.Guild, *, include_media: bool
) -> str:
    source = discord.utils.escape_markdown(part.guild_name)
    lines: list[str] = [
        f"📦 **Continuation Media Pack (Part {part.part} of {part.total_parts})**",
        f"**Source:** {source}, exported {part.exported_at:%Y-%m-%d %H:%M} UTC",
    ]
    if include_media:
        lines.append(
            f"**Emojis in this part:** {len(part.emojis)} (slots: {guild.emoji_limit} static / "
            f"{guild.emoji_limit} animated)\n"
            f"**Stickers in this part:** {len(part.stickers)} (slots: {guild.sticker_limit})"
        )
    else:
        lines.append(
            "**Emojis & stickers:** skipped (`include_media=False`)."
        )
    extras: list[str] = []
    if part.role_icons:
        extras.append(f"{len(part.role_icons)} overflow role icon(s)")
    if part.deferred_forum_emojis:
        extras.append(f"{len(part.deferred_forum_emojis)} forum emoji link(s)")
    if extras:
        lines.append(f"**Additional updates:** {', '.join(extras)}")
    lines.append(
        "This is a continuation part: **nothing will be deleted**. "
        "Existing emojis or stickers with the same name are skipped."
    )
    return "\n\n".join(lines)


def _build_primary_preview(
    archive: PrimaryBackup,
    guild: discord.Guild,
    invoker: discord.Member,
    *,
    include_media: bool,
) -> str:
    backup = archive.backup
    community = "COMMUNITY" in guild.features
    roles = match_roles(backup.roles, list(guild.roles))
    live = list(guild.channels)
    categories = match_channels(backup.categories, live, {}, allow_fallback=False)
    channels = match_channels(backup.channels, live, categories, allow_fallback=not community)
    custom_roles = [r for r in backup.roles if not r.is_default and not r.is_managed]
    new_roles = sum(r.ref not in roles for r in custom_roles)
    total_channels = len(backup.categories) + len(backup.channels)
    matched_channels = len(categories) + len(channels)

    lines: list[str] = []
    if backup.metadata.is_community and not community:
        lines.append(
            "## ⚠️ COMMUNITY → NON-COMMUNITY RESTORE\n"
            "**The backup is from a Community server, but this server is not one.** "
            "Announcement, Stage, Forum and Media channels may be downgraded to plain "
            "text/voice channels or skipped. Rules and Community Updates channel links "
            "will be skipped. To keep them, cancel, enable Community in Server Settings, "
            "and run the restore again."
        )

    will_wipe_media = backup.media_included and include_media
    matched_forums_with_settings = sum(
        1
        for c in backup.channels
        if c.forum_settings is not None
        and c.ref in channels
        and channels[c.ref].type.name in ("forum", "media")
    )
    destructive_targets: list[str] = []
    if will_wipe_media:
        destructive_targets.append("custom emojis and stickers")
    if matched_forums_with_settings:
        destructive_targets.append(f"tags on {matched_forums_with_settings} matched forum/media channel(s)")
    if destructive_targets:
        lines.append(
            f"⚠️ **Recreated from scratch:** Existing {' and '.join(destructive_targets)} in this "
            "server will be **deleted first and recreated from the backup**. "
            "Roles and channels are never deleted."
        )

    elevated = [
        r.name
        for r in backup.roles
        if any(getattr(discord.Permissions(int(r.permissions)), p) for p in DANGEROUS_PERMISSIONS)
    ]
    if elevated:
        shown = discord.utils.escape_markdown(", ".join(elevated[:10]))[:400]
        more = f" (+{len(elevated) - 10} more)" if len(elevated) > 10 else ""
        lines.append(f"🔐 **Roles with powerful permissions:** {shown}{more}")
    if invoker.id != guild.owner_id:
        lines.append("Roles at or above your highest role will not be changed.")

    notes: list[str] = []
    gradient_count = sum(1 for r in backup.roles if r.secondary_color is not None)
    icon_count = sum(1 for r in backup.roles if r.icon_unicode or r.icon_asset)
    if gradient_count and "ENHANCED_ROLE_COLORS" not in guild.features:
        notes.append(f"{gradient_count} role gradient(s) will fall back to primary color (missing perk)")
    if icon_count and "ROLE_ICONS" not in guild.features:
        notes.append(f"{icon_count} role icon(s) will be skipped (needs Boost Tier 2 / ROLE_ICONS)")
    if notes:
        lines.append("ℹ️ " + "; ".join(notes) + ".")

    if backup.total_parts > 1:
        lines.append(
            f"📦 **Multi-part backup (Part 1 of {backup.total_parts}):** "
            f"After this finishes, run `/backup-restore` on Parts 2–{backup.total_parts} in order."
        )

    source = discord.utils.escape_markdown(backup.metadata.guild_name)
    legacy_tag = " (legacy v1.0)" if archive.legacy_v1 else ""
    forum_channels = sum(1 for c in backup.channels if c.forum_settings is not None)

    summary_lines = [
        f"**Source:** {source}{legacy_tag}, exported {backup.metadata.exported_at:%Y-%m-%d %H:%M} UTC",
        f"**Roles:** {new_roles} to create, {len(custom_roles) - new_roles} matched by name",
        f"**Channels and categories:** {total_channels - matched_channels} to create, "
        f"{matched_channels} matched"
        + (f" ({forum_channels} forum/media with tags & defaults)" if forum_channels else ""),
    ]

    if will_wipe_media:
        live_emojis = sum(1 for e in guild.emojis if not e.managed)
        live_stickers = len(guild.stickers)
        summary_lines.append(
            f"**Emojis:** {live_emojis} existing to delete, {len(backup.emojis)} to create in this part "
            f"(slots: {guild.emoji_limit} static / {guild.emoji_limit} animated)"
        )
        summary_lines.append(
            f"**Stickers:** {live_stickers} existing to delete, {len(backup.stickers)} to create in this part "
            f"(slots: {guild.sticker_limit})"
        )
    elif backup.media_included:
        summary_lines.append(
            "**Emojis & stickers:** skipped (`include_media=False`; existing items untouched)"
        )
    else:
        summary_lines.append("**Emojis & stickers:** not in this backup (existing items untouched)")

    summary_lines.append(
        "Matched roles/channels, @everyone and server settings are **overwritten** with backup values. "
        "Member-specific overwrites are not in backups."
    )
    lines.append("\n".join(summary_lines))
    return "\n\n".join(lines)


def _normalize_partial_emoji(emoji: Any) -> tuple[int | None, str | None]:
    if emoji is None:
        return (None, None)
    if isinstance(emoji, str):
        return (None, emoji or None)
    return (getattr(emoji, "id", None), getattr(emoji, "name", None))


async def _read_asset_bytes(asset: discord.Asset | None) -> bytes | None:
    if asset is None:
        return None
    try:
        return await asset.read()
    except (discord.DiscordException, aiohttp.ClientError, OSError):
        return None


class _BaseRestorer:
    """Shared pacing, error handling, role ceiling, and emoji/sticker creation helpers."""

    def __init__(
        self,
        guild: discord.Guild,
        files: dict[str, bytes],
        *,
        me: discord.Member,
        invoker: discord.Member,
        include_media: bool = True,
        pacer: Pacer | None = None,
    ) -> None:
        self.guild = guild
        self.files = files
        self.me = me
        self.invoker = invoker
        self.include_media = include_media
        self.pacer = pacer or Pacer()
        # Cancelling during a *global* rate limit sleep would leave discord.py's global
        # lock closed and hang the whole bot, so only abort while that lock is open.
        self.pacer.can_abort = lambda: guild._state.http._global_over.is_set()
        self.summary = RestoreSummary()
        self.has_enhanced_colors = "ENHANCED_ROLE_COLORS" in guild.features
        self.has_role_icons = "ROLE_ICONS" in guild.features
        self._last_error: BaseException | None = None
        self._emoji_creation_blocked = False
        self._sticker_creation_blocked = False

    def stop(self) -> None:
        """Finish the request in flight, then make no further changes."""
        self.pacer.stopped = True

    async def _attempt(
        self, label: str, factory: Callable[[], Awaitable[T]], *, idempotent: bool = True
    ) -> tuple[bool, T | None]:
        try:
            return True, await self.pacer.call(factory, idempotent=idempotent)
        except RECOVERABLE as exc:
            self._last_error = exc
            log.warning("%s failed: %s", label, exc)
            self.summary.failed.append(f"{label}: {describe_error(exc)}")
            return False, None

    async def _live_roles(self) -> tuple[list[discord.Role], discord.Role]:
        """Fetch roles and the ceiling: only roles strictly below it may be changed."""
        live = await self.pacer.call(self.guild.fetch_roles, idempotent=True)
        by_id = {r.id: r for r in live}

        def top(member: discord.Member) -> discord.Role:
            return max(by_id[r.id] for r in member.roles if r.id in by_id)

        ceiling = top(self.me)
        # A non-owner must not use the bot to get around their own role hierarchy.
        if self.invoker.id != self.guild.owner_id:
            ceiling = min(ceiling, top(self.invoker))
        return live, ceiling

    async def _create_emoji_item(
        self,
        item: EmojiItem,
        roles: list[discord.Role],
        *,
        static_used: int,
        animated_used: int,
    ) -> tuple[discord.Emoji | None, int, int]:
        label = f"emoji ':{item.name}:'"
        limit = self.guild.emoji_limit
        if item.animated and animated_used >= limit:
            self.summary.skipped.append(f"{label}: animated emoji slot limit reached ({limit})")
            return None, static_used, animated_used
        if not item.animated and static_used >= limit:
            self.summary.skipped.append(f"{label}: static emoji slot limit reached ({limit})")
            return None, static_used, animated_used
        if self._emoji_creation_blocked:
            self.summary.skipped.append(f"{label}: emoji creation is rate limited; re-run later")
            return None, static_used, animated_used

        raw = self.files[item.asset]

        async def create() -> discord.Emoji:
            kwargs: dict[str, Any] = {"name": item.name, "image": raw, "reason": REASON}
            if roles:
                kwargs["roles"] = roles
            try:
                return await self.guild.create_custom_emoji(**kwargs)
            except discord.RateLimited as exc:
                if exc.retry_after > self.pacer.max_wait:
                    self._emoji_creation_blocked = True
                raise

        ok, created = await self._attempt(label, create, idempotent=False)
        if not ok and isinstance(self._last_error, Stalled):
            self._emoji_creation_blocked = True
        if ok and created is not None:
            self.summary.created.append(label)
            if item.animated:
                animated_used += 1
            else:
                static_used += 1
            return created, static_used, animated_used
        return None, static_used, animated_used

    async def _create_sticker_item(
        self, item: StickerItem, *, used: int
    ) -> tuple[discord.GuildSticker | None, int]:
        label = f"sticker '{item.name}'"
        limit = self.guild.sticker_limit
        if used >= limit:
            self.summary.skipped.append(f"{label}: sticker slot limit reached ({limit})")
            return None, used
        if item.format == "lottie" and not (
            "PARTNERED" in self.guild.features or "VERIFIED" in self.guild.features
        ):
            self.summary.skipped.append(
                f"{label}: Lottie stickers require a Partnered or Verified server"
            )
            return None, used
        if self._sticker_creation_blocked:
            self.summary.skipped.append(f"{label}: sticker creation is rate limited; re-run later")
            return None, used

        raw = self.files[item.asset]
        ext = STICKER_FORMAT_TO_EXT[item.format]
        filename = f"sticker.{ext}"

        async def create() -> discord.GuildSticker:
            # Build a fresh discord.File on each attempt because BytesIO is consumed on read.
            file = discord.File(io.BytesIO(raw), filename=filename)
            try:
                return await self.guild.create_sticker(
                    name=item.name,
                    description=item.description,
                    emoji=item.emoji,
                    file=file,
                    reason=REASON,
                )
            except discord.RateLimited as exc:
                if exc.retry_after > self.pacer.max_wait:
                    self._sticker_creation_blocked = True
                raise

        ok, created = await self._attempt(label, create, idempotent=False)
        if not ok and isinstance(self._last_error, Stalled):
            self._sticker_creation_blocked = True
        if ok and created is not None:
            self.summary.created.append(label)
            return created, used + 1
        return None, used


class GuildRestorer(_BaseRestorer):
    """Applies a primary backup (v2.0 .zip or legacy v1.0 .json) to one guild."""

    def __init__(
        self,
        guild: discord.Guild,
        archive: PrimaryBackup,
        *,
        me: discord.Member,
        invoker: discord.Member,
        include_media: bool = True,
        pacer: Pacer | None = None,
    ) -> None:
        super().__init__(
            guild, archive.files, me=me, invoker=invoker, include_media=include_media, pacer=pacer
        )
        self.archive = archive
        self.backup: GuildBackup = archive.backup
        self.is_community = "COMMUNITY" in guild.features
        self.roles: dict[str, discord.Role] = {}
        self.channels: dict[str, discord.abc.GuildChannel] = {}
        self.emojis: dict[str, discord.Emoji] = {}
        self.emojis_by_id: dict[int, discord.Emoji] = {}
        self.emojis_by_name: dict[str, discord.Emoji] = {}
        self._role_creation_blocked = False
        self._channel_creation_blocked = False

    async def run(self) -> RestoreSummary:
        self.summary.skipped.extend(
            f"{item.kind} '{item.name}' (not in backup): {item.reason}"
            for item in self.backup.skipped
        )
        for label, phase in (
            ("roles", self._restore_roles),
            ("role order", self._restore_role_order),
            ("emojis", self._restore_emojis),
            ("stickers", self._restore_stickers),
            ("categories", lambda: self._restore_channels(self.backup.categories)),
            ("channels", lambda: self._restore_channels(self.backup.channels)),
            ("channel order", self._restore_channel_order),
            ("settings", self._restore_settings),
            ("assets", self._restore_assets),
        ):
            try:
                await phase()
            except RestoreStopped:
                self.summary.failed.append("stopped early: cog unloaded. Run the restore again")
                break
            except RECOVERABLE as exc:
                log.exception("Restore phase %r failed", label)
                self.summary.failed.append(f"{label} phase: {describe_error(exc)}")

        if self.backup.total_parts > 1:
            self.summary.next_step = (
                f"Part 1 of {self.backup.total_parts} complete. Run /backup-restore with "
                f"Part 2 of {self.backup.total_parts} next."
            )
        return self.summary

    # ----- roles -----------------------------------------------------------

    async def _restore_roles(self) -> None:
        live, ceiling = await self._live_roles()
        matches = match_roles(self.backup.roles, live)
        # Highest first: each new role is inserted at the bottom, preserving order.
        for item in sorted(self.backup.roles, key=lambda r: r.position, reverse=True):
            label = f"role '{item.name}'"
            existing = matches.get(item.ref)
            if existing is not None:
                self.roles[item.ref] = existing
            if item.is_managed:
                note = "mapped for overwrites" if existing else "re-add its integration"
                self.summary.skipped.append(f"{label}: integration-managed; {note}")
            elif existing is not None:
                await self._update_role(item, existing, ceiling)
            elif self._role_creation_blocked:
                self.summary.skipped.append(f"{label}: role creation is rate limited")
            else:
                await self._create_role(item)

    async def _create_role(self, item: Role) -> None:
        kwargs: dict[str, Any] = {
            "name": item.name,
            "permissions": discord.Permissions(int(item.permissions)),
            "colour": discord.Colour(item.color),
            "hoist": item.hoist,
            "mentionable": item.mentionable,
            "reason": REASON,
        }
        if item.secondary_color is not None:
            if self.has_enhanced_colors:
                kwargs["secondary_colour"] = discord.Colour(item.secondary_color)
                if item.tertiary_color is not None:
                    kwargs["tertiary_colour"] = discord.Colour(item.tertiary_color)
            else:
                self.summary.skipped.append(
                    f"gradient on role '{item.name}': needs the ENHANCED_ROLE_COLORS feature"
                )
        if item.icon_unicode is not None or item.icon_asset is not None:
            if self.has_role_icons:
                kwargs["display_icon"] = (
                    item.icon_unicode
                    if item.icon_unicode is not None
                    else self.files[cast(str, item.icon_asset)]
                )
            else:
                self.summary.skipped.append(
                    f"icon on role '{item.name}': needs the ROLE_ICONS feature (Boost Tier 2)"
                )

        async def create() -> discord.Role:
            try:
                return await self.guild.create_role(**kwargs)
            except discord.RateLimited as exc:
                if exc.retry_after > self.pacer.max_wait:
                    self._role_creation_blocked = True
                raise

        ok, role = await self._attempt(f"role '{item.name}'", create, idempotent=False)
        # Discord has a long hidden limit on role creation; stop hammering it.
        if not ok and isinstance(self._last_error, Stalled):
            self._role_creation_blocked = True
        if ok and role is not None:
            self.roles[item.ref] = role
            self.summary.created.append(f"role '{item.name}'")

    async def _update_role(self, item: Role, role: discord.Role, ceiling: discord.Role) -> None:
        label = f"role '{item.name}'"
        changes: dict[str, Any] = {}
        if role.permissions.value != int(item.permissions):
            changes["permissions"] = discord.Permissions(int(item.permissions))

        if not item.is_default:  # @everyone only accepts permission changes
            if role.colour.value != item.color:
                changes["colour"] = discord.Colour(item.color)
            if role.hoist != item.hoist:
                changes["hoist"] = item.hoist
            if role.mentionable != item.mentionable:
                changes["mentionable"] = item.mentionable

            if not self.archive.legacy_v1:
                cur_sec_obj = getattr(role, "secondary_colour", None)
                cur_ter_obj = getattr(role, "tertiary_colour", None)
                cur_sec = cur_sec_obj.value if cur_sec_obj is not None else None
                cur_ter = cur_ter_obj.value if cur_ter_obj is not None else None
                if item.secondary_color != cur_sec or item.tertiary_color != cur_ter:
                    if item.secondary_color is not None and not self.has_enhanced_colors:
                        self.summary.skipped.append(
                            f"gradient on {label}: needs the ENHANCED_ROLE_COLORS feature"
                        )
                    else:
                        changes["colour"] = discord.Colour(item.color)
                        changes["secondary_colour"] = (
                            discord.Colour(item.secondary_color)
                            if item.secondary_color is not None
                            else None
                        )
                        changes["tertiary_colour"] = (
                            discord.Colour(item.tertiary_color)
                            if item.tertiary_color is not None
                            else None
                        )

                await self._diff_role_icon(item, role, changes)

        if not changes:
            self.summary.skipped.append(f"{label}: already matches")
        elif not role.is_default() and role >= ceiling:
            self.summary.skipped.append(f"{label}: at or above the bot's or your highest role")
        else:
            ok, _ = await self._attempt(label, lambda: role.edit(**changes, reason=REASON))
            if ok:
                self.summary.updated.append(f"{label}: {', '.join(changes)}")

    async def _diff_role_icon(
        self, item: Role, role: discord.Role, changes: dict[str, Any]
    ) -> None:
        label = f"icon on role '{item.name}'"
        cur_unicode = getattr(role, "unicode_emoji", None)
        cur_icon = getattr(role, "icon", None)
        if item.icon_unicode is not None:
            if not self.has_role_icons:
                self.summary.skipped.append(f"{label}: needs the ROLE_ICONS feature (Boost Tier 2)")
            elif cur_unicode != item.icon_unicode or cur_icon is not None:
                changes["display_icon"] = item.icon_unicode
        elif item.icon_asset is not None:
            if not self.has_role_icons:
                self.summary.skipped.append(f"{label}: needs the ROLE_ICONS feature (Boost Tier 2)")
            else:
                desired = self.files[item.icon_asset]
                if cur_unicode is not None or await _read_asset_bytes(cur_icon) != desired:
                    changes["display_icon"] = desired
        elif self.backup.total_parts == 1 and self.has_role_icons:
            # Clear existing icon only on single-part backups (on multi-part backups it may be in Part 2+).
            if cur_unicode is not None or cur_icon is not None:
                changes["display_icon"] = None

    async def _restore_role_order(self) -> None:
        """Reorder restored roles among the slots they already occupy."""
        live, ceiling = await self._live_roles()
        live.sort()  # lowest first; index equals the position we send
        wanted = [
            self.roles[item.ref].id
            for item in sorted(self.backup.roles, key=lambda r: (r.position, -int(r.id)))
            if not item.is_default and not item.is_managed and item.ref in self.roles
        ]
        movable = {r.id: r for r in live if r.id in set(wanted) and r < ceiling}
        desired = [movable[i] for i in wanted if i in movable]
        slots = [index for index, role in enumerate(live) if role.id in movable]
        if [live[i].id for i in slots] == [r.id for r in desired]:
            return
        positions: dict[discord.abc.Snowflake, int] = dict(zip(desired, slots))
        ok, _ = await self._attempt(
            "role order",
            lambda: self.guild.edit_role_positions(positions=positions, reason=REASON),
        )
        if ok:
            self.summary.updated.append("role order")

    # ----- emojis & stickers -----------------------------------------------

    def _index_emoji(self, emoji: discord.Emoji, ref: str | None = None) -> None:
        if ref is not None:
            self.emojis[ref] = emoji
        self.emojis_by_id[emoji.id] = emoji
        self.emojis_by_name.setdefault(emoji.name, emoji)

    async def _restore_emojis(self) -> None:
        if not self.backup.media_included or not self.include_media:
            for existing in self.guild.emojis:
                self._index_emoji(existing)
            if self.backup.media_included and not self.include_media:
                self.summary.skipped.append("emojis: skipped (include_media=False)")
            return

        live = list(await self.pacer.call(self.guild.fetch_emojis, idempotent=True))
        for existing in live:
            if existing.managed:
                self.summary.skipped.append(
                    f"existing emoji ':{existing.name}:': integration-managed; kept"
                )
                self._index_emoji(existing)
                continue
            ok, _ = await self._attempt(
                f"delete emoji ':{existing.name}:'",
                lambda e=existing: e.delete(reason=REASON),
                idempotent=True,
            )
            if ok:
                self.summary.deleted.append(f"emoji ':{existing.name}:'")

        # Count surviving non-managed emojis in case any deletion failed.
        live_after = list(await self.pacer.call(self.guild.fetch_emojis, idempotent=True))
        static_used = sum(1 for e in live_after if not e.managed and not e.animated)
        animated_used = sum(1 for e in live_after if not e.managed and e.animated)

        for item in self.backup.emojis:
            roles = [self.roles[r] for r in item.role_refs if r in self.roles]
            created, static_used, animated_used = await self._create_emoji_item(
                item, roles, static_used=static_used, animated_used=animated_used
            )
            if created is not None:
                self._index_emoji(created, item.ref)

    async def _restore_stickers(self) -> None:
        if not self.backup.media_included or not self.include_media:
            if self.backup.media_included and not self.include_media:
                self.summary.skipped.append("stickers: skipped (include_media=False)")
            return

        live = list(await self.pacer.call(self.guild.fetch_stickers, idempotent=True))
        for existing in live:
            ok, _ = await self._attempt(
                f"delete sticker '{existing.name}'",
                lambda s=existing: s.delete(reason=REASON),
                idempotent=True,
            )
            if ok:
                self.summary.deleted.append(f"sticker '{existing.name}'")

        live_after = list(await self.pacer.call(self.guild.fetch_stickers, idempotent=True))
        used = len(live_after)
        for item in self.backup.stickers:
            _, used = await self._create_sticker_item(item, used=used)

    # ----- channels & forum settings ---------------------------------------

    def _resolve_emoji_ref(self, ref: EmojiRef | None, context_label: str) -> Any:
        if ref is None:
            return None
        if ref.kind == "unicode":
            return ref.unicode
        found: discord.Emoji | None = None
        if ref.emoji_ref is not None:
            found = self.emojis.get(ref.emoji_ref)
        if found is None and ref.emoji_id is not None:
            found = self.emojis_by_id.get(int(ref.emoji_id))
        if found is None and ref.emoji_name is not None:
            found = self.emojis_by_name.get(ref.emoji_name)
        if found is not None:
            return discord.PartialEmoji(name=found.name, id=found.id, animated=found.animated)
        if self.backup.total_parts > 1 and ref.emoji_ref is not None:
            self.summary.skipped.append(
                f"{context_label}: custom emoji will be linked when its media part is restored"
            )
        else:
            self.summary.skipped.append(
                f"{context_label}: custom emoji unavailable in this server"
            )
        return None

    def _build_forum_tags(self, item: Channel) -> list[discord.ForumTag]:
        assert item.forum_settings is not None
        tags: list[discord.ForumTag] = []
        for tag in item.forum_settings.available_tags:
            emoji = self._resolve_emoji_ref(tag.emoji, f"tag '{tag.name}' on '{item.name}'")
            tags.append(discord.ForumTag(name=tag.name, moderated=tag.moderated, emoji=emoji))
        return tags

    async def _restore_channels(self, items: list[Channel]) -> None:
        live = await self.pacer.call(self.guild.fetch_channels, idempotent=True)
        matches = match_channels(
            items, list(live), self.channels, allow_fallback=not self.is_community
        )
        for item in sorted(items, key=lambda c: c.position):
            category = self.channels.get(item.category_ref) if item.category_ref else None
            if item.category_ref and category is None:
                self.summary.skipped.append(
                    f"placement of '{item.name}': its category was not restored"
                )
            overwrites = self._overwrites_for(item)
            if existing := matches.get(item.ref):
                self.channels[item.ref] = existing
                await self._sync_channel(item, existing, overwrites, is_new=False)
            elif self._channel_creation_blocked:
                self.summary.skipped.append(f"{item.type} '{item.name}': creation is rate limited")
            else:
                await self._create_channel(item, category, overwrites)

    def _overwrites_for(
        self, item: Channel
    ) -> dict[discord.Role, discord.PermissionOverwrite]:
        result: dict[discord.Role, discord.PermissionOverwrite] = {}
        for entry in item.permission_overwrites:
            role = self.roles.get(entry.target_ref)
            if role is None:
                risk = " (contains denies, so access may be wider)" if int(entry.deny) else ""
                self.summary.skipped.append(
                    f"overwrite '{entry.target_name}' on '{item.name}': role unavailable{risk}"
                )
                continue
            result[role] = discord.PermissionOverwrite.from_pair(
                discord.Permissions(int(entry.allow)), discord.Permissions(int(entry.deny))
            )
        return result

    def _attributes(self, item: Channel, kind: str) -> dict[str, Any]:
        """Settings from the backup that apply to a channel of type ``kind``."""
        attrs: dict[str, Any] = {}
        if kind in TOPIC_KINDS:
            attrs["topic"] = (item.topic or "")[: 4096 if kind in {"forum", "media"} else 1024]
        if kind in SLOWMODE_KINDS:
            attrs["slowmode_delay"] = item.slowmode_delay
        if kind != "category":
            attrs["nsfw"] = item.nsfw
        if kind in VOICE_KINDS:
            stage = kind == "stage_voice"
            if item.bitrate is not None:
                limit = 64_000 if stage else int(self.guild.bitrate_limit)
                attrs["bitrate"] = min(item.bitrate, limit)
            if item.user_limit is not None:
                attrs["user_limit"] = min(item.user_limit, 10_000 if stage else 99)
        return attrs

    def _creator(
        self,
        item: Channel,
        kind: str,
        category: discord.abc.GuildChannel | None,
        overwrites: dict[discord.Role, discord.PermissionOverwrite],
    ) -> Callable[[], Awaitable[discord.abc.GuildChannel]]:
        # Overwrites go in the create call so a private channel is never briefly public.
        base: dict[str, Any] = {
            "name": item.name,
            "position": item.position,
            "overwrites": overwrites,
            "reason": REASON,
        }
        if kind == "category":
            return lambda: self.guild.create_category(**base)
        base["category"] = category
        attrs = self._attributes(item, kind)
        if not attrs.get("topic"):
            attrs.pop("topic", None)
        if kind in {"text", "news"}:
            if kind == "news":
                attrs.pop("slowmode_delay", None)
            return lambda: self.guild.create_text_channel(**base, **attrs, news=kind == "news")
        if kind in {"forum", "media"}:
            forum_kwargs: dict[str, Any] = {}
            if item.forum_settings is not None:
                fs = item.forum_settings
                tags = self._build_forum_tags(item)
                if tags:
                    forum_kwargs["available_tags"] = tags
                reaction = self._resolve_emoji_ref(
                    fs.default_reaction_emoji, f"default reaction on '{item.name}'"
                )
                if reaction is not None:
                    forum_kwargs["default_reaction_emoji"] = reaction
                if fs.default_sort_order is not None:
                    forum_kwargs["default_sort_order"] = discord.ForumOrderType[
                        fs.default_sort_order
                    ]
                if kind == "forum" and fs.default_layout is not None:
                    forum_kwargs["default_layout"] = discord.ForumLayoutType[fs.default_layout]
                if fs.default_thread_slowmode_delay:
                    forum_kwargs["default_thread_slowmode_delay"] = fs.default_thread_slowmode_delay
                if fs.default_auto_archive_duration is not None:
                    forum_kwargs["default_auto_archive_duration"] = fs.default_auto_archive_duration
            return lambda: self.guild.create_forum(
                **base, **attrs, **forum_kwargs, media=kind == "media"
            )
        attrs.pop("slowmode_delay", None)  # applied by the follow-up sync
        if kind == "voice":
            return lambda: self.guild.create_voice_channel(**base, **attrs)
        return lambda: self.guild.create_stage_channel(**base, **attrs)

    async def _create_channel(
        self,
        item: Channel,
        category: discord.abc.GuildChannel | None,
        overwrites: dict[discord.Role, discord.PermissionOverwrite],
    ) -> None:
        kind: str = item.type
        label = f"{kind} '{item.name}'"
        channel: discord.abc.GuildChannel | None = None
        try:
            channel = await self.pacer.call(
                self._creator(item, kind, category, overwrites), idempotent=False
            )
        except RECOVERABLE as exc:
            if isinstance(exc, (Stalled, discord.RateLimited)):
                self._channel_creation_blocked = True
            fallback = COMMUNITY_FALLBACK.get(kind)
            rejected_type = isinstance(exc, discord.HTTPException) and (
                exc.status == 400 or exc.code == 50024
            )
            if self.is_community or fallback is None or not rejected_type:
                self.summary.failed.append(f"{label}: {describe_error(exc)}")
                return
            kind = fallback
            ok, channel = await self._attempt(
                f"{label} (as {kind})",
                self._creator(item, kind, category, overwrites),
                idempotent=False,
            )
            if not ok:
                return
            label = f"{item.type} '{item.name}' (downgraded to {kind})"
        if channel is None:
            return
        self.channels[item.ref] = channel
        self.summary.created.append(label)
        await self._sync_channel(item, channel, overwrites, is_new=True)

    async def _sync_channel(
        self,
        item: Channel,
        channel: discord.abc.GuildChannel,
        overwrites: dict[discord.Role, discord.PermissionOverwrite],
        *,
        is_new: bool,
    ) -> None:
        """Edit only what differs from the backup (and recreate forum tags from scratch)."""
        kind = channel.type.name
        changes: dict[str, Any] = {}
        for key, value in self._attributes(item, kind).items():
            current = getattr(channel, key, None)
            if key == "topic":
                current = current or ""
            if key == "slowmode_delay" and kind == "news":
                continue
            if current != value:
                changes[key] = value

        current_overwrites = channel.overwrites
        merged = {} if is_new else {t.id: (t, o) for t, o in current_overwrites.items()}
        merged.update({role.id: (role, ow) for role, ow in overwrites.items()})

        def bits(pairs: Any) -> dict[int, tuple[int, int]]:
            return {t.id: tuple(p.value for p in o.pair()) for t, o in pairs}

        if bits(merged.values()) != bits(current_overwrites.items()):
            changes["overwrites"] = dict(merged.values())

        replaced_tag_names: list[str] = []
        needs_raw_media_flag: bool | None = None
        if item.forum_settings is not None:
            if kind in {"forum", "media"}:
                fs = item.forum_settings
                flags = getattr(channel, "flags", None)
                cur_require_tag = bool(getattr(flags, "require_tag", False))
                cur_hide_dl = bool(getattr(flags, "hide_media_download_options", False))

                target_require_tag = fs.require_tag
                if target_require_tag and not fs.available_tags:
                    target_require_tag = False
                    self.summary.skipped.append(
                        f"require_tag on '{item.name}': cannot require tags when no tags exist"
                    )

                if not is_new:
                    existing_tags = list(getattr(channel, "available_tags", ()))
                    new_tags = self._build_forum_tags(item)
                    if existing_tags or new_tags:
                        # Passing fresh ForumTag objects (without IDs) deletes old tags and
                        # creates all backup tags from scratch in one atomic PATCH.
                        changes["available_tags"] = new_tags
                        replaced_tag_names = [t.name for t in existing_tags]

                    desired_reaction = self._resolve_emoji_ref(
                        fs.default_reaction_emoji, f"default reaction on '{item.name}'"
                    )
                    if _normalize_partial_emoji(
                        getattr(channel, "default_reaction_emoji", None)
                    ) != _normalize_partial_emoji(desired_reaction):
                        changes["default_reaction_emoji"] = desired_reaction

                    desired_sort = (
                        discord.ForumOrderType[fs.default_sort_order]
                        if fs.default_sort_order is not None
                        else None
                    )
                    if getattr(channel, "default_sort_order", None) != desired_sort:
                        changes["default_sort_order"] = desired_sort

                    if kind == "forum" and fs.default_layout is not None:
                        desired_layout = discord.ForumLayoutType[fs.default_layout]
                        if getattr(channel, "default_layout", None) != desired_layout:
                            changes["default_layout"] = desired_layout

                    cur_thread_slowmode = (
                        getattr(channel, "default_thread_slowmode_delay", 0) or 0
                    )
                    if cur_thread_slowmode != fs.default_thread_slowmode_delay:
                        changes["default_thread_slowmode_delay"] = fs.default_thread_slowmode_delay

                    if (
                        fs.default_auto_archive_duration is not None
                        and getattr(channel, "default_auto_archive_duration", None)
                        != fs.default_auto_archive_duration
                    ):
                        changes["default_auto_archive_duration"] = fs.default_auto_archive_duration

                if cur_require_tag != target_require_tag:
                    changes["require_tag"] = target_require_tag

                if kind == "media" and cur_hide_dl != fs.hide_media_download_options:
                    edit_params = inspect.signature(cast(Any, channel).edit).parameters
                    if "hide_media_download_options" in edit_params:
                        changes["hide_media_download_options"] = fs.hide_media_download_options
                    else:
                        needs_raw_media_flag = fs.hide_media_download_options
            else:
                self.summary.skipped.append(
                    f"forum tags/defaults of '{item.name}': skipped (downgraded to {kind})"
                )

        if item.type == "stage_voice" and item.topic:
            self.summary.skipped.append(f"topic of '{item.name}': set it when starting the stage")

        label = f"{kind} '{item.name}'"
        if changes:
            ok, edited = await self._attempt(
                label, lambda: cast(Any, channel).edit(**changes, reason=REASON)
            )
            if ok:
                if edited is not None:
                    channel = edited
                    self.channels[item.ref] = edited
                for old_name in replaced_tag_names:
                    self.summary.deleted.append(f"forum tag '{old_name}' on '{item.name}'")
                if not is_new:
                    self.summary.updated.append(f"{label}: {', '.join(changes)}")
        elif not is_new and needs_raw_media_flag is None:
            self.summary.skipped.append(f"{label}: already matches")

        if needs_raw_media_flag is not None:
            flags_obj = getattr(channel, "flags", None)
            new_flags = discord.ChannelFlags._from_value(flags_obj.value if flags_obj else 0)
            new_flags.hide_media_download_options = needs_raw_media_flag
            ok, _ = await self._attempt(
                f"{label} media flags",
                lambda: self.guild._state.http.edit_channel(
                    channel.id, flags=new_flags.value, reason=REASON
                ),
            )
            if ok and not is_new:
                self.summary.updated.append(f"{label}: hide_media_download_options")

    async def _restore_channel_order(self) -> None:
        payload: list[Any] = [
            {"id": self.channels[item.ref].id, "position": item.position}
            for item in (*self.backup.categories, *self.backup.channels)
            if item.ref in self.channels and self.channels[item.ref].position != item.position
        ]
        if not payload:
            return
        # discord.py has no public bulk reorder; one request beats one move per channel.
        ok, _ = await self._attempt(
            "channel order",
            lambda: self.guild._state.http.bulk_channel_update(
                self.guild.id, payload, reason=REASON
            ),
        )
        if ok:
            self.summary.updated.append("channel order")

    # ----- settings and assets ---------------------------------------------

    async def _edit_guild(self, label: str, **change: Any) -> None:
        ok, _ = await self._attempt(label, lambda: self.guild.edit(**change, reason=REASON))
        if ok:
            self.summary.updated.append(label)

    async def _restore_settings(self) -> None:
        saved = self.backup.settings
        # One edit per field, so a single rejected value does not block the rest.
        for key, value in (
            ("verification_level", discord.VerificationLevel[saved.verification_level]),
            ("default_notifications", discord.NotificationLevel[saved.default_notifications]),
            ("explicit_content_filter", discord.ContentFilter[saved.explicit_content_filter]),
            ("afk_timeout", saved.afk_timeout),
        ):
            if getattr(self.guild, key) == value:
                self.summary.skipped.append(f"setting {key}: already matches")
            else:
                await self._edit_guild(f"setting {key}", **{key: value})

        for key, ref, expected in (
            ("afk_channel", saved.afk_channel_ref, discord.VoiceChannel),
            ("system_channel", saved.system_channel_ref, discord.TextChannel),
            ("rules_channel", saved.rules_channel_ref, discord.TextChannel),
            ("public_updates_channel", saved.public_updates_channel_ref, discord.TextChannel),
        ):
            label = f"setting {key}"
            if ref is None:
                continue  # unset in the backup: leave the current value alone
            channel = self.channels.get(ref)
            current = getattr(self.guild, key)
            if key in {"rules_channel", "public_updates_channel"} and not self.is_community:
                self.summary.skipped.append(f"{label}: requires a Community server")
            elif not isinstance(channel, expected):
                self.summary.skipped.append(f"{label}: target channel unavailable")
            elif current is not None and current.id == channel.id:
                self.summary.skipped.append(f"{label}: already matches")
            else:
                await self._edit_guild(label, **{key: channel})

    async def _restore_assets(self) -> None:
        assets = self.backup.assets
        for key, path, mime, required in (
            ("icon", assets.icon_asset, assets.icon_mime, None),
            ("banner", assets.banner_asset, assets.banner_mime, "BANNER"),
        ):
            if path is None:
                self.summary.skipped.append(f"{key}: not in backup")
                continue
            if mime == "image/gif":
                required = f"ANIMATED_{key.upper()}"
            if required and required not in self.guild.features:
                self.summary.skipped.append(f"{key}: needs the {required} feature (boost level)")
                continue
            image = self.files[path]
            if await _read_asset_bytes(getattr(self.guild, key)) == image:
                self.summary.skipped.append(f"{key}: already matches")
            else:
                await self._edit_guild(key, **{key: image})


class MediaPartRestorer(_BaseRestorer):
    """Applies a continuation media pack (part 2..N). Never deletes existing items."""

    def __init__(
        self,
        guild: discord.Guild,
        archive: MediaPartBackup,
        *,
        me: discord.Member,
        invoker: discord.Member,
        include_media: bool = True,
        pacer: Pacer | None = None,
    ) -> None:
        super().__init__(
            guild, archive.files, me=me, invoker=invoker, include_media=include_media, pacer=pacer
        )
        self.part: MediaPart = archive.part
        self.emojis_by_ref: dict[str, discord.Emoji] = {}

    async def run(self) -> RestoreSummary:
        self.summary.skipped.extend(
            f"{item.kind} '{item.name}' (not in part): {item.reason}"
            for item in self.part.skipped
        )
        for label, phase in (
            ("role icons", self._restore_role_icons),
            ("emojis", self._restore_emojis),
            ("stickers", self._restore_stickers),
            ("forum emoji links", self._restore_deferred_forum_emojis),
        ):
            try:
                await phase()
            except RestoreStopped:
                self.summary.failed.append("stopped early: cog unloaded. Run the restore again")
                break
            except RECOVERABLE as exc:
                log.exception("Media part phase %r failed", label)
                self.summary.failed.append(f"{label} phase: {describe_error(exc)}")

        if self.part.part < self.part.total_parts:
            self.summary.next_step = (
                f"Part {self.part.part} of {self.part.total_parts} complete. Run /backup-restore "
                f"with Part {self.part.part + 1} of {self.part.total_parts} next."
            )
        return self.summary

    async def _restore_role_icons(self) -> None:
        if not self.part.role_icons:
            return
        if not self.has_role_icons:
            self.summary.skipped.append(
                f"{len(self.part.role_icons)} overflow role icon(s): "
                "needs the ROLE_ICONS feature (Boost Tier 2)"
            )
            return
        live, ceiling = await self._live_roles()
        by_key: dict[tuple[str, bool], list[discord.Role]] = {}
        for role in sorted(live, reverse=True):
            if not role.is_default():
                by_key.setdefault((role.name, role.managed), []).append(role)
        for item in self.part.role_icons:
            await self._apply_deferred_role_icon(item, by_key, ceiling)

    async def _apply_deferred_role_icon(
        self,
        item: DeferredRoleIcon,
        by_key: dict[tuple[str, bool], list[discord.Role]],
        ceiling: discord.Role,
    ) -> None:
        label = f"role icon '{item.role_name}'"
        pool = by_key.get((item.role_name, item.is_managed))
        if not pool:
            self.summary.skipped.append(f"{label}: matching role not found")
            return
        role = pool.pop(0)
        if role >= ceiling:
            self.summary.skipped.append(f"{label}: at or above the bot's or your highest role")
            return
        desired = self.files[item.asset]
        if (
            getattr(role, "unicode_emoji", None) is None
            and await _read_asset_bytes(getattr(role, "icon", None)) == desired
        ):
            self.summary.skipped.append(f"{label}: already matches")
            return
        ok, _ = await self._attempt(
            label, lambda: role.edit(display_icon=desired, reason=REASON)
        )
        if ok:
            self.summary.updated.append(label)

    async def _restore_emojis(self) -> None:
        if not self.part.emojis:
            return
        if not self.include_media:
            self.summary.skipped.append("emojis: skipped (include_media=False)")
            return

        live_roles = list(await self.pacer.call(self.guild.fetch_roles, idempotent=True))
        role_by_name: dict[str, discord.Role] = {
            r.name: r for r in sorted(live_roles, reverse=True) if not r.is_default()
        }
        live_emojis = list(await self.pacer.call(self.guild.fetch_emojis, idempotent=True))
        existing_by_name = {e.name: e for e in live_emojis if not e.managed}
        static_used = sum(1 for e in live_emojis if not e.managed and not e.animated)
        animated_used = sum(1 for e in live_emojis if not e.managed and e.animated)

        for item in self.part.emojis:
            if existing := existing_by_name.get(item.name):
                self.emojis_by_ref[item.ref] = existing
                self.summary.skipped.append(f"emoji ':{item.name}:': already exists")
                continue
            roles = [role_by_name[n] for n in item.role_names if n in role_by_name]
            created, static_used, animated_used = await self._create_emoji_item(
                item, roles, static_used=static_used, animated_used=animated_used
            )
            if created is not None:
                self.emojis_by_ref[item.ref] = created
                existing_by_name[created.name] = created

    async def _restore_stickers(self) -> None:
        if not self.part.stickers:
            return
        if not self.include_media:
            self.summary.skipped.append("stickers: skipped (include_media=False)")
            return

        live_stickers = list(await self.pacer.call(self.guild.fetch_stickers, idempotent=True))
        existing_names = {s.name for s in live_stickers}
        used = len(live_stickers)
        for item in self.part.stickers:
            if item.name in existing_names:
                self.summary.skipped.append(f"sticker '{item.name}': already exists")
                continue
            created, used = await self._create_sticker_item(item, used=used)
            if created is not None:
                existing_names.add(created.name)

    async def _restore_deferred_forum_emojis(self) -> None:
        if not self.part.deferred_forum_emojis:
            return
        if not self.include_media:
            return

        live_channels = list(await self.pacer.call(self.guild.fetch_channels, idempotent=True))
        cat_name_by_id = {c.id: c.name for c in live_channels if c.type.name == "category"}
        channel_by_key: dict[tuple[str, str, str | None], discord.abc.GuildChannel] = {}
        for ch in live_channels:
            if ch.type.name in ("forum", "media"):
                cat_name = cat_name_by_id.get(getattr(ch, "category_id", None))
                channel_by_key[(ch.name, ch.type.name, cat_name)] = ch

        grouped: dict[tuple[str, str, str | None], list[DeferredForumEmoji]] = {}
        for link in self.part.deferred_forum_emojis:
            grouped.setdefault(
                (link.channel_name, link.channel_type, link.category_name), []
            ).append(link)

        for key, links in grouped.items():
            channel = channel_by_key.get(key)
            if channel is None:
                self.summary.skipped.append(
                    f"forum emoji links on '{key[0]}': channel not found"
                )
                continue
            changes: dict[str, Any] = {}
            tags = list(getattr(channel, "available_tags", ()))
            tags_modified = False

            for link in links:
                emoji = self.emojis_by_ref.get(link.emoji_ref)
                if emoji is None:
                    self.summary.skipped.append(
                        f"forum emoji ':{link.emoji_name}:' on '{key[0]}': emoji was not created"
                    )
                    continue
                partial = discord.PartialEmoji(
                    name=emoji.name, id=emoji.id, animated=emoji.animated
                )
                if link.target == "default_reaction":
                    changes["default_reaction_emoji"] = partial
                elif link.target == "tag":
                    matched = False
                    for idx, tag in enumerate(tags):
                        if tag.name == link.tag_name:
                            updated_tag = discord.ForumTag(
                                name=tag.name, moderated=tag.moderated, emoji=partial
                            )
                            if getattr(tag, "id", 0):
                                updated_tag.id = tag.id
                            tags[idx] = updated_tag
                            tags_modified = True
                            matched = True
                            break
                    if not matched:
                        self.summary.skipped.append(
                            f"tag '{link.tag_name}' on '{key[0]}': tag not found"
                        )

            if tags_modified:
                changes["available_tags"] = tags
            if changes:
                ok, _ = await self._attempt(
                    f"forum emoji links on '{key[0]}'",
                    lambda c=channel, ch=changes: cast(Any, c).edit(**ch, reason=REASON),
                )
                if ok:
                    self.summary.updated.append(f"forum emoji links on '{key[0]}'")


def create_restorer(
    guild: discord.Guild,
    archive: BackupArchive,
    *,
    me: discord.Member,
    invoker: discord.Member,
    include_media: bool = True,
    pacer: Pacer | None = None,
) -> GuildRestorer | MediaPartRestorer:
    """Create the appropriate restorer for a primary backup or continuation media part."""
    if isinstance(archive, MediaPartBackup):
        return MediaPartRestorer(
            guild, archive, me=me, invoker=invoker, include_media=include_media, pacer=pacer
        )
    return GuildRestorer(
        guild, archive, me=me, invoker=invoker, include_media=include_media, pacer=pacer
    )
