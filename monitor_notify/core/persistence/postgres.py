"""PostgreSQL backend.

Uses psycopg3 with a connection pool. All repository methods are
thread-safe because psycopg_pool hands out one connection per thread
from its pool.

JSONB columns accept Python dicts on write (via Jsonb()) and return
Python dicts on read (psycopg3 auto-decodes JSONB).
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from ..config import (
    DATABASE_POOL_MAX_SIZE,
    DATABASE_POOL_MIN_SIZE,
    DATABASE_POOL_TIMEOUT,
)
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
    for path in sorted(MIGRATIONS_DIR.glob("postgres_*.sql")):
        # filename: postgres_001_initial.sql
        stem = path.stem  # postgres_001_initial
        parts = stem.split("_", 2)
        if len(parts) < 2:
            continue
        try:
            version = int(parts[1])
        except ValueError:
            continue
        out.append((version, path))
    return out


def _row_to_watch(row: dict[str, Any]) -> Watch:
    last_obs_raw = row.get("last_observation")
    if last_obs_raw is not None and isinstance(last_obs_raw, dict):
        last_obs = Observation.from_json(last_obs_raw)
    else:
        last_obs = None

    return Watch(
        id=int(row["id"]) if row.get("id") is not None else None,
        source_key=str(row["source_key"]),
        mode=WatchMode(str(row["mode"])),
        external_id=row.get("external_id"),
        query=row.get("query"),
        name=str(row["name"]),
        notify_channel_id=row.get("notify_channel_id"),
        watch_config=dict(row.get("watch_config") or {}),
        internal_state=dict(row.get("internal_state") or {}),
        last_observation=last_obs,
        is_active=bool(row.get("is_active", True)),
        created_at=int(row.get("created_at") or 0),
        updated_at=int(row.get("updated_at") or 0),
    )


def _row_to_notification(row: dict[str, Any]) -> Notification:
    payload = row.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {}
    return Notification(
        id=int(row["id"]),
        watch_id=int(row["watch_id"]),
        channel_id=row.get("channel_id"),
        payload=payload,
        created_at=int(row["created_at"]),
        delivered_at=int(row["delivered_at"]) if row.get("delivered_at") is not None else None,
        claimed_by=row.get("claimed_by"),
        claimed_at=int(row["claimed_at"]) if row.get("claimed_at") is not None else None,
    )


# ---------------------------------------------------------------------------
# Repository implementations
# ---------------------------------------------------------------------------

class _PostgresWatchRepository(WatchRepository):
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def list_active(self) -> list[Watch]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM watches
                WHERE is_active = TRUE
                ORDER BY source_key, id
                """
            ).fetchall()
        return [_row_to_watch(r) for r in rows]

    def list_by_source(self, source_key: str) -> list[Watch]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM watches
                WHERE source_key = %s AND is_active = TRUE
                ORDER BY id
                """,
                (source_key,),
            ).fetchall()
        return [_row_to_watch(r) for r in rows]

    def get(self, watch_id: int) -> Optional[Watch]:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT * FROM watches WHERE id = %s",
                (int(watch_id),),
            ).fetchone()
        return _row_to_watch(row) if row else None

    def get_by_external_id(
        self, source_key: str, external_id: str,
    ) -> Optional[Watch]:
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM watches
                WHERE source_key = %s AND external_id = %s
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

        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO watches (
                    source_key, mode, external_id, query, name,
                    notify_channel_id, watch_config, internal_state,
                    last_observation, is_active, created_at, updated_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                RETURNING *
                """,
                (
                    watch.source_key,
                    watch.mode.value,
                    watch.external_id,
                    watch.query,
                    watch.name,
                    watch.notify_channel_id,
                    Jsonb(watch.watch_config),
                    Jsonb(watch.internal_state),
                    Jsonb(watch.last_observation.to_json()) if watch.last_observation else None,
                    watch.is_active,
                    now,
                    now,
                ),
            ).fetchone()
            conn.commit()
        return _row_to_watch(row)

    def update_observation(
        self,
        watch_id: int,
        observation: Optional[Observation],
        internal_state: dict[str, Any],
    ) -> None:
        now = int(time.time() * 1000)
        payload = observation.to_json() if observation else None
        with self._pool.connection() as conn:
            conn.execute(
                """
                UPDATE watches
                SET last_observation = %s, internal_state = %s, updated_at = %s
                WHERE id = %s
                """,
                (
                    Jsonb(payload) if payload is not None else None,
                    Jsonb(internal_state),
                    now,
                    int(watch_id),
                ),
            )
            conn.commit()

    def set_active(self, watch_id: int, active: bool) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute(
                "UPDATE watches SET is_active = %s, updated_at = %s WHERE id = %s",
                (bool(active), int(time.time() * 1000), int(watch_id)),
            )
            conn.commit()
            return cur.rowcount > 0

    def delete(self, watch_id: int) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute("DELETE FROM watches WHERE id = %s", (int(watch_id),))
            conn.commit()
            return cur.rowcount > 0

    def count_by_source(self) -> dict[str, int]:
        with self._pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT source_key, COUNT(*) AS n FROM watches
                WHERE is_active = TRUE
                GROUP BY source_key
                """
            ).fetchall()
        return {str(r["source_key"]): int(r["n"]) for r in rows}


class _PostgresNotificationRepository(NotificationRepository):
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def enqueue(
        self,
        *,
        watch_id: int,
        channel_id: Optional[str],
        payload: dict[str, Any],
    ) -> int:
        now = int(time.time() * 1000)
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO notifications (watch_id, channel_id, payload, created_at)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (int(watch_id), channel_id, Jsonb(payload), now),
            ).fetchone()
            conn.commit()
        return int(row["id"])

    def claim_batch(
        self,
        *,
        consumer_id: str,
        limit: int,
        timeout_seconds: float,
    ) -> list[Notification]:
        now_ms = int(time.time() * 1000)
        stale_before = now_ms - int(timeout_seconds * 1000)

        with self._pool.connection() as conn:
            # Three statements in one transaction: lock candidate rows
            # with FOR UPDATE SKIP LOCKED, mark them claimed, fetch them.
            # See pokemon_bot for the diagnostic that motivated the
            # three-statement form over the single-statement CTE form.
            candidate_rows = conn.execute(
                """
                SELECT id FROM notifications
                WHERE delivered_at IS NULL
                  AND (claimed_by IS NULL OR claimed_at < %s)
                ORDER BY id
                LIMIT %s
                FOR UPDATE SKIP LOCKED
                """,
                (stale_before, int(limit)),
            ).fetchall()

            ids = [int(r["id"]) for r in candidate_rows]
            if not ids:
                conn.commit()
                return []

            conn.execute(
                """
                UPDATE notifications
                SET claimed_by = %s, claimed_at = %s
                WHERE id = ANY(%s)
                """,
                (consumer_id, now_ms, ids),
            )

            rows = conn.execute(
                """
                SELECT * FROM notifications
                WHERE id = ANY(%s)
                ORDER BY id ASC
                """,
                (ids,),
            ).fetchall()
            conn.commit()

        return [_row_to_notification(r) for r in rows]

    def mark_delivered(self, notification_id: int) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                UPDATE notifications
                SET delivered_at = %s, claimed_by = NULL, claimed_at = NULL
                WHERE id = %s AND delivered_at IS NULL
                """,
                (int(time.time() * 1000), int(notification_id)),
            )
            conn.commit()
            return cur.rowcount > 0

    def release_claim(self, notification_id: int, consumer_id: str) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                UPDATE notifications
                SET claimed_by = NULL, claimed_at = NULL
                WHERE id = %s AND claimed_by = %s AND delivered_at IS NULL
                """,
                (int(notification_id), consumer_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def count_pending(self) -> int:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM notifications WHERE delivered_at IS NULL"
            ).fetchone()
        return int(row["n"])


class _PostgresSourceRepository(SourceRepository):
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def ensure(self, profiles: Iterable[Any]) -> None:
        now = int(time.time() * 1000)
        with self._pool.connection() as conn:
            for profile in profiles:
                conn.execute(
                    """
                    INSERT INTO sources (key, display_name, start_url, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (key) DO UPDATE
                    SET display_name = EXCLUDED.display_name,
                        start_url = EXCLUDED.start_url,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (
                        profile.key,
                        profile.display_name or profile.key,
                        profile.start_url,
                        now,
                        now,
                    ),
                )
            conn.commit()

    def list(self) -> list[dict[str, Any]]:
        with self._pool.connection() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY key").fetchall()
        return list(rows)

    def get(self, key: str) -> Optional[dict[str, Any]]:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sources WHERE key = %s", (key,),
            ).fetchone()
        return dict(row) if row else None


class _PostgresLeaseRepository(LeaseRepository):
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def try_acquire_or_renew(
        self,
        group_key: str,
        holder_id: str,
        ttl_seconds: float,
    ) -> bool:
        now_ms = int(time.time() * 1000)
        ttl_ms = int(ttl_seconds * 1000)

        with self._pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO leases (
                    group_key, holder_id, acquired_at, renewed_at,
                    released_at, reason
                )
                VALUES (%s, %s, %s, %s, NULL, NULL)
                ON CONFLICT (group_key) DO UPDATE
                SET holder_id = EXCLUDED.holder_id,
                    acquired_at = EXCLUDED.acquired_at,
                    renewed_at = EXCLUDED.renewed_at,
                    released_at = NULL,
                    reason = NULL
                WHERE leases.holder_id = EXCLUDED.holder_id
                   OR leases.released_at IS NOT NULL
                   OR leases.renewed_at < EXCLUDED.renewed_at - %s
                RETURNING holder_id
                """,
                (group_key, holder_id, now_ms, now_ms, ttl_ms),
            ).fetchone()
            conn.commit()
        return row is not None

    def release(self, group_key: str, holder_id: str, reason: str) -> bool:
        with self._pool.connection() as conn:
            cur = conn.execute(
                """
                UPDATE leases
                SET released_at = %s, reason = %s
                WHERE group_key = %s AND holder_id = %s AND released_at IS NULL
                """,
                (int(time.time() * 1000), reason, group_key, holder_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def read_state(self, group_key: str) -> Optional[dict[str, Any]]:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT * FROM leases WHERE group_key = %s", (group_key,),
            ).fetchone()
        return dict(row) if row else None


# ---------------------------------------------------------------------------
# Database facade
# ---------------------------------------------------------------------------

class PostgresDatabase(Database):
    def __init__(self, conninfo: str) -> None:
        self._pool = ConnectionPool(
            conninfo=conninfo,
            min_size=DATABASE_POOL_MIN_SIZE,
            max_size=DATABASE_POOL_MAX_SIZE,
            timeout=DATABASE_POOL_TIMEOUT,
            reconnect_timeout=30.0,
            kwargs={"row_factory": dict_row},
            open=False,
        )
        self._pool.open(wait=True, timeout=DATABASE_POOL_TIMEOUT)
        self._apply_migrations()
        self._watches = _PostgresWatchRepository(self._pool)
        self._notifications = _PostgresNotificationRepository(self._pool)
        self._sources = _PostgresSourceRepository(self._pool)
        self._leases = _PostgresLeaseRepository(self._pool)
        logger.info(
            "Postgres backend ready: pool=%s-%s",
            self._pool.min_size, self._pool.max_size,
        )

    def _apply_migrations(self) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at BIGINT NOT NULL
                )
                """
            )
            applied = {
                int(r["version"])
                for r in conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            for version, path in _load_migrations():
                if version in applied:
                    continue
                sql = path.read_text(encoding="utf-8")
                logger.info("Applying Postgres migration v%s (%s)", version, path.name)
                with conn.cursor() as cur:
                    cur.execute(sql)
                conn.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at)
                    VALUES (%s, %s)
                    ON CONFLICT (version) DO NOTHING
                    """,
                    (version, int(time.time() * 1000)),
                )
            conn.commit()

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
        return self._leases

    def health(self) -> dict[str, Any]:
        try:
            with self._pool.connection() as conn:
                conn.execute("SELECT 1").fetchone()
            return {
                "backend": "postgres",
                "ok": True,
                "pool_min_size": self._pool.min_size,
                "pool_max_size": self._pool.max_size,
            }
        except Exception as exc:
            return {"backend": "postgres", "ok": False, "error": str(exc)}

    def close(self) -> None:
        self._pool.close()