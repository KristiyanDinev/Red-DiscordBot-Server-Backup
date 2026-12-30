"""Versioned backup schema (1.0) and validation, using only the standard library.

Third-party validators would be installed beside Red's pinned packages and can
clash with them, so this module checks types itself.

Snowflakes and permission bitfields are stored as strings so that no JSON tool
rounds them. Objects point at each other through file-local ``ref`` keys.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import types
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from typing import Any, Final, Literal, Union, get_args, get_origin, get_type_hints

SCHEMA_VERSION: Final = "1.0"
MAX_ASSET_BYTES: Final = 10 * 1024 * 1024
EVERYONE_REF: Final = "role:everyone"
DIGITS: Final = r"[0-9]{1,20}"

ChannelKind = Literal["text", "news", "voice", "stage_voice", "forum", "media", "category"]


class BackupValidationError(ValueError):
    """Raised when data is not a usable backup."""


def _limit(**rules: Any) -> Any:
    """Declare constraints: ge/le for numbers, min/max for lengths, pattern for strings."""
    return field(metadata=rules)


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
class Role:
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


@dataclass(kw_only=True)
class SkippedItem:
    kind: str
    name: str
    reason: str


@dataclass(kw_only=True)
class GuildBackup:
    schema_version: Literal["1.0"]
    metadata: Metadata
    settings: Settings
    assets: Assets
    roles: list[Role] = _limit(min=1, max=250)
    categories: list[Channel] = _limit(max=500)
    channels: list[Channel] = _limit(max=500)
    skipped: list[SkippedItem]

    def validate(self) -> None:
        """Check references between objects."""

        def fail(message: str) -> None:
            raise BackupValidationError(message)

        every_channel = [*self.categories, *self.channels]
        if len(every_channel) > 500:
            fail("more than 500 channels and categories")
        refs = [r.ref for r in self.roles] + [c.ref for c in every_channel]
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
        def encode(value: Any) -> str:
            if isinstance(value, datetime):
                return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            raise TypeError(f"cannot serialise {type(value).__name__}")

        return json.dumps(asdict(self), indent=2, ensure_ascii=False, default=encode).encode("utf-8")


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
    """Strictly decode a base64 image, rejecting junk and oversized payloads."""
    if len(data) > MAX_ASSET_BYTES * 4 // 3 + 4:
        raise BackupValidationError(f"{label} is larger than {MAX_ASSET_BYTES} bytes")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BackupValidationError(f"{label} is not valid base64") from exc
    if detect_image_mime(raw) is None:
        raise BackupValidationError(f"{label} is not a PNG, JPEG, GIF or WEBP image")
    return raw


def load_backup(raw: bytes) -> GuildBackup:
    """Parse and fully validate a backup before anything is changed."""
    try:
        return _parse(GuildBackup, json.loads(raw), "", {})
    except BackupValidationError:
        raise
    except RecursionError as exc:
        raise BackupValidationError("JSON is nested too deeply") from exc
    except ValueError as exc:  # bad JSON or bad text encoding
        raise BackupValidationError(f"not valid JSON: {str(exc)[:200]}") from exc
