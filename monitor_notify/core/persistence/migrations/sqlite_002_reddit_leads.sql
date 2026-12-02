CREATE TABLE IF NOT EXISTS feeds (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  query TEXT NOT NULL DEFAULT '',
  subreddits TEXT NOT NULL DEFAULT '',
  interval_minutes INTEGER NOT NULL DEFAULT 15,
  enabled INTEGER NOT NULL DEFAULT 1,
  max_age_days INTEGER NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  config_message_id TEXT NULL
);

CREATE TABLE IF NOT EXISTS posts (
  reddit_id TEXT PRIMARY KEY,
  status TEXT NOT NULL CHECK (status IN ('new','active','done','dismissed')),
  subreddit TEXT,
  title TEXT,
  author TEXT,
  url TEXT,
  body TEXT,
  score INTEGER,
  num_comments INTEGER,
  created_utc INTEGER,
  recorded_at INTEGER,
  responded_at INTEGER,
  done_at INTEGER,
  dismissed_at INTEGER,
  discord_channel_id TEXT,
  discord_message_id TEXT,
  silent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS post_feeds (
  reddit_id TEXT NOT NULL,
  feed_id TEXT NOT NULL,
  PRIMARY KEY (reddit_id, feed_id),
  FOREIGN KEY (reddit_id) REFERENCES posts(reddit_id) ON DELETE CASCADE,
  FOREIGN KEY (feed_id) REFERENCES feeds(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS kv (
  key TEXT PRIMARY KEY,
  value TEXT
);

INSERT INTO schema_migrations (version, applied_at)
VALUES (2, CAST(strftime('%s', 'now') AS INTEGER))
ON CONFLICT (version) DO NOTHING;
