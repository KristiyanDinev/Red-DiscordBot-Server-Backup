"""Turn a live guild into a :class:`GuildBackup`. Read-only: nothing is mutated."""

from __future__ import annotations

import base64
import logging
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, cast

import discord

from .schema import (
    EVERYONE_REF,
    MAX_ASSET_BYTES,
    SCHEMA_VERSION,
    Assets,
    Channel,
    GuildBackup,
    Metadata,
    Overwrite,
    Role,
    Settings,
    SkippedItem,
    detect_image_mime,
    load_backup,
)

log = logging.getLogger("red.serverbackup.exporter")

SUPPORTED_KINDS = {"text", "news", "voice", "stage_voice", "forum", "media", "category"}

NEVER_EXPORTED = (
    ("messages_and_threads", "content is never backed up"),
    ("members_bans_audit_log", "member and moderation data is never backed up"),
    ("webhooks_and_invites", "contain secrets or cannot be recreated"),
    ("emojis_and_stickers", "outside the scope of a structure backup"),
    ("forum_tags_and_defaults", "not part of schema 1.0"),
    ("role_icons_and_gradients", "not part of schema 1.0"),
)


async def export_guild(guild: discord.Guild) -> GuildBackup:
    """Build a validated backup of the guild's structure and metadata."""
    skipped = [SkippedItem(kind="data", name=n, reason=r) for n, r in NEVER_EXPORTED]

    roles: list[Role] = []
    role_refs: dict[int, str] = {}
    for index, role in enumerate(sorted(guild.roles, reverse=True)):  # highest first
        ref = EVERYONE_REF if role.is_default() else f"role:{index}"
        role_refs[role.id] = ref
        roles.append(
            Role(
                id=str(role.id),
                ref=ref,
                name=role.name,
                position=max(role.position, 0),
                permissions=str(role.permissions.value),
                color=role.colour.value,
                hoist=role.hoist,
                mentionable=role.mentionable,
                is_managed=role.managed,
                is_default=role.is_default(),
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
        item = _export_channel(channel, channel_refs, role_refs, skipped)
        (categories if item.type == "category" else channels).append(item)

    def ref_of(channel: discord.abc.GuildChannel | None) -> str | None:
        return channel_refs.get(channel.id) if channel else None

    icon, icon_mime = await _read_asset(guild.icon, "icon", skipped)
    banner, banner_mime = await _read_asset(guild.banner, "banner", skipped)

    return GuildBackup(
        schema_version=SCHEMA_VERSION,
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
            icon_base64=icon,
            icon_mime=icon_mime,
            banner_base64=banner,
            banner_mime=banner_mime,
        ),
        roles=roles,
        categories=categories,
        channels=channels,
        skipped=skipped,
    )


def _export_channel(
    channel: discord.abc.GuildChannel,
    channel_refs: dict[int, str],
    role_refs: dict[int, str],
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
                SkippedItem(kind="overwrite", name=channel.name, reason="target role no longer exists")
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

    category_id = getattr(channel, "category_id", None)
    return Channel(
        id=str(channel.id),
        ref=channel_refs[channel.id],
        name=channel.name,
        type=cast(Any, channel.type.name),
        position=max(channel.position, 0),
        category_ref=channel_refs.get(category_id) if category_id else None,
        topic=getattr(channel, "topic", None),
        slowmode_delay=getattr(channel, "slowmode_delay", 0) or 0,
        nsfw=bool(getattr(channel, "nsfw", False)),
        bitrate=getattr(channel, "bitrate", None),
        user_limit=getattr(channel, "user_limit", None),
        permission_overwrites=overwrites,
    )


async def _read_asset(
    asset: discord.Asset | None, label: str, skipped: list[SkippedItem]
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
        skipped.append(SkippedItem(kind="asset", name=label, reason="unsupported format or too large"))
        return None, None
    return base64.b64encode(data).decode("ascii"), mime


def serialize_backup(backup: GuildBackup, max_bytes: int) -> tuple[bytes, GuildBackup]:
    """Encode to JSON, dropping the banner then the icon if the upload limit requires it.

    The result is re-read with the restore validator, so an export can always be restored.
    """
    data = backup.to_json()
    for label in ("banner", "icon"):
        if len(data) <= max_bytes:
            break
        if getattr(backup.assets, f"{label}_base64") is None:
            continue
        note = SkippedItem(kind="asset", name=label, reason="file exceeded the upload limit")
        backup = replace(
            backup,
            assets=replace(backup.assets, **{f"{label}_base64": None, f"{label}_mime": None}),
            skipped=[*backup.skipped, note],
        )
        data = backup.to_json()
    if len(data) > max_bytes:
        raise ValueError("The backup is larger than the upload limit here.")
    load_backup(data)
    return data, backup
