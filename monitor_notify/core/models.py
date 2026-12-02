"""Core data models.

These are the objects that cross the boundaries between the core
framework and an implementation:

  - ``Item`` is what an adapter returns. It carries identity and display
    fields plus an opaque ``data`` dict for source-specific values.
  - ``Observation`` is an Item plus an observed-at timestamp.
  - ``Watch`` is a persisted monitor definition. Its ``mode`` field
    distinguishes watchlist mode (one item) from stream mode (a query).
  - ``Notification`` is a queued message awaiting delivery.
  - ``Lease`` is the coordination row used by monitor containers.

All dataclasses are JSON-serialisable: ``Item.data``, ``Watch.watch_config``,
``Watch.internal_state``, ``Observation`` (as ``last_observation``), and
``Notification.payload`` all round-trip through JSONB. Implementations
must keep ``data`` and the config dicts JSON-safe (str, int, float, bool,
None, list, dict).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class WatchMode(str, Enum):
    """Which kind of monitoring this watch represents."""

    WATCHLIST = "watchlist"
    """One specific item at a source; fetch returns its current state."""

    STREAM = "stream"
    """A query or feed; fetch returns new items matching the criteria."""


@dataclass(slots=True)
class Item:
    """A reference to something in a source, plus display fields.

    ``external_id`` is the source's own identifier for the item: a SKU,
    a Reddit post ID, an item number. It is stable across runs and is
    used to look the item up on subsequent polls.

    ``title``, ``url``, ``image_url`` are display fields used to build
    the notification. They may be None if the source does not provide
    them.

    ``data`` is an opaque dict carrying whatever else the adapter
    produces and the evaluator needs: price, in_stock, description,
    whatever the source shape permits. The core treats it as a black
    box and passes it through to the evaluator and the notification.
    """

    external_id: str
    title: Optional[str] = None
    url: Optional[str] = None
    image_url: Optional[str] = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "external_id": self.external_id,
            "title": self.title,
            "url": self.url,
            "image_url": self.image_url,
            "data": self.data,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Item":
        return cls(
            external_id=str(payload["external_id"]),
            title=payload.get("title"),
            url=payload.get("url"),
            image_url=payload.get("image_url"),
            data=dict(payload.get("data") or {}),
        )


@dataclass(slots=True)
class Observation:
    """An Item plus the moment it was observed.

    ``observed_at`` is ms since epoch, matching the framework's
    convention for timestamps.
    """

    item: Item
    observed_at: int

    def to_json(self) -> dict[str, Any]:
        return {
            "item": self.item.to_json(),
            "observed_at": int(self.observed_at),
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "Observation":
        return cls(
            item=Item.from_json(payload["item"]),
            observed_at=int(payload["observed_at"]),
        )


@dataclass(slots=True)
class Watch:
    """A persisted monitor definition.

    ``mode`` selects watchlist vs stream behaviour and is set at
    creation time.

    ``external_id`` is set for watchlist mode and identifies the item.
    ``query`` is set for stream mode and is the search term or feed
    identifier.

    ``watch_config`` holds implementation-specific settings (price
    threshold, LLM prompt, channel overrides). The core never reads it;
    it is round-tripped to the adapter and evaluator unchanged.

    ``internal_state`` is adapter-managed opaque state: a last-seen
    cursor for stream mode, a cached ID map, whatever the adapter needs
    to resume. The core never reads it.

    ``last_observation`` is core-managed: the most recent Observation
    returned for this watch. None before the first successful fetch.
    """

    id: Optional[int]
    source_key: str
    mode: WatchMode
    external_id: Optional[str]
    query: Optional[str]
    name: str
    notify_channel_id: Optional[str]
    watch_config: dict[str, Any] = field(default_factory=dict)
    internal_state: dict[str, Any] = field(default_factory=dict)
    last_observation: Optional[Observation] = None
    is_active: bool = True
    created_at: int = 0
    updated_at: int = 0


@dataclass(slots=True)
class Notification:
    """A queued message awaiting delivery.

    ``payload`` is notifier-specific. The Discord notifier expects keys
    like ``title``, ``description``, ``fields``, ``url``, ``image_url``,
    ``color``. A custom notifier may use any schema it likes.

    Claiming follows the same pattern as the polling lease: a consumer
    claims a batch with an atomic update, then delivers, then marks
    delivered or releases the claim.
    """

    id: Optional[int]
    watch_id: int
    channel_id: Optional[str]
    payload: dict[str, Any]
    created_at: int
    delivered_at: Optional[int] = None
    claimed_by: Optional[str] = None
    claimed_at: Optional[int] = None


@dataclass(slots=True)
class Lease:
    """A coordination row for one watch group."""

    group_key: str
    holder_id: Optional[str]
    acquired_at: Optional[int]
    renewed_at: Optional[int]
    released_at: Optional[int]
    reason: Optional[str]

    @property
    def is_idle(self) -> bool:
        return self.released_at is not None

    @property
    def is_expired(self) -> bool:
        # Caller is responsible for comparing renewed_at against the TTL.
        return not self.is_idle and self.renewed_at is not None