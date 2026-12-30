"""Turn a live guild into a validated v2.0 :class:`ExportBundle` and package it into .zip volume(s).

Read-only: nothing in the guild is mutated.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, cast

import discord

from .schema import (
    EVERYONE_REF,
    MAX_ASSET_BYTES,
    MAX_EMOJI_BYTES,
    MAX_ROLE_ICON_BYTES,
    MAX_STICKER_BYTES,
    MEDIA_PART_MANIFEST,
    MIME_TO_EXT,
    PRIMARY_MANIFEST,
    SCHEMA_VERSION,
    STICKER_FORMAT_TO_EXT,
    Assets,
    BackupArchive,
    Channel,
    DeferredForumEmoji,
    DeferredRoleIcon,
    EmojiItem,
    EmojiRef,
    ForumSettings,
    ForumTag,
    GuildBackup,
    MediaPart,
    Metadata,
    Overwrite,
    Role,
    Settings,
    SkippedItem,
    StickerFormat,
    StickerItem,
    build_zip,
    detect_image_mime,
    load_backup,
)

log = logging.getLogger("red.serverbackup.exporter")

SUPPORTED_KINDS = {"text", "news", "voice", "stage_voice", "forum", "media", "category"}
VALID_ARCHIVE_DURATIONS = {60, 1440, 4320, 10080}

NEVER_EXPORTED = (
    ("messages_and_threads", "content is never backed up"),
    ("members_bans_audit_log", "member and moderation data is never backed up"),
    ("webhooks_and_invites", "contain secrets or cannot be recreated"),
)


@dataclass(kw_only=True)
class ExportBundle:
    """In-memory v2.0 backup plus all raw binary asset payloads keyed by archive path."""

    backup: GuildBackup
    files: dict[str, bytes]


@dataclass(kw_only=True)
class ArchiveVolume:
    """One self-contained .zip file ready to upload to Discord."""

    filename: str
    data: bytes
    part: int
    total_parts: int
    archive: BackupArchive


def _safe_slug(name: str, fallback: str = "item", max_len: int = 32) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")[:max_len] or fallback


async def export_guild(guild: discord.Guild, *, include_media: bool = True) -> ExportBundle:
    """Build a validated backup of the guild's structure, role styles, forum settings, and media."""
    skipped = [SkippedItem(kind="data", name=n, reason=r) for n, r in NEVER_EXPORTED]
    files: dict[str, bytes] = {}

    roles: list[Role] = []
    role_refs: dict[int, str] = {}
    for index, role in enumerate(sorted(guild.roles, reverse=True)):  # highest first
        ref = EVERYONE_REF if role.is_default() else f"role:{index}"
        role_refs[role.id] = ref
        secondary_obj = getattr(role, "secondary_colour", None)
        tertiary_obj = getattr(role, "tertiary_colour", None)
        secondary_color = secondary_obj.value if secondary_obj is not None else None
        tertiary_color = (
            tertiary_obj.value
            if (tertiary_obj is not None and secondary_color is not None)
            else None
        )

        icon_unicode: str | None = None
        icon_asset: str | None = None
        icon_mime: str | None = None
        if not role.is_default():
            raw_unicode = getattr(role, "unicode_emoji", None)
            if isinstance(raw_unicode, str) and raw_unicode:
                icon_unicode = raw_unicode[:64]
            elif getattr(role, "icon", None) is not None:
                icon_data, mime = await _read_role_icon(role.icon, role.name, skipped)
                if icon_data is not None and mime is not None:
                    ext = MIME_TO_EXT[mime]
                    icon_asset = f"assets/role_icons/{index:03d}_{_safe_slug(role.name, 'role')}.{ext}"
                    icon_mime = mime
                    files[icon_asset] = icon_data

        roles.append(
            Role(
                id=str(role.id),
                ref=ref,
                name=role.name,
                position=max(role.position, 0),
                permissions=str(role.permissions.value),
                color=role.colour.value,
                secondary_color=secondary_color,
                tertiary_color=tertiary_color,
                icon_unicode=icon_unicode,
                icon_asset=icon_asset,
                icon_mime=icon_mime,
                hoist=role.hoist,
                mentionable=role.mentionable,
                is_managed=role.managed,
                is_default=role.is_default(),
            )
        )

    emojis: list[EmojiItem] = []
    stickers: list[StickerItem] = []
    emoji_refs: dict[int, str] = {}
    if include_media:
        emojis, emoji_refs = await _export_emojis(guild, role_refs, files, skipped)
        stickers = await _export_stickers(guild, files, skipped)
    else:
        skipped.append(
            SkippedItem(
                kind="data", name="emojis_and_stickers", reason="excluded (include_media=False)"
            )
        )

    ordered: list[discord.abc.GuildChannel] = []
    for found in sorted(guild.channels, key=lambda c: (c.position, c.id)):
        if found.type.name in SUPPORTED_KINDS:
            ordered.append(found)
        else:
            reason = f"unsupported type {found.type}"
            skipped.append(SkippedItem(kind="channel", name=found.name, reason=reason))

    channel_refs: dict[int, str] = {
        channel.id: f"{'category' if channel.type.name == 'category' else 'channel'}:{index}"
        for index, channel in enumerate(ordered, start=1)
    }

    categories: list[Channel] = []
    channels: list[Channel] = []
    for channel in ordered:
        item = _export_channel(channel, channel_refs, role_refs, emoji_refs, skipped)
        (categories if item.type == "category" else channels).append(item)

    def ref_of(channel: discord.abc.GuildChannel | None) -> str | None:
        return channel_refs.get(channel.id) if channel else None

    icon_asset, icon_mime = await _read_guild_asset(guild.icon, "icon", files, skipped)
    banner_asset, banner_mime = await _read_guild_asset(guild.banner, "banner", files, skipped)

    backup = GuildBackup(
        schema_version=SCHEMA_VERSION,
        part=1,
        total_parts=1,
        bundle_id=secrets.token_hex(8),
        media_included=include_media,
        metadata=Metadata(
            exported_at=datetime.now(timezone.utc),
            guild_created_at=guild.created_at,
            guild_id=str(guild.id),
            guild_name=guild.name,
            owner_id=str(guild.owner_id),
            is_community="COMMUNITY" in guild.features,
            features=sorted(guild.features),
        ),
        settings=Settings(
            verification_level=cast(Any, guild.verification_level.name),
            default_notifications=cast(Any, guild.default_notifications.name),
            explicit_content_filter=cast(Any, guild.explicit_content_filter.name),
            afk_timeout=cast(Any, guild.afk_timeout),
            afk_channel_ref=ref_of(guild.afk_channel),
            system_channel_ref=ref_of(guild.system_channel),
            rules_channel_ref=ref_of(guild.rules_channel),
            public_updates_channel_ref=ref_of(guild.public_updates_channel),
        ),
        assets=Assets(
            icon_asset=icon_asset,
            icon_mime=icon_mime,
            banner_asset=banner_asset,
            banner_mime=banner_mime,
        ),
        roles=roles,
        categories=categories,
        channels=channels,
        emojis=emojis,
        stickers=stickers,
        skipped=skipped,
    )
    backup.validate()
    return ExportBundle(backup=backup, files=files)


async def _export_emojis(
    guild: discord.Guild,
    role_refs: dict[int, str],
    files: dict[str, bytes],
    skipped: list[SkippedItem],
) -> tuple[list[EmojiItem], dict[int, str]]:
    try:
        live_emojis = list(await guild.fetch_emojis())
    except (discord.DiscordException, OSError):
        live_emojis = list(guild.emojis)

    items: list[EmojiItem] = []
    emoji_refs: dict[int, str] = {}
    live_emojis.sort(key=lambda e: (e.animated, e.name.lower(), e.id))
    for index, emoji in enumerate(live_emojis, start=1):
        if emoji.managed:
            skipped.append(
                SkippedItem(kind="emoji", name=emoji.name, reason="managed by an integration")
            )
            continue
        try:
            data = await emoji.read()
        except (discord.DiscordException, OSError) as exc:
            log.warning("Could not download emoji %s: %s", emoji.name, exc)
            skipped.append(SkippedItem(kind="emoji", name=emoji.name, reason="download failed"))
            continue
        mime = detect_image_mime(data)
        if mime is None or len(data) > MAX_EMOJI_BYTES:
            skipped.append(
                SkippedItem(
                    kind="emoji",
                    name=emoji.name,
                    reason="unsupported format or exceeds 256 KB limit",
                )
            )
            continue
        r_refs: list[str] = []
        r_names: list[str] = []
        for role in getattr(emoji, "roles", ()):
            ref = role_refs.get(role.id)
            if ref is not None and ref != EVERYONE_REF:
                r_refs.append(ref)
                r_names.append(role.name)
        ref = f"emoji:{index}"
        ext = MIME_TO_EXT[mime]
        asset = f"assets/emojis/{index:03d}_{_safe_slug(emoji.name, 'emoji')}.{ext}"
        files[asset] = data
        emoji_refs[emoji.id] = ref
        items.append(
            EmojiItem(
                id=str(emoji.id),
                ref=ref,
                name=emoji.name,
                animated=bool(emoji.animated),
                role_refs=r_refs,
                role_names=r_names,
                asset=asset,
                mime=mime,
            )
        )
    return items, emoji_refs


async def _export_stickers(
    guild: discord.Guild,
    files: dict[str, bytes],
    skipped: list[SkippedItem],
) -> list[StickerItem]:
    try:
        live_stickers = list(await guild.fetch_stickers())
    except (discord.DiscordException, OSError):
        live_stickers = list(guild.stickers)

    items: list[StickerItem] = []
    live_stickers.sort(key=lambda s: (s.name.lower(), s.id))
    for index, sticker in enumerate(live_stickers, start=1):
        fmt_name = getattr(getattr(sticker, "format", None), "name", None)
        if fmt_name not in STICKER_FORMAT_TO_EXT:
            skipped.append(
                SkippedItem(
                    kind="sticker",
                    name=sticker.name,
                    reason=f"unsupported format {fmt_name!r}",
                )
            )
            continue
        fmt = cast(StickerFormat, fmt_name)
        try:
            data = await sticker.read()
        except (discord.DiscordException, OSError) as exc:
            log.warning("Could not download sticker %s: %s", sticker.name, exc)
            skipped.append(
                SkippedItem(kind="sticker", name=sticker.name, reason="download failed")
            )
            continue
        if len(data) > MAX_STICKER_BYTES or not _sticker_bytes_valid(data, fmt):
            skipped.append(
                SkippedItem(
                    kind="sticker",
                    name=sticker.name,
                    reason="unsupported format or exceeds 512 KB limit",
                )
            )
            continue
        ref = f"sticker:{index}"
        ext = STICKER_FORMAT_TO_EXT[fmt]
        asset = f"assets/stickers/{index:03d}_{_safe_slug(sticker.name, 'sticker')}.{ext}"
        files[asset] = data
        items.append(
            StickerItem(
                id=str(sticker.id),
                ref=ref,
                name=sticker.name,
                description=(getattr(sticker, "description", None) or "")[:100],
                emoji=(getattr(sticker, "emoji", None) or "✨")[:200],
                format=fmt,
                asset=asset,
            )
        )
    return items


def _sticker_bytes_valid(data: bytes, fmt: StickerFormat) -> bool:
    if fmt in ("png", "apng"):
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if fmt == "gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if fmt == "lottie":
        try:
            return isinstance(json.loads(data.decode("utf-8")), dict)
        except (UnicodeDecodeError, ValueError):
            return False
    return False


def _export_emoji_ref(emoji: Any, emoji_refs: dict[int, str]) -> EmojiRef | None:
    if emoji is None:
        return None
    if isinstance(emoji, str):
        return (
            EmojiRef(
                kind="unicode",
                unicode=emoji[:64],
                emoji_ref=None,
                emoji_name=None,
                emoji_id=None,
            )
            if emoji
            else None
        )
    emoji_id = getattr(emoji, "id", None)
    emoji_name = getattr(emoji, "name", None)
    if emoji_id is None:
        if emoji_name:
            return EmojiRef(
                kind="unicode",
                unicode=str(emoji_name)[:64],
                emoji_ref=None,
                emoji_name=None,
                emoji_id=None,
            )
        return None
    return EmojiRef(
        kind="custom",
        unicode=None,
        emoji_ref=emoji_refs.get(emoji_id),
        emoji_name=str(emoji_name)[:64] if emoji_name else None,
        emoji_id=str(emoji_id),
    )


def _export_forum_settings(
    channel: discord.abc.GuildChannel, emoji_refs: dict[int, str]
) -> ForumSettings:
    tags: list[ForumTag] = []
    for tag in list(getattr(channel, "available_tags", ()))[:20]:
        name = (getattr(tag, "name", "") or "").strip()[:20]
        if not name:
            continue
        tags.append(
            ForumTag(
                name=name,
                moderated=bool(getattr(tag, "moderated", False)),
                emoji=_export_emoji_ref(getattr(tag, "emoji", None), emoji_refs),
            )
        )

    sort_obj = getattr(channel, "default_sort_order", None)
    sort_name = getattr(sort_obj, "name", None)
    default_sort_order = (
        cast(Any, sort_name) if sort_name in ("latest_activity", "creation_date") else None
    )

    layout_obj = getattr(channel, "default_layout", None)
    layout_name = getattr(layout_obj, "name", None)
    default_layout = (
        cast(Any, layout_name) if layout_name in ("not_set", "list_view", "gallery_view") else None
    )

    duration = getattr(channel, "default_auto_archive_duration", None)
    default_auto_archive_duration = (
        cast(Any, duration) if duration in VALID_ARCHIVE_DURATIONS else None
    )

    flags = getattr(channel, "flags", None)
    return ForumSettings(
        available_tags=tags,
        default_reaction_emoji=_export_emoji_ref(
            getattr(channel, "default_reaction_emoji", None), emoji_refs
        ),
        default_sort_order=default_sort_order,
        default_layout=default_layout,
        default_thread_slowmode_delay=int(
            getattr(channel, "default_thread_slowmode_delay", 0) or 0
        ),
        default_auto_archive_duration=default_auto_archive_duration,
        require_tag=bool(getattr(flags, "require_tag", False)),
        hide_media_download_options=bool(getattr(flags, "hide_media_download_options", False)),
    )


def _export_channel(
    channel: discord.abc.GuildChannel,
    channel_refs: dict[int, str],
    role_refs: dict[int, str],
    emoji_refs: dict[int, str],
    skipped: list[SkippedItem],
) -> Channel:
    overwrites: list[Overwrite] = []
    member_count = 0
    for target, overwrite in channel.overwrites.items():
        is_role = isinstance(target, discord.Role) or (
            isinstance(target, discord.Object) and target.type is discord.Role
        )
        if not is_role:
            member_count += 1
            continue
        ref = role_refs.get(target.id)
        if ref is None:
            skipped.append(
                SkippedItem(
                    kind="overwrite", name=channel.name, reason="target role no longer exists"
                )
            )
            continue
        allow, deny = overwrite.pair()
        role = channel.guild.get_role(target.id)
        overwrites.append(
            Overwrite(
                target_type="role",
                target_ref=ref,
                target_name=role.name if role else ref,
                allow=str(allow.value),
                deny=str(deny.value),
            )
        )
    if member_count:
        skipped.append(
            SkippedItem(
                kind="member_overwrite",
                name=channel.name,
                reason=f"{member_count} member-specific overwrite(s) excluded",
            )
        )

    kind = channel.type.name
    category_id = getattr(channel, "category_id", None)
    forum_settings = _export_forum_settings(channel, emoji_refs) if kind in ("forum", "media") else None
    return Channel(
        id=str(channel.id),
        ref=channel_refs[channel.id],
        name=channel.name,
        type=cast(Any, kind),
        position=max(channel.position, 0),
        category_ref=channel_refs.get(category_id) if category_id else None,
        topic=getattr(channel, "topic", None),
        slowmode_delay=getattr(channel, "slowmode_delay", 0) or 0,
        nsfw=bool(getattr(channel, "nsfw", False)),
        bitrate=getattr(channel, "bitrate", None),
        user_limit=getattr(channel, "user_limit", None),
        permission_overwrites=overwrites,
        forum_settings=forum_settings,
    )


async def _read_guild_asset(
    asset: discord.Asset | None,
    label: str,
    files: dict[str, bytes],
    skipped: list[SkippedItem],
) -> tuple[str | None, str | None]:
    if asset is None:
        return None, None
    try:
        data = await asset.read()
    except (discord.DiscordException, OSError) as exc:
        log.warning("Could not download guild %s: %s", label, exc)
        skipped.append(SkippedItem(kind="asset", name=label, reason="download failed"))
        return None, None
    mime = detect_image_mime(data)
    if mime is None or len(data) > MAX_ASSET_BYTES:
        skipped.append(
            SkippedItem(kind="asset", name=label, reason="unsupported format or too large")
        )
        return None, None
    path = f"assets/guild/{label}.{MIME_TO_EXT[mime]}"
    files[path] = data
    return path, mime


async def _read_role_icon(
    asset: discord.Asset,
    role_name: str,
    skipped: list[SkippedItem],
) -> tuple[bytes | None, str | None]:
    """Download a role icon, downscaling if needed to stay within Discord's 256 KB upload cap."""
    candidates: list[Any] = [asset]
    if hasattr(asset, "with_size"):
        candidates.extend([asset.with_size(128), asset.with_size(64)])
    last_error: Exception | None = None
    for candidate in candidates:
        try:
            data = await candidate.read()
        except (discord.DiscordException, OSError) as exc:
            last_error = exc
            continue
        mime = detect_image_mime(data)
        if mime is not None and len(data) <= MAX_ROLE_ICON_BYTES:
            return data, mime
    if last_error is not None:
        log.warning("Could not download role icon for %s: %s", role_name, last_error)
        reason = "download failed"
    else:
        reason = "unsupported format or exceeds 256 KB limit"
    skipped.append(SkippedItem(kind="role_icon", name=role_name, reason=reason))
    return None, None


# ----- Packaging & auto-splitting ------------------------------------------


def _collect_deferred_forum_emojis(
    backup: GuildBackup, part_emojis: list[EmojiItem]
) -> list[DeferredForumEmoji]:
    """Find forum tags and default reactions pointing at emojis placed in a continuation part."""
    emoji_by_ref = {e.ref: e for e in part_emojis}
    if not emoji_by_ref:
        return []
    category_names = {c.ref: c.name for c in backup.categories}
    links: list[DeferredForumEmoji] = []
    for channel in backup.channels:
        if channel.type not in ("forum", "media") or channel.forum_settings is None:
            continue
        cat_name = category_names.get(channel.category_ref) if channel.category_ref else None
        fs = channel.forum_settings
        if (
            fs.default_reaction_emoji
            and fs.default_reaction_emoji.kind == "custom"
            and fs.default_reaction_emoji.emoji_ref in emoji_by_ref
        ):
            e = emoji_by_ref[fs.default_reaction_emoji.emoji_ref]
            links.append(
                DeferredForumEmoji(
                    channel_name=channel.name,
                    channel_type=cast(Any, channel.type),
                    category_name=cat_name,
                    target="default_reaction",
                    tag_name=None,
                    emoji_ref=e.ref,
                    emoji_name=e.name,
                )
            )
        for tag in fs.available_tags:
            if (
                tag.emoji
                and tag.emoji.kind == "custom"
                and tag.emoji.emoji_ref in emoji_by_ref
            ):
                e = emoji_by_ref[tag.emoji.emoji_ref]
                links.append(
                    DeferredForumEmoji(
                        channel_name=channel.name,
                        channel_type=cast(Any, channel.type),
                        category_name=cat_name,
                        target="tag",
                        tag_name=tag.name,
                        emoji_ref=e.ref,
                        emoji_name=e.name,
                    )
                )
    return links


def _entry_overhead(path: str, raw: bytes) -> int:
    # Stored zip entry header + central directory + compressed JSON entry headroom
    return len(raw) + len(path.encode("utf-8")) * 2 + 512


def package_backup(
    bundle: ExportBundle, max_bytes: int, *, slug: str | None = None
) -> list[ArchiveVolume]:
    """Pack an :class:`ExportBundle` into 1..N validated ``.zip`` volumes each ``<= max_bytes``."""
    backup = bundle.backup
    files = bundle.files
    name_slug = slug or _safe_slug(backup.metadata.guild_name, "server", max_len=40)
    stamp = f"{backup.metadata.exported_at:%Y%m%d-%H%M%S}"

    # Fast path: everything fits in a single .zip volume.
    single_data = build_zip(PRIMARY_MANIFEST, backup.to_json(), files)
    if len(single_data) <= max_bytes:
        loaded = load_backup(single_data)
        return [
            ArchiveVolume(
                filename=f"backup-{name_slug}-{stamp}.zip",
                data=single_data,
                part=1,
                total_parts=1,
                archive=loaded,
            )
        ]

    # Split path: Part 1 holds structure + guild assets + as many role icons / emojis / stickers
    # as fit; Parts 2..N are continuation MediaPart archives.
    p1_files: dict[str, bytes] = {}
    if backup.assets.icon_asset:
        p1_files[backup.assets.icon_asset] = files[backup.assets.icon_asset]
    if backup.assets.banner_asset:
        p1_files[backup.assets.banner_asset] = files[backup.assets.banner_asset]

    stripped_roles = [
        replace(r, icon_asset=None, icon_mime=None) if r.icon_asset else r for r in backup.roles
    ]
    p1_backup = replace(
        backup,
        roles=stripped_roles,
        emojis=[],
        stickers=[],
    )

    # Last-resort safeguard if even structure + guild icon/banner alone exceeds max_bytes.
    for label in ("banner", "icon"):
        if len(build_zip(PRIMARY_MANIFEST, p1_backup.to_json(), p1_files)) <= max_bytes:
            break
        asset_path = getattr(p1_backup.assets, f"{label}_asset")
        if asset_path is None:
            continue
        p1_files.pop(asset_path, None)
        note = SkippedItem(kind="asset", name=label, reason="file exceeded the upload limit")
        p1_backup = replace(
            p1_backup,
            assets=replace(p1_backup.assets, **{f"{label}_asset": None, f"{label}_mime": None}),
            skipped=[*p1_backup.skipped, note],
        )

    base_size = len(build_zip(PRIMARY_MANIFEST, p1_backup.to_json(), p1_files))
    if base_size > max_bytes:
        raise ValueError("The server structure alone exceeds Discord's upload limit here.")

    # Leave a small buffer so updating total_parts never pushes Part 1 over max_bytes.
    budget = max_bytes - base_size - 256
    p1_roles = list(p1_backup.roles)
    overflow_role_icons: list[DeferredRoleIcon] = []
    for idx, orig_role in enumerate(backup.roles):
        if orig_role.icon_asset is None or orig_role.icon_mime is None:
            continue
        raw = files[orig_role.icon_asset]
        cost = _entry_overhead(orig_role.icon_asset, raw)
        if cost <= budget:
            p1_roles[idx] = orig_role
            p1_files[orig_role.icon_asset] = raw
            budget -= cost
        else:
            overflow_role_icons.append(
                DeferredRoleIcon(
                    role_ref=orig_role.ref,
                    role_name=orig_role.name,
                    is_managed=orig_role.is_managed,
                    asset=orig_role.icon_asset,
                    mime=orig_role.icon_mime,
                )
            )

    p1_emojis: list[EmojiItem] = []
    overflow_emojis: list[EmojiItem] = []
    for emoji in backup.emojis:
        raw = files[emoji.asset]
        cost = _entry_overhead(emoji.asset, raw)
        if cost <= budget:
            p1_emojis.append(emoji)
            p1_files[emoji.asset] = raw
            budget -= cost
        else:
            overflow_emojis.append(emoji)

    p1_stickers: list[StickerItem] = []
    overflow_stickers: list[StickerItem] = []
    for sticker in backup.stickers:
        raw = files[sticker.asset]
        cost = _entry_overhead(sticker.asset, raw)
        if cost <= budget:
            p1_stickers.append(sticker)
            p1_files[sticker.asset] = raw
            budget -= cost
        else:
            overflow_stickers.append(sticker)

    p1_backup = replace(p1_backup, roles=p1_roles, emojis=p1_emojis, stickers=p1_stickers)

    # Exact verification for Part 1 (pop items back to overflow if estimate was tight).
    while len(build_zip(PRIMARY_MANIFEST, p1_backup.to_json(), p1_files)) > max_bytes - 32:
        if p1_stickers:
            popped = p1_stickers.pop()
            p1_files.pop(popped.asset, None)
            overflow_stickers.insert(0, popped)
        elif p1_emojis:
            popped_e = p1_emojis.pop()
            p1_files.pop(popped_e.asset, None)
            overflow_emojis.insert(0, popped_e)
        else:
            # Pop last role icon in Part 1
            moved = False
            for idx in range(len(p1_roles) - 1, -1, -1):
                r = p1_roles[idx]
                if r.icon_asset and r.icon_mime:
                    p1_files.pop(r.icon_asset, None)
                    overflow_role_icons.insert(
                        0,
                        DeferredRoleIcon(
                            role_ref=r.ref,
                            role_name=r.name,
                            is_managed=r.is_managed,
                            asset=r.icon_asset,
                            mime=r.icon_mime,
                        ),
                    )
                    p1_roles[idx] = replace(r, icon_asset=None, icon_mime=None)
                    moved = True
                    break
            if not moved:
                raise ValueError("Could not fit Part 1 within Discord's upload limit.")
        p1_backup = replace(p1_backup, roles=p1_roles, emojis=p1_emojis, stickers=p1_stickers)

    # Build Parts 2..N greedily from remaining media.
    # Queue of (kind, item) preserving order: role_icons -> emojis -> stickers.
    pending: list[tuple[str, Any]] = (
        [("role_icon", r) for r in overflow_role_icons]
        + [("emoji", e) for e in overflow_emojis]
        + [("sticker", s) for s in overflow_stickers]
    )
    raw_parts: list[tuple[MediaPart, dict[str, bytes]]] = []

    while pending:
        part_num = 2 + len(raw_parts)
        part_role_icons: list[DeferredRoleIcon] = []
        part_emojis: list[EmojiItem] = []
        part_stickers: list[StickerItem] = []
        part_files: dict[str, bytes] = {}
        part_budget = max_bytes - 2048  # headroom for manifest + zip directory

        def _make_part(total: int) -> MediaPart:
            return MediaPart(
                schema_version=SCHEMA_VERSION,
                part=part_num,
                total_parts=max(total, part_num),
                bundle_id=backup.bundle_id,
                guild_name=backup.metadata.guild_name,
                exported_at=backup.metadata.exported_at,
                emojis=list(part_emojis),
                stickers=list(part_stickers),
                role_icons=list(part_role_icons),
                deferred_forum_emojis=_collect_deferred_forum_emojis(backup, part_emojis),
                skipped=[],
            )

        while pending:
            kind, item = pending[0]
            raw = files[item.asset]
            cost = _entry_overhead(item.asset, raw)
            if part_files and cost > part_budget:
                break
            pending.pop(0)
            part_files[item.asset] = raw
            if kind == "role_icon":
                part_role_icons.append(item)
            elif kind == "emoji":
                part_emojis.append(item)
            else:
                part_stickers.append(item)
            part_budget -= cost

        # Exact size verification for this continuation part.
        while len(build_zip(MEDIA_PART_MANIFEST, _make_part(part_num).to_json(), part_files)) > max_bytes - 32:
            if len(part_files) <= 1:
                raise ValueError(
                    "A single media asset is too large to fit within Discord's upload limit."
                )
            if part_stickers:
                popped_s = part_stickers.pop()
                part_files.pop(popped_s.asset, None)
                pending.insert(0, ("sticker", popped_s))
            elif part_emojis:
                popped_e = part_emojis.pop()
                part_files.pop(popped_e.asset, None)
                pending.insert(0, ("emoji", popped_e))
            else:
                popped_r = part_role_icons.pop()
                part_files.pop(popped_r.asset, None)
                pending.insert(0, ("role_icon", popped_r))

        raw_parts.append((_make_part(part_num), part_files))

    total_parts = 1 + len(raw_parts)
    if total_parts > 100:
        raise ValueError("Backup requires more than 100 split parts.")

    volumes: list[ArchiveVolume] = []
    final_p1 = replace(p1_backup, part=1, total_parts=total_parts)
    p1_data = build_zip(PRIMARY_MANIFEST, final_p1.to_json(), p1_files)
    if len(p1_data) > max_bytes:
        raise ValueError("Part 1 exceeded Discord's upload limit after finalization.")
    p1_fname = (
        f"backup-{name_slug}-{stamp}.zip"
        if total_parts == 1
        else f"backup-{name_slug}-{stamp}-part1of{total_parts}.zip"
    )
    volumes.append(
        ArchiveVolume(
            filename=p1_fname,
            data=p1_data,
            part=1,
            total_parts=total_parts,
            archive=load_backup(p1_data),
        )
    )

    for part_obj, part_files in raw_parts:
        final_part = replace(part_obj, total_parts=total_parts)
        part_data = build_zip(MEDIA_PART_MANIFEST, final_part.to_json(), part_files)
        if len(part_data) > max_bytes:
            raise ValueError(
                f"Part {final_part.part} exceeded Discord's upload limit after finalization."
            )
        volumes.append(
            ArchiveVolume(
                filename=f"backup-{name_slug}-{stamp}-part{final_part.part}of{total_parts}.zip",
                data=part_data,
                part=final_part.part,
                total_parts=total_parts,
                archive=load_backup(part_data),
            )
        )

    return volumes
