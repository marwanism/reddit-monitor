"""SQLite backend.

Used by the `combined` role: Discord and the poller run in one process
with a single SQLite database file. There is exactly one writer, so no
lease table is created and Database.leases returns None.

SQLite does not support `SELECT ... FOR UPDATE SKIP LOCKED`, so the
notification claim is a simple serialized UPDATE. That is sufficient
because there is no concurrent consumer: the same process owns both
the producer (poller) and the consumer (Discord alert loop).

All access goes through one connection guarded by a re-entrant lock.
SQLite's own locking is disabled by check_same_thread=False; our lock
provides the serialization instead.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from ..models import Notification, Observation, Watch, WatchMode
from .base import (
    Database,
    LeaseRepository,
    NotificationRepository,
    SourceRepository,
    WatchRepository,
)

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")


def _load_migrations() -> list[tuple[int, Path]]:
    out: list[tuple[int, Path]] = []
    for path in sorted(MIGRATIONS_DIR.glob("sqlite_*.sql")):
        stem = path.stem  # sqlite_001_initial
        parts = stem.split("_", 2)
        if len(parts) < 2:
            continue
        try:
            version = int(parts[1])
        except ValueError:
            continue
        out.append((version, path))
    return out


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _parse_json_column(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _row_to_watch(row: sqlite3.Row) -> Watch:
    d = _row_dict(row)
    last_obs_raw = _parse_json_column(d.get("last_observation"), None)
    last_obs = Observation.from_json(last_obs_raw) if last_obs_raw else None
    return Watch(
        id=int(d["id"]) if d.get("id") is not None else None,
        source_key=str(d["source_key"]),
        mode=WatchMode(str(d["mode"])),
        external_id=d.get("external_id"),
        query=d.get("query"),
        name=str(d["name"]),
        notify_channel_id=d.get("notify_channel_id"),
        watch_config=_parse_json_column(d.get("watch_config"), {}),
        internal_state=_parse_json_column(d.get("internal_state"), {}),
        last_observation=last_obs,
        is_active=bool(d.get("is_active", 1)),
        created_at=int(d.get("created_at") or 0),
        updated_at=int(d.get("updated_at") or 0),
    )


def _row_to_notification(row: sqlite3.Row) -> Notification:
    d = _row_dict(row)
    return Notification(
        id=int(d["id"]),
        watch_id=int(d["watch_id"]),
        channel_id=d.get("channel_id"),
        payload=_parse_json_column(d.get("payload"), {}),
        created_at=int(d["created_at"]),
        delivered_at=int(d["delivered_at"]) if d.get("delivered_at") is not None else None,
        claimed_by=d.get("claimed_by"),
        claimed_at=int(d["claimed_at"]) if d.get("claimed_at") is not None else None,
    )


# ---------------------------------------------------------------------------
# Repository implementations
# ---------------------------------------------------------------------------

class _SQLiteWatchRepository(WatchRepository):
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock

    def list_active(self) -> list[Watch]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM watches WHERE is_active = 1 ORDER BY source_key, id"
            ).fetchall()
        return [_row_to_watch(r) for r in rows]

    def list_by_source(self, source_key: str) -> list[Watch]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM watches
                WHERE source_key = ? AND is_active = 1
                ORDER BY id
                """,
                (source_key,),
            ).fetchall()
        return [_row_to_watch(r) for r in rows]

    def get(self, watch_id: int) -> Optional[Watch]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM watches WHERE id = ?", (int(watch_id),),
            ).fetchone()
        return _row_to_watch(row) if row else None

    def get_by_external_id(
        self, source_key: str, external_id: str,
    ) -> Optional[Watch]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM watches
                WHERE source_key = ? AND external_id = ?
                LIMIT 1
                """,
                (source_key, str(external_id)),
            ).fetchone()
        return _row_to_watch(row) if row else None

    def create(self, watch: Watch) -> Watch:
        now = int(time.time() * 1000)
        if watch.mode == WatchMode.WATCHLIST and not watch.external_id:
            raise ValueError("watchlist watches require external_id")
        if watch.mode == WatchMode.STREAM and not watch.query:
            raise ValueError("stream watches require query")

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO watches (
                    source_key, mode, external_id, query, name,
                    notify_channel_id, watch_config, internal_state,
                    last_observation, is_active, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    watch.source_key,
                    watch.mode.value,
                    watch.external_id,
                    watch.query,
                    watch.name,
                    watch.notify_channel_id,
                    json.dumps(watch.watch_config),
                    json.dumps(watch.internal_state),
                    json.dumps(watch.last_observation.to_json()) if watch.last_observation else None,
                    1 if watch.is_active else 0,
                    now,
                    now,
                ),
            )
            new_id = cur.lastrowid
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM watches WHERE id = ?", (new_id,),
            ).fetchone()
        return _row_to_watch(row)

    def update_observation(
        self,
        watch_id: int,
        observation: Optional[Observation],
        internal_state: dict[str, Any],
    ) -> None:
        now = int(time.time() * 1000)
        payload = json.dumps(observation.to_json()) if observation else None
        with self._lock:
            self._conn.execute(
                """
                UPDATE watches
                SET last_observation = ?, internal_state = ?, updated_at = ?
                WHERE id = ?
                """,
                (payload, json.dumps(internal_state), now, int(watch_id)),
            )
            self._conn.commit()

    def set_active(self, watch_id: int, active: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE watches SET is_active = ?, updated_at = ? WHERE id = ?",
                (1 if active else 0, int(time.time() * 1000), int(watch_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def delete(self, watch_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM watches WHERE id = ?", (int(watch_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def count_by_source(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT source_key, COUNT(*) AS n FROM watches
                WHERE is_active = 1
                GROUP BY source_key
                """
            ).fetchall()
        return {str(r["source_key"]): int(r["n"]) for r in rows}


class _SQLiteNotificationRepository(NotificationRepository):
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock

    def enqueue(
        self,
        *,
        watch_id: int,
        channel_id: Optional[str],
        payload: dict[str, Any],
    ) -> int:
        now = int(time.time() * 1000)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO notifications (watch_id, channel_id, payload, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (int(watch_id), channel_id, json.dumps(payload), now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def claim_batch(
        self,
        *,
        consumer_id: str,
        limit: int,
        timeout_seconds: float,
    ) -> list[Notification]:
        now_ms = int(time.time() * 1000)
        stale_before = now_ms - int(timeout_seconds * 1000)

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM notifications
                WHERE delivered_at IS NULL
                  AND (claimed_by IS NULL OR claimed_at < ?)
                ORDER BY id
                LIMIT ?
                """,
                (stale_before, int(limit)),
            ).fetchall()
            if not rows:
                return []

            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"""
                UPDATE notifications
                SET claimed_by = ?, claimed_at = ?
                WHERE id IN ({placeholders})
                """,
                (consumer_id, now_ms, *ids),
            )
            self._conn.commit()

        return [_row_to_notification(r) for r in rows]

    def mark_delivered(self, notification_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE notifications
                SET delivered_at = ?, claimed_by = NULL, claimed_at = NULL
                WHERE id = ? AND delivered_at IS NULL
                """,
                (int(time.time() * 1000), int(notification_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def release_claim(self, notification_id: int, consumer_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE notifications
                SET claimed_by = NULL, claimed_at = NULL
                WHERE id = ? AND claimed_by = ? AND delivered_at IS NULL
                """,
                (int(notification_id), consumer_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def count_pending(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM notifications WHERE delivered_at IS NULL"
            ).fetchone()
        return int(row["n"])


class _SQLiteSourceRepository(SourceRepository):
    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock) -> None:
        self._conn = conn
        self._lock = lock

    def ensure(self, profiles: Iterable[Any]) -> None:
        now = int(time.time() * 1000)
        with self._lock:
            for profile in profiles:
                self._conn.execute(
                    """
                    INSERT INTO sources (key, display_name, start_url, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (key) DO UPDATE
                    SET display_name = excluded.display_name,
                        start_url = excluded.start_url,
                        updated_at = excluded.updated_at
                    """,
                    (
                        profile.key,
                        profile.display_name or profile.key,
                        profile.start_url,
                        now,
                        now,
                    ),
                )
            self._conn.commit()

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM sources ORDER BY key").fetchall()
        return [_row_dict(r) for r in rows]

    def get(self, key: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sources WHERE key = ?", (key,),
            ).fetchone()
        return _row_dict(row) if row else None


# ---------------------------------------------------------------------------
# Database facade
# ---------------------------------------------------------------------------

class SQLiteDatabase(Database):
    def __init__(self, path: Path) -> None:
        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(path),
            check_same_thread=False,
            isolation_level=None,  # explicit commits
        )
        self._conn.row_factory = sqlite3.Row
        # WAL lets readers proceed during writes; foreign_keys enforces
        # ON DELETE CASCADE; busy_timeout prevents "database is locked"
        # errors under concurrent writes.
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._apply_migrations()

        self._watches = _SQLiteWatchRepository(self._conn, self._lock)
        self._notifications = _SQLiteNotificationRepository(self._conn, self._lock)
        self._sources = _SQLiteSourceRepository(self._conn, self._lock)
        logger.info("SQLite backend ready: %s", path)

    def _apply_migrations(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at INTEGER NOT NULL
                )
                """
            )
            applied = {
                int(r["version"])
                for r in self._conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            for version, migration_path in _load_migrations():
                if version in applied:
                    continue
                sql = migration_path.read_text(encoding="utf-8")
                logger.info(
                    "Applying SQLite migration v%s (%s)", version, migration_path.name,
                )
                self._conn.executescript(sql)

    @property
    def watches(self) -> WatchRepository:
        return self._watches

    @property
    def notifications(self) -> NotificationRepository:
        return self._notifications

    @property
    def sources(self) -> SourceRepository:
        return self._sources

    @property
    def leases(self) -> Optional[LeaseRepository]:
        # Combined mode has a single poller; coordination is not needed.
        return None

    def health(self) -> dict[str, Any]:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return {"backend": "sqlite", "ok": True, "path": str(self._path)}
        except Exception as exc:
            return {"backend": "sqlite", "ok": False, "error": str(exc)}

    def close(self) -> None:
        with self._lock:
            self._conn.close()