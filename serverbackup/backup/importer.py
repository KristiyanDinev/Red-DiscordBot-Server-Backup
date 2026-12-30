"""Restore a :class:`GuildBackup` into a guild as a non-destructive merge.

Rules:
* Nothing is ever deleted.
* Roles match by name; channels match by name, type and category.
* Matches are updated only where they differ, so re-running is safe.
* Role overwrites from the backup win; other existing overwrites are kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

import aiohttp
import discord

from .schema import Channel, GuildBackup, Role, decode_image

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
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def counts(self) -> str:
        return (
            f"Created: {len(self.created)} | Updated: {len(self.updated)} | "
            f"Skipped: {len(self.skipped)} | Failed: {len(self.failed)}"
        )

    def report(self) -> str:
        sections = [self.counts()]
        for title in ("failed", "skipped", "updated", "created"):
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
            30013: "server channel limit reached",
            50013: "missing permissions or role hierarchy",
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


def build_preview(backup: GuildBackup, guild: discord.Guild, invoker: discord.Member) -> str:
    """Human-readable dry run shown before the user confirms. Mutates nothing."""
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

    source = discord.utils.escape_markdown(backup.metadata.guild_name)
    lines.append(
        f"**Source:** {source}, exported {backup.metadata.exported_at:%Y-%m-%d %H:%M} UTC\n"
        f"**Roles:** {new_roles} to create, {len(custom_roles) - new_roles} matched by name\n"
        f"**Channels and categories:** {total_channels - matched_channels} to create, "
        f"{matched_channels} matched\n"
        "Matched items, @everyone and server settings are **overwritten** with backup values. "
        "Nothing is deleted. Member-specific overwrites are not in backups."
    )
    return "\n\n".join(lines)


class GuildRestorer:
    """Applies one backup to one guild. Create a new instance per run."""

    def __init__(
        self,
        guild: discord.Guild,
        backup: GuildBackup,
        *,
        me: discord.Member,
        invoker: discord.Member,
        pacer: Pacer | None = None,
    ) -> None:
        self.guild = guild
        self.backup = backup
        self.me = me
        self.invoker = invoker
        self.pacer = pacer or Pacer()
        # Cancelling during a *global* rate limit sleep would leave discord.py's global
        # lock closed and hang the whole bot, so only abort while that lock is open.
        self.pacer.can_abort = lambda: guild._state.http._global_over.is_set()
        self.summary = RestoreSummary()
        self.is_community = "COMMUNITY" in guild.features
        self.roles: dict[str, discord.Role] = {}
        self.channels: dict[str, discord.abc.GuildChannel] = {}
        self._role_creation_blocked = False
        self._channel_creation_blocked = False
        self._last_error: BaseException | None = None

    def stop(self) -> None:
        """Finish the request in flight, then make no further changes."""
        self.pacer.stopped = True

    async def run(self) -> RestoreSummary:
        self.summary.skipped.extend(
            f"{item.kind} '{item.name}' (not in backup): {item.reason}"
            for item in self.backup.skipped
        )
        for label, phase in (
            ("roles", self._restore_roles),
            ("role order", self._restore_role_order),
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
        return self.summary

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

    # ----- roles -----------------------------------------------------------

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
        async def create() -> discord.Role:
            try:
                return await self.guild.create_role(
                    name=item.name,
                    permissions=discord.Permissions(int(item.permissions)),
                    colour=discord.Colour(item.color),
                    hoist=item.hoist,
                    mentionable=item.mentionable,
                    reason=REASON,
                )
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

        if not changes:
            self.summary.skipped.append(f"{label}: already matches")
        elif not role.is_default() and role >= ceiling:
            self.summary.skipped.append(f"{label}: at or above the bot's or your highest role")
        else:
            ok, _ = await self._attempt(label, lambda: role.edit(**changes, reason=REASON))
            if ok:
                self.summary.updated.append(f"{label}: {', '.join(changes)}")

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

    # ----- channels --------------------------------------------------------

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
            return lambda: self.guild.create_forum(**base, **attrs, media=kind == "media")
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
        """Edit only what differs from the backup."""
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

        if item.type == "stage_voice" and item.topic:
            self.summary.skipped.append(f"topic of '{item.name}': set it when starting the stage")

        label = f"{kind} '{item.name}'"
        if not changes:
            if not is_new:
                self.summary.skipped.append(f"{label}: already matches")
            return
        ok, edited = await self._attempt(label, lambda: cast(Any, channel).edit(**changes, reason=REASON))
        if ok:
            if edited is not None:
                self.channels[item.ref] = edited
            if not is_new:
                self.summary.updated.append(f"{label}: {', '.join(changes)}")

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
        for key, data, mime, required in (
            ("icon", assets.icon_base64, assets.icon_mime, None),
            ("banner", assets.banner_base64, assets.banner_mime, "BANNER"),
        ):
            if data is None:
                self.summary.skipped.append(f"{key}: not in backup")
                continue
            if mime == "image/gif":
                required = f"ANIMATED_{key.upper()}"
            if required and required not in self.guild.features:
                self.summary.skipped.append(f"{key}: needs the {required} feature (boost level)")
                continue
            image = decode_image(data, key)
            if await self._current_asset(key) == image:
                self.summary.skipped.append(f"{key}: already matches")
            else:
                await self._edit_guild(key, **{key: image})

    async def _current_asset(self, key: str) -> bytes | None:
        asset: discord.Asset | None = getattr(self.guild, key)
        if asset is None:
            return None
        try:
            return await asset.read()
        except (discord.DiscordException, aiohttp.ClientError, OSError):
            return None  # unreadable: upload the backup's copy
