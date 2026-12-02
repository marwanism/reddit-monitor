"""Stream discovery: /create, /list, /delete.

For sources where the user defines a query and the framework notifies
on new matches. No search UI, no per-item buttons — the whole point is
that the user is not picking items, they are describing a criterion.

The implementation provides a channel_resolver, same as watchlist.
No config modal: stream watches usually need the query and nothing
else, and the query is the command argument.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, List, Optional

import discord
from discord import app_commands

from ..interfaces.adapter import BaseAdapter
from ..interfaces.discovery import BaseDiscovery
from ..models import Watch, WatchMode
from ..persistence.base import Database

logger = logging.getLogger(__name__)

ChannelResolver = Callable[[discord.Interaction], Optional[str]]
NAME_MAX_CHARS = 100


def _default_channel_resolver(interaction: discord.Interaction) -> Optional[str]:
    channel_id = getattr(interaction, "channel_id", None)
    return str(channel_id) if channel_id else None


def _clean_name(name: Optional[str], fallback: str) -> str:
    text = (name or "").strip()
    return text[:NAME_MAX_CHARS] if text else fallback[:NAME_MAX_CHARS]


class StreamDiscovery(BaseDiscovery):
    """Provides /create, /list, /delete for one source."""

    def __init__(
        self,
        *,
        database: Database,
        adapter: BaseAdapter,
        source_key: str,
        channel_resolver: Optional[ChannelResolver] = None,
        command_group: Optional[str] = None,
    ) -> None:
        if not source_key:
            raise ValueError("source_key is required")
        self._db = database
        self._adapter = adapter
        self.source_key = source_key
        self._channel_resolver = channel_resolver or _default_channel_resolver
        self._command_group = command_group

    def register(self, bot: discord.Client) -> None:
        if self._command_group:
            group = app_commands.Group(
                name=self._command_group,
                description=f"{self.source_key} stream monitoring",
            )
            self._register_commands(group)
            bot.tree.add_command(group)
        else:
            self._register_commands(bot.tree)

    def _register_commands(self, target: Any) -> None:

        @target.command(
            name="create",
            description=(
                f"Monitor {self.source_key} for new items matching a query."
            ),
        )
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def create(
            interaction: discord.Interaction,
            query: str,
            name: Optional[str] = None,
        ) -> None:
            query = query.strip()
            if not query:
                await interaction.response.send_message(
                    "Query cannot be empty.", ephemeral=True,
                )
                return

            channel_id = self._channel_resolver(interaction)

            watch = Watch(
                id=None,
                source_key=self.source_key,
                mode=WatchMode.STREAM,
                external_id=None,
                query=query,
                name=_clean_name(name, query),
                notify_channel_id=channel_id,
                watch_config={},
                internal_state={},
                last_observation=None,
                is_active=True,
            )

            await interaction.response.defer(ephemeral=True)
            try:
                created = await asyncio.to_thread(
                    self._db.watches.create, watch,
                )
            except Exception as exc:
                logger.exception("Failed to create stream watch.")
                message = (
                    "A watch for that query already exists."
                    if "unique" in str(exc).lower()
                    or "duplicate" in str(exc).lower()
                    else "Could not save the watch; try again shortly."
                )
                await interaction.followup.send(message, ephemeral=True)
                return

            await interaction.followup.send(
                f"Monitoring `{query}` (id={created.id}).",
                ephemeral=True,
            )

        @target.command(
            name="list",
            description=f"List all {self.source_key} stream watches.",
        )
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def list_watches(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                watches = await asyncio.to_thread(
                    self._db.watches.list_by_source, self.source_key,
                )
            except Exception:
                logger.exception(
                    "Failed to list watches for %s", self.source_key,
                )
                await interaction.followup.send(
                    "Could not list watches; check the bot logs.",
                    ephemeral=True,
                )
                return

            stream_watches = [w for w in watches if w.mode == WatchMode.STREAM]
            if not stream_watches:
                await interaction.followup.send(
                    "No stream watches are active.", ephemeral=True,
                )
                return

            lines = [f"**{self.source_key} stream watches**"]
            for w in stream_watches:
                lines.append(
                    f"`id={w.id}` — **{w.name}**  (query: `{w.query}`)"
                )
            text = "\n".join(lines)
            if len(text) > 1900:
                text = text[:1900] + "\n…(truncated)"

            await interaction.followup.send(text, ephemeral=True)

        @target.command(
            name="delete",
            description="Remove a stream watch by id.",
        )
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def delete(
            interaction: discord.Interaction,
            watch_id: int,
        ) -> None:
            await interaction.response.defer(ephemeral=True)
            try:
                watch = await asyncio.to_thread(
                    self._db.watches.get, int(watch_id),
                )
            except Exception:
                logger.exception("Failed to look up watch %s", watch_id)
                await interaction.followup.send(
                    "Could not look up that watch; try again shortly.",
                    ephemeral=True,
                )
                return

            if watch is None or watch.source_key != self.source_key:
                await interaction.followup.send(
                    "No such watch for this source.", ephemeral=True,
                )
                return

            try:
                removed = await asyncio.to_thread(
                    self._db.watches.delete, int(watch_id),
                )
            except Exception:
                logger.exception("Failed to delete watch %s", watch_id)
                await interaction.followup.send(
                    "Could not remove the watch; try again shortly.",
                    ephemeral=True,
                )
                return

            if removed:
                await interaction.followup.send(
                    f"Removed watch `{watch_id}`.", ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    "No such watch.", ephemeral=True,
                )