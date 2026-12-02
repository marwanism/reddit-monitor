"""Discovery interface.

Discovery modules provide the Discord UI for creating and managing
watches. Two reference implementations ship with the skeleton:

  - ``monitor_notify.discovery.watchlist`` — /search + /watch for
    item-by-item selection
  - ``monitor_notify.discovery.stream`` — /create + /list + /delete
    for query-based monitors

An implementation chooses which to import. Both are optional; an
implementation that manages its watches via SQL directly can ship
without discovery and get a read-only /show_watchlist command.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, List, Optional

import discord


@dataclass(slots=True)
class SearchResult:
    """A search hit returned by an adapter's search() method.

    Structurally similar to Item but without an observed_at. Includes a
    flag for whether the result is already a watch, so the discovery UI
    can show Watch/Unwatch correctly.
    """

    external_id: str
    title: str
    url: Optional[str] = None
    image_url: Optional[str] = None
    data: dict[str, Any] = field(default_factory=dict)


class BaseDiscovery(ABC):
    """Provides the watch-creation and watch-management commands."""

    source_key: str = ""

    @abstractmethod
    def register(self, bot: discord.Client) -> None:
        """Register this discovery module's commands with the bot.

        Called once at bot startup. Implementations typically define
        ``@bot.tree.command`` decorated functions inside this method
        so they close over the module's state.
        """
        raise NotImplementedError

    def search(self, query: str) -> Optional[List[SearchResult]]:
        """Return search results for the query, or None if unsupported.

        Delegates to the adapter's search() method. The discovery UI
        calls this; the adapter is the source of truth for whether
        search is available.
        """
        return None