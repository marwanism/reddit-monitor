"""Repository interfaces and the Database facade.

Repositories are thin wrappers around SQL. They return plain Python
objects (Watch, Notification dataclasses from core.models) and never
leak backend-specific types. The Database facade exposes one property
per repository plus lifecycle methods.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Iterable, Optional

from ..config import DATABASE_BACKEND, SQLITE_PATH, DATABASE_URL
from ..models import Notification, Observation, SourceProfile, Watch


# ---------------------------------------------------------------------------
# Repository interfaces
# ---------------------------------------------------------------------------

class SourceRepository(ABC):
    """Manages the sources registry table.

    Sources are declared by the implementation as SourceProfile objects
    (from core.browser.session_manager). This repository mirrors them
    into a database table so foreign keys and reports can reference
    them by key.
    """

    @abstractmethod
    def ensure(self, profiles: Iterable["SourceProfileLike"]) -> None:
        """Upsert one row per profile. Called at startup."""

    @abstractmethod
    def list(self) -> list[dict[str, Any]]:
        """Return every source row."""

    @abstractmethod
    def get(self, key: str) -> Optional[dict[str, Any]]:
        """Return one source row or None."""


class WatchRepository(ABC):
    """CRUD for watches.

    A watch is a persisted monitor definition. See core.models.Watch.
    """

    @abstractmethod
    def list_active(self) -> list[Watch]:
        """Every active watch across every source."""

    @abstractmethod
    def list_by_source(self, source_key: str) -> list[Watch]:
        """Active watches for one source. Used by the polling engine
        to group work per source for batching."""

    @abstractmethod
    def get(self, watch_id: int) -> Optional[Watch]:
        """Single watch by id, active or not."""

    @abstractmethod
    def get_by_external_id(
        self, source_key: str, external_id: str,
    ) -> Optional[Watch]:
        """Watchlist-mode lookup by source and external id."""

    @abstractmethod
    def create(self, watch: Watch) -> Watch:
        """Insert a new watch. Returns it with the assigned id."""

    @abstractmethod
    def update_observation(
        self,
        watch_id: int,
        observation: Optional[Observation],
        internal_state: dict[str, Any],
    ) -> None:
        """Persist the latest observation and the adapter's internal
        state for this watch. Called after every successful poll cycle."""

    @abstractmethod
    def set_active(self, watch_id: int, active: bool) -> bool:
        """Enable or disable a watch. Returns True if the row existed."""

    @abstractmethod
    def delete(self, watch_id: int) -> bool:
        """Remove a watch and its notifications."""

    @abstractmethod
    def count_by_source(self) -> dict[str, int]:
        """Number of active watches per source key."""


class NotificationRepository(ABC):
    """Queue operations for notifications."""

    @abstractmethod
    def enqueue(
        self,
        *,
        watch_id: int,
        channel_id: Optional[str],
        payload: dict[str, Any],
    ) -> int:
        """Append a notification to the queue. Returns its id."""

    @abstractmethod
    def claim_batch(
        self,
        *,
        consumer_id: str,
        limit: int,
        timeout_seconds: float,
    ) -> list[Notification]:
        """Atomically claim up to `limit` undelivered notifications.

        Two consumers running at once (a rolling redeploy) must not
        claim the same row. Claims older than `timeout_seconds` become
        claimable again."""

    @abstractmethod
    def mark_delivered(self, notification_id: int) -> bool:
        """Mark a notification as successfully delivered."""

    @abstractmethod
    def release_claim(
        self, notification_id: int, consumer_id: str,
    ) -> bool:
        """Release a claim so another consumer retries promptly."""

    @abstractmethod
    def count_pending(self) -> int:
        """Number of undelivered notifications."""


class LeaseRepository(ABC):
    """Poller lease for a source group.

    Postgres only. In combined mode there is a single poller and no
    coordination is needed; the SQLite database does not expose a lease
    repository at all (Database.leases returns None).
    """

    @abstractmethod
    def try_acquire_or_renew(
        self,
        group_key: str,
        holder_id: str,
        ttl_seconds: float,
    ) -> bool:
        """One atomic statement: acquire if idle or expired, renew if
        already held by us. Returns True if we hold the lease after."""

    @abstractmethod
    def release(
        self, group_key: str, holder_id: str, reason: str,
    ) -> bool:
        """Mark the lease released if we are the current holder."""

    @abstractmethod
    def read_state(self, group_key: str) -> Optional[dict[str, Any]]:
        """Diagnostic read of the row."""


# ---------------------------------------------------------------------------
# Facade
# ---------------------------------------------------------------------------

class Database(ABC):
    """Backend-neutral handle to all repositories."""

    @property
    @abstractmethod
    def watches(self) -> WatchRepository: ...

    @property
    @abstractmethod
    def notifications(self) -> NotificationRepository: ...

    @property
    @abstractmethod
    def sources(self) -> SourceRepository: ...

    @property
    @abstractmethod
    def leases(self) -> Optional[LeaseRepository]:
        """None when the backend does not coordinate (SQLite)."""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """Return a small dict for the /health endpoint. Must not raise."""

    @abstractmethod
    def close(self) -> None:
        """Release connections and background resources."""


# ---------------------------------------------------------------------------
# Source profile shape used by SourceRepository.ensure
# ---------------------------------------------------------------------------
#
# We import SourceProfile lazily because core.browser.session_manager
# imports core.observability.call_audit, which is a sibling of persistence.
# A hard import at module top would create a cycle in some deployments.

SourceProfileLike = Any


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def build_database() -> Database:
    """Construct the Database implementation selected by config.

    Reads DATABASE_BACKEND (already validated at config import time)
    and returns the appropriate backend. Raises RuntimeError for an
    unknown backend, which should be impossible given config validation.
    """
    if DATABASE_BACKEND == "postgres":
        from .postgres import PostgresDatabase
        return PostgresDatabase(DATABASE_URL)
    if DATABASE_BACKEND == "sqlite":
        from .sqlite import SQLiteDatabase
        return SQLiteDatabase(Path(SQLITE_PATH))
    raise RuntimeError(f"Unsupported DATABASE_BACKEND: {DATABASE_BACKEND!r}")