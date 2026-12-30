# Red-DiscordBot ServerBackup

[![Red-DiscordBot](https://img.shields.io/badge/Red--DiscordBot-V3-red.svg)](https://github.com/Cog-Creators/Red-DiscordBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![End User Data](https://img.shields.io/badge/End%20User%20Data-None%20Stored-brightgreen.svg)](#privacy--end-user-data)

A [Red-DiscordBot v3](https://docs.discord.red/) cog repository providing **ServerBackup** — a Discord server structure and media backup/restore extension.

---

## Features

- **Zero external dependencies** — built with Red's bundled `discord.py` and the Python standard library only (`zipfile`, `json`, etc.).
- **Compact `.zip` archive format (Schema v2.0)** — stores `backup.json` alongside raw binary assets (no base64 bloat), while remaining backwards-compatible with legacy Schema v1.0 `.json` backups on restore.
- **Automatic multi-part splitting** — if a large boosted server's backup exceeds Discord's upload limit, it automatically splits into numbered `.zip` volumes (`part1ofN.zip`, `part2ofN.zip`, …) that you restore in order using `/backup-restore`.
- **Non-destructive structure merge + clean media recreation** — roles and channels are never deleted (matched and updated only where they differ), while existing custom emojis, stickers, and matched forum/media tags are deleted first and recreated cleanly from the backup.
- **Dry-run preview & confirmation** — displays a summary of roles, channels, forum tags, emojis, and stickers to create, update, or delete, flags roles with dangerous permissions, and warns before Community-to-non-Community downgrades.
- **Private delivery** — backup archives and full `restore-report.txt` logs are delivered ephemerally (slash commands) or via DM so private channel names and permission structures aren't exposed publicly.
- **Rate-limit resilient** — paces API writes, retries transient failures, and handles Discord's strict role/channel/emoji/sticker rate limits gracefully.
- **Hybrid commands** — supports both slash commands (`/backup-create`, `/backup-restore`) and traditional prefix commands.

---

## Requirements

- **Red-DiscordBot:** `3.5.26` or newer (`discord.py >= 2.6`)
- **Python:** `3.10` or newer
- **Bot permissions (for restore):** **Administrator**, with the bot's highest role positioned above any roles you want updated or reordered.

---

## Installation

Replace `[p]` with your bot's prefix.

1. Make sure Downloader is loaded:
   ```text
   [p]load downloader
   ```
2. Add this repository:
   ```text
   [p]repo add serverbackup https://github.com/KristiyanDinev/Red-DiscordBot-Server-Backup
   ```
3. Install and load the cog:
   ```text
   [p]cog install serverbackup serverbackup
   [p]load serverbackup
   ```
4. *(Recommended)* Enable and sync slash commands (note: `serverbackup` is lowercase/case-sensitive):
   ```text
   [p]slash enablecog serverbackup
   [p]slash sync
   ```
   > **Tip:** Verify both commands are enabled (`+` in green) with `[p]slash list`. To sync immediately in a single server instead of waiting for global sync, run `[p]slash sync <server_id>` (you may need to reload your Discord client afterward).

---

## Commands

| Command | Description | Permissions |
| --- | --- | --- |
| `/backup-create [include_media]`<br>`[p]backup-create [include_media]` | Exports the current server's structure and media as a versioned `.zip` archive (auto-split into numbered parts if larger than Discord's upload limit; 30s cooldown per server). `include_media` defaults to `True`; set to `False` to exclude custom emojis and stickers. Delivered ephemerally for slash commands or via DM for prefix commands. | Server Owner or Administrator |
| `/backup-restore <attachment> [confirm] [include_media]`<br>`[p]backup-restore [confirm] [include_media]` *(with `.zip` or legacy `.json` attached)* | Validates the backup file (`.zip` v2.0, continuation part, or legacy v1.0 `.json`), shows a dry-run preview with **Confirm** / **Cancel** buttons, and restores into the server. Set `confirm: True` to skip the button (never skipped for Community downgrades). Set `include_media: False` to skip restoring emojis and stickers (leaving existing ones untouched). | Server Owner or Administrator (Bot must have Administrator) |

> **Security note:** Access checks intentionally require the caller to be the **server owner** or have the server's **Administrator** permission. Bot-owner overrides do not bypass this check, and non-owners cannot use the bot to modify roles at or above their own highest role.

---

## What Is Backed Up

### Included (Schema v2.0 `.zip`)
- **Roles:** names, hierarchy order, permissions, primary color, **gradient / holographic colors** (`secondary_colour` / `tertiary_colour`, requires `ENHANCED_ROLE_COLORS` on the target server), **role icons** (Unicode emojis or custom images up to 256 KB, requires Boost Tier 2 / `ROLE_ICONS`), hoist, mentionable, `@everyone` permissions, and mapping for integration-managed roles in overwrites.
- **Categories & Channels:** `text`, `news` (Announcement), `voice`, `stage_voice`, `forum`, and `media` channels — including positions, parent categories, topics, slowmode, NSFW flags, voice bitrate/user limits, and role permission overwrites.
- **Forum & Media Settings:** `available_tags` (name, moderated flag, Unicode or custom emoji), `default_reaction_emoji`, `default_sort_order`, `default_layout` (forum channels), `default_thread_slowmode_delay`, `default_auto_archive_duration`, `require_tag`, and `hide_media_download_options` (media channels).
- **Custom Emojis** *(when `include_media=True`)*: static and animated custom emojis (image data, names, and role restrictions). Integration-managed emojis (e.g. Twitch) are skipped.
- **Custom Stickers** *(when `include_media=True`)*: guild stickers (PNG, APNG, GIF, and Lottie metadata/assets; Lottie uploads require a Partnered or Verified target server).
- **Server Settings:** verification level, default notifications, explicit content filter, AFK timeout, and AFK / system / rules / public updates channel links.
- **Server Assets:** server icon and banner (animated assets and banners require the target server to have the matching boost feature).

### Excluded (By Design)
- Messages and threads
- Members, bans, and audit logs
- Member-specific channel permission overwrites
- Webhooks and invites

---

## Restore Behavior

- **Roles & channels are never deleted.** Extra roles or channels in the target server are left untouched. Roles match by name (and managed status); channels match by name, type, and parent category. Role overwrites from the backup are merged onto matched channels while existing overwrites for other roles or members are preserved.
- **Emojis, stickers, and forum tags are recreated from scratch:**
  - When restoring a primary backup that includes media with `include_media=True`, existing non-managed custom emojis and existing stickers in the target server are **deleted first**, then recreated from the backup (up to the target server's boost slot limits). Set `include_media=False` to leave existing emojis and stickers untouched.
  - On matched Forum and Media channels (when the backup contains forum settings), existing tags are **replaced from scratch** with the backup's tags.
- **Multi-part backups:** When a backup is split into `part1ofN.zip` … `partNofN.zip`, restore Part 1 first, then run `/backup-restore` on Parts 2 through N in order. Continuation parts **never delete anything**, skip emojis/stickers already present by name (making them safe to re-run if you hit Discord's hourly emoji creation rate limit), apply any overflow role icons, and automatically link deferred custom emojis back onto forum tags and default reactions.
- **Legacy v1.0 `.json` backups:** Still accepted directly by `/backup-restore`. Existing emojis, stickers, role icons/gradients, and forum tags are left untouched when restoring a v1.0 file.
- **Boost & perk gating:** Role gradients (`ENHANCED_ROLE_COLORS`), role icons (`ROLE_ICONS`), banners (`BANNER`), animated icons/banners, and emoji/sticker slot counts depend on the target server's boost level/features; missing perks are skipped cleanly and logged.
- **Community servers:** Restoring a Community server backup onto a non-Community server shows a mandatory confirmation warning, skips rules/public-updates channel links, and downgrades Announcement, Stage, Forum, and Media channels to standard text/voice channels where needed (forum tags/defaults are skipped on downgraded channels).
- **Reporting:** When finished, a concise count summary (`Created | Updated | Deleted | Skipped | Failed`) and a full `restore-report.txt` breakdown are sent privately.

---

## Privacy & End User Data

> This cog does not persistently store any data about users.

All exports are generated on demand and delivered directly to the invoking administrator.

---

## License

Released under the [MIT License](LICENSE).
