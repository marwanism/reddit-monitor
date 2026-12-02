-- Initial schema for the monitor-notify skeleton, SQLite backend.
--
-- The `combined` role runs Discord and the poller in one process with
-- SQLite. There is exactly one writer, so no lease table is created.
-- The application layer treats the lease repository as a no-op when
-- the backend is SQLite.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    key           TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    start_url     TEXT,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS watches (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key         TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE,
    mode               TEXT NOT NULL CHECK (mode IN ('watchlist', 'stream')),
    external_id        TEXT,
    query              TEXT,
    name               TEXT NOT NULL,
    notify_channel_id  TEXT,
    watch_config       TEXT NOT NULL DEFAULT '{}',
    internal_state     TEXT NOT NULL DEFAULT '{}',
    last_observation   TEXT,
    is_active          INTEGER NOT NULL DEFAULT 1,
    created_at         INTEGER NOT NULL,
    updated_at         INTEGER NOT NULL,
    CHECK (
        (mode = 'watchlist' AND external_id IS NOT NULL)
        OR (mode = 'stream' AND query IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_watches_active
    ON watches (source_key) WHERE is_active;

CREATE INDEX IF NOT EXISTS idx_watches_source
    ON watches (source_key);

CREATE UNIQUE INDEX IF NOT EXISTS uq_watches_watchlist
    ON watches (source_key, external_id) WHERE external_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_watches_stream
    ON watches (source_key, query) WHERE query IS NOT NULL;

CREATE TABLE IF NOT EXISTS notifications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    watch_id      INTEGER NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
    channel_id    TEXT,
    payload       TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    delivered_at  INTEGER,
    claimed_by    TEXT,
    claimed_at    INTEGER
);

CREATE INDEX IF NOT EXISTS idx_notifications_undelivered
    ON notifications (id) WHERE delivered_at IS NULL;

INSERT INTO schema_migrations (version, applied_at)
VALUES (1, CAST(strftime('%s', 'now') AS INTEGER) * 1000)
ON CONFLICT (version) DO NOTHING;