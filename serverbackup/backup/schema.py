"""Versioned backup schema (2.0, with legacy 1.0 import) and ZIP archive validation.

Uses only the Python standard library so no third-party validator can clash with
Red-DiscordBot's pinned dependencies.

Snowflakes and permission bitfields are stored as strings so that no JSON tool
rounds them. Objects point at each other through file-local ``ref`` keys, and
binary assets live as raw files inside the ``.zip`` archive under ``assets/``.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
import posixpath
import re
import types
import zipfile
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from typing import Any, Final, Literal, Union, get_args, get_origin, get_type_hints

SCHEMA_VERSION: Final = "2.0"
LEGACY_SCHEMA_VERSION: Final = "1.0"
PRIMARY_MANIFEST: Final = "backup.json"
MEDIA_PART_MANIFEST: Final = "media_part.json"

MAX_ASSET_BYTES: Final = 10 * 1024 * 1024
MAX_ROLE_ICON_BYTES: Final = 256 * 1024
MAX_EMOJI_BYTES: Final = 256 * 1024
MAX_STICKER_BYTES: Final = 512 * 1024
MAX_JSON_BYTES: Final = 10 * 1024 * 1024
MAX_ARCHIVE_FILES: Final = 1000
MAX_ARCHIVE_UNCOMPRESSED_BYTES: Final = 150 * 1024 * 1024

EVERYONE_REF: Final = "role:everyone"
DIGITS: Final = r"[0-9]{1,20}"
BUNDLE_ID_PATTERN: Final = r"[A-Za-z0-9_-]{4,64}"

ChannelKind = Literal["text", "news", "voice", "stage_voice", "forum", "media", "category"]
StickerFormat = Literal["png", "apng", "gif", "lottie"]
ForumSortOrder = Literal["latest_activity", "creation_date"]
ForumLayout = Literal["not_set", "list_view", "gallery_view"]
AutoArchiveDuration = Literal[60, 1440, 4320, 10080]

MIME_TO_EXT: Final[dict[str, str]] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}
STICKER_FORMAT_TO_EXT: Final[dict[str, str]] = {
    "png": "png",
    "apng": "png",
    "gif": "gif",
    "lottie": "json",
}


class BackupValidationError(ValueError):
    """Raised when data is not a usable backup or media part."""


def _limit(**rules: Any) -> Any:
    """Declare constraints: ge/le for numbers, min/max for lengths, pattern for strings."""
    return field(metadata=rules)


def _check_asset_path(path: str, label: str) -> None:
    if not path or "\\" in path or path.startswith("/") or any(ord(c) < 32 for c in path):
        raise BackupValidationError(f"{label}: invalid asset path {path!r}")
    normalized = posixpath.normpath(path)
    if normalized != path or not normalized.startswith("assets/") or ".." in normalized.split("/"):
        raise BackupValidationError(f"{label}: invalid asset path {path!r}")


# ----- Shared / v2.0 dataclasses -------------------------------------------


@dataclass(kw_only=True)
class Metadata:
    exported_at: datetime
    guild_created_at: datetime
    guild_id: str = _limit(pattern=DIGITS)
    guild_name: str = _limit(min=1, max=100)
    owner_id: str = _limit(pattern=DIGITS)
    is_community: bool
    features: list[str]


@dataclass(kw_only=True)
class Settings:
    verification_level: Literal["none", "low", "medium", "high", "highest"]
    default_notifications: Literal["all_messages", "only_mentions"]
    explicit_content_filter: Literal["disabled", "no_role", "all_members"]
    afk_timeout: Literal[60, 300, 900, 1800, 3600]
    afk_channel_ref: str | None
    system_channel_ref: str | None
    rules_channel_ref: str | None
    public_updates_channel_ref: str | None


@dataclass(kw_only=True)
class Assets:
    icon_asset: str | None
    icon_mime: str | None
    banner_asset: str | None
    banner_mime: str | None

    def validate(self) -> None:
        for label, path, mime in (
            ("icon", self.icon_asset, self.icon_mime),
            ("banner", self.banner_asset, self.banner_mime),
        ):
            if path is None:
                if mime is not None:
                    raise BackupValidationError(f"{label}_mime is set but {label}_asset is null")
            else:
                _check_asset_path(path, label)
                if mime not in MIME_TO_EXT:
                    raise BackupValidationError(f"{label}_mime is not a supported image MIME type")


@dataclass(kw_only=True)
class EmojiRef:
    kind: Literal["unicode", "custom"]
    unicode: str | None = _limit(min=1, max=64)
    emoji_ref: str | None
    emoji_name: str | None = _limit(min=1, max=64)
    emoji_id: str | None = _limit(pattern=DIGITS)

    def validate(self) -> None:
        if self.kind == "unicode":
            if self.unicode is None:
                raise BackupValidationError("unicode EmojiRef requires 'unicode'")
            if any(x is not None for x in (self.emoji_ref, self.emoji_name, self.emoji_id)):
                raise BackupValidationError("unicode EmojiRef must not set custom emoji fields")
        else:
            if self.unicode is not None:
                raise BackupValidationError("custom EmojiRef must not set 'unicode'")
            if all(x is None for x in (self.emoji_ref, self.emoji_name, self.emoji_id)):
                raise BackupValidationError("custom EmojiRef needs emoji_ref, emoji_name or emoji_id")


@dataclass(kw_only=True)
class ForumTag:
    name: str = _limit(min=1, max=20)
    moderated: bool
    emoji: EmojiRef | None


@dataclass(kw_only=True)
class ForumSettings:
    available_tags: list[ForumTag] = _limit(max=20)
    default_reaction_emoji: EmojiRef | None
    default_sort_order: ForumSortOrder | None
    default_layout: ForumLayout | None
    default_thread_slowmode_delay: int = _limit(ge=0, le=21600)
    default_auto_archive_duration: AutoArchiveDuration | None
    require_tag: bool
    hide_media_download_options: bool


@dataclass(kw_only=True)
class Role:
    id: str = _limit(pattern=DIGITS)
    ref: str
    name: str = _limit(min=1, max=100)
    position: int = _limit(ge=0)
    permissions: str = _limit(pattern=DIGITS)
    color: int = _limit(ge=0, le=0xFFFFFF)
    secondary_color: int | None = _limit(ge=0, le=0xFFFFFF)
    tertiary_color: int | None = _limit(ge=0, le=0xFFFFFF)
    icon_unicode: str | None = _limit(min=1, max=64)
    icon_asset: str | None
    icon_mime: str | None
    hoist: bool
    mentionable: bool
    is_managed: bool
    is_default: bool

    def validate(self) -> None:
        if self.tertiary_color is not None and self.secondary_color is None:
            raise BackupValidationError(f"role {self.ref}: tertiary_color requires secondary_color")
        if self.icon_unicode is not None and self.icon_asset is not None:
            raise BackupValidationError(f"role {self.ref}: cannot set both icon_unicode and icon_asset")
        if self.icon_asset is None:
            if self.icon_mime is not None:
                raise BackupValidationError(f"role {self.ref}: icon_mime is set without icon_asset")
        else:
            _check_asset_path(self.icon_asset, f"role {self.ref}")
            if self.icon_mime not in MIME_TO_EXT:
                raise BackupValidationError(f"role {self.ref}: unsupported icon_mime")


@dataclass(kw_only=True)
class Overwrite:
    target_type: Literal["role"]
    target_ref: str
    target_name: str
    allow: str = _limit(pattern=DIGITS)
    deny: str = _limit(pattern=DIGITS)


@dataclass(kw_only=True)
class Channel:
    id: str = _limit(pattern=DIGITS)
    ref: str
    name: str = _limit(min=1, max=100)
    type: ChannelKind
    position: int = _limit(ge=0)
    category_ref: str | None
    topic: str | None = _limit(max=4096)
    slowmode_delay: int = _limit(ge=0, le=21600)
    nsfw: bool
    bitrate: int | None = _limit(ge=8000, le=384000)
    user_limit: int | None = _limit(ge=0, le=10000)
    permission_overwrites: list[Overwrite] = _limit(max=500)
    forum_settings: ForumSettings | None

    def validate(self) -> None:
        if self.forum_settings is not None and self.type not in ("forum", "media"):
            raise BackupValidationError(f"{self.ref}: forum_settings only applies to forum/media")


@dataclass(kw_only=True)
class EmojiItem:
    id: str = _limit(pattern=DIGITS)
    ref: str
    name: str = _limit(min=2, max=32)
    animated: bool
    role_refs: list[str] = _limit(max=250)
    role_names: list[str] = _limit(max=250)
    asset: str
    mime: str

    def validate(self) -> None:
        _check_asset_path(self.asset, f"emoji {self.ref}")
        if self.mime not in MIME_TO_EXT:
            raise BackupValidationError(f"emoji {self.ref}: unsupported mime {self.mime!r}")
        if len(self.role_refs) != len(self.role_names):
            raise BackupValidationError(f"emoji {self.ref}: role_refs and role_names length mismatch")


@dataclass(kw_only=True)
class StickerItem:
    id: str = _limit(pattern=DIGITS)
    ref: str
    name: str = _limit(min=2, max=30)
    description: str = _limit(max=100)
    emoji: str = _limit(min=1, max=200)
    format: StickerFormat
    asset: str

    def validate(self) -> None:
        _check_asset_path(self.asset, f"sticker {self.ref}")


@dataclass(kw_only=True)
class DeferredRoleIcon:
    role_ref: str
    role_name: str = _limit(min=1, max=100)
    is_managed: bool
    asset: str
    mime: str

    def validate(self) -> None:
        _check_asset_path(self.asset, f"role icon {self.role_ref}")
        if self.mime not in MIME_TO_EXT:
            raise BackupValidationError(f"role icon {self.role_ref}: unsupported mime")


@dataclass(kw_only=True)
class DeferredForumEmoji:
    channel_name: str = _limit(min=1, max=100)
    channel_type: Literal["forum", "media"]
    category_name: str | None = _limit(min=1, max=100)
    target: Literal["default_reaction", "tag"]
    tag_name: str | None = _limit(min=1, max=20)
    emoji_ref: str
    emoji_name: str = _limit(min=2, max=32)

    def validate(self) -> None:
        if self.target == "tag" and self.tag_name is None:
            raise BackupValidationError("deferred forum tag emoji requires tag_name")
        if self.target == "default_reaction" and self.tag_name is not None:
            raise BackupValidationError("deferred default_reaction must not set tag_name")


@dataclass(kw_only=True)
class SkippedItem:
    kind: str
    name: str
    reason: str


def _encode_json(obj: Any) -> bytes:
    def encode(value: Any) -> str:
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        raise TypeError(f"cannot serialise {type(value).__name__}")

    return json.dumps(asdict(obj), indent=2, ensure_ascii=False, default=encode).encode("utf-8")


@dataclass(kw_only=True)
class GuildBackup:
    schema_version: Literal["2.0"]
    part: int = _limit(ge=1, le=100)
    total_parts: int = _limit(ge=1, le=100)
    bundle_id: str = _limit(pattern=BUNDLE_ID_PATTERN)
    media_included: bool
    metadata: Metadata
    settings: Settings
    assets: Assets
    roles: list[Role] = _limit(min=1, max=250)
    categories: list[Channel] = _limit(max=500)
    channels: list[Channel] = _limit(max=500)
    emojis: list[EmojiItem] = _limit(max=500)
    stickers: list[StickerItem] = _limit(max=60)
    skipped: list[SkippedItem]

    def validate(self) -> None:
        """Check references between objects."""

        def fail(message: str) -> None:
            raise BackupValidationError(message)

        if self.part != 1:
            fail("primary backup must have part == 1")
        if self.total_parts < 1:
            fail("total_parts must be at least 1")

        every_channel = [*self.categories, *self.channels]
        if len(every_channel) > 500:
            fail("more than 500 channels and categories")
        refs = (
            [r.ref for r in self.roles]
            + [c.ref for c in every_channel]
            + [e.ref for e in self.emojis]
            + [s.ref for s in self.stickers]
        )
        if len(refs) != len(set(refs)):
            fail("duplicate ref values")

        defaults = [r for r in self.roles if r.is_default]
        if len(defaults) != 1 or defaults[0].ref != EVERYONE_REF:
            fail(f"exactly one default role with ref {EVERYONE_REF!r} is required")

        role_refs = {r.ref for r in self.roles}
        category_refs = {c.ref for c in self.categories}
        for category in self.categories:
            if category.type != "category" or category.category_ref is not None:
                fail(f"invalid category {category.ref}")
        for channel in self.channels:
            if channel.type == "category":
                fail(f"category {channel.ref} is listed under channels")
            if channel.category_ref is not None and channel.category_ref not in category_refs:
                fail(f"{channel.ref} points to an unknown category")
        for channel in every_channel:
            targets = [o.target_ref for o in channel.permission_overwrites]
            if len(targets) != len(set(targets)) or not role_refs.issuperset(targets):
                fail(f"{channel.ref} has duplicate or unknown overwrite targets")
        for emoji in self.emojis:
            if not role_refs.issuperset(emoji.role_refs):
                fail(f"{emoji.ref} points to an unknown role")

        kinds = {c.ref: c.type for c in self.channels}
        for name, valid_kinds in (
            ("afk_channel_ref", ("voice",)),
            ("system_channel_ref", ("text", "news")),
            ("rules_channel_ref", ("text", "news")),
            ("public_updates_channel_ref", ("text", "news")),
        ):
            ref = getattr(self.settings, name)
            if ref is not None and kinds.get(ref) not in valid_kinds:
                fail(f"settings.{name} points to a missing or wrong-type channel")

    def to_json(self) -> bytes:
        return _encode_json(self)


@dataclass(kw_only=True)
class MediaPart:
    """Continuation archive (part 2..N) carrying overflow media assets."""

    schema_version: Literal["2.0"]
    part: int = _limit(ge=2, le=100)
    total_parts: int = _limit(ge=2, le=100)
    bundle_id: str = _limit(pattern=BUNDLE_ID_PATTERN)
    guild_name: str = _limit(min=1, max=100)
    exported_at: datetime
    emojis: list[EmojiItem] = _limit(max=500)
    stickers: list[StickerItem] = _limit(max=60)
    role_icons: list[DeferredRoleIcon] = _limit(max=250)
    deferred_forum_emojis: list[DeferredForumEmoji] = _limit(max=1000)
    skipped: list[SkippedItem]

    def validate(self) -> None:
        if self.part > self.total_parts:
            raise BackupValidationError("part cannot exceed total_parts")
        refs = [e.ref for e in self.emojis] + [s.ref for s in self.stickers]
        if len(refs) != len(set(refs)):
            raise BackupValidationError("duplicate ref values in media part")
        emoji_refs = {e.ref for e in self.emojis}
        for link in self.deferred_forum_emojis:
            if link.emoji_ref not in emoji_refs:
                raise BackupValidationError(
                    f"deferred_forum_emojis points to unknown emoji ref {link.emoji_ref!r}"
                )

    def to_json(self) -> bytes:
        return _encode_json(self)


@dataclass(kw_only=True)
class PrimaryBackup:
    """Loaded primary backup (from v2.0 .zip or upgraded legacy v1.0 .json)."""

    backup: GuildBackup
    files: dict[str, bytes]
    legacy_v1: bool = False


@dataclass(kw_only=True)
class MediaPartBackup:
    """Loaded continuation media pack (part 2..N of a split v2.0 .zip backup)."""

    part: MediaPart
    files: dict[str, bytes]


BackupArchive = PrimaryBackup | MediaPartBackup


# ----- Legacy v1.0 dataclasses (read-only backwards compatibility) ---------


@dataclass(kw_only=True)
class _AssetsV1:
    icon_base64: str | None
    icon_mime: str | None
    banner_base64: str | None
    banner_mime: str | None

    def validate(self) -> None:
        for label, data, mime in (
            ("icon", self.icon_base64, self.icon_mime),
            ("banner", self.banner_base64, self.banner_mime),
        ):
            if data is None:
                if mime is not None:
                    raise BackupValidationError(f"{label}_mime is set but {label}_base64 is null")
            elif detect_image_mime(decode_image(data, label)) != mime:
                raise BackupValidationError(f"{label}_mime does not match the image data")


@dataclass(kw_only=True)
class _RoleV1:
    id: str = _limit(pattern=DIGITS)
    ref: str
    name: str = _limit(min=1, max=100)
    position: int = _limit(ge=0)
    permissions: str = _limit(pattern=DIGITS)
    color: int = _limit(ge=0, le=0xFFFFFF)
    hoist: bool
    mentionable: bool
    is_managed: bool
    is_default: bool


@dataclass(kw_only=True)
class _ChannelV1:
    id: str = _limit(pattern=DIGITS)
    ref: str
    name: str = _limit(min=1, max=100)
    type: ChannelKind
    position: int = _limit(ge=0)
    category_ref: str | None
    topic: str | None = _limit(max=4096)
    slowmode_delay: int = _limit(ge=0, le=21600)
    nsfw: bool
    bitrate: int | None = _limit(ge=8000, le=384000)
    user_limit: int | None = _limit(ge=0, le=10000)
    permission_overwrites: list[Overwrite] = _limit(max=500)


@dataclass(kw_only=True)
class _GuildBackupV1:
    schema_version: Literal["1.0"]
    metadata: Metadata
    settings: Settings
    assets: _AssetsV1
    roles: list[_RoleV1] = _limit(min=1, max=250)
    categories: list[_ChannelV1] = _limit(max=500)
    channels: list[_ChannelV1] = _limit(max=500)
    skipped: list[SkippedItem]


def _upgrade_v1(v1: _GuildBackupV1) -> PrimaryBackup:
    files: dict[str, bytes] = {}
    icon_asset: str | None = None
    banner_asset: str | None = None
    if v1.assets.icon_base64 and v1.assets.icon_mime:
        raw = decode_image(v1.assets.icon_base64, "icon")
        ext = MIME_TO_EXT[v1.assets.icon_mime]
        icon_asset = f"assets/guild/icon.{ext}"
        files[icon_asset] = raw
    if v1.assets.banner_base64 and v1.assets.banner_mime:
        raw = decode_image(v1.assets.banner_base64, "banner")
        ext = MIME_TO_EXT[v1.assets.banner_mime]
        banner_asset = f"assets/guild/banner.{ext}"
        files[banner_asset] = raw

    def convert_channel(ch: _ChannelV1) -> Channel:
        return Channel(
            id=ch.id,
            ref=ch.ref,
            name=ch.name,
            type=ch.type,
            position=ch.position,
            category_ref=ch.category_ref,
            topic=ch.topic,
            slowmode_delay=ch.slowmode_delay,
            nsfw=ch.nsfw,
            bitrate=ch.bitrate,
            user_limit=ch.user_limit,
            permission_overwrites=ch.permission_overwrites,
            forum_settings=None,
        )

    backup = GuildBackup(
        schema_version=SCHEMA_VERSION,
        part=1,
        total_parts=1,
        bundle_id="legacyv1",
        media_included=False,
        metadata=v1.metadata,
        settings=v1.settings,
        assets=Assets(
            icon_asset=icon_asset,
            icon_mime=v1.assets.icon_mime,
            banner_asset=banner_asset,
            banner_mime=v1.assets.banner_mime,
        ),
        roles=[
            Role(
                id=r.id,
                ref=r.ref,
                name=r.name,
                position=r.position,
                permissions=r.permissions,
                color=r.color,
                secondary_color=None,
                tertiary_color=None,
                icon_unicode=None,
                icon_asset=None,
                icon_mime=None,
                hoist=r.hoist,
                mentionable=r.mentionable,
                is_managed=r.is_managed,
                is_default=r.is_default,
            )
            for r in v1.roles
        ],
        categories=[convert_channel(c) for c in v1.categories],
        channels=[convert_channel(c) for c in v1.channels],
        emojis=[],
        stickers=[],
        skipped=v1.skipped,
    )
    backup.validate()
    return PrimaryBackup(backup=backup, files=files, legacy_v1=True)


# ----- Parsing & binary validation -----------------------------------------


def _parse(annotation: Any, value: Any, path: str, rules: Any) -> Any:
    """Strictly convert decoded JSON into ``annotation``."""

    def fail(message: str) -> None:
        raise BackupValidationError(f"{path or 'file'}: {message}")

    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):  # only used for "X | None"
        if value is None:
            return None
        annotation = next(a for a in get_args(annotation) if a is not type(None))
        origin = get_origin(annotation)

    if origin is Literal:
        allowed = get_args(annotation)
        if type(value) not in {type(a) for a in allowed} or value not in allowed:
            fail(f"must be one of {', '.join(map(repr, allowed))}")
        return value

    if is_dataclass(annotation):
        if not isinstance(value, dict):
            fail("must be an object")
        hints = get_type_hints(annotation)
        expected = {f.name: f for f in fields(annotation)}
        if unknown := value.keys() - expected.keys():
            fail(f"unknown field {sorted(unknown)[0][:50]!r}")
        if missing := expected.keys() - value.keys():
            fail(f"missing field {sorted(missing)[0]!r}")
        result = annotation(
            **{
                name: _parse(hints[name], value[name], f"{path}.{name}".lstrip("."), spec.metadata)
                for name, spec in expected.items()
            }
        )
        if hasattr(result, "validate"):
            result.validate()
        return result

    if annotation is datetime:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            fail("must be an ISO-8601 timestamp")
        if moment.tzinfo is None:
            fail("timestamp needs a timezone")
        return moment

    expected_type = origin or annotation
    if type(value) is not expected_type:  # so that true is not accepted as an integer
        fail(f"must be of type {expected_type.__name__}")
    if expected_type in (str, list):
        if len(value) < rules.get("min", 0) or len(value) > rules.get("max", len(value)):
            fail("length is out of range")
    if expected_type is int:
        if value < rules.get("ge", value) or value > rules.get("le", value):
            fail("number is out of range")
    if "pattern" in rules and not re.fullmatch(rules["pattern"], value):
        fail("has an invalid format")
    if expected_type is list:
        (item_type,) = get_args(annotation)
        return [_parse(item_type, item, f"{path}.{i}", {}) for i, item in enumerate(value)]
    return value


def detect_image_mime(data: bytes) -> str | None:
    """Identify an image by its magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_image(data: str, label: str) -> bytes:
    """Strictly decode a base64 image (used for legacy v1.0 JSON backups)."""
    if len(data) > MAX_ASSET_BYTES * 4 // 3 + 4:
        raise BackupValidationError(f"{label} is larger than {MAX_ASSET_BYTES} bytes")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BackupValidationError(f"{label} is not valid base64") from exc
    if detect_image_mime(raw) is None:
        raise BackupValidationError(f"{label} is not a PNG, JPEG, GIF or WEBP image")
    return raw


def _validate_image_file(
    files: dict[str, bytes], path: str, expected_mime: str, max_bytes: int, label: str
) -> None:
    raw = files.get(path)
    if raw is None:
        raise BackupValidationError(f"{label}: missing file {path!r} in archive")
    if len(raw) > max_bytes:
        raise BackupValidationError(f"{label}: exceeds {max_bytes} bytes")
    if detect_image_mime(raw) != expected_mime:
        raise BackupValidationError(f"{label}: image data does not match {expected_mime}")


def _validate_sticker_file(
    files: dict[str, bytes], path: str, fmt: StickerFormat, label: str
) -> None:
    raw = files.get(path)
    if raw is None:
        raise BackupValidationError(f"{label}: missing file {path!r} in archive")
    if len(raw) > MAX_STICKER_BYTES:
        raise BackupValidationError(f"{label}: exceeds {MAX_STICKER_BYTES} bytes")
    if fmt in ("png", "apng"):
        if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            raise BackupValidationError(f"{label}: expected PNG/APNG data")
    elif fmt == "gif":
        if not raw.startswith((b"GIF87a", b"GIF89a")):
            raise BackupValidationError(f"{label}: expected GIF data")
    elif fmt == "lottie":
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BackupValidationError(f"{label}: invalid Lottie JSON") from exc
        if not isinstance(parsed, dict):
            raise BackupValidationError(f"{label}: Lottie data must be a JSON object")


def _validate_primary_files(backup: GuildBackup, files: dict[str, bytes]) -> None:
    if backup.assets.icon_asset and backup.assets.icon_mime:
        _validate_image_file(
            files, backup.assets.icon_asset, backup.assets.icon_mime, MAX_ASSET_BYTES, "icon"
        )
    if backup.assets.banner_asset and backup.assets.banner_mime:
        _validate_image_file(
            files, backup.assets.banner_asset, backup.assets.banner_mime, MAX_ASSET_BYTES, "banner"
        )
    for role in backup.roles:
        if role.icon_asset and role.icon_mime:
            _validate_image_file(
                files, role.icon_asset, role.icon_mime, MAX_ROLE_ICON_BYTES, f"role {role.ref} icon"
            )
    for emoji in backup.emojis:
        _validate_image_file(
            files, emoji.asset, emoji.mime, MAX_EMOJI_BYTES, f"emoji {emoji.ref}"
        )
    for sticker in backup.stickers:
        _validate_sticker_file(files, sticker.asset, sticker.format, f"sticker {sticker.ref}")


def _validate_media_part_files(part: MediaPart, files: dict[str, bytes]) -> None:
    for role_icon in part.role_icons:
        _validate_image_file(
            files,
            role_icon.asset,
            role_icon.mime,
            MAX_ROLE_ICON_BYTES,
            f"role icon {role_icon.role_ref}",
        )
    for emoji in part.emojis:
        _validate_image_file(
            files, emoji.asset, emoji.mime, MAX_EMOJI_BYTES, f"emoji {emoji.ref}"
        )
    for sticker in part.stickers:
        _validate_sticker_file(files, sticker.asset, sticker.format, f"sticker {sticker.ref}")


def build_zip(manifest_name: str, manifest_bytes: bytes, files: dict[str, bytes]) -> bytes:
    """Pack a manifest JSON and raw asset bytes into a deterministic .zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr(manifest_name, manifest_bytes)
        for path in sorted(files):
            # Images are already compressed, so store them without wasting CPU on deflate.
            compress = zipfile.ZIP_DEFLATED if path.endswith(".json") else zipfile.ZIP_STORED
            zf.writestr(path, files[path], compress_type=compress)
    return buf.getvalue()


def _read_zip_safely(raw: bytes) -> dict[str, bytes]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw), mode="r")
    except zipfile.BadZipFile as exc:
        raise BackupValidationError("not a valid .zip archive") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ARCHIVE_FILES:
            raise BackupValidationError(f"archive has more than {MAX_ARCHIVE_FILES} entries")
        total_uncompressed = 0
        entries: dict[str, bytes] = {}
        for info in infos:
            if info.is_dir():
                continue
            name = info.filename
            if name in entries:
                raise BackupValidationError(f"duplicate archive entry {name!r}")
            if name not in (PRIMARY_MANIFEST, MEDIA_PART_MANIFEST):
                _check_asset_path(name, "archive")
            if info.file_size < 0 or info.file_size > MAX_ASSET_BYTES:
                raise BackupValidationError(f"archive entry {name!r} is too large")
            total_uncompressed += info.file_size
            if total_uncompressed > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                raise BackupValidationError("archive uncompressed size exceeds safety limit")
            data = zf.read(info)
            if len(data) > MAX_ASSET_BYTES:
                raise BackupValidationError(f"archive entry {name!r} is too large")
            entries[name] = data
        return entries


def _parse_json_bytes(raw: bytes) -> Any:
    if len(raw) > MAX_JSON_BYTES:
        raise BackupValidationError("manifest JSON is too large")
    try:
        return json.loads(raw)
    except RecursionError as exc:
        raise BackupValidationError("JSON is nested too deeply") from exc
    except ValueError as exc:
        raise BackupValidationError(f"not valid JSON: {str(exc)[:200]}") from exc


def load_backup(raw: bytes) -> BackupArchive:
    """Parse and fully validate a .zip backup (v2.0) or legacy .json backup (v1.0)."""
    if raw.startswith(b"PK\x03\x04"):
        entries = _read_zip_safely(raw)
        has_primary = PRIMARY_MANIFEST in entries
        has_part = MEDIA_PART_MANIFEST in entries
        if has_primary == has_part:
            raise BackupValidationError(
                f"archive must contain either {PRIMARY_MANIFEST!r} or {MEDIA_PART_MANIFEST!r}"
            )
        if has_primary:
            payload = _parse_json_bytes(entries[PRIMARY_MANIFEST])
            files = {k: v for k, v in entries.items() if k != PRIMARY_MANIFEST}
            backup = _parse(GuildBackup, payload, "", {})
            _validate_primary_files(backup, files)
            return PrimaryBackup(backup=backup, files=files, legacy_v1=False)
        payload = _parse_json_bytes(entries[MEDIA_PART_MANIFEST])
        files = {k: v for k, v in entries.items() if k != MEDIA_PART_MANIFEST}
        part = _parse(MediaPart, payload, "", {})
        _validate_media_part_files(part, files)
        return MediaPartBackup(part=part, files=files)

    # Legacy v1.0 .json support
    payload = _parse_json_bytes(raw)
    if not isinstance(payload, dict):
        raise BackupValidationError("file: must be a JSON object or .zip archive")
    version = payload.get("schema_version")
    if version == LEGACY_SCHEMA_VERSION:
        v1 = _parse(_GuildBackupV1, payload, "", {})
        return _upgrade_v1(v1)
    if version == SCHEMA_VERSION:
        raise BackupValidationError(
            "schema 2.0 backups must be uploaded as the original .zip archive, not an extracted .json"
        )
    raise BackupValidationError(
        f"unsupported schema_version {version!r}; expected '2.0' (.zip) or legacy '1.0' (.json)"
    )
