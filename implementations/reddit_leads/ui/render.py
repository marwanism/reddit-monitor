from __future__ import annotations

import re
from typing import Any


def escape_reddit_text(value: Any) -> str:
    text = str(value or "unknown")
    text = text.replace("\\", "\\\\").replace("*", "\\*").replace("_", "\\_")
    text = text.replace("`", "\\`").replace("@everyone", "@\u200beveryone")
    text = text.replace("@here", "@\u200bhere")
    return text[:300]


def render_post(post: Any) -> tuple[dict, dict]:
    title = escape_reddit_text(post.title)[:256]
    body = escape_reddit_text(post.body)[:300]
    created = int(post.created_utc or 0)
    feed_names = ", ".join(post.feed_ids) or "unknown"
    embed = {
        "title": title,
        "url": post.url,
        "description": body,
        "fields": [
            {"name": "Subreddit", "value": escape_reddit_text(post.subreddit)[:1024], "inline": True},
            {"name": "Author", "value": escape_reddit_text(post.author)[:1024], "inline": True},
            {"name": "Posted", "value": f"<t:{created}:R>", "inline": True},
            {"name": "Score", "value": str(post.score if post.score is not None else 0), "inline": True},
            {"name": "Comments", "value": str(post.num_comments if post.num_comments is not None else 0), "inline": True},
            {"name": "Feeds", "value": feed_names[:1024], "inline": False},
        ],
        "footer": {"text": f"Reddit post {post.reddit_id}"},
        "color": {"new": 0x5865F2, "active": 0xFAA61A, "done": 0x57F287}.get(post.status, 0x5865F2),
    }
    if post.status == "new":
        buttons = ["open", "responded", "dismiss"]
    elif post.status == "active":
        buttons = ["open", "done", "dismiss"]
    else:
        buttons = ["open"]
    return embed, {"buttons": buttons}
