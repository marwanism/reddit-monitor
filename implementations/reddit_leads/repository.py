from __future__ import annotations

import random
import sqlite3
import string
import threading
import time
from pathlib import Path
from typing import Any

from .models import Feed, Post, RecordResult, TransitionResult
from .validation import ValidationError, validate_feed_input


SCHEMA_STATEMENTS = (
"""
CREATE TABLE IF NOT EXISTS feeds (
 id TEXT PRIMARY KEY, name TEXT NOT NULL, query TEXT NOT NULL DEFAULT '',
 subreddits TEXT NOT NULL DEFAULT '', interval_minutes INTEGER NOT NULL DEFAULT 15,
 enabled INTEGER NOT NOT NULL DEFAULT 1, max_age_days INTEGER NULL,
 created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
 config_message_id TEXT NULL
)""".replace("NOT NOT", "NOT"),
"""
CREATE TABLE IF NOT EXISTS posts (
 reddit_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK (status IN ('new','active','done','dismissed')),
 subreddit TEXT, title TEXT, author TEXT, url TEXT, body TEXT, score INTEGER, num_comments INTEGER,
 created_utc INTEGER, recorded_at INTEGER, responded_at INTEGER, done_at INTEGER, dismissed_at INTEGER,
 discord_channel_id TEXT, discord_message_id TEXT, silent INTEGER NOT NULL DEFAULT 0
)""",
"""
CREATE TABLE IF NOT EXISTS post_feeds (
 reddit_id TEXT NOT NULL, feed_id TEXT NOT NULL, PRIMARY KEY (reddit_id, feed_id),
 FOREIGN KEY (reddit_id) REFERENCES posts(reddit_id) ON DELETE CASCADE,
 FOREIGN KEY (feed_id) REFERENCES feeds(id) ON DELETE CASCADE
)""",
"CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)",
)


class RedditRepository:
    def __init__(self, database: Any = None, default_max_age_days: int = 7) -> None:
        if database is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        elif isinstance(database, (str, Path)):
            self._conn = sqlite3.connect(str(database), check_same_thread=False)
        elif hasattr(database, "_conn"):
            self._conn = database._conn
        elif isinstance(database, sqlite3.Connection):
            self._conn = database
        else:
            raise TypeError("database must be a SQLite path, connection, or SQLiteDatabase")
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.default_max_age_days = default_max_age_days
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._lock:
            for statement in SCHEMA_STATEMENTS:
                self._conn.execute(statement)
            self._conn.commit()
            if self.get_setting("epoch") is None:
                self.set_setting("epoch", "1")
            if self.get_setting("max_age_days") is None:
                self.set_setting("max_age_days", str(self.default_max_age_days))

    def get_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    def get_max_age_days(self) -> int:
        raw = self.get_setting("max_age_days")
        try:
            return int(raw) if raw is not None else self.default_max_age_days
        except ValueError:
            return self.default_max_age_days

    def bump_epoch(self) -> int:
        raw = self.get_setting("epoch")
        try:
            epoch = int(raw or "0") + 1
        except ValueError:
            epoch = 1
        self.set_setting("epoch", str(epoch))
        return epoch

    def _new_feed_id(self) -> str:
        with self._lock:
            existing = {r["id"] for r in self._conn.execute("SELECT id FROM feeds").fetchall()}
        alphabet = string.ascii_lowercase + string.digits
        for _ in range(100):
            feed_id = "f_" + "".join(random.choice(alphabet) for _ in range(4))
            if feed_id not in existing:
                return feed_id
        raise RuntimeError("Could not generate a unique feed ID")

    def create_feed(
        self,
        name: str,
        query: str = "",
        subreddits: str | list[str] = "",
        interval_minutes: int = 15,
        max_age_days: int | None = None,
        enabled: bool = True,
        **_: Any,
    ) -> Feed:
        with self._lock:
            count = int(self._conn.execute("SELECT COUNT(*) AS n FROM feeds").fetchone()["n"])
        data = validate_feed_input(
            name=name,
            query=query,
            subreddits=subreddits,
            interval_minutes=interval_minutes,
            max_age_days=max_age_days,
            feed_count=count,
        )
        now = int(time.time())
        feed_id = self._new_feed_id()
        with self._lock:
            self._conn.execute(
                """INSERT INTO feeds
                (id,name,query,subreddits,interval_minutes,enabled,max_age_days,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    feed_id, data["name"], data["query"], ",".join(data["subreddits"]),
                    data["interval_minutes"], 1 if enabled else 0, data["max_age_days"], now, now,
                ),
            )
            self._conn.commit()
        return self.get_feed(feed_id)

    def update_feed(self, feed_id: str, **fields: Any) -> Feed:
        current = self.get_feed(feed_id)
        if current is None:
            raise KeyError(feed_id)
        merged = {
            "name": fields.get("name", current.name),
            "query": fields.get("query", current.query),
            "subreddits": fields.get("subreddits", current.subreddits),
            "interval_minutes": fields.get("interval_minutes", current.interval_minutes),
            "max_age_days": fields.get("max_age_days", current.max_age_days),
        }
        if isinstance(merged["subreddits"], list):
            subreddits_value = ",".join(merged["subreddits"])
        else:
            subreddits_value = merged["subreddits"]
        data = validate_feed_input(
            name=merged["name"],
            query=merged["query"],
            subreddits=subreddits_value,
            interval_minutes=merged["interval_minutes"],
            max_age_days=merged["max_age_days"],
            feed_count=0,
        )
        now = int(time.time())
        enabled = fields.get("enabled", current.enabled)
        with self._lock:
            self._conn.execute(
                """UPDATE feeds SET name=?,query=?,subreddits=?,interval_minutes=?,
                enabled=?,max_age_days=?,updated_at=? WHERE id=?""",
                (
                    data["name"], data["query"], ",".join(data["subreddits"]),
                    data["interval_minutes"], 1 if enabled else 0,
                    data["max_age_days"], now, feed_id,
                ),
            )
            self._conn.commit()
        return self.get_feed(feed_id)

    def delete_feed(self, feed_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM feeds WHERE id=?", (feed_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def _feed_from_row(self, row: sqlite3.Row) -> Feed:
        subs = [part for part in str(row["subreddits"]).split(",") if part]
        return Feed(
            id=row["id"], name=row["name"], query=row["query"], subreddits=subs,
            interval_minutes=row["interval_minutes"], enabled=bool(row["enabled"]),
            max_age_days=row["max_age_days"], created_at=row["created_at"],
            updated_at=row["updated_at"], config_message_id=row["config_message_id"],
        )

    def list_feeds(self) -> list[Feed]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM feeds ORDER BY created_at,id").fetchall()
        return [self._feed_from_row(row) for row in rows]

    def get_feed(self, feed_id: str) -> Feed | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM feeds WHERE id=?", (feed_id,)).fetchone()
        return self._feed_from_row(row) if row else None

    def record_post(self, incoming: dict[str, Any], feed_id: str, now: int) -> RecordResult:
        reddit_id = str(incoming.get("id", ""))
        existing = self.get_post(reddit_id)
        if not existing:
            feed = self.get_feed(feed_id)
            max_age = feed.max_age_days if feed and feed.max_age_days is not None else self.get_max_age_days()
            created = incoming.get("created")
            if isinstance(created, int) and now - created > max_age * 86400:
                return RecordResult(False, reddit_id, "too_old")
            with self._lock:
                self._conn.execute(
                    """INSERT INTO posts
                    (reddit_id,status,subreddit,title,author,url,body,score,num_comments,
                     created_utc,recorded_at,silent) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        reddit_id, "new", incoming.get("sr"), incoming.get("title"),
                        incoming.get("author"), incoming.get("url"), incoming.get("body"),
                        incoming.get("score"), incoming.get("comments"), created, now,
                        1 if incoming.get("bf") and not incoming.get("notify_backfill", False) else 0,
                    ),
                )
                self._conn.commit()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO post_feeds(reddit_id,feed_id) VALUES(?,?)",
                (reddit_id, feed_id),
            )
            self._conn.commit()
        return RecordResult(existing is None, reddit_id)

    def set_message_ref(self, reddit_id: str, channel_id: str, message_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE posts SET discord_channel_id=?,discord_message_id=? WHERE reddit_id=?",
                (str(channel_id), str(message_id), reddit_id),
            )
            self._conn.commit()

    def _transition(self, reddit_id: str, allowed: set[str], new_status: str, timestamp_column: str, now: int) -> TransitionResult:
        post = self.get_post(reddit_id)
        if post is None:
            return TransitionResult(False, "", "", "invalid_state")
        if post.status not in allowed:
            return TransitionResult(False, post.status, post.status, "invalid_state")
        with self._lock:
            self._conn.execute(
                f"UPDATE posts SET status=?, {timestamp_column}=? WHERE reddit_id=?",
                (new_status, now, reddit_id),
            )
            self._conn.commit()
        return TransitionResult(True, post.status, new_status)

    def mark_responded(self, reddit_id: str) -> TransitionResult:
        return self._transition(reddit_id, {"new"}, "active", "responded_at", int(time.time()))

    def mark_done(self, reddit_id: str) -> TransitionResult:
        return self._transition(reddit_id, {"active"}, "done", "done_at", int(time.time()))

    def dismiss(self, reddit_id: str) -> TransitionResult:
        post = self.get_post(reddit_id)
        if post is None:
            return TransitionResult(False, "", "", "invalid_state")
        if post.status not in {"new", "active"}:
            return TransitionResult(False, post.status, post.status, "invalid_state")
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """UPDATE posts SET status='dismissed', dismissed_at=?,
                subreddit=NULL,title=NULL,author=NULL,url=NULL,body=NULL,score=NULL,
                num_comments=NULL,created_utc=NULL,responded_at=NULL,done_at=NULL,
                discord_channel_id=NULL,discord_message_id=NULL,silent=0 WHERE reddit_id=?""",
                (now, reddit_id),
            )
            self._conn.commit()
        return TransitionResult(True, post.status, "dismissed")

    def _post_from_row(self, row: sqlite3.Row) -> Post:
        feed_ids = [
            r["feed_id"] for r in self._conn.execute(
                "SELECT feed_id FROM post_feeds WHERE reddit_id=? ORDER BY feed_id",
                (row["reddit_id"],),
            ).fetchall()
        ]
        return Post(
            reddit_id=row["reddit_id"], status=row["status"], subreddit=row["subreddit"],
            title=row["title"], author=row["author"], url=row["url"], body=row["body"],
            score=row["score"], num_comments=row["num_comments"], created_utc=row["created_utc"],
            recorded_at=row["recorded_at"], responded_at=row["responded_at"],
            done_at=row["done_at"], dismissed_at=row["dismissed_at"],
            discord_channel_id=row["discord_channel_id"],
            discord_message_id=row["discord_message_id"], silent=bool(row["silent"]),
            feed_ids=feed_ids,
        )

    def list_by_status(self, status: str) -> list[Post]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM posts WHERE status=? ORDER BY recorded_at,reddit_id",
                (status,),
            ).fetchall()
        return [self._post_from_row(row) for row in rows]

    def count_by_status(self) -> dict[str, int]:
        counts = {"new": 0, "active": 0, "done": 0, "dismissed": 0}
        with self._lock:
            rows = self._conn.execute(
                "SELECT status,COUNT(*) AS n FROM posts GROUP BY status"
            ).fetchall()
        for row in rows:
            counts[row["status"]] = int(row["n"])
        return counts

    def get_post(self, reddit_id: str) -> Post | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM posts WHERE reddit_id=?", (reddit_id,)
            ).fetchone()
        return self._post_from_row(row) if row else None

    def prune(self, now: int) -> int:
        days = max(30, 2 * self.get_max_age_days())
        cutoff = now - days * 86400
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM posts WHERE status='dismissed' AND dismissed_at IS NOT NULL AND dismissed_at<?",
                (cutoff,),
            )
            self._conn.commit()
            return cur.rowcount

    def export_all(self) -> dict[str, Any]:
        feeds = []
        for feed in self.list_feeds():
            feeds.append({
                "id": feed.id,
                "name": feed.name,
                "query": feed.query,
                "subreddits": feed.subreddits,
                "interval_minutes": feed.interval_minutes,
                "enabled": feed.enabled,
                "max_age_days": feed.max_age_days,
            })
        posts = []
        with self._lock:
            rows = self._conn.execute("SELECT * FROM posts ORDER BY reddit_id").fetchall()
        for row in rows:
            if row["status"] == "dismissed":
                posts.append({
                    "reddit_id": row["reddit_id"],
                    "status": "dismissed",
                    "dismissed_at": row["dismissed_at"],
                })
                continue
            post = self._post_from_row(row)
            posts.append({
                "reddit_id": post.reddit_id,
                "status": post.status,
                "subreddit": post.subreddit,
                "title": post.title,
                "author": post.author,
                "url": post.url,
                "body": post.body,
                "score": post.score,
                "num_comments": post.num_comments,
                "created_utc": post.created_utc,
                "recorded_at": post.recorded_at,
                "responded_at": post.responded_at,
                "done_at": post.done_at,
                "feed_ids": post.feed_ids,
            })
        return {
            "schema_version": 1,
            "exported_at": int(time.time()),
            "settings": {"max_age_days": self.get_max_age_days()},
            "feeds": feeds,
            "posts": posts,
        }

    def import_all(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValidationError("Import document must be a JSON object.")
        if data.get("schema_version") != 1:
            raise ValidationError("Unsupported export schema version.")
        settings = data.get("settings")
        feeds = data.get("feeds")
        posts = data.get("posts")
        if not isinstance(settings, dict) or not isinstance(feeds, list) or not isinstance(posts, list):
            raise ValidationError("Import document is missing settings, feeds, or posts.")
        max_age = settings.get("max_age_days")
        if isinstance(max_age, bool) or not isinstance(max_age, int) or not 1 <= max_age <= 365:
            raise ValidationError("Imported max_age_days must be an integer from 1 to 365.")

        feed_ids: set[str] = set()
        validated_feeds = []
        if len(feeds) > 50:
            raise ValidationError("An import can contain at most 50 feeds.")
        for feed in feeds:
            if not isinstance(feed, dict):
                raise ValidationError("Every feed must be a JSON object.")
            required = {"id", "name", "query", "subreddits", "interval_minutes", "enabled"}
            if not required.issubset(feed):
                raise ValidationError("An imported feed is missing a required field.")
            feed_id = feed["id"]
            if not isinstance(feed_id, str) or not feed_id.startswith("f_") or feed_id in feed_ids:
                raise ValidationError("Feed IDs must be unique and start with 'f_'.")
            feed_ids.add(feed_id)
            if not isinstance(feed["subreddits"], list):
                raise ValidationError("Imported feed subreddits must be a list.")
            data_feed = validate_feed_input(
                name=feed["name"],
                query=feed["query"],
                subreddits=feed["subreddits"],
                interval_minutes=feed["interval_minutes"],
                max_age_days=feed.get("max_age_days"),
                feed_count=0,
            )
            if not isinstance(feed["enabled"], bool):
                raise ValidationError("Imported feed enabled value must be true or false.")
            validated_feeds.append((feed_id, data_feed, feed["enabled"], feed.get("max_age_days")))

        post_ids: set[str] = set()
        validated_posts = []
        valid_statuses = {"new", "active", "done", "dismissed"}
        for post in posts:
            if not isinstance(post, dict):
                raise ValidationError("Every post must be a JSON object.")
            reddit_id = post.get("reddit_id")
            status = post.get("status")
            if not isinstance(reddit_id, str) or not reddit_id or reddit_id in post_ids:
                raise ValidationError("Post IDs must be present and unique.")
            post_ids.add(reddit_id)
            if status not in valid_statuses:
                raise ValidationError(f"Invalid post status: {status!r}.")
            if status == "dismissed":
                if not isinstance(post.get("dismissed_at"), int):
                    raise ValidationError("A dismissed post needs an integer dismissed_at.")
            else:
                required = {"reddit_id", "status", "created_utc", "recorded_at", "feed_ids"}
                if not required.issubset(post) or not isinstance(post["feed_ids"], list):
                    raise ValidationError("An imported post is missing required fields.")
            validated_posts.append(post)

        now = int(time.time())
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM post_feeds")
                self._conn.execute("DELETE FROM posts")
                self._conn.execute("DELETE FROM feeds")
                self._conn.execute(
                    "INSERT INTO kv(key,value) VALUES('max_age_days',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(max_age),),
                )
                for feed_id, feed, enabled, override in validated_feeds:
                    self._conn.execute(
                        """INSERT INTO feeds
                        (id,name,query,subreddits,interval_minutes,enabled,max_age_days,created_at,updated_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            feed_id, feed["name"], feed["query"], ",".join(feed["subreddits"]),
                            feed["interval_minutes"], 1 if enabled else 0,
                            override if override not in ("", None) else None, now, now,
                        ),
                    )
                status_counts = {status: 0 for status in valid_statuses}
                for post in validated_posts:
                    status = post["status"]
                    status_counts[status] += 1
                    if status == "dismissed":
                        self._conn.execute(
                            "INSERT INTO posts(reddit_id,status,dismissed_at,recorded_at) VALUES(?,?,?,?)",
                            (post["reddit_id"], "dismissed", post["dismissed_at"], post["dismissed_at"]),
                        )
                        continue
                    self._conn.execute(
                        """INSERT INTO posts
                        (reddit_id,status,subreddit,title,author,url,body,score,num_comments,
                         created_utc,recorded_at,responded_at,done_at,dismissed_at,silent)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            post["reddit_id"], status, post.get("subreddit"), post.get("title"),
                            post.get("author"), post.get("url"), post.get("body"), post.get("score"),
                            post.get("num_comments"), post.get("created_utc"), post.get("recorded_at"),
                            post.get("responded_at"), post.get("done_at"), post.get("dismissed_at"), 0,
                        ),
                    )
                    for feed_id in post["feed_ids"]:
                        if feed_id in feed_ids:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO post_feeds(reddit_id,feed_id) VALUES(?,?)",
                                (post["reddit_id"], feed_id),
                            )
                raw_epoch = self._conn.execute(
                    "SELECT value FROM kv WHERE key='epoch'"
                ).fetchone()
                try:
                    next_epoch = int(raw_epoch["value"]) + 1 if raw_epoch else 1
                except (TypeError, ValueError):
                    next_epoch = 1
                self._conn.execute(
                    "INSERT INTO kv(key,value) VALUES('epoch',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(next_epoch),),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {"feeds": len(validated_feeds), "posts": status_counts}
