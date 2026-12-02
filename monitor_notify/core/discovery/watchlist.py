"""Watchlist discovery: /search, /watch, /show_watchlist.

Uses the adapter's `search()` method for the /search UI and the
WatchRepository for persistence. The search UI is a paginated
Discord LayoutView with a Watch or Unwatch button on each result.

The implementation provides:

  - channel_resolver: where notifications for a new watch should go.
  - config_modal_factory: what config to ask for before creating a
    watch. Optional.

Everything else — the search call, the pagination, the button state,
the reload after each action — is framework-owned and identical across
implementations.
"""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Any, Awaitable, Callable, List, Optional

import discord
from discord import app_commands

from ..interfaces.adapter import BaseAdapter
from ..interfaces.discovery import BaseDiscovery, SearchResult
from ..models import Watch, WatchMode
from ..persistence.base import Database

logger = logging.getLogger(__name__)

ITEMS_PER_PAGE = 5
VIEW_TIMEOUT_SECONDS = 300
MAX_SEARCH_RESULTS = 10
WATCH_NAME_MAX_CHARS = 100

ChannelResolver = Callable[[discord.Interaction], Optional[str]]
SubmitCallback = Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]]
ConfigModalFactory = Callable[
    [discord.Interaction, SearchResult, SubmitCallback],
    discord.ui.Modal,
]


def _default_channel_resolver(interaction: discord.Interaction) -> Optional[str]:
    """Default: notify in the channel where the command was invoked."""
    channel_id = getattr(interaction, "channel_id", None)
    return str(channel_id) if channel_id else None


def _clean_title(title: Optional[str], fallback: str) -> str:
    text = (title or "").strip()
    return text[:WATCH_NAME_MAX_CHARS] if text else fallback


def _render_field_value(value: Any) -> Optional[str]:
    """Render a data field for inline display. Skip non-scalar values."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float, str)):
        text = str(value)
        return text if len(text) <= 80 else text[:77] + "…"
    return None


# ---------------------------------------------------------------------------
# Paginated search results view
# ---------------------------------------------------------------------------

class _SearchResultsView(discord.ui.LayoutView):
    """Paginated search results with a Watch / Unwatch button per row."""

    def __init__(
        self,
        *,
        database: Database,
        adapter: BaseAdapter,
        source_key: str,
        query: str,
        results: List[SearchResult],
        channel_resolver: ChannelResolver,
        config_modal_factory: Optional[ConfigModalFactory],
    ) -> None:
        super().__init__(timeout=VIEW_TIMEOUT_SECONDS)
        self._db = database
        self._adapter = adapter
        self._source_key = source_key
        self._query = query
        self._results = results
        self._channel_resolver = channel_resolver
        self._config_modal_factory = config_modal_factory
        self.page = 0
        self.message: Optional[discord.Message] = None
        self._watched_ids: set[str] = set()
        self._rebuild_watched_snapshot()
        self._rebuild()

    # ------------------------------------------------------------------
    # Data helpers
    # ------------------------------------------------------------------

    def _rebuild_watched_snapshot(self) -> None:
        """Refresh the set of external_ids that are currently watched
        for this source. Reads the repo once per call."""
        try:
            watches = self._db.watches.list_by_source(self._source_key)
        except Exception:
            logger.exception("Failed to load watched set for %s", self._source_key)
            watches = []
        self._watched_ids = {
            w.external_id for w in watches
            if w.mode == WatchMode.WATCHLIST and w.external_id
        }

    @property
    def page_count(self) -> int:
        return max(1, math.ceil(len(self._results) / ITEMS_PER_PAGE))

    @property
    def current_results(self) -> List[SearchResult]:
        start = self.page * ITEMS_PER_PAGE
        return self._results[start:start + ITEMS_PER_PAGE]

    # ------------------------------------------------------------------
    # Layout construction
    # ------------------------------------------------------------------

    def _build_result_block(
        self, result: SearchResult, *, absolute_index: int,
    ) -> discord.ui.Container:
        watched = result.external_id in self._watched_ids
        title = result.title or result.external_id
        text = f"### {absolute_index}. {title}\n"
        text += f"**ID:** `{result.external_id}`  •  "
        text += f"**Status:** {'Watched' if watched else 'Not watched'}"

        data_lines: List[str] = []
        for key, value in (result.data or {}).items():
            rendered = _render_field_value(value)
            if rendered is None:
                continue
            label = str(key).replace("_", " ").title()
            data_lines.append(f"**{label}:** {rendered}")
        if data_lines:
            text += "\n" + "  •  ".join(data_lines)

        if result.url:
            text += f"\n[View source]({result.url})"

        button = discord.ui.Button(
            label="Unwatch" if watched else "Watch",
            style=(
                discord.ButtonStyle.danger if watched
                else discord.ButtonStyle.success
            ),
        )

        async def callback(interaction: discord.Interaction) -> None:
            await self._handle_row(interaction, result)

        button.callback = callback

        if result.image_url:
            section = discord.ui.Section(
                text,
                accessory=discord.ui.Thumbnail(
                    result.image_url,
                    description=title[:256],
                ),
            )
            return discord.ui.Container(
                section, discord.ui.ActionRow(button),
            )
        return discord.ui.Container(
            discord.ui.Section(text, accessory=button),
        )

    def _rebuild(self) -> None:
        self.clear_items()
        start = self.page * ITEMS_PER_PAGE
        for offset, result in enumerate(self.current_results):
            self.add_item(
                self._build_result_block(result, absolute_index=start + offset + 1)
            )

        nav = discord.ui.ActionRow()
        prev_button = discord.ui.Button(
            label="Previous",
            style=discord.ButtonStyle.secondary,
            disabled=self.page == 0,
        )
        prev_button.callback = self._previous_page
        nav.add_item(prev_button)
        nav.add_item(discord.ui.Button(
            label=f"Page {self.page + 1}/{self.page_count}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
        ))
        next_button = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= self.page_count - 1,
        )
        next_button.callback = self._next_page
        nav.add_item(next_button)
        self.add_item(nav)

    # ------------------------------------------------------------------
    # Row action
    # ------------------------------------------------------------------

    async def _handle_row(
        self, interaction: discord.Interaction, result: SearchResult,
    ) -> None:
        if result.external_id in self._watched_ids:
            await self._unwatch(interaction, result)
        else:
            await self._watch(interaction, result)

    async def _unwatch(
        self, interaction: discord.Interaction, result: SearchResult,
    ) -> None:
        try:
            watch = await asyncio.to_thread(
                self._db.watches.get_by_external_id,
                self._source_key,
                result.external_id,
            )
        except Exception:
            logger.exception(
                "Failed to look up watch for %s", result.external_id,
            )
            await interaction.response.send_message(
                "Could not look up that watch; try again shortly.",
                ephemeral=True,
            )
            return

        if watch is None or watch.id is None:
            await interaction.response.send_message(
                "That watch no longer exists.", ephemeral=True,
            )
            await self._refresh(interaction)
            return

        try:
            removed = await asyncio.to_thread(
                self._db.watches.delete, watch.id,
            )
        except Exception:
            logger.exception("Failed to delete watch %s", watch.id)
            await interaction.response.send_message(
                "Could not remove that watch; try again shortly.",
                ephemeral=True,
            )
            return

        if not removed:
            await interaction.response.send_message(
                "That watch no longer exists.", ephemeral=True,
            )
            await self._refresh(interaction)
            return

        await self._refresh(interaction)
        await interaction.followup.send(
            f"Unwatched **{result.title or result.external_id}**.",
            ephemeral=True,
        )

    async def _watch(
        self, interaction: discord.Interaction, result: SearchResult,
    ) -> None:
        """Open the config modal (if any) and create the watch."""

        async def on_submit(
            modal_interaction: discord.Interaction,
            watch_config: dict[str, Any],
        ) -> None:
            await self._create_watch(
                modal_interaction, result, watch_config,
            )

        channel_id = self._channel_resolver(interaction)

        if self._config_modal_factory is None:
            # No config to collect; create immediately.
            await self._create_watch(
                interaction, result, {}, channel_id=channel_id,
            )
            return

        try:
            modal = self._config_modal_factory(
                interaction, result, on_submit,
            )
        except Exception:
            logger.exception(
                "Config modal factory raised for %s", result.external_id,
            )
            await interaction.response.send_message(
                "Could not open the configuration form; try again.",
                ephemeral=True,
            )
            return

        if modal is None:
            await self._create_watch(
                interaction, result, {}, channel_id=channel_id,
            )
            return

        # Attach the channel id so on_submit can use it without
        # re-deriving it from the modal interaction (which has a
        # different channel context than the original command).
        modal._monitor_notify_channel_id = channel_id  # type: ignore[attr-defined]
        await interaction.response.send_modal(modal)

    async def _create_watch(
        self,
        interaction: discord.Interaction,
        result: SearchResult,
        watch_config: dict[str, Any],
        *,
        channel_id: Optional[str] = None,
    ) -> None:
        if channel_id is None:
            channel_id = getattr(
                interaction, "_monitor_notify_channel_id", None,
            ) or self._channel_resolver(interaction)

        watch = Watch(
            id=None,
            source_key=self._source_key,
            mode=WatchMode.WATCHLIST,
            external_id=result.external_id,
            query=None,
            name=_clean_title(result.title, result.external_id),
            notify_channel_id=channel_id,
            watch_config=watch_config,
            internal_state={},
            last_observation=None,
            is_active=True,
        )

        try:
            await asyncio.to_thread(self._db.watches.create, watch)
        except Exception as exc:
            logger.exception(
                "Failed to create watch for %s", result.external_id,
            )
            message = (
                "That product is already on the watchlist."
                if "unique" in str(exc).lower() or "duplicate" in str(exc).lower()
                else "Could not save the watch; try again shortly."
            )
            try:
                await interaction.response.send_message(message, ephemeral=True)
            except discord.InteractionResponded:
                await interaction.followup.send(message, ephemeral=True)
            return

        await self._refresh(interaction)
        try:
            await interaction.response.send_message(
                f"Watching **{watch.name}**.", ephemeral=True,
            )
        except discord.InteractionResponded:
            await interaction.followup.send(
                f"Watching **{watch.name}**.", ephemeral=True,
            )

    async def _refresh(self, interaction: discord.Interaction) -> None:
        """Reload watched state and re-render the view in place."""
        self._rebuild_watched_snapshot()
        self._rebuild()
        try:
            if interaction.response.is_done():
                await interaction.message.edit(view=self)  # type: ignore[union-attr]
            else:
                await interaction.response.edit_message(view=self)
        except Exception:
            logger.exception("Failed to refresh search results view.")

    # ------------------------------------------------------------------
    # Pagination
    # ------------------------------------------------------------------

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        if self.page == 0:
            await interaction.response.defer()
            return
        self.page -= 1
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        if self.page >= self.page_count - 1:
            await interaction.response.defer()
            return
        self.page += 1
        self._rebuild()
        await interaction.response.edit_message(view=self)


# ---------------------------------------------------------------------------
# Discovery module
# ---------------------------------------------------------------------------

class WatchlistDiscovery(BaseDiscovery):
    """Provides /search, /watch, /show_watchlist for one source."""

    def __init__(
        self,
        *,
        database: Database,
        adapter: BaseAdapter,
        source_key: str,
        channel_resolver: Optional[ChannelResolver] = None,
        config_modal_factory: Optional[ConfigModalFactory] = None,
        command_group: Optional[str] = None,
    ) -> None:
        if not source_key:
            raise ValueError("source_key is required")
        self._db = database
        self._adapter = adapter
        self.source_key = source_key
        self._channel_resolver = channel_resolver or _default_channel_resolver
        self._config_modal_factory = config_modal_factory
        self._command_group = command_group

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(self, bot: discord.Client) -> None:
        if self._command_group:
            group = app_commands.Group(
                name=self._command_group,
                description=f"{self.source_key} monitoring commands",
            )
            self._register_commands(group)
            bot.tree.add_command(group)
        else:
            self._register_commands(bot.tree)

    def _register_commands(self, target: Any) -> None:

        @target.command(
            name="search",
            description=f"Search {self.source_key} and manage watch results.",
        )
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def search(
            interaction: discord.Interaction,
            query: str,
        ) -> None:
            query = query.strip()
            if not query:
                await interaction.response.send_message(
                    "Search query cannot be empty.", ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                results = await asyncio.to_thread(
                    self._adapter.search, query,
                )
            except Exception:
                logger.exception("Adapter search failed for %s", self.source_key)
                await interaction.followup.send(
                    f"The {self.source_key} search failed. "
                    "Check the bot logs for details.",
                    ephemeral=True,
                )
                return

            if not results:
                await interaction.followup.send(
                    f"No results for `{query}`.", ephemeral=True,
                )
                return

            view = _SearchResultsView(
                database=self._db,
                adapter=self._adapter,
                source_key=self.source_key,
                query=query,
                results=list(results)[:MAX_SEARCH_RESULTS],
                channel_resolver=self._channel_resolver,
                config_modal_factory=self._config_modal_factory,
            )
            message = await interaction.followup.send(
                view=view, ephemeral=True, wait=True,
            )
            view.message = message

        @target.command(
            name="watch",
            description=(
                f"Watch a specific {self.source_key} item by ID."
            ),
        )
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def watch(
            interaction: discord.Interaction,
            external_id: str,
            name: Optional[str] = None,
        ) -> None:
            external_id = external_id.strip()
            if not external_id:
                await interaction.response.send_message(
                    "ID cannot be empty.", ephemeral=True,
                )
                return

            channel_id = self._channel_resolver(interaction)

            async def create(watch_config: dict[str, Any]) -> None:
                watch = Watch(
                    id=None,
                    source_key=self.source_key,
                    mode=WatchMode.WATCHLIST,
                    external_id=external_id,
                    query=None,
                    name=_clean_title(name, external_id),
                    notify_channel_id=channel_id,
                    watch_config=watch_config,
                    internal_state={},
                    last_observation=None,
                    is_active=True,
                )
                try:
                    await asyncio.to_thread(self._db.watches.create, watch)
                except Exception as exc:
                    logger.exception(
                        "Failed to create watch for %s", external_id,
                    )
                    message = (
                        "That item is already watched."
                        if "unique" in str(exc).lower()
                        or "duplicate" in str(exc).lower()
                        else "Could not save the watch; try again shortly."
                    )
                    await interaction.followup.send(message, ephemeral=True)
                    return
                await interaction.followup.send(
                    f"Watching `{external_id}`.", ephemeral=True,
                )

            if self._config_modal_factory is None:
                await interaction.response.defer(ephemeral=True)
                await create({})
                return

            async def on_submit(
                modal_interaction: discord.Interaction,
                watch_config: dict[str, Any],
            ) -> None:
                await modal_interaction.response.defer(ephemeral=True)
                # Reuse the outer `create` with the modal's config.
                watch = Watch(
                    id=None,
                    source_key=self.source_key,
                    mode=WatchMode.WATCHLIST,
                    external_id=external_id,
                    query=None,
                    name=_clean_title(name, external_id),
                    notify_channel_id=channel_id,
                    watch_config=watch_config,
                    internal_state={},
                    last_observation=None,
                    is_active=True,
                )
                try:
                    await asyncio.to_thread(self._db.watches.create, watch)
                except Exception as exc:
                    logger.exception(
                        "Failed to create watch for %s", external_id,
                    )
                    message = (
                        "That item is already watched."
                        if "unique" in str(exc).lower()
                        or "duplicate" in str(exc).lower()
                        else "Could not save the watch; try again shortly."
                    )
                    await modal_interaction.followup.send(
                        message, ephemeral=True,
                    )
                    return
                await modal_interaction.followup.send(
                    f"Watching `{external_id}`.", ephemeral=True,
                )

            try:
                # Build a synthetic SearchResult for the modal factory.
                stub = SearchResult(
                    external_id=external_id,
                    title=name or external_id,
                )
                modal = self._config_modal_factory(
                    interaction, stub, on_submit,
                )
            except Exception:
                logger.exception(
                    "Config modal factory raised for %s", external_id,
                )
                await interaction.response.send_message(
                    "Could not open the configuration form; try again.",
                    ephemeral=True,
                )
                return

            if modal is None:
                await interaction.response.defer(ephemeral=True)
                await create({})
                return

            await interaction.response.send_modal(modal)

        @target.command(
            name="show_watchlist",
            description=f"Show and manage all {self.source_key} watches.",
        )
        @app_commands.default_permissions(administrator=True)
        @app_commands.checks.has_permissions(administrator=True)
        async def show_watchlist(interaction: discord.Interaction) -> None:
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

            watchlist = [w for w in watches if w.mode == WatchMode.WATCHLIST]
            if not watchlist:
                await interaction.followup.send(
                    "The watchlist is empty.", ephemeral=True,
                )
                return

            lines = [f"**{self.source_key} watchlist**"]
            for w in watchlist:
                lines.append(
                    f"`{w.external_id}` — {w.name}"
                    + (
                        f"  (id={w.id})" if w.id is not None else ""
                    )
                )
            text = "\n".join(lines)
            if len(text) > 1900:
                text = text[:1900] + "\n…(truncated)"

            await interaction.followup.send(text, ephemeral=True)