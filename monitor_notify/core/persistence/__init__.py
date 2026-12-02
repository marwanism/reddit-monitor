"""Persistence layer.

Two backends: Postgres (for the split architecture) and SQLite (for the
combined role). Both implement the same repository interfaces, so the
polling engine and the Discord commands never branch on backend.

The backend is chosen by config.DATABASE_BACKEND, which itself defaults
based on SERVICE_ROLE: `combined` implies SQLite (single writer, no
coordination needed), `discord`/`monitor` imply Postgres (multi-writer,
lease coordination required).
"""

from .base import (
    Database,
    LeaseRepository,
    NotificationRepository,
    SourceRepository,
    WatchRepository,
    build_database,
)

__all__ = [
    "Database",
    "LeaseRepository",
    "NotificationRepository",
    "SourceRepository",
    "WatchRepository",
    "build_database",
]