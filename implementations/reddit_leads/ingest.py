from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any


logger = logging.getLogger(__name__)
REDDIT_ID = re.compile(r"^t3_[a-z0-9]+$")


@dataclass(frozen=True, slots=True)
class IngestItem:
    type: str
    data: dict[str, Any]


def parse_ingest_message(text: str) -> IngestItem | None:
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped.startswith("RTRACK1 "):
        return None
    try:
        value = json.loads(stripped[len("RTRACK1 "):])
    except (json.JSONDecodeError, UnicodeDecodeError):
        logger.warning("Skipping malformed RTRACK1 JSON.")
        return None
    if not isinstance(value, dict) or value.get("v") != 1:
        logger.warning("Skipping RTRACK1 message with unsupported version.")
        return None
    kind = value.get("t")
    if kind == "post":
        required = ("feed", "id", "sr", "title", "author", "url", "created", "score", "comments", "body", "bf")
        if not all(key in value for key in required):
            logger.warning("Skipping malformed RTRACK1 post.")
            return None
        if not isinstance(value["id"], str) or not REDDIT_ID.fullmatch(value["id"]):
            logger.warning("Skipping RTRACK1 post with invalid Reddit ID.")
            return None
        if not isinstance(value["url"], str) or not value["url"].startswith("https://www.reddit.com/"):
            logger.warning("Skipping RTRACK1 post with invalid URL.")
            return None
        if not isinstance(value["created"], int) or isinstance(value["created"], bool):
            logger.warning("Skipping RTRACK1 post with invalid created timestamp.")
            return None
        if not all(isinstance(value[key], str) for key in ("feed", "sr", "title", "author", "body")):
            logger.warning("Skipping RTRACK1 post with invalid text fields.")
            return None
        if not isinstance(value["bf"], bool):
            logger.warning("Skipping RTRACK1 post with invalid backfill flag.")
            return None
        return IngestItem("post", value)
    if kind == "hb":
        if not isinstance(value.get("ts"), int) or not isinstance(value.get("feeds_run"), int) or not isinstance(value.get("posts_sent"), int):
            logger.warning("Skipping malformed RTRACK1 heartbeat.")
            return None
        return IngestItem("hb", value)
    if kind == "err":
        if not isinstance(value.get("ts"), int) or not isinstance(value.get("feed"), str) or not isinstance(value.get("msg"), str):
            logger.warning("Skipping malformed RTRACK1 error.")
            return None
        return IngestItem("err", value)
    logger.warning("Skipping unknown RTRACK1 message type.")
    return None
