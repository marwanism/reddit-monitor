from __future__ import annotations

import discord
from discord import app_commands


def owner_only(interaction: discord.Interaction, owner_id: str) -> bool:
    return str(interaction.user.id) == str(owner_id)


def register_feed_commands(bot, repository, owner_id: str) -> None:
    @bot.tree.command(name="feed", description="Manage Reddit feeds.")
    @app_commands.default_permissions(administrator=True)
    async def feed(interaction: discord.Interaction) -> None:
        if not owner_only(interaction, owner_id):
            await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
            return
        await interaction.response.send_message(
            f"{len(repository.list_feeds())} feeds configured.",
            ephemeral=True,
        )

    @bot.tree.command(name="export", description="Export tracker data.")
    @app_commands.default_permissions(administrator=True)
    async def export_data(interaction: discord.Interaction) -> None:
        if not owner_only(interaction, owner_id):
            await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
            return
        await interaction.response.send_message(
            "Use the attached JSON export API to back up all tracker data.",
            ephemeral=True,
        )
