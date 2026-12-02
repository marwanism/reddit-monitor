from __future__ import annotations

import logging
from typing import Iterable

from .ingest import parse_ingest_message
from .repository import RedditRepository


logger = logging.getLogger(__name__)


def process_messages(
    messages: Iterable,
    *,
    repository: RedditRepository,
    feeder_bot_id: str,
    owner_id: str = "",
    allow_owner_ingest: bool = False,
    now: int,
) -> int:
    highest = ""
    published: list[dict] = []
    for message in messages:
        if getattr(message, "id", None):
            highest = str(message.id)
        author_id = str(getattr(getattr(message, "author", None), "id", ""))
        if author_id != feeder_bot_id and not (
            allow_owner_ingest and owner_id and author_id == owner_id
        ):
            continue
        item = parse_ingest_message(getattr(message, "content", "") or "")
        if item is None:
            continue
        if item.type == "post":
            result = repository.record_post(item.data, item.data["feed"], now)
            if result.inserted:
                post = repository.get_post(result.reddit_id)
                if post:
                    published.append({"reddit_id": post.reddit_id, "status": post.status})
        elif item.type == "hb":
            repository.set_setting("last_heartbeat_ts", str(item.data["ts"]))
        elif item.type == "err":
            repository.set_setting("last_error", str(item.data["msg"])[:300])
    if highest:
        repository.set_setting("last_ingest_message_id", highest)
    return len(published)
