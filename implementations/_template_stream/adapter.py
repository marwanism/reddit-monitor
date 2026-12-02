"""Hacker News stream adapter.

Polls the /v0/newstories.json endpoint, which returns the newest story
ids in reverse chronological order. The adapter keeps the last N seen
ids in watch.internal_state and returns only the unseen ones on each
fetch. Each new story is fetched by id from /v0/item/{id}.json.

The cursor lives in `watch.internal_state`, which is persisted by the
framework after every poll cycle. There is no local state to lose on
restart: the adapter resumes from whatever the DB has.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from typing import Iterable, List

from monitor_notify.core.browser.session_manager import BrowserSessionManager
from monitor_notify.core.interfaces.adapter import BaseAdapter
from monitor_notify.core.models import Item, Observation, Watch

from .config import MAX_SEEN_IDS, SOURCE_KEY

logger = logging.getLogger(__name__)

NEW_STORIES_URL = "https://hacker-news.firebaseio.com/v0/newstories.json"
ITEM_URL = "https://hacker-news.firebaseio.com/v0/item/{id}.json"
REQUEST_TIMEOUT_SECONDS = 10.0
USER_AGENT = "monitor-notify-skeleton/0.1 (+https://example.invalid)"
# Cap per-cycle fan-out so a first run on an empty cursor does not try
# to fetch every story in the list.
MAX_STORIES_PER_CYCLE = 30


class HackerNewsStreamAdapter(BaseAdapter):
    source_key = SOURCE_KEY

    def __init__(self, session_manager: BrowserSessionManager) -> None:
        super().__init__(session_manager)

    # ------------------------------------------------------------------
    # Fetch
    # ------------------------------------------------------------------

    def fetch(self, watch: Watch) -> Iterable[Observation]:
        seen_ids: List[str] = list(watch.internal_state.get("seen_ids") or [])
        seen_set = set(seen_ids)

        top_ids = self._get_json(NEW_STORIES_URL) or []
        if not isinstance(top_ids, list):
            return []

        # On the very first fetch we record the current top ids as
        # already-seen so we do not notify on stories that existed
        # before the watch was created.
        first_run = not seen_ids
        new_ids: List[str] = []
        if first_run:
            new_ids = [str(i) for i in top_ids[:MAX_SEEN_IDS] if i is not None]
            watch.internal_state["seen_ids"] = new_ids
            return []

        for raw_id in top_ids:
            if raw_id is None:
                continue
            sid = str(raw_id)
            if sid in seen_set:
                continue
            new_ids.append(sid)
            if len(new_ids) >= MAX_STORIES_PER_CYCLE:
                break

        observations: List[Observation] = []
        fetched_ids: List[str] = []
        for sid in new_ids:
            payload = self._get_json(ITEM_URL.format(id=sid))
            if payload is None or payload.get("type") != "story":
                fetched_ids.append(sid)
                continue
            observations.append(Observation(
                item=Item(
                    external_id=sid,
                    title=payload.get("title"),
                    url=payload.get("url") or (
                        f"https://news.ycombinator.com/item?id={sid}"
                    ),
                    image_url=None,
                    data={
                        "score": int(payload.get("score") or 0),
                        "comments": int(payload.get("descendants") or 0),
                        "by": payload.get("by"),
                    },
                ),
                observed_at=int(time.time() * 1000),
            ))
            fetched_ids.append(sid)

        # Merge newly-seen ids into the cursor and trim.
        merged = list(dict.fromkeys(seen_ids + fetched_ids))
        watch.internal_state["seen_ids"] = merged[-MAX_SEEN_IDS:]

        return observations

    def supports_search(self) -> bool:
        return False

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    @staticmethod
    def _get_json(url: str):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT},
            )
            with urllib.request.urlopen(
                request, timeout=REQUEST_TIMEOUT_SECONDS,
            ) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            logger.warning("HN request %s failed: HTTP %s", url, exc.code)
            return None
        except Exception as exc:
            logger.warning("HN request %s failed: %s", url, exc)
            return None

        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            logger.warning("HN response was not JSON: %s", exc)
            return None