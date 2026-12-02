from __future__ import annotations

from typing import Iterable


def reconcile_posts(repository, publish, delete) -> int:
    republished = 0
    for status in ("new", "active", "done"):
        for post in repository.list_by_status(status):
            if status == "done" and post.discord_message_id:
                continue
            republished += publish(post, silent=True)
    return republished
