"""Watchlist discovery for Hacker News.

Provides a config modal that asks for the minimum score, and wires the
framework's WatchlistDiscovery to it. The channel resolver stores the
channel the command was run in unless an override is configured.
"""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable, List, Optional

import discord

from monitor_notify.core.discovery.watchlist import WatchlistDiscovery
from monitor_notify.core.interfaces.adapter import BaseAdapter
from monitor_notify.core.interfaces.discovery import SearchResult
from monitor_notify.core.persistence.base import Database

from .config import DEFAULT_MIN_SCORE, SOURCE_KEY

logger = logging.getLogger(__name__)

SubmitCallback = Callable[
    [discord.Interaction, dict[str, Any]], Awaitable[None],
]


class ScoreThresholdModal(discord.ui.Modal):
    """Asks for the minimum score that should trigger a notification."""

    def __init__(
        self,
        *,
        submit_callback: SubmitCallback,
        current_threshold: int = DEFAULT_MIN_SCORE,
    ) -> None:
        super().__init__(title="Score threshold")
        self._submit_callback = submit_callback
        self._score = discord.ui.TextInput(
            label="Minimum score",
            description="Notify when the story's score reaches this number.",
            required=True,
            max_length=6,
            default=str(current_threshold),
        )
        self.add_item(self._score)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self._score.value or "").strip()
        try:
            value = int(raw)
        except ValueError:
            await interaction.response.send_message(
                "Minimum score must be a whole number.", ephemeral=True,
            )
            return
        if value < 0:
            await interaction.response.send_message(
                "Minimum score must be non-negative.", ephemeral=True,
            )
            return
        await self._submit_callback(interaction, {"min_score": value})


def _config_modal_factory(
    interaction: discord.Interaction,
    result: SearchResult,
    on_submit: SubmitCallback,
) -> discord.ui.Modal:
    return ScoreThresholdModal(
        submit_callback=on_submit,
        current_threshold=DEFAULT_MIN_SCORE,
    )


def build_discovery(
    *,
    database: Database,
    adapter: BaseAdapter,
    notify_channel_id: Optional[str] = None,
) -> List[WatchlistDiscovery]:
    """Return the discovery modules this implementation registers."""

    if notify_channel_id:
        def _channel_resolver(_interaction: discord.Interaction) -> Optional[str]:
            return notify_channel_id
    else:
        def _channel_resolver(interaction: discord.Interaction) -> Optional[str]:
            channel_id = getattr(interaction, "channel_id", None)
            return str(channel_id) if channel_id else None

    return [WatchlistDiscovery(
        database=database,
        adapter=adapter,
        source_key=SOURCE_KEY,
        channel_resolver=_channel_resolver,
        config_modal_factory=_config_modal_factory,
        command_group=None,
    )]