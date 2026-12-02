from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class Feed:
    id: str
    name: str
    query: str = ""
    subreddits: list[str] = field(default_factory=list)
    interval_minutes: int = 15
    enabled: bool = True
    max_age_days: int | None = None
    created_at: int = 0
    updated_at: int = 0
    config_message_id: str | None = None


@dataclass(slots=True)
class Post:
    reddit_id: str
    status: str
    subreddit: str | None = None
    title: str | None = None
    author: str | None = None
    url: str | None = None
    body: str | None = None
    score: int | None = None
    num_comments: int | None = None
    created_utc: int | None = None
    recorded_at: int | None = None
    responded_at: int | None = None
    done_at: int | None = None
    dismissed_at: int | None = None
    discord_channel_id: str | None = None
    discord_message_id: str | None = None
    silent: bool = False
    feed_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class RecordResult:
    inserted: bool
    reddit_id: str
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class TransitionResult:
    ok: bool
    old_status: str
    new_status: str
    reason: str | None = None
