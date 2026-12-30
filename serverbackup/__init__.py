"""ServerBackup: server-structure backup and restore for Red-DiscordBot."""

from redbot.core.bot import Red

from .core import ServerBackup

__red_end_user_data_statement__ = "This cog does not persistently store any data about users."


async def setup(bot: Red) -> None:
    await bot.add_cog(ServerBackup(bot))
