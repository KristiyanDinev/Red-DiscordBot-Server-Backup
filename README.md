# Red-DiscordBot ServerBackup

[![Red-DiscordBot](https://img.shields.io/badge/Red--DiscordBot-V3-red.svg)](https://github.com/Cog-Creators/Red-DiscordBot)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![End User Data](https://img.shields.io/badge/End%20User%20Data-None%20Stored-brightgreen.svg)](#privacy--end-user-data)

A [Red-DiscordBot v3](https://docs.discord.red/) cog repository providing **ServerBackup** — a safe, non-destructive Discord server structure backup and restore extension.

---

## Features

- **Zero external dependencies** — built with Red's bundled `discord.py` and the Python standard library only.
- **Non-destructive merge restore** — nothing is ever deleted; existing roles and channels are matched and updated only where they differ, making restores safe to re-run.
- **Dry-run preview & confirmation** — displays a summary of roles/channels to create or update, flags roles with dangerous permissions, and warns before Community-to-non-Community downgrades.
- **Private delivery** — backup JSON files and full `restore-report.txt` logs are delivered ephemerally (slash commands) or via DM so private channel names and permission structures aren't exposed publicly.
- **Rate-limit resilient** — paces API writes, retries transient failures, and handles long rate limits gracefully.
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
| `/backup-create`<br>`[p]backup-create` | Exports the current server's structure as a versioned JSON file (30s cooldown per server). Delivered ephemerally for slash commands or via DM for prefix commands. | Server Owner or Administrator |
| `/backup-restore <attachment> [confirm]`<br>`[p]backup-restore` *(with `.json` attached)* | Validates the backup file, shows a dry-run preview with **Confirm** / **Cancel** buttons, and merges the structure into the server. Set `confirm: True` to skip the button (never skipped for Community downgrades). | Server Owner or Administrator (Bot must have Administrator) |

> **Security note:** Access checks intentionally require the caller to be the **server owner** or have the server's **Administrator** permission. Bot-owner overrides do not bypass this check, and non-owners cannot use the bot to modify roles at or above their own highest role.

---

## What Is Backed Up

### Included (Schema v1.0)
- **Roles:** names, hierarchy order, permissions, colors, hoist, mentionable, `@everyone` permissions, and mapping for integration-managed roles in overwrites.
- **Categories & Channels:** `text`, `news` (Announcement), `voice`, `stage_voice`, `forum`, and `media` channels — including positions, parent categories, topics, slowmode, NSFW flags, voice bitrate/user limits, and role permission overwrites.
- **Server Settings:** verification level, default notifications, explicit content filter, AFK timeout, and AFK / system / rules / public updates channel links.
- **Server Assets:** server icon and banner (automatically dropped if the file exceeds Discord's upload limit; animated assets and banners require the target server to have the matching boost feature).

### Excluded (By Design)
- Messages and threads
- Members, bans, and audit logs
- Member-specific channel permission overwrites
- Webhooks and invites
- Emojis and stickers
- Forum tags/defaults and role icons/gradients

---

## Restore Behavior

- **Nothing is deleted.** Extra roles or channels in the target server are left untouched.
- **Matching rules:** Roles match by name (and managed status); channels match by name, type, and parent category.
- **Overwrites:** Role overwrites from the backup are merged onto matched channels; existing overwrites for other roles or members are preserved.
- **Community servers:** Restoring a Community server backup onto a non-Community server shows a mandatory confirmation warning, skips rules/public-updates channel links, and downgrades Announcement, Stage, Forum, and Media channels to standard text/voice channels where needed.
- **Reporting:** When finished, a concise count summary and a full `restore-report.txt` breakdown (failed, skipped, updated, created) are sent privately.

---

## Privacy & End User Data

> This cog does not persistently store any data about users.

All exports are generated on demand and delivered directly to the invoking administrator.

---

## License

Released under the [MIT License](LICENSE).
