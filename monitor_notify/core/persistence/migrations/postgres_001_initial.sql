-- Initial schema for the monitor-notify skeleton, Postgres backend.
--
-- Four tables:
--   sources       -- one row per declared source profile
--   watches       -- one row per monitored item or stream
--   notifications -- queued notifications awaiting delivery
--   leases        -- coordination row per source group
--
-- Historical observations are not persisted; only the latest
-- observation per watch is kept, in watches.last_observation.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    key           TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    start_url     TEXT,
    created_at    BIGINT NOT NULL,
    updated_at    BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS watches (
    id                 BIGSERIAL PRIMARY KEY,
    source_key         TEXT NOT NULL REFERENCES sources(key) ON DELETE CASCADE,
    mode               TEXT NOT NULL CHECK (mode IN ('watchlist', 'stream')),
    external_id        TEXT,
    query              TEXT,
    name               TEXT NOT NULL,
    notify_channel_id  TEXT,
    watch_config       JSONB NOT NULL DEFAULT '{}'::jsonb,
    internal_state     JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_observation   JSONB,
    is_active          BOOLEAN NOT NULL DEFAULT TRUE,
    created_at         BIGINT NOT NULL,
    updated_at         BIGINT NOT NULL,
    CONSTRAINT chk_watch_mode_fields CHECK (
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
    id            BIGSERIAL PRIMARY KEY,
    watch_id      BIGINT NOT NULL REFERENCES watches(id) ON DELETE CASCADE,
    channel_id    TEXT,
    payload       JSONB NOT NULL,
    created_at    BIGINT NOT NULL,
    delivered_at  BIGINT,
    claimed_by    TEXT,
    claimed_at    BIGINT
);

CREATE INDEX IF NOT EXISTS idx_notifications_undelivered
    ON notifications (id) WHERE delivered_at IS NULL;

CREATE TABLE IF NOT EXISTS leases (
    group_key   TEXT PRIMARY KEY,
    holder_id   TEXT NOT NULL,
    acquired_at BIGINT NOT NULL,
    renewed_at  BIGINT NOT NULL,
    released_at BIGINT,
    reason      TEXT
);

CREATE INDEX IF NOT EXISTS idx_leases_active
    ON leases (renewed_at) WHERE released_at IS NULL;

INSERT INTO schema_migrations (version, applied_at)
VALUES (1, EXTRACT(EPOCH FROM clock_timestamp())::BIGINT * 1000)
ON CONFLICT (version) DO NOTHING;