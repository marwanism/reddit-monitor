"""Adapter interface.

An adapter is the framework's only knowledge of a source. It is
instantiated once per (source_key, container) and reused across poll
cycles. It is responsible for turning a watch into a stream of
observations.

The adapter is called from worker threads by the polling engine; it is
not expected to be async. It may call the shared
``BrowserSessionManager`` which bridges to Playwright's loop
internally, so adapters can be written in ordinary synchronous Python.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Iterable, List, Optional

from ..models import Observation, Watch
from .discovery import SearchResult

if TYPE_CHECKING:
    from ..browser.session_manager import BrowserSessionManager


class BaseAdapter(ABC):
    """Fetches items from a source.

    Subclasses implement ``fetch``. The default implementations of the
    other methods are sufficient for most adapters; override them when
    the source has a more efficient batched query or a search UI.
    """

    #: The source this adapter speaks to. Used for logging and for the
    #: sources registry. Set on each concrete subclass.
    source_key: str = ""

    def __init__(self, session_manager: "BrowserSessionManager") -> None:
        self.session_manager = session_manager

    @abstractmethod
    def fetch(self, watch: Watch) -> Iterable[Observation]:
        """Return observations for this watch.

        Watchlist mode: return a single observation with the item's
        current state. If the item has disappeared from the source,
        return an empty list. If the fetch fails, raise AdapterError,
        SourceUnavailableError, or SourceBlockedError.

        Stream mode: return new items since the last cursor stored in
        ``watch.internal_state``. The adapter is responsible for
        updating ``watch.internal_state`` in place before returning so
        the framework persists the new cursor.

        The framework persists ``watch.last_observation`` to whatever
        the last observation in the returned iterable is; for stream
        mode, adapters that care about a specific "most recent" item
        should order the iterable accordingly.
        """
        raise NotImplementedError

    def fetch_many(
        self,
        watches: List[Watch],
    ) -> dict[int, Iterable[Observation]]:
        """Optional batched fetch.

        The default calls ``fetch`` once per watch. Override this when
        the source supports querying multiple items in one request
        (batched SKU lookup, GraphQL with multiple node IDs, etc.).

        Returns a dict keyed by watch.id. Watches not present in the
        result are treated as failed with AdapterError.
        """
        return {w.id: self.fetch(w) for w in watches if w.id is not None}

    def search(self, query: str) -> Optional[List[SearchResult]]:
        """Search the source for items matching a query.

        Only meaningful in watchlist mode. Return None if the source
        does not support search; the framework will hide the /search
        command for this adapter.
        """
        return None

    def supports_search(self) -> bool:
        """Whether this adapter can serve a /search command."""
        return False